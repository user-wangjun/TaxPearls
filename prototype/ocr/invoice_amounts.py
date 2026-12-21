"""Amount-only fallback for unrecognised horizontal electronic invoices."""

import numpy as np

from amounts import extract, reconciles, regions
from main import pdf
from money_format import money
from schema import field, page
from target_fields import points


def render_invoice(p):
    scale = min(3, 2000 / max(p.rect.width, p.rect.height))
    pix = p.get_pixmap(matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, -1)
    return a, scale


def is_blurry(a):
    edges = np.abs(np.diff(a[::5].astype(np.int16), axis=1))
    edges = edges[edges > 8]
    return bool(edges.size > 100 and np.percentile(edges, 95) < 45)


def read_invoice(t, p):
    if not 1.35 < p.rect.width / p.rect.height < 1.60:
        return None
    from electronic import native, scanned

    if p.get_text("words"):
        result = native(p)
        if result:
            return result
    a, scale = render_invoice(p)
    layout = regions(a)
    if not layout or layout[0] != "invoice":
        return None
    words = p.get_text("words")
    lines = []
    if words:
        if "发票" not in "".join(w[4] for w in words if w[1] < p.rect.height * 0.2):
            return None
        for row, col, box in layout[1]:
            x, y, u, b = box
            choices = [
                (s, money(s))
                for l, top, r, bot, s, *_ in words
                if x <= (l + r) * scale / 2 <= u
                and y - 3 <= (top + bot) * scale / 2 <= b + 3
                and money(s) is not None
            ]
            if len(choices) != 1:
                return None
            raw, value = choices[0]
            lines.append(
                {
                    "row": row + 1,
                    "column": col,
                    "text": raw,
                    "amount": value,
                    "confidence": None,
                    "box_pt": points(box, scale),
                }
            )
        if not reconciles(lines):
            return None
    else:
        h, w = a.shape
        title = t.chinese(
            [a[int(0.045 * h) : int(0.12 * h), int(0.29 * w) : int(0.71 * w)]]
        )[0][0]
        if "发票" not in title:
            return None
        lines = extract(a, layout, t.rec, scale)
        if not lines:
            return None
    blurry = not words and is_blurry(a)
    route = "native" if words else "ocr"
    fields = {}
    for item in lines:
        col = item["column"]
        key = {"total": "gross", "sum_amount": "sum_net", "sum_tax": "sum_tax"}.get(col)
        if not key:
            key = str(item["row"]) + "." + ("net" if col == "amount" else col)
        fields[key] = field(
            text=item["text"],
            value=item["amount"],
            source=route,
            confidence=item["confidence"],
            box_pt=item["box_pt"],
        )
    if not words:
        result = scanned(t, a, scale, layout, fields, blurry)
        if result:
            return result
    return page(
        kind="invoice",
        profile="electronic_amounts",
        route=route,
        fields=fields,
        alerts=["amounts_only"],
        evidence={"totals_match": True, "low": blurry},
    )
