"""Wire formats for text/image generation; credentials never appear in URLs."""
import base64
import re
from typing import Literal
from urllib.parse import quote

from src.ai_providers import identify

API_PROTOCOLS = {
    'auto': '自动识别', 'chat': 'OpenAI Chat Completions 兼容',
    'responses': 'OpenAI Responses', 'anthropic': 'Claude Messages', 'gemini': 'Gemini 原生 API',
}
APIProtocol = Literal['auto', 'chat', 'responses', 'anthropic', 'gemini']


class ProtocolError(ValueError):
    def __init__(self, kind, finish_reason=None):
        super().__init__(kind)
        self.kind, self.finish_reason = kind, finish_reason


def resolve(settings):
    if settings.api_protocol != 'auto':
        return settings.api_protocol
    return {'anthropic': 'anthropic', 'gemini': 'gemini'}.get(identify(settings.base_url), 'chat')


def generation_limit(body):
    return body.get('max_output_tokens', body.get('max_completion_tokens', body.get('max_tokens',
        body.get('generationConfig', {}).get('maxOutputTokens'))))


def headers(settings, key, *, json_body=True):
    protocol = resolve(settings)
    result = {'Accept': 'application/json'}
    if protocol == 'gemini':
        result['x-goog-api-key'] = key
    else:
        result['Authorization'] = 'Bearer ' + key
    if protocol == 'anthropic':
        result['anthropic-version'] = '2026-10-21'
    if json_body:
        result['Content-Type'] = 'application/json'
    return result


def endpoint(settings, *, stream=False):
    base, protocol = settings.base_url.rstrip('/'), resolve(settings)
    if protocol == 'gemini':
        model = settings.effective_model
        model = model[7:] if model.startswith('models/') else model
        if not model or len(model) > 200 or not re.fullmatch(r'[A-Za-z0-9_.-]+', model):
            raise ProtocolError('schema')
        action = ':streamGenerateContent?alt=sse' if stream else ':generateContent'
        return base + '/models/' + quote(model, safe='') + action
    return base + {'chat': '/chat/completions', 'responses': '/responses', 'anthropic': '/messages'}[protocol]


def _image(url):
    # Native image support is intentionally limited to the embedded page images
    # already produced by our extractor. Never fetch or forward arbitrary URLs.
    match = re.fullmatch(r'data:(image/(?:png|jpeg|gif|webp));base64,([A-Za-z0-9+/=\r\n]+)', url)
    if not match:
        raise ProtocolError('schema')
    try:
        base64.b64decode(match[2], validate=True)
    except ValueError:
        raise ProtocolError('schema') from None
    return match[1], match[2]


def _parts(content, protocol, role):
    values = [{'type': 'text', 'text': content}] if isinstance(content, str) else content
    if not isinstance(values, list):
        raise ProtocolError('schema')
    result = []
    for part in values:
        if part.get('type') == 'text' and isinstance(part.get('text'), str):
            result.append({'type': 'input_text', 'text': part['text']}
                          if protocol == 'responses' else {'type': 'text', 'text': part['text']}
                          if protocol == 'anthropic' else {'text': part['text']})
        elif part.get('type') == 'image_url':
            url = part['image_url']['url']
            if protocol == 'responses':
                _image(url)
                result.append({'type': 'input_image', 'image_url': url})
            else:
                mime, data = _image(url)
                result.append({'type': 'image', 'source': {'type': 'base64', 'media_type': mime, 'data': data}}
                              if protocol == 'anthropic' else {'inlineData': {'mimeType': mime, 'data': data}})
        else:
            raise ProtocolError('schema')
    return result


def payload(settings, chat):
    protocol = resolve(settings)
    if protocol == 'chat':
        return chat
    if protocol == 'gemini':
        endpoint(settings)  # Validate the model identifier before opening a connection.
    tokens = chat.get('max_completion_tokens', chat.get('max_tokens'))
    if protocol == 'responses':
        result = {'model': chat['model'], 'input': [], 'stream': chat['stream'],
                  'max_output_tokens': tokens, 'store': False}
        for item in chat['messages']:
            result['input'].append({'role': item['role'], 'content': _parts(item['content'], protocol, item['role'])})
        if settings.json_mode:
            result['text'] = {'format': {'type': 'json_object'}}
        if identify(settings.base_url) == 'openai' and 'temperature' in chat:
            result['temperature'] = chat['temperature']
        if 'reasoning_effort' in chat:
            result['reasoning'] = {'effort': chat['reasoning_effort']}
        return result
    system, messages = [], []
    for item in chat['messages']:
        if item['role'] in ('system', 'developer'):
            if not isinstance(item['content'], str):
                raise ProtocolError('schema')
            system.append(item['content'])
        else:
            if item['role'] not in ('user', 'assistant'):
                raise ProtocolError('schema')
            messages.append({'role': item['role'] if protocol == 'anthropic' else
                             'model' if item['role'] == 'assistant' else 'user',
                             'content' if protocol == 'anthropic' else 'parts':
                             _parts(item['content'], protocol, item['role'])})
    if protocol == 'anthropic':
        if settings.json_mode:
            system.append('Return a valid JSON object only, without markdown or surrounding text.')
        result = {'model': chat['model'], 'messages': messages, 'max_tokens': tokens, 'stream': chat['stream']}
        if system:
            result['system'] = '\n\n'.join(system)
        if 'thinking' in chat:
            thinking = dict(chat['thinking'])
            if thinking.get('type') == 'enabled':
                if tokens <= 1024:
                    raise ProtocolError('schema')
                thinking['budget_tokens'] = min(thinking['budget_tokens'], tokens - 1)
            result['thinking'] = thinking
        if 'output_config' in chat:
            result['output_config'] = chat['output_config']
        return result
    result = {'contents': messages, 'generationConfig': {'maxOutputTokens': tokens}}
    if system:
        result['systemInstruction'] = {'parts': [{'text': '\n\n'.join(system)}]}
    if settings.json_mode:
        result['generationConfig']['responseMimeType'] = 'application/json'
    if 'thinkingConfig' in chat:
        result['generationConfig']['thinkingConfig'] = chat['thinkingConfig']
    return result


def _text(parts, field='text', *, kind='type', expected='text'):
    values = []
    if not isinstance(parts, list):
        raise ProtocolError('schema')
    for part in parts:
        if not isinstance(part, dict):
            raise ProtocolError('schema')
        if kind == 'thought' and 'text' not in part:
            if set(part) <= {'thought', 'thoughtSignature'}:
                continue
            raise ProtocolError('incomplete')
        if (part.get(kind) == expected or kind == 'thought' and part.get(kind) is False) and part.get('thought') is not True:
            if not isinstance(part.get(field), str):
                raise ProtocolError('schema')
            values.append(part[field])
        elif part.get(kind) in ('refusal', 'tool_use', 'function_call'):
            raise ProtocolError('incomplete')
        elif kind == 'type' and part.get(kind) not in ('thinking', 'redacted_thinking'):
            raise ProtocolError('incomplete')
    return ''.join(values)


def response_text(data, protocol):
    if not isinstance(data, dict) or data.get('error'):
        raise ProtocolError('schema')
    if protocol == 'responses':
        if data.get('status') != 'completed':
            reason = (data.get('incomplete_details') or {}).get('reason')
            raise ProtocolError('incomplete', 'length' if reason == 'max_output_tokens' else None)
        parts = []
        for item in data['output']:
            if item.get('type') == 'message':
                if item.get('status', 'completed') != 'completed':
                    raise ProtocolError('incomplete')
                parts.extend(item['content'])
            elif item.get('type') != 'reasoning':
                raise ProtocolError('incomplete')
        result = _text(parts, expected='output_text')
    elif protocol == 'anthropic':
        if data.get('stop_reason') not in ('end_turn', 'stop_sequence'):
            raise ProtocolError('incomplete', 'length' if data.get('stop_reason') == 'max_tokens' else None)
        result = _text(data['content'])
    else:
        if data.get('promptFeedback', {}).get('blockReason'):
            raise ProtocolError('incomplete')
        candidate = data['candidates'][0]
        if candidate.get('finishReason') != 'STOP':
            raise ProtocolError('incomplete', 'length' if candidate.get('finishReason') == 'MAX_TOKENS' else None)
        parts = candidate['content']['parts']
        if any('functionCall' in item for item in parts):
            raise ProtocolError('incomplete')
        result = _text(parts, kind='thought', expected=None)
    if not result.strip():
        raise ProtocolError('empty')
    return result.strip()


class StreamState:
    """Validate provider terminal markers before a consumer can commit an answer."""
    def __init__(self, protocol):
        self.protocol, self.finished, self.done = protocol, False, False

    def feed(self, value):
        if value == '[DONE]':
            if self.protocol != 'chat' or not self.finished:
                raise ProtocolError('incomplete')
            self.done = True
            return []
        import json
        data = json.loads(value)
        if not isinstance(data, dict) or data.get('error') or data.get('type') == 'error':
            raise ProtocolError('schema')
        if self.done:
            raise ProtocolError('schema')
        texts = []
        if self.protocol == 'chat':
            for choice in data.get('choices', []):
                if choice.get('index', 0) != 0:
                    continue
                delta = choice.get('delta', {}).get('content')
                if delta is not None:
                    self._add(texts, delta)
                reason = choice.get('finish_reason')
                if reason is not None:
                    self._finish(reason == 'stop', reason == 'length')
        elif self.protocol == 'responses':
            kind = data.get('type')
            if kind == 'response.output_text.delta':
                self._add(texts, data['delta'])
            elif kind == 'response.completed':
                response_text(data['response'], 'responses')
                self.finished = self.done = True
            elif kind == 'response.incomplete':
                response_text(data.get('response', {'status': 'incomplete'}), 'responses')
                raise ProtocolError('incomplete')
            elif kind in ('response.failed', 'response.refusal.delta'):
                raise ProtocolError('incomplete')
            elif kind == 'response.output_item.added' and data['item'].get('type') not in ('message', 'reasoning'):
                raise ProtocolError('incomplete')
        elif self.protocol == 'anthropic':
            kind = data.get('type')
            if kind == 'content_block_start':
                block = data['content_block']
                if block.get('type') == 'text':
                    self._add(texts, block.get('text', ''))
                elif block.get('type') == 'tool_use':
                    raise ProtocolError('incomplete')
            elif kind == 'content_block_delta':
                delta = data['delta']
                if delta.get('type') == 'text_delta':
                    self._add(texts, delta['text'])
                elif delta.get('type') == 'input_json_delta':
                    raise ProtocolError('incomplete')
            elif kind == 'message_delta':
                reason = data['delta'].get('stop_reason')
                if reason is not None:
                    self._finish(reason in ('end_turn', 'stop_sequence'), reason == 'max_tokens')
            elif kind == 'message_stop':
                if not self.finished:
                    raise ProtocolError('incomplete')
                self.done = True
        else:
            if data.get('promptFeedback', {}).get('blockReason'):
                raise ProtocolError('incomplete')
            for candidate in data.get('candidates', []):
                if candidate.get('index', 0) != 0:
                    continue
                parts = candidate.get('content', {}).get('parts', [])
                if any('functionCall' in part for part in parts):
                    raise ProtocolError('incomplete')
                text = _text(parts, kind='thought', expected=None)
                self._add(texts, text)
                if candidate.get('finishReason'):
                    self._finish(candidate['finishReason'] == 'STOP', candidate['finishReason'] == 'MAX_TOKENS')
                    self.done = True
        return texts

    def _add(self, texts, value):
        if not isinstance(value, str) or self.finished and value:
            raise ProtocolError('schema')
        if value:
            texts.append(value)

    def _finish(self, success, length):
        if not success:
            raise ProtocolError('incomplete', 'length' if length else None)
        self.finished = True
