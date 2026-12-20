"""Focused fault injection for amount consistency rules."""

import unittest

from reconciliation import check
from recovery import parse


def row(i, cols):
    return [{"row": i, "column": k, "amount": v} for k, v in cols.items()]


class CheckTests(unittest.TestCase):
    def test_negative_invoice_and_wrong_total(self):
        lines = (
            row(1, {"price": "20.00", "amount": "-20.00", "tax": "-1.20"})
            + row(2, {"sum_amount": "-20.00", "sum_tax": "-1.20"})
            + row(3, {"total": "-21.20"})
        )
        self.assertEqual(check(lines)["status"], "consistent")
        lines[-1]["amount"] = "-21.21"
        self.assertEqual(check(lines)["status"], "conflict")
        self.assertEqual(check(lines)["checks"][-1]["difference"], "0.01")
        self.assertEqual(check(lines[:-1])["status"], "incomplete")

    def test_split_sign_and_missing(self):
        lines = row(1, {3: "0.00", 5: "20.00", 6: "20.01", 7: "-0.01"})
        self.assertEqual(check(lines, "split")["status"], "consistent")
        lines[-1]["amount"] = "0.01"
        self.assertEqual(check(lines, "split")["status"], "conflict")
        self.assertEqual(check(lines[:-1], "split")["status"], "incomplete")
        self.assertEqual(len(lines), 4)

    def test_unknown_direction_and_totals(self):
        lines = row(1, {5: "10.00", 6: "6.00", 7: "3.00", 11: "7.00"})
        self.assertEqual(check(lines)["status"], "conditional")
        self.assertEqual(
            check(lines + row(2, {6: "6.00", 7: "6.00", 8: "20.00", 9: "20.00"}))[
                "status"
            ],
            "conditional",
        )
        self.assertEqual(
            check(lines + row(2, {6: "5.00", 7: "6.00", 8: "20.00", 9: "20.00"}))[
                "status"
            ],
            "conflict",
        )
        self.assertEqual(check(lines + lines)["status"], "conflict")
        lines[-1]["amount"] = "6.00"
        self.assertEqual(check(lines)["status"], "conflict")

    def test_fragments(self):
        self.assertEqual(parse("-1.280.00"), "-1,280.00")
        self.assertEqual(parse("(1,200.00)"), "-1,200.00")
        self.assertIsNone(parse("20,00.00"))
        self.assertIsNone(parse("2026.12.19"))


if __name__ == "__main__":
    unittest.main()
