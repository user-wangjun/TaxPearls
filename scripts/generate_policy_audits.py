"""Generate P1 National validity review ledger & P2 Guangdong gap audit ledger.

Reads the existing baseline snapshot `data/public-policy/snapshot.json.gz` (read-only)
and the incremental expansion manifest `docs/法规原文/增量来源清单.json` (read-only),
and writes:

- `docs/全国政策有效性复核台账.json` (P1)
- `docs/广东政策查漏补缺审核.json` (P2)
- `docs/上海市财税政策采集清单.json` (P0 summary)
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE_SNAPSHOT = ROOT / "data" / "public-policy" / "snapshot.json.gz"
EXP_MANIFEST = ROOT / "docs" / "法规原文" / "增量来源清单.json"
EXP_STATS = ROOT / "data" / "policy-expansion" / "stats.json"


def _now_sh() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def main() -> int:
    with gzip.open(BASELINE_SNAPSHOT, "rt", encoding="utf-8") as f:
        base = json.load(f)
    base_policies = base["tables"]["Policy"]

    exp = json.loads(EXP_MANIFEST.read_text(encoding="utf-8"))
    overlay_path = ROOT / "docs" / "法规原文" / "政策字段与效力核验补全.json"
    overlay = json.loads(overlay_path.read_text(encoding="utf-8")) if overlay_path.is_file() else {"policy_overrides": {}}
    import sys
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts.build_policy_expansion_package import _apply_overlay
    exp_docs = [_apply_overlay(d, overlay.get("policy_overrides", {}).get(d["id"]))[0] for d in exp["documents"]]

    # ---------------- P0: 上海市财税政策采集清单 ----------------
    sh_docs = [d for d in exp_docs if d["source_metadata"]["batch"] == "shanghai"]
    sh_ledger = {
        "generated_at": _now_sh(),
        "scope": "P0 上海市地方财税政策采集清单（含临港新片区/上海自贸区/浦东引领区特殊区域隔离标注）",
        "total_collected": len(sh_docs),
        "general_shanghai_count": sum(1 for d in sh_docs if d["region_code"] == "CN-31"),
        "special_zone_count": sum(1 for d in sh_docs if d["region_code"] != "CN-31"),
        "by_tax_classification": dict(Counter(d["classification"] for d in sh_docs)),
        "by_region_code": dict(Counter(d["region_code"] for d in sh_docs)),
        "by_observed_validity": dict(Counter(d["date_evidence"]["observed_validity_status"] for d in sh_docs)),
        "review_boundary": "SQLite 入库保持 validity_status='unverified'；特殊区域政策不得直接推广至普通 CN-31 企业。",
        "documents": [
            {
                "id": d["id"],
                "title": d["title"],
                "document_no": d["source_metadata"].get("document_no"),
                "issuer": d["source_metadata"].get("issuer"),
                "region_code": d["region_code"],
                "special_zone_only": d["source_metadata"].get("special_zone_only", False),
                "classification": d["classification"],
                "tax_types": d["tax_types"],
                "document_type": d["source_metadata"].get("document_type"),
                "publish_date": d.get("legal_document_date"),
                "effective_from": d.get("version_effective_from"),
                "effective_to": d["date_evidence"].get("effective_to"),
                "observed_validity_status": d["date_evidence"].get("observed_validity_status"),
                "applicable_period": d["date_evidence"].get("applicable_period"),
                "applicable_taxpayers": d["source_metadata"].get("applicable_taxpayers"),
                "applicable_industries": d["source_metadata"].get("applicable_industries"),
                "source_url": d["source_url"],
                "raw_path": f"docs/法规原文/{d['raw_path']}",
                "raw_sha256": d["raw_sha256"],
                "text_path": f"docs/法规原文/{d['text_path']}",
                "text_sha256": d["text_sha256"],
                "attachment_count": len(d.get("attachments", [])),
                "content_gaps": d["source_metadata"].get("content_gaps", []),
                "human_review_status": "pending",
            }
            for d in sh_docs
        ],
    }
    (ROOT / "docs" / "上海市财税政策采集清单.json").write_text(
        json.dumps(sh_ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # ---------------- P1: 全国政策有效性复核台账 ----------------
    base_cn = [p for p in base_policies if p["region_code"] == "CN"]
    exp_nat = [d for d in exp_docs if d["source_metadata"]["batch"] == "national"]

    cn_review_rows = []
    for p in sorted(base_cn, key=lambda x: (x["tax_type"], x["title"])):
        flags = []
        note = ""
        title = p["title"]
        docno = p.get("document_no") or ""
        if not p.get("publish_date"):
            flags.append("missing_publish_date")
        if not p.get("effective_from"):
            flags.append("missing_effective_from")
        if "增值税暂行条例" in title:
            flags.append("repealed_2026_01_01")
            note = "2026-01-01起被《中华人民共和国增值税法》废止；仅适用于2025年及以前历史所属期。"
        elif "2018年第6号" in docno or "令第43号" in docno:
            flags.append("repealed_2026_01_01")
            note = "2026-01-01起被国家税务总局令第62号/公告2026年第2号替代废止；仅适用于2025年及以前。"
        elif "2026年第6号" in docno and "申报" in title:
            flags.append("will_be_repealed_2027_01_01")
            note = "2026-02-01起适用（覆盖2026年1月所属期2月申报），但已被国家税务总局公告2026年第24号明确于2027-01-01起废止。"
        elif "2023年第12号" in docno or "2023年第19号" in docno:
            flags.append("temporary_incentive_until_2027_12_31")
            note = "阶段性优惠至2027-12-31；注意2023年第12号为六税两费与小型微利企业所得税核心依据。"
        elif "2022年第13号" in docno:
            flags.append("historical_period_check_needed")
            note = "2022年阶段性政策，需结合2023年第6号及2023年第12号核对2025/2026年适用条款。"
        elif "财会〔2006〕3号" in docno:
            flags.append("shared_container_doc_no")
            note = "多项具体准则共用财会〔2006〕3号文号，需按具体准则名称区分；不构成重复收录。"
        elif "财会〔2026〕" in docno or "2026年第19号" in docno:
            flags.append("post_jan_2026_effective")
            note = "施行晚于2026年1月，不得直接用于2026年1月所属期常规检查。"
        if p.get("file_sha256") == "37c8e1f006e98df56b96f6a7453acdc8f22f3c6ef5d79d1be1b002df1a59f1a4":
            flags.append("shared_yaml_snapshot_file")
        cn_review_rows.append({
            "policy_id": p["policy_id"],
            "title": title,
            "document_no": p.get("document_no"),
            "tax_type": p["tax_type"],
            "publish_date": p.get("publish_date"),
            "effective_from": p.get("effective_from"),
            "effective_to": p.get("effective_to"),
            "sqlite_validity_status": p["validity_status"],
            "review_flags": flags,
            "period_2025_2026_note": note,
            "source_url": p["source_url"],
        })

    p1_ledger = {
        "generated_at": _now_sh(),
        "scope": "P1 全国性政策有效性复核（60份基线CN政策）及本次新增全国补充政策清单",
        "baseline_cn_count": len(base_cn),
        "baseline_missing_publish_date": sum(1 for p in base_cn if not p.get("publish_date")),
        "baseline_missing_effective_from": sum(1 for p in base_cn if not p.get("effective_from")),
        "baseline_tax_type_distribution": dict(Counter(p["tax_type"] for p in base_cn)),
        "new_national_supplements_count": len(exp_nat),
        "new_national_by_classification": dict(Counter(d["classification"] for d in exp_nat)),
        "new_national_by_observed_validity": dict(Counter(d["date_evidence"]["observed_validity_status"] for d in exp_nat)),
        "key_2025_vs_2026_transitions": [
            {
                "topic": "增值税主体法律",
                "period_2025": "《中华人民共和国增值税暂行条例》（2017修订，2025-12-31废止）",
                "period_2026": "《中华人民共和国增值税法》及国务院令第826号实施条例（2026-01-01施行）",
            },
            {
                "topic": "增值税进项抵扣与长期资产",
                "period_2025": "财税〔2016〕36号及原配套规定",
                "period_2026": "财政部 税务总局公告2026年第13号、第15号（2026-01-01起）",
            },
            {
                "topic": "增值税及附加税费申报表",
                "period_2025": "国家税务总局公告2025年第2号等旧表",
                "period_2026_jan": "国家税务总局公告2026年第6号（2026-02-01起调整填报口径，覆盖2026年1月所属期）",
                "period_2026_sh_pilot": "国家税务总局上海市税务局公告2026年第1号（2026-06-05起上海部分试点纳税人）",
                "period_2027_plus": "国家税务总局公告2026年第24号（2027-01-01施行，当前尚未生效，将废止2025年第2号与2026年第6号）",
            },
            {
                "topic": "一般纳税人登记管理",
                "period_2025": "国家税务总局令第43号及公告2018年第6号（2025-12-31止）",
                "period_2026": "国家税务总局公告2026年第2号（令第62号废止令第43号）",
            },
            {
                "topic": "纳税/缴费信用评价",
                "period_2025_h1": "国家税务总局公告2014年第40号（2025-07-01全文废止）",
                "period_2025_h2_and_2026": "国家税务总局公告2025年第12号《纳税缴费信用管理办法》（2025-07-01施行）",
            },
            {
                "topic": "税务行政处罚裁量基准（上海）",
                "period_2025_01_to_2026_10": "《华东区域税务行政处罚裁量基准》（2024年第3号，2025-01-01施行）",
                "period_2026_11_plus": "《全国税务行政处罚裁量基准（2026年版）》（国家税务总局公告2026年第20号，2026-11-01施行）",
            },
        ],
        "remaining_national_gaps": [
            "《小企业会计准则》（财会〔2011〕17号）财政部官网稳定直链本次搜索未命中，暂未入库（待后续人工补采）",
            "《中华人民共和国土地增值税暂行条例》及实施细则完整原文待后续补采",
            "《业务招待费/广告费/福利费》单项专项通知（如国税函〔2009〕3号、财税〔2020〕43号）待下一批补充",
            "《固定资产加速折旧》系列公告（如财税〔2014〕75号、2023年第37号）及《特别纳税调整》（国税发〔2009〕2号、2016年第42号）待下一批补充",
            "《红字发票》数电时代细化操作口径（以2024年第11号附件为基线，尚待核验附件DOC内嵌表格）",
            "44份基线CN政策仍缺 publish_date，16份缺 effective_from，需逐件核验官方印发日",
        ],
        "baseline_cn_review": cn_review_rows,
        "new_national_supplements": [
            {
                "id": d["id"],
                "title": d["title"],
                "document_no": d["source_metadata"].get("document_no"),
                "classification": d["classification"],
                "publish_date": d.get("legal_document_date"),
                "effective_from": d.get("version_effective_from"),
                "effective_to": d["date_evidence"].get("effective_to"),
                "observed_validity_status": d["date_evidence"].get("observed_validity_status"),
                "special_zone_only": d["source_metadata"].get("special_zone_only", False),
                "source_url": d["source_url"],
                "raw_sha256": d["raw_sha256"],
            }
            for d in exp_nat
        ],
    }
    (ROOT / "docs" / "全国政策有效性复核台账.json").write_text(
        json.dumps(p1_ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # ---------------- P2: 广东政策查漏补缺审核 ----------------
    base_gd = [p for p in base_policies if p["region_code"] in ("CN-GD", "CN-44")]
    exp_gd = [d for d in exp_docs if d["source_metadata"]["batch"] == "guangdong"]
    gd_audit_rows = []
    for p in sorted(base_gd, key=lambda x: (x.get("publish_date") or "0000", x["title"])):
        flags = []
        t = p["title"]
        if p["region_code"] == "CN-GD":
            flags.append("legacy_region_code_CN-GD")
        if p.get("publish_date") and p["publish_date"] < "2019-01-01":
            flags.append("pre_2019_needs_validity_check")
        if "营业税" in t:
            flags.append("historical_bt_to_vat_transition")
        if "废止" in t or "失效" in t:
            flags.append("repeal_notice_or_historical")
        if "国税" in (p.get("issuer") or "") or "地税" in (p.get("issuer") or ""):
            flags.append("pre_2018_tax_bureau_merger_issuer")
        if not p.get("effective_from"):
            flags.append("missing_effective_from")
        gd_audit_rows.append({
            "policy_id": p["policy_id"],
            "title": t,
            "document_no": p.get("document_no"),
            "issuer": p.get("issuer"),
            "region_code": p["region_code"],
            "tax_type": p["tax_type"],
            "publish_date": p.get("publish_date"),
            "effective_from": p.get("effective_from"),
            "effective_to": p.get("effective_to"),
            "audit_flags": flags,
        })

    p2_ledger = {
        "generated_at": _now_sh(),
        "scope": "P2 广东省既有92份政策查漏补缺审核及广州/深圳/东莞/佛山地市级补充",
        "baseline_gd_count": len(base_gd),
        "baseline_region_code_counts": dict(Counter(p["region_code"] for p in base_gd)),
        "baseline_tax_type_counts": dict(Counter(p["tax_type"] for p in base_gd)),
        "baseline_pre_2019_count": sum(1 for p in base_gd if p.get("publish_date") and p["publish_date"] < "2019-01-01"),
        "baseline_2019_2024_count": sum(1 for p in base_gd if p.get("publish_date") and "2019-01-01" <= p["publish_date"] < "2025-01-01"),
        "baseline_2025_plus_count": sum(1 for p in base_gd if p.get("publish_date") and p["publish_date"] >= "2025-01-01"),
        "baseline_missing_effective_from": sum(1 for p in base_gd if not p.get("effective_from")),
        "baseline_city_level_count": 0,
        "new_guangdong_supplements_count": len(exp_gd),
        "new_guangdong_by_region_code": dict(Counter(d["region_code"] for d in exp_gd)),
        "shenzhen_boundary_note": "深圳市（CN-44-SZ）为计划单列市，具有独立税务执法及地方口径；本轮直接访问 shenzhen.chinatax.gov.cn 超时/连接失败，已从 www.sz.gov.cn 归档契税历史通知并明确标注独立口径与待补缺口；广东省级非税指引（GD-YJ-DBF-GUIDE-2025）已通过 excluded_regions=['CN-44-SZ'] 隔离。",
        "guangdong_remaining_gaps": [
            "shenzhen.chinatax.gov.cn 本环境直连失败，深圳市现行房产税/土地增值税/社保/六税两费地市级公告待补采",
            "佛山市2023年10月后新的房产税与城镇土地使用税纳税期限公告待补采（已归档2018年已失效旧文作历史对照）",
            "广州市、东莞市、佛山市2025-2026年度社保缴费基数上下限、印花税及地方教育附加细则待补采",
            "基线92份广东政策中82份为2019年前发文，建议对照广东省税务局最新规范性文件清理目录逐批复核废止状态",
            "基线91份广东政策仍使用旧字母码 CN-GD（目前依赖 src/policy_metadata.py canonical_region 兼容归一化至 CN-44）",
        ],
        "new_guangdong_supplements": [
            {
                "id": d["id"],
                "title": d["title"],
                "region_code": d["region_code"],
                "classification": d["classification"],
                "document_type": d["source_metadata"].get("document_type"),
                "publish_date": d.get("legal_document_date"),
                "effective_from": d.get("version_effective_from"),
                "effective_to": d["date_evidence"].get("effective_to"),
                "observed_validity_status": d["date_evidence"].get("observed_validity_status"),
                "source_url": d["source_url"],
                "raw_sha256": d["raw_sha256"],
            }
            for d in exp_gd
        ],
        "baseline_gd_audit": gd_audit_rows,
    }
    (ROOT / "docs" / "广东政策查漏补缺审核.json").write_text(
        json.dumps(p2_ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({
        "sh_ledger_docs": len(sh_docs),
        "p1_baseline_cn": len(base_cn),
        "p1_new_nat": len(exp_nat),
        "p2_baseline_gd": len(base_gd),
        "p2_new_gd": len(exp_gd),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
