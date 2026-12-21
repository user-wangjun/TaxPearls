"""Offline field eligibility. Controls come from a separately checked source, never OCR."""

from collections import defaultdict
from decimal import Decimal
from typing import Literal, Annotated
from pydantic import BaseModel, ConfigDict, Field

from source_preview import preview, token, cents, NET_TAX_GROSS, CHART
from src import config, loader
from datetime import date
import re
from src.models import Account
from vat_forms import LAYOUTS

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


Money = Annotated[str, Field(pattern=r"^-?[0-9]{1,16}(?:[.][0-9]{1,2})?$")]


def valid_day(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except (ValueError, TypeError):
        return False


def scope_errors(task):
    # Match core_materials' explicit date and identity checks without importing its AI client.
    errors = {}
    if not 1 <= len(token(task.get("company_name"))) <= 200:
        errors["company_name"] = "invalid_company"
    if not re.fullmatch("[A-Z0-9]{8,20}", token(task.get("tax_no"))):
        errors["tax_no"] = "invalid_tax_no"
    for field in ("start_date", "end_date"):
        if not valid_day(task.get(field)):
            errors[field] = "invalid_date"
    if not errors and task["start_date"] > task["end_date"]:
        errors["end_date"] = "reversed_interval"
    return errors


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Book(Strict):
    exported_codes: list[str]
    debit: Money
    credit: Money
    excludes_inactive: bool = False
    confirmed_inactive: list[str] = []


class Register(Strict):
    # Include voids in the inventory, exclude them from the signed totals.
    tickets: dict[str, Literal["blue", "red", "void"]]
    net: Money
    tax: Money


class Controls(Strict):
    scope: dict[str, str]
    reviewed: list[Digest]
    book: Book | None = None
    registers: dict[Literal["input", "output"], Register] = {}
    required_forms: list[str] = []
    required_cells: list[str] = []
    confirmed_vat_scope: list[Digest] = []
    sales_comparable: bool = False


def decision(value, reasons, ids=(), **meta):
    errors = sorted(set(reasons))
    return {
        "eligible": not errors and value is not None,
        "value": None if errors else value,
        "reasons": errors,
        "source_ids": sorted(set(ids)),
        **meta,
    }


def scope_checks(r, task, confirmed):
    kind = r["material_type"]
    f = r["fields"]
    ctx = r["context"]
    errors = []
    if r["quality"].get("in_scope") is False:
        errors.append("outside_scope")
    start, end = task["start_date"], task["end_date"]
    if kind == "invoice_detail":
        sides = [
            s
            for s in ("seller", "buyer")
            if token(f.get(s + "_tax_no")) == token(task["tax_no"])
        ]
        if len(sides) != 1:
            return errors + ["invoice_entity"], "unknown"
        name = f.get(sides[0] + "_name")
        direction = "input" if sides[0] == "buyer" else "output"
        if f.get("direction") and direction != f["direction"]:
            errors.append("direction")
        day = f.get("issue_date")
        if not valid_day(day):
            errors.append("invalid_date")
        elif not start <= day <= end:
            errors.append("invoice_period")
        if not name:
            errors.append("missing_enterprise_name")
    else:
        direction = kind
        meta = r.get("balance", ctx)
        name = meta.get("company")
        if not meta.get("tax_no") and not confirmed:
            errors.append("missing_tax_no")
        elif meta.get("tax_no") and token(meta["tax_no"]) != token(task["tax_no"]):
            errors.append("tax_no_conflict")
        for key, expected in (("period_start", start), ("period_end", end)):
            if not ctx.get(key) and not confirmed:
                errors.append("missing_period")
            elif ctx.get(key) and ctx[key] != expected:
                errors.append("period_conflict")
    if name and token(name) != token(task["company_name"]):
        errors.append("company_conflict")
    return errors, direction


def printed_book(rows, nodes, totals, sources, errors, require_totals):
    # A trial balance alone does not establish why a code is absent.
    by_file = defaultdict(list)
    for r in rows:
        by_file[r["source"]["file_id"]].append(token(r["fields"].get("account_code")))
    policies = defaultdict(set)
    for fid, codes in by_file.items():
        pages = sources.get(fid, {}).get("checks", [])
        sums = [p["totals"] for p in pages if p.get("totals")]
        for p in pages:
            for k, v in p["printed"].items():
                policies[k].add(tuple(v) if k == "inactive" else v)
        if not sums and not require_totals:
            continue
        if len(sums) != 1 or sorted(codes) != sorted(nodes):
            errors.append("book_inventory_unverified")
            continue
        for side in ("debit", "credit", "cum_dr", "cum_cr"):
            check = sums[0].get(side, {})
            observed = check.get("observed")
            if (
                observed is None
                or observed != check.get("calculated")
                or (
                    side in ("debit", "credit")
                    and observed != totals["current_" + side]
                )
            ):
                errors.append("book_total_mismatch")
    if any(len(values) > 1 for values in policies.values()):
        errors.append("export_policy_conflict")
        return set()
    options = {k: next(iter(v)) for k, v in policies.items()}
    if options.get("range") == "部分" or (
        "count" in options and int(options["count"]) != len(nodes)
    ):
        errors.append("book_inventory_mismatch")
    inactive = set(options.get("inactive", ()))
    if inactive & nodes.keys() or not inactive <= CHART.keys():
        errors.append("inactive_evidence_conflict")
    # Require one self-contained source, not a combination of unrelated headers.
    for fid in by_file:
        header = {
            k: v
            for p in sources.get(fid, {}).get("checks", [])
            for k, v in p["printed"].items()
        }
        if (
            header.get("range") in ("全部", "全部科目")
            and header.get("filter") == "是"
            and header.get("count") == str(len(nodes))
            and header.get("inactive")
        ):
            return inactive
    return set()


def ledger_fields(rows, task, control, errors, sources):
    result = preview({"task": task, "records": rows})
    errors.extend(i["reason"] for i in result["issues"])
    books = result["ledgers"] or []
    nodes = books[0]["accounts"] if len(books) == 1 else {}
    if not nodes:
        errors.append("missing_or_ambiguous_book")
    inactive = set()
    if nodes:
        inactive = printed_book(
            rows, nodes, books[0]["totals"], sources, errors, require_totals=not control
        )
    if control and nodes:
        totals = books[0]["totals"]
        if sorted(control.exported_codes) != sorted(nodes):
            errors.append("book_inventory_mismatch")
        if (cents(control.debit), cents(control.credit)) != (
            cents(totals["current_debit"]),
            cents(totals["current_credit"]),
        ):
            errors.append("book_total_mismatch")
        if control.excludes_inactive:
            inactive.update(control.confirmed_inactive)
            if inactive.intersection(nodes) or not inactive <= CHART.keys():
                errors.append("inactive_evidence_conflict")
    # Missing balances remain unknown. Supply only explicitly verified period movements.
    accounts = [
        Account(
            k,
            v["name"],
            None,
            Decimal(v["current_debit"]),
            Decimal(v["current_credit"]),
            None,
        )
        for k, v in nodes.items()
    ]
    if not errors:
        accounts.extend(
            Account(k, CHART[k], None, Decimal("0.00"), Decimal("0.00"), None)
            for k in inactive
        )
    metrics = loader._build_metrics(accounts, {})
    out = {}
    for name, spec in config.ACCOUNT_MAP.items():
        codes = set(spec["accounts"])
        missing = sorted(codes - nodes.keys() - inactive)
        refs = [i for k in codes & nodes.keys() for i in nodes[k]["source_ids"]]
        out[name] = decision(
            format(metrics[name].value, "f") if name in metrics else None,
            errors + ["missing_account:" + k for k in missing],
            refs,
            zero_movements=sorted(inactive & codes) if not errors else [],
        )
    if not errors:
        errors.extend(
            "incomplete_metric:" + name for name, v in out.items() if not v["eligible"]
        )
    return out


def invoices(rows, task, direction, register, errors, printed, report):
    result = preview({"task": task, "records": rows})
    errors.extend(i["reason"] for i in result["issues"])
    bills = result["invoices"]
    report[direction] = {
        "unique": len(bills),
        "status_verified": sum(not b["status_unconfirmed"] for b in bills),
    }
    if not register and any(b["status_unconfirmed"] for b in bills):
        errors.append("status_unconfirmed")
    if register:
        keys = []
        for bill in bills:
            no = bill["number"]
            key = no if len(no) == 20 else bill["code"] + ":" + no
            keys.append(key)
            status = register.tickets.get(key)
            if status == "void" and not bill["void_status"]:
                errors.append("void_unconfirmed")
            if bill["void"] != (status == "void") or (
                status in ("blue", "red")
                and (cents(bill["amounts"][NET_TAX_GROSS[0]]) < 0) != (status == "red")
            ):
                errors.append("ticket_status_conflict")
        if sorted(keys) != sorted(register.tickets):
            errors.append("ticket_inventory_mismatch")
    totals = (result["invoice_totals"] or {}).get(direction) or dict.fromkeys(
        NET_TAX_GROSS, "0.00"
    )
    if not errors:
        report[direction]["observed_totals"] = totals if bills else None
    summaries = {tuple(p["register"]) for p in printed if "register" in p}
    if summaries:
        expected = (
            direction,
            task["start_date"],
            task["end_date"],
            len(bills),
            totals[NET_TAX_GROSS[0]],
            totals[NET_TAX_GROSS[1]],
        )
        if summaries != {expected} or any(
            p.get("coverage_unconfirmed") for p in printed
        ):
            errors.append("printed_register_mismatch")
    elif not register:
        errors.append("register_unverified")
    if register and (cents(register.net), cents(register.tax)) != tuple(
        cents(totals[k]) for k in NET_TAX_GROSS[:2]
    ):
        errors.append("register_total_mismatch")
    return {
        key: decision(totals[key], errors, [r["id"] for r in rows])
        for key in NET_TAX_GROSS
    }


def vat_fields(rows, task, controls, errors, printed):
    lists = {tuple(p["forms"]) for p in printed if p.get("forms")}
    forms = controls.required_forms if controls else next(iter(lists), None)
    if lists and lists != {tuple(sorted(forms))}:
        errors.append("printed_forms_conflict")
    groups = defaultdict(list)
    for r in rows:
        ctx = r["context"]
        key = ctx.get("form_identity")
        if key not in LAYOUTS:
            errors.append("unknown_form")
            continue
        groups[key].append(r)
    main = set(groups) & {"G", "S"}
    if len(main) != 1:
        errors.append("missing_or_conflicting_main")
    if len({k[0] for k in groups if not k.startswith("R")}) > 1:
        errors.append("mixed_taxpayers")
    if not forms:
        errors.append("required_forms_unverified")
    elif set(forms) != set(groups):
        errors.append("form_inventory_mismatch")
    out = {}
    for form, items in groups.items():
        layout = LAYOUTS[form]
        expected = {str(k) + "|" + c for k, _, c, _ in layout["cells"]} - set(
            layout.get("blocked", [])
        )
        cells = defaultdict(list)
        for r in items:
            ctx = r["context"]
            if (
                ctx.get("form_type") != ("main" if form in main else "supplement")
                or ctx.get("form_name") != layout["title"]
            ):
                errors.append("form_conflict")
            key = str(r["fields"].get("item_key")) + "|" + str(ctx.get("column_scope"))
            # Only fill missing metadata after external verification. Never edit raw records.
            cells[key].append(
                {
                    **r,
                    "context": {
                        **ctx,
                        "tax_no": task["tax_no"],
                        "period_start": task["start_date"],
                        "period_end": task["end_date"],
                    },
                }
            )
        if set(cells) != expected:
            errors.append("incomplete_grid:" + form)
        for key, records in cells.items():
            issues = []
            unit = "份" if records[0]["context"].get("column_scope") == "份数" else "元"
            if any(r["context"].get("unit") != unit for r in records):
                issues.append("unit")
            result = preview({"task": task, "records": records})
            values = result["declaration_cells"] or []
            value = values[0]["value"] if len(values) == 1 else None
            if value is None:
                issues.append(
                    "blank" if len(values) == 1 else "unverified_or_conflicting"
                )
            else:
                try:
                    n = cents(value)
                    if unit == "份" and (n < 0 or n % 100):
                        issues.append("invalid_count")
                except ValueError:
                    issues.append("invalid_value")
            out[form + "|" + key] = decision(
                value, issues, [r["id"] for r in records], unit=unit
            )
    for form in groups:
        if not any(k.startswith(form + "|") and v["eligible"] for k, v in out.items()):
            errors.append("empty_form:" + form)
    if not any(v["eligible"] for v in out.values()):
        errors.append("no_declaration_values")
    if errors:
        for v in out.values():
            v.update(decision(None, errors + v["reasons"], v["source_ids"]))
    else:
        errors.extend(
            "cell_review:" + k
            for k, v in out.items()
            if not v["eligible"] and v["reasons"] != ["blank"]
        )
    if controls:
        errors.extend(
            "required_cell_missing:" + k
            for k in controls.required_cells
            if not out.get(k, {}).get("eligible")
        )
    return out


def assess(data, controls=None):
    task = data["task"]
    result = {
        "preview_only": True,
        "allow_calculation": False,
        "scope_errors": scope_errors(task),
        "complete": False,
        "coverage": {},
        "fields": {},
        "issues": [],
    }
    if controls and controls.scope != task:
        result["scope_errors"]["controls"] = "scope_mismatch"
    if result["scope_errors"]:
        return result
    groups = defaultdict(list)
    errors = defaultdict(list)
    sources = {s["file_id"]: s for s in data["sources"]}
    reviewed = set(controls.reviewed if controls else [])
    represented = set()
    margins = defaultdict(list)
    result["mode"] = "reviewed" if controls else "embedded"
    result["tickets"] = {}
    page_checks = {
        (fid, p["page"]): p for fid, s in sources.items() for p in s.get("checks", [])
    }
    seen = set()
    for r in data["records"]:
        fid = r["source"]["file_id"]
        source = sources.get(fid, {})
        digest = source.get("sha256")
        represented.add(fid)
        confirmed = bool(
            controls
            and r["material_type"] == "vat_declaration"
            and digest in controls.confirmed_vat_scope
        )
        problems, key = scope_checks(r, task, confirmed)
        location = (fid, r["source"].get("page"))
        check = page_checks.get(location)
        if source.get("material_type") != r["material_type"] or (
            digest not in reviewed if controls else not digest or not check
        ):
            problems.append("source_unverified")
        if check:
            if check["conflict"]:
                problems.append("printed_conflict")
            printed = check["printed"]
            if (location, key) not in seen:
                margins[key].append(printed)
                seen.add((location, key))
            if r["material_type"] == "invoice_detail":
                fields = dict(r["fields"])
                for label in ("void_status", "red_letter_status"):
                    if label in printed:
                        if fields.get(label) and fields[label] != printed[label]:
                            problems.append("printed_status_conflict")
                        fields[label] = printed[label]
                r = {**r, "fields": fields}
        if r["quality"].get("review_reasons") and set(
            r["quality"]["review_reasons"]
        ) & {
            "wrong_slot",
            "invalid_input",
            "no_evidence",
            "no_rows",
            "no_accounts",
            "incomplete_grid",
            "mixed_taxpayers",
        }:
            problems.append("structural_review")
        if problems:
            result["issues"].append({"id": r["id"], "reasons": sorted(set(problems))})
        groups[key].append(r)
        errors[key].extend(problems)
    for fid, s in sources.items():
        if fid not in represented:
            result["issues"].append({"file_id": fid, "reasons": ["no_records"]})
            errors[s.get("material_type") or "unknown"].append("no_records")

    def ticket_keys(direction):
        return {
            (
                token(f.get("invoice_code"))
                if len(token(f.get("invoice_no"))) != 20
                else "",
                token(f.get("invoice_no")),
            )
            for r in groups[direction]
            for f in [r["fields"]]
        }

    if ticket_keys("input") & ticket_keys("output"):
        errors["invoice_detail"].append("conflicting_invoice_direction")
    for key in ("account_balance", "input", "output", "vat_declaration"):
        problems = errors[key]
        if key in ("input", "output"):
            problems.extend(errors["invoice_detail"] + errors["unknown"])
            fields = invoices(
                groups[key],
                task,
                key,
                controls and controls.registers.get(key),
                problems,
                margins[key],
                result["tickets"],
            )
        elif key == "account_balance":
            fields = ledger_fields(
                groups[key], task, controls and controls.book, problems, sources
            )
        else:
            fields = vat_fields(groups[key], task, controls, problems, margins[key])
        result["coverage"][key] = sorted(set(problems))
        result["fields"][key] = fields
    result["complete"] = not result["issues"] and not any(result["coverage"].values())
    return result
