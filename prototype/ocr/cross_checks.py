"""Local comparisons over admitted values. Never adjust a source to match another."""

from collections import defaultdict
from itertools import combinations

from finance import fmt
from pages import RULES
from source_preview import cents
from src import vat_reconciliation as vat
from src.periods import parse_period
from src.input_errors import InputError


def route(reason):
    code = reason.split(":")[0]
    if code in {
        "company_conflict",
        "tax_no_conflict",
        "ledger_entity",
        "invoice_entity",
        "invoice_period",
        "period_conflict",
        "ledger_period",
        "outside_scope",
        "direction",
        "mixed_taxpayers",
        "wrong_slot",
        "scope_mismatch",
    }:
        return "reject_scope"
    if (
        code.startswith("missing")
        or code.endswith("_unverified")
        or code
        in {
            "no_records",
            "form_inventory_mismatch",
            "incomplete_metric",
            "incomplete_grid",
            "status_unconfirmed",
            "required_cell_missing",
            "ticket_inventory_mismatch",
            "book_inventory_mismatch",
            "no_declaration_values",
        }
    ):
        return "request_evidence"
    return "review_source"


def monthly(task):
    try:
        return (
            parse_period(task["start_date"] + "至" + task["end_date"], "期间").group
            == "month"
        )
    except (InputError, ValueError):
        return False


def reconcile(data, ready, controls=None):
    report = {
        "preview_only": True,
        "allow_calculation": False,
        "checks": [],
        "actions": [],
    }
    actions = defaultdict(set)

    def action(kind, area, reason, ids=()):
        actions[kind, area, reason].update(ids)

    for key, reason in ready["scope_errors"].items():
        action("reject_scope", key, reason)
    for area, reasons in ready["coverage"].items():
        for reason in reasons:
            action(route(reason), area, reason)
    for issue in ready["issues"]:
        for reason in issue["reasons"]:
            action(
                route(reason),
                "source",
                reason,
                [issue.get("id") or "file:" + issue["file_id"]],
            )
    for r in data["records"]:
        for key in r["quality"].get("withheld_fields", []):
            cell = r["source"].get("fields", {}).get(key, {})
            retry = cell.get("second_read")
            action(
                "ocr_review"
                if retry or cell.get("origin") in {"digits", "ch", "retry", "ocr"}
                else "review_source",
                r["material_type"],
                key,
                [r["id"]],
            )

    fields = ready["fields"]

    def fact(area, *keys):
        parts = [fields.get(area, {}).get(k) for k in keys]
        reasons = set()
        ids = set()
        total = 0
        for k, v in zip(keys, parts):
            if not v:
                reasons.add("absent:" + k)
                continue
            ids.update(v["source_ids"])
            if not v["eligible"] or v["value"] is None or v.get("unit", "元") != "元":
                reasons.update(v["reasons"] or ["unverified:" + k])
            else:
                total += cents(v["value"])
        return {
            "state": "unknown" if reasons else "known",
            "value": None if reasons else fmt(total),
            "keys": list(keys),
            "source_ids": sorted(ids),
            "reasons": sorted(reasons),
        }

    def main(row):
        # Do not mix year-to-date values or silently fill blank refund columns.
        return fact(
            "vat_declaration",
            *(f"G|{row}|{column}本月数" for column in ("一般项目", "即征即退")),
        )

    def check(metric, left_name, left, right_name, right, basis):
        item = {
            "metric": metric,
            "left": left_name,
            "right": right_name,
            "basis": basis,
            "difference": None,
        }
        report["checks"].append(item)
        if left["state"] != "known" or right["state"] != "known":
            item["status"] = "insufficient"
            for name, part in ((left_name, left), (right_name, right)):
                if part["state"] == "unknown" and any(
                    reason == "blank" or reason.startswith("absent:")
                    for reason in part["reasons"]
                ):
                    action(
                        "request_evidence",
                        metric,
                        name + "_incomplete",
                        part["source_ids"],
                    )
            return
        if basis == "unconfirmed":
            item["status"] = "not_comparable"
            action("confirm_basis", metric, "sales_scope")
            return
        if metric == "sales" and left_name == "output" and right_name == "return":
            proof = vat.assess(
                {vat.INVOICE: left, vat.DECLARATION: right}, {"comparable": True}
            )
            item["trace"] = proof["calculation_trace"]
            diff = cents(proof["amount"])
        else:
            diff = cents(left["value"]) - cents(right["value"])
        item["difference"] = fmt(diff)
        item["status"] = "equal" if not diff else "different"
        if diff:
            kind = "review_source" if basis == "formula" else "explain_difference"
            if basis == "confirmed" and diff > 0:
                kind = "risk_review"
            action(
                kind,
                metric,
                left_name + "-" + right_name,
                left["source_ids"] + right["source_ids"],
            )

    report["facts"] = {}
    if not ready["scope_errors"]:
        month = monthly(data["task"])
        for metric, book, direction, key, row in (
            ("sales", "营业收入", "output", "amount_excluding_tax", 1),
            ("output_tax", "账面.销项税额", "output", "tax_amount", 11),
            ("input_tax", "账面.进项税额", "input", "tax_amount", 12),
        ):
            facts = {
                "ledger": fact("account_balance", book),
                direction: fact(direction, key),
            }
            if month:
                facts["return"] = main(row)
            report["facts"][metric] = facts
            for (a, x), (b, y) in combinations(facts.items(), 2):
                basis = "reference"
                if metric == "sales" and a == "output" and b == "return":
                    basis = (
                        "confirmed"
                        if controls and controls.sales_comparable
                        else "unconfirmed"
                    )
                check(metric, a, x, b, y, basis)
        if month:
            for metric, row, terms in (
                ("deduction", 12, None),
                ("payable", 19, RULES["G"][19]),
            ):
                if terms:
                    keys = [f"G|{abs(n)}|一般项目本月数" for n in terms]
                    left = fact("vat_declaration", *keys)
                    if left["state"] == "known":
                        left["value"] = fmt(
                            sum(
                                (1 if n > 0 else -1)
                                * cents(fields["vat_declaration"][k]["value"])
                                for n, k in zip(terms, keys, strict=True)
                            )
                        )
                    left["operation"] = "subtract"
                    right = fact("vat_declaration", "G|19|一般项目本月数")
                    name = "output_minus_actual_deduction"
                else:
                    left = main(row)
                    right = fact("vat_declaration", "G2|12|税额")
                    name = "return"
                other = "declared" if terms else "supplement"
                report["facts"][metric] = {name: left, other: right}
                check(metric, name, left, other, right, "formula")
        else:
            action("confirm_basis", "vat_declaration", "monthly_layout_only")
    report["actions"] = [
        {"route": kind, "area": area, "reason": reason, "source_ids": sorted(ids)}
        for (kind, area, reason), ids in sorted(actions.items())
    ]
    report["status"] = (
        "review"
        if actions or any(c["status"] != "equal" for c in report["checks"])
        else "aligned"
    )
    return report
