"""Native provider contracts, completion boundaries, credentials and paid-call limits."""
import asyncio
import base64
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sqlite3
from threading import Thread
import unittest
from unittest.mock import patch

import httpx2 as httpx

from src import ai_protocols, ai_providers, ai_reasoning, ai_stream, ai_transport
from src.ai_transport import TransportError, chat_content, chat_request
from src.settings import AISettings
from webapp import ai_keys, ai_probes

SECRET = 'synthetic-native-key'
TEXT = '{"probe":"ok"}'


def answer(protocol, text=TEXT):
    if protocol == 'responses':
        return {'status': 'completed', 'output': [{'type': 'reasoning', 'summary': [{'text': 'private reasoning'}]},
            {'type': 'message', 'role': 'assistant', 'status': 'completed',
             'content': [{'type': 'output_text', 'text': text}]}]}
    if protocol == 'anthropic':
        return {'type': 'message', 'role': 'assistant', 'stop_reason': 'end_turn',
                'content': [{'type': 'thinking', 'thinking': 'private reasoning'}, {'type': 'text', 'text': text}]}
    return {'candidates': [{'content': {'role': 'model', 'parts': [
        {'thought': True, 'text': 'private reasoning'}, {'thought': False, 'text': text}]}, 'finishReason': 'STOP'}]}


def selected(protocol, *, local=''):
    choices = {'responses': ('openai', 'gpt-5'), 'anthropic': ('anthropic', 'claude-test'),
               'gemini': ('gemini', 'gemini-test')}
    provider, model = choices[protocol]
    settings = ai_probes.temporary(AISettings(), provider, SECRET, model)
    return replace(settings, base_url=local or settings.base_url, api_protocol=protocol)


class OpenAIReasoningTests(unittest.TestCase):
    def test_model_specific_levels_and_closing_thinking_are_not_universal(self):
        for model, levels, can_disable in [
            ('gpt-5.1', ['low', 'medium', 'high'], True),
            ('gpt-5.2', ['low', 'medium', 'high', 'xhigh'], True),
            ('gpt-5.4-mini', ['low', 'medium', 'high', 'xhigh'], True),
            ('gpt-5.5', ['low', 'medium', 'high', 'xhigh'], True),
            ('gpt-5.6-sol', ['low', 'medium', 'high', 'xhigh', 'max'], True),
            ('gpt-6-sol', ['low', 'medium', 'high', 'xhigh', 'max'], True),
            ('gpt-6-astra', ['low', 'medium', 'high', 'xhigh', 'max'], False),
            ('gpt-6.1-sol', ['low', 'medium', 'high', 'xhigh', 'max'], False),
        ]:
            with self.subTest(model=model):
                target = replace(selected('responses'), model=model)
                info = ai_providers.documented_capability(target)
                self.assertEqual(info['levels'], levels); self.assertEqual(info['can_disable'], can_disable)
                self.assertEqual(ai_reasoning.allowed(info, 'none'), can_disable)
                self.assertFalse(ai_reasoning.allowed(info, 'minimal'))
                for protocol in ('chat', 'responses'):
                    for effort in levels + (['none'] if can_disable else []):
                        body = chat_request(replace(target, api_protocol=protocol, reasoning_effort=effort,
                                                    reasoning_protocol='reasoning_effort'), [], stream=True)
                        self.assertEqual(body.get('reasoning', {}).get('effort') if protocol == 'responses' else
                                         body.get('reasoning_effort'), effort)
                        self.assertNotIn('temperature', body)

    def test_documented_snapshot_aliases_do_not_create_wildcard_capabilities(self):
        target = selected('responses')
        for model, snapshot in [('gpt-5.1', 'gpt-5.1-2025-11-13'), ('gpt-5.2', 'gpt-5.2-2025-12-11'),
                                ('gpt-5.4', 'gpt-5.4-2026-03-05'), ('gpt-5.5', 'gpt-5.5-2026-04-23')]:
            self.assertEqual(ai_providers.documented_capability(replace(target, model=model)),
                             ai_providers.documented_capability(replace(target, model=snapshot)))
        for changes in [{'model': 'gpt-5.4-2099-01-01'}, {'model': 'gpt-6.1-sol', 'base_url': 'https://proxy.example/v1'}]:
            self.assertEqual(ai_providers.documented_capability(replace(target, **changes)), {})

    def test_openai_model_list_can_expose_levels_without_reasoning_metadata(self):
        target = replace(selected('responses'), model='gpt-6.1-sol')
        with patch.object(ai_probes, '_http_json', return_value={'data': [{'id': 'gpt-6.1-sol'}]}):
            info = ai_probes.models(target, with_capabilities=True)['capabilities']['gpt-6.1-sol']
        self.assertIn('max', info['levels']); self.assertFalse(info['can_disable'])

    def test_unknown_cached_capabilities_use_documented_levels_and_keep_context_limits(self):
        target = replace(selected('responses'), model='gpt-5.4')
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TABLE ai_service_keys(id TEXT PRIMARY KEY)')
            ai_keys.migrate(db)
            unknown = {**ai_probes.reasoning_capability({}), 'context_window': 64000, 'max_output_tokens': 8192}
            ai_keys.save_capabilities(db, target, {'gpt-5.4': unknown})
            info = ai_keys.capability(db, target)
            self.assertIn('xhigh', info['levels']); self.assertEqual(info['context_window'], 64000)
            ai_keys.save_capabilities(db, target, {'gpt-5.4': ai_probes.reasoning_capability({'reasoning': False})})
            self.assertEqual(ai_keys.capability(db, target)['state'], 'unsupported')

    def test_non_reasoning_model_and_responses_only_models_have_explicit_constraints(self):
        target = replace(selected('responses'), model='gpt-4.1')
        info = ai_probes.model_capability(target, {'reasoning': {'supported_efforts': ['high']}})
        self.assertEqual(info['state'], 'unsupported'); self.assertFalse(ai_reasoning.allowed(info, 'high'))
        self.assertNotIn('reasoning', chat_request(target, []))
        for model in ('gpt-5.2-pro', 'gpt-5.4-pro', 'gpt-5.5-pro'):
            target = replace(selected('responses'), model=model)
            self.assertEqual(ai_providers.documented_capability(target)['levels'], ['medium', 'high', 'xhigh'])
            self.assertEqual(target.problem(), '')
            for protocol in ('auto', 'chat'):
                wrong = replace(target, api_protocol=protocol)
                self.assertIn('Responses', wrong.problem())
                self.assertEqual(ai_providers.documented_capability(wrong), {})


class NativeReasoningTests(unittest.TestCase):
    def test_claude_levels_thinking_modes_and_mandatory_thinking_are_model_specific(self):
        for model, levels, can_disable in [
            ('claude-opus-5-5', ['low', 'medium', 'high', 'xhigh', 'max'], False),
            ('claude-sonnet-5-5', ['low', 'medium', 'high', 'xhigh', 'max'], False),
            ('claude-opus-4-7', ['low', 'medium', 'high', 'xhigh', 'max'], True),
            ('claude-sonnet-4-6', ['low', 'medium', 'high', 'max'], True),
            ('claude-opus-4-5-20251101', ['low', 'medium', 'high'], True),
            ('claude-haiku-4-5', [], True),
        ]:
            target = replace(selected('anthropic'), model=model)
            info = ai_providers.documented_capability(target)
            self.assertEqual(info['levels'], levels); self.assertEqual(info['can_disable'], can_disable)
            for effort in levels or ['enabled']:
                body = chat_request(replace(target, reasoning_effort=effort, reasoning_protocol=info['protocol']), [])
                self.assertEqual(body['thinking']['type'], 'adaptive' if info['protocol'] == 'anthropic_adaptive' else 'enabled')
                if levels:
                    self.assertEqual(body['output_config'], {'effort': effort})
                self.assertNotIn('reasoning_effort', body)
            if can_disable:
                body = chat_request(replace(target, reasoning_effort='none', reasoning_protocol=info['protocol']), [])
                self.assertEqual(body['thinking'], {'type': 'disabled'}); self.assertNotIn('output_config', body)

    def test_claude_declared_effort_levels_are_parsed_without_inventing_other_levels(self):
        target = replace(selected('anthropic'), model='future-claude')
        row = {'capabilities': {'thinking': {'supported': True, 'types': {
            'adaptive': {'supported': True}, 'disabled': {'supported': False}}}, 'effort': {
            'supported': True, 'low': {'supported': True}, 'max': {'supported': True},
            'xhigh': {'supported': False}, 'minimal': {'supported': True}}}}
        info = ai_probes.model_capability(target, row)
        self.assertEqual(info['levels'], ['low', 'max']); self.assertFalse(info['can_disable'])
        body = chat_request(replace(target, reasoning_effort='max', reasoning_protocol=info['protocol']), [])
        self.assertEqual(body['output_config'], {'effort': 'max'})
        row['capabilities']['thinking']['supported'] = False
        info = ai_probes.model_capability(target, row)
        self.assertEqual(info['protocol'], 'anthropic_effort')
        body = chat_request(replace(target, reasoning_effort='low', reasoning_protocol=info['protocol']), [])
        self.assertNotIn('thinking', body); self.assertEqual(body['output_config'], {'effort': 'low'})

    def test_missing_or_null_claude_metadata_uses_docs_but_explicit_effort_denial_does_not(self):
        target = replace(selected('anthropic'), model='claude-opus-5-5')
        self.assertIn('max', ai_probes.model_capability(target, {'capabilities': None})['levels'])
        row = {'capabilities': {'thinking': {'supported': True, 'types': {'adaptive': {'supported': True},
            'disabled': {'supported': True}}}}}
        info = ai_probes.model_capability(target, row)
        self.assertIn('max', info['levels']); self.assertFalse(info['can_disable'])
        row['capabilities']['effort'] = {'supported': False}
        info = ai_probes.model_capability(target, row)
        self.assertEqual(info['levels'], []); self.assertTrue(info['effort_declared'])
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row; db.execute('CREATE TABLE ai_service_keys(id TEXT PRIMARY KEY)'); ai_keys.migrate(db)
            old = {'state': 'toggle', 'levels': [], 'can_enable': True, 'can_disable': True, 'protocol': 'anthropic_adaptive'}
            ai_keys.save_capabilities(db, target, {target.model: old})
            self.assertIn('max', ai_keys.capability(db, target)['levels'])
            self.assertFalse(ai_keys.capability(db, target)['can_disable'])
            ai_keys.save_capabilities(db, target, {target.model: info})
            self.assertEqual(ai_keys.capability(db, target)['levels'], [])

    def test_gemini_native_levels_budgets_and_model_prefix_are_not_interchanged(self):
        for model, levels in [('gemini-4-argon', ['low', 'medium', 'high']),
                              ('gemini-3.8-flash', ['low', 'medium', 'high']),
                              ('gemini-3.6-flash', ['minimal', 'low', 'medium', 'high']),
                              ('gemini-3-pro-preview', ['low', 'high'])]:
            target = replace(selected('gemini'), model=model)
            info = ai_providers.documented_capability(target)
            self.assertEqual(info['levels'], levels); self.assertFalse(info['can_disable'])
            self.assertEqual(ai_providers.documented_capability(replace(target, model='models/' + model)), info)
            for effort in levels:
                body = chat_request(replace(target, reasoning_effort=effort, reasoning_protocol=info['protocol']), [])
                self.assertEqual(body['generationConfig']['thinkingConfig'], {'thinkingLevel': effort.upper()})
                self.assertNotIn('thinking', body)
        for model in ('gemini-2.5-flash', 'gemini-2.5-pro'):
            target = replace(selected('gemini'), model=model)
            info = ai_providers.documented_capability(target)
            self.assertEqual(info['levels'], []); self.assertEqual(info['can_disable'], model.endswith('flash'))
            body = chat_request(replace(target, reasoning_effort='enabled', reasoning_protocol=info['protocol']), [])
            self.assertEqual(body['generationConfig']['thinkingConfig'], {'thinkingBudget': -1})
        target = replace(selected('gemini'), model='gemini-2.5-flash', reasoning_effort='none', reasoning_protocol='gemini_budget')
        self.assertEqual(chat_request(target, [])['generationConfig']['thinkingConfig'], {'thinkingBudget': 0})
        legacy = replace(target, reasoning_effort='', reasoning_protocol='', disable_thinking=True)
        self.assertEqual(chat_request(legacy, [])['generationConfig']['thinkingConfig'], {'thinkingBudget': 0})
        for provider, protocol, model in [('gemini', 'gemini', 'gemini-4-argon'),
                                           ('anthropic', 'anthropic', 'claude-opus-5-5')]:
            target = replace(selected(protocol), model=model)
            self.assertEqual(ai_providers.documented_capability(replace(target, api_protocol='chat')), {})
            self.assertEqual(ai_providers.documented_capability(replace(target, base_url='https://proxy.example/v1')), {})
            self.assertEqual(ai_providers.documented_capability(replace(target, api_protocol='auto')),
                             ai_providers.PROVIDERS[provider]['model_profiles'][model])


class Handler(BaseHTTPRequestHandler):
    calls, responses = [], []

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.respond(None)

    def do_POST(self):
        self.respond(json.loads(self.rfile.read(int(self.headers['Content-Length']))))

    def respond(self, body):
        type(self).calls.append((self.path, dict(self.headers), body))
        status, data = type(self).responses.pop(0)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        if status == 302:
            self.send_header('Location', '/must-not-follow')
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


class NativeHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()
        cls.local = f'http://127.0.0.1:{cls.server.server_port}/v1'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.thread.join(); cls.server.server_close()

    def setUp(self):
        Handler.calls, Handler.responses = [], []
        ai_transport._key_failures.clear()

    def test_native_sync_and_health_use_correct_path_headers_and_visible_text(self):
        for protocol in ('responses', 'anthropic', 'gemini'):
            target = selected(protocol, local=self.local)
            Handler.responses = [(200, answer(protocol)), (200, answer(protocol))]
            Handler.calls = []
            self.assertEqual(chat_content(target, [{'role': 'user', 'content': 'Return JSON'}], 5), TEXT)
            result = ai_probes.run(target, 'health')
            self.assertEqual(result['status'], 'ok', result)
            self.assertEqual(len(Handler.calls), 2)
            for path, headers, body in Handler.calls:
                self.assertNotIn(SECRET, path)
                self.assertNotIn(SECRET, json.dumps(body))
                if protocol == 'gemini':
                    self.assertEqual(path, '/v1/models/gemini-test:generateContent')
                    self.assertEqual(headers['X-Goog-Api-Key'], SECRET)
                    self.assertNotIn('Authorization', headers)
                    self.assertEqual(body['generationConfig']['responseMimeType'], 'application/json')
                else:
                    self.assertEqual(headers['Authorization'], 'Bearer ' + SECRET)
                    self.assertEqual(path, '/v1/' + ('responses' if protocol == 'responses' else 'messages'))
                if protocol == 'responses':
                    self.assertIs(body['store'], False); self.assertIn('max_output_tokens', body)
                    self.assertNotIn('messages', body); self.assertNotIn('response_format', body)
                if protocol == 'anthropic':
                    self.assertEqual(headers['Anthropic-Version'], '2026-10-21')
                    self.assertNotIn('response_format', body)

    def test_official_openai_chat_parameters_and_responses_reasoning(self):
        chat = replace(selected('responses'), api_protocol='chat', reasoning_effort='high', reasoning_protocol='reasoning_effort')
        payload = chat_request(chat, [])
        self.assertEqual(payload['max_completion_tokens'], 8192)
        self.assertEqual(payload['reasoning_effort'], 'high')
        self.assertNotIn('max_tokens', payload); self.assertNotIn('temperature', payload)
        self.assertNotIn('thinking', payload); self.assertFalse(payload['store'])
        payload = chat_request(replace(chat, api_protocol='responses'), [])
        self.assertEqual(payload['reasoning'], {'effort': 'high'})
        self.assertEqual(payload['text'], {'format': {'type': 'json_object'}})
        self.assertEqual(ai_protocols.generation_limit(payload), 8192)

    def test_native_reasoning_settings_reach_both_real_http_business_and_health_requests(self):
        for protocol, model, mode, expected in [
            ('anthropic', 'claude-opus-5-5', 'max', {'output_config': {'effort': 'max'}, 'thinking': {'type': 'adaptive'}}),
            ('anthropic', 'claude-sonnet-4-6', 'max', {'output_config': {'effort': 'max'}, 'thinking': {'type': 'adaptive'}}),
            ('gemini', 'gemini-4-argon', 'high', {'thinkingLevel': 'HIGH'}),
            ('gemini', 'gemini-3.6-flash', 'minimal', {'thinkingLevel': 'MINIMAL'}),
            ('gemini', 'gemini-2.5-flash', 'none', {'thinkingBudget': 0}),
        ]:
            target = replace(selected(protocol), model=model)
            info = ai_providers.documented_capability(target)
            target = replace(target, base_url=self.local, reasoning_effort=mode, reasoning_protocol=info['protocol'])
            Handler.calls, Handler.responses = [], [(200, answer(protocol)), (200, answer(protocol))]
            self.assertEqual(chat_content(target, [], 5), TEXT)
            self.assertEqual(ai_probes.run(target, 'health')['status'], 'ok')
            for _, _, body in Handler.calls:
                if protocol == 'gemini':
                    self.assertEqual(body['generationConfig']['thinkingConfig'], expected)
                else:
                    for key, value in expected.items():
                        self.assertEqual(body[key], value)
                self.assertNotIn('reasoning_effort', body)

    def test_text_and_embedded_images_preserve_system_and_conversation_roles(self):
        data = base64.b64encode(b'synthetic-page-image').decode()
        messages = [{'role': 'system', 'content': 'Return JSON'}, {'role': 'user', 'content': [
            {'type': 'text', 'text': 'Read this page'}, {'type': 'image_url',
             'image_url': {'url': 'data:image/png;base64,' + data}}]},
            {'role': 'assistant', 'content': 'Previous answer'}, {'role': 'user', 'content': 'Continue'}]
        for protocol in ('responses', 'anthropic', 'gemini'):
            body = chat_request(selected(protocol), messages)
            encoded = json.dumps(body)
            self.assertIn(data, encoded); self.assertIn('Return JSON', encoded)
            self.assertIn('Previous answer', encoded); self.assertIn('Continue', encoded)
            self.assertEqual(ai_protocols.generation_limit(body), 8192)
            if protocol == 'gemini':
                self.assertEqual(body['contents'][1]['role'], 'model')
                self.assertEqual(body['contents'][0]['parts'][1]['inlineData']['mimeType'], 'image/png')
            elif protocol == 'anthropic':
                self.assertEqual(body['messages'][0]['content'][1]['source']['type'], 'base64')
            else:
                self.assertEqual(body['input'][1]['content'][1]['type'], 'input_image')
                self.assertEqual(body['input'][2], {'role': 'assistant', 'content': [
                    {'type': 'input_text', 'text': 'Previous answer'}]})

    def test_rejections_truncation_and_malformed_native_replies_never_retry_or_echo(self):
        for protocol in ('responses', 'anthropic', 'gemini'):
            settings = replace(selected(protocol, local=self.local), backup_api_keys=('synthetic-backup',))
            for status, data in [(400, {'error': SECRET}), (429, {'error': SECRET}),
                                 (500, {'error': SECRET}), (302, {'error': SECRET}), (200, [SECRET])]:
                Handler.calls, Handler.responses = [], [(status, data)]
                with self.assertRaises(TransportError) as raised:
                    chat_content(settings, [], 5)
                self.assertEqual(len(Handler.calls), 1)
                self.assertNotIn(SECRET, str(raised.exception))
            data = answer(protocol)
            if protocol == 'responses':
                data.update(status='incomplete', incomplete_details={'reason': 'max_output_tokens'})
            elif protocol == 'anthropic':
                data['stop_reason'] = 'max_tokens'
            else:
                data['candidates'][0]['finishReason'] = 'MAX_TOKENS'
            Handler.calls, Handler.responses = [], [(200, data)]
            with self.assertRaises(TransportError) as raised:
                chat_content(settings, [], 5)
            self.assertEqual(raised.exception.kind, 'incomplete')
            self.assertEqual(raised.exception.finish_reason, 'length')
            self.assertEqual(len(Handler.calls), 1)

    def test_only_explicit_key_rejection_tries_next_key_at_same_endpoint(self):
        for protocol in ('responses', 'anthropic', 'gemini'):
            ai_transport._key_failures.clear()
            settings = replace(selected(protocol, local=self.local), backup_api_keys=('synthetic-backup',))
            Handler.calls, Handler.responses = [], [(401, {'error': SECRET}), (200, answer(protocol))]
            self.assertEqual(chat_content(settings, [], 5), TEXT)
            self.assertEqual(len(Handler.calls), 2)
            self.assertEqual(Handler.calls[0][0], Handler.calls[1][0])
            self.assertIn('synthetic-backup', json.dumps(Handler.calls[1][1]))

    def test_native_model_pagination_uses_header_auth_and_retains_only_safe_metadata(self):
        target = selected('gemini', local=self.local)
        Handler.responses = [(200, {'models': [{'name': 'models/gemini-test',
            'supportedGenerationMethods': ['generateContent'], 'inputTokenLimit': 32768, 'outputTokenLimit': 8192}],
            'nextPageToken': 'cursor-with-space next'}), (200, {'models': [
                {'name': 'models/embedding-test', 'supportedGenerationMethods': ['embedContent']} ]})]
        result = ai_probes.models(target, with_capabilities=True)
        self.assertEqual(result['models'], ['gemini-test'])
        self.assertEqual(result['capabilities']['gemini-test']['max_output_tokens'], 8192)
        self.assertIn('pageToken=cursor-with-space+next', Handler.calls[1][0])
        self.assertTrue(all(call[1]['X-Goog-Api-Key'] == SECRET and SECRET not in call[0] for call in Handler.calls))
        Handler.calls = []
        Handler.responses = [(200, {'data': [{'id': 'claude-test', 'max_input_tokens': 64000, 'max_tokens': 8192,
            'capabilities': {'thinking': {'supported': True, 'types': {'adaptive': {'supported': True},
                'disabled': {'supported': False}}}}}], 'has_more': True, 'last_id': 'next-model'}),
            (200, {'data': [], 'has_more': False})]
        result = ai_probes.models(selected('anthropic', local=self.local), with_capabilities=True)
        self.assertFalse(result['capabilities']['claude-test']['can_disable'])
        self.assertEqual(result['capabilities']['claude-test']['protocol'], 'anthropic_adaptive')
        self.assertIn('after_id=next-model', Handler.calls[1][0])
        self.assertEqual(Handler.calls[0][1]['Anthropic-Version'], '2026-10-21')

    def test_models_reject_repeated_cursors_and_do_not_hide_authentication_failures(self):
        Handler.responses = [(200, {'models': [], 'nextPageToken': 'same'})] * 2
        with self.assertRaises(TransportError) as raised:
            ai_probes.models(selected('gemini', local=self.local))
        self.assertEqual(raised.exception.kind, 'schema'); self.assertEqual(len(Handler.calls), 2)
        Handler.responses = [(401, {'error': SECRET})]
        with self.assertRaises(TransportError) as raised:
            ai_probes.models(selected('anthropic', local=self.local))
        self.assertEqual(raised.exception.status, 401)

    def test_legacy_configuration_and_custom_routes_are_not_silently_migrated(self):
        legacy = AISettings(enabled=True, api_key=SECRET, base_url='https://api.openai.com/v1', model='gpt-5')
        self.assertEqual(ai_protocols.resolve(legacy), 'chat')
        self.assertEqual(ai_protocols.resolve(selected('responses')), 'responses')
        custom = replace(legacy, base_url='https://custom.example/v1')
        self.assertEqual(chat_request(custom, [])['max_tokens'], 8192)
        self.assertEqual(ai_protocols.resolve(replace(selected('anthropic'), api_protocol='chat')), 'chat')
        for protocol in ('responses', 'anthropic', 'gemini'):
            bad = [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'https://external.example/image.png'}}]}]
            with self.assertRaises(TransportError):
                chat_request(selected(protocol), bad)
        with self.assertRaises(TransportError):
            chat_request(replace(selected('gemini'), model='../wrong?key=secret'), [])

    def test_native_thinking_metadata_and_budgets_do_not_borrow_other_protocols(self):
        target = replace(selected('anthropic'), reasoning_effort='enabled', reasoning_protocol='anthropic')
        body = chat_request(target, [], max_tokens=1536)
        self.assertEqual(body['thinking']['budget_tokens'], 1535)
        with self.assertRaises(TransportError):
            chat_request(target, [], max_tokens=1024)
        for protocol in ('responses', 'anthropic', 'gemini'):
            info = ai_probes.model_capability(selected(protocol, local=self.local), {'reasoning': {'supported_efforts': ['high']}})
            self.assertEqual(info['state'], 'unknown')


def events(protocol, text='你好', *, stop=True):
    if protocol == 'responses':
        rows = [{'type': 'response.reasoning_text.delta', 'delta': 'private reasoning'},
                {'type': 'response.output_text.delta', 'delta': text}]
        if stop:
            rows.append({'type': 'response.completed', 'response': answer(protocol, text)})
    elif protocol == 'anthropic':
        rows = [{'type': 'content_block_delta', 'delta': {'type': 'thinking_delta', 'thinking': 'private reasoning'}},
                {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': text}},
                {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}}]
        if stop:
            rows.append({'type': 'message_stop'})
    else:
        data = answer('gemini', text)
        if not stop:
            data['candidates'][0].pop('finishReason')
        rows = [data]
    return ''.join('data: ' + json.dumps(row, ensure_ascii=False) + '\r\n\r\n' for row in rows).encode()


class Chunked(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data, self.closed = data, False

    async def __aiter__(self):
        for start in range(0, len(self.data), 7):
            await asyncio.sleep(0)
            yield self.data[start:start+7]

    async def aclose(self):
        self.closed = True


class NativeStreamTests(unittest.IsolatedAsyncioTestCase):
    async def consume(self, protocol, data, settings=None):
        stream, calls = Chunked(data), []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=stream)
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(ai_stream.httpx, 'AsyncClient', return_value=client):
            result = ''.join([part async for part in ai_stream.chat_stream(settings or selected(protocol), [], max_tokens=8192)])
        return result, calls, stream

    async def test_native_streaming_transmits_claude_effort_and_gemini_levels(self):
        for protocol, model, effort in [('anthropic', 'claude-opus-5-5', 'xhigh'),
                                         ('gemini', 'gemini-3.6-flash', 'minimal')]:
            target = replace(selected(protocol), model=model)
            info = ai_providers.documented_capability(target)
            target = replace(target, reasoning_effort=effort, reasoning_protocol=info['protocol'])
            result, calls, stream = await self.consume(protocol, events(protocol), target)
            self.assertEqual(result, '你好'); self.assertTrue(stream.closed); self.assertEqual(len(calls), 1)
            body = json.loads(calls[0].content)
            if protocol == 'anthropic':
                self.assertEqual(body['output_config'], {'effort': 'xhigh'})
                self.assertEqual(body['thinking'], {'type': 'adaptive'})
            else:
                self.assertEqual(body['generationConfig']['thinkingConfig'], {'thinkingLevel': 'MINIMAL'})

    async def test_native_streaming_handles_split_unicode_and_provider_terminal_events(self):
        for protocol in ('responses', 'anthropic', 'gemini'):
            result, calls, stream = await self.consume(protocol, events(protocol))
            self.assertEqual(result, '你好'); self.assertEqual(len(calls), 1); self.assertTrue(stream.closed)
            self.assertNotIn(SECRET, str(calls[0].url))
            if protocol == 'gemini':
                self.assertIn(':streamGenerateContent?alt=sse', str(calls[0].url))
                self.assertEqual(calls[0].headers['x-goog-api-key'], SECRET)

    async def test_missing_terminal_event_is_never_a_success(self):
        for protocol in ('responses', 'anthropic', 'gemini'):
            with self.assertRaises(TransportError) as raised:
                await self.consume(protocol, events(protocol, stop=False))
            self.assertEqual(raised.exception.kind, 'incomplete')

    async def test_stopping_a_native_stream_closes_connection_without_replaying(self):
        for protocol in ('responses', 'anthropic', 'gemini'):
            stream, calls = Chunked(events(protocol)), []
            def handler(request):
                calls.append(request)
                return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=stream)
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            with patch.object(ai_stream.httpx, 'AsyncClient', return_value=client):
                source = ai_stream.chat_stream(selected(protocol), [], max_tokens=8192)
                self.assertEqual(await anext(source), '你好')
                await source.aclose()
            self.assertTrue(stream.closed); self.assertEqual(len(calls), 1)

    async def test_native_refusal_length_errors_and_non_json_events_are_rejected(self):
        for protocol, data in [('responses', {'type': 'response.incomplete'}),
                               ('anthropic', {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}}),
                               ('gemini', {'candidates': [{'finishReason': 'SAFETY'}]})]:
            with self.assertRaises(TransportError) as raised:
                await self.consume(protocol, ('data: ' + json.dumps(data) + '\n\n').encode())
            self.assertEqual(raised.exception.kind, 'incomplete')
        with self.assertRaises(TransportError) as raised:
            await self.consume('responses', b'data: not-json\n\n')
        self.assertEqual(raised.exception.kind, 'schema')


if __name__ == '__main__':
    unittest.main()
