"""The mapping audit never replaces human approval or source applicability."""
from collections import Counter
from copy import deepcopy
import gzip
import json
import sqlite3
import tempfile
from pathlib import Path
import unittest

from src import engine, rule_conversion
from src.kg_retrieval import relation_search, rule_review as review
from webapp import core_reports, policy_graph as pg
from src.ai_policy_verification import apply_overlay
from src.public_policy_package import import_package, load_package

ROOT = Path(__file__).resolve().parents[1]


class RuleReviewTests(unittest.TestCase):
    def test_every_version_and_clause_matches_the_audit(self):
        versions = {r.id: rule_conversion.compile_rule(r)['rule_id'] for r in engine.load_rules(ROOT / 'rules')}
        versions['VAT-R01'] = 'VAT-R01'
        catalog = review.CATALOG
        self.assertEqual(set(versions), set(catalog['rules']))
        self.assertEqual(len(versions), 31)
        clauses = {}
        graph = set()
        codes = {v: k for k, v in versions.items()}
        for name in ('public-policy', 'policy-expansion'):
            with gzip.open(ROOT / 'data' / name / 'snapshot.json.gz') as stream:
                tables = json.load(stream)['tables']
                clauses.update({c['clause_id']: c for c in tables['Clause']})
                graph.update((codes[e['to_id']], e['from_id']) for e in tables['Relationship']
                             if e['relation_type'] == 'PROVIDES_CONTEXT' and e['to_id'] in codes)
        original = {(k, cid) for k, links in relation_search.CONTEXT_LINKS.items() for cid in links}
        audited = {(k, cid) for k, rule in catalog['rules'].items() for cid in rule['links']}
        self.assertTrue(graph | original <= audited)
        self.assertEqual(len(graph - original), 9)
        self.assertEqual(len(audited - (graph | original)), 4)
        roles, extra = Counter(), 0
        for code, version in versions.items():
            rule = review.review_for({'rule_code': code, 'rule_id': version})
            self.assertTrue(rule['review'])
            self.assertIsNone(review.review_for({'rule_code': code, 'rule_id': version + '-changed'}))
            original = relation_search.CONTEXT_LINKS[code]
            self.assertTrue(set(original) <= rule['links'].keys())
            for cid, role in rule['links'].items():
                self.assertEqual(review.scope_check(rule, clauses[cid])['role'], role)
                self.assertEqual(review.scope_check(rule, dict(clauses[cid], content='changed'))['role'], 'pending')
                if cid in original:
                    roles[role] += 1
                else:
                    extra += 1
        self.assertEqual(roles, dict(direct=21, conditional=21, pending=3, historical=1,
                                     unrelated=14, background=59))
        self.assertEqual(extra, 13)

    def setUp(self):
        self.review = review.CATALOG['rules']['R-005']
        self.b = {
            'task': {'taxpayer_type': 'general'}, 'policy_evidence': [], 'policy_leads': [],
            'bundle_status': 'needs_review', 'gaps': [{'code': 'rule_unapproved'}, {'code': 'relationship_pending'}],
            'check': {'rule_code': 'R-005', 'rule_id': self.review['rule_id'],
                      'fact_evaluation': 'FALSE', 'disposition': 'needs_review'},
            'conditions': [{'notes': json.dumps({'logic': {'type': 'amount_mismatch'}}), 'left_metric_id': 'delta'}],
            'fact_assessment': {'status': 'FACT_CONFIRMED'}, 'risk_assessment': {'status': 'NEEDS_REVIEW'},
        }

    def test_zero_tolerance_trigger_and_stale_are_distinct(self):
        for value, hit, state in [('0', 'FALSE', 'equal'), ('99', 'FALSE', 'within_tolerance'),
                                  ('100', 'FALSE', 'within_tolerance'), ('101', 'TRUE', 'triggered')]:
            b = deepcopy(self.b)
            b['check']['fact_evaluation'] = hit
            a = b['assessment'] = review.assess(b, self.review, {'delta': {'measured': value}})
            self.assertEqual(a['fact_state'], state)
            self.assertFalse(a['basis_confirmed'])
            result = core_reports.check_result({'bundle': b})
            self.assertTrue(result['pending'])
            self.assertEqual(result['status'], 'issue' if hit == 'TRUE' else 'needs_review')
            self.assertEqual(core_reports.check_result({'bundle': b, 'stale': True})['status'], 'needs_review')

    def test_missing_inputs_and_taxpayer_scope(self):
        self.b['fact_assessment']['status'] = 'FACT_INCOMPLETE'
        self.assertEqual(review.assess(self.b, self.review, {})['fact_state'], 'missing')
        self.b['task']['taxpayer_type'] = 'small_scale'
        self.assertEqual(review.assess(self.b, self.review, {})['risk'], '本项不适用')

    def test_approval_requires_an_explicit_review_of_the_right_source(self):
        with tempfile.TemporaryDirectory() as directory:
            db = sqlite3.connect(Path(directory) / 'approval.db')
            db.row_factory = sqlite3.Row
            try:
                pg.migrate(db)
                packages = [load_package(ROOT / 'data' / name / 'snapshot.json.gz', ROOT)
                            for name in ('public-policy', 'policy-expansion')]
                overlay = json.loads((ROOT / 'data/policy-expansion/ai_official_verification.json').read_bytes())
                for package in packages:
                    import_package(db, package, ROOT)
                apply_overlay(db, overlay, packages=packages)
                pg.sync_rules(db, engine.load_rules(ROOT / 'rules'))
                rid = self.review['rule_id']
                rows = db.execute("SELECT relationship_id,from_id FROM Relationship "
                                  "WHERE relation_type='PROVIDES_CONTEXT' AND to_id=?", (rid,)).fetchall()
                active = [key for key, cid in rows if self.review['links'][cid] != 'unrelated']
                inactive = [key for key, cid in rows if self.review['links'][cid] == 'unrelated']
                with self.assertRaisesRegex(ValueError, '先逐条审核'):
                    pg.approve_rule(db, rid, 'test-reviewer')
                with self.assertRaisesRegex(ValueError, '适用说明'):
                    pg.review_relationships(db, active, reviewer='test-reviewer')
                with self.assertRaisesRegex(ValueError, '用途核对'):
                    pg.review_relationships(db, inactive, reviewer='test-reviewer', note='test')
                pg.review_relationships(db, active, reviewer='test-reviewer', note='核对销项口径')
                self.assertEqual(pg.approve_rule(db, rid, 'test-reviewer')['review_status'], 'approved')
                self.assertEqual(pg.get(db, 'Relationship', inactive[0])['review_status'], 'candidate')
            finally:
                db.close()

    def test_small_scale_threshold_equality_requires_review(self):
        self.b['check']['rule_code'] = 'R-025'
        self.b['facts'] = [{'name': name, 'value': '100000', 'state': 'known'}
                           for name in ('小规模.计税期全部应税销售额', '小规模.适用起征点限额')]
        self.assertEqual(review.business(self.b, {})[0], 'pending')
        self.b['check']['fact_evaluation'] = 'TRUE'
        self.assertEqual(review.business(self.b, {})[0], 'triggered')

    def test_confirmed_basis_does_not_override_pending_facts_or_failed_ai(self):
        for code, state in [('R-025', 'pending'), ('VAT-R01', 'equal')]:
            with self.subTest(code=code):
                b = deepcopy(self.b)
                rule = review.CATALOG['rules'][code]
                b['check'].update(rule_id=rule['rule_id'], rule_code=code, disposition='condition_not_met')
                b.update(gaps=[], bundle_status='ready', risk_assessment={'status': 'NO_RISK_SIGNAL'})
                b['policy_evidence'] = [{'link_review': {'role': 'direct'}, 'required': True,
                                         'applicability': 'applicable'}]
                slot = {'bundle': b}
                if code == 'R-025':
                    b['task']['taxpayer_type'] = 'small_scale'
                    b['facts'] = [{'name': name, 'value': '100000', 'state': 'known'}
                                  for name in ('小规模.计税期全部应税销售额', '小规模.适用起征点限额')]
                else:
                    b['fact_assessment']['amount'] = '0'
                    slot['ai'] = {'validated': False, 'batches': [{'status': 'failed'}]}
                b['assessment'] = review.assess(b, rule, {})
                self.assertTrue(b['assessment']['basis_confirmed'])
                self.assertEqual(core_reports.check_result(slot)['status'], 'needs_review')
                counts = core_reports.summary({code: slot})
                self.assertEqual(counts['business'], {state: 1})
                self.assertEqual((counts['needs_review'], counts['not_met']), (1, 0))
                if code == 'VAT-R01':
                    slot['ai'] = {'validated': True}
                    self.assertEqual(core_reports.summary({code: slot})['not_met'], 1)

    def test_background_and_search_hits_cannot_approve_a_rule(self):
        self.b.update(gaps=[], bundle_status='ready', risk_assessment={'status': 'NO_RISK_SIGNAL'})
        item = {'link_review': {'role': 'background'}, 'required': True, 'applicability': 'applicable'}
        self.b['policy_evidence'] = [item]
        self.assertFalse(review.assess(self.b, self.review, {})['basis_confirmed'])
        item.update(link_review={'role': 'direct'}, retrieval_only=True)
        self.assertFalse(review.assess(self.b, self.review, {})['basis_confirmed'])
        item['retrieval_only'] = False
        self.assertTrue(review.assess(self.b, self.review, {})['basis_confirmed'])
