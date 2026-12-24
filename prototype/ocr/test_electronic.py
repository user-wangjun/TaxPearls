import unittest
from pathlib import Path

from admission import review
from electronic import native
from main import pdf
from materials import export


class InvoiceTest(unittest.TestCase):
    def sample(self, wrong=False):
        with pdf.open() as doc:
            p = doc.new_page(width=595.28, height=396.85)

            def put(x, y, s):
                p.insert_text(
                    (x, y + 8),
                    s,
                    fontsize=8,
                    fontname="china-s" if not s.isascii() else "helv",
                )

            for row in [
                (193, 23, "电子发票（普通发票）"),
                (438, 32, "发票号码"),
                (438, 49, "开票日期"),
                (45, 151, "项目名称"),
                (48, 280, "价税合计"),
                (482, 32, "01234567890123456789"),
                (482, 49, "2026-07-01"),
                (57, 96, "买方"),
                (340, 96, "卖方"),
                (153, 123, "123456789012345678"),
                (438, 123, "223456789012345678"),
                (395, 259, "29.00" if wrong else "30.00"),
                (550, 259, "0.90"),
                (178, 278, "叁拾元玖角"),
                (441, 277, "30.90"),
                (91, 368, "测试"),
                (33, 310, "测试备注"),
                (13, 173, "续行"),
            ]:
                put(*row)
            for y, qty, net, tax in [
                (161, "1", "10.00", "0.30"),
                (190, "2", "20.00", "0.60"),
            ]:
                for x, s in [
                    (13, "项目"),
                    (121, "A"),
                    (187, "件"),
                    (273, qty),
                    (335, "10.00"),
                    (402, net),
                    (467, "3%"),
                    (551, tax),
                ]:
                    put(x, y, s)
            return native(p)

    def test_mapping(self):
        d = self.sample()
        self.assertTrue(d["evidence"]["totals_match"])
        batch = [("local", "invoice", [d])]
        rows = export([Path(__file__)], batch, review(batch))["records"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["fields"]["invoice_no"], "01234567890123456789")
        self.assertEqual(rows[0]["invoice"]["item_name"], "项目续行")
        self.assertEqual(rows[1]["fields"]["invoice_line_no"], "2")
        self.assertEqual(rows[1]["invoice"]["quantity"], "2")
        self.assertEqual(rows[1]["invoice"]["remarks"], "测试备注")
        self.assertEqual(rows[1]["fields"]["amount_including_tax"], "20.60")
        self.assertEqual(rows[0]["invoice"]["total_including_tax"], "30.90")
        self.assertEqual(rows[1]["invoice"]["tax_rate"], "0.03")

    def test_conflict(self):
        self.assertIn("total:net", self.sample(True)["alerts"])
