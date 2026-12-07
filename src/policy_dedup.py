"""Shared lossless deduplication for duplicate policy snapshots and catalog JSON shells."""
import hashlib
import json

DUPLICATE_POLICIES = (
    'migration:policy:b5cf1453416ba78ea1b82bb9fb615361',
    'migration:policy:5bd6d0c0ecb9cc83971d77ca2d17bee6',
    'VAT-COVERAGE-059f43d599dac249e0dfda25:organized:6621c891144a0f18cb0b',
    'VAT-COVERAGE-09eb78a0c9cfec26392814c2:organized:dea61b7818e722cbef11',
)

REDUNDANT_WHOLE_DOC_RULES = (
    'migration:rule:48f7d15359dcdea480edd01d80c0ddea',  # VAT-LAW snapshot
    'migration:rule:6b74e1d99518b86e6bd1bcc8dc30cfe6',  # 2026-10 snapshot
)

CATALOG_RULE_CODES = frozenset({
    'VAT-THRESHOLD-2026',
    'VAT-REDUCED-2026',
    'CIT-SMALL',
    'SMALL-SIX-TWO',
    'CIT-RD',
    'GD-DEED-BASE',
    'GD-PROPERTY-BASE',
})

VAT_REGISTER_DUP_ID = 'VAT-COVERAGE-059f43d599dac249e0dfda25:organized:6621c891144a0f18cb0b'
VAT_REDUCED_RULE = 'migration:rule:66d5574fba5029430fe666ee9bd2b523'
VAT_THRESHOLD_RULE = 'migration:rule:e42ecbd85dbf1f153bbc6c8b0673822a'

SNAP_VAT_LAW = 'migration:snapshot:8a5f84c38eac4690e37777f8756684cf'
SNAP_TRANSITION = 'migration:snapshot:74b97b9d15ffc52df00c941de1fe0d5f'


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _dedup_id(kind: str, seed) -> str:
    return f'dedup:{kind}:' + hashlib.sha256(_canonical(seed).encode()).hexdigest()[:32]


def _rewrite_logic_refs(node, id_map: dict[str, str]):
    if isinstance(node, list):
        return [_rewrite_logic_refs(item, id_map) for item in node]
    if isinstance(node, dict):
        return {
            k: (id_map.get(v, v) if k == 'ref' and isinstance(v, str) else _rewrite_logic_refs(v, id_map))
            for k, v in node.items()
        }
    return node


def _find_policy_id(policies: dict[str, dict], prefix: str) -> str | None:
    return next((pid for pid in policies if pid.startswith(prefix)), None)


def _catalog_topic_replacements(clauses_by_id: dict[str, dict], vat_transition_id: str | None) -> dict[str, str]:
    """Map every `migration:catalog-topic:*` JSON clause to its real text clause."""
    by_policy_snapshot = {
        c['policy_id']: cid
        for cid, c in clauses_by_id.items()
        if c['clause_label'] == '已采官方原文快照'
    }
    mapping: dict[str, str] = {}
    if vat_transition_id:
        mapping['migration:catalog-topic:05a0d3f34b90110889ed8c5bce8dd9b6'] = vat_transition_id + ':一、'
        mapping['migration:catalog-topic:807e5eaa5c9cfdb577c293311a83764d'] = vat_transition_id + ':三、'
    for cid, clause in clauses_by_id.items():
        if clause['clause_label'].startswith('政策目录解释/') and cid not in mapping:
            target = by_policy_snapshot.get(clause['policy_id'])
            if target:
                mapping[cid] = target
    return mapping


def deduplicate_tables(tables: dict[str, list[dict]]) -> dict:
    """Merge duplicate policy snapshots and drop JSON catalog shell clauses losslessly.

    Any `TaxRule` / `Condition` / `Exception` / `Relationship` re-pointed during
    deduplication receives a `dedup:*` identifier so that re-running the raw
    `policy_migration` manifest importer never triggers primary-key conflicts.
    """
    policies = {r['policy_id']: dict(r) for r in tables['Policy']}
    clauses = {r['clause_id']: dict(r) for r in tables['Clause']}
    rules = {r['rule_id']: dict(r) for r in tables['TaxRule']}
    entities = {r['entity_id']: dict(r) for r in tables['Entity']}
    metrics = {r['metric_id']: dict(r) for r in tables['Metric']}
    conditions = {r['condition_id']: dict(r) for r in tables['Condition']}
    exceptions = {r['exception_id']: dict(r) for r in tables['Exception']}
    relationships = [dict(r) for r in tables['Relationship']]

    vat_law_id = _find_policy_id(policies, 'VAT-LAW-2024:organized:')
    vat_transition_id = _find_policy_id(policies, 'VAT-TRANSITION-2026-10:organized:')
    vat_register_id = _find_policy_id(policies, 'VAT-REGISTER-2026-2:organized:')

    needs_policy_dedup = any(pid in policies for pid in DUPLICATE_POLICIES) or any(
        c['clause_label'].startswith('政策目录解释/') for c in clauses.values()
    )
    needs_id_migration = any(
        r.get('rule_code') in CATALOG_RULE_CODES and not r['rule_id'].startswith('dedup:')
        for r in rules.values()
    ) or any(
        r['relationship_id'].startswith('corpus:') and r['from_id'] == vat_register_id and r['to_id'].endswith(':附件1/未分条正文')
        for r in relationships
    ) or any(
        r['relationship_id'].startswith('migration:edge:') and (
            r['from_id'].startswith(('VAT-LAW-2024:', 'VAT-TRANSITION-2026-10:'))
            or r['to_id'] in {VAT_REDUCED_RULE, VAT_THRESHOLD_RULE}
            or (r.get('evidence_clause_id') or '').startswith(('VAT-LAW-2024:', 'VAT-TRANSITION-2026-10:'))
        )
        for r in relationships
    )

    if not needs_policy_dedup and not needs_id_migration:
        return {
            'changed': False,
            'tables': tables,
            'removed_rule_ids': set(),
            'removed_clause_ids': set(),
            'renamed_clauses': {},
            'kept_rel_ids': {r['relationship_id'] for r in relationships},
        }

    # 1. Move 附件1 / 附件2 from VAT-COVERAGE-059f... onto VAT-REGISTER-2026-2.
    renamed_clauses: dict[str, str] = {}
    if vat_register_id:
        max_sort = max((c['sort_index'] for c in clauses.values() if c['policy_id'] == vat_register_id), default=0)
        att_clauses = sorted(
            (c for c in clauses.values() if c['policy_id'] == VAT_REGISTER_DUP_ID and c['clause_label'].startswith('附件')),
            key=lambda c: c['sort_index'],
        )
        for idx, att in enumerate(att_clauses, max_sort + 1):
            old_cid = att['clause_id']
            new_cid = vat_register_id + ':' + att['clause_label']
            renamed_clauses[old_cid] = new_cid
            del clauses[old_cid]
            att['clause_id'] = new_cid
            att['policy_id'] = vat_register_id
            att['sort_index'] = idx
            clauses[new_cid] = att

    clause_remap: dict[str, str] = dict(renamed_clauses)
    clause_remap.update(_catalog_topic_replacements(clauses, vat_transition_id))

    removed_clause_ids = {
        cid for cid, c in clauses.items()
        if c['policy_id'] in DUPLICATE_POLICIES or c['clause_label'].startswith('政策目录解释/')
    }

    # 2. Remove redundant whole-document rules from merged snapshot policies.
    removed_rule_ids = {rid for rid in REDUNDANT_WHOLE_DOC_RULES if rid in rules}
    for rid in removed_rule_ids:
        del rules[rid]

    removed_condition_ids = {cid for cid, c in conditions.items() if c['rule_id'] in removed_rule_ids}
    for cid in removed_condition_ids:
        del conditions[cid]

    removed_exception_ids = {eid for eid, e in exceptions.items() if e['rule_id'] in removed_rule_ids}
    for eid in removed_exception_ids:
        del exceptions[eid]

    # 3. Assign deterministic dedup:* IDs to catalog rules whose clause links were normalized.
    rule_id_map: dict[str, str] = {}
    for rid in list(rules):
        rule = rules[rid]
        if rule.get('rule_code') in CATALOG_RULE_CODES and not rid.startswith('dedup:'):
            new_rid = _dedup_id('rule', [rid, rule.get('rule_code')])
            rule_id_map[rid] = new_rid

    vat_reduced_targets = {VAT_REDUCED_RULE, rule_id_map.get(VAT_REDUCED_RULE, VAT_REDUCED_RULE)}
    vat_threshold_targets = {VAT_THRESHOLD_RULE, rule_id_map.get(VAT_THRESHOLD_RULE, VAT_THRESHOLD_RULE)}

    cond_id_map: dict[str, str] = {}
    new_conditions: dict[str, dict] = {}
    for cid, cond in conditions.items():
        if cond.get('source_clause_id') in clause_remap:
            cond['source_clause_id'] = clause_remap[cond['source_clause_id']]
        if cond['rule_id'] in rule_id_map:
            cond['rule_id'] = rule_id_map[cond['rule_id']]
        if not cid.startswith('dedup:') and (
            cond['rule_id'] in rule_id_map.values() or cond['rule_id'] in rule_id_map
        ):
            new_cid = _dedup_id('condition', [cid, cond['rule_id'], cond.get('source_clause_id')])
            cond_id_map[cid] = new_cid
            cond['condition_id'] = new_cid
            new_conditions[new_cid] = cond
        else:
            new_conditions[cid] = cond
    conditions = new_conditions

    exc_id_map: dict[str, str] = {}
    new_exceptions: dict[str, dict] = {}
    for eid, exc in exceptions.items():
        if exc.get('source_clause_id') in clause_remap:
            exc['source_clause_id'] = clause_remap[exc['source_clause_id']]
        if exc['rule_id'] in rule_id_map:
            exc['rule_id'] = rule_id_map[exc['rule_id']]
        raw_trig = exc['trigger_logic_json']
        parsed_trig = json.loads(raw_trig)
        rewritten_trig = _rewrite_logic_refs(parsed_trig, cond_id_map)
        if rewritten_trig != parsed_trig:
            exc['trigger_logic_json'] = _canonical(rewritten_trig)
        if not eid.startswith('dedup:') and (
            exc['rule_id'] in rule_id_map.values() or exc['rule_id'] in rule_id_map
        ):
            new_eid = _dedup_id('exception', [eid, exc['rule_id'], exc.get('source_clause_id')])
            exc_id_map[eid] = new_eid
            exc['exception_id'] = new_eid
            new_exceptions[new_eid] = exc
        else:
            new_exceptions[eid] = exc
    exceptions = new_exceptions

    new_rules: dict[str, dict] = {}
    for rid, rule in rules.items():
        raw_cond = rule['condition_logic_json']
        parsed_cond = json.loads(raw_cond)
        rewritten_cond = _rewrite_logic_refs(parsed_cond, cond_id_map)
        if rewritten_cond != parsed_cond:
            rule['condition_logic_json'] = _canonical(rewritten_cond)
        if rid in rule_id_map:
            new_rid = rule_id_map[rid]
            rule['rule_id'] = new_rid
            new_rules[new_rid] = rule
        else:
            new_rules[rid] = rule
    rules = new_rules

    # 4. Rebuild Relationships cleanly in original order, using dedup:edge:* for any altered/moved edges.
    new_rels: list[dict] = []
    seen_tuples: set[tuple] = set()
    kept_rel_ids: set[str] = set()
    rel_id_map: dict[str, str] = {}

    def _add_rel(r: dict, *, re_id: bool = False):
        key = (r['from_type'], r['from_id'], r['relation_type'], r['to_type'], r['to_id'])
        if key in seen_tuples:
            return
        seen_tuples.add(key)
        old_rid = r['relationship_id']
        if re_id and not old_rid.startswith('dedup:'):
            new_rid = _dedup_id('edge', key)
            r['relationship_id'] = new_rid
            rel_id_map[old_rid] = new_rid
        new_rels.append(r)
        kept_rel_ids.add(r['relationship_id'])

    for r in relationships:
        ft, fid, rel, tt, tid = r['from_type'], r['from_id'], r['relation_type'], r['to_type'], r['to_id']
        ev = r.get('evidence_clause_id')

        if rel == 'SAME_SOURCE_URL':
            continue
        if (ft == 'TaxRule' and fid in removed_rule_ids) or (tt == 'TaxRule' and tid in removed_rule_ids):
            continue
        if (ft == 'Condition' and fid in removed_condition_ids) or (tt == 'Condition' and tid in removed_condition_ids):
            continue
        if (ft == 'Exception' and fid in removed_exception_ids) or (tt == 'Exception' and tid in removed_exception_ids):
            continue

        altered = False
        if ft == 'TaxRule' and fid in rule_id_map:
            r['from_id'] = rule_id_map[fid]
            altered = True
        if tt == 'TaxRule' and tid in rule_id_map:
            r['to_id'] = rule_id_map[tid]
            altered = True
        if ft == 'Condition' and fid in cond_id_map:
            r['from_id'] = cond_id_map[fid]
            altered = True
        if tt == 'Condition' and tid in cond_id_map:
            r['to_id'] = cond_id_map[tid]
            altered = True
        if ft == 'Exception' and fid in exc_id_map:
            r['from_id'] = exc_id_map[fid]
            altered = True
        if tt == 'Exception' and tid in exc_id_map:
            r['to_id'] = exc_id_map[tid]
            altered = True

        # Moved attachment HAS_CLAUSE edges
        if vat_register_id and ft == 'Policy' and fid == VAT_REGISTER_DUP_ID and tt == 'Clause' and tid in renamed_clauses:
            r['from_id'] = vat_register_id
            r['to_id'] = renamed_clauses[tid]
            r['evidence_clause_id'] = renamed_clauses[tid]
            _add_rel(r, re_id=True)
            continue
        if vat_register_id and ft == 'Policy' and fid == vat_register_id and tt == 'Clause' and (
            tid.endswith(':附件1/未分条正文') or tid.endswith(':附件2/未分条正文')
        ):
            _add_rel(r, re_id=True)
            continue

        # Remap VAT-REDUCED-2026 & VAT-THRESHOLD-2026 DERIVES_RULE from duplicate snapshots to statutory articles.
        if ft == 'Clause' and tt == 'TaxRule' and r['to_id'] in (vat_reduced_targets | vat_threshold_targets):
            is_reduced = r['to_id'] in vat_reduced_targets
            if fid == SNAP_VAT_LAW and vat_law_id:
                target_cid = vat_law_id + (':第十一条' if is_reduced else ':第二十三条')
                r['from_id'] = target_cid
                r['evidence_clause_id'] = target_cid
                _add_rel(r, re_id=True)
                continue
            if fid == SNAP_TRANSITION and vat_transition_id:
                target_cid = vat_transition_id + (':三、' if is_reduced else ':一、')
                r['from_id'] = target_cid
                r['evidence_clause_id'] = target_cid
                _add_rel(r, re_id=True)
                continue

        if (ft == 'Policy' and fid in DUPLICATE_POLICIES) or (tt == 'Policy' and tid in DUPLICATE_POLICIES):
            continue
        if ft == 'Clause' and fid in removed_clause_ids:
            if rel in {'PROVIDES_CONTEXT', 'DERIVES_RULE'} and tt == 'TaxRule' and fid in clause_remap:
                mapped_cid = clause_remap[fid]
                r['from_id'] = mapped_cid
                if ev in clause_remap:
                    r['evidence_clause_id'] = clause_remap[ev]
                _add_rel(r, re_id=True)
            continue
        if tt == 'Clause' and tid in removed_clause_ids:
            continue

        if ev in clause_remap:
            r['evidence_clause_id'] = clause_remap[ev]
            altered = True
        elif ev in removed_clause_ids:
            continue

        if r['from_type'] == 'TaxRule' and r['from_id'] in (vat_reduced_targets | vat_threshold_targets):
            altered = True
        if r['to_type'] == 'TaxRule' and r['to_id'] in (vat_reduced_targets | vat_threshold_targets):
            altered = True
        if (r.get('evidence_clause_id') or '').startswith(('VAT-LAW-2024:', 'VAT-TRANSITION-2026-10:')) and r['relationship_id'].startswith('migration:edge:'):
            altered = True
        if r['from_id'].startswith(('VAT-LAW-2024:', 'VAT-TRANSITION-2026-10:')) and r['relationship_id'].startswith('migration:edge:'):
            altered = True

        _add_rel(r, re_id=altered)

    referenced_metrics = {c['left_metric_id'] for c in conditions.values()} | {
        c['right_metric_id'] for c in conditions.values() if c.get('right_metric_id')
    } | {r['to_id'] for r in new_rels if r['to_type'] == 'Metric'}
    metrics = {mid: m for mid, m in metrics.items() if mid in referenced_metrics}

    referenced_entities = {r['to_id'] for r in new_rels if r['to_type'] == 'Entity'} | {
        r['from_id'] for r in new_rels if r['from_type'] == 'Entity'
    }
    entities = {eid: e for eid, e in entities.items() if eid in referenced_entities}

    for cid in removed_clause_ids:
        clauses.pop(cid, None)
    for pid in DUPLICATE_POLICIES:
        policies.pop(pid, None)

    out_tables = {
        'Policy': list(policies.values()),
        'Clause': list(clauses.values()),
        'TaxRule': list(rules.values()),
        'Entity': list(entities.values()),
        'Metric': list(metrics.values()),
        'Condition': list(conditions.values()),
        'Exception': list(exceptions.values()),
        'Relationship': new_rels,
    }
    return {
        'changed': True,
        'tables': out_tables,
        'removed_rule_ids': removed_rule_ids,
        'removed_clause_ids': removed_clause_ids,
        'renamed_clauses': renamed_clauses,
        'kept_rel_ids': kept_rel_ids,
        'rel_id_map': rel_id_map,
    }
