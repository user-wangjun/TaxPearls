"""Shared semantic checks after source normalization, before metric selection."""

from collections import defaultdict
from decimal import Decimal, localcontext
import re
from . import core_dedup as dedup
from .core_dedup import token
from prototype.ocr.finance import account_parents, fen, fmt

# Only supported chart anchors. Different charts require explicit mappings.
CHART = {
    "1002": "银行存款",
    "1122": "应收账款",
    "1405": "库存商品",
    "1601": "固定资产",
    "1602": "累计折旧",
    "2202": "应付账款",
    "2211": "应付职工薪酬",
    "2221": "应交税费",
    "222101": "应交增值税",
    "22210101": "进项税额",
    "22210105": "销项税额",
    "4001": "实收资本",
    "4104": "利润分配",
    "6001": "主营业务收入",
    "6051": "其他业务收入",
    "6401": "主营业务成本",
    "6402": "其他业务成本",
    "6601": "销售费用",
    "6602": "管理费用",
}
ALIASES = {"应收帐款": "应收账款", "应付帐款": "应付账款", "应交税金": "应交税费"}
NET_TAX_GROSS = ("amount_excluding_tax", "tax_amount", "amount_including_tax")
TOTALS = ("total_excluding_tax", "total_tax", "total_including_tax")


def account_mapping(code, name):
    parts = re.split(r"[-—/_.:：>]+", token(name))
    parts = [ALIASES.get(x, x) for x in parts]
    if code in CHART:
        if CHART[code] not in parts:
            raise ValueError("account_name_conflict")
        return code
    candidates = [key for key in CHART if code.startswith(key) and CHART[key] in parts]
    if not candidates:
        raise ValueError("unmapped_account")
    return max(candidates, key=len)


def cents(value):
    if value is None:
        raise ValueError("missing_or_invalid_amount")
    with localcontext() as ctx:
        ctx.prec = 90
        n = Decimal(str(value)) * 100
        if not n.is_finite() or abs(n) > Decimal("1e26") or n != n.to_integral_value():
            raise ValueError("invalid_amount")
        return int(n)


def triple(row, keys):
    net, tax, gross = (cents(row.get(k)) for k in keys)
    if net + tax != gross:
        raise ValueError("inconsistent_gross")
    return net, tax, gross


def ticket(rows, task):
    tax = token(task.get("tax_no"))
    r = rows[0]
    buyer, seller = token(r.get("buyer_tax_no")), token(r.get("seller_tax_no"))
    if not tax or (buyer == tax) == (seller == tax):
        raise ValueError("invoice_entity")
    direction = "input" if buyer == tax else "output"
    claims = set()
    lines = []
    sources = defaultdict(set)
    for row in rows:
        if not re.fullmatch(r"[0-9]{8}|[0-9]{20}", token(row.get("invoice_no"))):
            raise ValueError("invoice_number")
        if row.get("direction") not in (None, "", direction):
            raise ValueError("direction")
        row["direction"] = direction
        if not dedup.describe(row, task) or row.get("unit") != "元":
            raise ValueError("invoice_identity")
        if any(token(row.get(k)) != token(r.get(k)) for k in ("buyer_tax_no", "seller_tax_no", "issue_date")):
            raise ValueError("invoice_header_conflict")
        if not (
            task.get("start_date")
            and task.get("end_date")
            and task["start_date"] <= row["issue_date"] <= task["end_date"]
        ):
            raise ValueError("invoice_period")
        ext = row["invoice"]
        if any(ext.get(k) is not None for k in TOTALS):
            claims.add(triple(ext, TOTALS))
        if row.get("grain") == "invoice":
            claims.add(triple(row, NET_TAX_GROSS))
        else:
            if "line_math" in row["alerts"]:
                raise ValueError("line_math")
            line = token(row.get("invoice_line_no"))
            if not line:
                raise ValueError("missing_line_number")
            sources[row["source_file_id"]].add(line)
            lines.append(row)
    if len(claims) != 1:
        raise ValueError("missing_or_conflicting_totals")
    total = claims.pop()
    if len({frozenset(ids) for ids in sources.values()}) > 1:
        raise ValueError("line_coverage")
    for key in (
        "invoice_type",
        "red_letter_status",
        "void_status",
        "buyer_name",
        "seller_name",
    ):
        if len({token(row[key]) for row in rows if row.get(key)}) > 1:
            raise ValueError("invoice_header_conflict")
    void = next((token(row["void_status"]) for row in rows if row.get("void_status")), "")
    red = next(
        (token(row["red_letter_status"]) for row in rows if row.get("red_letter_status")),
        "",
    )
    if red and red not in ("红字", "蓝字", "红票", "蓝票", "是", "否"):
        raise ValueError("unknown_red_status")
    if red and total[0] and ((red in ("红字", "红票", "是")) != (total[0] < 0)):
        raise ValueError("red_sign_conflict")
    if void not in ("", "正常", "未作废", "否", "作废", "已作废", "是"):
        raise ValueError("unknown_void_status")
    # Header agreement was checked above. Fill gaps only on shadow rows within
    # this ticket, so a missing Excel status is not a new line version.
    for row in lines:
        row["red_letter_status"] = red
        row["void_status"] = void
    _, issues = dedup.classify(lines, task)
    if issues:
        raise ValueError("line_version_conflict")
    items = {}
    for row in lines:
        line = token(row["invoice_line_no"])
        detail = {
            k: row["invoice"].get(k)
            for k in (
                "item_name",
                "specification",
                "unit",
                "quantity",
                "unit_price",
                "tax_rate",
            )
        }
        for k in ("quantity", "unit_price"):
            detail[k] = dedup.number(detail[k])
        if line in items:
            if items[line]["detail"] != detail:
                raise ValueError("line_content_conflict")
            items[line]["source_ids"].append(row["id"])
        else:
            items[line] = {
                "amounts": [fmt(v) for v in triple(row, NET_TAX_GROSS)],
                "detail": detail,
                "source_ids": [row["id"]],
            }
    if items and tuple(sum(fen(item["amounts"][i]) for item in items.values()) for i in range(3)) != total:
        raise ValueError("line_sum_mismatch")
    return {
        "number": r["invoice_no"],
        "code": r.get("invoice_code"),
        "date": r["issue_date"],
        "seller": seller,
        "buyer": buyer,
        "direction": direction,
        "source_ids": [x["id"] for x in rows],
        "amounts": dict(zip(NET_TAX_GROSS, map(fmt, total))),
        "lines": items,
        "summary_only": not items,
        "red_status": red or None,
        "void_status": void or None,
        "status_unconfirmed": not (void and red),
        "void": void in ("作废", "已作废", "是"),
    }


def align_ledgers(processing, task):
    """Infer a missing book only from identical complete exports within the same task period."""
    periods = defaultdict(list)
    for r in processing.get("records", []):
        r.pop("matched_ledger_id", None)
        r.pop("ledger_ambiguous", None)
        if r.get("in_scope") and r.get("material_type") == "account_balance":
            periods[r.get("period_start"), r.get("period_end")].append(r)
    for rows in periods.values():
        books = {token(r.get("ledger_id")) for r in rows}
        if "" not in books or len(books) == 1:
            continue
        books.remove("")
        files = defaultdict(list)
        labels = defaultdict(set)
        for r in rows:
            source = r.get("source_file_id")
            labels[source].add(token(r.get("ledger_id")))
            desc = dedup.describe(dict(r, ledger_id=""), task)
            if not source or not desc or len(labels[source]) > 1:
                break
            files[source].append(dedup.canonical(desc))
        else:
            if len(books) == 1 and len({tuple(sorted(items)) for items in files.values()}) == 1:
                for r in rows:
                    if not token(r.get("ledger_id")):
                        r["matched_ledger_id"] = next(iter(books))
                continue
        for r in rows:
            r["ledger_ambiguous"] = True
        processing["issues"].append(
            dict(
                code="ambiguous_ledger",
                message="账套缺失且无法核对为同一份余额表，请确认账套。",
                source_file_id=rows[0].get("source_file_id"),
            )
        )


def annotate(processing, task):
    """Rebuild derived links only after current and historical duplicates are classified."""
    ledgers = defaultdict(list)
    bills = defaultdict(list)
    for r in processing.get("records", []):
        r.pop("cleaning", None)
        if not r.get("in_scope") or not dedup.usable(r):
            continue
        if r["material_type"] == "account_balance":
            key = (r.get("period_start"), r.get("period_end"), token(r.get("unit")), *dedup.dimensions(r))
            ledgers[key].append(r)
        elif r["material_type"] == "invoice_detail":
            no = token(r.get("invoice_no"))
            if no:
                bills[
                    (token(r.get("seller_tax_no")), "" if len(no) == 20 else token(r.get("invoice_code")), no)
                ].append(r)
    for rows in ledgers.values():
        codes = {token(r.get("account_code")) for r in rows}
        for row in rows:
            code = token(row.get("account_code"))
            parents = account_parents(code, codes)
            info = row["cleaning"] = dict(parent_code=parents[-1] if parents else None, level=1 + len(parents))
            try:
                standard = account_mapping(code, row.get("account_name"))
                info.update(standard_code=standard, standard_name=CHART[standard])
            except ValueError as error:
                info["mapping_issue"] = str(error)
    for rows in bills.values():
        headers = [r for r in rows if not token(r.get("invoice_line_no"))]
        if not headers:
            if len(rows) > 1 and all(r.get("dedup", {}).get("status") in {"new", "historical_duplicate"} for r in rows):
                for r in rows:
                    r["cleaning"] = {"ticket_id": rows[0]["id"]}
            continue
        if len(headers) == len(rows):
            continue
        try:
            if len(headers) != 1:
                raise ValueError("ambiguous_header")
            ticket(
                [
                    {
                        **r,
                        "grain": "invoice" if r is headers[0] else "line",
                        "invoice": r.get("invoice", {}),
                        "alerts": [],
                    }
                    for r in rows
                ],
                task,
            )
        except (ArithmeticError, TypeError, KeyError, ValueError):
            processing["issues"].append(
                dict(
                    code="invoice_line_conflict",
                    message="发票合计与明细缺少核对依据或不一致，暂不汇总。",
                    source_file_id=headers[0].get("source_file_id"),
                    source_position=headers[0].get("source_position"),
                )
            )
            for r in rows:
                r["cleaning"] = {"blocked": True}
        else:
            for r in rows:
                if r is not headers[0]:
                    r["cleaning"] = {"included_in": headers[0]["id"]}


def eligible(rows, field):
    """Reject unresolved fields. A parent and its children cannot both contribute."""
    for r in rows:
        if (
            r.get("requires_source_review")
            or r.get("ledger_ambiguous")
            or r.get("cleaning", {}).get("blocked")
            or field in (r.get("withheld_fields") or ())
            or (
                field in ("current_debit", "current_credit", "opening_balance", "closing_balance")
                and r.get("cleaning", {}).get("mapping_issue") == "account_name_conflict"
            )
        ):
            raise ValueError("unreviewed_field")
    return [r for r in rows if not r.get("cleaning", {}).get("included_in")]


def rollup(rows, field):
    """Use one level only when the selected parent equals its selected children."""
    groups = defaultdict(dict)
    for r in rows:
        if r.get("material_type") != "account_balance" or not r.get("account_code"):
            continue
        scope = (r.get("period_start"), r.get("period_end"), token(r.get("unit")), *dedup.dimensions(r))
        code = token(r["account_code"])
        if code in groups[scope]:
            raise ValueError("ambiguous_account")
        groups[scope][code] = r
    skip = set()
    with localcontext() as ctx:
        ctx.prec = 100
        for codes in groups.values():
            children = defaultdict(list)
            for code, r in codes.items():
                parents = account_parents(code, codes)
                if parents:
                    children[parents[-1]].append(r)
                    skip.add(r["id"])
            for code, sub in children.items():
                if Decimal(codes[code][field]) != sum(Decimal(r[field]) for r in sub):
                    raise ValueError("incomplete_account_breakdown")
    return [r for r in rows if r["id"] not in skip]
