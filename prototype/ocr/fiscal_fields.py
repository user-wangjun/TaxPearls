"""Format explicitly typed fields. Keep identifiers as strings, never infer their digits."""

import re
from datetime import date
from decimal import Decimal

from amount_tools import canonical
from money_format import money

LABELS = {
    "发票号码": "invoice_number",
    "发票代码": "invoice_code",
    "开票日期": "date",
    "日期": "date",
    "会计期间": "period",
    "统计期间": "period",
    "所属期间": "period",
    "税款所属期": "period",
    "纳税人识别号": "tax_id",
    "统一社会信用代码": "tax_id",
    "统一社会信用代码/纳税人识别号": "tax_id",
    "银行账号": "bank_account",
    "银行帐号": "bank_account",
    "科目编码": "account_code",
    "科目代码": "account_code",
    "税率": "tax_rate",
    "税率/征收率": "tax_rate",
    "征收率": "tax_rate",
    "单价": "unit_price",
    "数量": "quantity",
    "金额": "amount",
    "税额": "tax_amount",
    "价税合计": "gross",
}
LABEL = re.compile(
    r"("
    + "|".join(map(re.escape, sorted(LABELS, key=len, reverse=True)))
    + r")\s*[:：]\s*(.*)"
)
NUM = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")


def normalize_field(kind, raw):
    if not isinstance(raw, str):
        raise TypeError("Use original text for fiscal values")
    result = {"kind": kind, "raw": raw, "value": None, "status": "review"}
    s = canonical(raw).strip()
    value = None
    if kind in ("amount", "tax_amount", "gross"):
        value = money(s)
        if value is not None:
            result.update(
                fen=int(value.replace(".", "")), display=format(Decimal(value), ",.2f")
            )
    elif kind in ("quantity", "unit_price"):
        if kind == "unit_price":
            s = s.removeprefix("¥").strip()
        if NUM.fullmatch(s):
            number = Decimal(s.replace(",", ""))
            value = format(number if number else abs(number), "f")
    elif kind == "tax_rate":
        if s in ("免税", "不征税", "零税率", "***"):
            result.update(status="category", category=s)
            return result
        pct = s.endswith("%")
        token = s.removesuffix("%").strip()
        if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,12})?", token):
            rate = Decimal(token) / (100 if pct else 1)
            if 0 <= rate <= 1 and (pct or "." in token or rate == 0):
                value = format(rate.normalize(), "f")
                result["display"] = format((rate * 100).normalize(), "f") + "%"
    elif kind in ("date", "period"):
        s = (
            re.sub(r"\s+", "", s)
            .replace("年", "-")
            .replace("月", "-" if kind == "date" else "")
            .removesuffix("日")
        )
        s = s.replace("/", "-").replace(".", "-")
        if re.fullmatch(r"[0-9]{8}" if kind == "date" else r"[0-9]{6}", s):
            s = s[:4] + "-" + s[4:6] + ("-" + s[6:] if kind == "date" else "")
        if re.fullmatch(
            r"[0-9]{4}-[0-9]{1,2}" + (r"-[0-9]{1,2}" if kind == "date" else ""), s
        ):
            parts = list(map(int, s.split("-")))
            try:
                value = date(*(parts + [1])[:3]).isoformat()[
                    : 10 if kind == "date" else 7
                ]
            except ValueError:
                pass
    elif kind in (
        "tax_id",
        "bank_account",
        "invoice_number",
        "invoice_code",
        "account_code",
    ):
        if kind == "account_code":
            if re.fullmatch(r"[0-9]+(?:[.-][0-9]+)*", s):
                value = s
        else:
            s = re.sub(r"\s+", "", s)
            if kind == "tax_id":
                if re.fullmatch(r"[A-Za-z0-9]{15,20}", s):
                    value = s.upper()
            elif re.fullmatch(r"[0-9]+", s):
                value = s
    else:
        raise ValueError(kind)
    if value is not None:
        result.update(value=value, status="formatted")
    return result


def extract_fields(lines):
    """Use explicit labels, or a unique adjacent same-row value. No unlabeled number guessing."""
    fields = []
    for i, line in enumerate(lines):
        m = LABEL.fullmatch(line["text"].strip())
        if not m:
            continue
        kind = LABELS[m[1]]
        raw = m[2]
        ids = [i]
        if not raw and line.get("box_pt"):
            xs, ys = zip(*line["box_pt"])
            near = []
            for j, other in enumerate(lines):
                if j == i or not other.get("box_pt"):
                    continue
                u, v = zip(*other["box_pt"])
                if (
                    -1 <= min(u) - max(xs) <= 16
                    and abs(min(v) + max(v) - min(ys) - max(ys)) <= 7
                ):
                    near.append(j)
            if len(near) == 1:
                ids += near
                raw = lines[near[0]]["text"]
        item = normalize_field(kind, raw)
        item["source_lines"] = ids
        item["source_boxes_pt"] = [lines[j].get("box_pt") for j in ids]
        item["source_text"] = [lines[j]["text"] for j in ids]
        fields.append(item)
    return fields
