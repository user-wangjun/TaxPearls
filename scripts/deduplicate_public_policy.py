"""Cleanly merge duplicate Policy nodes and strip JSON catalog shell clauses.

Operates on both the checked-in public policy snapshot (`data/public-policy/`)
and a local SQLite database (`instance/taxpearls.db`), preserving statutory
rules, conditions, exceptions, attachments, and review evidence.
"""
import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import policy_corpus  # noqa: E402
from src.kg_retrieval import semantic_search  # noqa: E402
from src.policy_dedup import (  # noqa: E402
    DUPLICATE_POLICIES,
    deduplicate_tables,
)
from src.policy_metadata import clause_identity  # noqa: E402
from src.public_policy_package import import_package, load_package  # noqa: E402
from webapp import policy_graph as pg  # noqa: E402


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def update_public_package(package_dir: Path) -> dict:
    snapshot_path = package_dir / 'snapshot.json.gz'
    manifest_path = package_dir / 'manifest.json'
    payload = load_package(snapshot_path, ROOT)
    res = deduplicate_tables(payload['tables'])
    if not res['changed']:
        return {'status': 'already_deduplicated', 'table_counts': {t: len(r) for t, r in payload['tables'].items()}}
    payload['tables'] = res['tables']

    with tempfile.TemporaryDirectory(prefix='dedup-public-check-') as tmpdir:
        db = sqlite3.connect(Path(tmpdir) / 'check.sqlite')
        db.row_factory = sqlite3.Row
        try:
            pg.migrate(db)
            with db:
                import_package(db, payload, ROOT)
            if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('公开数据包完整性验收失败。')
        finally:
            db.close()

    raw = policy_corpus.canonical(payload).encode()
    compressed = gzip.compress(raw, mtime=0)
    snapshot_path.write_bytes(compressed)
    manifest = {
        'format': payload['format'],
        'schema_version': 1,
        'snapshot': 'snapshot.json.gz',
        'compressed_sha256': _sha256(compressed),
        'content_sha256': _sha256(raw),
        'table_counts': {t: len(rows) for t, rows in payload['tables'].items()},
        'original_file_count': len(payload['originals']),
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {'status': 'updated', **manifest}


def _export_db_tables(db: sqlite3.Connection) -> dict[str, list[dict]]:
    return {
        table: [dict(r) for r in db.execute(f'SELECT * FROM "{table}"').fetchall()]
        for table in pg.IDS
    }


def _refresh_policy_review(db: sqlite3.Connection, policy_id: str) -> None:
    row = db.execute('SELECT * FROM PolicyReview WHERE policy_id=? ORDER BY reviewed_at DESC LIMIT 1', (policy_id,)).fetchone()
    if not row:
        return
    clauses = [dict(r) for r in db.execute('SELECT * FROM Clause WHERE policy_id=? ORDER BY sort_index', (policy_id,)).fetchall()]
    snapshots = {c['clause_id']: clause_identity(c) for c in clauses}
    db.execute('UPDATE PolicyReview SET clause_snapshots_json=? WHERE review_id=?',
               (pg.canonical(snapshots), row['review_id']))


def update_local_db(db_path: Path, model_dir: Path, vectors_dir: Path) -> dict:
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    try:
        tables = _export_db_tables(db)
        res = deduplicate_tables(tables)
        backup = None
        if res['changed']:
            backup = str(db_path.with_name(
                f'{db_path.name}.before-dedup-{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")}.sqlite'
            ))
            dst = sqlite3.connect(backup)
            try:
                db.backup(dst)
                if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('去重前数据库备份完整性检查失败。')
            finally:
                dst.close()

            out = res['tables']
            with db:
                db.execute('PRAGMA foreign_keys=OFF')
                marks = ','.join('?' for _ in DUPLICATE_POLICIES)
                db.execute(f'DELETE FROM PolicyReview WHERE policy_id IN ({marks})', DUPLICATE_POLICIES)
                for old_rid, new_rid in res.get('rel_id_map', {}).items():
                    db.execute('UPDATE RelationshipReview SET relationship_id=? WHERE relationship_id=?', (new_rid, old_rid))
                kept_rels = res['kept_rel_ids']
                existing_rr_rels = [r[0] for r in db.execute('SELECT DISTINCT relationship_id FROM RelationshipReview').fetchall()]
                stale_rr = [rid for rid in existing_rr_rels if rid not in kept_rels]
                for i in range(0, len(stale_rr), 400):
                    chunk = stale_rr[i:i + 400]
                    db.execute('DELETE FROM RelationshipReview WHERE relationship_id IN (' + ','.join('?' for _ in chunk) + ')', chunk)

                for table in reversed(list(pg.IDS)):
                    db.execute(f'DELETE FROM "{table}"')
                for table in pg.IDS:
                    rows = out[table]
                    if not rows:
                        continue
                    cols = list(rows[0])
                    names = ','.join(f'"{c}"' for c in cols)
                    phs = ','.join('?' for _ in cols)
                    db.executemany(f'INSERT INTO "{table}" ({names}) VALUES ({phs})',
                                   [[row[c] for c in cols] for row in rows])

                refresh_prefixes = (
                    'VAT-REGISTER-2026-2:organized:',
                    'VAT-LAW-2024:organized:',
                    'VAT-TRANSITION-2026-10:organized:',
                    'migration:policy:0e6903ab49e65e284d9a8b2aa294fba6',
                    'migration:policy:9e3fc6cfb311bf09845e606bd20561af',
                    'migration:policy:bfc6f80aaa3c14b85b3b98768872e617',
                    'migration:policy:d9063ae5316c61814565d3be896c3c18',
                )
                for row in db.execute('SELECT policy_id FROM Policy').fetchall():
                    if row['policy_id'].startswith(refresh_prefixes):
                        _refresh_policy_review(db, row['policy_id'])

                stale_vec_cids = list(res['removed_clause_ids']) + list(res['renamed_clauses'].keys())
                for i in range(0, len(stale_vec_cids), 400):
                    chunk = stale_vec_cids[i:i + 400]
                    db.execute('DELETE FROM kg_clause_vectors WHERE clause_id IN (' + ','.join('?' for _ in chunk) + ')', chunk)

                db.execute('PRAGMA foreign_keys=ON')
                fk_issues = db.execute('PRAGMA foreign_key_check').fetchall()
                if fk_issues:
                    raise ValueError('去重后数据库外键不完整: ' + str([tuple(r) for r in fk_issues[:5]]))

        with db:
            db.execute("INSERT INTO kg_clause_fts(kg_clause_fts) VALUES('rebuild')")
            fts_count = db.execute('SELECT count(*) FROM kg_clause_fts').fetchone()[0]
            clause_count = db.execute('SELECT count(*) FROM Clause').fetchone()[0]
            if fts_count != clause_count:
                raise ValueError(f'FTS 条数不一致: {fts_count} != {clause_count}')
            vector_export = semantic_search.export_index(db, vectors_dir, model_dir)
            if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('去重后数据库完整性检查未通过。')

        counts = {t: db.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in pg.IDS}
        return {
            'status': 'updated' if res['changed'] else 'unchanged',
            'backup': backup,
            'counts': counts,
            'fts_count': fts_count,
            'vector_export': vector_export,
        }
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package-dir', type=Path, default=ROOT / 'data/public-policy')
    parser.add_argument('--db', type=Path, default=ROOT / 'instance/taxpearls.db')
    parser.add_argument('--model-dir', type=Path, default=ROOT / 'instance/models/bge-small-zh-v1.5-onnx')
    parser.add_argument('--vectors-dir', type=Path, default=ROOT / 'instance/policy-vectors')
    args = parser.parse_args()

    pkg_result = update_public_package(args.package_dir.resolve())
    db_result = update_local_db(args.db.resolve(), args.model_dir.resolve(), args.vectors_dir.resolve())
    print(json.dumps({'public_package': pkg_result, 'local_db': db_result}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
