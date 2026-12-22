"""Reproducible item-by-item verification across all 251 TaxPearls policies.

Strictly read-only with respect to `data/public-policy/`, `data/policy-expansion/`,
`rules/`, `src/`, and `webapp/`. Never auto-promotes `Policy.validity_status` or
impersonates human review (`PolicyReview`).

Outputs:
- `docs/全量251份政策逐条核验台账.json`
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import policy_metadata  # noqa: E402
from src.policy_paths import check_text_location  # noqa: E402

BASE_SNAP = ROOT / "data" / "public-policy" / "snapshot.json.gz"
EXP_SNAP = ROOT / "data" / "policy-expansion" / "snapshot.json.gz"
RULE_LINKS = ROOT / "data" / "policy-expansion" / "rule_links.json"
OVERLAY = ROOT / "docs" / "法规原文" / "政策字段与效力核验补全.json"
OUT_PATH = ROOT / "docs" / "全量251份政策逐条核验台账.json"

ALLOWED_TAX_CODES = set(policy_metadata.TAX_TYPES.values())


def _extract_date_candidates(text: str) -> dict:
    """Extract verbatim effective/expiry clauses from official text without guessing from publish_date."""
    hits = {}
    m_start = re.search(r"自\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*起(?:施行|执行|实施)", text)
    if m_start:
        y, mo, da = map(int, m_start.groups())
        hits["effective_from_candidate"] = f"{y:04d}-{mo:02d}-{da:02d}"
        hits["effective_from_quote"] = text[max(0, m_start.start() - 12): m_start.end() + 20].replace("\n", " ").strip()
    m_range = re.search(
        r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(?:起)?\s*至\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日",
        text,
    )
    if m_range:
        y1, m1, d1, y2, m2, d2 = map(int, m_range.groups())
        hits.setdefault("effective_from_candidate", f"{y1:04d}-{m1:02d}-{d1:02d}")
        hits["effective_to_candidate"] = f"{y2:04d}-{m2:02d}-{d2:02d}"
        hits["period_quote"] = text[max(0, m_range.start() - 8): m_range.end() + 18].replace("\n", " ").strip()
    return hits


def main() -> int:
    base = json.loads(gzip.open(BASE_SNAP, "rt", encoding="utf-8").read())
    exp = json.loads(gzip.open(EXP_SNAP, "rt", encoding="utf-8").read())
    rl = json.loads(RULE_LINKS.read_text(encoding="utf-8"))
    overlay = json.loads(OVERLAY.read_text(encoding="utf-8"))

    all_orig = {o["path"]: ROOT / o["repository_path"] for o in base["originals"] + exp["originals"]}
    clauses_by_pid: dict[str, list[dict]] = {}
    clause_by_id: dict[str, dict] = {}
    for c in base["tables"]["Clause"] + exp["tables"]["Clause"]:
        clauses_by_pid.setdefault(c["policy_id"], []).append(c)
        clause_by_id[c["clause_id"]] = c

    # Reverse index: policy_id -> sorted enterprise rule IDs
    rules_by_pid: dict[str, set[str]] = {}
    for rid, cids in rl.items():
        for cid in cids:
            cl = clause_by_id.get(cid)
            if cl:
                rules_by_pid.setdefault(cl["policy_id"], set()).add(rid)

    # Pre-load official cleanup active/repealed lists
    sh_active_ids = set(overlay["cleanup_cross_checks"]["SH-CLEANUP-2025-1"]["verified_active_ids"])
    file_cache: dict[str, bytes] = {}
    docs_cache: dict = {}

    # Track shared raw SHA-256 inside BASE for transparent duplicate reporting
    base_sha_counts = Counter(p["file_sha256"] for p in base["tables"]["Policy"])
    exp_sha_counts = Counter(p["file_sha256"] for p in exp["tables"]["Policy"])

    all_policies: dict[str, dict] = {p["policy_id"]: p for p in base["tables"]["Policy"] + exp["tables"]["Policy"]}
    records: list[dict] = []
    unconfirmed: list[dict] = []

    tier_counts: Counter[str] = Counter()
    obs_counts: Counter[str] = Counter()
    gap_counts: Counter[str] = Counter()
    total_clause_failures = 0

    for pkg, snap in (("expansion", exp), ("baseline", base)):
        sha_counts = exp_sha_counts if pkg == "expansion" else base_sha_counts
        for p in snap["tables"]["Policy"]:
            pid = p["policy_id"]
            short_id = pid.split(":")[0]
            url = p.get("source_url") or ""
            parsed_url = urlparse(url)
            url_ok = parsed_url.scheme == "https" and bool(parsed_url.hostname and parsed_url.hostname.endswith(".gov.cn"))

            rp = p.get("raw_file_path")
            raw_exists = False
            raw_hash_ok = False
            if rp and rp in all_orig and all_orig[rp].is_file():
                raw_exists = True
                if rp not in file_cache:
                    file_cache[rp] = all_orig[rp].read_bytes()
                raw_hash_ok = hashlib.sha256(file_cache[rp]).hexdigest() == p.get("file_sha256")

            clist = sorted(clauses_by_pid.get(pid, []), key=lambda x: x["sort_index"])
            cl_failures = 0
            nr_clauses = 0
            for c in clist:
                if c["extraction_status"] == "needs_review":
                    nr_clauses += 1
                loc = json.loads(c["source_location"]) if isinstance(c.get("source_location"), str) else (c.get("source_location") or {})
                tp = loc.get("retained_text_path")
                if not tp or tp not in all_orig or not all_orig[tp].is_file():
                    cl_failures += 1
                    continue
                if tp not in file_cache:
                    file_cache[tp] = all_orig[tp].read_bytes()
                try:
                    check_text_location(loc, file_cache[tp], c["content"], documents=docs_cache)
                except Exception:
                    cl_failures += 1
            total_clause_failures += cl_failures

            de = json.loads(p.get("date_evidence_json") or "{}")
            sm = json.loads(p.get("source_metadata_json") or "{}")
            obs_status = de.get("observed_validity_status")
            verif_method = de.get("verification_method") or ("baseline_snapshot_audit")
            linked_rules = sorted(rules_by_pid.get(pid, set()))

            issues: list[str] = []
            unconfirmed_reasons: list[str] = []
            backfill_candidates: dict = {}

            if not url_ok:
                issues.append("non_https_or_non_gov_url")
                unconfirmed_reasons.append(f"来源URL非HTTPS .gov.cn：{url}")
            if not raw_exists or not raw_hash_ok:
                issues.append("raw_file_or_sha_invalid")
                unconfirmed_reasons.append("原始归档文件缺失或SHA-256不一致")
            if cl_failures > 0:
                issues.append(f"clause_offset_failures:{cl_failures}")
                unconfirmed_reasons.append(f"{cl_failures}条条款字符位置或文本哈希校验失败")
            if not p.get("document_no"):
                issues.append("missing_document_no")
                gap_counts[f"{pkg}:missing_document_no"] += 1
            if not p.get("publish_date"):
                issues.append("missing_publish_date")
                gap_counts[f"{pkg}:missing_publish_date"] += 1
            if not p.get("effective_from"):
                issues.append("missing_effective_from")
                gap_counts[f"{pkg}:missing_effective_from"] += 1
                blob = "\n".join(c["content"] for c in clist)
                cand = _extract_date_candidates(blob)
                if cand:
                    backfill_candidates.update(cand)
            if p.get("effective_from") and p.get("effective_to") and p["effective_from"] > p["effective_to"]:
                issues.append("inverted_effective_dates")
                unconfirmed_reasons.append(f"生效日晚于失效日：{p['effective_from']} > {p['effective_to']}")
            if p.get("tax_type") not in ALLOWED_TAX_CODES:
                issues.append(f"non_canonical_tax_type:{p.get('tax_type')}")
                gap_counts[f"{pkg}:non_canonical_tax_type"] += 1
            if p.get("region_code") == "CN-GD":
                issues.append("legacy_region_code_CN-GD")
                gap_counts[f"{pkg}:legacy_region_code_CN-GD"] += 1
            if sha_counts[p["file_sha256"]] > 1:
                issues.append("shared_raw_snapshot_hash")
                gap_counts[f"{pkg}:shared_raw_snapshot_hash"] += 1
            if pkg == "baseline" and p.get("publish_date") and p["publish_date"] < "2019-01-01":
                issues.append("pre_2019_baseline_needs_validity_check")
            if pkg == "baseline" and any(k in p["title"] for k in ("营业税", "营改增", "国税", "地税")):
                issues.append("historical_bt_or_pre_2018_agency_signal")
            if sm.get("content_gaps"):
                issues.append("has_content_gaps")
                for g in sm["content_gaps"]:
                    unconfirmed_reasons.append(g)
            if obs_status == "待核验":
                issues.append("observed_validity_pending")
                unconfirmed_reasons.append(sm.get("verification_pending_reason") or "官方效力状态待核验")
            if verif_method == "manual_pending":
                issues.append("manual_verification_pending")
                if sm.get("verification_pending_reason") and sm["verification_pending_reason"] not in unconfirmed_reasons:
                    unconfirmed_reasons.append(sm["verification_pending_reason"])

            if pkg == "expansion" and obs_status == "待核验":
                tier = "unconfirmed_needs_manual_review"
            elif unconfirmed_reasons:
                tier = "unconfirmed_needs_manual_review"
            elif pkg == "expansion" and not (
                set(issues) & {"missing_effective_from", "inverted_effective_dates", "non_canonical_tax_type"}
            ):
                tier = "auto_verified_consistent"
            elif pkg == "baseline" and not issues:
                tier = "auto_verified_consistent"
            else:
                tier = "auto_verified_with_gaps"

            tier_counts[f"{pkg}:{tier}"] += 1
            obs_counts[f"{pkg}:{obs_status or 'unrecorded'}"] += 1

            cleanup_status = "not_matched"
            if short_id in sh_active_ids:
                cleanup_status = "SH-CLEANUP-2025-1:active_directory"

            rec = {
                "policy_id": pid,
                "short_id": short_id,
                "source_package": pkg,
                "priority_group": "P0_expansion" if pkg == "expansion" else ("P1_rule_linked_baseline" if linked_rules else "P2_other_baseline"),
                "title": p["title"],
                "document_no": p.get("document_no"),
                "issuer": p.get("issuer"),
                "region_code": p.get("region_code"),
                "tax_type": p.get("tax_type"),
                "publish_date": p.get("publish_date"),
                "effective_from": p.get("effective_from"),
                "effective_to": p.get("effective_to"),
                "source_url": url,
                "url_is_official_https_gov": url_ok,
                "raw_file_path": rp,
                "file_sha256": p.get("file_sha256"),
                "raw_hash_verified": raw_exists and raw_hash_ok,
                "clause_count": len(clist),
                "clause_needs_review_count": nr_clauses,
                "clause_offsets_verified": cl_failures == 0,
                "linked_enterprise_rules": linked_rules,
                "sqlite_validity_status": p["validity_status"],
                "observed_validity_status": obs_status,
                "verification_method": verif_method,
                "official_cleanup_check": cleanup_status,
                "verification_tier": tier,
                "issues": issues,
                "unconfirmed_reasons": unconfirmed_reasons,
                "candidate_field_backfills_from_text": backfill_candidates,
            }
            records.append(rec)
            if tier == "unconfirmed_needs_manual_review":
                unconfirmed.append({
                    "policy_id": pid,
                    "source_package": pkg,
                    "title": p["title"],
                    "document_no": p.get("document_no"),
                    "region_code": p.get("region_code"),
                    "linked_enterprise_rules": linked_rules,
                    "reasons": unconfirmed_reasons,
                })

    # Verify all 31 enterprise check rules in rule_links.json
    rule_checks = []
    for rid in sorted(rl.keys()):
        cids = rl[rid]
        link_details = []
        warnings = []
        for cid in cids:
            cl = clause_by_id.get(cid)
            if not cl:
                warnings.append(f"MISSING_CLAUSE:{cid}")
                continue
            pr = all_policies[cl["policy_id"]]
            de = json.loads(pr.get("date_evidence_json") or "{}")
            obs = de.get("observed_validity_status")
            ef, et = pr.get("effective_from"), pr.get("effective_to")
            period_note = "covers_2026_01"
            if ef and ef > "2026-01-31":
                period_note = f"future_from_{ef}"
                warnings.append(f"{pr['policy_id'].split(':')[0]}:{cl['clause_label']} starts {ef} (>2026-01)")
            elif et and et < "2026-01-01":
                period_note = f"expired_on_{et}"
                warnings.append(f"{pr['policy_id'].split(':')[0]}:{cl['clause_label']} expired {et} (<2026-01)")
            elif not ef:
                period_note = "effective_from_missing_in_snapshot"
                warnings.append(f"{pr['policy_id'].split(':')[0]}:{cl['clause_label']} missing effective_from")
            link_details.append({
                "clause_id": cid,
                "policy_short_id": pr["policy_id"].split(":")[0],
                "clause_label": cl["clause_label"],
                "extraction_status": cl["extraction_status"],
                "region_code": pr["region_code"],
                "effective_from": ef,
                "effective_to": et,
                "observed_validity_status": obs,
                "period_2026_01_check": period_note,
            })
        rule_checks.append({
            "rule_id": rid,
            "link_count": len(cids),
            "all_clauses_exist": all(cid in clause_by_id for cid in cids),
            "warnings": warnings,
            "links": link_details,
        })

    # Sort priority: expansion -> rule-linked baseline -> other baseline
    priority_order = {"P0_expansion": 0, "P1_rule_linked_baseline": 1, "P2_other_baseline": 2}
    records.sort(key=lambda r: (priority_order[r["priority_group"]], r["short_id"], r["policy_id"]))

    out = {
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "branch": "policy-verification",
        "base_commit": "8c9c4fe",
        "review_boundary": "严格遵循项目审核机制：全部251份政策 SQLite Policy.validity_status 保持 unverified，不批量虚假标记 verified，不冒充人工审核。",
        "summary": {
            "total_policies_verified": len(records),
            "baseline_count": len(base["tables"]["Policy"]),
            "expansion_count": len(exp["tables"]["Policy"]),
            "total_clauses_checked": len(base["tables"]["Clause"]) + len(exp["tables"]["Clause"]),
            "total_clause_offset_or_hash_failures": total_clause_failures,
            "all_official_https_gov": all(r["url_is_official_https_gov"] for r in records),
            "all_raw_sha256_verified": all(r["raw_hash_verified"] for r in records),
            "sqlite_validity_status_counts": dict(Counter(r["sqlite_validity_status"] for r in records)),
            "verification_tier_by_package": dict(sorted(tier_counts.items())),
            "observed_validity_by_package": dict(sorted(obs_counts.items())),
            "field_gaps_by_package": dict(sorted(gap_counts.items())),
            "unconfirmed_or_manual_pending_count": len(unconfirmed),
            "enterprise_rule_count": len(rule_checks),
            "enterprise_rule_links_total": sum(rc["link_count"] for rc in rule_checks),
            "enterprise_rule_all_clauses_exist": all(rc["all_clauses_exist"] for rc in rule_checks),
            "enterprise_rule_warnings_count": sum(len(rc["warnings"]) for rc in rule_checks),
        },
        "unconfirmed_or_pending_policies": unconfirmed,
        "enterprise_rule_verification": rule_checks,
        "policies": records,
    }
    OUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out["summary"], ensure_ascii=False, indent=2))
    print("\nUNCONFIRMED / MANUAL PENDING:")
    for u in unconfirmed:
        print(f"  [{u['source_package']}] {u['policy_id'].split(':')[0]} | {u['title'][:40]} | {u['reasons']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
