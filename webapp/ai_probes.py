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
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener
from uuid import uuid4

from src.ai_transport import NoRedirect, TransportError, _content, chat_request
from src.settings import AISettings
from src import ai_reasoning
from src import ai_protocols
from src.ai_providers import (BALANCE_PROTOCOLS, PROVIDERS, PROVIDER_ALIASES, balance_info,
                              documented_capability, identify, uses_kimi_chat_parameters)
from webapp import ai_balances

_BALANCE_PATHS = {
    'deepseek': '/user/balance', 'openrouter': '/key', 'moonshot': '/users/me/balance',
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
    'needs_credentials': '请编辑密钥，在“更多设置”中配置独立的余额查询凭证；模型 API key 不能代替云账户凭证。',
    'clock_skew': '余额凭证签名已过期或时间偏差过大，请校准服务端时间后重试。',
}


def identity(settings):
    # Configuration changes invalidate the old diagnostic, including model flags.
    value = [settings.base_url, settings.api_key, settings.effective_model,
             settings.json_mode, settings.disable_thinking, settings.vision,
             settings.reasoning_effort, settings.reasoning_protocol]
    if settings.api_protocol != 'auto':
        value.append(settings.api_protocol)
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def balance_protocol(settings):
    return balance_info(settings)['resolved_balance_protocol']


def configured(settings):
    return [replace(settings, enabled=True, api_key=key, backup_api_keys=())
            for key in settings.api_keys]


def latest_results(logs):
    last = {}
    for row in logs:
        if row['action'] != 'ai_key_probe':
            continue
        try:
            result = json.loads(row['detail'])
            last.setdefault((row['target_id'], result['operation']), result)
        except (ValueError, KeyError, TypeError):
            continue
    return last


def catalog_key(item, name, last):
    key_id = identity(item)
    problem = item.problem()
    return {'id': key_id, 'name': name, 'masked_key': '••••••••',
            'base_url': item.base_url if not problem else '', 'model': item.effective_model,
            'balance_protocol': balance_protocol(item), 'problem': problem,
            'health': last.get((key_id, 'health')), 'balance': last.get((key_id, 'balance'))}


def catalog(settings, logs):
    last = latest_results(logs)
    return {'enabled': settings.enabled, 'providers': [
        {'id': key, **item} for key, item in PROVIDERS.items()
    ], 'api_protocols': [{'id': key, 'name': name} for key, name in ai_protocols.API_PROTOCOLS.items()],
        'balance_protocols': [{'id': key, 'name': name} for key, name in BALANCE_PROTOCOLS.items()], 'keys': [
        catalog_key(item, '主用密钥' if item.api_key == settings.api_key.strip()
                    else f'备用密钥 {index if settings.api_key.strip() else index + 1}', last)
        for index, item in enumerate(configured(settings))
    ]}


def temporary(settings, provider, key, model, base_url=''):
    if provider == 'custom':
        return AISettings(enabled=True, api_key=key, base_url=base_url.strip().rstrip('/'),
                          model=model, json_mode=True, disable_thinking=False, vision=False)
    if provider == 'configured':
        return replace(settings, enabled=True, api_key=key, backup_api_keys=(),
                       model=model or settings.model)
    preset = PROVIDERS[PROVIDER_ALIASES.get(provider, provider)]
    target = AISettings(enabled=True, api_key=key, base_url=preset['base_url'],
                        api_protocol=preset['api_protocol'],
                        model=model or preset['model'], json_mode=preset['json_mode'],
                        disable_thinking=provider == 'deepseek', vision=False)
    info = documented_capability(target)
    effort = preset['reasoning_effort'] if model in ('', preset['model']) else 'default'
    return replace(target, reasoning_effort=effort if provider != 'deepseek' else '',
                   reasoning_protocol=info.get('protocol', '') if effort != 'default' else '')


def _http_json(url, key, *, max_bytes=256 * 1024, request_headers=None):
    request = Request(url, headers=request_headers or {'Authorization': 'Bearer ' + key,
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


def model_capability(settings, row):
    protocol = ai_protocols.resolve(settings)
    if protocol == 'anthropic':
        documented = documented_capability(settings)
        capabilities = row.get('capabilities') or {}
        thinking = capabilities.get('thinking') or {}
        types = thinking.get('types', {})
        effort = capabilities.get('effort') or {}
        levels = [level for level in ('low', 'medium', 'high', 'xhigh', 'max') if effort.get('supported') is True and
                  effort.get(level, {}).get('supported') is True]
        declared_effort = type(effort.get('supported')) is bool
        if thinking.get('supported') is True:
            adaptive = types.get('adaptive', {}).get('supported') is True
            enabled = adaptive or types.get('enabled', {}).get('supported') is True
            disabled = types.get('disabled', {}).get('supported') is True
            selected = 'anthropic_adaptive' if adaptive else 'anthropic' if enabled else 'anthropic_effort'
            if not declared_effort and documented.get('protocol') == selected:
                levels = documented.get('levels', [])
            return {'state': 'levels' if levels else 'toggle', 'levels': levels, 'can_enable': enabled,
                    'can_disable': disabled and documented.get('can_disable') is not False,
                    'protocol': selected, 'effort_declared': declared_effort}
        if levels:
            return {'state': 'levels', 'levels': levels, 'can_enable': False, 'can_disable': False,
                    'protocol': 'anthropic_effort', 'effort_declared': True}
        if thinking.get('supported') is False:
            return reasoning_capability({'reasoning': False})
        if declared_effort and documented:
            return {**documented, 'state': 'toggle', 'levels': [], 'effort_declared': True}
        return documented or reasoning_capability({})
    if protocol in ('responses', 'gemini'):
        return documented_capability(settings) or reasoning_capability({})
    declared, documented = reasoning_capability(row), documented_capability(settings)
    if documented.get('state') == 'unsupported':
        return documented
    if not documented or declared['state'] == 'unsupported':
        return declared
    if declared['state'] == 'unknown':
        return documented
    # Model-list metadata can use generic reasoning fields. The actual wire
    # protocol still belongs to this endpoint, and mandatory thinking stays on.
    levels = [level for level in documented['levels'] if level in declared['levels']]
    return {**declared, 'protocol': documented['protocol'], 'levels': levels,
            'state': 'levels' if levels else 'toggle',
            'can_disable': declared['can_disable'] and documented['can_disable']}


def _model_rows(settings):
    protocol, base = ai_protocols.resolve(settings), settings.base_url.rstrip('/') + '/models'
    if protocol in ('chat', 'responses'):
        return _http_json(base, settings.api_key, max_bytes=2 * 1024 * 1024)['data']
    rows, cursor, seen = [], '', set()
    for _ in range(8):
        query = ({'pageSize': 1000, **({'pageToken': cursor} if cursor else {})} if protocol == 'gemini' else
                 {'limit': 1000, **({'after_id': cursor} if cursor else {})})
        data = _http_json(base + '?' + urlencode(query), settings.api_key, max_bytes=2 * 1024 * 1024,
                          request_headers=ai_protocols.headers(settings, settings.api_key, json_body=False))
        if data.get('error'):
            raise ValueError('models')
        batch = data.get('models', []) if protocol == 'gemini' else data['data']
        if not isinstance(batch, list) or len(rows) + len(batch) > 2000:
            raise ValueError('models')
        for row in batch:
            if protocol == 'gemini':
                if 'generateContent' not in row.get('supportedGenerationMethods', []):
                    continue
                model = row['name']
                if not isinstance(model, str) or not model.startswith('models/'):
                    raise ValueError('model')
                row = {'id': model[7:], 'context_window': row.get('inputTokenLimit'),
                       'max_output_tokens': row.get('outputTokenLimit')}
            else:
                row = {**row, 'context_window': row.get('max_input_tokens'), 'max_output_tokens': row.get('max_tokens')}
            rows.append(row)
        cursor = data.get('nextPageToken', '') if protocol == 'gemini' else data.get('last_id', '') if data.get('has_more') else ''
        if not cursor:
            if protocol == 'anthropic' and data.get('has_more'):
                raise ValueError('pagination')
            return rows
        if not isinstance(cursor, str) or len(cursor) > 512 or cursor in seen:
            raise ValueError('pagination')
        seen.add(cursor)
    raise ValueError('pagination')


def models(settings, *, with_capabilities=False):
    try:
        rows = _model_rows(settings)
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
                details[model.strip()] = {**model_capability(replace(settings, model=model.strip()), row),
                                         **context_capability(row)}
        return {'models': sorted(set(ids)), 'capabilities': details} if with_capabilities else sorted(set(ids))
    except TransportError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError):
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
    protocol = 'moonshot' if protocol == 'kimi' else protocol
    if protocol in BILLING_ACCOUNTS and protocol != 'openrouter':
        raise TransportError('billing_separate')
    base = settings.base_url.rstrip('/')
    if protocol == 'newapi':
        # Keep any reverse-proxy mount path when removing the model suffix.
        root = base.removesuffix('/v1')
        envelope = _http_json(root + '/api/usage/token/', settings.api_key)
        if not isinstance(envelope, dict):
            raise ValueError('schema')
        flags = [envelope[name] for name in ('code', 'success') if name in envelope]
        if not flags or any(flag is not True for flag in flags):
            raise ValueError('schema')
        data = envelope['data']
        if type(data['unlimited_quota']) is not bool:
            raise ValueError('schema')
        remaining, usage = _amount(data['total_available']), _amount(data['total_used'])
        return {'scope': 'key_quota', 'balances': [
            {'currency': '额度单位', 'total': None if data['unlimited_quota'] else remaining, 'usage': usage}],
            'message': 'New API 令牌额度；单位与换算比例由站点定义，不能直接当作人民币、美元或 Token 数。'}
    if protocol not in _BALANCE_PATHS:
        raise TransportError('unsupported')
    if protocol not in ('deepseek', 'openrouter', 'credit_grants') and balance_protocol(settings) != protocol:
        raise TransportError('unsupported')
    if protocol in ('deepseek', 'ai302'):
        base = base.removesuffix('/v1')
    elif protocol == 'novita':
        base = 'https://api.novita.ai'
    elif protocol == 'anyrouter':
        base = PROVIDERS['anyrouter']['base_url']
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
    if protocol in ('moonshot', 'kimi_intl'):
        if payload['status'] is not True or type(payload['code']) is not int or payload['code'] != 0:
            raise ValueError('schema')
        data = payload['data']
        result = _account_amount('CNY' if protocol == 'moonshot' else 'USD', data['available_balance'],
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
    provider = PROVIDERS.get(identify(settings.base_url), {})
    upstream_default = (settings.reasoning_effort == 'default' or
                        not settings.reasoning_effort and not settings.disable_thinking)
    protocol = ai_protocols.resolve(settings)
    tokens = 64
    if settings.reasoning_effort not in ('', 'default', 'none'):
        tokens = settings.max_tokens
    elif uses_kimi_chat_parameters(settings):
        tokens = min(settings.max_tokens, 1024)
    elif (documented_capability(settings).get('can_disable') is False or
          upstream_default and (provider.get('group') == 'domestic' or protocol != 'chat')):
        tokens = settings.max_tokens
    messages = [{'role': 'user', 'content': 'Return only this JSON object: {"probe":"ok"}'}]
    payload = chat_request(settings, messages, max_tokens=tokens)
    request = Request(ai_protocols.endpoint(settings), data=json.dumps(payload, ensure_ascii=False).encode(),
                      method='POST', headers=ai_protocols.headers(settings, settings.api_key))
    # Bypass production cooldown/failover: prove this exact key, with one request.
    content = _content(build_opener(NoRedirect()), request, 20,
                       **({'protocol': protocol} if protocol != 'chat' else {}))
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
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, InvalidOperation, UnicodeError):
        result.update(status='schema', message=MESSAGES['schema'])
    result['elapsed_ms'] = round((time.monotonic() - start) * 1000)
    return result


def run(settings, operation, protocol='auto', *, billing_provider='', balance_credentials=None):
    if billing_provider:
        return _run_probe('balance', lambda: _billing_balance(billing_provider), protocol=billing_provider)
    if operation == 'health':
        return _run_probe(operation, lambda: _health(settings))
    info = balance_info(settings, protocol)
    protocol = info['resolved_balance_protocol']

    def balance():
        if protocol in ('unsupported', 'disabled'):
            return {'status': protocol, 'message': info['balance_message']}
        if protocol in ai_balances.CLOUDS:
            if not balance_credentials or balance_credentials.get('provider') != protocol:
                return {'status': 'needs_credentials', 'message': MESSAGES['needs_credentials']}
            return ai_balances.query(protocol, balance_credentials, _amount)
        label = PROVIDERS.get(identify(settings.base_url), {}).get('name', '所配置服务')
        return {**_balance(settings, protocol), 'source': label + ' · ' + settings.base_url}

    return _run_probe(operation, balance, protocol=protocol)
