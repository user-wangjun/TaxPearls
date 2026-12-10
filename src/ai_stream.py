"""Bounded asynchronous Chat Completions stream; never replay a started response."""
import asyncio
import time

import httpx2 as httpx

from src.ai_transport import (
    TransportError, chat_request, _key_identity, _cooldown_status, _key_lock, _key_failures, _KEY_COOLDOWN_SECONDS,
)
from src import ai_protocols


async def chat_stream(settings, messages, *, max_tokens):
    payload = chat_request(settings, messages, temperature=0.2, max_tokens=max_tokens, stream=True)
    # read timeout is separate from the total deadline. Cancellation closes the socket.
    try:
        async with asyncio.timeout(min(settings.timeout, 180)):
            async with httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(30, connect=10)) as client:
                last_status = None
                for key in settings.api_keys:
                    identity = _key_identity(settings.base_url, key)
                    status = _cooldown_status(identity, time.monotonic())
                    if status is not None:
                        last_status = status
                        continue
                    async with client.stream("POST", ai_protocols.endpoint(settings, stream=True),
                                             json=payload, headers=ai_protocols.headers(settings, key)) as response:
                        if response.status_code in {401, 402}:
                            last_status = response.status_code
                            with _key_lock:
                                _key_failures[identity] = (time.monotonic() + _KEY_COOLDOWN_SECONDS, last_status)
                            continue
                        if response.status_code != 200:
                            raise TransportError('http', response.status_code)
                        if 'text/event-stream' not in response.headers.get('content-type', ''):
                            raise TransportError('schema')
                        buffer, total, event = b'', 0, []
                        state = ai_protocols.StreamState(ai_protocols.resolve(settings))
                        # SSE metadata and ignored reasoning may repeat for every
                        # token. Bound wire traffic by the requested output size,
                        # independently from the visible answer's own size gate.
                        wire_limit = min(32*1024*1024, max(1024*1024, max_tokens*2048))
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > wire_limit:
                                raise TransportError('oversized')
                            buffer += chunk
                            while b'\n' in buffer:
                                line, buffer = buffer.split(b'\n', 1)
                                if len(line) > 256*1024:
                                    raise TransportError('oversized')
                                line = line.rstrip(b'\r')
                                value = None
                                if line.startswith(b'data:'):
                                    if state.protocol == 'chat':
                                        value = line[5:].strip()
                                    else:
                                        event.append(line[5:].lstrip())
                                        if sum(map(len, event)) > 256 * 1024:
                                            raise TransportError('oversized')
                                elif not line and event:
                                    value = b'\n'.join(event); event = []
                                if value:
                                    try:
                                        parts = state.feed(value.decode('utf-8'))
                                    except ai_protocols.ProtocolError as exc:
                                        raise TransportError(exc.kind, finish_reason=exc.finish_reason) from None
                                    except (ValueError, KeyError, TypeError, AttributeError):
                                        raise TransportError('schema') from None
                                    # Only visible answer text is forwarded. Provider thinking,
                                    # signatures and Responses reasoning items remain private.
                                    for part in parts:
                                        yield part
                                if state.done:
                                    break
                            if state.done:
                                break
                            if len(buffer) > 256*1024:
                                raise TransportError('oversized')
                        if not state.finished or not state.done:
                            raise TransportError('incomplete')
                        return
                raise TransportError('keys_unavailable', last_status)
    except (TimeoutError, httpx.TimeoutException):
        raise TransportError('timeout') from None
    except httpx.HTTPError:
        raise TransportError('network') from None
    # ValueError is deliberately NOT caught here: consumer-side validation
    # errors raised around `yield` would otherwise be masked as schema faults.
    except (KeyError, TypeError, UnicodeError):
        raise TransportError('schema') from None
