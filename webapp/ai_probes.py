"""Administrator-only, single-key diagnostics; never replay or retain secrets."""
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
import base64
import hashlib
import hmac
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener
from uuid import uuid4

from src.ai_transport import NoRedirect, TransportError, _content, chat_payload, uses_kimi_chat_parameters
from src.settings import AISettings
from src import ai_reasoning

PROVIDERS = {
    'deepseek': ('DeepSeek 官方', 'https://api.deepseek.com', 'deepseek-flash'),
    'openrouter': ('OpenRouter 官方', 'https://openrouter.ai/api/v1', ''),
    'kimi': ('Kimi 国内站', 'https://api.moonshot.cn/v1', ''),
    'kimi_intl': ('Kimi 国际站', 'https://api.moonshot.ai/v1', ''),
    'stepfun': ('阶跃星辰国内站', 'https://api.stepfun.com/v1', ''),
    'stepfun_intl': ('阶跃星辰国际站', 'https://api.stepfun.ai/v1', ''),
    'novita': ('Novita AI', 'https://api.novita.ai/openai/v1', ''),
    'ai302': ('302.AI', 'https://api.302.ai/v1', ''),
    'anyrouter': ('AnyRouter', 'https://anyrouter.dev/api/v1', ''),
    'aihubmix': ('AIHubMix', 'https://aihubmix.com/v1', ''),
    'xai': ('Grok (xAI)', 'https://api.x.ai/v1', ''),
    'aliyun': ('阿里云百炼', 'https://dashscope.aliyuncs.com/compatible-mode/v1', ''),
}
_BALANCE_BASES = {url: provider for provider, (_, url, _) in PROVIDERS.items()}
_BALANCE_BASES.update({'https://api.deepseek.com/v1': 'deepseek',
                       'https://api.302.ai': 'ai302',
                       'https://anyrouter.dev/v1': 'anyrouter'})
_BALANCE_PATHS = {
    'deepseek': '/user/balance', 'openrouter': '/key', 'kimi': '/users/me/balance',
    'kimi_intl': '/users/me/balance', 'stepfun': '/accounts', 'stepfun_intl': '/accounts',
    'novita': '/openapi/v1/billing/balance/detail', 'ai302': '/dashboard/balance',
    'anyrouter': '/credits', 'credit_grants': '/dashboard/billing/credit_grants',
}
BILLING_ACCOUNTS = {
    'aliyun': ('阿里云费用中心', ('ALIYUN_BILLING_ACCESS_KEY_ID', 'ALIYUN_BILLING_ACCESS_KEY_SECRET')),
    'openrouter': ('OpenRouter 钱包', ('OPENROUTER_MANAGEMENT_KEY',)),
    'xai': ('Grok API 预付余额', ('XAI_MANAGEMENT_KEY', 'XAI_TEAM_ID')),
    'aihubmix': ('AIHubMix 钱包', ('AIHUBMIX_MANAGE_KEY',)),
}
ALIYUN_BILLING_URL = 'https://business.aliyuncs.com/'
ALIYUN_BILLING_ERRORS = {
    'NotAuthorized': 'forbidden', 'NoPermission': 'forbidden', 'NotApplicable': 'forbidden',
    'InvalidAccessKeyId.NotFound': 'invalid_key', 'SignatureDoesNotMatch': 'invalid_key',
    'InternalError': 'upstream_error',
}
MESSAGES = {
    'invalid_key': '密钥被拒绝或已失效。',
    'insufficient_balance': '服务商返回余额或额度不足。',
    'forbidden': '该密钥没有接口或模型权限。',
    'rate_limited': '服务商限流；不能据此认定密钥失效。',
    'not_found': '接口或模型不存在，请核对服务配置。',
    'upstream_error': '服务商暂时异常。',
    'http_error': '服务商拒绝请求，请核对接口与模型参数。',
    'timeout': '请求超时，未自动重试；调用是否计费请以服务商为准。',
    'network': '网络或 TLS 连接失败。',
    'schema': '响应格式不符合要求。',
    'incomplete': '模型输出未完整结束。',
    'empty': '模型未返回有效内容。',
    'oversized': '服务商响应超过大小上限。',
    'unsupported': '该服务地址未适配余额查询，请选择其支持的余额协议或到服务商后台查看。',
    'billing_separate': '请在账户余额区域使用服务端配置的计费凭据查询。',
    'billing_not_configured': '请在服务端配置该平台的账户查询凭据。',
}


def identity(settings):
    # Configuration changes invalidate the old diagnostic, including model flags.
    value = [settings.base_url, settings.api_key, settings.effective_model,
             settings.json_mode, settings.disable_thinking, settings.vision,
             settings.reasoning_effort, settings.reasoning_protocol]
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def balance_protocol(settings):
    try:
        parsed = urlsplit(settings.base_url)
        port = parsed.port
    except ValueError:
        return 'unsupported'
    if (parsed.scheme != 'https' or port not in (None, 443)
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment):
        return 'unsupported'
    host = parsed.hostname or ''
    if (host in ('dashscope.aliyuncs.com', 'dashscope-intl.aliyuncs.com', 'dashscope-us.aliyuncs.com')
            or host.endswith(('.dashscope.aliyuncs.com', '.maas.aliyuncs.com'))):
        return 'aliyun'
    return _BALANCE_BASES.get('https://' + host + parsed.path.rstrip('/'), 'unsupported')


def configured(settings):
    return [replace(settings, enabled=True, api_key=key, backup_api_keys=())
            for key in settings.api_keys]


def catalog(settings, logs):
    last = {}
    for row in logs:
        if row['action'] != 'ai_key_probe':
            continue
        try:
            result = json.loads(row['detail'])
            last.setdefault((row['target_id'], result['operation']), result)
        except (ValueError, KeyError, TypeError):
            continue
    return {'enabled': settings.enabled, 'providers': [
        {'id': key, 'name': name, 'base_url': base_url, 'model': model}
        for key, (name, base_url, model) in PROVIDERS.items()
    ], 'keys': [
        {'id': identity(item), 'name': '主用密钥' if item.api_key == settings.api_key.strip()
         else f'备用密钥 {index if settings.api_key.strip() else index + 1}',
         'masked_key': '••••••••', 'base_url': item.base_url if not item.problem() else '',
         'model': item.effective_model, 'balance_protocol': balance_protocol(item),
         'problem': item.problem(), 'health': last.get((identity(item), 'health')),
         'balance': last.get((identity(item), 'balance'))}
        for index, item in enumerate(configured(settings))
    ]}


def temporary(settings, provider, key, model, base_url=''):
    if provider == 'custom':
        return AISettings(enabled=True, api_key=key, base_url=base_url.strip().rstrip('/'),
                          model=model, json_mode=True, disable_thinking=False, vision=False)
    if provider == 'configured':
        return replace(settings, enabled=True, api_key=key, backup_api_keys=(),
                       model=model or settings.model)
    _, base, default_model = PROVIDERS[provider]
    return AISettings(enabled=True, api_key=key, base_url=base,
                      model=model or default_model, json_mode=True,
                      disable_thinking=provider == 'deepseek', vision=False)


def _http_json(url, key, *, max_bytes=256 * 1024):
    request = Request(url, headers={'Authorization': 'Bearer ' + key,
                                   'Accept': 'application/json', 'Content-Type': 'application/json'})
    return _request_json(request, max_bytes=max_bytes)


def _request_json(request, *, max_bytes=256 * 1024, error_codes=None):
    try:
        with build_opener(NoRedirect()).open(request, timeout=20) as response:
            raw = response.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise TransportError('oversized')
        return json.loads(raw, parse_float=Decimal)
    except HTTPError as exc:
        with exc:
            if error_codes:
                try:
                    code = json.loads(exc.read(max_bytes))['Code']
                except (ValueError, KeyError, TypeError, UnicodeError, OSError):
                    code = None
                if isinstance(code, str) and code in error_codes:
                    raise TransportError(error_codes[code], exc.code) from None
        raise TransportError('http', exc.code) from None
    except TimeoutError:
        raise TransportError('timeout') from None
    except URLError:
        raise TransportError('network') from None
    except TransportError:
        raise
    except (ValueError, UnicodeError):
        raise TransportError('schema') from None


def reasoning_capability(row):
    unknown = {'state': 'unknown', 'levels': [], 'can_enable': None, 'can_disable': None, 'protocol': ''}
    effort, reasoning = row.get('effort'), row.get('reasoning')
    if isinstance(effort, dict) and isinstance(effort.get('supported_levels'), list):
        levels = effort['supported_levels']
        protocol, can_enable, can_disable = 'deepseek', True, True
    elif isinstance(reasoning, dict):
        if 'mandatory' in reasoning and type(reasoning['mandatory']) is not bool:
            return unknown
        levels = reasoning.get('supported_efforts', [])
        if 'supported_efforts' in reasoning and levels is None:
            levels = list(ai_reasoning.EFFORTS)
        protocol, can_enable, can_disable = 'openrouter', True, reasoning.get('mandatory') is not True
    elif row.get('reasoning') is False:
        return {**unknown, 'state': 'unsupported', 'can_enable': False, 'can_disable': False}
    elif isinstance(row.get('supported_parameters'), list):
        if 'reasoning' in row['supported_parameters']:
            return {**unknown, 'state': 'toggle', 'can_enable': True, 'can_disable': True, 'protocol': 'openrouter'}
        if 'reasoning_effort' in row['supported_parameters']:
            return unknown
        return {**unknown, 'state': 'unsupported', 'can_enable': False, 'can_disable': False}
    else:
        return unknown
    if not isinstance(levels, list) or any(level not in (*ai_reasoning.EFFORTS, 'none') for level in levels):
        return unknown
    levels = [level for level in ai_reasoning.EFFORTS if level in levels]
    return {'state': 'levels' if levels else 'toggle', 'levels': levels, 'can_enable': can_enable,
            'can_disable': can_disable, 'protocol': protocol}


def context_capability(row):
    """Retain only bounded provider-declared token limits, never infer by name."""
    result = {}
    for name, value in [('context_window', row.get('context_window', row.get('context_length'))),
                        ('max_output_tokens', row.get('max_output_tokens'))]:
        if type(value) is int and 256 <= value <= 16 * 1024 * 1024:
            result[name] = value
    return result


def models(settings, *, with_capabilities=False):
    data = _http_json(settings.base_url.rstrip('/') + '/models', settings.api_key,
                      max_bytes=2 * 1024 * 1024)
    try:
        rows = data['data']
        if not isinstance(rows, list) or len(rows) > 2000:
            raise ValueError('models')
        ids, details = [], {}
        for row in rows:
            model = row['id']
            if (not isinstance(model, str) or not model.strip() or len(model) > 200 or
                    any(ord(char) < 32 or ord(char) == 127 for char in model) or settings.api_key in model):
                raise ValueError('model')
            ids.append(model.strip())
            if model.strip() in details:
                # Conflicting duplicate entries cannot establish model capabilities.
                details[model.strip()] = reasoning_capability({})
            else:
                details[model.strip()] = {**reasoning_capability(row), **context_capability(row)}
        return {'models': sorted(set(ids)), 'capabilities': details} if with_capabilities else sorted(set(ids))
    except (ValueError, KeyError, TypeError):
        raise TransportError('schema') from None


def _amount(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)) or len(str(value)) > 64:
        raise ValueError('amount')
    amount = Decimal(str(value))
    if not amount.is_finite() or amount.copy_abs() > Decimal('1e12') or amount.as_tuple().exponent < -12:
        raise ValueError('amount')
    return format(amount, 'f')


def _account_amount(currency, amount, message, **detail):
    return {'scope': 'account', 'message': message, 'balances': [
        {'currency': currency, 'total': _amount(amount),
         **{name: _amount(value) for name, value in detail.items()}}]}


def _balance(settings, protocol):
    if protocol in BILLING_ACCOUNTS and protocol != 'openrouter':
        raise TransportError('billing_separate')
    if protocol not in _BALANCE_PATHS:
        raise TransportError('unsupported')
    base = settings.base_url.rstrip('/')
    if protocol in ('deepseek', 'ai302'):
        base = base.removesuffix('/v1')
    elif protocol == 'novita':
        base = 'https://api.novita.ai'
    elif protocol == 'anyrouter':
        base = PROVIDERS['anyrouter'][1]
    if protocol not in ('deepseek', 'openrouter', 'credit_grants') and balance_protocol(settings) != protocol:
        raise TransportError('unsupported')
    payload = _http_json(base + _BALANCE_PATHS[protocol], settings.api_key)
    if protocol == 'deepseek':
        if type(payload['is_available']) is not bool or not 1 <= len(payload['balance_infos']) <= 4:
            raise ValueError('schema')
        balances = []
        for item in payload['balance_infos']:
            if item['currency'] not in ('CNY', 'USD'):
                raise ValueError('currency')
            balances.append({'currency': item['currency'], 'total': _amount(item['total_balance']),
                             'granted': _amount(item['granted_balance']),
                             'topped_up': _amount(item['topped_up_balance'])})
        return {'scope': 'account', 'available': payload['is_available'], 'balances': balances,
                'message': '账户余额；同一账户的多个 key 可能共享此余额，请勿相加。'}
    if protocol == 'openrouter':
        data = payload['data']
        remaining = data['limit_remaining']
        return {'scope': 'key_limit', 'balances': [
            {'currency': 'USD', 'total': None if remaining is None else _amount(remaining),
             'usage': _amount(data['usage'])}],
            'message': '密钥剩余额度与累计用量；未设额度上限不代表账户余额无限。'}
    if protocol == 'credit_grants':
        return {'scope': 'provider_reported', 'balances': [
            {'currency': 'USD', 'total': _amount(payload['total_available'])}],
            'message': '兼容接口报告的可用金额（USD）；金额范围以该服务商定义为准。'}
    if protocol in ('kimi', 'kimi_intl'):
        if payload['status'] is not True or type(payload['code']) is not int or payload['code'] != 0:
            raise ValueError('schema')
        data = payload['data']
        result = _account_amount('CNY' if protocol == 'kimi' else 'USD', data['available_balance'],
                                 'Kimi 账户可用余额。', voucher=data['voucher_balance'], cash=data['cash_balance'])
        return {**result, 'available': Decimal(result['balances'][0]['total']) > 0}
    if protocol in ('stepfun', 'stepfun_intl'):
        if payload['object'] != 'account':
            raise ValueError('schema')
        return _account_amount('CNY' if protocol == 'stepfun' else 'USD', payload['balance'], '阶跃星辰账户可用余额。')
    if protocol == 'novita':
        available, cash = (Decimal(_amount(payload[field])).scaleb(-4) for field in ('availableBalance', 'cashBalance'))
        return _account_amount('USD', available, 'Novita AI 账户可用额度。', cash=cash)
    if protocol == 'ai302':
        return _account_amount('PTC', payload['data']['balance'], '302.AI 账户余额（1 PTC = 1 USD）。')
    if protocol == 'anyrouter':
        if payload['currency'] != 'usd':
            raise ValueError('currency')
        return _account_amount('USD', payload['balance'], 'AnyRouter 工作区余额。')
    raise TransportError('unsupported')


def _billing_credentials(provider):
    return tuple(os.getenv('TAXPEARLS_' + name, '').strip() for name in BILLING_ACCOUNTS[provider][1])


def billing_accounts():
    return [{'id': provider, 'name': name, 'configured': all(_billing_credentials(provider))}
            for provider, (name, _) in BILLING_ACCOUNTS.items()]


def _aliyun_billing_request(access_id, access_secret):
    params = {
        'AccessKeyId': access_id, 'Action': 'QueryAccountBalance', 'Format': 'JSON',
        'SignatureMethod': 'HMAC-SHA1', 'SignatureNonce': uuid4().hex, 'SignatureVersion': '1.0',
        'Timestamp': datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ'), 'Version': '2017-12-14',
    }
    canonical = urlencode(sorted(params.items()), quote_via=quote)
    # The BSS RPC protocol signs the percent-encoded canonical query a second time.
    to_sign = 'GET&%2F&' + quote(canonical, safe='')
    digest = hmac.digest((access_secret + '&').encode(), to_sign.encode(), 'sha1')
    signature = quote(base64.b64encode(digest).decode('ascii'), safe='')
    return Request(ALIYUN_BILLING_URL + '?' + canonical + '&Signature=' + signature,
                   headers={'Accept': 'application/json'})


def _aliyun_balance(access_id, access_secret):
    request = _aliyun_billing_request(access_id, access_secret)
    payload = _request_json(request, error_codes=ALIYUN_BILLING_ERRORS)
    if payload['Success'] is False:
        raise TransportError(ALIYUN_BILLING_ERRORS.get(payload.get('Code'), 'upstream_error'))
    if payload['Success'] is not True or payload.get('Code') != '200':
        raise ValueError('schema')
    data = payload['Data']
    if data['Currency'] not in ('CNY', 'USD', 'JPY'):
        raise ValueError('currency')
    return {'scope': 'cloud_account', 'balances': [
        {'currency': data['Currency'], 'total': _amount(data['AvailableAmount']),
         'cash': _amount(data['AvailableCashAmount'])}],
        'message': '阿里云费用中心的账户可用额度。'}


def _billing_balance(provider):
    credentials = _billing_credentials(provider)
    if not all(credentials):
        raise TransportError('billing_not_configured')
    if provider == 'aliyun':
        return _aliyun_balance(*credentials)
    key = credentials[0]
    if provider == 'openrouter':
        data = _http_json('https://openrouter.ai/api/v1/credits', key)['data']
        total, used = (Decimal(_amount(data[field])) for field in ('total_credits', 'total_usage'))
        return _account_amount('USD', total - used, 'OpenRouter 钱包剩余额度。', usage=used)
    if provider == 'xai':
        team = quote(credentials[1], safe='')
        data = _http_json(f'https://management-api.x.ai/v1/billing/teams/{team}/prepaid/balance', key)
        cents = Decimal(_amount(data['total']['val']))
        if cents != cents.to_integral_value():
            raise ValueError('cents')
        return _account_amount('USD', cents.scaleb(-2), 'Grok API 团队预付余额。')
    payload = _http_json('https://aihubmix.com/api/user/self', key)
    if payload['success'] is not True:
        raise TransportError('forbidden')
    data = payload['data']
    return _account_amount('USD', Decimal(_amount(data['quota'])) / 500000, 'AIHubMix 账户余额。',
                           usage=Decimal(_amount(data['used_quota'])) / 500000)


def _health(settings):
    max_tokens = min(settings.max_tokens, 1024) if uses_kimi_chat_parameters(settings) else 64
    if settings.reasoning_effort not in ('', 'default', 'none'):
        max_tokens = settings.max_tokens
    messages = [{'role': 'user', 'content': 'Return only this JSON object: {"probe":"ok"}'}]
    request = Request(settings.base_url.rstrip('/') + '/chat/completions',
                      data=chat_payload(settings, messages, max_tokens=max_tokens), method='POST',
                      headers={'Authorization': 'Bearer ' + settings.api_key,
                               'Content-Type': 'application/json'})
    # Bypass production cooldown/failover: prove this exact key, with one request.
    content = _content(build_opener(NoRedirect()), request, 20)
    if json.loads(content) != {'probe': 'ok'}:
        raise TransportError('schema')
    return {'message': '该密钥已完成指定模型的文字与 JSON 调用；图片能力尚未检测。'}


def _run_probe(operation, check, *, protocol=None):
    start = time.monotonic()
    result = {'operation': operation, 'checked_at': datetime.now(UTC).isoformat(timespec='seconds'),
              'status': 'ok', 'http_status': None}
    if protocol is not None:
        result['protocol'] = protocol
    try:
        result.update(check())
    except TransportError as exc:
        status = exc.status
        kind = exc.kind
        if kind == 'http':
            kind = {401: 'invalid_key', 402: 'insufficient_balance', 403: 'forbidden',
                    404: 'not_found', 429: 'rate_limited'}.get(status,
                        'upstream_error' if status and status >= 500 else 'http_error')
        result.update(status=kind, http_status=status, message=MESSAGES.get(kind, MESSAGES['schema']))
    except (ValueError, KeyError, IndexError, TypeError, InvalidOperation, UnicodeError):
        result.update(status='schema', message=MESSAGES['schema'])
    result['elapsed_ms'] = round((time.monotonic() - start) * 1000)
    return result


def run(settings, operation, protocol='auto', *, billing_provider=''):
    if billing_provider:
        return _run_probe('balance', lambda: _billing_balance(billing_provider), protocol=billing_provider)
    if operation == 'health':
        return _run_probe(operation, lambda: _health(settings))
    protocol = balance_protocol(settings) if protocol == 'auto' else protocol
    return _run_probe(operation, lambda: _balance(settings, protocol), protocol=protocol)
