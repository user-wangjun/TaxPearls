"""Tests for the non-human AI official-source verification overlay and applier."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from urllib.parse import urlparse

from scripts.apply_ai_policy_verification import apply_overlay
from src.public_policy_package import import_package, load_package
from webapp import policy_graph as pg

ROOT = Path(__file__).resolve().parents[1]
BASE_PKG = ROOT / "data" / "public-policy" / "snapshot.json.gz"
EXP_PKG = ROOT / "data" / "policy-expansion" / "snapshot.json.gz"
OVERLAY_PATH = ROOT / "data" / "policy-expansion" / "ai_official_verification.json"


class AiPolicyVerificationOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.overlay = json.loads(OVERLAY_PATH.read_text(encoding="utf-8"))
        cls.base_payload = load_package(BASE_PKG, ROOT)
        cls.exp_payload = load_package(EXP_PKG, ROOT)

    def _fresh_db(self) -> tuple[tempfile.TemporaryDirectory, sqlite3.Connection]:
        tmp = tempfile.TemporaryDirectory()
        db = sqlite3.connect(Path(tmp.name) / "isolated.sqlite")
        db.row_factory = sqlite3.Row
        pg.migrate(db)
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            import_package(db, self.base_payload, ROOT)
        with db:
            import_package(db, self.exp_payload, ROOT)
        return tmp, db

    def test_01_overlay_provenance_and_exclusions(self):
        self.assertIs(self.overlay["is_human_review"], False)
        self.assertEqual(self.overlay["reviewer"], "ai-official-source-verification")
        self.assertEqual(self.overlay["schema_version"], 2)
        self.assertEqual(self.overlay["summary"]["total_eligible"], len(self.overlay["entries"]))
        short_ids = {e["short_id"] for e in self.overlay["entries"]}
        field_only_ids = {e["short_id"] for e in self.overlay["field_only_verified_records"]}
        # Every policy is accounted for across entries + field_only_verified_records
        self.assertEqual(len(self.overlay["entries"]) + len(self.overlay["field_only_verified_records"]), 251)
        # Genuinely unconfirmable normative validity policies must stay in field_only_verified_records (SQLite unverified)
        for excluded in ("GD-d0c519fbc46f13a301e3", "GD-SZ-DEED-2004", "GD-YJ-DBF-GUIDE-2025"):
            self.assertNotIn(excluded, short_ids, f"Should remain SQLite unverified: {excluded}")
            self.assertIn(excluded, field_only_ids, f"Should have field-level record: {excluded}")
        by_sid = {e["short_id"]: e for e in self.overlay["entries"]}
        # SH-SI-MERGE-2022: validity_status confirmed 'in_force' while effective_dates stays independently pending_verification
        sh_merge = by_sid["SH-SI-MERGE-2022"]
        self.assertEqual(sh_merge["mapped_validity_status"], "in_force")
        self.assertIsNone(sh_merge["effective_from"])
        self.assertEqual(sh_merge["field_verification"]["validity_status"]["status"], "confirmed")
        self.assertEqual(sh_merge["field_verification"]["effective_dates"]["status"], "pending_verification")
        # Future policies MUST carry explicit effective_state='not_yet_effective' and stay SQLite 'unverified'
        for future_sid in ("NAT-VAT-RETURN-2026-24", "CAS-PRESENTATION-2026"):
            self.assertIn(future_sid, by_sid)
            self.assertEqual(by_sid[future_sid]["effective_state"], "not_yet_effective")
            self.assertEqual(by_sid[future_sid]["mapped_validity_status"], "unverified")
            self.assertEqual(by_sid[future_sid]["observed_validity_status"], "尚未生效")
        required_dims = {
            "official_source_authenticity",
            "text_attachment_completeness",
            "docno_publish_date",
            "effective_dates",
            "validity_status",
            "historical_period_applicability",
        }
        for entry in self.overlay["entries"]:
            self.assertIs(entry["is_human_review"], False)
            self.assertTrue(entry["official_evidence_urls"])
            self.assertEqual(set(entry["field_verification"].keys()), required_dims)
            self.assertNotIn("依据已归档官方页面元数据核验", entry["quote"])
            self.assertNotIn("SQLite入库保持unverified待人工复核", entry["quote"])
            for url in entry["official_evidence_urls"]:
                parsed = urlparse(url)
                self.assertEqual(parsed.scheme, "https", f"Expected https URL: {url}")
                self.assertTrue(
                    parsed.hostname and (
                        parsed.hostname.endswith(".gov.cn")
                        or parsed.hostname == "www.xinhuanet.com"
                    ),
                    f"Unexpected non-official host: {url}",
                )

    def test_02_apply_idempotent_and_preserves_boundaries(self):
        tmp, db = self._fresh_db()
        try:
            # Record pre-apply TaxRule, Relationship, and needs_review counts
            rules_before = dict(
                db.execute("SELECT review_status, count(*) FROM TaxRule GROUP BY review_status").fetchall()
            )
            rels_before = dict(
                db.execute("SELECT review_status, count(*) FROM Relationship GROUP BY review_status").fetchall()
            )
            nr_before = db.execute("SELECT count(*) FROM Clause WHERE extraction_status='needs_review'").fetchone()[0]

            # The policy hash alone cannot attest to edited text or a changed clause location.
            target = next(e for e in self.overlay["entries"] if e["short_id"] == "GD-DG-PROPLAND-2024")
            db.execute("SAVEPOINT tampered")
            db.execute("UPDATE Clause SET content='正文与归档不符' WHERE policy_id=? AND extraction_status='parsed'",
                       (target["policy_id"],))
            with self.assertRaisesRegex(ValueError, "Clause snapshot mismatch"):
                apply_overlay(db, dict(self.overlay, entries=[target]), packages=(self.base_payload, self.exp_payload))
            self.assertEqual(db.execute("SELECT count(*) FROM PolicyReview").fetchone()[0], 0)
            db.execute("ROLLBACK TO tampered")
            db.execute("RELEASE tampered")

            # Dry run changes nothing
            dry = apply_overlay(db, self.overlay, dry_run=True)
            self.assertEqual(dry["reviews_inserted"], len(self.overlay["entries"]))
            self.assertEqual(db.execute("SELECT count(*) FROM PolicyReview").fetchone()[0], 0)
            self.assertEqual(
                db.execute("SELECT count(*) FROM Policy WHERE validity_status<>'unverified'").fetchone()[0],
                0,
            )

            # Real apply
            with db:
                first = apply_overlay(db, self.overlay)
            self.assertEqual(first["reviews_inserted"], len(self.overlay["entries"]))
            self.assertEqual(first["skipped_human_reviewed"], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

            # Verify exact counts match overlay summary (mapped_validity_status includes 2 not_yet_effective as 'unverified')
            statuses = dict(
                db.execute("SELECT validity_status, count(*) FROM Policy GROUP BY validity_status").fetchall()
            )
            non_unv_expected = {
                k: v for k, v in self.overlay["summary"]["by_mapped_validity_status"].items() if k != "unverified"
            }
            for st, cnt in non_unv_expected.items():
                self.assertEqual(statuses.get(st, 0), cnt, f"Mismatch for {st}")
            expected_unv = (251 - len(self.overlay["entries"])) + self.overlay["summary"]["by_mapped_validity_status"].get("unverified", 0)
            self.assertEqual(statuses.get("unverified", 0), expected_unv)

            # Verify future policy carries PolicyReview.evidence_json.effective_state == 'not_yet_effective'
            ev_raw = db.execute(
                "SELECT evidence_json FROM PolicyReview WHERE policy_id LIKE 'NAT-VAT-RETURN-2026-24:%'"
            ).fetchone()[0]
            self.assertEqual(json.loads(ev_raw)["effective_state"], "not_yet_effective")

            # Verify baseline core field backfills landed cleanly
            vat_law = db.execute(
                "SELECT document_no, publish_date, effective_from, validity_status FROM Policy WHERE policy_id LIKE 'VAT-LAW-2024:%'"
            ).fetchone()
            self.assertEqual(vat_law["document_no"], "中华人民共和国主席令第四十一号")
            self.assertEqual(vat_law["publish_date"], "2024-12-25")
            self.assertEqual(vat_law["effective_from"], "2026-01-01")
            self.assertEqual(vat_law["validity_status"], "in_force")

            p12 = db.execute(
                "SELECT publish_date, effective_from, effective_to, validity_status FROM Policy WHERE policy_id='migration:policy:0e6903ab49e65e284d9a8b2aa294fba6'"
            ).fetchone()
            self.assertEqual(p12["publish_date"], "2023-08-02")
            self.assertEqual(p12["effective_from"], "2023-01-01")
            self.assertEqual(p12["effective_to"], "2027-12-31")
            self.assertEqual(p12["validity_status"], "in_force")

            # TaxRule, Relationship, and needs_review clauses must be untouched
            rules_after = dict(
                db.execute("SELECT review_status, count(*) FROM TaxRule GROUP BY review_status").fetchall()
            )
            rels_after = dict(
                db.execute("SELECT review_status, count(*) FROM Relationship GROUP BY review_status").fetchall()
            )
            nr_after = db.execute("SELECT count(*) FROM Clause WHERE extraction_status='needs_review'").fetchone()[0]
            self.assertEqual(rules_after, rules_before)
            self.assertEqual(rels_after, rels_before)
            self.assertEqual(nr_after, nr_before)

            # Second apply must be strictly idempotent
            with db:
                import_package(db, self.base_payload, ROOT)
                import_package(db, self.exp_payload, ROOT)
                second = apply_overlay(db, self.overlay)
            self.assertEqual(second["policies_updated"], 0)
            self.assertEqual(second["fields_backfilled"], 0)
            self.assertEqual(second["clauses_marked_verified"], 0)
            self.assertEqual(second["reviews_inserted"], 0)
            self.assertEqual(second["skipped_already_applied"], len(self.overlay["entries"]))
        finally:
            db.close()
            tmp.cleanup()

    def test_03_human_review_is_never_overwritten(self):
        tmp, db = self._fresh_db()
        try:
            target = next(e for e in self.overlay["entries"] if e["short_id"] == "SH-UMT-2021-5")
            pid = target["policy_id"]
            with db:
                db.execute(
                    "UPDATE Policy SET validity_status='partially_modified' WHERE policy_id=?",
                    (pid,),
                )
                db.execute(
                    "INSERT INTO PolicyReview VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        "human-review-sentinel",
                        pid,
                        target["file_sha256"],
                        "{}",
                        "unknown",
                        None,
                        None,
                        json.dumps({"note": "human review"}),
                        "real-human-reviewer",
                        "2026-12-22T00:00:00+00:00",
                    ),
                )
            with db:
                res = apply_overlay(db, self.overlay)
            self.assertEqual(res["skipped_human_reviewed"], 1)
            row = db.execute("SELECT validity_status FROM Policy WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(row["validity_status"], "partially_modified")
        finally:
            db.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
