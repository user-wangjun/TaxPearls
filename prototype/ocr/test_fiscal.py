import unittest

from fiscal_fields import extract_fields, normalize_field
from numeric_route import grade
from reconciliation import check


class FiscalTest(unittest.TestCase):
    def test_strings(self):
        for kind, raw, expected in [
            ("invoice_number", "００１２３４５６", "00123456"),
            ("invoice_code", "00010", "00010"),
            ("bank_account", "0001 0203 0004", "000102030004"),
            ("tax_id", "91310000simcus0001", "91310000SIMCUS0001"),
            ("account_code", "001.002.00", "001.002.00"),
            ("unit_price", "￥1,001.00000900", "1001.00000900"),
            ("quantity", "−00.0030", "-0.0030"),
            ("tax_rate", "１３％", "0.13"),
            ("tax_rate", "0.0150", "0.015"),
            ("period", "2026年3月", "2026-03"),
            ("date", "20240229", "2024-02-29"),
            ("date", "2026/3/1", "2026-03-01"),
            ("gross", "(1,234.56)", "-1234.56"),
        ]:
            self.assertEqual(normalize_field(kind, raw)["value"], expected)
        self.assertEqual(normalize_field("tax_rate", "免税")["status"], "category")
        self.assertEqual(normalize_field("tax_rate", "0.0150")["display"], "1.5%")

    def test_invalid(self):
        for kind, x in [
            ("date", "2025-02-29"),
            ("period", "2026-13"),
            ("tax_rate", "13"),
            ("tax_rate", "101%"),
            ("bank_account", "1O23"),
            ("quantity", "1,20"),
            ("amount", "1.00001"),
            ("invoice_number", "1.2E5"),
        ]:
            self.assertEqual(normalize_field(kind, x)["status"], "review")
        with self.assertRaises(TypeError):
            normalize_field("bank_account", 1234)

    def test_extract(self):
        def box(text, x):
            return {
                "text": text,
                "box_pt": [[x, 0], [x + 20, 0], [x + 20, 10], [x, 10]],
            }

        src = [box("发票号码：", 0), box("000123", 23)]
        self.assertEqual(extract_fields(src)[0]["value"], "000123")
        self.assertIsNone(extract_fields([*src, box("0098", 27)])[0]["value"])
        self.assertFalse(extract_fields([box("000123", 0)]))

    def test_annual(self):
        lines = [
            {"row": 1, "column": k, "amount": v, "confidence": 1}
            for k, v in [
                (4, "5.00"),
                (5, "10.00"),
                (6, "1.00"),
                (7, "13.00"),
                (8, "6.00"),
                (9, "13.00"),
                (11, "2.00"),
            ]
        ]
        pair = {1: {"opening": {"label": "借"}, "closing": {"label": "贷"}}}
        audit = check(lines, directions=pair)
        self.assertEqual(audit["status"], "consistent")
        grade(lines, audit, [], False, "hybrid_roi")
        self.assertEqual(lines[0]["verification"], "year_magnitude")
        lines[4]["amount"] = "6.01"
        audit = check(lines, directions=pair)
        self.assertEqual(audit["status"], "conflict")
        grade(lines, audit, [], False, "hybrid_roi")
        self.assertTrue(all(l["trust"] == "review" for l in lines))
