"""Versioned public graph delivery: insert missing nodes, preserve local reviewed content."""
import gzip
import hashlib
import json
import logging
import sqlite3
from functools import lru_cache
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from src.ai_policy_verification import REVIEWER, apply_overlay
from src.policy_paths import database_directory, resolve_path, source_identity, check_text_location
from webapp import policy_graph as pg

FORMAT = 'taxpearls-public-policy-v1'
MAX_BYTES = 64 * 1024 * 1024
SIX_TAXES_POLICY_ID = 'migration:policy:0e6903ab49e65e284d9a8b2aa294fba6'
SIX_TAXES_CLASSIFICATION = ('EIT', 'FARMLAND_OCCUPATION', 'PIT', 'PROPERTY',
                            'RESOURCE', 'STAMP', 'URBAN_LAND_USE', 'URBAN_MAINTENANCE')


@lru_cache(maxsize=1)
def _citation_delivery(package_path, manifest_bytes):
    # Cache is keyed by the actual manifest bytes, so a package update is visible.
    # Projection uses only the hash-verified snapshot. Original files are fully
    # verified by load_package during bootstrap/import, outside graph requests.
    return _load_snapshot(Path(package_path), manifest_bytes).get('citation_resolutions', [])


def citation_resolutions():
    package = Path(__file__).resolve().parents[1] / 'data/public-policy/snapshot.json.gz'
    return _citation_delivery(str(package), package.with_name('manifest.json').read_bytes())


def citation_view(clause, policy, *, resolutions=None):
    """Correct reviewed references for use, keeping the source transcription intact."""
    original = clause['content']
    location = clause.get('source_location') or {}
    if isinstance(location, str):
        try:
            location = json.loads(location)
        except json.JSONDecodeError:
            return {'text': original}
    if not isinstance(location, dict):
        return {'text': original}
    if not location.get('text_sha256'):
        return {'text': original}
    if resolutions is None:
        resolutions = citation_resolutions()
    changes = []
    for row in resolutions:
        if (row['source_url'] != policy['source_url']
                or row['source_text_sha256'] != location['text_sha256']):
            continue
        start = row['start_char'] - location.get('start_char', 0)
        end = row['end_char_exclusive'] - location.get('start_char', 0)
        if start < 0 or end > len(original):
            continue
        if original[start:end] != row['quote']:
            raise ValueError('已核对引用与条款原文位置不符，停止生成引用。')
        corrected = row['quote'].replace(row['document_no_quoted'], row['canonical_document_no'])
        if row.get('canonical_title'):
            corrected = corrected.replace('《' + row['title'] + '》', '《' + row['canonical_title'] + '》', 1)
        if corrected == row['quote']:
            continue
        changes.append({'start': start, 'end': end, 'original_quote': row['quote'], 'corrected_quote': corrected,
                        'document_no': row['canonical_document_no'], 'target_policy_ids': row['matched_policy_ids']})
    text = original
    previous = len(original)
    for change in sorted(changes, key=lambda item: item['start'], reverse=True):
        if change['end'] > previous:
            raise ValueError('已核对引用位置重叠，停止生成引用。')
        text = text[:change['start']] + change['corrected_quote'] + text[change['end']:]
        previous = change['start']
    return ({'text': text, 'original_text': original, 'citation_corrections': changes}
            if changes else {'text': original})


def bootstrap(store, rules_dir, *, repository=None):
    """Install bundled public knowledge before serving requests, once per content version.

    School accounts are not needed. Existing teaching publications and source
    reviews remain local; a changed bundle never publishes a new teaching version.
    """
    from src.rule_conversion import effective_rules
    from webapp.knowledge_sync import teaching

    repository = Path(repository or Path(__file__).resolve().parents[1])
    package = repository / 'data/public-policy/snapshot.json.gz'
    manifest = json.loads(package.with_name('manifest.json').read_text(encoding='utf-8'))
    if digest(package.read_bytes()) != manifest['compressed_sha256']:
        raise ValueError('公共图谱数据包哈希不一致，自动初始化已停止。')
    expansion = repository / 'data/policy-expansion/snapshot.json.gz'
    extra = json.loads(expansion.with_name('manifest.json').read_bytes())
    if digest(expansion.read_bytes()) != extra['compressed_sha256']:
        raise ValueError('增量政策包哈希不一致，自动初始化已停止。')
    verification = expansion.with_name('ai_official_verification.json').read_bytes()
    package_hash = digest(pg.canonical([manifest, extra, digest(verification)]).encode())
    content_hash = digest(pg.canonical([manifest['content_sha256'], extra['content_sha256'], digest(verification)]).encode())
    # Startup runs before workers and requests. The lock also protects repeated
    # startup attempts in this process; SQLite rechecks the marker after BEGIN.
    with store._lock:
        rules = effective_rules(store, rules_dir)
        rules_hash = digest(pg.canonical([asdict(r) for r in sorted(rules, key=lambda r: r.id)]).encode())

        def installed(db):
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='public_knowledge_installation'").fetchone():
                return False
            return bool(db.execute('SELECT 1 FROM public_knowledge_installation WHERE package_hash=? AND rules_hash=?',
                                   (package_hash, rules_hash)).fetchone())

        with store.connect() as db:
            if installed(db):
                return {'status': 'current', 'content_sha256': content_hash}
        payload = load_package(package, repository)
        addition = load_package(expansion, repository)
        with store.connect() as db:
            # Backup via a read connection before acquiring a write transaction.
            backup = store.path.with_name(store.path.name + '.before-public-' +
                                          datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.sqlite')
            target = sqlite3.connect(backup)
            try:
                db.backup(target)
                if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('公共图谱自动导入前备份完整性检查失败。')
            finally:
                target.close()
            db.execute('BEGIN IMMEDIATE')
            if installed(db):
                return {'status': 'current', 'content_sha256': content_hash}
            imported = import_package(db, payload, repository)
            imported['expansion'] = import_package(db, addition, repository)
            imported['verification'] = apply_overlay(db, json.loads(verification), packages=(payload, addition))
            pg.sync_rules(db, rules)
            education = teaching(db, rules)
            db.execute('''CREATE TABLE IF NOT EXISTS public_knowledge_installation (
                package_hash TEXT NOT NULL, rules_hash TEXT NOT NULL,
                content_sha256 TEXT NOT NULL, installed_at TEXT NOT NULL,
                PRIMARY KEY(package_hash, rules_hash))''')
            # This marker describes the current projection, not every historical
            # installation; returning to an older ruleset must rebuild it too.
            db.execute('DELETE FROM public_knowledge_installation')
            db.execute('INSERT INTO public_knowledge_installation VALUES (?,?,?,?)',
                       (package_hash, rules_hash, content_hash, datetime.now(timezone.utc).isoformat()))
        logging.getLogger(__name__).info('公共政策图谱自动初始化完成：%s；教学知识点 %s',
                                        content_hash, education['knowledge_points'])
        return {'status': 'installed', 'content_sha256': content_hash,
                'imported': imported, 'teaching': education, 'backup': str(backup)}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def relative(value):
    if (not isinstance(value, str) or not value or Path(value).is_absolute() or
            PureWindowsPath(value).drive or '\\' in value or '..' in value.split('/')):
        raise ValueError('公共数据包须使用不越界的相对路径。')
    return value


def _load_snapshot(package, manifest_bytes=None):
    package = Path(package).resolve()
    manifest = json.loads(manifest_bytes if manifest_bytes is not None
                          else package.with_name('manifest.json').read_bytes())
    compressed = package.read_bytes()
    if package.name != manifest['snapshot'] or digest(compressed) != manifest['compressed_sha256']:
        raise ValueError('公共图谱数据包哈希不一致。')
    with gzip.open(package, 'rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES or digest(raw) != manifest['content_sha256']:
        raise ValueError('公共图谱内容超过限额或哈希不一致。')
    payload = json.loads(raw)
    if (payload.get('format') != FORMAT or payload.get('schema_version') != 1 or
            manifest.get('format') != FORMAT or manifest.get('schema_version') != 1 or
            set(payload.get('tables', {})) != set(pg.IDS)):
        raise ValueError('公共数据包只接受八类政策图谱表。')
    for table, key in pg.IDS.items():
        rows = payload['tables'][table]
        if (not isinstance(rows, list) or len(rows) != manifest['table_counts'].get(table) or
                len({r[key] for r in rows}) != len(rows)):
            raise ValueError('公共图谱数量或节点 ID 不一致。')
    files = payload['originals']
    if len(files) != manifest['original_file_count'] or len({f['path'] for f in files}) != len(files):
        raise ValueError('公共原文清单不一致。')
    for item in files:
        name = relative(item['path'])
        if not name.startswith('policy-originals/'):
            raise ValueError('原文目标须在 policy-originals 目录内。')
        relative(item['repository_path'])
    return payload


def load_package(package, repository):
    payload = _load_snapshot(package)
    repository = Path(repository).resolve()
    for item in payload['originals']:
        data = resolve_path(relative(item['repository_path']), repository).read_bytes()
        if digest(data) != item['sha256']:
            raise ValueError('仓库原文哈希不一致。')
    return payload


def _same_row(table, existing, incoming):
    # Human source review belongs to the local installation and is never reset by a package.
    ignored = {'created_at', 'updated_at'} | {
        'Policy': {'raw_file_path', 'issuer', 'validity_status', 'effective_from', 'effective_to'},
        'Clause': {'extraction_status'},
        'TaxRule': {'review_status', 'reviewed_by', 'reviewed_at'},
        'Relationship': {'review_status'},
    }.get(table, set())
    for key, value in incoming.items():
        if key in ignored:
            continue
        old = existing[key]
        if table == 'Clause' and key == 'source_location':
            old, value = source_identity(old), source_identity(value)
        if old != value:
            return False
    return True


def _supplement_policy(existing, incoming):
    """Allow additions to previously empty fields for the same archived source only."""
    if ':organized:' not in incoming['policy_id'] or incoming.get('validity_status') != 'unverified':
        return None
    if not incoming.get('date_evidence_json') or not incoming.get('source_metadata_json'):
        return None
    dates, meta = (json.loads(incoming[k]) for k in ('date_evidence_json', 'source_metadata_json'))
    if not dates.get('supplement_basis') and not (incoming.get('document_no') and not existing['document_no']):
        return None
    for key, new, allowed in (
            ('date_evidence_json', dates, {'supplement_basis', 'supplement_url', 'effective_from', 'effective_to'}),
            ('source_metadata_json', meta, {'document_no'})):
        old = json.loads(existing[key] or '{}')
        if any(old.get(k) != new.get(k) and (k not in allowed or old.get(k) is not None)
               for k in old.keys() | new.keys()):
            return None
    patched = dict(existing)
    for field in ('document_no', 'effective_from', 'effective_to'):
        if not existing[field] and incoming.get(field):
            patched[field] = incoming[field]
    for key in ('date_evidence_json', 'source_metadata_json'):
        patched[key] = incoming[key]
    return patched if _same_row('Policy', patched, incoming) else None


# Only upgrade the exact published metadata revisions. Local edits still conflict.
_REVISION_FIELDS = {
    'Policy': ('document_no', 'effective_from', 'effective_to', 'date_evidence_json', 'source_metadata_json'),
    'Clause': ('sort_index',),
    'TaxRule': ('valid_to',),
    'Relationship': ('evidence_clause_id',),
}


def revision_hash(table, row):
    return digest(json.dumps([row[k] for k in _REVISION_FIELDS[table]], ensure_ascii=False).encode())


@lru_cache(maxsize=1)
def expansion_revisions():
    path = Path(__file__).resolve().parents[1] / 'data/policy-expansion/revisions.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def _known_revision(table, existing, row):
    if table not in _REVISION_FIELDS:
        return False
    allowed = expansion_revisions().get('changes', {}).get(row[pg.IDS[table]])
    if not allowed or revision_hash(table, row) != allowed['target']:
        return False
    if revision_hash(table, existing) not in allowed['previous']:
        return False
    patched = {**dict(existing), **{k: row[k] for k in _REVISION_FIELDS[table]}}
    return _same_row(table, patched, row)


def import_package(db, payload, repository):
    """Call after schema initialization; caller owns the surrounding transaction."""
    root = database_directory(db)
    if root is None:
        raise ValueError('公共数据包导入需要磁盘数据库。')
    if payload.get('format') != FORMAT or set(payload.get('tables', {})) != set(pg.IDS):
        raise ValueError('公共数据包只接受八类政策图谱表。')
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    # Version/parent IDs are immutable, but their lexical order is not dependency order.
    db.execute('PRAGMA defer_foreign_keys=ON')
    files, pending, kept, documents = {}, {}, {}, {}
    classify_six_taxes = None
    for item in payload['originals']:
        name = relative(item['path'])
        if not name.startswith('policy-originals/') or name in files:
            raise ValueError('公共原文目标无效或重复。')
        raw = resolve_path(relative(item['repository_path']), repository).read_bytes()
        if digest(raw) != item['sha256']:
            raise ValueError('仓库原文哈希不一致。')
        target = resolve_path(name, root)
        if target.exists() and target.read_bytes() != raw:
            raise ValueError('已有留存原文内容冲突，未覆盖。')
        files[name] = raw
    supplements, expirations, anchors = [], [], []
    ai_fields = {r[0]: json.loads(r[1]).get('field_backfills', {}) for r in db.execute(
        'SELECT policy_id,evidence_json FROM PolicyReview WHERE reviewed_by=?', (REVIEWER,))}
    for table, key in pg.IDS.items():
        columns = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
        pending[table], kept[table] = [], 0
        for row in payload['tables'][table]:
            if not set(row) <= columns:
                raise ValueError('数据包与当前数据库字段不兼容。')
            if table == 'Policy':
                raw = files[relative(row['raw_file_path'])]
                if digest(raw) != row['file_sha256']:
                    raise ValueError('政策原文与记录哈希不一致。')
            if table == 'Clause':
                location = json.loads(row['source_location'])
                for kind in ('raw', 'text'):
                    raw = files[relative(location['retained_' + kind + '_path'])]
                    if digest(raw) != location[kind + '_sha256']:
                        raise ValueError('条款留存文件哈希不一致。')
                    if kind == 'text':
                        check_text_location(location, raw, row['content'], documents=documents)
            existing = db.execute(f'SELECT * FROM "{table}" WHERE "{key}"=?', (row[key],)).fetchone()
            if existing:
                comparable = row
                if table == 'Policy' and row[key] in ai_fields:
                    # Accept only the exact additions recorded by our own verification receipt.
                    fields = ai_fields[row[key]]
                    comparable = {**row, **{k: fields[k] for k in ('document_no', 'publish_date')
                                            if not row.get(k) and fields.get(k) and existing[k] == fields[k]}}
                if (table == 'Policy' and row[key] == SIX_TAXES_POLICY_ID
                        and row.get('tax_types_json')
                        and json.loads(row['tax_types_json']) == list(SIX_TAXES_CLASSIFICATION)):
                    # Older packages shipped this mixed policy without a classification.
                    # Preserve any explicit local classification and all local source reviews.
                    comparable = {**comparable, 'tax_types_json': existing['tax_types_json']}
                    if existing['tax_types_json'] is None:
                        classify_six_taxes = row['tax_types_json']
                if not _same_row(table, existing, comparable):
                    if _known_revision(table, existing, comparable):
                        # Existing clause ordering is display-only. Never replace reviewed text.
                        if table == 'Policy' and existing['validity_status'] == 'unverified':
                            supplements.append(comparable)
                        elif table == 'TaxRule' and existing['review_status'] == 'candidate':
                            expirations.append(comparable)
                        elif table == 'Relationship' and existing['review_status'] == 'candidate':
                            anchors.append(comparable)
                    else:
                        updated = _supplement_policy(existing, comparable) if table == 'Policy' else None
                        if not updated:
                            raise ValueError(f'已有 {table} 节点内容冲突，未覆盖：{row[key]}')
                        if existing['validity_status'] == 'unverified':
                            supplements.append(updated)
                if table == 'Policy':
                    retained = resolve_path(existing['raw_file_path'], root).read_bytes()
                    if digest(retained) != row['file_sha256']:
                        raise ValueError('已有政策原件缺失或哈希冲突，未覆盖。')
                kept[table] += 1
            else:
                pending[table].append(row)
    created = []
    db.execute('SAVEPOINT public_policy_package')
    try:
        for item in anchors:
            db.execute("UPDATE Relationship SET evidence_clause_id=:evidence_clause_id "
                       "WHERE relationship_id=:relationship_id AND review_status='candidate'", item)
        for item in expirations:
            db.execute("UPDATE TaxRule SET valid_to=:valid_to WHERE rule_id=:rule_id "
                       "AND review_status='candidate' AND reviewed_by IS NULL", item)
        for item in supplements:
            db.execute('''UPDATE Policy SET document_no=:document_no, effective_from=:effective_from,
                       effective_to=:effective_to, date_evidence_json=:date_evidence_json,
                       source_metadata_json=:source_metadata_json WHERE policy_id=:policy_id
                       AND NOT EXISTS (SELECT 1 FROM PolicyReview WHERE policy_id=:policy_id)''', item)
        if classify_six_taxes:
            db.execute('UPDATE Policy SET tax_types_json=? WHERE policy_id=? AND tax_types_json IS NULL',
                       (classify_six_taxes, SIX_TAXES_POLICY_ID))
        for name, raw in files.items():
            target = resolve_path(name, root)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('xb') as stream:
                    created.append(target)
                    stream.write(raw)
        for table in pg.IDS:
            rows = pending[table]
            if rows:
                columns = list(rows[0])
                if any(set(row) != set(columns) for row in rows):
                    raise ValueError('同表节点字段不一致。')
                names = ','.join('"' + c + '"' for c in columns)
                marks = ','.join('?' for _ in columns)
                db.executemany(f'INSERT INTO "{table}" ({names}) VALUES ({marks})',
                               [[row[c] for c in columns] for row in rows])
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('公共图谱外键不完整。')
        for row in payload['tables']['Relationship']:
            pg._check_relationship(db, row)
        for row in payload['tables']['TaxRule']:
            pg.validate_rule(db, row['rule_id'])
        db.execute('RELEASE public_policy_package')
    except Exception:
        db.execute('ROLLBACK TO public_policy_package')
        db.execute('RELEASE public_policy_package')
        for path in created:
            path.unlink()
        raise
    return {'inserted': {t: len(v) for t, v in pending.items()}, 'preserved': kept,
            'source_files': len(files), 'business_tables_changed': False}
