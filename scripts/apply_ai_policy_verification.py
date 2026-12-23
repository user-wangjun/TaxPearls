"""Idempotent applier for TaxPearls AI official-source verification overlay.

Applies `data/policy-expansion/ai_official_verification.json` to an existing
TaxPearls SQLite database AFTER `data/public-policy/` and `data/policy-expansion/`
have been imported.

Safety guarantees:
- Strictly non-human reviewer label (`ai-official-source-verification`).
- Never overwrites any policy that already has a human `PolicyReview` row.
- Verifies `Policy.file_sha256` matches the verified original before updating.
- Only backfills empty `document_no`, `publish_date`, `effective_from`, `effective_to`.
- Never changes `TaxRule`, `Condition`, `Exception`, or `Relationship` review status.
- Never promotes `Clause.extraction_status` on clauses marked `needs_review`.
- Fully idempotent: re-running reports 0 updates and 0 inserted reviews.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.policy_metadata import clause_identity  # noqa: E402
from webapp import policy_graph as pg  # noqa: E402

DEFAULT_OVERLAY = ROOT / "data" / "policy-expansion" / "ai_official_verification.json"
ALLOWED_STATUSES = {"in_force", "partially_modified", "repealed", "expired"}
ALLOWED_END_KINDS = {"unknown", "fixed", "unfixed"}


def apply_overlay(
    db: sqlite3.Connection,
    overlay: dict,
    *,
    dry_run: bool = False,
    skip_clauses: bool = False,
) -> dict:
    if overlay.get("is_human_review") is not False:
        raise ValueError("AI verification overlay must explicitly declare is_human_review=false.")
    reviewer = overlay["reviewer"]
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("AI verification overlay must specify a non-empty non-human reviewer label.")

    db.row_factory = sqlite3.Row
    stats = {
        "reviewer": reviewer,
        "dry_run": dry_run,
        "policies_updated": 0,
        "fields_backfilled": 0,
        "clauses_marked_verified": 0,
        "reviews_inserted": 0,
        "skipped_missing": 0,
        "skipped_human_reviewed": 0,
        "skipped_already_applied": 0,
        "by_status": {},
    }

    now_iso = datetime.now(timezone.utc).isoformat()
    if not dry_run and not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if not dry_run:
        db.execute("SAVEPOINT ai_policy_verification")
    try:
        for entry in overlay["entries"]:
            pid = entry["policy_id"]
            mapped = entry["mapped_validity_status"]
            effective_state = entry.get("effective_state") or mapped
            end_kind = entry["end_kind"]
            is_future_tagged = mapped == "unverified" and effective_state == "not_yet_effective"
            if mapped not in ALLOWED_STATUSES and not is_future_tagged:
                raise ValueError(f"Unsupported mapped_validity_status for {pid}: {mapped}")
            if end_kind not in ALLOWED_END_KINDS:
                raise ValueError(f"Unsupported end_kind for {pid}: {end_kind}")
            if entry.get("is_human_review") is not False:
                raise ValueError(f"Entry must declare is_human_review=false: {pid}")

            row = db.execute("SELECT * FROM Policy WHERE policy_id=?", (pid,)).fetchone()
            if row is None:
                stats["skipped_missing"] += 1
                continue
            if row["file_sha256"] != entry["file_sha256"]:
                raise ValueError(
                    f"file_sha256 mismatch for {pid}: db={row['file_sha256']} overlay={entry['file_sha256']}"
                )

            existing_reviews = db.execute(
                "SELECT review_id, reviewed_by, file_sha256, evidence_json FROM PolicyReview WHERE policy_id=?",
                (pid,),
            ).fetchall()
            if any(r["reviewed_by"] != reviewer for r in existing_reviews):
                stats["skipped_human_reviewed"] += 1
                continue

            backfills = {}
            for col in ("document_no", "publish_date", "effective_from", "effective_to"):
                val = (entry.get("field_backfills") or {}).get(col)
                if val and not row[col]:
                    backfills[col] = val

            already_reviewed = any(
                r["reviewed_by"] == reviewer and r["file_sha256"] == entry["file_sha256"]
                for r in existing_reviews
            )
            status_changed = row["validity_status"] != mapped
            clauses = [
                dict(c)
                for c in db.execute(
                    "SELECT * FROM Clause WHERE policy_id=? ORDER BY sort_index", (pid,)
                ).fetchall()
            ]
            # Only verify clauses that do NOT require manual review (and skip future not-yet-effective rules)
            verifiable_clauses = [c for c in clauses if c["extraction_status"] != "needs_review"]
            pending_clause_ids = (
                []
                if (skip_clauses or is_future_tagged)
                else [c["clause_id"] for c in verifiable_clauses if c["extraction_status"] != "verified"]
            )

            if already_reviewed and not status_changed and not backfills and not pending_clause_ids:
                stats["skipped_already_applied"] += 1
                continue

            stats["policies_updated"] += 1 if (status_changed or backfills) else 0
            stats["fields_backfilled"] += len(backfills)
            stats["clauses_marked_verified"] += len(pending_clause_ids)
            stats["by_status"][effective_state] = stats["by_status"].get(effective_state, 0) + 1

            if dry_run:
                if not already_reviewed:
                    stats["reviews_inserted"] += 1
                continue

            if status_changed or backfills:
                updates = {"validity_status": mapped, "updated_at": now_iso, **backfills}
                set_sql = ", ".join(f'"{k}"=?' for k in updates)
                db.execute(
                    f"UPDATE Policy SET {set_sql} WHERE policy_id=?",
                    (*updates.values(), pid),
                )
            for cid in pending_clause_ids:
                db.execute(
                    "UPDATE Clause SET extraction_status='verified' WHERE clause_id=? AND extraction_status<>'needs_review'",
                    (cid,),
                )
            if not already_reviewed:
                evidence = {
                    "source_url": entry["source_url"],
                    "quote": entry["quote"],
                    "quote_source": entry.get("quote_source"),
                    "official_evidence_urls": entry["official_evidence_urls"],
                    "observed_validity_status": entry["observed_validity_status"],
                    "mapped_validity_status": mapped,
                    "effective_state": effective_state,
                    "note": entry.get("note", ""),
                    "supplementary_notice": entry.get("supplementary_notice"),
                    "field_verification": entry.get("field_verification"),
                    "is_human_review": False,
                    "authorized_by": entry["authorized_by"],
                    "verified_on": entry["verified_on"],
                    "mapping_reason": entry["mapping_reason"],
                }
                record = {
                    "policy_id": pid,
                    "file_sha256": entry["file_sha256"],
                    "clause_snapshots_json": pg.canonical(
                        {c["clause_id"]: clause_identity(c) for c in verifiable_clauses}
                    ),
                    "end_kind": end_kind,
                    "coverage_start": entry.get("coverage_start"),
                    "coverage_end": entry.get("coverage_end"),
                    "evidence_json": pg.canonical(evidence),
                    "reviewed_by": reviewer,
                    "reviewed_at": now_iso,
                }
                review_id = pg.fingerprint(record)
                db.execute(
                    "INSERT INTO PolicyReview VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (review_id, *record.values()),
                )
                stats["reviews_inserted"] += 1

        if not dry_run:
            fk = db.execute("PRAGMA foreign_key_check").fetchall()
            if fk:
                raise ValueError(f"Foreign key check failed after verification apply: {fk}")
            db.execute("RELEASE ai_policy_verification")
    except Exception:
        if not dry_run:
            db.execute("ROLLBACK TO ai_policy_verification")
            db.execute("RELEASE ai_policy_verification")
        raise

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Apply AI official-source verification overlay to SQLite DB.")
    parser.add_argument("--db", required=True, type=Path, help="Path to target TaxPearls SQLite database.")
    parser.add_argument("--overlay", type=Path, default=DEFAULT_OVERLAY, help="Path to ai_official_verification.json.")
    parser.add_argument("--dry-run", action="store_true", help="Report planned changes without modifying DB.")
    parser.add_argument("--skip-clauses", action="store_true", help="Do not update Clause.extraction_status.")
    args = parser.parse_args()

    if not args.db.is_file():
        print(f"ERROR: database file does not exist: {args.db}", file=sys.stderr)
        return 1
    overlay = json.loads(args.overlay.read_text(encoding="utf-8"))
    db = sqlite3.connect(args.db)
    try:
        with db:
            stats = apply_overlay(db, overlay, dry_run=args.dry_run, skip_clauses=args.skip_clauses)
    finally:
        db.close()
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
