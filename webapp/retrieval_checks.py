"""Platform-only, durable offline retrieval and OCR checks; never evaluate in a business corpus."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time
import uuid

from fastapi import Cookie, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from src.kg_retrieval import evaluate, fixtures, semantic_search
from src.kg_retrieval.common import digest, implementation_fingerprint
from webapp import ocr_checks
from webapp.access import current_actor

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / 'tests/fixtures/kg_retrieval/gold_cases.json'
TIMEOUT = 300
_store_getter = None
# Wake the local queue consumer after commit. The database lease still arbitrates all workers.
_pending = Event()
RETRIEVAL_IDS = tuple(f'K{i:02}' for i in range(1, 14))


def migrate(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS retrieval_check_settings (
            id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 0,
            interval_hours INTEGER NOT NULL DEFAULT 24, next_due REAL,
            revision INTEGER NOT NULL DEFAULT 0, updated_by TEXT, updated_at REAL
        );
        INSERT OR IGNORE INTO retrieval_check_settings(id) VALUES (1);
        CREATE TABLE IF NOT EXISTS retrieval_check_runs (
            id TEXT PRIMARY KEY, status TEXT NOT NULL, trigger TEXT NOT NULL, requested_by TEXT,
            created_at REAL NOT NULL, started_at REAL, finished_at REAL, lease_until REAL,
            owner TEXT, source_version TEXT, cases_version TEXT, report_json TEXT, error TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS retrieval_check_single_active
            ON retrieval_check_runs((1)) WHERE status IN ('queued','running');
    ''')


def cases_version():
    return digest(json.loads(CASES.read_text(encoding='utf-8-sig'))['cases'])


def current_versions():
    try:
        return implementation_fingerprint(), cases_version()
    except (OSError, ValueError, KeyError):
        return None, None


def stamp(value):
    return datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None


def run_view(row, *, details=False):
    if row is None:
        return None
    value = dict(row)
    report = _parse_report(value.pop('report_json'))
    if row['status'] in ('queued', 'running'):
        value['progress'] = report.get('progress', {})
        report = {}
    if row['finished_at'] is not None:
        value['duration_ms'] = round((row['finished_at'] - row['created_at']) * 1000)
    ocr = report.get('ocr') or {}
    value.update(ocr_count=ocr.get('case_count'), ocr_passed_count=ocr.get('passed_count'),
                 legacy=bool(report and 'ocr' not in report))
    for key in ('owner', 'lease_until'):
        value.pop(key, None)
    for key in ('created_at', 'started_at', 'finished_at'):
        value[key] = stamp(value[key])
    value.update(case_count=report.get('case_count'), passed_count=report.get('passed_count'),
                 metrics=report.get('metrics'))
    if details:
        value['report'] = report
    return value


def _parse_report(raw):
    try:
        report = json.loads(raw or '{}')
        if isinstance(report, dict) and isinstance(report.get('ocr', {}), dict):
            return report
    except ValueError:
        pass
    return {}


def retrieval_passed(report):
    metrics = report.get('metrics', {})
    cases = report.get('cases', [])
    try:
        return (not report.get('retrieval_error') and report.get('gate_passed') is True
                and report.get('case_count') == report.get('passed_count') == len(cases) == len(RETRIEVAL_IDS)
                and metrics['recall'] >= .95 and metrics['precision'] >= .8
                and metrics['exception_coverage'] == metrics['change_relation_coverage'] == metrics['source_traceability'] == 1
                and metrics['wrong_period_region_uses'] == metrics['invented_references'] == metrics['duplicate_clauses'] == 0
                and metrics['semantic_ready'] is True and metrics['external_api_calls'] == 0
                and set(RETRIEVAL_IDS) == {c['id'] for c in cases}
                and all(c['passed'] is True for c in cases))
    except (KeyError, TypeError):
        return False


def report_gate(report):
    return retrieval_passed(report) and ocr_checks.passed(report.get('ocr'))


def _section(code, reason):
    return {'passed': code == 'passed', 'code': code, 'reason': reason}


def _retrieval_gate(row, report):
    version, gold = current_versions()
    if not version or not gold:
        return _section('test_files_missing', '检索代码或测试案例缺失、损坏，请核对部署文件。')
    if report.get('retrieval_error'):
        return _section('failed', report['retrieval_error'])
    if not report:
        return _section('failed', '没有可用的检索检查结果。')
    if (row['source_version'] != version or row['cases_version'] != gold
            or report.get('implementation_fingerprint') != version or report.get('gold_cases_hash') != gold):
        return _section('version_changed', '检索版本已变化，请重新检测。')
    if not retrieval_passed(report):
        return _section('failed', '知识检索检查未通过。')
    model, _ = semantic_search.available()
    if model is None:
        return _section('model_unavailable', '本地语义检索模型未就绪。')
    fingerprints = report.get('model_fingerprints')
    if not isinstance(fingerprints, list) or model.fingerprint not in fingerprints:
        return _section('model_changed', '检索模型已变化，请重新检测。')
    return _section('passed', '知识检索检查通过。')


def _ocr_gate(ocr):
    if not ocr:
        return _section('ocr_missing', '缺少材料解析/OCR检查结果，请重新检测两项。')
    if ocr.get('error'):
        return _section('ocr_failed', ocr['error'])
    stamp = ocr_checks.version()
    if not stamp:
        return _section('ocr_unavailable', '本地 OCR 环境或检测文件未就绪。')
    if stamp != ocr.get('version'):
        return _section('ocr_changed', '材料解析代码、样本或 OCR 环境已变化，请重新检测。')
    if not ocr_checks.passed(ocr):
        return _section('ocr_failed', '材料解析/OCR检查未通过，请查看失败案例。')
    return _section('passed', '材料解析/OCR检查通过。')


def current_gate(store=None):
    store = store or (_store_getter() if _store_getter else None)
    row = None
    if store is not None:
        with store.connect() as db:
            row = db.execute("SELECT * FROM retrieval_check_runs WHERE status NOT IN ('queued','running') ORDER BY created_at DESC,rowid DESC LIMIT 1").fetchone()
    if row is None:
        return _section('missing', '请平台管理员运行知识检索和材料解析/OCR检查。')
    report = _parse_report(row['report_json'])
    retrieval = _retrieval_gate(row, report)
    ocr = _ocr_gate(report.get('ocr'))
    if not report and retrieval['code'] == 'test_files_missing':
        gate = retrieval
    elif row['status'] in ('error', 'interrupted'):
        gate = _section(row['status'], row['error'] or '本次检测未完成，请重新检测。')
    elif not retrieval['passed']:
        gate = retrieval
    elif not ocr['passed']:
        gate = ocr
    elif row['status'] != 'passed':
        gate = _section('failed', '平台检查未通过，请重新检测。')
    else:
        gate = _section('passed', '知识检索和材料解析/OCR检查均通过，平台当前版本可用。')
    return {**gate, 'retrieval': retrieval, 'ocr': ocr,
            'report_hash': digest(report), 'data_scope': report.get('data_scope', 'synthetic'),
            'formal_policy_acceptance': False, 'model_fingerprints': report.get('model_fingerprints', []),
            'run_id': row['id']}


def _recover(db, now):
    db.execute("UPDATE retrieval_check_runs SET status='interrupted',report_json=NULL,finished_at=?,error=? WHERE status='running' AND lease_until<?",
               (now, '上次检测进程中断，请重新运行检测。', now))


def enqueue(store, actor):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current_actor(db, actor, {'platform_admin'})
        _recover(db, time.time())
        if db.execute("SELECT 1 FROM retrieval_check_runs WHERE status IN ('queued','running')").fetchone():
            raise HTTPException(409, '已有平台检查正在排队或运行，请等待结果。')
        identity = uuid.uuid4().hex
        db.execute("INSERT INTO retrieval_check_runs(id,status,trigger,requested_by,created_at) VALUES (?,'queued','manual',?,?)",
                   (identity, actor['id'], time.time()))
        store._log(db, actor, 'retrieval_check_requested', 'retrieval_check', identity)
    _pending.set()
    return {'id': identity, 'status': 'queued'}


class Schedule(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool = Field(strict=True)
    interval_hours: int = Field(strict=True, ge=1, le=720)
    revision: int = Field(strict=True, ge=0)


def save_schedule(store, actor, body):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current_actor(db, actor, {'platform_admin'})
        now = time.time()
        changed = db.execute('''UPDATE retrieval_check_settings SET enabled=?,interval_hours=?,next_due=?,
            revision=revision+1,updated_by=?,updated_at=? WHERE id=1 AND revision=?''',
            (int(body.enabled), body.interval_hours, now + body.interval_hours * 3600 if body.enabled else None,
             actor['id'], now, body.revision)).rowcount
        if changed != 1:
            raise HTTPException(409, '定时检测设置已变化，请刷新后再保存。')
        store._log(db, actor, 'retrieval_check_schedule_updated', 'retrieval_check', 'schedule',
                   json.dumps({'enabled': body.enabled, 'interval_hours': body.interval_hours}))
    return {'saved': True}


def status(store, actor):
    with store.connect() as db:
        current_actor(db, actor, {'platform_admin'})
        config = dict(db.execute('SELECT * FROM retrieval_check_settings WHERE id=1').fetchone())
        rows = db.execute('SELECT * FROM retrieval_check_runs ORDER BY created_at DESC,rowid DESC LIMIT 20').fetchall()
    config['enabled'] = bool(config['enabled'])
    config['next_due'] = stamp(config['next_due'])
    config['updated_at'] = stamp(config['updated_at'])
    model, _ = semantic_search.available()
    version, gold = current_versions()
    return {'schedule': config, 'gate': current_gate(store),
            'current_version': version, 'ocr_version': ocr_checks.version(), 'cases_version': gold,
            'model': model.manifest['model_id'] if model else None,
            'model_fingerprint': model.fingerprint if model else None,
            'history': [run_view(row) for row in rows],
            'active': next((run_view(row) for row in rows if row['status'] in {'queued', 'running'}), None)}


def _progress(path):
    # Read only complete lines. Progress is never used to approve a run.
    if not path.exists():
        return {}
    events = path.read_bytes().split(b'\n')[:-1]
    result = {}
    for event in events:
        key, _, flag = event.decode('ascii').partition(' ')
        if key in RETRIEVAL_IDS or key in ocr_checks.CASE_IDS:
            result[key] = flag == '1'
    return result


def run_suite(stop_event, publish=None):
    """Bounded child process: isolated fixtures, real local retrieval, no external LLM."""
    with tempfile.TemporaryDirectory(prefix='taxpearls-retrieval-check-') as directory:
        target = Path(directory) / 'result.json'
        options = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
        process = subprocess.Popen([sys.executable, '-m', 'webapp.retrieval_checks', '--evaluate', str(target)],
                                   cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
        deadline = time.monotonic() + TIMEOUT
        progress = target.with_suffix('.progress')
        last = {}
        try:
            while process.poll() is None:
                if stop_event.wait(.06):
                    raise RuntimeError('服务已停止，本次检测已中断。')
                if publish:
                    current = _progress(progress)
                    if current != last:
                        publish(current)
                        last = current
                if time.monotonic() >= deadline:
                    raise RuntimeError('检测超过五分钟，已停止，请检查本地模型运行环境。')
            if process.returncode or not target.is_file():
                raise RuntimeError('检测进程异常结束，请检查本地检索和 OCR 运行环境。')
            return json.loads(target.read_text(encoding='utf-8'))
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


class Worker:
    def __init__(self, get_store, runner=None):
        self.get_store, self.runner = get_store, runner
        self.stop_event = Event()
        self.thread = Thread(target=self.loop, name='retrieval-checks', daemon=True)
        self.owner = uuid.uuid4().hex

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        _pending.set()
        if self.thread.is_alive():
            self.thread.join(timeout=10)

    def tick(self):
        store, now = self.get_store(), time.time()
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            _recover(db, now)
            if db.execute("SELECT 1 FROM retrieval_check_runs WHERE status='running'").fetchone():
                return
            job = db.execute("SELECT * FROM retrieval_check_runs WHERE status='queued' ORDER BY created_at LIMIT 1").fetchone()
            config = db.execute('SELECT * FROM retrieval_check_settings WHERE id=1').fetchone()
            if job is None and config['enabled'] and config['next_due'] is not None and config['next_due'] <= now:
                identity = uuid.uuid4().hex
                db.execute("INSERT INTO retrieval_check_runs(id,status,trigger,created_at) VALUES (?,'queued','scheduled',?)", (identity, now))
                job = db.execute('SELECT * FROM retrieval_check_runs WHERE id=?', (identity,)).fetchone()
            if job is None:
                return
            if job['requested_by']:
                actor = db.execute('SELECT role,active FROM users WHERE id=?', (job['requested_by'],)).fetchone()
                if not actor or not actor['active'] or actor['role'] != 'platform_admin':
                    db.execute("UPDATE retrieval_check_runs SET status='error',finished_at=?,error=? WHERE id=?",
                               (now, '发起人的平台管理员权限已失效，未执行检测。', job['id']))
                    return
            version, gold = current_versions()
            if not version or not gold:
                db.execute("UPDATE retrieval_check_runs SET status='error',finished_at=?,error=? WHERE id=?",
                           (now, '检测代码或固定测试案例缺失、损坏，请核对部署文件。', job['id']))
                if config['enabled']:
                    db.execute('UPDATE retrieval_check_settings SET next_due=? WHERE id=1', (now + config['interval_hours'] * 3600,))
                return
            db.execute("UPDATE retrieval_check_runs SET status='running',started_at=?,owner=?,lease_until=?,source_version=?,cases_version=? WHERE id=?",
                       (now, self.owner, now + TIMEOUT + 30, version, gold, job['id']))
            if config['enabled']:
                db.execute('UPDATE retrieval_check_settings SET next_due=? WHERE id=1', (now + config['interval_hours'] * 3600,))
        def publish(progress):
            # Only a running row can contain a partial report. Finalization replaces it.
            with store.connect() as db:
                db.execute('''UPDATE retrieval_check_runs SET report_json=?
                              WHERE id=? AND status='running' AND owner=?''',
                           (json.dumps({'progress': progress}), job['id'], self.owner))

        report, error, result = None, None, 'error'
        try:
            ocr_version = ocr_checks.version()
            report = self.runner(self.stop_event) if self.runner else run_suite(self.stop_event, publish)
            observed = report.get('ocr', {}).get('version')
            if ocr_version != ocr_checks.version() or (observed and observed != ocr_version):
                raise RuntimeError('检测期间材料解析代码、样本或 OCR 环境已变化，请重新检测。')
            if (implementation_fingerprint() != version or cases_version() != gold
                    or (not report.get('retrieval_error') and (
                        report.get('implementation_fingerprint') != version or report.get('gold_cases_hash') != gold))):
                raise RuntimeError('检测期间代码或测试案例已变化，本次结果不能认可新版本，请重新检测。')
            result = 'passed' if report_gate(report) else 'failed'
            if result == 'failed':
                error = (report.get('retrieval_error') or report.get('ocr', {}).get('error')
                         or '检测未通过，请展开查看未通过的案例和指标。')
        except Exception as exc:
            error = str(exc) if isinstance(exc, RuntimeError) else '检测异常，请检查本地模型和检测运行环境。'
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if job['requested_by']:
                actor = db.execute('SELECT role,active FROM users WHERE id=?', (job['requested_by'],)).fetchone()
                if not actor or not actor['active'] or actor['role'] != 'platform_admin':
                    result, report, error = 'error', None, '发起人的平台管理员权限已失效，本次结果未启用。'
            db.execute('''UPDATE retrieval_check_runs SET status=?,finished_at=?,report_json=?,error=?,lease_until=NULL
                          WHERE id=? AND status='running' AND owner=?''',
                       (result, time.time(), json.dumps(report, ensure_ascii=False) if report else None, error, job['id'], self.owner))

    def loop(self):
        while not self.stop_event.is_set():
            _pending.clear()
            try:
                self.tick()
            except Exception:
                import logging
                logging.getLogger(__name__).warning('Retrieval check worker iteration failed; details withheld')
            if not self.stop_event.is_set():
                _pending.wait(2)


def register(app, get_store, get_user, allow):
    global _store_getter
    _store_getter = get_store

    @app.get('/readyz')
    def readiness():
        ready = current_gate(get_store())['passed']
        return JSONResponse({'ready': ready}, status_code=200 if ready else 503,
                            headers={'Cache-Control': 'no-store'})

    @app.get('/api/platform/retrieval-checks')
    def get_status(session: str | None = Cookie(default=None, alias='taxpearls_session')):
        actor = get_user(session)
        allow(actor, 'platform_admin')
        return status(get_store(), actor)

    @app.post('/api/platform/retrieval-checks', status_code=202)
    def start_check(session: str | None = Cookie(default=None, alias='taxpearls_session')):
        actor = get_user(session)
        allow(actor, 'platform_admin')
        return enqueue(get_store(), actor)

    @app.put('/api/platform/retrieval-checks/schedule')
    def put_schedule(body: Schedule, session: str | None = Cookie(default=None, alias='taxpearls_session')):
        actor = get_user(session)
        allow(actor, 'platform_admin')
        return save_schedule(get_store(), actor, body)

    @app.get('/api/platform/retrieval-checks/{run_id}')
    def get_run(run_id: str, session: str | None = Cookie(default=None, alias='taxpearls_session')):
        actor, store = get_user(session), get_store()
        allow(actor, 'platform_admin')
        with store.connect() as db:
            current_actor(db, actor, {'platform_admin'})
            row = db.execute('SELECT * FROM retrieval_check_runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise HTTPException(404, '检测记录不存在。')
        return run_view(row, details=True)

    @app.get('/retrieval-checks.js')
    def script():
        return FileResponse(ROOT / 'webapp/static/retrieval-checks.js', media_type='application/javascript')


def _evaluate_retrieval(on_case):
    try:
        model, _ = semantic_search.available()
        if model is None:
            raise RuntimeError('本地语义检索模型未就绪，请安装或核对模型配置。')
        cases = json.loads(CASES.read_text(encoding='utf-8-sig'))['cases']
        with tempfile.TemporaryDirectory(prefix='taxpearls-retrieval-corpus-') as directory:
            with closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.execute('PRAGMA foreign_keys=ON')
                fixtures.seed(db, Path(directory) / 'originals')
                report, _ = evaluate.evaluate(db, cases, offline=True, on_case=on_case)
    except Exception:
        report = {'retrieval_error': '本地检索测试执行失败，请检查本地语义检索模型和测试文件。'}
    return report


def evaluate_child(target):
    # The two suites have separate in-memory databases. Only case IDs and outcomes
    # cross this boundary before the final report and version checks.
    lock = Lock()
    with Path(target).with_suffix('.progress').open('wb') as events:
        def on_case(key, passed):
            with lock:
                events.write(f'{key} {int(passed)}\n'.encode('ascii'))
                events.flush()

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='ocr-check') as pool:
            ocr = pool.submit(ocr_checks.evaluate, on_case)
            report = _evaluate_retrieval(on_case)
            try:
                report['ocr'] = ocr.result()
            except Exception:
                report['ocr'] = {'error': '材料解析/OCR检查执行失败，请检查本地运行环境。'}
    Path(target).write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != '--evaluate':
        raise SystemExit('Use --evaluate <result-file>')
    evaluate_child(sys.argv[2])
