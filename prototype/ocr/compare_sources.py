"""Synthetic mixed-source regression. No persisted copies of original materials."""

from tempfile import TemporaryDirectory
from pathlib import Path
import sys

import cv2
from admission import offline, review, scan
from cross_checks import reconcile
from auto_fields import Automatic
from compare_cleaning import fixtures
from main import engine
from openpyxl import load_workbook, Workbook
from compare_cleaning import ROOT, invoice_sheet, declaration_sheet
from main import pdf
from source_preview import preview, NET_TAX_GROSS
from copy import deepcopy
from materials import export
from readiness import Controls, Book, Register, assess

SCOPE = ("模拟星澜商贸有限公司", "91310000SIM20260901", "2026-09-01", "2026-09-30")


def sample(root=None):
    cv2.setNumThreads(1)
    paths = []
    batch = []
    with TemporaryDirectory() as folder, engine() as reader:
        for tag in ["01", "03", "04"] + (["G", "G2"] if root else []):
            tmp = Path(folder) / tag
            tmp.mkdir()
            files = fixtures(tmp, tag, root, full=True)
            if tag in ("03", "04"):
                # Keep only the header/total rows of a second export for each ticket.
                book = load_workbook(files["xlsx"])
                for sheet in book:
                    sheet.delete_rows(11, 3)
                files["summary"] = tmp / "headers.xlsx"
                book.save(files["summary"])
            for route, path in files.items():
                pages = scan(Automatic(reader), path)
                assert all(
                    p["route"] == ("xlsx" if route == "summary" else route)
                    for p in pages
                ), (
                    tag,
                    route,
                    [p["alerts"] for p in pages],
                )
                paths.append(path)
                batch.append((tag + "-" + route, None, pages))
                print(
                    tag,
                    route,
                    len(pages),
                    [(i, p["alerts"]) for i, p in enumerate(pages) if p["alerts"]],
                    flush=True,
                )
        return export(paths, batch, review(batch, *SCOPE), *SCOPE)


def select(data, routes, short=False):
    sources = [s for s in data["sources"] if s["name"].split("-")[-1] in routes]
    names = {s["file_id"]: s["name"] for s in sources}

    def include(row):
        name = names.get(row["source"]["file_id"])
        return name and (
            not short
            or name[:2] not in ("03", "04")
            or int(row["id"].split(":")[1]) <= 2
        )

    return {
        **data,
        "sources": sources,
        "records": [r for r in data["records"] if include(r)],
    }


def verify(data):
    original = deepcopy(data)
    for short in (True, False):
        baseline = None
        for routes in (
            ["xlsx"],
            ["native"],
            ["ocr"],
            ["xlsx", "native", "ocr"],
            ["xlsx", "native", "ocr", "summary"],
        ):
            selected = select(data, routes, short)
            result = preview(selected)
            assert all(
                v["reason"] == "declaration_scope_unconfirmed" for v in result["issues"]
            ), result["issues"]
            (group,) = result["ledgers"]
            nodes = group["accounts"]
            assert len(nodes) == 30 and sum(n["counted"] for n in nodes.values()) == 16
            assert sum(n["parent"] is None for n in nodes.values()) == 14
            assert (
                nodes["6001"]["current_credit"] == "1200000.00"
                and nodes["6401"]["current_debit"] == "800000.00"
            )
            for k, n in (
                ("opening", "2500000.00"),
                ("current", "4777000.00"),
                ("closing", "4157000.00"),
            ):
                assert (
                    group["totals"][k + "_debit"] == group["totals"][k + "_credit"] == n
                )
            assert group["metrics"]["营业收入"]["missing"] == ["6051"]
            assert group["metrics"]["营业成本"]["missing"] == ["6402"]
            assert group["metrics"]["账面.进项税额"]["value"] == "91000.00"
            assert group["metrics"]["账面.销项税额"]["value"] == "156000.00"
            entries = result["invoices"]
            assert len(entries) == (4 if short else 22)
            assert all(len(t["lines"]) == 2 for t in entries)
            assert len(set(t["number"] for t in entries)) == len(entries)
            for key, expected in (
                (
                    "input",
                    (2, 140000, 18200, 158200)
                    if short
                    else (10, 700000, 91000, 791000),
                ),
                (
                    "output",
                    (2, 180000, 23400, 203400)
                    if short
                    else (12, 1200000, 156000, 1356000),
                ),
            ):
                totals = result["invoice_totals"][key]
                assert (totals["count"], *(totals[k] for k in NET_TAX_GROSS)) == (
                    expected[0],
                    *(f"{v}.00" for v in expected[1:]),
                )
            # Check every input row appears exactly once and no two offsets cancel.
            ids = [
                r["id"]
                for r in selected["records"]
                if r["material_type"] != "vat_declaration"
            ]
            linked = [ref for n in nodes.values() for ref in n["source_ids"]] + [
                ref for t in entries for ref in t["source_ids"]
            ]
            assert len(set(ids)) == len(ids) and sorted(ids) == sorted(linked)
            copies = len(routes) - int("summary" in routes)
            assert all(len(n["source_ids"]) == copies for n in nodes.values())
            assert all(
                len(line["source_ids"]) == copies
                for t in entries
                for line in t["lines"].values()
            )
            snapshot = deepcopy([nodes, entries])
            for node in snapshot[0].values():
                del node["source_ids"]
            for invoice in snapshot[1]:
                del invoice["source_ids"]
                for line in invoice["lines"].values():
                    del line["source_ids"]
            if baseline is None:
                baseline = snapshot
            assert snapshot == baseline
            print(
                "short" if short else "full",
                routes,
                len(nodes),
                len(entries),
                len(ids),
                "OK",
            )
    mixed = select(data, ["xlsx", "native", "ocr", "summary"])
    # Re-upload two files with new ids; ordering and multiplicity cannot change the preview sums.
    extra = deepcopy(select(data, ["xlsx"]))
    for s in extra["sources"]:
        s["file_id"] = "again-" + s["file_id"]
    for r in extra["records"]:
        r["id"] = "again-" + r["id"]
        r["source"]["file_id"] = "again-" + r["source"]["file_id"]
    retry = preview(
        {
            **data,
            "sources": mixed["sources"] + extra["sources"],
            "records": list(reversed(mixed["records"] + extra["records"])),
        }
    )
    assert (
        retry["invoice_totals"] == result["invoice_totals"]
        and retry["ledgers"][0]["totals"] == group["totals"]
    )
    bad = deepcopy(mixed)
    detail = next(
        r
        for r in bad["records"]
        if r["material_type"] == "invoice_detail" and r["context"]["grain"] == "line"
    )
    bad["records"].remove(detail)
    assert preview(bad)["invoice_totals"] is None
    bad = deepcopy(mixed)
    bad["records"][0]["fields"]["current_debit"] = "1.00"
    assert preview(bad)["ledgers"] is None
    assert data == original
    print("Repeated import, lost detail, conflicting ledger: OK")


def synthetic_controls(d):
    # Simulate separate checked export manifests. Never infer activity from missing rows.
    c = Controls(
        scope=d["task"],
        reviewed=[s["sha256"] for s in d["sources"]],
        confirmed_vat_scope=[
            s["sha256"] for s in d["sources"] if s["material_type"] == "vat_declaration"
        ],
        required_cells=["G|1|一般项目本月数", "G2|1|份数"],
        required_forms=["G", "G2"],
        book=Book(
            exported_codes="1002 100201 1122 112201 1405 140501 1601 160101 1602 160201 2202 220201 2211 221101 2221 22210101 22210105 4001 400101 4104 410401 6001 600101 6401 640101 6601 660101 6602 660201 660202".split(),
            debit="4777000",
            credit="4777000",
            excludes_inactive=True,
            confirmed_inactive=["6051", "6402"],
        ),
        registers={
            k: Register(
                tickets={f"2626090{idx}{i:012}": "blue" for i in range(1, n + 1)},
                net=net,
                tax=tax,
            )
            for k, idx, n, net, tax in [
                ("output", 1, 12, "1200000", "156000"),
                ("input", 2, 10, "700000", "91000"),
            ]
        },
    )
    return c


def verify_embedded_exports(root):
    """Positive control only: copies of the same values with explicit export headers."""
    with TemporaryDirectory() as temp:
        paths = []
        batch = []
        for tag in ("01", "03", "04", "G", "G2"):
            if tag == "01":
                book = load_workbook(next(ROOT.glob("01-*.xlsx")))
                headers = [
                    ("科目范围", "全部科目"),
                    ("导出科目数", "30"),
                    ("隐藏本期零发生额科目", "是"),
                    ("本期零发生额科目", "6051、6402"),
                ]
            else:
                book = Workbook()
                book.remove(book.active)
                if tag.startswith("G"):
                    declaration_sheet(book, root, tag)
                    headers = [
                        ("纳税人名称", SCOPE[0]),
                        ("纳税人识别号", SCOPE[1]),
                        ("税款所属期", SCOPE[2] + "至" + SCOPE[3]),
                        ("本期报送表单", "G、G2"),
                    ]
                else:
                    with pdf.open(next(ROOT.glob(tag + "*.pdf"))) as doc:
                        for page in doc:
                            invoice_sheet(book, page)
                            sheet = book.worksheets[-1]
                            sheet.insert_rows(1, 2)
                            sheet["A1"], sheet["B1"] = "红字状态", "蓝字"
                            sheet["A2"], sheet["B2"] = "作废状态", "正常"
                    side, count, net, tax = (
                        ("销项", 12, 1200000, 156000)
                        if tag == "03"
                        else ("进项", 10, 700000, 91000)
                    )
                    headers = [
                        (
                            "全期" + side + "汇总",
                            f"2026-09-01至2026-09-30；发票份数：{count}；不含税金额：{net}.00；税额：{tax}.00",
                        )
                    ]
            sheet = book.worksheets[0]
            sheet.insert_rows(1, len(headers))
            for idx, (key, value) in enumerate(headers, 1):
                sheet.cell(idx, 1, key)
                sheet.cell(idx, 2, value)
            path = Path(temp) / (tag + ".xlsx")
            book.save(path)
            pages = scan(None, path)
            assert all(p["route"] == "xlsx" for p in pages), (
                tag,
                [p["alerts"] for p in pages],
            )
            paths.append(path)
            batch.append((tag, None, pages))
        data = export(paths, batch, review(batch, *SCOPE), *SCOPE)
        result = assess(data)
        assert result["complete"], result["coverage"]
        assert (
            sum(
                f["eligible"]
                for group in result["fields"].values()
                for f in group.values()
            )
            == 100
        )
        assert result["fields"]["account_balance"]["营业收入"]["value"] == "1200000.00"
        assert result["fields"]["account_balance"]["营业成本"]["value"] == "800000.00"
        for idx, key, bad, group in (
            (0, "count", "31", "account_balance"),
            (0, "range", "部分", "account_balance"),
            (
                1,
                "register",
                ["output", *SCOPE[2:], 13, "1200000.00", "156000.00"],
                "output",
            ),
            (
                2,
                "register",
                ["input", *SCOPE[2:], 10, "700000.00", "91000.01"],
                "input",
            ),
            (3, "forms", ["G", "G1", "G2"], "vat_declaration"),
        ):
            changed = deepcopy(data)
            changed["sources"][idx]["checks"][0]["printed"][key] = bad
            failed = assess(changed)
            assert not failed["complete"] and failed["coverage"][group]
        print("Enriched XLSX only, no controls: 100 fields; 5 mismatches held")


def cross_regression(ds, raw, controls):
    report = reconcile(ds, raw)
    assert report["status"] == "review" and not report["allow_calculation"]
    assert all(check["status"] == "insufficient" for check in report["checks"])
    assert not any(a["route"] == "risk_review" for a in report["actions"])
    # The random VAT grid is an OCR fixture. Build separate normalized case copies.
    case = deepcopy(ds)
    known = deepcopy(controls)
    known.sales_comparable = True

    def set_amount(form, row, column, value):
        found = False
        for r in case["records"]:
            ctx = r["context"]
            if (
                ctx.get("form_identity"),
                r["fields"].get("item_key"),
                ctx.get("column_scope"),
            ) == (form, row, column):
                r["fields"]["declared_value"] = value
                r["quality"]["field_states"]["declared_value"] = "present"
                found = True
        assert found

    col = "一般项目本月数"
    for k, value in (
        ("1", "1200000.00"),
        ("11", "156000.00"),
        ("12", "91000.00"),
        ("18", "91000.00"),
        ("19", "65000.00"),
    ):
        set_amount("G", k, col, value)
        if k in ("1", "11", "12"):
            set_amount("G", k, "即征即退本月数", "0.00")
    set_amount("G2", "12", "税额", "91000.00")

    def run():
        return reconcile(case, assess(case, known), known)

    aligned = run()
    assert aligned["status"] == "aligned" and len(aligned["checks"]) == 11, aligned[
        "actions"
    ]
    set_amount("G", "1", col, "1199999.99")
    low = run()
    assert [c["difference"] for c in low["checks"] if c.get("trace")] == ["0.01"]
    assert sum(a["route"] == "risk_review" for a in low["actions"]) == 1
    known.sales_comparable = False
    assert not any(a["route"] == "risk_review" for a in run()["actions"])
    set_amount("G", "1", col, "1200000.00")
    set_amount("G2", "12", "税额", "90999.99")
    assert any(
        a["area"] == "deduction" and a["route"] == "review_source"
        for a in run()["actions"]
    )
    print(
        "Cross checks: raw held, aligned copy, cent difference, basis hold, supplement conflict OK"
    )


def verify_readiness(data):
    controls = synthetic_controls(data)
    baseline = None
    for routes in (["xlsx"], ["native"], ["ocr"], ["xlsx", "native", "ocr", "summary"]):
        ds = select(data, routes)
        raw = assess(ds)
        assert not raw["complete"] and not raw["allow_calculation"]
        eligible = {
            k: f["value"]
            for items in raw["fields"].values()
            for k, f in items.items()
            if f["eligible"]
        }
        assert eligible == {
            "账面.进项税额": "91000.00",
            "账面.销项税额": "156000.00",
        }, eligible
        for direction, count, tax in (
            ("input", 10, "91000.00"),
            ("output", 12, "156000.00"),
        ):
            checked = raw["tickets"][direction]
            assert checked["unique"] == count, raw["coverage"]
            assert checked["status_verified"] == (0 if routes == ["xlsx"] else count)
            assert "register_unverified" in raw["coverage"][direction]
            if routes != ["xlsx"]:
                assert checked["observed_totals"]["tax_amount"] == tax
        print("Embedded", routes, eligible, raw["coverage"])
        cross_regression(ds, raw, controls)
        assert "missing_period" in raw["coverage"]["vat_declaration"]
        result = assess(ds, controls)
        assert result["complete"] and not result["allow_calculation"], result[
            "coverage"
        ]
        snapshot = {
            kind: {k: f["value"] for k, f in fields.items()}
            for kind, fields in result["fields"].items()
        }
        assert snapshot["account_balance"] == {
            "营业收入": "1200000.00",
            "营业成本": "800000.00",
            "账面.进项税额": "91000.00",
            "账面.销项税额": "156000.00",
        }
        assert snapshot["input"]["amount_including_tax"] == "791000.00"
        assert snapshot["output"]["amount_including_tax"] == "1356000.00"
        assert len(snapshot["vat_declaration"]) == 200
        assert sum(v is not None for v in snapshot["vat_declaration"].values()) == 90
        if baseline is None:
            baseline = snapshot
        assert baseline == snapshot
        print("Scoped controls", routes, "100 eligible, 110 blank, raw held")

    for route in ("xlsx", "native", "ocr"):
        changed = deepcopy(select(data, [route]))
        book = next(
            s for s in changed["sources"] if s["material_type"] == "account_balance"
        )
        footer = book["checks"][-1]["totals"]
        footer["debit"]["observed"] = "0.00"
        assert "book_total_mismatch" in assess(changed)["coverage"]["account_balance"]
        book["checks"][-1]["totals"] = None
        assert (
            "book_inventory_unverified"
            in assess(changed)["coverage"]["account_balance"]
        )
        changed["records"][0]["balance"]["tax_no"] = "OTHER"
        assert "tax_no_conflict" in assess(changed)["coverage"]["account_balance"]
    mixed = deepcopy(select(data, ["native", "ocr"]))
    source = next(s for s in mixed["sources"] if s["name"] == "03-ocr")
    source["checks"][0]["printed"]["void_status"] = "作废"
    conflict = assess(mixed)
    assert "invoice_header_conflict" in conflict["coverage"]["output"]
    assert conflict["tickets"]["input"]["status_verified"] == 10
    print("Embedded totals, identity, status conflicts held")
    partial = deepcopy(controls)
    partial.book.confirmed_inactive = []
    result = assess(data, partial)
    assert not result["complete"]
    ledger = result["fields"]["account_balance"]
    assert {name for name, v in ledger.items() if not v["eligible"]} == {
        "营业收入",
        "营业成本",
    }
    partial.book.confirmed_inactive = ["6051"]
    result = assess(data, partial)
    ledger = result["fields"]["account_balance"]
    assert (
        ledger["营业收入"]["value"] == "1200000.00"
        and ledger["营业成本"]["value"] is None
    )
    partial.book.excludes_inactive = False
    assert not assess(data, partial)["fields"]["account_balance"]["营业收入"][
        "eligible"
    ]
    print("No evidence / only 6051 / no export policy: correct field isolation")
    short = assess(select(data, ["xlsx"], True), controls)
    assert all(
        "ticket_inventory_mismatch" in short["coverage"][k] for k in ("input", "output")
    )
    assert short["fields"]["account_balance"]["营业收入"]["eligible"]
    print("Four tickets against full register held; ledger retained")

    clean = select(data, ["native"])
    for kind, key, bad in (
        ("account_balance", "company", "另一主体"),
        ("account_balance", "tax_no", "OTHER"),
        ("account_balance", "period_start", "2026-08-01"),
        ("invoice_detail", "seller_name", "另一主体"),
        ("invoice_detail", "issue_date", "2026-09-31"),
        ("invoice_detail", "issue_date", "2026-10-01"),
        ("invoice_detail", "seller_tax_no", "OTHER"),
        ("vat_declaration", "tax_no", "OTHER"),
        ("vat_declaration", "period_end", "2026-08-31"),
        ("vat_declaration", "company", "另一主体"),
    ):
        ds = deepcopy(clean)
        row = next(r for r in ds["records"] if r["material_type"] == kind)
        dest = (
            row["fields"]
            if kind == "invoice_detail"
            else row["balance"]
            if kind == "account_balance" and key != "period_start"
            else row["context"]
        )
        dest[key] = bad
        result = assess(ds, controls)
        assert not result["complete"] and result["issues"], (kind, key)
        assert not any(
            v["eligible"]
            for v in result["fields"][
                "output" if kind == "invoice_detail" else kind
            ].values()
        )
        assert all(
            v["eligible"]
            for v in result["fields"][
                "account_balance" if kind != "account_balance" else "input"
            ].values()
        )
    print("10 entity/period mutations held")
    for form in ("G", "G2"):
        ds = deepcopy(clean)
        ds["records"] = [
            r for r in ds["records"] if r["context"].get("form_identity") != form
        ]
        assert (
            "form_inventory_mismatch"
            in assess(ds, controls)["coverage"]["vat_declaration"]
        )
    ds = deepcopy(clean)
    row = next(r for r in ds["records"] if r["material_type"] == "vat_declaration")
    row["quality"]["withheld_fields"] = ["declared_value"]
    result = assess(ds, controls)
    assert not result["complete"]
    vat = result["fields"]["vat_declaration"]
    assert not vat["G|1|一般项目本月数"]["eligible"]
    assert vat["G|1|一般项目本年累计"]["value"] == "0.00"
    assert sum(f["eligible"] for f in vat.values()) == 89
    print("Missing forms and withheld cell held; explicit zero retained")


if __name__ == "__main__":
    sys.addaudithook(offline)
    data = sample(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
    verify(data)
    if len(sys.argv) > 1:
        verify_readiness(data)
        verify_embedded_exports(Path(sys.argv[1]))
