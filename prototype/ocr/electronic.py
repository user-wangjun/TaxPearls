"""Fixed form electronic invoice. Coordinates in reference points, no user data."""

import re

import cv2
import numpy as np

from amounts import groups
from finance import inspect
from schema import field, page
from target_fields import norm, points

HEAD = {
    "invoice_type": (148, 15, 432, 50),
    "number": (481, 28, 588, 45),
    "date": (481, 46, 590, 63),
    "buyer": (56, 89, 295, 115),
    "seller": (340, 89, 580, 115),
    "buyer_id": (152, 119, 295, 143),
    "seller_id": (437, 119, 580, 143),
    "sum_net": (363, 255, 444, 271),
    "sum_tax": (504, 255, 590, 271),
    "gross_words": (171, 274, 404, 293),
    "gross": (440, 274, 580, 293),
    "remarks": (31, 297, 580, 350),
    "issuer": (90, 362, 285, 386),
}
COLS = {
    "item": (12, 115),
    "model": (115, 176),
    "unit": (176, 233),
    "qty": (233, 304),
    "price": (304, 378),
    "net": (378, 443),
    "rate": (443, 506),
    "tax": (506, 590),
}
REQUIRED = set(HEAD) - {"remarks"}


def value(key, text):
    s = re.sub(r"\s+", "", text)
    if key == "invoice_type":
        if "发票" not in s:
            return None
        if "普通发票" in s:
            return "电子发票（普通发票）"
        if "增值税专用发票" in s:
            return "电子发票（增值税专用发票）"
        return None
    if key.endswith(".rate") and s in ("免税", "不征税", "零税率", "***"):
        return s
    if key in ("gross", "sum_net", "sum_tax"):
        s = s.removeprefix("¥").removeprefix("￥")
    return norm(key, s)


def zones(rows):
    yield from HEAD.items()
    for i, y in enumerate(rows):
        end = rows[i + 1] - 2 if i + 1 < len(rows) else 255
        for key, (l, r) in COLS.items():
            yield f"{i + 1}.{key}", (l, max(159, y - 2), r, end)


def finish(f, route, low=False):
    if "发票" not in f.get("invoice_type", {}).get("text", ""):
        return None
    alerts = []
    needed = REQUIRED | {
        k.split(".")[0] + "." + c
        for k in f
        if k.endswith(".net")
        for c in ("item", "net", "tax", "rate")
    }
    for key in sorted(needed):
        if f.get(key, {}).get("value") is None:
            alerts.append("missing:" + key)
    for k, v in f.items():
        if v["value"] is None or (
            v["confidence"] is not None and v["confidence"] < 0.85
        ):
            alerts.append("verify:" + k)
    if len(f.get("number", {}).get("value") or "") != 20:
        alerts.append("verify:number")
    checks = inspect(f, "vat")
    for k, check in checks.items():
        if check["missing"] or check["difference"] != "0.00":
            alerts.append("total:" + k)
    if route == "ocr":
        alerts.append("verify_ocr_identity")
    return page(
        kind="invoice",
        profile="electronic",
        route=route,
        fields=f,
        alerts=alerts,
        finance=checks,
        evidence={
            "low": low,
            "totals_match": bool(checks)
            and not any(k.startswith("total:") for k in alerts),
        },
    )


def native(p):
    sx, sy = p.rect.width / 595.28, p.rect.height / 396.85
    words = [
        (x / sx, y / sy, r / sx, b / sy, t) for x, y, r, b, t, *_ in p.get_text("words")
    ]
    if not any("电子发票" in w[4] and w[1] < 50 for w in words):
        return None
    if not all(
        any(label in w[4] for w in words)
        for label in ("发票号码", "开票日期", "项目名称", "价税合计")
    ):
        return None
    rows = sorted(
        {
            round(y)
            for x, y, r, b, t in words
            if 378 < (x + r) / 2 < 443
            and 159 <= y < 254
            and norm("1.net", t) is not None
        }
    )
    if not rows:
        return None
    f = {}
    for k, (l, u, r, b) in zones(rows):
        hits = [w for w in words if l <= (w[0] + w[2]) / 2 < r and u <= w[1] < b]
        if not hits:
            continue
        hits.sort(key=lambda w: (round(w[1] / 4), w[0]))
        text = "".join(w[4] for w in hits)
        box = (
            min(w[0] for w in hits) * sx,
            min(w[1] for w in hits) * sy,
            max(w[2] for w in hits) * sx,
            max(w[3] for w in hits) * sy,
        )
        f[k] = field(
            text=text, value=value(k, text), box_pt=points(box, 1), source="native"
        )
    result = finish(f, "native")
    if result:
        for x, y, r, b, s in words:
            match = re.fullmatch(r"下载次数[:：](\d+)", s)
            if match and x > 580:
                result["evidence"]["download_count"] = field(
                    text=s,
                    value=match[1],
                    box_pt=points((x * sx, y * sy, r * sx, b * sy), 1),
                    source="native",
                )
    return result


def scanned(t, a, scale, layout, amounts, low):
    edges = groups((a < 195).mean(1) > 0.65, 4)
    sides = groups((a < 195).mean(0) > 0.44, 5)
    if len(edges) != 5 or len(sides) < 2:
        return None
    sx = (sides[-1][0] - sides[0][0]) / 570
    sy = (edges[-1][0] - edges[0][0]) / 267

    def x(n):
        return round(sides[0][0] + (n - 12) * sx)

    def y(n):
        return round(edges[0][0] + (n - 84.5) * sy)

    rows = [
        (box[1] - edges[0][0]) / sy + 84.5
        for _, name, box in layout[1]
        if name == "amount"
    ]
    cuts = []
    keys = []
    for k, (l, u, r, b) in zones(rows):
        if k in amounts:
            continue
        if k == "invoice_type":
            # Faint seal over the printed title. Try suppressing it without inferring the type.
            patch = a[y(20) : y(46), x(152) : x(430)]
            if not patch.size:
                return None
            lefts = np.where((patch < 190).any(axis=0))[0]
            if not len(lefts):
                return None
            l0 = max(0, lefts[0] - 14)
            r0 = min(patch.shape[1], lefts[-1] + 15)
            for level in [175, 215] if low else [105, 155]:
                cuts.append(
                    np.where(patch[:, l0:r0] < level, patch[:, l0:r0], 255).astype(
                        np.uint8
                    )
                )
                keys.append((k, (x(152) + l0, y(20), x(152) + r0, y(46))))
            continue
        left, top, right, bottom = max(0, x(l)), max(0, y(u)), x(r), y(b)
        if k.endswith(".item"):
            left = max(left, sides[0][1] + 1)
        patch = a[top:bottom, left:right]
        if not patch.size:
            continue
        if k in ("buyer_id", "seller_id"):
            i, v, w, h = cv2.boundingRect((patch < 175).astype(np.uint8))
            if h >= 2 * sy and w >= 4 * sx:
                cuts.append(patch[max(0, v - 2) : v + h + 2, max(0, i - 2) : i + w + 2])
                keys.append((k, (i + left, v + top, i + left + w, v + top + h)))
            continue
        bands = groups((patch < 185).any(1), max(1, round(sy * 0.55)))
        for v, z in bands:
            if z - v < sy * 2:
                continue
            i, _, w, _ = cv2.boundingRect((patch[v:z] < 185).astype(np.uint8))
            if w < sx * 1.5:
                continue
            cut = patch[v:z, i : i + w]
            if low and (k in ("issuer", "gross_words") or "." in k):
                cut = patch[max(0, v - 2) : z + 2, max(0, i - 2) : i + w + 2]
                cut = cv2.addWeighted(
                    cut, 2.5, cv2.GaussianBlur(cut, (0, 0), 2), -1.5, 0
                )
            cuts.append(
                cv2.copyMakeBorder(cut, 2, 2, 2, 2, cv2.BORDER_CONSTANT, value=255)
            )
            keys.append((k, (i + left, v + top, i + left + w, z + top)))
    data = {}
    # Read identifiers independently of the variable-width item batch.
    # Use only visual evidence. Do not copy a known tax ID from another document.
    ids = [i for i, (k, _) in enumerate(keys) if k.endswith("_id")]
    others = [i for i in range(len(keys)) if i not in ids]
    for i in ids:
        k, box = keys[i]
        v = cuts[i]
        variants = [
            v,
            cv2.GaussianBlur(v, (3, 3), 0.9),
            cv2.resize(v, None, fx=0.8, fy=1),
            cv2.resize(v, None, fx=1.22, fy=1),
            cv2.copyMakeBorder(v, 3, 3, 4, 4, cv2.BORDER_CONSTANT, value=255),
        ]
        results = t.chinese(variants)
        votes = [value(k, s) for s, _ in results]
        s, q = max(
            results,
            key=lambda pair: (
                bool(value(k, pair[0])),
                votes.count(value(k, pair[0])),
                pair[1],
            ),
        )
        data[k] = [(s, float(q), box)]
    for (k, box), (s, q) in zip(
        [keys[i] for i in others], t.chinese([cuts[i] for i in others]), strict=True
    ):
        if s.strip():
            data.setdefault(k, []).append((s, float(q), box))
    f = dict(amounts)
    for k, parts in data.items():
        if k == "invoice_type":
            parts = [max(parts, key=lambda part: (bool(value(k, part[0])), part[1]))]
        text = "".join(s for s, _, _ in parts)
        box = [
            fn(v[j] for _, _, v in parts) for j, fn in enumerate((min, min, max, max))
        ]
        f[k] = field(
            text=text,
            value=value(k, text),
            confidence=min(q for _, q, _ in parts),
            box_pt=points(box, scale),
            source="ch",
        )
    return finish(f, "ocr", low)
