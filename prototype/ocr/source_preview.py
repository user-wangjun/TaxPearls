"""Diagnostic projection only. Never edits review state or grants calculation rights."""

from collections import defaultdict
from decimal import Decimal
import re

from cleaning import amount
from finance import fen, fmt, account_parents
from src import config, core_dedup as dedup, loader
from src.models import Account

token = dedup.token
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
MOVES = ("current_debit", "current_credit")


def cents(value):
    text, state = amount(value, "元")
    if state != "present":
        raise ValueError("missing_or_invalid_amount")
    return fen(text)


def shadow(r):
    # Only the identity and comparison payload is sent to the pure classifier.
    # The original quality flags stay on the candidate, never in the formal index.
    return {
        **r["fields"],
        **r["context"],
        "id": r["id"],
        "material_type": r["material_type"],
        "source_file_id": r["source"]["file_id"],
        "value_states": r["quality"]["field_states"],
    }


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


def signed(row, side):
    direction = row.get(
        "opening_direction" if side == "opening" else "balance_direction"
    )
    v = row.get(side + "_balance")
    if v is not None:
        n = cents(v)
        if direction == "平" and not n:
            return 0
        if direction not in ("借", "贷"):
            raise ValueError("missing_direction")
        return n if direction == "借" else -n
    dr, cr = [row.get(side + "_balance_" + s) for s in ("debit", "credit")]
    if dr is None and cr is None:
        raise ValueError("missing_balance")
    return (cents(dr) if dr is not None else 0) - (cents(cr) if cr is not None else 0)


def hierarchy(rows):
    by_code = {r["account_code"]: r for r in rows}
    nodes = {}
    children = defaultdict(list)
    values = {}
    for code in sorted(by_code):
        r = by_code[code]
        if not re.fullmatch(r"[0-9]{4}(?:[0-9]{2}|[.-][0-9]+)*", code):
            raise ValueError("unknown_chart_structure")
        parents = account_parents(code, by_code)
        parent = parents[-1] if parents else None
        if not parent and len(code) > 4:
            raise ValueError("missing_parent")
        standard = account_mapping(code, r.get("account_name"))
        children[parent].append(code)
        nodes[code] = {
            "name": r["account_name"],
            "current_debit": r["current_debit"],
            "current_credit": r["current_credit"],
            "parent": parent,
            "level": 1 + len(parents),
            "standard_code": standard,
            "standard_name": CHART[standard],
            "source_ids": r["sources"],
        }
        opening, closing = signed(r, "opening"), signed(r, "closing")
        dr, cr = [cents(r[k]) for k in MOVES]
        if opening + dr - cr != closing:
            raise ValueError("row_imbalance")
        values[code] = (opening, dr, cr, closing)
    for code, node in nodes.items():
        sub = children[code]
        node["is_leaf"] = not sub
        node["children"] = sub
        node["counted"] = not sub
        if sub and tuple(map(sum, zip(*(values[k] for k in sub)))) != values[code]:
            raise ValueError("incomplete_children_or_direct_posting")
    leaves = [v for k, v in values.items() if nodes[k]["is_leaf"]]
    totals = {}
    for i, label in ((0, "opening"), (3, "closing")):
        totals[label + "_debit"] = fmt(sum(max(v[i], 0) for v in leaves))
        totals[label + "_credit"] = fmt(sum(max(-v[i], 0) for v in leaves))
    for i, key in enumerate(MOVES, 1):
        totals[key] = fmt(sum(v[i] for v in leaves))
    for prefix in ("opening", "current", "closing"):
        if totals[prefix + "_debit"] != totals[prefix + "_credit"]:
            raise ValueError("unbalanced_scope")
    accounts = [
        Account(k, nodes[k]["name"], *(Decimal(fmt(x)) for x in v))
        for k, v in values.items()
    ]
    metrics = loader._build_metrics(accounts, {})
    return {
        "accounts": nodes,
        "totals": totals,
        "metrics": {
            name: {
                "value": format(metrics[name].value, "f") if name in metrics else None,
                "missing": sorted(set(spec["accounts"]) - by_code.keys()),
                "side": spec["side"],
            }
            for name, spec in config.ACCOUNT_MAP.items()
        },
    }


def ledger(rows, task):
    company = token(task.get("company_name"))
    tax = token(task.get("tax_no"))
    named = set()
    by_file = defaultdict(set)
    for r in rows:
        if (
            not tax
            or token(r.get("tax_no")) != tax
            or (company and r.get("company") and token(r["company"]) != company)
        ):
            raise ValueError("ledger_entity")
        if (r.get("period_start"), r.get("period_end")) != (
            task.get("start_date"),
            task.get("end_date"),
        ):
            raise ValueError("ledger_period")
        if r.get("unit") != "元" or token(r.get("currency")) not in (
            "",
            "CNY",
            "RMB",
            "人民币",
        ):
            raise ValueError("ledger_unit")
        if any(tag.startswith("sum:") or tag == "ledger_scope" for tag in r["alerts"]):
            raise ValueError("ledger_totals")
        code = r["account_code"] = token(r.get("account_code"))
        if len(code) > 64:
            raise ValueError("code_length")
        raw_name = token(r.get("account_name"))
        r["account_name"] = ALIASES.get(raw_name, raw_name)
        lid = r["ledger_id"] = token(r.get("ledger_id"))
        if lid:
            named.add(lid)
        by_file[r["source_file_id"]].add(
            (code, *(token(r.get(k)) for k in dedup.DIMENSIONS[1:]))
        )
    # Never infer that two named ledgers are one. Blank identifiers may match
    # just one named ledger only when its complete scope and all values match.
    if named and any(not r["ledger_id"] for r in rows):
        if len(named) != 1 or len({frozenset(x) for x in by_file.values()}) != 1:
            raise ValueError("ambiguous_ledger")
        for r in rows:
            r["ledger_id"] = next(iter(named))
    elif not named and len({frozenset(x) for x in by_file.values()}) > 1:
        raise ValueError("ambiguous_ledger")
    _, issues = dedup.classify(rows, task)
    if issues:
        raise ValueError("ledger_version_conflict")
    groups = defaultdict(list)
    kept = {}
    for r in rows:
        if not r.get("dedup"):
            raise ValueError("ledger_identity")
        key = r["dedup"]["record_key"]
        if key in kept:
            base = kept[key]
            if any(
                base.get(k) != r.get(k)
                for k in (
                    "opening_direction",
                    "year_opening",
                    "ytd_debit",
                    "ytd_credit",
                )
            ):
                raise ValueError("ledger_extension_conflict")
            base["sources"].append(r["id"])
        else:
            kept[key] = r
            r["sources"] = [r["id"]]
            groups[tuple(token(r.get(k)) for k in dedup.DIMENSIONS)].append(r)
    return [
        {"dimensions": dict(zip(dedup.DIMENSIONS, dimensions)), **hierarchy(group)}
        for dimensions, group in sorted(groups.items())
    ]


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
        if any(
            token(row.get(k)) != token(r.get(k))
            for k in ("buyer_tax_no", "seller_tax_no", "issue_date")
        ):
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
    void = next(
        (token(row["void_status"]) for row in rows if row.get("void_status")), ""
    )
    red = next(
        (
            token(row["red_letter_status"])
            for row in rows
            if row.get("red_letter_status")
        ),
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
    if (
        items
        and tuple(
            sum(fen(item["amounts"][i]) for item in items.values()) for i in range(3)
        )
        != total
    ):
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


def declaration_cells(rows, task):
    for row in rows:
        if (
            not row.get("tax_no")
            or token(row["tax_no"]) != token(task.get("tax_no"))
            or (row.get("period_start"), row.get("period_end"))
            != (task.get("start_date"), task.get("end_date"))
        ):
            raise ValueError("declaration_scope_unconfirmed")
    _, issues = dedup.classify(rows, task)
    if issues:
        raise ValueError("declaration_conflict")
    cells = {}
    for row in rows:
        if not row.get("dedup"):
            raise ValueError("declaration_identity")
        cell = cells.setdefault(
            row["dedup"]["record_key"],
            {"source_ids": [], "value": row.get("declared_value")},
        )
        cell["source_ids"].append(row["id"])
    return list(cells.values())


def preview(data):
    task = data["task"]
    books = []
    bills = defaultdict(list)
    issues = []
    declarations = []
    represented = {x["source"]["file_id"] for x in data["records"]}
    missing = [x for x in data.get("sources", []) if x["file_id"] not in represented]
    for x in missing:
        issues.append({"reason": "source_without_records", "file_id": x["file_id"]})
    for rec in data["records"]:
        kind = rec["material_type"]
        if kind not in dedup.FIELDS:
            continue
        row = shadow(rec)
        row["alerts"] = rec["quality"].get("review_reasons", [])
        row["blocked"] = bool(
            rec["quality"].get("withheld_fields")
            or rec["quality"].get("in_scope") is False
        )
        if kind == "vat_declaration":
            declarations.append(row)
        elif kind == "account_balance":
            books.append({**row, **rec.get("balance", {})})
        else:
            no = token(row.get("invoice_no"))
            bills[("" if len(no) == 20 else token(row.get("invoice_code")), no)].append(
                {**row, "invoice": rec.get("invoice", {})}
            )

    def evaluate(rows, compute):
        try:
            if any(x["blocked"] for x in rows):
                raise ValueError("withheld_or_outside")
            return compute(rows, task)
        except (ValueError, KeyError, ArithmeticError, TypeError) as error:
            issues.append({"reason": str(error), "sources": [x["id"] for x in rows]})

    scopes = evaluate(books, ledger) if books else []
    cells = evaluate(declarations, declaration_cells) if declarations else []
    missing_types = {s.get("material_type") for s in missing}
    if "account_balance" in missing_types or None in missing_types:
        scopes = None
    if "vat_declaration" in missing_types or None in missing_types:
        cells = None
    invoices = [v for group in bills.values() if (v := evaluate(group, ticket))]
    totals = {}
    if len(invoices) == len(bills) and not missing_types.intersection(
        {"invoice_detail", None}
    ):
        for direction in ("input", "output"):
            valid = [
                i for i in invoices if i["direction"] == direction and not i["void"]
            ]
            if valid:
                totals[direction] = {
                    "count": len(valid),
                    **{
                        k: fmt(sum(fen(i["amounts"][k]) for i in valid))
                        for k in NET_TAX_GROSS
                    },
                }
    return {
        "preview_only": True,
        "source_review_required": True,
        "allow_calculation": False,
        "ledgers": scopes,
        "declaration_cells": cells,
        "invoices": invoices,
        "invoice_totals": totals or None,
        "issues": issues,
    }
