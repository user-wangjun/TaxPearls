"""Independent original review inside the existing prepare job and encrypted event log."""

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from secrets import token_hex

from src import core_materials
from src.input_errors import InputError
from webapp import material_batches as batches, members
from webapp.access import AccessDenied


LABELS = {
    "item_label": "申报项目",
    "item_key": "栏次编码",
    "declared_value": "申报金额",
    "column_scope": "金额栏次",
    "account_code": "科目编码",
    "account_name": "科目名称",
    "opening_balance": "期初余额",
    "closing_balance": "期末余额",
    "current_debit": "本期借方",
    "current_credit": "本期贷方",
    "invoice_no": "票号",
    "issue_date": "开票日期",
    "seller_tax_no": "销售方税号",
    "buyer_tax_no": "购买方税号",
    "amount_excluding_tax": "不含税金额",
    "tax_amount": "税额",
    "amount_including_tax": "价税合计",
}


def locate(payload, spec):
    from webapp.core_material_jobs import CORRECTION_FIELDS

    fid, rid, field = (spec.get(k) for k in ("file_id", "record_id", "field"))
    doc = next((d for d in payload["documents"] if d["id"] == fid), None)
    if (
        not doc
        or payload["source_options"][fid].get("excluded")
        or field not in CORRECTION_FIELDS.get(doc["material_type"], ())
    ):
        raise InputError("请先选择有效的原件和字段。")
    row = next((r for r in doc["records"] if r["id"] == rid), None)
    if not row or field not in row:
        raise InputError("无法定位原记录，请重新选择。")
    return doc, row


def request(payload, spec):
    if not isinstance(spec, dict) or any(not isinstance(v, str) or len(v) > 300 for v in spec.values()):
        raise InputError("复检参数无效。")
    if set(spec) - {"file_id", "record_id", "field", "reason", "dialog_id"} or not spec.get("reason", "").strip():
        raise InputError("请填写复检原因。")
    locate(payload, spec)
    return dict(spec, id=token_hex(16))


def describe(doc, row, key):
    source = row.get("field_sources", {}).get(key) or {}
    source = source.get("extracted_source") or source
    return {
        "file_id": doc["id"],
        "file": doc["name"],
        "sha256": doc["sha256"],
        "record_id": row["id"],
        "label": LABELS.get(key, key),
        "position": source.get("position") or row["source_position"],
        "field": key,
        "subject": " ".join(
            str(row[k]) for k in ("account_code", "account_name", "item_label", "invoice_no") if row.get(k)
        ),
        "unit": row.get("unit"),
        "before": row.get(key),
        "original": row.get("parsed_values", {}).get(key, row.get(key)),
    }


def finish(payload, spec, fresh, revision, operator):
    doc, row = locate(payload, spec)
    field = spec["field"]
    review = {
        **spec,
        **describe(doc, row, field),
        "revision": revision,
        "operator": operator,
        "time": members.now(),
        "parser": core_materials.PARSER_VERSION,
        "method": "独立重读原件",
    }
    fresh_row = next((r for r in fresh["records"] if r["id"] == row["id"]), None)
    unreadable = "原件无法可靠识别，请补充清晰材料或人工复核"
    status, reason = "unclear", unreadable
    value = fresh_row.get(field) if fresh_row else None
    if fresh_row and fresh.get("sha256") == doc["sha256"] and value is not None:
        source = describe(fresh, fresh_row, field)
        review["method"] = "重新识别扫描件" if fresh.get("ocr_candidate") else "独立重读原件"
        if (
            fresh_row.get("value_states", {}).get(field) in ("missing", "invalid")
            or fresh.get("ocr_candidate")
            or fresh.get("pdf_candidate")
            or not str(value).strip()
        ):
            reason = "图像或候选值需人工核对原件，不自动采信"
        elif source["position"] != review["position"] or any(
            fresh_row.get(k) != row.get(k)
            for k in ("unit", "period_start", "period_end", "account_code", "invoice_no", "item_label")
            if k != field
        ):
            status, reason = "conflict", "行列、期间、主体标识或单位不一致"
        elif fresh_row.get("value_states", {}).get(field) == "present" and not isinstance(value, dict):
            status, reason = (
                ("same", "复检值与当前值一致")
                if value == row.get(field)
                else ("different", "与当前值不同，请对照原件确认")
            )
        if any(
            i["code"] in ("invoice_total_conflict", "parse_failed", "record_fields")
            and i.get("source_position") in (None, row["source_position"])
            for i in fresh.get("issues", [])
        ):
            status, reason = "conflict", "记录缺失或金额勾稽不符，请人工复核"
    review.update(status=status, result=reason, candidate=value)
    if field in core_materials.NUMBERS:
        try:
            review["delta"] = str(Decimal(str(value)) - Decimal(str(row.get(field))))
        except InvalidOperation:
            pass
    # Use the actual calculation inputs to locate dependent checks.
    ids = {doc["id"], row["id"]}
    affected = {}
    for rid, slot in payload.get("tax_checks", {}).items():
        package = slot["bundle"]
        sources = [str(s) for f in package.get("facts", []) for s in f.get("source_ids", [])]
        if any(key in src for key in ids for src in sources):
            affected[rid] = package["check"]["topic"]
    if status == "different":
        # A previously unverified field can enter a calculation for the first time.
        preview = deepcopy(payload)
        try:
            _apply(preview, review)
            batches.prepare_revision(preview)
        except InputError:
            review.update(status="conflict", result="无法应用复检值，请核对原件、单位与记录。")
        else:
            for rid, slot in preview.get("tax_checks", {}).items():
                if slot.get("stale") and not payload["tax_checks"][rid].get("stale"):
                    affected[rid] = slot["bundle"]["check"]["topic"]
    review["affected"] = affected
    pending = payload.setdefault("pending_reviews", {})
    for token, old in list(pending.items()):
        if all(old[k] == review[k] for k in ("file_id", "record_id", "field")):
            pending.pop(token)
    payload["reinspection"] = review
    if review["status"] != "same":
        pending[review["id"]] = review
    return review


def _apply(payload, review):
    from webapp.core_material_jobs import apply_corrections, aggregate, validate_corrections

    doc, row = locate(payload, review)
    key, rid = review["field"], row["id"]
    if doc["sha256"] != review["sha256"] or row.get(key) != review["before"]:
        raise AccessDenied("原件或字段已变化，请重新复检。", 409)
    parsed = validate_corrections(doc, {rid: {key: str(review["candidate"])}})
    options = payload["source_options"][doc["id"]]
    edits = options.setdefault("record_corrections", {})
    if review["candidate"] == review["original"]:
        edits.get(rid, {}).pop(key, None)
        if not edits.get(rid):
            edits.pop(rid, None)
    else:
        edits.setdefault(rid, {}).update(parsed[rid])
    options["corrections_fingerprint"] = doc["parse_fingerprint"]
    for r in doc["records"]:
        r.update(r.pop("parsed_values", {}))
        r.pop("manual_corrections", None)
        for name, source in list(r.get("field_sources", {}).items()):
            if source.get("origin") == "user_correction":
                r["field_sources"][name] = source["extracted_source"]
    apply_corrections(options, doc)
    if not edits and not (doc.get("ocr_candidate") or doc.get("pdf_candidate")):
        doc["issues"] = [i for i in doc["issues"] if i["code"] != "ocr_review"]
        for r in doc["records"]:
            r.pop("requires_source_review", None)
    if row[key] != parsed[rid][key]:
        raise InputError("订正未生效，请重新复检。")
    if any(
        i["code"] in ("invoice_total_conflict", "record_fields") and i.get("source_position") == row["source_position"]
        for i in doc.get("issues", [])
    ):
        raise InputError("订正后勾稽异常，请核对整行原件。")
    aggregate(payload, payload["documents"])
    return row[key]


def confirm(store, user, task_id, revision, payload, token):
    review = payload.get("reinspection") or {}
    if not token or token != review.get("id") or review["revision"] != revision or review["status"] != "different":
        raise AccessDenied("没有可确认的复检差异或资料已变化，请重新复检。", 409)
    after = _apply(payload, review)
    review.update(
        status="confirmed",
        after=after,
        confirmed_by=user["id"],
        confirmed_name=user.get("display_name"),
        confirmed_at=members.now(),
    )
    payload["pending_reviews"].pop(token)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        batch = batches._authorize(db, user, task_id)
        if batch["revision"] != revision:
            raise AccessDenied("任务已变化，请重新读取。", 409)
        rev = batches._append(db, batch, user, "edit", payload)
        from webapp import core_record_index

        core_record_index.index_payload(db, batch, payload, rev)
        batches._event(db, batch, user, "field_review", review, revision=rev)


def require_clear(payload):
    if payload.get("pending_reviews"):
        raise AccessDenied("原件存在待复核字段，请先核对或排除并替换该文件。", 409)


def audit_changes(before, after, reason):
    changes = []
    docs = {d["id"]: d for d in before["documents"]}
    for fid, old in before["source_options"].items():
        doc = docs.get(fid, {"name": old.get("original_name"), "sha256": None})
        new = after["source_options"][fid]
        if bool(old.get("excluded")) != bool(new.get("excluded")):
            changes.append(
                {
                    "file_id": fid,
                    "file": doc["name"],
                    "sha256": doc["sha256"],
                    "field": "排除材料",
                    "before": bool(old.get("excluded")),
                    "after": bool(new.get("excluded")),
                }
            )
        for key, label in [
            ("confirmed_metadata", "单位及期间口径"),
            ("invoice_directions", "进销项方向"),
            ("invoice_statuses", "发票状态"),
        ]:
            for name in old.get(key, {}).keys() | new.get(key, {}).keys():
                prev, value = old.get(key, {}).get(name), new.get(key, {}).get(name)
                if (prev or None) == (value or None):
                    continue
                record = next((r for r in doc.get("records", []) if r["id"] == name), {})
                changes.append(
                    {
                        "file_id": fid,
                        "file": doc["name"],
                        "sha256": doc["sha256"],
                        "field": label,
                        "position": record.get("source_position", name),
                        "before": prev,
                        "after": value,
                    }
                )
        for row in doc.get("records", []):
            prev, edits = (opts.get("record_corrections", {}).get(row["id"], {}) for opts in (old, new))
            for key in prev.keys() | edits.keys():
                if prev.get(key) != edits.get(key) or (key in prev) != (key in edits):
                    detail = describe(doc, row, key)
                    changes.append(dict(detail, after=edits.get(key, detail["original"])))
    if changes:
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 300:
            raise InputError("请填写修改原因，最多 300 字。")
        return {"reason": reason, "changes": changes}
