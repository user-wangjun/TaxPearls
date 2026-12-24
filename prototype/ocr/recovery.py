"""Geometric recovery of amount cells on low-contrast scanned tables."""

import re

import cv2
import numpy as np

from amount_tools import TOKEN, amount, canonical
from reconciliation import check


def locate(a, min_span=0.85, *, cropped=False):
    import numpy as np

    from amounts import groups

    h, w = a.shape
    rows = []
    for y, b in groups((a < 160).any(axis=1), 4):
        if b - y < 10:
            continue
        cells = groups((a[y:b] < 160).any(axis=0), 16)
        rows.append((y, b, cells))
    for j, (y, b, cols) in enumerate(rows):
        n = len(cols)
        if n not in (8, 11, 5) or y > 0.55 * h or cols[-1][1] < min_span * w:
            continue
        centers = np.array([(x + r) / 2 for x, r in cols])
        if n == 5:
            if centers[0] > 0.2 * w or centers[1] < 0.2 * w or centers[2] < 0.4 * w:
                continue
        elif np.ptp(np.diff(centers[3 : 9 if n == 11 else 8])) > 0.08 * w:
            continue
        found = []
        for i, (lo, hi, c) in enumerate(rows[j + 1 :]):
            # Deskew can trim blank margins to 48 px. The last row may
            # start below 90% height and still be a complete table row.
            if not cropped and lo > 0.9 * h:
                break
            if cropped and n in (8, 11):
                boundary = (centers[0] + centers[1]) / 2
                code = [(x, r) for x, r in c if r < boundary]
                if len(code) > 1:
                    c = [(code[0][0], code[-1][1]), *c[len(code) :]]
            if n == 5:
                if found and found[-1][1] == 5:
                    break
                # An isolated minus in the quantity column is not an amount column.
                if (
                    cropped
                    and len(c) == 6
                    and all(abs((x + r) / 2 - centers[1]) < 0.08 * w for x, r in c[1:3])
                    and c[3][0] > centers[1] + 0.09 * w
                ):
                    c = [c[0], (c[1][0], c[2][1]), *c[3:]]
                if cropped and len(c) > 3:
                    # Join separated leading digits only inside a monetary band.
                    merged = []
                    for x, r in c:
                        if (
                            merged
                            and x > centers[2] - 0.12 * w
                            and x - merged[-1][1] <= max(19, hi - lo)
                        ):
                            merged[-1] = (merged[-1][0], r)
                        else:
                            merged.append((x, r))
                    c = merged
                if len(c) == 5 and not any(k == 5 for _, k, _ in found):
                    ids = [(k, c[k]) for k in (2, 3, 4)]
                elif i >= 1 and len(c) == 3 and c[-1][0] > 0.75 * w:
                    ids = [(3, c[1]), (4, c[2])]
                elif i >= 2 and c[-1][0] > 0.4 * w:
                    ids = [(5, c[-1])]
                else:
                    break
            elif n == 11:
                if len(c) != 11:
                    break
                ids = [(k, c[k]) for k in (3, 4, 5, 6, 7, 8, 10)]
            else:
                if len(c) != 6:
                    break
                ids = [(int(np.argmin(abs(centers - r))), (x, r)) for x, r in c[2:]]
            for col, (x, r) in ids:
                found.append((i, col, (x, lo, r, hi)))
        if n == 5:
            if (
                len(found) >= 6
                and [k for _, k, _ in found[-3:]] == [3, 4, 5]
                and len(found) % 3 == 0
            ):
                return n, found
        elif len(found) >= 12 and len({(i, k) for i, k, _ in found}) == len(found):
            return n, found


def deconv(image, sigma, k):
    h, w = image.shape
    x = np.fft.fftfreq(w).astype(np.float32)
    y = np.fft.fftfreq(h).astype(np.float32)
    response = np.exp(-2 * np.pi**2 * sigma**2 * (x * x + (y * y)[:, None]))
    gain = response * (1 + k) / (response * response + k)
    spectrum = cv2.dft((255 - image).astype(np.float32), flags=cv2.DFT_COMPLEX_OUTPUT)
    spectrum *= gain[:, :, None]
    restored = cv2.idft(spectrum, flags=cv2.DFT_REAL_OUTPUT | cv2.DFT_SCALE)
    return np.clip(255 - restored * 1.4, 0, 255).astype(np.uint8)


def parse(text):
    token = canonical(text).strip()
    if re.fullmatch(r"\(?-?\d{1,3}(?:[.,]\d{3})+\.\d{2}\)?", token):
        pos = token.rindex(".")
        token = token[:pos].replace(".", ",") + token[pos:]
    match = TOKEN.fullmatch(token)
    return amount(match) if match else None


def similar(gray, cells, candidates, idx):
    # Match the whole printed field, including its leading sign, within this page.
    _, _, (x, y, r, b) = cells[idx]
    patch = gray[y - 3 : b + 3, x - 10 : r + 3]
    for j, (_, _, (u, v, w, h)) in enumerate(cells):
        if (
            j == idx
            or abs((r - x) - (w - u)) > 4
            or abs((b - y) - (h - v)) > 3
            or candidates[j][0] != candidates[idx][0]
        ):
            continue
        score = float(
            cv2.matchTemplate(
                gray[v - 8 : h + 8, u - 16 : w + 8], patch, cv2.TM_CCOEFF_NORMED
            ).max()
        )
        if score >= 0.994:
            yield j, score


def choose(idx, gray, cells, candidates, expected):
    votes = {}
    peers = list(similar(gray, cells, candidates, idx)) if len(cells) <= 250 else []
    for j, similarity in [(idx, 1.0), *peers]:
        for option in candidates[j][1]:
            if option["amount"] and option["confidence"] >= 0.65:
                votes.setdefault(option["amount"].replace(",", ""), []).append(
                    (j, similarity, option)
                )
    if not votes:
        return
    ranked = sorted(
        votes.values(),
        key=lambda v: (len(v), max(t[2]["confidence"] for t in v)),
        reverse=True,
    )
    winners = ranked[0]
    if len(ranked) > 1 and len(winners) <= len(ranked[1]):
        return
    own = [o for j, _, o in winners if j == idx]
    confidence = max(o["confidence"] for _, _, o in winners)
    if own:
        if confidence < 0.75 or (len(winners) == 1 and confidence < 0.82):
            return
        return max(own, key=lambda t: t["confidence"])
    if (len(winners) < 2 or confidence < 0.80) and confidence < 0.88:
        return
    if len(ranked) > 1:
        return
    j, similarity, other = max(winners, key=lambda t: t[2]["confidence"])
    return {
        **other,
        "source": "image_match",
        "support_cell": expected[j],
        "similarity": similarity,
        "local_candidates": candidates[idx][1],
    }


def read_cells(a, layout, rec, scale, gray=None, partial=False):
    n, cells = layout
    kind = {5: "invoice", 8: "split", 11: "ledger"}[n]
    lines = []
    expected = []
    candidates = []
    dense = n == 11 and not partial

    def column(i, k):
        if n != 5:
            return k + 1
        return (
            {2: "price", 3: "amount", 4: "tax", 5: "total"}[k]
            if i != cells[-1][0] - 1
            else {3: "sum_amount", 4: "sum_tax"}[k]
        )

    for i, k, (x, y, r, b) in cells:
        if min(x, y, a.shape[1] - r, a.shape[0] - b) < 20:
            return None
        expected.append((i + 1, column(i, k)))
        strip = a[y:b, x - 14 : x - 4] < 216
        yy, xx = np.where(strip)
        dash = (
            len(xx) >= 4
            and np.ptp(xx) >= 1
            and 0.25 < (yy.mean() / (b - y)) < 0.78
            and np.ptp(yy) < 0.55 * (b - y)
        )
        candidates.append((dash, []))

    def recognize_view(image, indices, mode):
        crops = []
        for idx in indices:
            _, _, (x, y, r, b) = cells[idx]
            pad = (
                3
                if mode == "fine"
                else 4
                if mode == "normal"
                else round((b - y) * 0.32)
            )
            left = 9 if mode == "wide" or (mode == "auto" and candidates[idx][0]) else 0
            crop = image[y - pad : b + pad, x - pad - left : r + pad]
            crops.append(cv2.cvtColor(crop, cv2.COLOR_GRAY2BGR))
        if crops:
            res, _ = rec(crops)
            for idx, (text, confidence) in zip(indices, res, strict=True):
                dash, options = candidates[idx]
                val = parse(text)
                if dash and val and not val.startswith("-"):
                    val = "-" + val
                options.append(
                    {
                        "text": text,
                        "confidence": float(confidence),
                        "amount": val,
                        "view": mode,
                    }
                )

    ids = list(range(len(cells)))
    if dense:
        recognize_view(deconv(gray, 2.4, 0.04), ids, "fine")
        recognize_view(
            a,
            [
                i
                for i in ids
                if not any(
                    c["amount"] and c["confidence"] >= 0.9 for c in candidates[i][1]
                )
            ],
            "normal",
        )
    else:
        recognize_view(a, ids, "auto")
    unresolved = []
    for idx, (i, k, (x, y, r, b)) in enumerate(cells):
        dash, options = candidates[idx]
        valid = [opt for opt in options if opt["amount"]]
        best = max(valid, key=lambda t: t["confidence"], default=None)
        threshold = 0.86 if not dense else 0.75
        ambiguous = len({t["amount"].replace(",", "") for t in valid}) > 1
        if dense:
            best = choose(idx, gray, cells, candidates, expected)
        if not best or (not dense and (ambiguous or best["confidence"] < threshold)):
            px = [[x, y], [r, y], [r, b], [x, b]]
            unresolved.append(
                {
                    "cell": expected[idx],
                    "candidates": options,
                    "box_px": px,
                    "box_pt": [[u / scale, v / scale] for u, v in px],
                }
            )
            continue
        if dash:
            x -= 14
        box = [[x, y], [r, y], [r, b], [x, b]]
        lines.append(
            {
                **best,
                "row": i + 1,
                "column": column(i, k),
                "box_px": box,
                "box_pt": [[u / scale, v / scale] for u, v in box],
                "dash_visible": bool(dash),
                "source": best.get("source", "cell_ocr"),
            }
        )
    report = check(lines, kind, expected)
    if n == 8 and report["status"] == "conflict":
        for failed in report["checks"]:
            if failed["ok"]:
                continue
            row = failed["row"]
            indices = [i for i, key in enumerate(expected) if key[0] == row]
            recognize_view(a, indices, "wide")
            # Only accept one observed alternative that reconciles the row.
            fixes = []
            for idx in indices:
                opt = candidates[idx][1][-1]
                if not opt["amount"] or opt["confidence"] < 0.85:
                    continue
                old = next(
                    (l for l in lines if (l["row"], l["column"]) == expected[idx]), None
                )
                if not old or opt["amount"] == old["amount"]:
                    continue
                updated = {**old, **opt, "previous": old["amount"]}
                test = [updated if l is old else l for l in lines if l["row"] == row]
                if check(test, kind)["status"] == "consistent":
                    fixes.append((old, updated))
            if len(fixes) == 1:
                old, new = fixes[0]
                old.update(new)
        report = check(lines, kind, expected)
    return lines, report, unresolved


def fill_missing(image, grid, lines, rec, scale):
    n, cells = grid
    # Label existing boxes only on a one-to-one, near-complete alignment.
    matched = {}
    absent = []
    for i, k, box in cells:
        x, y, r, b = box
        nearby = []
        for idx, line in enumerate(lines):
            u, v = [sum(z) / 4 for z in zip(*line["box_px"])]
            if x - 3 <= u <= r + 3 and y - 3 <= v <= b + 3:
                nearby.append(idx)
        if len(nearby) > 1:
            return lines, None
        if not nearby:
            absent.append((i, k, box))
        else:
            if nearby[0] in matched:
                return lines, None
            matched[nearby[0]] = (i + 1, k + 1)
    if len(matched) != len(lines) or len(absent) > 0.2 * len(cells):
        return lines, None
    updated = [
        dict(line, row=matched[j][0], column=matched[j][1])
        for j, line in enumerate(lines)
    ]
    if absent:
        recovered = read_cells(image, (n, absent), rec, scale, partial=True)
        if recovered:
            updated.extend(recovered[0])
    return updated, check(
        updated, "ledger" if n == 11 else "split", [(i + 1, k + 1) for i, k, _ in cells]
    )
