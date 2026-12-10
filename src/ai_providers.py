"""Shared presets for OpenAI-compatible services and their balance capabilities."""
from typing import Literal
from urllib.parse import urlsplit

ProviderChoice = Literal['configured', 'custom', 'deepseek', 'openrouter', 'openai',
                         'moonshot', 'dashscope', 'siliconflow', 'zhipu', 'volcengine',
                         'minimax', 'qianfan', 'hunyuan', 'tokenhub', 'spark', 'anthropic', 'gemini',
                         'kimi', 'kimi_intl', 'stepfun', 'stepfun_intl', 'novita', 'ai302',
                         'anyrouter', 'aihubmix', 'xai', 'aliyun']
BalanceProtocol = Literal['auto', 'disabled', 'deepseek', 'openrouter', 'moonshot', 'newapi', 'credit_grants',
                          'aliyun', 'baidu', 'tencent', 'volcengine', 'kimi', 'kimi_intl', 'stepfun',
                          'stepfun_intl', 'novita', 'ai302', 'anyrouter']
CLOUD_BALANCE_PROTOCOLS = {'aliyun', 'baidu', 'tencent', 'volcengine'}
BALANCE_PROTOCOLS = {
    'auto': '自动识别', 'disabled': '不查询余额', 'deepseek': 'DeepSeek 账户余额',
    'openrouter': 'OpenRouter 密钥额度', 'moonshot': 'Kimi 账户余额（CNY）',
    'newapi': 'New API 令牌额度（站点额度单位）', 'credit_grants': '兼容额度接口（USD）',
    'aliyun': '阿里云账户余额（独立凭证）', 'baidu': '百度智能云账户余额（独立凭证）',
    'tencent': '腾讯云账户余额（独立凭证）', 'volcengine': '火山引擎账户余额（独立凭证）',
    'kimi_intl': 'Kimi 国际账户余额（USD）', 'stepfun': '阶跃星辰国内账户余额',
    'stepfun_intl': '阶跃星辰国际账户余额', 'novita': 'Novita AI 账户额度',
    'ai302': '302.AI 账户余额', 'anyrouter': 'AnyRouter 工作区余额',
}

PROVIDER_ALIASES = {'kimi': 'moonshot', 'aliyun': 'dashscope'}
KIMI_FIXED_TEMPERATURE_MODELS = {
    'kimi-k2.6', 'kimi-k2.7-code', 'kimi-k2.7-code-highspeed',
    'kimi-k3', 'kimi-k3.1-pro', 'kimi-k3.1-pro-highspeed',
}

# Model examples are documented choices, never proof that this credential can use them.
PROVIDERS = {
    'deepseek': {'name': 'DeepSeek 官方', 'base_url': 'https://api.deepseek.com',
                 'model': 'deepseek-flash', 'balance_protocol': 'deepseek'},
    'openrouter': {'name': 'OpenRouter 官方', 'base_url': 'https://openrouter.ai/api/v1',
                   'model': '', 'balance_protocol': 'openrouter'},
    'openai': {'name': 'OpenAI 官方', 'base_url': 'https://api.openai.com/v1',
               'model': '', 'balance_protocol': 'unsupported',
               'balance_message': '此预设未提供普通 API key 的余额查询，请到 OpenAI 控制台查看；可单独测活。'},
    'moonshot': {'name': 'Kimi / 月之暗面（国内）', 'base_url': 'https://api.moonshot.cn/v1',
                 'model': '', 'balance_protocol': 'moonshot'},
    'dashscope': {'name': '阿里云百炼（北京）', 'base_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
                  'model': '', 'balance_protocol': 'unsupported',
                  'balance_message': '请到阿里云控制台查看余额与资源包；模型 API key 不能代替云账户查询凭证。'},
    'siliconflow': {'name': '硅基流动（国内）', 'base_url': 'https://api.siliconflow.cn/v1',
                    'model': '', 'balance_protocol': 'unsupported',
                    'balance_message': '硅基流动已于 2026-08-14 下线 /user/info 余额接口，请到服务商控制台查看；可单独测活。'},
    'zhipu': {'name': '智谱 BigModel', 'base_url': 'https://open.bigmodel.cn/api/paas/v4',
              'model': '', 'balance_protocol': 'unsupported',
              'balance_message': '此预设未适配余额查询，请到智谱控制台查看；可单独测活。'},
    'volcengine': {'name': '火山方舟（按量 API）', 'base_url': 'https://ark.cn-beijing.volces.com/api/v3',
                   'model': '', 'balance_protocol': 'unsupported',
                   'balance_message': '请到火山引擎控制台查看余额与资源包；此地址用于按量 API，套餐请使用其专用地址与 key。'},
}

PROVIDERS.update({
    'anthropic': {'name': 'Anthropic / Claude 原生 API', 'base_url': 'https://api.anthropic.com/v1',
                  'model': '', 'api_protocol': 'anthropic', 'group': 'international',
                  'balance_protocol': 'unsupported', 'json_mode': False,
                  'key_hint': '使用 Claude 平台 API key，不使用 Claude 会员凭据。JSON 输出通过提示词约束并校验，不强传通用 JSON Schema。',
                  'docs_url': 'https://platform.claude.com/docs/en/api/messages/create'},
    'gemini': {'name': 'Google Gemini 原生 API', 'base_url': 'https://generativelanguage.googleapis.com/v1beta',
               'model': '', 'api_protocol': 'gemini', 'group': 'international', 'balance_protocol': 'unsupported',
               'key_hint': '使用 Google AI Studio 的 Gemini API key；通过请求头传递，不写入 URL。Vertex AI 不使用此预设。',
               'docs_url': 'https://ai.google.dev/api/generate-content'},
    'minimax': {'name': 'MiniMax（国内按量 API）', 'base_url': 'https://api.minimax.cn/v1',
                'aliases': ['https://api.minimaxi.com/v1'], 'model': 'MiniMax-M3.1-Flash',
                'balance_protocol': 'unsupported', 'json_mode': False,
                'key_hint': '使用国内开放平台 API key；套餐与按量凭据请按服务商说明区分。默认用提示词要求 JSON，仍校验实际输出。',
                'docs_url': 'https://platform.minimax.cn/docs/api-reference/text-openai-api'},
    'qianfan': {'name': '百度千帆 / 文心（V2）', 'base_url': 'https://qianfan.baidubce.com/v2',
                'model': '', 'balance_protocol': 'unsupported',
                'key_hint': '填写千帆 V2 API Key；旧版 API Key / Secret Key 组合或 access_token 不能直接代替。',
                'docs_url': 'https://ai.baidu.com/ai-doc/WENXINWORKSHOP/2m3fihw8s'},
    'tokenhub': {'name': '腾讯 TokenHub（按量 API）', 'base_url': 'https://tokenhub.tencentmaas.com/v1',
                 'model': 'hy3', 'balance_protocol': 'unsupported',
                 'key_hint': '填写 TokenHub 按量 API key 和模型或服务 ID；Token Plan 套餐使用专用地址与凭据。',
                 'docs_url': 'https://cloud.tencent.com/document/product/1823/130078'},
    'hunyuan': {'name': '腾讯混元（原平台）', 'base_url': 'https://api.hunyuan.cloud.tencent.com/v1',
                'model': 'hunyuan-turbos-latest', 'balance_protocol': 'unsupported', 'json_mode': False,
                'key_hint': '用于原平台已有服务的 API key；新开通用户请优先选择腾讯 TokenHub，不使用云账户 SecretId / SecretKey。',
                'docs_url': 'https://cloud.tencent.com/document/product/1729/111007'},
    'spark': {'name': '讯飞星火（HTTP API）', 'base_url': 'https://spark-api-open.xf-yun.com/v1',
              'model': '4.0Ultra', 'balance_protocol': 'unsupported',
              'key_hint': '此处填写对应模型的 APIPassword，不是 WebSocket 的 APPID、APIKey 或 APISecret。',
              'docs_url': 'https://www.xfyun.cn/doc/spark/HTTP调用文档.html'},
})
PROVIDERS.update({
    'kimi_intl': {'name': 'Kimi 国际站', 'base_url': 'https://api.moonshot.ai/v1',
                 'model': '', 'balance_protocol': 'kimi_intl', 'group': 'international'},
    'stepfun': {'name': '阶跃星辰国内站', 'base_url': 'https://api.stepfun.com/v1',
                'model': '', 'balance_protocol': 'stepfun'},
    'stepfun_intl': {'name': '阶跃星辰国际站', 'base_url': 'https://api.stepfun.ai/v1',
                    'model': '', 'balance_protocol': 'stepfun_intl', 'group': 'international'},
    'novita': {'name': 'Novita AI', 'base_url': 'https://api.novita.ai/openai/v1',
               'model': '', 'balance_protocol': 'novita', 'group': 'international'},
    'ai302': {'name': '302.AI', 'base_url': 'https://api.302.ai/v1',
              'aliases': ['https://api.302.ai'], 'model': '', 'balance_protocol': 'ai302'},
    'anyrouter': {'name': 'AnyRouter', 'base_url': 'https://anyrouter.dev/api/v1',
                  'aliases': ['https://anyrouter.dev/v1'], 'model': '', 'balance_protocol': 'anyrouter'},
    'aihubmix': {'name': 'AIHubMix', 'base_url': 'https://aihubmix.com/v1',
                 'model': '', 'balance_protocol': 'aihubmix'},
    'xai': {'name': 'Grok (xAI)', 'base_url': 'https://api.x.ai/v1',
            'model': '', 'balance_protocol': 'xai', 'group': 'international'},
})
PROVIDERS['openai'].update(api_protocol='responses',
    key_hint='使用 OpenAI API 平台 key；ChatGPT 订阅不等同于 API 余额。新配置默认 Responses，可切换 Chat Completions。',
    docs_url='https://developers.openai.com/api/docs/guides/migrate-to-responses')
PROVIDERS['dashscope'].update(model='qwen-plus', reasoning_effort='none',
    aliases=['https://dashscope-intl.aliyuncs.com/compatible-mode/v1',
             'https://dashscope-us.aliyuncs.com/compatible-mode/v1'],
    workspace_domain='cn-beijing.maas.aliyuncs.com',
    key_hint='使用北京地域百炼 API key；新密钥可能要求将默认地址替换为工作空间专用地址。',
    docs_url='https://help.aliyun.com/zh/model-studio/deep-thinking/')
PROVIDERS['moonshot'].update(model='kimi-k2.6', reasoning_effort='none',
    key_hint='使用 Kimi 国内开放平台 API key；Kimi 会员或 Kimi Code 凭据不能代替按量 API key。',
    docs_url='https://platform.kimi.com/docs/api/chat')
PROVIDERS['zhipu'].update(model='glm-5.3',
    key_hint='使用 BigModel 按量 API key；Coding Plan 需要使用其专用接口。',
    docs_url='https://docs.bigmodel.cn/cn/guide/capabilities/thinking')
PROVIDERS['volcengine'].update(key_hint='模型可填写已开通的模型 ID 或 ep- 接入点 ID；方舟套餐不使用此按量地址。')
PROVIDERS['siliconflow'].update(model='deepseek-ai/DeepSeek-V4-Flash', reasoning_effort='none',
    key_hint='使用硅基流动平台 API key 和完整模型 ID，保留 deepseek-ai/ 等前缀；可从上游刷新模型列表。',
    docs_url='https://docs.siliconflow.cn/docs/api/chat-completions-post')
for provider, protocol, console in [
        ('dashscope', 'aliyun', 'https://usercenter2.aliyun.com/'),
        ('qianfan', 'baidu', 'https://console.bce.baidu.com/billing/'),
        ('hunyuan', 'tencent', 'https://console.cloud.tencent.com/expense/overview'),
        ('tokenhub', 'tencent', 'https://console.cloud.tencent.com/expense/overview'),
        ('volcengine', 'volcengine', 'https://console.volcengine.com/finance/overview/')]:
    PROVIDERS[provider].update(balance_protocol=protocol, console_url=console,
        balance_message='查询云账户余额需单独配置余额查询凭证；模型 API key 不用于云账户鉴权。资源包与套餐余量请到控制台查看。')
for provider, console in [('deepseek', 'https://platform.deepseek.com/'), ('moonshot', 'https://platform.moonshot.cn/'),
                          ('siliconflow', 'https://cloud.siliconflow.cn/'), ('zhipu', 'https://bigmodel.cn/'),
                          ('minimax', 'https://platform.minimax.cn/'), ('spark', 'https://console.xfyun.cn/')]:
    PROVIDERS[provider]['console_url'] = console
for provider, item in PROVIDERS.items():
    item.setdefault('group', 'international' if provider in {'openai', 'openrouter'} else 'domestic')
    item.setdefault('json_mode', True)
    item.setdefault('api_protocol', 'auto')
    item.setdefault('reasoning_effort', 'default')
    item.setdefault('key_hint', '填写此平台的模型 API key；模型名称可从上游获取或手动填写。')
    if item['balance_protocol'] == 'unsupported':
        item.setdefault('balance_message', '此预设未适配普通模型密钥的余额查询，请到服务商控制台查看；可单独测活。')


def _thinking(protocol, *, levels=(), can_disable=True):
    return {'state': 'levels' if levels else 'toggle', 'levels': list(levels), 'can_enable': True,
            'can_disable': can_disable, 'protocol': protocol, 'source': 'official_docs'}


# Exact model IDs and their official protocol contracts; unknown models remain unknown.
MODEL_PROFILES = {
    'openai': {
        **{model: _thinking('reasoning_effort', levels=('minimal', 'low', 'medium', 'high'), can_disable=False)
           for model in ('gpt-5', 'gpt-5-mini', 'gpt-5-nano')},
        **{model: _thinking('reasoning_effort', levels=('low', 'medium', 'high'), can_disable=False)
           for model in ('o3', 'o4-mini')},
        **{model: _thinking('reasoning_effort', levels=('low', 'medium', 'high'))
           for model in ('gpt-5.1', 'gpt-5.1-2025-11-13')},
        **{model: _thinking('reasoning_effort', levels=('low', 'medium', 'high', 'xhigh'))
           for model in ('gpt-5.2', 'gpt-5.2-2025-12-11', 'gpt-5.4', 'gpt-5.4-2026-03-05',
                         'gpt-5.4-mini', 'gpt-5.4-mini-2026-03-17', 'gpt-5.4-nano', 'gpt-5.4-nano-2026-03-17',
                         'gpt-5.5', 'gpt-5.5-2026-04-23')},
        **{model: _thinking('reasoning_effort', levels=('low', 'medium', 'high', 'xhigh', 'max'))
           for model in ('gpt-5.6', 'gpt-5.6-sol', 'gpt-6-sol', 'gpt-6-luna')},
        **{model: _thinking('reasoning_effort', levels=('low', 'medium', 'high', 'xhigh', 'max'), can_disable=False)
           for model in ('gpt-6-astra', 'gpt-6.1-sol')},
        **{model: {**_thinking('reasoning_effort', levels=('medium', 'high', 'xhigh'), can_disable=False),
                   'api_protocols': ['responses']}
           for model in ('gpt-5.2-pro', 'gpt-5.2-pro-2025-12-11', 'gpt-5.4-pro', 'gpt-5.4-pro-2026-03-05',
                         'gpt-5.5-pro', 'gpt-5.5-pro-2026-04-23')},
        **{model: {'state': 'unsupported', 'levels': [], 'can_enable': False, 'can_disable': False,
                   'protocol': '', 'source': 'official_docs'}
           for model in ('gpt-4.1', 'gpt-4.1-2025-04-14')},
    },
    'anthropic': {
        **{model: _thinking('anthropic_adaptive', levels=('low', 'medium', 'high', 'xhigh', 'max'), can_disable=False)
           for model in ('claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-1', 'claude-mythos-5-1',
                         'claude-fable-5', 'claude-mythos-5')},
        **{model: _thinking('anthropic_adaptive', levels=('low', 'medium', 'high', 'xhigh', 'max'))
           for model in ('claude-opus-5', 'claude-sonnet-5', 'claude-haiku-5-5', 'claude-opus-4-8', 'claude-opus-4-7')},
        **{model: _thinking('anthropic_adaptive', levels=('low', 'medium', 'high', 'max'))
           for model in ('claude-opus-4-6', 'claude-sonnet-4-6')},
        **{model: _thinking('anthropic', levels=('low', 'medium', 'high'))
           for model in ('claude-opus-4-5', 'claude-opus-4-5-20251101')},
        **{model: _thinking('anthropic')
           for model in ('claude-sonnet-4-5', 'claude-sonnet-4-5-20250929',
                         'claude-haiku-4-5', 'claude-haiku-4-5-20251001')},
    },
    'gemini': {
        **{model: _thinking('gemini_level', levels=('low', 'medium', 'high'), can_disable=False)
           for model in ('gemini-4-argon', 'gemini-3.8-flash', 'gemini-3.1-pro-preview')},
        **{model: _thinking('gemini_level', levels=('minimal', 'low', 'medium', 'high'), can_disable=False)
           for model in ('gemini-3.6-flash', 'gemini-3.5-flash-lite', 'gemini-3-flash-preview',
                         'gemini-robotics-er-2-preview')},
        'gemini-3-pro-preview': _thinking('gemini_level', levels=('low', 'high'), can_disable=False),
        'gemini-2.5-pro': _thinking('gemini_budget', can_disable=False),
        **{model: _thinking('gemini_budget') for model in ('gemini-2.5-flash', 'gemini-2.5-flash-lite')},
    },
    'dashscope': {'qwen-plus': _thinking('dashscope')},
    'siliconflow': {'deepseek-ai/DeepSeek-V4-Flash': _thinking('siliconflow', levels=('high', 'max'))},
    'moonshot': {
        'kimi-k2.5': _thinking('thinking'), 'kimi-k2.6': _thinking('thinking'),
        'kimi-k2.7-code': _thinking('thinking', can_disable=False),
        **{model: _thinking('reasoning_effort', levels=('low', 'high', 'max'), can_disable=False)
           for model in ('kimi-k3', 'kimi-k3.1-pro', 'kimi-k3.1-pro-highspeed')}},
    'zhipu': {
        **{model: _thinking('thinking') for model in ('glm-4.5', 'glm-4.6', 'glm-4.7', 'glm-5', 'glm-5.1')},
        'glm-5.2': _thinking('thinking', levels=('high', 'max')),
        **{model: _thinking('thinking', levels=('low', 'high', 'max'), can_disable=False)
           for model in ('glm-5.3', 'glm-5.3-flash', 'glm-5.3-flashx')}},
    'minimax': {
        'MiniMax-M3': _thinking('minimax'),
        'MiniMax-M3.1-Flash': _thinking('minimax', levels=('low', 'medium', 'high', 'xhigh', 'max'), can_disable=False)},
}
for provider, item in PROVIDERS.items():
    item['model_profiles'] = MODEL_PROFILES.get(provider, {})


def identify(base_url, *, regional_balances=False):
    """Recognize exact HTTPS endpoints only; never infer a proxy's money protocol."""
    try:
        parsed = urlsplit(base_url)
        if (parsed.scheme != 'https' or parsed.port not in (None, 443) or parsed.username or
                parsed.password or parsed.query or parsed.fragment):
            return None
    except ValueError:
        return None
    path = parsed.path.rstrip('/')
    for provider, item in PROVIDERS.items():
        for address in (item['base_url'], *item.get('aliases', [])):
            official = urlsplit(address)
            paths = ('', '/v1') if provider == 'deepseek' else (official.path,)
            if parsed.hostname == official.hostname and path in paths:
                return provider
        domain = item.get('workspace_domain')
        host = parsed.hostname or ''
        if domain and host.endswith('.' + domain) and path == urlsplit(item['base_url']).path:
            workspace = host[:-(len(domain) + 1)]
            if workspace and all(char.isalnum() or char == '-' for char in workspace):
                return provider
        # Existing regional workspaces share the fixed Alibaba billing endpoint.
        if (regional_balances and provider == 'dashscope' and path == urlsplit(item['base_url']).path
                and host.endswith(('.dashscope.aliyuncs.com', '.maas.aliyuncs.com'))):
            return provider
    return None


def documented_capability(settings):
    provider = identify(settings.base_url)
    allowed = ('auto', provider) if provider in ('anthropic', 'gemini') else (
        ('auto', 'chat', 'responses') if provider == 'openai' else ('auto', 'chat'))
    if settings.api_protocol not in allowed:
        return {}
    model = settings.effective_model.removeprefix('models/') if provider == 'gemini' else settings.effective_model
    profile = MODEL_PROFILES.get(provider, {}).get(model, {})
    if profile.get('api_protocols') and ('chat' if settings.api_protocol == 'auto' else settings.api_protocol) not in profile['api_protocols']:
        return {}
    return dict(profile)


def uses_kimi_chat_parameters(settings):
    return (settings.effective_model in KIMI_FIXED_TEMPERATURE_MODELS
            and identify(settings.base_url) in {'moonshot', 'kimi_intl'})


def adapt_request(settings, payload):
    """Apply only documented wire differences for an exact official endpoint."""
    provider = identify(settings.base_url)
    if provider == 'openai':
        # The official API accepts this field for modern Chat Completions,
        # including reasoning models that reject the legacy max_tokens field.
        payload['max_completion_tokens'] = payload.pop('max_tokens')
        if settings.effective_model not in ('gpt-4.1', 'gpt-4.1-mini', 'gpt-4.1-nano', 'gpt-4o', 'gpt-4o-mini'):
            payload.pop('temperature', None)
        payload['store'] = False
        payload.pop('thinking', None)
    elif uses_kimi_chat_parameters(settings):
        payload.pop('temperature', None)
        payload['max_completion_tokens'] = payload.pop('max_tokens')
        if settings.effective_model != 'kimi-k2.6' and not settings.reasoning_effort:
            payload.pop('thinking', None)
    elif provider == 'moonshot' and settings.effective_model in MODEL_PROFILES['moonshot']:
        payload.pop('temperature', None)
    elif provider == 'minimax':
        payload.pop('temperature', None)
        payload['reasoning_split'] = True
        if settings.effective_model in MODEL_PROFILES['minimax']:
            payload['max_completion_tokens'] = payload.pop('max_tokens')
    elif provider == 'spark' and settings.effective_model == 'lite':
        payload['max_tokens'] = min(payload['max_tokens'], 4096)
    return payload


def balance_info(settings, protocol='auto'):
    provider = identify(settings.base_url, regional_balances=True)
    item = PROVIDERS.get(provider, {})
    resolved = item.get('balance_protocol', 'unsupported') if protocol == 'auto' else protocol
    message = ''
    if resolved == 'disabled':
        message = '已关闭此密钥的余额查询；可单独测活。'
    elif resolved == 'unsupported':
        message = item.get('balance_message', '此接口未适配余额查询，可选择兼容协议或到服务商控制台查看；可单独测活。')
    return {'resolved_balance_protocol': resolved, 'balance_message': message, 'provider': provider,
            'balance_credentials_required': resolved in CLOUD_BALANCE_PROTOCOLS,
            'balance_console_url': item.get('console_url', '')}
