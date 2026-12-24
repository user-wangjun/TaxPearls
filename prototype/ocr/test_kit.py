import unittest
from pathlib import Path

from admission import review
from materials import export
from pages import check_return
from schema import field, page
from vat_forms import LAYOUTS
from vat_semantic import classify, read_words


def w(x, y, s):
    return (x - 5, y - 4, x + 5, y + 4, s)


def make_return(vals):
    return page(
        kind="declaration",
        route="native",
        profile="S",
        form={"name": "小规模", "type": "main"},
        fields={
            str(k) + "|本期": field(
                value=v, text=v, item_key=str(k), item_label=None, column_scope="本期"
            )
            for k, v in vals.items()
        },
        alerts=["verify_declaration_identity_period"],
    )


class KitTest(unittest.TestCase):
    def test_no_fabrication(self):
        words = [
            w(50, 10, "增值税申报表一般纳税人"),
            w(100, 30, "栏次"),
            w(240, 30, "一般项目"),
            w(200, 45, "本月数"),
            w(280, 45, "本年累计"),
            w(100, 60, "1"),
            w(200, 60, "11.00"),
            w(200, 75, "22.00"),
            w(100, 90, "2"),
            w(200, 90, "33.00"),
            w(100, 105, "2"),
            w(200, 105, "44.00"),
        ]
        _, fields, st = read_words(words)
        self.assertEqual(fields["2|一般项目本月数"]["value"], "33.00")
        self.assertEqual(st["issues"], ["unassigned_row", "duplicate_tag:2"])
        self.assertEqual(len(st["pending"]), 2)

    def test_class(self):
        for who, k in [("小规模", "S"), ("一般纳税人", "G")]:
            for n, num in enumerate(["一", "二", "1", "2"]):
                self.assertEqual(
                    classify(
                        [w(0, 0, "增值税申报表" + who + "附列资料（" + num + "）")]
                    ),
                    k + str(1 + n % 2),
                )
        self.assertIsNone(classify([w(0, 0, "增值税申报表一般纳税人小规模附表二")]))

    def test_merges(self):
        for tag in ("23", "24", "25"):
            cells = [(c, b) for k, _, c, b in LAYOUTS["S"]["cells"] if k == tag]
            self.assertEqual([c for c, _ in cells], ["本期数", "本年累计"])
            self.assertEqual(cells[0][1][2], cells[1][1][0])

    def test_check(self):
        for v, status in [
            (None, "missing_result"),
            ("0.00", "mismatch"),
            ("-1.00", "match"),
        ]:
            d = make_return({15: "1.00", 16: "2.00", 20: v})
            check_return(d)
            self.assertEqual(d["finance"]["20|本期"]["status"], status)
            self.assertEqual(d["fields"]["20|本期"]["value"], v)

    def test_projection(self):
        d = make_return({15: "0.00", 16: None, 20: "1.00"})
        d["fields"]["20|本期"]["blocked"] = True
        batch = [("test", "declaration", [d])]
        rep = review(batch)
        self.assertNotIn("no_rows", rep["files"][0]["reasons"])
        self.assertEqual(rep["files"][0]["status"], "hold")
        records = export([Path(__file__)], batch, rep)["records"]
        self.assertEqual(
            [r["fields"]["declared_value"] for r in records], ["0.00", None]
        )

    def test_invoice(self):
        fields = {
            k: field(text=v, value=v)
            for k, v in {
                "seller_id": "A",
                "buyer_id": "B",
                "1.net": "-0.30",
                "1.tax": "-0.02",
                "gross": "44.00",
            }.items()
        }
        d = page(kind="invoice", route="native", fields=fields)
        batch = [("test", "invoice", [d])]
        row = export([Path(__file__)], batch, review(batch), tax="B")["records"][0]
        self.assertEqual(row["fields"]["direction"], "input")
        self.assertEqual(row["fields"]["amount_including_tax"], "-0.32")
        self.assertTrue(row["quality"]["requires_source_review"])

    def test_mixed(self):
        s = make_return({1: "1.00"})
        d = dict(s, profile="G")
        result = review([("test", None, [s, d])])
        self.assertIn("mixed_taxpayers", result["files"][0]["reasons"])

    def test_main_in_separate_file(self):
        d = make_return({1: "9.00"})
        other = dict(d, profile="S2", form={"name": "附表", "type": "supplement"})
        item = ("supp", "declaration", [other])
        self.assertIn("missing_main", review([item])["files"][0]["reasons"])
        self.assertNotIn(
            "missing_main", review([item, ("main", None, [d])])["files"][0]["reasons"]
        )

    def test_blur_blocks_even_high_confidence(self):
        from pages import guard_amounts

        d = make_return({15: "555.55"})
        cell = d["fields"]["15|本期"]
        cell["confidence"] = 0.99999
        d["evidence"]["low"] = True
        guard_amounts(d)
        batch = [("example", None, [d])]
        row = export([Path(__file__)], batch, review(batch))["records"][0]
        self.assertIsNone(row["fields"]["declared_value"])
        self.assertEqual(cell["value"], "555.55")
        self.assertIn("declared_value", row["quality"]["withheld_fields"])

    def test_no_derived_gross_from_blocked(self):
        from pages import guard_amounts

        f = {
            k: field(text=v, value=v)
            for k, v in {"1.net": "123.00", "1.tax": "12.30"}.items()
        }
        d = page(kind="invoice", route="ocr", fields=f, evidence={"sharpen": True})
        guard_amounts(d)
        batch = [("test", None, [d])]
        rec = export([Path(__file__)], batch, review(batch))["records"][0]
        self.assertIsNone(rec["fields"]["amount_including_tax"])
        self.assertIsNone(rec["fields"]["tax_amount"])
