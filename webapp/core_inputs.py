"""Task -> encrypted inputs -> standardized evidence; stops before risk evaluation."""

from copy import deepcopy
from datetime import date
import json
import secrets
from urllib.parse import quote

from fastapi import Cookie, HTTPException, Request
from fastapi.responses import FileResponse, Response, JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from src import core_materials, material_format_guard
from src.input_errors import InputError
from webapp import material_batches as batches
from webapp.access import AccessDenied, current_actor
from webapp import members
from webapp.uploads import multipart

def migrate(db):
    db.execute("CREATE TABLE IF NOT EXISTS core_input_tasks (id TEXT PRIMARY KEY REFERENCES material_batches(id))")
    from webapp import core_reports
    core_reports.migrate(db)
    from webapp import core_record_index
    core_record_index.migrate(db)


def latest(view, *, writable=False):
    if not view["versions"] or not view["versions"][-1]["payload"].get("core_task"):
        raise AccessDenied("这不是基础资料处理任务。", 404)
    payload = view["versions"][-1]["payload"]
    if writable and payload.get("completion"):
        raise AccessDenied("任务已完成并归档，请先重新打开任务。", 409)
    return payload


def delete_task(store, user, task_id, expected_revision):
    """Purge one core task atomically; enterprise/client and independent audits remain."""
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        batch = batches._authorize(db, user, task_id)
        current_actor(db, user, {"org_admin"})
        if not db.execute("SELECT 1 FROM core_input_tasks WHERE id=?", (task_id,)).fetchone():
            raise AccessDenied()
        if batch["revision"] != expected_revision:
            raise AccessDenied("任务版本已变化，请重新读取后再删除。", 409)
        if db.execute("SELECT 1 FROM material_jobs WHERE batch_id=? AND state='running'", (task_id,)).fetchone():
            raise AccessDenied("任务正在处理，请处理结束后再删除。", 409)
        db.execute("DELETE FROM material_ai_slots WHERE job_id IN (SELECT id FROM material_jobs WHERE batch_id=?)", (task_id,))
        db.execute("DELETE FROM material_resource_slots WHERE job_id IN (SELECT id FROM material_jobs WHERE batch_id=?)", (task_id,))
        db.execute("DELETE FROM material_job_files WHERE job_id IN (SELECT id FROM material_jobs WHERE batch_id=?)", (task_id,))
        for table in ("material_jobs", "material_operations", "core_tax_reports", "material_executions",
                      "material_revisions", "material_events", "material_originals"):
            db.execute(f"DELETE FROM {table} WHERE batch_id=?", (task_id,))
        db.execute("DELETE FROM core_mapping_observations WHERE org_id=? AND task_id=?", (user["org_id"], task_id))
        db.execute("DELETE FROM core_business_sources WHERE batch_id=?", (task_id,))
        db.execute("DELETE FROM core_business_index_tasks WHERE batch_id=?", (task_id,))
        db.execute("DELETE FROM core_business_versions WHERE NOT EXISTS (SELECT 1 FROM core_business_sources s "
                   "WHERE s.version_key=core_business_versions.version_key)")
        db.execute("DELETE FROM core_business_records WHERE NOT EXISTS (SELECT 1 FROM core_business_versions v "
                   "WHERE v.record_key=core_business_records.record_key)")
        db.execute("DELETE FROM core_input_tasks WHERE id=?", (task_id,))
        db.execute("DELETE FROM material_batches WHERE id=?", (task_id,))
        members.log(db, user, "core_task_delete", "material_batch", task_id, "permanent")
    return {"id": task_id, "deleted": True}


def delete_file(store, user, task_id, file_id, expected_revision):
    """Remove one original and its current evidence in the same short transaction."""
    view = batches.read(store, user, task_id, current_only=True)
    payload = deepcopy(latest(view, writable=True))
    if view["revision"] != expected_revision:
        raise AccessDenied("任务版本已变化，请重新读取后再删除材料。", 409)
    file = next((item for item in view["files"] if item["id"] == file_id), None)
    if file is None:
        raise AccessDenied()
    if file["deleted_at"]:
        raise AccessDenied("该材料已删除，请重新读取任务。", 410)
    payload["documents"] = [doc for doc in payload["documents"] if doc["id"] != file_id]
    payload["source_options"].pop(file_id, None)
    if payload.get('reinspection', {}).get('file_id') == file_id:
        payload.pop('reinspection')
    payload['pending_reviews'] = {k:r for k,r in payload.get('pending_reviews', {}).items() if r['file_id'] != file_id}
    core_materials.autofill_scope(payload["task"], payload["documents"])
    payload["processing"] = core_materials.prepare(payload["task"], payload["documents"])
    if payload.get("policy_input"):
        from webapp import core_policies
        core_policies.update(payload)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        batch = batches._authorize(db, user, task_id)
        current_actor(db, user, {"org_admin"})
        if batch["revision"] != expected_revision:
            raise AccessDenied("任务版本已变化，请重新读取后再删除材料。", 409)
        batches._require_active_core(db, batch)
        db.execute("UPDATE material_originals SET bytes_cipher=NULL,deleted_at=?,deleted_by=? WHERE id=? AND batch_id=?",
                   (members.now(), user["id"], file_id, task_id))
        batches._append(db, batch, user, "edit", payload)
        batches._event(db, batch, user, "delete", {"file_id": file_id, "backup_copies_may_remain": True})


def project(view):
    value = deepcopy(latest(view))
    from webapp.core_material_jobs import correction_fingerprint
    for doc in value.get('documents', []):
        if doc.get('records'):
            doc.setdefault('parse_fingerprint', correction_fingerprint(doc))
    # Older drafts may predate range modes. Expose a descriptive kind at the
    # projection level without mutating the signed task payload; the range
    # itself remains the user's selection.
    value["range_kind"] = value["task"].get("range_kind") or core_materials.effective_range_kind(value["task"])
    from src import vat_reconciliation as vat
    value["vat_review_current"] = bool(vat.review(value))
    from webapp import core_policies
    core_policies.project(value)
    return {
        **value,
        "scope_errors": scope_errors(value),
        "scope_identity_candidates": core_materials.scope_identity_candidates(value.get("documents", [])),
        "scope_period_candidates": core_materials.scope_period_candidates(value["task"]),
        "id": view["id"],
        "revision": view["revision"],
        "files": view["files"],
        "jobs": view["jobs"],
        "upload_review": {"pending_files": [doc["name"] for doc in value["documents"] if (
            (doc["material_type"] in core_materials.KINDS and (not doc["records"]
                or any(record.get("requires_source_review") for record in doc["records"])))
            or (doc["material_type"] == "supporting_material" and doc.get("issues")))]},
    }


def scope_errors(payload):
    errors = core_materials.scope_errors(payload["task"])
    # Document-level identity conflicts block the check; invoice-level ones are
    # counterparties and belong to the rule layer as findings to review.
    errors.update(core_materials.scope_identity_errors(
        payload["task"], payload.get("documents", []), invoices=False))
    for item in payload.get("processing", {}).get("issues", []):
        if item["code"] == "company_conflict" and "tax_no" not in errors:
            errors["tax_no"] = "文件税号与任务企业冲突，请核对原件或排除不属于本企业的材料。"
    return errors


def require_scope(payload):
    errors = scope_errors(payload)
    # The taxpayer identity drives rule filtering (rule_matches_taxpayer); an
    # unset identity would run rules outside the client's regime and dilute
    # result precision, so every check entry point requires it explicitly.
    if not payload["task"].get("taxpayer_type"):
        errors["taxpayer_type"] = "请选择纳税人身份。"
    if errors or not payload["task"].get("scope_confirmed", True):
        raise ValueError("请先核对企业与检查区间：" + "；".join(list(errors.values()) or ["文件读取的字段须确认后才能开始检查。 "]))


TAXPAYER_TYPES = {"", "general", "small_scale"}


def scope_values(value):
    result = {}
    for key in core_materials.SCOPE_FIELDS:
        raw = value.get(key, "")
        if not isinstance(raw, str) or len(raw) > 200:
            raise InputError("企业与检查区间须为不超过200字的文本。")
        result[key] = core_materials.identity(raw) if key == "tax_no" else raw.strip()
    if "range_kind" in value:
        kind = value.get("range_kind")
        if not isinstance(kind, str) or len(kind) > 20:
            raise InputError("检查范围方式无效。")
        result["range_kind"] = kind.strip()
    if "taxpayer_type" in value:
        taxpayer = value.get("taxpayer_type")
        if not isinstance(taxpayer, str) or taxpayer.strip() not in TAXPAYER_TYPES:
            raise InputError("纳税人身份选项无效。")
        result["taxpayer_type"] = taxpayer.strip()
    return result


def company_for(db, store, user, task, client_id=None, *, create=False):
    if client_id is not None and (not isinstance(client_id, str) or len(client_id) > 100):
        raise InputError("企业选择无效。")
    company = db.execute("SELECT * FROM clients WHERE org_id=? AND id=?", (user["org_id"], client_id)).fetchone() if client_id else None
    if client_id:
        if not company or (user["role"] == "accountant" and company["accountant_id"] != user["id"]):
            raise AccessDenied("选定企业不存在或无权访问。", 404)
        if core_materials.identity(company["taxpayer_id"]) != task["tax_no"]:
            raise InputError("所选企业与填写税号不一致，请重新选择或改为新企业。")
    if not company and task["tax_no"]:
        company = next((c for c in db.execute("SELECT * FROM clients WHERE org_id=?", (user["org_id"],))
                        if core_materials.identity(c["taxpayer_id"]) == task["tax_no"]), None)
        if company and user["role"] == "accountant" and company["accountant_id"] != user["id"]:
            raise AccessDenied()
    if company is None and create:
        company = store._upsert_client(db, user, task["company_name"], task["tax_no"])
    return company


def forms(value):
    if value is None:
        return None
    if (
        not isinstance(value, list)
        or len(value) > 30
        or any(not isinstance(v, str) or not 0 < len(v.strip()) <= 200 for v in value)
    ):
        raise InputError("适用附表清单须为不超过30项的名称列表。")
    return list(dict.fromkeys(v.strip() for v in value))


def create_task(db, store, user, value, *, task_id=None):
    """Create through the same business validation inside the caller transaction."""
    if set(value) - {
        "company_name",
        "tax_no",
        "start_date",
        "end_date",
        "range_kind",
        "taxpayer_type",
        "client_id",
        "applicable_forms",
    }:
        raise InputError("任务包含未知字段。")
    fields = scope_values(value)
    applicable = forms(value.get("applicable_forms"))
    batches._key()
    current_actor(db, user, batches.ROLES)
    company = company_for(db, store, user, fields, value.get("client_id"),
                          create=not core_materials.scope_errors(fields))
    client_id = company["id"] if company else None
    task_id = task_id or secrets.token_hex(16)
    task = {
        "id": task_id,
        "company_id": client_id,
        "tenant_id": user["org_id"],
        **fields,
        "scope_confirmed": not core_materials.scope_errors(fields),
        "scope_origins": {key: {"kind": "manual"} for key, val in fields.items()
                          if val and key != "range_kind"},
        "scope_history": [],
        "scope_revision": 0,
        "applicable_forms": applicable,
    }
    payload = {
        "core_task": True,
        "task": task,
        "documents": [],
        "source_options": {},
        "processing": core_materials.prepare(task, []),
    }
    db.execute(
        "INSERT INTO material_batches VALUES (?,?,?,?,0,?)",
        (task_id, user["org_id"], user["id"], client_id, members.now()),
    )
    db.execute("INSERT INTO core_input_tasks VALUES (?)", (task_id,))
    batch = batches._authorize(db, user, task_id)
    batches._append(db, batch, user, "analysis", payload)
    batches._event(db, batch, user, "create_task", {"company_id": client_id})
    return task_id


def register(app, get_store, get_user, allow, static_dir):
    def actor(session):
        user = get_user(session)
        allow(user, "org_admin", "accountant")
        return user

    async def body(request):
        from webapp.uploads import bounded_stream

        try:
            raw = b"".join([chunk async for chunk in bounded_stream(request, limit=64 * 1024)])
            value = json.loads(raw)
        except (ValueError, UnicodeError, MultiPartException):
            raise HTTPException(422, "请求须为有效JSON。") from None
        if not isinstance(value, dict):
            raise HTTPException(422, "请求须为对象。")
        return value

    def read(user, task_id):
        return project(batches.read_current(get_store(), user, task_id,
                                            observe_history=False))

    @app.post("/api/enterprise/input-tasks/{task_id}/deduplication/resolve")
    async def resolve_duplicate(task_id: str, request: Request,
                                session: str | None = Cookie(default=None, alias="taxpearls_session")):
        user, store = actor(session), get_store()
        value = await body(request)
        if (set(value) != {"expected_revision", "source_record_id", "expected_versions", "confirm"}
                or type(value.get("expected_revision")) is not int or value["expected_revision"] < 0
                or not isinstance(value.get("source_record_id"), str)
                or not isinstance(value.get("expected_versions"), list)
                or not 1 <= len(value["expected_versions"]) <= 100
                or any(not isinstance(v, str) or len(v) != 64 for v in value["expected_versions"])
                or value.get("confirm") is not True):
            raise HTTPException(422, "请核对冲突版本后明确确认，并提供当前任务版本。")
        view = batches.read_current(store, user, task_id)
        payload = deepcopy(latest(view, writable=True))
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            batch = batches._authorize(db, user, task_id)
            if batch["revision"] != value["expected_revision"] or view["revision"] != batch["revision"]:
                raise AccessDenied("任务版本已变化，请重新读取。", 409)
            from webapp import core_record_index
            core_record_index.choose(db, batch, user, payload, value["source_record_id"], value["expected_versions"])
            batches._append(db, batch, user, "edit", payload)
        return read(user, task_id)

    @app.post("/api/enterprise/input-tasks/record-union")
    async def record_union(request: Request, session: str | None = Cookie(default=None, alias="taxpearls_session")):
        user, value = actor(session), await body(request)
        if (set(value) != {"task_ids"} or not isinstance(value.get("task_ids"), list)
                or not 1 <= len(value["task_ids"]) <= 100
                or any(not isinstance(v, str) or not 0 < len(v) <= 100 for v in value["task_ids"])):
            raise HTTPException(422, "请选择1至100个任务。")
        with get_store().connect() as db:
            db.execute("BEGIN IMMEDIATE")
            from webapp import core_record_index
            try:
                return core_record_index.union(db, user, value["task_ids"])
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @app.get("/core-inputs.js")
    def script():
        return FileResponse(static_dir / "core-inputs.js", media_type="application/javascript")

    @app.get("/api/enterprise/input-tasks")
    def listing(include_checks: bool = False, session: str | None = Cookie(default=None, alias="taxpearls_session")):
        user = actor(session)
        result = []
        from webapp.core_reports import summary
        for row in batches.listing(get_store(), user, workflow="core", include_latest=True):
            value = row["payload"]
            if value and value.get("core_task"):
                result.append(
                    {
                        "id": row["id"],
                        "revision": row["revision"],
                        "task": value["task"],
                        **({"checks": summary(value.get("tax_checks", {}))} if include_checks else {}),
                        "status": "archived" if value.get("completion") else value["processing"]["status"],
                        "created_at": row["created_at"],
                        **({"completion": value["completion"]} if value.get("completion") else {}),
                    }
                )
        return result

    @app.post("/api/enterprise/input-tasks")
    async def create(request: Request, session: str | None = Cookie(default=None, alias="taxpearls_session")):
        user, value, store = actor(session), await body(request), get_store()
        try:
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                task_id = create_task(db, store, user, value)
            return read(user, task_id)
        except (ValueError, InputError, batches.MaterialStorageError) as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/enterprise/input-tasks/{task_id}")
    def detail(task_id: str, session: str | None = Cookie(default=None, alias="taxpearls_session")):
        # Detail shows live conflicts. Queue responses only need the stored snapshot.
        return project(batches.read_current(get_store(), actor(session), task_id))

    @app.get("/api/enterprise/input-tasks/{task_id}/jobs")
    def jobs_status(task_id: str, session: str | None = Cookie(default=None, alias="taxpearls_session")):
        from webapp import material_jobs
        return material_jobs.status(get_store(), actor(session), task_id)

    @app.post("/api/enterprise/input-tasks/{task_id}/jobs/{job_id}/retry")
    async def retry_files(task_id: str, job_id: str, request: Request,
                          session: str | None = Cookie(default=None, alias="taxpearls_session")):
        from webapp import core_material_jobs
        user = actor(session)
        value = await body(request)
        if set(value) != {'expected_revision'} or type(value.get('expected_revision')) is not int:
            raise HTTPException(422, '请提供当前任务版本。')
        # The saved job mode is part of its retry signature, not fresh consent.
        view = batches.read(get_store(), user, task_id, current_only=True,
                            observe_history=False)
        latest(view, writable=True)
        with get_store().connect() as db:
            row = db.execute('SELECT * FROM material_jobs WHERE id=? AND batch_id=?', (job_id, task_id)).fetchone()
        if not row:
            raise AccessDenied()
        snapshot = json.loads(batches._open(row['input_cipher'], batches._context(user['org_id'], task_id, 'job_input', job_id)))
        try:
            new_id = await run_in_threadpool(core_material_jobs.submit, get_store(), user, task_id, value['expected_revision'],
                                            ai=snapshot['mode']=='ai', retry_job=job_id)
        except (InputError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from None
        from webapp.material_jobs import QueueSettings
        if not QueueSettings.from_env().enabled:
            await run_in_threadpool(core_material_jobs.wait, get_store(), user, task_id, new_id, app.state.material_worker)
            return read(user, task_id)
        return JSONResponse(read(user, task_id), status_code=202)

    @app.delete("/api/enterprise/input-tasks/{task_id}")
    async def remove(task_id: str, request: Request,
                     session: str | None = Cookie(default=None, alias="taxpearls_session")):
        user = actor(session)
        value = await body(request)
        if (set(value) != {"expected_revision", "confirm"}
                or type(value.get("expected_revision")) is not int or value["expected_revision"] < 0
                or value.get("confirm") is not True):
            raise HTTPException(422, "请明确确认删除，并提供当前任务版本。")
        return await run_in_threadpool(delete_task, get_store(), user, task_id, value["expected_revision"])

    @app.get("/api/enterprise/input-tasks/{task_id}/data")
    def data(task_id: str, expected_revision: int,
             session: str | None = Cookie(default=None, alias="taxpearls_session")):
        from src import material_export

        view = batches.read(get_store(), actor(session), task_id, current_only=True)
        if view["revision"] != expected_revision:
            raise AccessDenied("任务版本已变化，请重新读取后下载。", 409)
        return material_export.build(latest(view))

    @app.delete("/api/enterprise/input-tasks/{task_id}/files/{file_id}")
    async def remove_file(task_id: str, file_id: str, request: Request,
                          session: str | None = Cookie(default=None, alias="taxpearls_session")):
        user = actor(session)
        value = await body(request)
        if (set(value) != {"expected_revision", "confirm"}
                or type(value.get("expected_revision")) is not int or value["expected_revision"] < 0
                or value.get("confirm") is not True):
            raise HTTPException(422, "请明确确认删除材料，并提供当前任务版本。")
        await run_in_threadpool(delete_file, get_store(), user, task_id, file_id, value["expected_revision"])
        return read(user, task_id)

    async def processing_response(request, user, task_id, revision, *, ai=False, payload=None, uploads=None, vat_review=None, review=None, change_log=None):
        from webapp import core_material_jobs as jobs
        store = get_store()
        job_id = await run_in_threadpool(jobs.submit, store, user, task_id, revision,
                                         ai=ai, payload=payload, uploads=uploads, vat_review=vat_review, review=review, change_log=change_log)
        from webapp.material_jobs import QueueSettings
        if "respond-async" in request.headers.get("prefer", "") and QueueSettings.from_env().enabled:
            return JSONResponse(read(user, task_id), status_code=202)
        # Compatibility for existing clients: execute through the same durable
        # scheduler and database-wide budgets, even when background workers are off.
        await run_in_threadpool(jobs.wait, store, user, task_id, job_id, app.state.material_worker)
        return read(user, task_id)

    @app.post("/api/enterprise/input-tasks/{task_id}/files")
    async def upload(
        task_id: str, request: Request, session: str | None = Cookie(default=None, alias="taxpearls_session")
    ):
        user = actor(session)
        view = batches.read(get_store(), user, task_id, current_only=True,
                            observe_history=False)
        payload = deepcopy(latest(view, writable=True))
        try:
            async with multipart(
                request,
                total_limit=batches.MAX_TOTAL + 1024 * 1024,
                max_files=20,
                max_fields=4,
                material_scope=user["org_id"],
                material_store=get_store(), material_actor=user,
            ) as form:
                kind, raw_revision, mode = (
                    form.get("material_type"),
                    form.get("expected_revision"),
                    form.get("mapping_mode", "local"),
                )
                ocr = form.get("ocr", "0")
                if (
                    not isinstance(kind, str)
                    or kind not in core_materials.ALLOWED_FORMATS
                    or not isinstance(raw_revision, str)
                    or not raw_revision.isdecimal()
                    or not isinstance(mode, str)
                    or mode not in {"local", "ai"}
                ):
                    raise InputError("上传类型、版本或映射方式无效。")
                if ocr not in {"0", "1"}:
                    raise InputError("OCR授权须为0或1。")
                uploads = []
                names = {}
                for _, file in form.multi_items():
                    if isinstance(file, UploadFile):
                        name = file.filename or "未命名"
                        stored_name = secrets.token_hex(8) + "__" + name
                        names[stored_name] = name
                        uploads.append((stored_name, await file.read()))
                if not uploads:
                    raise InputError("请选择至少一个文件。")
                if sum(not file["deleted_at"] for file in view["files"]) + len(uploads) > 20:
                    raise InputError("一个任务最多保留20份资料，请拆分检查任务。")
                allowed = core_materials.ALLOWED_FORMATS
                if any(name.rsplit(".", 1)[-1].lower() not in allowed[kind] for name in names.values()):
                    raise InputError("该槽位不支持此文件格式。")
                revision = int(raw_revision)
                if revision != view["revision"]:
                    raise AccessDenied("任务版本已变化，请重新读取。", 409)
                def validate_batch():
                    material_format_guard.check(uploads, wait=True)
                    for stored_name, raw in uploads:
                        core_materials.validate_upload_content(raw, names[stored_name], kind)
                await run_in_threadpool(validate_batch)
                # Preserve raw inputs first. A parser failure can never erase a received original.
                payload["processing"] = {**payload["processing"], "status": "parsing"}
                payload["_incoming_source_options"] = {
                    key: {"material_type": kind, "original_name": name, "ocr": ocr == "1"}
                    for key, name in names.items()
                }
            return await processing_response(request, user, task_id, revision, ai=mode == "ai",
                                             payload=payload, uploads=uploads)
        except (InputError, batches.MaterialStorageError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/enterprise/input-tasks/{task_id}/prepare")
    async def prepare(
        task_id: str, request: Request, session: str | None = Cookie(default=None, alias="taxpearls_session")
    ):
        user = actor(session)
        value = await body(request)
        try:
            if set(value) - {"expected_revision", "applicable_forms", "source_options", "mapping_mode", "policy_input", "vat_review", "reinspection", "confirm_review", "change_reason"}:
                raise InputError("请求包含未知字段。")
            view = batches.read(get_store(), user, task_id, current_only=True)
            payload = deepcopy(latest(view, writable=True))
            revision = value.get("expected_revision")
            if type(revision) is not int or revision != view["revision"]:
                raise AccessDenied("任务版本已变化，请重新读取。", 409)
            from webapp import reinspection
            if 'reinspection' in value or 'confirm_review' in value:
                if len(value) != 2:
                    raise InputError('复检、确认和其他修改须分开提交。')
                if 'reinspection' in value:
                    review = reinspection.request(payload, value['reinspection'])
                    return await processing_response(request, user, task_id, revision, review=review)
                await run_in_threadpool(reinspection.confirm, get_store(), user, task_id, revision, payload, value['confirm_review'])
                return read(user, task_id)
            if 'policy_input' in value:
                from src import policies
                payload['policy_input'] = policies.normalize(value['policy_input'])
            if "applicable_forms" in value:
                payload["task"]["applicable_forms"] = forms(value["applicable_forms"])
            changes = value.get("source_options", {})
            if not isinstance(changes, dict) or set(changes) - set(payload["source_options"]):
                raise InputError("只能核对本任务已保存的文件。")
            for file_id, change in changes.items():
                if not isinstance(change, dict) or set(change) - {
                    "confirmed_metadata",
                    "excluded",
                    "source_reviewed",
                    "ocr",
                    "invoice_statuses",
                    "invoice_directions",
                    "record_corrections",
                    "corrections_fingerprint",
                }:
                    raise InputError("资料核对项无效。")
                meta = change.get("confirmed_metadata", {})
                if isinstance(meta, dict) and any(not isinstance(v, str) for v in meta.values()):
                    raise InputError("核对信息须为文本。")
                if not isinstance(meta, dict) or set(meta) - {
                    "unit",
                    "period_start",
                    "period_end",
                    "form_type",
                    "direction",
                }:
                    raise InputError("核对信息含未知字段。")
                if (
                    meta.get("unit") not in {None, "", "元", "千元", "万元", "亿元"}
                    or meta.get("form_type") not in {None, "", "main", "supplement"}
                ):
                    raise InputError("核对单位或表单无效。")
                if meta.get("direction"):
                    raise InputError("发票进销项方向由系统逐票判断，不支持整份文件统一设置。")
                if "direction" in meta:
                    meta = {key: item for key, item in meta.items() if key != "direction"}
                    change["confirmed_metadata"] = meta
                if meta.get("period_start") or meta.get("period_end"):
                    if not all(isinstance(meta.get(k), str) for k in ["period_start", "period_end"]):
                        raise InputError("核对期间须为起止日期文本。")
                    if date.fromisoformat(meta.get("period_start", "")) > date.fromisoformat(
                        meta.get("period_end", "")
                    ):
                        raise InputError("核对期间起止倒置。")
                if "excluded" in change and type(change["excluded"]) is not bool:
                    raise InputError("排除标记须为布尔值。")
                if any(k in change and type(change[k]) is not bool for k in ["source_reviewed", "ocr"]):
                    raise InputError("来源核对与OCR授权须为布尔值。")
                statuses = change.get("invoice_statuses", {})
                if not isinstance(statuses, dict):
                    raise InputError("发票状态核对无效。")
                document = next((d for d in payload["documents"] if d["id"] == file_id), None)
                records = {r["id"]: r for r in document["records"]} if document else {}
                options = payload["source_options"][file_id]
                if 'corrections_fingerprint' in change and 'record_corrections' not in change:
                    raise InputError('识别版本须与人工修正一同提交。')
                if "record_corrections" in change:
                    from webapp.core_material_jobs import validate_corrections, correction_fingerprint
                    if not document or change.get('corrections_fingerprint') != correction_fingerprint(document):
                        raise InputError('识别版本已变化，请重新读取后修改。')
                    change['record_corrections'] = validate_corrections(document, change['record_corrections'])
                directions = change.get("invoice_directions", options.get("invoice_directions", {}))
                if "invoice_directions" in change and (not isinstance(directions, dict) or (directions and options["material_type"] != "invoice_detail") or set(directions) - set(records)):
                    raise InputError("只能核对当前文件已识别的逐票进销项方向。")
                if any(not isinstance(item, str) or item not in {"", "input", "output"} for item in directions.values()):
                    raise InputError("逐票进销项方向无效。")
                if statuses and (options["material_type"] != "invoice_detail" or not (options["original_name"].lower().endswith(".pdf") or (document or {}).get("ticket_workbook")) or set(statuses) - set(records)):
                    raise InputError("只能核对当前文件已识别的票面状态。")
                for record_id, status in statuses.items():
                    if not isinstance(status, dict) or set(status) - {"red_letter_status", "void_status"} or any(
                        not isinstance(v, str) for v in status.values()
                    ) or status.get("red_letter_status", "") not in {"", "红字", "蓝字"} or status.get("void_status", "") not in {"", "正常", "未作废", "作废", "已作废"}:
                        raise InputError("发票红蓝字或作废状态无效。")
                    for key, new_value in status.items():
                        original = records[record_id].get("parsed_invoice_statuses", records[record_id]).get(key)
                        if original and new_value and original != new_value:
                            raise InputError("核对状态与票面识别值冲突，请核对或排除此原件。")
                if (
                    (meta != options.get("confirmed_metadata", {}) or statuses != options.get("invoice_statuses", {})
                     or directions != options.get("invoice_directions", {})
                     or change.get('record_corrections', options.get('record_corrections', {})) != options.get('record_corrections', {}))
                    and "source_reviewed" not in change
                ):
                    change["source_reviewed"] = False
                payload["source_options"][file_id].update(change)
            mode = value.get("mapping_mode", "local")
            if not isinstance(mode, str) or mode not in {"local", "ai"}:
                raise InputError("映射方式无效。")
            review_values = None
            if 'vat_review' in value:
                from webapp.knowledge_evidence import VATReviewBody
                from src import vat_reconciliation as vat
                if not isinstance(value['vat_review'], dict):
                    raise InputError('增值税取数核对须为结构化字段。')
                checked = VATReviewBody.model_validate({**value['vat_review'], 'expected_revision': revision})
                review_values = checked.model_dump(exclude={'expected_revision'})
                vat.make_review(payload, review_values, user['id'], members.now())
            for opts in payload['source_options'].values():
                if not opts.get('excluded') and opts.get('excluded_reviews'):
                    payload.setdefault('pending_reviews', {}).update(opts.pop('excluded_reviews'))
            for token, pending in list(payload.get('pending_reviews', {}).items()):
                opts = payload['source_options'][pending['file_id']]
                if opts.get('excluded'):
                    opts.setdefault('excluded_reviews', {})[token] = payload['pending_reviews'].pop(token)
                    if payload.get('reinspection', {}).get('id') == token:
                        payload.pop('reinspection')
                elif opts.get('record_corrections') != latest(view)['source_options'][pending['file_id']].get('record_corrections'):
                    raise InputError('存在待复核字段，请先复检并确认，或替换为清晰原件。')
            log = reinspection.audit_changes(latest(view), payload, value.get('change_reason', '人工核对原件'))
            return await processing_response(request, user, task_id, revision, ai=mode == "ai", payload=payload,
                                             vat_review=review_values, change_log=log)
        except (InputError, ValueError, batches.MaterialStorageError) as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/enterprise/input-tasks/{task_id}/identity-validation")
    async def validate_identity(task_id: str, request: Request, session: str | None = Cookie(default=None, alias="taxpearls_session")):
        user, store = actor(session), get_store()
        value = await body(request)
        try:
            if set(value) - {*core_materials.SCOPE_FIELDS, "range_kind", "fields", "expected_revision"}:
                raise InputError("请求包含未知字段。")
            fields = value.get("fields")
            if (not isinstance(fields, list) or not fields or len(fields) > 4
                    or any(not isinstance(key, str) or key not in core_materials.SCOPE_FIELDS for key in fields)
                    or len(set(fields)) != len(fields)):
                raise InputError("请选择需要校验的企业信息字段。")
            period_selected = "start_date" in fields or "end_date" in fields
            if period_selected and not {"start_date", "end_date"}.issubset(fields):
                raise InputError("请同时选择检查起始日和终止日。")
            with store.connect() as db:
                db.execute("BEGIN")
                batch = batches._authorize(db, user, task_id)
                if not db.execute("SELECT 1 FROM core_input_tasks WHERE id=?", (task_id,)).fetchone():
                    raise AccessDenied("这不是基础资料处理任务。", 404)
                if type(value.get("expected_revision")) is not int or value["expected_revision"] != batch["revision"]:
                    raise AccessDenied("任务版本已变化，请重新读取。", 409)
                row = db.execute("SELECT * FROM material_revisions WHERE batch_id=? AND revision=?",
                                 (task_id, batch["revision"])).fetchone()
                if not row:
                    raise AccessDenied("当前任务版本不存在，请重新读取。", 409)
                payload = json.loads(batches._open(row["payload_cipher"], batches._context(
                    batch["org_id"], task_id, "revision:" + row["kind"], row["revision"])))
            task = scope_values(value)
            errors = core_materials.scope_identity_errors(task, payload.get("documents", []), invoices=False)
            errors.update(core_materials.identity_field_errors(task))
            if period_selected:
                errors.update({key: message for key, message in core_materials.scope_errors(task).items()
                               if key in {"start_date", "end_date", "range_kind"}})
                if not any(p["start_date"] == task["start_date"] and p["end_date"] == task["end_date"]
                           for p in core_materials.scope_period_candidates(payload["task"])):
                    errors.setdefault("end_date", "所选区间不是当前材料中的完整期间候选，请重新读取并核对。")
            errors = {key: message for key, message in errors.items() if key in fields}
            if period_selected and core_materials.range_error(task):
                errors["range_kind"] = core_materials.range_error(task)
            return {"valid": not errors, "errors": errors}
        except (InputError, ValueError, batches.MaterialStorageError) as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/enterprise/input-tasks/{task_id}/scope")
    async def update_scope(task_id: str, request: Request, session: str | None = Cookie(default=None, alias="taxpearls_session")):
        user, store = actor(session), get_store()
        value = await body(request)
        try:
            if set(value) - {
                *core_materials.SCOPE_FIELDS,
                "range_kind",
                "taxpayer_type",
                "client_id",
                "expected_revision",
                "confirm",
            }:
                raise InputError("请求包含未知字段。")
            if "confirm" in value and type(value["confirm"]) is not bool:
                raise InputError("确认标记须为布尔值。")
            view = batches.read(store, user, task_id, current_only=True)
            if value.get("expected_revision") != view["revision"]:
                raise AccessDenied("任务版本已变化，请重新读取。", 409)
            payload = deepcopy(latest(view, writable=True))
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                batch = batches._authorize(db, user, task_id)
                if type(value.get("expected_revision")) is not int or value["expected_revision"] != batch["revision"]:
                    raise AccessDenied("任务版本已变化，请重新读取。", 409)
                task = payload["task"]
                previous_task = deepcopy(task)
                fields = scope_values(value)
                for key, val in fields.items():
                    if key != "range_kind" and val != (task.get(key) or ""):
                        if val:
                            task.setdefault("scope_origins", {})[key] = {"kind": "manual"}
                        elif isinstance(task.get("scope_origins"), dict):
                            task["scope_origins"].pop(key, None)
                task.update(fields)
                range_changed = (
                    previous_task.get("start_date") != task.get("start_date")
                    or previous_task.get("end_date") != task.get("end_date")
                    or core_materials.effective_range_kind(previous_task)
                    != core_materials.effective_range_kind(task)
                )
                if range_changed:
                    # Keep a bounded user-visible trail. The previous revisions
                    # (originals, old processing and frozen reports) are retained
                    # separately and are not used to confirm the new range.
                    history = task.setdefault("scope_history", [])
                    history.append({
                        "start_date": previous_task.get("start_date", ""),
                        "end_date": previous_task.get("end_date", ""),
                        "range_kind": core_materials.effective_range_kind(previous_task),
                        "recorded_at": members.now(),
                    })
                    del history[:-20]
                    task["scope_revision"] = int(task.get("scope_revision") or 0) + 1
                task["scope_confirmed"] = False
                payload["processing"] = core_materials.prepare(task, payload["documents"])
                errors = scope_errors(payload)
                confirm = value.get("confirm", False) and not errors
                company = company_for(db, store, user, task, value.get("client_id"), create=confirm)
                task["company_id"] = company["id"] if company else batch["client_id"]
                task["scope_confirmed"] = confirm
                payload["processing"] = core_materials.prepare(task, payload["documents"])
                if any(previous_task.get(key, "") != task.get(key, "") for key in (*core_materials.SCOPE_FIELDS, "taxpayer_type")):
                    if previous_task.get("taxpayer_type", "") != task.get("taxpayer_type", "") and payload.get("tax_checks"):
                        from webapp.knowledge_evidence import task_check_ids
                        allowed = task_check_ids(payload)
                        if allowed is not None:
                            # Earlier revisions retain the results from the previous taxpayer scope.
                            payload["tax_checks"] = {rid: slot for rid, slot in payload["tax_checks"].items()
                                                     if rid in allowed}
                    for slot in payload.get("tax_checks", {}).values():
                        slot.setdefault("input_scope", {key: previous_task[key] for key in core_materials.SCOPE_FIELDS})
                        slot["stale"] = True
                    if "tax_checks" in payload:
                        from webapp.core_reports import summary
                        payload["tax_check_summary"] = summary(payload["tax_checks"])
                if task != previous_task:
                    db.execute("UPDATE material_batches SET client_id=? WHERE id=?", (task["company_id"], task_id))
                    batches._append(db, batch, user, "edit", payload)
            return read(user, task_id)
        except (InputError, ValueError, batches.MaterialStorageError) as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/enterprise/input-tasks/{task_id}/originals/{file_id}")
    def original(task_id: str, file_id: str, preview: bool = False, sheet: int = 0, page: int = 1, position: str = "",
                 session: str | None = Cookie(default=None, alias="taxpearls_session")):
        user = actor(session)
        value = read(user, task_id)
        _, raw = batches.original(get_store(), user, task_id, file_id)
        name = value["source_options"][file_id]["original_name"]
        extension = name.rsplit(".", 1)[-1].lower()
        if preview and extension in {"xls", "xlsx"}:
            from webapp.workbook_preview import workbook_preview
            return workbook_preview(name, raw, sheet, page, position)
        media = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
        inline_type = media.get(extension) if preview else None
        return Response(
            raw,
            media_type=inline_type or "application/octet-stream",
            headers={
                "Content-Disposition": ("inline" if inline_type else "attachment") + "; filename*=UTF-8''" + quote(name, safe=""),
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
