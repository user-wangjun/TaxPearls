"""Verification tests for the incremental policy-expansion package.

Validates official source provenance, SHA-256 integrity, deduplication, date and
region compatibility, exact clause offsets, isolated SQLite import on top of the
existing `data/public-policy/` snapshot, idempotency, review boundaries, and all
8 required Shanghai/National/Guangdong period & scope retrieval scenarios.
"""
from __future__ import annotations

from datetime import date
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from urllib.parse import urlparse

from src import policy_metadata
from src.kg_retrieval import applicability, keyword_search
from src.policy_paths import check_text_location
from src.public_policy_package import import_package, load_package
from webapp import policy_graph as pg

ROOT = Path(__file__).resolve().parents[1]
BASE_PKG = ROOT / "data" / "public-policy" / "snapshot.json.gz"
EXP_PKG = ROOT / "data" / "policy-expansion" / "snapshot.json.gz"
EXP_MANIFEST = ROOT / "data" / "policy-expansion" / "manifest.json"
EXP_STATS = ROOT / "data" / "policy-expansion" / "stats.json"
DOCS_MANIFEST = ROOT / "docs" / "法规原文" / "增量来源清单.json"

ALLOWED_OFFICIAL_SUFFIXES = (".gov.cn",)


class PolicyExpansionPackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.exp_payload = load_package(EXP_PKG, ROOT)
        cls.base_payload = load_package(BASE_PKG, ROOT)
        cls.exp_manifest = json.loads(EXP_MANIFEST.read_text(encoding="utf-8"))
        cls.docs_manifest = json.loads(DOCS_MANIFEST.read_text(encoding="utf-8"))
        cls.stats = json.loads(EXP_STATS.read_text(encoding="utf-8"))

        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.db_path = Path(cls.tmp.name) / "isolated_kg.sqlite"
        cls.db = sqlite3.connect(cls.db_path)
        cls.db.row_factory = sqlite3.Row
        cls.addClassCleanup(cls.db.close)
        pg.migrate(cls.db)
        cls.db.execute("PRAGMA foreign_keys=ON")
        with cls.db:
            cls.base_import = import_package(cls.db, cls.base_payload, ROOT)
        with cls.db:
            cls.exp_import = import_package(cls.db, cls.exp_payload, ROOT)

    def test_01_official_https_sources_and_no_secrets(self):
        secret_patterns = (
            re.compile(r"sk-[A-Za-z0-9]{20,}"),
            re.compile(r"AIza[0-9A-Za-z\-_]{30,}"),
            re.compile(r"AKIA[0-9A-Z]{16}"),
            re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
        )
        for p in self.exp_payload["tables"]["Policy"]:
            parsed = urlparse(p["source_url"])
            self.assertEqual(parsed.scheme, "https", p["policy_id"])
            self.assertTrue(
                parsed.hostname and parsed.hostname.endswith(ALLOWED_OFFICIAL_SUFFIXES),
                f"Non-.gov.cn host: {p['source_url']}",
            )
            policy_metadata.validate(p)
        manifest_text = DOCS_MANIFEST.read_text(encoding="utf-8")
        for pat in secret_patterns:
            self.assertIsNone(pat.search(manifest_text))

    def test_02_manifest_counts_and_hashes_match(self):
        for table, expected in self.exp_manifest["table_counts"].items():
            self.assertEqual(len(self.exp_payload["tables"][table]), expected)
        self.assertEqual(len(self.exp_payload["originals"]), self.exp_manifest["original_file_count"])
        for orig in self.exp_payload["originals"]:
            path = ROOT / orig["repository_path"]
            self.assertTrue(path.is_file(), orig["repository_path"])
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), orig["sha256"])

    def test_03_no_absolute_paths_or_overlaps_with_baseline(self):
        for doc in self.docs_manifest["documents"]:
            self.assertFalse(Path(doc["raw_path"]).is_absolute())
            self.assertFalse(Path(doc["text_path"]).is_absolute())
            for att in doc.get("attachments", []):
                self.assertFalse(Path(att["path"]).is_absolute())
        self.assertEqual(self.stats["dedup_vs_baseline"]["overlaps"], [])
        self.assertEqual(self.stats["internal_duplicates"]["source_url"], {})

    def test_04_date_logic_and_review_boundaries(self):
        for p in self.exp_payload["tables"]["Policy"]:
            self.assertEqual(p["validity_status"], "unverified", p["policy_id"])
            a, b = p.get("effective_from"), p.get("effective_to")
            if a:
                self.assertEqual(date.fromisoformat(a).isoformat(), a)
            if b:
                self.assertEqual(date.fromisoformat(b).isoformat(), b)
            if a and b:
                self.assertLessEqual(a, b, p["policy_id"])
        for r in self.exp_payload["tables"]["TaxRule"]:
            self.assertEqual(r["review_status"], "candidate")
            self.assertEqual(r["rule_type"], "policy_rule")
        for c in self.exp_payload["tables"]["Condition"]:
            self.assertEqual(c["condition_source"], "pending")
            self.assertIsNotNone(c["source_clause_id"])
        for rel in self.exp_payload["tables"]["Relationship"]:
            self.assertEqual(rel["review_status"], "candidate")

    def test_05_all_clause_text_locations_exact(self):
        orig_map = {o["path"]: ROOT / o["repository_path"] for o in self.exp_payload["originals"]}
        docs_cache = {}
        for c in self.exp_payload["tables"]["Clause"]:
            loc = json.loads(c["source_location"])
            text_file = orig_map[loc["retained_text_path"]]
            data = text_file.read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), loc["text_sha256"])
            check_text_location(loc, data, c["content"], documents=docs_cache)

    def test_06_isolated_import_integrity_and_idempotency(self):
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        base_n = len(self.base_payload["tables"]["Policy"])
        exp_n = len(self.exp_payload["tables"]["Policy"])
        total_n = self.db.execute("SELECT count(*) FROM Policy").fetchone()[0]
        self.assertEqual(total_n, base_n + exp_n)
        # Re-import must be strictly idempotent
        with self.db:
            second = import_package(self.db, self.exp_payload, ROOT)
        for table, count in second["inserted"].items():
            self.assertEqual(count, 0, f"Expected 0 new {table} rows on re-import")
        self.assertEqual(second["preserved"]["Policy"], exp_n)
        # Ensure local review status is never overwritten on re-import
        one_pid = self.exp_payload["tables"]["Policy"][0]["policy_id"]
        with self.db:
            self.db.execute("UPDATE Policy SET validity_status='in_force' WHERE policy_id=?", (one_pid,))
        with self.db:
            import_package(self.db, self.exp_payload, ROOT)
        kept_status = self.db.execute("SELECT validity_status FROM Policy WHERE policy_id=?", (one_pid,)).fetchone()[0]
        self.assertEqual(kept_status, "in_force")
        with self.db:
            self.db.execute("UPDATE Policy SET validity_status='unverified' WHERE policy_id=?", (one_pid,))

    def _find_policy(self, prefix: str) -> dict:
        row = self.db.execute(
            "SELECT * FROM Policy WHERE policy_id LIKE ? LIMIT 1", (prefix + ":organized:%",)
        ).fetchone()
        self.assertIsNotNone(row, f"Missing policy with prefix {prefix}")
        return dict(row)

    def _first_clause(self, policy_id: str) -> dict:
        row = self.db.execute("SELECT * FROM Clause WHERE policy_id=? ORDER BY sort_index LIMIT 1", (policy_id,)).fetchone()
        return dict(row)

    def test_07_shanghai_vs_national_vs_guangdong_region_isolation(self):
        sh_umt = self._find_policy("SH-UMT-2021-5")
        nat_vat_13 = self._find_policy("NAT-VAT-2026-13")
        lingang = self._find_policy("SH-LINGANG-EIT-2025")
        ftz = self._find_policy("SH-FTZ-STAMP-2024")
        gd_gz = self._find_policy("GD-GZ-LAT-2025")
        gd_dbf_guide = self._find_policy("GD-YJ-DBF-GUIDE-2025")
        gd_base = dict(self.db.execute("SELECT * FROM Policy WHERE region_code='CN-GD' LIMIT 1").fetchone())

        # Ordinary Shanghai enterprise CN-31
        self.assertIs(applicability.region_matches(sh_umt["region_code"], "CN-31"), True)
        self.assertIs(applicability.region_matches(nat_vat_13["region_code"], "CN-31"), True)
        self.assertIs(applicability.region_matches(gd_base["region_code"], "CN-31"), False)
        self.assertIs(applicability.region_matches(gd_gz["region_code"], "CN-31"), False)
        # Special zones must NOT directly match ordinary Shanghai CN-31
        self.assertIs(applicability.region_matches(lingang["region_code"], "CN-31"), False)
        self.assertIs(applicability.region_matches(ftz["region_code"], "CN-31"), False)
        # Special zones DO match their own zone code
        self.assertIs(applicability.region_matches(lingang["region_code"], "CN-31-LINGANG"), True)
        self.assertIs(applicability.region_matches(ftz["region_code"], "CN-31-FTZ"), True)
        # Guangdong province guide excludes Shenzhen (CN-44-SZ) via scope_json
        res_sz = applicability.check(
            self._first_clause(gd_dbf_guide["policy_id"]),
            gd_dbf_guide,
            {"tax_type": "SOCIAL_INSURANCE", "region_code": "CN-44-SZ", "period_start": "2025-08-01", "period_end": "2025-08-31", "data_scope": "synthetic"},
            [],
        )
        self.assertEqual(res_sz["status"], "excluded")

    def test_08_period_applicability_2025_vs_2026_jan_vs_2027(self):
        vat_temp = self._find_policy("VAT-TEMP-2017")
        vat_2026_13 = self._find_policy("NAT-VAT-2026-13")
        vat_2026_24 = self._find_policy("NAT-VAT-RETURN-2026-24")
        sh_si_2025 = self._find_policy("SH-SI-BASE-2025")
        sh_si_2026 = self._find_policy("SH-SI-BASE-2026")
        stamp_1988 = self._find_policy("NAT-STAMP-TEMP-1988")
        credit_2014 = self._find_policy("NAT-CREDIT-2014-40")

        def eval_period(policy, tax_type, start, end, region="CN-31"):
            return applicability.check(
                self._first_clause(policy["policy_id"]),
                policy,
                {"tax_type": tax_type, "region_code": region, "period_start": start, "period_end": end, "data_scope": "synthetic"},
                [],
                source_root=cls_dir_of(self.db_path),
            )

        # 2025-01: old VAT reg overlaps; 2026-13 excluded
        self.assertNotEqual(eval_period(vat_temp, "VAT", "2025-01-01", "2025-01-31")["status"], "excluded")
        self.assertEqual(eval_period(vat_2026_13, "VAT", "2025-01-01", "2025-01-31")["status"], "excluded")
        # 2026-01: old VAT reg excluded; 2026-13 overlaps; 2026-24 (2027-01-01) excluded
        self.assertEqual(eval_period(vat_temp, "VAT", "2026-01-01", "2026-01-31")["status"], "excluded")
        self.assertNotEqual(eval_period(vat_2026_13, "VAT", "2026-01-01", "2026-01-31")["status"], "excluded")
        self.assertEqual(eval_period(vat_2026_24, "VAT", "2026-01-01", "2026-01-31")["status"], "excluded")
        # 2026-01 Shanghai social insurance base: 2025 base applies (2025-07 to 2026-06), 2026 base excluded
        self.assertNotEqual(eval_period(sh_si_2025, "SOCIAL_INSURANCE", "2026-01-01", "2026-01-31")["status"], "excluded")
        self.assertEqual(eval_period(sh_si_2026, "SOCIAL_INSURANCE", "2026-01-01", "2026-01-31")["status"], "excluded")
        # Expired historical policies excluded in 2026-01
        sh_sixtwo = self._find_policy("SH-SIXTWO-2019-10")
        self.assertEqual(eval_period(sh_sixtwo, "URBAN_MAINTENANCE", "2026-01-01", "2026-01-31")["status"], "excluded")
        self.assertEqual(eval_period(stamp_1988, "STAMP", "2026-01-01", "2026-01-31")["status"], "excluded")
        self.assertEqual(eval_period(credit_2014, "TAX_ADMIN", "2026-01-01", "2026-01-31")["status"], "excluded")

    def test_09_fts_keyword_retrieval_smoke_for_shanghai_scenarios(self):
        # Verify FTS covers every Clause (base + expansion)
        fts_n = self.db.execute("SELECT count(*) FROM kg_clause_fts").fetchone()[0]
        clause_n = self.db.execute("SELECT count(*) FROM Clause").fetchone()[0]
        self.assertEqual(fts_n, clause_n)

        for term, expected_prefix, limit in [
            ("地方教育附加", "SH-LEDU", 10),
            ("城市维护建设税", "SH-UMT", 10),
            ("印花税纳税期限", "SH-STAMP", 10),
            ("临港新片区", "SH-LINGANG", 10),
            ("农产品批发市场", "NAT-AGRI-MKT", 10),
            ("国内旅客运输服务", "NAT-VAT-2026-13", 10),
            ("长期资产进项税额", "NAT-VAT-2026-15", 10),
            ("机动车销售统一发票", "NAT-VAT-2026-13", 50),
        ]:
            hits = keyword_search.search(self.db, term, keywords=[term], limit=limit)["hits"]
            self.assertTrue(hits, f"No FTS hits for {term}")
            self.assertTrue(
                any(h["policy_id"].startswith(expected_prefix) for h in hits),
                f"Expected prefix {expected_prefix} in FTS hits for {term}: {[h['policy_id'] for h in hits[:15]]}",
            )

        # Ensure applying region_matches for Shanghai CN-31 removes all Guangdong hits
        raw_hits = keyword_search.search(self.db, "机动车销售统一发票", keywords=["机动车销售统一发票"], limit=50)["hits"]
        pid_region = dict(self.db.execute("SELECT policy_id, region_code FROM Policy").fetchall())
        sh_hits = [h for h in raw_hits if applicability.region_matches(pid_region[h["policy_id"]], "CN-31")]
        self.assertTrue(any(h["policy_id"].startswith("NAT-VAT-2026-13") for h in sh_hits))
        self.assertFalse(any(pid_region[h["policy_id"]].startswith(("CN-GD", "CN-44")) for h in sh_hits))

    def test_10_enterprise_rule_mappings_and_overlay_invariants(self):
        # Field completeness and preserve unresolved historical Shenzhen status in observed metadata
        fc = self.stats["field_completeness"]
        self.assertEqual(fc["issuer"]["filled"], 96)
        self.assertEqual(fc["publish_date"]["filled"], 96)
        self.assertEqual(fc["region_code"]["filled"], 96)
        self.assertEqual(fc["tax_type"]["filled"], 96)
        self.assertEqual(fc["applicable_taxpayers"]["filled"], 96)
        self.assertGreaterEqual(fc["document_no"]["filled"], 92)
        self.assertGreaterEqual(fc["effective_from"]["filled"], 94)
        self.assertEqual(self.stats["by_observed_validity"].get("待核验"), 1)

        # Candidate KG rules/metrics/conditions/exceptions must be strictly unique & aligned
        rules = self.exp_payload["tables"]["TaxRule"]
        self.assertEqual(len(rules), len({r["rule_code"] for r in rules}))
        self.assertEqual(len(rules), len(self.exp_payload["tables"]["Metric"]))
        self.assertEqual(len(rules), len(self.exp_payload["tables"]["Condition"]))
        self.assertEqual(len(rules), len(self.exp_payload["tables"]["Exception"]))

        # Verify critical 2026-01 FTZ vs ordinary Shanghai & expired policy exclusions
        def eval_p(prefix, tax_type, start, end, region="CN-31"):
            p = self._find_policy(prefix)
            return applicability.check(
                self._first_clause(p["policy_id"]),
                p,
                {"tax_type": tax_type, "region_code": region, "period_start": start, "period_end": end, "data_scope": "synthetic"},
                [],
                source_root=cls_dir_of(self.db_path),
            )

        self.assertEqual(eval_p("SH-FTZ-STAMP-2024", "STAMP", "2026-01-01", "2026-01-31", "CN-31-FTZ")["status"], "excluded")
        self.assertNotEqual(eval_p("NAT-OFFSHORE-STAMP-2025-10", "STAMP", "2026-01-01", "2026-01-31", "CN-31-FTZ")["status"], "excluded")
        # Parent CN-31 cannot rule out child FTZ -> conservative needs_review (never auto-applicable)
        res_parent = eval_p("NAT-OFFSHORE-STAMP-2025-10", "STAMP", "2026-01-01", "2026-01-31", "CN-31")
        self.assertEqual(res_parent["status"], "needs_review")
        self.assertIn("企业地区或政策地区尚未明确。", res_parent["reasons"])
        # Explicit non-FTZ Shanghai district -> excluded
        self.assertEqual(eval_p("NAT-OFFSHORE-STAMP-2025-10", "STAMP", "2026-01-01", "2026-01-31", "CN-31-JA")["status"], "excluded")
        self.assertEqual(eval_p("SH-SME-2024-4", "MIXED", "2026-01-01", "2026-01-31", "CN-31")["status"], "excluded")
        self.assertEqual(eval_p("SH-CULTURE-FEE-2021-18", "MIXED", "2026-01-01", "2026-01-31", "CN-31")["status"], "excluded")

        # Verify every policy_id and clause_id in docs/规则与政策条款对应表.json exists in combined SQLite DB
        mapping_path = ROOT / "docs" / "规则与政策条款对应表.json"
        mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
        self.assertEqual(mapping["summary"]["exact_clause_mapped"], 31)
        self.assertEqual(mapping["summary"]["policy_catalog_with_match"], 7)

        all_pids = {r[0] for r in self.db.execute("SELECT policy_id FROM Policy").fetchall()}
        all_cids = {r[0] for r in self.db.execute("SELECT clause_id FROM Clause").fetchall()}
        for rm in mapping["rule_mappings"]:
            for link in rm["primary_legal_basis_links"]:
                self.assertIn(link["policy_id"], all_pids, f"{rm['rule_id']} missing {link['policy_id']}")
                self.assertTrue(link["clauses"], rm["rule_id"])
                for cl in link["clauses"]:
                    self.assertIn(cl["clause_id"], all_cids, f"{rm['rule_id']} missing {cl['clause_id']}")
            for link in rm["expansion_supplement_links"]:
                self.assertIn(link["policy_id"], all_pids, f"{rm['rule_id']} missing {link['policy_id']}")
                if link["clause"]:
                    self.assertIn(link["clause"]["clause_id"], all_cids, f"{rm['rule_id']} missing {link['clause']['clause_id']}")


    def test_upgrade_only_changes_known_revisions(self):
        from unittest.mock import patch
        from src.public_policy_package import revision_hash
        policy = next(p for p in self.exp_payload["tables"]["Policy"]
                      if p["policy_id"].startswith("SH-FTZ-STAMP-2024:"))
        pid = policy["policy_id"]
        old = dict(policy, effective_to=None, date_evidence_json="{}")
        change = {"target": revision_hash("Policy", policy), "previous": [revision_hash("Policy", old)]}
        with patch("src.public_policy_package.expansion_revisions", return_value={"changes": {pid: change}}):
            self.db.execute("SAVEPOINT test_upgrade")
            try:
                self.db.execute("UPDATE Policy SET effective_to=NULL,date_evidence_json='{}' WHERE policy_id=?", (pid,))
                import_package(self.db, self.exp_payload, ROOT)
                def stored():
                    return self.db.execute("SELECT * FROM Policy WHERE policy_id=?", (pid,)).fetchone()
                self.assertEqual(stored()["effective_to"], "2025-03-31")
                self.db.execute("UPDATE Policy SET validity_status='in_force', effective_to=NULL, "
                                "date_evidence_json='{}' WHERE policy_id=?", (pid,))
                import_package(self.db, self.exp_payload, ROOT)
                self.assertIsNone(stored()["effective_to"])
                self.assertEqual(stored()["validity_status"], "in_force")
                self.db.execute("UPDATE Policy SET title='local change' WHERE policy_id=?", (pid,))
                with self.assertRaisesRegex(ValueError, "节点内容冲突"):
                    import_package(self.db, self.exp_payload, ROOT)
            finally:
                self.db.execute("ROLLBACK TO test_upgrade")
                self.db.execute("RELEASE test_upgrade")

    def test_version_and_attachments(self):
        policies = {p["policy_id"].split(":")[0]: p for p in self.exp_payload["tables"]["Policy"]}
        land = policies["NAT-LANDUSE-REG-2019"]
        self.assertEqual(land["effective_from"], "2019-03-02")
        self.assertEqual(json.loads(land["date_evidence_json"])["original_effective_from"], "1988-11-01")
        self.assertEqual(self.stats["attachment_extraction_coverage"]["unextracted"], 0)
        clauses = self.exp_payload["tables"]["Clause"]
        self.assertEqual(sum(c["policy_id"].startswith("SH-LINGANG-EIT-2025:") and
                             c["clause_label"].startswith("附件1/第") for c in clauses), 16)
        self.assertTrue(any(c["policy_id"].startswith("GD-YJ-DBF-GUIDE-2025:")
                            and "90%" in c["content"] and c["extraction_status"] == "needs_review" for c in clauses))

    def test_enterprise_links_resolve_and_respect_region_and_period(self):
        from src.kg_retrieval import relation_search, common
        self.assertEqual(len(relation_search.CONTEXT_LINKS), 31)
        for code, ids in relation_search.CONTEXT_LINKS.items():
            self.assertTrue(ids, code)
            hits = relation_search.linked_context(self.db, code)
            self.assertEqual(set(hits), set(ids))
            for cid in ids:
                clause, policy = common.clause_record(self.db, cid)
                self.assertNotIn('前言', clause['clause_label'])
                if not cid.startswith(('SH-', 'NAT-')):
                    continue
                self.assertEqual(policy['validity_status'], 'unverified')
                def decision(region):
                    return applicability.check(clause, policy, {
                        'tax_type': policy['tax_type'], 'region_code': region,
                        'period_start': '2026-01-01', 'period_end': '2026-01-31',
                        'data_scope': 'synthetic'}, [], source_root=self.db_path.parent)['status']
                if cid.startswith('SH-'):
                    self.assertEqual(decision('CN-44'), 'excluded', cid)
                future = cid.startswith(('SH-SI-BASE-2026:', 'SH-VAT-2026-1:', 'NAT-VAT-RETURN-2026-24:',
                                         'SH-UMT-2026-6:', 'SH-LEDU-2026-3:', 'SH-SIXTWO-2019-10:'))
                self.assertEqual(decision('CN-31'), 'excluded' if future else 'needs_review', cid)
        self.assertFalse(relation_search.linked_context(self.db, 'other'))


def cls_dir_of(path: Path) -> Path:
    return path.resolve().parent


if __name__ == "__main__":
    unittest.main()
