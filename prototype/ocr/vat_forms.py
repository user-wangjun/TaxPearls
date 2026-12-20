"""Offline 12366 grid registration. The manifest has geometry and labels only."""

import json
import re
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np

from amount_tools import canonical, deskew
from amounts import groups
from digits import read
from main import MB, native_lines, pdf, psutil
from money_format import money
from schema import field as make_field
from schema import page as make_page
from target_fields import points

LAYOUTS = json.loads(
    Path(__file__).with_name("return_layouts.json").read_text(encoding="utf8")
)


LAYOUTS.update(
    json.loads(Path(__file__).with_name("legacy_grid.json").read_text(encoding="utf8"))
)


def register(a):
    ink = a < 175
    stripes = groups(ink.mean(1) > 0.35, 3)
    if len(stripes) < 7 or len(stripes) > 100:
        return
    ys = np.array([(i + j - 1) / 2 for i, j in stripes])
    l, r = np.where(ink[stripes[0][0] : stripes[0][1]].any(0))[0][[0, -1]]
    l, r = (
        max(
            (np.where(ink[i:j].any(0))[0][[0, -1]] for i, j in stripes[:6]),
            key=lambda pair: pair[1] - pair[0],
        )
        if (r - l) < a.shape[1] * 0.65
        else (l, r)
    )
    if r - l < a.shape[1] * 0.46:
        return
    body = ink[int(ys[0]) : int(ys[-1])]
    xs = np.array([(i + j - 1) / 2 for i, j in groups(body.mean(0) > 0.18, 3)])
    if len(xs) < 4:
        return
    choices = []
    for key, d in LAYOUTS.items():
        xx = np.array(d["x"]) * (r - l) / d["x"][-1] + l
        yy = np.array(d["y"]) - d["y"][d["first"]]
        for end in [-2, -1] if key in ["G", "S"] else [-1]:
            y = yy * (ys[-1] - ys[0]) / yy[end] + ys[0]
            xcols = sorted({i for *_, box in d["cells"] for i in box[::2]})
            yrows = sorted({i for *_, box in d["cells"] for i in box[1::2]})
            dx = np.min(abs(xx[xcols, None] - xs), axis=1)
            dy = np.min(abs(y[yrows, None] - ys), axis=1)
            if max(dx) > max(8, (r - l) * 0.01) or max(dy) > max(
                6, (ys[-1] - ys[0]) * 0.008
            ):
                continue
            choices.append((float(dx.mean() + dy.mean()), key, xx, y, xs, ys))
    if not choices:
        return
    choices.sort(key=lambda c: c[0])
    best = choices[0]
    if any(c[1] != best[1] and c[0] < best[0] + 2 for c in choices):
        return
    _, key, xx, y, xs, ys = best

    def snap(coord, lines):
        return [round(lines[np.argmin(abs(lines - z))]) for z in coord]

    # Dense right-aligned figures can join vertical rules in a projection.
    # Snap to the centre of the long ruling, not to the centre of the merged blob.
    strong = np.array(
        [(i + j - 1) / 2 for i, j in groups(body.mean(0) > 0.45, 1) if j - i <= 8]
    )
    aligned = snap(xx, xs)
    if len(strong):
        for i, z in enumerate(xx):
            v = strong[np.argmin(abs(strong - z))]
            if abs(v - z) < max(5, (r - l) * 0.004) and abs(v - aligned[i]) >= 2:
                aligned[i] = round(v)
    return key, aligned, snap(y, ys), int(ys[0])


def heading(t, a, top):
    ink = a[: max(0, top - 4)] < 170
    cuts = []
    for y, b in groups(ink.any(1), 2):
        if b - y < 9:
            continue
        l, r = np.where(ink[y:b].any(0))[0][[0, -1]]
        if r - l < 0.08 * a.shape[1] or (r - l) > 42 * (b - y):
            continue
        cuts.append(a[max(0, y - 2) : b + 2, max(0, l - 2) : r + 3])
        if len(cuts) == 3:
            break
    return "".join(s for s, _ in t.chinese(cuts))


def parse(s, scope):
    s = canonical(s).replace(" ", "")
    if scope == "份数":
        return s if re.fullmatch("[0-9]+", s) else None
    return money(s, repair=True)


def vat_page(t, p):
    start = perf_counter()
    if psutil.virtual_memory().available < 900 * MB:
        raise MemoryError("Low memory")
    scale = min(3.5, 2700 / max(p.rect.width, p.rect.height))
    pix = p.get_pixmap(matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY)
    a = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, -1)
    match = register(a)
    inverse = None
    if not match:
        # Scanned pages can be slightly rotated; register on a deskewed copy
        # and map every field box back to the original page afterwards.
        rotated, _angle, inverse = deskew(a)
        if inverse is not None:
            a = rotated
            match = register(a)
    if not match:
        # Text-anchored fallback for editions the template registry does not
        # know (e.g. the 2019 forms): rows by 栏次 number, columns by header.
        native, _ = native_lines(p, scale)
        if not native:
            title = heading(t, a, a.shape[0])
            if not any(w in title for w in ("申报", "减免税")):
                return
        import vat_semantic

        return vat_semantic.fallback(t, p, native)
    layout, x, y, top = match
    key = layout.split("-")[0]
    d = LAYOUTS[layout]
    native, _ = native_lines(p, scale)
    if native:
        words = [
            (int((l + r) * scale / 2), int((b + u) * scale / 2), s)
            for l, u, r, b, s, *_ in p.get_text("words")
        ]
        title = "".join(s for _, v, s in words if v < top)
    else:
        title = heading(t, a, top)
    title = re.sub(r"\s", "", canonical(title))
    if "增值税" not in title or "申报" not in title:
        return
    hints = {
        "G": "一般纳税人",
        "S": "小规模",
        "R": "减免税",
        "G1": "销售",
        "G2": "进项",
        "G3": "扣除",
        "G4": "抵减",
        "G5": "附加税费情况",
        "S1": "小规模",
        "S2": "小规模",
    }
    alerts = ["verify_declaration_identity_period"]
    if inverse is not None:
        alerts.append("verify_deskew")
    part = re.search(r"(?:附列资料|附表)[（(]?([一二三四五12345])", title)
    if part:
        number = part[1] if part[1].isdigit() else str("一二三四五".index(part[1]) + 1)
        if key[1:] != number:
            return make_page(
                kind="unknown", route="abstain", alerts=["section_conflict"]
            )
    if hints[key] not in title:
        alerts.append("verify_title")
    if ("小规模" in title and key.startswith("G")) or (
        "一般纳税人" in title and key.startswith("S")
    ):
        return make_page(kind="unknown", route="abstain", alerts=["taxpayer_conflict"])
    low = False
    if not native:
        edges = np.abs(np.diff(a[::5].astype(np.int16), axis=1))
        edges = edges[edges > 8]
        low = bool(edges.size > 100 and np.percentile(edges, 95) < 45)
        if low:
            alerts.append("verify_blur")
            a = cv2.addWeighted(a, 3.0, cv2.GaussianBlur(a, (0, 0), 2), -2.0, 0)
    fields = {}
    crops = {}
    for tag, name, col, (i, j, r, b) in d["cells"]:
        box = (x[i], y[j], x[r], y[b])
        l, u, right, bot = box
        k = tag + "|" + col
        item = fields[k] = make_field(
            box_pt=points(box, scale),
            item_key=tag,
            item_label=name or None,
            column_scope=col,
        )
        if native:
            item["text"] = "".join(
                s for xx, yy, s in words if l < xx < right and u < yy < bot
            )
            item["value"] = parse(
                item["text"].removeprefix("——")
                if k in d.get("blocked", [])
                else item["text"],
                col,
            )
            item["source"] = "native"
        else:
            patch = a[u + 4 : bot - 4, l + 3 : right - 3]
            if patch.size and np.count_nonzero(patch[:, -1] < 190) >= 4:
                # Do not clip a right-aligned last digit where a thin rule starts late.
                for edge_x in range(right - 3, right):
                    if np.mean(a[u + 4 : bot - 4, edge_x] < 210) > 0.75:
                        break
                    patch = a[u + 4 : bot - 4, l + 3 : edge_x + 1]
            if patch.size and k in d.get("blocked", []) and col == "份数":
                # A preprinted dash may cross an overprinted count. Keep the raw
                # cell for review but never promote blocked entries to records.
                bar = cv2.morphologyEx(
                    255 - patch, cv2.MORPH_OPEN, np.ones((1, 32), np.uint8)
                )
                patch = cv2.add(patch, bar)
            if not patch.size:
                continue
            # Faint minus signs can sit above the old 175 cut; fax blur also
            # leaves one-pixel table rules touching the patch border.
            mask = patch < 190
            mask[:, mask.mean(0) > 0.82] = False
            mask[mask.mean(1) > 0.8] = False
            _count, labels, stats, _ = cv2.connectedComponentsWithStats(
                mask.astype(np.uint8), 8
            )
            edge = np.unique(
                np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]])
            )
            for i in edge:
                if not i:
                    continue
                _x0, _y0, w0, h0, area = stats[i]
                if area <= 6 or w0 <= 2 or h0 <= 2:
                    mask[labels == i] = False
            u0, v0, w, h = cv2.boundingRect(mask.astype(np.uint8))
            if w < 3 or h < 5:
                continue
            crops[k] = cv2.copyMakeBorder(
                patch[v0 : v0 + h, u0 : u0 + w],
                2,
                2,
                2,
                2,
                cv2.BORDER_CONSTANT,
                value=255,
            )
    retry = []
    for k, (s, q) in zip(crops, read(list(crops.values())), strict=True):
        v = parse(s, fields[k]["column_scope"])
        fields[k].update(text=s, value=v, confidence=q, source="digits")
        if v is None or q < 0.9:
            retry.append(k)
    for k, (s, q) in zip(retry, t.chinese([crops[k] for k in retry]), strict=True):
        item = fields[k]
        v = parse(s, item["column_scope"])
        if item["value"] and v and v != item["value"]:
            item["alternative"] = {
                "text": s,
                "value": v,
                "confidence": float(q),
                "source": "ch",
            }
            alerts.append("conflict:" + k)
        if v and (not item["value"] or q > item["confidence"]):
            item["alternative"] = {
                n: item[n] for n in ("text", "value", "confidence", "source")
            }
            item.update(text=s, value=v, confidence=float(q), source="ch")
    for k, item in fields.items():
        if k in d.get("blocked", []):
            item["blocked"] = True
            if item["value"] is not None:
                alerts.append("blocked_cell:" + k)
        if (
            item["text"]
            and item["text"] != "——"
            and (
                item["value"] is None
                or (item["confidence"] is not None and item["confidence"] < 0.85)
            )
        ):
            alerts.append("verify:" + k)
    if not any(c["value"] for c in fields.values()):
        alerts.append("empty_declaration")
    if inverse is not None:
        for item in fields.values():
            pts = np.array([item["box_pt"]], dtype=float) * scale
            item["box_pt"] = (cv2.transform(pts, inverse)[0] / scale).round(3).tolist()
    return make_page(
        kind="declaration",
        route="native" if native else "ocr",
        profile=key,
        form={
            "name": d["title"],
            "type": "main" if key in ["S", "G"] else "supplement",
            "title": title,
        },
        fields=fields,
        alerts=alerts,
        evidence={"register": layout, "low": low},
        seconds=perf_counter() - start,
    )
