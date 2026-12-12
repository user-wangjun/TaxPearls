"""Deterministic batch scopes and synthesis, shared by live and saved validation."""
from copy import deepcopy

from src.kg_retrieval import agent_loop, batching, outbound, bundle
from src.kg_retrieval.common import digest


CHECK_ASSESSMENT_TYPES = {
    'condition_met': 'risk_clue',
    'condition_not_met': 'condition_not_met',
    'excluded': 'excluded',
}


def fact_limited(package):
    return (package.get('fact_assessment', {}).get('status') in {'FACT_INCOMPLETE', 'NOT_COMPARABLE'}
            and package['check'].get('disposition') != 'excluded')


def usable_policy_clauses(clauses):
    return [clause for clause in clauses
            if clause.get('applicability') == 'applicable' and not agent_loop.is_heading_shell(clause)]


def policy_parts(parts, package):
    """Join small, authorized policy batches after filtering, within the original budgets."""
    plan = package['batching']
    if len(parts) < 2 or not plan.get('output_tokens'):
        return parts
    # The program reports missing enterprise facts separately. Keep the task,
    # the supporting clues and the full text of each eligible policy here.
    merged = dict(task=parts[0]['task'], check=parts[0]['check'], bundle_status='needs_review',
                  analysis_mode='review_only', facts=[], conditions=[], exceptions=[], relationships=[],
                  gaps=[], part_number=1, part_count=1, batch_category='policy_basis',
                  batch_category_name='政策依据')
    materials = {digest(m): m for part in parts for m in part.get('supporting_materials', [])}
    if materials:
        merged['supporting_materials'] = list(materials.values())
    fields = ('clause_id', 'policy_id', 'title', 'document_no', 'text', 'applicability',
              'effective_from', 'effective_to', 'region_code', 'partial_clause', 'required')
    for key in ('policy_evidence', 'policy_leads'):
        clauses = [c for part in parts for c in usable_policy_clauses(part[key])]
        if any(c.get('fragment_count', 1) > 1 for c in clauses):
            return parts
        merged[key] = [{k: c[k] for k in fields if k in c} for c in clauses]
    if (batching.encoded_size(payload_for(merged, package, fact_only_review=True)) > plan['input_budget']
            or batching.output_estimate(merged) > plan['output_budget']):
        return parts
    return [merged]


def remove_unreviewed_policy_rule_text(payload, package):
    check = package['check']
    if check.get('rule_type') != 'policy_rule' or check.get('review_status') == 'approved':
        return
    # Imported rule descriptions and conditions can still contain superseded
    # wording. Only the verified clause fields supply policy text in this mode.
    payload['check'].pop('outcome_text', None)
    definitions = package.get('metric_definitions', {})
    payload['facts'] = [f for f in payload['facts']
                        if definitions.get(f.get('metric_id'), {}).get('source_schema') != 'PolicyInterpretation']
    payload.update(conditions=[], exceptions=[])


def fact_gap_assessment(package):
    missing = []
    definitions = package.get('metric_definitions', {})
    for fact in package.get('facts', []):
        name = fact.get('name')
        schema = definitions.get(fact.get('metric_id'), {}).get('source_schema')
        if (name and fact.get('state') != 'known' and not fact.get('is_calculation')
                and schema != 'PolicyInterpretation'):
            reason = str(fact.get('reason') or '').strip('。 ')
            missing.append(f'{name}（{reason}）' if reason else name)
    missing.extend(str(gap['message']) for gap in package.get('gaps', [])
                   if gap.get('code') == 'comparability_pending' and gap.get('message'))
    if package.get('fact_assessment', {}).get('status') == 'NOT_COMPARABLE':
        text = '相关数据的口径尚未核实，暂无法完成本项比对。'
    elif package['check'].get('rule_type') == 'policy_rule':
        text = '适用本项政策的企业事实尚未核实，暂无法判断是否符合相关条件。'
        if not missing:
            missing.append('本项业务事实及对应原始凭证，包括适用主体、业务类型和所属期间。')
    else:
        text = '关键企业数据尚未取得或无法核实，暂无法判断本项是否存在差异。'
    return {'type': 'insufficient_evidence', 'text': text, 'rule_id': package['check']['rule_id'],
            'clause_ids': [], 'source_ids': [], 'amounts': [], 'dates': [],
            'required_materials': list(dict.fromkeys(item[:500] for item in missing))[:64]}


def payload_for(part, package, depth=0, *, fact_only_review=False):
    payload = deepcopy(part)
    if fact_only_review:
        for key in ('policy_evidence', 'policy_leads'):
            payload[key] = usable_policy_clauses(payload[key])
        remove_unreviewed_policy_rule_text(payload, package)
    partial = package['batching']['part_count'] > 1 or depth > 0
    expected = 'insufficient_evidence'
    if package['bundle_status'] == 'ready' and not (partial or fact_only_review):
        expected = CHECK_ASSESSMENT_TYPES.get(package['check'].get('disposition'), expected)
    payload['response_constraints'] = {
        'required_type': expected, 'fact_assessment_is_readonly': True,
        'policy_readiness_is_independent_of_numeric_difference': True,
        'allowed_rule_id': payload['check']['rule_id'],
        'allowed_clause_ids': sorted({p['clause_id'] for p in payload['policy_evidence'] + payload['policy_leads']}),
        'allowed_source_ids': sorted({s for f in payload['facts'] for s in f.get('source_ids', [])} |
                                    {r['source_id'] for r in payload.get('supporting_materials', [])})}
    if partial or fact_only_review:
        payload.update(bundle_status='needs_review', analysis_mode='review_only')
    if fact_only_review:
        payload['response_constraints']['policy_explanations_only'] = True
    if partial:
        payload['response_constraints']['partial_batch_is_not_a_complete_check'] = True
    return payload


def children(part, package, target, destination):
    child = {**deepcopy(part), 'bundle_id': package['bundle_id'],
             'metric_definitions': package.get('metric_definitions', {})}
    plan = batching.split(child, target, output_tokens=package['batching'].get('output_tokens'))
    if plan['unsplittable'] or not plan['parts'] or any(
            batching.encoded_size(p) >= batching.encoded_size(part) for p in plan['parts']):
        raise ValueError('必要核查信息仍超过容量，原始证据已保留，需核对模型容量。')
    child['batching'] = plan
    delivery = outbound.prepare(child, authorized=True, destination=destination)
    if delivery['outbound_gate'] == 'blocked':
        raise ValueError('细分批次未通过外送安全检查。')
    for p in delivery['parts']:
        p['required_clause_ids'] = sorted(set(p.get('required_clause_ids', [])) | set(part.get('required_clause_ids', [])))
    return delivery['parts']


def saved_scopes(package, splits, *, fact_only_review=False, join_policies=False):
    """Replay only local deterministic splitting; never contact a provider."""
    scopes = []
    def visit(part, depth=0):
        if depth > 4:
            raise ValueError('历史分批层级无效。')
        payload = payload_for(part, package, depth, fact_only_review=fact_only_review)
        batch_id = digest(payload)
        if batch_id in splits:
            target = splits[batch_id]
            if type(target) is not int or not 256 <= target <= batching.MAX_BUDGET:
                raise ValueError('历史分批容量无效。')
            for child in children(part, package, target, 'https://validation.local'):
                visit(child, depth + 1)
        else:
            scopes.append(payload)
    parts = outbound.prepare(package, authorized=True, destination='https://validation.local')['parts']
    if join_policies:
        parts = policy_parts(parts, package)
    for part in parts:
        visit(part)
    return scopes


def summarize(package, results, *, fact_only_review=False):
    """Join validated receipts with the original program decision, without an LLM.

    Raw part-local statements remain in batch_results and assessments. The short
    overview cannot add an amount, legal conclusion or citation of its own.
    """
    claims = [claim for result in results for claim in result['assessments']]
    if fact_only_review:
        fact_note = fact_gap_assessment(package)
        policy_notes = list({digest(claim): claim for claim in claims}.values())[:3]
        summary = [fact_note, *policy_notes]
        material_count = len(fact_note['required_materials'])
    else:
        materials = list(dict.fromkeys(item for claim in claims for item in claim['required_materials']))
        material_count = len(materials)
        kind = 'insufficient_evidence'
        if package['bundle_status'] == 'ready' and not materials:
            kind = CHECK_ASSESSMENT_TYPES.get(package['check'].get('disposition'), kind)
        texts = {
            'condition_not_met': '已完成全部材料批次的联合核对，本项比对条件不形成风险线索。',
            'risk_clue': '已完成全部材料批次的联合核对，本项形成待核查线索，请结合原始资料复核。',
            'excluded': '已完成全部材料批次的联合核对，本项符合程序已核对的排除条件。',
            'insufficient_evidence': '已汇总全部材料批次，本项仍有资料或适用依据需要核实，请查看对应缺口及各批证据。',
        }
        summary = [{
            'type': kind, 'text': texts[kind], 'rule_id': package['check']['rule_id'],
            'clause_ids': list(dict.fromkeys(cid for claim in claims for cid in claim['clause_ids']))[:64],
            'source_ids': list(dict.fromkeys(sid for claim in claims for sid in claim['source_ids']))[:64],
            'amounts': [], 'dates': [], 'required_materials': materials[:64],
        }]
    gaps = {}
    for gap in package['gaps']:
        code = gap.get('code', 'other')
        gaps[code] = gaps.get(code, 0) + 1
    return {'status': 'completed', 'method': 'validated_program_join_v1',
            'evidence_hash': bundle.content_hash(package), 'completed_batches': len(results),
            'receipt_hash': digest(results), 'batch_ids': [r['batch_id'] for r in results],
            'program_evaluation': package['check']['evaluation'], 'remaining_gaps': gaps,
            'required_material_count': material_count, 'assessments': summary}
