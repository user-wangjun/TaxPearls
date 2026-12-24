"""All maintained rules, independent annotated cases, actual core-task bindings."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from scripts.check_rules import read_cases,case_values,dataset_for
from src import engine,rule_conversion as conversion,rule_bindings,tax_conditions
from src.kg_retrieval import metrics
from src.kg_retrieval.bundle import split_bundle
from tests.enterprise_support import material_key
from tests.test_core_inputs import book,TAX
from webapp import app as module,policy_graph as pg
from webapp.storage import Store

ROOT=Path(__file__).resolve().parents[1]
RULES={r.id:r for r in engine.load_rules(ROOT/'rules')}


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        pg.migrate(self.db)
        self.addCleanup(self.db.close)
        pg.sync_rules(self.db,list(RULES.values()))

    def test_reviewed_legacy_accounts_require_complete_unambiguous_codes_and_names(self):
        task = {'start_date': '2026-01-01', 'end_date': '2026-01-31'}
        rows = [{'id': code, 'material_type': 'account_balance', 'account_code': code,
                 'account_name': label} for code, label in [
                     ('5101', '主营业务收入'), ('5102', '其他业务收入'),
                     ('21710101', '进项税额'), ('21710105', '销项税额')]]

        def bind(ids, name='营业收入', field='current_credit'):
            return rule_bindings.binding(name, ids, field, 'sum', '逐项核对旧科目',
                                         {'records': rows}, task, 'reviewer')

        income = ['5101', '5102']
        self.assertEqual(bind(income)['record_ids'], income)
        bind(['21710101'], '账面.进项税额', 'current_debit')
        bind(['21710105'], '账面.销项税额')
        with self.assertRaises(ValueError):
            bind(['5101'])
        with self.assertRaises(ValueError):
            bind(income, field='current_debit')
        rows[1]['account_name'] = '其他业务支出'
        with self.assertRaises(ValueError):
            bind(income)
        rows[1]['account_name'] = '其他业务收入'
        rows.append(dict(rows[0], id='new', account_code='6001'))
        with self.assertRaises(ValueError):
            bind(income)

    def test_small_scale_special_invoice_binding_rechecks_ticket_type(self):
        name = '小规模.开具专票不含税销售额'
        definition = conversion.compile_rule(RULES['R-025'])['bases'][name]
        task = {'id': 'task', 'company_id': 'client', 'tenant_id': 'org',
                'start_date': '2026-01-01', 'end_date': '2026-01-31'}
        invoice = {'id': 'ticket', 'task_id': 'task', 'company_id': 'client', 'tenant_id': 'org',
                   'material_type': 'invoice_detail', 'direction': 'output', 'in_scope': True,
                   'unit': '元', 'red_letter_status': '蓝字', 'void_status': '正常',
                   'invoice_type': '电子发票（增值税专用发票）', 'amount_excluding_tax': '50000',
                   'value_states': {'amount_excluding_tax': 'present'}}
        processing = {'records': [invoice]}

        def bind():
            return rule_bindings.binding(name, ['ticket'], 'amount_excluding_tax', 'direct',
                                         '对照票面确认', processing, task, 'reviewer')

        task['metric_bindings'] = {name: bind()}
        self.assertEqual(rule_bindings.resolve(definition, processing, task)['value'], '50000')
        for ticket_type in (None, '增值税普通发票', '增值税普通发票（专票待确认）'):
            with self.subTest(ticket_type=ticket_type):
                invoice['invoice_type'] = ticket_type
                with self.assertRaisesRegex(ValueError, '票种'):
                    bind()
                self.assertEqual(rule_bindings.resolve(definition, processing, task)['state'], 'unknown')

    def test_all_96_independent_annotated_cases_match_compiled_conditions(self):
        count=0
        for group in read_cases():
            compiled=conversion.compile_rule(RULES[group['rule_id']])
            for case in group['cases']:
                with self.subTest(rule=group['rule_id'],case=case['name']):
                    values=case_values(group,case)
                    dataset=dataset_for(RULES[group['rule_id']],values)
                    scope={key:getattr(dataset.company,key) for key in ('industry','region','taxpayer_type','business_scope')}
                    facts={m['metric_id']:{'state':'known','value':str(values[name]),'unit':conversion.metric_unit(name),
                           'source_record_ids':['source:'+name], 'metric_period':dataset.metrics[name].period,
                           'reference':dataset.metrics[name].reference,'company_scope':scope,'simulation':True}
                           for name,m in compiled['bases'].items() if name in values}
                    truth={}
                    for calc,condition in zip(compiled['calculations'],compiled['conditions']):
                        result=conversion.calculate(calc,facts,task={
                            'start_date':'2026-01-01','end_date':'2026-12-31','data_scope':'synthetic'})
                        truth[condition['condition_id']]='UNKNOWN' if result['state']!='known' else 'TRUE' if result['value']=='1' else 'FALSE'
                    result=tax_conditions.logic_value(compiled['logic'],truth)
                    if 'UNKNOWN' in truth.values():result='UNKNOWN'
                    self.assertEqual(result,{'hit':'TRUE','pass':'FALSE','skipped':'UNKNOWN'}[case['expected']])
                    count+=1
        self.assertEqual(count,120)

    def test_conversion_is_idempotent_versioned_and_never_approves_policy(self):
        before={t:self.db.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in pg.IDS}
        pg.sync_rules(self.db,list(RULES.values()))
        self.assertEqual(before,{t:self.db.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in pg.IDS})
        self.assertEqual(self.db.execute('SELECT count(*) FROM TaxRule WHERE conversion_json IS NOT NULL').fetchone()[0],30)
        self.assertEqual(self.db.execute("SELECT count(*) FROM Condition WHERE condition_source='internal_screening'").fetchone()[0],37)
        self.assertEqual(self.db.execute("SELECT count(*) FROM TaxRule WHERE review_status!='candidate'").fetchone()[0],0)
        first=conversion.compile_rule(RULES['R-001'])
        changed=conversion.compile_rule(replace(RULES['R-001'],logic={**RULES['R-001'].logic,'threshold':0.2}))
        self.assertNotEqual(first['rule_id'],changed['rule_id'])

    def test_calculation_registry_rejects_missing_or_forged_dependencies(self):
        calc=conversion.compile_rule(RULES['R-001'])['calculations'][0]
        self.assertEqual(conversion.calculate(calc,{})['state'],'unknown')
        bad={**calc,'calculation_code':'eval(anything)'}
        with self.assertRaises(ValueError):conversion.calculate(bad,{})
        spec=json.loads(calc['source_filter_json']);spec['logic']={'type':'python','code':'evil'}
        with self.assertRaises(engine.RuleError):conversion.validate_calculation({**calc,'source_filter_json':json.dumps(spec)})
        forged={'TaxRule':[{'rule_id':'forged','name':'fake','rule_type':'risk_screen','outcome_text':'fake','conversion_json':{}}]}
        with self.assertRaises(ValueError):pg.import_bundle(self.db,forged)

    def test_unverified_policy_leads_split_without_losing_originals_or_required_context(self):
        data={key:[] for key in ['facts','conditions','exceptions','gaps','relationships','policy_evidence','policy_leads']}
        data.update(task={},check={},bundle_id='test')
        original='必要例外与原文必须完整保留。'*12
        data['policy_leads']=[{'clause_id':'required','required':True,'text':'完整必要依据'}]+[
            {'clause_id':str(i),'required':False,'text':original,'retrieval_matches':['redundant trace']*100} for i in range(4)]
        result=split_bundle(data,2200)
        self.assertGreater(result['part_count'],1)
        self.assertFalse(result['unsplittable'])
        self.assertTrue(all('required' in p['required_clause_ids'] for p in result['parts']))
        found={c['clause_id']:c['text'] for p in result['parts'] for c in p['policy_leads']}
        self.assertEqual(found,{c['clause_id']:c['text'] for c in data['policy_leads']})
        self.assertIn('retrieval_matches',data['policy_leads'][1])

    def test_oversized_required_original_is_losslessly_split_by_category(self):
        data={key:[] for key in ['facts','conditions','exceptions','gaps','relationships','policy_evidence','policy_leads']}
        data.update(task={},check={},bundle_id='test')
        data['policy_leads']=[{'clause_id':'required','required':True,'text':'必要原文'*1000}]+[
            {'clause_id':str(i),'required':False,'text':'完整候选原文'+str(i)} for i in range(30)]
        result=split_bundle(data,6000)
        self.assertFalse(result['unsplittable'])
        self.assertGreater(result['part_count'],1)
        self.assertTrue(all(not p['over_budget'] and p['token_upper_bound']<=6000 for p in result['parts']))
        pieces=[c for p in result['parts'] for c in p['policy_leads'] if c['clause_id']=='required']
        self.assertEqual(''.join(p['text'] for p in pieces),data['policy_leads'][0]['text'])
        self.assertTrue(all(p['partial_clause'] for p in pieces))
        import hashlib
        self.assertTrue(all(p['original_text_sha256']==hashlib.sha256(data['policy_leads'][0]['text'].encode()).hexdigest() for p in pieces))
        self.assertEqual(pieces[0]['source_char_start'],0)
        self.assertEqual(pieces[-1]['source_char_end'],len(data['policy_leads'][0]['text']))
        self.assertTrue(all(p['batch_category']=='policy_lead' for p in result['parts']))

    def test_batches_keep_material_classes_policy_documents_and_exception_links_separate(self):
        data={key:[] for key in ['facts','conditions','exceptions','gaps','relationships','policy_evidence','policy_leads']}
        data.update(task={},check={},bundle_id='categories',metric_definitions={})
        for i in range(30):
            mid=f'metric-{i}'
            schema='Invoice' if i%2 else 'VATDeclaration'
            data['metric_definitions'][mid]={'source_schema':schema}
            data['facts'].append({'metric_id':mid,'name':'完整已核对指标'*8,'source_ids':[f'source-{i}'],'state':'unknown'})
        data['exceptions']=[{'source_clause_id':'exception','exception_id':'ex'}]
        data['policy_evidence']=[{'clause_id':'exception','policy_id':'p-ex','text':'完整排除例外。'*100,'required':True}]
        data['policy_leads']=[{'clause_id':str(i),'policy_id':f'policy-{i%2}','text':'完整原文。'*90} for i in range(6)]
        result=split_bundle(data,3000)
        self.assertFalse(result['unsplittable'])
        self.assertGreater(result['part_count'],1)
        self.assertIn('policy_exception',{p['batch_category'] for p in result['parts']})
        self.assertTrue({'发票资料','申报资料'}<={p['batch_group'] for p in result['parts']})
        for part in result['parts']:
            if part['batch_category'].startswith('policy_'):
                self.assertLessEqual(len({c['policy_id'] for c in part['policy_evidence']+part['policy_leads']}),1)
            self.assertEqual(part['exceptions'],data['exceptions'])

    def test_report_keeps_required_and_ai_cited_originals_and_human_source_coordinates(self):
        from webapp.core_reports import report_evidence,report_gaps,source_location
        slot={'bundle':{'policy_evidence':[{'clause_id':'required','required':True}],
                        'policy_leads':[{'clause_id':'cited'},{'clause_id':'extra'}]},
              'ai':{'assessments':[{'clause_ids':['cited']}]}}
        original=deepcopy(slot)
        self.assertEqual([p['clause_id'] for p in report_evidence(slot)],['required','cited'])
        self.assertEqual(slot,original)
        self.assertEqual(source_location(json.dumps({'text_path':'官方原文.txt','start_line':3,'end_line':5})),
                         '官方原文.txt · 第3至5行')
        self.assertEqual(source_location('原表!C6'),'原表!C6')
        gaps=[{'code':'change_pending','clause_id':'one'}, {'code':'change_pending','clause_id':'two'},
              {'code':'policy_review','message':'原文待审核','clause_id':'three'},
              {'code':'rule_unapproved','message':'TaxRule 版本尚未审核。'},
              {'code':'relationship_pending','message':'规则关系尚未审核。'},
              {'code':'rule_period'}, {'code':'internal_new_code','message':'internal traceback'}]
        saved=deepcopy(gaps)
        self.assertEqual(report_gaps(gaps),[
            {'message':'相关法规存在变更，当前适用版本尚待核实。','count':2},
            {'message':'法规条款对本次业务及期间的适用性尚待复核。','count':1},
            {'message':'本项检查依据尚待复核。','count':2},
            {'message':'检查依据是否覆盖本次检查期间尚待核实。','count':1},
            {'message':'本项仍有资料或依据待复核。','count':1}])
        self.assertEqual(gaps,saved)

    def test_all_cases_are_resolvable_from_existing_complete_material_metrics(self):
        # This independently exercises the Dataset -> retained audit source ->
        # graph metric -> derived condition path for all 24 rules and 96 cases.
        for group in read_cases():
            compiled=conversion.compile_rule(RULES[group['rule_id']])
            definitions={m['metric_id']:m for m in [*compiled['bases'].values(),*compiled['calculations']]}
            for case in group['cases']:
                with self.subTest(rule=group['rule_id'],case=case['name']):
                    dataset=dataset_for(RULES[group['rule_id']],case_values(group,case))
                    dataset.company.taxpayer_id=TAX
                    task={'id':'task','company_id':'client','tenant_id':'org','tax_no':TAX,
                          'start_date':'2026-01-01','end_date':'2026-12-31','data_scope':'synthetic'}
                    entry={'id':'audit','client_id':'client','org_id':'org','dataset':dataset}
                    rows=rule_bindings.audit_records(entry,task)
                    facts=metrics.collect(definitions,{'records':rows},task)
                    truth={c['condition_id']:tax_conditions.compare(c,definitions,facts) for c in compiled['conditions']}
                    actual=tax_conditions.logic_value(compiled['logic'],truth)
                    if any(f['state']!='known' for f in facts.values()):actual='UNKNOWN'
                    self.assertEqual(actual,{'hit':'TRUE','pass':'FALSE','skipped':'UNKNOWN'}[case['expected']])


class ConvertedScopeTests(unittest.TestCase):
    def collect(self,dataset,rule_code,task=None):
        dataset.company.taxpayer_id=TAX
        task=task or {'id':'task','company_id':'client','tenant_id':'org','tax_no':TAX,
                      'start_date':'2026-01-01','end_date':'2026-12-31'}
        entry={'id':'audit','client_id':'client','org_id':'org','dataset':dataset}
        rows=rule_bindings.audit_records(entry,task)
        compiled=conversion.compile_rule(RULES[rule_code])
        definitions={m['metric_id']:m for m in [*compiled['bases'].values(),*compiled['calculations']]}
        return metrics.collect(definitions,{'records':rows},task),compiled,rows

    def test_historical_period_is_preserved_and_wrong_or_missing_period_is_unknown(self):
        group=next(g for g in read_cases() if g['rule_id']=='R-020')
        data=dataset_for(RULES['R-020'],case_values(group,group['cases'][0]))
        good,compiled,rows=self.collect(data,'R-020')
        calculation=compiled['calculations'][0]['metric_id']
        self.assertEqual(good[calculation]['state'],'known')
        history='历史.上年同期收入'
        self.assertEqual(next(r for r in rows if r['metric_name']==history)['metric_period'],'2025-01-01至2025-12-31')
        for actual in ('','2026年度','2025年第1季度'):
            with self.subTest(actual=actual):
                bad=deepcopy(data);bad.metrics[history].period=actual
                facts,_,_=self.collect(bad,'R-020')
                self.assertEqual(facts[calculation]['state'],'unknown')

    def test_benchmark_scope_source_and_period_are_enforced_in_graph_calculation(self):
        from tests.test_business_scope import reference_dataset
        data=reference_dataset()
        good,compiled,_=self.collect(data,'R-003')
        calculation=compiled['calculations'][0]['metric_id']
        self.assertEqual(good[calculation]['state'],'known')
        for key,value in [('region','广东省'),('industry','另一行业'),('end','2026-06-30'),
                          ('source','其他来源'),('definition','另一比率'),('version','')]:
            with self.subTest(key=key):
                bad=deepcopy(data)
                for name in ('参考.税负率下限','参考.税负率上限'):
                    bad.metrics[name].reference[key]=value
                facts,_,_=self.collect(bad,'R-003')
                self.assertEqual(facts[calculation]['state'],'unknown')

    def test_enterprise_task_rejects_demo_benchmarks_even_from_synthetic_archive(self):
        from tests.test_business_scope import reference_dataset
        data=reference_dataset();data.simulation=True
        for name in ('参考.税负率下限','参考.税负率上限'):
            data.metrics[name].reference['nature']='仿真示意'
        facts,compiled,_=self.collect(data,'R-003')
        self.assertEqual(facts[compiled['calculations'][0]['metric_id']]['state'],'unknown')

    def test_reference_revision_changes_signature_and_keeps_frozen_metadata(self):
        from tests.test_business_scope import reference_dataset
        data=reference_dataset()
        before,_,rows=self.collect(data,'R-003');frozen=deepcopy(rows)
        for name in ('参考.税负率下限','参考.税负率上限'):
            data.metrics[name].reference['version']='新的构造版本'
        after,_,_=self.collect(data,'R-003')
        self.assertNotEqual(metrics.signature(before),metrics.signature(after))
        self.assertEqual(rows,frozen)
        self.assertEqual(next(r for r in rows if r['reference'])['reference']['version'],'测试-v1')

    def test_graph_arithmetic_does_not_use_legacy_legal_version_catalog(self):
        from tests.test_business_scope import reference_dataset
        with patch('src.legal_periods.resolve',side_effect=AssertionError('legacy catalog called')):
            facts,compiled,_=self.collect(reference_dataset(),'R-003')
        self.assertEqual(facts[compiled['calculations'][0]['metric_id']]['state'],'known')

    def test_old_calculation_is_unknown_until_rechecked_instead_of_crashing_history(self):
        old=deepcopy(conversion.compile_rule(RULES['R-001'])['calculations'][0])
        old['calculation_code']='yaml-screen-v1'
        spec=json.loads(old['source_filter_json']);spec['registry']='yaml-screen-v1'
        old['source_filter_json']=json.dumps(spec)
        result=conversion.calculate(old,{})
        self.assertEqual(result['state'],'unknown')
        self.assertIn('重新核查',result['reason'])

    def test_evidence_package_and_report_keep_actual_period_and_reference_metadata(self):
        from jinja2 import Environment,FileSystemLoader
        from src.kg_retrieval.bundle import _facts
        from tests.test_business_scope import reference_dataset
        from webapp import core_reports
        facts,compiled,_=self.collect(reference_dataset(),'R-003')
        definitions={m['metric_id']:m for m in [*compiled['bases'].values(),*compiled['calculations']]}
        task={'period_start':'2026-01-01','period_end':'2026-12-31'}
        catalog={sid for f in facts.values() for sid in f['source_record_ids']}
        normalized,gaps=_facts({'metrics':definitions},facts,task,catalog)
        self.assertFalse(gaps)
        ref=next(f for f in normalized.values() if f.get('reference'))
        self.assertEqual(ref['reference']['source'],'构造来源，不是真实业务验收')
        ref['metric_period']='2025年度'
        package={'task':task,'check':{'disposition':'needs_review','topic':'合成参考指标核查'},
                 'bundle_status':'needs_review','facts':list(normalized.values()),'gaps':[],
                 'conditions':[],'exceptions':[],'policy_evidence':[],'policy_leads':[],
                 'relationships':[],'retrieval_trace':{'excluded':[]}}
        env=Environment(loader=FileSystemLoader(ROOT/'templates'),autoescape=True)
        env.filters.update(report_evidence=core_reports.report_evidence,report_analysis=core_reports.report_analysis,report_materials=core_reports.report_materials,report_period=core_reports.report_period,report_gaps=core_reports.report_gaps,
                           source_location=core_reports.source_location,clause_reference=core_reports.clause_reference,
                           check_result=core_reports.check_result,report_result=core_reports.report_result,
                           material_reference=core_reports.material_reference,metric_label=core_reports.metric_label)
        html=env.get_template('core_check_report.html').render(report={
            'task':{'company_name':'纯合成参考指标企业','tax_no':'合成示例',
                    'start_date':task['period_start'],'end_date':task['period_end']},
            'report_no':'TP-SYNTHETIC-REFERENCE','version':1,'created_at':'2026-01-01T00:00:00+00:00',
            'sources':[],'summary':{'total':1},'processing':{'status':'ready_for_analysis','issues':[]},
            'checks':{'test':{'bundle':package}}})
        self.assertIn('来源实际期间：2025年度',html)
        self.assertIn('测试-v1',html)
        self.assertIn('江苏省 / 批发和零售业 / 一般纳税人',html)


@material_key
class BindingHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.store=Store(Path(self.temp.name)/'test.db')
        p=patch.object(module,'store',self.store);p.start();self.addCleanup(p.stop)
        self.user=self.store.create_user('owner','Rule-conversion-2026!','owner','org_admin','alpha')
        self.store.create_user('other','Rule-conversion-2026!','other','org_admin','beta')
        self.client=TestClient(module.app);self.client.__enter__();self.addCleanup(self.client.__exit__,None,None,None)
        self.login('owner')
        # Retrieval behavior is tested here without depending on a machine's
        # optional embedding model. Real local-model acceptance runs separately.
        p=patch('src.kg_retrieval.semantic_search.search',return_value={'status':'not_ready','hits':[]});p.start();self.addCleanup(p.stop)

    def login(self,name):
        self.client.cookies.clear()
        self.client.cookies.set(module.COOKIE_NAME,self.store.authenticate(name,'Rule-conversion-2026!')[1])

    def upload(self,task,kind,raw):
        r=self.client.post('/api/enterprise/input-tasks/'+task['id']+'/files',data={'material_type':kind,'expected_revision':task['revision']},files={'files':(kind+'.xlsx',raw)})
        self.assertEqual(r.status_code,200,r.text)
        return r.json()

    def task(self):
        task=self.client.post('/api/enterprise/input-tasks',json={'company_name':'纯合成测试规则企业','tax_no':TAX,
              'start_date':'2026-01-01','end_date':'2026-01-31','applicable_forms':[],'taxpayer_type':'general'}).json()
        wb=load_workbook(BytesIO(book('account_balance')));s=wb.active;s['A6']='6001';s['B6']='主营业务收入';s['E6']='980000.00';s.append(['6051','其他业务收入','0','0','0','0'])
        raw=BytesIO();wb.save(raw);wb.close();task=self.upload(task,'account_balance',raw.getvalue())
        wb=load_workbook(BytesIO(book('vat_declaration')));wb.active['C6']='1000000.00';raw=BytesIO();wb.save(raw);wb.close()
        return self.upload(task,'vat_declaration',raw.getvalue())

    def bind(self,task,name,ids,field):
        r=self.client.post('/api/enterprise/input-tasks/'+task['id']+'/metric-bindings',json={'expected_revision':task['revision'],'name':name,'record_ids':ids,'field':field,'aggregation':'sum','basis':'已核实同一主体同期不含税口径，收入剔除结转并包含所需科目。'})
        self.assertEqual(r.status_code,200,r.text)
        return r.json()

    def test_task_investigation(self):
        task = self.task()
        root = "/api/enterprise/input-tasks/" + task["id"]
        path = root + "/investigation"
        rid = next(r["rule_id"] for r in self.client.get("/api/knowledge/checks").json() if r["rule_code"] == "R-001")
        response = self.client.post(
            "/api/knowledge/retrieve",
            json={"rule_id": rid, "task_id": task["id"], "expected_revision": task["revision"]},
        )
        self.assertEqual(response.status_code, 200, response.text[:200])
        result = response.json()
        rows = self.client.get("/api/enterprise/input-tasks?include_checks=true").json()
        self.assertEqual(rows[0]["checks"]["total"], 1)
        query = {"rule_id": rid}
        body = dict(query, question="有15万跨期，能直接消除吗？", expected_revision=result["revision"])
        self.assertEqual(self.client.post(path, json=dict(body, expected_revision=0)).status_code, 409)
        fingerprint = result["bundle"]["retrieval_trace"]["routes"]["semantic"].get("model_fingerprint")
        with (
            patch(
                "webapp.knowledge_evidence.acceptance_gate",
                return_value={"passed": True, "model_fingerprints": [fingerprint]},
            ),
            patch("webapp.knowledge.ai_config", return_value=("https://example.org", "test", "")),
            patch("webapp.knowledge._chat_json") as chat,
        ):
            chat.return_value = ({"answer": "需核实。", "citations": ["伪造"]}, "test")
            self.assertEqual(self.client.post(path, json=body).status_code, 502)
            chat.return_value = ({"answer": "需核实。", "citations": ["本项"]}, "test")
            def echo(system, wire, failure):
                self.assertNotIn("纯合成测试规则企业", str(wire))
                self.assertNotIn(TAX, str(wire))
                self.assertIn("【企业-", wire["问题"])
                self.assertIn("13%", wire["问题"])
                return {"answer": wire["问题"], "citations": ["本项"]}, "test"

            chat.side_effect = echo
            for q in [body["question"], "还差哪些资料？"]:
                q += "纯合成测试规则企业 " + TAX + " 13%"
                r = self.client.post(path, json=dict(body, question=q))
                self.assertEqual(r.status_code, 200, r.text[:200])
            sent = chat.call_args.args[1]
            self.assertEqual(r.json()["answer"], q)
            chat.side_effect = None
            self.assertTrue(sent["对话线索"][0]["question"].startswith(body["question"]))
            self.assertIn("【企业-", sent["对话线索"][0]["answer"])
            self.assertNotIn("15万", str(sent["资料"]))
            next_task = self.client.post(
                "/api/enterprise/input-tasks",
                json={
                    "company_name": "纯合成测试规则企业",
                    "tax_no": TAX,
                    "start_date": "2026-02-01",
                    "end_date": "2026-02-28",
                    "applicable_forms": [],
                    "taxpayer_type": "general",
                },
            ).json()
            checked = self.client.post(
                "/api/knowledge/retrieve",
                json={"rule_id": rid, "task_id": next_task["id"], "expected_revision": next_task["revision"]},
            )
            checked.raise_for_status()
            chat.return_value = ({"answer": "只供对照", "citations": ["往期1"]}, "test")
            compare = self.client.post(
                path.replace(task["id"], next_task["id"]),
                json=dict(body, question="上个月是什么结果？", expected_revision=checked.json()["revision"]),
            )
            self.assertEqual(compare.status_code, 200, compare.text[:160])
            self.assertEqual(compare.json()["citations"]["往期1"]["task_id"], task["id"])
            self.assertEqual(chat.call_args.args[1]["对话线索"], [])
            archive = root.replace(task["id"], next_task["id"])
            self.client.post(
                archive + "/reports", json={"expected_revision": checked.json()["revision"]}
            ).raise_for_status()
            frozen = self.client.post(
                archive + "/complete", json={"expected_revision": checked.json()["revision"], "report_version": 1}
            )
            frozen.raise_for_status()
            attachment = {"task_id": next_task["id"], "revision": frozen.json()["revision"]}
            group = dict(body, rule_id="@task", question="对比本次和下次检查", attachments=[attachment])
            chat.return_value = ({"answer": "待核实", "citations": ["跨期对比"]}, "test")
            r = self.client.post(path, json=group)
            self.assertEqual(r.status_code, 200, r.text[:200])
            self.assertEqual(chat.call_args.args[1]["对话线索"], [])
            self.assertIn("任务概览", r.json()["citations"])
            self.assertEqual(r.json()["citations"]["跨期对比"]["变化"][0]["项目"][0]["变化"], "无法比较")
            self.assertEqual(
                self.client.post(path, json=dict(group, attachments=[dict(attachment, revision=0)])).status_code, 409
            )
            self.assertEqual(
                self.client.post(path, json=dict(group, attachments=[attachment, attachment])).status_code, 422
            )
            self.assertNotIn("对比本次", self.client.get(path, params={"rule_id": "@task"}).text)
            self.assertIn(
                "对比本次", self.client.get(path, params={"rule_id": "@task", "compare": next_task["id"]}).text
            )
            chat.return_value = ({"answer": "本次汇总", "citations": ["任务概览"]}, "test")
            r = self.client.post(path, json=dict(group, attachments=[]))
            self.assertEqual(r.status_code, 200, r.text[:200])
            self.assertEqual(chat.call_args.args[1]["对话线索"], [])
            another = self.client.post(
                "/api/enterprise/input-tasks",
                json={
                    "company_name": "其他测试企业",
                    "tax_no": "91310000123456789B",
                    "start_date": "2026-02-01",
                    "end_date": "2026-02-28",
                    "applicable_forms": [],
                    "taxpayer_type": "general",
                },
            ).json()
            denied = dict(group, attachments=[{"task_id": another["id"], "revision": another["revision"]}])
            self.assertEqual(self.client.post(path, json=denied).status_code, 422)
            self.assertEqual(self.client.post(path, json=dict(body, question="sk-0123456789abcdef")).status_code, 422)
        self.assertEqual(self.client.get(root).json()["revision"], result["revision"])
        self.client.post(root + "/recheck", json={"expected_revision": result["revision"]}).raise_for_status()
        history = self.client.get(path, params=query).json()
        self.assertIn("重检", history[-1]["note"])
        self.assertEqual(len([t for t in history if "answer" in t]), 2)
        self.assertIn("本项", history[-2]["citations"])
        self.assertFalse(any("answer" in t for t in self.client.get(path, params={"rule_id": "other"}).json()))
        self.assertTrue(any("account_balance.xlsx" in t.get("note", "") for t in history))

        def change_while_answering(*args):
            self.upload(self.client.get(root).json(), "vat_declaration", book("vat_declaration"))
            return {"answer": "不可保存的旧结果", "citations": ["本项"]}, "test"

        with (
            patch(
                "webapp.knowledge_evidence.acceptance_gate",
                return_value={"passed": True, "model_fingerprints": [fingerprint]},
            ),
            patch("webapp.knowledge.ai_config", return_value=("https://example.org", "test", "")),
            patch("webapp.knowledge._chat_json", side_effect=change_while_answering),
        ):
            self.assertEqual(self.client.post(path, json=body).status_code, 409)
        self.assertNotIn("不可保存的旧结果", self.client.get(path, params=query).text)
        self.login("other")
        self.assertIn(self.client.get(path, params=query).status_code, (403, 404))
        self.assertIn(self.client.post(path, json=body).status_code, (403, 404))

    def test_taxpayer_scope_filters_checks_and_preserves_only_current_results(self):
        checks = self.client.get("/api/knowledge/checks?enterprise=true&taxpayer_type=general").json()
        by_code = {row["rule_code"]: row["rule_id"] for row in checks}
        self.assertNotIn("R-025", by_code)
        task = self.task()
        base = f"/api/enterprise/input-tasks/{task['id']}"

        def change_scope(revision, kind):
            fields = {key: task["task"][key] for key in ("company_name", "tax_no", "start_date", "end_date")}
            response = self.client.post(base + "/scope", json={
                **fields, "expected_revision": revision, "taxpayer_type": kind, "confirm": True,
            })
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def retrieve(revision, code):
            return self.client.post("/api/knowledge/retrieve", json={
                "rule_id": by_code[code], "task_id": task["id"], "expected_revision": revision,
            })

        general = change_scope(task["revision"], "general")
        for code in ("R-005", "R-009"):
            response = retrieve(general["revision"], code)
            self.assertEqual(response.status_code, 200, response.text)
            general["revision"] = response.json()["revision"]
            self.assertEqual(response.json()["bundle"]["task"]["taxpayer_type"], "general")
        small = change_scope(general["revision"], "small_scale")
        self.assertNotIn(by_code["R-005"], small["tax_checks"])
        self.assertTrue(small["tax_checks"][by_code["R-009"]]["stale"])
        self.assertEqual(retrieve(small["revision"], "R-005").status_code, 422)
        refused = self.client.post("/api/knowledge/check-runs", json={
            "task_id": task["id"], "expected_revision": small["revision"],
            "rule_ids": [by_code["R-005"]], "use_ai": True,
        })
        self.assertEqual(refused.status_code, 422, refused.text)
        rechecked = self.client.post(base + "/recheck", json={"expected_revision": small["revision"]})
        self.assertEqual(rechecked.status_code, 200, rechecked.text)
        self.assertEqual(rechecked.json()["changed_rule_ids"], [by_code["R-009"]])
        self.assertEqual(rechecked.json()["tax_checks"][by_code["R-009"]]["bundle"]["task"]["taxpayer_type"], "small_scale")

    def test_enterprise_catalog_excludes_policy_candidates_and_obsolete_calculations(self):
        from src import vat_reconciliation as vat
        self.client.get('/api/knowledge/checks').raise_for_status()
        with self.store.connect() as db:
            db.executemany("INSERT INTO TaxRule(rule_id,rule_code,name,tax_type,rule_type,outcome_text) "
                           "VALUES (?,?,?,'VAT','risk_screen','政策候选，尚无材料核对计算')",
                           [(f'candidate-{i}',f'candidate-{i}',f'政策候选第{i}条') for i in range(1209)])
            db.execute("INSERT INTO TaxRule(rule_id,rule_code,name,tax_type,rule_type,outcome_text,conversion_json) "
                       "VALUES ('obsolete','obsolete','旧计算','VAT','risk_screen','旧版','{}')")
        browse=self.client.get('/api/knowledge/checks').json()
        self.assertIn('candidate-0',{r['rule_id'] for r in browse})
        self.assertNotIn('obsolete',{r['rule_id'] for r in browse})
        response=self.client.get('/api/knowledge/checks?enterprise=true')
        self.assertEqual(response.status_code,200,response.text)
        catalog=response.json()
        self.assertEqual(len(catalog),31)
        self.assertEqual(sum(bool(r['computation_converted']) for r in catalog),30)
        self.assertIn(vat.RULE,{r['rule_id'] for r in catalog})
        self.assertFalse(any(r['rule_id'].startswith('candidate-') for r in catalog))
        self.assertTrue(all(r['review_status']=='candidate' for r in catalog))
        general=self.client.get('/api/knowledge/checks?enterprise=true&taxpayer_type=general').json()
        self.assertEqual(len(general),28)
        general_codes={r['rule_code'] for r in general}
        self.assertFalse({'R-025','R-026','R-027'}&general_codes)
        self.assertTrue({'R-002','R-019','R-028','R-029','R-030',vat.RULE}<=general_codes)
        small=self.client.get('/api/knowledge/checks?enterprise=true&taxpayer_type=small_scale').json()
        self.assertEqual(len(small),23)
        small_codes={r['rule_code'] for r in small}
        self.assertTrue({'R-001','R-025','R-026','R-027','R-030',vat.RULE}<=small_codes)
        self.assertFalse({'R-002','R-005','R-006','R-014','R-017','R-019','R-028','R-029'}&small_codes)
        self.assertEqual(self.client.get('/api/knowledge/checks?enterprise=true&taxpayer_type=bad').status_code,422)
        task=self.task()
        saved=self.client.post(f"/api/enterprise/input-tasks/{task['id']}/scope",json={
            'company_name':task['task']['company_name'],'tax_no':task['task']['tax_no'],
            'start_date':task['task']['start_date'],'end_date':task['task']['end_date'],
            'range_kind':task['range_kind'],'taxpayer_type':'small_scale',
            'expected_revision':task['revision'],'confirm':True})
        self.assertEqual(saved.status_code,200,saved.text)
        self.assertEqual(saved.json()['task']['taxpayer_type'],'small_scale')
        r002_id=next(r['rule_id'] for r in general if r['rule_code']=='R-002')
        with patch('webapp.knowledge_runs.ai_keys.apply',side_effect=lambda s,**_:s):
            blocked=self.client.post('/api/knowledge/check-runs',json={
                'task_id':task['id'],'expected_revision':saved.json()['revision'],
                'rule_ids':[r002_id],'region_code':'CN','use_ai':True})
        self.assertEqual(blocked.status_code,422,blocked.text)
        from tests.test_vat_reconciliation import invoices
        metrics_catalog={m['name']:m for m in self.client.get('/api/knowledge/business-metrics').json()}
        self.assertEqual(metrics_catalog['增值税.期初留抵税额']['source_kind'],'vat_declaration')
        self.assertEqual(metrics_catalog['小规模.起征点免税申报销售额']['source_kind'],'vat_declaration')
        self.assertEqual(metrics_catalog['小规模.开具专票不含税销售额']['source_kind'],'invoice_detail')
        wb = load_workbook(BytesIO(invoices([('OUT-SP','L1','50000','蓝字','正常')])))
        wb.active['K5'] = '票种'
        wb.active['K6'] = '增值税专用发票'
        raw = BytesIO()
        wb.save(raw)
        wb.close()
        inv_task=self.upload(self.task(),'invoice_detail',raw.getvalue())
        recs=inv_task['processing']['records']
        vat_row_id=next(r['id'] for r in recs if r['material_type']=='vat_declaration' and r['item_key']=='1')
        bound_dec=self.bind(inv_task,'增值税.期初留抵税额',[vat_row_id],'declared_value')
        self.assertIn('增值税.期初留抵税额',bound_dec['task']['metric_bindings'])
        out_inv_id=next(r['id'] for r in recs if r['material_type']=='invoice_detail')
        bound_inv=self.bind(bound_dec,'小规模.开具专票不含税销售额',[out_inv_id],'amount_excluding_tax')
        self.assertIn('小规模.开具专票不含税销售额',bound_inv['task']['metric_bindings'])

    def test_uploaded_sources_compute_real_rule_without_fabricating_policy_approval(self):
        task=self.task()
        records=task['processing']['records']
        task=self.bind(task,'营业收入',[r['id'] for r in records if r['material_type']=='account_balance'],'current_credit')
        task=self.bind(task,'增值税.销售额',[r['id'] for r in records if r['material_type']=='vat_declaration' and r['item_key']=='1'],'declared_value')
        catalog=self.client.get('/api/knowledge/checks').json()
        self.assertEqual(sum(bool(r['computation_converted']) for r in catalog),30)
        rid=next(r['rule_id'] for r in catalog if r['rule_code']=='R-001')
        response=self.client.post('/api/knowledge/retrieve',json={'task_id':task['id'],'expected_revision':task['revision'],'rule_id':rid,'region_code':'CN-31'})
        self.assertEqual(response.status_code,200,response.text)
        result=response.json();check=result['bundle']['check']
        self.assertEqual(check['fact_evaluation'],'FALSE')
        self.assertEqual(check['evaluation'],'UNKNOWN')
        self.assertNotIn('rule_logic_pending',{g['code'] for g in result['bundle']['gaps']})
        self.assertEqual({f['name']:f['value'] for f in result['bundle']['facts'] if not f['is_calculation']},{'营业收入':'980000.00','增值税.销售额':'1000000.00'})
        self.assertIn('rule_unapproved',{g['code'] for g in result['bundle']['gaps']})
        report=self.client.post('/api/enterprise/input-tasks/'+task['id']+'/reports',json={'expected_revision':result['revision']})
        self.assertEqual(report.status_code,200,report.text)
        url='/api/enterprise/input-tasks/'+task['id']+'/reports/'+str(report.json()['version'])
        html=self.client.get(url).text
        assessment = result['bundle']['assessment']
        self.assertEqual(assessment['fact_state'], 'within_tolerance')
        self.assertFalse(assessment['basis_confirmed'])
        self.assertIn('存在差异，未超过筛查阈值', html)
        self.assertNotIn('核对两侧数值一致', html)
        self.assertIn('税务风险待复核', html)
        self.assertIn('政策适用性', html)
        self.assertIn('筛查规则与条款的对应关系仍需正式审核',html)
        self.assertNotIn('TaxRule',html)
        self.assertNotIn('布尔数值',html)
        self.assertNotIn('子条件1计算',html)
        self.assertNotIn('rule_period',html)
        self.assertNotIn('核对条件',html)
        self.assertNotIn(rid,html)
        self.assertIn('980000.00',html)
        self.assertIn('1000000.00',html)
        frozen=self.client.get(url+'?format=json').json()['checks'][rid]['bundle']
        self.assertEqual(frozen['check']['fact_evaluation'],'FALSE')
        self.assertIn('rule_unapproved',{g['code'] for g in frozen['gaps']})
        self.assertTrue(any(f['is_calculation'] for f in frozen['facts']))
        self.login('other');self.assertEqual(self.client.get(url).status_code,404)

    def test_forged_values_foreign_rows_and_stale_revision_are_rejected(self):
        task=self.task();url='/api/enterprise/input-tasks/'+task['id']+'/metric-bindings'
        body={'expected_revision':task['revision'],'name':'营业收入','record_ids':['foreign'],'field':'current_credit','basis':'确认口径'}
        self.assertEqual(self.client.post(url,json=body).status_code,422)
        self.assertEqual(self.client.post(url,json={**body,'value':'999'}).status_code,422)
        self.assertEqual(self.client.post(url,json={**body,'expected_revision':task['revision']-1}).status_code,409)
        self.login('other');self.assertEqual(self.client.post(url,json=body).status_code,404)

    def test_converted_rule_and_vat_share_frozen_report_and_selective_recheck(self):
        from tests.test_vat_reconciliation import invoices
        from src import vat_reconciliation as vat
        task=self.upload(self.task(),'invoice_detail',invoices([('COMBINED','L1','1000000','蓝字','正常')]))
        records=task['processing']['records']
        task=self.bind(task,'营业收入',[r['id'] for r in records if r['material_type']=='account_balance'],'current_credit')
        task=self.bind(task,'增值税.销售额',[r['id'] for r in records if r['material_type']=='vat_declaration' and r['item_key']=='1'],'declared_value')
        base='/api/enterprise/input-tasks/'+task['id']
        def review(current):
            row=next(r for r in current['processing']['records'] if r['material_type']=='vat_declaration' and r['item_key']=='1')
            r=self.client.post(base+'/vat-review',json={'expected_revision':current['revision'],'mapping_record_id':row['id'],
                'form_revision':'DEMO-2026-A','taxpayer_category':'合成一般纳税人','comparable':True,'basis':'合成同主体同期不含税口径'})
            self.assertEqual(r.status_code,200,r.text)
            return self.client.get(base).json()
        task=review(task)
        rid=next(r['rule_id'] for r in self.client.get('/api/knowledge/checks').json() if r['rule_code']=='R-001')
        for rule in [rid,vat.RULE]:
            response=self.client.post('/api/knowledge/retrieve',json={'task_id':task['id'],'expected_revision':task['revision'],
                                                                  'rule_id':rule,'region_code':'CN-31'})
            self.assertEqual(response.status_code,200,response.text)
            task=self.client.get(base).json()
        self.assertEqual(task['tax_checks'][rid]['bundle']['check']['fact_evaluation'],'FALSE')
        self.assertEqual(Decimal(task['tax_checks'][vat.RULE]['bundle']['fact_assessment']['amount']),Decimal(0))
        report=self.client.post(base+'/reports',json={'expected_revision':task['revision']})
        self.assertEqual(report.status_code,200,report.text)
        url=base+'/reports/'+str(report.json()['version']);frozen=self.client.get(url+'?format=html').content
        self.assertEqual(len(self.client.get(url+'?format=json').json()['checks']),2)
        task=self.upload(task,'invoice_detail',invoices([('SUPPLEMENT','L1','10000','蓝字','正常')]))
        task=review(task)
        with patch('webapp.knowledge._chat_json') as ai:
            response=self.client.post(base+'/recheck',json={'expected_revision':task['revision']})
        ai.assert_not_called();self.assertEqual(response.status_code,200,response.text)
        result=response.json()
        self.assertEqual(result['changed_rule_ids'],[vat.RULE]);self.assertEqual(result['reused_rule_ids'],[rid])
        self.assertEqual(Decimal(result['tax_checks'][vat.RULE]['bundle']['fact_assessment']['amount']),Decimal('10000'))
        self.assertEqual(self.client.get(url+'?format=html').content,frozen)

    def test_binding_does_not_bypass_identity_missing_values_or_duplicate_versions(self):
        task=self.task();rows=[r for r in task['processing']['records'] if r['material_type']=='account_balance']
        task=self.bind(task,'营业收入',[r['id'] for r in rows],'current_credit')
        definition=conversion.compile_rule(RULES['R-001'])['bases']['营业收入']
        self.assertEqual(rule_bindings.resolve(definition,task['processing'],task['task'])['state'],'known')
        for issue in [{'code':'identity_unverified','source_file_id':rows[0]['source_file_id'],'message':'身份未核实'},
                      {'code':'duplicate_period','source_file_id':rows[0]['source_file_id'],'message':'两个冲突来源'}]:
            processing=deepcopy(task['processing']);processing['issues'].append(issue)
            self.assertEqual(rule_bindings.resolve(definition,processing,task['task'])['state'],'unknown')
        processing=deepcopy(task['processing']);processing['records'][0]['current_credit']='999'
        self.assertEqual(rule_bindings.resolve(definition,processing,task['task'])['state'],'unknown')

    def test_extra_metric_source_is_server_authorized_and_bound_to_company_period(self):
        task=self.task();url='/api/enterprise/input-tasks/'+task['id']+'/audit-metrics'
        self.assertEqual(self.client.post(url,json={'expected_revision':task['revision'],'audit_id':'absent'}).status_code,404)
        group=read_cases()[0];dataset=dataset_for(RULES['R-001'],group['baseline']);dataset.company.taxpayer_id=TAX
        entry={'id':'saved','org_id':'alpha','client_id':task['task']['company_id'],'dataset':dataset}
        with self.assertRaisesRegex(ValueError,'完整检查期间'):rule_bindings.audit_records(entry,task['task'])
        dataset.company.period='2026年1月'
        rows=rule_bindings.audit_records(entry,task['task']);self.assertTrue(rows)
        self.store.save_audit('saved',self.user,task['task']['company_id'],dataset,
                              engine.run([RULES['R-001']],dataset),{},'2026-10-16T00:00:00Z')
        result=self.client.post(url,json={'expected_revision':task['revision'],'audit_id':'saved'})
        self.assertEqual(result.status_code,200,result.text)
        linked=result.json()
        self.assertTrue(any(r['material_type']=='business_metric' for r in linked['processing']['records']))
        definition=conversion.compile_rule(RULES['R-001'])['bases']['营业收入']
        self.assertEqual(rule_bindings.resolve(definition,linked['processing'],linked['task'])['state'],'known')
        changed=deepcopy(linked['processing']);changed['records'][0]['current_credit']='100'
        self.assertEqual(rule_bindings.resolve(definition,changed,linked['task'])['state'],'unknown')

    def test_missing_account_codes_and_conflicting_sources_are_not_silently_summed(self):
        task=self.task();records=[r for r in task['processing']['records'] if r['material_type']=='account_balance']
        response=self.client.post('/api/enterprise/input-tasks/'+task['id']+'/metric-bindings',json={
            'expected_revision':task['revision'],'name':'营业收入','record_ids':[records[0]['id']],
            'field':'current_credit','aggregation':'sum','basis':'确认口径'})
        self.assertEqual(response.status_code,422)
        task=self.bind(task,'营业收入',[r['id'] for r in records],'current_credit')
        definition=conversion.compile_rule(RULES['R-001'])['bases']['营业收入']
        processing=deepcopy(task['processing']);processing['records'].append({'material_type':'business_metric','metric_name':'营业收入','value':'1'})
        self.assertEqual(rule_bindings.resolve(definition,processing,task['task'])['state'],'unknown')

    def test_corpus_import_requires_platform_role_and_current_manifest(self):
        result=self.client.get('/api/knowledge/corpus/status')
        self.assertEqual(result.status_code,200)
        self.assertEqual(self.client.post('/api/knowledge/corpus/import',json={'manifest_sha256':result.json()['manifest_sha256']}).status_code,403)
        user=self.store.create_user('platform','Rule-conversion-2026!','platform','platform_admin','platform')
        self.client.cookies.clear();self.client.cookies.set(module.COOKIE_NAME,self.store.authenticate(user['username'],'Rule-conversion-2026!')[1])
        self.assertEqual(self.client.post('/api/knowledge/corpus/import',json={'manifest_sha256':'0'*64}).status_code,409)


if __name__=='__main__':unittest.main()
