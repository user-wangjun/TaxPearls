"""Opt-in amount-only extraction for horizontal e-invoices and 11-column ledgers."""

import argparse
import json
import os
import re
from decimal import Decimal
from pathlib import Path
from time import perf_counter

from amount_tools import TOKEN, amount, canonical, deskew, restore, values
from main import MB, OCR_MODELS, ROOT, THREADS, engine, native_lines, pdf, psutil, recognize
from reconciliation import check

LEDGER = {3, 4, 5, 6, 7, 8, 10}


def groups(bits, gap=1):
    import numpy as np

    ids = np.flatnonzero(bits)
    return [
        (int(g[0]), int(g[-1]) + 1)
        for g in np.split(ids, np.where(np.diff(ids) > gap)[0] + 1)
        if len(g)
    ]


# Infer rows from ink projections. Intervals in x are template bands, not
# individual field locations. Reject incompatible layout instead of guessing.
def regions(im):
    import numpy as np

    h, w = im.shape
    edges = groups((im < 195).mean(axis=1) > 0.65, 4)
    sides = groups((im < 195).mean(axis=0) > 0.44, 5)
    boxes = []
    if not 1.35 < w / h < 1.6:
        return
    if len(edges) == 5 and len(sides) >= 2:
        left = sides[0][1]
        right = sides[-1][0]
        if (
            left > w * 0.06
            or right < w * 0.94
            or not 0.33 * h < edges[1][0] < 0.46 * h
            or not 0.62 * h < edges[2][0] < 0.75 * h
        ):
            return

        def area(a, b):
            m = im[a + 4 : b - 4, int(0.55 * w) : right - 4] < 185
            return [
                (a + 4 + i, a + 4 + j)
                for i, j in groups(m.any(axis=1), 4)
                if j - i > h * 0.008
            ]

        rows = area(edges[1][1], edges[2][0])
        totals = area(edges[2][1], edges[3][0])
        if len(rows) < 3 or len(totals) != 1:
            return
        for r, (a, b) in enumerate(rows[1:]):
            summary = r == len(rows) - 2
            for x1, x2, col in [
                (0.55, 0.64, "price"),
                (0.64, 0.76, "amount"),
                (0.86, 1, "tax"),
            ]:
                if summary and col == "price":
                    continue
                l = int(w * x1)
                u = min(right - 4, int(w * x2))
                v = np.flatnonzero((im[a:b, l:u] < 185).any(axis=0))
                if len(v) < 10:
                    if col == "price" and not len(v):
                        continue
                    return
                boxes.append(
                    (
                        r,
                        ("sum_" if summary else "") + col,
                        (l + int(v[0]), a, l + int(v[-1]) + 1, b),
                    )
                )
        a, b = totals[0]
        l = int(w * 0.56)
        v = np.flatnonzero((im[a:b, l : right - 4] < 185).any(axis=0))
        if not len(v):
            return
        boxes.append(
            (len(rows) - 1, "total", (l + int(v[0]), a, l + int(v[-1]) + 1, b))
        )
        return "invoice", boxes
    # Balance sheet: locate the eleven separate header cells, then verify
    # six regularly spaced numeric columns and a final closing-balance column.
    rows = groups((im < 150).any(axis=1), 4)

    def cols(a, b):
        return groups((im[a:b] < 175).any(axis=0), 10)

    for j, (a, b) in enumerate(rows):
        headers = cols(a, b)
        if len(headers) == 11 and a < h * 0.4:
            break
    else:
        return
    centers = [(x + y) / 2 for x, y in headers]
    step = np.median(np.diff(centers[3:9]))
    if not all(abs(d - step) < 0.2 * step for d in np.diff(centers[3:9])):
        return
    for r, (a, b) in enumerate(rows[j + 1 :]):
        if a - rows[j + r][1] > step * 0.6:
            if a < h * 0.8:
                return
            break
        vs = cols(a, b)
        found = set()
        for x, y in vs:
            if x < centers[2] + step * 0.22:
                continue
            i = min(range(3, 11), key=lambda k: abs((x + y) / 2 - centers[k]))
            if i == 9:
                continue
            if i in found:
                return
            found.add(i)
            boxes.append((r, i, (x, a, y, b)))
        if found != LEDGER and not (
            found == {5, 6, 7, 8}
            and len(vs) == 5
            and (j + r + 2 == len(rows) or rows[j + r + 2][0] > h * 0.8)
        ):
            return
    if boxes:
        return "balance", boxes


def reconciles(lines):
    sums = {}
    for item in lines:
        col = item["column"]
        sums[col] = sums.get(col, Decimal(0)) + Decimal(item["amount"].replace(",", ""))
    return (
        sums["amount"] == sums["sum_amount"]
        and sums["tax"] == sums["sum_tax"]
        and sums["amount"] + sums["tax"] == sums["total"]
    )


def load_recognizer(model_path=None):
    from rapidocr_onnxruntime.main import (
        DEFAULT_CFG_PATH,
        TextRecognizer,
        read_yaml,
        update_model_path,
    )

    cfg = update_model_path(read_yaml(DEFAULT_CFG_PATH))["Rec"]
    cfg.update(
        model_path=model_path or OCR_MODELS["rec_model_path"],
        intra_op_num_threads=THREADS,
        inter_op_num_threads=1,
        use_cuda=False,
        use_dml=False,
    )
    return TextRecognizer(cfg)


def extract(im, layout, rec, scale):
    import cv2

    kind, boxes = layout
    crops = []
    for _, _, (x, a, y, b) in boxes:
        pad = int((b - a) * 0.35)
        if x - pad < 0 or a - pad < 0 or b + pad > im.shape[0] or y + pad > im.shape[1]:
            return None
        crops.append(
            cv2.cvtColor(im[a - pad : b + pad, x - pad : y + pad], cv2.COLOR_GRAY2BGR)
        )
    results, _ = rec(crops)
    lines = []
    for (row, col, (x, a, y, b)), (text, confidence) in zip(
        boxes, results, strict=True
    ):
        match = TOKEN.fullmatch(canonical(text))
        if col in ("sum_amount", "sum_tax", "total"):
            prefix = r"[（(]小写[）)]" if col == "total" else ""
            match = TOKEN.fullmatch(
                canonical(re.sub("^" + prefix + r"[¥￥Y]", "", text))
            )
        if not match or confidence < 0.87:
            return None
        box = [[x, a], [y, a], [y, b], [x, b]]
        lines.append(
            {
                "row": row + 1,
                "column": col + 1 if isinstance(col, int) else col,
                "amount": amount(match),
                "text": text,
                "confidence": float(confidence),
                "box_px": box,
                "box_pt": [[u / scale, v / scale] for u, v in box],
            }
        )
    if kind == "invoice" and not reconciles(lines):
        return None
    return lines


def read_amounts(doc, reader):
    mode = os.environ.get("OCR_NUMERIC", "ch")
    if mode not in ("ch", "digits", "hybrid"):
        raise ValueError(mode)
    rec = None

    def get_rec():
        nonlocal rec, init
        if rec is None:
            t = perf_counter()
            rec = load_recognizer()
            init = perf_counter() - t
        return rec

    for page in doc:
        start = perf_counter()
        scale = min(200 / 72, 2000 / max(page.rect.width, page.rect.height))
        native, reason = native_lines(page, scale)
        route = "native" if native else "blank"
        init = 0.0
        angle = 0.0
        correction_s = 0.0
        audit = None
        pending = []
        fields = None
        severe = False
        if native is not None:
            from fiscal_fields import extract_fields

            fields = extract_fields(native)
            lines = values(native)
        else:
            if psutil.virtual_memory().available < 900 * MB:
                raise MemoryError("Less than 900 MiB available")
            import numpy as np

            pix = page.get_pixmap(
                matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY, alpha=False
            )
            im = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.width)
            import cv2

            cv2.setNumThreads(1)
            t = perf_counter()
            original = im
            im, angle, inverse = deskew(original)
            correction_s = perf_counter() - t
            from recovery import fill_missing, locate, read_cells

            severe = bool(cv2.Laplacian(original, cv2.CV_32F).var() < 4)
            layout = regions(im)
            lines = None
            if mode != "ch":
                from numeric_route import infer

                gray = original
                if inverse is not None:
                    gray = cv2.warpAffine(
                        original,
                        inverse,
                        (im.shape[1], im.shape[0]),
                        flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
                        borderValue=255,
                    )
                numeric = infer(
                    im, gray, layout, scale, severe, mode == "hybrid", get_rec
                )
                del gray
                if numeric:
                    lines, audit, pending = numeric
                    route = mode + "_roi"
                elif mode == "digits":
                    lines = []
                    route = "digits_no_layout"
            if severe and lines is None:
                grid = locate(im)
                if grid:
                    if rec is None:
                        t = perf_counter()
                        rec = load_recognizer()
                        init = perf_counter() - t
                    gray = original
                    if inverse is not None and grid[0] == 11:
                        gray = cv2.warpAffine(
                            original,
                            inverse,
                            (im.shape[1], im.shape[0]),
                            flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
                            borderValue=255,
                        )
                    result = read_cells(im, grid, rec, scale, gray)
                    del gray
                    if result and result[0]:
                        lines, audit, pending = result
                        route = "low_quality_cells"
                        reason = "weak_edges"
            if lines is None and layout:
                route = layout[0] + "_roi"
                if rec is None:
                    t = perf_counter()
                    rec = load_recognizer()
                    init = perf_counter() - t
                lines = extract(im, layout, rec, scale)
            if lines is None:
                route = "full_ocr_review"
                reason = "check_failed" if layout else "unknown_layout"
                if inverse is None:
                    raw = recognize(page, reader.load())["lines"]
                else:
                    result, _ = reader.load()(
                        cv2.cvtColor(im, cv2.COLOR_GRAY2BGR), use_cls=False
                    )
                    raw = [
                        {
                            "text": text,
                            "box_px": np.asarray(box).tolist(),
                            "confidence": float(conf),
                        }
                        for box, text, conf in (result or [])
                    ]
                for line in raw:
                    line["box_pt"] = [[u / scale, v / scale] for u, v in line["box_px"]]
                from fiscal_fields import extract_fields

                fields = extract_fields(raw)
                lines = values(raw)
                if not severe:
                    grid = locate(im)
                    if grid and grid[0] in (8, 11):
                        lines, audit = fill_missing(
                            im, grid, lines, reader.load().text_rec, scale
                        )
            # Compare amounts on a horizontal baseline before restoring PDF coordinates.
            if audit is None:
                audit = check(lines)
            if inverse is not None:
                restore(
                    lines + [v for v in pending if "box_px" in v],
                    inverse,
                    scale,
                    pix.width,
                    pix.height,
                )
            del im, original, pix
        if audit is None:
            audit = check(lines)
        from money_format import finalize
        from numeric_route import grade

        finalize(lines, pending)
        alerts = grade(lines, audit, pending, severe, route)
        review = (
            any(l["trust"] != "trusted" for l in lines)
            or bool(alerts)
            or severe
            or route == "full_ocr_review"
            or audit["status"] in ("incomplete", "conflict", "unavailable")
        )
        pdf.TOOLS.store_shrink(100)
        yield {
            "page": page.number + 1,
            "route": route,
            "reason": reason,
            "review": review,
            "alerts": alerts,
            "mode": mode,
            "fields": fields,
            "reconciliation": audit,
            "unresolved": pending,
            "deskew_deg": angle,
            "deskew_s": round(correction_s, 6),
            "scale": scale,
            "init_s": round(init, 6),
            "total_s": round(perf_counter() - start, 6),
            "lines": lines,
        }


def process_amounts(path, reader, dest):
    with pdf.open(path) as doc:
        if not doc.is_pdf or doc.needs_pass:
            raise ValueError("Expected an unencrypted PDF")
        dest.mkdir(parents=True, exist_ok=False)
        for page in read_amounts(doc, reader):
            (dest / f"{page['page']:04}.json").write_text(
                json.dumps(page, ensure_ascii=False, indent=2), encoding="utf8"
            )
            yield page


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    with engine() as reader:
        for row in process_amounts(
            args.pdf, reader, args.out or ROOT / "output" / (args.pdf.stem + "_amounts")
        ):
            print(
                row["page"], row["route"], row["total_s"], len(row["lines"]), flush=True
            )
