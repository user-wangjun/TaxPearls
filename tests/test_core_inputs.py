"""Business acceptance before tax rules: core inputs, evidence, gaps and tenant ACL."""

import base64
from copy import deepcopy
from dataclasses import replace
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from src import core_materials, core_mapping
from src.input_errors import InputError
from webapp import app as module, material_batches
from webapp.storage import Store

TAX = "91310000123456789A"
OTHER = "91310000987654321B"


def book(
    kind,
    *,
    start="2026-01-01",
    end="2026-01-31",
    tax=TAX,
    direction="销项",
    blank=False,
    form="增值税纳税申报表主表",
    alias=None,
):
    wb = Workbook()
    sheet = wb.active
    sheet.title = (
        "科目余额表" if kind == "account_balance" else form if kind == "vat_declaration" else direction + "发票明细"
    )
    sheet.append([sheet.title])
    sheet.append(["纳税人识别号：" + tax])
    sheet.append([("税款所属期" if kind == "vat_declaration" else "统计期间") + f"：{start} 至 {end}"])
    sheet.append(["金额单位：元"])
    if kind == "account_balance":
        sheet.append(["科目编码", "科目名称", "期初余额", "本期借方", "本期贷方", "期末余额"])
        sheet.append(["1001", "库存现金", "0", "100.0123", None if blank else "20", "80.0123"])
    elif kind == "vat_declaration":
        sheet.append(["项目", "栏次", alias or "本期数"])
        sheet.append(["应税销售额", "1", "100.0123"])
        sheet.append(["销项税额", "11", "13.0016"])
    else:
        sheet.append(["票号", "开具日期", "销方税号", "购方税号", "金额", "税额", "红字状态", "作废状态", "进销项"])
        sheet.append(
            [
                "12345678901234567890",
                start,
                TAX if direction == "销项" else OTHER,
                OTHER if direction == "销项" else TAX,
                "100.0123",
                "13.0016",
                "蓝字",
                "正常",
                direction,
            ]
        )
    raw = BytesIO()
    wb.save(raw)
    wb.close()
    return raw.getvalue()


def mapper():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    core_mapping.migrate(db)
    return db, core_mapping.Mapper(db, "org", "task", "sha")


def pdf_table(kind="vat_declaration"):
    """Constructed PDF fixture with a ruled table and fixed ASCII field names."""
    contents = ["0.5 w"]
    columns = {"vat_declaration":[40, 200, 280, 430], "account_balance":[10, 140, 230, 320, 410, 500],
               "invoice_detail":[10,180,280,400,490]}[kind]
    for x in columns:
        contents.append(f"{x} 600 m {x} 690 l S")
    for y in [600, 630, 660, 690]:
        contents.append(f"{columns[0]} {y} m {columns[-1]} {y} l S")
    rows = [
        (675, ["item_label", "item_key", "declared_value"]),
        (645, ["Sales", "1", "100.0123"]),
        (615, ["Tax", "11", "13.0016"]),
    ] if kind == "vat_declaration" else [
        (675, ["account_name", "opening_balance", "current_debit", "current_credit", "closing_balance"]),
        (645, ["Cash", "10", "100", "20", "90"]),
        (615, ["Bank", "5", "20", "10", "15"]),
    ] if kind == "account_balance" else [
        (675, ["invoice_no", "issue_date", "amount_excluding_tax", "tax_amount"]),
        (645, ["12345678901234567890", "2026-01-15", "100", "13"]),
        (615, ["22345678901234567890", "2026-01-16", "200", "26"]),
    ]
    for y, cols in rows:
        for x, value in zip([n+5 for n in columns], cols):
            contents.append(f"BT /F1 8 Tf {x} {y} Td ({value}) Tj ET")
    content = "\n".join(contents).encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 500 750] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(output)
    output.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for n in offsets[1:]:
        output.extend(f"{n:010} 00000 n \n".encode())
    output.extend(f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return bytes(output)


def invoice_pdf(*, number="12345678901234567890", total="113.00", other_number=None, heading="电子发票（普通发票）"):
    """Chinese ticket with side-by-side parties and item amounts unlike totals."""
    lines = [(40, 710, heading), (40, 680, "发票号码："+number),
             (330, 680, "开票日期：2026年01月15日"),
             (40, 640, "购买方信息"), (330, 640, "销售方信息"),
             (40, 620, "名称：购方企业"), (330, 620, "名称：销方企业"),
             (40, 600, "统一社会信用代码："+OTHER), (330, 600, "统一社会信用代码："+TAX),
             (40, 550, "货物名称 金额 税额"), (40, 530, "商品甲 60.00 7.80"), (40, 510, "商品乙 40.00 5.20"),
             (40, 470, "合 计 ￥100.00 ￥13.00"), (40, 440, "价税合计（小写）￥"+total)]
    if other_number:
        lines.append((40, 400, "发票号码："+other_number))
    return chinese_pdf(lines)


def chinese_pdf(lines, drawing=""):
    content = (drawing + "\n" + "\n".join(f"BT /F1 10 Tf {x} {y} Td <{value.encode('utf-16-be').hex()}> Tj ET" for x,y,value in lines)).encode()
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 640 750] /Resources << /Font << /F1 4 0 R >> >> /Contents 6 0 R >>",
               b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UCS2-H /DescendantFonts [5 0 R] >>",
               b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light /FontDescriptor 7 0 R /CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >> >>",
               f"<< /Length {len(content)} >>\nstream\n".encode()+content+b"\nendstream",
               b"<< /Type /FontDescriptor /FontName /STSong-Light /Flags 6 /FontBBox [-250 -250 1200 1000] /ItalicAngle 0 /Ascent 880 /Descent -120 /CapHeight 880 /StemV 80 >>"]
    output=bytearray(b"%PDF-1.4\n");offsets=[0]
    for i,obj in enumerate(objects,1):
        offsets.append(len(output));output.extend(f"{i} 0 obj\n".encode()+obj+b"\nendobj\n")
    xref=len(output);output.extend(f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        output.extend(f"{offset:010} 00000 n \n".encode())
    output.extend(f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return bytes(output)


def grouped_business_pdf(kind, *, unknown=False):
    """Actual PDF cells with wrapped subheaders, as on native printed forms."""
    title = "科目余额表" if kind == "account_balance" else "增值税纳税申报表主表"
    lines = [(40,710,title), (40,690,"纳税人识别号："+TAX), (40,670,"金额单位：元"),
             (40,650,("会计期间" if kind=="account_balance" else "税款所属期")+"：2026-01-01 至 2026-01-31")]
    columns = [40,150,220,290,360,430,500,570] if kind=="account_balance" else [40,180,290,400]
    drawing = "0.5 w\n"+"\n".join(f"{x} 480 m {x} 630 l S" for x in columns)
    drawing += "\n"+"\n".join(f"40 {y} m {columns[-1]} {y} l S" for y in [480,530,580,630])
    if kind=="account_balance":
        parents=["科目名称","期初余额","","本期发生额","","期末余额",""]
        children=["","借\n方","贷\n方","借\n方","贷\n方","借\n方","贷\n方"]
        values=["现金","10","0","100","20","90","0"]
    else:
        parents=["项目","一般项目",""]
        children=["","本期\n数","本年\n累计数"]
        values=["应税销售额","100","900"]
    if unknown:
        if kind=="account_balance":
            parents[3]="发生额来源"
        else:
            children=["","申报\n值","累计\n值"]
    for x,parent,child,value in zip(columns,parents,children,values):
        if parent:lines.append((x+5,610,parent))
        for offset,part in enumerate(child.split("\n")):
            if part:lines.append((x+5,565-offset*13,part))
        lines.append((x+5,510,value))
    return chinese_pdf(lines,drawing)


def balance_xls():
    from tests.test_legacy_workbooks import record, compound

    rows = [
        ["科目余额表"],
        ["纳税人识别号：" + TAX],
        ["统计期间：2026-01-01 至 2026-01-31"],
        ["金额单位：元"],
        ["科目名称", "期初余额", "本期借方", "本期贷方", "期末余额"],
        ["库存现金", 0, 100.0123, 20, 80.0123],
    ]
    global_records = (
        record(0x809, struct.pack("<HHHH", 0x500, 5, 0, 0))
        + record(0x42, struct.pack("<H", 936))
        + record(0xE0, b"\0" * 16)
        + record(0x4D, b"\0" * 4200)
    )
    name = b"Sheet1"
    start = len(global_records) + 4 + 7 + len(name) + 4
    bound = record(0x85, struct.pack("<IBBB", start, 0, 0, len(name)) + name)
    cells = b""
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            if isinstance(value, str):
                encoded = value.encode("gbk")
                cells += record(0x204, struct.pack("<HHHH", r, c, 0, len(encoded)) + encoded)
            else:
                cells += record(0x203, struct.pack("<HHHd", r, c, 0, value))
    stream = (
        global_records
        + bound
        + record(0xA)
        + record(0x809, struct.pack("<HHHH", 0x500, 0x10, 0, 0))
        + record(0x200, struct.pack("<HHHHH", 0, 6, 0, 5, 0))
        + cells
        + record(0xA)
    )
    return compound(stream)


class CoreParserTests(unittest.TestCase):
    def test_standard_financial_appendices_do_not_become_broken_ledger_rows(self):
        wb = load_workbook(BytesIO(book('account_balance')))
        for name, header, row in [
            ('企业信息', ['项目', '内容'], ['企业名称', '模拟企业']),
            ('利润表', ['项目', '本期金额'], ['营业收入', 100]),
            ('增值税申报', ['项目', '金额'], ['销售额', 100]),
        ]:
            sheet = wb.create_sheet(name); sheet.append(header); sheet.append(row)
        raw = BytesIO(); wb.save(raw); wb.close()
        core_materials.validate_upload_content(raw.getvalue(), '账表.xlsx', 'account_balance')
        result = core_materials.parse(raw.getvalue(), '账表.xlsx', 'account_balance', 'appendices', self.mapper)
        self.assertEqual(len(result['records']), 1)
        self.assertEqual(result['issues'], [])
        self.assertTrue(all(r['source_position'].startswith('科目余额表!') for r in result['records']))

    def setUp(self):
        self.db, self.mapper = mapper()
        self.addCleanup(self.db.close)
        self.task = {
            "id": "task",
            "company_id": "company",
            "tenant_id": "org",
            "tax_no": TAX,
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
            "applicable_forms": [],
        }

    def parse(self, kind, **kwargs):
        return core_materials.parse(book(kind, **kwargs), "资料.xlsx", kind, kind + str(kwargs), self.mapper)

    def complete(self):
        return [
            self.parse("account_balance"),
            self.parse("vat_declaration"),
            self.parse("invoice_detail"),
            self.parse("invoice_detail", direction="进项"),
        ]

    def test_exported_balance_child_labels_preserve_both_sides(self):
        wb = Workbook()
        sheet = wb.active
        sheet.append(["科目代码", "科目名称", "期初余额", None, "本期发生", None, "期末余额", None])
        sheet.append([None, None, "借方余额", "贷方余额", "借方发生", "贷方发生", "借方余额", "贷方余额"])
        sheet.append(["1002", "银行存款", 45, 0, 13, 8, 50, 0])
        sheet.append(["2121", "应付账款", None, 12, 3, 6, 0, 15])
        out = BytesIO()
        wb.save(out)
        doc = core_materials.parse(out.getvalue(), "余额.xlsx", "account_balance", "native", self.mapper)
        first, second = doc["records"]
        self.assertEqual(first["opening_balance"], {"debit": "45", "credit": "0"})
        self.assertEqual((first["current_debit"], first["current_credit"]), ("13", "8"))
        self.assertEqual(first["field_sources"]["current_credit"]["position"], "Sheet!F3")
        self.assertEqual(second["closing_balance"], {"debit": "0", "credit": "15"})
        self.assertEqual(second["value_states"]["opening_balance"], "missing")

    def test_vertical_party_labels_on_two_panel_invoice(self):
        lines = [(40, 700, "电子发票（普通发票）"), (40, 680, "发票号码：12345678901234567890"),
                 (330, 680, "开票日期：2026年01月15日"), (40, 500, "合计 ￥100.00 ￥13.00")]
        for x, role, tax in [(20, "购买方信息", OTHER), (340, "销售方信息", TAX)]:
            lines.extend((x, 650 - i * 13, char) for i, char in enumerate(role))
            lines.append((x + 20, 637, "名称：测试公司"))
            lines.append((x + 20, 611, "纳税人识别号：" + tax))
        doc = core_materials.parse(chinese_pdf(lines), "票.pdf", "invoice_detail", "v", self.mapper)
        row = doc["records"][0]
        self.assertEqual((row["buyer_tax_no"], row["seller_tax_no"]), (OTHER, TAX))
        self.assertTrue(row["requires_source_review"])
        self.assertEqual(sum(i["code"] == "invoice_status_missing" for i in doc["issues"]), 1)

    def test_long_journal_keeps_first_and_last_row_sources(self):
        book_data = Workbook()
        for n in range(10001):
            book_data.active.append([f"凭证{n}"])
        out = BytesIO()
        book_data.save(out)
        doc = core_materials.parse(out.getvalue(), "序时账.xlsx", "supporting_material", "long", self.mapper)
        parts = doc["excerpts"]
        self.assertEqual(parts[0]["source_position"], "Sheet!第1-20行")
        self.assertEqual(parts[-1]["text"], "凭证10000")
        self.assertEqual(sum(len(p["text"].splitlines()) for p in parts), 10001)

    def test_three_materials_ready_and_precision_sources(self):
        result = core_materials.prepare(self.task, self.complete())
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["status"], "ready_for_analysis")
        row = result["records"][0]
        self.assertEqual(row["current_debit"], "100.0123")
        self.assertEqual(row["opening_balance"], "0")
        self.assertEqual(row["field_sources"]["current_debit"]["position"], "科目余额表!D6")
        self.assertEqual(row["raw_record"]["3"], "100.0123")
        self.assertEqual(result["invoice_summaries"][0]["amount_excluding_tax"], "100.0123")
        self.assertEqual(result["evidence_links"]["comparison_status"], "requires_confirmed_rules")

    def test_missing_category_and_main_form_are_blocked(self):
        result = core_materials.prepare(
            self.task, [self.parse("account_balance"), self.parse("vat_declaration", form="附表一")]
        )
        self.assertEqual(result["status"], "needs_completion")
        self.assertTrue({"missing_material", "main_form_gap"} <= {i["code"] for i in result["issues"]})

    def test_blank_is_not_zero(self):
        result = core_materials.prepare(self.task, [self.parse("account_balance", blank=True)])
        row = result["records"][0]
        self.assertIsNone(row["current_credit"])
        self.assertEqual(row["value_states"]["current_credit"], "missing")
        self.assertIn("record_fields", {i["code"] for i in result["issues"]})

    def test_subject_conflict_invoice_roles_and_outside_dates(self):
        docs = self.complete()
        docs[0] = self.parse("account_balance", tax=OTHER)
        docs.append(self.parse("invoice_detail", start="2025-12-01", end="2025-12-31"))
        result = core_materials.prepare(self.task, docs)
        self.assertIn("company_conflict", {i["code"] for i in result["issues"]})
        self.assertNotIn("invoice_company_conflict", {i["code"] for i in result["issues"]})
        self.assertFalse(result["records"][-1]["in_scope"])

    def test_identity_conflicts_include_source_even_before_scope_is_complete(self):
        from webapp.core_inputs import scope_errors, require_scope
        task = {"company_name": "1111", "tax_no": "12312321312", "start_date": "", "end_date": ""}
        documents = [{"id": "scan", "name": "申报扫描.pdf", "material_type": "vat_declaration",
                      "ocr_candidate": True, "source_reviewed": False, "parts": [
                          {"name": "PDF第1页", "quote": "纳税人名称：示例有限公司\n税号：" + TAX,
                           "tax_nos": [TAX]}]}]
        payload = {"task": task, "documents": documents, "processing": {"issues": []}}
        errors = scope_errors(payload)
        self.assertLess(len(errors["company_name"]), 60)
        self.assertIn("查看差异", errors["tax_no"])
        candidates = core_materials.scope_identity_candidates(documents)
        self.assertEqual(candidates["company_name"][0]["value"], "示例有限公司")
        self.assertEqual(candidates["company_name"][0]["sources"][0]["position"], "PDF第1页")
        self.assertTrue(candidates["company_name"][0]["sources"][0]["needs_review"])
        self.assertEqual(task["company_name"], "1111")
        with self.assertRaises(ValueError):
            require_scope(payload)
        task.update(company_name="示例 有限公司", tax_no=TAX.lower())
        self.assertNotIn("company_name", scope_errors(payload))
        self.assertNotIn("tax_no", scope_errors(payload))
        documents[0]["material_type"] = "invoice_detail"
        task.update(company_name="1111", tax_no="12312321312")
        self.assertNotIn("company_name", scope_errors(payload), "invoice counterparties are not task identity")
        self.assertNotIn("tax_no", scope_errors(payload))

    def test_identity_conflicts_do_not_disappear_when_one_source_matches(self):
        from webapp.core_inputs import scope_errors
        task = {"company_name": "示例有限公司", "tax_no": TAX, "start_date": "", "end_date": ""}
        docs = [{"id": str(i), "name": f"来源{i}.xlsx", "material_type": "account_balance", "parts": [
            {"name": "Sheet1", "quote": "企业名称：" + name, "tax_nos": [tax]}]}
            for i, (name, tax) in enumerate([("示例有限公司", TAX), ("另一企业", OTHER)])]
        errors = scope_errors({"task": task, "documents": docs})
        self.assertIn("company_name", errors)
        self.assertIn("tax_no", errors)
        self.assertIn("查看差异", errors["company_name"])
        self.assertLess(len(errors["tax_no"]), 60)

    def test_invoice_identity_matches_either_party_until_direction_is_known(self):
        from webapp.core_inputs import scope_errors
        task = {"company_name": "手填企业", "tax_no": "12312321312", "start_date": "", "end_date": ""}
        record = {"seller_tax_no": TAX, "buyer_tax_no": OTHER, "source_position": "PDF第1页"}
        doc = {"id": "invoice", "name": "发票.pdf", "material_type": "invoice_detail", "records": [record]}
        payload = {"task": task, "documents": [doc]}
        # 发票往来单位只用于缩小选择范围，不能当作企业自身身份阻断检查；
        # 身份冲突由 VAT 规则层作为待核查项输出（见 V12-K32）。
        self.assertNotIn("tax_no", scope_errors(payload), "invoice counterparties never block the check")
        self.assertFalse(core_materials.scope_identity_candidates([doc])["tax_no"][0]["selectable"])
        self.assertNotIn("company_name", scope_errors(payload))
        for tax in [TAX, OTHER]:
            task["tax_no"] = tax
            self.assertNotIn("tax_no", scope_errors(payload))
        record["direction"] = "output"
        self.assertNotIn("tax_no", scope_errors(payload), "invoice identity belongs to the rule layer")
        self.assertTrue(core_materials.scope_identity_candidates([doc])["tax_no"][0]["selectable"])
        record.update(direction=None, buyer_tax_no=None)
        self.assertNotIn("tax_no", scope_errors(payload))

    def test_invoice_side_votes_prefill_enterprise_when_no_header_identity(self):
        second, third = "91310000111111111C", "91310000222222222D"

        def record(direction, seller, buyer, position="票面"):
            return {"direction": direction, "seller_tax_no": seller, "buyer_tax_no": buyer,
                    "source_position": position}

        def invoice(*records):
            return {"id": "inv", "name": "发票.pdf", "material_type": "invoice_detail",
                    "parts": [], "records": list(records)}

        # A decisive majority of input sides prefills the buyer, and the user still confirms.
        task = {"company_name": "", "tax_no": ""}
        core_materials.autofill_scope(task, [invoice(record("input", OTHER, TAX), record("input", second, TAX))])
        self.assertEqual(task["tax_no"], TAX)
        self.assertFalse(task["scope_confirmed"])

        # A tie never guesses; the user picks from the candidates.
        task = {"company_name": "", "tax_no": ""}
        core_materials.autofill_scope(task, [invoice(record("input", OTHER, TAX), record("output", second, third))])
        self.assertEqual(task["tax_no"], "")

        # Unknown direction casts no vote at all.
        task = {"company_name": "", "tax_no": ""}
        core_materials.autofill_scope(task, [invoice(record(None, OTHER, TAX))])
        self.assertEqual(task["tax_no"], "")

        # A header identity always wins over invoice votes.
        task = {"company_name": "", "tax_no": ""}
        header = {"id": "decl", "name": "申报表.xlsx", "material_type": "vat_declaration",
                  "parts": [{"name": "主表", "tax_nos": [third], "quote": ""}]}
        core_materials.autofill_scope(task, [header, invoice(record("input", OTHER, TAX), record("input", second, TAX))])
        self.assertEqual(task["tax_no"], third)

    def test_period_candidates_pair_by_source_and_never_span_unrelated_periods(self):
        a = {"file_id": "a", "position": "主表"}
        b = {"file_id": "b", "position": "主表"}
        c = {"file_id": "c", "position": "主表"}
        task = {"scope_candidates": {
            "start_date": [{"value": "2026-01-01", "sources": [a, b, a]},
                           {"value": "2026-03-01", "sources": [c]},
                           {"value": "2026-02-30", "sources": [a]}],
            "end_date": [{"value": "2026-01-31", "sources": [a]},
                         {"value": "2026-02-28", "sources": [b]},
                         {"value": "2026-03-31", "sources": [c]}]}}
        choices = core_materials.scope_period_candidates(task)
        self.assertEqual([(p["start_date"], p["end_date"], p["sources"]) for p in choices], [
            ("2026-01-01", "2026-01-31", [a]), ("2026-01-01", "2026-02-28", [b]),
            ("2026-03-01", "2026-03-31", [c])])
        self.assertEqual(core_materials.scope_period_candidates({}), [])

    def test_identity_name_stops_at_tax_label_and_duplicate_sources_are_folded(self):
        name = "模拟星澜商贸有限公司"
        quote = f"企业名称：{name} 纳税人识别号：{TAX}\n金额单位：元"
        self.assertEqual(core_materials.entity_names(quote), [name])
        docs = [{"id": "balance", "name": "余额.pdf", "material_type": "account_balance", "parts": [
            {"name": f"第{i}页", "quote": quote, "tax_nos": [TAX]} for i in [1, 2, 2]]},
            {"id": "vat", "name": "申报.xlsx", "material_type": "vat_declaration", "parts": [
                {"name": "主表", "quote": "纳税人名称：模拟 星澜商贸有限公司", "tax_nos": [TAX.lower()]}]},
            {"id": "invoice", "name": "发票.pdf", "material_type": "invoice_detail", "records": [
                {"seller_tax_no": TAX, "buyer_tax_no": f"CUSTOMER{i}", "source_position": f"PDF第{i}页"}
                for i in range(1, 23)]}]
        candidates = core_materials.scope_identity_candidates(docs)
        self.assertEqual(len(candidates["company_name"]), 1)
        self.assertEqual(candidates["company_name"][0]["value"], name)
        self.assertEqual(len(candidates["company_name"][0]["sources"]), 3)
        self.assertEqual(len(candidates["tax_no"]), 1)
        self.assertEqual(candidates["tax_no"][0]["alternatives"], [TAX])
        self.assertEqual(len(candidates["tax_no"][0]["sources"]), 25)
        self.assertNotIn("CUSTOMER", json.dumps(candidates))
        task = {key: "" for key in core_materials.SCOPE_FIELDS}
        core_materials.autofill_scope(task, docs)
        self.assertEqual(task["company_name"], name)

    def test_range_modes_require_complete_calendar_intervals(self):
        base = {"company_name": "企业", "tax_no": TAX}
        self.assertEqual(core_materials.scope_errors(
            {**base, "start_date": "2026-01-01", "end_date": "2026-01-31", "range_kind": "month"}), {})
        self.assertIn("range_kind", core_materials.scope_errors(
            {**base, "start_date": "2026-01-01", "end_date": "2026-02-28", "range_kind": "month"}))
        self.assertEqual(core_materials.scope_errors(
            {**base, "start_date": "2026-01-01", "end_date": "2026-03-31", "range_kind": "quarter"}), {})
        self.assertIn("range_kind", core_materials.scope_errors(
            {**base, "start_date": "2026-02-01", "end_date": "2026-04-30", "range_kind": "quarter"}))
        self.assertEqual(core_materials.scope_errors(
            {**base, "start_date": "2026-01-01", "end_date": "2026-12-31", "range_kind": "year"}), {})
        self.assertIn("range_kind", core_materials.scope_errors(
            {**base, "start_date": "2026-01-01", "end_date": "2026-01-31", "range_kind": "year"}))
        self.assertEqual(core_materials.scope_errors(
            {**base, "start_date": "2026-01-15", "end_date": "2026-02-20", "range_kind": "custom"}), {})
        self.assertIn("range_kind", core_materials.scope_errors(
            {**base, "start_date": "2026-01-01", "end_date": "2026-01-31", "range_kind": "week"}))

    def test_mixed_invoice_file_blocks_and_keeps_out_of_scope_record(self):
        docs = self.complete()
        invoice = docs[2]
        original_id = invoice["records"][0]["id"]
        outside = deepcopy(invoice["records"][0])
        outside.update(id="outside-record", invoice_no="OUTSIDE-2026-02",
                       issue_date="2026-02-15", source_position="Sheet1!A9")
        invoice["records"].append(outside)
        result = core_materials.prepare(self.task, docs)
        codes = {i["code"] for i in result["issues"]}
        self.assertIn("record_outside_scope", codes)
        self.assertIn("mixed_scope_file", codes)
        statuses = {r["id"]: r["scope_status"] for r in result["records"]
                    if r["material_type"] == "invoice_detail"}
        self.assertEqual(statuses[original_id], "in_scope")
        self.assertEqual(statuses["outside-record"], "outside_scope")
        kept = next(r for r in result["records"] if r["id"] == "outside-record")
        self.assertEqual(kept["source_position"], "Sheet1!A9")
        self.assertEqual(kept["date_basis"], "issue_date")
        self.assertFalse(kept["in_scope"])
        self.assertNotIn("outside-record", {rid for group in result["invoice_summaries"]
                                            for rid in group["source_record_ids"]})

    def test_unknown_invoice_date_blocks_and_is_not_in_scope(self):
        docs = self.complete()
        record = docs[2]["records"][0]
        record["issue_date"] = None
        result = core_materials.prepare(self.task, docs)
        self.assertIn("record_date_unknown", {i["code"] for i in result["issues"]})
        kept = next(r for r in result["records"] if r["id"] == record["id"])
        self.assertEqual(kept["scope_status"], "unknown_date")
        self.assertEqual(kept["date_basis"], "issue_date")
        self.assertFalse(kept["in_scope"])

    def test_user_confirmed_period_is_labelled_separately(self):
        docs = self.complete()
        expected = {}
        for record in docs[0]["records"]:
            record["confirmed_metadata"] = {"period_start": "2026-01-01", "period_end": "2026-01-31"}
            expected[record["id"]] = "user_confirmed"
        result = core_materials.prepare(self.task, docs)
        labels = {r["id"]: r["date_source"] for r in result["records"] if r["id"] in expected}
        self.assertEqual(labels, expected)

    def test_months_merge_quarter_and_gap_remains(self):
        self.task["end_date"] = "2026-03-31"
        docs = []
        for start, end in [("2026-01-01", "2026-01-31"), ("2026-02-01", "2026-02-28"), ("2026-03-01", "2026-03-31")]:
            docs.extend(self.parse(kind, start=start, end=end) for kind in ["account_balance", "vat_declaration"])
            for direction in ["进项", "销项"]:
                doc = self.parse("invoice_detail", start=start, end=end, direction=direction)
                doc["records"][0]["invoice_no"] += start
                docs.append(doc)
        self.assertEqual(core_materials.prepare(self.task, docs)["issues"], [])
        docs = [
            d
            for d in docs
            if not (d["material_type"] == "vat_declaration" and d["parts"][0]["period"][0] == "2026-02-01")
        ]
        result = core_materials.prepare(self.task, docs)
        self.assertTrue(any("2026-02-01 至 2026-02-28" in i["message"] for i in result["issues"]))

    def test_duplicates_keep_all_sources_but_count_once_conflict_blocks(self):
        docs = self.complete()
        duplicate = deepcopy(docs[2])
        duplicate["id"] = "duplicate"
        duplicate["sha256"] = "different-source"
        for r in duplicate["records"]:
            r["id"] = "duplicate-record"
            r["source_file_id"] = "duplicate"
        docs.append(duplicate)
        result = core_materials.prepare(self.task, docs)
        self.assertEqual(sum(g["count"] for g in result["invoice_summaries"]), 2)
        self.assertEqual(result["records"][-1]["duplicate_of"], docs[2]["records"][0]["id"])
        duplicate["records"][0]["tax_amount"] = "99"
        self.assertIn("invoice_conflict", {i["code"] for i in core_materials.prepare(self.task, docs)["issues"]})

    def test_applicable_forms_not_invented_and_quarter_not_repeated(self):
        self.task["applicable_forms"] = None
        self.assertIn(
            "forms_unconfirmed", {i["code"] for i in core_materials.prepare(self.task, self.complete())["issues"]}
        )
        self.task["end_date"] = "2026-03-31"
        self.task["applicable_forms"] = ["附表一"]
        doc = self.parse("vat_declaration", end="2026-03-31")
        result = core_materials.prepare(self.task, [doc])
        self.assertEqual(len(result["records"]), 2)
        self.assertIn("missing_form", {i["code"] for i in result["issues"]})

    def test_structured_xml_and_unsafe_entities(self):
        xml = f"<Invoice><InvoiceNumber>0012</InvoiceNumber><IssueDate>2026-01-05</IssueDate><SellerTaxID>{TAX}</SellerTaxID><BuyerTaxID>{OTHER}</BuyerTaxID><TotalAmount>10.01</TotalAmount><TotalTax>1.30</TotalTax><RedFlag>蓝字</RedFlag><VoidFlag>正常</VoidFlag><Items><Item><Name>服务</Name></Item></Items></Invoice>".encode()
        doc = core_materials.parse(xml, "票.xml", "invoice_detail", "xml", self.mapper)
        self.assertEqual(doc["records"][0]["invoice_no"], "0012")
        self.assertEqual(doc["records"][0]["field_sources"]["invoice_no"]["position"], "/Invoice/InvoiceNumber[1]")
        self.assertTrue(any(item["tag"] == "Name" for item in doc["records"][0]["raw_record"]))
        with self.assertRaises(InputError):
            core_materials.parse(
                b'<!DOCTYPE x [<!ENTITY e "boom">]><Invoice/>', "票.xml", "invoice_detail", "bad", self.mapper
            )

    def test_legacy_xls_text_pdf_and_multicolumn_vat_sources(self):
        doc = core_materials.parse(balance_xls(), "余额.xls", "account_balance", "xls", self.mapper)
        self.assertEqual(doc["records"][0]["current_debit"], "100.0123")
        doc = core_materials.parse(pdf_table(), "申报.pdf", "vat_declaration", "pdf", self.mapper)
        self.assertEqual(doc["records"][0]["declared_value"], "100.0123")
        self.assertIn("PDF第1页/表1", doc["records"][0]["source_position"])
        from openpyxl import load_workbook

        wb = load_workbook(BytesIO(book("vat_declaration")))
        s = wb.active
        s.cell(5, 4, "本年累计数")
        s.cell(6, 4, "200.0246")
        s.cell(7, 4, "26.0032")
        out = BytesIO()
        wb.save(out)
        wb.close()
        doc = core_materials.parse(out.getvalue(), "申报.xlsx", "vat_declaration", "wide", self.mapper)
        self.assertEqual(len(doc["records"]), 4)
        self.assertEqual({r["column_scope"] for r in doc["records"]}, {"本期数", "本年累计数"})
        self.assertEqual({r["declared_value"] for r in doc["records"]}, {"100.0123", "13.0016", "200.0246", "26.0032"})

    def test_entirely_unknown_headers_can_use_bounded_ai_mapping(self):
        from openpyxl import load_workbook

        wb = load_workbook(BytesIO(book("account_balance")))
        s = wb.active
        for c, value in enumerate(["编号别名", "账户别名", "开端数值", "借入数值", "贷出数值", "终端数值"], 1):
            s.cell(5, c, value)
        out = BytesIO()
        wb.save(out)
        wb.close()
        targets = [
            "account_code",
            "account_name",
            "opening_balance",
            "current_debit",
            "current_credit",
            "closing_balance",
        ]
        response = {
            "mappings": [
                {"source_column": i, "target_field": target, "status": "mapped", "explanation": "context"}
                for i, target in enumerate(targets)
            ]
        }
        self.mapper.ai = True
        with (
            patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED": "1", "TAXPEARLS_AI_API_KEY": "synthetic"}),
            patch("src.core_mapping.chat_content", return_value=json.dumps(response)) as call,
        ):
            doc = core_materials.parse(out.getvalue(), "全别名.xlsx", "account_balance", "unknown", self.mapper)
        self.assertEqual(doc["issues"], [])
        self.assertEqual(doc["records"][0]["current_debit"], "100.0123")
        self.assertEqual(call.call_count, 1)
        self.assertNotIn(TAX, json.dumps(call.call_args.args[1]))
        self.assertEqual(doc["records"][0]["field_sources"]["current_debit"]["origin"], "ai_candidate")

    def test_printed_vat_sales_grid_keeps_item_and_numbered_columns(self):
        wb = Workbook()
        sheet = wb.active
        sheet.title = "附列资料一"
        sheet.append(["增值税及附加税费申报表附列资料（一）"])
        sheet.append(["（本期销售情况明细）"])
        sheet.append(["项目及栏次", None, None, None, "开具增值税专用发票", None, "开具其他发票", None,
                      "未开具发票", None, "纳税检查调整", None, "合计", None, None, "本期实际扣除金额", "扣除后"])
        sheet.append([None] * 4 + ["销售额", "销项(应纳)税额"] * 5 +
                     ["价税合计", None, "含税(免税)销售额", "销项(应纳)税额"])
        sheet.append([None] * 4 + list(range(1, 9)) + ["9=1+3+5+7", "10=2+4+6+8", "11=9+10", 12, 13, 14])
        sheet.append(["一般计税", "全部征税项目", "13%税率的货物及加工修理修配劳务", 1,
                      0, 0, 100, 13, 0, 0, 0, 0, 100, 13, "——", "——", "——", "——"])
        buf = BytesIO()
        wb.save(buf)
        doc = core_materials.parse(buf.getvalue(), "销售.xlsx", "vat_declaration", "sales", self.mapper)
        self.assertEqual(doc["issues"], [])
        self.assertEqual(len(doc["records"]), 10)
        sale = next(r for r in doc["records"] if r["column_scope"] == "其他发票销售额")
        self.assertEqual((sale["item_key"], sale["item_label"], sale["declared_value"]),
                         ("1", sheet["C6"].value, "100"))
        self.assertEqual(sale["source_position"], "附列资料一!G6")

    def test_pending_invoice_section_heading_is_not_an_amount(self):
        wb = Workbook()
        sheet = wb.active
        sheet.append(["增值税及附加税费申报表附列资料（二）（本期进项税额明细）"])
        sheet.append(["项目", "栏次", "份数", "金额", "税额"])
        sheet.append(["（一）认证相符的增值税专用发票", 24, "——", "——", "——"])
        sheet.append(["期初已认证相符但未申报抵扣", 25, 1, 100, None])
        buf = BytesIO()
        wb.save(buf)
        doc = core_materials.parse(buf.getvalue(), "进项.xlsx", "vat_declaration", "pending", self.mapper)
        self.assertEqual([r["item_key"] for r in doc["records"]], ["25"] * 3)
        self.assertEqual([i["source_position"] for i in doc["issues"]], ["Sheet!E4"])

    def test_native_grouped_headers_keep_balance_sides_and_vat_scopes(self):
        wb = Workbook()
        s = wb.active
        s.title = "科目余额表"
        for row in [
            ["科目余额表"],
            ["纳税人识别号：" + TAX],
            ["统计期间：2026-01-01 至 2026-01-31"],
            ["金额单位：元"],
            ["科目名称", "期初余额", None, "本期发生额", None, "期末余额", None],
            [None, "借方", "贷方", "借方", "贷方", "借方", "贷方"],
            ["库存现金", "10", "0", "20", "5", "25", "0"],
        ]:
            s.append(row)
        out = BytesIO()
        wb.save(out)
        wb.close()
        doc = core_materials.parse(out.getvalue(), "双栏.xlsx", "account_balance", "sides", self.mapper)
        self.assertEqual(doc["issues"], [])
        r = doc["records"][0]
        self.assertEqual(r["opening_balance"], {"debit": "10", "credit": "0"})
        self.assertEqual(r["field_sources"]["opening_balance"]["positions"], ["科目余额表!B7", "科目余额表!C7"])
        wb = Workbook()
        s = wb.active
        s.title = "增值税纳税申报表主表"
        for row in [
            [s.title],
            ["税款所属期：2026-01-01 至 2026-01-31"],
            ["金额单位：元"],
            ["项目", "栏次", "一般项目", None, "即征即退项目", None],
            [None, None, "本期数", "本年累计数", "本期数", "本年累计数"],
            ["销售额", "1", "10", "20", "30", "40"],
        ]:
            s.append(row)
        out = BytesIO()
        wb.save(out)
        wb.close()
        doc = core_materials.parse(out.getvalue(), "分项目.xlsx", "vat_declaration", "scopes", self.mapper)
        self.assertEqual(doc["issues"], [])
        self.assertEqual(
            {r["column_scope"] for r in doc["records"]},
            {"一般项目本期数", "一般项目本年累计数", "即征即退项目本期数", "即征即退项目本年累计数"},
        )

    def test_ocr_untrusted_candidates_require_review_and_no_default_calls(self):
        raw = (Path(__file__).parent / "fixtures" / "materials-scanned.pdf").read_bytes()
        with patch("src.core_materials.chat_content") as call:
            doc = core_materials.parse(raw, "扫描.pdf", "vat_declaration", "scan", self.mapper)
            call.assert_not_called()
            self.assertFalse(doc["records"])
        response = {
            "form_name": "增值税纳税申报表主表",
            "form_type": "main",
            "tax_no": TAX,
            "tax_no_quote": "纳税人识别号：" + TAX,
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "unit": "元",
            "quote": "税款所属期 2026-01",
            "rows": [
                {
                    "item_label": "销售额",
                    "item_key": "1",
                    "declared_value": "10.01",
                    "column_scope": "本期数",
                    "quote": "销售额 10.01",
                }
            ],
        }
        with (
            patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED": "1", "TAXPEARLS_AI_API_KEY": "synthetic"}),
            patch("src.core_materials.chat_content", return_value=json.dumps(response)),
        ):
            doc = core_materials.parse(raw, "扫描.pdf", "vat_declaration", "scan", self.mapper, ocr=True)
        self.assertTrue(doc["ocr_candidate"])
        self.assertEqual(doc["records"][0]["declared_value"], "10.01")
        self.assertIn("ocr_review", {i["code"] for i in doc["issues"]})
        self.assertTrue(doc["records"][0]["requires_source_review"])
        response["rows"][0]["declared_value"] = "99"
        with (
            patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED": "1", "TAXPEARLS_AI_API_KEY": "synthetic"}),
            patch("src.core_materials.chat_content", return_value=json.dumps(response)),
        ):
            doc = core_materials.parse(raw, "扫描.pdf", "vat_declaration", "scan", self.mapper, ocr=True)
        self.assertFalse(doc["records"])
        self.assertIn("ocr_failed", {i["code"] for i in doc["issues"]})

    def test_ocr_disables_inherited_thinking_without_changing_shared_settings(self):
        from src.settings import AISettings
        raw = (Path(__file__).parent / "fixtures" / "materials-scanned.pdf").read_bytes()
        original = AISettings(enabled=True, api_key="synthetic", disable_thinking=False,
                              reasoning_effort="max", reasoning_protocol="deepseek")
        self.mapper.settings = original
        self.mapper.ai = True
        payloads = []

        def response(opener, request, timeout):
            payloads.append(json.loads(request.data))
            return json.dumps({"rows": [], "text": "合成资料"})

        with patch("src.ai_transport._content", side_effect=response):
            for kind in ("vat_declaration", "account_balance", "invoice_detail", "supporting_material"):
                core_materials.parse(raw, "扫描.pdf", kind, kind, self.mapper, ocr=True)
        self.assertEqual(len(payloads), 4)
        self.assertTrue(all(p.get("thinking") == {"type": "disabled"} for p in payloads))
        self.assertTrue(all("reasoning_effort" not in p for p in payloads))
        self.assertEqual(self.mapper.settings, original)
        # The supported OpenRouter protocol must receive its own disable switch.
        self.mapper.settings = replace(original, reasoning_protocol="openrouter")
        with patch("src.ai_transport._content", side_effect=response):
            core_materials.ocr_page(raw, 1, "router", self.mapper)
        self.assertEqual(payloads[-1].get("reasoning"), {"effort": "none"})

    def test_ocr_tax_identity_uses_labelled_source_and_never_infers_missing_identity(self):
        from src.settings import AISettings
        raw = (Path(__file__).parent / "fixtures" / "materials-scanned.pdf").read_bytes()
        self.mapper.settings = AISettings(enabled=True, api_key="synthetic")
        rows = [{"item_label": "销售额", "declared_value": "10.01", "column_scope": "本期数", "quote": "销售额 10.01"}]
        answer = {"rows": rows, "tax_no": None, "quote": "纳税人识别号：" + TAX}
        with patch("src.core_materials.chat_content", return_value=json.dumps(answer)):
            candidate = core_materials.ocr_page(raw, 1, "quoted", self.mapper)
        self.assertEqual(candidate["metadata"]["tax_nos"], [TAX])
        self.assertIn(TAX, candidate["metadata"]["quote"])
        for tax, quote in ((TAX, "税款所属期 2026-01"), (TAX, "税号：" + OTHER),
                           (None, "税号：无法辨认"), (None, "发票号码：" + TAX)):
            with self.subTest(tax=tax, quote=quote), patch("src.core_materials.chat_content", return_value=json.dumps(
                    {"rows": rows, "tax_no": tax, "tax_no_quote": quote, "quote": "合成表头"})):
                candidate = core_materials.ocr_page(raw, 1, "missing", self.mapper)
            self.assertEqual(candidate["metadata"]["tax_nos"], [])
            self.assertEqual(candidate["records"][0]["declared_value"], "10.01")
            self.assertIn("ocr_identity_missing", {i["code"] for i in candidate["issues"]})
        # Manual source review may accept task-assigned ownership without
        # pretending the document independently supplied a tax ID.
        from webapp.core_material_jobs import apply_review
        document = {"id": "missing", "material_type": "vat_declaration", "ocr_candidate": True,
                    "records": candidate["records"], "parts": [candidate["metadata"]], "issues": candidate["issues"]}
        payload = {"documents": [], "source_options": {"missing": {"source_reviewed": True, "original_name": "扫描.pdf"}}}
        reviewed = apply_review(payload, {"id": "missing"}, document)
        self.assertNotIn("ocr_identity_missing", {i["code"] for i in reviewed["issues"]})
        self.assertEqual(reviewed["parts"][0]["tax_nos"], [])

    def test_pdf_invoice_ticket_totals_parties_and_unknown_statuses(self):
        with patch("src.core_materials.chat_content") as model:
            doc = core_materials.parse(invoice_pdf(), "电子发票.pdf", "invoice_detail", "ticket", self.mapper, ocr=True)
            model.assert_not_called()
        self.assertEqual(len(doc["records"]), 1, doc)
        record = doc["records"][0]
        self.assertEqual(record["invoice_no"], "12345678901234567890")
        self.assertEqual(record["issue_date"], "2026-01-15")
        self.assertEqual((record["seller_tax_no"], record["buyer_tax_no"]), (TAX, OTHER))
        self.assertEqual((record["amount_excluding_tax"], record["tax_amount"], record["amount_including_tax"]), ("100.00", "13.00", "113.00"))
        self.assertIsNone(record["red_letter_status"])
        self.assertIsNone(record["void_status"])
        self.assertFalse(core_mapping.is_vat_special_invoice(record.get("invoice_type")))
        self.assertTrue(record["requires_source_review"])
        self.assertIn("PDF第1页", record["field_sources"]["invoice_no"]["position"])
        self.assertIn("合计", record["field_sources"]["tax_amount"]["quote"])
        self.assertEqual(doc["parts"][0]["tax_nos"], [])
        self.assertIsNone(doc["parts"][0]["period"])
        self.assertIn("invoice_status_missing", {i["code"] for i in doc["issues"]})
        checked = core_materials.prepare(self.task, [doc])
        self.assertEqual(checked["records"][0]["direction"], "output")
        self.assertIn("invoice_coverage_gap", {i["code"] for i in checked["issues"]})

        heading = "电子发票（增值税专用发票）"
        special = core_materials.parse(invoice_pdf(heading=heading), "专票.pdf", "invoice_detail", "special", self.mapper)
        self.assertEqual(special["records"][0]["invoice_type"], heading)
        self.assertEqual(special["records"][0]["field_sources"]["invoice_type"]["quote"], heading)

    def test_pdf_invoice_conflicting_totals_and_multiple_tickets_block(self):
        doc = core_materials.parse(invoice_pdf(total="114.00"), "票.pdf", "invoice_detail", "bad", self.mapper)
        self.assertIn("invoice_total_conflict", {i["code"] for i in doc["issues"]})
        doc = core_materials.parse(invoice_pdf(other_number="22345678901234567890"), "票.pdf", "invoice_detail", "multi", self.mapper)
        self.assertFalse(doc["records"])
        self.assertIn("pdf_ambiguous", {i["code"] for i in doc["issues"]})

    def test_multipage_invoice_sources_duplicate_once_and_pdf_listing_status_gap(self):
        import pypdfium2
        output=BytesIO()
        with pypdfium2.PdfDocument.new() as merged, pypdfium2.PdfDocument(invoice_pdf()) as ticket:
            merged.import_pages(ticket)
            merged.import_pages(ticket)
            merged.save(output)
        doc=core_materials.parse(output.getvalue(),"两页.pdf","invoice_detail","multi",self.mapper)
        self.assertEqual(len(doc["records"]),2)
        self.assertIn("PDF第2页",doc["records"][1]["source_position"])
        result=core_materials.prepare(self.task,[doc])
        self.assertIn("duplicate_invoice",{i["code"] for i in result["notices"]})
        self.assertEqual(result["invoice_summaries"][0]["count"],1)
        doc=core_materials.parse(pdf_table("invoice_detail"),"发票清单.pdf","invoice_detail","grid",self.mapper)
        self.assertEqual(len(doc["records"]),2,doc)
        self.assertNotIn("record_fields",{i["code"] for i in doc["issues"]})
        self.assertNotIn("missing_columns",{i["code"] for i in doc["issues"]})
        self.assertIn("invoice_status_missing",{i["code"] for i in doc["issues"]})

    def test_balance_pdf_table_and_scanned_business_candidates(self):
        doc = core_materials.parse(pdf_table("account_balance"), "余额.pdf", "account_balance", "balance", self.mapper)
        self.assertEqual(len(doc["records"]), 2, doc)
        self.assertEqual(doc["records"][0]["closing_balance"], "90")
        raw = (Path(__file__).parent / "fixtures" / "materials-scanned.pdf").read_bytes()
        for kind, row in [("account_balance", {"account_name":"现金", "opening_balance":"10", "current_debit":"100", "current_credit":"20", "closing_balance":"90"}),
                          ("invoice_detail", {"invoice_no":"12345678901234567890", "issue_date":"2026-01-15", "seller_tax_no":TAX,"buyer_tax_no":OTHER,"amount_excluding_tax":"100", "tax_amount":"13"})]:
            answer={"unit":"元", "rows":[{"fields":row,"quotes":{key:value for key,value in row.items()}}]}
            with self.subTest(kind=kind), patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED":"1", "TAXPEARLS_AI_API_KEY":"synthetic"}), patch("src.core_materials.chat_content",return_value=json.dumps(answer)):
                doc=core_materials.parse(raw,"扫描.pdf",kind,"scan-"+kind,self.mapper,ocr=True)
            self.assertEqual(len(doc["records"]),1,doc)
            self.assertTrue(doc["records"][0]["requires_source_review"])
            self.assertIn("ocr_review",{i["code"] for i in doc["issues"]})
        answer["rows"][0]["quotes"]["tax_amount"]="其他金额 99"
        with patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED":"1", "TAXPEARLS_AI_API_KEY":"synthetic"}), patch("src.core_materials.chat_content",return_value=json.dumps(answer)):
            doc=core_materials.parse(raw,"扫描.pdf","invoice_detail","bad",self.mapper,ocr=True)
        self.assertFalse(doc["records"])
        self.assertIn("ocr_failed",{i["code"] for i in doc["issues"]})

    def test_other_two_pdf_uploads_preserve_wrapped_group_headers(self):
        for kind in ["account_balance", "vat_declaration"]:
            with self.subTest(kind=kind), patch("src.core_materials.chat_content") as model:
                doc=core_materials.parse(grouped_business_pdf(kind),kind+".pdf",kind,kind,self.mapper,ocr=True)
                model.assert_not_called()
                self.assertEqual(doc["issues"],[],doc)
                if kind=="account_balance":
                    self.assertEqual(len(doc["records"]),1)
                    self.assertEqual(doc["records"][0]["opening_balance"],{"debit":"10","credit":"0"})
                    self.assertEqual(doc["records"][0]["closing_balance"],{"debit":"90","credit":"0"})
                else:
                    self.assertEqual({r["column_scope"]:r["declared_value"] for r in doc["records"]},
                                     {"一般项目本期数":"100","一般项目本年累计数":"900"})

    def test_other_two_partial_pdf_tables_use_ocr_and_keep_gaps_when_unavailable(self):
        balance={"account_name":"现金","opening_balance":"10","current_debit":"100","current_credit":"20","closing_balance":"90"}
        for kind in ["account_balance", "vat_declaration"]:
            raw=grouped_business_pdf(kind,unknown=True)
            answer={"tax_no":TAX,"tax_no_quote":"税号："+TAX,"period_start":"2026-01-01","period_end":"2026-01-31","unit":"元","quote":"来源表头"}
            if kind=="account_balance":
                answer["rows"]=[{"fields":balance,"quotes":balance}]
                field="current_debit"
            else:
                answer.update(form_name="增值税纳税申报表主表",form_type="main",rows=[{"item_label":"应税销售额","declared_value":"100","column_scope":"一般项目本期数","quote":"应税销售额 100"}])
                field="declared_value"
            with self.subTest(kind=kind), patch.dict(os.environ,{"TAXPEARLS_AI_ENABLED":"1","TAXPEARLS_AI_API_KEY":"synthetic"}),patch("src.core_materials.chat_content",return_value=json.dumps(answer)) as model:
                doc=core_materials.parse(raw,"非标准.pdf",kind,"partial-"+kind,self.mapper,ocr=True)
                self.assertEqual(model.call_count,1)
                self.assertTrue(doc["ocr_candidate"],doc)
                self.assertEqual(doc["records"][0][field],"100")
                self.assertEqual({i["code"] for i in doc["issues"]},{"ocr_review"})
                self.assertTrue(doc["records"][0]["requires_source_review"])
            with patch.dict(os.environ,{"TAXPEARLS_AI_ENABLED":"0"}),patch("src.core_materials.chat_content") as model:
                doc=core_materials.parse(raw,"非标准.pdf",kind,"no-model-"+kind,self.mapper,ocr=True)
                model.assert_not_called()
                self.assertNotIn("ocr_candidate",doc)
                self.assertTrue(doc["records"])
                self.assertIsNone(doc["records"][0].get(field))
                self.assertTrue({"missing_columns","ocr_unavailable"}<={i["code"] for i in doc["issues"]})


class MappingTests(unittest.TestCase):
    def setUp(self):
        self.db, _ = mapper()
        self.addCleanup(self.db.close)

    def resolve(self, sha, target="declared_value"):
        mapper = core_mapping.Mapper(self.db, "org", "task", sha, ai=True)
        response = json.dumps(
            {
                "mappings": [
                    {"source_column": 1, "target_field": target, "status": "mapped", "explanation": "column context"}
                ]
            }
        )
        with (
            patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED": "1", "TAXPEARLS_AI_API_KEY": "synthetic"}),
            patch("src.core_mapping.chat_content", return_value=response) as call,
        ):
            result = mapper.resolve("vat_declaration", ["项目", "本期申报值"], "main", [["收入", "12.345"]])
            return result, call

    def test_five_distinct_hashes_promote_repeated_hash_does_not(self):
        for _ in range(5):
            self.resolve("same")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM core_mapping_observations").fetchone()[0], 1)
        for i in range(4):
            self.resolve("independent" + str(i))
        result, call = self.resolve("sixth")
        self.assertEqual(result[1]["origin"], "promoted")
        call.assert_not_called()

    def test_same_source_candidate_survives_local_reparse_without_cross_source_reuse(self):
        self.resolve("original")
        with patch("src.core_mapping.chat_content") as call:
            for ai in [False, True]:
                m = core_mapping.Mapper(self.db, "org", "task", "original", ai=ai)
                result = m.resolve("vat_declaration", ["项目", "本期申报值"], "main", [["收入", "12.345"]])
                self.assertEqual(result[1]["origin"], "ai_candidate")
                self.assertEqual(result[1]["independent_sources"], 1)
            for org, sha, context in [("org", "different", "main"), ("foreign", "original", "main"),
                                      ("org", "original", "supplement")]:
                m = core_mapping.Mapper(self.db, org, "task", sha)
                self.assertNotIn(1, m.resolve("vat_declaration", ["项目", "本期申报值"], context, [["收入", "12.345"]]))
            call.assert_not_called()

    def test_mapping_conflict_never_promotes_and_values_not_sent(self):
        _, call = self.resolve("one")
        self.assertNotIn("12.345", json.dumps(call.call_args.args[1]))
        self.resolve("two", "item_key")
        for i in range(6):
            result, _ = self.resolve(str(i))
        self.assertNotIn(1, result)

    def test_known_alias_never_calls_ai_ambiguous_duplicate_unmatched(self):
        m = core_mapping.Mapper(self.db, "org", "task", "sha", ai=True)
        with patch("src.core_mapping.chat_content") as call:
            result = m.resolve("account_balance", ["科目名称", "期初余额", "期末余额"], "account_balance", [])
            self.assertEqual(len(result), 3)
            call.assert_not_called()
            result = m.resolve("vat_declaration", ["本期数", "本月数"], "main", [])
            self.assertEqual(result, {})


class CoreAPITests(unittest.TestCase):
    def test_legacy_invoice_records_edit_without_reparse_and_keep_bound_sources(self):
        task = self.create()
        url = '/api/enterprise/input-tasks/' + task['id']
        response = self.client.post(url + '/files', data={'expected_revision': str(task['revision']), 'material_type': 'invoice_detail'},
            files={'files': ('旧发票.pdf', invoice_pdf())})
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        # Emulate a retained pre-queue revision, with no new parse fingerprint.
        old = deepcopy(material_batches.read(self.store, self.admin, task['id'])['versions'][-1]['payload'])
        old['documents'][0].pop('parse_fingerprint', None)
        material_batches.append_revision(self.store, self.admin, task['id'], task['revision'], 'edit', old)
        task = self.client.get(url).json()
        doc = task['documents'][0]
        self.assertTrue(doc.get('parse_fingerprint', '').startswith('legacy:'), doc.keys())
        fid, rid = doc['id'], doc['records'][0]['id']
        original = deepcopy(doc['records'][0])
        with patch('src.core_materials.parse', side_effect=AssertionError('legacy review must not reparse')) as parser:
            for edits in ({rid: {'amount_excluding_tax': '120.00', 'amount_including_tax': '133.00'}}, {}):
                response = self.client.post(url + '/prepare', json={'expected_revision': task['revision'],
                    'source_options': {fid: {'record_corrections': edits, 'corrections_fingerprint': doc['parse_fingerprint'], 'source_reviewed': True}}})
                self.assertEqual(response.status_code, 200, response.text)
                task = response.json()
                record = task['documents'][0]['records'][0]
                self.assertEqual(record['amount_excluding_tax'], '120.00' if edits else original['amount_excluding_tax'])
                self.assertEqual(record['raw_record'], original['raw_record'])
                if edits:
                    self.assertEqual(record['parsed_values']['amount_excluding_tax'], original['amount_excluding_tax'])
                    self.assertEqual(record['field_sources']['amount_excluding_tax']['origin'], 'user_correction')
                self.assertEqual(self.client.get(url).json()['documents'][0]['records'][0], record)
            parser.assert_not_called()

    def test_independent_review_never_writes_a_claim_and_is_revision_bound(self):
        task = self.upload(self.create(), "vat_declaration")
        base = "/api/enterprise/input-tasks/" + task["id"]
        doc = task["documents"][0]
        row = doc["records"][0]
        spec = dict(file_id=doc["id"], record_id=row["id"], field="declared_value", reason="金额有疑问")

        def prepare(rev, **kwargs):
            return self.client.post(base + "/prepare", json=dict(expected_revision=rev, **kwargs))

        self.assertEqual(prepare(task["revision"], reinspection=dict(spec, value="95")).status_code, 422)
        with patch("src.core_materials.parse", wraps=core_materials.parse) as parse:
            result = prepare(task["revision"], reinspection=spec)
            self.assertEqual(result.status_code, 200, result.text[:160])
            self.assertEqual(parse.call_count, 1)
        same = result.json()
        self.assertEqual(same["reinspection"]["status"], "same", same["reinspection"])
        self.assertEqual(prepare(same["revision"], confirm_review=same["reinspection"]["id"]).status_code, 409)
        changed = prepare(
            same["revision"],
            source_options={
                doc["id"]: {
                    "record_corrections": {row["id"]: {"declared_value": "95"}},
                    "corrections_fingerprint": doc["parse_fingerprint"],
                }
            },
            change_reason="人工核对",
        ).json()
        check = prepare(changed["revision"], reinspection=spec).json()
        self.assertEqual(check["reinspection"]["status"], "different")
        self.assertEqual(check["documents"][0]["records"][0]["declared_value"], "95")
        self.assertEqual(prepare(check["revision"], confirm_review="fake").status_code, 409)
        accepted = prepare(check["revision"], confirm_review=check["reinspection"]["id"])
        self.assertEqual(accepted.status_code, 200, accepted.text[:160])
        final = accepted.json()
        self.assertEqual(final["documents"][0]["records"][0]["declared_value"], row["declared_value"])
        self.assertEqual(prepare(check["revision"], confirm_review=check["reinspection"]["id"]).status_code, 409)
        history = self.client.get(base + "/investigation?rule_id=@task").json()
        self.assertTrue(any(t.get("after") == row["declared_value"] and t.get("operator") for t in history))
        with patch("src.core_materials.parse", side_effect=ValueError("blur")):
            blur = prepare(final["revision"], reinspection=spec).json()
        self.assertEqual(blur["reinspection"]["status"], "unclear")
        self.assertEqual(prepare(blur["revision"], confirm_review=blur["reinspection"]["id"]).status_code, 409)
        removed = prepare(
            blur["revision"], source_options={doc["id"]: {"excluded": True}}, change_reason="原件模糊"
        ).json()
        self.assertFalse(removed["pending_reviews"])
        restored = prepare(
            removed["revision"], source_options={doc["id"]: {"excluded": False}}, change_reason="重新核验"
        ).json()
        self.assertIn(blur["reinspection"]["id"], restored["pending_reviews"])
        history = self.client.get(base + "/investigation?rule_id=@task").json()
        self.assertEqual(history[-1]["reason"], "重新核验")

    def test_record_corrections_persist_restore_and_keep_extracted_sources(self):
        task = self.upload(self.create(), "vat_declaration")
        url = "/api/enterprise/input-tasks/" + task["id"]
        doc = task["documents"][0]
        fid, rid = doc["id"], doc["records"][0]["id"]
        original = deepcopy(doc["records"][0])
        original_bytes = self.client.get(url + "/originals/" + fid).content

        def save(current, edits, **extra):
            return self.client.post(url + "/prepare", json={"expected_revision": current["revision"],
                "source_options": {fid: {"record_corrections": edits,
                    "corrections_fingerprint": doc["parse_fingerprint"], **extra}}})

        response = save(task, {rid: {"declared_value": "12345678901234567890.0123", "column_scope": "一般项目本期数"}})
        self.assertEqual(response.status_code, 200, response.text)
        changed = response.json()
        record = changed["documents"][0]["records"][0]
        self.assertEqual(record["declared_value"], "12345678901234567890.0123")
        self.assertEqual(record["column_scope"], "一般项目本期数")
        self.assertEqual(record["raw_record"], original["raw_record"])
        self.assertEqual(record["parsed_values"]["declared_value"], original["declared_value"])
        self.assertEqual(record["field_sources"]["declared_value"]["origin"], "user_correction")
        self.assertEqual(record["field_sources"]["declared_value"]["extracted_source"], original["field_sources"]["declared_value"])
        self.assertFalse(changed["source_options"][fid]["source_reviewed"])
        self.assertEqual(self.client.get(url).json()["documents"][0]["records"][0], record)
        with patch("src.core_materials.chat_content", side_effect=AssertionError("no repeated AI")):
            refreshed = self.client.post(url + "/prepare", json={"expected_revision": changed["revision"]}).json()
        self.assertEqual(refreshed["documents"][0]["records"][0]["declared_value"], record["declared_value"])
        stale = save(task, {})
        self.assertEqual(stale.status_code, 409)
        restored = save(refreshed, {})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["documents"][0]["records"][0]["declared_value"], original["declared_value"])
        self.assertEqual(restored.json()["documents"][0]["records"][0]["field_sources"], original["field_sources"])
        self.assertEqual(self.client.get(url + "/originals/" + fid).content, original_bytes)

    def test_record_corrections_reject_foreign_fields_invalid_numbers_and_changed_parse(self):
        task = self.upload(self.create(), "vat_declaration")
        doc = task["documents"][0]
        fid, rid = doc["id"], doc["records"][0]["id"]
        url = "/api/enterprise/input-tasks/" + task["id"]
        for edits in ({"foreign": {"declared_value": "1"}}, {rid: {"source_file_id": "foreign"}},
                      {rid: {"declared_value": 1.2}}, {rid: {"declared_value": "NaN"}},
                      {rid: {"declared_value": "1e99"}}, {rid: {"item_label": ""}}):
            with self.subTest(edits=edits):
                response = self.client.post(url + "/prepare", json={"expected_revision": task["revision"],
                    "source_options": {fid: {"record_corrections": edits, "corrections_fingerprint": doc["parse_fingerprint"]}}})
                self.assertEqual(response.status_code, 422, response.text)
        response = self.client.post(url + "/prepare", json={"expected_revision": task["revision"],
            "source_options": {fid: {"record_corrections": {rid: {"declared_value": "9.01"}}, "corrections_fingerprint": "obsolete"}}})
        self.assertEqual(response.status_code, 422, response.text)
        response = self.client.post(url + "/prepare", json={"expected_revision": task["revision"],
            "source_options": {fid: {"corrections_fingerprint": "rebind-without-edits"}}})
        self.assertEqual(response.status_code, 422)
        self.login(self.foreign)
        response = self.client.post(url + "/prepare", json={"expected_revision": task["revision"],
            "source_options": {fid: {"record_corrections": {rid: {"declared_value": "1"}}, "corrections_fingerprint": doc["parse_fingerprint"]}}})
        self.assertEqual(response.status_code, 404)
        self.login(self.admin)
        from webapp.core_material_jobs import apply_review
        changed = deepcopy(doc)
        changed["parse_fingerprint"] = "new-parser"
        payload = {"documents": [doc], "source_options": {fid: {"original_name": doc["name"],
            "record_corrections": {rid: {"declared_value": "9.01"}}, "corrections_fingerprint": doc["parse_fingerprint"], "source_reviewed": True}}}
        reviewed = apply_review(payload, {"id": fid}, changed)
        self.assertEqual(reviewed["records"][0]["declared_value"], doc["records"][0]["declared_value"])
        self.assertIn("correction_stale", {i["code"] for i in reviewed["issues"]})
        self.assertFalse(payload["source_options"][fid]["source_reviewed"])

    def test_ocr_correction_confirmation_reuses_ai_and_invoice_totals_still_validate(self):
        task = self.create()
        url = "/api/enterprise/input-tasks/" + task["id"]
        answer = {"form_name": "增值税纳税申报表主表", "form_type": "main", "tax_no": TAX,
                  "tax_no_quote": "税号：" + TAX, "unit": "元", "period_start": "2026-01-01", "period_end": "2026-01-31",
                  "rows": [{"item_label": "销售额", "declared_value": "211.83", "column_scope": "本期数", "quote": "销售额 211.83"}]}
        with patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED": "1", "TAXPEARLS_AI_API_KEY": "synthetic"}), patch("src.core_materials.chat_content", return_value=json.dumps(answer)) as call:
            response = self.client.post(url + "/files", data={"expected_revision": str(task["revision"]), "material_type": "vat_declaration", "ocr": "1", "mapping_mode": "ai"},
                files={"files": ("扫描.pdf", (Path(__file__).parent / "fixtures" / "materials-scanned.pdf").read_bytes())})
            self.assertEqual(response.status_code, 200, response.text)
            task = response.json()
            doc = task["documents"][0]
            fid, rid = doc["id"], doc["records"][0]["id"]
            for value, reviewed in (("213.83", False), ("213.83", True), ("214.83", False)):
                change = {"record_corrections": {rid: {"declared_value": value}}, "corrections_fingerprint": doc["parse_fingerprint"]}
                if reviewed:
                    change["source_reviewed"] = True
                response = self.client.post(url + "/prepare", json={"expected_revision": task["revision"], "mapping_mode": "ai", "source_options": {fid: change}})
                self.assertEqual(response.status_code, 200, response.text)
                task = response.json()
                self.assertEqual(task["documents"][0]["records"][0]["declared_value"], value)
                self.assertEqual(task["source_options"][fid]["source_reviewed"], reviewed)
                self.assertEqual(task["documents"][0]["records"][0]["requires_source_review"], not reviewed)
                self.assertEqual(call.call_count, 1)
        # Corrections must not bypass invoice arithmetic checks.
        from webapp.core_material_jobs import apply_review, validate_corrections
        invoice_db, invoice_mapper = mapper()
        self.addCleanup(invoice_db.close)
        invoice = core_materials.parse(invoice_pdf(), "票.pdf", "invoice_detail", "ticket", invoice_mapper)
        invoice['parse_fingerprint'] = 'ticket-v1'
        rid = invoice['records'][0]['id']
        edits = validate_corrections(invoice, {rid: {'amount_excluding_tax': '120.00'}})
        payload = {'documents': [], 'source_options': {'ticket': {'original_name': '票.pdf', 'record_corrections': edits, 'corrections_fingerprint': 'ticket-v1'}}}
        reviewed = apply_review(payload, {'id': 'ticket'}, invoice)
        self.assertIn('invoice_total_conflict', {i['code'] for i in reviewed['issues']})
        balance = core_materials.parse(grouped_business_pdf('account_balance'), '余额.pdf', 'account_balance', 'balance', invoice_mapper)
        balance['parse_fingerprint'] = 'balance-v1'
        record = balance['records'][0]
        values = {'opening_balance': {'debit': '10.0123', 'credit': '0'}}
        edits = validate_corrections(balance, {record['id']: values})
        payload = {'documents': [], 'source_options': {'balance': {'original_name': '余额.pdf', 'record_corrections': edits, 'corrections_fingerprint': 'balance-v1'}}}
        revised = apply_review(payload, {'id': 'balance'}, balance)['records'][0]
        self.assertEqual(revised['opening_balance'], {'debit': '10.0123', 'credit': '0'})
        self.assertEqual(revised['opening_balance_debit'], '10.0123')
        self.assertEqual(revised['field_sources']['opening_balance_debit']['origin'], 'user_correction')

    def assert_write_available(self):
        writer = sqlite3.connect(self.store.path, timeout=0.05)
        try:
            writer.execute("BEGIN IMMEDIATE")
        finally:
            writer.rollback()
            writer.close()

    def test_file_parser_does_not_hold_database_write_lock(self):
        task = self.create()
        parse = core_materials.parse

        def parse_without_lock(*args, **kwargs):
            self.assert_write_available()
            return parse(*args, **kwargs)

        with patch("src.core_materials.parse", side_effect=parse_without_lock) as parser:
            self.upload(task, "account_balance")
        parser.assert_called_once()

    def test_mapping_call_does_not_hold_write_lock_and_stale_result_cannot_save(self):
        for change in (None, "revision", "permission"):
            with self.subTest(change=change):
                task = self.create()

                def mapping_response(*args, **kwargs):
                    self.assert_write_available()
                    with self.store.connect() as db:
                        if change == "revision":
                            batch = material_batches._authorize(db, self.admin, task["id"])
                            version = db.execute("SELECT kind,payload_cipher FROM material_revisions WHERE batch_id=? AND revision=?",
                                                 (task["id"], batch["revision"])).fetchone()
                            payload = json.loads(material_batches._open(version["payload_cipher"],
                                material_batches._context(self.admin["org_id"], task["id"], "revision:" + version["kind"], batch["revision"])))
                            material_batches._append(db, batch, self.admin, "edit", payload)
                        elif change == "permission":
                            db.execute("UPDATE users SET active=0 WHERE id=?", (self.admin["id"],))
                    return json.dumps({"mappings": [{"source_column": 2, "target_field": "declared_value",
                                                     "status": "mapped", "explanation": "column context"}]})

                try:
                    with (patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED": "1", "TAXPEARLS_AI_API_KEY": "synthetic"}),
                          patch("src.core_mapping.chat_content", side_effect=mapping_response) as call):
                        response = self.client.post("/api/enterprise/input-tasks/" + task["id"] + "/files",
                            data={"expected_revision": str(task["revision"]), "material_type": "vat_declaration", "mapping_mode": "ai"},
                            files={"files": ("申报.xlsx", book("vat_declaration", alias="本期申报值-" + str(change)))})
                    call.assert_called_once()
                    self.assertEqual(response.status_code, {None: 200, "revision": 409, "permission": 403}[change], response.text)
                    with self.store.connect() as db:
                        count = db.execute("SELECT COUNT(*) FROM core_mapping_observations WHERE task_id=?", (task["id"],)).fetchone()[0]
                    self.assertEqual(count, 1 if change is None else 0)
                finally:
                    with self.store.connect() as db:
                        db.execute("UPDATE users SET active=1 WHERE id=?", (self.admin["id"],))

    def test_mapping_promotion_and_its_audit_event_commit_or_rollback_together(self):
        event = material_batches._event
        for fail in (False, True):
            with self.subTest(fail=fail):
                task = self.create()
                alias = "本期申报值-" + str(fail)
                with self.store.connect() as db:
                    for index in range(4):
                        db.execute("INSERT INTO core_mapping_observations VALUES (?,?,?,?,?,?,?,'now','seed')",
                                   (self.admin["org_id"], "vat_declaration", "main", core_mapping.label(alias),
                                    "declared_value", "seed-" + str(index), task["id"]))

                def audited(db, batch, actor, action, detail, **kwargs):
                    if fail and action == "mapping_promotion":
                        raise RuntimeError("synthetic audit failure")
                    return event(db, batch, actor, action, detail, **kwargs)

                with (patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED": "1", "TAXPEARLS_AI_API_KEY": "synthetic"}),
                      patch("src.core_mapping.chat_content", return_value=json.dumps({"mappings": [
                          {"source_column": 2, "target_field": "declared_value", "status": "mapped"}]})) as call,
                      patch("webapp.material_batches._event", side_effect=audited)):
                    response = self.client.post("/api/enterprise/input-tasks/" + task["id"] + "/files",
                        data={"expected_revision": str(task["revision"]), "material_type": "vat_declaration", "mapping_mode": "ai"},
                        files={"files": ("申报.xlsx", book("vat_declaration", alias=alias))})
                call.assert_called_once()
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()['jobs'][0]['state'], 'failed' if fail else 'done')
                with self.store.connect() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM core_mapping_observations WHERE task_id=?",
                                                (task["id"],)).fetchone()[0], 4 if fail else 5)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM material_events WHERE batch_id=? AND action='mapping_promotion'",
                                                (task["id"],)).fetchone()[0], 0 if fail else 1)

    def test_listing_does_not_write_view_events_and_detail_still_does(self):
        task = self.upload(self.create(), "account_balance")

        def counts():
            with self.store.connect() as db:
                return tuple(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                             for table in ("material_events", "audit_log"))

        before = counts()
        for _ in range(2):
            response = self.client.get("/api/enterprise/input-tasks")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(len(response.json()), 1)
            row = response.json()[0]
            self.assertEqual(set(row), {"id", "revision", "task", "status", "created_at"})
            self.assertEqual(row["id"], task["id"])
            self.assertEqual(row["revision"], task["revision"])
            self.assertEqual(row["task"], task["task"])
            self.assertEqual(row["status"], task["processing"]["status"])
        self.assertEqual(counts(), before)
        detail = self.client.get("/api/enterprise/input-tasks/" + task["id"])
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(counts(), tuple(n + 1 for n in before))

    def test_listing_uses_encrypted_summary_and_supports_legacy_revisions(self):
        task = self.upload(self.create(), "account_balance")
        path = "/api/enterprise/input-tasks?include_checks=true"
        with patch.object(material_batches, "_open", wraps=material_batches._open) as decrypt:
            rows = self.client.get(path).json()
        self.assertEqual(rows[0]["task"], task["task"])
        self.assertEqual(rows[0]["checks"]["total"], 0)
        self.assertEqual(decrypt.call_count, 1)
        self.assertIn(b"task-summary:", decrypt.call_args.args[1])
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM core_task_summaries WHERE batch_id=?", (task["id"],)).fetchone()
            self.assertEqual(row["revision"], task["revision"])
            self.assertNotIn(TAX.encode(), row["summary_cipher"])
            db.execute("DELETE FROM core_task_summaries WHERE batch_id=?", (task["id"],))
        self.assertEqual(self.client.get(path).json(), rows)

    def test_listing_reads_committed_snapshot_while_another_writer_holds_lock(self):
        task = self.upload(self.create(), "account_balance")
        connect = sqlite3.connect

        def short_wait(*args, **kwargs):
            kwargs["timeout"] = 0.05
            return connect(*args, **kwargs)

        with self.store.connect() as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            stamp = writer.execute("SELECT created_at FROM material_batches WHERE id=?", (task["id"],)).fetchone()[0]
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE material_batches SET created_at='uncommitted' WHERE id=?", (task["id"],))
            try:
                with patch("webapp.storage.sqlite3.connect", side_effect=short_wait):
                    response = self.client.get("/api/enterprise/input-tasks")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), [{
                    "id": task["id"], "revision": task["revision"], "task": task["task"],
                    "status": task["processing"]["status"], "created_at": stamp,
                }])
            finally:
                writer.rollback()

    def test_listing_preserves_tenant_owner_and_live_client_assignment_scope(self):
        task = self.create()
        first = self.store.create_user("list-first", "Core-test-2026!", "会计一", "accountant", self.admin["org_id"])
        second = self.store.create_user("list-second", "Core-test-2026!", "会计二", "accountant", self.admin["org_id"])
        self.store.upsert_client(self.admin, task["task"]["company_name"], TAX, first["id"])
        self.login(first)
        draft = self.client.post("/api/enterprise/input-tasks", json={})
        self.assertEqual(draft.status_code, 200, draft.text)
        draft_id = draft.json()["id"]

        def ids():
            response = self.client.get("/api/enterprise/input-tasks")
            self.assertEqual(response.status_code, 200, response.text)
            return [row["id"] for row in response.json()]

        self.assertEqual(ids(), [draft_id, task["id"]])
        self.login(second)
        self.assertEqual(ids(), [])
        self.store.upsert_client(self.admin, task["task"]["company_name"], TAX, second["id"])
        self.assertEqual(ids(), [task["id"]])
        self.login(first)
        self.assertEqual(ids(), [draft_id])
        self.login(self.foreign)
        self.assertEqual(ids(), [])
        foreign = self.create()
        self.assertEqual(ids(), [foreign["id"]])
        self.login(self.admin)
        legacy = material_batches.create(self.store, self.admin, [("legacy.xlsx", book("account_balance"))])
        self.assertEqual(ids(), [draft_id, task["id"]])
        self.assertEqual([row["id"] for row in material_batches.listing(self.store, self.admin, workflow="legacy")],
                         [legacy["id"]])

    def test_delete_task_purges_its_materials_and_keeps_other_tasks(self):
        task = self.upload(self.create(), "account_balance")
        other = self.create()
        task_id, file_id = task["id"], task["documents"][0]["id"]
        with self.store.connect() as db:
            db.execute("INSERT INTO core_tax_reports VALUES (?,1,?,'hash','now',?,X'01',X'02')",
                       (task_id, task["revision"], self.admin["id"]))
            db.execute("INSERT INTO core_mapping_observations VALUES (?,?,?,?,?,?,?,'now','candidate')",
                       (self.admin["org_id"], "account_balance", "main", "column", "value", "sha", task_id))
            db.execute("INSERT INTO material_operations(id,org_id,actor_id,action,batch_id,state,started_at) VALUES ('delete-op',?,?,'extract',?,'committed','now')",
                       (self.admin["org_id"], self.admin["id"], task_id))
            db.execute("INSERT INTO material_jobs(id,org_id,batch_id,input_revision,actor_id,actor_role,operation_id,state,available_at,created_at,input_cipher) VALUES ('delete-job',?,?,?,?,?,'delete-op','running',0,'now',X'01')",
                       (self.admin["org_id"], task_id, task["revision"], self.admin["id"], self.admin["role"]))
            db.execute("INSERT INTO material_ai_slots VALUES ('delete-slot','delete-job',0)")
        url = "/api/enterprise/input-tasks/" + task_id
        body = {"expected_revision": task["revision"], "confirm": True}
        self.assertEqual(self.client.request("DELETE", url, json=body).status_code, 409)
        with self.store.connect() as db:
            db.execute("UPDATE material_jobs SET state='queued' WHERE id='delete-job'")
        result = self.client.request("DELETE", url, json=body)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"id": task_id, "deleted": True})
        for path in [url, url + "/originals/" + file_id, url + "/data?expected_revision=" + str(task["revision"]), url + "/reports"]:
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertNotIn(task_id, [row["id"] for row in self.client.get("/api/enterprise/input-tasks").json()])
        self.assertEqual(self.client.get("/api/enterprise/input-tasks/" + other["id"]).status_code, 200)
        with self.store.connect() as db:
            for table in ["material_originals", "material_revisions", "material_events", "material_executions", "material_jobs", "material_operations", "core_tax_reports", "core_task_summaries"]:
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE batch_id=?", (task_id,)).fetchone()[0], 0, table)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM core_mapping_observations WHERE task_id=?", (task_id,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM material_ai_slots WHERE job_id='delete-job'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM material_batches WHERE id=?", (task_id,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM core_input_tasks WHERE id=?", (task_id,)).fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(len(self.store.list_clients(self.admin)), 1)
        from webapp.access import AccessDenied
        with self.assertRaises(AccessDenied) as late:
            material_batches.append_revision(self.store, self.admin, task_id, task["revision"], "edit", {"core_task": True})
        self.assertEqual(late.exception.status, 404)

    def test_delete_task_checks_confirmation_revision_and_tenant_permissions(self):
        task = self.create()
        url = "/api/enterprise/input-tasks/" + task["id"]
        valid = {"expected_revision": task["revision"], "confirm": True}
        for body in [{"expected_revision": task["revision"]}, {**valid, "confirm": False}, {**valid, "expected_revision": True}]:
            self.assertEqual(self.client.request("DELETE", url, json=body).status_code, 422)
        self.assertEqual(self.client.request("DELETE", url, json={**valid, "expected_revision": 0}).status_code, 409)
        self.login(self.foreign)
        self.assertEqual(self.client.request("DELETE", url, json=valid).status_code, 404)
        accountant = self.store.create_user("delete-accountant", "Core-test-2026!", "会计", "accountant", self.admin["org_id"])
        self.login(accountant)
        owned = self.client.post("/api/enterprise/input-tasks", json={}).json()
        self.assertEqual(self.client.request("DELETE", "/api/enterprise/input-tasks/" + owned["id"], json={"expected_revision": owned["revision"], "confirm": True}).status_code, 403)
        self.client.cookies.clear()
        self.assertEqual(self.client.request("DELETE", url, json=valid).status_code, 401)
        self.login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.request("DELETE", url, json=valid).status_code, 200)
        legacy = material_batches.create(self.store, self.admin, [("legacy.xlsx", book("account_balance"))])
        self.assertEqual(self.client.request("DELETE", "/api/enterprise/input-tasks/" + legacy["id"], json={"expected_revision": legacy["revision"], "confirm": True}).status_code, 404)
        self.assertEqual(material_batches.read(self.store, self.admin, legacy["id"])["id"], legacy["id"])

    def test_delete_task_rolls_back_if_audit_logging_fails(self):
        task = self.upload(self.create(), "account_balance")
        url = "/api/enterprise/input-tasks/" + task["id"]
        original_url = url + "/originals/" + task["documents"][0]["id"]
        original = self.client.get(original_url).content
        with patch("webapp.core_inputs.members.log", side_effect=RuntimeError("synthetic audit failure")):
            result = self.client.request("DELETE", url, json={"expected_revision": task["revision"], "confirm": True})
        self.assertEqual(result.status_code, 500)
        self.assertEqual(self.client.get(url).json()["revision"], task["revision"])
        self.assertEqual(self.client.get(original_url).content, original)

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(
            os.environ,
            {
                "TAXPEARLS_FIELD_KEY": base64.b64encode(b"f" * 32).decode(),
                "TAXPEARLS_MATERIAL_KEY": base64.b64encode(b"c" * 32).decode(),
                "TAXPEARLS_AI_ENABLED": "0",
                "TAXPEARLS_MATERIAL_QUEUE_ENABLED": "0",
                "TAXPEARLS_NOTIFICATION_EMAIL_ENABLED": "0",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(self.tmp.name) / "test.db")
        p = patch.object(module, "store", self.store)
        p.start()
        self.addCleanup(p.stop)
        self.admin = self.store.create_user("core-admin", "Core-test-2026!", "管理员", "org_admin", "core-org")
        self.foreign = self.store.create_user("core-other", "Core-test-2026!", "其他", "org_admin", "other-org")
        self.client = TestClient(module.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.login(self.admin)

    def login(self, user):
        self.client.cookies.clear()
        token = self.store.authenticate(user["username"], "Core-test-2026!")[1]
        self.client.cookies.set(module.COOKIE_NAME, token)

    def create(self):
        r = self.client.post(
            "/api/enterprise/input-tasks",
            json={
                "company_name": "核心资料测试企业",
                "tax_no": TAX,
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
                "applicable_forms": [],
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def upload(self, task, kind, **kwargs):
        r = self.client.post(
            "/api/enterprise/input-tasks/" + task["id"] + "/files",
            data={"expected_revision": str(task["revision"]), "material_type": kind},
            files=[("files", ("同名.xlsx", book(kind, **kwargs)))],
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def scope(self, task, **changes):
        fields = {key: task["task"][key] for key in core_materials.SCOPE_FIELDS}
        return self.client.post(f"/api/enterprise/input-tasks/{task['id']}/scope",
                                json={**fields, "expected_revision": task["revision"], **changes})

    def test_material_export_contains_normalized_facts_and_enforces_acl_and_revision(self):
        task = self.upload(self.create(), "invoice_detail")
        url = f"/api/enterprise/input-tasks/{task['id']}"
        export_url = url + f"/data?expected_revision={task['revision']}"
        before = self.client.get(url).json()
        response = self.client.get(export_url)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["schema_version"], "taxpearls.material-data.v1")
        self.assertEqual(result["records"][0]["fields"]["invoice_no"], "12345678901234567890")
        self.assertEqual(result["records"][0]["fields"]["amount_excluding_tax"], "100.0123")
        self.assertNotIn("documents", result)
        self.assertNotIn("events", result)
        self.assertNotIn("versions", result)
        self.assertEqual(set(result), {"schema_version", "task", "records", "sources"})
        self.assertNotIn("quality", result)
        self.assertTrue(before["processing"]["issues"])
        after = self.client.get(url).json()
        # Authorized reads append access audit events; the material snapshot stays unchanged.
        self.assertEqual({k: v for k, v in after.items() if k != "events"},
                         {k: v for k, v in before.items() if k != "events"})
        self.assertEqual(after["processing"]["issues"], before["processing"]["issues"])
        self.assertEqual(self.client.get(url + "/data?expected_revision=0").status_code, 409)
        self.login(self.foreign)
        self.assertEqual(self.client.get(export_url).status_code, 404)
        self.client.cookies.clear()
        self.assertEqual(self.client.get(export_url).status_code, 401)

    def test_blank_draft_upload_autofill_and_explicit_confirmation(self):
        task = self.client.post("/api/enterprise/input-tasks", json={}).json()
        self.assertFalse(task["task"]["scope_confirmed"])
        self.assertIsNone(task["task"]["company_id"])
        self.assertEqual(self.store.list_clients(self.admin), [])
        task = self.upload(task, "account_balance")
        self.assertEqual(task["task"]["tax_no"], TAX)
        # The source period is a candidate only; the program never selects the
        # inspection range from material dates.
        self.assertEqual(task["task"]["start_date"], "")
        self.assertEqual(task["task"]["end_date"], "")
        self.assertEqual(task["task"]["scope_candidates"]["start_date"][0]["value"], "2026-01-01")
        self.assertEqual(task["task"]["scope_candidates"]["end_date"][0]["value"], "2026-01-31")
        self.assertNotIn("start_date", task["task"]["scope_origins"])
        self.assertEqual(task["task"]["scope_origins"]["tax_no"]["sources"][0]["file_id"], task["documents"][0]["id"])
        from webapp.core_inputs import require_scope
        with self.assertRaises(ValueError):
            require_scope(task)
        result = self.scope(task, company_name="文件读取测试企业",
                            start_date="2026-01-01", end_date="2026-01-31",
                            taxpayer_type="general", confirm=True)
        self.assertEqual(result.status_code, 200, result.text)
        confirmed = result.json()
        require_scope(confirmed)
        self.assertTrue(confirmed["task"]["scope_confirmed"])
        self.assertEqual(len(self.store.list_clients(self.admin)), 1)
        self.assertTrue(confirmed["processing"]["records"])
        with self.store.connect() as db:
            batch = material_batches._authorize(db, self.admin, task["id"])
            self.assertEqual(batch["client_id"], confirmed["task"]["company_id"])
        self.assertEqual(self.scope(task, confirm=True).status_code, 409)

    def test_source_period_is_candidate_and_never_overrides_user_range(self):
        task = {key: "" for key in core_materials.SCOPE_FIELDS}
        doc = {"id": "source", "material_type": "account_balance", "parts": [{"name": "Sheet1", "tax_nos": [TAX],
            "period": ["2026-02-01", "2026-02-28"], "parsed_metadata": {"period": ["2026-01-01", "2026-01-31"]}}]}
        core_materials.autofill_scope(task, [doc])
        self.assertEqual(task["start_date"], "")
        self.assertEqual(task["end_date"], "")
        self.assertEqual(task["scope_candidates"]["start_date"][0]["value"], "2026-01-01")
        self.assertEqual(task["scope_candidates"]["end_date"][0]["value"], "2026-01-31")
        self.assertNotIn("start_date", task["scope_origins"])
        # A user-selected range survives later parses even when the source differs.
        task.update(start_date="2026-01-15", end_date="2026-01-20")
        core_materials.autofill_scope(task, [doc])
        self.assertEqual((task["start_date"], task["end_date"]), ("2026-01-15", "2026-01-20"))

    def test_legacy_file_selected_range_is_cleared_for_reconfirmation(self):
        task = {
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
            "scope_confirmed": True,
            "scope_origins": {"start_date": {"kind": "file"}, "end_date": {"kind": "file"}},
        }
        doc = {"id": "source", "material_type": "account_balance", "parts": [{"name": "Sheet1", "tax_nos": [TAX],
            "period": ["2026-01-01", "2026-01-31"], "parsed_metadata": {"period": ["2026-01-01", "2026-01-31"]}}]}
        core_materials.autofill_scope(task, [doc])
        self.assertEqual(task["start_date"], "")
        self.assertEqual(task["end_date"], "")
        self.assertFalse(task["scope_confirmed"])
        self.assertEqual(task["scope_candidates"]["start_date"][0]["value"], "2026-01-01")

    def test_draft_name_is_read_from_explicit_file_metadata(self):
        from openpyxl import load_workbook
        task = self.client.post("/api/enterprise/input-tasks", json={}).json()
        wb = load_workbook(BytesIO(book("account_balance")))
        wb.active.insert_rows(2)
        wb.active.cell(2, 1, "企业名称：自动读取有限公司")
        raw = BytesIO()
        wb.save(raw)
        wb.close()
        r = self.client.post(f"/api/enterprise/input-tasks/{task['id']}/files",
            data={"material_type": "account_balance", "expected_revision": str(task["revision"])},
            files={"files": ("余额.xlsx", raw.getvalue())})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["task"]["company_name"], "自动读取有限公司")
        self.assertFalse(r.json()["task"]["scope_confirmed"])

    def test_identity_adoption_validation_is_read_only_and_checks_sources_revision_and_access(self):
        task = self.create()
        wb = load_workbook(BytesIO(book("account_balance")))
        wb.active.insert_rows(2)
        wb.active.cell(2, 1, "企业名称：示例有限公司")
        raw = BytesIO()
        wb.save(raw)
        wb.close()
        url = "/api/enterprise/input-tasks/" + task["id"]
        task = self.client.post(url + "/files", data={
            "expected_revision": str(task["revision"]), "material_type": "account_balance"},
            files=[("files", ("主体信息.xlsx", raw.getvalue()))]).json()
        before = self.client.get(url).json()
        value = {"company_name": "示例有限公司", "tax_no": TAX,
                 "fields": ["company_name", "tax_no"], "expected_revision": task["revision"]}
        endpoint = url + "/identity-validation"
        with self.store.connect() as db:
            events_before = db.execute("SELECT COUNT(*) FROM material_events WHERE batch_id=?", (task["id"],)).fetchone()[0]
        with patch("src.core_materials.chat_content") as model:
            response = self.client.post(endpoint, json=value)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), {"valid": True, "errors": {}})
            model.assert_not_called()
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM material_events WHERE batch_id=?", (task["id"],)).fetchone()[0], events_before)
        after = self.client.get(url).json()
        self.assertNotIn("events", before)
        self.assertNotIn("events", after)
        self.assertEqual(after, before, "validation must not save a revision or confirm source review")
        period_value = {**value, "start_date": "2026-01-01", "end_date": "2026-01-31", "range_kind": "custom",
                        "fields": ["company_name", "tax_no", "start_date", "end_date"]}
        self.assertEqual(self.client.post(endpoint, json=period_value).json(), {"valid": True, "errors": {}})
        self.assertEqual(task["scope_period_candidates"][0]["end_date"], "2026-01-31")
        for start, end in [("2026-01-01", "2026-03-31"), ("2026-02-30", "2026-03-31"), ("2026-02-01", "2026-01-31")]:
            result = self.client.post(endpoint, json={**period_value, "start_date": start, "end_date": end}).json()
            self.assertFalse(result["valid"])
            self.assertTrue({"start_date", "end_date"} & set(result["errors"]))
        result = self.client.post(endpoint, json={**period_value, "fields": ["start_date", "end_date"], "company_name": "", "tax_no": ""})
        self.assertTrue(result.json()["valid"], "period may be adopted before enterprise fields are complete")
        response = self.client.post(endpoint, json={**value, "company_name": "另一企业", "tax_no": OTHER})
        self.assertFalse(response.json()["valid"])
        self.assertEqual(set(response.json()["errors"]), {"company_name", "tax_no"})
        response = self.client.post(endpoint, json={**value, "company_name": "", "tax_no": "bad!"})
        self.assertIn("请填写企业名称", response.json()["errors"]["company_name"])
        self.assertIn("8至20", response.json()["errors"]["tax_no"])
        response = self.client.post(endpoint, json={**value, "fields": ["company_name"], "tax_no": "bad!"})
        self.assertTrue(response.json()["valid"], "one field can be repaired before the other")
        for fields in [[], ["start_date"], ["tax_no", "tax_no"], [1], "tax_no"]:
            self.assertEqual(self.client.post(endpoint, json={**value, "fields": fields}).status_code, 422)
        for revision in [task["revision"] - 1, True]:
            self.assertEqual(self.client.post(endpoint, json={**value, "expected_revision": revision}).status_code, 409)
        self.assertEqual(self.client.post(endpoint, json={**value, "unexpected": True}).status_code, 422)
        self.login(self.foreign)
        self.assertIn(self.client.post(endpoint, json=value).status_code, {403, 404})
        self.client.cookies.clear()
        self.assertIn(self.client.post(endpoint, json=value).status_code, {401, 403})

    def test_enterprise_identity_conflict_is_visible_and_blocks_confirmation(self):
        task = self.create()
        wb = load_workbook(BytesIO(book("account_balance")))
        wb.active.insert_rows(2)
        wb.active.cell(2, 1, "企业名称：示例有限公司")
        raw = BytesIO()
        wb.save(raw)
        wb.close()
        changed = self.scope(task, company_name="1111", tax_no="12312321312", start_date="", end_date="")
        self.assertEqual(changed.status_code, 200, changed.text)
        task = changed.json()
        url = "/api/enterprise/input-tasks/" + task["id"]
        response = self.client.post(url + "/files", data={
            "expected_revision": str(task["revision"]), "material_type": "account_balance"},
            files=[("files", ("主体信息.xlsx", raw.getvalue()))])
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        self.assertEqual(task["task"]["company_name"], "1111")
        self.assertEqual(task["task"]["tax_no"], "12312321312")
        self.assertIn("查看差异", task["scope_errors"]["company_name"])
        self.assertIn("查看差异", task["scope_errors"]["tax_no"])
        self.assertEqual(task["scope_identity_candidates"]["company_name"][0]["value"], "示例有限公司")
        confirmed = self.scope(task, start_date="2026-01-01", end_date="2026-01-31", confirm=True).json()
        self.assertFalse(confirmed["task"]["scope_confirmed"])
        self.assertIn("company_name_conflict", {i["code"] for i in confirmed["processing"]["issues"]})
        with patch("webapp.knowledge_evidence.analyze") as model:
            blocked = self.client.post("/api/knowledge/retrieve", json={
                "task_id": task["id"], "expected_revision": confirmed["revision"],
                "rule_id": "VAT-R01", "use_ai": True})
            self.assertEqual(blocked.status_code, 422, blocked.text)
            model.assert_not_called()
        from webapp.core_inputs import require_scope
        with self.assertRaises(ValueError):
            require_scope(confirmed)
        corrected = self.scope(confirmed, company_name="示例有限公司", tax_no=TAX, confirm=True).json()
        self.assertTrue(corrected["task"]["scope_confirmed"])
        self.assertNotIn("company_name", corrected["scope_errors"])
        self.assertNotIn("tax_no", corrected["scope_errors"])
        excluded = self.client.post(url + "/prepare", json={
            "expected_revision": corrected["revision"],
            "source_options": {task["documents"][0]["id"]: {"excluded": True}}}).json()
        self.assertEqual(excluded["scope_identity_candidates"], {"company_name": [], "tax_no": []})

    def test_manual_values_preserved_and_conflict_blocks_confirmation(self):
        task = self.create()
        task = self.upload(task, "account_balance", tax=OTHER)
        self.assertEqual(task["task"]["tax_no"], TAX)
        self.assertIn("tax_no", task["scope_errors"])
        r = self.scope(task, confirm=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["task"]["scope_confirmed"])
        from webapp.core_inputs import require_scope
        with self.assertRaises(ValueError):
            require_scope(r.json())

    def test_multiple_source_periods_are_not_combined_and_exclusion_rederives_candidates(self):
        task = self.client.post("/api/enterprise/input-tasks", json={}).json()
        task = self.upload(task, "account_balance")
        task = self.upload(task, "vat_declaration", start="2026-02-01", end="2026-02-28")
        self.assertEqual(task["task"]["start_date"], "")
        self.assertEqual(len(task["task"]["scope_candidates"]["start_date"]), 2)
        file_id = task["documents"][-1]["id"]
        r = self.client.post(f"/api/enterprise/input-tasks/{task['id']}/prepare",
                             json={"expected_revision": task["revision"], "source_options": {file_id: {"excluded": True}}})
        self.assertEqual(r.status_code, 200, r.text)
        # Excluding a source updates the candidates but still does not choose
        # the inspection range for the user.
        self.assertEqual(r.json()["task"]["start_date"], "")
        self.assertEqual(len(r.json()["task"]["scope_candidates"]["start_date"]), 1)

    def test_invalid_range_mode_blocks_confirmation(self):
        task = self.create()
        r = self.scope(task, start_date="2026-01-01", end_date="2026-02-28",
                       range_kind="quarter", confirm=True)
        self.assertEqual(r.status_code, 200, r.text)
        value = r.json()
        self.assertIn("range_kind", value["scope_errors"])
        self.assertFalse(value["task"]["scope_confirmed"])

    def test_range_change_reruns_checks_and_retains_history(self):
        task = self.create()
        task = self.upload(task, "account_balance")
        confirmed = self.scope(task, range_kind="month", confirm=True)
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        confirmed = confirmed.json()
        self.assertTrue(confirmed["task"]["scope_confirmed"])
        self.assertEqual(confirmed["task"]["range_kind"], "month")

        changed = self.scope(confirmed, start_date="2026-02-01", end_date="2026-02-28",
                             range_kind="month")
        self.assertEqual(changed.status_code, 200, changed.text)
        changed = changed.json()
        self.assertFalse(changed["task"]["scope_confirmed"])
        self.assertEqual(changed["task"]["scope_revision"], 1)
        self.assertEqual(changed["task"]["scope_history"][-1]["start_date"], "2026-01-01")
        self.assertEqual(changed["task"]["scope_history"][-1]["end_date"], "2026-01-31")
        self.assertGreater(changed["processing"]["scope"]["outside_records"], 0)
        codes = {i["code"] for i in changed["processing"]["issues"]}
        self.assertTrue({"period_alignment", "record_outside_scope"} <= codes)
        self.assertNotIn("versions", changed)
        self.assertNotIn("events", changed)
        trace = self.client.get(f"/api/enterprise/materials/{changed['id']}/trace")
        self.assertEqual(trace.status_code, 200, trace.text)
        self.assertEqual(trace.json()["versions"][-1]["revision"], changed["revision"])

    def test_existing_company_selection_and_cross_tenant_rejection(self):
        existing = self.store.upsert_client(self.admin, "已有企业", TAX)
        value = {"client_id": existing["id"], "company_name": existing["name"], "tax_no": TAX}
        r = self.client.post("/api/enterprise/input-tasks", json=value)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["task"]["company_id"], existing["id"])
        self.login(self.foreign)
        self.assertEqual(self.client.post("/api/enterprise/input-tasks", json=value).status_code, 404)
        self.assertEqual(self.scope(r.json(), confirm=True).status_code, 404)
        self.login(self.admin)
        task = r.json()
        bad = self.scope(task, client_id=existing["id"], tax_no=OTHER, confirm=True)
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertEqual(self.client.get(f"/api/enterprise/input-tasks/{task['id']}").json()["revision"], task["revision"])

    def test_invalid_scope_keeps_existing_client_authorization(self):
        task = self.create()
        r = self.scope(task, tax_no="bad", confirm=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["task"]["scope_confirmed"])
        self.assertIn("tax_no", r.json()["scope_errors"])
        self.assertEqual(r.json()["task"]["company_id"], task["task"]["company_id"])
        with self.store.connect() as db:
            batch = material_batches._authorize(db, self.admin, task["id"])
            self.assertEqual(batch["client_id"], task["task"]["company_id"])

    def test_direct_ai_request_cannot_bypass_missing_scope(self):
        task = self.client.post("/api/enterprise/input-tasks", json={}).json()
        with patch("webapp.knowledge_evidence.analyze") as model:
            r = self.client.post("/api/knowledge/retrieve", json={"task_id": task["id"],
                "expected_revision": task["revision"], "rule_id": "VAT-R01", "use_ai": True})
            self.assertEqual(r.status_code, 422, r.text)
            self.assertIn("企业与检查区间", r.text)
            model.assert_not_called()

    def test_missing_taxpayer_type_blocks_check_entry_points(self):
        # A fully confirmed scope without an identity must still refuse to run
        # checks: the identity decides which rules apply to the client.
        task = self.client.post("/api/enterprise/input-tasks", json={
            "company_name": "身份缺失测试企业", "tax_no": TAX,
            "start_date": "2026-01-01", "end_date": "2026-01-31", "applicable_forms": []}).json()
        self.assertTrue(task["task"]["scope_confirmed"])
        from webapp.core_inputs import require_scope
        with self.assertRaises(ValueError) as raised:
            require_scope(task)
        self.assertIn("纳税人身份", str(raised.exception))
        with patch("webapp.knowledge_evidence.analyze") as model:
            r = self.client.post("/api/knowledge/retrieve", json={"task_id": task["id"],
                "expected_revision": task["revision"], "rule_id": "VAT-R01", "use_ai": True})
            self.assertEqual(r.status_code, 422, r.text)
            self.assertIn("纳税人身份", r.text)
            model.assert_not_called()
        confirmed = self.scope(task, taxpayer_type="general", confirm=True).json()
        self.assertTrue(confirmed["task"]["scope_confirmed"])
        require_scope(confirmed)

    def test_mapping_and_ocr_use_admin_extraction_keys_instead_of_other_purposes(self):
        root = self.store.create_user("core-root", "Core-test-2026!", "平台", "platform_admin", "platform")
        self.login(root)
        for usage in ["extraction", "knowledge"]:
            response = self.client.post("/api/admin/ai-keys", json={
                "name": usage, "api_key": "synthetic-" + usage,
                "base_url": "https://" + usage + ".example/v1", "model": usage + "-model",
                "usage": usage, "disable_thinking": False, "vision": True,
            })
            self.assertEqual(response.status_code, 200, response.text)
        self.login(self.admin)
        task = self.create()
        url = "/api/enterprise/input-tasks/" + task["id"] + "/files"
        with patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED": "1", "TAXPEARLS_AI_API_KEY": "synthetic-environment"}):
            answer = json.dumps({"mappings": [{"source_column": 2, "target_field": "declared_value",
                                               "status": "mapped", "explanation": "source heading"}]})
            with patch("src.core_mapping.chat_content", return_value=answer) as mapping:
                response = self.client.post(url, data={"expected_revision": str(task["revision"]),
                    "material_type": "vat_declaration", "mapping_mode": "ai"},
                    files={"files": ("非标准.xlsx", book("vat_declaration", alias="本期申报数额"))})
                self.assertEqual(response.status_code, 200, response.text)
                task = response.json()
                self.assertEqual(task["documents"][0]["records"][0]["declared_value"], "100.0123")
                self.assertEqual(mapping.call_args.args[0].api_keys, ("synthetic-extraction",))
                self.assertEqual(mapping.call_args.args[0].model, "extraction-model")
            answer = json.dumps({"form_name": "增值税纳税申报表主表", "form_type": "main", "tax_no": TAX,
                "tax_no_quote": "纳税人识别号：" + TAX,
                "period_start": "2026-01-01", "period_end": "2026-01-31", "unit": "元", "quote": "申报主表",
                "rows": [{"item_label": "销售额", "item_key": "1", "declared_value": "100.0123",
                          "column_scope": "本期数", "quote": "销售额 100.0123"}]})
            def ocr_response(*args, **kwargs):
                self.assert_write_available()
                return answer

            with patch("src.core_materials.chat_content", side_effect=ocr_response) as ocr:
                response = self.client.post(url, data={"expected_revision": str(task["revision"]),
                    "material_type": "vat_declaration", "ocr": "1"}, files={"files": ("扫描.pdf",
                    (Path(__file__).parent / "fixtures" / "materials-scanned.pdf").read_bytes())})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(any(d.get("ocr_candidate") for d in response.json()["documents"]))
                self.assertEqual(ocr.call_args.args[0].api_keys, ("synthetic-extraction",))
                self.assertEqual(ocr.call_args.args[0].base_url, "https://extraction.example/v1")

    def test_task_upload_reopen_supplement_and_retained_original_no_risk(self):
        task = self.create()
        self.assertEqual(task["processing"]["status"], "needs_completion")
        for kind in ["account_balance", "vat_declaration", "invoice_detail"]:
            task = self.upload(task, kind)
        incomplete = deepcopy(task)
        task = self.upload(task, "invoice_detail", direction="进项")
        self.assertEqual(task["processing"]["status"], "ready_for_analysis", task["processing"]["issues"])
        url = "/api/enterprise/input-tasks/" + task["id"]
        fresh = self.client.get(url).json()
        self.assertEqual(fresh["processing"], task["processing"])
        file = fresh["files"][0]
        r = self.client.get(url + "/originals/" + file["id"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(__import__("hashlib").sha256(r.content).hexdigest(), file["sha256"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audits").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM material_executions").fetchone()[0], 0)
            cipher = db.execute("SELECT bytes_cipher FROM material_originals LIMIT 1").fetchone()[0]
            self.assertNotEqual(cipher[:2], b"PK")
        old = material_batches.read(self.store, self.admin, task["id"])
        self.assertTrue(
            any(v["payload"].get("processing", {}).get("status") == "needs_completion" for v in old["versions"])
        )
        r = self.client.post(
            "/api/enterprise/materials/" + task["id"] + "/confirm", json={"expected_revision": task["revision"]}
        )
        self.assertEqual(r.status_code, 409, r.text)
        r = self.client.post(url + "/prepare", json={"expected_revision": incomplete["revision"]})
        self.assertEqual(r.status_code, 409)

    def test_invoice_direction_is_automatic_per_record_and_legacy_override_is_retired(self):
        task = self.create()
        wb = load_workbook(BytesIO(book("invoice_detail")))
        sheet = wb.active
        sheet.title = "发票明细"
        sheet.delete_cols(9)  # No explicit direction: infer each invoice from its parties.
        sheet.append(["12345678901234567891", "2026-01-02", OTHER, TAX, "200", "26", "蓝字", "正常"])
        sheet.append(["12345678901234567892", "2026-01-03", OTHER, OTHER, "300", "39", "蓝字", "正常"])
        raw = BytesIO()
        wb.save(raw)
        wb.close()
        url = "/api/enterprise/input-tasks/" + task["id"]
        response = self.client.post(
            url + "/files",
            data={"expected_revision": str(task["revision"]), "material_type": "invoice_detail"},
            files=[("files", ("混合发票.xlsx", raw.getvalue()))],
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        self.assertEqual([r["direction"] for r in task["processing"]["records"]], ["output", "input", None])
        self.assertIn("direction_missing", {i["code"] for i in task["processing"]["issues"]})
        fid = task["documents"][0]["id"]
        for direction in ["input", "output"]:
            response = self.client.post(url + "/prepare", json={
                "expected_revision": task["revision"],
                "source_options": {fid: {"confirmed_metadata": {"direction": direction}}},
            })
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("逐票判断", response.json()["detail"])
        self.assertEqual(self.client.get(url).json()["revision"], task["revision"])

        # Simulate an existing task saved by the old file-wide selector.
        legacy = deepcopy(material_batches.read(self.store, self.admin, task["id"])["versions"][-1]["payload"])
        legacy["source_options"][fid].update(confirmed_metadata={"unit": "元", "direction": "output"}, source_reviewed=True)
        old_revision = material_batches.append_revision(self.store, self.admin, task["id"], task["revision"], "edit", legacy)
        response = self.client.post(url + "/prepare", json={"expected_revision": old_revision})
        self.assertEqual(response.status_code, 200, response.text)
        refreshed = response.json()
        self.assertEqual([r["direction"] for r in refreshed["processing"]["records"]], ["output", "input", None])
        self.assertIn("direction_missing", {i["code"] for i in refreshed["processing"]["issues"]})
        self.assertEqual(refreshed["source_options"][fid]["confirmed_metadata"], {"unit": "元"})
        self.assertFalse(refreshed["source_options"][fid]["source_reviewed"])
        for record in refreshed["documents"][0]["records"]:
            self.assertNotIn("direction", record["confirmed_metadata"])
        history = material_batches.read(self.store, self.admin, task["id"])["versions"]
        self.assertEqual(next(v["payload"] for v in history if v["revision"] == old_revision), legacy)

        ids = [row["id"] for row in refreshed["documents"][0]["records"]]
        for directions in [{"another-file-record": "input"}, {ids[0]: "both"}, {ids[0]: True}, []]:
            response = self.client.post(url + "/prepare", json={
                "expected_revision": refreshed["revision"], "source_options": {fid: {"invoice_directions": directions}},
            })
            self.assertEqual(response.status_code, 422, response.text)
        response = self.client.post(url + "/prepare", json={
            "expected_revision": refreshed["revision"],
            "source_options": {fid: {"invoice_directions": {ids[0]: "input", ids[2]: "output"}}},
        })
        self.assertEqual(response.status_code, 200, response.text)
        selected = response.json()
        self.assertEqual([r["direction"] for r in selected["processing"]["records"]], ["input", "input", "output"])
        self.assertEqual([r["automatic_direction"] for r in selected["documents"][0]["records"]], ["output", "input", None])
        self.assertIn("invoice_company_conflict", {i["code"] for i in selected["processing"]["issues"]})
        self.assertEqual(selected["documents"][0]["records"][0]["source_metadata"]["direction"],
                         refreshed["documents"][0]["records"][0]["source_metadata"]["direction"])
        exported = self.client.get(url + "/data", params={"expected_revision": selected["revision"]}).json()
        self.assertEqual(exported["records"][0]["source"]["confirmed_fields"]["direction"], "input")
        self.assertEqual(self.client.get(url).json()["source_options"][fid]["invoice_directions"],
                         {ids[0]: "input", ids[2]: "output"})
        response = self.client.post(url + "/prepare", json={
            "expected_revision": selected["revision"], "source_options": {fid: {"invoice_directions": {}}},
        })
        self.assertEqual(response.status_code, 200, response.text)
        restored = response.json()
        self.assertEqual([r["direction"] for r in restored["processing"]["records"]], ["output", "input", None])
        self.assertIn("direction_missing", {i["code"] for i in restored["processing"]["issues"]})
        self.assertNotIn("invoice_company_conflict", {i["code"] for i in restored["processing"]["issues"]})
        self.assertNotIn("direction", restored["documents"][0]["records"][0]["confirmed_metadata"])

    def test_conflicting_manual_metadata_is_not_ready_and_malformed_json_is_rejected(self):
        task = self.upload(self.create(), "account_balance")
        fid = task["documents"][0]["id"]
        url = "/api/enterprise/input-tasks/" + task["id"] + "/prepare"
        r = self.client.post(
            url,
            json={
                "expected_revision": task["revision"],
                "source_options": {fid: {"confirmed_metadata": {"unit": "万元"}}},
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        task = r.json()
        self.assertIn("metadata_conflict", {i["code"] for i in task["processing"]["issues"]})
        r = self.client.post(
            url,
            json={"expected_revision": task["revision"], "source_options": {fid: {"confirmed_metadata": {"unit": []}}}},
        )
        self.assertEqual(r.status_code, 422, r.text)
        r = self.client.post(url, content=b"x" * 70000, headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(
            self.client.get("/api/enterprise/input-tasks/" + task["id"]).json()["revision"], task["revision"]
        )

    def test_tenant_scope_and_invalid_inputs(self):
        task = self.create()
        self.login(self.foreign)
        self.assertEqual(self.client.get("/api/enterprise/input-tasks/" + task["id"]).status_code, 404)
        self.assertEqual(self.client.get("/api/enterprise/input-tasks").json(), [])
        self.login(self.admin)
        r = self.client.post(
            "/api/enterprise/input-tasks",
            json={"company_name": "x", "tax_no": TAX, "start_date": "2026-02-01", "end_date": "2026-01-01"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("end_date", r.json()["scope_errors"])
        r = self.client.post(
            "/api/enterprise/input-tasks/" + task["id"] + "/files",
            data={"expected_revision": str(task["revision"]), "material_type": "account_balance"},
            files={"files": ("假的.xlsx", b"bad")},
        )
        self.assertEqual(r.status_code, 422, r.text)

    def ready_task(self):
        task = self.create()
        for kind in ["account_balance", "vat_declaration", "invoice_detail"]:
            task = self.upload(task, kind)
        return self.upload(task, "invoice_detail", direction="进项")

    @patch("webapp.material_batches.members.now", return_value="2026-01-01T00:00:00+00:00")
    def test_repeated_upload_exclusion_and_restoration_preserve_versions_and_totals(self, _now):
        # All uploads share a timestamp; IDs sort opposite to arrival order.
        # A later duplicate must not replace the earlier source or reorder totals.
        file_ids = iter([letter * 32 for letter in ("f", "e", "d", "c", "0")])
        retain_files = material_batches.prepare_files

        def retain_with_ids(*args, **kwargs):
            with patch("webapp.material_batches.secrets.token_hex", side_effect=lambda _: next(file_ids)):
                return retain_files(*args, **kwargs)

        retain_patch = patch("webapp.material_batches.prepare_files", side_effect=retain_with_ids)
        retain_patch.start()
        self.addCleanup(retain_patch.stop)
        task = self.ready_task()
        original_summaries = deepcopy(task["processing"]["invoice_summaries"])
        earlier = deepcopy(task)
        url = "/api/enterprise/input-tasks/" + task["id"]
        output_doc = next(
            d
            for d in task["documents"]
            if d["material_type"] == "invoice_detail" and d["records"][0]["direction"] == "销项"
        )
        raw_output = self.client.get(url + "/originals/" + output_doc["id"]).content
        response = self.client.post(
            url + "/files",
            data={"expected_revision": str(task["revision"]), "material_type": "invoice_detail"},
            files={"files": ("重复原件.xlsx", raw_output)},
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        self.assertEqual(task["processing"]["status"], "ready_for_analysis")
        self.assertEqual(task["processing"]["invoice_summaries"], original_summaries)
        self.assertEqual(len(task["files"]), 5)
        self.assertEqual([f["id"] for f in task["files"]], [letter * 32 for letter in ("f", "e", "d", "c", "0")])
        self.assertTrue(any(i["code"] == "duplicate_file" for i in task["processing"]["notices"]))
        input_doc = next(
            d
            for d in task["documents"]
            if d["material_type"] == "invoice_detail" and d["records"][0]["direction"] == "进项"
        )
        url = "/api/enterprise/input-tasks/" + task["id"]
        raw_input = self.client.get(url + "/originals/" + input_doc["id"]).content

        def exclude(value):
            response = self.client.post(
                url + "/prepare",
                json={"expected_revision": task["revision"], "source_options": {input_doc["id"]: {"excluded": value}}},
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        task = exclude(True)
        self.assertEqual(task["processing"]["status"], "needs_completion")
        self.assertEqual(sum(g["count"] for g in task["processing"]["invoice_summaries"]), 1)
        task = exclude(False)
        self.assertEqual(task["processing"]["status"], "ready_for_analysis")
        self.assertEqual(task["processing"]["invoice_summaries"], original_summaries)
        versions = material_batches.read(self.store, self.admin, task["id"])["versions"]
        prior = next(v["payload"] for v in versions if v["revision"] == earlier["revision"])
        self.assertEqual(prior["processing"], earlier["processing"])
        self.assertEqual(self.client.get(url + "/originals/" + input_doc["id"]).content, raw_input)

    def test_quarter_task_requires_each_applicable_form_to_cover_each_month(self):
        response = self.client.post(
            "/api/enterprise/input-tasks",
            json={
                "company_name": "季度合成验收企业",
                "tax_no": TAX,
                "start_date": "2026-01-01",
                "end_date": "2026-03-31",
                "applicable_forms": ["附表一"],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        for start, end in [("2026-01-01", "2026-01-31"), ("2026-02-01", "2026-02-28"), ("2026-03-01", "2026-03-31")]:
            task = self.upload(task, "account_balance", start=start, end=end)
            task = self.upload(task, "vat_declaration", start=start, end=end)
            if start != "2026-02-01":
                task = self.upload(task, "vat_declaration", start=start, end=end, form="附表一")
        self.assertTrue(
            any(
                i["code"] == "form_coverage_gap" and "2026-02-01 至 2026-02-28" in i["message"]
                for i in task["processing"]["issues"]
            )
        )
        self.assertFalse(
            any(i["code"] == "coverage_gap" and "申报表" in i["message"] for i in task["processing"]["issues"])
        )
        task = self.upload(task, "vat_declaration", start="2026-02-01", end="2026-02-28", form="附表一")
        self.assertFalse(
            any(
                i["code"] in {"main_form_gap", "form_coverage_gap", "missing_form"}
                for i in task["processing"]["issues"]
            )
        )
        self.assertEqual(len([r for r in task["processing"]["records"] if r["material_type"] == "vat_declaration"]), 12)

    def test_client_reassignment_revokes_task_download_and_upload_immediately(self):
        first = self.store.create_user(
            "core-accountant-one", "Core-test-2026!", "会计一", "accountant", self.admin["org_id"]
        )
        second = self.store.create_user(
            "core-accountant-two", "Core-test-2026!", "会计二", "accountant", self.admin["org_id"]
        )
        task = self.upload(self.create(), "account_balance")
        self.store.upsert_client(self.admin, task["task"]["company_name"], TAX, first["id"])
        url = "/api/enterprise/input-tasks/" + task["id"]
        fid = task["files"][0]["id"]
        self.login(first)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(url + "/originals/" + fid).status_code, 200)
        self.store.upsert_client(self.admin, task["task"]["company_name"], TAX, second["id"])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(url + "/originals/" + fid).status_code, 404)
        self.assertEqual(self.client.get("/api/enterprise/input-tasks").json(), [])
        with patch("src.core_materials.parse") as parser:
            response = self.client.post(
                url + "/files",
                data={"expected_revision": str(task["revision"]), "material_type": "invoice_detail"},
                files={"files": ("票.xlsx", book("invoice_detail"))},
            )
            self.assertEqual(response.status_code, 404)
            parser.assert_not_called()
        self.login(second)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_wrong_slot_and_unsafe_xml_leave_no_partial_files_or_revisions(self):
        task = self.create()
        url = "/api/enterprise/input-tasks/" + task["id"]
        for kind, name, raw in [
            ("account_balance", "票.xml", b"<Invoice/>"),
            ("invoice_detail", "恶意.xml", b'<!DOCTYPE x [<!ENTITY e "boom">]><Invoice/>'),
        ]:
            response = self.client.post(
                url + "/files",
                data={"expected_revision": str(task["revision"]), "material_type": kind},
                files={"files": (name, raw)},
            )
            self.assertEqual(response.status_code, 422, response.text)
        fresh = self.client.get(url).json()
        self.assertEqual(fresh["revision"], task["revision"])
        self.assertEqual(fresh["files"], [])

    def test_original_workbook_preview_uses_retained_cells_and_keeps_download(self):
        task = self.create()
        url = f"/api/enterprise/input-tasks/{task['id']}"
        vat = load_workbook(BytesIO(book("vat_declaration")))
        extra = vat.create_sheet("申报附表")
        extra["A1"] = "<b>附表原文</b>"
        extra["A31"] = "附表第 31 行"
        vat.create_sheet("隐藏工作表").sheet_state = "hidden"
        stream = BytesIO()
        vat.save(stream)
        vat.close()
        for kind, filename, raw, label in (
            ("account_balance", "科目余额表.xlsx", book("account_balance"), "库存现金"),
            ("account_balance", "旧版余额表.xls", balance_xls(), "库存现金"),
            ("vat_declaration", "增值税申报表.xlsx", stream.getvalue(), "应税销售额"),
        ):
            upload = self.client.post(url + "/files", data={
                "expected_revision": str(task["revision"]), "material_type": kind,
            }, files={"files": (filename, raw)})
            self.assertEqual(upload.status_code, 200, upload.text)
            task = upload.json()
            file_id = next(key for key, item in task["source_options"].items() if item["original_name"] == filename)
            original = f"{url}/originals/{file_id}"
            preview = self.client.get(original, params={"preview": "true"})
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertIn("text/html", preview.headers["content-type"])
            self.assertIn("no-store", preview.headers["cache-control"])
            self.assertIn(filename, preview.text)
            self.assertIn(label, preview.text)
            self.assertEqual(self.client.get(original).content, raw)

        self.assertIn("申报附表", preview.text)
        self.assertNotIn("隐藏工作表", preview.text)
        appendix = self.client.get(original, params={"preview": "true", "sheet": 1})
        self.assertIn("&lt;b&gt;附表原文&lt;/b&gt;", appendix.text)
        self.assertNotIn("附表第 31 行", appendix.text)
        second_page = self.client.get(original, params={"preview": "true", "sheet": 1, "page": 2})
        self.assertIn("附表第 31 行", second_page.text)
        self.assertIn('scope="row">31', second_page.text)
        self.login(self.foreign)
        blocked = self.client.get(original, params={"preview": "true"})
        self.assertIn(blocked.status_code, (403, 404))
        self.assertNotIn("应税销售额", blocked.text)

    def test_all_pdf_slots_preserve_original_and_invoice_review_roundtrip(self):
        task = self.create()
        url = "/api/enterprise/input-tasks/" + task["id"]
        for kind, raw in [("account_balance", pdf_table("account_balance")), ("vat_declaration", pdf_table()), ("invoice_detail", invoice_pdf())]:
            response = self.client.post(url+"/files", data={"expected_revision":str(task["revision"]),"material_type":kind,"ocr":"1"}, files={"files":(kind+".pdf",raw)})
            self.assertEqual(response.status_code, 200, response.text)
            task=response.json()
            doc=next(d for d in task["documents"] if d["material_type"]==kind)
            self.assertTrue(doc["records"],doc)
            original=self.client.get(url+"/originals/"+doc["id"])
            self.assertEqual(original.status_code,200)
            self.assertEqual(original.content,raw)
        doc=next(d for d in task["documents"] if d["material_type"]=="invoice_detail")
        file_id,record_id=doc["id"],doc["records"][0]["id"]
        status={record_id:{"red_letter_status":"蓝字","void_status":"正常"}}
        def save(change):
            return self.client.post(url+"/prepare",json={"expected_revision":task["revision"],"source_options":{file_id:change}})
        response=save({"invoice_statuses":status,"source_reviewed":True})
        self.assertEqual(response.status_code,200,response.text)
        task=response.json()
        doc=next(d for d in task["documents"] if d["id"]==file_id)
        self.assertFalse({"pdf_source_review","ocr_review","invoice_status_missing"}&{i["code"] for i in doc["issues"]})
        self.assertEqual(doc["records"][0]["red_letter_status"],"蓝字")
        self.assertIsNone(doc["records"][0]["parsed_invoice_statuses"]["red_letter_status"])
        self.assertFalse(doc["records"][0]["requires_source_review"])
        self.assertIn("invoice_coverage_gap",{i["code"] for i in task["processing"]["issues"]})
        self.assertEqual(self.client.get(url).json()["source_options"][file_id]["invoice_statuses"],status)
        # Clearing a prior confirmation restores the missing-state blocker.
        response=save({"invoice_statuses":{record_id:{"red_letter_status":"","void_status":""}}})
        self.assertEqual(response.status_code,200,response.text)
        task=response.json()
        doc=next(d for d in task["documents"] if d["id"]==file_id)
        self.assertIn("invoice_status_missing",{i["code"] for i in doc["issues"]})
        self.assertTrue(doc["records"][0]["requires_source_review"])
        response=save({"invoice_statuses":{"foreign-record":{"void_status":"正常"}}})
        self.assertEqual(response.status_code,422)

    def test_other_two_scanned_pdf_upload_review_reopen_and_revoke(self):
        raw=(Path(__file__).parent/"fixtures"/"materials-scanned.pdf").read_bytes()
        balance={"account_name":"现金","opening_balance":"10","current_debit":"100","current_credit":"20","closing_balance":"90"}
        for kind in ["account_balance","vat_declaration"]:
            task=self.create()
            url="/api/enterprise/input-tasks/"+task["id"]
            answer={"tax_no":TAX,"tax_no_quote":"税号："+TAX,"period_start":"2026-01-01","period_end":"2026-01-31","unit":"元","quote":"来源表头"}
            if kind=="account_balance":
                answer["rows"]=[{"fields":balance,"quotes":balance}]
            else:
                answer.update(form_name="增值税纳税申报表主表",form_type="main",rows=[{"item_label":"应税销售额","declared_value":"100","column_scope":"本期数","quote":"应税销售额 100"}])
            with self.subTest(kind=kind),patch.dict(os.environ,{"TAXPEARLS_AI_ENABLED":"1","TAXPEARLS_AI_API_KEY":"synthetic"}),patch("src.core_materials.chat_content",return_value=json.dumps(answer)) as model:
                response=self.client.post(url+"/files",data={"expected_revision":str(task["revision"]),"material_type":kind,"ocr":"1"},files={"files":(kind+".pdf",raw)})
                self.assertEqual(response.status_code,200,response.text)
                task=response.json();doc=task["documents"][0];fid=doc["id"]
                self.assertEqual(self.client.get(url+"/originals/"+fid).content,raw)
                self.assertTrue(doc["records"][0]["requires_source_review"])
                for reviewed in [True,False]:
                    response=self.client.post(url+"/prepare",json={"expected_revision":task["revision"],"source_options":{fid:{"source_reviewed":reviewed}}})
                    self.assertEqual(response.status_code,200,response.text)
                    task=response.json();doc=task["documents"][0]
                    self.assertEqual(doc["records"][0]["requires_source_review"],not reviewed)
                    self.assertEqual("ocr_review" in {i["code"] for i in doc["issues"]},not reviewed)
                    self.assertEqual(self.client.get(url).json()["documents"][0]["records"],doc["records"])
                self.assertEqual(model.call_count,1)

    def test_scanned_invoice_review_uses_cache_and_revokes_without_model(self):
        task=self.create()
        url="/api/enterprise/input-tasks/"+task["id"]
        fields={"invoice_no":"12345678901234567890","issue_date":"2026-01-15","buyer_tax_no":OTHER,"seller_tax_no":TAX,"amount_excluding_tax":"100","tax_amount":"13"}
        answer={"unit":"元","rows":[{"fields":fields,"quotes":fields}]}
        raw=(Path(__file__).parent/"fixtures"/"materials-scanned.pdf").read_bytes()
        with patch.dict(os.environ,{"TAXPEARLS_AI_ENABLED":"1","TAXPEARLS_AI_API_KEY":"synthetic"}),patch("src.core_materials.chat_content",return_value=json.dumps(answer)) as model:
            response=self.client.post(url+"/files",data={"expected_revision":str(task["revision"]),"material_type":"invoice_detail","ocr":"1"},files={"files":("扫描票.pdf",raw)})
            self.assertEqual(response.status_code,200,response.text)
            task=response.json();doc=task["documents"][0]
            self.assertTrue(doc["ocr_candidate"])
            rid=doc["records"][0]["id"]
            for status,reviewed in [({"red_letter_status":"蓝字","void_status":"正常"},True),({"red_letter_status":"","void_status":""},False)]:
                response=self.client.post(url+"/prepare",json={"expected_revision":task["revision"],"source_options":{doc["id"]:{"invoice_statuses":{rid:status},"source_reviewed":reviewed}}})
                self.assertEqual(response.status_code,200,response.text)
                task=response.json();doc=task["documents"][0]
                self.assertEqual(doc["records"][0]["requires_source_review"],not reviewed)
                self.assertEqual("invoice_status_missing" in {i["code"] for i in doc["issues"]},not reviewed)
            self.assertEqual(model.call_count,1)

    def test_ocr_review_cache_revoke_and_metadata_restore_without_more_calls(self):
        task = self.ready_task()
        vat = next(d for d in task["documents"] if d["material_type"] == "vat_declaration")
        url = "/api/enterprise/input-tasks/" + task["id"]
        response = self.client.post(
            url + "/prepare",
            json={"expected_revision": task["revision"], "source_options": {vat["id"]: {"excluded": True}}},
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        answer = {
            "form_name": "增值税纳税申报表主表",
            "form_type": "main",
            "tax_no": TAX,
            "tax_no_quote": "纳税人识别号：" + TAX,
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "unit": "元",
            "quote": "申报主表",
            "rows": [
                {
                    "item_label": "销售额",
                    "item_key": "1",
                    "declared_value": "100.0123",
                    "column_scope": "本期数",
                    "quote": "销售额 100.0123",
                }
            ],
        }
        with (
            patch.dict(os.environ, {"TAXPEARLS_AI_ENABLED": "1", "TAXPEARLS_AI_API_KEY": "synthetic"}),
            patch("src.core_materials.chat_content", return_value=json.dumps(answer)) as call,
        ):
            response = self.client.post(
                url + "/files",
                data={"expected_revision": str(task["revision"]), "material_type": "vat_declaration", "ocr": "1"},
                files={
                    "files": ("扫描.pdf", (Path(__file__).parent / "fixtures" / "materials-scanned.pdf").read_bytes())
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            task = response.json()
            scan = next(d for d in task["documents"] if d["name"] == "扫描.pdf")
            fid = scan["id"]
            self.assertEqual(call.call_count, 1)
            self.assertEqual(task["processing"]["status"], "needs_completion")
            response = self.client.post(
                url + "/prepare",
                json={"expected_revision": task["revision"], "source_options": {fid: {"source_reviewed": True}}},
            )
            self.assertEqual(response.status_code, 200, response.text)
            task = response.json()
            self.assertEqual(task["processing"]["status"], "ready_for_analysis")
            self.assertEqual(call.call_count, 1)
            response = self.client.post(
                url + "/prepare",
                json={
                    "expected_revision": task["revision"],
                    "source_options": {fid: {"confirmed_metadata": {"unit": "万元"}}},
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            task = response.json()
            self.assertEqual(task["processing"]["status"], "needs_completion")
            self.assertTrue(any(i["code"] == "ocr_review" for i in task["processing"]["issues"]))
            response = self.client.post(
                url + "/prepare",
                json={
                    "expected_revision": task["revision"],
                    "source_options": {fid: {"confirmed_metadata": {}, "source_reviewed": True}},
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            task = response.json()
            scan = next(d for d in task["documents"] if d["id"] == fid)
            self.assertEqual(scan["records"][0]["unit"], "元")
            self.assertEqual(call.call_count, 1)

    def test_changed_invoice_and_red_void_values_never_auto_adjust_or_overwrite(self):
        from openpyxl import load_workbook

        task = self.ready_task()
        url = "/api/enterprise/input-tasks/" + task["id"]
        wb = load_workbook(BytesIO(book("invoice_detail")))
        s = wb.active
        s.cell(6, 6, "99")
        out = BytesIO()
        wb.save(out)
        wb.close()
        response = self.client.post(
            url + "/files",
            data={"expected_revision": str(task["revision"]), "material_type": "invoice_detail"},
            files={"files": ("更正票.xlsx", out.getvalue())},
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        self.assertTrue(any(i["code"] == "invoice_conflict" for i in task["processing"]["issues"]))
        original = next(
            d
            for d in task["documents"]
            if d["material_type"] == "invoice_detail" and d["records"][0]["tax_amount"] == "13.0016"
        )
        self.assertEqual(original["records"][0]["raw_record"]["5"], "13.0016")
        wb = load_workbook(BytesIO(book("invoice_detail")))
        s = wb.active
        s.cell(6, 1, "RED-NEW-ID")
        s.cell(6, 5, "-50.01")
        s.cell(6, 6, "-6.50")
        s.cell(6, 7, "红字")
        s.cell(6, 8, "作废")
        out = BytesIO()
        wb.save(out)
        wb.close()
        response = self.client.post(
            url + "/files",
            data={"expected_revision": str(task["revision"]), "material_type": "invoice_detail"},
            files={"files": ("红字作废.xlsx", out.getvalue())},
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        group = next(g for g in task["processing"]["invoice_summaries"] if g["red_letter_status"] == "红字")
        self.assertEqual(group["amount_excluding_tax"], "-50.01")
        self.assertEqual(group["tax_amount"], "-6.50")
        self.assertEqual(group["void_status"], "作废")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audits").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
