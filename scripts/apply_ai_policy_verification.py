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
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.ai_policy_verification import apply_overlay  # noqa: E402

DEFAULT_OVERLAY = ROOT / "data" / "policy-expansion" / "ai_official_verification.json"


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
