"""Read-only cloud balance requests, isolated from model credentials and URLs."""
import base64
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import hmac
import json
import re
import secrets
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener

from src.ai_transport import NoRedirect, TransportError

CLOUDS = {
    'aliyun': {'name': '阿里云账户余额', 'host': 'business.aliyuncs.com',
               'console': 'https://usercenter2.aliyun.com/',
               'permission': 'bss:DescribeAcccount',
               'docs': 'https://help.aliyun.com/zh/user-center/developer-reference/api-bssopenapi-2017-12-14-queryaccountbalance'},
    'baidu': {'name': '百度智能云账户余额', 'host': 'billing.baidubce.com',
              'console': 'https://console.bce.baidu.com/billing/',
              'permission': '账户余额查询的只读权限',
              'docs': 'https://cloud.baidu.com/doc/Finance/s/Skhtyytwu'},
    'tencent': {'name': '腾讯云账户余额', 'host': 'billing.tencentcloudapi.com',
                'console': 'https://console.cloud.tencent.com/expense/overview',
                'permission': 'finance:DescribeAccountBalance',
                'docs': 'https://cloud.tencent.com/document/api/555/20253'},
    'volcengine': {'name': '火山引擎账户余额', 'host': 'billing.volcengineapi.com',
                   'console': 'https://console.volcengine.com/finance/overview/',
                   'permission': 'billing:QueryBalanceAcct',
                   'docs': 'https://docs.volcengine.com/docs/billing-center/query-balance-acct-query-user-account-balance-information?lang=zh'},
}


def credentials(value, protocol, previous=None, *, clear=False):
    """Blank edits retain only credentials bound to the same billing provider."""
    if clear:
        if value:
            raise ValueError('清除凭证时不能同时填写新凭证。')
        return {}
    if not value:
        return previous if previous and (previous.get('provider') == protocol or protocol == 'disabled') else {}
    if protocol not in CLOUDS or not isinstance(value, dict) or set(value) != {'access_key_id', 'access_key_secret'}:
        raise ValueError('请先选择云账户余额协议，再填写完整的独立查询凭证。')
    result = {'provider': protocol}
    for key in ('access_key_id', 'access_key_secret'):
        text = value[key]
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 256 or not text.strip().isascii() or any(
                char.isspace() or ord(char) < 33 or ord(char) > 126 for char in text.strip()):
            raise ValueError('请完整填写有效的 AccessKey ID 和 Secret；只填其中一项无法保存。')
        result[key] = text.strip()
    return result


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _hmac(key, value):
    return hmac.new(key, value.encode(), hashlib.sha256).digest()


def _rpc_signature(params, secret, method='POST'):
    canonical = urlencode(sorted(params.items()), quote_via=quote, safe='~')
    text = method + '&%2F&' + quote(canonical, safe='~')
    return base64.b64encode(hmac.new((secret + '&').encode(), text.encode(), hashlib.sha1).digest()).decode()


def request(protocol, credential, *, now=None, nonce=None):
    """Only fixed vendor billing endpoints and read operations are permitted."""
    credential = credentials({key: credential[key] for key in ('access_key_id', 'access_key_secret')}, protocol)
    now = now or datetime.now(UTC)
    key_id, secret = credential['access_key_id'], credential['access_key_secret']
    host = CLOUDS[protocol]['host']
    headers = {'Host': host, 'Accept': 'application/json'}
    url, body, method = 'https://' + host + '/', None, 'POST'
    if protocol == 'aliyun':
        params = {'Action': 'QueryAccountBalance', 'Version': '2017-12-14', 'Format': 'JSON',
                  'AccessKeyId': key_id, 'Timestamp': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
                  'SignatureNonce': nonce or secrets.token_hex(16), 'SignatureMethod': 'HMAC-SHA1', 'SignatureVersion': '1.0'}
        params['Signature'] = _rpc_signature(params, secret)
        body = urlencode(params, quote_via=quote, safe='~').encode()
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
    elif protocol == 'baidu':
        path, timestamp = '/v1/finance/cash/balance', now.strftime('%Y-%m-%dT%H:%M:%SZ')
        prefix = f'bce-auth-v1/{key_id}/{timestamp}/300'
        canonical = 'POST\n' + path + '\n\nhost:' + host + '\nx-bce-date:' + quote(timestamp, safe='~')
        signing_key = _hmac(secret.encode(), prefix).hex().encode()
        headers.update({'x-bce-date': timestamp, 'Content-Type': 'application/json',
                        'Authorization': prefix + '/host;x-bce-date/' + _hmac(signing_key, canonical).hex()})
        url, body = 'https://' + host + path, b'{}'
    elif protocol == 'tencent':
        body, action = b'{}', 'DescribeAccountBalance'
        date, timestamp = now.strftime('%Y-%m-%d'), str(int(now.timestamp()))
        content_type = 'application/json; charset=utf-8'
        signed = 'content-type;host;x-tc-action'
        canonical = ('POST\n/\n\ncontent-type:' + content_type + '\nhost:' + host + '\nx-tc-action:' +
                     action.lower() + '\n\n' + signed + '\n' + _sha(body))
        scope = date + '/billing/tc3_request'
        text = 'TC3-HMAC-SHA256\n' + timestamp + '\n' + scope + '\n' + _sha(canonical.encode())
        signing_key = _hmac(_hmac(_hmac(('TC3' + secret).encode(), date), 'billing'), 'tc3_request')
        headers.update({'Content-Type': content_type, 'X-TC-Action': action, 'X-TC-Version': '2018-07-09',
                        'X-TC-Timestamp': timestamp, 'Authorization': 'TC3-HMAC-SHA256 Credential=' + key_id + '/' +
                        scope + ', SignedHeaders=' + signed + ', Signature=' + _hmac(signing_key, text).hex()})
    elif protocol == 'volcengine':
        method, query = 'GET', 'Action=QueryBalanceAcct&Version=2022-01-01'
        date, timestamp = now.strftime('%Y%m%d'), now.strftime('%Y%m%dT%H%M%SZ')
        scope = date + '/cn-beijing/billing/request'
        canonical = 'GET\n/\n' + query + '\nhost:' + host + '\nx-date:' + timestamp + '\n\nhost;x-date\n' + _sha(b'')
        text = 'HMAC-SHA256\n' + timestamp + '\n' + scope + '\n' + _sha(canonical.encode())
        signing_key = _hmac(_hmac(_hmac(_hmac(secret.encode(), date), 'cn-beijing'), 'billing'), 'request')
        headers.update({'X-Date': timestamp, 'Authorization': 'HMAC-SHA256 Credential=' + key_id + '/' + scope +
                        ', SignedHeaders=host;x-date, Signature=' + _hmac(signing_key, text).hex()})
        url += '?' + query
    return Request(url, data=body, method=method, headers=headers)


def _error(code):
    # Never return an upstream message or an untrusted code containing secrets.
    code = str(code).lower()
    if any(value in code for value in ('denied', 'forbidden', 'nopermission', 'unauthorizedoperation', 'notauthorized')):
        return 'forbidden'
    if any(value in code for value in ('expired', 'skew', 'invalidtimestamp', 'requesttime')):
        return 'clock_skew'
    if any(value in code for value in ('signature', 'accesskey', 'authfailure', 'invalidclienttoken', 'authfailed')):
        return 'invalid_key'
    if any(value in code for value in ('throttl', 'limitexceeded', 'toomanyrequest')):
        return 'rate_limited'
    return 'upstream_error'


def response(protocol, data, amount):
    """Preserve the official available/cash/credit distinction and exact decimals."""
    if not isinstance(data, dict):
        raise ValueError('balance')
    if protocol == 'aliyun':
        if data.get('Success') is not True or str(data.get('Code')) != '200':
            raise TransportError(_error(data.get('Code')))
        value = data['Data']
        currency = value['Currency']
        if currency not in ('CNY', 'USD', 'JPY'):
            raise ValueError('currency')
        def money(raw):
            if isinstance(raw, str) and re.fullmatch(r'-?\d{1,3}(?:,\d{3})+(?:\.\d+)?', raw):
                raw = raw.replace(',', '')
            return amount(raw)
        balance = {'currency': currency, 'total': money(value['AvailableAmount']),
                   'cash': money(value['AvailableCashAmount'])}
        if 'CreditAmount' in value:
            balance['credit'] = money(value['CreditAmount'])
        if 'MybankCreditAmount' in value:
            balance['bank_credit'] = money(value['MybankCreditAmount'])
        message = '云账户可用额度，可能含信控额度；现金余额单列，不代表百炼专用余额或资源包余量。'
    elif protocol == 'baidu':
        if data.get('code') or data.get('error_code'):
            raise TransportError(_error(data.get('code') or data.get('error_code')))
        balance = {'currency': 'CNY', 'total': amount(data['cashBalance']), 'cash': amount(data['cashBalance'])}
        message = '百度智能云账户现金余额；不包含千帆资源包、代金券或套餐余量。'
    elif protocol == 'tencent':
        value = data['Response']
        if value.get('Error'):
            raise TransportError(_error(value['Error'].get('Code')))
        # Tencent returns cents, including decimal-valued fields; validate before scaling.
        def cents(raw):
            return amount(Decimal(amount(raw)) / 100)
        balance = {'currency': 'CNY', 'total': cents(value['RealBalance'])}
        for field, name in [('CashAccountBalance', 'cash'), ('PresentAccountBalance', 'granted'),
                            ('CreditBalance', 'credit'), ('FreezeAmount', 'frozen'), ('OweAmount', 'arrears')]:
            if field in value:
                balance[name] = cents(value[field])
        message = '腾讯云账户真实可用余额（接口分已换算为元）；不代表混元或 TokenHub 的独立余额或套餐余量。'
    else:
        if data['ResponseMetadata'].get('Error'):
            raise TransportError(_error(data['ResponseMetadata']['Error'].get('Code')))
        value = data['Result']
        balance = {'currency': 'CNY', 'total': amount(value['AvailableBalance']), 'cash': amount(value['CashBalance'])}
        for field, name in [('CreditLimit', 'credit_limit'), ('FreezeAmount', 'frozen'), ('ArrearsBalance', 'arrears')]:
            if field in value:
                balance[name] = amount(value[field])
        message = '火山引擎账户可用余额；现金、信控上限与冻结金额单列，不代表方舟资源包余量。'
    return {'scope': 'account', 'available': Decimal(balance['total']) > 0, 'balances': [balance],
            'message': message, 'source': CLOUDS[protocol]['name'] + ' · ' + CLOUDS[protocol]['host']}


def query(protocol, credential, amount):
    upstream = request(protocol, credential)
    try:
        try:
            stream = build_opener(NoRedirect()).open(upstream, timeout=20)
        except HTTPError as exc:
            status = exc.code
            with exc:
                raw = exc.read(256 * 1024 + 1)
            if len(raw) <= 256 * 1024:
                try:
                    response(protocol, json.loads(raw, parse_float=Decimal), amount)
                except TransportError as error:
                    raise TransportError(error.kind, status) from None
                except (ValueError, KeyError, TypeError, AttributeError):
                    pass
            raise TransportError('http', status) from None
        with stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise TransportError('oversized')
        return response(protocol, json.loads(raw, parse_float=Decimal), amount)
    except TimeoutError:
        raise TransportError('timeout') from None
    except URLError as exc:
        raise TransportError('timeout' if isinstance(exc.reason, TimeoutError) else 'network') from None
