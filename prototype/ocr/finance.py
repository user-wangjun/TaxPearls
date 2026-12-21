"""Offline checks on normalized OCR cells. All equation coefficients are signed units."""

if __package__:
    from .money_format import money
else:
    from money_format import money


def fen(value):
    return None if value is None else int(value.replace(".", ""))


def fmt(n):
    return f"{'-' if n < 0 else ''}{abs(n) // 100}.{abs(n) % 100:02}"


def equations(fields, profile):
    rows = sorted({int(k.split(".")[0]) for k in fields if "." in k})
    if not rows:
        return
    if profile in ("vat", "service"):
        for col in ("net", "tax"):
            yield col, {**{f"{n}.{col}": 1 for n in rows}, "sum_" + col: -1}
        yield "gross", {"sum_net": 1, "sum_tax": 1, "gross": -1}
        return
    prev = "opening"
    for n in rows:
        p = f"{n}."

        def get(key, p=p):
            return fields.get(p + key, {}).get("value")

        if profile in ("signed", "statement"):
            if profile == "signed":
                amount = {p + "amount": 1}
            else:
                amount = {
                    p + k: s
                    for k, s in [("income", 1), ("expense", -1)]
                    if p + k in fields
                }
            if len(amount) == 1:
                yield p + "balance", {prev: 1, **amount, p + "balance": -1}
            prev = p + "balance"
        elif get("code") == "合计":
            yield p + "totals", {p + "debit": 1, p + "credit": -1}
            if profile == "ledger":
                yield p + "cumulative", {p + "cum_dr": 1, p + "cum_cr": -1}
        else:
            terms = {p + "debit": 1, p + "credit": -1}
            if profile == "ledger":
                signs = {"借": 1, "贷": -1, "平": 0}
                if get("end") in signs:
                    yield (
                        p + "year",
                        {
                            p + "closing": signs[get("end")],
                            p + "cum_dr": -1,
                            p + "cum_cr": 1,
                            p + "year": -1,
                        },
                    )
                if get("start") not in signs or get("end") not in signs:
                    continue
                terms[p + "opening"] = signs[get("start")]
                terms[p + "closing"] = -signs[get("end")]
            else:
                for key, sign in [
                    ("open_dr", 1),
                    ("open_cr", -1),
                    ("close_dr", -1),
                    ("close_cr", 1),
                ]:
                    if p + key in fields:
                        terms[p + key] = sign
                if len(terms) != 4:
                    continue
            yield p + "balance", terms


def residual(label, terms, values):
    target = next(reversed(terms))
    diff = sum(terms[k] * v for k, v in values.items() if v is not None and k != target)
    if label.endswith(".year"):
        diff = abs(diff)
    return diff + terms[target] * (values[target] or 0)


def inspect(fields, profile):
    checks = {}
    for label, terms in equations(fields, profile):
        values = {k: fen(fields.get(k, {}).get("value")) for k in terms}
        missing = [k for k, v in values.items() if v is None]
        diff = residual(label, terms, values)
        target = list(terms)[-1]
        row = {"missing": missing, "difference": None if missing else fmt(diff)}
        if terms[target] == -1 and not (set(missing) - {target}):
            row.update(
                calculated=fmt(diff + (values[target] or 0)),
                observed=fields.get(target, {}).get("value"),
            )
        if (
            len(missing) == 1
            and terms[missing[0]]
            and (not label.endswith(".year") or missing[0] == target)
        ):
            row["suggestion"] = {missing[0]: fmt(-diff * terms[missing[0]])}
        checks[label] = row
    return checks


def reconcile(fields, profile, reread):
    rules = dict(equations(fields, profile))
    before = inspect(fields, profile)
    bad = {name for name, c in before.items() if c["difference"] != "0.00"}
    ids = sorted(
        {k for name in bad for k in rules[name] if k in fields},
        key=lambda k: (fields[k]["value"] is not None, fields[k]["confidence"], k),
    )[:24]
    options = {}
    for k, extra in zip(ids, reread(ids) if ids else [], strict=True):
        cell = fields[k]
        choices = {}
        for item in [cell, cell.get("alternative", {}), *extra]:
            raw = item.get("text", "")
            value = money(raw, repair=True)
            if value and item.get("confidence", 0) >= 0.80 and value != cell["value"]:
                choices[value] = {
                    "text": raw,
                    "value": value,
                    "confidence": item["confidence"],
                }
        if cell["value"] is None:
            expected = {
                c["suggestion"][k]
                for c in before.values()
                if k in c.get("suggestion", {})
            }
            if len(expected) == 1 and expected.issubset(choices.keys()):
                choices = {v: choices[v] for v in expected}
        if cell["value"] is None and len(choices) == 1:
            options[k] = next(iter(choices.values()))
        elif cell["value"] is not None:
            options[k] = choices
    # Try unambiguous missing values together. Never insert a computed residual.
    trial = dict(fields)
    for k, opt in options.items():
        if fields[k]["value"] is None:
            trial[k] = opt
    accepted = {}
    for name in sorted(bad):
        terms = rules[name]
        if any(trial.get(k, {}).get("value") is None for k in terms):
            continue
        values = {k: fen(trial[k]["value"]) for k in terms}
        if residual(name, terms, values):
            fixes = []
            for k, s in terms.items():
                if s and k in options and fields[k]["value"] is not None:
                    for value, opt in options[k].items():
                        if not residual(name, terms, {**values, k: fen(value)}):
                            fixes.append((k, opt))
            if len(fixes) != 1:
                continue
            k, opt = fixes[0]
            trial[k] = opt
        for k, s in terms.items():
            if s and trial[k] is not fields[k]:
                accepted[k] = trial[k]
    # A change must satisfy every linked equation, including previously passing checks.
    while accepted:
        checks = inspect({**fields, **accepted}, profile)
        reject = {
            k
            for name, terms in rules.items()
            if checks[name]["difference"] != "0.00"
            for k in terms
            if terms[k] and k in accepted
        }
        if not reject:
            break
        for k in reject:
            del accepted[k]
    for k, opt in accepted.items():
        cell = fields[k]
        cell["before_finance"] = {
            a: cell[a] for a in ("value", "text", "confidence", "source")
        }
        cell.update(opt, source="reconciled")
    return {
        "checks": inspect(fields, profile),
        "corrected": sorted(accepted),
        "before": {k: before[k] for k in sorted(bad)},
    }


def account_parents(code, codes):
    """Return reported ancestors, respecting separators in segmented codes."""
    return [
        code[:i]
        for i in range(1, len(code))
        if code[:i] in codes and (code[i] in ".-" or code[: i + 1].isdigit())
    ]


def ledger_sum(pages):
    """Compare top-level accounts once per complete document, never sum parent plus child."""
    if not pages or any(d.get("profile") != "ledger" for d in pages):
        return
    rows = []
    for page in pages:
        f = page["fields"]
        for n in sorted({int(k.split(".")[0]) for k in f if "." in k}):
            rows.append(
                {
                    k.split(".")[1]: v["value"]
                    for k, v in f.items()
                    if k.startswith(f"{n}.")
                }
            )
    if not any(r.get("code") == "合计" for r in rows):
        return
    last = pages[-1]
    codes = [r.get("code") for r in rows[:-1]]
    if (
        rows[-1].get("code") != "合计"
        or not codes
        or len(set(codes)) != len(codes)
        or any(not c or not c.isdigit() for c in codes)
        or any(
            len({p["fields"].get(k, {}).get("value") for p in pages}) != 1
            for k in ("company", "tax_id", "period")
        )
    ):
        last["alerts"].append("ledger_scope")
        return
    parents = set(codes)
    roots = [r for r in rows[:-1] if not account_parents(r["code"], parents)]
    checks = last.setdefault("finance", {})["document_sum"] = {}
    for key in ("debit", "credit", "cum_dr", "cum_cr"):
        values = [fen(r.get(key)) for r in roots]
        actual = rows[-1].get(key)
        total = fmt(sum(values)) if None not in values else None
        checks[key] = {"accounts": len(roots), "calculated": total, "observed": actual}
        if total is None or total != actual:
            last["alerts"].append("sum:" + key)
