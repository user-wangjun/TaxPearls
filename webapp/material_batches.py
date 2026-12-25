"""Encrypted, versioned enterprise evidence. No automatic retention deletion.

This repository is independent of the legacy in-memory upload draft. Public
routes must not accept client-supplied extraction/confirmation events verbatim.
All sensitive payloads use object-specific authenticated encryption, including
file names and edit history. Keys are not stored alongside the database.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import binascii
import hashlib
import json
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src import material_format_guard
from src.input_errors import InputError

from webapp.access import AccessDenied, audit_row, current_actor
from webapp import members, material_operations as operations

ROLES = {'org_admin', 'accountant'}
MAX_FILE = 50 * 1024 * 1024
MAX_TOTAL = 200 * 1024 * 1024
MAX_RECORD = 64 * 1024 * 1024
MAX_FILES = 60


class MaterialStorageError(ValueError):
    """Safe diagnostics that never include payloads or key material."""


def migrate(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS material_batches (
            id TEXT PRIMARY KEY, org_id TEXT NOT NULL,
            owner_id TEXT NOT NULL REFERENCES users(id),
            client_id TEXT REFERENCES clients(id),
            revision INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_material_batches_org
            ON material_batches(org_id,owner_id);
        CREATE TABLE IF NOT EXISTS material_originals (
            id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES material_batches(id),
            uploaded_by TEXT NOT NULL REFERENCES users(id), uploaded_at TEXT NOT NULL,
            metadata_cipher BLOB NOT NULL, bytes_cipher BLOB,
            deleted_at TEXT, deleted_by TEXT REFERENCES users(id),
            CHECK ((bytes_cipher IS NULL) = (deleted_at IS NOT NULL))
        );
        CREATE INDEX IF NOT EXISTS idx_material_originals_batch ON material_originals(batch_id);
        CREATE TABLE IF NOT EXISTS material_revisions (
            batch_id TEXT NOT NULL REFERENCES material_batches(id), revision INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('analysis','edit','confirmation','material_change')),
            payload_cipher BLOB NOT NULL, created_by TEXT NOT NULL REFERENCES users(id),
            created_at TEXT NOT NULL, PRIMARY KEY(batch_id,revision)
        );
        CREATE TABLE IF NOT EXISTS core_task_summaries (
            batch_id TEXT PRIMARY KEY REFERENCES material_batches(id) ON DELETE CASCADE,
            revision INTEGER NOT NULL, summary_cipher BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS material_events (
            id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES material_batches(id),
            action TEXT NOT NULL, detail_cipher BLOB NOT NULL,
            actor_id TEXT NOT NULL REFERENCES users(id), created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS material_executions (
            batch_id TEXT NOT NULL REFERENCES material_batches(id), analysis_revision INTEGER NOT NULL,
            confirmation_revision INTEGER NOT NULL, audit_id TEXT NOT NULL UNIQUE REFERENCES audits(id),
            PRIMARY KEY(batch_id,analysis_revision),
            FOREIGN KEY(batch_id,confirmation_revision) REFERENCES material_revisions(batch_id,revision)
        );
    ''')
    operations.migrate(db)
    columns = {row[1] for row in db.execute('PRAGMA table_info(material_events)')}
    for name, definition in [('job_id','TEXT'), ('revision','INTEGER'), ('system','INTEGER NOT NULL DEFAULT 0'), ('seq','INTEGER')]:
        if name not in columns:
            db.execute(f'ALTER TABLE material_events ADD COLUMN {name} {definition}')
    db.execute('UPDATE material_events SET seq=rowid WHERE seq IS NULL')
    db.execute('CREATE UNIQUE INDEX IF NOT EXISTS material_events_batch_seq ON material_events(batch_id,seq)')
    db.execute('CREATE INDEX IF NOT EXISTS material_events_job ON material_events(job_id,seq)')
    db.execute("CREATE INDEX IF NOT EXISTS material_completed ON material_events(batch_id,revision) WHERE action='core_complete'")
    from webapp import material_jobs
    material_jobs.migrate(db)


def _key():
    try:
        raw = base64.b64decode(os.getenv('TAXPEARLS_MATERIAL_KEY', ''), validate=True)
    except (ValueError, binascii.Error):
        raw = b''
    if len(raw) != 32:
        raise MaterialStorageError('原件留存须配置独立 TAXPEARLS_MATERIAL_KEY（32 字节随机密钥的 Base64）。')
    return raw


def _context(org, batch, kind, object_id):
    return json.dumps(['TaxPearls-material-v1', org, batch, kind, str(object_id)],
                      separators=(',', ':'), ensure_ascii=True).encode()


def _seal(raw, context):
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(_key()).encrypt(nonce, raw, context)


def _open(cipher, context):
    key = _key()
    try:
        return AESGCM(key).decrypt(cipher[:12], cipher[12:], context)
    except (InvalidTag, ValueError, TypeError):
        raise MaterialStorageError('材料完整性校验失败或密钥不匹配，请核查密钥与备份。') from None


def _json(value):
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode()
    except (TypeError, ValueError):
        raise MaterialStorageError('材料记录须为有限数值的 JSON 数据。') from None
    if len(encoded) > MAX_RECORD:
        raise MaterialStorageError('材料记录超过 8MB。')
    return encoded


def _authorize(db, actor, batch_id):
    current_actor(db, actor, ROLES)
    batch = db.execute('SELECT * FROM material_batches WHERE id=? AND org_id=?',
                       (batch_id, actor['org_id'])).fetchone()
    if not batch:
        raise AccessDenied()
    client = None
    if batch['client_id']:
        client = db.execute('SELECT accountant_id FROM clients WHERE id=? AND org_id=?',
                            (batch['client_id'], actor['org_id'])).fetchone()
        if not client:
            raise AccessDenied()
    if actor['role'] == 'accountant':
        if batch['client_id']:
            if client['accountant_id'] != actor['id']:
                raise AccessDenied()
        elif batch['owner_id'] != actor['id']:
            raise AccessDenied()
    return batch


def _event(db, batch, actor, action, detail, *, job_id=None, revision=None, system=False):
    event_id, stamp = secrets.token_hex(16), members.now()
    operation_id = operations.committed(db, actor, batch, action)
    if operation_id:
        detail = {**detail, 'operation_id': operation_id}
    cipher = _seal(_json(detail), _context(batch['org_id'], batch['id'], 'event:' + action, event_id))
    sequence = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM material_events WHERE batch_id=?',(batch['id'],)).fetchone()[0]
    db.execute('INSERT INTO material_events(id,batch_id,action,detail_cipher,actor_id,created_at,job_id,revision,system,seq) VALUES (?,?,?,?,?,?,?,?,?,?)',
               (event_id, batch['id'], action, cipher, actor['id'], stamp,job_id,
                revision if revision is not None else batch['revision'],int(system),sequence))
    # Only opaque identifiers enter the shared operations log. Sensitive
    # detail is accessible through this batch's current business permission.
    members.log(db, actor, 'material_' + action, 'material_batch', batch['id'], 'event=' + event_id)
    return event_id


def validate_uploads(uploads, *, wait=False):
    if not isinstance(uploads, list) or not 1 <= len(uploads) <= MAX_FILES:
        raise MaterialStorageError('请选择 1–60 份原始材料。')
    total = 0
    for entry in uploads:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            raise MaterialStorageError('原始材料格式无效。')
        name, raw = entry
        if not isinstance(name, str) or not name.strip() or len(name) > 255 or not isinstance(raw, bytes):
            raise MaterialStorageError('原始材料文件名或字节格式无效。')
        if not 0 < len(raw) <= MAX_FILE:
            raise MaterialStorageError('单份原始材料须非空且不超过 10MB。')
        total += len(raw)
    if total > MAX_TOTAL:
        raise MaterialStorageError('原始材料合计不超过 50MB。')
    try:
        checked = material_format_guard.check(uploads, wait=wait)
    except InputError as exc:
        raise MaterialStorageError(str(exc)) from None
    return {name: ({'version': 'material-formats-v1', 'type': 'zip', 'status': 'passed',
                   'members_checked': True, 'members': [{'name': member, 'info': info}
                       for member, _, info in checked if member.startswith(name + '/')]} if name.lower().endswith('.zip')
                  else next(info for member, _, info in checked if member == name))
            for name, _ in uploads}


def prepare_files(org_id, batch_id, uploads, format_checks):
    prepared = []
    for name, raw in uploads:
        file_id = secrets.token_hex(16)
        metadata = {'name': name, 'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(),
                    'format_check': format_checks.get(name)}
        prepared.append((file_id, metadata,
            _seal(_json(metadata), _context(org_id, batch_id, 'metadata', file_id)),
            _seal(raw, _context(org_id, batch_id, 'original', file_id))))
    return prepared


def _files(db, batch, actor, uploads, payload=None, *, format_checks=None, prepared=None):
    files = []
    if prepared is None:
        prepared = prepare_files(batch['org_id'], batch['id'], uploads, format_checks or {})
    for file_id, metadata, metadata_cipher, bytes_cipher in prepared:
        name = metadata['name']
        db.execute('INSERT INTO material_originals VALUES (?,?,?,?,?,?,NULL,NULL)',
                   (file_id, batch['id'], actor['id'], members.now(),
                    metadata_cipher, bytes_cipher))
        files.append({'id': file_id, **metadata})
        if payload is not None:
            incoming = payload.get('_incoming_source_options', {}).get(name)
            if payload.get('core_task') and incoming:
                payload['source_options'][file_id] = incoming
            for doc in payload['documents']:
                if not doc.get('original_id') and doc.get('original_upload_name') == name:
                    doc['original_id'] = file_id
    return files


def create(store, actor, uploads, client_id=None, *, initial_payload=None):
    """Retain original upload bytes atomically; never deduplicate across tenants."""
    format_checks = validate_uploads(uploads)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current_actor(db, actor, ROLES)
        if client_id is not None:
            client = db.execute('SELECT * FROM clients WHERE id=? AND org_id=?',
                                (client_id, actor['org_id'])).fetchone()
            if not client or actor['role'] == 'accountant' and client['accountant_id'] != actor['id']:
                raise AccessDenied()
        batch_id, stamp = secrets.token_hex(16), members.now()
        db.execute('INSERT INTO material_batches VALUES (?,?,?,?,0,?)',
                   (batch_id, actor['org_id'], actor['id'], client_id, stamp))
        batch = _authorize(db, actor, batch_id)
        files = _files(db, batch, actor, uploads, initial_payload, format_checks=format_checks)
        _event(db, batch, actor, 'upload', {'files': files})
        revision = 0
        if initial_payload is not None:
            revision = _append(db, batch, actor, 'analysis', initial_payload)
    return {'id': batch_id, 'revision': revision, 'files': files}


def supplement(store, actor, batch_id, expected_revision, uploads, payload):
    format_checks = validate_uploads(uploads)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        batch = _authorize(db, actor, batch_id)
        if type(expected_revision) is not int or batch['revision'] != expected_revision:
            raise AccessDenied('材料已变化，请重新读取后补传。', 409)
        files = _files(db, batch, actor, uploads, payload, format_checks=format_checks)
        payload.pop('_incoming_source_options', None)
        _event(db, batch, actor, 'supplement', {'files': files, 'previous_revision': expected_revision})
        return _append(db, batch, actor, 'analysis', payload)


def authorize_client(store, actor, client_id):
    """Cheap authorization BEFORE parsing or paid model calls; recheck at write."""
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE' if operations.ACTIVE.get() else 'BEGIN')
        current_actor(db, actor, ROLES)
        if client_id:
            row = db.execute('SELECT accountant_id FROM clients WHERE id=? AND org_id=?',
                             (client_id, actor['org_id'])).fetchone()
            if not row or actor['role'] == 'accountant' and row['accountant_id'] != actor['id']:
                raise AccessDenied()
        operations.bind_client(db, actor, client_id)


def _scope(actor):
    where = 'b.org_id=? AND (b.client_id IS NULL OR c.org_id=b.org_id)'
    args = [actor['org_id']]
    if actor['role'] == 'accountant':
        where += ' AND ((b.client_id IS NULL AND b.owner_id=?) OR c.accountant_id=?)'
        args.extend([actor['id'], actor['id']])
    return where, args


# COALESCE avoids reading the large revision blob when the current summary exists.
# Pre-migration tasks keep working without a write or a backfill on the read path.
SUMMARY_JOIN = """ LEFT JOIN core_task_summaries s ON s.batch_id=b.id AND s.revision=b.revision """
SUMMARY_COLUMNS = """r.kind,s.revision AS summary_revision,COALESCE(s.summary_cipher,r.payload_cipher) AS list_cipher"""


def task_summary(payload):
    if not payload or not payload.get('core_task'):
        return None
    from webapp.core_reports import summary
    return {'task': payload['task'], 'completion': payload.get('completion'),
            'status': 'archived' if payload.get('completion') else payload['processing']['status'],
            'checks': summary(payload.get('tax_checks', {}))}


def read_task_summary(row, org):
    if row['list_cipher'] is None:
        return None
    compact = row['summary_revision'] is not None
    kind = ('task-summary:' if compact else 'revision:') + row['kind']
    value = json.loads(_open(row['list_cipher'], _context(org, row['id'], kind, row['revision'])))
    return value if compact else task_summary(value)


def listing(store, actor, *, workflow='all', include_latest=False, summaries=False, scope_key=None):
    """Read authorized metadata and optionally the current payload in one snapshot.

    Listing is not an evidence-detail view: do not append view events or load
    original metadata/history. Decrypt only the selected current versions after
    releasing the read transaction.
    """
    with store.connect() as db:
        db.execute('BEGIN')
        current_actor(db, actor, ROLES)
        where, args = _scope(actor)
        if workflow in {'core', 'legacy'}:
            where += (' AND EXISTS' if workflow == 'core' else ' AND NOT EXISTS') + ' (SELECT 1 FROM core_input_tasks ci WHERE ci.id=b.id)'
        join_scope = ''
        if scope_key:
            join_scope = ' LEFT JOIN core_task_scopes ts ON ts.batch_id=b.id'
            where += ' AND (ts.scope_key=? OR ts.scope_key IS NULL)'
            args.append(scope_key)
        columns, join = 'b.id,b.revision,b.created_at', ''
        if include_latest or summaries:
            join = ' LEFT JOIN material_revisions r ON r.batch_id=b.id AND r.revision=b.revision'
            if summaries:
                columns += ',b.org_id,' + SUMMARY_COLUMNS
                join += SUMMARY_JOIN
            else:
                columns += ',b.org_id,r.kind,r.payload_cipher'
        rows = [dict(r) for r in db.execute('SELECT ' + columns + ' FROM material_batches b '
            'LEFT JOIN clients c ON c.id=b.client_id' + join_scope + join + ' WHERE ' + where + ' ORDER BY b.rowid DESC LIMIT 100', args)]
    if summaries:
        return [dict(id=row['id'], revision=row['revision'], created_at=row['created_at'], **value)
                for row in rows if (value := read_task_summary(row, row['org_id']))]
    if include_latest:
        for row in rows:
            cipher, org, kind = row.pop('payload_cipher'), row.pop('org_id'), row.pop('kind')
            row['payload'] = None if cipher is None else json.loads(
                _open(cipher, _context(org, row['id'], 'revision:' + kind, row['revision'])))
    return rows


def _require_active_core(db, batch, *, reopening=False):
    if batch['revision']:
        previous = db.execute('SELECT r.kind,r.payload_cipher FROM material_revisions r JOIN core_input_tasks ci ON ci.id=r.batch_id WHERE r.batch_id=? AND r.revision=?',
                              (batch['id'], batch['revision'])).fetchone()
        if previous:
            saved = json.loads(_open(previous['payload_cipher'], _context(
                batch['org_id'], batch['id'], 'revision:' + previous['kind'], batch['revision'])))
            if saved.get('completion') and not reopening:
                raise AccessDenied('任务已完成并归档，请先重新打开任务。', 409)


def _append(db, batch, actor, kind, payload, *, job_id=None, lifecycle=None):
    _require_active_core(db, batch, reopening=lifecycle == 'reopen')
    if lifecycle in {'complete', 'reopen'}:
        # Lifecycle revisions preserve the exact checked evidence and frozen report.
        revision = _save_revision(db, batch, actor, kind, payload, job_id=job_id, event_action="core_" + lifecycle)
        from webapp import core_record_index
        core_record_index.index_payload(db, batch, payload, revision)
        return revision
    if payload.get('core_task'):
        from webapp import core_record_index
        core_record_index.compare(db, batch, actor, payload, revision=batch['revision'] + 1)
    prepare_revision(payload)
    return _save_revision(db, batch, actor, kind, payload, job_id=job_id)


def prepare_revision(payload):
    """Normalize evidence before sealing; queue reducers call this outside a write."""
    if payload.get('core_task'):
        from src.rule_bindings import restore
        restore(payload)
    if payload.get('core_task') and payload.get('tax_checks'):
        from src.kg_retrieval.metrics import mark_stale
        mark_stale(payload)
        for review in payload.get('pending_reviews', {}).values():
            for rid in review['affected'] or payload['tax_checks']:
                if rid in payload['tax_checks']:
                    payload['tax_checks'][rid]['stale'] = True
        from webapp.core_reports import summary
        payload['tax_check_summary'] = summary(payload['tax_checks'])


def _save_revision(db, batch, actor, kind, payload, *, job_id=None, event_action=None, cipher=None):
    revision = batch['revision'] + 1
    if cipher is None:
        cipher = _seal(_json(payload), _context(batch['org_id'], batch['id'], 'revision:' + kind, revision))
    db.execute('INSERT INTO material_revisions VALUES (?,?,?,?,?,?)',
               (batch['id'], revision, kind, cipher, actor['id'], members.now()))
    if payload.get('core_task'):
        context = _context(batch['org_id'], batch['id'], 'task-summary:' + kind, revision)
        compact = _seal(_json(task_summary(payload)), context)
        db.execute('''INSERT INTO core_task_summaries(batch_id,revision,summary_cipher) VALUES (?,?,?)
                      ON CONFLICT(batch_id) DO UPDATE SET revision=excluded.revision,
                      summary_cipher=excluded.summary_cipher''', (batch['id'], revision, compact))
    db.execute('UPDATE material_batches SET revision=? WHERE id=?', (revision, batch['id']))
    _event(db, batch, actor, event_action or kind, {'revision': revision}, revision=revision,job_id=job_id,system=job_id is not None)
    return revision


def append_revision(store, actor, batch_id, expected_revision, kind, payload):
    """CAS protects edits/confirmation from stale tabs. Revisions never overwrite."""
    if kind not in {'analysis', 'edit', 'confirmation'} or not isinstance(payload, dict):
        raise MaterialStorageError('材料版本类型或内容无效。')
    if type(expected_revision) is not int or expected_revision < 0:
        raise MaterialStorageError('材料版本号无效。')
    _json(payload)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        batch = _authorize(db, actor, batch_id)
        if batch['revision'] != expected_revision:
            raise AccessDenied('材料已变化，请重新读取并核对当前版本。', 409)
        revision = _append(db, batch, actor, kind, payload)
    return revision


def _read_snapshot(store, actor, batch_id, *, current_only, observe_history=True):
    """Snapshot reads and decryption never occupy the SQLite writer."""
    with store.connect() as db:
        db.execute('BEGIN')
        batch = dict(_authorize(db, actor, batch_id))
        from webapp import material_jobs
        jobs = material_jobs.listing(db, batch_id)
        executions = [dict(row) for row in db.execute(
            'SELECT * FROM material_executions WHERE batch_id=? ORDER BY analysis_revision', (batch_id,))]
        originals = [dict(row) for row in db.execute(
            'SELECT * FROM material_originals WHERE batch_id=? ORDER BY uploaded_at,rowid', (batch_id,))]
        versions = [dict(row) for row in db.execute(
            'SELECT * FROM material_revisions WHERE batch_id=?' + (' AND revision=?' if current_only else '') + ' ORDER BY revision',
            (batch_id, batch['revision']) if current_only else (batch_id,))]
        events = [] if current_only else [dict(row) for row in db.execute(
            'SELECT * FROM material_events WHERE batch_id=? ORDER BY seq', (batch_id,))]
    result = {**batch, 'files': [], 'versions': [], 'events': [], 'jobs': jobs, 'executions': executions}
    for row in originals:
        metadata = json.loads(_open(row['metadata_cipher'], _context(batch['org_id'], batch_id, 'metadata', row['id'])))
        result['files'].append({'id': row['id'], **metadata, 'uploaded_by': row['uploaded_by'],
                                'uploaded_at': row['uploaded_at'], 'deleted_at': row['deleted_at']})
    for row in versions:
        payload = json.loads(_open(row['payload_cipher'], _context(batch['org_id'], batch_id, 'revision:' + row['kind'], row['revision'])))
        result['versions'].append({'revision': row['revision'], 'kind': row['kind'], 'payload': payload,
                                  'created_by': row['created_by'], 'created_at': row['created_at']})
    for row in events:
        detail = json.loads(_open(row['detail_cipher'], _context(batch['org_id'], batch_id, 'event:' + row['action'], row['id'])))
        result['events'].append({'action': row['action'], 'detail': detail, 'seq': row['seq'],
                                'job_id': row['job_id'], 'revision': row['revision'], 'system': bool(row['system']),
                                'actor_id': row['actor_id'], 'created_at': row['created_at']})
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current = _authorize(db, actor, batch_id)
        if current['revision'] != batch['revision']:
            raise AccessDenied('材料已变化，请重新读取。', 409)
        if (observe_history and result['versions']
                and result['versions'][-1]['payload'].get('core_task')):
            from webapp import core_record_index
            core_record_index.observe(db, current, actor, result['versions'][-1]['payload'])
        _event(db, current, actor, 'view', {'revision': batch['revision']})
    return result


def read(store, actor, batch_id, *, current_only=False, observe_history=True):
    return _read_snapshot(store, actor, batch_id, current_only=current_only,
                          observe_history=observe_history)


def read_current(store, actor, batch_id, *, observe_history=True):
    """Read the current version without entering the full-history API."""
    return _read_snapshot(store, actor, batch_id, current_only=True,
                          observe_history=observe_history)


def read_current_payload(store, actor, batch_id):
    """Read only the current task payload for bounded cross-task lookups.

    Investigation follow-ups need the task scope and saved checks, while the
    full current snapshot also decrypts every original's metadata and job
    record. Keeping this narrow preserves the same authorization and revision
    checks without paying that cost for every historical candidate.
    """
    with store.connect() as db:
        db.execute('BEGIN')
        batch = dict(_authorize(db, actor, batch_id))
        row = db.execute(
            'SELECT kind,payload_cipher FROM material_revisions WHERE batch_id=? AND revision=?',
            (batch_id, batch['revision']),
        ).fetchone()
    if row is None:
        raise AccessDenied()
    return json.loads(_open(row['payload_cipher'], _context(
        batch['org_id'], batch_id, 'revision:' + row['kind'], batch['revision'])))


def original(store, actor, batch_id, file_id, *, purpose='download'):
    if purpose not in {'download', 'read_for_reanalysis'}:
        raise ValueError('Unsupported original access purpose')
    with store.connect() as db:
        db.execute('BEGIN')
        batch = dict(_authorize(db, actor, batch_id))
        row = db.execute('SELECT * FROM material_originals WHERE id=? AND batch_id=?', (file_id, batch_id)).fetchone()
        if not row:
            raise AccessDenied()
        row = dict(row)
    if row['deleted_at'] is not None:
        raise AccessDenied('原始材料已删除；历史结果保留，不能再下载原件。', 410)
    metadata = json.loads(_open(row['metadata_cipher'], _context(batch['org_id'], batch_id, 'metadata', file_id)))
    raw = _open(row['bytes_cipher'], _context(batch['org_id'], batch_id, 'original', file_id))
    if hashlib.sha256(raw).hexdigest() != metadata['sha256'] or len(raw) != metadata['size']:
        raise MaterialStorageError('原始材料指纹或长度不匹配，请核查备份。')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        batch = _authorize(db, actor, batch_id)
        current = db.execute('SELECT deleted_at FROM material_originals WHERE id=? AND batch_id=?', (file_id, batch_id)).fetchone()
        if not current or current['deleted_at']:
            raise AccessDenied('原始材料已删除。', 410)
        _event(db, batch, actor, purpose, {'file_id': file_id})
    return metadata, raw


def deletion_impact(store, actor, batch_id, file_id):
    """Caller must show this before an explicit deletion, not claim total erasure."""
    with store.connect() as db:
        db.execute('BEGIN')
        batch = _authorize(db, actor, batch_id)
        current_actor(db, actor, {'org_admin'})
        if not db.execute('SELECT 1 FROM material_originals WHERE id=? AND batch_id=?', (file_id, batch_id)).fetchone():
            raise AccessDenied()
        return {'file_id': file_id, 'revision': batch['revision'],
                'audits': [dict(row) for row in db.execute(
                    'SELECT e.audit_id,e.analysis_revision,e.confirmation_revision FROM material_executions e WHERE e.batch_id=?',
                    (batch_id,))],
                'versions': db.execute('SELECT COUNT(*) FROM material_revisions WHERE batch_id=?', (batch_id,)).fetchone()[0],
                'warning': '删除后不能从本库查看原件；历史记录不会被删除。备份可能仍含副本，本操作不承诺物理擦除。'}


def delete_original(store, actor, batch_id, file_id, expected_revision):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        batch = _authorize(db, actor, batch_id)
        current_actor(db, actor, {'org_admin'})
        if type(expected_revision) is not int or batch['revision'] != expected_revision:
            raise AccessDenied('材料已变化，请重新查看删除影响。', 409)
        _require_active_core(db, batch)
        row = db.execute('SELECT deleted_at FROM material_originals WHERE id=? AND batch_id=?', (file_id, batch_id)).fetchone()
        if not row:
            raise AccessDenied()
        if row['deleted_at'] is not None:
            _event(db, batch, actor, 'delete', {'file_id': file_id, 'already_deleted': True})
            return False
        db.execute('UPDATE material_originals SET bytes_cipher=NULL,deleted_at=?,deleted_by=? WHERE id=?',
                   (members.now(), actor['id'], file_id))
        db.execute('UPDATE core_business_sources SET active=0 WHERE batch_id=? AND file_id=?', (batch_id, file_id))
        revision = batch['revision'] + 1
        payload = _seal(_json({'deleted_file_id': file_id, 'requires_confirmation': True}),
                        _context(batch['org_id'], batch_id, 'revision:material_change', revision))
        db.execute('INSERT INTO material_revisions VALUES (?,?,?,?,?,?)',
                   (batch_id, revision, 'material_change', payload, actor['id'], members.now()))
        db.execute('UPDATE material_batches SET revision=? WHERE id=?', (revision, batch_id))
        _event(db, batch, actor, 'delete', {'file_id': file_id, 'backup_copies_may_remain': True})
        return True


def execution(store, actor, batch_id, revision):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE' if operations.ACTIVE.get() else 'BEGIN')
        batch = _authorize(db, actor, batch_id)
        row = db.execute('SELECT audit_id FROM material_executions WHERE batch_id=? AND analysis_revision=?',
                         (batch_id, revision)).fetchone()
        if row and not audit_row(db, row['audit_id'], actor):
            raise AccessDenied()
        if row and operations.ACTIVE.get():
            _event(db, batch, actor, 'execution', {'audit_id': row['audit_id'], 'reused': True})
        return row['audit_id'] if row else None


def reference(db, audit_id):
    """Opaque result association; callers must authorize the audit first."""
    row = db.execute('SELECT batch_id,analysis_revision,confirmation_revision FROM material_executions WHERE audit_id=?',
                     (audit_id,)).fetchone()
    return dict(row) if row else None


def confirmed(store, actor, audit_id):
    """Read the exact confirmed input, never the latest mutable analysis.

    Current access/deletion state and frozen facts are deliberately separate.
    Reading and its event share one transaction; no raw dataset is projected.
    """
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current_actor(db, actor, ROLES)
        audit = audit_row(db, audit_id, actor)
        if not audit:
            raise AccessDenied()
        link = reference(db, audit_id)
        if link is None:
            return None
        batch = _authorize(db, actor, link['batch_id'])
        if batch['client_id'] != audit['client_id']:
            raise MaterialStorageError('结果与材料客户关联不一致，请核查备份。')

        def revision(number, kinds):
            row = db.execute('SELECT * FROM material_revisions WHERE batch_id=? AND revision=?',
                             (batch['id'], number)).fetchone()
            if not row or row['kind'] not in kinds:
                raise MaterialStorageError('结果关联的材料版本不完整，请核查备份。')
            payload = json.loads(_open(row['payload_cipher'],
                _context(batch['org_id'], batch['id'], 'revision:' + row['kind'], number)))
            return row, payload

        confirmation, record = revision(link['confirmation_revision'], {'confirmation'})
        _, payload = revision(link['analysis_revision'], {'analysis', 'edit'})
        if (record.get('audit_id') != audit_id or record.get('analysis_revision') != link['analysis_revision']
                or record.get('analysis_sha256') != hashlib.sha256(_json(payload)).hexdigest()
                or _json(payload['analysis'].get('dataset')) != _json(json.loads(audit['dataset_json']))):
            raise MaterialStorageError('结果与确认材料完整性校验不一致，请核查备份。')
        files = []
        file_ids = {d.get('original_id') for d in payload['documents']}
        for fid in sorted(file_ids - {None}):
            row = db.execute('SELECT * FROM material_originals WHERE id=? AND batch_id=?', (fid, batch['id'])).fetchone()
            if row is None:
                raise MaterialStorageError('确认材料的原件记录不完整，请核查备份。')
            meta = json.loads(_open(row['metadata_cipher'], _context(batch['org_id'], batch['id'], 'metadata', fid)))
            files.append({'id': fid, **meta, 'uploaded_by': row['uploaded_by'], 'uploaded_at': row['uploaded_at'],
                          'deleted_at': row['deleted_at']})
        analysis = payload['analysis']
        output = {**link, 'audit_id': audit_id, 'current_revision': batch['revision'],
            'analysis_sha256': record['analysis_sha256'], 'confirmed_by': confirmation['created_by'],
            'confirmed_at': confirmation['created_at'], 'company': analysis['company'],
            'parser_version': payload.get('parser_version'), 'files': files,
            'documents': [{**doc, 'original_id': original.get('original_id')} for doc in analysis['files']
                          for original in payload['documents'] if original['id'] == doc['id']],
            'edits': analysis['edits'], 'checks': analysis['checks'], 'feedback': analysis['feedback'],
            'metrics': list(analysis['dataset'].get('metrics', {}).values())}
        if analysis.get('policy_assessment') is not None:
            output['policy_assessment'] = deepcopy(analysis['policy_assessment'])
        _event(db, batch, actor, 'view_confirmation', {'audit_id': audit_id, **link})
        return output


def record_execution(db, actor, audit_id, client_id, dataset, findings, context):
    """Called in the SAME write transaction as audit/client/report rows.

    Notifications are queued separately after the business commit.

    Confirmation is not a generic browser-provided payload: compare the exact
    server-persisted analysis, dataset and frozen rules before committing it.
    """
    from dataclasses import asdict
    from src.snapshots import serialize_dataset
    from src import policies
    from src.input_errors import InputError
    batch_id, expected = context['batch_id'], context['revision']
    batch = _authorize(db, actor, batch_id)
    if batch['revision'] != expected:
        raise AccessDenied('材料已变化，请重新核对并确认。', 409)
    row = db.execute('SELECT * FROM material_revisions WHERE batch_id=? AND revision=?', (batch_id, expected)).fetchone()
    if not row or row['kind'] not in {'analysis', 'edit'}:
        raise AccessDenied('当前没有可确认的材料分析，请重新分析。', 409)
    payload = json.loads(_open(row['payload_cipher'], _context(batch['org_id'], batch_id, 'revision:' + row['kind'], expected)))
    if hashlib.sha256(_json(payload)).hexdigest() != context['sha256']:
        raise AccessDenied('材料分析版本不匹配。', 409)
    analysis = payload.get('analysis', {})
    try:
        policies.assert_current(dataset.policy_assessment)
        assessment = policies.assess(payload['company'], (payload.get('scope_context') or {}).get('policy_input'))
    except InputError as exc:
        raise AccessDenied(str(exc), 409) from None
    if _json(dataset.policy_assessment) != _json(assessment):
        raise AccessDenied('政策判断与所确认的业务事实不一致，请重新分析。', 409)
    if (analysis.get('can_confirm') is not True or analysis.get('feedback', {}).get('blocking')
            or _json(analysis.get('dataset')) != _json(serialize_dataset(dataset))):
        raise AccessDenied('输入尚未完成核对，不能开始检测。', 409)
    # Compare the ENTIRE result set, not just the intersection with YAML IDs:
    # otherwise an unconfirmed graph/extra rule could slip into the report.
    if not isinstance(payload.get('graph_rule'), dict):
        raise AccessDenied('检查范围缺少关联方规则快照，请重新分析并确认。', 409)
    definitions = [*payload['rules'], payload['graph_rule']]
    frozen = {r['id']: r for r in definitions}
    actual = {f.rule.id: asdict(f.rule) for f in findings}
    checks = {c['rule_id']: (c['name'], c['version']) for c in analysis['checks']}
    if (len(frozen) != len(definitions) or len(actual) != len(findings)
            or len(checks) != len(analysis['checks'])
            or checks != {r['id']: (r['name'], r['version']) for r in definitions}
            or _json(frozen) != _json(actual)):
        raise AccessDenied('执行规则与确认的检查范围不一致。', 409)
    if batch['client_id'] and batch['client_id'] != client_id:
        raise AccessDenied('材料客户归属不匹配。', 409)
    if client_id:
        from webapp.enterprise_scope import identity
        client = db.execute('SELECT id,taxpayer_id FROM clients WHERE id=? AND org_id=?', (client_id, actor['org_id'])).fetchone()
        if not client or identity(client['taxpayer_id']) != identity(dataset.company.taxpayer_id):
            raise AccessDenied('企业档案身份已变化，请重新核对材料归属。', 409)
    revision = _append(db, batch, actor, 'confirmation', {'analysis_revision': expected,
                      'analysis_sha256': context['sha256'], 'audit_id': audit_id,
                      'scope': analysis['company'], 'files': analysis['files'],
                      'edits': analysis['edits'], 'checks': analysis['checks'],
                      'feedback': analysis['feedback'],
                      **({'policy_assessment': dataset.policy_assessment} if dataset.policy_assessment is not None else {})})
    db.execute('UPDATE material_batches SET client_id=? WHERE id=?', (client_id, batch_id))
    db.execute('INSERT INTO material_executions VALUES (?,?,?,?)', (batch_id, expected, revision, audit_id))
    _event(db, batch, actor, 'execution', {'audit_id': audit_id, 'confirmation_revision': revision,
           'rules': [asdict(f.rule) for f in findings],
           'skipped': [{'rule_id': f.rule.id, 'reason': f.skip_reason} for f in findings if f.status == 'skipped']})
