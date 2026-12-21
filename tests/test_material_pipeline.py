"""Formal material preparation and outbound boundary, offline synthetic cases."""

import unittest
from io import BytesIO
from openpyxl import Workbook
from tests.test_core_inputs import mapper

from fastapi import HTTPException

from src import core_dedup, core_materials, material_cleaning as clean
from webapp.material_tokens import ACTIVE, MaterialTokens, analyze_task

TASK = dict(
    company_name="合成星光有限公司", tax_no="91350100TEST000001", start_date="2026-01-01", end_date="2026-01-31"
)


def ledger(key, code="6001", value="10.00", book=None):
    return dict(
        id=key,
        source_file_id=key.split("-")[0],
        material_type="account_balance",
        in_scope=True,
        account_code=code,
        account_name="主营业务收入",
        current_credit=value,
        ledger_id=book,
        period_start=TASK["start_date"],
        period_end=TASK["end_date"],
        unit="元",
    )


def bill(key, line=None, net="10.00", gross="11.30"):
    return dict(
        id=key,
        source_file_id="lines" if line else "header",
        material_type="invoice_detail",
        in_scope=True,
        invoice_no="12345678901234567890",
        invoice_line_no=line,
        seller_tax_no=TASK["tax_no"],
        buyer_tax_no="91350100TEST000002",
        direction="output",
        issue_date="2026-01-12",
        unit="元",
        red_letter_status="蓝字",
        void_status="正常",
        amount_excluding_tax=net,
        tax_amount="1.30",
        amount_including_tax=gross,
    )


class CleaningTests(unittest.TestCase):
    def parse_sheet(self, kind, rows):
        wb = Workbook()
        for row in rows:
            wb.active.append(row)
        buf = BytesIO()
        wb.save(buf)
        wb.close()
        db, m = mapper()
        self.addCleanup(db.close)
        core_materials.validate_upload_content(buf.getvalue(), "test.xlsx", kind)
        return core_materials.parse(buf.getvalue(), "test.xlsx", kind, "file", m)

    def test_vertical_ticket_retains_lines_without_counting_again(self):
        rows = [
            ["发票号码", "12345678901234567890"],
            ["开票日期", "2026年01月12日"],
            ["销售方税号", TASK["tax_no"]],
            ["购买方税号", "91350100TEST000002"],
            ["金额合计", "￥10.00"],
            ["税额合计", "￥1.30"],
            ["价税合计", "￥11.30"],
            ["项目名称", "金额", "税额", "税率"],
            ["咨询费", "6.00", "0.78", "13%"],
            ["服务费", "4.00", "0.52", "13%"],
        ]
        doc = self.parse_sheet("invoice_detail", rows)
        self.assertEqual([i["code"] for i in doc["issues"]], ["invoice_status_missing"])
        (record,) = doc["records"]
        self.assertEqual(record["amount_excluding_tax"], "10.00")
        self.assertEqual(record["field_sources"]["amount_excluding_tax"]["position"], "Sheet!B5")
        self.assertEqual(len(record["invoice_lines"]), 2)
        from webapp.core_material_jobs import apply_review

        options = dict(original_name="test.xlsx")
        payload = dict(documents=[], source_options={"file": options})
        apply_review(payload, dict(id="file"), doc)
        self.assertEqual([i["code"] for i in doc["issues"]], ["invoice_status_missing"])
        options["invoice_statuses"] = {record["id"]: dict(red_letter_status="蓝字", void_status="正常")}
        apply_review(payload, dict(id="file"), doc)
        self.assertFalse(doc["issues"])
        self.assertEqual(record["red_letter_status"], "蓝字")
        rows[-1][1] = "4.01"
        other = self.parse_sheet("invoice_detail", rows)
        self.assertIn("invoice_total_conflict", [i["code"] for i in other["issues"]])
        with self.assertRaises(ValueError):
            clean.eligible(other["records"], "amount_excluding_tax")

    def test_vat_numbered_formula_column_and_missing(self):
        rows = [
            ["表名", "增值税及附加税费申报表附列资料（二）（本期进项税额明细）"],
            ["金额单位", "元"],
            ["行次", "项目", "份数", "金额", "税额"],
            ["1=2+3", "（一）认证相符的增值税专用发票", 0, "10.00", None],
        ]
        doc = self.parse_sheet("vat_declaration", rows)
        self.assertEqual(
            [(r["item_key"], r["column_scope"], r["declared_value"]) for r in doc["records"]],
            [("1", "份数", "0"), ("1", "金额", "10.00"), ("1", "税额", None)],
        )
        self.assertEqual([i["code"] for i in doc["issues"]], ["record_fields"])

    def test_matched_books_recomputed_on_edit(self):
        rows = [ledger("xlsx", book="A"), ledger("native"), ledger("scan")]
        proc = dict(records=rows)
        core_dedup.apply(proc, TASK)
        self.assertEqual(sum(map(core_dedup.usable, rows)), 1)
        self.assertIsNone(rows[-1]["ledger_id"])
        rows[-1]["current_credit"] = "10.01"
        core_dedup.apply(proc, TASK)
        self.assertIn("ambiguous_ledger", [i["code"] for i in proc["issues"]])
        with self.assertRaises(ValueError):
            clean.eligible(rows, "current_credit")
        rows[-1]["ledger_id"] = "B"
        core_dedup.apply(proc, TASK)
        self.assertTrue(rows[0]["ledger_ambiguous"])

    def test_hierarchy_and_zero(self):
        rows = [ledger("a"), ledger("a-1", "600101"), ledger("a-2", "600102", "0")]
        core_dedup.apply(dict(records=rows), TASK)
        self.assertEqual(rows[1]["cleaning"]["parent_code"], "6001")
        self.assertEqual(clean.rollup(rows, "current_credit"), rows[:1])
        rows[-1]["current_credit"] = "0.01"
        with self.assertRaises(ValueError):
            clean.rollup(rows, "current_credit")
        rows[0]["withheld_fields"] = ["current_credit"]
        with self.assertRaises(ValueError):
            clean.eligible(rows, "current_credit")
        self.assertEqual(core_materials.number("—"), (None, "missing"))
        self.assertEqual(core_materials.number("０"), ("0", "present"))
        self.assertEqual(core_materials.number("510,27"), (None, "invalid"))
        self.assertEqual(core_materials.number("（1,234.56）"), ("-1234.56", "present"))

    def test_invoice_reconcile_and_hold(self):
        proc = dict(records=[bill("a"), bill("b", "1")])
        core_dedup.apply(proc, TASK)
        self.assertEqual(proc["invoice_summaries"][0]["amount_excluding_tax"], "10.00")
        self.assertEqual(proc["records"][1]["cleaning"]["included_in"], "a")
        proc["records"][1] = bill("b", "1", "9.99", "11.29")
        core_dedup.apply(proc, TASK)
        self.assertFalse(proc["invoice_summaries"])
        with self.assertRaises(ValueError):
            clean.eligible(proc["records"], "amount_excluding_tax")


class TokenTests(unittest.TestCase):
    def test_wire_and_reply(self):
        row = dict(bill("a"), ledger_id=TASK["company_name"], issuer="林小明")
        payload = dict(task=TASK, processing=dict(records=[row]))
        question = f"{TASK['company_name']} 税号 {TASK['tax_no']} {row['invoice_no']} 123.00元 13%"
        body = {
            "问题": question,
            "amount": "13800001111",
            "tax_rate": "13%",
            "remarks": "咨询费 林小明",
            "question": "我司 test@example.org",
        }

        def analyze(package):
            def transport(system, wire, failure):
                for raw in [TASK["company_name"], TASK["tax_no"], row["invoice_no"], row["issuer"], "test@example.org"]:
                    self.assertNotIn(raw, str(wire))
                self.assertEqual(wire["amount"], body["amount"])
                self.assertEqual(wire["tax_rate"], body["tax_rate"])
                self.assertIn("123.00元 13%", wire["问题"])
                self.assertIn(ACTIVE.get().own, wire["question"])
                return {"answer": wire["问题"]}, "offline"

            return ACTIVE.get().call(transport, "policy", package, "failure")

        self.assertEqual(analyze_task(payload, analyze, body)[0]["answer"], question)
        self.assertIsNone(ACTIVE.get())

    def test_reject_replay_and_unissued_alias(self):
        a, b = (MaterialTokens(dict(task=TASK)) for _ in range(2))
        wire = a.protect({"问题": "我司"})
        with self.assertRaises(HTTPException):
            b.restore(wire, b.protect({"问题": "我司"}))
        with self.assertRaises(HTTPException):
            a.restore(wire, {"问题": "普通问题"})
        with self.assertRaises(HTTPException):
            a.protect(wire)
        for unsafe in ({TASK["company_name"]: "金额"}, {"invoice_no": 12345678}):
            with self.assertRaises(HTTPException):
                a.protect(unsafe)
