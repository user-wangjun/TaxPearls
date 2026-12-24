"""Canonical CNY fields, preserving raw OCR strings in text."""

import re
from decimal import Decimal

if __package__:
    from .amount_tools import canonical
else:
    from amount_tools import canonical


def money(text, *, repair=False):
    s = canonical(text).strip()
    neg = s.startswith("(") and s.endswith(")")
    if neg:
        s = s[1:-1].strip()
    s = s.removeprefix("¥").strip()
    if s.startswith(("-", "+")):
        if neg:
            return None
        neg = s[0] == "-"
        s = s[1:].strip().removeprefix("¥").strip()
    if repair and re.fullmatch(
        r"(?:[0-9]+|[0-9]{1,3}(?:[.,][0-9]{3})+)[.,][0-9]{2}", s
    ):
        s = s[:-3].replace(".", "").replace(",", "") + "." + s[-2:]
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)\.[0-9]{2}", s):
        return None
    value = Decimal(s.replace(",", ""))
    return ("-" if neg and value else "") + format(value, ".2f")


def finalize(lines, pending):
    for item in [*lines, *pending]:
        for opt in [
            item,
            *item.get("candidates", []),
            *item.get("local_candidates", []),
        ]:
            if opt.get("amount") is None:
                continue
            val = money(opt["amount"])
            if val is None:
                raise ValueError("Malformed accepted amount")
            opt["amount"] = val
            if opt is item:
                opt["amount_fen"] = int(val.replace(".", ""))
                opt["display_amount"] = format(Decimal(val), ",.2f")
