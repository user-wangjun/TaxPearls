import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from openpyxl import Workbook

from admission import scan, offline, review
from cleaning import amount, units, standardize
from materials import export
from schema import field, page, problems


class CleaningTest(unittest.TestCase):
    def test_exact(self):
        for raw, unit, expected in [
            ("（￥１，２００．００）", "元", "-1200.00"),
            ("12, 345. 67", "元", "12345.67"),
            ("-0.00", "元", "0.00"),
            ("51027", "元", "51027.00"),
            ("0.000001", "万元", "0.01"),
            ("-100", "千元", "-100000.00"),
            ("1.500", "亿元", "150000000.00"),
            ("0", "份", "0"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(amount(raw, unit), (expected, "present"))

    def test_ambiguous(self):
        for raw in (
            "510,27",
            "1,23,456.78",
            "1O.00",
            "1 250.00",
            "1.0001",
            "--1.00",
            "(−2.00)",
            "1.2.3",
            "nan",
            "1E5",
            "¥¥30",
        ):
            self.assertEqual(amount(raw, "元"), (None, "invalid"), raw)
        self.assertEqual(amount("1.2", "份"), (None, "invalid"))
        for raw in (None, "—", "", "——"):
            self.assertEqual(amount(raw, "元"), (None, "missing"))

    def test_currency(self):
        self.assertEqual(units(["金额单位：元（列至角分）"]), ("元", None))
        self.assertEqual(units(["单位:万元", "金额单位：元"]), (None, "unit_conflict"))
        self.assertEqual(units(["币种:USD", "单位:元"]), (None, "unsupported_currency"))
        self.assertEqual(units([]), (None, "unit_missing"))

    def test_same_decision(self):
        for route in ("ocr", "native", "xlsx"):
            for raw, candidate, labels, expected, state in [
                ("510,27", "510.27", ["单位:元"], None, "invalid"),
                ("1.00", "1.00", [], None, "withheld"),
                ("0.00", "0.00", ["单位:元"], "0.00", "present"),
                ("", None, ["单位:元"], None, "missing"),
                ("(1.23)", "-1.23", ["单位:万元"], "-12300.00", "present"),
                ("2.00", "2.00", ["单位:元", "单位:万元"], None, "withheld"),
            ]:
                with self.subTest(route=route, raw=raw):
                    d = page(
                        kind="balance",
                        profile="ledger",
                        route=route,
                        fields={
                            "1.debit": field(text=raw, value=candidate, source=route)
                        },
                    )
                    standardize(d, labels)
                    self.assertFalse(problems(d))
                    batch = [("fixture", None, [d])]
                    rec = export([Path(__file__)], batch, review(batch))["records"][0]
                    self.assertEqual(rec["fields"]["current_debit"], expected)
                    self.assertEqual(
                        rec["quality"]["field_states"]["current_debit"], state
                    )
                    self.assertEqual(
                        rec["source"]["fields"]["current_debit"]["raw_value"], raw
                    )
                    self.assertFalse(rec["quality"]["allow_calculation"])

    def test_never_promote_ocr(self):
        for prior, flags in [(None, []), ("108.00", []), ("100.00", ["blur"])]:
            item = field(text="100.00", value=prior, withheld=flags)
            d = page(kind="invoice", route="ocr", fields={"1.net": item})
            standardize(d, ["单位:元"])
            self.assertIsNone(d["fields"]["1.net"]["value"])
            self.assertTrue(d["fields"]["1.net"]["withheld"])

    def test_excel_types(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.xlsx"
            book = Workbook()
            s = book.active
            for row in [
                ["金额单位", "元"],
                ["发票号码", "00001234567890123456"],
                ["开票日期", "2026/1/3"],
                ["服务项目", "数量", "单价", "不含税金额", "税率", "税额"],
                ["测试", "2.000", "1.234567", "510,27", 0.13, 0],
            ]:
                s.append(row)
            s["E5"].number_format = "0%"
            book.save(path)
            d = scan(None, path)[0]
            self.assertEqual(d["route"], "xlsx")
            self.assertFalse(problems(d))
            batch = [("test", None, [d])]
            rec = export([path], batch, review(batch))["records"][0]
            self.assertEqual(rec["fields"]["invoice_no"], "00001234567890123456")
            self.assertEqual(rec["fields"]["issue_date"], "2026-01-03")
            self.assertEqual(rec["fields"]["tax_amount"], "0.00")
            self.assertIsNone(rec["fields"]["amount_including_tax"])
            self.assertEqual(
                rec["quality"]["field_states"]["amount_including_tax"], "withheld"
            )
            self.assertEqual(rec["invoice"]["unit_price"], "1.234567")
            self.assertEqual(rec["invoice"]["tax_rate"], "0.13")
            self.assertEqual(
                rec["source"]["fields"]["amount_excluding_tax"]["position"], "Sheet!D5"
            )
            self.assertEqual(
                rec["quality"]["field_states"]["amount_excluding_tax"], "invalid"
            )
            s["D5"] = "=1+1"
            book.save(path)
            self.assertEqual(scan(None, path)[0]["route"], "abstain")

    def test_offline(self):
        self.assertNotIn("src.ai_transport", sys.modules)
        for event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
            with self.assertRaises(PermissionError):
                offline(event, ())
