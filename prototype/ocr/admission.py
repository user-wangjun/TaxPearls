"""Offline screening only. Never certify a complete filing package."""

import sys


def offline(event, args):
    if event in {
        "socket.connect",
        "socket.getaddrinfo",
        "socket.sendto",
        "subprocess.Popen",
        "os.system",
    }:
        raise PermissionError("local cleaning only")


if __name__ == "__main__":
    sys.addaudithook(offline)

import argparse
import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import cv2

from auto_fields import Automatic, clean
from finance import ledger_sum
from main import engine, pdf
from materials import export
from source_preview import preview
from readiness import assess, Controls
from cross_checks import reconcile
from local_inputs import pdf_page, workbook
from schema import page


def review(batch, company="", tax_id="", start="", end=""):
    known = {}
    seen = set()
    results = []
    if start and end and date.fromisoformat(start) > date.fromisoformat(end):
        raise ValueError("invalid interval")
    batch = list(batch)
    forms = [
        d
        for _, slot, items in batch
        if slot in (None, "declaration")
        and all(p["kind"] == "declaration" for p in items)
        for d in items
        if d.get("profile")
    ]
    mains = {
        p["profile"]
        for p in forms
        if p["profile"] in ("S", "G")
        and any(
            c["value"] is not None and not c.get("blocked")
            for c in p["fields"].values()
        )
    }
    for name, slot, pages in batch:
        reasons = set()
        kinds = {d["kind"] for d in pages}
        if len(kinds) != 1:
            reasons.add("mixed_or_empty")
        kind = next(iter(kinds)) if len(kinds) == 1 else "unknown"
        if slot and kind != slot:
            reasons.add("wrong_slot")
        if kind == "unknown":
            reasons.add("unsupported")
        if kind == "bank":
            reasons.add("supplement_only")
        if not all((company, tax_id, start, end)):
            reasons.add("missing_context")
        result = {"file": name, "kind": kind, "reasons": reasons, "directions": set()}
        results.append(result)
        accounts = set()
        for d in pages:
            reasons.update(d["alerts"])
            v = {k: item["value"] for k, item in d["fields"].items()}
            if not v:
                reasons.add("no_evidence")
                continue
            digest = hashlib.sha256(
                json.dumps([kind, d.get("profile"), v], sort_keys=True).encode()
            ).hexdigest()
            keys = [("page", digest)]
            if d["kind"] == "invoice" and v.get("number"):
                keys.append(("invoice", v["number"]))
            for key in keys:
                previous = known.setdefault(key, (digest, reasons))
                if key in seen:
                    problem = (
                        "duplicate" if previous[0] == digest else "number_conflict"
                    )
                    previous[1].add(problem)
                    reasons.add(problem)
                seen.add(key)
            if d["kind"] == "declaration":
                if not any(
                    item["value"] is not None and not item.get("blocked")
                    for item in d["fields"].values()
                ):
                    reasons.add("no_evidence")
                continue
            rows = {k.split(".")[0] for k in v if "." in k}
            if not rows and d["profile"] != "invoice_summary":
                reasons.add("no_rows")
            try:
                if d["kind"] == "invoice":
                    sides = [
                        s
                        for s in ("buyer", "seller")
                        if company
                        and tax_id
                        and v.get(s) == clean(company)
                        and v.get(s + "_id") == tax_id.upper()
                    ]
                    if not all(
                        v.get(k) for k in ("buyer", "seller", "buyer_id", "seller_id")
                    ):
                        reasons.add("missing_parties")
                    elif not company or not tax_id:
                        reasons.add("missing_context")
                    elif len(sides) != 1:
                        reasons.add("entity_mismatch")
                    else:
                        result["directions"].add(
                            "purchase" if sides[0] == "buyer" else "sale"
                        )
                    if start and end and not start <= v["date"] <= end:
                        reasons.add("date_outside")
                    for n in rows:

                        def val(key, v=v, n=n):
                            return Decimal(v[n + "." + key])

                        qty, price = v.get(n + ".qty"), v.get(n + ".price")
                        if (qty is None) != (price is None):
                            reasons.add("incomplete_price")
                        if (
                            qty is not None
                            and price is not None
                            and abs(val("qty") * val("price") - val("net"))
                            > Decimal(".01")
                        ) or (
                            v.get(n + ".rate")
                            not in ("免税", "不征税", "零税率", "***")
                            and abs(val("net") * val("rate") - val("tax"))
                            > Decimal(".01")
                        ):
                            reasons.add("line_math")
                elif d["kind"] == "balance":
                    if not v.get("tax_id") or not v.get("company"):
                        reasons.add("missing_identity")
                    if (
                        company
                        and v.get("company")
                        and v.get("company") != clean(company)
                        or tax_id
                        and v.get("tax_id")
                        and v["tax_id"] != tax_id.upper()
                    ):
                        reasons.add("entity_mismatch")
                    if start and end and v["period"] != start + "至" + end:
                        reasons.add("period_unconfirmed")
                    if not any(
                        v.get(n + ".name") and v.get(n + ".code") != "合计"
                        for n in rows
                    ):
                        reasons.add("no_accounts")
                elif d["kind"] == "bank":
                    accounts.add(v["account"])
                    if (
                        start
                        and end
                        and any(not start <= v[n + ".date"] <= end for n in rows)
                    ):
                        reasons.add("date_outside")
            except (KeyError, ArithmeticError, TypeError):
                reasons.add("invalid_values")
        if kind == "declaration":
            families = {
                p["profile"][0]
                for p in pages
                if p.get("profile") and p["profile"] != "R"
            }
            if len(families | mains) > 1:
                reasons.add("mixed_taxpayers")
            if not mains or families - mains:
                reasons.add("missing_main")
        if len(accounts) > 1:
            reasons.add("mixed_accounts")
    for result in results:
        result["directions"] = sorted(result["directions"])
        result["reasons"] = sorted(result["reasons"])
        result["status"] = "hold" if result["reasons"] else "candidate"
    return {
        "files": results,
        "complete": False,
        "policy": "Local screening only. Verify declaration, full ledgers and both invoice lists separately.",
    }


def scan(t, path):
    try:
        if path.stat().st_size > 50 * 1024**2:
            raise ValueError("oversize")
        if path.suffix.lower() == ".xlsx":
            pages = workbook(path)
        else:
            with path.open("rb") as f:
                if f.read(5) != b"%PDF-":
                    raise ValueError("not PDF")
            with pdf.open(path) as doc:
                if not doc.is_pdf or doc.needs_pass or not 1 <= len(doc) <= 100:
                    raise ValueError("unreadable")
                pages = [pdf_page(t, p) for p in doc]
        ledger_sum(pages)
        return pages
    except (
        OSError,
        ValueError,
        IndexError,
        KeyError,
        RuntimeError,
        ArithmeticError,
        cv2.error,
        pdf.FileDataError,
    ) as e:
        return [
            page(
                kind="unknown",
                route="abstain",
                alerts=["invalid_input:" + type(e).__name__],
            )
        ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--slot", choices=["balance", "invoice", "bank", "declaration"])
    for key in ("company", "tax-id", "start", "end"):
        parser.add_argument("--" + key, default="")
    parser.add_argument(
        "--controls", type=Path, help="Local independent review evidence JSON"
    )
    args = parser.parse_args()
    controls = (
        Controls.model_validate_json(args.controls.read_bytes())
        if args.controls
        else None
    )
    args.out.mkdir(parents=True, exist_ok=False, mode=0o700)
    cv2.setNumThreads(1)
    with engine() as reader:
        t = Automatic(reader)
        batch = []
        for i, path in enumerate(args.files, 1):
            pages = scan(t, path)
            (args.out / f"{i}.json").write_text(
                json.dumps(pages, ensure_ascii=False, indent=2), encoding="utf8"
            )
            batch.append((path.name, args.slot, pages))
        report = review(batch, args.company, args.tax_id, args.start, args.end)
        (args.out / "review.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
        )
        data = export(
            args.files, batch, report, args.company, args.tax_id, args.start, args.end
        )
        (args.out / "materials.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8"
        )
        summary = preview(data)
        ready = assess(data, controls)
        (args.out / "cross_checks.json").write_text(
            json.dumps(reconcile(data, ready, controls), ensure_ascii=False, indent=2),
            encoding="utf8",
        )
        (args.out / "readiness.json").write_text(
            json.dumps(ready, ensure_ascii=False, indent=2), encoding="utf8"
        )
        (args.out / "preview.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8"
        )
        print(json.dumps(report, ensure_ascii=False))
