"""Durable platform checks, authorization, scheduling and real offline execution."""
import json
import os
from pathlib import Path
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.kg_retrieval import semantic_search
from webapp import knowledge_evidence, retrieval_checks as checks
from webapp.access import AccessDenied
from webapp.storage import Store


def passing_report():
    return {'gate_passed': True, 'data_scope': 'synthetic',
            'ocr': {'version': 'ocr-v1', 'gate_passed': True, 'case_count': 4, 'passed_count': 4,
                    'external_api_calls': 0,
                    'cases': [{'id': k, 'passed': True, 'failures': []} for k in ('O01', 'O02', 'O03', 'O04')]}, 'model_fingerprints': ['synthetic-model'],
            'implementation_fingerprint': checks.implementation_fingerprint(), 'gold_cases_hash': checks.cases_version(),
            'case_count': 13, 'passed_count': 13,
            'cases': [{'id': f'K{i:02}', 'passed': True, 'failures': [], 'expected': ['synthetic'], 'actual': ['synthetic']} for i in range(1, 14)],
            'metrics': {'recall': 1, 'precision': 1, 'exception_coverage': 1, 'change_relation_coverage': 1,
                        'source_traceability': 1, 'wrong_period_region_uses': 0, 'invented_references': 0,
                        'duplicate_clauses': 0, 'semantic_ready': True, 'external_api_calls': 0}}


class RetrievalCheckTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {'TAXPEARLS_FIELD_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
                                             'TAXPEARLS_AI_ENABLED': '0', 'TAXPEARLS_MATERIAL_QUEUE_ENABLED': '0'})
        environment.start(); self.addCleanup(environment.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / 'test.db')
        self.admin = self.store.create_initial_admin('platform', 'Test-checks-2026!', '平台', 'platform')
        self.other = self.store.create_user('business', 'Test-checks-2026!', '机构', 'org_admin', 'business')
        self.actor = self.admin
        state = patch.object(checks, '_store_getter', lambda: self.store)
        state.start(); self.addCleanup(state.stop)
        model = patch.object(checks.semantic_search, 'available', return_value=(SimpleNamespace(fingerprint='synthetic-model', manifest={'model_id': 'synthetic-model'}), ''))
        model.start(); self.addCleanup(model.stop)
        self.enterContext(patch.object(checks.ocr_checks, 'version', return_value='ocr-v1'))
        app = FastAPI()

        @app.exception_handler(AccessDenied)
        def denied(request, error):
            from fastapi.responses import JSONResponse
            return JSONResponse({'detail': str(error)}, status_code=error.status)

        def allow(actor, *roles):
            if actor['role'] not in roles:
                raise HTTPException(403, '无权访问')

        checks.register(app, lambda: self.store, lambda session: self.actor, allow)
        self.client = TestClient(app)

    def test_only_live_platform_admin_can_read_start_or_configure(self):
        for actor in (self.other, {**self.admin, 'role': 'accountant'}):
            self.actor = actor
            self.assertEqual(self.client.get('/api/platform/retrieval-checks').status_code, 403)
            self.assertEqual(self.client.post('/api/platform/retrieval-checks').status_code, 403)
            self.assertEqual(self.client.put('/api/platform/retrieval-checks/schedule', json={'enabled': True, 'interval_hours': 24, 'revision': 0}).status_code, 403)
        self.actor = self.admin
        with self.store.connect() as db:
            db.execute('UPDATE users SET active=0 WHERE id=?', (self.admin['id'],))
        self.assertEqual(self.client.post('/api/platform/retrieval-checks').status_code, 403)

    def test_manual_check_is_async_single_flight_and_survives_new_store(self):
        queued = self.client.post('/api/platform/retrieval-checks')
        self.assertEqual(queued.status_code, 202)
        self.assertEqual(self.client.post('/api/platform/retrieval-checks').status_code, 409)
        checks.Worker(lambda: self.store, runner=lambda stop: passing_report()).tick()
        result = self.client.get('/api/platform/retrieval-checks/' + queued.json()['id']).json()
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['passed_count'], 13)
        self.assertTrue(checks.current_gate(Store(self.store.path))['passed'])
        state = self.client.get('/api/platform/retrieval-checks').json()
        self.assertTrue(state['gate']['passed'])
        self.assertEqual(state['history'][0]['id'], result['id'])

    def test_enqueue_wakes_worker_and_progress_is_never_a_pass(self):
        api = '/api/platform/retrieval-checks'
        with patch.object(checks, '_pending', Event()) as wake:
            identity = self.client.post(api).json()['id']
            self.assertTrue(wake.is_set())
        url = api + '/' + identity

        def run(stop, publish):
            publish({'K01': True, 'O01': False})
            partial = self.client.get(url).json()
            self.assertEqual(partial['progress'], {'K01': True, 'O01': False})
            self.assertEqual(partial['status'], 'running')
            self.assertFalse(partial['report'])
            self.assertEqual(self.client.get(api).json()['active']['progress'], partial['progress'])
            self.actor = self.other
            self.assertEqual(self.client.get(url).status_code, 403)
            self.actor = self.admin
            publish(dict.fromkeys((*checks.RETRIEVAL_IDS, *checks.ocr_checks.CASE_IDS), True))
            self.assertEqual(self.client.get('/readyz').status_code, 503)
            return passing_report()

        with patch.object(checks, 'run_suite', side_effect=run):
            checks.Worker(lambda: self.store).tick()
        result = self.client.get(url).json()
        self.assertEqual(result['status'], 'passed')
        self.assertGreaterEqual(result['duration_ms'], 0)
        self.assertNotIn('progress', result)
        self.assertTrue(checks.report_gate(result['report']))

    def test_readiness_requires_both_in_one_run_and_never_uses_old_cli_report(self):
        def assert_ready(expected):
            response = self.client.get('/readyz')
            self.assertEqual(response.status_code, 200 if expected else 503)
            self.assertEqual(response.json(), {'ready': expected})
            self.assertEqual(knowledge_evidence.acceptance_gate()['passed'], expected)
            self.assertEqual(self.client.get('/api/platform/retrieval-checks').json()['gate']['passed'], expected)

        with patch.object(knowledge_evidence, 'ROOT', Path(self.store.path).parent):
            legacy = passing_report()
            del legacy['ocr']
            path = knowledge_evidence.ROOT / 'output/kg-retrieval/retrieval_report.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(legacy), encoding='utf8')
            assert_ready(False)
        for mode in ('legacy', 'both', 'ocr', 'retrieval', 'both'):
            with self.subTest(mode=mode):
                report = passing_report()
                if mode == 'ocr':
                    report['ocr']['cases'][0].update(passed=False, failures=['金额错误'])
                if mode == 'retrieval':
                    report['cases'][0]['passed'] = False
                job = checks.enqueue(self.store, self.admin)
                checks.Worker(lambda: self.store, runner=lambda stop: report).tick()
                if mode == 'legacy':
                    with self.store.connect() as db:
                        db.execute('UPDATE retrieval_check_runs SET report_json=? WHERE id=?',
                                   (json.dumps(legacy), job['id']))
                assert_ready(mode == 'both')
                gate = knowledge_evidence.acceptance_gate()
                self.assertEqual(gate['retrieval']['passed'], mode != 'retrieval')
                self.assertEqual(gate['ocr']['passed'], mode not in ('legacy', 'ocr'))
        for version in (None, 'ocr-v2'):
            with patch.object(checks.ocr_checks, 'version', return_value=version):
                assert_ready(False)

    def test_missing_duplicated_cases_external_calls_and_drift_cannot_pass(self):
        for change in ('missing', 'duplicate', 'external', 'drift', 'during'):
            with self.subTest(change=change):
                report = passing_report()
                ocr = report['ocr']
                if change == 'missing':
                    del report['ocr']
                elif change == 'duplicate':
                    ocr['cases'][-1]['id'] = 'O01'
                elif change == 'external':
                    ocr['external_api_calls'] = 1
                elif change == 'drift':
                    ocr['version'] = 'old'
                checks.enqueue(self.store, self.admin)
                with patch.object(checks.ocr_checks, 'version', side_effect=['ocr-v1', 'new' if change == 'during' else 'ocr-v1']):
                    checks.Worker(lambda: self.store, runner=lambda stop: report).tick()
                self.assertFalse(checks.current_gate(self.store)['passed'])

    def test_failed_case_is_preserved_and_cannot_enable_gate(self):
        report = passing_report()
        report['cases'][0].update(passed=False, failures=['缺少期望条款：synthetic'])
        report.update(passed_count=12, gate_passed=False)
        identity = checks.enqueue(self.store, self.admin)['id']
        checks.Worker(lambda: self.store, runner=lambda stop: report).tick()
        result = self.client.get('/api/platform/retrieval-checks/' + identity).json()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['report']['cases'][0]['failures'], ['缺少期望条款：synthetic'])
        self.assertFalse(checks.current_gate(self.store)['passed'])

    def test_schedule_is_persistent_due_only_and_uses_revision(self):
        body = {'enabled': True, 'interval_hours': 24, 'revision': 0}
        self.assertEqual(self.client.put('/api/platform/retrieval-checks/schedule', json=body).status_code, 200)
        self.assertEqual(self.client.put('/api/platform/retrieval-checks/schedule', json=body).status_code, 409)
        for invalid in (0, 721, 1.5):
            self.assertEqual(self.client.put('/api/platform/retrieval-checks/schedule', json={**body, 'interval_hours': invalid}).status_code, 422)
        calls = []
        worker = checks.Worker(lambda: Store(self.store.path), runner=lambda stop: calls.append(True) or passing_report())
        worker.tick(); self.assertEqual(calls, [])
        with self.store.connect() as db:
            db.execute('UPDATE retrieval_check_settings SET next_due=0')
        worker.tick(); worker.tick()
        self.assertEqual(len(calls), 1)
        state = self.client.get('/api/platform/retrieval-checks').json()
        self.assertEqual(state['history'][0]['trigger'], 'scheduled')
        self.assertTrue(state['schedule']['next_due'])
        self.assertEqual(self.client.put('/api/platform/retrieval-checks/schedule', json={'enabled': False, 'interval_hours': 24, 'revision': 1}).status_code, 200)

    def test_two_workers_share_lease_and_do_not_repeat_a_job(self):
        checks.enqueue(self.store, self.admin)
        entered, release = Event(), Event()
        calls = []

        def runner(stop):
            calls.append(True); entered.set()
            release.wait(5)
            return passing_report()

        first = checks.Worker(lambda: self.store, runner=runner)
        thread = Thread(target=first.tick); thread.start()
        try:
            self.assertTrue(entered.wait(5))
            checks.Worker(lambda: self.store, runner=runner).tick()
            self.assertEqual(len(calls), 1)
        finally:
            release.set(); thread.join(10)
        self.assertFalse(thread.is_alive())

    def test_version_drift_missing_model_and_revoked_actor_never_publish_pass(self):
        for kind in ('code', 'cases', 'revoke', 'model'):
            with self.subTest(kind=kind):
                with self.store.connect() as db:
                    db.execute('UPDATE users SET active=1 WHERE id=?', (self.admin['id'],))
                checks.enqueue(self.store, self.admin)

                def runner(stop):
                    report = passing_report()
                    if kind == 'code':
                        report['implementation_fingerprint'] = 'old'
                    elif kind == 'cases':
                        report['gold_cases_hash'] = 'old'
                    elif kind == 'revoke':
                        with self.store.connect() as db:
                            db.execute('UPDATE users SET active=0 WHERE id=?', (self.admin['id'],))
                    return report

                checks.Worker(lambda: self.store, runner=runner).tick()
                if kind == 'model':
                    with patch.object(checks.semantic_search, 'available', return_value=(None, 'missing')):
                        self.assertEqual(checks.current_gate(self.store)['code'], 'model_unavailable')
                    with patch.object(checks.semantic_search, 'available', return_value=(SimpleNamespace(fingerprint='other'), '')):
                        self.assertEqual(checks.current_gate(self.store)['code'], 'model_changed')
                else:
                    self.assertFalse(checks.current_gate(self.store)['passed'])

    def test_stale_running_job_is_recorded_as_interrupted(self):
        identity = checks.enqueue(self.store, self.admin)['id']
        with self.store.connect() as db:
            db.execute("UPDATE retrieval_check_runs SET status='running',lease_until=0 WHERE id=?", (identity,))
        checks.Worker(lambda: self.store, runner=lambda stop: self.fail('must not run an expired claim')).tick()
        result = self.client.get('/api/platform/retrieval-checks/' + identity).json()
        self.assertEqual(result['status'], 'interrupted')
        self.assertFalse(checks.current_gate(self.store)['passed'])

    def test_missing_test_files_are_reported_without_endless_queued_job(self):
        identity = checks.enqueue(self.store, self.admin)['id']
        with patch.object(checks, 'CASES', Path('missing-synthetic-cases.json')):
            checks.Worker(lambda: self.store, runner=lambda stop: self.fail('must not run')).tick()
            result = self.client.get('/api/platform/retrieval-checks/' + identity).json()
            self.assertEqual(result['status'], 'error')
            self.assertEqual(checks.current_gate(self.store)['code'], 'test_files_missing')
            self.assertEqual(self.client.get('/api/platform/retrieval-checks').status_code, 200)


class OfflineExecutionTests(unittest.TestCase):
    def test_parallel_suites_publish_only_complete_known_cases(self):
        retrieval, ocr = Event(), Event()

        def retrieval_suite(on_case):
            retrieval.set()
            if not ocr.wait(3):
                raise AssertionError('OCR did not start in parallel')
            on_case('K01', True)
            return passing_report()

        def ocr_suite(on_case):
            ocr.set()
            if not retrieval.wait(3):
                raise AssertionError('retrieval did not start in parallel')
            on_case('O01', False)
            return {'gate_passed': False}

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(checks, '_evaluate_retrieval', retrieval_suite), \
                patch.object(checks.ocr_checks, 'evaluate', ocr_suite):
            target = Path(directory) / 'result.json'
            checks.evaluate_child(target)
            progress = target.with_suffix('.progress')
            with progress.open('ab') as events:
                events.write(b'unknown 1\nO02 1')
            self.assertEqual(checks._progress(progress), {'K01': True, 'O01': False})
            self.assertFalse(checks.report_gate(json.loads(target.read_text(encoding='utf8'))))

    def test_wrong_amount_missing_quote_position_or_review_rejects_candidate(self):
        source = dict(ocr_engine='local', origin='ocr_candidate', position='PDF第1页/行1',
                      box_pt=[[0, 0], [1, 0], [1, 1], [0, 1]], quote='100.00')
        row = dict(requires_source_review=True, declared_value='100.00', field_sources={'declared_value': source})
        doc = dict(records=[row], ocr_candidate=True, issues=[{'code': 'ocr_review'}])

        def failures():
            return checks.ocr_checks._verify(doc, 1, [{'declared_value': '100.00'}])

        self.assertFalse(failures())
        for key in ('position', 'box_pt', 'quote', 'ocr_engine'):
            with self.subTest(key=key), patch.dict(source, {key: ''}):
                self.assertTrue(failures())
        for change in ({'requires_source_review': False}, {'declared_value': '10.00'}):
            with patch.dict(row, change):
                self.assertTrue(failures())

    def test_no_ocr_environment_never_falls_back_to_cloud(self):
        with patch.object(checks.ocr_checks.local_ocr, 'interpreter', return_value=''), \
                patch('src.core_materials.chat_content') as cloud:
            report = checks.ocr_checks.evaluate()
        cloud.assert_not_called()
        self.assertIn('error', report)
        self.assertFalse(checks.ocr_checks.passed(report))

    def test_ocr_runs_even_when_retrieval_model_is_missing(self):
        if not checks.ocr_checks.version():
            self.skipTest('optional local OCR runtime is not installed')
        with tempfile.TemporaryDirectory() as directory, patch.object(semantic_search, 'available', return_value=(None, '')), \
                patch('src.core_materials.chat_content') as cloud, patch('src.core_mapping.chat_content') as mapping:
            target = Path(directory) / 'result.json'
            checks.evaluate_child(target)
            report = json.loads(target.read_text(encoding='utf-8'))
        cloud.assert_not_called()
        mapping.assert_not_called()
        self.assertTrue(checks.ocr_checks.passed(report['ocr']), report)
        self.assertFalse(checks.report_gate(report))


    def test_real_isolated_suite_never_calls_external_llm(self):
        model, _ = semantic_search.available()
        if model is None:
            self.skipTest('optional local embedding model is not installed')
        with tempfile.TemporaryDirectory() as directory, patch('src.ai_transport.chat_content', side_effect=AssertionError('no external LLM')):
            target = Path(directory) / 'result.json'
            checks.evaluate_child(target)
            report = json.loads(target.read_text(encoding='utf-8'))
            progress = checks._progress(target.with_suffix('.progress'))
        self.assertTrue(all(progress[k] for k in checks.RETRIEVAL_IDS))
        self.assertTrue(checks.retrieval_passed(report), report)
        if checks.ocr_checks.version():
            self.assertTrue(checks.report_gate(report), report['ocr'])
            self.assertTrue(all(progress[k] for k in checks.ocr_checks.CASE_IDS))
        else:
            self.assertFalse(checks.report_gate(report))
        self.assertEqual(report['case_count'], 13)
        self.assertEqual(report['metrics']['external_api_calls'], 0)


if __name__ == '__main__':
    unittest.main()
