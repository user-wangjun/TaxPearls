"""Public-only text RAG contracts, scoped retrieval, provenance and stream harness."""
import asyncio
import hashlib
import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from src.kg_retrieval import semantic_search
from src.settings import AISettings
from src.ai_transport import TransportError
from webapp import public_rag as rag, node_qa, policy_graph, app as module
from tests import test_node_qa


def fixtures(db):
    policy_graph.migrate(db)
    for pid, region, title in [('national', 'CN', '增值税测试资料（合成）'), ('gd', 'CN-GD', '广东契税测试资料（合成）'),
                               ('sh', 'CN-SH', '上海契税测试资料（合成）')]:
        db.execute('INSERT INTO Policy(policy_id,title,issuer,region_code,source_url,validity_status,effective_from) '
                   'VALUES (?,?,?,?,?,?,?)', (pid, title, '测试机构', region, 'https://example.invalid/mock/'+pid, 'unverified', '2024-01-01'))
    for cid, pid, parent, text, start, end in [
        ('credit', 'national', None, '合成测试：增值税进项税额抵扣应核对凭证，存在例外，不是真实政策。', '2024-01-01', None),
        ('refund', 'national', None, '合成测试：退税申请需要核对申请条件和材料。', '2024-01-01', None),
        ('gd-rate', 'gd', None, '合成测试：契税地区条件应以广东省相关规定为依据。', '2024-01-01', None),
        ('sh-rate', 'sh', None, '合成测试：契税地区条件应以上海市相关规定为依据。', '2024-01-01', None),
        ('old', 'national', None, '合成测试：旧版研发费用加计扣除口径。', '2020-01-01', '2023-12-31'),
        ('new', 'national', None, '合成测试：新版研发费用加计扣除口径。', '2024-01-01', None),
        ('parent', 'national', None, '合成测试：本章中所说的费用应符合统一定义。', None, None),
        ('child', 'national', 'parent', '合成测试：职工教育经费条件。', None, None),
    ]:
        db.execute('INSERT INTO Clause(clause_id,policy_id,parent_clause_id,clause_label,sort_index,content,source_location,'
                   'effective_from,effective_to,extraction_status) VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (cid, pid, parent, cid, 1, text, 'C:/private/original.txt:L5', start, end, 'needs_review'))
    db.commit()


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        fixtures(self.db)
        self.local = patch.object(rag, 'semantic', return_value={'status': 'not_ready', 'hits': [], 'message': '仅关键词'})
        self.local.start()
        self.addCleanup(self.local.stop)

    def test_history_reloads_current_rows_parents_and_falls_back_for_expired_sources(self):
        self.db.execute("UPDATE Clause SET content='更新后的原文' WHERE clause_id='child'")
        with patch.object(rag, '_rank_candidates', wraps=rag._rank_candidates) as rank:
            payload, meta = rag.retrieve(self.db, '请简述', reuse_clauses=['child'])
            rank.assert_not_called()
            self.assertEqual(meta['retrieval_mode'], 'history')
            nodes = {n['clause_id']: n['content'] for n in payload['nodes']}
            self.assertEqual(nodes['child'], '更新后的原文')
            self.assertIn('parent', nodes)
            payload, meta = rag.retrieve(self.db, '研发费用', as_of='2026-02-01', reuse_clauses=['old'])
            rank.assert_called_once()
            self.assertNotIn('old', [n['clause_id'] for n in payload['nodes']])
            rag.retrieve(self.db, '简述', reuse_clauses=['child'], supplement_queries=['退税申请'])
            self.assertEqual(rank.call_count, 2)

    def test_direct_question_retrieves_complete_original_and_provenance(self):
        payload, manifest = rag.retrieve(self.db, '进项税额抵扣有哪些规定？')
        self.assertIn('credit', [row['clause_id'] for row in payload['nodes']])
        source = next(row for row in payload['nodes'] if row['clause_id'] == 'credit')
        self.assertIn('存在例外', source['content'])
        self.assertEqual(source['validity_status'], 'unverified')
        self.assertNotIn('private', json.dumps(payload))
        self.assertEqual(source['source_location'], '')
        self.assertEqual(manifest['retrieval_mode'], 'keyword_only')
        self.assertEqual(manifest['utf8_bytes'], len(node_qa.canonical(payload).encode()))

    def test_model_view_drops_stored_identifiers_but_keeps_meaning(self):
        payload, _ = rag.retrieve(self.db, '进项税额抵扣有哪些规定？')
        view = rag.model_view(payload)
        for node in view['nodes']:
            for hidden in ('clause_id', 'version', 'content_hash', 'source_locations', 'source_clause_ids',
                           'evidence_spans', 'original_text_sha256', 'original_char_count', 'selection_kind'):
                self.assertNotIn(hidden, node)
            for kept in ('id', 'label', 'content', 'temporal_role', 'validity_status'):
                self.assertIn(kept, node)
        for check in view['source_checks']:
            for hidden in ('start_char', 'end_char', 'source_content_hash'):
                self.assertNotIn(hidden, check)
            self.assertIn('text', check)
        self.assertTrue(any('clause_id' in node for node in payload['nodes']))

    def test_planned_core_queries_lead_retrieval_without_losing_raw_facts_or_filters(self):
        question='我方是境内一般纳税人，背景涉及2025年和2026年，请解释进项税额抵扣的凭证要求。'
        queries=['进项税额抵扣凭证条件','费用的定义和范围']
        payload,manifest=rag.retrieve(self.db,question,as_of='2026-02-15',
            query_plan={'status':'used','queries':queries,'periods':[]})
        self.assertEqual(rag.semantic.call_args.args[1],' '.join(queries))
        self.assertIn(question,rag.semantic.call_args.kwargs['queries'])
        self.assertEqual(payload['question'],question)
        self.assertEqual(payload['as_of'],'2026-02-15')
        self.assertEqual(manifest['scope']['date_source'],'user_filter')
        self.assertIn('credit',[n['clause_id'] for n in payload['nodes']])

    def test_failed_or_empty_plan_keeps_original_question_as_search_fallback(self):
        question='解释退税申请资料'
        for plan in [{'status':'fallback','queries':['不应使用的整理']}, {'status':'used','queries':[]}]:
            with self.subTest(plan=plan):
                payload,_=rag.retrieve(self.db,question,query_plan=plan)
                self.assertEqual(rag.semantic.call_args.args[1],question)
                self.assertEqual(payload['question'],question)

    def test_mixed_query_routes_keep_both_topics_near_the_front(self):
        question = '怎么查进项税额的凭证要求？广东契税的地区规定又是什么？'
        searches = ['进项税额抵扣凭证要求', '广东契税地区条件']
        plan = {'status': 'used', 'queries': searches, 'subquestions': [
            {'quote': quote + '？', 'queries': [search], 'unresolved_reference': ''}
            for quote, search in zip(question.split('？'), searches)]}
        payload, _ = rag.retrieve(self.db, question, query_plan=plan)
        self.assertEqual([part['id'] for part in payload['question_parts']], ['Q1', 'Q2'])
        self.assertEqual({node['clause_id'] for node in payload['nodes'][:2]}, {'credit', 'gd-rate'})
        matched = {node['clause_id']: node.get('matched_question_ids', []) for node in payload['nodes']}
        self.assertIn('Q1', matched['credit'])
        self.assertIn('Q2', matched['gd-rate'])
        self.assertNotIn('sh-rate', [node['clause_id'] for node in payload['nodes']])

    def test_split_fallback_does_not_drop_an_explicit_subquestion(self):
        question = '什么是进项税额？我们这笔能抵扣吗？'
        plan = {'status': 'used', 'queries': ['进项税额定义'], 'subquestions': [
            {'quote': '什么是进项税额？', 'queries': ['进项税额定义'], 'unresolved_reference': ''}]}
        for planning in (plan, {'status': 'fallback'}):
            with self.subTest(planning=planning):
                payload, _ = rag.retrieve(self.db, question, query_plan=planning)
                self.assertEqual([part['question'] for part in payload['question_parts']],
                                 ['什么是进项税额？', '我们这笔能抵扣吗？'])
                self.assertIn('credit', [node['clause_id'] for node in payload['nodes']])

    def test_source_check_cost_is_budgeted_without_silently_dropping_checks(self):
        body='\n'.join('不可省略核对：第'+str(i)+'类主体不得享受该项优惠。' for i in range(30))
        self.db.execute("UPDATE Clause SET content=? WHERE clause_id='credit'",(body,))
        payload,manifest=rag.retrieve(self.db,'不可省略核对',budget=48000)
        self.assertEqual(len(payload['source_checks']),30)
        self.assertEqual(manifest['source_check_count'],30)
        self.assertLessEqual(len(node_qa.canonical(payload).encode()),48000)
        without={k:v for k,v in payload.items() if k!='source_checks'}
        with self.assertRaises(HTTPException) as exc:
            rag.retrieve(self.db,'不可省略核对',budget=len(node_qa.canonical(without).encode())+600)
        self.assertEqual(exc.exception.status_code,413)

    def test_metadata_document_title_is_searchable(self):
        self.db.execute("UPDATE Policy SET document_no='演示字〔2025〕137号' WHERE policy_id='gd'")
        payload, _ = rag.retrieve(self.db, '演示字〔2025〕137号讲什么？')
        self.assertIn('gd-rate', [row['clause_id'] for row in payload['nodes']])

    def test_region_aliases_filter_before_top_k(self):
        for region in ['CN-GD', 'CN-44']:
            payload, _ = rag.retrieve(self.db, '契税地区规定', region=region)
            self.assertIn('gd-rate', [row['clause_id'] for row in payload['nodes']])
            self.assertNotIn('sh-rate', [row['clause_id'] for row in payload['nodes']])
        payload, _ = rag.retrieve(self.db, '契税地区规定', region='CN')
        self.assertFalse(payload['nodes'])

    def test_date_keeps_requested_version_and_unknown_end_is_not_invented(self):
        # Explicit clause dates override the containing document's date.
        old, _ = rag.retrieve(self.db, '研发费用加计扣除', as_of='2023-06-01')
        self.assertEqual([n['clause_id'] for n in old['nodes']], ['old'])
        new, _ = rag.retrieve(self.db, '研发费用加计扣除', as_of='2025-06-01')
        self.assertEqual([n['clause_id'] for n in new['nodes']], ['new'])
        self.assertIsNone(new['nodes'][0]['effective_to'])

    def test_general_question_has_no_implied_date_and_keeps_version_metadata(self):
        payload, manifest = rag.retrieve(self.db, '研发费用加计扣除')
        self.assertEqual({n['clause_id'] for n in payload['nodes']}, {'old', 'new'})
        self.assertIsNone(manifest['reference_date'])
        self.assertEqual(manifest['scope']['date_source'], 'unspecified')
        self.assertNotIn('requested_on', payload)
        self.assertTrue(all(n['effective_from'] for n in payload['nodes']))

    def test_explicit_current_question_and_date_select_matching_version(self):
        current, manifest = rag.retrieve(self.db, '目前研发费用加计扣除')
        self.assertEqual([n['clause_id'] for n in current['nodes']], ['new'])
        self.assertEqual(manifest['scope']['date_source'], 'question_current')
        old, manifest = rag.retrieve(self.db, '2023年6月1日研发费用加计扣除')
        self.assertEqual([n['clause_id'] for n in old['nodes']], ['old'])
        self.assertEqual(manifest['reference_date'], '2023-06-01')

    def test_explicit_year_selects_overlapping_versions_without_inventing_a_day(self):
        historical, manifest = rag.retrieve(self.db, '2023年研发费用加计扣除')
        self.assertEqual([n['clause_id'] for n in historical['nodes']], ['old'])
        self.assertIsNone(manifest['reference_date'])
        self.assertEqual(manifest['scope']['date_source'], 'question_year')
        self.assertEqual(manifest['scope']['period_start'], '2023-01-01')
        self.assertEqual(manifest['scope']['period_end'], '2023-12-31')
        self.db.execute("UPDATE Clause SET effective_from='2023-07-01' WHERE clause_id='new'")
        historical, _ = rag.retrieve(self.db, '2023年研发费用加计扣除')
        self.assertEqual({n['clause_id'] for n in historical['nodes']}, {'old', 'new'})

    def test_separate_months_exclude_gap_only_versions_but_continuous_span_includes_them(self):
        self.db.execute("INSERT INTO Clause(clause_id,policy_id,clause_label,sort_index,content,effective_from,"
                        "effective_to,extraction_status) VALUES('gap','national','gap',0,"
                        "'合成：研发费用加计扣除的中间版本。','2024-01-01','2024-12-31','parsed')")
        separate, manifest = rag.retrieve(self.db, '2023年8月和2025年2月的研发费用加计扣除')
        self.assertEqual(manifest['scope']['periods'], [
            {'start': '2023-08-01', 'end': '2023-08-31'}, {'start': '2025-02-01', 'end': '2025-02-28'}])
        self.assertNotIn('gap', [n['clause_id'] for n in separate['nodes']])
        old = next(n for n in separate['nodes'] if n['clause_id']=='old')
        self.assertEqual(old['applicable_periods'], [{'start': '2023-08-01', 'end': '2023-08-31'}])
        continuous, manifest = rag.retrieve(self.db, '从2023年8月至2025年2月的研发费用加计扣除')
        self.assertEqual(manifest['scope']['periods'], [{'start': '2023-08-01', 'end': '2025-02-28'}])
        self.assertIn('gap', [n['clause_id'] for n in continuous['nodes']])

    def test_month_precision_leap_year_and_iso_range_are_preserved(self):
        for question in ['2024年2月至2025年3月', '2024-02到2025-03']:
            _, as_of, scope = rag.reference_scope(question, '', None)
            self.assertIsNone(as_of)
            self.assertEqual(scope['periods'], [{'start': '2024-02-01', 'end': '2025-03-31'}])
        self.assertEqual(rag.question_periods('2024年2月'), [{'start': '2024-02-01', 'end': '2024-02-29'}])

    def test_numeric_date_separators_normalize_at_question_entry_without_rewriting_text(self):
        for value in ('2025/12/31', '2025.12.31', '2025 / 12 / 31', '2025-12-31', '2025年12月31日'):
            with self.subTest(value=value):
                question = f'按{value}的业务日期找依据'
                _, as_of, scope = rag.reference_scope(question, '', None)
                self.assertEqual(as_of, '2025-12-31')
                self.assertEqual(scope['date_source'], 'question')
                self.assertIn(value, question)
        self.assertEqual(rag.question_periods('2025/12/31与2026/01/01'),
                         [{'start': '2025-12-31', 'end': '2025-12-31'},
                          {'start': '2026-01-01', 'end': '2026-01-01'}])
        self.assertEqual(rag.question_periods('2025/12至2026/02'),
                         [{'start': '2025-12-01', 'end': '2026-02-28'}])
        self.assertEqual(rag.question_periods('2024/02/29'), [{'start': '2024-02-29', 'end': '2024-02-29'}])
        self.assertEqual(rag.question_periods('2025/02/30'), [])

    def test_law_effective_year_does_not_become_an_extra_business_period(self):
        periods = rag.question_periods('比较2025年12月和2026年2月的业务，能只引用2026年才生效的新法吗？')
        self.assertEqual(periods, [{'start': '2025-12-01', 'end': '2025-12-31'},
                                   {'start': '2026-02-01', 'end': '2026-02-28'}])
        self.assertEqual(rag.question_periods('2026年生效的新法如何规定'),
                         [{'start': '2026-01-01', 'end': '2026-12-31'}])

    def test_relative_year_span_uses_local_year_and_bare_year_range_is_supported(self):
        from datetime import datetime
        with patch.object(rag, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 15)
            self.assertEqual(rag.question_periods('去年12月至今年2月'),
                             [{'start': '2025-12-01', 'end': '2026-02-28'}])
            self.assertEqual(rag.question_periods('前年和本年的处理'),
                             [{'start': '2024-01-01', 'end': '2024-12-31'},
                              {'start': '2026-01-01', 'end': '2026-12-31'}])
        self.assertEqual(rag.question_periods('2025—2026的税务处理'),
                         [{'start': '2025-01-01', 'end': '2026-12-31'}])

    def test_explicit_filter_overrides_question_span_and_reversed_span_is_rejected(self):
        payload, manifest = rag.retrieve(self.db, '2023年至2025年的研发费用加计扣除', as_of='2025-06-01')
        self.assertEqual([n['clause_id'] for n in payload['nodes']], ['new'])
        self.assertEqual(manifest['scope']['date_source'], 'user_filter')
        self.assertNotIn('periods', manifest['scope'])
        with self.assertRaises(HTTPException) as error:
            rag.retrieve(self.db, '2025年至2023年的研发费用加计扣除')
        self.assertEqual(error.exception.status_code, 422)

    def test_version_boundaries_not_calendar_years_determine_candidate_groups(self):
        self.db.execute("UPDATE Clause SET effective_from='2023-01-01',effective_to='2023-06-30' WHERE clause_id='old'")
        self.db.execute("UPDATE Clause SET effective_from='2023-07-01' WHERE clause_id='new'")
        policy = dict(self.db.execute("SELECT * FROM Policy WHERE policy_id='national'").fetchone())
        eligible = {r['clause_id']: (dict(r), policy)
                    for r in self.db.execute("SELECT * FROM Clause WHERE clause_id IN ('old','new')")}
        groups = rag.period_candidates(eligible, [{'start': '2023-01-01', 'end': '2023-12-31'}])
        self.assertEqual(groups, [frozenset({'old'}), frozenset({'new'})])
        broad = rag.period_candidates(eligible, [{'start': '1000-01-01', 'end': '9000-12-31'}])
        self.assertEqual(broad, groups)

    def test_province_in_question_narrows_public_text_scope(self):
        payload, manifest = rag.retrieve(self.db, '广东省契税相关规定')
        self.assertEqual(manifest['region'], 'CN-GD')
        self.assertNotIn('sh-rate', [n['clause_id'] for n in payload['nodes']])

    def test_single_short_tax_term_remains_searchable(self):
        payload, _ = rag.retrieve(self.db, '退税')
        self.assertIn('refund', [n['clause_id'] for n in payload['nodes']])

    def test_no_hit_does_not_invent_semantic_success(self):
        payload, manifest = rag.retrieve(self.db, '火星飞船驾驶证')
        self.assertFalse(payload['nodes'])
        self.assertEqual(manifest['semantic_status'], 'not_ready')

    def test_parent_context_included_and_missing_parent_fails_closed(self):
        payload, _ = rag.retrieve(self.db, '职工教育经费')
        self.assertEqual({n['clause_id'] for n in payload['nodes']}, {'child', 'parent'})
        self.db.execute("UPDATE Clause SET extraction_status='pending' WHERE clause_id='parent'")
        with self.assertRaises(HTTPException):
            rag.retrieve(self.db, '职工教育经费')

    def test_capacity_preserves_complete_clause_or_refuses(self):
        self.db.execute("UPDATE Clause SET content=content||? WHERE clause_id='credit'", ('完整原文'*2000,))
        with self.assertRaises(HTTPException) as error:
            rag.retrieve(self.db, '进项税额抵扣', budget=3000)
        self.assertEqual(error.exception.status_code, 413)

    def test_oversized_first_hit_does_not_hide_smaller_complete_evidence(self):
        self.db.execute("UPDATE Clause SET content=content||? WHERE clause_id='credit'", ('完整原文'*2000,))
        with patch.object(rag, 'semantic', return_value={'status': 'ready', 'hits': [('credit', .9), ('refund', .8)]}):
            payload, manifest = rag.retrieve(self.db, '进项税额抵扣与退税', budget=3500)
        self.assertIn('refund', [n['clause_id'] for n in payload['nodes']])
        self.assertNotIn('credit', [n['clause_id'] for n in payload['nodes']])
        self.assertGreater(manifest['coverage']['omitted_candidates'], 0)

    def test_short_policy_keeps_conditions_exceptions_and_transition_together(self):
        self.db.execute("UPDATE Clause SET content='合成登记办法：超过标准当期生效。' WHERE clause_id='credit'")
        self.db.execute("UPDATE Clause SET content='例外：自然人不办理登记。旧办法同时废止。' WHERE clause_id='refund'")
        import hashlib
        texts=[self.db.execute('SELECT content FROM Clause WHERE clause_id=?',(c,)).fetchone()[0] for c in ('credit','refund')]
        checksum=hashlib.sha256(''.join(texts).encode()).hexdigest()
        for cid,start,end in [('credit',0,len(texts[0])),('refund',len(texts[0]),sum(map(len,texts)))]:
            self.db.execute('UPDATE Clause SET source_location=? WHERE clause_id=?',(json.dumps({'text_sha256':checksum,'start_char':start,'end_char_exclusive':end}),cid))
        payload, _ = rag.retrieve(self.db, '超过标准当期登记生效')
        self.assertIn('refund', {c for n in payload['nodes'] for c in n.get('source_clause_ids',[n['clause_id']])})
        self.assertIn('例外：自然人', ''.join(n['content'] for n in payload['nodes']))

    def test_long_fact_pattern_keeps_the_actual_question_at_the_end_searchable(self):
        question = ''.join(chr(0x4e00+i) for i in range(200))+'需要核对职业资格继续教育。'
        self.assertIn('职业资格', rag.terms(question))

    def test_business_wording_can_retrieve_invoice_authenticity_without_legal_term(self):
        self.db.execute("UPDATE Policy SET tax_type='TAX_ADMIN' WHERE policy_id='national'")
        self.db.execute("UPDATE Clause SET content='任何单位和个人不得开具与实际经营业务情况不符的发票。' WHERE clause_id='credit'")
        payload, _ = rag.retrieve(self.db, '没有实际咨询服务，却通过关联个体户开票，能作为费用列支吗？')
        self.assertIn('credit', [n['clause_id'] for n in payload['nodes']])

    def test_historical_scope_excludes_undated_snapshot_and_catalog_annotations(self):
        self.db.execute("INSERT INTO Policy(policy_id,title,issuer,source_url) VALUES ('undated','增值税','测试','https://example.invalid/unknown')")
        self.db.execute("INSERT INTO Clause(clause_id,policy_id,clause_label,sort_index,content,extraction_status) VALUES ('undated','undated','快照',1,'进项税额抵扣：未来政策','parsed')")
        self.db.execute("INSERT INTO Clause(clause_id,policy_id,clause_label,sort_index,content,source_location,extraction_status) VALUES ('catalog','national','整理',1,'进项税额抵扣目录说明','{\"catalog_annotation\":true}','parsed')")
        payload, _ = rag.retrieve(self.db, '进项税额抵扣', as_of='2024-06-01')
        self.assertFalse({'undated','catalog'} & {n['clause_id'] for n in payload['nodes']})

    def test_retired_clause_is_only_a_historical_reference_when_comparing_versions(self):
        payload, _ = rag.retrieve(self.db, '研发费用加计扣除新旧规定衔接', as_of='2025-06-01')
        old = next(n for n in payload['nodes'] if n['clause_id']=='old')
        self.assertEqual(old['temporal_role'], 'historical_reference')
        self.assertEqual(next(n for n in payload['nodes'] if n['clause_id']=='new')['temporal_role'], 'in_scope')

    def test_fixture_urls_credentials_and_malformed_urls_not_sent(self):
        for url in ['local-fixture://demo', 'https://secret:key@example.invalid', 'http://[invalid']:
            self.db.execute('UPDATE Policy SET source_url=?', (url,))
            payload, _ = rag.retrieve(self.db, '进项税额抵扣')
            self.assertFalse(payload['nodes'])

    def test_semantic_and_keyword_fusion_deduplicates_evidence(self):
        with patch.object(rag, 'semantic', return_value={'status': 'ready', 'hits': [('credit', .83), ('refund', .72)]}):
            payload, manifest = rag.retrieve(self.db, '进项税额抵扣')
        self.assertEqual(payload['nodes'][0]['clause_id'], 'credit')
        self.assertEqual(len([n for n in payload['nodes'] if n['clause_id'] == 'credit']), 1)
        self.assertEqual(manifest['retrieval_mode'], 'hybrid')

    def test_direct_question_evidence_precedes_expansions_under_tight_budget(self):
        distractors = []
        for index in range(5):
            cid = f'expansion-{index}'
            distractors.append((cid, .85))
            self.db.execute('INSERT INTO Clause(clause_id,policy_id,clause_label,sort_index,content,extraction_status) '
                            'VALUES (?,?,?,?,?,?)',
                            (cid, 'national', cid, index, '合成扩展主题说明。' * 50, 'parsed'))
        with patch.object(rag, 'subject_queries', return_value=['扩展主题']), \
             patch.object(rag, 'semantic', return_value={
                 'status': 'ready', 'hits': [('credit', .9)], 'facets': {'其他主题': distractors}}):
            payload, manifest = rag.retrieve(self.db, '解释这笔业务', budget=3000)
        self.assertEqual(payload['nodes'][0]['clause_id'], 'credit')
        self.assertEqual(next(n['content'] for n in payload['nodes'] if n['clause_id']=='credit'),
                         self.db.execute("SELECT content FROM Clause WHERE clause_id='credit'").fetchone()[0])
        self.assertLessEqual(manifest['utf8_bytes'], 3000)

    def test_unspecified_region_prioritizes_general_text_over_local_guidance(self):
        with patch.object(rag, 'semantic', return_value={
                'status': 'ready', 'hits': [('gd-rate', .9), ('credit', .8)]}):
            general, _ = rag.retrieve(self.db, '解释这笔业务')
            local, _ = rag.retrieve(self.db, '解释这笔业务', region='CN-GD')
        self.assertEqual(general['nodes'][0]['clause_id'], 'credit')
        self.assertEqual(local['nodes'][0]['clause_id'], 'gd-rate')

    def test_cross_period_comparison_does_not_force_named_new_law_first(self):
        self.db.execute("UPDATE Policy SET title='中华人民共和国演示法' WHERE policy_id='national'")
        self.db.execute("INSERT INTO Policy(policy_id,title,issuer,region_code,source_url,validity_status) "
                        "VALUES('prior','合成旧办法','测试','CN','https://example.invalid/prior','unverified')")
        self.db.execute("UPDATE Clause SET policy_id='prior' WHERE clause_id='old'")
        with patch.object(rag, 'subject_queries', return_value=[]), \
             patch.object(rag, 'semantic', return_value={
                 'status': 'ready', 'hits': [('old', .9), ('new', .8)]}):
            payload, manifest = rag.retrieve(self.db, '对比2023年和2025年，《演示法》与原规定可以混用吗？')
        self.assertEqual(manifest['scope']['date_source'], 'question_period')
        self.assertEqual(payload['nodes'][0]['clause_id'], 'old')
        self.assertIn('new', [n['clause_id'] for n in payload['nodes']])

    def test_complete_evidence_beyond_twelve_groups_is_kept_when_it_fits(self):
        hits = []
        for index in range(14):
            cid = f'direct-{index:02}'
            hits.append((cid, .9))
            self.db.execute('INSERT INTO Clause(clause_id,policy_id,clause_label,sort_index,content,extraction_status) '
                            'VALUES (?,?,?,?,?,?)',
                            (cid, 'national', cid, index, f'合成条款{index}：适用条件及例外必须一并核对。', 'parsed'))
        with patch.object(rag, 'subject_queries', return_value=[]), \
             patch.object(rag, 'semantic', return_value={'status': 'ready', 'hits': hits}):
            payload, manifest = rag.retrieve(self.db, '解释这笔业务', budget=48000)
        self.assertEqual({n['clause_id'] for n in payload['nodes']}, {cid for cid, _ in hits})
        self.assertLessEqual(manifest['utf8_bytes'], 48000)

    def test_short_followup_borrows_question_topic_but_new_topic_does_not(self):
        payload, _ = rag.retrieve(self.db, '能举例吗', ['进项税额抵扣有哪些规定？'])
        self.assertIn('credit', [n['clause_id'] for n in payload['nodes']])
        payload, _ = rag.retrieve(self.db, '火星飞船驾驶证', ['进项税额抵扣有哪些规定？'])
        self.assertFalse(payload['nodes'])

    def test_clarifying_province_and_year_can_reuse_previous_topic(self):
        payload, manifest = rag.retrieve(self.db, '广东省，2025年', ['契税地区规定'])
        self.assertIn('gd-rate', [n['clause_id'] for n in payload['nodes']])
        self.assertNotIn('sh-rate', [n['clause_id'] for n in payload['nodes']])
        self.assertEqual(manifest['region'], 'CN-GD')
        self.assertEqual(manifest['scope']['date_source'], 'question_year')

    def test_clarification_replaces_previous_reference_date(self):
        payload, manifest = rag.retrieve(self.db, '2023年6月1日', ['2025年1月1日研发费用加计扣除'])
        self.assertEqual([n['clause_id'] for n in payload['nodes']], ['old'])
        self.assertEqual(manifest['reference_date'], '2023-06-01')

    def test_followup_date_replaces_previous_year_and_topic_change_drops_scope(self):
        payload, manifest = rag.retrieve(self.db, '2025年1月1日', ['2023年研发费用加计扣除'])
        self.assertEqual([n['clause_id'] for n in payload['nodes']], ['new'])
        self.assertNotIn('period_start', manifest['scope'])
        self.assertNotIn('periods', manifest['scope'])
        payload, manifest = rag.retrieve(self.db, '研发费用加计扣除', ['广东省2023年契税规定'])
        self.assertEqual({n['clause_id'] for n in payload['nodes']}, {'old', 'new'})
        self.assertEqual(manifest['region'], '')
        self.assertEqual(manifest['scope']['date_source'], 'unspecified')

    def test_no_enterprise_or_rule_tables_are_queried(self):
        seen = []
        self.db.set_trace_callback(seen.append)
        rag.retrieve(self.db, '进项税额抵扣')
        text = '\n'.join(seen).lower()
        for table in ['audits', 'material_originals', 'core_input_tasks', 'clients', 'taxrule']:
            self.assertNotIn(table, text)

    def test_public_interpretation_adds_context_even_without_matching_words(self):
        self.db.execute("UPDATE Clause SET content='合成解释：本公告当期按月拆分，不是原季度。' WHERE clause_id='refund'")
        self.db.execute("INSERT INTO Relationship(relationship_id,from_type,from_id,relation_type,to_type,to_id,evidence_clause_id,review_status) VALUES('interpret','Policy','national','INTERPRETS','Policy','national','refund','candidate')")
        payload, _=rag.retrieve(self.db,'进项税额抵扣',as_of='2024-06-01')
        self.assertEqual([n['clause_id'] for n in payload['nodes']], ['credit', 'refund'])
        self.assertEqual(payload['nodes'][1]['context_link_review'], 'candidate')

    def test_unrelated_supplement_does_not_block_direct_evidence(self):
        self.db.execute("UPDATE Clause SET content=? WHERE clause_id='gd-rate'",
                        ('合成登记管理附录。' * 500,))
        self.db.execute("""INSERT INTO Relationship(relationship_id,from_type,from_id,relation_type,to_type,to_id,
                        evidence_clause_id,review_status)
                        VALUES('supplement','Policy','gd','SUPPLEMENTS','Policy','national','gd-rate','approved')""")
        for region in ('CN', 'CN-GD'):
            with self.subTest(region=region):
                payload, manifest = rag.retrieve(self.db, '进项税额抵扣', region=region,
                                                 as_of='2025-06-01', budget=3000)
                self.assertEqual([n['clause_id'] for n in payload['nodes']], ['credit'])
                self.assertLessEqual(manifest['utf8_bytes'], 3000)

    def test_cross_period_keeps_both_versions_and_repeal_evidence(self):
        self.db.execute("UPDATE Policy SET effective_to='2023-12-31' WHERE policy_id='national'")
        self.db.execute("""INSERT INTO Policy(policy_id,title,issuer,region_code,source_url,validity_status,
                        effective_from) VALUES('replacement','合成替代办法','测试','CN',
                        'https://example.invalid/replacement','in_force','2024-01-01')""")
        self.db.execute("UPDATE Clause SET policy_id='replacement' WHERE clause_id='new'")
        self.db.execute("""INSERT INTO Clause(clause_id,policy_id,clause_label,sort_index,content,extraction_status)
                        VALUES('replacement-effect','replacement','施行条款',2,
                        '合成：自2024年1月1日起施行，原规定同时废止。','parsed')""")
        self.db.execute("""INSERT INTO Relationship(relationship_id,from_type,from_id,relation_type,to_type,to_id,
                        evidence_clause_id,effective_from,review_status)
                        VALUES('replacement-repeal','Policy','replacement','REPEALS','Policy','national',
                        'replacement-effect','2024-01-01','approved')""")
        payload, _ = rag.retrieve(self.db, '2023-06-01和2024-06-01分别适用哪些研发费用加计扣除口径？')
        nodes = {n['clause_id']: n for n in payload['nodes']}
        self.assertLessEqual({'old', 'new', 'replacement-effect'}, set(nodes))
        self.assertEqual(nodes['old']['applicable_periods'], [{'start': '2023-06-01', 'end': '2023-06-01'}])
        self.assertEqual(nodes['new']['applicable_periods'], [{'start': '2024-06-01', 'end': '2024-06-01'}])
        current, _ = rag.retrieve(self.db, '研发费用加计扣除', as_of='2024-06-01')
        self.assertEqual([n['clause_id'] for n in current['nodes']], ['new'])

    def test_later_repeal_explains_recorded_end_date_without_applying_future_conditions(self):
        self.db.execute("UPDATE Policy SET effective_to='2025-12-31' WHERE policy_id='national'")
        self.db.execute("INSERT INTO Policy(policy_id,title,issuer,region_code,source_url,validity_status,effective_from) VALUES('later','合成后续替代办法','测试','CN','https://example.invalid/later','unverified','2026-01-01')")
        original='合成后续变更：自2026年1月1日起施行，旧办法同时废止。\n附件：后续人才目录\n'+'后续目录内容。'*2000
        for cid,text in [('repeal',original),('future-condition','合成新条件：居住满183天。')]:
            self.db.execute("INSERT INTO Clause(clause_id,policy_id,clause_label,sort_index,content,effective_from,extraction_status) VALUES(?,?,?,0,?,?,?)",(cid,'later',cid,text,'2026-01-01','parsed'))
        self.db.execute("INSERT INTO Relationship(relationship_id,from_type,from_id,relation_type,to_type,to_id,evidence_clause_id,effective_from,review_status) VALUES('later-repeal','Policy','later','REPEALS','Policy','national','repeal','2026-01-01','candidate')")
        payload,_=rag.retrieve(self.db,'进项税额抵扣',as_of='2025-06-01')
        chronology=next((n for n in payload['nodes'] if n['clause_id']=='repeal'),None)
        self.assertIsNotNone(chronology)
        self.assertEqual(chronology['temporal_role'],'later_change_reference')
        self.assertNotIn('future-condition',[n['clause_id'] for n in payload['nodes']])
        self.assertNotIn('后续目录内容',chronology['content'])
        self.assertEqual(chronology['content'],original[:chronology['evidence_spans'][0]['source_char_end']])

    def test_optional_material_does_not_consume_required_repeal_evidence_budget(self):
        hits, originals, repeals = [], set(), set()
        for index in range(3):
            prior, later = f'prior-{index}', f'later-{index}'
            for pid, start, end in [(prior, '2024-01-01', '2025-12-31'), (later, '2026-01-01', None)]:
                self.db.execute('INSERT INTO Policy(policy_id,title,issuer,region_code,source_url,'
                                'validity_status,effective_from,effective_to) VALUES (?,?,?,?,?,?,?,?)',
                                (pid, f'合成资料{pid}', '测试', 'CN', f'https://example.invalid/{pid}',
                                 'unverified', start, end))
            original, repeal = f'original-{index}', f'repeal-{index}'
            originals.add(original)
            repeals.add(repeal)
            for cid, pid, body in [(original, prior, '合成历史条件及例外。'),
                                   (repeal, later, '合成变更：自2026年1月1日起施行，旧办法同时废止。'+'合成施行说明。'*50)]:
                self.db.execute('INSERT INTO Clause(clause_id,policy_id,clause_label,sort_index,content,'
                                'extraction_status) VALUES (?,?,?,?,?,?)', (cid, pid, cid, 0, body, 'parsed'))
            self.db.execute('INSERT INTO Relationship(relationship_id,from_type,from_id,relation_type,'
                            'to_type,to_id,evidence_clause_id,effective_from,review_status) '
                            'VALUES (?,?,?,?,?,?,?,?,?)',
                            (f'change-{index}', 'Policy', later, 'REPEALS', 'Policy', prior,
                             repeal, '2026-01-01', 'candidate'))
            hits.append((original, .9))
        for index in range(13):
            cid = f'optional-{index}'
            self.db.execute('INSERT INTO Clause(clause_id,policy_id,clause_label,sort_index,content,'
                            'extraction_status) VALUES (?,?,?,?,?,?)',
                            (cid, 'national', cid, index, '合成其他材料说明。'*20, 'parsed'))
            hits.append((cid, .8))
        with patch.object(rag, 'subject_queries', return_value=[]), \
             patch.object(rag, 'semantic', return_value={'status': 'ready', 'hits': hits}):
            payload, manifest = rag.retrieve(self.db, '结合当时情况说明', as_of='2025-06-01', budget=20000)
        self.assertTrue(originals | repeals <= {n['clause_id'] for n in payload['nodes']})
        self.assertTrue(all(n['temporal_role']=='later_change_reference'
                            for n in payload['nodes'] if n['clause_id'] in repeals))
        self.assertLessEqual(manifest['utf8_bytes'], 20000)

    def test_explicit_tax_topic_does_not_fill_budget_with_another_tax(self):
        self.db.execute("UPDATE Policy SET tax_type='EIT' WHERE policy_id='gd'")
        self.db.execute("UPDATE Clause SET content='增值税纳税登记和纳税申报（另一税种的合成干扰文本）' WHERE clause_id='gd-rate'")
        payload, _=rag.retrieve(self.db,'增值税纳税登记和纳税申报')
        self.assertNotIn('gd-rate',[n['clause_id'] for n in payload['nodes']])

    def test_multi_topic_retrieval_keeps_secondary_subject_evidence(self):
        self.db.execute("UPDATE Policy SET tax_type='TAX_ADMIN' WHERE policy_id='national'")
        with patch.object(rag,'semantic',return_value={'status':'ready','hits':[('credit',.9)],'facets':{'退税申请':[('refund',.85)]}}):
            payload,_=rag.retrieve(self.db,'工资改为咨询费后开票')
        self.assertIn('refund',[n['clause_id'] for n in payload['nodes']])

    def test_subject_vocabulary_also_retrieves_exact_body_evidence_without_vectors(self):
        self.db.execute("UPDATE Clause SET content='合成规则：农业生产者销售的自产农产品免征增值税。' WHERE clause_id='refund'")
        self.db.execute("UPDATE Clause SET content='合成规则：一般纳税人登记管理。' WHERE clause_id='credit'")
        with patch.object(rag,'semantic',return_value={'status':'not_ready','hits':[]}):
            payload,_=rag.retrieve(self.db,'养殖企业的一般纳税人登记依据',as_of='2025-01-01')
        self.assertIn('refund',[n['clause_id'] for n in payload['nodes']])

    def test_employee_gifts_without_tax_or_law_name_find_welfare_evidence(self):
        self.db.execute("UPDATE Clause SET content='购进并用于集体福利的货物，对应进项税额不得抵扣。' WHERE clause_id='credit'")
        payload, _ = rag.retrieve(self.db, '公司买了零食送给同事，票上的税能扣掉吗？')
        self.assertEqual(payload['nodes'][0]['clause_id'], 'credit')

    def test_self_produced_employee_gifts_keep_both_tax_dimensions(self):
        self.db.execute("UPDATE Clause SET content='购进并用于集体福利的货物，进项税额不得抵扣。' WHERE clause_id='credit'")
        self.db.execute("UPDATE Clause SET content='将自产货物用于集体福利，视同应税交易。' WHERE clause_id='refund'")
        payload, _ = rag.retrieve(self.db, '自己做的产品发给员工，和外面买来再发给员工，税务处理一样吗？')
        self.assertTrue({'credit', 'refund'} <= {n['clause_id'] for n in payload['nodes']})

    def test_deduction_question_prioritizes_deduction_over_invoice_authenticity(self):
        self.db.execute("UPDATE Clause SET content='进项税额不得从销项税额中抵扣的情形，包括集体福利。' WHERE clause_id='credit'")
        self.db.execute("UPDATE Clause SET content='发票应如实开具，不得虚开，与实际经营业务不符。' WHERE clause_id='refund'")
        payload, _ = rag.retrieve(self.db, '拿到了专票就都能抵扣吗？')
        self.assertEqual(payload['nodes'][0]['clause_id'], 'credit')

    def test_named_law_ranks_a_direct_article_before_other_documents_quoting_it(self):
        self.db.execute("UPDATE Policy SET title='中华人民共和国演示法' WHERE policy_id='national'")
        self.db.execute("UPDATE Clause SET content='本法自2026年1月1日起施行。' WHERE clause_id='credit'")
        self.db.execute("UPDATE Clause SET content='中华人民共和国演示法开始施行后，登记开始实施。' WHERE clause_id='gd-rate'")
        payload, _ = rag.retrieve(self.db, '《演示法》什么时候开始施行？')
        self.assertEqual(payload['nodes'][0]['clause_id'], 'credit')

    def test_long_source_does_not_crowd_out_its_complete_relevant_article(self):
        texts = ['进项税额抵扣，应核对凭证及例外。', '其他事项说明。' * 350]
        checksum = hashlib.sha256(''.join(texts).encode()).hexdigest()
        start = 0
        for cid, text in zip(('credit', 'refund'), texts):
            end = start + len(text)
            self.db.execute('UPDATE Clause SET content=?,source_location=? WHERE clause_id=?',
                            (text, json.dumps({'text_sha256': checksum, 'start_char': start,
                                               'end_char_exclusive': end}), cid))
            start = end
        payload, manifest = rag.retrieve(self.db, '进项税额抵扣', budget=3500)
        self.assertEqual(payload['nodes'][0]['content'], texts[0])
        self.assertLessEqual(manifest['utf8_bytes'], 3500)

    def test_unseparated_sales_include_single_transaction_distinction(self):
        self.db.execute("UPDATE Clause SET content='两项以上应税交易涉及不同税率，未分别核算的从高适用。' WHERE clause_id='credit'")
        self.db.execute("UPDATE Clause SET content='一项应税交易涉及不同税率，按照主要业务适用税率。' WHERE clause_id='refund'")
        payload, _ = rag.retrieve(self.db, '分别销售两类商品，没有分别核算销售额，要从高吗？')
        self.assertTrue({'credit', 'refund'} <= {n['clause_id'] for n in payload['nodes']})


class SourceCheckTests(unittest.TestCase):
    def test_retrieval_expands_threshold_and_asset_vocabulary_without_assuming_values(self):
        for question, keyword in [('小规模按季申报免税条件', '起征点'),
                                  ('小规模纳税人能免征增值税吗', '起征点'),
                                  ('这台设备的进项税能抵扣吗', '混合用途')]:
            with self.subTest(question=question):
                terms = ' '.join(rag.subject_queries(question))
                self.assertIn(keyword, terms)
                self.assertNotRegex(terms, r'\d')
        self.assertNotIn('起征点', ' '.join(rag.subject_queries('小规模纳税人怎么登记？')))
        self.assertNotIn('混合用途', ' '.join(rag.subject_queries('设备折旧年限？')))

    def test_foreign_currency_settlement_recalls_sales_currency_vocabulary(self):
        for question in ('用美元结算销售额', '欧元结算的增值税怎么查', '外币折算规则'):
            with self.subTest(question=question):
                subjects = rag.subject_queries(question)
                self.assertTrue(any('人民币以外的货币' in subject for subject in subjects))
                self.assertFalse(any('出口' in subject for subject in subjects))
        self.assertEqual(rag.subject_queries('美元和欧元哪个更稳定'), [])

    def test_casual_search_terms_preserve_distinct_topics(self):
        subjects = rag.subject_queries('发工资后请客户吃饭，又拿到专票问进项抵扣；另用商品换设备，价税合计怎么计算？')
        for concept in ('交际应酬', '工资薪金', '进项税额', '非货币', '价外税'):
            self.assertTrue(any(concept in subject for subject in subjects), concept)
        self.assertEqual(len(subjects), len(set(subjects)))

    def test_barter_expansion_does_not_treat_unpaid_cash_sale_as_nonmonetary(self):
        for question in ('拿商品换设备，没有现金入账', '拿设备抵货款', '以货抵债怎么计税'):
            self.assertTrue(any('非货币' in subject for subject in rag.subject_queries(question)), question)
        self.assertFalse(any('非货币' in subject for subject in rag.subject_queries('现金货款还没收到，销售额怎么算？')))

    def test_ordinary_import_does_not_automatically_expand_into_research_exemption(self):
        ordinary = rag.subject_queries('进口机器用于工厂生产，计税怎么算？')
        self.assertTrue(any('组成计税价格' in subject for subject in ordinary))
        self.assertFalse(any('免征' in subject for subject in ordinary))
        research = rag.subject_queries('教学仪器进口免税和普通进口设备有什么区别？')
        self.assertTrue(any('组成计税价格' in subject for subject in research))
        self.assertTrue(any('教学' in subject and '免征' in subject for subject in research))

    def test_separate_year_accounting_does_not_trigger_mixed_rate_expansion(self):
        self.assertFalse(any('两项以上应税交易' in subject
                             for subject in rag.subject_queries('分别核算2025年和2026年的销项减进项')))
        self.assertTrue(any('两项以上应税交易' in subject
                            for subject in rag.subject_queries('分别核算两种税率的销售额')))

    def test_inability_and_waiver_exceptions_remain_visible(self):
        text='第一条 无法取得某材料的，须提交替代证明。\n第二条 符合特殊条件的，无需办理该手续。'
        self.assertEqual(len(rag.source_checks([{'id':'S1','content':text}])),2)

    def test_exclusion_intro_keeps_all_nested_items_of_its_article(self):
        text='第一条 除以下情形外，应办理登记：\n（一）符合条件的非企业单位。\n（二）自然人。\n第二条 其他事项另行核实。'
        notes=rag.source_checks([{'id':'S1','content':text,'temporal_role':'in_scope'}])
        self.assertEqual(len(notes),1)
        self.assertIn('自然人',notes[0]['text'])
        self.assertIn('非企业单位',notes[0]['text'])
        self.assertNotIn('第二条',notes[0]['text'])

    def test_unheaded_exclusion_list_keeps_the_list_with_its_intro(self):
        text='下列主体不得享受优惠：\n（一）甲类主体。\n（二）乙类主体。'
        notes=rag.source_checks([{'id':'S1','content':text,'temporal_role':'in_scope'}])
        self.assertEqual(notes[0]['text'],text)

    def test_exact_exclusion_spans_are_deduplicated_and_keep_review_state(self):
        text='适用条件。\n第八条 被列为限制对象的主体，不得享受该项优惠。\n第三条 偶然转让收入不计入累计额。'
        node={'id':'S1','content':text,'source_url':'https://example.invalid/p','version':'v1',
              'validity_status':'unverified','temporal_role':'in_scope'}
        notes=rag.source_checks([node,{**node,'id':'S2'}])
        self.assertEqual(len(notes),2)
        for note in notes:
            self.assertEqual(note['text'],text[note['start_char']:note['end_char']])
            self.assertEqual(note['source_content_hash'],hashlib.sha256(text.encode()).hexdigest())
            self.assertEqual(note['validity_status'],'unverified')
            self.assertEqual(note['source_id'],'S1')

    def test_historical_and_future_rules_are_not_current_exclusion_checks(self):
        nodes=[{'id':'S'+str(i),'content':'某类主体不得享受该优惠。','temporal_role':role}
               for i,role in enumerate(['historical_reference','later_change_reference','in_scope'],1)]
        self.assertEqual([n['source_id'] for n in rag.source_checks(nodes)],['S3'])


class HarnessTests(unittest.IsolatedAsyncioTestCase):
    def package(self):
        nodes = [{'id': 'S1', 'label': '合成测试原文', 'content': '合成测试：存在例外。'}]
        return {'nodes': nodes, 'question': '解释'}, {'content_hash': 'test', 'node_ids': ['S1']}

    def test_long_question_and_parts_retain_full_text_and_validate_citations(self):
        question = '补充事实' * 600
        body = module.RAGQuestion(question=question, followup_to=question)
        self.assertEqual(body.question, question)
        self.assertEqual(body.followup_to, question)
        answer = '详细说明' * 400 + '[S1]'
        part = dict(id='Q1', status='answerable', citations=['S1'], answer=answer)
        fields = dict(summary='', parts=[part])
        rag.validate_parts(fields, {'S1'}, expected={'Q1': {'id': 'Q1'}})
        self.assertEqual(fields['answer'], answer)
        with self.assertRaises(ValueError):
            rag.validate_parts(dict(summary='', parts=[dict(part, answer=answer+'[S9]')]),
                               {'S1'}, expected={'Q1': {'id': 'Q1'}})

    async def test_partial_answer_requests_policy_before_releasing_text_or_card(self):
        for layout in ('late', 'early', 'fenced'):
            payload, manifest = self.package()
            searches = []
            query = '新规起征点标准'
            card = dict(question='销售额是多少？', multiple=False, options=[], help='查看申报表。')

            async def upstream(settings, messages, **kwargs):
                data = json.loads(messages[-1]['content'])
                if len(data['nodes']) == 1:
                    draft = dict(status='answerable', citations=['S1'], summary='旧稿', answer='旧稿[S1]',
                                 question_card=card)
                    if layout == 'late':
                        draft['policy_query'] = query
                    else:
                        draft = dict(policy_query=query, **draft)
                    raw = json.dumps(draft, ensure_ascii=False)
                    if layout == 'fenced':
                        raw = '```json\n' + raw + '\n```'
                    for c in raw:
                        yield c
                else:
                    yield json.dumps(dict(status='answerable', policy_query='', citations=['S2'],
                                          summary='已核对', answer='新标准[S2]'))

            def supplement(queries, prior):
                searches.append(queries)
                return dict(payload, nodes=[*payload['nodes'], {'id':'S2', 'content':'新标准'}]), manifest

            with self.subTest(layout=layout), patch.object(node_qa, 'chat_stream', upstream):
                events = [e async for e in rag.answer_events(AISettings(max_calls=2), payload, manifest,
                                                            max_tokens=1024, supplement=supplement)]
                self.assertEqual(searches, [[query]])
                self.assertEqual([e['text'] for e in events if e['type']=='delta'], ['新标准[S2]'])
                self.assertEqual([e['type'] for e in events].count('gate'), 1)
                self.assertNotIn('旧稿', json.dumps(events, ensure_ascii=False))
                self.assertNotIn('question_card', events[-1])
                self.assertNotIn('policy_query', events[-1])

    async def test_reused_evidence_retries_invalid_citations_before_publishing(self):
        payload, manifest = self.package()
        manifest['retrieval_mode'] = 'history'
        answers = iter(['错误引用[S9]', '已核对[S1]'])

        async def upstream(*args, **kwargs):
            yield json.dumps(dict(status='answerable', policy_query='', citations=['S1'],
                                  summary='依据', answer=next(answers)))

        with patch.object(node_qa, 'chat_stream', upstream):
            events = [e async for e in rag.answer_events(AISettings(max_calls=2), payload, manifest, max_tokens=1024)]
        self.assertEqual([e['text'] for e in events if e['type'] == 'delta'], ['已核对[S1]'])
        self.assertEqual(events[-1]['generation_attempts'], 2)

    async def test_skipped_card_drops_stale_question_and_its_sources_from_all_outputs(self):
        payload, manifest = self.package()
        payload.update(scenarios=True, question_parts=[dict(id='Q1', question='定义？'), dict(id='Q2', question='能用吗？')])
        payload['nodes'].append(dict(id='S2', content='补充原文'))

        async def upstream(*args, **kwargs):
            yield json.dumps(dict(summary='', parts=[
                dict(id='Q1', status='answerable', citations=['S1'], answer='解释[S1]'),
                dict(id='Q2', status='clarify', citations=['S2'], answer='请确认用途[S2]？',
                     question_card=dict(options=[], multiple=False, help='核对记录'))]))

        with patch.object(node_qa, 'chat_stream', upstream):
            events = [e async for e in rag.answer_events(AISettings(), payload, manifest, max_tokens=1024,
                                                        supplement=lambda *_: self.fail())]
        final = events[-1]
        self.assertEqual(final['parts'][1]['status'], 'insufficient')
        self.assertNotIn('请确认用途', str(events))
        self.assertNotIn('question_card', str(events))
        self.assertEqual(final['model_answer'], final['answer'])
        self.assertEqual([n['id'] for n in final['citations']], ['S1'])
        self.assertEqual([e['text'] for e in events if e['type'] == 'delta'], [final['answer']])

    async def test_only_unpublished_drafts_can_retry_during_policy_search(self):
        for decision, visible in [('', False), ('"policy_query":"待查例外",', False), ('"policy_query":"",', True)]:
            calls = []

            async def upstream(*args, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    yield '{"status":"answerable",' + decision + '"citations":["S1"],"summary":"初稿","answer":"部分'
                    raise TransportError('incomplete')
                yield '{"status":"answerable","citations":["S1"],"summary":"已核对","answer":"完整[S1]"}'

            with self.subTest(decision=decision), patch.object(node_qa, 'chat_stream', upstream):
                events = [e async for e in rag.answer_events(AISettings(max_calls=2), *self.package(),
                                                            max_tokens=1024, supplement=lambda *_: self.fail())]
                self.assertEqual(len(calls), 1 if visible else 2)
                self.assertEqual(events[-1]['type'], 'error' if visible else 'done')
                self.assertEqual([e['type'] for e in events].count('gate'), 1)
                self.assertEqual([e['text'] for e in events if e['type'] == 'delta'], ['部分' if visible else '完整[S1]'])
                if not visible:
                    self.assertNotIn('初稿', str(events))

    async def test_explicit_no_search_still_streams_before_generation_finishes(self):
        async def upstream(*args, **kwargs):
            yield '{"status":"answerable","policy_query":"","citations":["S1"],"summary":"","answer":"说明'
            self.assertTrue(received)
            yield '[S1]"}'

        received = False
        with patch.object(node_qa, 'chat_stream', upstream):
            async for event in rag.answer_events(AISettings(), *self.package(), max_tokens=1024,
                                                 supplement=lambda *_: self.fail('unexpected search')):
                if event['type'] == 'delta':
                    received = True
        self.assertEqual(event['answer'], '说明[S1]')

    async def test_exhausted_search_preserves_supported_portion_and_no_internal_query(self):
        async def upstream(*args, **kwargs):
            yield json.dumps(dict(status='answerable', policy_query='待查例外', citations=['S1'],
                                  summary='', answer='基础规定[S1]，未核实例外。'))
        with patch.object(node_qa, 'chat_stream', upstream):
            events = [e async for e in rag.answer_events(AISettings(max_calls=1), *self.package(),
                                                        max_tokens=1024, supplement=lambda *_: self.fail())]
        self.assertEqual(events[-1]['status'], 'answerable')
        self.assertNotIn('待查例外', str(events))
        self.assertEqual([e['text'] for e in events if e['type']=='delta'], [events[-1]['answer']])

    def test_null_card_does_not_cancel_search_or_relax_validation(self):
        fields = dict(status='answerable', citations=['S1'], summary='', answer='上期规则[S1]',
                      question_card=None, policy_query='本期起征点')
        for invalid in (dict(fields, citations=['S9']), dict(fields, policy_query='[S1]'),
                        dict(fields, question_card={}), dict(fields, policy_query={'url':'外部请求'})):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                rag.validate(invalid, {'S1'}, final=True)
        rag.validate(fields, {'S1'}, final=True)
        self.assertEqual(fields['policy_query'], '本期起征点')
        self.assertNotIn('question_card', fields)

    async def test_policy_gap_stops_at_budget_repeat_no_progress_or_three_rounds(self):
        for budget, mode, generations, searches in [
                (1, 'new', 1, 0), (8, 'same', 1, 1), (8, 'repeat', 2, 1), (8, 'new', 3, 2)]:
            payload, manifest = self.package()
            calls, attempts = [], []

            async def upstream(*args, **kwargs):
                calls.append(1)
                query = '例外依据' if mode == 'repeat' else '例外依据' + str(len(calls))
                yield json.dumps(dict(status='insufficient', summary='', citations=[], answer='缺少例外依据',
                                      policy_query=query))

            def supplement(queries, prior):
                attempts.append(queries)
                if mode == 'same':
                    return payload, manifest
                new = {'id': f'S{len(prior)+1}', 'content': '补充依据'}
                return {**payload, 'nodes': [*payload['nodes'], new]}, manifest

            with self.subTest(mode=mode, budget=budget), patch.object(node_qa, 'chat_stream', upstream):
                events = [e async for e in rag.answer_events(AISettings(max_calls=budget), payload, manifest,
                                                            max_tokens=1024, supplement=supplement)]
                self.assertEqual((len(calls), len(attempts)), (generations, searches))
                self.assertEqual([e['type'] for e in events].count('done'), 1)
                self.assertEqual(events[-1]['status'], 'insufficient')
                self.assertNotIn('question_card', events[-1])

    def test_clarification_keeps_verified_sources_out_of_card_title(self):
        card = dict(multiple=False, options=[], help='请查阅合同。')
        fields = dict(status='clarify', citations=['S3','S5'], summary='', answer='约定付款日期了吗[S3][S5]？',
                      question_card=card)
        for cited in (['S3'], ['S3','S5','S9']):
            with self.subTest(cited=cited), self.assertRaises(ValueError):
                rag.validate_part_response(dict(fields, citations=cited), {'S3','S5'}, final=True)
        rag.validate_part_response(fields, {'S3','S5'}, final=True)
        self.assertEqual(fields['answer'], '约定付款日期了吗？')
        self.assertEqual(fields['citations'], ['S3','S5'])
        for question in (None, '用途？时间？', '用途[S9]？'):
            with self.subTest(question=question), self.assertRaises(ValueError):
                rag.validate(dict(status='answerable', citations=['S3'], summary='', answer='条件[S3]',
                                  question_card=dict(card, question=question)), {'S3'}, final=True)

    async def test_policy_and_fact_gaps_search_before_showing_only_final_card(self):
        payload, manifest = self.package()
        payload['question_parts'] = [{'id':'Q1', 'question':'这个优惠还能用吗？'}]
        card = dict(multiple=False, options=[], help='请查看申报表。', question='原始问题？')
        gap = dict(id='Q1', status='insufficient', citations=[], answer='缺少适用条件',
                   policy_query='适用条件', question_card=card)
        answer = dict(id='Q1', status='answerable', citations=['S2'], answer='按条件判断[S2]',
                      question_card=dict(card, question='当月销售额是多少？'))
        for added in (True, False):
            replies = iter([gap, answer])

            async def upstream(*args, **kwargs):
                yield json.dumps(dict(summary='', parts=[next(replies)]))

            def supplement(queries, prior):
                self.assertEqual(queries, ['适用条件'])
                nodes = payload['nodes'] + ([{'id':'S2','content':'补充条文'}] if added else [])
                return dict(payload, nodes=nodes, supplement_queries=queries), manifest

            with self.subTest(added=added), patch.object(node_qa, 'chat_stream', upstream):
                events = [e async for e in rag.answer_events(AISettings(), payload, manifest,
                                                            max_tokens=1024, supplement=supplement)]
                final = events[-1]['parts'][0]
                self.assertEqual(final['question_card'], (answer if added else gap)['question_card'])
                self.assertNotIn('policy_query', final)
                self.assertNotIn('原始问题', json.dumps(events[:-1], ensure_ascii=False))
                if added:
                    self.assertEqual(events[-1]['followup_queries'], ['适用条件'])

    def test_only_declarative_options_are_allowed(self):
        card = {'multiple': True, 'options': ['商务出行', '个人使用'], 'help': '可核对用车记录'}
        for invalid in (dict(card, command='send'), dict(card, multiple=1), dict(card, options=['重复', '重复']),
                        dict(card, options=['x']*7), dict(card, help='[S9]')):
            with self.subTest(card=invalid), self.assertRaises(ValueError):
                rag.validate(dict(status='clarify', citations=[], answer='用途？', summary='', question_card=invalid),
                             {}, final=True)

    async def test_multipart_missing_duplicate_or_unfounded_answer_never_streams(self):
        payload, manifest = self.package()
        payload['question_parts'] = [
            {'id': 'Q1', 'question': '什么是进项税额？', 'unresolved_reference': ''},
            {'id': 'Q2', 'question': '我们这笔能抵扣吗？', 'unresolved_reference': '这笔'}]
        clear = {'id': 'Q1', 'status': 'answerable', 'citations': ['S1'], 'answer': '说明[S1]。'}
        invalid_parts = [[clear], [clear, clear],
                         [clear, {**clear, 'id': 'Q2', 'citations': ['S99'], 'answer': '说明[S99]。'}],
                         [clear, {'id': 'Q2', 'status': 'clarify', 'citations': [], 'answer': '哪笔？有凭证吗？'}],
                         [clear, {'id': 'Q2', 'status': 'clarify', 'citations': [],
                                  'answer': '这笔肯定能抵扣。你有凭证吗？'}]]
        for result in [[], *({'summary': '', 'parts': parts} for parts in invalid_parts)]:
            async def upstream(*args, **kwargs):
                yield json.dumps(result)
            with self.subTest(result=result), patch.object(node_qa, 'chat_stream', upstream):
                events = [e async for e in rag.answer_events(AISettings(), payload, manifest, max_tokens=1024)]
                self.assertEqual([event['type'] for event in events], ['context', 'error'])
                self.assertEqual(events[-1]['error_code'], 'output_validation')

    async def test_source_exclusions_are_preserved_for_expansion_without_extending_model_answer(self):
        payload,manifest=self.package()
        exclusion='第八条 被列为限制对象的主体，不得享受该项优惠。'
        payload['nodes'].append({'id':'S2','content':exclusion,'label':'合成排除条款','temporal_role':'in_scope'})
        calls=[]
        async def fake(*a,**kw):
            calls.append(1)
            raw=json.dumps({'status':'answerable','citations':['S1'],'summary':'一般条件','answer':'仅有任职记录不足。[S1]'})
            for char in raw:yield char
        with patch.object(node_qa,'chat_stream',fake):
            events=[e async for e in rag.answer_events(AISettings(),payload,manifest,max_tokens=1024)]
        final=events[-1]
        self.assertEqual(final['type'],'done')
        self.assertNotIn(exclusion,final['model_answer'])
        self.assertEqual(final['answer'],final['model_answer'])
        self.assertIn(exclusion,[c['text'] for c in final['source_checks']])
        self.assertEqual([c['id'] for c in final['citations']],['S1'])
        self.assertIn('S2',[n['id'] for n in final['source_check_sources']])
        self.assertTrue(final['source_check_coverage']['all_extracted_items_available'])
        self.assertEqual(final['source_check_coverage']['display'],'collapsed_reference_checklist')
        self.assertEqual(''.join(e['text'] for e in events if e['type']=='delta'),final['answer'])
        self.assertEqual(len(calls),1)

    async def test_checklist_cannot_rescue_invalid_model_output_or_add_fabricated_sources(self):
        payload,manifest=self.package()
        payload['nodes'][0]['content']='限制对象不得享受优惠；原文注记[S999]。'
        for citation in ['S1','S999']:
            async def fake(*a,**kw):
                yield json.dumps({'status':'answerable','citations':[citation],'summary':'依据','answer':'说明['+citation+']'})
            with patch.object(node_qa,'chat_stream',fake):
                events=[e async for e in rag.answer_events(AISettings(),payload,manifest,max_tokens=1024)]
            if citation=='S999':self.assertEqual(events[-1]['type'],'error')
            else:
                self.assertEqual(events[-1]['type'],'done')
                self.assertNotIn('[S999]',events[-1]['answer'])
                self.assertEqual([n['id'] for n in events[-1]['citations']],['S1'])

    async def test_tampered_source_checklist_never_reaches_provider(self):
        payload,manifest=self.package()
        payload['source_checks']=[{'text':'伪造的排除条件','source_id':'S1'}]
        with patch.object(node_qa,'chat_stream') as upstream:
            events=[e async for e in rag.answer_events(AISettings(),payload,manifest,max_tokens=1024)]
        upstream.assert_not_called()
        self.assertEqual(events[-1]['type'],'error')

    async def test_invalid_json_recovers_only_before_streaming_and_with_budget(self):
        wrapped = '\ufeff```json\n{"status":"answerable","citations":["S1",],"summary":"","answer":"保留,}[S1]",}\n```'
        for first, budget, count, success in [(wrapped, 1, 1, True), ('{', 1, 1, False),
                                              ('bad', 2, 2, True), ('{"status":"answerable","citations":["S1"],'
                                               '"summary":"","answer":"已显示', 2, 1, False)]:
            calls = []

            async def upstream(*args, **kwargs):
                calls.append(1)
                yield first if len(calls) == 1 else wrapped

            with self.subTest(first=first, budget=budget), patch.object(node_qa, 'chat_stream', upstream):
                events = [e async for e in rag.answer_events(AISettings(max_calls=budget), *self.package(),
                                                            max_tokens=1024)]
                self.assertEqual(len(calls), count)
                self.assertEqual(events[-1]['type'], 'done' if success else 'error')
                if success:
                    self.assertEqual([e['text'] for e in events if e['type'] == 'delta'], ['保留,}[S1]'])
        with self.assertRaisesRegex(ValueError, 'duplicate field'):
            node_qa.decode_answer('{"answer":"a","answer":"b"}')

    async def test_incomplete_before_any_answer_can_recover_once(self):
        calls=[]
        async def fake(*a,**kw):
            calls.append(1)
            if len(calls)==1:raise TransportError('incomplete')
            yield json.dumps({'status':'answerable','citations':['S1'],'summary':'依据','answer':'有例外。[S1]'})
        with patch.object(node_qa,'chat_stream',fake):
            events=[e async for e in rag.answer_events(AISettings(),*self.package(),max_tokens=1024)]
        self.assertEqual(len(calls),2)
        self.assertEqual(events[-1]['type'],'done')
        self.assertEqual(events[-1]['generation_attempts'],2)

    async def test_started_answer_or_repeated_incomplete_is_never_replayed(self):
        for visible in [False,True]:
            calls=[]
            async def fake(*a,**kw):
                calls.append(1)
                if visible:yield '{"status":"answerable","citations":["S1"],"summary":"","answer":"部分'
                raise TransportError('incomplete')
            with patch.object(node_qa,'chat_stream',fake):
                events=[e async for e in rag.answer_events(AISettings(),*self.package(),max_tokens=1024)]
            self.assertEqual(len(calls),1 if visible else 2)
            self.assertEqual(events[-1]['type'],'error')

    async def test_answer_has_inline_sources_and_uses_rag_prompt(self):
        seen = []
        async def fake(settings, messages, **kw):
            seen.extend(messages)
            text = json.dumps({'status': 'answerable', 'citations': ['S1'], 'summary': '原文说明', 'answer': '存在例外。[S1]'}, ensure_ascii=False)
            for pos in range(0, len(text), 4):
                yield text[pos:pos+4]
        with patch.object(node_qa, 'chat_stream', fake):
            events = [e async for e in rag.answer_events(AISettings(), *self.package(), max_tokens=1024)]
        self.assertEqual(events[-1]['type'], 'done')
        self.assertIn('不要求用户先选择', seen[0]['content'])
        self.assertEqual(events[-1]['citations'][0]['id'], 'S1')

    async def test_model_message_is_projected_while_citations_keep_provenance(self):
        payload, manifest = self.package()
        payload['nodes'][0].update(clause_id='TAX-COLLECTION-LAW-2015:abc123:第一条', version='a' * 64,
                                   content_hash='b' * 64)
        seen = []
        async def fake(settings, messages, **kw):
            seen.append(json.loads(messages[-1]['content']))
            yield json.dumps({'status': 'answerable', 'citations': ['S1'], 'summary': '原文说明',
                              'answer': '依据原文。[S1]'}, ensure_ascii=False)
        with patch.object(node_qa, 'chat_stream', fake):
            events = [e async for e in node_qa.answer_events(AISettings(), payload, manifest, max_tokens=1024,
                                                             model_payload=rag.model_view(payload))]
        self.assertNotIn('clause_id', seen[0]['nodes'][0])
        self.assertNotIn('version', seen[0]['nodes'][0])
        self.assertNotIn('content_hash', seen[0]['nodes'][0])
        self.assertEqual(events[-1]['type'], 'done')
        self.assertEqual(events[-1]['citations'][0]['clause_id'], 'TAX-COLLECTION-LAW-2015:abc123:第一条')

    async def test_missing_inline_or_fabricated_citation_not_completed(self):
        for answer in ['没有引用', '错误引用[S999]', '格式错[节点ID：S1]']:
            async def fake(*a, **kw):
                yield json.dumps({'status': 'answerable', 'citations': ['S1'], 'summary': '', 'answer': answer})
            with patch.object(node_qa, 'chat_stream', fake):
                events = [e async for e in rag.answer_events(AISettings(), *self.package(), max_tokens=1024)]
            self.assertEqual(events[-1]['type'], 'error')

    async def test_only_exact_response_format_metadata_is_accepted(self):
        for extra,accepted in [({'type':'json_object'},True),({'type':'execute'},False),({'command':'read files'},False)]:
            with self.subTest(extra=extra):
                async def fake(*a,**kw):
                    raw=json.dumps({'status':'answerable','citations':['S1'],'summary':'依据','answer':'有例外。[S1]',**extra})
                    for char in raw:yield char
                with patch.object(node_qa,'chat_stream',fake):
                    events=[e async for e in rag.answer_events(AISettings(),*self.package(),max_tokens=1024)]
                self.assertEqual(events[-1]['type'],'done' if accepted else 'error')
                if accepted:self.assertNotIn('json_object',events[-1]['answer'])

    async def test_unused_known_citations_are_pruned_but_missing_or_unknown_ids_still_fail(self):
        for declared,answer,accepted in [(['S1','S2'],'说明[S1]',True),(['S1','S999'],'说明[S1]',False),
                                        (['S2'],'说明[S1]',False),(['S1'],'说明[S999]',False)]:
            with self.subTest(declared=declared,answer=answer):
                payload,manifest=self.package();payload['nodes'].append({'id':'S2','label':'其他原文','content':'一般说明'})
                async def fake(*a,**kw):
                    yield json.dumps({'status':'answerable','citations':declared,'summary':'依据','answer':answer})
                with patch.object(node_qa,'chat_stream',fake):
                    events=[e async for e in rag.answer_events(AISettings(),payload,manifest,max_tokens=1024)]
                self.assertEqual(events[-1]['type'],'done' if accepted else 'error')
                if accepted:self.assertEqual([n['id'] for n in events[-1]['citations']],['S1'])

    async def test_known_bare_source_ids_are_linked_without_replaying_or_changing_claims(self):
        payload,manifest=self.package()
        payload['nodes'].append({**payload['nodes'][0],'id':'S10'})
        raw=json.dumps({'status':'answerable','citations':['S1','S10'],'summary':'依据',
                        'answer':'见S1第八条，另见S10。'},ensure_ascii=False)
        async def fake(*a,**kw):
            for char in raw:yield char
        with patch.object(node_qa,'chat_stream',fake):
            events=[e async for e in rag.answer_events(AISettings(),payload,manifest,max_tokens=1024)]
        self.assertEqual(events[-1]['type'],'done')
        self.assertEqual(events[-1]['answer'],'见[S1]第八条，另见[S10]。')
        self.assertEqual(''.join(e['text'] for e in events if e['type']=='delta'),events[-1]['answer'])

    async def test_unknown_bare_source_id_is_never_repaired_into_a_valid_citation(self):
        async def fake(*a,**kw):
            yield json.dumps({'status':'answerable','citations':['S1'],'summary':'依据','answer':'见S999或[S1]。'})
        with patch.object(node_qa,'chat_stream',fake):
            events=[e async for e in rag.answer_events(AISettings(),*self.package(),max_tokens=1024)]
        self.assertEqual(events[-1]['type'],'error')

    async def test_no_evidence_never_calls_provider(self):
        payload, manifest = self.package()
        payload['nodes'] = []
        with patch.object(node_qa, 'chat_stream') as upstream:
            events = [e async for e in rag.answer_events(AISettings(), payload, manifest, max_tokens=1024)]
        upstream.assert_not_called()
        self.assertEqual(events[-1]['status'], 'insufficient')
        self.assertIsNone(events[-1]['model'])

    async def test_unrelated_answer_is_replaced_and_never_streamed(self):
        async def fake(*a, **kw):
            yield json.dumps({'status': 'out_of_scope', 'citations': [], 'summary': 'private', 'answer': 'unrelated'})
        with patch.object(node_qa, 'chat_stream', fake):
            events = [e async for e in rag.answer_events(AISettings(), *self.package(), max_tokens=1024)]
        self.assertEqual(events[-1]['answer'], rag.REFUSAL)
        self.assertNotIn('delta', [e['type'] for e in events])

    async def test_cancel_closes_nested_generator(self):
        closed = []
        async def fake(*a, **kw):
            try:
                yield '{"status":"answerable","citations":["S1"],"summary":"","answer":"部分'
                await asyncio.Event().wait()
            finally:
                closed.append(True)
        with patch.object(node_qa, 'chat_stream', fake):
            source = rag.answer_events(AISettings(), *self.package(), max_tokens=1024)
            while (await anext(source))['type'] != 'delta':
                pass
            await source.aclose()
        self.assertEqual(closed, [True])


class GenerationPlanTests(unittest.TestCase):
    def test_max_reasoning_has_bounded_combined_budget_without_changing_effort(self):
        original=AISettings(reasoning_effort='max',reasoning_protocol='deepseek')
        planned,output=rag.generation_plan(original,{'max_output_tokens':393216})
        self.assertEqual(output,32768)
        self.assertEqual(planned.reasoning_effort,'max')
        self.assertEqual(planned.timeout,180)
        self.assertEqual(original.timeout,90)
        self.assertEqual(original.max_tokens,8192)

    def test_provider_ceiling_and_unknown_capacity_are_respected(self):
        original=AISettings(reasoning_effort='max',reasoning_protocol='deepseek')
        self.assertEqual(rag.generation_plan(original,{'max_output_tokens':16000})[1],16000)
        self.assertEqual(rag.generation_plan(original,{})[1],8192)
        ordinary=AISettings(reasoning_effort='high',reasoning_protocol='deepseek')
        self.assertEqual(rag.generation_plan(ordinary,{'max_output_tokens':393216}),(ordinary,8192))


class MemoryTests(unittest.TestCase):
    def test_memory_retains_question_answer_and_card_but_not_old_citation_numbers(self):
        from webapp.qa_memory import Memory, Turn, fit
        store = Memory(limit=1)
        prior = tuple(Turn(str(i), '旧答') for i in range(8))
        event = dict(status='answerable', answer='已有答复[S7]', question_card={'question': '请确认？'},
                     citations=[{'clause_id': 'credit'}])
        key = store.save('one', prior, '问题', event)
        self.assertFalse(store.recall('two', key))
        turns = store.recall('one', key)
        self.assertEqual(turns[-1], Turn('问题', '已有答复\n请确认？', ('credit',)))
        self.assertEqual(len(fit(turns, 140)), 9)
        store.save('one', turns, '确认', event)
        self.assertFalse(store.recall('one', key))
        expired = Memory(ttl=0)
        self.assertFalse(expired.recall('one', expired.save('one', prior, '问题', event)))


class EndpointTests(unittest.TestCase):
    setUp = test_node_qa.EndpointTests.setUp

    def test_verified_user_recall_skips_retrieval_and_generation(self):
        from tests.test_query_planning import CAPABILITY
        from webapp.qa_memory import memory
        with module.store.connect() as db:
            fixtures(db)
        key = memory.save_question('node-admin', (), '开票日是3月12日。')
        result = {'context_facts': [dict(field='开票日', value='3月12日', turn=1)]}
        with patch('webapp.ai_keys.apply', return_value=AISettings(enabled=True, api_key='synthetic')), \
             patch('webapp.ai_keys.capability', return_value=CAPABILITY), \
             patch('webapp.query_planning.chat_content', return_value=json.dumps(result)) as planning, \
             patch.object(rag, 'retrieve') as retrieve, patch.object(node_qa, 'chat_stream') as generation:
            answer = asyncio.run(module.public_node_answer(
                module.RAGQuestion(question='只列开票日', memory_id=key), None, stream=False,
                identity_reader=lambda: {'id':'node-admin'}, rag=True))
        planning.assert_called_once()
        retrieve.assert_not_called()
        generation.assert_not_called()
        self.assertEqual(answer['answer_source'], 'conversation')
        self.assertEqual(answer['answer'], '3月12日')
        self.assertEqual(answer['citations'], [])
        self.assertEqual(memory.recall('node-admin', answer['memory_id'])[-1].clauses, ())

    def test_failed_generation_retains_only_user_input_and_private_diagnostics(self):
        from tests.test_query_planning import CAPABILITY
        with module.store.connect() as db:
            fixtures(db)
        question = '2026年购进食品进项抵扣，取得专票'
        seen = []
        async def upstream(settings, messages, **kwargs):
            seen.append(json.loads(messages[-1]['content']))
            answer = '未通过的草稿' if len(seen) == 1 else '依据[S1]'
            yield json.dumps(dict(status='answerable', policy_query='', citations=['S1'],
                                  summary='依据', answer=answer))

        def ask(**body):
            response = self.client.post('/api/knowledge/rag-ask', json=body)
            return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]

        plan = dict(facts=[], periods=[], queries=['进项抵扣'])
        with patch('webapp.ai_keys.apply', return_value=AISettings(enabled=True, api_key='synthetic')), \
             patch('webapp.ai_keys.capability', return_value=CAPABILITY), \
             patch('webapp.query_planning.chat_content', return_value=json.dumps(plan)) as planning, \
             patch.object(rag, 'semantic', return_value={'status':'not_ready', 'hits':[]}), \
             patch.object(node_qa, 'chat_stream', upstream):
            with self.assertLogs('webapp.node_qa', level='WARNING') as logs:
                events = ask(question=question)
            self.assertEqual(events[-1]['error_code'], 'output_validation')
            self.assertNotIn('missing inline citation', str(events[-1]))
            key = events[-1]['memory_id']
            self.assertEqual(events[0]['memory_id'], key)
            self.assertNotIn(question, str(logs.output))
            self.assertNotIn('未通过的草稿', str(logs.output))
            self.assertEqual(logs.records[0].qa_validation, dict(stage='final', field='answer',
                             reason='missing inline citation', retrieval_round=1, generation_attempt=1,
                             answer_started=True))
            result = ask(question='全用于福利，进项抵扣呢？', memory_id=key)
            self.assertEqual(result[-1]['type'], 'done')
            self.assertEqual(seen[-1]['previous_questions'], [question])
            self.assertEqual(seen[-1]['assistant_context'], [''])
            self.assertNotIn('cited_turns', planning.call_args.args[1][-1]['content'])
            ask(question=question, memory_id=key)
            self.assertEqual(seen[-1]['previous_questions'], [])

    def test_public_answer_uses_one_generation_even_if_provider_supports_review(self):
        from tests.test_query_planning import CAPABILITY
        with module.store.connect() as db:
            fixtures(db)
        seen = []
        async def upstream(settings, messages, **kwargs):
            seen.append(json.loads(messages[-1]['content']))
            yield json.dumps(dict(status='answerable', policy_query='', citations=['S1'],
                                  summary='依据', answer='合成解释[S1]'))

        plan = dict(facts=[], periods=[], queries=['进项抵扣'], context_turns=[1])
        history = [{'user':'我公司购车能抵扣进项税吗？', 'assistant':'如果是一般纳税人呢？'}]
        with patch('webapp.ai_keys.apply', return_value=AISettings(enabled=True, api_key='synthetic')), \
             patch('webapp.ai_keys.capability', return_value=CAPABILITY), \
             patch('webapp.query_planning.chat_content', return_value=json.dumps(plan)), \
             patch.object(rag, 'semantic', return_value={'status':'not_ready', 'hits':[]}), \
             patch.object(node_qa, 'chat_stream', upstream), patch('webapp.condition_review.review') as review:
            response = self.client.post('/api/knowledge/rag-ask', json={
                'question':'更正一下，我们是小规模纳税人，进项税能抵扣吗？', 'conversation':history})
        review.assert_not_called()
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]['previous_questions'], [history[0]['user']])
        self.assertEqual(seen[0]['assistant_context'], [history[0]['assistant']])
        self.assertIn('小规模纳税人', seen[0]['question'])
        final = [json.loads(s[6:]) for s in response.text.splitlines() if s.startswith('data: ')][-1]
        self.assertEqual(final['status'], 'answerable')
        self.assertNotIn('condition_review', final)

    def test_supplement_then_card_then_contextual_reply(self):
        with module.store.connect() as db:
            fixtures(db)
        card = {'options': ['日常经营', '私人使用'], 'multiple': True, 'help': '可查看用车登记。'}
        question = '购车的进项抵扣吗？'
        seen = []

        async def upstream(settings, messages, **kwargs):
            payload = json.loads(messages[-1]['content'])
            seen.append(payload)
            if len(seen) == 1:
                yield json.dumps(dict(status='insufficient', summary='', citations=[], answer='缺少依据',
                                      policy_query='职工教育经费条件'))
            elif len(seen) == 2:
                yield json.dumps(dict(status='clarify', summary='', citations=[], answer='车辆用途是什么？',
                                      question_card=card))
            else:
                yield json.dumps(dict(status='answerable', summary='', citations=['S1'], answer='说明[S1]。'))

        def ask(**body):
            response = self.client.post('/api/knowledge/rag-ask', json=body)
            self.assertEqual(response.status_code, 200)
            return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]

        with patch('webapp.ai_keys.apply', return_value=AISettings(enabled=True, api_key='synthetic')), \
             patch('webapp.ai_keys.capability', return_value={}), patch.object(node_qa, 'chat_stream', upstream), \
             patch.object(rag, 'semantic', return_value={'status': 'not_ready', 'hits': []}):
            events = ask(question=question)
            self.assertEqual(events[-1]['question_card'], card)
            self.assertNotIn('缺少依据', json.dumps(events, ensure_ascii=False))
            self.assertEqual(seen[1]['question'], question)
            self.assertEqual(seen[1]['scope'], seen[0]['scope'])
            self.assertTrue(any('职工教育经费' in n['content'] for n in seen[1]['nodes']))
            self.assertTrue(any('应核对凭证' in n['content'] for n in seen[1]['nodes']))
            history = [{'user': '我在广东省，2024年购车', 'assistant': '之前的假设'},
                       {'user': question, 'assistant': events[-1]['answer']}]
            final = ask(question='日常经营，实际为2025年', followup_to=question, conversation=history,
                        followup_queries=events[-1]['followup_queries'])[-1]
            self.assertEqual(final['status'], 'answerable')
            self.assertTrue(any('职工教育经费' in n['content'] for n in seen[-1]['nodes']))
            self.assertEqual(seen[-1]['previous_questions'], [t['user'] for t in history])
            self.assertEqual(seen[-1]['assistant_context'], [t['assistant'] for t in history])
            self.assertEqual(seen[-1]['scope']['period_start'], '2025-01-01')
            self.assertEqual(seen[-1]['region'], 'CN-GD')
            ask(question='暂时无法确认', followup_to=question, conversation=history, scenarios=True)
            self.assertTrue(seen[-1]['scenarios'])

    def test_planning_selects_relevant_turns_without_treating_assistant_as_user(self):
        from tests.test_query_planning import CAPABILITY
        with module.store.connect() as db:
            fixtures(db)
        history = [{'user': '2023年退税流程？', 'assistant': '旧话题'},
                   {'user': '公司在广东购车，进项税能抵扣吗？', 'assistant': '你方是一般纳税人吗？'}]
        plan = {'facts': ['公司在广东购车'], 'periods': [], 'queries': ['进项抵扣'], 'context_turns': [2]}
        seen = []

        async def upstream(settings, messages, **kwargs):
            seen.append(json.loads(messages[-1]['content']))
            yield json.dumps(dict(status='clarify', summary='', answer='用途是什么？', citations=[]))

        with patch('webapp.ai_keys.apply', return_value=AISettings(enabled=True, api_key='synthetic')), \
             patch('webapp.ai_keys.capability', return_value=CAPABILITY), \
             patch('webapp.query_planning.chat_content', return_value=json.dumps(plan)) as planning, \
             patch.object(rag, 'semantic', return_value={'status': 'not_ready', 'hits': []}), \
             patch.object(node_qa, 'chat_stream', upstream):
            for question in ['是的', '进项抵扣的定义？']:
                self.client.post('/api/knowledge/rag-ask', json={'question': question, 'conversation': history})
                planning.return_value = json.dumps({**plan, 'facts': [], 'context_turns': []})
        self.assertEqual(seen[0]['previous_questions'], [history[1]['user']])
        self.assertEqual(seen[0]['assistant_context'], [history[1]['assistant']])
        self.assertNotIn('2023', str(seen[0]['scope']))
        self.assertEqual(seen[1]['previous_questions'], [])
        self.assertNotIn('assistant_context', seen[1])

    def test_mixed_question_answers_before_followup_and_runs_one_plan_and_generation(self):
        from webapp import query_planning
        from tests.test_query_planning import CAPABILITY
        with module.store.connect() as db:
            fixtures(db)
        ambiguous, clear = '我们这笔能抵扣吗？', '什么是进项税额？'
        searches = ['增值税进项抵扣凭证要求', '增值税进项税额定义']
        plan = {'queries': searches, 'facts': [], 'periods': [], 'subquestions': [
            {'quote': ambiguous, 'queries': searches[:1], 'unresolved_reference': '这笔'},
            {'quote': clear, 'queries': searches[1:], 'unresolved_reference': ''}]}
        seen = []

        async def upstream(settings, messages, **kwargs):
            self.assertIn('json', messages[0]['content'].casefold())
            payload = json.loads(messages[-1]['content'])
            seen.append(payload)
            sid = next(node['id'] for node in payload['nodes'] if '应核对凭证' in node['content'])
            yield json.dumps({'summary': '依据合成原文', 'parts': [
                {'id': 'Q1', 'status': 'clarify', 'citations': [], 'answer': '这笔交易取得了什么凭证？'},
                {'id': 'Q2', 'status': 'answerable', 'citations': [sid], 'answer': f'合成资料说明[{sid}]。'}]})

        settings = AISettings(enabled=True, api_key='synthetic', max_calls=2)
        with patch('webapp.ai_keys.apply', return_value=settings), \
             patch('webapp.ai_keys.capability', return_value=CAPABILITY), \
             patch.object(query_planning, 'chat_content', return_value=json.dumps(plan)) as planning, \
             patch.object(rag, 'semantic', return_value={'status': 'not_ready', 'hits': []}), \
             patch.object(node_qa, 'chat_stream', upstream):
            response = self.client.post('/api/knowledge/rag-ask', json={'question': ambiguous + clear})
        self.assertEqual(response.status_code, 200)
        planning.assert_called_once()
        self.assertEqual(len(seen), 1)
        self.assertEqual([part['question'] for part in seen[0]['question_parts']], [ambiguous, clear])
        final = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')][-1]
        self.assertEqual(final['type'], 'done')
        self.assertEqual([(part['question'], part['status']) for part in final['parts']],
                         [(clear, 'answerable'), (ambiguous, 'clarify')])
        self.assertIn('取得了什么凭证？', final['parts'][1]['answer'])
        self.assertEqual(len(final['citations']), 1)

    def test_targeted_zero_hit_clarification_is_distinct_from_missing_public_sources(self):
        settings = AISettings(enabled=True, api_key='synthetic')
        with patch('webapp.ai_keys.apply', return_value=settings), patch.object(node_qa, 'chat_stream') as upstream:
            for question, status, message in [
                ('这个优惠还能用吗？', 'clarify', '你指的是哪一项税收优惠？'),
                ('研发费用加计扣除的比例是多少？', 'insufficient', '未找到足够相关的原文')]:
                with self.subTest(question=question):
                    response = self.client.post('/api/knowledge/rag-ask', json={'question': question})
                    self.assertEqual(response.status_code, 200)
                    final = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')][-1]
                    self.assertEqual(final['status'], status)
                    self.assertIn(message, final['answer'])
            response = self.client.post('/api/knowledge/rag-ask', json={
                'question': '这个优惠还能用吗？研发费用加计扣除的比例是多少？'})
            self.assertEqual(response.status_code, 200)
            final = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')][-1]
            self.assertEqual([part['status'] for part in final['parts']], ['insufficient', 'clarify'])
            upstream.assert_not_called()

    def test_isolated_policy_reference_skips_provider_and_retrieval_but_a_followup_does_not(self):
        from webapp import query_planning
        with module.store.connect() as db:
            fixtures(db)
        with patch('webapp.ai_keys.apply', return_value=AISettings()), \
             patch.object(query_planning, 'plan_query') as planning, \
             patch.object(rag, 'retrieve', wraps=rag.retrieve) as retrieve, \
             patch.object(node_qa, 'chat_stream') as upstream:
            response = self.client.post('/api/knowledge/rag-ask', json={'question': '这个优惠还能用吗？'})
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
            self.assertEqual(response.status_code, 200)
            self.assertEqual(events[0]['manifest']['retrieval_mode'], 'not_run')
            self.assertEqual(events[0]['manifest']['query_planning']['reason'], 'unresolved_policy_reference')
            self.assertEqual(events[-1]['answer'], '你指的是哪一项税收优惠？')
            retrieve.assert_not_called()
            planning.assert_not_called()
            upstream.assert_not_called()

            self.client.post('/api/knowledge/rag-ask', json={
                'question': '这个优惠还能用吗？', 'previous_questions': ['解释研发费用加计扣除']})
            retrieve.assert_called_once()

    def test_followup_retrieves_the_selected_part_with_supplemented_facts(self):
        with module.store.connect() as db:
            fixtures(db)
        seen = []

        async def upstream(settings, messages, **kwargs):
            payload = json.loads(messages[-1]['content'])
            seen.append(payload)
            sid = payload['nodes'][0]['id']
            yield json.dumps({'status': 'answerable', 'citations': [sid], 'summary': '', 'answer': f'说明[{sid}]。'})

        with patch('webapp.ai_keys.apply', return_value=AISettings(enabled=True, api_key='synthetic')), \
             patch.object(rag, 'semantic', return_value={'status': 'not_ready', 'hits': []}) as semantic, \
             patch.object(node_qa, 'chat_stream', upstream):
            response = self.client.post('/api/knowledge/rag-ask', json={
                'question': '取得了增值税凭证', 'followup_to': '该笔进项税额能抵扣吗？',
                'previous_questions': ['什么是退税？该笔进项税额能抵扣吗？']})
        self.assertEqual(response.status_code, 200)
        self.assertIn('"type": "done"', response.text)
        self.assertEqual(seen[0]['question'], '该笔进项税额能抵扣吗？\n补充信息：取得了增值税凭证')
        self.assertNotIn('question_parts', seen[0])
        self.assertNotIn('退税', semantic.call_args.args[1])

    def test_query_plan_is_used_before_retrieval_without_changing_question_or_answer_effort(self):
        from webapp import query_planning
        with module.store.connect() as db:
            fixtures(db)
        settings=AISettings(enabled=True,api_key='synthetic',reasoning_effort='max',reasoning_protocol='deepseek')
        plan={'status':'used','effort':'none','elapsed_seconds':.1,'request_attempted':True,
              'queries':['进项税额抵扣的条件和凭证'],'periods':[]}
        seen=[]
        async def fake(current,messages,**kwargs):
            payload=json.loads(messages[-1]['content'])
            seen.append((current,payload))
            sid=payload['nodes'][0]['id']
            yield json.dumps({'status':'answerable','citations':[sid],'summary':'','answer':'合成解释。['+sid+']'})
        with patch('webapp.ai_keys.apply',return_value=settings), \
             patch('webapp.ai_keys.capability',return_value={'context_window':128000}), \
             patch.object(query_planning,'plan_query',return_value=plan) as planning, \
             patch.object(rag,'semantic',return_value={'status':'not_ready','hits':[]}), \
             patch.object(rag,'retrieve',wraps=rag.retrieve) as retrieve, \
             patch.object(node_qa,'chat_stream',fake):
            response=self.client.post('/api/knowledge/rag-ask',json={'question':'进项税额抵扣有哪些条件？'})
        self.assertEqual(response.status_code,200)
        planning.assert_called_once()
        self.assertEqual(planning.call_args.kwargs['reference_time'],retrieve.call_args.kwargs['question_time'])
        self.assertEqual(retrieve.call_args.kwargs['query_plan'],plan)
        events=[json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        context=next(e for e in events if e['type']=='context')['manifest']
        self.assertEqual(context['query_planning']['queries'],plan['queries'])
        self.assertEqual(context['query_planning']['facts'],[])
        self.assertEqual(context['query_planning']['periods'],[])
        self.assertEqual(context['question_received_at'],planning.call_args.kwargs['reference_time'].isoformat(timespec='seconds'))
        self.assertEqual(seen[0][1]['question'],'进项税额抵扣有哪些条件？')
        self.assertNotIn('facts',seen[0][1])
        self.assertEqual(seen[0][0].reasoning_effort,'max')

    def test_empty_library_never_sends_question_to_planning_api(self):
        from webapp import query_planning
        with patch('webapp.ai_keys.apply',return_value=AISettings(enabled=True,api_key='synthetic')), \
             patch.object(query_planning,'plan_query') as planning:
            response=self.client.post('/api/knowledge/rag-ask',json={'question':'进项税额抵扣'})
        self.assertEqual(response.status_code,200)
        planning.assert_not_called()

    def test_revoked_session_after_planning_stops_retrieval_and_generation(self):
        from webapp import query_planning
        with module.store.connect() as db:
            fixtures(db)
        def revoke(*args,**kwargs):
            with module.store.connect() as db:
                db.execute("UPDATE users SET active=0 WHERE username='node-admin'")
            return {'status':'fallback','request_attempted':True}
        with patch('webapp.ai_keys.apply',return_value=AISettings(enabled=True,api_key='synthetic')), \
             patch.object(query_planning,'plan_query',side_effect=revoke), \
             patch.object(rag,'retrieve') as retrieve,patch.object(node_qa,'chat_stream') as generate:
            response=self.client.post('/api/knowledge/rag-ask',json={'question':'进项税额抵扣'})
        self.assertEqual(response.status_code,401)
        retrieve.assert_not_called()
        generate.assert_not_called()
        self.assertFalse(module._node_question_active)

    def test_endpoint_reserves_actual_combined_generation_budget(self):
        captured=[]
        async def fake(settings,messages,**kw):
            captured.append((settings,kw))
            yield json.dumps({'status':'answerable','citations':['S1'],'summary':'依据','answer':'示例[S1]'})
        payload={'nodes':[{'id':'S1','label':'合成原文','content':'合成：限制主体不得享受该优惠。'}]}
        manifest={'content_hash':'synthetic','node_ids':['S1']}
        settings=AISettings(enabled=True,api_key='synthetic',reasoning_effort='max',reasoning_protocol='deepseek')
        with patch('webapp.ai_keys.apply',return_value=settings), \
             patch('webapp.ai_keys.capability',return_value={'context_window':1048576,'max_output_tokens':393216}), \
             patch.object(rag,'retrieve',return_value=(payload,manifest)), \
             patch.object(node_qa,'chat_stream',fake):
            response=self.client.post('/api/knowledge/rag-ask',json={'question':'解释规定'})
        self.assertEqual(response.status_code,200)
        self.assertIn('"type": "done"',response.text)
        self.assertEqual(captured[0][0].reasoning_effort,'max')
        self.assertEqual(captured[0][1]['max_tokens'],32768)
        self.assertEqual(manifest['output_reserve'],32768)
        events=[json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        self.assertNotIn('不得享受',events[-1]['model_answer'])
        self.assertNotIn('不得享受',events[-1]['answer'])
        self.assertIn('不得享受',events[-1]['source_checks'][0]['text'])
        self.assertTrue(events[-1]['source_check_coverage']['all_extracted_items_available'])

    def test_rag_rejects_enterprise_and_client_evidence_and_validates_filters(self):
        for extra in [{'node_id': 'rule'}, {'audit_id': 'secret'}, {'task_id': 'secret'}, {'nodes': []},
                      {'region': 'CN-NOTREAL'}, {'as_of': 'bad'}, {'previous_questions': ['x']*4}]:
            self.assertEqual(self.client.post('/api/knowledge/rag-ask', json={'question': '解释', **extra}).status_code, 422)
        self.assertEqual(self.client.post('/api/knowledge/rag-ask', content=b'x'*24577).status_code, 413)
        self.client.cookies.clear()
        self.assertEqual(self.client.post('/api/knowledge/rag-ask', json={'question': '解释'}).status_code, 401)

    def test_rag_empty_library_streams_insufficient_even_without_model(self):
        with patch('webapp.ai_keys.apply', return_value=AISettings()), patch.object(node_qa, 'chat_stream') as upstream:
            response = self.client.post('/api/knowledge/rag-ask', json={'question': '进项税额抵扣'})
        self.assertEqual(response.status_code, 200)
        events = [json.loads(s[6:]) for s in response.text.splitlines() if s.startswith('data: ')]
        self.assertEqual(events[-1]['status'], 'insufficient')
        self.assertFalse(module._node_question_active)
        upstream.assert_not_called()

    def test_real_retrieval_stream_citations_and_public_only_payload(self):
        with module.store.connect() as db:
            fixtures(db)
        seen = []
        async def fake(settings, messages, **kw):
            payload = json.loads(messages[-1]['content'])
            seen.append(payload)
            sid = payload['nodes'][0]['id']
            yield json.dumps({'status': 'answerable', 'citations': [sid], 'summary': '', 'answer': '合成测试解释。['+sid+']'})
        with patch('webapp.ai_keys.apply', return_value=AISettings(enabled=True, api_key='synthetic')), \
             patch.object(rag, 'semantic', return_value={'status': 'not_ready', 'hits': [], 'message': '仅关键词'}), \
             patch.object(node_qa, 'chat_stream', fake):
            response = self.client.post('/api/knowledge/rag-ask', json={'question': '进项税额抵扣', 'region': 'CN', 'as_of': '2025-01-01'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('"type": "done"', response.text)
        self.assertIn('原文', response.text)
        self.assertNotIn('selected', seen[0])
        self.assertNotIn('edges', seen[0])
        self.assertTrue(all('source_url' in n and 'content' in n for n in seen[0]['nodes']))
        self.assertNotIn('private', json.dumps(seen))
        self.assertFalse(module._node_question_active)

    def test_rag_session_revocation_stops_content_and_closes_generator(self):
        with module.store.connect() as db:
            fixtures(db)
        closed = []
        async def fake(*args, **kw):
            try:
                with module.store.connect() as db:
                    db.execute("UPDATE users SET active=0 WHERE username='node-admin'")
                yield json.dumps({'status': 'answerable', 'citations': ['S1'], 'summary': '', 'answer': 'must not escape[S1]'})
            finally:
                closed.append(True)
        with patch('webapp.ai_keys.apply', return_value=AISettings(enabled=True, api_key='synthetic')), \
             patch.object(rag, 'semantic', return_value={'status': 'not_ready', 'hits': []}), \
             patch.object(node_qa, 'chat_stream', fake):
            response = self.client.post('/api/knowledge/rag-ask', json={'question': '进项税额抵扣'})
        self.assertNotIn('must not escape', response.text)
        self.assertIn('访问权限已变化', response.text)
        self.assertEqual(closed, [True])
        self.assertFalse(module._node_question_active)

    def test_concurrent_node_and_rag_requests_share_one_slot(self):
        with module.store.connect() as db:
            user = dict(db.execute("SELECT id FROM users WHERE username='node-admin'").fetchone())
        module._node_question_active.add(user['id'])
        response = self.client.post('/api/knowledge/rag-ask', json={'question': '进项税额抵扣'})
        self.assertEqual(response.status_code, 429)


class LocalSemanticTests(unittest.TestCase):
    def test_public_gate_uses_calibrated_scores_and_still_rejects_weak_hits(self):
        from src.kg_retrieval.common import digest
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        fixtures(db)
        eligible = {cid: (dict(db.execute('SELECT * FROM Clause WHERE clause_id=?', (cid,)).fetchone()), {})
                    for cid in ('credit', 'refund')}
        mapping = {index: {'clause_id': cid, 'content_hash': digest([clause['content'], '1'])}
                   for index, (cid, (clause, _)) in enumerate(eligible.items())}
        model = SimpleNamespace(score_calibration=(.85, .13), fingerprint='calibrated', encode=lambda *a, **kw: [[1.]])
        # Plain nested lists keep the shard runnable where numpy is not installed.
        index = SimpleNamespace(ntotal=2, search=lambda *a: ([[.57, .30]], [[0, 1]]))
        with patch.object(semantic_search, 'available', return_value=(model, None)), \
             patch.object(semantic_search, 'synchronize'), \
             patch.object(semantic_search, 'build_faiss', return_value=(index, mapping, 'test')), \
             patch.object(rag, 'subject_queries', return_value=[]):
            result = rag.semantic(db, '检索主题', eligible)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual([cid for cid, _ in result['hits']], ['credit'])
        self.assertAlmostEqual(result['hits'][0][1], .6145)

    def test_actual_encoder_and_durable_vectors_are_used(self):
        # Optional local runtime, no downloads or external service.
        model, reason = semantic_search.available()
        if model is None:
            self.skipTest(reason)
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        fixtures(db)
        result = rag.semantic(db, '进项税额抵扣需要核对凭证', {'credit': (dict(db.execute(
            "SELECT * FROM Clause WHERE clause_id='credit'").fetchone()), {})})
        self.assertEqual(result['status'], 'ready')
        self.assertIn('credit', [hit[0] for hit in result['hits']])
        self.assertGreater(db.execute('SELECT count(*) FROM kg_clause_vectors').fetchone()[0], 0)
