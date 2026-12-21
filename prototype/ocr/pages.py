"""Shared page dispatch. Review evidence only, never overwrite amounts."""

from time import perf_counter

import numpy as np

from finance import fen, fmt
from main import pdf
from vat_forms import vat_page

# Signed row numbers from printed formulas, same column only.
RULES = {
    "G": {
        17: (12, 13, -14, -15, 16),
        19: (11, -18),
        20: (17, -18),
        24: (19, 21, -23),
        27: (28, 29, 30, 31),
        32: (24, 25, 26, -27),
        33: (25, 26, -27),
        34: (24, -28, -29),
        38: (16, 22, 36, -37),
    },
    "S": {9: (10, 11, 12), 20: (15, -16), 22: (20, -21)},
}


def check_return(d):
    checks = d["finance"] = {}
    f = d["fields"]
    for key, item in f.items():
        if item.get("blocked"):
            continue
        tag, _, col = key.partition("|")
        if not tag.isdecimal():
            continue
        terms = RULES.get(d["profile"], {}).get(int(tag))
        if not terms:
            continue
        refs = [str(abs(n)) + "|" + col for n in terms]
        if any(k not in f or f[k].get("blocked") for k in refs):
            continue
        missing = [k for k in [key, *refs] if f[k]["value"] is None]
        if len(missing) == len(terms) + 1:
            continue
        check = checks[key] = {
            "missing": missing,
            "observed": item["value"],
            "calculated": None,
            "status": "incomplete",
        }
        if any(k in missing for k in refs):
            continue
        expected = fmt(
            sum(
                (1 if n > 0 else -1) * fen(f[k]["value"])
                for n, k in zip(terms, refs, strict=True)
            )
        )
        check["calculated"] = expected
        if expected != item["value"]:
            check["status"] = "missing_result" if missing else "mismatch"
            d["alerts"].append(check["status"] + ":" + key)
        else:
            check["status"] = "match"


def guard_amounts(result):
    """Never use model confidence alone to admit a degraded scan."""
    from target_fields import MONEY

    evidence = result.get("evidence") or {}
    alerts = set(result["alerts"])
    blurred = bool(
        evidence.get("low") or evidence.get("sharpen") or "verify_blur" in alerts
    )
    if blurred and "verify_blur" not in alerts:
        result["alerts"].append("verify_blur")
    disputed = set()
    for key, check in (result.get("finance") or {}).items():
        if result["kind"] == "declaration" and check.get("status") == "mismatch":
            disputed.add(key)
            tag, col = key.split("|", 1)
            disputed.update(
                str(abs(n)) + "|" + col for n in RULES[result["profile"]][int(tag)]
            )
    for key, cell in result["fields"].items():
        if result["kind"] == "declaration":
            if cell.get("column_scope") == "份数":
                continue
        elif key.split(".")[-1] not in MONEY:
            continue
        reasons = []
        if blurred:
            reasons.append("blur")
        if key in disputed:
            reasons.append("equation")
        if "conflict:" + key in alerts or "verify:" + key in alerts or key in alerts:
            reasons.append("uncertain")
        if cell.get("value") is None:
            if cell.get("text") or "missing_result:" + key in alerts:
                reasons.append("unreadable")
            else:
                continue
        if reasons:
            cell["withheld"] = reasons
            if "review_amounts" not in result["alerts"]:
                result["alerts"].append("review_amounts")
    return result


def read_page(target, page):
    start = perf_counter()
    # Physical grid density only picks the first reader. Always try the other on abstention.
    scale = 480 / max(page.rect.width, page.rect.height, 1)
    pix = page.get_pixmap(matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY)
    image = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, -1)
    lines = np.count_nonzero((image < 220).mean(axis=1) > 0.35)
    sparse = lines < 6 or (
        lines < 15 and np.count_nonzero((image < 220).mean(axis=0) > 0.35) < 5
    )
    from invoice_amounts import read_invoice, render_invoice, is_blurry

    tried_invoice = 1.43 < page.rect.width / max(page.rect.height, 1) < 1.55 and (
        bool(page.get_text("words"))
        or np.count_nonzero((image < 230).mean(axis=1) > 0.65) >= 4
    )
    # Sparse item tables may also fit the electronic invoice totals grid.
    # Try the complete header first, retaining the grid fallback on any gap.
    table = None
    if tried_invoice and sparse and not page.get_text("words"):
        table = target.detect(page)
        if (
            table.get("profile") == "vat"
            and all(
                table["fields"].get(k, {}).get("value")
                for k in ("number", "date", "sum_net", "sum_tax", "gross")
            )
            and not table.get("alerts")
        ):
            table["evidence"]["low"] = is_blurry(render_invoice(page)[0])
            table["seconds"] = round(perf_counter() - start, 6)
            return guard_amounts(table)
    if tried_invoice:
        invoice = read_invoice(target, page)
        if invoice:
            invoice["seconds"] = round(perf_counter() - start, 6)
            return guard_amounts(invoice)
    result = table or (target.detect(page) if sparse else None)
    if result is None or result["kind"] == "unknown":
        result = vat_page(target, page) or result
    if result is None:
        result = target.detect(page)
    elif result["kind"] == "declaration":
        check_return(result)
    if result["kind"] == "unknown" and not tried_invoice:
        result = read_invoice(target, page) or result
    guard_amounts(result)
    result["seconds"] = round(perf_counter() - start, 6)
    return result
