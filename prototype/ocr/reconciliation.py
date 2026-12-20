"""Amount-only consistency checks. No inferred value is inserted into OCR output."""

from decimal import Decimal


def check(lines, kind=None, expected=None, directions=None):
    groups = {}
    if not lines:
        return {
            "status": "incomplete" if expected else "unavailable",
            "checks": [],
            "missing": list(expected or []),
        }
    if all("row" in l and "column" in l for l in lines):
        for l in lines:
            row = groups.setdefault(l["row"], {})
            if l["column"] in row:
                return {"status": "conflict", "checks": [], "reason": "duplicate_cell"}
            row[l["column"]] = l["amount"]
        if not kind:
            kind = "invoice" if isinstance(lines[0]["column"], str) else "ledger"
    else:
        # Infer only complete, ordered rows in a known layout.
        clusters = []
        for line in sorted(lines, key=lambda l: sum(p[1] for p in l["box_pt"])):
            x, y = [sum(v) / 4 for v in zip(*line["box_pt"])]
            if not clusters or y - clusters[-1][0] > 5:
                clusters.append((y, []))
            clusters[-1][1].append((x, line))
        lengths = [len(c) for _, c in clusters]
        if len(lengths) >= 3 and lengths[-2:] == [2, 1] and set(lengths[:-2]) == {3}:
            kind = "invoice"
        elif len(lengths) > 1 and set(lengths) == {7}:
            kind = "ledger"
        else:
            return {"status": "unavailable", "checks": []}
        for i, (_, c) in enumerate(clusters, 1):
            keys = (
                [4, 5, 6, 7, 8, 9, 11]
                if kind == "ledger"
                else {
                    3: ["price", "amount", "tax"],
                    2: ["sum_amount", "sum_tax"],
                    1: ["total"],
                }[len(c)]
            )
            groups[i] = {}
            for k, (_, item) in zip(
                keys, sorted(c, key=lambda pair: pair[0]), strict=True
            ):
                groups[i][k] = item["amount"]
                item.update(row=i, column=k)
    rows = {
        i: {k: Decimal(v.replace(",", "")) for k, v in cols.items()}
        for i, cols in groups.items()
    }
    checks = []

    def record(label, row, residual):
        checks.append(
            {
                "rule": label,
                "row": row,
                "difference": str(residual),
                "ok": residual == 0,
            }
        )

    if kind == "invoice":
        detail = [r for r in rows.values() if "amount" in r or "tax" in r]
        summary = next((r for r in rows.values() if "sum_amount" in r), {})
        total = next((r for r in rows.values() if "total" in r), {})
        if (
            detail
            and all("amount" in r and "tax" in r for r in detail)
            and "sum_amount" in summary
            and "sum_tax" in summary
            and "total" in total
        ):
            for k in ("amount", "tax"):
                record(
                    "sum_" + k, None, sum(r[k] for r in detail) - summary["sum_" + k]
                )
            record(
                "gross",
                None,
                summary["sum_amount"] + summary["sum_tax"] - total["total"],
            )
    else:
        for i, r in rows.items():
            if kind == "split":
                if {5, 6} <= r.keys() and (3 in r or 4 in r) and (7 in r or 8 in r):
                    record(
                        "debit_credit",
                        i,
                        r.get(3, 0)
                        - r.get(4, 0)
                        + r[5]
                        - r[6]
                        - r.get(7, 0)
                        + r.get(8, 0),
                    )
            elif (
                not expected
                and i == max(rows)
                and len(rows) > 1
                and set(r) == {6, 7, 8, 9}
            ):
                record("period_totals", i, r[6] - r[7])
                record("cumulative_totals", i, r[8] - r[9])
            elif {5, 6, 7, 11} <= r.keys():
                pair = (directions or {}).get(i, {})
                start, end = [
                    pair.get(k, {}).get("label") for k in ("opening", "closing")
                ]
                signs = {"借": 1, "贷": -1, "平": 0}
                # Only the absolute annual opening balance is printed in this layout.
                if end in signs and {4, 8, 9} <= r.keys() and r[4] >= 0:
                    record(
                        "year_magnitude",
                        i,
                        abs(signs[end] * r[11] - r[8] + r[9]) - r[4],
                    )
                    checks[-1]["annual_direction"] = "not_observed"
                if start in signs and end in signs:
                    if start == "平":
                        record("flat_opening", i, r[5])
                    if end == "平":
                        record("flat_closing", i, r[11])
                    record(
                        "signed_balance",
                        i,
                        signs[start] * r[5] + r[6] - r[7] - signs[end] * r[11],
                    )
                    continue
                # Unknown direction only supports a feasibility test.
                options = [
                    s * r[5] + r[6] - r[7] - t * r[11]
                    for s in ([signs[start]] if start in signs else (1, -1))
                    for t in ([signs[end]] if end in signs else (1, -1))
                ]
                record("possible_balance", i, min(options, key=abs))
    missing = sorted(set(expected or []) - {(i, k) for i, r in rows.items() for k in r})
    status = (
        "conflict"
        if any(not c["ok"] for c in checks)
        else "incomplete"
        if missing
        or not checks
        or (kind != "invoice" and len({c["row"] for c in checks}) != len(rows))
        else "conditional"
        if kind == "ledger" and any(c["rule"] == "possible_balance" for c in checks)
        else "consistent"
    )
    return {"kind": kind, "status": status, "checks": checks, "missing": missing}
