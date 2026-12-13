import copy
import asyncio
from contextlib import aclosing
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from src.settings import AISettings
from src.ai_transport import TransportError
from webapp import condition_review as review, node_qa, public_rag as rag


class ConditionReviewTests(unittest.IsolatedAsyncioTestCase):
    def upstream(self, result):
        async def stream(*a, **kw):
            yield json.dumps(result)
        return stream

    def package(self):
        node = {'id':'S1','label':'学校范围','content':'学校，是指依法设立的学历教育机构，以及技工学校。'}
        payload = {'question':'普通学历学校不是技工学校，属于学校吗？','previous_questions':[], 'nodes':[node]}
        draft = {'status':'answerable','citations':['S1'],'summary':'依据学校范围','answer':'必须同时属于技工学校。[S1]'}
        result = {'decision':'revise','checks':[{'relation':'any_of','source_id':'S1',
                  'quote':node['content'],'draft_quote':draft['answer'],'verdict':'unsupported',
                  'known_facts':['普通学历学校不是技工学校'],
                  'missing_facts':[],'note':'两类机构为并列范围。'}],
                  'issues':['把并列范围误当累积条件。'],
                  'response':{**draft,'answer':'依法设立的学历教育机构属于学校范围，无需同时属于技工学校。[S1]'}}
        return payload, draft, result

    def test_quote_facts_citations_and_schema_are_checked(self):
        payload,draft,result=self.package()
        self.assertEqual(review.validate(result,payload,payload['nodes'],draft,rag.validate)['answer'],result['response']['answer'])
        spaced=copy.deepcopy(result)
        spaced['checks'][0]['draft_quote']='\n'+draft['answer']+'\n'
        spaced['checks'][0]['known_facts']=['普通学历学校\n不是技工学校']
        self.assertEqual(review.validate(spaced,payload,payload['nodes'],draft,rag.validate)['answer'],result['response']['answer'])
        for mutation in ('quote','fact','citation','extra'):
            bad=copy.deepcopy(result)
            if mutation=='quote':bad['checks'][0]['quote']='不存在的原文'
            elif mutation=='fact':bad['checks'][0]['known_facts']=['已经取得资质']
            elif mutation=='citation':bad['response']['citations']=['S99']
            else:bad['command']='执行'
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):
                review.validate(bad,payload,payload['nodes'],draft,rag.validate)

    def test_review_distinguishes_background_from_policy_and_ignores_assistant_claims(self):
        payload, draft, result = self.package()
        payload['assistant_context'] = ['该校提供培训服务']
        check = result['checks'][0]
        check.update(verdict='needs_condition', missing_facts=['服务类型'])
        card = {'multiple': False, 'options': ['学历教育', '培训服务'], 'help': '请查看合同服务项目。'}
        result.update(decision='clarify', response=dict(status='clarify', summary='', citations=[],
                                                       answer='学校实际提供哪种服务？', question_card=card))
        self.assertEqual(review.validate(result, payload, payload['nodes'], draft, rag.validate)['question_card'], card)
        result.update(decision='revise', response=dict(status='insufficient', summary='', citations=[],
                                                      answer='缺少例外原文', policy_query='教育服务例外'))
        self.assertEqual(review.validate(result, payload, payload['nodes'], draft, rag.validate)['policy_query'],
                         '教育服务例外')
        check['known_facts'] = ['该校提供培训服务']
        with self.assertRaisesRegex(ValueError, 'invented facts'):
            review.validate(result, payload, payload['nodes'], draft, rag.validate)

    async def test_review_keeps_or_replaces_card_alongside_cited_body(self):
        for decision in ('keep', 'revise'):
            payload, draft, result = self.package()
            card = dict(question='请问办学层次是什么？', multiple=False, options=[], help='请查阅办学许可证。')
            draft['question_card'] = card
            if decision == 'keep':
                result.update(decision='keep', issues=[], response=None)
                result['checks'][0]['verdict'] = 'supported'
                expected = draft
            else:
                result['response']['question_card'] = dict(card, question='学校是否依法设立？')
                expected = result['response']

            async def reviewer(settings, messages, **kwargs):
                self.assertEqual(json.loads(messages[1]['content'])['draft']['question_card'], card)
                yield json.dumps(result)

            with self.subTest(decision=decision), patch.object(node_qa, 'chat_stream', self.upstream(draft)), \
                    patch.object(review, 'chat_stream', reviewer):
                events = [e async for e in rag.answer_events(AISettings(), payload, {'content_hash':'test'},
                                                            max_tokens=1024, review_settings=AISettings())]
                self.assertEqual(events[-1]['question_card'], expected['question_card'])
                self.assertEqual([e['text'] for e in events if e['type'] == 'delta'], [expected['answer']])
                self.assertFalse(any('question_card' in e for e in events[:-1]))

    async def test_nonblocking_review_can_omit_null_followup_and_fill_missing_card(self):
        payload, draft, result = self.package()
        payload['focus_question'] = payload['question']
        result['checks'][0].update(verdict='needs_condition', missing_facts=['学校的办学层次'])
        for scenarios in (True, False):
            with self.subTest(scenarios=scenarios), patch.object(review, 'chat_stream', self.upstream(result)):
                response, report = await review.review(AISettings(), dict(payload, scenarios=scenarios),
                                                       payload['nodes'], draft, rag.validate_part_response)
                self.assertEqual(report['status'], 'revised')
                self.assertEqual(response['answer'], result['response']['answer'])
                if scenarios:
                    self.assertNotIn('question_card', response)
                else:
                    self.assertIn('学校的办学层次', response['question_card']['question'])
        with self.assertRaisesRegex(ValueError, 'blocking follow-up'):
            review.validate(dict(result, decision='clarify', response=None), payload, payload['nodes'], draft,
                            rag.validate_part_response)

    async def test_malformed_draft_retry_reserves_review_call(self):
        payload, draft, result = self.package()
        for budget in (2, 3):
            calls = []

            async def upstream(*args, **kwargs):
                calls.append('draft')
                yield json.dumps(draft)[:-1] if len(calls) == 1 else json.dumps(draft)

            async def reviewer(*args, **kwargs):
                calls.append('review')
                yield json.dumps(result)

            with self.subTest(budget=budget), patch.object(node_qa, 'chat_stream', upstream), \
                    patch.object(review, 'chat_stream', reviewer):
                events = [e async for e in rag.answer_events(AISettings(max_calls=budget), payload,
                                                            {'content_hash':'test'}, max_tokens=1024,
                                                            review_settings=AISettings())]
                self.assertNotIn(draft['answer'], json.dumps(events, ensure_ascii=False))
                if budget == 2:
                    self.assertEqual(calls, ['draft'])
                    self.assertEqual(events[-1]['error_code'], 'invalid_json')
                else:
                    self.assertEqual(calls, ['draft', 'draft', 'review'])
                    self.assertEqual(events[-1]['answer'], result['response']['answer'])

    async def test_reviewed_draft_never_leaks_and_revised_stream_matches_done(self):
        payload,draft,result=self.package()
        async def fake(*a,**kw):
            text=json.dumps(draft,ensure_ascii=False)
            for offset in range(0,len(text),5):yield text[offset:offset+5]
        with patch.object(node_qa,'chat_stream',fake),patch.object(review,'chat_stream',self.upstream(result)):
            events=[e async for e in rag.answer_events(AISettings(),payload,{'content_hash':'test'},
                                                       max_tokens=1024,review_settings=AISettings())]
        final=events[-1]
        self.assertEqual(final['condition_review']['status'],'revised')
        self.assertEqual(final['answer'],result['response']['answer'])
        self.assertEqual(''.join(e['text'] for e in events if e['type']=='delta'),final['answer'])
        self.assertNotIn(draft['answer'],json.dumps(events,ensure_ascii=False))

    async def test_multipart_review_revises_only_answered_part_and_keeps_the_followup(self):
        payload, draft, result = self.package()
        clear = payload['question']
        ambiguous = '这所学校能免税吗？'
        payload['question'] += ambiguous
        payload['question_parts'] = [
            {'id': 'Q1', 'question': clear, 'unresolved_reference': ''},
            {'id': 'Q2', 'question': ambiguous, 'unresolved_reference': ''}]
        clarify = {'id': 'Q2', 'status': 'clarify', 'citations': [], 'answer': '这项收入来自什么服务？'}
        original = {'id': 'Q1', **{key: draft[key] for key in ('status', 'citations', 'answer')}}
        revision = result['response']['answer']
        result['blocking_followup'] = None
        for response in (result, {}):
            with self.subTest(reviewer_returns_revision=bool(response)), \
                 patch.object(node_qa, 'chat_stream', self.upstream({'summary': draft['summary'], 'parts': [original, clarify]})), \
                 patch.object(review, 'chat_stream', self.upstream(response)):
                events = [e async for e in rag.answer_events(AISettings(), payload, {'content_hash': 'test'},
                                                            max_tokens=1024, review_settings=AISettings())]
            final = events[-1]
            self.assertEqual(final['condition_review']['status'], 'revised' if response else 'unavailable')
            self.assertEqual([part['id'] for part in final['condition_review']['parts']], ['Q1'])
            self.assertEqual([part['status'] for part in final['parts']],
                             ['answerable' if response else 'insufficient', 'clarify'])
            self.assertEqual(final['parts'][1]['answer'], clarify['answer'])
            self.assertNotIn(original['answer'], json.dumps(events, ensure_ascii=False))
            if response:
                self.assertEqual(final['parts'][0]['answer'], revision)

    async def test_failed_part_review_preserves_successful_sibling_and_respects_call_budget(self):
        payload, draft, result = self.package()
        concept = payload['question']
        case = '这所学校的服务能免税吗？'
        payload['question'] += case
        payload['question_parts'] = [
            {'id': 'Q1', 'question': concept, 'unresolved_reference': ''},
            {'id': 'Q2', 'question': case, 'unresolved_reference': ''}]
        payload['nodes'].append({'id': 'S2', 'label': '教育服务', 'content': '例示：教育服务区分学历教育与其他服务。'})
        case_draft = '未经复核的具体免税结论。[S2]'
        generation = {'summary': '涉及学校范围和服务条件', 'parts': [
            {'id': 'Q1', 'status': 'answerable', 'citations': ['S1'], 'answer': draft['answer']},
            {'id': 'Q2', 'status': 'answerable', 'citations': ['S2'], 'answer': case_draft}]}
        for failure, max_calls in [('invalid_review', 3), ('upstream_timeout', 3), ('call_budget', 2)]:
            calls = {}

            async def checking(settings, messages, **kwargs):
                data = json.loads(messages[-1]['content'])
                calls[data['focus_question']] = data
                if data['focus_question'] == concept:
                    yield json.dumps({**result, 'blocking_followup': None})
                elif failure == 'upstream_timeout':
                    raise TransportError('timeout')
                else:
                    yield '{}'

            with self.subTest(failure=failure), patch.object(node_qa, 'chat_stream', self.upstream(generation)), \
                 patch.object(review, 'chat_stream', checking):
                events = [e async for e in rag.answer_events(replace(AISettings(), max_calls=max_calls), payload,
                    {'content_hash': 'test'}, max_tokens=1024, review_settings=AISettings())]
            final = events[-1]
            self.assertEqual(final['status'], 'answerable')
            self.assertEqual(final['condition_review']['status'], 'partial')
            self.assertEqual([(part['id'], part['status']) for part in final['parts']],
                             [('Q1', 'answerable'), ('Q2', 'insufficient')])
            self.assertEqual(final['condition_review']['parts'][1]['reason'], failure)
            if failure == 'invalid_review':
                self.assertEqual(final['condition_review']['parts'][1]['validation_code'], 'review_fields')
            else:
                self.assertNotIn('validation_code', final['condition_review']['parts'][1])
            self.assertEqual(final['parts'][0]['answer'], result['response']['answer'])
            self.assertEqual(final['parts'][0]['citations'], ['S1'])
            self.assertNotIn(case_draft, json.dumps(events, ensure_ascii=False))
            self.assertEqual(set(calls), {concept, case} if max_calls == 3 else {concept})
            for question, expected_sources in [(concept, ['S1']), (case, ['S2'])]:
                if question in calls:
                    self.assertEqual([node['id'] for node in calls[question]['sources']], expected_sources)
                    self.assertEqual(calls[question]['question'], payload['question'])

    async def test_completed_review_streams_before_sibling_and_cancellation_closes_sibling(self):
        payload, draft, result = self.package()
        clear, other = payload['question'], '这所学校能免税吗？'
        payload['question'] += other
        payload['question_parts'] = [{'id': key, 'question': question, 'unresolved_reference': ''}
                                     for key, question in [('Q1', clear), ('Q2', other)]]
        original = {key: draft[key] for key in ('status', 'citations', 'answer')}
        generated = {'summary': '', 'parts': [{**original, 'id': 'Q1'}, {**original, 'id': 'Q2'}]}
        sibling_started, sibling_closed = asyncio.Event(), asyncio.Event()

        async def checking(settings, messages, **kwargs):
            question = json.loads(messages[-1]['content'])['focus_question']
            if question == clear:
                await sibling_started.wait()
                yield json.dumps({**result, 'blocking_followup': None})
            else:
                sibling_started.set()
                try:
                    await asyncio.Event().wait()
                    yield ''
                finally:
                    sibling_closed.set()

        async def next_part(events):
            async for event in events:
                if event['type'] == 'reviewed_part':
                    return event

        with patch.object(node_qa, 'chat_stream', self.upstream(generated)), patch.object(review, 'chat_stream', checking):
            async with aclosing(rag.answer_events(AISettings(), payload, {'content_hash': 'test'},
                                                  max_tokens=1024, review_settings=AISettings())) as events:
                first = await asyncio.wait_for(next_part(events), 1)
                self.assertEqual(first['part']['id'], 'Q1')
                self.assertEqual(first['part']['answer'], result['response']['answer'])
                self.assertEqual([node['id'] for node in first['citations']], ['S1'])
                self.assertFalse(sibling_closed.is_set())
            self.assertTrue(sibling_closed.is_set())

    async def test_blocking_missing_fact_forces_followup_despite_an_answerable_revision(self):
        payload, draft, general_review = self.package()
        clear, case = payload['question'], '这所学校提供的服务能免税吗？'
        payload['question'] += case
        payload['question_parts'] = [{'id': key, 'question': text, 'unresolved_reference': ''}
                                     for key, text in [('Q1', clear), ('Q2', case)]]
        rule = '合成事实：教育服务免税取决于所提供的具体服务。'
        payload['nodes'].append({'id': 'S2', 'content': rule})
        claim = '若属于免税服务则可以免税。[S2]'
        missing = '学校提供的具体服务类型'
        followup = '这所学校提供的具体服务是什么？'
        case_review = {'decision': 'revise', 'issues': [], 'blocking_followup': {'fact': missing, 'question': followup},
                       'checks': [{'relation': 'scope', 'source_id': 'S2', 'quote': rule, 'draft_quote': claim,
                                   'verdict': 'needs_condition', 'known_facts': [], 'missing_facts': [missing],
                                   'note': '服务类型会改变个案结论。'}],
                       'response': {'status': 'answerable', 'summary': '', 'citations': ['S2'], 'answer': claim}}
        card = {'multiple': True, 'options': ['学历教育', '职业培训'], 'help': '核对服务内容。'}
        case_review['blocking_followup']['question_card'] = card
        generation = {'summary': '', 'parts': [
            {'id': 'Q1', **{key: draft[key] for key in ('status', 'citations', 'answer')}},
            {'id': 'Q2', 'status': 'answerable', 'citations': ['S2'], 'answer': claim}]}

        async def checking(settings, messages, **kwargs):
            question = json.loads(messages[-1]['content'])['focus_question']
            yield json.dumps({**general_review, 'blocking_followup': None} if question == clear else case_review)

        with patch.object(node_qa, 'chat_stream', self.upstream(generation)), patch.object(review, 'chat_stream', checking):
            events = [e async for e in rag.answer_events(AISettings(), payload, {'content_hash': 'test'},
                                                        max_tokens=1024, review_settings=AISettings())]
        self.assertEqual([p['status'] for p in events[-1]['parts']], ['answerable', 'clarify'])
        self.assertEqual(events[-1]['parts'][1]['answer'], followup)
        self.assertEqual(events[-1]['parts'][1]['question_card'], card)
        self.assertEqual(events[-1]['condition_review']['parts'][1]['blocking_fact'], missing)
        self.assertNotIn(claim, json.dumps(events, ensure_ascii=False))

    def test_only_a_verified_blocking_fact_forces_clarification(self):
        payload, draft, result = self.package()
        payload['focus_question'] = payload['question']
        result['checks'][0]['missing_facts'] = ['学校的办学层次']
        result['blocking_followup'] = None
        response = review.validate(result, payload, payload['nodes'], draft, rag.validate_part_response)
        self.assertEqual(response['status'], 'answerable')
        for invalid in [{'fact': '交易时间', 'question': '交易时间是哪天？'},
                        {'fact': '学校的办学层次', 'question': '先下结论。办学层次是什么？'}]:
            with self.subTest(followup=invalid), self.assertRaises(ValueError):
                review.validate({**result, 'blocking_followup': invalid}, payload, payload['nodes'], draft,
                                rag.validate_part_response)

    async def test_review_failure_reports_stable_location_without_quoting_provider_output(self):
        payload, draft, result = self.package()
        payload['focus_question'] = payload['question']
        untrusted = '这段是模型错误输出中的私有内容'
        bad_quote = copy.deepcopy(result)
        bad_quote['blocking_followup'] = None
        bad_quote['checks'][0]['quote'] = untrusted
        bad_followup = copy.deepcopy(result)
        bad_followup['blocking_followup'] = {'fact': untrusted, 'question': '具体是什么？'}
        cases = [(untrusted, 'invalid_json'), (json.dumps(dict(result, unexpected=True)), 'review_fields'),
                 (json.dumps(bad_quote), 'check_source_quote'), (json.dumps(bad_followup), 'blocking_followup_fact')]
        for body, code in cases:
            async def response(*args, **kwargs):
                yield body
            with self.subTest(code=code), patch.object(review, 'chat_stream', response):
                output, diagnostic = await review.review(AISettings(), payload, payload['nodes'], draft,
                                                         rag.validate_part_response)
                self.assertEqual(output['status'], 'insufficient')
                self.assertEqual(diagnostic['reason'], 'invalid_review')
                self.assertEqual(diagnostic['validation_code'], code)
                self.assertNotIn(untrusted, json.dumps(diagnostic, ensure_ascii=False))

    async def test_failed_review_withholds_draft_and_revoked_identity_skips_paid_review(self):
        payload,draft,_=self.package()
        async def fake(*a,**kw):yield json.dumps(draft)
        with patch.object(node_qa,'chat_stream',fake),patch.object(review,'chat_stream',self.upstream({})):
            events=[e async for e in rag.answer_events(AISettings(),payload,{'content_hash':'test'},
                                                       max_tokens=1024,review_settings=AISettings())]
        self.assertEqual(events[-1]['status'],'insufficient')
        self.assertEqual([n['id'] for n in events[-1]['citations']],['S1'])
        self.assertEqual(events[-1]['condition_review']['reason'],'invalid_review')
        self.assertFalse(any(e['type']=='delta' for e in events))
        async def revoked():raise PermissionError('revoked')
        with patch.object(node_qa,'chat_stream',fake),patch.object(review,'chat_stream') as paid:
            with self.assertRaises(PermissionError):
                _=[e async for e in rag.answer_events(AISettings(),payload,{'content_hash':'test'},
                   max_tokens=1024,review_settings=AISettings(),review_guard=revoked)]
            paid.assert_not_called()

    async def test_review_timeout_retains_original_sources_without_draft(self):
        payload,draft,_=self.package()
        async def answer(*a,**kw):yield json.dumps(draft)
        async def timed_out(*a,**kw):
            raise TransportError('timeout')
            yield ''
        with patch.object(node_qa,'chat_stream',answer),patch.object(review,'chat_stream',timed_out):
            events=[e async for e in rag.answer_events(AISettings(),payload,{'content_hash':'test'},
                                                       max_tokens=1024,review_settings=AISettings())]
        self.assertEqual(events[-1]['condition_review']['reason'],'upstream_timeout')
        self.assertEqual(events[-1]['citations'],payload['nodes'])
        self.assertFalse(any(e['type']=='delta' for e in events))

    async def test_concept_answer_also_checks_facts_before_releasing_text(self):
        payload,_,_=self.package()
        payload.update(question='收钱授权别人用商标，属于无形资产吗？',nodes=[
            {'id':'S1','label':'无形资产定义','content':'销售无形资产包括有偿转让所有权或者使用权。'}])
        draft={'status':'answerable','citations':['S1'],'summary':'按题设，您是境内一般纳税人。',
               'answer':'题设您是境内一般纳税人，商标使用权属于无形资产。[S1]'}
        result={'decision':'revise','checks':[{'relation':'scope','source_id':'S1',
            'quote':payload['nodes'][0]['content'],'draft_quote':draft['summary'],
            'verdict':'unsupported','known_facts':['收钱授权别人用商标'],
            'missing_facts':['未说明主体身份'],'note':'定义不证明用户的身份，先解释一般规则。'}],
            'issues':['用户没有给出境内一般纳税人身份。'],
            'response':{**draft,'summary':'解释有偿转让使用权的定义。',
                        'answer':'有偿授权商标使用权属于销售无形资产的定义范围；具体税务处理需另核身份和交易范围。[S1]'}}
        async def fake(*a,**kw):yield json.dumps(draft)
        with patch.object(node_qa,'chat_stream',fake),patch.object(review,'chat_stream',self.upstream(result)):
            events=[e async for e in rag.answer_events(AISettings(),payload,{'content_hash':'test'},
                                                       max_tokens=1024,review_settings=AISettings())]
        self.assertEqual(events[-1]['condition_review']['status'],'revised')
        self.assertEqual(events[-1]['answer'],result['response']['answer'])
        self.assertNotIn('境内一般纳税人', ''.join(e['text'] for e in events if e['type']=='delta'))
        self.assertNotIn(draft['summary'],json.dumps(events,ensure_ascii=False))
        self.assertEqual(''.join(e['text'] for e in events if e['type']=='delta'),events[-1]['answer'])

    async def test_review_unavailable_configuration_preserves_existing_protocol(self):
        payload,draft,_=self.package()
        async def fake(*a,**kw):yield json.dumps(draft)
        with patch.object(node_qa,'chat_stream',fake),patch.object(review,'chat_stream') as paid:
            events=[e async for e in rag.answer_events(AISettings(),payload,{'content_hash':'test'},max_tokens=1024)]
        paid.assert_not_called()
        self.assertEqual(events[-1]['answer'],draft['answer'])

    async def test_explicit_page_filters_are_sent_and_accepted_as_query_scope(self):
        payload,draft,result=self.package()
        payload.update(as_of='2026-02-15',region='CN-SH',
                       scope={'date_source':'user_filter','region_source':'user_filter'})
        result['checks'][0]['known_facts']=['2026-02-15','CN-SH']
        seen=[]
        async def checking(settings,messages,**kw):
            seen.append(json.loads(messages[-1]['content']))
            yield json.dumps(result)
        with patch.object(review,'chat_stream',checking):
            response,metadata=await review.review(AISettings(),payload,payload['nodes'],draft,rag.validate)
        self.assertEqual(metadata['status'],'revised')
        self.assertEqual(response,result['response'])
        self.assertEqual(seen[0]['as_of'],'2026-02-15')
        self.assertEqual(seen[0]['region'],'CN-SH')
        self.assertEqual(seen[0]['scope'],payload['scope'])

    def test_derived_reference_date_does_not_become_a_user_fact(self):
        payload,draft,result=self.package()
        payload.update(as_of='2030-02-15',scope={'date_source':'question_year'})
        result['checks'][0]['known_facts']=['2030-02-15']
        with self.assertRaisesRegex(ValueError,'invented facts'):
            review.validate(result,payload,payload['nodes'],draft,rag.validate)

    async def test_keep_keeps_validated_answer_and_omits_draft_quote(self):
        payload,_,result=self.package();draft=result['response']
        result.update(decision='keep',response=None,issues=[])
        result['checks'][0].update(verdict='supported',draft_quote=draft['answer'])
        async def fake(*a,**kw):yield json.dumps(draft)
        with patch.object(node_qa,'chat_stream',fake),patch.object(review,'chat_stream',self.upstream(result)):
            events=[e async for e in rag.answer_events(AISettings(),payload,{'content_hash':'test'},
                                                       max_tokens=1024,review_settings=AISettings())]
        self.assertEqual(events[-1]['answer'],draft['answer'])
        self.assertEqual(events[-1]['condition_review']['status'],'passed')
        self.assertNotIn('draft_quote',events[-1]['condition_review']['checks'][0])

    async def test_cancelling_review_closes_upstream(self):
        payload,draft,_=self.package();started=asyncio.Event();closed=asyncio.Event()
        async def answer(*a,**kw):yield json.dumps(draft)
        async def checking(*a,**kw):
            started.set()
            try:
                await asyncio.Event().wait()
                yield ''
            finally:closed.set()
        async def consume():
            return [e async for e in rag.answer_events(AISettings(),payload,{'content_hash':'test'},
                                                       max_tokens=1024,review_settings=AISettings())]
        with patch.object(node_qa,'chat_stream',answer),patch.object(review,'chat_stream',checking):
            task=asyncio.create_task(consume())
            await asyncio.wait_for(started.wait(),1);task.cancel()
            with self.assertRaises(asyncio.CancelledError):await task
            self.assertTrue(closed.is_set())

    async def test_one_review_call_is_reserved_from_retry_budget(self):
        payload,_,_=self.package();calls=[]
        async def incomplete(*a,**kw):
            calls.append(1)
            raise TransportError('incomplete')
            yield ''
        with patch.object(node_qa,'chat_stream',incomplete):
            events=[e async for e in rag.answer_events(replace(AISettings(),max_calls=2),payload,{'content_hash':'test'},
                                                       max_tokens=1024,review_settings=AISettings())]
        self.assertEqual(len(calls),1)
        self.assertEqual(events[-1]['error_code'],'upstream_incomplete')
