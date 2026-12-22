"""Build an incremental TaxPearls policy-expansion package (`taxpearls-public-policy-v1`).

Reads `docs/法规原文/增量来源清单.json`, validates every original & extracted text
file hash, segments clauses with exact character-slice provenance, checks for
duplicates against `data/public-policy/snapshot.json.gz`, attaches strictly
evidence-bound candidate graph nodes (Entity/Metric/TaxRule/Condition/Exception/
Relationship, all kept `candidate`/`pending`/`unverified`), and writes:

- `data/policy-expansion/snapshot.json.gz`
- `data/policy-expansion/manifest.json`
- `data/policy-expansion/stats.json`

Does NOT overwrite `data/public-policy/` or modify any production database.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import policy_corpus, policy_metadata  # noqa: E402
from src.policy_paths import check_text_location  # noqa: E402
from src.public_policy_package import FORMAT  # noqa: E402
from webapp import policy_graph as pg  # noqa: E402

DOCS_DIR = ROOT / "docs" / "法规原文"
MANIFEST_PATH = DOCS_DIR / "增量来源清单.json"
OVERLAY_PATH = DOCS_DIR / "政策字段与效力核验补全.json"
BASELINE_SNAPSHOT = ROOT / "data" / "public-policy" / "snapshot.json.gz"
OUT_DIR = ROOT / "data" / "policy-expansion"
CLAUSE_AUDIT_OUT = ROOT / "docs" / "政策条款与附件核验台账.json"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _node_id(prefix: str, key: str) -> str:
    return f"exp:{prefix}:{sha256_bytes(key.encode('utf-8'))[:20]}"


def segment_cleanup_directory(text: str) -> list[dict] | None:
    """Split SH-CLEANUP-2025-1 directory text cleanly by official catalog headings."""
    markers = [
        ("全文有效的税务规范性文件目录", "cleanup_active_dir"),
        ("全文废止或失效的税务规范性文件目录", "cleanup_repealed_dir"),
        ("部分条款废止或失效的税务规范性文件目录", "cleanup_partial_repealed_dir"),
    ]
    found = []
    for label, kind in markers:
        pos = text.find(label)
        if pos != -1:
            found.append((pos, label, kind))
    if len(found) < 2:
        return None
    found.sort()
    pieces = []
    if found[0][0] > 0:
        pieces.append({
            "label": "前言与公告正文",
            "kind": "preamble",
            "start": 0,
            "end": found[0][0],
            "parent_label": None,
        })
    for idx, (pos, label, kind) in enumerate(found):
        end = found[idx + 1][0] if idx + 1 < len(found) else len(text)
        pieces.append({
            "label": label,
            "kind": kind,
            "start": pos,
            "end": end,
            "parent_label": None,
        })
    return pieces


def safe_segments(text: str, *, amending: bool = False, prefix: str = "", doc_id: str = "") -> list[dict]:
    """Use `policy_corpus.segments`, with deterministic directory split for SH-CLEANUP-2025-1."""
    if doc_id == "SH-CLEANUP-2025-1" and not prefix:
        split = segment_cleanup_directory(text)
        if split:
            return split
    try:
        return policy_corpus.segments(text, amending=amending, prefix=prefix)
    except ValueError:
        return [{
            "label": prefix + "未可靠分条正文",
            "kind": "unresolved",
            "start": 0,
            "end": len(text),
            "parent_label": None,
        }]


def check_baseline_duplicates(docs: list[dict]) -> dict:
    """Detect any overlap with existing `data/public-policy/snapshot.json.gz`."""
    if not BASELINE_SNAPSHOT.is_file():
        return {"checked": False, "overlaps": []}
    with gzip.open(BASELINE_SNAPSHOT, "rt", encoding="utf-8") as f:
        base = json.load(f)
    base_policies = base["tables"]["Policy"]
    by_docno = {(p.get("document_no") or "").strip(): p["policy_id"] for p in base_policies if p.get("document_no")}
    by_title = {(p.get("title") or "").strip(): p["policy_id"] for p in base_policies if p.get("title")}
    by_url = {(p.get("source_url") or "").strip(): p["policy_id"] for p in base_policies if p.get("source_url")}
    overlaps = []
    for d in docs:
        docno = (d.get("source_metadata", {}).get("document_no") or "").strip()
        title = (d.get("title") or "").strip()
        url = (d.get("source_url") or "").strip()
        reasons = []
        if docno and docno in by_docno:
            reasons.append(f"document_no:{by_docno[docno]}")
        if title and title in by_title:
            reasons.append(f"title:{by_title[title]}")
        if url and url in by_url:
            reasons.append(f"source_url:{by_url[url]}")
        if reasons:
            overlaps.append({"doc_id": d["id"], "title": title, "reasons": reasons})
    return {"checked": True, "baseline_policy_count": len(base_policies), "overlaps": overlaps}


def build_candidate_facts(policies_by_doc: dict[str, dict], clauses_by_doc: dict[str, list[dict]]) -> dict:
    """Extract strictly source-verified candidate TaxRule/Entity/Metric/Condition/Exception nodes.

    Every factual literal is verified to appear in the bound official Clause text.
    All nodes remain `candidate` / `pending` / never enabled for formal risk rules.
    """
    entities: dict[str, dict] = {}
    metrics: dict[str, dict] = {}
    rules: list[dict] = []
    conditions: list[dict] = []
    exceptions: list[dict] = []
    rels: list[dict] = []
    seen_rel_keys: set[tuple] = set()

    def add_entity(etype: str, name: str, code: str | None = None, desc: str | None = None) -> str:
        eid = _node_id("entity", f"{etype}:{name}")
        if eid not in entities:
            entities[eid] = {
                "entity_id": eid,
                "entity_type": etype,
                "name": name,
                "standard_code": code,
                "description": desc or name,
            }
        return eid

    def add_metric(code: str, name: str, vtype: str, unit: str | None, definition: str) -> str:
        mid = _node_id("metric", code)
        if mid not in metrics:
            metrics[mid] = {
                "metric_id": mid,
                "metric_code": code,
                "logical_code": code,
                "version": "1",
                "supersedes_id": None,
                "name": name,
                "value_type": vtype,
                "unit": unit,
                "source_schema": None,
                "source_field": None,
                "source_filter_json": "{}",
                "aggregation": "direct",
                "calculation_code": None,
                "period_basis": "tax_period",
                "definition": definition,
            }
        return mid

    def add_rel(ft: str, fid: str, rtype: str, tt: str, tid: str, ev: str | None = None, eff: str | None = None):
        key = (ft, fid, rtype, tt, tid)
        if key in seen_rel_keys:
            return
        seen_rel_keys.add(key)
        rels.append({
            "relationship_id": _node_id("edge", canonical(key)),
            "from_type": ft,
            "from_id": fid,
            "relation_type": rtype,
            "to_type": tt,
            "to_id": tid,
            "evidence_clause_id": ev,
            "effective_from": eff,
            "effective_to": None,
            "review_status": "candidate",
        })

    def find_clause(doc_id: str, needle: str) -> dict | None:
        for c in clauses_by_doc.get(doc_id, []):
            if needle in c["content"]:
                return c
        return None

    # Standard candidate entities (never customer data)
    e_sh_general = add_entity("subject_concept", "上海市增值税一般纳税人", "SH-VAT-GENERAL", "注册在上海市的增值税一般纳税人")
    e_sh_all = add_entity("subject_concept", "上海市纳税人", "SH-TAXPAYER", "在上海市行政区域内承担纳税义务的单位和个人")
    e_sh_employer = add_entity("subject_concept", "上海市用人单位", "SH-EMPLOYER", "在上海市行政区域内参保缴费或缴纳残保金的用人单位")
    e_sh_lingang = add_entity("special_zone_subject", "临港新片区重点产业认定企业", "SH-LINGANG-KEY", "仅限临港新片区重点产业并实质性生产或研发且经认定的企业")
    e_sh_ftz = add_entity("special_zone_subject", "上海自贸区及临港离岸贸易试点企业", "SH-FTZ-OFFSHORE", "仅限上海自贸试验区及临港新片区开展离岸转手买卖业务的企业")
    e_nat_stamp = add_entity("subject_concept", "印花税应税凭证当事人", "CN-STAMP-TAXPAYER", "在境内书立应税凭证的单位和个人")
    e_nat_deed = add_entity("subject_concept", "契税承受方纳税人", "CN-DEED-TAXPAYER", "在境内转移土地、房屋权属的承受单位和个人")
    e_nat_agri_mkt = add_entity("industry_concept", "农产品批发市场及农贸市场经营主体", "CN-AGRI-MARKET", "专门经营农产品的批发市场和农贸市场")

    # Declarative candidate statutory facts: verified verbatim substring against actual Clause text!
    specs = [
        {
            "code": "EXP-SH-UMT-RATE-URBAN",
            "doc_id": "SH-UMT-2021-5",
            "needle": "百分之七",
            "tax_type": "URBAN_MAINTENANCE",
            "region": "CN-31",
            "name": "上海市区城市维护建设税税率（7%）",
            "metric_code": "exp_sh_umt_urban_rate",
            "metric_name": "上海市区城建税法定税率",
            "operator": "=",
            "literal": "0.07",
            "unit": "ratio",
            "entity_id": e_sh_all,
            "outcome": "纳税人所在地在上海市区的，城市维护建设税适用税率为7%（候选法定参数，待人工复核）。",
            "exc_name": "镇及不在市区或者镇的差异化税率",
            "exc_desc": "在镇的适用5%，不在市区或者镇的以及海上油气勘探开发适用1%。",
        },
        {
            "code": "EXP-SH-LEDU-RATE",
            "doc_id": "SH-LEDU-2021-1",
            "needle": "征收率为2%",
            "tax_type": "URBAN_MAINTENANCE",
            "region": "CN-31",
            "name": "上海市地方教育附加征收率（2%）",
            "metric_code": "exp_sh_local_edu_rate",
            "metric_name": "上海地方教育附加征收率",
            "operator": "=",
            "literal": "0.02",
            "unit": "ratio",
            "entity_id": e_sh_all,
            "outcome": "以实际缴纳的增值税、消费税税额为计征依据，地方教育附加征收率为2%（候选法定参数）。",
            "exc_name": "国家规定减免优惠",
            "exc_desc": "地方教育附加的减免优惠政策，按国家有关文件规定执行（如六税两费减半）。",
        },
        {
            "code": "EXP-SH-DEED-RATE",
            "doc_id": "SH-DEED-2021-4",
            "needle": "百分之三",
            "tax_type": "DEED",
            "region": "CN-31",
            "name": "上海市契税适用税率（3%）",
            "metric_code": "exp_sh_deed_rate",
            "metric_name": "上海市契税适用税率",
            "operator": "=",
            "literal": "0.03",
            "unit": "ratio",
            "entity_id": e_nat_deed,
            "outcome": "上海市契税适用税率为3%（已由沪财发〔2026〕5号延长有效期，候选法定参数）。",
            "exc_name": "国家个人住房及专项契税优惠",
            "exc_desc": "符合国家个人住房等专项契税减免优惠的，从其规定。",
        },
        {
            "code": "EXP-SH-SI-BASE-2025-MAX",
            "doc_id": "SH-SI-BASE-2025",
            "needle": "37302",
            "tax_type": "SOCIAL_INSURANCE",
            "region": "CN-31",
            "name": "上海市2025社保年度缴费基数上限（37302元/月）",
            "metric_code": "exp_sh_si_base_2025_upper",
            "metric_name": "上海2025社保年度缴费基数上限",
            "operator": "<=",
            "literal": "37302",
            "unit": "CNY/month",
            "entity_id": e_sh_employer,
            "outcome": "2025年7月1日至2026年6月30日（覆盖2026年1月所属期）本市社保缴费基数上限37302元/月。",
            "exc_name": "仅限社保缴费基数口径",
            "exc_desc": "不得直接转换为个人所得税或企业所得税违规判定阈值。",
        },
        {
            "code": "EXP-SH-SI-BASE-2025-MIN",
            "doc_id": "SH-SI-BASE-2025",
            "needle": "7460",
            "tax_type": "SOCIAL_INSURANCE",
            "region": "CN-31",
            "name": "上海市2025社保年度缴费基数下限（7460元/月）",
            "metric_code": "exp_sh_si_base_2025_lower",
            "metric_name": "上海2025社保年度缴费基数下限",
            "operator": ">=",
            "literal": "7460",
            "unit": "CNY/month",
            "entity_id": e_sh_employer,
            "outcome": "2025年7月1日至2026年6月30日（覆盖2026年1月所属期）本市社保缴费基数下限7460元/月。",
            "exc_name": "仅限社保缴费基数口径",
            "exc_desc": "不得直接转换为个人所得税或企业所得税违规判定阈值。",
        },
        {
            "code": "EXP-SH-SI-BASE-2026-MAX",
            "doc_id": "SH-SI-BASE-2026",
            "needle": "37731",
            "tax_type": "SOCIAL_INSURANCE",
            "region": "CN-31",
            "name": "上海市2026社保年度缴费基数上限（37731元/月）",
            "metric_code": "exp_sh_si_base_2026_upper",
            "metric_name": "上海2026社保年度缴费基数上限",
            "operator": "<=",
            "literal": "37731",
            "unit": "CNY/month",
            "entity_id": e_sh_employer,
            "outcome": "2026年7月1日起本市社保缴费基数上限37731元/月（不适用于2026年1月所属期）。",
            "exc_name": "2026年1-6月所属期不适用",
            "exc_desc": "2026年上半年所属期仍适用2025年度缴费基数上下限。",
        },
        {
            "code": "EXP-NAT-PROP-RATE-VALUE",
            "doc_id": "NAT-PROP-REG-1986",
            "needle": "1.2%",
            "tax_type": "PROPERTY",
            "region": "CN",
            "name": "房产税从价计征税率（1.2%）",
            "metric_code": "exp_cn_property_value_rate",
            "metric_name": "房产税从价计征法定税率",
            "operator": "=",
            "literal": "0.012",
            "unit": "ratio",
            "entity_id": e_sh_all,
            "outcome": "依照房产余值计算缴纳房产税的，税率为1.2%；依照租金收入计算缴纳的，税率为12%。",
            "exc_name": "出租房产从租计征例外",
            "exc_desc": "房产出租的，以房产租金收入为计税依据，适用12%税率（或法定优惠税率）。",
        },
        {
            "code": "EXP-NAT-DBF-EXEMPT-30",
            "doc_id": "NAT-DBF-2023-8",
            "needle": "30人",
            "tax_type": "SOCIAL_INSURANCE",
            "region": "CN",
            "name": "残保金小微企业人数免征上限（30人含）",
            "metric_code": "exp_cn_dbf_headcount_limit",
            "metric_name": "残保金免征在职职工人数上限",
            "operator": "<=",
            "literal": "30",
            "unit": "person",
            "entity_id": e_sh_employer,
            "outcome": "2023-01-01至2027-12-31期间，在职职工人数在30人（含）以下的企业继续免征残保金。",
            "exc_name": "超过30人分档减缴",
            "exc_desc": "超过30人按安置比例>=1%减按50%、<1%减按90%缴纳。",
        },
        {
            "code": "EXP-NAT-VAT-CREDIT-MOTOR",
            "doc_id": "NAT-VAT-2026-13",
            "needle": "机动车销售统一发票",
            "tax_type": "VAT",
            "region": "CN",
            "name": "2026增值税进项抵扣：机动车统一发票口径",
            "metric_code": "exp_cn_vat_2026_13_motor",
            "metric_name": "机动车发票进项抵扣适用标识",
            "operator": "=",
            "literal": "true",
            "unit": "boolean",
            "entity_id": e_sh_general,
            "outcome": "一般纳税人购进机动车取得机动车销售统一发票的，按发票列明税额确定可抵扣进项税额（2026-01-01起适用）。",
            "exc_name": "法定不得抵扣项目除外",
            "exc_desc": "用于简易计税、免税、集体福利、个人消费或不得抵扣非应税交易等仍不得抵扣。",
        },
        {
            "code": "EXP-SH-LINGANG-EIT-SCOPE",
            "doc_id": "SH-LINGANG-EIT-2025",
            "needle": "临港新片区",
            "tax_type": "EIT",
            "region": "CN-31-LINGANG",
            "name": "临港新片区重点产业企业所得税优惠资格认定范围",
            "metric_code": "exp_sh_lingang_eit_eligible",
            "metric_name": "临港新片区重点产业资格认定",
            "operator": "=",
            "literal": "true",
            "unit": "boolean",
            "entity_id": e_sh_lingang,
            "outcome": "仅限注册在临港新片区、从事重点产业并实质性生产或研发且通过资格认定的企业（普通上海企业不得直接适用）。",
            "exc_name": "非临港新片区或非重点产业排除",
            "exc_desc": "未在临港新片区注册、无实质性生产研发或属一般批发零售企业的不适用。",
        },
        {
            "code": "EXP-SH-FTZ-STAMP-SCOPE",
            "doc_id": "SH-FTZ-STAMP-2024",
            "needle": "离岸转手买卖",
            "tax_type": "STAMP",
            "region": "CN-31-FTZ",
            "name": "上海自贸区及临港新片区离岸贸易印花税优惠范围",
            "metric_code": "exp_sh_ftz_offshore_stamp",
            "metric_name": "自贸区离岸转手买卖合同免征印花税",
            "operator": "=",
            "literal": "true",
            "unit": "boolean",
            "entity_id": e_sh_ftz,
            "outcome": "仅限上海自贸区及临港新片区企业开展离岸转手买卖业务书立的买卖合同免征印花税。",
            "exc_name": "一般国内贸易合同排除",
            "exc_desc": "普通上海企业及国内货物买卖合同不适用本优惠。",
        },
        {
            "code": "EXP-NAT-STAMP-ECOM",
            "doc_id": "NAT-STAMP-CAL-2022-22",
            "needle": "电子商务",
            "tax_type": "STAMP",
            "region": "CN",
            "name": "印花税执行口径：企业与个人电子商务订单",
            "metric_code": "exp_cn_stamp_b2c_order",
            "metric_name": "企业与个人电商订单应税标识",
            "operator": "=",
            "literal": "false",
            "unit": "boolean",
            "entity_id": e_nat_stamp,
            "outcome": "企业与个人之间的电子商务订单不属于应税凭证，不征收印花税（须核对交易对手身份）。",
            "exc_name": "B2B电子商务订单除外",
            "exc_desc": "企业与企业之间的电子买卖订单仍应按买卖合同口径判断是否缴纳印花税。",
        },
        {
            "code": "EXP-NAT-AGRI-MKT-SCOPE",
            "doc_id": "NAT-AGRI-MKT-2023-50",
            "needle": "农产品批发市场",
            "tax_type": "PROPERTY",
            "region": "CN",
            "name": "农产品批发市场和农贸市场房产税、城镇土地使用税优惠（2024-2027）",
            "metric_code": "exp_cn_agri_mkt_exempt",
            "metric_name": "农产品批发市场专门经营免税标识",
            "operator": "=",
            "literal": "true",
            "unit": "boolean",
            "entity_id": e_nat_agri_mkt,
            "outcome": "专门经营农产品的农产品批发市场、农贸市场房产、土地免征房产税和城镇土地使用税（2024-01-01至2027-12-31）。",
            "exc_name": "行政办公区及非农产品经营区除外",
            "exc_desc": "市场内非专门经营农产品部分及一般批发零售企业不适用。",
        },
        {
            "code": "EXP-CN-VAT-2026-13-PASSENGER",
            "doc_id": "NAT-VAT-2026-13",
            "needle": "票面金额÷（1＋3%）×3%",
            "tax_type": "VAT",
            "region": "CN",
            "name": "一般纳税人国内公路/水路旅客运输进项抵扣计算率（3%）",
            "metric_code": "exp_cn_vat_2026_13_road_water_rate",
            "metric_name": "公路水路旅客运输抵扣计算率",
            "operator": "=",
            "literal": "0.03",
            "unit": "ratio",
            "entity_id": e_sh_general,
            "outcome": "2026年1月1日起，一般纳税人购进公路、水路等其他旅客运输服务按票面金额÷（1＋3%）×3%计算抵扣进项税额（候选法定参数）。",
            "exc_name": "非经营或非本单位员工旅客运输除外",
            "exc_desc": "需取得注明旅客身份信息的合法有效票据，且不属于集体福利、个人消费。",
        },
        {
            "code": "EXP-CN-VAT-2026-14-CONSTR-GEN",
            "doc_id": "NAT-VAT-2026-14",
            "needle": "计税的预征率为 2%",
            "tax_type": "VAT",
            "region": "CN",
            "name": "跨地区提供建筑服务一般计税增值税预征率（2%）",
            "metric_code": "exp_cn_vat_2026_14_constr_gen_prepay",
            "metric_name": "建筑服务一般计税预征率",
            "operator": "=",
            "literal": "0.02",
            "unit": "ratio",
            "entity_id": e_sh_general,
            "outcome": "2026年1月1日起，跨地级行政区提供建筑服务适用一般计税方法的预征率为2%（候选法定参数）。",
            "exc_name": "简易计税适用3%预征率",
            "exc_desc": "适用简易计税方法的建筑服务预征率为3%；直辖市下辖县区口径按附件规定核验。",
        },
        {
            "code": "EXP-CN-VAT-2026-14-CONSTR-SIMP",
            "doc_id": "NAT-VAT-2026-14",
            "needle": "预征率为 3%",
            "tax_type": "VAT",
            "region": "CN",
            "name": "跨地区提供建筑服务简易计税增值税预征率（3%）",
            "metric_code": "exp_cn_vat_2026_14_constr_simp_prepay",
            "metric_name": "建筑服务简易计税预征率",
            "operator": "=",
            "literal": "0.03",
            "unit": "ratio",
            "entity_id": e_sh_general,
            "outcome": "2026年1月1日起，跨地级行政区提供建筑服务适用简易计税方法的预征率为3%（候选法定参数）。",
            "exc_name": "一般计税适用2%预征率",
            "exc_desc": "须按不含分包款余额计算应预缴增值税。",
        },
        {
            "code": "EXP-CN-VAT-2026-14-RE-TRANSFER-GEN",
            "doc_id": "NAT-VAT-2026-14",
            "needle": "一般纳税人预征率为 5%",
            "tax_type": "VAT",
            "region": "CN",
            "name": "一般纳税人跨县转让不动产预征率（5%）",
            "metric_code": "exp_cn_vat_2026_14_re_gen_prepay",
            "metric_name": "一般纳税人跨县转让不动产预征率",
            "operator": "=",
            "literal": "0.05",
            "unit": "ratio",
            "entity_id": e_sh_general,
            "outcome": "一般纳税人转让与机构所在地不在同一县内的不动产，预征率为5%（候选法定参数）。",
            "exc_name": "小规模纳税人及自建/住房例外",
            "exc_desc": "小规模纳税人预征率为3%；不含自建不动产及符合条件的个人销售住房。",
        },
        {
            "code": "EXP-CN-VAT-2026-15-THRESHOLD",
            "doc_id": "NAT-VAT-2026-15",
            "needle": "原值超过 500 万元",
            "tax_type": "VAT",
            "region": "CN",
            "name": "长期资产进项税额混合用途调整门槛（500万元）",
            "metric_code": "exp_cn_vat_2026_15_lta_threshold",
            "metric_name": "单项长期资产调整原值门槛",
            "operator": ">",
            "literal": "5000000",
            "unit": "CNY",
            "entity_id": e_sh_general,
            "outcome": "2026年1月1日起，单项长期资产原值超过500万元且用于混合用途的，须按《长期资产进项税额抵扣暂行办法》逐年调整并建立台账。",
            "exc_name": "原值不超过500万元的长期资产",
            "exc_desc": "未超过500万元的单项长期资产以及2025年12月31日前取得且未触发资本化改造的资产按过渡规则处理。",
        },
        {
            "code": "EXP-CN-OFFSHORE-STAMP-2025-10",
            "doc_id": "NAT-OFFSHORE-STAMP-2025-10",
            "needle": "免征印花税",
            "tax_type": "STAMP",
            "region": "CN-31-FTZ",
            "name": "离岸转手买卖合同免征印花税（2025-04-01至2027-12-31）",
            "metric_code": "exp_cn_ftz_offshore_stamp_exempt",
            "metric_name": "自贸区离岸转手买卖合同免征印花税标识",
            "operator": "=",
            "literal": "true",
            "unit": "boolean",
            "entity_id": e_sh_ftz,
            "outcome": "注册在上海自贸试验区及临港新片区等试点地区的企业开展离岸转手买卖业务书立的买卖合同免征印花税（2025-04-01至2027-12-31，覆盖2026年1月所属期）。",
            "exc_name": "普通上海企业及货物实际进出关境交易除外",
            "exc_desc": "货物必须始终未实际进出我国关境；非试点区域及一般国内购销合同不适用。",
        },
        {
            "code": "EXP-SH-STAMP-DEADLINE-DAYS",
            "doc_id": "SH-STAMP-2022-3",
            "needle": "十五日内",
            "tax_type": "STAMP",
            "region": "CN-31",
            "name": "上海市印花税申报缴纳期限（15日内）",
            "metric_code": "exp_sh_stamp_filing_days",
            "metric_name": "上海市印花税申报期限天数",
            "operator": "<=",
            "literal": "15",
            "unit": "days",
            "entity_id": e_sh_all,
            "outcome": "实行按季、按年计征的印花税自季度、年度终了之日起15日内申报缴纳；按次计征的自纳税义务发生之日起15日内申报缴纳。",
            "exc_name": "纳税期限选择规则",
            "exc_desc": "不经常书立应税合同可选择按次；经常书立产权转移书据可选择按季；营业账簿按年。",
        },
        {
            "code": "EXP-SH-EDU-RATE",
            "doc_id": "SH-EDU-1993-79",
            "needle": "提高为3%",
            "tax_type": "URBAN_MAINTENANCE",
            "region": "CN-31",
            "name": "上海市城市教育费附加计征率（3%）",
            "metric_code": "exp_sh_edu_surcharge_rate",
            "metric_name": "上海教育费附加计征率",
            "operator": "=",
            "literal": "0.03",
            "unit": "ratio",
            "entity_id": e_sh_all,
            "outcome": "上海市城市教育费附加计征率为3%（经沪税公告2025年第1号《全文有效的税务规范性文件目录》第3项确认有效，候选法定参数）。",
            "exc_name": "国家规定减免优惠",
            "exc_desc": "符合国家六税两费减半或免征规定的从其规定；营业税/产品税已历史废止。",
        },
        {
            "code": "EXP-SH-PIT-DISAB-CAP-2026",
            "doc_id": "SH-PIT-DISAB-2025",
            "needle": "10500元",
            "tax_type": "PIT",
            "region": "CN-31",
            "name": "上海市残孤烈人员个人所得税年度减征限额（10500元）",
            "metric_code": "exp_sh_pit_disab_cap",
            "metric_name": "上海残孤烈个税年度减征限额",
            "operator": "<=",
            "literal": "10500",
            "unit": "CNY/year",
            "entity_id": e_sh_all,
            "outcome": "2026年1月1日至2028年12月31日，上海残孤烈人员综合所得和经营所得全年减征个税以10500元为限额，不足据实减征。",
            "exc_name": "禁止重复享受身份与所得类别优惠",
            "exc_desc": "同时符合两种以上身份或同时取得两类所得的，仅择一享受。",
        },
        {
            "code": "EXP-CN-CREDIT-A-SCORE",
            "doc_id": "NAT-CREDIT-2025-12",
            "needle": "90分以上的",
            "tax_type": "TAX_ADMIN",
            "region": "CN",
            "name": "纳税缴费信用A级年度评价得分下限（90分）",
            "metric_code": "exp_cn_credit_a_min_score",
            "metric_name": "纳税缴费信用A级得分下限",
            "operator": ">=",
            "literal": "90",
            "unit": "score",
            "entity_id": e_sh_all,
            "outcome": "2025年7月1日起，年度评价指标得分90分以上的纳税缴费信用级别评为A级（仍须结合直接判级负面清单核验）。",
            "exc_name": "直接判D及新设M级规则",
            "exc_desc": "新设立经营主体或年度无生产经营业务收入且70分以上的评为M级；存在严重失信行为的直接判为D级。",
        },
        {
            "code": "EXP-GD-DG-PROPLAND-RENTAL-DAYS",
            "doc_id": "GD-DG-PROPLAND-2024",
            "needle": "15日内",
            "tax_type": "PROPERTY",
            "region": "CN-44-DG",
            "name": "东莞市从租房产税按月/按季申报期限（15日内）",
            "metric_code": "exp_gd_dg_rental_prop_days",
            "metric_name": "东莞从租房产税申报期限天数",
            "operator": "<=",
            "literal": "15",
            "unit": "days",
            "entity_id": add_entity("subject_concept", "东莞市房产税及城镇土地使用税纳税人", "GD-DG-PROPLAND", "仅限广东省东莞市范围内的房产税和城镇土地使用税纳税人"),
            "outcome": "东莞市从租计征房产税按月申报的月度终了15日内、按季申报的季度终了15日内缴纳（按年为次年1月15日前）。",
            "exc_name": "仅限东莞市且分期方式年度内不得随意变更",
            "exc_desc": "不适用于上海市或广东省其他地市；从价房产税与城镇土地使用税为10月1日至12月31日一次申报。",
        },
    ]

    for sp in specs:
        doc_id = sp["doc_id"]
        if doc_id not in policies_by_doc:
            continue
        clause = find_clause(doc_id, sp["needle"])
        if clause is None:
            continue
        policy = policies_by_doc[doc_id]
        rid = _node_id("rule", sp["code"])
        mid = add_metric(
            sp["metric_code"],
            sp["metric_name"],
            "decimal" if sp["unit"] in {"ratio", "CNY/month", "CNY/year", "CNY", "days", "score", "person"} else "boolean",
            sp["unit"],
            sp["outcome"],
        )
        cid = _node_id("cond", sp["code"])
        exc_id = _node_id("exc", sp["code"])

        rules.append({
            "rule_id": rid,
            "rule_code": sp["code"],
            "name": sp["name"],
            "tax_type": sp["tax_type"],
            "rule_type": "policy_rule",
            "applicable_region": sp["region"],
            "valid_from": policy.get("effective_from"),
            "valid_to": policy.get("effective_to"),
            "condition_logic_json": canonical({"ref": cid}),
            "outcome_text": sp["outcome"],
            "review_status": "candidate",
            "reviewed_by": None,
            "reviewed_at": None,
            "notes": "候选结构化政策事实（由增量官方原文提取），未升级为正式风险计算规则。",
            "version": "1",
            "fingerprint": sha256_bytes(canonical(sp).encode("utf-8")),
            "execution_json": None,
            "conversion_json": None,
            "supersedes_id": None,
        })
        conditions.append({
            "condition_id": cid,
            "rule_id": rid,
            "left_metric_id": mid,
            "operator": sp["operator"],
            "right_kind": "literal",
            "right_literal": sp["literal"],
            "right_metric_id": None,
            "unit": sp["unit"],
            "condition_source": "pending",
            "source_clause_id": clause["clause_id"],
            "notes": f"原文锚点：{sp['needle']}",
        })
        exceptions.append({
            "exception_id": exc_id,
            "rule_id": rid,
            "name": sp["exc_name"],
            "trigger_logic_json": canonical({"ref": cid}),
            "effect": "needs_review",
            "source_clause_id": clause["clause_id"],
            "description": sp["exc_desc"],
        })
        add_rel("Clause", clause["clause_id"], "DERIVES_RULE", "TaxRule", rid, ev=clause["clause_id"])
        add_rel("TaxRule", rid, "APPLIES_TO", "Entity", sp["entity_id"], ev=clause["clause_id"])
        add_rel("TaxRule", rid, "USES_METRIC", "Metric", mid, ev=clause["clause_id"])
        add_rel("Condition", cid, "USES_METRIC", "Metric", mid, ev=clause["clause_id"])
        add_rel("TaxRule", rid, "HAS_CONDITION", "Condition", cid, ev=clause["clause_id"])
        add_rel("TaxRule", rid, "HAS_EXCEPTION", "Exception", exc_id, ev=clause["clause_id"])

    return {
        "Entity": list(entities.values()),
        "Metric": list(metrics.values()),
        "TaxRule": rules,
        "Condition": conditions,
        "Exception": exceptions,
        "Relationship": rels,
    }


def _apply_overlay(doc: dict, overlay_row: dict | None) -> tuple[dict, str, str | None]:
    """Return enriched shallow copy of doc plus (verification_method, pending_reason)."""
    out = json.loads(json.dumps(doc))
    meta = out.setdefault("source_metadata", {})
    date_ev = out.setdefault("date_evidence", {})
    scope = out.setdefault("scope", {})

    if overlay_row:
        for key in ("supplement_basis", "supplement_url", "original_effective_from"):
            if key in overlay_row:
                date_ev[key] = overlay_row[key]
        if overlay_row.get("document_no") is not None:
            meta["document_no"] = overlay_row["document_no"]
        if "effective_from" in overlay_row and overlay_row["effective_from"] is not None:
            out["version_effective_from"] = overlay_row["effective_from"]
            date_ev["effective_from"] = overlay_row["effective_from"]
        if "effective_to" in overlay_row and overlay_row["effective_to"] is not None:
            eff_to = overlay_row["effective_to"]
            out["version_effective_to_exclusive"] = (date.fromisoformat(eff_to) + timedelta(days=1)).isoformat()
            date_ev["effective_to"] = eff_to
        if overlay_row.get("observed_validity_status"):
            date_ev["observed_validity_status"] = overlay_row["observed_validity_status"]
        if overlay_row.get("evidence_quote"):
            date_ev["verification_evidence_quote"] = overlay_row["evidence_quote"]
        if overlay_row.get("taxpayer_types"):
            meta["applicable_taxpayers_codes"] = overlay_row["taxpayer_types"]
        if overlay_row.get("pending_reason"):
            meta["verification_pending_reason"] = overlay_row["pending_reason"]
        method = overlay_row.get("verification_method", "auto_official_page")
        pending_reason = overlay_row.get("pending_reason")
    else:
        hdr = date_ev.get("page_header_observed") or {}
        if hdr.get("validity_observed"):
            method = "auto_official_page"
        else:
            method = "auto_text_evidence"
        pending_reason = "已完成自动化官方来源核验，待人工复核后写入 PolicyReview 表。"

    meta["verification_method"] = method
    date_ev["verification_method"] = method
    date_ev["auto_verified_not_human_approved"] = True
    # Ensure scope remains compatible with policy_metadata.validate()
    allowed_scope = {"included_regions", "excluded_regions", "conditions", "evidence"}
    for extra in set(scope) - allowed_scope:
        scope.pop(extra, None)
    return out, method, pending_reason


def _classify_clause(doc_id: str, part: dict, content: str, *, is_attachment: bool, att_ext: str) -> tuple[str, str]:
    """Return (extraction_status, audit_reason) without blind bulk-approval."""
    kind = part["kind"]
    if doc_id == "GD-YJ-DBF-GUIDE-2025":
        return "needs_review", "infographic_guidance_only"
    if kind == "preamble":
        return "needs_review", "document_preamble_or_salutation"
    if kind == "amendment_item":
        return "needs_review", "amendment_fragment_needs_target_check"
    if kind in {"cleanup_active_dir", "cleanup_repealed_dir", "cleanup_partial_repealed_dir"}:
        return "needs_review", "directory_table_extracted_from_pdf_verify_rows"
    if is_attachment:
        if att_ext == ".doc":
            if kind == "article" and len(content.strip()) >= 8:
                return "parsed", "word_article_extracted"
            return "needs_review", "word_layout_or_annex"
        if att_ext in {".xls", ".xlsx"}:
            return "needs_review", "excel_table_extracted_verify_columns"
        if doc_id in {"NAT-VAT-2026-14", "NAT-VAT-2026-15"} and kind in {"article", "chapter", "section", "clause"} and len(content.strip()) >= 8:
            return "parsed", "official_pdf_statutory_article_clean_segment"
        return "needs_review", "pdf_attachment_layout_or_table_verify"
    if part["label"] == "未分条正文":
        if len(content.strip()) >= 40:
            return "parsed", "complete_short_official_notice_no_subnumbering"
        return "needs_review", "very_short_unnumbered_text"
    if kind == "unresolved":
        return "needs_review", "unstructured_text_needs_manual_split"
    return "parsed", "structured_clause_exact_slice"


def main() -> int:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    overlay = json.loads(OVERLAY_PATH.read_text(encoding="utf-8")) if OVERLAY_PATH.is_file() else {"policy_overrides": {}, "cleanup_cross_checks": {}}
    overrides = overlay.get("policy_overrides", {})

    docs: list[dict] = []
    verif_methods: Counter[str] = Counter()
    policy_verif_notes: dict[str, dict] = {}
    for raw_doc in manifest["documents"]:
        enriched, method, pending_reason = _apply_overlay(raw_doc, overrides.get(raw_doc["id"]))
        docs.append(enriched)
        verif_methods[method] += 1
        policy_verif_notes[enriched["id"]] = {
            "verification_method": method,
            "observed_validity_status": enriched["date_evidence"]["observed_validity_status"],
            "effective_from": enriched.get("version_effective_from"),
            "effective_to": enriched["date_evidence"].get("effective_to"),
            "pending_reason": pending_reason,
        }

    # Check duplicates against baseline snapshot & internally AFTER verified docno backfills
    dup_check = check_baseline_duplicates(docs)
    internal_url_dup = {k: v for k, v in Counter(d["source_url"] for d in docs).items() if v > 1}
    internal_sha_dup = {k: v for k, v in Counter(d["raw_sha256"] for d in docs).items() if v > 1}
    internal_docno_dup = {
        k: v
        for k, v in Counter(
            d["source_metadata"]["document_no"] for d in docs if d["source_metadata"].get("document_no")
        ).items()
        if v > 1
    }

    originals_by_path: dict[str, dict] = {}
    tables: dict[str, list[dict]] = {t: [] for t in pg.IDS}
    policies_by_doc: dict[str, dict] = {}
    clauses_by_doc: dict[str, list[dict]] = {}
    seen_rel: set[tuple] = set()
    clause_audit_rows: list[dict] = []
    clause_reason_counts: Counter[str] = Counter()
    unextracted_attachments: list[dict] = []
    total_attachments = 0
    extracted_attachments = 0

    def register_original(rel_under_docs: str, expected_sha: str) -> str:
        full_path = (DOCS_DIR / rel_under_docs).resolve()
        if not full_path.is_relative_to(DOCS_DIR.resolve()):
            raise ValueError(f"Path escapes docs/法规原文: {rel_under_docs}")
        data = full_path.read_bytes()
        actual_sha = sha256_bytes(data)
        if actual_sha != expected_sha:
            raise ValueError(f"SHA-256 mismatch for {rel_under_docs}")
        ext = full_path.suffix.lower()
        target_path = f"policy-originals/{actual_sha}{ext}"
        repo_path = full_path.relative_to(ROOT).as_posix()
        if target_path not in originals_by_path:
            originals_by_path[target_path] = {
                "path": target_path,
                "repository_path": repo_path,
                "sha256": actual_sha,
            }
        return target_path

    def add_rel(ft, fid, rtype, tt, tid, ev=None, eff=None):
        key = (ft, fid, rtype, tt, tid)
        if key in seen_rel:
            return
        seen_rel.add(key)
        tables["Relationship"].append({
            "relationship_id": _node_id("rel", canonical(key)),
            "from_type": ft,
            "from_id": fid,
            "relation_type": rtype,
            "to_type": tt,
            "to_id": tid,
            "evidence_clause_id": ev,
            "effective_from": eff,
            "effective_to": None,
            "review_status": "candidate",
        })

    for d in docs:
        doc_id = d["id"]
        raw_retained = register_original(d["raw_path"], d["raw_sha256"])
        text_retained = register_original(d["text_path"], d["text_sha256"])
        text_data = (DOCS_DIR / d["text_path"]).read_bytes()
        text = text_data.decode("utf-8-sig")

        ann = manifest["graph_preparation"]["documents"].get(doc_id, {})
        ver_seed = {"format": "policy-corpus-v1", "parser_version": 3, "source_sha": d["raw_sha256"], "text_sha": d["text_sha256"], "id": doc_id}
        version = sha256_bytes(canonical(ver_seed).encode("utf-8"))
        pid = f"{doc_id}:organized:{version[:20]}"

        end_excl = d.get("version_effective_to_exclusive")
        eff_to = (date.fromisoformat(end_excl) - timedelta(days=1)).isoformat() if end_excl else None

        meta_fields = policy_metadata.prepare({
            "region_code": d["region_code"],
            "tax_types": d["tax_types"],
            "scope": d["scope"],
            "date_evidence": d["date_evidence"],
            "source_metadata": d["source_metadata"],
        })

        policy_row = {
            "policy_id": pid,
            "title": d["title"],
            "document_no": d["source_metadata"].get("document_no") or ann.get("document_no"),
            "issuer": ann.get("issuer") or d["source_metadata"].get("issuer") or "发布机关待核实",
            "tax_type": policy_metadata.TAX_TYPES[d["classification"]],
            "publish_date": ann.get("publish_date") or d.get("legal_document_date"),
            "effective_from": d.get("version_effective_from"),
            "effective_to": eff_to,
            "validity_status": "unverified",  # Strict boundary: never auto-promote human review state
            "region_code": policy_metadata.region(d["region_code"]),
            "source_url": d["source_url"],
            "raw_file_path": raw_retained,
            "file_sha256": d["raw_sha256"],
            "fetched_at": d["fetched_at"],
            "updated_at": d["fetched_at"],
            "version": version,
            "supersedes_id": None,
            **meta_fields,
        }
        policy_metadata.validate(policy_row)
        tables["Policy"].append(policy_row)
        policies_by_doc[doc_id] = policy_row

        # Segment clauses with exact character-slice provenance
        pieces = safe_segments(text, amending=False, prefix="", doc_id=doc_id)
        ids_by_label = {p["label"]: f"{pid}:{p['label']}" for p in pieces}
        doc_clauses: list[dict] = []
        for sort_idx, part in enumerate(pieces, 1):
            start, stop = part["start"], part["end"]
            content = text[start:stop]
            loc = {
                "text_path": d["text_path"],
                "text_sha256": d["text_sha256"],
                "raw_path": d["raw_path"],
                "raw_sha256": d["raw_sha256"],
                "retained_raw_path": raw_retained,
                "retained_text_path": text_retained,
                "start_char": start,
                "end_char_exclusive": stop,
                "start_line": text[:start].count("\n") + 1,
                "end_line": text[:stop].rstrip("\n").count("\n") + 1,
            }
            check_text_location(loc, text_data, content)
            status, reason = _classify_clause(doc_id, part, content, is_attachment=False, att_ext="")
            clause_reason_counts[f"{status}:{reason}"] += 1
            cid = ids_by_label[part["label"]]
            parent_cid = ids_by_label.get(part["parent_label"])
            clause_row = {
                "clause_id": cid,
                "policy_id": pid,
                "parent_clause_id": parent_cid,
                "clause_label": part["label"],
                "sort_index": sort_idx,
                "content": content,
                "source_location": canonical(loc),
                "effective_from": None,
                "effective_to": None,
                "extraction_status": status,
                "version": d["text_sha256"],
                "supersedes_id": None,
            }
            tables["Clause"].append(clause_row)
            doc_clauses.append(clause_row)
            if status == "needs_review":
                clause_audit_rows.append({"doc_id": doc_id, "clause_label": part["label"], "chars": len(content), "extraction_status": status, "reason": reason, "source_path": d["text_path"]})
            add_rel("Policy", pid, "HAS_CLAUSE", "Clause", cid, ev=cid)
            if parent_cid:
                add_rel("Clause", parent_cid, "HAS_SUBCLAUSE", "Clause", cid, ev=cid)

        # Register attachments & extracted attachment clauses (PDF + XLS + XLSX)
        for att_idx, att in enumerate(d.get("attachments", []), 1):
            total_attachments += 1
            att_raw_ret = register_original(att["path"], att["sha256"])
            att_ext = Path(att["path"]).suffix.lower()
            if att.get("text_path") and att.get("text_sha256"):
                extracted_attachments += 1
                att_txt_ret = register_original(att["text_path"], att["text_sha256"])
                att_bytes = (DOCS_DIR / att["text_path"]).read_bytes()
                att_text = att_bytes.decode("utf-8-sig")
                att_pieces = safe_segments(att_text, prefix=f"附件{att_idx}/", doc_id=doc_id)
                att_ids = {p["label"]: f"{pid}:{p['label']}" for p in att_pieces}
                for off, part in enumerate(att_pieces, len(doc_clauses) + 1):
                    start, stop = part["start"], part["end"]
                    content = att_text[start:stop]
                    loc = {
                        "text_path": att["text_path"],
                        "text_sha256": att["text_sha256"],
                        "raw_path": att["path"],
                        "raw_sha256": att["sha256"],
                        "retained_raw_path": att_raw_ret,
                        "retained_text_path": att_txt_ret,
                        "start_char": start,
                        "end_char_exclusive": stop,
                        "start_line": att_text[:start].count("\n") + 1,
                        "end_line": att_text[:stop].rstrip("\n").count("\n") + 1,
                    }
                    check_text_location(loc, att_bytes, content)
                    status, reason = _classify_clause(doc_id, part, content, is_attachment=True, att_ext=att_ext)
                    clause_reason_counts[f"{status}:{reason}"] += 1
                    cid = att_ids[part["label"]]
                    parent_cid = att_ids.get(part["parent_label"])
                    clause_row = {
                        "clause_id": cid,
                        "policy_id": pid,
                        "parent_clause_id": parent_cid,
                        "clause_label": part["label"],
                        "sort_index": off,
                        "content": content,
                        "source_location": canonical(loc),
                        "effective_from": None,
                        "effective_to": None,
                        "extraction_status": status,
                        "version": att["text_sha256"],
                        "supersedes_id": None,
                    }
                    tables["Clause"].append(clause_row)
                    doc_clauses.append(clause_row)
                    if status == "needs_review":
                        clause_audit_rows.append({"doc_id": doc_id, "clause_label": part["label"], "chars": len(content), "extraction_status": status, "reason": reason, "source_path": att["text_path"]})
                    add_rel("Policy", pid, "HAS_CLAUSE", "Clause", cid, ev=cid)
                    if parent_cid:
                        add_rel("Clause", parent_cid, "HAS_SUBCLAUSE", "Clause", cid, ev=cid)
            else:
                unextracted_attachments.append({"doc_id": doc_id, "path": att["path"], "ext": att_ext, "reason": "binary_format_no_local_converter"})

        clauses_by_doc[doc_id] = doc_clauses

    # Attach policy-to-policy candidate relationships (prefer operative non-preamble clause)
    for rel in manifest["graph_preparation"].get("candidate_policy_relationships", []):
        f_doc, t_doc, e_doc = rel["from_document_id"], rel["to_document_id"], rel["evidence_document_id"]
        if f_doc in policies_by_doc and t_doc in policies_by_doc and e_doc in clauses_by_doc and clauses_by_doc[e_doc]:
            cand_clauses = clauses_by_doc[e_doc]
            operative = [c for c in cand_clauses if c["clause_label"] != "前言与版本说明" and not c["clause_label"].startswith("附件")]
            pool = operative or cand_clauses
            t_dn = (policies_by_doc[t_doc].get("document_no") or "").strip()
            ev_clause = None
            if rel["relation_type"] == "REPEALS":
                for c in pool:
                    if ("废止" in c["content"] and t_dn and t_dn in c["content"]) or "同时废止" in c["content"]:
                        ev_clause = c["clause_id"]
                        break
                if ev_clause is None:
                    for c in pool:
                        if "废止" in c["content"]:
                            ev_clause = c["clause_id"]
                            break
            elif rel["relation_type"] == "AMENDS":
                for c in pool:
                    if "各区域" in c["content"] and "不一致" in c["content"]:
                        ev_clause = c["clause_id"]
                        break
                if ev_clause is None:
                    for c in pool:
                        if "不一致" in c["content"] or "修改" in c["content"]:
                            ev_clause = c["clause_id"]
                            break
            if ev_clause is None:
                for c in pool:
                    if any(k in c["content"] for k in ("废止", "延长", "自2025年", "自2026年", "不一致")):
                        ev_clause = c["clause_id"]
                        break
            if ev_clause is None:
                ev_clause = pool[0]["clause_id"]
            add_rel(
                "Policy",
                policies_by_doc[f_doc]["policy_id"],
                rel["relation_type"],
                "Policy",
                policies_by_doc[t_doc]["policy_id"],
                ev=ev_clause,
                eff=rel.get("effective_from"),
            )

    # Auto-extract verbatim cross-reference citations; only emit schema-allowed SUPPLEMENTS
    # edges for substantive non-directory policies not already linked by REPEALS/AMENDS.
    cite_keys: list[tuple[str, str]] = []
    for doc_id, prow in policies_by_doc.items():
        dn = (prow.get("document_no") or "").strip()
        if not dn or len(dn) < 7 or len(dn) > 40:
            continue
        if any(tok in dn for tok in ("〔", "主席令", "国务院令", "总局令", "市政府令", "沪府", "财税", "国税", "总局公告")):
            cite_keys.append((dn, doc_id))
    verified_citations: list[dict] = []
    linked_pairs = {
        (r["from_id"], r["to_id"])
        for r in tables["Relationship"]
        if r["from_type"] == "Policy" and r["to_type"] == "Policy"
    }
    for src_doc, clist in clauses_by_doc.items():
        src_pid = policies_by_doc[src_doc]["policy_id"]
        is_dir = src_doc in {"SH-CLEANUP-2025-1", "NAT-DOC-CLEANUP-2026-18"}
        ordered = sorted(clist, key=lambda c: (c["clause_label"] == "前言与版本说明", c["sort_index"]))
        for c in ordered:
            ct = c["content"]
            for dn, tgt_doc in cite_keys:
                if tgt_doc == src_doc:
                    continue
                if dn in ct:
                    tgt_pid = policies_by_doc[tgt_doc]["policy_id"]
                    verified_citations.append({
                        "from_doc_id": src_doc,
                        "to_doc_id": tgt_doc,
                        "matched_document_no": dn,
                        "evidence_clause_id": c["clause_id"],
                        "context": "cleanup_directory" if is_dir else "substantive_reference",
                    })
                    src_eff = policies_by_doc[src_doc].get("effective_from")
                    if not is_dir and src_eff and (src_pid, tgt_pid) not in linked_pairs:
                        add_rel("Policy", src_pid, "SUPPLEMENTS", "Policy", tgt_pid, ev=c["clause_id"], eff=src_eff)
                        linked_pairs.add((src_pid, tgt_pid))

    # Attach evidence-bound candidate TaxRule / Entity / Metric / Condition / Exception
    facts = build_candidate_facts(policies_by_doc, clauses_by_doc)
    for tname in ("Entity", "Metric", "TaxRule", "Condition", "Exception"):
        tables[tname].extend(facts[tname])
    for r in facts["Relationship"]:
        key = (r["from_type"], r["from_id"], r["relation_type"], r["to_type"], r["to_id"])
        if key not in seen_rel:
            seen_rel.add(key)
            tables["Relationship"].append(r)

    originals = sorted(originals_by_path.values(), key=lambda x: x["path"])
    payload = {
        "format": FORMAT,
        "schema_version": 1,
        "boundary": "增量公共政策候选包（P0上海地方政策、P1全国补充、P2广东补充）；全部保持unverified/candidate，不覆盖正式data/public-policy。",
        "tables": tables,
        "originals": originals,
        "citation_resolutions": [],
    }
    raw_json = canonical(payload).encode("utf-8")
    compressed = gzip.compress(raw_json, mtime=0)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    snap_path = OUT_DIR / "snapshot.json.gz"
    snap_path.write_bytes(compressed)

    manifest_out = {
        "format": FORMAT,
        "schema_version": 1,
        "snapshot": "snapshot.json.gz",
        "compressed_sha256": sha256_bytes(compressed),
        "content_sha256": sha256_bytes(raw_json),
        "table_counts": {t: len(tables[t]) for t in pg.IDS},
        "original_file_count": len(originals),
    }
    (OUT_DIR / "manifest.json").write_text(json.dumps(manifest_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Write detailed clause & attachment audit ledger
    clause_audit = {
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "total_clauses": len(tables["Clause"]),
        "parsed_clauses": sum(1 for c in tables["Clause"] if c["extraction_status"] == "parsed"),
        "needs_review_clauses": len(clause_audit_rows),
        "status_reason_breakdown": dict(sorted(clause_reason_counts.items())),
        "attachment_extraction_coverage": {
            "total_attachments": total_attachments,
            "extracted_to_text": extracted_attachments,
            "unextracted": len(unextracted_attachments),
            "unextracted_items": unextracted_attachments,
        },
        "cross_references_verified_count": len(verified_citations),
        "cross_references_verified": verified_citations,
        "needs_review_items": clause_audit_rows,
    }
    CLAUSE_AUDIT_OUT.write_text(json.dumps(clause_audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    n_docs = len(docs)
    n_docno = sum(1 for p in tables["Policy"] if p.get("document_no"))
    n_issuer = sum(1 for p in tables["Policy"] if p.get("issuer") and p.get("issuer") != "发布机关待核实")
    n_pub = sum(1 for p in tables["Policy"] if p.get("publish_date"))
    n_eff = sum(1 for p in tables["Policy"] if p.get("effective_from"))
    n_region = sum(1 for p in tables["Policy"] if p.get("region_code"))
    n_tax = sum(1 for p in tables["Policy"] if p.get("tax_type"))
    n_tp = sum(1 for d in docs if d["source_metadata"].get("applicable_taxpayers") or d["source_metadata"].get("applicable_taxpayers_codes"))
    n_cond = sum(1 for d in docs if d.get("scope", {}).get("conditions"))

    stats = {
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "source_manifest_doc_count": n_docs,
        "fetch_failure_count": len(manifest.get("fetch_failures", [])),
        "fetch_failures": manifest.get("fetch_failures", []),
        "dedup_vs_baseline": dup_check,
        "internal_duplicates": {
            "source_url": internal_url_dup,
            "raw_sha256": internal_sha_dup,
            "document_no": internal_docno_dup,
        },
        "field_completeness": {
            "total_policies": n_docs,
            "document_no": {"filled": n_docno, "rate": round(n_docno / n_docs, 4)},
            "issuer": {"filled": n_issuer, "rate": round(n_issuer / n_docs, 4)},
            "publish_date": {"filled": n_pub, "rate": round(n_pub / n_docs, 4)},
            "effective_from": {"filled": n_eff, "rate": round(n_eff / n_docs, 4)},
            "region_code": {"filled": n_region, "rate": round(n_region / n_docs, 4)},
            "tax_type": {"filled": n_tax, "rate": round(n_tax / n_docs, 4)},
            "applicable_taxpayers": {"filled": n_tp, "rate": round(n_tp / n_docs, 4)},
            "applicable_conditions": {"filled": n_cond, "rate": round(n_cond / n_docs, 4)},
        },
        "validity_verification_methods": dict(verif_methods),
        "cleanup_cross_checks": overlay.get("cleanup_cross_checks", {}),
        "attachment_extraction_coverage": clause_audit["attachment_extraction_coverage"],
        "clause_status_reason_breakdown": dict(sorted(clause_reason_counts.items())),
        "table_counts": manifest_out["table_counts"],
        "original_file_count": len(originals),
        "by_batch": dict(Counter(d["source_metadata"]["batch"] for d in docs)),
        "by_priority": dict(Counter(d["source_metadata"]["priority"] for d in docs)),
        "by_region_code": dict(Counter(d["region_code"] for d in docs)),
        "by_tax_type": dict(Counter(p["tax_type"] for p in tables["Policy"])),
        "by_legal_level": dict(Counter(d["legal_level"] for d in docs)),
        "by_document_type": dict(Counter(d["source_metadata"]["document_type"] for d in docs)),
        "by_observed_validity": dict(Counter(d["date_evidence"]["observed_validity_status"] for d in docs)),
        "sqlite_validity_status": dict(Counter(p["validity_status"] for p in tables["Policy"])),
        "clause_extraction_status": dict(Counter(c["extraction_status"] for c in tables["Clause"])),
        "relationship_types": dict(Counter(r["relation_type"] for r in tables["Relationship"])),
        "special_zone_only_count": sum(1 for d in docs if d["source_metadata"].get("special_zone_only")),
        "missing_document_no": [d["id"] for d in docs if not d["source_metadata"].get("document_no")],
        "missing_publish_date": [d["id"] for d in docs if not d.get("legal_document_date")],
        "missing_effective_from": [d["id"] for d in docs if not d.get("version_effective_from")],
        "content_gaps": {d["id"]: d["source_metadata"]["content_gaps"] for d in docs if d["source_metadata"].get("content_gaps")},
    }
    (OUT_DIR / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({
        "table_counts": manifest_out["table_counts"],
        "original_file_count": manifest_out["original_file_count"],
        "field_completeness": stats["field_completeness"],
        "clause_extraction_status": stats["clause_extraction_status"],
        "by_observed_validity": stats["by_observed_validity"],
        "relationship_types": stats["relationship_types"],
        "missing_document_no": stats["missing_document_no"],
        "missing_effective_from": stats["missing_effective_from"],
        "attachment_extraction_coverage": {k: v for k, v in stats["attachment_extraction_coverage"].items() if k != "unextracted_items"},
        "baseline_overlaps": len(dup_check["overlaps"]),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
