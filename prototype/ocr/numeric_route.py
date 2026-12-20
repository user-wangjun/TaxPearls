"""Amount crops only. No sample metadata or inferred amounts."""

from collections import defaultdict
from math import log

import cv2
import numpy as np

from digits import read
from directions import read_directions
from money_format import money
from reconciliation import check


def grid_for(a):
    from recovery import locate

    grid = locate(a, 0.80, cropped=True)
    if grid:
        return grid
    # A second contrast threshold joins faint punctuation before line removal.
    grid = locate(np.where(a < 185, 0, 255).astype(np.uint8), 0.80, cropped=True)
    if grid:
        return grid
    mask = (a < 203).astype(np.uint8)
    cols = mask.mean(0) > 0.12
    rows = mask.mean(1) > 0.48
    mask[
        :, cv2.dilate(cols[None].astype(np.uint8), np.ones((1, 9), np.uint8))[0] > 0
    ] = 0
    mask[cv2.dilate(rows[None].astype(np.uint8), np.ones((1, 9), np.uint8))[0] > 0] = 0
    return locate(255 - 255 * mask, 0.80, cropped=True)


def fields(a, layout):
    if layout:
        name, boxes = layout
        return ("invoice" if name == "invoice" else "ledger"), [
            (i + 1, k + 1 if isinstance(k, int) else k, box) for i, k, box in boxes
        ]
    grid = grid_for(a)
    if not grid:
        return None
    n, cells = grid

    def key(i, k):
        if n != 5:
            return k + 1
        if i == cells[-1][0] - 1:
            return {3: "sum_amount", 4: "sum_tax"}[k]
        return {2: "price", 3: "amount", 4: "tax", 5: "total"}[k]

    return {5: "invoice", 8: "split", 11: "ledger"}[n], [
        (i + 1, key(i, k), box) for i, k, box in cells
    ]


def infer(a, g, layout, scale, severe, hybrid, get_rec):
    spec = fields(a, layout)
    if not spec:
        return None
    kind, boxes = spec
    crops = []
    for _, _, (x, y, r, b) in boxes:
        if min(x, y, g.shape[1] - r, g.shape[0] - b) < 14 or r - x < 10:
            return None
        crops.append(g[y - 6 : b + 6, x - 12 : r + 6])
    views = [list(read(crops))]
    if hybrid:
        smooth = [cv2.GaussianBlur(c, (0, 0), 2) for c in crops]
        for k in [0.45, 1.0, 1.6, 2.0] if severe else [0.65]:
            views.append(
                list(
                    read(
                        [
                            cv2.addWeighted(c, 1 + k, s, -k, 0)
                            for c, s in zip(crops, smooth)
                        ]
                    )
                )
            )
    lines = []
    pending = []
    retry = []
    choices = []
    for j, (i, col, (x, y, r, b)) in enumerate(boxes):
        votes = defaultdict(list)
        options = []
        for view in views:
            text, conf = view[j]
            val = money(text)
            opt = {"text": text, "confidence": conf, "amount": val, "source": "digits"}
            options.append(opt)
            if val:
                votes[val.replace(",", "")].append(opt)

        # A comma before two digits cannot be a grouping separator.
        # Repair punctuation only when a well-formed view independently
        # supplies the same sign and digits. Never infer cents from an integer.
        supported = set(votes)
        for opt in options:
            if opt["amount"] is None:
                repaired = money(opt["text"], repair=True)
                if repaired and repaired in supported:
                    opt.update(amount=repaired, repair="separator")
                    votes[repaired].append(opt)

        # Repeated views are correlated. Use this only to rank candidates,
        # never as a calibrated probability or reason to clear a disagreement.
        def weight(group):
            return (
                min(2, len(group)),
                sum(-log(max(0.005, 1 - o["confidence"])) for o in group),
            )

        ranked = sorted(
            votes.values(),
            key=weight,
            reverse=True,
        )
        best = None
        if ranked and (len(ranked) == 1 or weight(ranked[0]) > weight(ranked[1])):
            best = max(ranked[0], key=lambda o: o["confidence"])
        if hybrid and (
            not best
            or any(o.get("repair") for o in options)
            or len(ranked) > 1
            or len(ranked[0]) < 2
            or best["confidence"] < (0.78 if severe else 0.97)
        ):
            retry.append(j)
        choices.append([best, options])
    if retry:
        rec = get_rec()
        images = []
        for j in retry:
            x, y, r, b = boxes[j][2]
            pad = min(12, round((b - y) * 0.32))
            images.append(
                cv2.cvtColor(
                    a[y - pad : b + pad, x - max(pad, 10) : r + pad], cv2.COLOR_GRAY2BGR
                )
            )
        results, _ = rec(images)
        for j, (t, conf) in zip(retry, results, strict=True):
            v = money(t)
            opt = {
                "text": t,
                "amount": v,
                "confidence": float(conf),
                "source": "ch_retry",
            }
            best, opts = choices[j]
            opts.append(opt)
            if (
                v
                and conf >= 0.88
                and (not best or best["confidence"] < 0.85 or not severe)
                and not (best and best.get("repair") and v != best["amount"])
            ):
                choices[j][0] = opt
    for (i, col, (x, y, r, b)), (best, opts) in zip(boxes, choices, strict=True):
        px = [[x, y], [r, y], [r, b], [x, b]]
        info = {
            "box_px": px,
            "box_pt": [[u / scale, v / scale] for u, v in px],
            "candidates": opts,
        }
        if not best or (hybrid and best["confidence"] < 0.60):
            pending.append(dict(cell=[i, col], **info))
            continue
        lines.append(dict(row=i, column=col, **best, **info))
    expected = [(i, k) for i, k, _ in boxes]
    if kind == "ledger" and {k for i, k, _ in boxes if i == boxes[-1][0]} == {
        6,
        7,
        8,
        9,
    }:
        audit = check(lines, kind)
        audit["missing"] = [r["cell"] for r in pending]
        if pending and audit["status"] != "conflict":
            audit["status"] = "incomplete"
    else:
        audit = check(lines, kind, expected)
    if hybrid and (
        not lines
        or (kind == "invoice" and audit["status"] != "consistent")
        or (not severe and audit["status"] in ("incomplete", "conflict"))
    ):
        return None
    if kind == "ledger" and hybrid:
        directions = read_directions(a, g, boxes)
        signed = check(lines, kind, None if not pending else expected, directions)
        signed["directions"] = directions
        audit = signed
    return lines, audit, pending


def grade(lines, audit, pending, severe, route):
    status = audit["status"]
    faults = [c for c in audit["checks"] if not c["ok"]]
    alerts = [dict(code="check_failed", **c) for c in faults]
    if status != "consistent":
        alerts.append({"code": status})
    if severe:
        alerts.append({"code": "weak_edges"})
    missing = {tuple(c) for c in audit.get("missing", [])}
    for item in pending:
        item.update(trust="review", flags=["unresolved"])
        missing.add(tuple(item["cell"]))
    alerts.extend({"code": "missing", "cell": c} for c in sorted(missing))
    signed_rows = {
        c["row"] for c in audit["checks"] if c["rule"] == "signed_balance" and c["ok"]
    }
    annual_rows = {
        c["row"] for c in audit["checks"] if c["rule"] == "year_magnitude" and c["ok"]
    }
    for line in lines:
        flags = []
        signed = line.get("row") in signed_rows
        if audit.get("kind") == "ledger":
            if not signed:
                flags.append("direction_unverified")
            if (
                line.get("column") in (4, 8, 9)
                and signed
                and line["row"] in annual_rows
            ):
                line["verification"] = "year_magnitude"
            elif line.get("column") not in (5, 6, 7, 11):
                flags.append("field_unchecked")
        if status == "conflict" and (
            not faults or any(f["row"] in (None, line.get("row")) for f in faults)
        ):
            flags.append("check_failed")
        if status != "consistent" and not (signed and status == "conditional"):
            flags.append(status)
        if severe:
            flags.append("weak_edges")
        if route == "full_ocr_review":
            flags.append("unverified_layout")
        if line.get("source") == "image_match":
            flags.append("image_match")
        if "previous" in line:
            flags.append("corrected")
        if line.get("fragments"):
            flags.append("joined")
        if audit.get("kind") == "invoice" and line.get("column") in (None, "price"):
            flags.append("field_unchecked")
        if route != "native" and (line.get("confidence") or 0) < 0.97:
            flags.append("low_confidence")
        opts = line.get("candidates", [])
        if len({o["amount"].replace(",", "") for o in opts if o.get("amount")}) > 1:
            flags.append("disagreement")
        if any(o.get("repair") for o in opts):
            flags.append("separator_repaired")
        if any(not o.get("amount") for o in opts):
            flags.append("invalid_candidate")
        line["trust"] = (
            "review"
            if set(flags)
            & {"check_failed", "disagreement", "conflict", "incomplete", "unavailable"}
            else "confirm"
            if flags
            else "trusted"
        )
        line["flags"] = flags
    return alerts
