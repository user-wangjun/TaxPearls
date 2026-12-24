"""Apply official-source checks without granting rule or relationship approval."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from src.policy_metadata import clause_identity
from src.policy_paths import check_clause_source, database_directory, resolve_path
from webapp import policy_graph as pg

REVIEWER = "ai-official-source-verification"
ALLOWED_STATUSES = {"in_force", "partially_modified", "repealed", "expired"}
ALLOWED_END_KINDS = {"unknown", "fixed", "unfixed"}


def apply_overlay(
    db: sqlite3.Connection,
    overlay: dict,
    *,
    dry_run: bool = False,
    skip_clauses: bool = False,
    packages=None,
) -> dict:
    if overlay.get("is_human_review") is not False:
        raise ValueError("AI verification overlay must explicitly declare is_human_review=false.")
    reviewer = overlay["reviewer"]
    if reviewer != REVIEWER:
        raise ValueError("AI verification overlay must specify a non-empty non-human reviewer label.")

    if packages is None:
        from src.public_policy_package import load_package
        root = Path(__file__).resolve().parents[1]
        packages = [load_package(root / "data" / name / "snapshot.json.gz", root)
                    for name in ("public-policy", "policy-expansion")]
    expected = {c["clause_id"]: c for package in packages for c in package["tables"]["Clause"]}
    directory = database_directory(db)
    files = {}
    if isinstance(db, sqlite3.Connection):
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

            if not existing_reviews and row["validity_status"] != "unverified":
                stats["skipped_human_reviewed"] += 1
                continue
            raw = resolve_path(row["raw_file_path"], directory).read_bytes()
            if hashlib.sha256(raw).hexdigest() != entry["file_sha256"]:
                raise ValueError(f"Policy source mismatch: {pid}")
            if entry.get("reviewed_by") != REVIEWER or row["source_url"] != entry["source_url"]:
                raise ValueError(f"Policy verification provenance mismatch: {pid}")
            backfills = {}
            for col in ("document_no", "publish_date", "effective_from", "effective_to"):
                val = (entry.get("field_backfills") or {}).get(col)
                if val and not row[col]:
                    backfills[col] = val

            entry_hash = pg.fingerprint(entry)
            already_reviewed = any(
                r["file_sha256"] == entry["file_sha256"]
                and json.loads(r["evidence_json"]).get("entry_hash") == entry_hash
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
            verifiable_clauses = []
            for c in clauses:
                original = expected.get(c["clause_id"])
                if not original or original["policy_id"] != pid or original["extraction_status"] == "needs_review":
                    continue
                if c["extraction_status"] not in ("parsed", "verified") or is_future_tagged:
                    continue
                if clause_identity(c) != clause_identity(original):
                    raise ValueError(f"Clause snapshot mismatch: {c['clause_id']}")
                check_clause_source(c, directory, files=files)
                verifiable_clauses.append(c)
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
                # Supersede only our own receipts so stale periods cannot be reused.
                db.execute("DELETE FROM PolicyReview WHERE policy_id=? AND reviewed_by=?", (pid, reviewer))
                evidence = {
                    "entry_hash": entry_hash,
                    "field_backfills": entry.get("field_backfills") or {},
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
