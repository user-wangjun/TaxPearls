"""End-to-end parity of real file readers. Only synthetic inputs. Keep no extracted data."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import json

import cv2
from openpyxl import Workbook, load_workbook

from admission import offline, review, scan
from auto_fields import Automatic
from main import engine, pdf, native_lines
from materials import export
from raster_fixture import raster
from vat_forms import LAYOUTS

ROOT = Path(__file__).resolve().parents[2] / "samples" / "合成测试数据"


def invoice_sheet(book, p):
    # Independent reference positions in the public two-line invoice fixture.
    text = [line["text"] for line in native_lines(p, 1)[0]]
    assert len(text) >= 59 and "开票人" in text[58]
    sheet = book.create_sheet()
    for label, i in zip(
        "发票号码 开票日期 购买方名称 购买方税号 销售方名称 销售方税号 金额合计 税额合计 价税合计 开票人".split(),
        [4, 5, 16, 18, 19, 21, 48, 49, 52, 58],
        strict=True,
    ):
        sheet.append([label, text[i].split("：")[-1].replace("（小写）", "")])
    sheet.append(text[22:30])
    for start in (30, 38):
        sheet.append(text[start : start + 8])


def declaration_sheet(book, root, tag):
    form = LAYOUTS[tag]
    values = json.loads((root / f"office-{tag}.json").read_text(encoding="utf8"))
    sheet = book.create_sheet()
    sheet.append(["表名", form["title"]])
    sheet.append(["金额单位", "元"])
    cols = list(dict.fromkeys(c for _, _, c, _ in form["cells"]))
    sheet.append(["行次", "项目", *cols])
    for row, name in dict((r, name) for r, name, _, _ in form["cells"]).items():
        sheet.append([row, name, *[values.get(row + "|" + col) for col in cols]])


def fixtures(tmp, tag, root, unit=None, *, full=False):
    if tag in ("G", "G2"):
        src = root / f"office-{tag}.pdf"
    else:
        src = next(ROOT.glob(tag + "*.pdf"))
    original = tmp / "native.pdf"
    image = tmp / "scan.pdf"
    xlsx = tmp / "data.xlsx"
    book = Workbook()
    book.remove(book.active)
    with pdf.open(src) as base, pdf.open() as doc, pdf.open() as photos:
        doc.insert_pdf(
            base,
            to_page=0
            if unit is not None
            else len(base) - 1
            if full
            else min(1, len(base) - 1),
        )
        if unit is not None:
            p = doc[0]
            p.add_redact_annot(pdf.Rect(170, 62, 300, 74))
            p.apply_redactions()
            if unit:
                p.insert_text(
                    (172, 70),
                    "金额单位：" + unit + "  币种：人民币",
                    fontname="china-s",
                    fontsize=9,
                )
        doc.save(original)
        for p in doc:
            assert p.get_text().strip()
            if tag in ("G", "G2"):
                declaration_sheet(book, root, tag)
                with raster(p, "scan") as photo:
                    photos.insert_pdf(photo)
            else:
                if tag != "01":
                    invoice_sheet(book, p)
                pix = p.get_pixmap(matrix=pdf.Matrix(2.5, 2.5), colorspace=pdf.csGRAY)
                out = photos.new_page(width=p.rect.width, height=p.rect.height)
                out.insert_image(p.rect, stream=pix.tobytes("jpeg", jpg_quality=90))
        assert all(not p.get_text().strip() for p in photos)
        photos.save(image)
    if tag == "01":
        original_book = next(ROOT.glob("01-*.xlsx"))
        if unit is None:
            xlsx = original_book
        else:
            book = load_workbook(original_book)
            book.active.delete_rows(21, book.active.max_row)
            book.active["A4"] = "单位：" + unit if unit else None
            book.save(xlsx)
    else:
        book.save(xlsx)
    return {"xlsx": xlsx, "native": original, "ocr": image}


def extract(target, route, path):
    t = perf_counter()
    pages = scan(target, path)
    assert all(p["route"] == route for p in pages), [
        (p["route"], p["alerts"]) for p in pages
    ]
    batch = [(path.name, None, pages)]
    report = review(batch)
    records = export([path], batch, report)["records"]
    duration = perf_counter() - t
    assert records and all(r["quality"]["requires_source_review"] for r in records)
    values = {}
    for i, row in enumerate(records):
        fs = {**row["fields"], **row.get("invoice", {}), **row.get("balance", {})}
        for k, v in fs.items():
            # The source XLSX states a ledger name, PDF states a company name.
            if row["material_type"] == "account_balance" and k in (
                "ledger_id",
                "company",
            ):
                continue
            values[i, k] = (v, row["quality"]["field_states"][k])
        for k, v in row["context"].items():
            values[i, "context." + k] = (v, "context")
    assert all(
        r["source"]["fields"] and not r["quality"]["allow_calculation"] for r in records
    )
    return (
        values,
        len(records),
        round(duration / len(pages), 3),
        report["files"][0]["reasons"],
    )


def run(root=None):
    cv2.setNumThreads(1)
    failures = 0
    with engine() as reader:
        for tag in ["01", "03", "04"] + (["G", "G2"] if root else []):
            with TemporaryDirectory() as tmp:
                runs = {
                    route: extract(Automatic(reader), route, path)
                    for route, path in fixtures(Path(tmp), tag, root).items()
                }
            ref = runs["xlsx"][0]
            for route, (actual, n, seconds, reasons) in runs.items():
                diff = [
                    k for k in ref.keys() | actual.keys() if ref.get(k) != actual.get(k)
                ]
                failures += len(diff)
                populated = sum(
                    v is not None and state == "present" for v, state in actual.values()
                )
                counts = {
                    state: sum(s == state for _, s in actual.values())
                    for state in ("invalid", "withheld", "missing")
                }
                print(
                    tag,
                    route,
                    n,
                    seconds,
                    populated,
                    counts,
                    len(diff),
                    sorted(diff)[:6],
                    reasons[:5],
                    flush=True,
                )
                if tag == "01":
                    assert n == 30 and populated == 390
                elif tag in ("03", "04"):
                    assert n == 4 and populated == 80
                else:
                    truth = json.loads(
                        (root / f"office-{tag}.json").read_text(encoding="utf8")
                    )
                    seen = {
                        (
                            actual[i, "item_key"][0]
                            + "|"
                            + actual[i, "context.column_scope"][0]
                        ): v
                        for (i, k), (v, state) in actual.items()
                        if k == "declared_value" and v is not None
                    }
                    assert seen == truth, tag
                assert populated and not counts["invalid"] and not counts["withheld"]
        for unit in ("万元", ""):
            with TemporaryDirectory() as tmp:
                variants = fixtures(Path(tmp), "01", root, unit)
                expected = None
                for route, path in variants.items():
                    data, n, _, _ = extract(Automatic(reader), route, path)
                    assert n == 15
                    assert data[0, "current_debit"] == (
                        ("11000000000.00", "present") if unit else (None, "withheld")
                    )
                    assert sum(state == "withheld" for _, state in data.values()) == (
                        0 if unit else 105
                    )
                    if expected is None:
                        expected = data
                    assert data == expected, (unit, route)
                print("unit", unit or "missing", "3 routes matched", n)
    if failures:
        raise SystemExit(f"{failures} differences")


if __name__ == "__main__":
    sys.addaudithook(offline)
    run(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
