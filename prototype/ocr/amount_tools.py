"""Conservative same-row fragment joining and scan geometry for amount OCR."""

import re
from math import ceil
from unicodedata import normalize

MONEY = re.compile(r"(?<![\d.,])-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}(?![\d.,])")
TOKEN = re.compile(
    r"\(\s*[¥Y]?\s*(?P<negative>" + MONEY.pattern + r")\s*\)|" + MONEY.pattern
)
PART = re.compile(r"[¥Y\-()0-9.,]+")


def canonical(text):
    return normalize("NFKC", text).replace("−", "-")


def amount(match):
    return "-" + match["negative"].lstrip("-") if match["negative"] else match.group()


def rect(line):
    x, y = zip(*line["box_pt"])
    return min(x), min(y), max(x), max(y)


def combine(lines):
    """Only join touching fragments across a separator, sign or parenthesis."""
    out = []
    for line in sorted(lines, key=lambda t: rect(t)[0]):
        token = canonical(line["text"]).strip()
        if not PART.fullmatch(token):
            out.append(line)
            continue
        x, y, _, b = rect(line)
        candidates = []
        for i, prev in enumerate(out):
            _, top, right, bottom = rect(prev)
            h = min(b - y, bottom - top)
            if not (
                -min(4, h * 0.45) <= x - right <= min(3, h * 0.4)
                and abs(y + b - top - bottom) <= min(5, h * 0.6)
            ):
                continue
            a = canonical(prev["text"]).strip()
            if not PART.fullmatch(a):
                continue
            if (
                a.endswith((",", ".", "(", "-", "¥"))
                or token.startswith((".", ",", ")"))
                or re.search(r"\.\d$", a)
                and token.isdigit()
                and len(token) == 1
            ):
                if MONEY.search(a) and token != ")":
                    continue
                if token == ")" and "(" not in a:
                    continue
                candidates.append(i)
        if len(candidates) != 1:
            out.append(line)
            continue
        i = candidates[0]
        prev = out[i]
        merged = dict(
            prev,
            text=prev["text"].rstrip() + line["text"].lstrip(),
            fragments=[*prev.get("fragments", [prev["text"]]), line["text"]],
        )
        for key in ("box_pt", "box_px"):
            xs, ys = zip(*(prev[key] + line[key]))
            merged[key] = [
                [min(xs), min(ys)],
                [max(xs), min(ys)],
                [max(xs), max(ys)],
                [min(xs), max(ys)],
            ]
        if prev.get("confidence") is not None:
            merged["confidence"] = min(prev["confidence"], line["confidence"])
        out[i] = merged
    return sorted(out, key=lambda t: (rect(t)[1], rect(t)[0]))


def values(lines):
    return [
        dict(line, amount=amount(m))
        for line in combine(lines)
        for m in TOKEN.finditer(canonical(line["text"]))
    ]


def skew(im):
    """Find the rotation that concentrates dark pixels in horizontal bands."""
    import cv2
    import numpy as np

    h, w = im.shape
    small = cv2.resize(
        im,
        (min(1000, w), max(1, round(h * min(1000, w) / w))),
        interpolation=cv2.INTER_AREA,
    )
    a, b = small.shape
    y, x = np.nonzero(small[a // 20 : a - a // 20, b // 20 : b - b // 20] < 195)
    if len(x) < 300 or np.ptp(x) < b * 0.35:
        return 0.0
    step = max(1, len(x) // 40000)
    x = x[::step].astype(float)
    y = y[::step].astype(float) + b

    def score(deg):
        ids = np.rint(y - x * np.tan(np.deg2rad(deg))).astype(int)
        bins = np.bincount(ids).astype(float)
        return bins @ bins

    angles = range(-12, 13)
    best = max(angles, key=lambda k: score(k / 2)) / 2
    if best == 0 or abs(best) >= 6:
        return 0.0
    angle = max((round(best + i / 20, 2) for i in range(-6, 7)), key=score)
    return angle if abs(angle) >= 0.35 and score(angle) > 1.18 * score(0) else 0.0


def deskew(im):
    import cv2

    angle = skew(im)
    if not angle:
        return im, 0.0, None
    h, w = im.shape
    mat = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1)
    c, s = abs(mat[0, 0]), abs(mat[0, 1])
    width, height = ceil(w * c + h * s), ceil(w * s + h * c)
    mat[:, 2] += ((width - w) / 2, (height - h) / 2)

    rotated = cv2.warpAffine(
        im, mat, (width, height), flags=cv2.INTER_CUBIC, borderValue=255
    )
    # Remove only empty margins; avoid scaling fine print down in the detector.
    if cv2.Laplacian(im, cv2.CV_32F).var() < 35:
        x, y, r, b = cv2.boundingRect(cv2.compare(rotated, 225, cv2.CMP_LT))
        if r and b:
            left, top = max(0, x - 48), max(0, y - 48)
            rotated = rotated[top : y + b + 48, left : x + r + 48]
            mat[:, 2] -= (left, top)
        # Restore contrast of faint punctuation after resampling.
        blurred = cv2.GaussianBlur(rotated, (0, 0), 2.0)
        rotated = cv2.addWeighted(rotated, 2.6, blurred, -1.6, 0)
        rotated = 255 - cv2.convertScaleAbs(255 - rotated, alpha=1.6)
    return rotated, angle, cv2.invertAffineTransform(mat)


def restore(lines, inverse, scale, w, h):
    for line in lines:
        pts = [
            [
                min(limit, max(0.0, float(a * x + b * y + c)))
                for a, b, c, limit in zip(
                    inverse[:, 0], inverse[:, 1], inverse[:, 2], (w, h), strict=True
                )
            ]
            for x, y in line["box_px"]
        ]
        line["box_px"] = pts
        line["box_pt"] = [[x / scale, y / scale] for x, y in pts]
