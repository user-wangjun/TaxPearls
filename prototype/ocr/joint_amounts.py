"""Opt-in scan experiment. A confirmed OCR value does not grant calculation access."""

from functools import lru_cache
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np
from finance import equations, inspect, reconcile, ledger_sum
from main import pdf
from money_format import money
from pages import read_page
from target_fields import MONEY, Target, norm


@lru_cache(maxsize=1)
def model():
    from v52.v5_infer import DigitsV5

    return DigitsV5(Path(__file__).parent / "v52/amount.onnx")


def cross_read(target, images):
    if not images:
        return {}
    if not hasattr(target, "english"):
        from amounts import load_recognizer

        target.english = Target(target.reader)
        target.english.rec = load_recognizer(
            str(Path(__file__).parent / "models/en_PP-OCRv5_rec_mobile.onnx")
        )
    texts = target.english.chinese(list(images.values()))
    return {
        k: dict(text=t, confidence=float(q), value=norm("amount", t))
        for k, (t, q) in zip(images, texts, strict=True)
    }


def symbols(im):
    """Independent ink evidence, never infer a missing sign from an equation."""
    peak = 255 - int(im.min())
    if peak < 30:
        return {"blank"}
    # Separate weak dots fused to digits; a negative sign in either view vetoes a positive.
    marks = _marks(im, min(220, 255 - 0.33 * peak)) | _marks(im, 255 - 0.62 * peak)
    if "point" not in marks and peak > 115:
        marks |= _marks(im, 142)
    return marks


def _marks(im, threshold):
    mask = (im < threshold).astype(np.uint8)
    _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    blobs = sorted(tuple(map(int, b)) for b in stats[1:] if b[4] >= 2)
    if not blobs:
        return set()
    h = max(b[3] for b in blobs)
    tall = [b for b in blobs if b[3] >= 0.65 * h]
    x, y, _, _, _ = tall[0]
    flags = set()
    if any(
        w >= max(2, 1.5 * t)
        and w < 0.94 * h
        and abs(j + t / 2 - y - h / 2) < 0.26 * h
        and i + w <= x + 1
        for i, j, w, t, _ in blobs
    ):
        flags.add("minus")
    if any(
        t <= 0.33 * h
        and w <= 0.36 * h
        and j + t >= y + 0.72 * h
        and 0.55 * h < tall[-1][0] + tall[-1][2] - i < 2.2 * h
        and i > x
        for i, j, w, t, _ in blobs
    ):
        flags.add("point")
    if any(i == 0 or i + w == im.shape[1] for i, _, w, _, _ in blobs):
        flags.add("edge")

    def arc(b, left):
        i, j, w, t, _ = b
        if t < 8 or w > 0.53 * t:
            return False
        yy, xx = np.nonzero(mask[j : j + t, i : i + w])
        ends = xx[(yy < t * 0.2) | (yy >= t * 0.8)]
        mid = xx[(yy >= t * 0.4) & (yy < t * 0.6)]
        return bool(
            len(ends)
            and len(mid)
            and (ends.mean() - mid.mean()) * (1 if left else -1) > 0.27 * w
        )

    if len(tall) >= 3 and arc(tall[0], True) and arc(tall[-1], False):
        flags.add("parentheses")
    return flags


def patch(page, cell, zoom=2.5, pad=0.38):
    xs, ys = zip(*cell["box_pt"])
    r = pdf.Rect(min(xs), min(ys), max(xs), max(ys))
    h = r.height
    if not (1 < h <= 80 and 0 < r.width <= 300):
        return None
    rect = (r + (-h * pad, -0.14 * h, h * pad, 0.14 * h)) & page.rect
    if rect.is_empty:
        return None
    pm = page.get_pixmap(
        matrix=pdf.Matrix(zoom, zoom), clip=rect, colorspace=pdf.csGRAY
    )
    if min(pm.width, pm.height) < 4:
        return None
    return np.frombuffer(pm.samples, np.uint8).reshape(pm.height, pm.width)


def sharpen_crop(im):
    """Return an extra reading view only for small or soft grayscale crops."""
    if int(im.max()) - int(im.min()) < 30:
        return None
    h = im.shape[0]
    if h > 16 and cv2.Laplacian(im, cv2.CV_32F).std() >= 32:
        return None
    a = (
        cv2.resize(im, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        if h <= 16
        else im
    )
    return cv2.addWeighted(a, 3, cv2.GaussianBlur(a, (0, 0), 1.5), -2, 0)


def blur_reads(images):
    cuts = {}
    for k, im in images.items():
        view = sharpen_crop(im)
        if view is not None:
            cuts[k] = view
    if not cuts:
        return {}
    return dict(zip(cuts, model().batch_analyze(list(cuts.values())), strict=True))


def evidence(target, images, wide=False):
    ch = target.chinese(
        [
            cv2.resize(im, None, fx=1.18, fy=1, interpolation=cv2.INTER_CUBIC)
            for im in images
        ]
        if wide
        else images
    )
    digits = model().batch_analyze(images)
    for im, (text, q), d in zip(images, ch, digits, strict=True):
        yield dict(
            ch=text,
            cq=float(q),
            digits=d["raw_text"],
            dq=d["confidence"],
            ambiguous=d["is_ambiguous"],
            ink=sorted(symbols(im)),
        )


def consensus(pair):
    v = money(pair["digits"])
    ink = pair["ink"]
    if (
        not v
        or v != money(pair["ch"])
        or pair["cq"] < 0.92
        or pair["dq"] < 0.8
        or pair["ambiguous"]
    ):
        return None
    if (
        "edge" in ink
        or "point" not in ink
        or v.startswith("-") != bool({"minus", "parentheses"} & set(ink))
    ):
        return None
    return v


def checked(fields, profile):
    checks = inspect(fields, profile)
    linked = {}
    for label, terms in equations(fields, profile):
        for key, weight in terms.items():
            if weight:
                linked.setdefault(key, []).append(checks[label]["difference"] == "0.00")
    return {k for k, v in linked.items() if all(v)}


def candidates(pair):
    return [
        {"text": pair[k], "confidence": pair[q]}
        for k, q in (("ch", "cq"), ("digits", "dq"))
    ]


def joint_page(target, page):
    start = perf_counter()
    d = read_page(target, page)
    profile = d.get("profile")
    if profile in {"electronic", "electronic_amounts"}:
        profile = "vat"
    if d["route"] != "ocr" or profile not in {
        "vat",
        "service",
        "ledger",
        "split",
        "signed",
        "statement",
    }:
        return d
    fields = d["fields"]
    cuts = {}
    for k, c in fields.items():
        if k.split(".")[-1] not in MONEY:
            continue
        if c.get("value"):
            c["value"] = money(c["value"])
        if c.get("box_pt"):
            im = patch(page, c)
            if im is not None:
                cuts[k] = im
        if k not in cuts:
            c["auto_amount"] = False
            c.setdefault("withheld", []).append("missing_crop")
    if not cuts:
        if (
            any(c.get("withheld") for c in fields.values())
            and "review_amounts" not in d["alerts"]
        ):
            d["alerts"].append("review_amounts")
        return d
    for k, item in zip(
        cuts, evidence(target, list(cuts.values()), profile == "ledger"), strict=True
    ):
        fields[k]["joint"] = item
    valid = checked(fields, profile)
    disputed = [
        k
        for k in cuts
        if not fields[k]["value"]
        or k not in valid
        or consensus(fields[k]["joint"]) != fields[k]["value"]
    ]
    retries = {}
    for k in sorted(disputed, key=lambda k: k in valid):
        im = patch(page, fields[k], 4, 0.65)
        if im is not None:
            retries[k] = im
        if len(retries) == 12:
            break
    if retries:
        for k, item in zip(
            retries, evidence(target, list(retries.values())), strict=True
        ):
            fields[k]["joint"]["retry"] = item

    # A transformed crop is not another independent vote.
    weak = {
        k: cuts[k] for k in retries if k not in valid or "verify_blur" in d["alerts"]
    }
    for k, result in blur_reads(weak).items():
        fields[k]["joint"]["sharp"] = dict(
            text=result["raw_text"],
            confidence=result["confidence"],
            ambiguous=result["is_ambiguous"],
        )

    pending = {
        k: cuts[k]
        for k in retries
        if k not in valid
        or any(
            money(v[m]) not in (None, fields[k]["value"])
            for v in (fields[k]["joint"], fields[k]["joint"]["retry"])
            for m in ("ch", "digits")
        )
        or "verify_blur" in d["alerts"]
        or not any(
            consensus(v) == fields[k]["value"] and fields[k]["value"]
            for v in (fields[k]["joint"], fields[k]["joint"]["retry"])
        )
    }
    for k, read in cross_read(target, pending).items():
        fields[k]["joint"]["english"] = read

    def options(keys):
        for k in keys:
            p = fields[k].get("joint")
            choices = candidates(p) if p else []
            if p:
                if "retry" in p:
                    choices.extend(candidates(p["retry"]))
                sharp = p.get("sharp")
                if sharp and not sharp["ambiguous"] and money(sharp["text"]):
                    choices.append(sharp)
                en = p.get("english")
                if en and en["value"] and en["confidence"] >= 0.95:
                    choices.append(dict(text=en["value"], confidence=en["confidence"]))
            yield choices

    if set(cuts) - valid:
        d["joint_finance"] = reconcile(fields, profile, options)
        valid = checked(fields, profile)
        if d["joint_finance"]["corrected"]:
            d["finance_before_joint"] = d.get("finance")
            d["finance"] = d["joint_finance"]
    blocked = bool(
        set(d["alerts"])
        & {
            "ambiguous_column",
            "unmapped_rows",
            "duplicate_label",
            "row_limit",
            "verify_header",
            "verify_deskew",
            "verify_blur",
        }
    )
    if profile in {"signed", "statement", "split", "ledger"}:
        blocked |= any(
            a.endswith(("side", ".start", ".end")) or a.startswith("missing:")
            for a in d["alerts"]
        )
    for k in cuts:
        c = fields[k]
        p = c["joint"]
        views = [p] + ([p["retry"]] if "retry" in p else [])
        vals = {money(view[m]) for view in views for m in ("ch", "digits")} - {None}
        if "sharp" in p and (extra := money(p["sharp"]["text"])):
            vals.add(extra)
        if english := p.get("english"):
            vals.add(english["value"])
        sign_conflict = any(
            {"minus", "parentheses"} & set(view["ink"]) for view in views
        ) and not str(c["value"]).startswith("-")
        ok = bool(
            not sign_conflict
            and c["value"]
            and not blocked
            and not c.get("withheld")
            and k in valid
            and vals == {c["value"]}
            and any(consensus(view) == c["value"] for view in views)
        )
        c["auto_amount"] = ok
        if not ok:
            c.setdefault("withheld", []).append("joint_review")
    if (
        any(c.get("withheld") for c in fields.values())
        and "review_amounts" not in d["alerts"]
    ):
        d["alerts"].append("review_amounts")
    d["seconds"] = round(perf_counter() - start, 6)
    return d


def joint_document(target, doc):
    pages = [joint_page(target, p) for p in doc]
    ledger_sum(pages)
    if pages and any(
        k == "ledger_scope" or k.startswith("sum:") for k in pages[-1]["alerts"]
    ):
        for d in pages:
            for c in d["fields"].values():
                if c.get("auto_amount"):
                    if "review_amounts" not in d["alerts"]:
                        d["alerts"].append("review_amounts")
                    c["auto_amount"] = False
                    c.setdefault("withheld", []).append("document_sum")
    return pages
