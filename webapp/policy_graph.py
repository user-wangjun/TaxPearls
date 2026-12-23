"""Public policy graph v1. Eight node/edge tables, immutable content and explicit review.

The public dictionary never stores enterprise facts. Existing YAML rules are frozen
into TaxRule nodes; their executable logic continues to use src.engine.
"""
from dataclasses import asdict
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from src import tax_conditions as conditions
from src.policy_paths import database_directory, resolve_path, stored_path


IDS = {"Policy": "policy_id", "Clause": "clause_id", "TaxRule": "rule_id", "Entity": "entity_id",
       "Metric": "metric_id", "Condition": "condition_id", "Exception": "exception_id",
       "Relationship": "relationship_id"}
KINDS = {"Policy": "policy", "Clause": "clause", "TaxRule": "rule", "Entity": "concept",
         "Metric": "metric", "Condition": "condition", "Exception": "exception"}
RELATIONS = {
    "HAS_CLAUSE": {("Policy", "Clause")},
    "HAS_SUBCLAUSE": {("Clause", "Clause")},
    "SAME_SOURCE_URL": {("Policy", "Policy")},
    "DERIVES_RULE": {("Clause", "TaxRule")},
    "PROVIDES_CONTEXT": {("Clause", "TaxRule")},
    "APPLIES_TO": {("TaxRule", "Entity")},
    "USES_METRIC": {("TaxRule", "Metric"), ("Condition", "Metric")},
    "HAS_CONDITION": {("TaxRule", "Condition")},
    "HAS_EXCEPTION": {("TaxRule", "Exception")},
    "AMENDS": {("Policy", "Policy"), ("Clause", "Clause")},
    "REPEALS": {("Policy", "Policy"), ("Clause", "Clause")},
    "INTERPRETS": {("Policy", "Policy"), ("Clause", "Clause")},
    "SUPPLEMENTS": {("Policy", "Policy"), ("Clause", "Clause")},
}
JSON_FIELDS = {"condition_logic_json", "trigger_logic_json", "source_filter_json", "execution_json",
               "tax_types_json", "scope_json", "date_evidence_json", "source_metadata_json"}
RELATION_LABELS = {"HAS_CLAUSE": "包含条款", "HAS_SUBCLAUSE": "下级条款", "SAME_SOURCE_URL": "同来源的独立快照", "DERIVES_RULE": "规定依据", "PROVIDES_CONTEXT": "政策背景",
                   "APPLIES_TO": "适用主体", "USES_METRIC": "使用指标", "HAS_CONDITION": "判断条件",
                   "HAS_EXCEPTION": "例外情形", "SOURCE_CLAUSE": "原文来源", "AMENDS": "修订",
                   "REPEALS": "废止", "INTERPRETS": "解释", "SUPPLEMENTS": "补充"}
CHANGE_RELATIONS = frozenset({"AMENDS", "REPEALS", "INTERPRETS", "SUPPLEMENTS"})
STRUCTURAL_RELATIONS = frozenset(set(RELATIONS) - CHANGE_RELATIONS)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def public_id(table, record_id):
    """Stable opaque node id; stored record ids never reach browsers or prompts."""
    return f'{table.lower()}-{hashlib.sha256(f"{table}:{record_id}".encode()).hexdigest()[:16]}'


def migrate(db):
    """Additive/idempotent, also upgrades a database created with the supplied v1 SQL."""
    db.executescript(Path(__file__).with_name("policy_schema.sql").read_text(encoding="utf-8-sig"))
    additions = {
        "Policy": {"version": "TEXT NOT NULL DEFAULT '1'", "supersedes_id": "TEXT REFERENCES Policy(policy_id)",
                   **{name: f'TEXT CHECK({name} IS NULL OR json_valid({name}))' for name in
                      ('tax_types_json', 'scope_json', 'date_evidence_json', 'source_metadata_json')}},
        "Clause": {"version": "TEXT NOT NULL DEFAULT '1'", "supersedes_id": "TEXT REFERENCES Clause(clause_id)"},
        "TaxRule": {"rule_code": "TEXT", "version": "TEXT NOT NULL DEFAULT '1'", "fingerprint": "TEXT",
                    "execution_json": "TEXT CHECK(execution_json IS NULL OR json_valid(execution_json))",
                    "conversion_json": "TEXT CHECK(conversion_json IS NULL OR json_valid(conversion_json))",
                    "supersedes_id": "TEXT REFERENCES TaxRule(rule_id)"},
        "Metric": {"logical_code": "TEXT", "version": "TEXT NOT NULL DEFAULT '1'",
                   "supersedes_id": "TEXT REFERENCES Metric(metric_id)"},
    }
    for table, fields in additions.items():
        existing = {r["name"] for r in db.execute(f'PRAGMA table_info("{table}")')}
        for name, declaration in fields.items():
            if name not in existing:
                db.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {declaration}')
    db.execute("CREATE INDEX IF NOT EXISTS idx_tax_rule_version ON TaxRule(rule_code, version, fingerprint)")
    from src.kg_retrieval import keyword_search, semantic_search
    keyword_search.initialize(db)
    semantic_search.initialize(db)


def get(db, table, record_id):
    if table not in IDS:
        raise ValueError("未知的知识类型。")
    row = db.execute(f'SELECT * FROM "{table}" WHERE {IDS[table]}=?', (record_id,)).fetchone()
    if row is None:
        raise ValueError(f"{table} 节点不存在：{record_id}")
    return dict(row)


def _dates(row, start="effective_from", end="effective_to"):
    a, b = row.get(start), row.get(end)
    for value in (a, b):
        if value is not None and (not isinstance(value, str) or date.fromisoformat(value).isoformat() != value):
            raise ValueError("日期须为 YYYY-MM-DD。")
    if a and b and a > b:
        raise ValueError("有效期起止倒置。")


def _check_condition(db, row):
    left = get(db, "Metric", row["left_metric_id"])
    if row["operator"] not in conditions.OPERATORS or row.get("unit") != left.get("unit"):
        raise ValueError("条件运算符或单位与指标不一致。")
    if row["right_kind"] == "metric":
        right = get(db, "Metric", row["right_metric_id"])
        if (row["operator"] in {"IN", "NOT IN"} or left["value_type"] != right["value_type"]
                or left.get("unit") != right.get("unit")):
            raise ValueError("左右指标类型、单位或集合比较不兼容。")
    elif row["operator"] in {"IN", "NOT IN"}:
        values = json.loads(row["right_literal"])
        if not isinstance(values, list) or not 1 <= len(values) <= 256:
            raise ValueError("IN/NOT IN 需要非空 JSON 数组。")
        for value in values:
            conditions.typed(value, left["value_type"])
    else:
        conditions.typed(row["right_literal"], left["value_type"])


def _check_relationship(db, row):
    pair = (row["from_type"], row["to_type"])
    if pair not in RELATIONS.get(row["relation_type"], set()):
        raise ValueError("不支持的关系类型或端点配对。")
    source, target = get(db, pair[0], row["from_id"]), get(db, pair[1], row["to_id"])
    if row["relation_type"] == "HAS_CLAUSE" and target["policy_id"] != row["from_id"]:
        raise ValueError("条款不属于关系中的政策。")
    if row['relation_type'] == 'HAS_SUBCLAUSE' and (target['parent_clause_id'] != row['from_id']
                                                   or source['policy_id'] != target['policy_id']):
        raise ValueError('下级条款须指向同一政策中的实际父条款。')
    if row['relation_type'] == 'SAME_SOURCE_URL' and source['source_url'] != target['source_url']:
        raise ValueError('独立快照须保留同一个官方来源地址。')
    if row["relation_type"] in {"HAS_CONDITION", "HAS_EXCEPTION"} and target["rule_id"] != row["from_id"]:
        raise ValueError("条件或例外不属于关系中的规则。")
    if row.get("evidence_clause_id"):
        get(db, "Clause", row["evidence_clause_id"])
    if row["relation_type"] in {"AMENDS", "REPEALS", "INTERPRETS", "SUPPLEMENTS"}:
        if row["from_id"] == row["to_id"] or not row.get("evidence_clause_id") or not row.get("effective_from"):
            raise ValueError("修订/废止/解释关系须有不同端点、依据条款和生效日期。")
    if row["relation_type"] == "USES_METRIC" and pair[0] == "Condition":
        if row["to_id"] not in {source["left_metric_id"], source.get("right_metric_id")}:
            raise ValueError("条件没有使用该指标。")


def _screen_link(db, review, clause_id):
    from src.kg_retrieval.rule_review import scope_check

    link = scope_check(review, get(db, "Clause", clause_id))
    if not link or link['role'] not in ('direct', 'background', 'conditional'):
        raise ValueError("条款未通过当前规则的用途核对，不能批准关联。")
    _verified_source(db, clause_id)
    return link['role']


def validate_rule(db, rule_id, *, approval=False):
    rule = get(db, "TaxRule", rule_id)
    items = [dict(r) for r in db.execute('SELECT * FROM "Condition" WHERE rule_id=?', (rule_id,))]
    exceptions = [dict(r) for r in db.execute('SELECT * FROM "Exception" WHERE rule_id=?', (rule_id,))]
    own_ids = {r["condition_id"] for r in items}
    if not rule.get("execution_json"):
        conditions.validate_logic(json.loads(rule["condition_logic_json"]), own_ids)
    elif approval:
        raise ValueError("迁入的 YAML 规则仅保留原执行器，须完成条款与条件建模后另建审核版本。")
    for item in items:
        _check_condition(db, item)
        if approval and item["condition_source"] == "pending":
            raise ValueError("条件的法定/内部筛查来源尚未核实。")
        if item["condition_source"] == "statutory":
            if not item.get("source_clause_id"):
                raise ValueError("法定条件必须引用原文条款。")
        elif approval and rule["rule_type"] == "policy_rule":
            raise ValueError("政策规定不能使用内部筛查阈值。")
    for item in exceptions:
        conditions.validate_logic(json.loads(item["trigger_logic_json"]), own_ids)
    if not approval:
        return
    if not rule.get("valid_from") or not rule.get("applicable_region"):
        raise ValueError("规则适用时间或地区未核实。")
    for metric_id in {m for item in items for m in (item["left_metric_id"], item.get("right_metric_id")) if m}:
        metric = get(db, "Metric", metric_id)
        conditions.validate_mapping(metric)
        if metric["value_type"] == "decimal" and not metric.get("unit"):
            raise ValueError("数值指标须明确单位。")
    sources = {item["source_clause_id"] for item in [*items, *exceptions] if item.get("source_clause_id")}
    links = [dict(r) for r in db.execute(
        "SELECT * FROM Relationship WHERE (from_type='TaxRule' AND from_id=?) "
        "OR (to_type='TaxRule' AND to_id=?)", (rule_id, rule_id))]
    from src.kg_retrieval.rule_review import active_edge, review_for

    review = review_for(rule)
    links = [edge for edge in links if active_edge(review, edge)]
    for edge in links:
        _check_relationship(db, edge)
        if edge.get("evidence_clause_id"):
            sources.add(edge["evidence_clause_id"])
        if edge["from_type"] == "Clause":
            sources.add(edge["from_id"])
        if edge["relation_type"] == "DERIVES_RULE" and rule["rule_type"] != "policy_rule":
            raise ValueError("内部筛查只能引用政策背景，不能伪装为条款推导的法定阈值。")
    if review:
        # An approver must explicitly review the chosen context edges first.
        # Never turn a search pointer or a previously rejected edge into approval.
        roles = set()
        for edge in links:
            if edge["review_status"] == "rejected":
                raise ValueError("存在已拒绝的关联，请先核对规则版本。")
            if edge["relation_type"] != "PROVIDES_CONTEXT":
                continue
            if edge["review_status"] != "approved":
                raise ValueError("请先逐条审核所选政策关联并填写依据。")
            roles.add(_screen_link(db, review, edge["from_id"]))
        if not roles or ('direct' in review['links'].values() and 'direct' not in roles):
            raise ValueError("缺少已单独审核的政策关联，背景条款不能代替直接依据。")
    if rule["rule_type"] == "policy_rule" and not sources:
        raise ValueError("政策规则缺少经核验的原文条款。")
    for clause_id in sources:
        _verified_source(db, clause_id)


def _verified_source(db, clause_id):
    clause = get(db, "Clause", clause_id)
    policy = get(db, "Policy", clause["policy_id"])
    if (clause["extraction_status"] != "verified" or not clause.get("source_location")
            or policy["validity_status"] == "unverified" or not policy.get("effective_from")
            or not re.fullmatch(r"[a-f0-9]{64}", policy.get("file_sha256") or "")
            or not policy.get("raw_file_path")):
        raise ValueError("政策原件、效力、条款位置或提取复核尚未完成。")
    try:
        raw = resolve_path(policy["raw_file_path"], database_directory(db)).read_bytes()
    except (OSError, ValueError):
        raise ValueError("政策原件不可读取。") from None
    if hashlib.sha256(raw).hexdigest() != policy["file_sha256"]:
        raise ValueError("政策原件哈希发生变化，请新增版本复核。")
    from src.policy_paths import check_clause_source
    check_clause_source(clause, database_directory(db))


def import_bundle(db, bundle, *, _defer_rule_validation=False):
    """All-or-nothing candidate import. IDs are immutable version IDs, never upserts."""
    if not isinstance(bundle, dict) or not bundle or not set(bundle) <= IDS.keys():
        raise ValueError("导入须按八类 Schema 分组。")
    if any(not isinstance(rows, list) for rows in bundle.values()) or sum(map(len, bundle.values())) > 2000:
        raise ValueError("一次最多导入两千条对象。")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    db.execute("SAVEPOINT policy_bundle")
    touched = set()
    try:
        for table in IDS:
            columns = {r["name"] for r in db.execute(f'PRAGMA table_info("{table}")')}
            for supplied in bundle.get(table, []):
                if not isinstance(supplied, dict) or not supplied or not supplied.keys() <= columns:
                    raise ValueError(f"{table} 包含未知字段。")
                row = dict(supplied)
                if not isinstance(row.get(IDS[table]), str) or not row[IDS[table]].strip():
                    raise ValueError("节点须有非空版本 ID。")
                for key in JSON_FIELDS & row.keys():
                    if row[key] is not None:
                        row[key] = canonical(json.loads(row[key]) if isinstance(row[key], str) else row[key])
                if table in {"TaxRule", "Relationship"}:
                    if row.get("review_status", "candidate") != "candidate" or row.get("reviewed_by") or row.get("reviewed_at"):
                        raise ValueError("导入只能创建候选，不能携带审核结果。")
                if table == "TaxRule" and row.get("execution_json"):
                    raise ValueError("执行器快照只能由现有规则适配器产生。")
                if table == 'Policy':
                    from src.policy_metadata import validate
                    validate(row)
                if table == 'TaxRule' and row.get('conversion_json'):
                    raise ValueError('规则转换凭据只能由已验证的转换器产生。')
                if table == "Condition" and row.get("right_kind") == "literal" and not isinstance(row.get("right_literal"), str):
                    raise ValueError("条件常量须为字符串，避免金额经过浮点数转换。")
                if row.get("supersedes_id") == row[IDS[table]]:
                    raise ValueError("新版本不能替代自身。")
                _dates(row, "valid_from" if table == "TaxRule" else "effective_from",
                       "valid_to" if table == "TaxRule" else "effective_to")
                existing = db.execute(f'SELECT * FROM "{table}" WHERE {IDS[table]}=?', (row[IDS[table]],)).fetchone()
                if existing:
                    if any(existing[k] != v for k, v in row.items()):
                        raise ValueError("已有节点内容不可覆盖；请使用新版本 ID。")
                    continue
                names = list(row)
                db.execute(f'INSERT INTO "{table}" ({",".join(names)}) VALUES ({",".join("?" for _ in names)})',
                           [row[k] for k in names])
                stored = get(db, table, row[IDS[table]])
                if table == "Clause" and row.get("parent_clause_id"):
                    parent = get(db, table, row["parent_clause_id"])
                    if parent["policy_id"] != row["policy_id"]:
                        raise ValueError("父条款必须来自同一政策版本。")
                if table in {"Condition", "Exception", "Relationship"}:
                    owners = [stored.get("rule_id")]
                    if table == "Relationship":
                        _check_relationship(db, stored)
                        owners += [stored[k + "_id"] for k in ("from", "to") if stored[k + "_type"] == "TaxRule"]
                    for owner in filter(None, owners):
                        if get(db, "TaxRule", owner)["review_status"] != "candidate":
                            raise ValueError("已审核规则的条件、例外和关系不可修改。")
                        touched.add(owner)
                if table == "TaxRule":
                    touched.add(row["rule_id"])
        if not _defer_rule_validation:
            for rule_id in touched:
                validate_rule(db, rule_id)
        db.execute("RELEASE policy_bundle")
    except (ValueError, sqlite3.Error, TypeError, KeyError) as exc:
        db.execute("ROLLBACK TO policy_bundle")
        db.execute("RELEASE policy_bundle")
        raise ValueError(str(exc)) from None
    return {table: len(rows) for table, rows in bundle.items()}


def approve_rule(db, rule_id, reviewer):
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("审核人不能为空。")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    rule = get(db, "TaxRule", rule_id)
    if rule["review_status"] != "candidate":
        raise ValueError("仅候选版本可以审核；修改须另建版本。")
    validate_rule(db, rule_id, approval=True)
    now = datetime.now(timezone.utc).isoformat()
    db.execute("UPDATE TaxRule SET review_status='approved', reviewed_by=?, reviewed_at=?, updated_at=? WHERE rule_id=?",
               (reviewer, now, now, rule_id))
    from src.kg_retrieval.rule_review import review_for
    db.execute("UPDATE Relationship SET review_status='approved' WHERE "
               "(? OR relation_type<>'PROVIDES_CONTEXT') AND "
               "((from_type='TaxRule' AND from_id=?) OR (to_type='TaxRule' AND to_id=?))",
               (review_for(rule) is None, rule_id, rule_id))
    return get(db, "TaxRule", rule_id)


def verify_source(db, policy_id, *, issuer, validity_status, effective_from, effective_to, clause_ids,
                  reviewer=None, end_kind='unknown', coverage_start=None, coverage_end=None, evidence=None):
    """Explicit human source review, separate from AI extraction and rule approval."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    policy = get(db, "Policy", policy_id)
    if validity_status not in {"in_force", "partially_modified", "repealed", "expired"} or not issuer.strip():
        raise ValueError("须明确发布机关和已核实的效力状态。")
    if not effective_from or (validity_status in {"repealed", "expired"} and not effective_to):
        raise ValueError("须明确生效日期；已废止/失效须有终止日期。")
    _dates({"effective_from": effective_from, "effective_to": effective_to})
    if not clause_ids or len(set(clause_ids)) != len(clause_ids):
        raise ValueError("须明确选择不重复的复核条款。")
    clauses = [get(db, "Clause", cid) for cid in clause_ids]
    if any(c["policy_id"] != policy_id or not c.get("source_location") for c in clauses):
        raise ValueError("复核条款须属于本政策且有原文定位。")
    try:
        actual_hash = hashlib.sha256(resolve_path(policy["raw_file_path"], database_directory(db)).read_bytes()).hexdigest()
    except (OSError, TypeError, ValueError):
        raise ValueError("原件不可读取。") from None
    if actual_hash != policy.get("file_sha256"):
        raise ValueError("原件哈希不一致，须新增版本。")
    from src.policy_paths import check_clause_source
    for clause in clauses:
        check_clause_source(clause, database_directory(db))
    coverage = coverage_start is not None or coverage_end is not None or end_kind != 'unknown'
    if end_kind not in {'unknown', 'fixed', 'unfixed'}:
        raise ValueError('终止日期类型无效。')
    if coverage:
        if (not isinstance(reviewer, str) or not reviewer.strip() or not coverage_start or not coverage_end
                or not isinstance(evidence, dict) or not all(isinstance(evidence.get(k), str) and evidence[k].strip()
                                                           for k in ('source_url', 'quote'))):
            raise ValueError('期间复核须有审核人、完整覆盖区间及来源和原文依据。')
        _dates({'effective_from': coverage_start, 'effective_to': coverage_end})
        if (coverage_start < effective_from or coverage_end > date.today().isoformat()
                or effective_to and coverage_end > effective_to
                or end_kind == 'unfixed' and (effective_to or validity_status != 'in_force')
                or end_kind == 'fixed' and not effective_to):
            raise ValueError('复核期间或终止日期类型与政策状态不一致，不能预先证明未来期间。')
    changes = dict(issuer=issuer.strip(), validity_status=validity_status,
                   effective_from=effective_from, effective_to=effective_to)
    if policy["validity_status"] != "unverified" and any(policy[k] != v for k, v in changes.items()):
        raise ValueError("已复核来源的效力或时间变更须另建政策版本。")
    db.execute("UPDATE Policy SET issuer=?,validity_status=?,effective_from=?,effective_to=?,updated_at=? WHERE policy_id=?",
               (*changes.values(), datetime.now(timezone.utc).isoformat(), policy_id))
    for cid in clause_ids:
        db.execute("UPDATE Clause SET extraction_status='verified' WHERE clause_id=?", (cid,))
    review_id = None
    if reviewer:
        from src.policy_metadata import clause_identity
        stamp = datetime.now(timezone.utc).isoformat()
        record = {'policy_id': policy_id, 'file_sha256': policy['file_sha256'],
                  'clause_snapshots_json': canonical({c['clause_id']: clause_identity(c) for c in clauses}),
                  'end_kind': end_kind, 'coverage_start': coverage_start, 'coverage_end': coverage_end,
                  'evidence_json': canonical(evidence or {}), 'reviewed_by': reviewer, 'reviewed_at': stamp}
        review_id = fingerprint(record)
        db.execute('INSERT INTO PolicyReview VALUES (?,?,?,?,?,?,?,?,?,?)', (review_id, *record.values()))
    return {"policy_id": policy_id, "verified_clauses": clause_ids, "validity_status": validity_status,
            'review_id': review_id}


def relationship_category(relation_type):
    return "change" if relation_type in CHANGE_RELATIONS else "structural"


def relationship_review_summary(db):
    """Summarize Relationship review status by category and relation type."""
    by_status = {"candidate": 0, "approved": 0, "rejected": 0}
    by_category = {
        "structural": {"candidate": 0, "approved": 0, "rejected": 0, "total": 0},
        "change": {"candidate": 0, "approved": 0, "rejected": 0, "total": 0},
    }
    by_relation_type = {}
    total = 0
    rows = db.execute(
        "SELECT relation_type, review_status, count(*) AS cnt "
        "FROM Relationship GROUP BY relation_type, review_status ORDER BY relation_type, review_status"
    ).fetchall()
    for row in rows:
        rel_type, status, count = row[0], row[1], int(row[2])
        cat = relationship_category(rel_type)
        total += count
        by_status[status] = by_status.get(status, 0) + count
        by_category[cat][status] = by_category[cat].get(status, 0) + count
        by_category[cat]["total"] += count
        bucket = by_relation_type.setdefault(rel_type, {"candidate": 0, "approved": 0, "rejected": 0, "total": 0})
        bucket[status] = bucket.get(status, 0) + count
        bucket["total"] += count
    has_log = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='RelationshipReview'"
    ).fetchone()
    review_records = int(db.execute("SELECT count(*) FROM RelationshipReview").fetchone()[0]) if has_log else 0
    return {
        "total": total,
        "by_status": by_status,
        "by_category": by_category,
        "by_relation_type": by_relation_type,
        "review_records": review_records,
    }


def review_relationships(db, relationship_ids, *, decision="approved", reviewer, note="", allow_change_relations=False):
    """Explicitly review Relationship edges after verifying structural/evidence integrity."""
    if decision not in {"approved", "rejected"}:
        raise ValueError("审核结论须为 approved 或 rejected。")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("审核人不能为空。")
    if not isinstance(relationship_ids, (list, tuple, set)) or not relationship_ids:
        raise ValueError("须提供待审核的关系 ID 列表。")
    ordered_ids = []
    seen = set()
    for rid in relationship_ids:
        if not isinstance(rid, str) or not rid.strip():
            raise ValueError("关系 ID 不能为空。")
        if rid not in seen:
            seen.add(rid)
            ordered_ids.append(rid)
    clean_reviewer = reviewer.strip()
    clean_note = note.strip() if isinstance(note, str) else ""
    if not isinstance(note, str):
        raise ValueError("审核说明须为字符串。")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    now = datetime.now(timezone.utc).isoformat()
    updated = 0
    unchanged = 0
    by_type = {}
    db.execute("SAVEPOINT relationship_review")
    try:
        for rid in ordered_ids:
            row = get(db, "Relationship", rid)
            _check_relationship(db, row)
            rel_type = row["relation_type"]
            category = relationship_category(rel_type)
            if rel_type == "PROVIDES_CONTEXT" and decision == "approved":
                from src.kg_retrieval.rule_review import review_for

                review = review_for(get(db, "TaxRule", row["to_id"]))
                if review:
                    if not clean_note:
                        raise ValueError("审核企业筛查关联须填写条款适用说明。")
                    _screen_link(db, review, row["from_id"])
            if category == "change":
                if not allow_change_relations:
                    raise ValueError("修订/废止/解释/补充关系须显式开启变更边审验并提供核对说明。")
                if decision == "approved":
                    if not clean_note:
                        raise ValueError("审核通过政策变更关系须填写依据说明。")
                    if not row.get("evidence_clause_id") or not row.get("effective_from"):
                        raise ValueError("政策变更关系缺少依据条款或生效日期，不能审核通过。")
                    evidence = get(db, "Clause", row["evidence_clause_id"])
                    if not (evidence.get("content") or "").strip():
                        raise ValueError("政策变更关系的依据条款正文为空，不能审核通过。")
            if row["review_status"] == decision:
                unchanged += 1
                continue
            db.execute("UPDATE Relationship SET review_status=? WHERE relationship_id=?", (decision, rid))
            seq = db.execute("SELECT count(*) FROM RelationshipReview WHERE relationship_id=?", (rid,)).fetchone()[0] + 1
            record = {
                "relationship_id": rid,
                "seq": seq,
                "decision": decision,
                "relation_category": category,
                "evidence_note": clean_note,
                "reviewed_by": clean_reviewer,
                "reviewed_at": now,
            }
            review_id = fingerprint(record)
            db.execute(
                "INSERT INTO RelationshipReview (review_id, relationship_id, decision, relation_category, evidence_note, reviewed_by, reviewed_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (review_id, rid, decision, category, clean_note, clean_reviewer, now),
            )
            updated += 1
            by_type[rel_type] = by_type.get(rel_type, 0) + 1
        db.execute("RELEASE relationship_review")
    except (ValueError, sqlite3.Error, TypeError, KeyError) as exc:
        db.execute("ROLLBACK TO relationship_review")
        db.execute("RELEASE relationship_review")
        raise ValueError(str(exc)) from None
    return {
        "decision": decision,
        "reviewed_by": clean_reviewer,
        "reviewed_at": now,
        "updated": updated,
        "unchanged": unchanged,
        "by_relation_type": by_type,
    }


def review_relationships_by_filter(
    db,
    *,
    relation_types=None,
    current_status="candidate",
    decision="approved",
    reviewer,
    note="",
    allow_change_relations=False,
    limit=None,
):
    """Filter relationships by type/status and apply explicit, atomic review."""
    if decision not in {"approved", "rejected"}:
        raise ValueError("审核结论须为 approved 或 rejected。")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("审核人不能为空。")
    if current_status not in {"candidate", "approved", "rejected", None}:
        raise ValueError("原审核状态筛选无效。")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError("批量审核数量上限须为正整数。")
    if relation_types is None:
        target_types = sorted(RELATIONS if allow_change_relations else STRUCTURAL_RELATIONS)
    else:
        target_types = list(dict.fromkeys(relation_types))
        if not target_types or any(t not in RELATIONS for t in target_types):
            raise ValueError("不支持的关系类型。")
        if not allow_change_relations and any(t in CHANGE_RELATIONS for t in target_types):
            raise ValueError("修订/废止/解释/补充关系须显式开启变更边审验并提供核对说明。")
    placeholders = ",".join("?" for _ in target_types)
    sql = f"SELECT relationship_id FROM Relationship WHERE relation_type IN ({placeholders})"
    args = [*target_types]
    if current_status is not None:
        sql += " AND review_status=?"
        args.append(current_status)
    sql += " ORDER BY relationship_id"
    if limit is not None:
        sql += " LIMIT ?"
        args.append(limit)
    ids = [row[0] for row in db.execute(sql, args).fetchall()]
    if not ids:
        return {
            "decision": decision,
            "reviewed_by": reviewer.strip(),
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
            "updated": 0,
            "unchanged": 0,
            "by_relation_type": {},
        }
    return review_relationships(
        db,
        ids,
        decision=decision,
        reviewer=reviewer,
        note=note,
        allow_change_relations=allow_change_relations,
    )


def import_corpus(db, manifest_path, document_ids, originals_dir):
    """Import selected, already collected originals; collection is never legal approval."""
    manifest_path = Path(manifest_path).resolve()
    root, destination = manifest_path.parent, Path(originals_dir).resolve()
    stored_path(db, destination)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    if not document_ids or len(set(document_ids)) != len(document_ids):
        raise ValueError("须明确选择不重复的政策文档 ID。")
    if manifest.get('graph_preparation',{}).get('format')=='policy-corpus-v1':
        from src.policy_corpus import import_plan, prepare
        return import_plan(db,prepare(manifest_path,document_ids),originals_dir)
    documents = {r["id"]: r for r in manifest["documents"]}
    bundle = {"Policy": [], "Clause": []}
    created = []
    try:
        for document_id in document_ids:
            item = documents[document_id]
            raw_path, text_path = (root / item["raw_path"]).resolve(), (root / item["text_path"]).resolve()
            if not raw_path.is_relative_to(root) or not text_path.is_relative_to(root):
                raise ValueError("来源路径超出原文目录。")
            raw, text_bytes = raw_path.read_bytes(), text_path.read_bytes()
            if (hashlib.sha256(raw).hexdigest() != item["raw_sha256"]
                    or hashlib.sha256(text_bytes).hexdigest() != item["text_sha256"]):
                raise ValueError("原文或提取文本哈希不一致。")
            destination.mkdir(parents=True, exist_ok=True)
            retained = destination / (item["raw_sha256"] + raw_path.suffix.lower())
            if retained.exists():
                if retained.read_bytes() != raw:
                    raise ValueError("留存原件哈希冲突。")
            else:
                with retained.open("xb") as stream:
                    stream.write(raw)
                created.append(retained)
            pid = document_id + ":" + item["raw_sha256"][:16]
            bundle["Policy"].append({
                "policy_id": pid, "title": item["title"], "document_no": item.get("document_no"),
                "issuer": item.get("issuer") or "发布机关待核实", "tax_type": item.get("classification", "待分类"),
                "publish_date": item.get("publish_date"), "effective_from": item.get("version_effective_from"),
                "source_url": item["source_url"], "raw_file_path": stored_path(db, retained), "file_sha256": item["raw_sha256"],
                "version": item["raw_sha256"], "validity_status": "unverified"})
            matches = list(re.finditer(r"(?m)^((?:第[一二三四五六七八九十百零〇两\d]+条)|(?:[一二三四五六七八九十百]+、))[\s　]*", text_bytes.decode("utf-8-sig")))
            text = text_bytes.decode("utf-8-sig")
            if not matches:
                bundle["Clause"].append({"clause_id": pid + ":body", "policy_id": pid,
                                         "clause_label": "未分条正文", "sort_index": 0, "content": text,
                                         "source_location": item["text_path"] + ":L1", "version": item["text_sha256"],
                                         "extraction_status": "needs_review"})
                continue
            for index, match in enumerate(matches):
                label = match[1]
                content = text[match.start():matches[index + 1].start() if index + 1 < len(matches) else len(text)].strip()
                bundle["Clause"].append({"clause_id": pid + ":" + label, "policy_id": pid,
                                         "clause_label": label, "sort_index": index + 1, "content": content,
                                         "source_location": f'{item["text_path"]}:L{text[:match.start()].count(chr(10)) + 1}',
                                         "version": item["text_sha256"], "extraction_status": "parsed"})
        return import_bundle(db, bundle)
    except (OSError, ValueError, KeyError) as exc:
        for path in created:
            path.unlink()
        raise ValueError(str(exc)) from None


def sync_rules(db, rules):
    """Bridge existing executable rules by stable ID + version + exact content hash."""
    from src.rule_conversion import compile_rule
    rules = list(rules)
    selected = {}
    required = []
    for rule in rules:
        digest = fingerprint(asdict(rule))
        record_id = f"{rule.id}@{rule.version}:{digest[:16]}"
        selected[record_id] = rule.id
        required.extend([record_id, compile_rule(rule)['rule_id']])
    own_transaction = not db.in_transaction
    if own_transaction:
        db.execute('BEGIN')
    if all(db.execute('SELECT 1 FROM TaxRule WHERE rule_id=?', (key,)).fetchone() for key in required):
        return selected
    # Normal graph requests keep a read snapshot, without occupying Store's
    # process-wide writer lock while assembling the large public catalog.
    if own_transaction:
        db.rollback()
        db.execute("BEGIN IMMEDIATE")
    selected = {}
    for rule in rules:
        snapshot = asdict(rule)
        digest = fingerprint(snapshot)
        record_id = f"{rule.id}@{rule.version}:{digest[:16]}"
        selected[record_id] = rule.id
        if db.execute("SELECT 1 FROM TaxRule WHERE rule_id=?", (record_id,)).fetchone():
            from src.rule_conversion import install
            install(db, rule, record_id)
            continue
        db.execute("INSERT INTO TaxRule (rule_id,rule_code,version,fingerprint,name,tax_type,rule_type,"
                   "applicable_region,valid_from,valid_to,outcome_text,execution_json,notes) "
                   "VALUES (?,?,?,?,?,?,'risk_screen',?,?,?,?,?,?)",
                   (record_id, rule.id, rule.version, digest, rule.name, rule.tax_type, "CN",
                    rule.effective_from, rule.effective_to, rule.suggestion, canonical(snapshot),
                    "现有执行规则的版本快照；政策依据和法定适用性尚未完成图谱审核。"))
        for name in dict.fromkeys([*rule.inputs, *rule.evidence]):
            # Different definitions of a similarly named metric remain distinct.
            definition = {"name": name, "requirement": rule.inputs.get(name, "")}
            mid = "legacy:" + fingerprint(definition)[:24]
            db.execute("INSERT OR IGNORE INTO Metric (metric_id,metric_code,logical_code,name,value_type,definition) "
                       "VALUES (?,?,?,?,'decimal',?)", (mid, mid, name, name, definition["requirement"]))
            edge_id = fingerprint([record_id, mid])
            db.execute("INSERT INTO Relationship (relationship_id,from_type,from_id,relation_type,to_type,to_id) "
                       "VALUES (?,'TaxRule',?,'USES_METRIC','Metric',?)", (edge_id, record_id, mid))
        from src.rule_conversion import install
        install(db, rule, record_id)
    return selected


_STRUCTURAL_LINKS = {
    "Clause": (("policy_id", "Policy", "HAS_CLAUSE", True),),
    "Condition": (
        ("rule_id", "TaxRule", "HAS_CONDITION", True),
        ("left_metric_id", "Metric", "USES_METRIC", False),
        ("right_metric_id", "Metric", "USES_METRIC", False),
        ("source_clause_id", "Clause", "SOURCE_CLAUSE", True),
    ),
    "Exception": (
        ("rule_id", "TaxRule", "HAS_EXCEPTION", True),
        ("source_clause_id", "Clause", "SOURCE_CLAUSE", True),
    ),
}


def _adjacent_records(db, records):
    """Find one hop of typed records, including the graph's inferred FK links."""
    by_table = {table: [key for kind, key in records if kind == table] for table in KINDS}
    neighbors = set(records)
    for table, keys in by_table.items():
        if not keys:
            continue
        placeholders = ",".join("?" for _ in keys)
        for row in db.execute(
                f"SELECT from_type,from_id,to_type,to_id FROM Relationship "
                f"WHERE (from_type=? AND from_id IN ({placeholders})) "
                f"OR (to_type=? AND to_id IN ({placeholders}))", [table, *keys, table, *keys]):
            neighbors.update(((row["from_type"], row["from_id"]), (row["to_type"], row["to_id"])))
    for table, links in _STRUCTURAL_LINKS.items():
        key = IDS[table]
        fields = [(key, table), *((field, kind) for field, kind, *_ in links)]
        predicates, params = [], []
        for field, kind in fields:
            if by_table[kind]:
                predicates.append(f"{field} IN ({','.join('?' for _ in by_table[kind])})")
                params.extend(by_table[kind])
        if not predicates:
            continue
        columns = ",".join(field for field, _ in fields)
        for row in db.execute(f'SELECT {columns} FROM "{table}" WHERE {" OR ".join(predicates)}', params):
            source = (table, row[key])
            for field, kind, *_ in links:
                target = (kind, row[field])
                if row[field] and (source in records or target in records):
                    neighbors.update((source, target))
    return neighbors


def graph(db, selected=None, *, node_ids=None, focus_first=False, preview=False):
    """Public definitions only. Audit graphs continue using their frozen findings."""
    selected = selected or {}
    from src.models import Rule
    from src.rule_conversion import compile_rule
    converted={}
    for old in selected:
        snapshot=get(db,'TaxRule',old).get('execution_json')
        if snapshot:
            rid=compile_rule(Rule(**json.loads(snapshot)))['rule_id']
            if db.execute('SELECT 1 FROM TaxRule WHERE rule_id=?',(rid,)).fetchone():
                converted[old]=rid
    selected={**selected,**{rid:selected[old] for old,rid in converted.items()}}
    def rows(table):
        sql = f'SELECT * FROM "{table}"'
        if node_ids is None:
            return db.execute(sql + f' ORDER BY {IDS[table]}')
        prefix = table + ':'
        keys = {key[len(prefix):] for key in node_ids if key.startswith(prefix)}
        if table == 'TaxRule':
            keys.update(key for key, public_id in selected.items() if public_id in node_ids)
        if not keys:
            return []
        return db.execute(sql + f' WHERE {IDS[table]} IN ({",".join("?" for _ in keys)})'
                          + f' ORDER BY {IDS[table]}', list(keys))
    active_rules=set(converted.values())|{r['rule_id'] for r in db.execute('SELECT rule_id FROM TaxRule WHERE execution_json IS NULL AND conversion_json IS NULL')}
    active_metrics={r['to_id'] for r in db.execute("SELECT from_id,to_id FROM Relationship WHERE from_type='TaxRule' AND to_type='Metric' AND relation_type='USES_METRIC'") if r['from_id'] in active_rules}
    partial = False
    preview_records = None
    if focus_first:
        first = next((row['rule_id'] for row in db.execute(
            'SELECT rule_id, execution_json IS NOT NULL AS executable, conversion_json IS NOT NULL AS converted '
            'FROM TaxRule ORDER BY rule_id')
            if row['rule_id'] not in converted
            and not (row['converted'] and selected and row['rule_id'] not in selected)
            and not (row['executable'] and row['rule_id'] not in selected)), None)
        if first is not None:
            neighbors = _adjacent_records(db, {('TaxRule', first)})
            if preview and len(neighbors) <= 240:
                expanded = _adjacent_records(db, neighbors)
                if len(expanded) <= 240:
                    preview_records, neighbors = neighbors, expanded
            node_ids = {selected.get(key, f'{table}:{key}') if table == 'TaxRule'
                        else f'{table}:{key}' for table, key in neighbors}
            partial = True
    nodes, identifiers = [], {}
    policies = {}
    resolutions = None
    for table in KINDS:
        for source in rows(table):
            row = dict(source)
            record_id = row[IDS[table]]
            if table=='TaxRule' and record_id in converted:
                continue
            if table=='TaxRule' and row.get('conversion_json') and selected and record_id not in selected:
                continue
            if table=='Metric' and converted and row.get('metric_code','').startswith('legacy:'):
                continue
            if converted and table=='Metric' and row.get('source_schema') in {'BusinessMetric','RuleCalculation'} and record_id not in active_metrics:
                continue
            if converted and table in {'Condition','Exception'} and row['rule_id'] not in active_rules:
                continue
            if table == "TaxRule" and row.get("execution_json") and record_id not in selected:
                continue
            node = {**row, "id": selected.get(record_id, public_id(table, record_id)), "record_id": record_id,
                    "schema_type": table, "kind": KINDS[table],
                    "label": row.get("name") or row.get("title") or row.get("clause_label") or record_id}
            if table == "Policy":
                policies[record_id] = row
                node["references"] = [row["source_url"]]
                node["source"] = row["source_url"]
                node["review_status"] = "unverified" if row["validity_status"] == "unverified" else "source_recorded"
            if table == "Clause":
                from src.public_policy_package import citation_view, citation_resolutions
                if resolutions is None:
                    location = row.get('source_location') or {}
                    if isinstance(location, str):
                        try:
                            location = json.loads(location)
                        except json.JSONDecodeError:
                            location = {}
                    if isinstance(location, dict) and location.get('text_sha256'):
                        resolutions = citation_resolutions()
                policy_id = row['policy_id']
                if policy_id not in policies:
                    policies[policy_id] = get(db, 'Policy', policy_id)
                citation = citation_view(row, policies[policy_id], resolutions=resolutions)
                node['content'] = citation['text']
                node["requirement"] = citation['text']
                if citation.get('citation_corrections'):
                    node['citation_corrected'] = True
                node["source"] = row.get("source_location") or "待核实"
            if table == "Metric":
                node["requirement"] = row.get("definition") or "指标映射待配置"
            if table == "Condition":
                node["requirement"] = f'{row["left_metric_id"]} {row["operator"]} {row.get("right_literal") or row.get("right_metric_id")}'
                left = get(db, "Metric", row["left_metric_id"])
                node["label"] = f'{left["name"]} {row["operator"]} {row.get("right_literal") or row.get("right_metric_id")} {row.get("unit") or ""}'.strip()
                if left.get('source_schema') == 'PolicyInterpretation':
                    expression = json.loads(row['notes'])
                    node.update(label=expression['expression'].strip()[:120], requirement=expression['expression'],
                                scope='条款解释候选，须核对主体、条件及例外；尚未配置自动判断。')
            if table == 'TaxRule' and row['rule_type'] == 'policy_rule':
                local = row['applicable_region'].startswith('CN-')
                node.update(rule_level='provincial' if local else 'national',
                            region='广东省' if row['applicable_region']=='CN-GD' else row['applicable_region'],
                            category='政策条款', scope=row['outcome_text'])
            if table == "TaxRule" and row.get("execution_json"):
                snapshot = json.loads(row.pop("execution_json"))
                node.pop("execution_json", None)
                node.update(category=snapshot["category"], scope=snapshot["scope"],
                            rule_level=snapshot.get('rule_level','unspecified'), region=snapshot.get('region','').strip(),
                            suggestion=snapshot["suggestion"], references=snapshot["references"],
                            requirement=snapshot["threshold_basis"], legacy_references_unverified=True)
            if table=='TaxRule' and row.get('conversion_json'):
                snapshot=json.loads(row['conversion_json'])['source_rule']
                node.pop('conversion_json',None)
                node.update(category=snapshot['category'],scope=snapshot['scope'],suggestion=snapshot['suggestion'],
                            rule_level=snapshot.get('rule_level','unspecified'),region=snapshot.get('region','').strip(),
                            references=snapshot['references'],requirement=snapshot['threshold_basis'],computation_converted=True)
            identifiers[(table, record_id)] = node["id"]
            nodes.append(node)
    edges = []
    if node_ids is None:
        relations = db.execute("SELECT * FROM Relationship ORDER BY relationship_id")
    else:
        keys = {key for _, key in identifiers}
        placeholders = ','.join('?' for _ in keys)
        relations = db.execute(f'SELECT * FROM Relationship WHERE from_id IN ({placeholders}) '
                               f'AND to_id IN ({placeholders}) ORDER BY relationship_id',
                               [*keys, *keys]) if keys else []
    for item in relations:
        row = dict(item)
        source, target = identifiers.get((row["from_type"], row["from_id"])), identifiers.get((row["to_type"], row["to_id"]))
        if source and target:
            edges.append({**row, "source": source, "target": target, "label": RELATION_LABELS.get(row["relation_type"], "待核实关系"),
                          "schema_type": "Relationship"})
    # FK links are also traversable; they do not claim a reviewed legal derivation.
    seen = {(e["source"], e["target"], e["relation_type"]) for e in edges}
    def link(a_type, a, b_type, b, label):
        source, target = identifiers.get((a_type, a)), identifiers.get((b_type, b))
        if source and target and (source, target, label) not in seen:
            edges.append({"source": source, "target": target, "label": RELATION_LABELS[label], "relation_type": label, "structural": True})
            seen.add((source, target, label))
    for table, links in _STRUCTURAL_LINKS.items():
        for row in (db.execute(f'SELECT * FROM "{table}"') if node_ids is None else rows(table)):
            source = (table, row[IDS[table]])
            for field, kind, label, reverse in links:
                if not row[field]:
                    continue
                target = (kind, row[field])
                start, end = (target, source) if reverse else (source, target)
                link(*start, *end, label)
    result = {"schema_version": 1, "nodes": nodes, "edges": edges, "audit_id": None,
              "boundary": ""}
    if partial:
        result['partial'] = True
    if preview_records:
        result['preview_center'] = identifiers.get(('TaxRule', first))
        result['expandable_nodes'] = [public_id for record, public_id in identifiers.items()
                                      if record in preview_records]
    return result


def evaluate_rule(db, rule_id, facts, *, start, end, region, entities=()):
    """Preview only. Return a frozen evidence bundle, never a Finding or legal conclusion."""
    rule = get(db, "TaxRule", rule_id)
    result = {"rule_id": rule_id, "rule_code": rule.get("rule_code"), "version": rule["version"],
              "truth": conditions.UNKNOWN, "disposition": "needs_review", "reasons": [], "conditions": {}, "exceptions": {}}
    if rule["review_status"] != "approved" or not rule.get("reviewed_by") or not rule.get("reviewed_at"):
        result["reasons"].append("规则版本尚未审核。")
        return result
    try:
        validate_rule(db, rule_id, approval=True)
    except ValueError as exc:
        result["reasons"].append(str(exc))
        return result
    _dates({"effective_from": start, "effective_to": end})
    if not start or not end or not rule["valid_from"]:
        result["reasons"].append("所属期或规则生效日期未知。")
        return result
    if rule["valid_from"] > start or (rule["valid_to"] and end > rule["valid_to"]):
        result["reasons"].append("规则不能覆盖整个所属期，须按政策版本分段核对。")
        return result
    if not region or rule["applicable_region"] not in {"CN", region}:
        result["reasons"].append("适用地区未确认或不匹配。")
        return result
    clauses = set()
    relevant_edges = [dict(r) for r in db.execute(
        "SELECT * FROM Relationship WHERE (from_type='TaxRule' AND from_id=?) OR "
        "(to_type='TaxRule' AND to_id=?)", (rule_id, rule_id))]
    for edge in relevant_edges:
        if edge["review_status"] != "approved":
            result["reasons"].append("规则关联关系尚未审核。")
            return result
        if edge["relation_type"] == "APPLIES_TO" and edge["to_id"] not in entities:
            result["reasons"].append("适用主体概念尚未核实。")
            return result
        if (edge["effective_from"] and edge["effective_from"] > start) or (edge["effective_to"] and edge["effective_to"] < end):
            result["reasons"].append("关系有效期不能覆盖整个所属期。")
            return result
        if edge["evidence_clause_id"]:
            clauses.add(edge["evidence_clause_id"])
        if edge["from_type"] == "Clause":
            clauses.add(edge["from_id"])
    items = [dict(r) for r in db.execute('SELECT * FROM "Condition" WHERE rule_id=? ORDER BY condition_id', (rule_id,))]
    exceptions = [dict(r) for r in db.execute('SELECT * FROM "Exception" WHERE rule_id=? ORDER BY exception_id', (rule_id,))]
    clauses |= {r["source_clause_id"] for r in [*items, *exceptions] if r["source_clause_id"]}
    sources = []
    for cid in sorted(clauses):
        clause = get(db, "Clause", cid)
        policy = get(db, "Policy", clause["policy_id"])
        a, b = clause.get("effective_from") or policy["effective_from"], clause.get("effective_to") or policy["effective_to"]
        if (not a or a > start or (b and b < end)
                or (policy["validity_status"] in {"repealed", "expired", "partially_modified"} and not b)):
            result["reasons"].append("政策/条款效力不能覆盖所属期或终止日期待核实。")
            return result
        sources.append({"clause": clause, "policy": policy})
    definitions = {mid: get(db, "Metric", mid) for item in items
                   for mid in (item["left_metric_id"], item.get("right_metric_id")) if mid}
    values = {r["condition_id"]: conditions.compare(r, definitions, facts) for r in items}
    result["conditions"] = values
    result["truth"] = conditions.logic_value(json.loads(rule["condition_logic_json"]), values)
    if result["truth"] == conditions.UNKNOWN:
        result["reasons"].append("条件所需数据缺失、类型/单位不一致或来源待核实。")
    effects = []
    for item in exceptions:
        value = conditions.logic_value(json.loads(item["trigger_logic_json"]), values)
        result["exceptions"][item["exception_id"]] = value
        if value == conditions.UNKNOWN:
            effects.append("needs_review")
        elif value == conditions.TRUE:
            effects.append(item["effect"])
    if "needs_review" in effects or "adjust_outcome" in effects:
        result["truth"] = conditions.UNKNOWN
        result["disposition"] = "needs_review"
        result["reasons"].append("例外待核实或要求调整结果，保留人工复核。")
    elif "exclude" in effects:
        result["disposition"] = "excluded"
    elif result["truth"] != conditions.UNKNOWN:
        result["disposition"] = "condition_met" if result["truth"] == conditions.TRUE else "condition_not_met"
    snapshot = {"rule": rule, "conditions": items, "exceptions": exceptions, "metrics": definitions,
                "sources": sources, "relationships": relevant_edges,
                "facts": {key: facts.get(key) for key in definitions},
                "context": {"start": start, "end": end, "region": region, "entities": sorted(entities)}}
    result.update(snapshot=snapshot, snapshot_hash=fingerprint(snapshot))
    return result
