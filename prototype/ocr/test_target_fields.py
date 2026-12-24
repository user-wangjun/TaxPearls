import unittest

from field_mapping import map_lines
from target_fields import check_rows, norm


def fields(**kwargs):
    return {k: {"value": v} for k, v in kwargs.items()}


class LayoutTest(unittest.TestCase):
    def test_account_and_time(self):
        self.assertEqual(norm("4.other", "００１２ ３４５"), "0012345")
        self.assertIsNone(norm("4.other", "001O234"))
        self.assertIsNone(norm("4.time", "25:32:68"))
        self.assertIsNone(norm("4.date", "2026-04-31"))
        self.assertEqual(norm("4.amount", "(1,123.45)"), "-1123.45")
        self.assertEqual(norm("3.price", "8.23450"), "8.23450")

    def test_signed(self):
        values = fields(account="00050", opening="1234.56")
        values.update(
            fields(
                **{
                    "1.date": "2026-01-01",
                    "1.time": "11:05:59",
                    "1.amount": "-23.45",
                    "1.balance": "1211.11",
                    "1.other": "000122",
                    "1.memo": "转账",
                }
            )
        )
        self.assertFalse(check_rows(values, "signed"))
        values["1.balance"]["value"] = "1211.10"
        self.assertIn("1.balance", check_rows(values, "signed"))
        del values["1.memo"]
        self.assertIn("missing:1.memo", check_rows(values, "signed"))

    def test_statement(self):
        values = fields(account="0023", opening="6.00")
        values.update(
            fields(
                **{
                    "1.date": "2026-01-03",
                    "1.income": "2.00",
                    "1.balance": "8.00",
                    "1.party": "乙",
                    "1.memo": "退款",
                }
            )
        )
        self.assertFalse(check_rows(values, "statement"))
        values["1.expense"] = {"value": "2.00"}
        self.assertIn("1.side", check_rows(values, "statement"))

    def test_duplicate(self):
        lines = [
            {
                "box_pt": [[30, 150], [75, 150], [75, 166], [30, 166]],
                "text": "2026/03/01",
            }
        ] * 2
        mapped = map_lines(lines, "signed")
        self.assertIsNone(mapped["1.date"]["value"])
        self.assertTrue(mapped["1.date"]["duplicate"])
