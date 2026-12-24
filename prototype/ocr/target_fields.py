"""CPU-only field reader for labelled forms and explicitly selected layouts."""

import argparse
import json
import re
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np

from amount_tools import canonical
from amounts import groups, load_recognizer
from digits import read
from directions import identify
from finance import inspect, reconcile
from fiscal_fields import extract_fields, normalize_field
from main import MB, engine, native_lines, pdf, psutil
from money_format import money

# Profiles contain field bounds only, in reference-page points. No content or row counts.
TABLES = {
    "vat": (
        595,
        397,
        187,
        222,
        [23, 164, 226, 270, 315, 389, 459, 501, 573],
        "item model unit qty price net rate tax",
    ),
    "ledger": (
        842,
        595,
        132,
        483,
        [28, 74, 213, 237, 301, 366, 431, 496, 561, 625, 649, 714],
        "code name start year opening debit credit cum_dr cum_cr end closing",
    ),
    "service": (
        840,
        530,
        146,
        354,
        [23, 213, 302, 424, 570, 673, 818],
        "item qty price net rate tax",
    ),
    "split": (
        840,
        530,
        146,
        490,
        [22, 99, 222, 323, 423, 522, 621, 718, 820],
        "code name open_dr open_cr debit credit close_dr close_cr",
    ),
    "signed": (
        840,
        530,
        146,
        490,
        [21, 133, 226, 346, 452, 600, 817],
        "date time amount balance memo other",
    ),
    "statement": (
        840,
        530,
        146,
        490,
        [21, 135, 284, 430, 546, 651, 816],
        "date party memo expense income balance",
    ),
}
HEAD = {
    "vat": [
        ("number", 418, 60, 575, 72),
        ("date", 418, 73, 575, 90),
        ("buyer", 94, 109, 292, 130),
        ("seller", 372, 109, 572, 130),
        ("buyer_id", 168, 136, 292, 153),
        ("seller_id", 446, 136, 572, 153),
        ("sum_net", 370, 252, 453, 270),
        ("sum_tax", 494, 252, 574, 270),
        ("gross", 459, 280, 565, 298),
        ("issuer", 72, 366, 286, 382),
    ],
    "ledger": [
        ("company", 70, 43, 164, 60),
        ("tax_id", 229, 43, 350, 60),
        ("period", 70, 60, 167, 76),
    ],
    "service": [
        ("number", 107, 65, 382, 94),
        ("date", 494, 65, 810, 94),
        ("sum_net", 105, 364, 307, 390),
        ("sum_tax", 390, 364, 561, 390),
        ("gross", 654, 364, 814, 390),
    ],
    "split": [("company", 105, 65, 375, 94), ("period", 493, 65, 812, 94)],
    "signed": [("account", 104, 65, 383, 94), ("opening", 493, 65, 812, 94)],
}
HEAD["statement"] = HEAD["signed"]
MONEY = {
    "net",
    "tax",
    "sum_net",
    "sum_tax",
    "gross",
    "opening",
    "closing",
    "debit",
    "credit",
    "cum_dr",
    "cum_cr",
    "year",
    "open_dr",
    "open_cr",
    "close_dr",
    "close_cr",
    "amount",
    "balance",
    "expense",
    "income",
}
TYPES = {
    "number": "invoice_number",
    "date": "date",
    "buyer_id": "tax_id",
    "seller_id": "tax_id",
    "tax_id": "tax_id",
    "code": "account_code",
    "qty": "quantity",
    "price": "unit_price",
    "rate": "tax_rate",
    "account": "bank_account",
    "other": "bank_account",
    "period": "period",
}


def norm(key, text):
    k = key.split(".")[-1]
    s = re.sub(r"\s+", "", canonical(text))
    if k in MONEY:
        return money(s)
    if k == "period" and "至" in s:
        dates = [normalize_field("date", d)["value"] for d in s.split("至")]
        return "至".join(dates) if len(dates) == 2 and all(dates) else None
    if k == "code" and s == "合计":
        return s
    if k in TYPES:
        return normalize_field(TYPES[k], s)["value"]
    if k == "time" and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d", s):
        return None
    return s or None


def regions(a, profile):
    h, w = a.shape
    if profile == "labels":
        for i, (y, b) in enumerate(groups((a < 175).any(axis=1), 4)):
            if b - y >= 8:
                yield str(i), (0, max(0, y - 6), w, min(h, b + 6))
        return
    width, height, top, bottom, edges, columns = TABLES[profile]
    if abs((w / h) / (width / height) - 1) > 0.02:
        raise ValueError("Unexpected page aspect for layout")

    def rect(x, y, r, b):
        return (
            round(w * x / width),
            round(h * y / height),
            round(w * r / width),
            round(h * b / height),
        )

    for k, *coords in HEAD[profile]:
        yield k, rect(*coords)
    l, t, r, b = rect(edges[0], top, edges[-1], bottom)
    mask = a[t:b, l:r] < 170
    mask[:, mask.mean(0) > 0.72] = False
    ys = groups((mask.mean(1) > 0.001) & (mask.mean(1) < 0.75), 4)
    rows = [(i, j) for i, j in ys if j - i >= 7]
    for n, (i, j) in enumerate(rows, 1):
        for k, x, u in zip(columns.split(), edges[:-1], edges[1:], strict=True):
            x1, _, x2, _ = rect(x, 0, u, 0)
            yield f"{n}.{k}", (x1, t + i - 3, x2, t + j + 3)


def crop(a, box):
    x, y, r, b = box
    v = a[y:b, x:r]
    u, t, w, h = cv2.boundingRect((v < 175).astype(np.uint8))
    if h < 5 or w < 2:
        return None
    x += u
    y += t
    cut = a[max(0, y - 2) : y + h + 2, max(0, x - 2) : x + w + 2]
    return cut, (x, y, x + w, y + h)


def points(box, scale):
    x, y, r, b = box
    return [[u / scale, v / scale] for u, v in ((x, y), (r, y), (r, b), (x, b))]


def check_rows(data, profile):
    errors = []

    def value(k):
        return Decimal(data[k]["value"])

    rows = sorted({int(k.split(".")[0]) for k in data if "." in k})
    if not rows:
        return ["no_rows"]
    for k, *_ in HEAD[profile]:
        if k not in data:
            errors.append("missing:" + k)
    for n in rows:
        pre = f"{n}."
        required = set(TABLES[profile][-1].split())
        if profile == "split":
            for prefix in ("open_", "close_"):
                pair = {prefix + "dr", prefix + "cr"}
                if sum(pre + k in data for k in pair) != 1:
                    errors.append(pre + prefix + "side")
                required -= pair
        if profile == "statement":
            required -= {"expense", "income"}
        if profile == "ledger" and data.get(pre + "code", {}).get("value") == "合计":
            required = {"code", "debit", "credit", "cum_dr", "cum_cr"}
        errors.extend(
            "missing:" + pre + k for k in sorted(required) if pre + k not in data
        )

    for label, check in inspect(data, profile).items():
        if check["missing"]:
            errors.append("incomplete")
        elif check["difference"] != "0.00":
            errors.append(label)
    for n in rows:
        pre = f"{n}."
        if profile == "statement" and (
            (pre + "income" in data) == (pre + "expense" in data)
        ):
            errors.append(pre + "side")
        if profile == "ledger" and data.get(pre + "code", {}).get("value") != "合计":
            try:
                signs = {"借": 1, "贷": -1, "平": 0}
                for side, col in (("start", "opening"), ("end", "closing")):
                    sign = signs[data[pre + side]["value"]]
                    if not sign and value(pre + col) != 0:
                        errors.append(pre + side)
            except (KeyError, TypeError, ArithmeticError):
                errors.append("incomplete")
    return errors


class Target:
    def __init__(self, reader):
        self.reader = reader
        self.rec = None
        self.crop_cache = {}

    def chinese(self, cuts, labelled=False, compact=False):
        if not cuts:
            return []
        if self.rec is None:
            self.rec = load_recognizer()
            self.rec.rec_image_shape = [3, 48, 96]
        self.rec.rec_image_shape = [3, 32, 64] if compact else [3, 48, 96]
        self.rec.rec_batch_num = 2 if labelled else 6
        images = []
        for cut in cuts:
            pad = max(1, round((cut.shape[0] - 4) * (0.46 if labelled else 0.37)) - 2)
            images.append(
                cv2.cvtColor(
                    cv2.copyMakeBorder(
                        cut, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=255
                    ),
                    cv2.COLOR_GRAY2BGR,
                )
            )
        unique = {}
        positions = []
        for im in images:
            key = (im.shape, im.tobytes())
            if key not in unique:
                unique[key] = len(unique)
            positions.append(unique[key])
        batch = [np.frombuffer(data, np.uint8).reshape(shape) for shape, data in unique]
        # Exact image reuse within the current reader, bounded to one job.
        keys = [(compact, im.shape, sha256(im).digest()) for im in batch]
        missing = [i for i, key in enumerate(keys) if key not in self.crop_cache]
        hits = {key: self.crop_cache[key] for key in keys if key in self.crop_cache}
        if missing:
            results = self.rec([batch[i] for i in missing])[0]
            for i, item in zip(missing, results, strict=True):
                hits[keys[i]] = item
                if len(self.crop_cache) < 1024:
                    self.crop_cache[keys[i]] = item
        outputs = [hits[key] for key in keys]
        return [outputs[i] for i in positions]

    def page(self, p, profile):
        start = perf_counter()
        if psutil.virtual_memory().available < 900 * MB:
            raise MemoryError("Low available memory")
        scale = min(2.5 if profile != "labels" else 2.0, 2200 / max(p.rect))
        native, _ = native_lines(p, scale)
        if native is not None:
            from field_mapping import map_lines

            fields = (
                extract_fields(native)
                if profile == "labels"
                else map_lines(native, profile)
            )
            return {
                "route": "native",
                "fields": fields,
                "seconds": perf_counter() - start,
            }
        pix = p.get_pixmap(matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY)
        a = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.width)
        return self.from_boxes(a, scale, profile, regions(a, profile), start)

    def from_boxes(self, a, scale, profile, zones, start):
        finance = {}
        crops = {}
        out = {}
        for k, box in zones:
            c = crop(a, box)
            if not c:
                continue
            cut = c[0]
            # Narrow, long digit strings can collapse consecutive zeroes in CTC.
            if (
                profile == "ledger"
                and k.split(".")[-1] in MONEY
                and cut.shape[1] > 2.3 * cut.shape[0]
            ):
                cut = cv2.resize(
                    cut,
                    None,
                    fx=1.20,
                    fy=1,
                    interpolation=cv2.INTER_CUBIC,
                )
            crops[k] = cut
            out[k] = {"box_pt": points(c[1], scale)}
        numeric = []
        for k, c in crops.items():
            key = k.split(".")[-1]
            if key in ("start", "end"):
                match = identify(c)
                if match["label"]:
                    out[k].update(
                        text=match["label"],
                        confidence=match["score"],
                        source="direction",
                    )
            if profile != "vat" and (key in MONEY or key in ("code", "price", "qty")):
                numeric.append(k)
        pending = {}
        for k, (s, conf) in zip(
            numeric, read([crops[k] for k in numeric]), strict=True
        ):
            pending[k] = (s, conf)
            if conf >= 0.90 and norm(k, s):
                out[k].update(text=s, confidence=conf, source="digits")
        if profile == "ledger":
            # Verify uncertain amounts using two more horizontal scales.
            ids = [
                k for k in numeric if k.split(".")[-1] in MONEY and "text" not in out[k]
            ]
            views = [
                cv2.resize(
                    crops[k], None, fx=factor, fy=1, interpolation=cv2.INTER_CUBIC
                )
                for k in ids
                for factor in (
                    (1.25, 1.30)
                    if crops[k].shape[1] <= 2.3 * crops[k].shape[0]
                    else (1.1, 1.18)
                )
            ]
            results = iter(read(views))
            for k in ids:
                first, second = next(results), next(results)
                if (
                    min(first[1], second[1]) >= 0.85
                    and norm(k, first[0])
                    and norm(k, first[0]) == norm(k, second[0])
                ):
                    out[k].update(
                        text=first[0],
                        confidence=min(first[1], second[1]),
                        source="digits_agree",
                    )
        rest = [k for k in crops if "text" not in out[k]]
        repeats = {}
        if profile == "ledger":
            # Confirm one representative with Chinese OCR. Only identical number
            # hypotheses and tightly matching whole images can reuse its verdict.
            buckets = {}
            for k in rest:
                if k.split(".")[-1] not in MONEY:
                    continue
                text, prob = pending[k]
                if prob < 0.60 or not norm(k, text):
                    continue
                peers = buckets.setdefault((text, crops[k].shape), [])
                for other in peers:
                    sim = float(
                        cv2.matchTemplate(crops[k], crops[other], cv2.TM_CCOEFF_NORMED)[
                            0, 0
                        ]
                    )
                    if sim > 0.994:
                        repeats[k] = (other, sim)
                        break
                else:
                    if len(peers) < 8:
                        peers.append(k)
            short = [k for k in rest if k.endswith(".name")]
            for k, (s, q) in zip(
                short,
                self.chinese([crops[k] for k in short], compact=True),
                strict=True,
            ):
                if q >= 0.98 and s:
                    out[k].update(text=s, confidence=float(q), source="ch")
            rest = [k for k in rest if "text" not in out[k] and k not in repeats]

        def recognize(keys):
            for k, (s, conf) in zip(
                keys,
                self.chinese([crops[k] for k in keys], profile == "labels"),
                strict=True,
            ):
                out[k].update(text=s, confidence=float(conf), source="ch")

        recognize(rest)
        verify = []
        for k, (j, sim) in repeats.items():
            if out[j]["confidence"] >= 0.96 and norm(k, pending[k][0]) == norm(
                j, out[j]["text"]
            ):
                out[k].update(
                    text=pending[k][0],
                    confidence=out[j]["confidence"],
                    source="digits_repeat",
                    original_confidence=pending[k][1],
                    peer=j,
                    similarity=sim,
                )
            else:
                verify.append(k)
        if verify:
            recognize(verify)
        if profile == "labels":
            fields = extract_fields(list(out.values()))
            errors = (
                ["invalid"]
                if not fields or any(v["status"] == "review" for v in fields)
                else []
            )
        else:
            for k, item in out.items():
                item.update(value=norm(k, item["text"]))
            fields = out
            errors = check_rows(out, profile)
            if errors:
                # Retry a bounded number of uncertain cells, retaining conflicting evidence.
                ids = [
                    k
                    for k, v in out.items()
                    if v["value"] is None and k.split(".")[-1] not in MONEY
                ][:24]
                retry = [
                    cv2.resize(
                        crops[k], None, fx=1.18, fy=1, interpolation=cv2.INTER_CUBIC
                    )
                    for k in ids
                ]
                for k, (s, q) in zip(ids, self.chinese(retry), strict=True):
                    value = norm(k, s)
                    item = out[k]
                    item["alternative"] = {
                        "text": s,
                        "value": value,
                        "confidence": float(q),
                    }
                    if value is not None and q > 0.92 and item["value"] is None:
                        item["original"] = item.pop("text")
                        item.update(
                            text=s, value=value, confidence=float(q), source="retry"
                        )

            def reread(ids):
                images = []
                for key in ids:
                    x, y = out[key]["box_pt"][0]
                    r, b = out[key]["box_pt"][2]
                    pad = round((b - y) * scale * 0.48)
                    patch = a[
                        max(0, round(y * scale) - 3) : round(b * scale) + 3,
                        max(0, round(x * scale) - pad) : round(r * scale) + pad,
                    ]
                    images.append(cv2.normalize(patch, None, 0, 255, cv2.NORM_MINMAX))
                # Preserve the wide digit view for long ledger amounts with repeated zeros.
                wide = (
                    read([crops[k] for k in ids])
                    if profile == "ledger"
                    else [("", 0)] * len(ids)
                )
                for (txt, q), (txt2, q2), (txt3, q3) in zip(
                    read(images), self.chinese(images), wide, strict=True
                ):
                    yield [
                        {"text": txt, "confidence": q},
                        {"text": txt2, "confidence": float(q2)},
                        {"text": txt3, "confidence": q3},
                    ]

            finance = reconcile(out, profile, reread)
            errors = list(dict.fromkeys(check_rows(out, profile)))
            errors.extend(
                k
                for k, v in out.items()
                if v["value"] is None or v["confidence"] < 0.85
            )
        return {
            "route": "ocr",
            "profile": profile,
            "fields": fields,
            "alerts": errors,
            "finance": finance,
            "seconds": round(perf_counter() - start, 6),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("pdf")
    parser.add_argument("--profile", choices=["labels", *TABLES], required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(exist_ok=False, parents=True)
    cv2.setNumThreads(1)
    with engine() as reader, pdf.open(args.pdf) as doc:
        target = Target(reader)
        for page in doc:
            result = target.page(page, args.profile)
            (args.out / f"{page.number + 1:04}.json").write_text(
                json.dumps(result, indent=2, ensure_ascii=False), encoding="utf8"
            )
            print(page.number + 1, result["seconds"])
