import unittest
from unittest.mock import patch

import numpy as np

from money_format import finalize, money
from numeric_route import grade, infer
from reconciliation import check


class MoneyTests(unittest.TestCase):
    def test_currency(self):
        for text, val in [
            ("（￥１２，３４５．６７）", "-12345.67"),
            ("−0.00", "0.00"),
            ("¥-004.02", "-4.02"),
            ("1,000,002.09", "1000002.09"),
        ]:
            self.assertEqual(money(text), val)
        item = {"text": "（￥１，２３４．５０）", "amount": "-1,234.50"}
        finalize([item], [])
        self.assertEqual(item["amount_fen"], -123450)
        self.assertEqual(item["amount"], "-1234.50")
        self.assertEqual(item["display_amount"], "-1,234.50")
        self.assertEqual(item["text"], "（￥１，２３４．５０）")

    def test_ambiguous(self):
        for text in [
            "12,34",
            "510,27",
            "1.200,05",
            "51027",
            "1,000",
            "2026.12.19",
            "12.345",
            "1,2.34",
            "(1.00",
            "(-1.00)",
        ]:
            self.assertIsNone(money(text))
        self.assertEqual(money("(1.200,05)", repair=True), "-1200.05")
        self.assertIsNone(money("51027", repair=True))
        self.assertIsNone(money("12.345", repair=True))
        self.assertIsNone(money("12,34.56", repair=True))

    def test_repair_evidence(self):
        a = np.full((100, 100), 255, np.uint8)
        layout = ("balance", [(0, 5, (25, 24, 70, 48))])

        def run(last):
            views = [
                [("73215", 0.9)],
                [("732,15", 0.97)],
                [("732,15", 0.8)],
                [("732,15", 0.7)],
                [(last, 0.56)],
            ]
            with patch("numeric_route.read", side_effect=views):
                return infer(
                    a,
                    a,
                    layout,
                    1,
                    True,
                    True,
                    lambda: lambda images: ([("730.15", 0.62)], None),
                )

        lines, report, pending = run("732.15")
        self.assertEqual(lines[0]["amount"], "732.15")
        grade(lines, report, pending, True, "hybrid_roi")
        self.assertIn("separator_repaired", lines[0]["flags"])
        self.assertEqual(lines[0]["trust"], "review")
        self.assertIsNone(run("73215"))

    def test_signed(self):
        lines = [
            {"row": 1, "column": k, "amount": v, "confidence": 1}
            for k, v in [
                (4, "8.00"),
                (5, "10.00"),
                (6, "1.00"),
                (7, "13.00"),
                (11, "2.00"),
            ]
        ]
        pair = {1: {"opening": {"label": "借"}, "closing": {"label": "贷"}}}
        audit = check(lines, directions=pair)
        self.assertEqual(audit["status"], "consistent")
        grade(lines, audit, [], False, "hybrid_roi")
        self.assertEqual(lines[0]["trust"], "confirm")
        self.assertEqual(lines[1]["trust"], "trusted")
        pair[1]["closing"]["label"] = "借"
        self.assertEqual(check(lines, directions=pair)["status"], "conflict")
        pair[1]["closing"]["label"] = "平"
        self.assertEqual(check(lines, directions=pair)["status"], "conflict")
        pair[1]["closing"]["label"] = None
        self.assertEqual(check(lines, directions=pair)["status"], "conditional")
