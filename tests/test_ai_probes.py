"""Single-key transport, monetary semantics, permissions and secret boundaries."""
from dataclasses import replace
from contextlib import closing
from datetime import UTC, datetime
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import httpx2 as httpx

from fastapi.testclient import TestClient
from src.ai_transport import _key_failures, _key_identity
from src.settings import AISettings
from src import ai_reasoning, ai_providers, ai_stream
from src.ai_transport import chat_content, chat_request
from webapp import app as module, ai_probes, ai_keys
from webapp.login_guard import RateLimiter
from webapp.storage import Store

SECRET = 'synthetic-probe-secret'
SETTINGS = AISettings(enabled=False, api_key=SECRET, backup_api_keys=('synthetic-backup',))
BALANCE = {'is_available': True, 'balance_infos': [
    {'currency':'CNY','total_balance':'12.30','granted_balance':'2.30','topped_up_balance':'10.00'},
    {'currency':'USD','total_balance':'1.00','granted_balance':'0.00','topped_up_balance':'1.00'}]}


class FakeUpstream(BaseHTTPRequestHandler):
    response = {}
    status = 200
    calls = []

    def log_message(self, *_):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.respond(payload)

    def do_GET(self):
        self.respond(None)

    def respond(self, payload):
        type(self).calls.append((self.path, self.headers.get('Authorization'), payload))
        self.send_response(self.status)
        self.send_header('Content-Type', 'application/json')
        if self.status == 302:
            self.send_header('Location', '/must-not-follow')
        self.end_headers()
        self.wfile.write(json.dumps(self.response).encode())


class ProbeTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), FakeUpstream)
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()
        cls.settings = replace(SETTINGS, enabled=True, backup_api_keys=(),
                               base_url=f'http://127.0.0.1:{cls.server.server_port}/v1')

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.thread.join(); cls.server.server_close()

    def setUp(self):
        FakeUpstream.status=200; FakeUpstream.calls=[]; FakeUpstream.response={}

    def test_exact_key_one_request_ignores_and_preserves_production_cooldown(self):
        FakeUpstream.response={'choices':[{'finish_reason':'stop','message':{'content':'{"probe":"ok"}'}}]}
        key=_key_identity(self.settings.base_url, SECRET)
        old=_key_failures.copy(); _key_failures[key]=(float('inf'),401)
        try:
            result=ai_probes.run(self.settings,'health')
            self.assertEqual(result['status'],'ok')
            self.assertEqual(_key_failures[key],(float('inf'),401))
            self.assertEqual(len(FakeUpstream.calls),1)
            path,auth,payload=FakeUpstream.calls[0]
            self.assertEqual(path,'/v1/chat/completions'); self.assertEqual(auth,'Bearer '+SECRET)
            self.assertEqual(payload['max_tokens'],64); self.assertIn('response_format',payload)
            self.assertNotIn(SECRET,json.dumps(result))
        finally:
            _key_failures.clear(); _key_failures.update(old)

    def test_models_real_http_deduplicates_and_only_uses_selected_key(self):
        FakeUpstream.response={'data':[{'id':'z/model','extra':SECRET},{'id':'a-model'},{'id':'a-model'}]}
        self.assertEqual(ai_probes.models(self.settings),['a-model','z/model'])
        self.assertEqual(FakeUpstream.calls, [('/v1/models','Bearer '+SECRET,None)])
        FakeUpstream.response={'data':[]}
        self.assertEqual(ai_probes.models(self.settings),[])
        for data in [{'data':{}},{'data':[{'id':'bad\nmodel'}]},{'data':[{'id':SECRET}]},
                     {'data':[{'id':None}]},{'data':[{'id':'x'*201}]},{'data':[{}]},
                     {'data':[{'id':'model'}]*2001}]:
            FakeUpstream.response=data
            with self.assertRaises(ai_probes.TransportError) as failed: ai_probes.models(self.settings)
            self.assertEqual(failed.exception.kind,'schema')
        FakeUpstream.status=302; FakeUpstream.response={'error':SECRET}; FakeUpstream.calls=[]
        with self.assertRaises(ai_probes.TransportError) as failed: ai_probes.models(self.settings)
        self.assertEqual(failed.exception.status,302); self.assertEqual(len(FakeUpstream.calls),1)

    def test_models_response_size_is_bounded(self):
        FakeUpstream.response={'data':[], 'large':'x'*(2*1024*1024)}
        with self.assertRaises(ai_probes.TransportError) as failed: ai_probes.models(self.settings)
        self.assertEqual(failed.exception.kind,'oversized')

    def test_reasoning_capabilities_distinguish_levels_toggle_unknown_and_mandatory(self):
        data={'data':[
            {'id':'deep','effort':{'supported_levels':['low','high','max']}},
            {'id':'mandatory','reasoning':{'supported_efforts':['medium','high'],'mandatory':True}},
            {'id':'toggle','reasoning':{}},
            {'id':'plain','supported_parameters':['temperature']},
            {'id':'unknown'}, {'id':'unlisted','supported_parameters':['reasoning_effort']},
            {'id':'bad','reasoning':{'supported_efforts':['invented']}},
            {'id':'bad-bool','reasoning':{'mandatory':'false','supported_efforts':['high']}},
            {'id':'duplicate','effort':{'supported_levels':['high']}}, {'id':'duplicate'},
            {'id':'all-levels','reasoning':{'supported_efforts':None}}]}
        FakeUpstream.response=data
        caps=ai_probes.models(self.settings,with_capabilities=True)['capabilities']
        self.assertEqual(caps['deep']['levels'],['low','high','max']); self.assertEqual(caps['deep']['protocol'],'deepseek')
        self.assertFalse(caps['mandatory']['can_disable']); self.assertEqual(caps['mandatory']['protocol'],'openrouter')
        self.assertEqual(caps['toggle']['state'],'toggle'); self.assertEqual(caps['toggle']['levels'],[])
        self.assertEqual(caps['plain']['state'],'unsupported')
        for model in ['unknown','unlisted','bad','bad-bool','duplicate']:
            self.assertEqual(caps[model]['state'],'unknown',model)
        self.assertEqual(caps['all-levels']['levels'],list(ai_reasoning.EFFORTS))

    def test_model_context_limits_are_retained_without_guessing_or_accepting_booleans(self):
        FakeUpstream.response={'data':[
            {'id':'large','context_window':1048576,'max_output_tokens':393216},
            {'id':'small','context_length':32000},
            {'id':'invalid','context_window':True,'max_output_tokens':'1000000'},
            {'id':'duplicate','context_window':1048576},{'id':'duplicate','context_window':4096}]}
        caps=ai_probes.models(self.settings,with_capabilities=True)['capabilities']
        self.assertEqual(caps['large']['context_window'],1048576)
        self.assertEqual(caps['large']['max_output_tokens'],393216)
        self.assertEqual(caps['small']['context_window'],32000)
        self.assertNotIn('context_window',caps['invalid'])
        self.assertNotIn('context_window',caps['duplicate'])
        from webapp import ai_keys
        with patch.object(ai_keys,'STORE_PROVIDER',return_value=None):
            unknown=ai_keys.context_budget(self.settings)
        self.assertIsNone(unknown['context_window'])
        self.assertEqual(unknown['capacity_source'],'conservative_fallback')

    def test_analysis_output_limit_matches_reserved_capacity_and_cache_usage_is_reported(self):
        from webapp import knowledge
        from src.ai_transport import USAGE_OBSERVER
        FakeUpstream.response={'choices':[{'finish_reason':'stop','message':{'content':'{"probe":"ok"}'}}],
            'usage':{'prompt_tokens':10000,'completion_tokens':300,'total_tokens':10300,
                     'prompt_cache_hit_tokens':9000,'prompt_cache_miss_tokens':1000}}
        observations=[]
        selected=knowledge.SELECTED_SETTINGS.set(replace(self.settings,max_tokens=8192))
        observed=USAGE_OBSERVER.set(observations.append)
        try:
            answer,_=knowledge._chat_json('return JSON',{'synthetic':True},'failed')
        finally:
            knowledge.SELECTED_SETTINGS.reset(selected)
            USAGE_OBSERVER.reset(observed)
        self.assertEqual(answer,{'probe':'ok'})
        self.assertEqual(FakeUpstream.calls[-1][2]['max_tokens'],8192)
        self.assertEqual(observations[0]['usage']['prompt_tokens'],10000)
        self.assertEqual(observations[0]['usage']['prompt_cache_hit_tokens'],9000)

    def test_real_reasoning_business_and_probe_payloads_are_provider_specific(self):
        FakeUpstream.response={'choices':[{'finish_reason':'stop','message':{'content':'{"probe":"ok"}'}}]}
        for protocol,effort,expected in [
            ('deepseek','max',{'thinking':{'type':'enabled'},'reasoning_effort':'max'}),
            ('deepseek','none',{'thinking':{'type':'disabled'}}),
            ('deepseek','enabled',{'thinking':{'type':'enabled'}}),
            ('openrouter','high',{'reasoning':{'effort':'high'}}),
            ('openrouter','none',{'reasoning':{'effort':'none'}}),
            ('openrouter','enabled',{'reasoning':{'enabled':True}}),('','default',{})]:
            with self.subTest(protocol=protocol,effort=effort):
                configured=replace(self.settings,reasoning_effort=effort,reasoning_protocol=protocol)
                self.assertEqual(chat_content(configured,[{'role':'user','content':'synthetic'}],5),'{"probe":"ok"}')
                payload=FakeUpstream.calls[-1][2]
                self.assertEqual({key:payload[key] for key in ['thinking','reasoning','reasoning_effort'] if key in payload},expected)
                self.assertEqual(ai_probes.run(configured,'health')['status'],'ok')
                payload=FakeUpstream.calls[-1][2]
                self.assertEqual({key:payload[key] for key in ['thinking','reasoning','reasoning_effort'] if key in payload},expected)
                self.assertEqual(payload['max_tokens'],64 if effort in ('default','none') else configured.max_tokens)

    def test_http_failure_classification_no_failover_no_redirect_no_secret_echo(self):
        for code,expected in [(401,'invalid_key'),(402,'insufficient_balance'),(403,'forbidden'),
                              (404,'not_found'),(429,'rate_limited'),(500,'upstream_error'),(302,'http_error')]:
            with self.subTest(code=code):
                FakeUpstream.status=code; FakeUpstream.response={'error':SECRET}; FakeUpstream.calls=[]
                result=ai_probes.run(replace(self.settings,backup_api_keys=('other-secret',)),'health')
                self.assertEqual(result['status'],expected); self.assertEqual(result['http_status'],code)
                self.assertEqual(len(FakeUpstream.calls),1); self.assertNotIn(SECRET,json.dumps(result))

    def test_health_rejects_invalid_json_empty_truncated_or_wrong_probe(self):
        for content,finish,expected in [('not-json','stop','schema'),('{"probe":"wrong"}','stop','schema'),
                                         ('','stop','empty'),('{"probe":"ok"}','length','incomplete')]:
            FakeUpstream.response={'choices':[{'finish_reason':finish,'message':{'content':content}}]}
            self.assertEqual(ai_probes.run(self.settings,'health')['status'],expected)

    def test_deepseek_account_currencies_and_zero_are_preserved(self):
        FakeUpstream.response=BALANCE
        result=ai_probes.run(self.settings,'balance','deepseek')
        self.assertEqual(result['status'],'ok'); self.assertEqual(result['scope'],'account')
        self.assertEqual([b['currency'] for b in result['balances']],['CNY','USD'])
        self.assertEqual(result['balances'][0]['total'],'12.30')
        self.assertEqual(FakeUpstream.calls[0][0],'/user/balance')
        FakeUpstream.response={'is_available':False,'balance_infos':[
            {**BALANCE['balance_infos'][0],'total_balance':'0.00'}]}
        result=ai_probes.run(self.settings,'balance','deepseek')
        self.assertEqual(result['status'],'ok'); self.assertFalse(result['available'])
        self.assertEqual(result['balances'][0]['total'],'0.00')

    def test_openrouter_key_limit_is_not_account_balance(self):
        for remaining in [None,0,7.5]:
            FakeUpstream.response={'data':{'limit_remaining':remaining,'usage':2.5,'label':SECRET}}
            result=ai_probes.run(self.settings,'balance','openrouter')
            self.assertEqual(result['status'],'ok'); self.assertEqual(result['scope'],'key_limit')
            self.assertEqual(result['balances'][0]['total'],None if remaining is None else str(remaining))
            self.assertNotIn(SECRET,json.dumps(result))

    def test_compatible_balance_and_unsupported_never_become_zero(self):
        FakeUpstream.response={'total_available':'3.45','secret':SECRET}
        result=ai_probes.run(self.settings,'balance','credit_grants')
        self.assertEqual(result['balances'][0],{'currency':'USD','total':'3.45'})
        self.assertEqual(FakeUpstream.calls[0][0],'/v1/dashboard/billing/credit_grants')
        FakeUpstream.calls=[]
        result=ai_probes.run(self.settings,'balance')
        self.assertEqual(result['status'],'unsupported'); self.assertNotIn('balances',result)
        self.assertEqual(FakeUpstream.calls,[])
        for amount in ['NaN','Infinity',True,'1e999999999','1e-999999999',None,'bad']:
            FakeUpstream.response={'total_available':amount}
            result=ai_probes.run(self.settings,'balance','credit_grants')
            self.assertEqual(result['status'],'schema'); self.assertNotIn('balances',result)

    def test_auto_protocol_requires_exact_official_address(self):
        for url,expected in [('https://api.deepseek.com/v1','deepseek'),
                             ('https://openrouter.ai/api/v1','openrouter'),
                             ('https://vendor.dashscope.aliyuncs.com/compatible-mode/v1','aliyun'),
                             ('https://vendor.cn-shanghai.maas.aliyuncs.com/compatible-mode/v1','aliyun'),
                             ('https://vendor.dashscope.aliyuncs.com.example/compatible-mode/v1','unsupported'),
                             ('https://api.deepseek.com.attacker.test','unsupported'),
                             ('https://api.deepseek.com/custom','unsupported')]:
            self.assertEqual(ai_probes.balance_protocol(replace(SETTINGS,base_url=url)),expected)

    def test_kimi_uses_official_balance_endpoint_and_keeps_cash_debt(self):
        kimi = replace(SETTINGS, base_url='https://api.moonshot.cn/v1/')
        payload = {'code': 0, 'status': True, 'data': {
            'available_balance': 0, 'voucher_balance': 0, 'cash_balance': -3.125}}
        with patch.object(ai_probes, '_http_json', return_value=payload) as upstream:
            result = ai_probes.run(kimi, 'balance')
            self.assertEqual(result['protocol'], 'moonshot')
            self.assertEqual(result['scope'], 'account')
            self.assertFalse(result['available'])
            self.assertEqual(result['balances'], [{'currency': 'CNY', 'total': '0', 'voucher': '0', 'cash': '-3.125'}])
            upstream.assert_called_once_with('https://api.moonshot.cn/v1/users/me/balance', SECRET)
            upstream.reset_mock()
            for url in ('https://api.moonshot.cn.example/v1', 'http://api.moonshot.cn/v1',
                        'https://api.moonshot.cn:8443/v1', 'https://api.moonshot.cn/v1?target=another'):
                outcome = ai_probes.run(replace(kimi, base_url=url), 'balance', 'kimi')
                self.assertEqual(outcome['status'], 'unsupported')
                self.assertNotIn('balances', outcome)
            upstream.assert_not_called()
            payload['code'] = 1
            self.assertEqual(ai_probes.run(kimi, 'balance')['status'], 'schema')

    def test_kimi_health_and_business_calls_omit_fixed_temperature(self):
        target = replace(SETTINGS, base_url='https://api.moonshot.cn/v1', model='kimi-k3.1-pro')
        with (patch.object(ai_probes, '_content', return_value='{"probe":"ok"}') as health,
              patch('src.ai_transport._content', return_value='{}') as business):
            self.assertEqual(ai_probes.run(target, 'health')['status'], 'ok')
            self.assertEqual(chat_content(target, [], 5, temperature=0.3, max_tokens=2048), '{}')
        for call, limit in [(health, 1024), (business, 2048)]:
            payload = json.loads(call.call_args.args[1].data)
            self.assertEqual(payload['max_completion_tokens'], limit)
            self.assertNotIn('temperature', payload)
            self.assertNotIn('max_tokens', payload)
            self.assertNotIn('thinking', payload)
        mirrored = replace(target, base_url='https://gateway.example/v1')
        payload = chat_request(mirrored, [], temperature=0.3, max_tokens=2048)
        self.assertEqual(payload['temperature'], 0.3)
        self.assertEqual(payload['max_tokens'], 2048)

    def test_new_providers_detect_official_base_and_normalize_original_currency(self):
        cases = [
            ('https://api.moonshot.ai/v1', '/users/me/balance', {'code': 0, 'status': True, 'data': {
                'available_balance': '10.80', 'voucher_balance': '2.50', 'cash_balance': '8.30'}},
             {'currency': 'USD', 'total': '10.80', 'voucher': '2.50', 'cash': '8.30'}),
            ('https://api.stepfun.com/v1', '/accounts', {'object': 'account', 'balance': '12.70', 'email': SECRET},
             {'currency': 'CNY', 'total': '12.70'}),
            ('https://api.stepfun.ai/v1', '/accounts', {'object': 'account', 'balance': '0'},
             {'currency': 'USD', 'total': '0'}),
            ('https://api.novita.ai/openai/v1', 'https://api.novita.ai/openapi/v1/billing/balance/detail',
             {'availableBalance': '100001', 'cashBalance': '80000'},
             {'currency': 'USD', 'total': '10.0001', 'cash': '8.0000'}),
            ('https://api.302.ai/v1', 'https://api.302.ai/dashboard/balance', {'data': {'balance': '1.01'}},
             {'currency': 'PTC', 'total': '1.01'}),
            ('https://anyrouter.dev/v1', 'https://anyrouter.dev/api/v1/credits', {'currency': 'usd', 'balance': '1.012345'},
             {'currency': 'USD', 'total': '1.012345'}),
        ]
        for base, endpoint, upstream, expected in cases:
            with self.subTest(base=base), patch.object(ai_probes, '_http_json', return_value=upstream) as http:
                result = ai_probes.run(replace(SETTINGS, base_url=base + '/'), 'balance')
                self.assertEqual(result['balances'], [expected])
                self.assertNotIn(SECRET, json.dumps(result))
                http.assert_called_once_with(base + endpoint if endpoint.startswith('/') else endpoint, SECRET)

        with patch.object(ai_probes, '_http_json') as http:
            for url in ('https://api.siliconflow.cn/v1', 'https://api.siliconflow.com/v1',
                        'https://api.302.ai.attacker.test/v1', 'https://api.stepfun.com/step_plan',
                        'https://anyrouter.dev/api/v2', 'https://api.moonshot.ai/v1?debug=1'):
                result = ai_probes.run(replace(SETTINGS, base_url=url), 'balance')
                self.assertEqual(result['status'], 'unsupported', url)
            http.assert_not_called()

    def test_account_billing_uses_only_provider_credentials_and_converts_amounts(self):
        cases = [
            ('openrouter', ('management-key',), 'https://openrouter.ai/api/v1/credits',
             {'data': {'total_credits': '90.25', 'total_usage': '31.75'}},
             {'currency': 'USD', 'total': '58.50', 'usage': '31.75'}),
            ('xai', ('management-key', 'team/sample'),
             'https://management-api.x.ai/v1/billing/teams/team%2Fsample/prepaid/balance',
             {'total': {'val': '1825'}, 'changes': [{'ignored': SECRET}]}, {'currency': 'USD', 'total': '18.25'}),
            ('aihubmix', ('management-key',), 'https://aihubmix.com/api/user/self', {'success': True, 'data': {
                'quota': 125000, 'used_quota': 625000, 'email': SECRET}},
             {'currency': 'USD', 'total': '0.25', 'usage': '1.25'}),
        ]
        for provider, credentials, target, upstream, expected in cases:
            with (self.subTest(provider=provider), patch.object(ai_probes, '_billing_credentials', return_value=credentials),
                  patch.object(ai_probes, '_http_json', return_value=upstream) as http):
                result = ai_probes.run(None, 'balance', billing_provider=provider)
                self.assertEqual(result['balances'], [expected])
                self.assertNotIn(SECRET, json.dumps(result))
                http.assert_called_once_with(target, 'management-key')

        with patch.object(ai_probes, '_http_json') as http:
            for url in ('https://api.x.ai/v1', 'https://aihubmix.com/v1'):
                result = ai_probes.run(replace(SETTINGS, base_url=url), 'balance')
                self.assertEqual(result['status'], 'billing_separate', url)
            http.assert_not_called()

    def test_aliyun_billing_signs_fixed_endpoint_and_limits_returned_data(self):
        balance = {'Success': True, 'Code': '200', 'Data': {
            'AvailableAmount': '112.30', 'AvailableCashAmount': '-3.00', 'Currency': 'CNY',
            'private_field': SECRET}}
        url = urlsplit(ai_probes.ALIYUN_BILLING_URL)
        with (patch.object(ai_probes, '_billing_credentials', return_value=('test+id', 'synthetic-signing-secret')),
              patch.object(ai_probes, '_request_json', return_value=balance) as upstream,
              patch.object(ai_probes, 'datetime') as clock, patch.object(ai_probes, 'uuid4') as uuid):
            clock.now.return_value = datetime(2026, 12, 5, 1, 2, 3, tzinfo=UTC)
            uuid.return_value.hex = 'fixednonce'
            result = ai_probes.run(None, 'balance', billing_provider='aliyun')
            self.assertEqual(result['scope'], 'cloud_account')
            self.assertEqual(result['balances'], [{'currency': 'CNY', 'total': '112.30', 'cash': '-3.00'}])
            self.assertNotIn(SECRET, json.dumps(result))
            request = upstream.call_args.args[0]
            target = urlsplit(request.full_url)
            self.assertEqual((target.scheme, target.hostname, target.path), (url.scheme, url.hostname, '/'))
            self.assertEqual(request.get_method(), 'GET')
            self.assertIsNone(request.get_header('Authorization'))
            fields = parse_qs(target.query)
            self.assertEqual(fields['Action'], ['QueryAccountBalance'])
            self.assertEqual(fields['AccessKeyId'], ['test+id'])
            self.assertEqual(fields['Signature'], ['NgALnQWNb/vRzHU9EUCBREtIvr0='])
            self.assertNotIn('synthetic-signing-secret', request.full_url)

    def test_aliyun_permission_and_missing_config_never_return_a_balance(self):
        FakeUpstream.status = 400
        FakeUpstream.response = {'Code': 'NoPermission', 'Message': SECRET}
        with (patch.object(ai_probes, 'ALIYUN_BILLING_URL', self.settings.base_url),
              patch.object(ai_probes, '_billing_credentials', return_value=('test-id', 'test-secret'))):
            result = ai_probes.run(None, 'balance', billing_provider='aliyun')
            self.assertEqual((result['status'], result['http_status']), ('forbidden', 400))
            self.assertNotIn('balances', result)
            self.assertNotIn(SECRET, json.dumps(result))
        self.assertEqual(len(FakeUpstream.calls), 1)
        self.assertIsNone(FakeUpstream.calls[0][1])
        with (patch.object(ai_probes, '_billing_credentials', return_value=('', 'test-secret')),
              patch.object(ai_probes, '_request_json') as upstream):
            self.assertEqual(ai_probes.run(None, 'balance', billing_provider='aliyun')['status'], 'billing_not_configured')
            upstream.assert_not_called()
    def test_presets_share_the_server_catalog_and_do_not_guess_models(self):
        data = ai_probes.catalog(SETTINGS, [])
        presets = {item['id']: item for item in data['providers']}
        self.assertTrue({'minimax', 'qianfan', 'tokenhub', 'hunyuan', 'spark'} <= presets.keys())
        for provider, item in presets.items():
            target = ai_probes.temporary(SETTINGS, provider, SECRET, 'selected-model')
            self.assertEqual(target.base_url, item['base_url'])
            self.assertEqual(target.model, 'selected-model')
            self.assertEqual(ai_probes.balance_protocol(target), item['balance_protocol'])
        for url in ['https://api.moonshot.cn/v1/', 'https://API.MOONSHOT.CN:443/v1']:
            self.assertEqual(ai_probes.balance_protocol(replace(SETTINGS, base_url=url)), 'moonshot')
        for url in ['http://api.moonshot.cn/v1', 'https://api.moonshot.cn:444/v1',
                    'https://api.moonshot.cn.attacker.test/v1', 'https://api.moonshot.cn/custom',
                    'https://api.moonshot.cn/v1?key=secret', 'https://user@api.moonshot.cn/v1']:
            self.assertEqual(ai_probes.balance_protocol(replace(SETTINGS, base_url=url)), 'unsupported')

    def test_moonshot_keeps_available_balance_and_negative_cash_separate(self):
        for available, cash in [('46.58893', '-3.00001'), ('0', '-10')]:
            FakeUpstream.calls = []
            FakeUpstream.response = {'code': 0, 'status': True, 'data': {
                'available_balance': available, 'voucher_balance': '46.58893', 'cash_balance': cash}}
            with patch.object(ai_probes, 'balance_protocol', return_value='moonshot'):
                result = ai_probes.run(self.settings, 'balance', 'moonshot')
            self.assertEqual(result['status'], 'ok')
            self.assertEqual(result['scope'], 'account')
            self.assertEqual(result['available'], available != '0')
            self.assertEqual(result['balances'][0], {
                'currency': 'CNY', 'total': available, 'cash': cash, 'voucher': '46.58893'})
            self.assertEqual(FakeUpstream.calls, [('/v1/users/me/balance', 'Bearer ' + SECRET, None)])

    def test_newapi_quota_is_never_assumed_to_be_money_or_tokens(self):
        for unlimited, total in [(False, '987655'), (False, '0'), (True, '0')]:
            FakeUpstream.calls = []
            FakeUpstream.response = {'code': True, 'data': {'unlimited_quota': unlimited,
                                     'total_available': total, 'total_used': 12345}}
            result = ai_probes.run(self.settings, 'balance', 'newapi')
            self.assertEqual(result['status'], 'ok')
            self.assertEqual(result['scope'], 'key_quota')
            self.assertEqual(result['balances'][0], {
                'currency': '额度单位', 'total': None if unlimited else total, 'usage': '12345'})
            self.assertEqual(FakeUpstream.calls, [('/api/usage/token/', 'Bearer ' + SECRET, None)])
        FakeUpstream.response['success'] = FakeUpstream.response.pop('code')
        target = replace(self.settings, base_url=self.settings.base_url.replace('/v1', '/proxy/v1'))
        self.assertEqual(ai_probes.run(target, 'balance', 'newapi')['status'], 'ok')
        self.assertEqual(FakeUpstream.calls[-1][0], '/proxy/api/usage/token/')

    def test_new_balance_schemas_reject_business_failure_and_invalid_amounts(self):
        for protocol, response in [
            ('moonshot', {'code': 1, 'status': False, 'data': {'available_balance': '999'}}),
            ('moonshot', {'code': False, 'status': True, 'data': {}}),
            ('moonshot', {'code': 0, 'status': True, 'data': {'available_balance': 'NaN'}}),
            ('newapi', {'code': False, 'message': SECRET, 'data': {'total_available': 999}}),
            ('newapi', []), ('newapi', None), ('newapi', {'code': True, 'success': False, 'data': {}}),
            ('newapi', {'code': True, 'data': {'unlimited_quota': 'false', 'total_available': 999, 'total_used': 1}}),
            ('newapi', {'code': True, 'data': {'unlimited_quota': True, 'total_available': True, 'total_used': 1}})]:
            FakeUpstream.response = response
            with patch.object(ai_probes, 'balance_protocol', return_value='moonshot'):
                result = ai_probes.run(self.settings, 'balance', protocol)
            self.assertEqual(result['status'], 'schema')
            self.assertNotIn('balances', result)
            self.assertNotIn(SECRET, json.dumps(result))

    def test_numeric_json_amounts_keep_decimal_precision(self):
        with patch.object(ai_probes, 'build_opener') as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"total_available":123456789.123456789012}'
            result = ai_probes.run(self.settings, 'balance', 'credit_grants')
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['balances'][0]['total'], '123456789.123456789012')

    def test_unsupported_retired_and_disabled_queries_make_no_upstream_request(self):
        for base, protocol, expected in [('https://api.siliconflow.cn/v1', 'auto', 'unsupported'),
                                         ('https://api.openai.com/v1', 'auto', 'unsupported'),
                                         ('https://api.moonshot.cn/v1', 'disabled', 'disabled')]:
            FakeUpstream.calls = []
            result = ai_probes.run(replace(self.settings, base_url=base), 'balance', protocol)
            self.assertEqual(result['status'], expected)
            self.assertNotIn('balances', result)
            self.assertEqual(FakeUpstream.calls, [])
            if 'siliconflow' in base:
                self.assertIn('2026-08-14', result['message'])


class DomesticProviderTests(unittest.TestCase):
    def target(self, provider, model=''):
        target = ai_probes.temporary(SETTINGS, provider, SECRET, model)
        return target if target.model else replace(target, model='synthetic-model')

    def test_domestic_credentials_and_reference_defaults_are_explicit(self):
        domestic = {key for key, item in ai_providers.PROVIDERS.items() if item['group'] == 'domestic'}
        self.assertEqual(domestic, {'deepseek', 'moonshot', 'dashscope', 'siliconflow', 'zhipu', 'volcengine',
                                   'minimax', 'qianfan', 'tokenhub', 'hunyuan', 'spark', 'stepfun',
                                    'ai302', 'anyrouter', 'aihubmix'})
        self.assertIn('APIPassword', ai_providers.PROVIDERS['spark']['key_hint'])
        self.assertIn('V2', ai_providers.PROVIDERS['qianfan']['key_hint'])
        self.assertIn('原平台', ai_providers.PROVIDERS['hunyuan']['name'])
        for provider in domestic:
            self.assertEqual(self.target(provider).problem(), '', provider)

    def test_sync_business_and_health_use_the_same_provider_wire_adapter(self):
        response = {'choices': [{'finish_reason': 'stop', 'message': {'content': '{"probe":"ok"}'}}]}
        for provider, item in ai_providers.PROVIDERS.items():
            if item['group'] != 'domestic':
                continue
            target = self.target(provider)
            with self.subTest(provider=provider):
                with patch('src.ai_transport.build_opener') as opener:
                    opener.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(response).encode()
                    self.assertEqual(chat_content(target, [{'role': 'user', 'content': 'Return JSON'}], 5), '{"probe":"ok"}')
                    request = opener.return_value.open.call_args.args[0]
                    business = json.loads(request.data)
                    self.assertEqual(request.full_url, target.base_url + '/chat/completions')
                    self.assertEqual(request.get_header('Authorization'), 'Bearer ' + SECRET)
                    opener.return_value.open.assert_called_once()
                with patch.object(ai_probes, 'build_opener') as opener:
                    opener.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(response).encode()
                    result = ai_probes.run(target, 'health')
                    self.assertEqual(result['status'], 'ok')
                    health = json.loads(opener.return_value.open.call_args.args[0].data)
                    for field in ('thinking', 'enable_thinking', 'reasoning_effort', 'reasoning_split', 'response_format'):
                        self.assertEqual(health.get(field), business.get(field), (provider, field))
                if provider == 'dashscope':
                    self.assertFalse(business['enable_thinking']); self.assertNotIn('thinking', business)
                if provider == 'siliconflow':
                    self.assertFalse(business['enable_thinking']); self.assertNotIn('thinking', business)
                if provider == 'moonshot':
                    self.assertEqual(business['thinking'], {'type': 'disabled'})
                    self.assertNotIn('temperature', business); self.assertNotIn('temperature', health)
                if provider == 'minimax':
                    self.assertTrue(business['reasoning_split'])
                    self.assertEqual(business['max_completion_tokens'], target.max_tokens)
                    self.assertNotIn('max_tokens', business); self.assertNotIn('temperature', business)
                    self.assertNotIn('response_format', business)
                    self.assertEqual(health['max_completion_tokens'], target.max_tokens)

    def test_exact_documented_models_offer_only_their_supported_reasoning_modes(self):
        cases = [('dashscope', 'qwen-plus', 'dashscope', [], True),
                 ('zhipu', 'glm-5.3', 'thinking', ['low', 'high', 'max'], False),
                 ('zhipu', 'glm-4.7', 'thinking', [], True),
                 ('moonshot', 'kimi-k3.1-pro', 'reasoning_effort', ['low', 'high', 'max'], False),
                 ('minimax', 'MiniMax-M3.1-Flash', 'minimax', ['low', 'medium', 'high', 'xhigh', 'max'], False)]
        for provider, model, protocol, levels, can_disable in cases:
            target = self.target(provider, model)
            info = ai_providers.documented_capability(target)
            self.assertEqual(info['protocol'], protocol); self.assertEqual(info['levels'], levels)
            self.assertEqual(info['can_disable'], can_disable)
            self.assertEqual(ai_reasoning.allowed(info, 'none'), can_disable)
            self.assertEqual(ai_providers.documented_capability(replace(target, model='unknown-model')), {})
            self.assertEqual(ai_providers.documented_capability(replace(target, base_url='https://proxy.example/v1')), {})
        mini = replace(self.target('minimax'), reasoning_effort='high', reasoning_protocol='minimax')
        self.assertEqual(ai_reasoning.parameters(mini), {'thinking': {'type': 'adaptive'}, 'reasoning_effort': 'high'})
        kimi = replace(self.target('moonshot', 'kimi-k3.1-pro'), reasoning_effort='low', reasoning_protocol='reasoning_effort')
        self.assertEqual(ai_reasoning.parameters(kimi), {'reasoning_effort': 'low'})

    def test_upstream_capabilities_keep_vendor_protocol_and_respect_denials(self):
        target = self.target('minimax')
        row = {'id': target.model, 'effort': {'supported_levels': ['low', 'high']}}
        info = ai_probes.model_capability(target, row)
        self.assertEqual(info['protocol'], 'minimax')
        self.assertEqual(info['levels'], ['low', 'high']); self.assertFalse(info['can_disable'])
        self.assertEqual(ai_probes.model_capability(target, {'reasoning': False})['state'], 'unsupported')
        with patch.object(ai_probes, '_http_json', return_value={'data': [{'id': 'glm-5.3'}]}):
            info = ai_probes.models(self.target('zhipu'), with_capabilities=True)['capabilities']['glm-5.3']
            self.assertEqual(info['source'], 'official_docs'); self.assertFalse(info['can_disable'])

    def test_official_aliases_and_workspace_addresses_never_change_the_key_destination(self):
        for base, provider in [('https://api.minimaxi.com/v1', 'minimax'),
                               ('https://workspace-123.cn-beijing.maas.aliyuncs.com/compatible-mode/v1', 'dashscope')]:
            self.assertEqual(ai_providers.identify(base), provider)
            target = replace(self.target(provider), base_url=base)
            self.assertEqual(target.base_url, base)
            self.assertEqual(ai_providers.documented_capability(target)['source'], 'official_docs')
        for base in ['https://fake.cn-beijing.maas.aliyuncs.com.attacker.test/compatible-mode/v1',
                     'https://nested.fake.cn-beijing.maas.aliyuncs.com/compatible-mode/v1']:
            self.assertIsNone(ai_providers.identify(base))
        custom = replace(self.target('minimax'), base_url='https://custom.example/v1', reasoning_effort='default')
        payload = chat_request(custom, [], temperature=0.2)
        self.assertEqual(payload['temperature'], 0.2); self.assertIn('max_tokens', payload)
        self.assertNotIn('reasoning_split', payload)

    def test_legacy_flags_and_small_spark_model_limits_are_not_misapplied(self):
        self.assertEqual(ai_reasoning.parameters(replace(self.target('qianfan'), reasoning_effort='', disable_thinking=True)), {})
        self.assertEqual(chat_request(self.target('spark', 'lite'), [])['max_tokens'], 4096)
        self.assertEqual(chat_request(self.target('spark'), [])['max_tokens'], 8192)

    def test_upstream_default_domestic_health_has_room_for_reasoning_without_retry(self):
        targets = [(self.target('tokenhub'), 8192), (self.target('qianfan'), 8192),
                   (replace(self.target('deepseek'), reasoning_effort='default', disable_thinking=False), 8192),
                   (self.target('dashscope'), 64)]
        for target, expected in targets:
            with patch.object(ai_probes, 'build_opener') as opener:
                opener.return_value.open.return_value.__enter__.return_value.read.return_value = (
                    b'{"choices":[{"finish_reason":"stop","message":{"content":"{\\"probe\\":\\"ok\\"}"}}]}')
                result = ai_probes.run(target, 'health')
                self.assertEqual(result['status'], 'ok')
                opener.return_value.open.assert_called_once()
                payload = json.loads(opener.return_value.open.call_args.args[0].data)
                self.assertEqual(payload['max_tokens'], expected)


class DomesticStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_sends_the_same_vendor_fields_and_never_exposes_reasoning(self):
        wire = (b'data: {"choices":[{"delta":{"reasoning_content":"private reasoning"}}]}\n\n'
                b'data: {"choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}]}\n\n'
                b'data: [DONE]\n\n')
        for provider in ('dashscope', 'siliconflow', 'moonshot', 'zhipu', 'minimax', 'spark'):
            target = ai_probes.temporary(SETTINGS, provider, SECRET, '')
            captured = []
            def handler(request):
                captured.append(json.loads(request.content))
                self.assertEqual(request.headers['authorization'], 'Bearer ' + SECRET)
                return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=wire)
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            with patch.object(ai_stream.httpx, 'AsyncClient', return_value=client):
                result = ''.join([part async for part in ai_stream.chat_stream(target, [], max_tokens=8192)])
            self.assertEqual(result, 'answer'); self.assertEqual(len(captured), 1)
            expected = chat_request(target, [], temperature=0.2, max_tokens=8192)
            expected['stream'] = True
            self.assertEqual(captured[0], expected)


class KeySchemaMigrationTests(unittest.TestCase):
    def test_existing_key_rows_are_preserved_and_migration_is_repeatable(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory=sqlite3.Row
            db.execute('''CREATE TABLE ai_service_keys(id TEXT PRIMARY KEY,name TEXT,base_url TEXT,
                       model TEXT,secret_value TEXT,disable_thinking INTEGER,revision TEXT,created_at TEXT)''')
            db.execute("INSERT INTO ai_service_keys VALUES ('old','legacy','https://example.test',"
                       "'legacy-model','encrypted-synthetic',0,'revision','2026-10-12')")
            ai_keys.migrate(db); ai_keys.migrate(db)
            row=dict(db.execute('SELECT * FROM ai_service_keys').fetchone())
            self.assertEqual(row['secret_value'],'encrypted-synthetic')
            self.assertEqual(row['revision'],'revision')
            self.assertEqual(row['usage'],'all'); self.assertEqual(row['balance_protocol'],'auto')
            self.assertEqual(row['api_protocol'], 'auto')
            self.assertEqual(row['json_mode'],1); self.assertEqual(row['vision'],1)
            self.assertEqual(row['disable_thinking'],0)
            self.assertEqual(row['reasoning_effort'],''); self.assertEqual(row['reasoning_protocol'],'')


class ProbeAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory(); self.old=module.store; self.old_limiter=module.ai_probe_limiter
        module.ai_probe_limiter=RateLimiter({'actor':(30,60),'target':(4,60)})
        self.env=patch.dict(os.environ,{'TAXPEARLS_NOTIFICATION_EMAIL_ENABLED':'0','TAXPEARLS_MATERIAL_QUEUE':'0',
                                       'TAXPEARLS_FIELD_KEY':base64.b64encode(os.urandom(32)).decode()})
        self.env.start()
        self.store=Store(Path(self.tmp.name)/'probe.db'); module.store=self.store
        self.password='Probe-testing-2026!'
        self.root=self.store.create_user('platform',self.password,'平台','platform_admin','platform')
        self.owner=self.store.create_user('owner',self.password,'机构','org_admin','alpha')
        self.settings=patch.object(module._environment_settings.AISettings,'from_env',return_value=SETTINGS)
        self.settings.start()
        self.client=TestClient(module.app); self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None,None,None); module.store=self.old; module.ai_probe_limiter=self.old_limiter
        self.settings.stop(); self.env.stop(); self.tmp.cleanup()

    def login(self,who):
        self.client.cookies.clear()
        self.client.cookies.set(module.COOKIE_NAME,self.store.authenticate(who['username'],self.password)[1])

    def test_cloud_balance_credentials_encrypt_preserve_rotate_clear_and_never_enter_model_settings(self):
        from webapp import ai_balances
        self.login(self.root)
        cloud = {'access_key_id': 'synthetic-cloud-id', 'access_key_secret': 'synthetic-cloud-secret'}
        body = {'name': '百炼', 'provider': 'dashscope', 'model': 'qwen-plus', 'api_key': SECRET,
                'usages': ['knowledge'], 'balance_credentials': cloud}
        created = self.client.post('/api/admin/ai-keys', json=body)
        self.assertEqual(created.status_code, 200, created.text)
        def saved():
            row = next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name'] == '百炼')
            self.assertNotIn(cloud['access_key_id'], json.dumps(row))
            self.assertNotIn(cloud['access_key_secret'], json.dumps(row))
            return row
        row = saved()
        self.assertTrue(row['balance_credentials_configured'])
        self.assertTrue(row['balance_credentials_required'])
        self.assertEqual(row['resolved_balance_protocol'], 'aliyun')
        self.assertEqual(row['balance_credentials_provider'], 'aliyun')
        raw = sqlite3.connect(self.store.path)
        try:
            sealed = raw.execute('SELECT balance_credentials FROM ai_service_keys').fetchone()[0]
            self.assertTrue(sealed.startswith('tp-field-v1:'))
            self.assertNotIn(cloud['access_key_secret'], sealed)
            with self.assertRaises(sqlite3.OperationalError):
                raw.execute("UPDATE ai_service_keys SET balance_credentials='plaintext'")
        finally:
            raw.close()
        effective = ai_keys.apply(SETTINGS, self.store, usage='knowledge')
        self.assertEqual(effective.api_key, SECRET)
        self.assertNotIn('cloud', repr(effective))
        reopened = Store(self.store.path)
        try:
            self.assertEqual(ai_keys.entries(SETTINGS, reopened)[-1]['balance_credentials'], {'provider': 'aliyun', **cloud})
        finally:
            reopened.close()
        result = {'scope':'account','balances':[{'currency':'CNY','total':'123.45'}], 'message':'账户可用额度'}
        with patch.object(ai_balances, 'query', return_value=result) as query:
            probe = self.client.post('/api/admin/ai-keys/probe', json={'operation':'balance','key_id':row['id']})
            self.assertEqual(probe.status_code, 200, probe.text)
            self.assertEqual(probe.json()['balances'][0]['total'], '123.45')
            self.assertEqual(query.call_args.args[:2], ('aliyun', {'provider':'aliyun', **cloud}))
        old_id = row['id']
        changed = self.client.put('/api/admin/ai-keys/'+row['id'], json={'revision':row['revision'], 'api_key':'rotated-model-key'})
        self.assertEqual(changed.status_code, 200, changed.text)
        row = saved()
        self.assertNotEqual(row['id'], old_id)
        self.assertTrue(row['balance_credentials_configured'])
        changed = self.client.put('/api/admin/ai-keys/'+row['id'], json={'revision':row['revision'], 'balance_protocol':'disabled'})
        self.assertEqual(changed.status_code, 200, changed.text)
        row = saved()
        self.assertFalse(row['balance_credentials_configured'])
        self.assertEqual(row['balance_credentials_provider'], 'aliyun')
        changed = self.client.put('/api/admin/ai-keys/'+row['id'], json={'revision':row['revision'], 'balance_protocol':'auto'})
        self.assertEqual(changed.status_code, 200, changed.text)
        row = saved()
        self.assertTrue(row['balance_credentials_configured'])
        changed = self.client.put('/api/admin/ai-keys/'+row['id'], json={'revision':row['revision'], 'clear_balance_credentials':True})
        self.assertEqual(changed.status_code, 200, changed.text)
        row = saved()
        self.assertFalse(row['balance_credentials_configured'])
        with patch.object(ai_balances, 'query') as query:
            probe = self.client.post('/api/admin/ai-keys/probe', json={'operation':'balance','key_id':row['id']})
            self.assertEqual(probe.json()['status'], 'needs_credentials')
            query.assert_not_called()
        with self.store.connect() as db:
            logs = json.dumps([dict(item) for item in db.execute('SELECT id,detail FROM audit_log')])
        self.assertNotIn(cloud['access_key_id'], logs)
        self.assertNotIn(cloud['access_key_secret'], logs)

    def test_temporary_cloud_balance_needs_no_model_key_and_does_not_persist_credentials(self):
        from webapp import ai_balances
        self.login(self.root)
        cloud = {'access_key_id': 'synthetic-cloud-id', 'access_key_secret': 'synthetic-cloud-secret'}
        result = {'scope':'account','balances':[{'currency':'CNY','total':'850.1234'}], 'message':'现金余额'}
        with patch.object(ai_balances, 'query', return_value=result) as query:
            answer = self.client.post('/api/admin/ai-keys/probe', json={
                'operation':'balance','provider':'qianfan','balance_credentials':cloud})
            self.assertEqual(answer.status_code, 200, answer.text)
            self.assertEqual(answer.json()['balances'][0]['total'], '850.1234')
            self.assertEqual(query.call_args.args[:2], ('baidu', {'provider':'baidu', **cloud}))
        self.assertEqual(self.client.get('/api/admin/ai-keys').json()['keys'][0]['source'], 'environment')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) n FROM ai_service_keys').fetchone()['n'], 0)
            detail = json.dumps([dict(item) for item in db.execute('SELECT id,detail FROM audit_log')])
        self.assertNotIn('850.1234', detail)
        self.assertNotIn(cloud['access_key_secret'], detail)
        with patch.object(ai_balances, 'query') as query:
            invalid = self.client.post('/api/admin/ai-keys/probe', json={
                'operation':'health','provider':'qianfan','api_key':SECRET,'model':'model','balance_credentials':cloud})
            self.assertEqual(invalid.status_code, 422)
            query.assert_not_called()

    def test_cloud_credentials_validation_provider_switch_and_probe_revision_guard(self):
        from webapp import ai_balances
        self.login(self.root)
        cloud = {'access_key_id':'synthetic-cloud-id','access_key_secret':'synthetic-cloud-secret'}
        payload = {'name':'独立余额','provider':'qianfan','model':'model','api_key':SECRET,'usages':[]}
        for invalid in ({'access_key_id':cloud['access_key_id']}, {**cloud,'access_key_secret':'bad\nsecret'}):
            answer = self.client.post('/api/admin/ai-keys',json={**payload,'balance_credentials':invalid})
            self.assertEqual(answer.status_code, 422, answer.text)
            self.assertNotIn(cloud['access_key_id'], answer.text)
        created = self.client.post('/api/admin/ai-keys',json={**payload,'balance_credentials':cloud})
        self.assertEqual(created.status_code,200,created.text)
        row = next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name']=='独立余额')
        for who in (self.owner,):
            self.login(who)
            answer=self.client.put('/api/admin/ai-keys/'+row['id'],json={'revision':row['revision'],'balance_credentials':cloud})
            self.assertEqual(answer.status_code,403)
        self.login(self.root)
        denied=self.client.put('/api/admin/ai-keys/'+row['id'],json={'revision':row['revision'],'clear_balance_credentials':True},
                               headers={'Origin':'https://other.example'})
        self.assertEqual(denied.status_code,403)
        def change_during_query(*_):
            answer=self.client.put('/api/admin/ai-keys/'+row['id'],json={'revision':row['revision'],'balance_credentials':{
                **cloud,'access_key_secret':'replacement-cloud-secret'}})
            self.assertEqual(answer.status_code,200,answer.text)
            return {'scope':'account','balances':[{'currency':'CNY','total':'321.12'}],'message':'test'}
        with patch.object(ai_balances,'query',side_effect=change_during_query):
            answer=self.client.post('/api/admin/ai-keys/probe',json={'operation':'balance','key_id':row['id']})
        self.assertEqual(answer.status_code,409,answer.text)
        self.assertNotIn('321.12',answer.text)
        row=next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name']=='独立余额')
        answer=self.client.put('/api/admin/ai-keys/'+row['id'],json={
            'revision':row['revision'],'base_url':'https://api.hunyuan.cloud.tencent.com/v1'})
        self.assertEqual(answer.status_code,200,answer.text)
        row=next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name']=='独立余额')
        self.assertFalse(row['balance_credentials_configured'])
        self.assertEqual(row['resolved_balance_protocol'],'tencent')

    def test_new_provider_creation_persists_urls_and_balance_capabilities(self):
        self.login(self.root)
        for provider in ['openai', 'moonshot', 'dashscope', 'siliconflow', 'zhipu', 'volcengine',
                         'minimax', 'qianfan', 'tokenhub', 'hunyuan', 'spark', 'anthropic', 'gemini']:
            response = self.client.post('/api/admin/ai-keys', json={
                'name': provider, 'api_key': SECRET, 'provider': provider, 'model': 'selected-model', 'usages': []})
            self.assertEqual(response.status_code, 200, response.text)
        data = self.client.get('/api/admin/ai-keys').json()
        presets = {item['id']: item for item in data['providers']}
        for row in data['keys']:
            if row['name'] in presets:
                self.assertEqual(row['base_url'], presets[row['name']]['base_url'])
                self.assertEqual(row['resolved_balance_protocol'], presets[row['name']]['balance_protocol'])
        self.assertNotIn(SECRET, json.dumps(data))

    def test_api_protocol_is_persisted_migrated_and_scopes_business_profiles_and_capabilities(self):
        self.login(self.root)
        created = self.client.post('/api/admin/ai-keys', json={
            'name': 'Responses', 'api_key': 'synthetic-openai-key', 'provider': 'openai',
            'model': 'gpt-5', 'usages': ['knowledge']})
        self.assertEqual(created.status_code, 200, created.text)
        row = next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name'] == 'Responses')
        self.assertEqual(row['api_protocol'], 'responses')
        effective = ai_keys.apply(replace(SETTINGS, enabled=True), Store(self.store.path), usage='knowledge')
        self.assertEqual(effective.api_protocol, 'responses')
        self.assertIn('max_output_tokens', chat_request(effective, []))
        self.assertFalse(ai_keys.same_profile(effective, replace(effective, api_protocol='chat')))
        with self.store.connect() as db:
            ai_keys.save_capabilities(db, effective, {'gpt-5': ai_probes.reasoning_capability({'reasoning': False})})
            self.assertEqual(ai_keys.capability(db, effective)['state'], 'unsupported')
            self.assertEqual(ai_keys.capability(db, replace(effective, api_protocol='chat'))['source'], 'official_docs')
        with patch.object(ai_probes, 'run') as run:
            response = self.client.post('/api/admin/ai-keys/probe', json={
                'key_id': row['id'], 'operation': 'health', 'api_protocol': 'chat'})
            self.assertEqual(response.status_code, 422); run.assert_not_called()
        changed = self.client.put('/api/admin/ai-keys/' + row['id'], json={
            'revision': row['revision'], 'api_protocol': 'chat', 'reasoning_effort': 'default'})
        self.assertEqual(changed.status_code, 200, changed.text)
        fresh = next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name'] == 'Responses')
        self.assertEqual(fresh['api_protocol'], 'chat'); self.assertNotEqual(fresh['id'], row['id'])
        self.assertEqual(self.client.put('/api/admin/ai-keys/' + fresh['id'], json={
            'revision': fresh['revision'], 'api_protocol': 'not-a-protocol'}).status_code, 422)

    def test_temporary_native_models_and_health_use_selected_auth_without_changing_saved_protocol(self):
        self.login(self.root)
        with patch.object(ai_probes, '_http_json', return_value={'models': [{'name': 'models/gemini-test',
            'supportedGenerationMethods': ['generateContent']}]}) as fetch:
            result = self.client.post('/api/admin/ai-keys/models', json={
                'base_url': 'https://generativelanguage.googleapis.com/v1beta', 'api_key': SECRET,
                'api_protocol': 'gemini'})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()['models'], ['gemini-test'])
            self.assertEqual(fetch.call_args.kwargs['request_headers']['x-goog-api-key'], SECRET)
            self.assertNotIn(SECRET, fetch.call_args.args[0])
        with patch.object(ai_probes, 'build_opener') as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps({
                'candidates': [{'content': {'parts': [{'text': '{"probe":"ok"}'}]}, 'finishReason': 'STOP'}]}).encode()
            result = self.client.post('/api/admin/ai-keys/probe', json={
                'provider': 'gemini', 'model': 'gemini-test', 'operation': 'health', 'api_key': SECRET})
            self.assertEqual(result.status_code, 200, result.text); self.assertEqual(result.json()['status'], 'ok')
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_header('X-goog-api-key'), SECRET)
        self.assertNotIn(SECRET, json.dumps(self.store.list_logs(self.root)))

    def test_openai_documented_grades_save_without_model_fetch_and_reach_business_calls(self):
        self.login(self.root)
        with patch.object(ai_probes, 'models') as fetch:
            response = self.client.post('/api/admin/ai-keys', json={
                'name': 'GPT levels', 'provider': 'openai', 'model': 'gpt-5.4', 'api_key': 'synthetic-gpt-levels',
                'reasoning_effort': 'xhigh', 'usages': ['knowledge']})
            self.assertEqual(response.status_code, 200, response.text); fetch.assert_not_called()
        effective = ai_keys.apply(replace(SETTINGS, enabled=True), Store(self.store.path), usage='knowledge')
        self.assertEqual(chat_request(effective, [])['reasoning'], {'effort': 'xhigh'})
        row = next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name'] == 'GPT levels')
        self.assertIn('xhigh', row['reasoning_capability']['levels'])
        self.assertEqual(self.client.put('/api/admin/ai-keys/' + row['id'], json={
            'revision': row['revision'], 'reasoning_effort': 'none'}).status_code, 200)
        effective = ai_keys.apply(replace(SETTINGS, enabled=True), Store(self.store.path), usage='knowledge')
        self.assertEqual(chat_request(effective, [])['reasoning'], {'effort': 'none'})
        for model, effort in [('gpt-6.1-sol', 'none'), ('gpt-6-astra', 'minimal'), ('gpt-5.4', 'max'), ('gpt-4.1', 'high')]:
            response = self.client.post('/api/admin/ai-keys', json={
                'name': 'unsupported grade', 'provider': 'openai', 'model': model,
                'api_key': 'synthetic-rejected-grade', 'reasoning_effort': effort, 'usages': []})
            self.assertEqual(response.status_code, 422, response.text)
        response = self.client.post('/api/admin/ai-keys', json={
            'name': 'GPT max', 'provider': 'openai', 'model': 'gpt-6.1-sol',
            'api_key': 'synthetic-gpt-max', 'reasoning_effort': 'max', 'usages': []})
        self.assertEqual(response.status_code, 200, response.text)

    def test_native_reasoning_grades_persist_without_model_fetch_and_route_business_requests(self):
        self.login(self.root)
        for provider, model, effort, usage, expected in [
            ('anthropic', 'claude-opus-5-5', 'max', 'knowledge', {'effort': 'max'}),
            ('gemini', 'gemini-4-argon', 'medium', 'report', {'thinkingLevel': 'MEDIUM'}),
            ('gemini', 'gemini-2.5-flash', 'none', 'tutor', {'thinkingBudget': 0}),
        ]:
            with patch.object(ai_probes, 'models') as fetch:
                response = self.client.post('/api/admin/ai-keys', json={
                    'name': model, 'provider': provider, 'model': model, 'api_key': 'synthetic-native-' + model,
                    'reasoning_effort': effort, 'usages': [usage]})
                self.assertEqual(response.status_code, 200, response.text); fetch.assert_not_called()
            effective = ai_keys.apply(replace(SETTINGS, enabled=True), Store(self.store.path), usage=usage)
            body = chat_request(effective, [])
            self.assertEqual(body['output_config'] if provider == 'anthropic' else
                             body['generationConfig']['thinkingConfig'], expected)
        for provider, model, effort in [('anthropic', 'claude-opus-5-5', 'none'),
                                        ('anthropic', 'claude-sonnet-4-6', 'xhigh'),
                                        ('gemini', 'gemini-4-argon', 'minimal'),
                                        ('gemini', 'gemini-2.5-pro', 'none'),
                                        ('gemini', 'gemini-2.5-flash', 'high')]:
            response = self.client.post('/api/admin/ai-keys', json={
                'name': 'invalid native level', 'provider': provider, 'model': model,
                'api_key': 'synthetic-native-invalid', 'reasoning_effort': effort, 'usages': []})
            self.assertEqual(response.status_code, 422, response.text)

    def test_domestic_defaults_and_documented_reasoning_reach_saved_business_calls(self):
        self.login(self.root)
        for provider, usage, effort in [('dashscope', 'knowledge', 'none'), ('minimax', 'report', 'default')]:
            response = self.client.post('/api/admin/ai-keys', json={
                'name': provider, 'api_key': 'synthetic-' + provider, 'provider': provider, 'usages': [usage]})
            self.assertEqual(response.status_code, 200, response.text)
            row = next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name'] == provider)
            self.assertEqual(row['reasoning_effort'], effort)
            self.assertEqual(row['reasoning_capability']['source'], 'official_docs')
            effective = ai_keys.apply(replace(SETTINGS, enabled=True), Store(self.store.path), usage=usage)
            self.assertEqual(effective.base_url, ai_providers.PROVIDERS[provider]['base_url'])
            payload = chat_request(effective, [])
            if provider == 'dashscope':
                self.assertFalse(payload['enable_thinking'])
            else:
                self.assertTrue(payload['reasoning_split']); self.assertNotIn('response_format', payload)
        for provider, model, effort in [('dashscope', 'qwen-plus', 'high'),
                                         ('zhipu', 'glm-5.3', 'none'),
                                         ('minimax', 'MiniMax-M3.1-Flash', 'none')]:
            response = self.client.post('/api/admin/ai-keys', json={
                'name': 'bad mode', 'api_key': 'synthetic-mode-check', 'provider': provider,
                'model': model, 'reasoning_effort': effort, 'usages': []})
            self.assertEqual(response.status_code, 422, response.text)

    def test_newapi_balance_protocol_persists_and_disabled_stops_network_only_for_balance(self):
        self.login(self.root)
        created = self.client.post('/api/admin/ai-keys', json={'name': 'proxy', 'api_key': SECRET,
            'provider': 'custom', 'base_url': 'https://proxy.example/site/v1', 'model': 'model',
            'balance_protocol': 'newapi', 'usages': []})
        self.assertEqual(created.status_code, 200, created.text)
        row = next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name'] == 'proxy')
        self.assertEqual(row['resolved_balance_protocol'], 'newapi')
        response_data = {'code': True, 'data': {'unlimited_quota': False, 'total_available': 123, 'total_used': 45}}
        with patch.object(ai_probes, '_http_json', return_value=response_data) as fetch:
            result = self.client.post('/api/admin/ai-keys/probe', json={'key_id': row['id'], 'operation': 'balance'})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()['balances'][0]['currency'], '额度单位')
            fetch.assert_called_once_with('https://proxy.example/site/api/usage/token/', SECRET)
        updated = self.client.put('/api/admin/ai-keys/' + row['id'], json={
            'revision': row['revision'], 'balance_protocol': 'disabled'})
        self.assertEqual(updated.status_code, 200, updated.text)
        fresh = next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name'] == 'proxy')
        self.assertEqual(fresh['resolved_balance_protocol'], 'disabled')
        with patch.object(ai_probes, '_http_json') as fetch:
            result = self.client.post('/api/admin/ai-keys/probe', json={'key_id': fresh['id'], 'operation': 'balance'})
            self.assertEqual(result.json()['status'], 'disabled')
            fetch.assert_not_called()
        with patch.object(ai_probes, '_content', return_value='{"probe":"ok"}') as call:
            result = self.client.post('/api/admin/ai-keys/probe', json={'key_id': fresh['id'], 'operation': 'health'})
            self.assertEqual(result.json()['status'], 'ok', result.text)
            call.assert_called_once()

    def test_temporary_moonshot_uses_new_adapter_without_saving_secret(self):
        self.login(self.root)
        balance = {'code': 0, 'status': True, 'data': {
            'available_balance': '12.345', 'cash_balance': '-1', 'voucher_balance': '12.345'}}
        with patch.object(ai_probes, '_http_json', return_value=balance) as fetch:
            result = self.client.post('/api/admin/ai-keys/probe', json={
                'provider': 'moonshot', 'operation': 'balance', 'api_key': SECRET})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()['balances'][0]['total'], '12.345')
            fetch.assert_called_once_with('https://api.moonshot.cn/v1/users/me/balance', SECRET)
        self.assertNotIn(SECRET, json.dumps(self.store.list_logs(self.root)))

    def test_root_only_both_endpoints_before_any_network(self):
        with patch.object(ai_probes,'run') as run:
            self.assertEqual(self.client.get('/api/admin/ai-keys').status_code,401)
            self.assertEqual(self.client.post('/api/admin/ai-keys/probe',json={'operation':'health'}).status_code,401)
            roles=[self.owner]+[self.store.create_user(role,self.password,role,role,'alpha')
                               for role in ['teacher','student','accountant']]
            for who in roles:
                self.login(who)
                self.assertEqual(self.client.get('/api/admin/ai-keys').status_code,403)
                self.assertEqual(self.client.post('/api/admin/ai-keys/probe',json={'operation':'health'}).status_code,403)
            run.assert_not_called()

    def test_aliyun_billing_permissions_and_model_presets(self):
        path = '/api/admin/ai-keys/probe'
        body = {'operation': 'balance', 'billing_provider': 'aliyun'}
        with patch.object(ai_probes, '_request_json', return_value={
                'Code': '200', 'Success': True, 'Data': {
                    'AvailableAmount': '27.80', 'AvailableCashAmount': '21.70', 'Currency': 'CNY'}}) as upstream:
            self.assertEqual(self.client.post(path, json=body).status_code, 401)
            self.login(self.owner)
            self.assertEqual(self.client.post(path, json=body).status_code, 403)
            self.login(self.root)
            self.assertEqual(self.client.post(path, json=body, headers={'Origin': 'https://foreign.test'}).status_code, 403)
            self.assertEqual(self.client.post(path, json={**body, 'billing_provider': 'custom'}).status_code, 404)
            for fields in ({'operation': 'health'}, {'key_id': 'saved-id'}, {'api_key': SECRET},
                           {'base_url': 'https://external.example'}, {'balance_protocol': 'credit_grants'}):
                response = self.client.post(path, json={**body, **fields})
                self.assertEqual(response.status_code, 422)
                self.assertNotIn(SECRET, response.text)
            upstream.assert_not_called()
            env = {'TAXPEARLS_ALIYUN_BILLING_ACCESS_KEY_ID': 'synthetic-ram-id',
                   'TAXPEARLS_ALIYUN_BILLING_ACCESS_KEY_SECRET': 'synthetic-ram-secret'}
            with patch.dict(os.environ, env):
                response = self.client.post(path, json=body)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()['balances'][0]['cash'], '21.70')
                self.assertIn('no-store', response.headers['cache-control'])
                data = self.client.get('/api/admin/ai-keys')
                account = next(item for item in data.json()['billing_accounts'] if item['id'] == 'aliyun')
                self.assertTrue(account['configured'])
                self.assertNotIn('synthetic-ram', response.text + data.text)
            self.assertNotIn('21.70', json.dumps(self.store.list_logs(self.root)))
            self.assertNotIn('synthetic-ram', json.dumps(self.store.list_logs(self.root)))

        catalog = self.client.get('/api/admin/ai-keys').json()
        presets = {item['id']: item['base_url'] for item in catalog['providers']}
        self.assertEqual(presets['deepseek'], 'https://api.deepseek.com')
        for provider, preset, protocol, model in [('kimi', 'moonshot', 'moonshot', 'kimi-model'),
                                                  ('aliyun', 'dashscope', 'aliyun', 'qwen-model')]:
            created = self.client.post('/api/admin/ai-keys', json={
                'name': provider, 'api_key': SECRET, 'provider': provider, 'model': model, 'usages': ['report']})
            self.assertEqual(created.status_code, 200, created.text)
            key = next(key for key in self.client.get('/api/admin/ai-keys').json()['keys']
                       if key['id'] == created.json()['id'])
            self.assertEqual(key['base_url'], presets[preset])
            self.assertEqual(key['balance_protocol'], 'auto')
            self.assertEqual(key['detected_balance_protocol'], protocol)
            with patch.object(ai_probes, '_http_json', return_value={'code': 0, 'status': True, 'data': {
                    'available_balance': 5, 'voucher_balance': 1, 'cash_balance': 4}}) as upstream:
                response = self.client.post('/api/admin/ai-keys/probe', json={'operation': 'balance', 'key_id': key['id']})
                self.assertEqual(response.status_code, 200, response.text)
                if provider == 'kimi':
                    self.assertEqual(response.json()['balances'][0]['voucher'], '1')
                    upstream.assert_called_once()
                else:
                    self.assertEqual(response.json()['status'], 'needs_credentials')
                    upstream.assert_not_called()

    def test_catalog_reuses_reads_and_compresses_only_the_masked_list(self):
        settings = replace(SETTINGS, backup_api_keys=tuple(f'synthetic-{n}' for n in range(9)))
        with patch.object(self.store, 'connect', wraps=self.store.connect) as connections, \
                patch.object(ai_keys, 'capability', wraps=ai_keys.capability) as capabilities:
            catalog = ai_keys.catalog(settings, self.store, self.root)
        self.assertEqual(len(catalog['keys']), 10)
        self.assertLessEqual(connections.call_count, 2)
        self.assertEqual(capabilities.call_count, 10)
        self.login(self.root)
        path = '/api/admin/ai-keys'
        plain = self.client.get(path, headers={'Accept-Encoding': 'identity'})
        zipped = self.client.get(path, headers={'Accept-Encoding': 'gzip'})
        self.assertEqual(zipped.status_code, 200)
        self.assertNotIn('content-encoding', plain.headers)
        self.assertEqual(zipped.headers['content-encoding'], 'gzip')
        self.assertEqual(zipped.headers['cache-control'], 'private, no-store')
        self.assertIn('cookie', zipped.headers['vary'].lower())
        self.assertIn('accept-encoding', zipped.headers['vary'].lower())
        self.assertEqual(zipped.content, plain.content)
        self.assertNotIn(SECRET, zipped.text)

    def test_catalog_masking_disabled_ai_single_selection_persistence_and_config_change(self):
        self.login(self.root); response=self.client.get('/api/admin/ai-keys')
        self.assertIn('no-store',response.headers['cache-control']); self.assertNotIn(SECRET,response.text)
        data=response.json(); self.assertFalse(data['enabled']); self.assertEqual(len(data['keys']),2)
        key=data['keys'][1]
        outcome={'operation':'health','status':'ok','message':'检测成功','checked_at':'2026-10-12T01:00:00Z','elapsed_ms':1}
        with patch.object(ai_probes,'run',return_value=outcome) as run:
            r=self.client.post('/api/admin/ai-keys/probe',json={'operation':'health','key_id':key['id']})
            self.assertEqual(r.status_code,200,r.text)
            selected=run.call_args.args[0]; self.assertEqual(selected.api_keys,('synthetic-backup',))
            self.assertTrue(selected.enabled)
        self.assertEqual(self.client.get('/api/admin/ai-keys').json()['keys'][1]['health'],outcome)
        for _ in range(301):
            self.store.log(self.root,'unrelated_action','system','synthetic')
        self.assertEqual(self.client.get('/api/admin/ai-keys').json()['keys'][1]['health'],outcome)
        self.assertNotIn(SECRET,json.dumps(self.store.list_logs(self.root)))
        self.settings.stop(); self.settings=patch.object(module._environment_settings.AISettings,'from_env',
                                                        return_value=replace(SETTINGS,model='new-model'))
        self.settings.start()
        self.assertIsNone(self.client.get('/api/admin/ai-keys').json()['keys'][1]['health'])
        self.assertEqual(self.client.post('/api/admin/ai-keys/probe',json={'operation':'health','key_id':key['id']}).status_code,404)

    def test_temporary_secrets_not_retained_origin_validation_and_rate_limit(self):
        self.login(self.root)
        body={'operation':'balance','api_key':SECRET,'provider':'openrouter'}
        outcome={'operation':'balance','status':'unsupported','message':'暂不支持'}
        with patch.object(ai_probes,'run',return_value=outcome) as run:
            self.assertEqual(self.client.post('/api/admin/ai-keys/probe',json=body,
                                              headers={'Origin':'https://attacker.test'}).status_code,403)
            run.assert_not_called()
            for _ in range(4):
                response=self.client.post('/api/admin/ai-keys/probe',json=body)
                self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(self.client.post('/api/admin/ai-keys/probe',json=body).status_code,429)
            self.assertEqual(run.call_count,4)
        logs=self.store.list_logs(self.root)
        self.assertNotIn(SECRET,json.dumps(logs)); self.assertNotIn('balances',json.dumps(logs))
        self.assertEqual(self.client.get('/api/admin/ai-keys').json()['keys'][0]['balance'],None)

    def test_invalid_and_mixed_requests_do_not_echo_or_send_credentials(self):
        self.login(self.root); key=self.client.get('/api/admin/ai-keys').json()['keys'][0]['id']
        with patch.object(ai_probes,'run') as run:
            for body in [{'operation':'health','key_id':key,'api_key':SECRET},
                         {'operation':'health','api_key':SECRET,'base_url':'http://private.test'},
                         {'operation':'health','api_key':'secret\nheader'},
                         {'operation':'health','api_key':SECRET,'provider':'openrouter'}]:
                response=self.client.post('/api/admin/ai-keys/probe',json=body)
                self.assertEqual(response.status_code,422,response.text); self.assertNotIn(SECRET,response.text)
            run.assert_not_called()

    def test_custom_temporary_endpoint_and_model_are_isolated_and_not_saved(self):
        self.login(self.root)
        body={'operation':'health','provider':'custom','api_key':SECRET,
              'base_url':' https://custom.example/v1/ ','model':'custom-model'}
        outcome={'operation':'health','status':'ok','message':'检测成功'}
        with patch.object(ai_probes,'run',return_value=outcome) as run:
            response=self.client.post('/api/admin/ai-keys/probe',json=body)
            self.assertEqual(response.status_code,200,response.text)
            target=run.call_args.args[0]
            self.assertEqual(target.base_url,'https://custom.example/v1')
            self.assertEqual(target.model,'custom-model')
            self.assertEqual(target.api_keys,(SECRET,))
            self.assertFalse(target.disable_thinking)
            self.assertEqual(target.reasoning_effort,'')
        logs=json.dumps(self.store.list_logs(self.root))
        self.assertNotIn(SECRET,logs); self.assertNotIn('custom.example',logs)
        self.assertEqual(len(self.client.get('/api/admin/ai-keys').json()['keys']),2)
        with patch.object(ai_probes,'run',return_value={'operation':'balance','status':'unsupported'}) as run:
            body.update(operation='balance',model='',balance_protocol='credit_grants')
            self.assertEqual(self.client.post('/api/admin/ai-keys/probe',json=body).status_code,200)
            self.assertEqual(run.call_args.args[2],'credit_grants')
            self.assertEqual(run.call_args.args[0].model,'')

    def test_invalid_custom_endpoints_never_send_credentials_or_fall_back(self):
        self.login(self.root)
        body={'operation':'health','provider':'custom','api_key':SECRET,
              'base_url':'https://custom.example/v1','model':'custom-model'}
        key=self.client.get('/api/admin/ai-keys').json()['keys'][0]['id']
        with patch.object(ai_probes,'run') as run:
            for change in [{'base_url':''},{'base_url':' '},{'model':''},
                           {'base_url':'http://private.example/v1'},
                           {'base_url':'https://host.example/v1?secret=x'},
                           {'base_url':'https://host.example/chat/completions'},
                           {'base_url':'https://user:pass@host.example/v1'},
                           {'provider':'configured'},{'provider':'deepseek'},
                           {'key_id':key,'api_key':'','provider':'configured','model':''}]:
                response=self.client.post('/api/admin/ai-keys/probe',json={**body,**change})
                self.assertEqual(response.status_code,422,response.text)
                self.assertNotIn(SECRET,response.text)
            run.assert_not_called()

    def test_custom_key_can_be_saved_and_reopened_without_configured_defaults(self):
        self.login(self.root)
        body={'name':'自定义服务','provider':'custom','api_key':'synthetic-custom-key',
              'base_url':'https://custom.example/v1/','model':'custom-model','usages':[]}
        for change in [{'base_url':''},{'model':''}]:
            self.assertEqual(self.client.post('/api/admin/ai-keys',json={**body,**change}).status_code,422)
        response=self.client.post('/api/admin/ai-keys',json=body)
        self.assertEqual(response.status_code,200,response.text)
        row=next(row for row in self.client.get('/api/admin/ai-keys').json()['keys'] if row['name']==body['name'])
        self.assertEqual(row['base_url'],'https://custom.example/v1')
        self.assertEqual(row['model'],'custom-model')
        self.assertFalse(row['disable_thinking'])
        self.assertNotIn(body['api_key'],json.dumps(row))

    def test_role_revocation_during_probe_discards_sensitive_result(self):
        self.login(self.root)
        key=self.client.get('/api/admin/ai-keys').json()['keys'][0]['id']
        def revoke(*_args, **_kwargs):
            with self.store.connect() as db:
                db.execute("UPDATE users SET role='org_admin' WHERE id=?",(self.root['id'],))
            return {'operation':'balance','status':'ok','balances':[{'currency':'CNY','total':'123.45'}]}
        with patch.object(ai_probes,'run',side_effect=revoke):
            response=self.client.post('/api/admin/ai-keys/probe',json={'operation':'balance','key_id':key})
        self.assertEqual(response.status_code,403)
        self.assertNotIn('123.45',response.text)

    def test_add_probe_encrypted_persistence_and_delete_updates_business_credentials(self):
        self.login(self.root)
        body={'name':'新增备用','api_key':'synthetic-added-key','provider':'configured'}
        result=self.client.post('/api/admin/ai-keys',json=body)
        self.assertEqual(result.status_code,200,result.text)
        self.assertNotIn(body['api_key'],result.text)
        data=self.client.get('/api/admin/ai-keys').json()
        added=next(row for row in data['keys'] if row['name']==body['name'])
        self.assertTrue(added['in_call_pool']); self.assertEqual(added['source'],'database')
        self.assertNotIn(body['api_key'],json.dumps(data))
        import sqlite3
        with closing(sqlite3.connect(self.store.path)) as db:
            stored=db.execute('SELECT secret_value FROM ai_service_keys').fetchone()[0]
            self.assertTrue(stored.startswith('tp-field-v1:')); self.assertNotIn(body['api_key'],stored)
        self.assertEqual(ai_keys.apply(SETTINGS,self.store).api_keys,(SECRET,'synthetic-backup',body['api_key']))
        with patch.object(ai_probes,'run',return_value={'operation':'health','status':'ok'}) as run:
            response=self.client.post('/api/admin/ai-keys/probe',json={'operation':'health','key_id':added['id']})
            self.assertEqual(response.status_code,200); self.assertEqual(run.call_args.args[0].api_keys,(body['api_key'],))
        self.assertEqual(self.client.post('/api/admin/ai-keys',json=body).status_code,409)
        self.assertEqual(self.client.request('DELETE','/api/admin/ai-keys/'+added['id'],json={'revision':added['revision']}).status_code,200)
        self.assertNotIn(body['api_key'],ai_keys.apply(SETTINGS,self.store).api_keys)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM ai_service_keys').fetchone()[0],0)
        # An environment key stays excluded after reopening, even without editing .env.
        primary=data['keys'][0]
        self.assertEqual(self.client.request('DELETE','/api/admin/ai-keys/'+primary['id'],json={'revision':primary['revision']}).status_code,200)
        reopened=Store(self.store.path)
        self.assertEqual(ai_keys.apply(SETTINGS,reopened).api_keys,('synthetic-backup',))
        self.assertEqual(self.client.post('/api/admin/ai-keys/probe',json={'operation':'health','key_id':primary['id']}).status_code,404)
        readd=self.client.post('/api/admin/ai-keys',json={'name':'恢复主用','api_key':SECRET})
        self.assertEqual(readd.status_code,200,readd.text)
        current=next(row for row in self.client.get('/api/admin/ai-keys').json()['keys'] if row['id']==primary['id'])
        self.assertNotEqual(current['revision'],primary['revision'])
        self.assertEqual(self.client.request('DELETE','/api/admin/ai-keys/'+primary['id'],json={'revision':primary['revision']}).status_code,409)
        self.assertIn(SECRET,ai_keys.apply(SETTINGS,reopened).api_keys)
        self.assertNotIn(body['api_key'],json.dumps(self.store.list_logs(self.root)))
        # Rejoining the same environment credential with another model retains that model.
        self.assertEqual(self.client.request('DELETE','/api/admin/ai-keys/'+current['id'],json={'revision':current['revision']}).status_code,200)
        response=self.client.post('/api/admin/ai-keys',json={'name':'独立检测','api_key':SECRET,'model':'another-model'})
        self.assertEqual(response.status_code,200,response.text)
        standalone=next(row for row in self.client.get('/api/admin/ai-keys').json()['keys'] if row['name']=='独立检测')
        self.assertEqual(standalone['model'],'another-model'); self.assertFalse(standalone['in_call_pool'])
        self.assertNotIn(SECRET,ai_keys.apply(SETTINGS,reopened).api_keys)

    def test_management_permissions_validation_origin_and_off_pool(self):
        self.login(self.root)
        body={'name':'异模型检测','api_key':'synthetic-standalone','model':'different-model'}
        response=self.client.post('/api/admin/ai-keys',json=body)
        self.assertEqual(response.status_code,200,response.text)
        key=next(row for row in self.client.get('/api/admin/ai-keys').json()['keys'] if row['name']==body['name'])
        self.assertFalse(key['in_call_pool']); self.assertNotIn(body['api_key'],ai_keys.apply(SETTINGS,self.store).api_keys)
        for headers in [{'Origin':'https://attacker.test'},{'Sec-Fetch-Site':'cross-site'}]:
            self.assertEqual(self.client.post('/api/admin/ai-keys',json={**body,'api_key':'another'},headers=headers).status_code,403)
            self.assertEqual(self.client.request('DELETE','/api/admin/ai-keys/'+key['id'],json={'revision':key['revision']},headers=headers).status_code,403)
        for change in [{'name':' '},{'api_key':'invalid\nkey'},{'provider':'openrouter','model':''},{'extra':'NEVER-ECHO'}]:
            response=self.client.post('/api/admin/ai-keys',json={**body,**change})
            self.assertEqual(response.status_code,422,response.text); self.assertNotIn(body['api_key'],response.text)
        self.login(self.owner)
        self.assertEqual(self.client.post('/api/admin/ai-keys',json=body).status_code,403)
        self.assertEqual(self.client.request('DELETE','/api/admin/ai-keys/'+key['id'],json={'revision':key['revision']}).status_code,403)
        self.client.cookies.clear()
        self.assertEqual(self.client.post('/api/admin/ai-keys',json=body).status_code,401)
        self.assertEqual(self.client.request('DELETE','/api/admin/ai-keys/'+key['id'],json={'revision':key['revision']}).status_code,401)

    def test_last_key_deleted_no_business_fallback_and_material_config_reflects_additions(self):
        self.login(self.root)
        for key in self.client.get('/api/admin/ai-keys').json()['keys']:
            self.assertEqual(self.client.request('DELETE','/api/admin/ai-keys/'+key['id'],json={'revision':key['revision']}).status_code,200)
        effective=ai_keys.apply(replace(SETTINGS,enabled=True),self.store)
        self.assertEqual(effective.api_keys,()); self.assertTrue(effective.problem())
        with patch.object(module._environment_settings.AISettings,'from_env',return_value=replace(SETTINGS,enabled=True)):
            from webapp import knowledge
            with patch.object(knowledge,'chat_content') as transport:
                with self.assertRaises(Exception) as failed: knowledge._chat_json('synthetic',{},'failed')
                self.assertEqual(failed.exception.status_code,503); transport.assert_not_called()
        self.assertEqual(self.client.post('/api/admin/ai-keys',json={'name':'新备用','api_key':'synthetic-new-key'}).status_code,200)
        self.login(self.owner)
        config=self.client.get('/api/materials/config')
        self.assertEqual(config.status_code,200,config.text)
        self.assertEqual(config.json()['backup_key_count'],0)
        self.assertNotIn('synthetic-new-key',config.text)

    def test_purpose_assignment_routes_models_and_never_borrows_another_purpose(self):
        self.login(self.root)
        for usage in ['extraction','knowledge','report','tutor']:
            response=self.client.post('/api/admin/ai-keys',json={
                'name':usage,'api_key':'synthetic-'+usage,'base_url':'https://'+usage+'.example/v1',
                'model':usage+'-model','usage':usage,'disable_thinking':False,'vision':False})
            self.assertEqual(response.status_code,200,response.text)
        base=replace(SETTINGS,enabled=True)
        for usage in ['extraction','knowledge','report','tutor']:
            effective=ai_keys.apply(base,self.store,usage=usage)
            self.assertEqual(effective.api_keys,('synthetic-'+usage,))
            self.assertEqual(effective.base_url,'https://'+usage+'.example/v1')
            self.assertEqual(effective.model,usage+'-model')
            self.assertTrue(effective.enabled); self.assertFalse(effective.disable_thinking)
        # Compatible backups are included; another endpoint/model in the same purpose is not replayed.
        self.assertEqual(self.client.post('/api/admin/ai-keys',json={'name':'知识备用','api_key':'synthetic-knowledge-backup',
            'base_url':'https://knowledge.example/v1','model':'knowledge-model','usage':'knowledge',
            'disable_thinking':False,'vision':False}).status_code,200)
        self.assertEqual(ai_keys.apply(base,self.store,usage='knowledge').api_keys,
                         ('synthetic-knowledge','synthetic-knowledge-backup'))
        self.assertEqual(ai_keys.apply(base,self.store,usage='extraction').api_keys,('synthetic-extraction',))
        self.assertFalse(ai_keys.apply(SETTINGS,self.store,usage='knowledge').enabled)
        with patch.object(module._environment_settings.AISettings,'from_env',return_value=base):
            from webapp import knowledge
            with patch.object(knowledge,'chat_content',return_value='{"answer":"synthetic"}') as transport:
                knowledge._chat_json('synthetic',{},'failed')
                self.assertEqual(transport.call_args.args[0].model,'knowledge-model')
                knowledge._chat_json('synthetic',{},'failed',usage='report')
                self.assertEqual(transport.call_args.args[0].model,'report-model')
        self.login(self.owner)
        config=self.client.get('/api/materials/config').json()
        self.assertEqual(config['model'],'extraction-model')

    def test_one_key_can_serve_multiple_purposes_and_changes_survive_restart(self):
        self.login(self.root)
        body={'name':'提取和问答','api_key':'synthetic-multi-key','base_url':'https://multi.example/v1',
              'model':'multi-model','usages':['extraction','knowledge'],'reasoning_effort':'default'}
        response=self.client.post('/api/admin/ai-keys',json=body)
        self.assertEqual(response.status_code,200,response.text)
        row=next(key for key in self.client.get('/api/admin/ai-keys').json()['keys'] if key['name']==body['name'])
        self.assertEqual(row['usages'],['extraction','knowledge'])
        for purpose in ['extraction','knowledge']:
            effective=ai_keys.apply(replace(SETTINGS,enabled=True),Store(self.store.path),usage=purpose)
            self.assertEqual(effective.api_keys,(body['api_key'],))
            self.assertEqual(effective.model,'multi-model')
        for purpose in ['report','tutor']:
            self.assertNotIn(body['api_key'],ai_keys.apply(SETTINGS,self.store,usage=purpose).api_keys)
        response=self.client.put('/api/admin/ai-keys/'+row['id'],json={'revision':row['revision'],'usages':['knowledge','report','tutor']})
        self.assertEqual(response.status_code,200,response.text)
        updated=next(key for key in self.client.get('/api/admin/ai-keys').json()['keys'] if key['name']==body['name'])
        self.assertNotEqual(updated['revision'],row['revision'])
        self.assertNotIn(body['api_key'],ai_keys.apply(SETTINGS,self.store,usage='extraction').api_keys)
        for purpose in ['knowledge','report','tutor']:
            self.assertEqual(ai_keys.apply(SETTINGS,Store(self.store.path),usage=purpose).api_keys,(body['api_key'],))
        self.assertEqual(self.client.put('/api/admin/ai-keys/'+updated['id'],json={'revision':updated['revision'],'usages':[]}).status_code,200)
        for purpose in ['extraction','knowledge','report','tutor']:
            self.assertNotIn(body['api_key'],ai_keys.apply(SETTINGS,self.store,usage=purpose).api_keys)

    def test_multi_use_validation_legacy_compatibility_and_conflicts(self):
        self.login(self.root)
        row=self.client.get('/api/admin/ai-keys').json()['keys'][0]
        self.assertEqual(row['usages'],['extraction','knowledge','report','tutor'])
        for change in [{'usages':['unknown']},{'usages':['none','knowledge']},{'usages':['all']},
                       {'usages':['knowledge','knowledge']},{'usages':['knowledge'],'usage':'report'},
                       {'usages':'knowledge'},{'usages':None}]:
            response=self.client.put('/api/admin/ai-keys/'+row['id'],json={'revision':row['revision'],**change})
            self.assertEqual(response.status_code,422,response.text)
        self.assertEqual(self.client.put('/api/admin/ai-keys/'+row['id'],json={'revision':row['revision'],'usages':['extraction','knowledge']}).status_code,200)
        fresh=self.client.get('/api/admin/ai-keys').json()['keys'][0]
        self.assertEqual(self.client.put('/api/admin/ai-keys/'+fresh['id'],json={'revision':row['revision'],'usages':['tutor']}).status_code,409)
        self.assertEqual(ai_keys.apply(SETTINGS,self.store,usage='extraction').api_keys,(SECRET,'synthetic-backup'))
        self.assertEqual(ai_keys.apply(SETTINGS,self.store,usage='report').api_keys,('synthetic-backup',))
        self.assertEqual(self.client.put('/api/admin/ai-keys/'+fresh['id'],json={'revision':fresh['revision'],'usage':'tutor'}).status_code,200)
        self.assertEqual(self.client.get('/api/admin/ai-keys').json()['keys'][0]['usages'],['tutor'])

    def test_edit_url_secret_preservation_reveal_and_revision_conflicts(self):
        self.login(self.root)
        primary=self.client.get('/api/admin/ai-keys').json()['keys'][0]
        original=primary['id']; url='/api/admin/ai-keys/'+original
        edit={'revision':primary['revision'],'name':'提取配置','usage':'extraction',
              'base_url':'https://custom.example/v1','model':'custom-model','balance_protocol':'credit_grants'}
        response=self.client.put(url,json=edit); self.assertEqual(response.status_code,200,response.text)
        row=next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name']=='提取配置')
        self.assertNotEqual(row['id'],original); self.assertNotEqual(row['revision'],primary['revision'])
        self.assertEqual(row['usage'],'extraction'); self.assertEqual(row['base_url'],edit['base_url'])
        revealed=self.client.post('/api/admin/ai-keys/'+row['id']+'/reveal',json={'revision':row['revision']})
        self.assertEqual(revealed.status_code,200); self.assertEqual(revealed.json()['api_key'],SECRET)
        self.assertIn('no-store',revealed.headers['cache-control'])
        self.assertNotIn(SECRET,self.client.get('/api/admin/ai-keys').text)
        self.assertNotIn(SECRET,json.dumps(self.store.list_logs(self.root)))
        with patch.object(ai_probes,'run',return_value={'status':'ok','operation':'balance'}) as run:
            self.assertEqual(self.client.post('/api/admin/ai-keys/probe',json={'key_id':row['id'],'operation':'balance'}).status_code,200)
            self.assertEqual(run.call_args.args[2],'credit_grants')
        self.assertEqual(self.client.put(url,json=edit).status_code,404)
        replacement=self.client.put('/api/admin/ai-keys/'+row['id'],json={
            'revision':row['revision'],'api_key':'synthetic-edited-secret'})
        self.assertEqual(replacement.status_code,200,replacement.text)
        updated=next(item for item in self.client.get('/api/admin/ai-keys').json()['keys'] if item['name']=='提取配置')
        self.assertEqual(ai_keys.apply(SETTINGS,self.store,usage='extraction').api_keys,('synthetic-edited-secret',))
        self.assertEqual(ai_keys.apply(SETTINGS,self.store,usage='knowledge').api_keys,('synthetic-backup',))
        reopened=Store(self.store.path)
        self.assertEqual(ai_keys.apply(SETTINGS,reopened,usage='extraction').base_url,'https://custom.example/v1')
        stale=self.client.put('/api/admin/ai-keys/'+updated['id'],json={'revision':row['revision'],'usage':'none'})
        self.assertEqual(stale.status_code,409)

    def test_edit_reveal_permissions_origin_validation_and_atomicity(self):
        self.login(self.root); row=self.client.get('/api/admin/ai-keys').json()['keys'][0]
        url='/api/admin/ai-keys/'+row['id']; body={'revision':row['revision']}
        for change in [{'base_url':'http://private.example'},{'base_url':'https://host.example/?secret=x'},
                       {'usage':'unknown'},{'api_key':'invalid\nkey'},{'json_mode':'false'}]:
            response=self.client.put(url,json={**body,**change})
            self.assertEqual(response.status_code,422,response.text); self.assertNotIn(SECRET,response.text)
        for path,method in [(url,'PUT'),(url+'/reveal','POST')]:
            response=self.client.request(method,path,json=body,headers={'Origin':'https://attacker.example'})
            self.assertEqual(response.status_code,403)
        with patch.object(self.store,'_log',side_effect=RuntimeError('synthetic audit failure')):
            with self.assertRaises(RuntimeError):
                self.client.put(url,json={**body,'usage':'none'})
        self.assertIn(SECRET,ai_keys.apply(SETTINGS,self.store,usage='knowledge').api_keys)
        self.login(self.owner)
        self.assertEqual(self.client.put(url,json=body).status_code,403)
        self.assertEqual(self.client.post(url+'/reveal',json=body).status_code,403)
        self.client.cookies.clear()
        self.assertEqual(self.client.put(url,json=body).status_code,401)
        self.assertEqual(self.client.post(url+'/reveal',json=body).status_code,401)

    def test_order_controls_primary_and_backup_across_usages_and_restart(self):
        self.login(self.root)
        url = '/api/admin/ai-keys'
        first, second = self.client.get(url).json()['keys']
        edited = self.client.put(url + '/' + second['id'], json={
            'revision': second['revision'], 'usage': 'knowledge'})
        self.assertEqual(edited.status_code, 200)
        def keys(usage):
            return ai_keys.apply(SETTINGS, Store(self.store.path), usage=usage).api_keys
        self.assertEqual(keys('knowledge'), ('synthetic-backup', SECRET))
        data = self.client.get(url).json()
        body = {'revision': data['order_revision'], 'key_ids': [first['id'], second['id']]}
        result = self.client.post(url + '/order', json=body)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(keys('knowledge'), (SECRET, 'synthetic-backup'))
        self.assertEqual(keys('report'), (SECRET,))
        fresh = self.client.get(url).json()
        self.assertEqual(fresh['order_revision'], result.json()['order_revision'])
        self.assertEqual([row['id'] for row in fresh['keys']], body['key_ids'])
        self.assertEqual(self.client.post(url + '/order', json=body).status_code, 409)
        self.assertEqual(self.client.put(url + '/' + first['id'], json={
            'revision': first['revision'], 'api_key': 'synthetic-new'}).status_code, 200)
        self.assertEqual(keys('knowledge'), ('synthetic-new', 'synthetic-backup'))

    def test_order_requires_admin_same_origin_and_full_permutation(self):
        self.login(self.root)
        url = '/api/admin/ai-keys'
        data = self.client.get(url).json()
        ids = [row['id'] for row in data['keys']]
        body = {'revision': data['order_revision'], 'key_ids': ids[::-1]}
        for invalid in (ids[:1], ids[:1] * 2, [ids[0], 'unknown']):
            self.assertEqual(self.client.post(url + '/order', json={**body, 'key_ids': invalid}).status_code, 422)
        self.assertEqual(self.client.post(url + '/order', json=body,
                         headers={'Origin': 'https://other.example'}).status_code, 403)
        self.login(self.owner)
        self.assertEqual(self.client.post(url + '/order', json=body).status_code, 403)
        self.assertEqual(ai_keys.apply(SETTINGS, self.store).api_keys, SETTINGS.api_keys)

    def test_assign_none_suppresses_environment_credential_after_restart(self):
        self.login(self.root); row=self.client.get('/api/admin/ai-keys').json()['keys'][0]
        response=self.client.put('/api/admin/ai-keys/'+row['id'],json={'revision':row['revision'],'usage':'none'})
        self.assertEqual(response.status_code,200,response.text)
        for usage in ['extraction','knowledge','report','tutor']:
            self.assertEqual(ai_keys.apply(SETTINGS,Store(self.store.path),usage=usage).api_keys,('synthetic-backup',))

    def test_models_uses_saved_or_draft_credentials_without_saving_or_exposing_them(self):
        self.login(self.root); row=self.client.get('/api/admin/ai-keys').json()['keys'][0]
        body={'base_url':'https://custom.example/v1','key_id':row['id'],'revision':row['revision']}
        with patch.object(ai_probes,'_http_json',return_value={'data':[{'id':'custom-model','key':SECRET}]}) as fetch:
            response=self.client.post('/api/admin/ai-keys/models',json=body)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['models'],['custom-model'])
            self.assertEqual(response.json()['capabilities']['custom-model']['state'],'unknown')
            self.assertEqual(fetch.call_args.args,('https://custom.example/v1/models',SECRET))
            self.assertIn('no-store',response.headers['cache-control']); self.assertNotIn(SECRET,response.text)
            draft={**body,'api_key':'synthetic-draft-key'}
            self.assertEqual(self.client.post('/api/admin/ai-keys/models',json=draft).status_code,200)
            self.assertEqual(fetch.call_args.args[1],draft['api_key'])
            fresh={'base_url':body['base_url'],'api_key':'synthetic-new-key'}
            self.assertEqual(self.client.post('/api/admin/ai-keys/models',json=fresh).status_code,200)
            self.assertEqual(fetch.call_args.args[1],fresh['api_key'])
        self.assertEqual(self.client.get('/api/admin/ai-keys').json()['keys'][0]['revision'],row['revision'])
        self.assertNotIn('synthetic-draft-key',json.dumps(self.store.list_logs(self.root)))
        self.assertNotIn(SECRET,json.dumps(self.store.list_logs(self.root)))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM ai_service_keys').fetchone()[0],0)

    def test_models_access_validation_stale_requests_and_sanitized_failures(self):
        body={'base_url':'https://custom.example/v1','api_key':SECRET}
        with patch.object(ai_probes,'models',return_value=['model']) as fetch:
            self.assertEqual(self.client.post('/api/admin/ai-keys/models',json=body).status_code,401)
            self.login(self.owner)
            self.assertEqual(self.client.post('/api/admin/ai-keys/models',json=body).status_code,403)
            self.login(self.root)
            self.assertEqual(self.client.post('/api/admin/ai-keys/models',json=body,
                headers={'Origin':'https://attacker.example'}).status_code,403)
            for change in [{'base_url':'http://private.example'},{'base_url':'https://host/?key=x'},
                           {'api_key':''},{'api_key':'bad\nkey'},{'revision':'invalid'}]:
                response=self.client.post('/api/admin/ai-keys/models',json={**body,**change})
                self.assertEqual(response.status_code,422,response.text); self.assertNotIn(SECRET,response.text)
            fetch.assert_not_called()
            row=self.client.get('/api/admin/ai-keys').json()['keys'][0]
            saved={**body,'api_key':'','key_id':row['id'],'revision':'stale'}
            self.assertEqual(self.client.post('/api/admin/ai-keys/models',json=saved).status_code,409)
            fetch.assert_not_called()
        with patch.object(ai_probes,'models',side_effect=ai_probes.TransportError('http',401)):
            response=self.client.post('/api/admin/ai-keys/models',json=body)
            self.assertEqual(response.status_code,502); self.assertNotIn(SECRET,response.text)
        self.client.cookies.clear()

    def test_models_role_revocation_or_key_change_during_network_discards_result(self):
        self.login(self.root); row=self.client.get('/api/admin/ai-keys').json()['keys'][0]
        body={'base_url':SETTINGS.base_url,'key_id':row['id'],'revision':row['revision']}
        def changed(_settings, **_kwargs):
            ai_keys.update(self.store,self.root,SETTINGS,row['id'],row['revision'],usage='none')
            return ['do-not-return']
        with patch.object(ai_probes,'models',side_effect=changed):
            response=self.client.post('/api/admin/ai-keys/models',json=body)
            self.assertEqual(response.status_code,409); self.assertNotIn('do-not-return',response.text)
        def revoked(_settings, **_kwargs):
            with self.store.connect() as db:
                db.execute("UPDATE users SET role='org_admin' WHERE id=?",(self.root['id'],))
            return ['do-not-return']
        with patch.object(ai_probes,'models',side_effect=revoked):
            response=self.client.post('/api/admin/ai-keys/models',json={'base_url':SETTINGS.base_url,'api_key':SECRET})
            self.assertEqual(response.status_code,403); self.assertNotIn('do-not-return',response.text)

    def test_reasoning_level_requires_matching_upstream_capability_and_persists_into_business_calls(self):
        self.login(self.root); row=self.client.get('/api/admin/ai-keys').json()['keys'][0]
        url='/api/admin/ai-keys/'+row['id']; model=row['model']
        edit={'revision':row['revision'],'reasoning_effort':'max'}
        self.assertEqual(self.client.put(url,json=edit).status_code,422)
        data={'data':[{'id':model,'effort':{'supported_levels':['low','high','max']}}]}
        with patch.object(ai_probes,'_http_json',return_value=data):
            response=self.client.post('/api/admin/ai-keys/models',json={
                'base_url':SETTINGS.base_url,'key_id':row['id'],'revision':row['revision']})
            self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.client.put(url,json={**edit,'reasoning_effort':'medium'}).status_code,422)
        self.assertEqual(self.client.put(url,json=edit).status_code,200)
        fresh=next(key for key in self.client.get('/api/admin/ai-keys').json()['keys'] if key['name']==row['name'])
        self.assertEqual(fresh['reasoning_effort'],'max'); self.assertFalse(fresh['disable_thinking'])
        self.assertEqual(fresh['reasoning_capability']['levels'],['low','high','max'])
        effective=ai_keys.apply(replace(SETTINGS,enabled=True),Store(self.store.path),usage='knowledge')
        self.assertEqual(effective.reasoning_effort,'max'); self.assertEqual(effective.reasoning_protocol,'deepseek')
        self.assertEqual(effective.api_keys,(SECRET,))
        self.assertNotIn(SECRET,self.client.get('/api/admin/ai-keys').text)
        # The same model on another credential or URL cannot reuse this key's capability evidence.
        for change in [{'api_key':'synthetic-other-secret'},{'base_url':'https://other.example/v1'},{'model':'unknown-model'}]:
            response=self.client.put('/api/admin/ai-keys/'+fresh['id'],json={
                'revision':fresh['revision'],'reasoning_effort':'max',**change})
            self.assertEqual(response.status_code,422,response.text)
        # An upstream capability refresh that removes a saved level fences further calls.
        with patch.object(ai_probes,'_http_json',return_value={'data':[{'id':model,'effort':{'supported_levels':['low']}}]}):
            self.assertEqual(self.client.post('/api/admin/ai-keys/models',json={
                'base_url':SETTINGS.base_url,'key_id':fresh['id'],'revision':fresh['revision']}).status_code,200)
        self.assertEqual(ai_keys.apply(replace(SETTINGS,enabled=True),self.store).api_keys,())
        with patch.object(ai_probes,'run') as run:
            response=self.client.post('/api/admin/ai-keys/probe',json={'key_id':fresh['id'],'operation':'health'})
            self.assertEqual(response.status_code,422); run.assert_not_called()
        self.assertEqual(self.client.put('/api/admin/ai-keys/'+fresh['id'],json={
            'revision':fresh['revision'],'reasoning_effort':'default'}).status_code,200)
        self.assertIn(SECRET,ai_keys.apply(replace(SETTINGS,enabled=True),self.store).api_keys)

    def test_mandatory_toggle_and_unknown_reasoning_validate_even_if_client_bypasses_dropdown(self):
        self.login(self.root); row=self.client.get('/api/admin/ai-keys').json()['keys'][0]
        models=[{'id':'mandatory','reasoning':{'supported_efforts':['medium','high'],'mandatory':True}},
                {'id':'toggle','reasoning':{}},{'id':'plain','supported_parameters':['temperature']},{'id':'unknown'}]
        with patch.object(ai_probes,'_http_json',return_value={'data':models}):
            fetched=self.client.post('/api/admin/ai-keys/models',json={
                'base_url':SETTINGS.base_url,'key_id':row['id'],'revision':row['revision']})
            self.assertEqual(fetched.status_code,200,fetched.text)
        url='/api/admin/ai-keys/'+row['id']
        for model,effort in [('mandatory','none'),('toggle','high'),('plain','enabled'),('unknown','high'),('unknown','none')]:
            response=self.client.put(url,json={'revision':row['revision'],'model':model,'reasoning_effort':effort})
            self.assertEqual(response.status_code,422,response.text)
        # Explicit upstream default sends no unsupported thinking parameter.
        self.assertEqual(self.client.put(url,json={'revision':row['revision'],'model':'mandatory','usage':'knowledge','reasoning_effort':'default'}).status_code,200)
        fresh=self.client.get('/api/admin/ai-keys').json()['keys'][0]
        self.assertEqual(fresh['reasoning_effort'],'default'); self.assertFalse(fresh['disable_thinking'])
        self.assertFalse(fresh['reasoning_capability']['can_disable'])
        self.assertEqual(self.client.put('/api/admin/ai-keys/'+fresh['id'],json={
            'revision':fresh['revision'],'reasoning_effort':'high'}).status_code,200)
        effective=ai_keys.apply(replace(SETTINGS,enabled=True),self.store,usage='knowledge')
        self.assertEqual(ai_reasoning.parameters(effective),{'reasoning':{'effort':'high'}})


if __name__ == '__main__':
    unittest.main()
