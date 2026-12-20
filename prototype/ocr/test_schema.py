import unittest

from schema import FIELD_KEYS, PAGE_KEYS, field, normalize, page, problems

BOX = [[0, 0], [1, 0], [1, 1], [0, 1]]


class SchemaTests(unittest.TestCase):
    def test_page_fields_and_rounding(self):
        f = field(
            text="1,234.00",
            value="1234.00",
            confidence=0.99,
            box_pt=BOX,
            source="digits",
            item_key="1",
            column_scope="本期货物及劳务",
        )
        p = page(
            kind="declaration",
            route="ocr",
            profile="G",
            form={"name": "增值税及附加税费申报表", "type": "main", "title": "增值税"},
            fields={"1|本期货物及劳务": f},
            alerts=["verify_declaration_identity_period"],
            seconds=0.1234567,
        )
        self.assertEqual(problems(p), [])
        self.assertTrue(set(PAGE_KEYS) <= set(p))
        self.assertEqual(list(p["fields"]["1|本期货物及劳务"])[:5], list(FIELD_KEYS))
        self.assertEqual(p["fields"]["1|本期货物及劳务"]["item_key"], "1")
        self.assertEqual(p["seconds"], 0.123457)

    def test_legacy_route_alias_and_missing_defaults(self):
        old = {
            "kind": "invoice",
            "route": "target",
            "profile": "vat",
            "fields": {
                "1.net": {
                    "box_pt": None,
                    "text": "1.00",
                    "confidence": 0.9,
                    "value": "1.00",
                    "source": "digits",
                }
            },
            "alerts": [],
            "evidence": {"header": []},
            "seconds": 0.5,
        }
        new = normalize(old)
        self.assertEqual(new["route"], "ocr")
        self.assertEqual(problems(new), [])
        self.assertIsNone(new["form"])
        self.assertEqual(old["route"], "target")

    def test_problems_flags_missing_and_bad_values(self):
        bad = {
            "kind": "declaration",
            "route": "scan",
            "fields": {"x": {"text": "1", "confidence": "high"}},
            "alerts": ["a"],
        }
        issues = problems(bad)
        self.assertTrue(any("unknown route" in i for i in issues))
        self.assertTrue(any("missing page key" in i for i in issues))
        self.assertTrue(any("x missing value" in i for i in issues))
        self.assertTrue(any("x bad confidence" in i for i in issues))

    def test_abstain_page_is_valid(self):
        p = page(
            kind="unknown",
            route="abstain",
            alerts=["unsupported_header"],
            evidence={"header": [], "columns": []},
        )
        self.assertEqual(problems(p), [])

    def test_unified_page_entry_exists(self):
        import pages

        self.assertTrue(callable(pages.read_page))


if __name__ == "__main__":
    unittest.main()
