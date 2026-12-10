"""Reasoning configuration and provider-specific Chat Completions parameters."""
EFFORTS = ('minimal', 'low', 'medium', 'high', 'xhigh', 'max')
MODES = ('default', 'none', 'enabled', *EFFORTS)
PROTOCOLS = ('deepseek', 'openrouter', 'thinking', 'dashscope', 'siliconflow', 'minimax', 'reasoning_effort',
             'anthropic', 'anthropic_adaptive', 'anthropic_effort', 'gemini_level', 'gemini_budget')


def mode(settings):
    return settings.reasoning_effort or ('none' if settings.disable_thinking else 'default')


def parameters(settings):
    effort = settings.reasoning_effort
    if not effort:
        if not settings.disable_thinking:
            return {}
        from src.ai_providers import identify, documented_capability
        provider = identify(settings.base_url)
        info = documented_capability(settings)
        if info.get('can_disable') is False:
            return {}
        if info.get('protocol') == 'gemini_budget':
            return {'thinkingConfig': {'thinkingBudget': 0}}
        if provider in ('dashscope', 'siliconflow') and info:
            return {'enable_thinking': False}
        # Retain explicit legacy configuration for custom services; do not send
        # DeepSeek-only thinking parameters to unrelated official providers.
        return {'thinking': {'type': 'disabled'}} if provider in (None, 'deepseek') or info else {}
    if effort == 'default':
        return {}
    if settings.reasoning_protocol == 'openrouter':
        return {'reasoning': {'enabled': True} if effort == 'enabled' else {'effort': effort}}
    if settings.reasoning_protocol in ('deepseek', 'thinking'):
        data = {'thinking': {'type': 'disabled' if effort == 'none' else 'enabled'}}
        if effort in EFFORTS:
            data['reasoning_effort'] = effort
        return data
    if settings.reasoning_protocol == 'dashscope':
        if effort not in ('enabled', 'none'):
            raise ValueError('该百炼模型仅支持思考开关。')
        return {'enable_thinking': effort != 'none'}
    if settings.reasoning_protocol == 'siliconflow':
        data = {'enable_thinking': effort != 'none'}
        if effort in EFFORTS:
            data['reasoning_effort'] = effort
        return data
    if settings.reasoning_protocol == 'minimax':
        data = {'thinking': {'type': 'disabled' if effort == 'none' else 'adaptive'}}
        if effort in EFFORTS:
            data['reasoning_effort'] = effort
        return data
    if settings.reasoning_protocol == 'reasoning_effort':
        return {} if effort == 'enabled' else {'reasoning_effort': effort}
    if settings.reasoning_protocol in ('anthropic', 'anthropic_adaptive', 'anthropic_effort'):
        if effort == 'minimal':
            raise ValueError('Claude 不支持 minimal 思考等级。')
        if effort == 'none':
            return {'thinking': {'type': 'disabled'}}
        data = ({} if settings.reasoning_protocol == 'anthropic_effort' else
                {'thinking': {'type': 'adaptive'}} if settings.reasoning_protocol == 'anthropic_adaptive' else
                {'thinking': {'type': 'enabled', 'budget_tokens': min(2048, max(1024, settings.max_tokens // 2))}})
        if effort in EFFORTS:
            data['output_config'] = {'effort': effort}
        return data
    if settings.reasoning_protocol == 'gemini_level':
        if effort == 'enabled':
            return {}
        if effort not in ('minimal', 'low', 'medium', 'high'):
            raise ValueError('该 Gemini 模型不支持此思考等级。')
        return {'thinkingConfig': {'thinkingLevel': effort.upper()}}
    if settings.reasoning_protocol == 'gemini_budget':
        if effort not in ('enabled', 'none'):
            raise ValueError('此 Gemini 2.5 配置仅提供思考开关，不将等级猜测为 Token 预算。')
        return {'thinkingConfig': {'thinkingBudget': 0 if effort == 'none' else -1}}
    raise ValueError('思考配置缺少已确认的上游协议。')


def allowed(capability, effort):
    if effort == 'default':
        return True
    if effort == 'none':
        return capability.get('can_disable') is True
    if effort == 'enabled':
        return capability.get('can_enable') is True
    return effort in capability.get('levels', [])
