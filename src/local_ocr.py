"""Local PDF OCR adapter for the existing source-review workflow."""

import json
import os
from pathlib import Path
import subprocess

WORKER = Path(__file__).resolve().parents[1] / "prototype/ocr/material_worker.py"
INVOICE = dict(
    number="invoice_no",
    date="issue_date",
    buyer="buyer_name",
    seller="seller_name",
    buyer_id="buyer_tax_no",
    seller_id="seller_tax_no",
    sum_net="amount_excluding_tax",
    sum_tax="tax_amount",
    gross="amount_including_tax",
)
BALANCE = dict(code="account_code", name="account_name", debit="current_debit", credit="current_credit")
SIDES = dict(
    open_dr="opening_balance_debit",
    open_cr="opening_balance_credit",
    close_dr="closing_balance_debit",
    close_cr="closing_balance_credit",
)


def interpreter():
    configured = os.environ.get("TAXPEARLS_OCR_PYTHON", "").strip()
    if configured:
        return configured
    env = WORKER.parent / ".venv"
    return str(env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")) if env.is_dir() else ""


def read(raw, page_number, kind):
    try:
        proc = subprocess.run(
            [interpreter(), "-E", "-B", "-X", "utf8", str(WORKER), str(page_number)],
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=True,
            cwd=WORKER.parent,
        )
        return convert(json.loads(proc.stdout), kind)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ValueError("本地 OCR 不可用") from exc


def convert(page, kind):
    expected = {"account_balance": "balance", "invoice_detail": "invoice", "vat_declaration": "declaration"}[kind]
    if page["kind"] != expected or page["route"] == "abstain":
        raise ValueError("材料与槽位不匹配")
    fields = page["fields"]
    rows = []
    result = {"rows": rows, "alerts": page["alerts"], "profile": page["profile"]}

    def add(mapping, prefix=""):
        cells = {key: fields.get(prefix + k, {}) for k, key in mapping.items()}
        values = {key: c.get("value") for key, c in cells.items()}
        rows.append(dict(fields=values, quotes={k: v for k, v in values.items() if v}, cells=cells))

    if expected == "invoice":
        add(INVOICE)
    elif expected == "balance":
        period = (fields.get("period", {}).get("value") or "").split("至")
        if len(period) == 2:
            result.update(period_start=period[0], period_end=period[1])
        if page["profile"] not in {"ledger", "split"}:
            raise ValueError("未知余额表")
        for index in sorted({int(k.split(".")[0]) for k in fields if "." in k and k.split(".")[0].isdigit()}):
            prefix = f"{index}."
            if fields.get(prefix + "code", {}).get("value") in {"合计", "总计", "小计"}:
                continue
            mapping = BALANCE.copy()
            if page["profile"] == "split":
                mapping.update(SIDES)
            else:
                mapping.update(opening="opening_balance", closing="closing_balance", end="balance_direction")
            add(mapping, prefix)
            if page["profile"] == "ledger":
                rows[-1]["cells"]["opening_balance"]["direction"] = fields.get(prefix + "start", {}).get("value")
    else:
        result.update(form_name=page["form"]["name"], form_type=page["form"]["type"])
        for c in fields.values():
            if c.get("blocked") or not c.get("item_label") or not (c.get("value") or c.get("text")):
                continue
            rows.append(
                dict(
                    item_key=c["item_key"],
                    item_label=c["item_label"],
                    column_scope=c["column_scope"],
                    declared_value=c.get("value"),
                    quote=c.get("value") or "",
                    cells={"declared_value": c},
                )
            )
    if not rows:
        raise ValueError("无可核对记录")
    return result


def metadata(result, candidate):
    result["metadata"].update(ocr_engine="local", ocr_profile=candidate["profile"], ocr_alerts=candidate["alerts"])


def evidence(records, cells):
    for record in records:
        for key, source in record["field_sources"].items():
            c = cells.get(key)
            if c:
                source.update(
                    quote=c.get("text") or "",
                    box_pt=c.get("box_pt"),
                    ocr_engine="local",
                    ocr_review=c.get("withheld", []),
                    ocr_cross_checked="english" in c.get("joint", {}),
                )
                if c.get("direction"):
                    source["opening_direction"] = c["direction"]
