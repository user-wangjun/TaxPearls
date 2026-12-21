import unittest
from copy import deepcopy
from openpyxl import Workbook
from local_inputs import excel_page
from embedded import extract
from schema import page
from readiness import Book, Controls, Register, assess, scope_errors
from test_sources import account, item
from vat_forms import LAYOUTS

TASK = {
    "company_name": "甲公司",
    "tax_no": "91310000SIM20260901",
    "start_date": "2026-09-01",
    "end_date": "2026-09-30",
}
SHA = "a" * 64


def batch(rows, kind="account_balance"):
    return {
        "task": TASK,
        "sources": [{"file_id": "A", "material_type": kind, "sha256": SHA}],
        "records": rows,
    }


class ReadinessTest(unittest.TestCase):
    def setUp(self):
        self.data = batch(
            [
                account("6001", "主营业务收入"),
                account("6401", "主营业务成本"),
                account("2221", "应交税费", "20.00", "20.00"),
                account("22210101", "进项税额"),
                account("22210105", "销项税额"),
            ]
        )
        for r in self.data["records"]:
            r["balance"].update(tax_no=TASK["tax_no"], company="甲 公司")
        codes = [r["fields"]["account_code"] for r in self.data["records"]]
        self.controls = Controls(
            scope=TASK,
            reviewed=[SHA],
            book=Book(
                exported_codes=codes,
                debit="40",
                credit="40",
                excludes_inactive=True,
                confirmed_inactive=["6051", "6402"],
            ),
        )

    def metrics(self):
        return assess(self.data, self.controls)["fields"]["account_balance"]

    def test_zero_is_movement_only(self):
        raw = deepcopy(self.data)
        out = self.metrics()
        self.assertEqual(out["营业收入"]["value"], "10.00")
        self.assertEqual(out["营业成本"]["zero_movements"], ["6402"])
        self.assertEqual(self.data, raw)
        self.controls.book.confirmed_inactive = ["6051"]
        out = self.metrics()
        self.assertTrue(out["营业收入"]["eligible"])
        self.assertIsNone(out["营业成本"]["value"])
        self.assertTrue(out["账面.销项税额"]["eligible"])
        self.controls.book.excludes_inactive = False
        self.assertFalse(self.metrics()["营业收入"]["eligible"])

    def test_evidence_cannot_override_missing_rows_or_wrong_total(self):
        self.controls.book.confirmed_inactive.append("6001")
        self.assertIn(
            "inactive_evidence_conflict", self.metrics()["营业收入"]["reasons"]
        )
        self.controls.book.confirmed_inactive.pop()
        self.controls.book.debit = "41"
        self.assertIn("book_total_mismatch", self.metrics()["营业收入"]["reasons"])
        self.controls.book.debit = "40"
        self.data["records"].pop(0)
        self.assertIn("book_inventory_mismatch", self.metrics()["营业收入"]["reasons"])

    def test_evidence_bound_to_source_and_task(self):
        self.data["sources"][0]["sha256"] = "b" * 64
        self.assertFalse(self.metrics()["营业收入"]["eligible"])
        self.controls.scope = {**TASK, "end_date": "2026-10-31"}
        self.assertEqual(assess(self.data, self.controls)["fields"], {})
        for key, value in [
            ("tax_no", ""),
            ("company_name", " "),
            ("end_date", "2026-08-31"),
            ("start_date", "2026-09-31"),
        ]:
            self.assertIn(key, scope_errors({**TASK, key: value}))

    def test_invoice_status_and_empty_direction(self):
        r = item("A:1")
        r["fields"].update(
            seller_name="甲公司",
            seller_tax_no=TASK["tax_no"],
            buyer_name="其他公司",
            issue_date=TASK["end_date"],
        )
        data = batch([r], "invoice_detail")
        self.controls.registers = {
            "output": Register(tickets={"0" * 20: "blue"}, net="10", tax="1")
        }

        def totals():
            return assess(data, self.controls)["fields"]

        self.assertTrue(totals()["output"]["tax_amount"]["eligible"])
        self.assertIsNone(totals()["input"]["tax_amount"]["value"])
        self.controls.registers["input"] = Register(tickets={}, net="0", tax="0")
        self.assertEqual(totals()["input"]["tax_amount"]["value"], "0.00")
        self.controls.registers["output"].tickets["0" * 20] = "red"
        self.assertFalse(totals()["output"]["tax_amount"]["eligible"])
        self.controls.registers["output"].tickets["0" * 20] = "blue"
        r["fields"]["void_status"] = "作废"
        self.assertFalse(totals()["output"]["tax_amount"]["eligible"])

    def test_same_number_cannot_enter_both_registers(self):
        sale = item("A:1")
        sale["fields"].update(seller_name="甲公司", seller_tax_no=TASK["tax_no"])
        buy = item("A:2")
        buy["fields"].update(buyer_name="甲公司", buyer_tax_no=TASK["tax_no"])
        data = batch([sale, buy], "invoice_detail")
        register = Register(tickets={"0" * 20: "blue"}, net="10", tax="1")
        self.controls.registers = {"input": register, "output": register}
        out = assess(data, self.controls)
        for direction in ("input", "output"):
            self.assertIn("conflicting_invoice_direction", out["coverage"][direction])
            self.assertFalse(out["fields"][direction]["tax_amount"]["eligible"])

    def test_embedded_scope(self):
        p = page(
            kind="declaration",
            route="ocr",
            profile="G",
            form={"type": "main", "name": "主表"},
        )
        extract(
            p,
            [
                "纳税人识别号（统一社会信用代码）：91310000SIM20260901",
                "税款所属时间：自2026年9月1日至2026年9月30日",
                "纳税人名称：甲公司",
            ],
        )
        self.assertEqual(p["form"]["period_start"], TASK["start_date"])
        self.assertEqual(p["form"]["period_end"], TASK["end_date"])
        self.assertEqual(p["form"]["tax_no"], TASK["tax_no"])
        extract(p, ["税款所属期：2026年10月"])
        self.assertIn("printed_conflict", p["alerts"])

    def test_remarks_cannot_certify_month_or_override_status(self):
        p = page(kind="invoice", route="native", profile="vat")
        extract(
            p,
            [],
            [
                "红字状态：蓝字；发票状态：正常。",
                "发票状态：作废",
                "全期销项汇总：2026-09-01至2026-09-30；发票份数：1；不含税金额：10.00；税额：1.00",
            ],
        )
        self.assertIn("printed_conflict", p["alerts"])
        self.assertNotIn("register", p["evidence"]["printed"])
        self.assertNotIn("void_status", p["evidence"]["printed"])

    def test_excel_remarks(self):
        sheet = Workbook().active
        for key, value in (
            ("备注", "红字状态：蓝字；发票状态：正常。"),
            ("发票号码", "1" * 20),
            ("开票日期", "2026-09-01"),
            ("销售方税号", TASK["tax_no"]),
            ("购买方税号", "91310000SIM20260902"),
            ("金额合计", "￥10.00"),
            ("税额合计", "￥1.00"),
            ("价税合计", "￥11.00"),
        ):
            sheet.append([key, value])
        self.assertEqual(
            excel_page(sheet)["evidence"]["printed"]["void_status"], "正常"
        )

    def test_declaration_excel_metadata(self):
        sheet = Workbook().active
        layout = LAYOUTS["G"]
        sheet.append(["表名", layout["title"]])
        sheet.append(["金额单位", "元"])
        sheet.append(["纳税人识别号", TASK["tax_no"]])
        sheet.append(["纳税人名称", "甲公司"])
        sheet.append(["税款所属期", "2026-09-01至2026-09-30"])
        row, label, col, _ = layout["cells"][0]
        sheet.append(["行次", "项目", col])
        sheet.append([row, label, "10.00"])
        page = excel_page(sheet)
        self.assertEqual(page["form"]["company"], "甲公司")
        self.assertEqual(page["form"]["tax_no"], TASK["tax_no"])
        self.assertEqual(page["form"]["period_end"], TASK["end_date"])
        self.assertIn("incomplete_grid", page["alerts"])
        sheet["B5"] = "unknown"
        with self.assertRaises(ValueError):
            excel_page(sheet)
