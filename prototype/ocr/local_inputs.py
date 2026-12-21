"""Local-only adapters. No provider settings, network client, or remote fallback."""

import re
from datetime import date
from openpyxl.utils import get_column_letter
from decimal import Decimal

import numpy as np

from auto_fields import decode, KINDS, META
from cleaning import standardize
from embedded import extract
from src.workbooks import open_workbook
from field_mapping import map_lines
from main import native_lines, pdf
from pages import check_return, guard_amounts, read_page
from schema import field, page
from target_fields import norm, TABLES
from vat_forms import LAYOUTS

META_KEYS = {
    **META,
    "销售方名称": "seller",
    "购买方名称": "buyer",
    "销售方税号": "seller_id",
    "购买方税号": "buyer_id",
    "纳税人识别号": "tax_id",
    "统计期间": "period",
    "税款所属期": "period",
    "纳税人名称": "company",
    "企业名称": "company",
    "开票人": "issuer",
    "发票代码": "invoice_code",
    "红字状态": "red_letter_status",
    "作废状态": "void_status",
    "发票类型": "invoice_type",
    "备注": "remarks",
    "大写金额": "gross_words",
}


def excel_page(sheet):
    fields = {}
    labels = []
    profile = None
    metadata = {}
    count = 0
    grid = None
    printed = []
    remarks = []
    alerts = []

    def save(key, cell, part=None, column=None, **extras):
        address = (
            cell.coordinate
            if column is None
            else f"{get_column_letter(column)}{row_index}"
        )
        if key in fields:
            raise ValueError("duplicate field")
        original = cell.value if part is None else part
        text = (
            original.isoformat()[:10]
            if isinstance(original, date)
            else str(original)
            if original is not None
            else ""
        )
        if key in ("number", "buyer_id", "seller_id", "tax_id") and isinstance(
            original, (int, float)
        ):
            raise ValueError("unsafe formula, error or numeric identifier")
        if (
            key.endswith(".rate")
            and isinstance(original, (int, float))
            and "%" in cell.number_format
        ):
            text = format(Decimal(text) * 100, "f") + "%"
        fields[key] = field(
            text=text,
            value=norm(key, text) if text else None,
            source="xlsx",
            position=f"{sheet.title}!{address}",
            original_value=str(original) if original is not None else None,
            **extras,
        )

    if sheet.max_row * sheet.max_column > 200000:
        raise ValueError("too many cells")
    for row_index, cells in enumerate(sheet.iter_rows(), 1):
        values = [str(c.value).strip() if c.value is not None else "" for c in cells]
        if not any(values):
            continue
        if any(c.data_type in ("e", "f") for c in cells):
            raise ValueError("unverified Excel formulas or errors")
        if not profile:
            if values[0] in {
                "科目范围",
                "隐藏本期零发生额科目",
                "无发生额不显示",
                "导出科目数",
                "本期零发生额科目",
                "全期销项汇总",
                "全期进项汇总",
                "本期报送表单",
            } and not any(values[2:]):
                printed.append(values[0] + ":" + values[1])
                continue
            if values[0] == "备注" and len(values) > 1:
                remarks.append(values[1])
            if not any(values[1:]) and not fields and values[0] == "科目余额表":
                continue
            if not any(values[1:]) and re.match(
                r"(?:统计期间|账套|企业名称|纳税人识别号|金额单位|单位|币种)[:：]",
                values[0],
            ):
                for label, part in re.findall(
                    r"(统计期间|账套|企业名称|纳税人识别号|金额单位|单位|币种)[:：](.*?)(?=\s{2,}|；|;|$)",
                    values[0],
                ):
                    if label in ("单位", "金额单位", "币种"):
                        labels.append(label + ":" + part)
                    else:
                        save(
                            "ledger_id" if label == "账套" else META_KEYS[label],
                            cells[0],
                            part.strip(),
                        )
            elif values[0] in ("金额单位", "币种", "货币单位", "币别"):
                labels.append(values[0] + ":" + values[1])
            elif values[0] == "表名":
                matches = [k for k, v in LAYOUTS.items() if v["title"] == values[1]]
                if len(matches) != 1:
                    raise ValueError("unknown form")
                grid = matches[0]
            elif values[0] in META_KEYS and not any(values[2:]):
                save(META_KEYS[values[0]], cells[1])
            elif grid and values[:2] == ["行次", "项目"]:
                profile = grid
                layout = LAYOUTS[grid]
                metadata = {
                    "name": layout["title"],
                    "type": "main" if grid in ("G", "S") else "supplement",
                }
                columns = values[2:]
                if not columns or len(set(columns)) != len(columns):
                    raise ValueError("ambiguous columns")
                valid = {(str(k), col): name for k, name, col, _ in layout["cells"]}
                for key in ("tax_id", "company", "period"):
                    if key not in fields:
                        continue
                    value = fields.pop(key)["value"]
                    if not value:
                        raise ValueError("invalid declaration scope")
                    if key == "period":
                        metadata["period_start"], metadata["period_end"] = value.split(
                            "至"
                        )
                    else:
                        metadata["tax_no" if key == "tax_id" else key] = value
                if not metadata.get("tax_no") or not metadata.get("period_start"):
                    alerts.append("verify_declaration_identity_period")
            else:
                profile, columns = decode(values)
                if profile not in ("vat", "ledger", "service", "split"):
                    raise ValueError("unsupported headers")
            continue
        if not any(values[1:]) and values[0].startswith("合计仅汇总"):
            continue
        count += 1
        if grid:
            tag = values[0]
            for index, (col, cell) in enumerate(
                zip(columns, cells[2:], strict=True), 3
            ):
                key = tag + "|" + col
                if (tag, col) not in valid or key in layout.get("blocked", []):
                    if cell.value is not None:
                        raise ValueError("unexpected cell")
                    continue
                label = valid[tag, col]
                if label and values[1] != label:
                    raise ValueError("row label mismatch")
                save(
                    key,
                    cell,
                    column=index,
                    item_key=tag,
                    item_label=label or None,
                    column_scope=col,
                )
        else:
            for index, (col, cell) in enumerate(zip(columns, cells, strict=True), 1):
                save(f"{count}.{col}", cell, column=index)
    if not count:
        if (
            not profile
            and {
                "number",
                "date",
                "seller_id",
                "buyer_id",
                "sum_net",
                "sum_tax",
                "gross",
            }
            <= fields.keys()
        ):
            profile = "invoice_summary"
        else:
            raise ValueError("empty sheet")
    if grid and any(
        tag + "|" + col not in fields
        and tag + "|" + col not in layout.get("blocked", [])
        for tag, col in valid
    ):
        alerts.append("incomplete_grid")
    d = page(
        kind="declaration"
        if grid
        else ("invoice" if profile == "invoice_summary" else KINDS[profile]),
        profile=profile,
        route="xlsx",
        fields=fields,
        form=metadata or None,
        alerts=alerts,
        evidence={"sheet": sheet.title},
    )
    extract(d, printed, remarks)
    return finish(d, labels)


def workbook(path):
    data = path.read_bytes()
    if not data.startswith(b"PK"):
        raise ValueError("xlsx required")
    book = open_workbook(data, read_only=True, data_only=False)
    try:
        if not 1 <= len(book.worksheets) <= 100:
            raise ValueError("too many sheets")
        return [excel_page(sheet) for sheet in book.worksheets]
    finally:
        book.close()


def native_table(p):
    """Require both geometry and an exact ordered header before using existing boxes."""
    profile = next(
        (
            k
            for k in ("ledger", "vat")
            if all(abs(a - b) < 2 for a, b in zip(p.rect[2:], TABLES[k][:2]))
        ),
        None,
    )
    if not profile:
        return
    lines, _ = native_lines(p, 1)
    if not lines:
        return
    _, _, top, _, edges, cols = TABLES[profile]
    header = []
    for item in lines:
        x, y = [sum(v) / 4 for v in zip(*item["box_pt"])]
        if top - 20 < y < top:
            header.append((x, item["text"]))
    header.sort()
    if decode([s for _, s in header]) != (profile, cols.split()):
        return
    if not all(l < x < r for (x, _), l, r in zip(header, edges, edges[1:])):
        return
    f = map_lines(lines, profile)
    required = (
        ("company", "period", "tax_id")
        if profile == "ledger"
        else ("number", "seller_id", "buyer_id", "date", "gross")
    )
    if (
        not all(k in f for k in required)
        or not any(k.startswith("1.") for k in f)
        or any(v.get("duplicate") for v in f.values())
    ):
        return
    for cell in f.values():
        cell["source"] = "native"
    return page(kind=KINDS[profile], profile=profile, route="native", fields=f)


def pdf_page(target, p):
    d = native_table(p) or read_page(target, p)
    labels = []
    if d["kind"] in ("balance", "declaration", "invoice"):

        def margin(rect, zoom):
            if d["route"] == "native":
                return p.get_text(clip=rect).splitlines()
            scale = min(zoom, 2200 / max(p.rect.width, p.rect.height))
            pix = p.get_pixmap(
                matrix=pdf.Matrix(scale, scale), clip=rect, colorspace=pdf.csRGB
            )
            result, _ = target.reader.load()(
                np.frombuffer(pix.samples, np.uint8).reshape(pix.height, -1, 3).copy(),
                use_cls=False,
            )
            return [text for _, text, q in result or [] if q >= 0.90]

        rect = p.rect
        rect.y1 *= 0.21
        lines = margin(rect, 2.5)
        remarks = []
        if d["kind"] == "invoice":
            rect = p.rect
            rect.y0 = rect.height * 0.76
            remarks = margin(rect, 3)
        extract(d, lines, remarks)
        labels = [
            s
            for s in lines
            if re.search(
                r"(?:金额单位|货币单位|币种|币别|本位币|货币代码|^单位)\s*[:：]", s
            )
        ]
    finish(d, labels)
    if d["route"] == "ocr":
        try:
            second_read(target, p, d)
        except (RuntimeError, ValueError, ArithmeticError):
            d["alerts"].append("second_read_failed")
    return d


def second_read(target, p, d):
    """Bounded alternate crop for disputed scan amounts, never clear a hold."""
    from cleaning import amount
    from target_fields import MONEY

    unit = d["evidence"].get("units", {}).get("source_unit")
    if not unit:
        return
    candidates = []
    for k, cell in d["fields"].items():
        if not cell.get("withheld") or not cell.get("box_pt"):
            continue
        if d["kind"] != "declaration" and k.split(".")[-1] not in MONEY:
            continue
        if cell.get("column_scope") == "份数":
            continue
        xs, ys = zip(*cell["box_pt"])
        rect = pdf.Rect(min(xs), min(ys), max(xs), max(ys)) & p.rect
        if rect.is_empty or rect.width > 300 or rect.height > 80:
            continue
        pix = p.get_pixmap(matrix=pdf.Matrix(4, 4), clip=rect, colorspace=pdf.csGRAY)
        if pix.height < 5 or pix.width < 5:
            continue
        image = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, -1)
        candidates.append((cell, image))
        if len(candidates) == 12:
            break
    if candidates:
        results = target.chinese([im for _, im in candidates])
        for (cell, _), (text, confidence) in zip(candidates, results, strict=True):
            value, state = amount(text, unit)
            cell["second_read"] = {
                "text": text,
                "value": value,
                "state": state,
                "confidence": float(confidence),
            }


def finish(d, labels):
    standardize(d, labels)
    if d["kind"] == "declaration":
        check_return(d)
        guard_amounts(d)
    return d
