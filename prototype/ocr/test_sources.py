from copy import deepcopy
import unittest

from source_preview import preview, NET_TAX_GROSS, TOTALS

TASK = {"tax_no": "S", "start_date": "2026-09-01", "end_date": "2026-09-30"}


def record(kind, source, **fields):
    return {
        "id": source,
        "source": {"file_id": source.split(":")[0]},
        "material_type": kind,
        "fields": fields,
        "context": {"unit": "元"},
        "quality": {"requires_source_review": True, "field_states": {}},
    }


def item(source, line="1", net="10.00", tax="1.00", gross="11.00", number="0" * 20):
    row = record(
        "invoice_detail",
        source,
        invoice_no=number,
        invoice_line_no=line,
        buyer_tax_no="B",
        seller_tax_no="S",
        issue_date="2026-09-01",
        **dict(zip(NET_TAX_GROSS, (net, tax, gross))),
    )
    row["invoice"] = dict(zip(TOTALS, (net, tax, gross)))
    row["context"]["grain"] = "line" if line else "invoice"
    return row


def account(code, name, dr="10.00", cr="10.00", source="A"):
    row = record(
        "account_balance",
        source + ":" + code,
        account_code=code,
        account_name=name,
        current_debit=dr,
        current_credit=cr,
        opening_balance="0.00",
        closing_balance="0.00",
        balance_direction="平",
    )
    row["context"].update(period_start=TASK["start_date"], period_end=TASK["end_date"])
    row["balance"] = {"tax_no": "S", "opening_direction": "平"}
    return row


def run(*records):
    return preview({"task": TASK, "records": records})


class SourceTest(unittest.TestCase):
    def test_repeated_value_distinct_lines(self):
        a, b = item("A:1"), item("A:2", "2")
        summary = item("B", None, "20.00", "2.00", "22.00")
        a["invoice"] = b["invoice"] = summary["invoice"]
        result = run(summary, a, b)
        self.assertFalse(result["issues"])
        self.assertEqual(result["invoice_totals"]["output"]["amount_excluding_tax"], "20.00")
        self.assertEqual(len(result["invoices"][0]["lines"]), 2)
        self.assertIsNone(run(a, summary)["invoice_totals"])
        # A whole-invoice file by itself has no invented detail lines.
        self.assertTrue(run(summary)["invoices"][0]["summary_only"])

    def test_duplicate_across_files_and_conflict(self):
        original = item("A")
        copy = item("B")
        saved = deepcopy(original)
        result = run(copy, original)
        self.assertEqual(result["invoice_totals"]["output"]["count"], 1)
        self.assertEqual(len(result["invoices"][0]["lines"]["1"]["source_ids"]), 2)
        self.assertEqual(original, saved)
        self.assertFalse(result["allow_calculation"])
        copy["fields"]["amount_excluding_tax"] = "10.01"
        self.assertIsNone(run(original, copy)["invoice_totals"])

    def test_unknown_is_not_missing_zero(self):
        for field, value in (
            ("invoice_no", "01234567"),
            ("issue_date", "2026-10-01"),
            ("seller_tax_no", "OTHER"),
            ("tax_amount", None),
            ("direction", "input"),
        ):
            rec = item("A")
            rec["fields"][field] = value
            self.assertIsNone(run(rec)["invoice_totals"], field)
        bad = item("bad")
        bad["quality"]["withheld_fields"] = ["tax_amount"]
        self.assertIsNone(run(item("ok"), bad)["invoice_totals"])

    def test_void_and_red(self):
        red = item("R", "1", "-10.00", "-1.00", "-11.00", "1" * 20)
        red["fields"]["red_letter_status"] = "红字"
        void = item("V", number="2" * 20)
        void["fields"]["void_status"] = "作废"
        result = run(item("A"), red, void)
        self.assertEqual(len(result["invoices"]), 3)
        self.assertEqual(result["invoice_totals"]["output"]["count"], 2)
        self.assertEqual(result["invoice_totals"]["output"]["amount_including_tax"], "0.00")

    def test_hierarchy_and_alias(self):
        a = account("1122", "应收帐款")
        b = account("1122.01", "应收账款-甲")
        c = account("1122.01.03", "应收账款-甲-项目")
        group = run(a, b, c)["ledgers"][0]
        self.assertEqual(group["totals"]["current_debit"], "10.00")
        self.assertEqual(group["accounts"]["1122.01.03"]["level"], 3)
        self.assertEqual(group["accounts"]["1122"]["standard_name"], "应收账款")
        self.assertIsNone(run(a, account("112201", "应收账款", "9.00", "9.00"))["ledgers"])
        self.assertIsNone(run(b, c)["ledgers"])
        self.assertIsNone(run(account("1122", "应付账款"))["ledgers"])

    def test_dimensions_and_units(self):
        a = account("6001", "主营业务收入")
        b = account("6001", "主营业务收入", source="B")
        for row, dept in ((a, "D1"), (b, "D2")):
            row["fields"].update(ledger_id="L", department_code=dept)
        self.assertEqual(len(run(a, b)["ledgers"]), 2)
        b["context"]["unit"] = "万元"
        self.assertIsNone(run(a, b)["ledgers"])

    def test_metrics_zero_and_missing(self):
        a = account("6001", "主营业务收入")
        group = run(a)["ledgers"][0]
        self.assertIsNone(group["metrics"]["营业收入"]["value"])
        group = run(a, account("6051", "其他业务收入", "0.00", "0.00"))["ledgers"][0]
        self.assertEqual(group["metrics"]["营业收入"]["value"], "10.00")

    def test_declaration_columns_and_missing_scope(self):
        a = record("vat_declaration", "A", item_key="11", declared_value="0.00")
        a["context"].update(form_type="main", form_name="主表", column_scope="本月")
        self.assertIsNone(run(a)["declaration_cells"])
        a["context"].update(
            tax_no="S", period_start=TASK["start_date"], period_end=TASK["end_date"]
        )
        b = deepcopy(a)
        b["id"] = "B"
        self.assertEqual(len(run(a, b)["declaration_cells"]), 1)
        b["context"]["column_scope"] = "累计"
        self.assertEqual(len(run(a, b)["declaration_cells"]), 2)
