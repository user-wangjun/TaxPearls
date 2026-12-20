"""Local review candidates. No upload; keep original pages alongside this projection."""

import hashlib
from decimal import Decimal

TYPES = {
    "invoice": "invoice_detail",
    "balance": "account_balance",
    "declaration": "vat_declaration",
}
COLUMNS = {
    "invoice": "invoice_code invoice_type invoice_line_no invoice_no issue_date seller_tax_no buyer_tax_no seller_name buyer_name amount_excluding_tax tax_amount amount_including_tax direction red_letter_status void_status",
    "balance": "account_code account_name opening_balance current_debit current_credit closing_balance balance_direction ledger_id auxiliary_code department_code customer_code project_code currency opening_balance_debit opening_balance_credit closing_balance_debit closing_balance_credit",
    "declaration": "item_key item_label declared_value",
}
BALANCE = {
    "account_code": "code",
    "account_name": "name",
    "opening_balance": "opening",
    "closing_balance": "closing",
    "current_debit": "debit",
    "current_credit": "credit",
    "balance_direction": "end",
    "opening_balance_debit": "open_dr",
    "opening_balance_credit": "open_cr",
    "closing_balance_debit": "close_dr",
    "closing_balance_credit": "close_cr",
}
DETAIL = {
    "item_name": "item",
    "specification": "model",
    "unit": "unit",
    "quantity": "qty",
    "unit_price": "price",
    "tax_rate": "rate",
}
SUMMARY = {
    "total_excluding_tax": "sum_net",
    "total_tax": "sum_tax",
    "total_including_tax": "gross",
    "amount_in_words": "gross_words",
    "issuer": "issuer",
    "remarks": "remarks",
}
HEADER = {
    "invoice_type": "invoice_type",
    "invoice_no": "number",
    "issue_date": "date",
    "seller_tax_no": "seller_id",
    "seller_name": "seller",
    "buyer_tax_no": "buyer_id",
    "buyer_name": "buyer",
}


def rows(page, tax):
    f = page["fields"]

    def val(k):
        return f.get(k, {}).get("value")

    if page["kind"] == "declaration":
        for k, item in f.items():
            if item.get("blocked"):
                continue
            ctx = {
                "form_name": page["form"]["name"],
                "form_type": page["form"]["type"],
                "column_scope": item["column_scope"],
                "unit": "份" if item["column_scope"] == "份数" else "元",
            }
            yield (
                k,
                {"declared_value": k},
                {"item_key": item["item_key"], "item_label": item["item_label"]},
                ctx,
            )
        return
    for n in sorted(
        {k.partition(".")[0] for k in f if k.partition(".")[0].isdigit() and "." in k},
        key=int,
    ):
        ctx = {"unit": "元"}
        prefix = n + "."
        if page["kind"] == "balance":
            if val(prefix + "code") == "合计" or val(prefix + "name") == "合计":
                continue
            period = (val("period") or "").split("至")
            if len(period) == 2:
                ctx.update(period_start=period[0], period_end=period[1])
            yield n, {k: prefix + v for k, v in BALANCE.items()}, {}, ctx
        elif page["kind"] == "invoice":
            links = {
                **HEADER,
                "amount_excluding_tax": prefix + "net",
                "tax_amount": prefix + "tax",
            }
            extra = {"invoice_line_no": n}
            if tax and (val("buyer_id") == tax) != (val("seller_id") == tax):
                extra["direction"] = "input" if val("buyer_id") == tax else "output"
            if all(
                val(links[k]) is not None
                for k in ("amount_excluding_tax", "tax_amount")
            ):
                extra["amount_including_tax"] = format(
                    Decimal(val(prefix + "net")) + Decimal(val(prefix + "tax")), ".2f"
                )
            yield n, links, extra, ctx


def export(paths, batch, report, company="", tax="", start="", end=""):
    records = []
    sources = []
    for i, (path, (name, _, pages), review) in enumerate(
        zip(paths, batch, report["files"], strict=True), 1
    ):
        kind = review["kind"]
        typ = TYPES.get(kind)
        fid = str(i)
        digest = None
        if path.is_file() and path.stat().st_size <= 50 * 1024**2:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        sources.append(
            {"file_id": fid, "name": name, "sha256": digest, "material_type": typ}
        )
        if not typ or "wrong_slot" in review["reasons"]:
            continue
        for pg, page in enumerate(pages, 1):
            f = page["fields"]
            for row, links, extra, ctx in rows(page, tax.upper()):
                pos = f"page {pg} / {row}"
                fields = dict.fromkeys(COLUMNS[kind].split())
                evidence = {}
                for key, k in links.items():
                    if k not in f:
                        continue
                    cell = f[k]
                    fields[key] = None if cell.get("withheld") else cell["value"]
                    evidence[key] = {
                        "position": pos,
                        "source_label": k,
                        "raw_value": cell["text"],
                        "origin": cell["source"],
                        "box_pt": cell["box_pt"],
                        "confidence": cell["confidence"],
                    }
                    if cell.get("withheld"):
                        evidence[key]["withheld"] = cell["withheld"]
                if kind == "invoice" and (
                    fields["tax_amount"] is None
                    or fields["amount_excluding_tax"] is None
                ):
                    extra.pop("amount_including_tax", None)
                fields.update(extra)
                for key, value in extra.items():
                    if value is not None:
                        evidence[key] = {
                            "position": pos,
                            "origin": "layout" if kind == "declaration" else "derived",
                            "source_label": row,
                        }
                source = {
                    "file_id": fid,
                    "position": pos,
                    "fields": evidence,
                    "context": {"extracted": ctx, "confirmed": {}},
                    "confirmed_fields": {},
                }
                quality = {
                    "field_states": {
                        k: "missing" if v is None or v == "" else "present"
                        for k, v in fields.items()
                    },
                    "withheld_fields": [
                        k for k, v in evidence.items() if v.get("withheld")
                    ],
                    "requires_source_review": True,
                    "in_scope": None,
                    "duplicate_of": None,
                }
                extension = {}
                if kind == "invoice":
                    invoice = {}
                    for key, k in {
                        **SUMMARY,
                        **{name: row + "." + code for name, code in DETAIL.items()},
                    }.items():
                        cell = f.get(k, {})
                        invoice[key] = (
                            None if cell.get("withheld") else cell.get("value")
                        )
                        if cell:
                            evidence[key] = {
                                "position": pos,
                                "source_label": k,
                                "raw_value": cell["text"],
                                "origin": cell["source"],
                                "box_pt": cell["box_pt"],
                                "confidence": cell["confidence"],
                            }
                            if cell.get("withheld"):
                                evidence[key]["withheld"] = cell["withheld"]
                                quality["withheld_fields"].append(key)
                    extension["invoice"] = invoice
                records.append(
                    {
                        "id": f"{fid}:{pg}:{row}",
                        "material_type": typ,
                        "fields": fields,
                        "context": ctx,
                        "source": source,
                        "quality": quality,
                        **extension,
                    }
                )
    return {
        "schema_version": "taxpearls.material-data.v1",
        "task": {
            "company_name": company or None,
            "tax_no": tax or None,
            "start_date": start or None,
            "end_date": end or None,
        },
        "records": records,
        "sources": sources,
    }
