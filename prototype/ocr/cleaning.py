"""One local normalization boundary. Keep raw field text distinct from accepted values."""

import re
import sys
from decimal import Decimal, localcontext
from pathlib import Path

from amount_tools import canonical
from target_fields import MONEY, norm, check_rows
from money_format import money

# Reuse the bounded workbook reader and financial rules, never the AI mapping layer.
sys.path.append(str(Path(__file__).resolve().parents[2]))
from src.financial_import import UNITS, number, _money_metadata
from src.input_errors import InputError

EMPTY = {"", "-", "--", "—", "——", "–"}


def units(lines):
    # Remove display precision notes, never a scale or an explicit currency.
    text = "\n".join(re.sub(r"\(列至角分\)", "", canonical(raw)) for raw in lines)
    try:
        info = _money_metadata(text, "source")
    except InputError:
        return None, "unit_conflict"
    if not info["currency_supported"]:
        return None, "unsupported_currency"
    if not info["unit"]:
        return None, "unit_missing"
    if not info["unit_supported"]:
        return None, "unsupported_unit"
    return info["unit"], None


def amount(raw, unit):
    """Return a canonical string or a reason. Never infer a decimal point or round cents."""
    token = canonical(str(raw if raw is not None else "")).strip()
    token = re.sub(r"(?<=[0-9])\s*([,.])\s*(?=[0-9])", r"\1", token)
    if token in EMPTY:
        return None, "missing"
    if len(token) > 64 or token.count("¥") > 1:
        return None, "invalid"
    if unit == "份":
        return (
            (str(int(token)), "present")
            if re.fullmatch(r"[0-9]{1,15}", token)
            else (None, "invalid")
        )
    if "¥" in token and unit and UNITS.get(unit) != "1":
        return None, "unit_conflict"
    token = money(token) or re.sub(r"^([(+\-]?)¥\s*", r"\1", token)
    if not re.fullmatch(
        r"(?:[+-]?[0-9][0-9,.]*|\([0-9][0-9,.]*\))", token
    ) or token.rstrip(")").endswith("."):
        return None, "invalid"
    try:
        value = number(token, "amount")
    except (InputError, ValueError, ArithmeticError):
        return None, "invalid"
    if unit not in UNITS:
        return None, "unit_missing"
    with localcontext() as ctx:
        ctx.prec = 90
        yuan = value * Decimal(UNITS[unit])
        if abs(yuan) > Decimal("1e24") or yuan != yuan.quantize(Decimal(".01")):
            return None, "invalid"
        return format(yuan if yuan else abs(yuan), ".2f"), "present"


def standardize(d, labels):
    if d["kind"] not in ("invoice", "balance", "declaration"):
        return d
    f = d["fields"]
    labels = list(labels)
    if d["kind"] == "invoice" and any(
        "¥" in canonical(f.get(k, {}).get("text") or "")
        for k in ("sum_net", "gross", "sum_tax")
    ):
        labels.append("金额单位:元")
    unit, issue = units(labels)
    d["evidence"]["units"] = {
        "labels": labels,
        "source_unit": unit,
        "factor": UNITS.get(unit),
        "issue": issue,
    }
    if issue:
        d["alerts"].append(issue)
    for key, cell in f.items():
        if cell.get("blocked"):
            continue
        col = key.split(".")[-1]
        count = cell.get("column_scope") == "份数"
        raw = cell.get("text")
        if d["kind"] == "declaration" or col in MONEY:
            value, state = amount(raw, "份" if count else unit)
            if cell.get("duplicate"):
                state = "conflict"
            if state == "unit_missing":
                state = issue or state
            prior = cell.get("value")
            if d["route"] == "ocr" and state == "present":
                if prior is None or amount(prior, "份" if count else unit)[0] != value:
                    state = "uncertain"
            if state not in ("missing", "present"):
                cell.setdefault("withheld", []).append(state)
            if cell.get("withheld"):
                if prior is not None:
                    cell["candidate"] = prior
                value = None
                state = "invalid" if state == "invalid" else "withheld"
                if "review_amounts" not in d["alerts"]:
                    d["alerts"].append("review_amounts")
            cell.update(value=value, state=state)
            if value is not None and not count:
                cell["amount_fen"] = int(value.replace(".", ""))
        elif col in {"qty", "price", "rate", "date"} and raw:
            value = (
                norm(col, raw)
                if not re.search(r"\d\s+\d", raw) or col == "date"
                else None
            )
            if (
                value is None
                and col == "rate"
                and raw in ("免税", "零税率", "不征税", "***")
            ):
                value = raw
            if value is None or (d["route"] == "ocr" and cell["value"] is None):
                cell.update(value=None, state="invalid", withheld=["invalid"])
                d["alerts"].append("invalid:" + key)
            else:
                cell["value"] = value
    if d["profile"] in ("ledger", "split", "service", "vat"):
        d["alerts"] = list(dict.fromkeys([*d["alerts"], *check_rows(f, d["profile"])]))
    return d
