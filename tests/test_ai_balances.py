"""Cloud billing: official signing vectors, exact amounts and bounded diagnostics."""
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from webapp import ai_balances, ai_probes
from src.ai_providers import PROVIDERS, balance_info
from src.settings import AISettings
from src.ai_transport import TransportError

CREDENTIAL = {'access_key_id': 'synthetic-cloud-id', 'access_key_secret': 'synthetic-cloud-secret'}
NOW = datetime(2025, 3, 29, 18, 9, 37, tzinfo=UTC)


class CloudBalanceTests(unittest.TestCase):
    def test_official_rpc_and_volcengine_signature_vectors(self):
        # Alibaba's public RPC signature example (GET DescribeDedicatedHosts).
        params = {'AccessKeyId': 'testid', 'Action': 'DescribeDedicatedHosts', 'Format': 'JSON',
                  'RegionId': 'cn-beijing', 'SignatureMethod': 'HMAC-SHA1',
                  'SignatureNonce': 'edb2b34af0af9a6d14deaf7c1a5315eb', 'SignatureVersion': '1.0',
                  'Timestamp': '2023-03-13T08:34:30Z', 'Version': '2014-05-26'}
        self.assertEqual(ai_balances._rpc_signature(params, 'testsecret', 'GET'), '9NaGiOspFP5UPcwX8Iwt2YJXXuk=')
        # Volcengine billing GET signing vector with synthetic credentials.
        req = ai_balances.request('volcengine', {
            'access_key_id': 'unit-test-volcengine-id',
            'access_key_secret': 'unit-test-volcengine-signing-secret'}, now=NOW)
        self.assertEqual(req.get_header('Authorization'),
                         'HMAC-SHA256 Credential=unit-test-volcengine-id/20250329/cn-beijing/billing/request, '
                         'SignedHeaders=host;x-date, Signature='
                         '8c97c828cc8165eb8ec09eaf909b60803fa3e96bfb63875610a3589b16b0cd91')

    def test_all_requests_pin_vendor_host_read_action_and_separate_secrets(self):
        for protocol, cloud in ai_balances.CLOUDS.items():
            with self.subTest(protocol=protocol):
                req = ai_balances.request(protocol, CREDENTIAL, now=NOW, nonce='test-nonce')
                self.assertEqual(urlsplit(req.full_url).hostname, cloud['host'])
                self.assertEqual(urlsplit(req.full_url).scheme, 'https')
                self.assertNotIn(CREDENTIAL['access_key_secret'], req.full_url + repr(req.header_items()) + repr(req.data))
                self.assertNotIn('Bearer', repr(req.header_items()))
                if protocol == 'aliyun':
                    params = parse_qs(req.data.decode())
                    self.assertEqual(params['Action'], ['QueryAccountBalance'])
                    self.assertEqual(params['SignatureNonce'], ['test-nonce'])
                    self.assertNotIn('?', req.full_url)
                elif protocol == 'baidu':
                    self.assertEqual(urlsplit(req.full_url).path, '/v1/finance/cash/balance')
                    self.assertTrue(req.get_header('Authorization').startswith('bce-auth-v1/'))
                    self.assertIn('/host;x-bce-date/', req.get_header('Authorization'))
                    self.assertEqual(req.data, b'{}')
                elif protocol == 'tencent':
                    self.assertEqual(req.get_header('X-tc-action'), 'DescribeAccountBalance')
                    self.assertIn('/billing/tc3_request', req.get_header('Authorization'))
                    self.assertEqual(req.data, b'{}')
                else:
                    self.assertEqual(req.get_method(), 'GET')
                    self.assertEqual(parse_qs(urlsplit(req.full_url).query)['Action'], ['QueryBalanceAcct'])

    def test_baidu_signing_key_matches_public_authentication_vector(self):
        prefix = 'bce-auth-v1/' + 'a' * 32 + '/2015-04-27T08:23:49Z/1800'
        signing_key = ai_balances._hmac(('b' * 32).encode(), prefix).hex()
        self.assertEqual(signing_key, '1d5ce5f464064cbee060330d973218821825ac6952368a482a592e6615aef479')
        canonical = ('PUT\n/v1/test/myfolder/readme.txt\npartNumber=9&uploadId=a44cc9bab11cbd156984767aad637851\n'
                     'content-length:8\ncontent-md5:NFzcPqhviddjRNnSOGo4rw%3D%3D\ncontent-type:text%2Fplain\n'
                     'host:bj.bcebos.com\nx-bce-date:2015-04-27T08%3A23%3A49Z')
        self.assertEqual(ai_balances._hmac(signing_key.encode(), canonical).hex(),
                         'd74a04362e6a848f5b39b15421cb449427f419c95a480fd6b8cf9fc783e2999e')

    def test_exact_amounts_currencies_and_cloud_scope(self):
        examples = [
            ('aliyun', {'Success': True, 'Code': '200', 'Data': {'Currency': 'CNY', 'AvailableAmount': '1,234.5678',
                'AvailableCashAmount': '-2.30', 'CreditAmount': '1236.8678'}}, '1234.5678', '-2.30'),
            ('baidu', {'cashBalance': Decimal('850.000012')}, '850.000012', '850.000012'),
            ('tencent', {'Response': {'RealBalance': Decimal('12345.67'), 'CashAccountBalance': -100}}, '123.4567', '-1'),
            ('volcengine', {'ResponseMetadata': {}, 'Result': {'AvailableBalance': '77.01', 'CashBalance': '83.01',
                'CreditLimit': '0.01', 'FreezeAmount': '5.01'}}, '77.01', '83.01')]
        for protocol, data, total, cash in examples:
            with self.subTest(protocol=protocol):
                result = ai_balances.response(protocol, data, ai_probes._amount)
                self.assertEqual(result['scope'], 'account')
                self.assertEqual(result['balances'][0]['currency'], 'CNY')
                self.assertEqual(result['balances'][0]['total'], total)
                self.assertEqual(result['balances'][0]['cash'], cash)
                self.assertIn(ai_balances.CLOUDS[protocol]['host'], result['source'])
        result = ai_balances.response('baidu', {'cashBalance': '-0.01'}, ai_probes._amount)
        self.assertFalse(result['available'])

    def test_errors_and_invalid_balances_never_become_zero_or_leak_messages(self):
        for protocol, data, kind in [
            ('aliyun', {'Success': False, 'Code': 'NoPermission', 'Message': CREDENTIAL['access_key_secret']}, 'forbidden'),
            ('baidu', {'code': 'SignatureDoesNotMatch', 'message': CREDENTIAL['access_key_secret']}, 'invalid_key'),
            ('tencent', {'Response': {'Error': {'Code': 'RequestExpired'}}}, 'clock_skew'),
            ('volcengine', {'ResponseMetadata': {'Error': {'Code': 'ThrottlingException'}}}, 'rate_limited')]:
            with self.assertRaises(TransportError) as raised:
                ai_balances.response(protocol, data, ai_probes._amount)
            self.assertEqual(raised.exception.kind, kind)
            self.assertNotIn(CREDENTIAL['access_key_secret'], str(raised.exception))
        for raw in (None, True, 'NaN', 'Infinity', '1,2', {}, '1e999'):
            with self.assertRaises((ValueError, TypeError, InvalidOperation)):
                ai_balances.response('baidu', {'cashBalance': raw}, ai_probes._amount)

    def test_credentials_validation_binding_and_missing_credentials_skip_network(self):
        credential = ai_balances.credentials(CREDENTIAL, 'aliyun')
        self.assertEqual(ai_balances.credentials(None, 'aliyun', credential), credential)
        self.assertEqual(ai_balances.credentials(None, 'baidu', credential), {})
        self.assertEqual(ai_balances.credentials(None, 'disabled', credential), credential)
        self.assertEqual(ai_balances.credentials(None, 'aliyun', credential, clear=True), {})
        for value in ({'access_key_id': 'id'}, {**CREDENTIAL, 'access_key_id': 'bad\nheader'},
                      {**CREDENTIAL, 'access_key_secret': 'secret 空格'}, {**CREDENTIAL, 'extra': 'value'}):
            with self.assertRaises(ValueError):
                ai_balances.credentials(value, 'aliyun')
        with patch.object(ai_balances, 'query') as query:
            for provider in ('dashscope', 'qianfan', 'hunyuan', 'tokenhub', 'volcengine'):
                target = AISettings(enabled=True, base_url=PROVIDERS[provider]['base_url'], model='model', api_key='synthetic-model-key')
                info = balance_info(target)
                self.assertTrue(info['balance_credentials_required'])
                self.assertEqual(ai_probes.run(target, 'balance')['status'], 'needs_credentials')
            query.assert_not_called()

    def test_network_is_bounded_no_redirect_no_retry_and_http_errors_are_sanitized(self):
        credential = ai_balances.credentials(CREDENTIAL, 'baidu')
        with patch.object(ai_balances, 'build_opener') as build:
            build.return_value.open.return_value = BytesIO(b'{"cashBalance":850.000012}')
            result = ai_probes.run(AISettings(base_url='https://model.example/v1', api_key='model-key'),
                                   'balance', 'baidu', balance_credentials=credential)
            self.assertEqual(result['balances'][0]['total'], '850.000012')
            self.assertEqual(build.return_value.open.call_args.kwargs['timeout'], 20)
            request = build.return_value.open.call_args.args[0]
            self.assertEqual(urlsplit(request.full_url).hostname, 'billing.baidubce.com')
            build.return_value.open.side_effect = HTTPError(request.full_url, 403, 'error', {}, BytesIO(
                json.dumps({'code': 'AccessDenied', 'message': CREDENTIAL['access_key_secret']}).encode()))
            result = ai_probes.run(AISettings(), 'balance', 'baidu', balance_credentials=credential)
            self.assertEqual(result['status'], 'forbidden')
            self.assertEqual(result['http_status'], 403)
            self.assertNotIn(CREDENTIAL['access_key_secret'], json.dumps(result))
            build.return_value.open.side_effect = URLError(TimeoutError())
            with self.assertRaises(TransportError) as error:
                ai_balances.query('baidu', credential, ai_probes._amount)
            self.assertEqual(error.exception.kind, 'timeout')
            self.assertEqual(build.return_value.open.call_count, 3)


if __name__ == '__main__':
    unittest.main()
