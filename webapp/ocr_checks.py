"""Offline material acceptance using the production parser and image-only synthetic PDFs."""
from contextlib import closing
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3

from src import core_mapping, core_materials, local_ocr
from src.kg_retrieval.common import digest
from src.settings import AISettings

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests/fixtures/ocr_checks'
ENGINE = ROOT / 'prototype/ocr'
# Expected values are taken from the synthetic source documents, before rasterization.
SAMPLES = {
    'O01': ('service.pdf', 'invoice_detail', 1, [
        {'invoice_no': '0071366654431853364', 'issue_date': '2026-05-12',
         'amount_excluding_tax': '18123.93', 'tax_amount': '2093.47', 'amount_including_tax': '20217.40'},
    ]),
    'O02': ('declaration.pdf', 'vat_declaration', 2, [
        {'item_key': '1', 'column_scope': '一般项目本月数', 'declared_value': '1000.00'},
        {'item_key': '11', 'column_scope': '一般项目本月数', 'declared_value': '130.00'},
    ]),
    'O03': ('split.pdf', 'account_balance', 7, [
        {'account_code': '001010', 'account_name': '银行存款', 'current_debit': '911.49', 'current_credit': '1503.43'},
        {'account_code': '001011', 'account_name': '应付账款', 'current_debit': '550.10', 'current_credit': '1031.53'},
    ]),
}
CASE_IDS = (*SAMPLES, 'O04')
AMOUNTS = {'amount_excluding_tax', 'tax_amount', 'amount_including_tax', 'declared_value',
           'current_debit', 'current_credit'}


@lru_cache(maxsize=128)
def _hash(path, size, modified, changed):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _fingerprint(path):
    stat = path.stat()
    return _hash(path, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def version():
    """Bind approval to the deployed parser, worker, models, fixtures and selected interpreter."""
    configured = local_ocr.interpreter()
    exe = configured and shutil.which(configured)
    if not exe:
        return None
    files = [Path(__file__), ROOT / 'webapp/retrieval_checks.py',
             ROOT / 'src/core_materials.py', ROOT / 'src/local_ocr.py', ROOT / 'src/core_mapping.py',
             *(FIXTURES / name for name, *_ in SAMPLES.values()),
             *ENGINE.glob('*.py'), *ENGINE.glob('*.json'), *ENGINE.glob('models/*.onnx'),
             *ENGINE.glob('v52/*.py'), ENGINE / 'v52/amount.onnx', ENGINE / 'v52/calibration.json']
    try:
        return digest([exe, _fingerprint(Path(exe)),
                       [os.getenv(k) for k in ('OCR_NUMERIC', 'OCR_BASELINE', 'TAXPEARLS_OCR_THREADS')],
                       {p.relative_to(ROOT).as_posix(): _fingerprint(p) for p in sorted(files)}])
    except OSError:
        return None


def passed(report):
    if not isinstance(report, dict) or not report.get('version') or report.get('error'):
        return False
    cases = report.get('cases')
    return (report.get('gate_passed') is True and report.get('external_api_calls') == 0
            and report.get('case_count') == report.get('passed_count') == len(CASE_IDS)
            and isinstance(cases, list) and len(cases) == len(CASE_IDS)
            and all(isinstance(c, dict) and c.get('id') == key and c.get('passed') is True
                    and c.get('failures') == [] for key, c in zip(CASE_IDS, cases)))


def _verify(doc, count, expected):
    rows = doc['records']
    if len(rows) != count:
        return [f'预期 {count} 条候选，实际 {len(rows)} 条。请检查本地 OCR 依赖、模型和识别结果。']
    failures = []
    if (not doc.get('ocr_candidate') or not any(i['code'] == 'ocr_review' for i in doc['issues'])
            or not all(r.get('requires_source_review') is True for r in rows)):
        failures.append('未保留 OCR 候选的原件核对要求。')
    for index, (row, fields) in enumerate(zip(rows, expected), 1):
        for key, value in fields.items():
            if row.get(key) != value:
                failures.append(f'第 {index} 行 {key} 与合成样本不符，预期 {value}。')
            if key in AMOUNTS:
                source = row['field_sources'].get(key, {})
                if (source.get('ocr_engine') != 'local' or source.get('origin') != 'ocr_candidate'
                        or not source.get('position', '').startswith('PDF第1页/')
                        or len(source.get('box_pt') or []) != 4
                        or source.get('quote', '').replace(',', '') != value):
                    failures.append(f'第 {index} 行 {key} 的本地识别标记、页码、位置或引文不符。')
    return failures


def _timeout(raw, mapper):
    # Only in the isolated checker process. Force a cold worker past its deadline.
    local_ocr.shutdown()
    timeout = local_ocr._TIMEOUT
    try:
        local_ocr._TIMEOUT = 0
        doc = core_materials.parse(raw, 'timeout.pdf', 'invoice_detail', 'O04', mapper, ocr=True)
    finally:
        local_ocr._TIMEOUT = timeout
    if doc['records'] or not any(i['code'] == 'ocr_failed' for i in doc['issues']) or local_ocr._worker is not None:
        return ['超时后未正确停止识别或仍返回候选。']
    return []


def evaluate(on_case=None):
    stamp = version()
    if not stamp:
        return {'error': '本地 OCR 运行环境或样本未就绪，请检查 TAXPEARLS_OCR_PYTHON 和部署文件。'}
    cases = []
    calls = 0
    with closing(sqlite3.connect(':memory:')) as db:
        db.row_factory = sqlite3.Row
        core_mapping.migrate(db)
        for key in CASE_IDS:
            mapper = core_mapping.Mapper(db, 'synthetic', 'check', key, settings=AISettings(enabled=False, max_calls=0))
            try:
                name, kind, count, expected = SAMPLES.get(key, SAMPLES['O01'])
                raw = (FIXTURES / name).read_bytes()
                if key == 'O04':
                    failures = _timeout(raw, mapper)
                else:
                    doc = core_materials.parse(raw, name, kind, key, mapper, ocr=True)
                    failures = _verify(doc, count, expected)
            except Exception:
                failures = ['执行异常，请检查本地 OCR 依赖及合成样本。']
            calls += mapper.calls
            if mapper.calls:
                failures.append('检测期间尝试调用外部模型。')
            cases.append({'id': key, 'passed': not failures, 'failures': failures})
            if on_case:
                on_case(key, not failures)
    total = sum(c['passed'] for c in cases)
    return {'version': stamp, 'cases': cases, 'case_count': len(cases), 'passed_count': total,
            'gate_passed': total == len(cases), 'external_api_calls': calls}
