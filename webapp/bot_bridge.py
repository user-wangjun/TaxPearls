"""Signed internal bot transport. Old Feishu clients share the same replay ledger."""
import hashlib
import hmac
import re
import time

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from webapp import bot_tasks, channel_bindings as bindings

INTERNAL_PATH = '/api/internal/bot'
LIMIT = 4096


class BridgeBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    channel: str = Field(default='', max_length=32)
    app_id: str = Field(max_length=256)
    operation: str = Field(max_length=20)
    binding_tag: str = Field(default='', max_length=64)
    operation_id: str = Field(default='', max_length=32)
    view: str = Field(default='', max_length=20)
    page: int = Field(default=0, ge=0, le=9, strict=True)
    subject: str = Field(default='', max_length=256)
    chat: str = Field(default='', max_length=256)
    event_id: str = Field(default='', max_length=256)
    id: str = Field(default='', max_length=64)
    confirmation: str = Field(default='', max_length=128, repr=False)


def register(app, store_provider, adapters):
    legacy_path = adapters['feishu'].INTERNAL_PATH

    @app.post(legacy_path, include_in_schema=False)
    @app.post(INTERNAL_PATH, include_in_schema=False)
    async def bridge(request: Request):
        path = request.scope['route'].path
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 8192:
                raise HTTPException(413, '请求过大。')
        stamp = request.headers.get('x-tp-time', '')
        nonce = request.headers.get('x-tp-nonce', '')
        signature = request.headers.get('x-tp-signature', '')
        if (not re.fullmatch(r'[0-9]{1,12}', stamp) or abs(time.time() - int(stamp)) > 60
                or not re.fullmatch(r'[0-9a-f]{32}', nonce) or not re.fullmatch(r'[0-9a-f]{64}', signature)):
            raise HTTPException(401, '桥接鉴权失败。')
        try:
            body = BridgeBody.model_validate_json(raw)
        except ValueError:
            raise HTTPException(422, '桥接参数无效。') from None
        if path == legacy_path:
            if 'channel' in body.model_fields_set:
                raise HTTPException(422, '旧接口不接受渠道参数。')
            body.channel = 'feishu'
        adapter = adapters.get(body.channel)
        if adapter is None:
            raise HTTPException(422, '不支持的机器人渠道。')
        config = adapter.settings()
        message = '\n'.join(['POST', path, stamp, nonce, hashlib.sha256(raw).hexdigest()])
        expected = hmac.new(config.bridge_key, message.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise HTTPException(401, '桥接鉴权失败。')
        if body.app_id != config.app_id:
            raise HTTPException(403, '应用不匹配。')
        store = store_provider()
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM feishu_bridge_nonces WHERE expires_at<=?', (time.time(),))
            if db.execute('SELECT 1 FROM feishu_bridge_nonces WHERE nonce=?', (nonce,)).fetchone():
                raise HTTPException(409, '桥接请求已使用。')
            if db.execute('SELECT COUNT(*) FROM feishu_bridge_nonces').fetchone()[0] >= LIMIT:
                raise HTTPException(429, '桥接请求过于频繁。')
            db.execute('INSERT INTO feishu_bridge_nonces VALUES (?,?)', (nonce, time.time() + 120))
        if body.operation == 'lookup':
            if not config.valid_subject(body.subject):
                raise HTTPException(422, '机器人会话身份无效。')
            actor = bindings.actor_for_subject(store, config.scope, body.subject)
            result = {'state': 'bound' if actor else 'unbound'}
        elif body.operation == 'binding_unlink':
            if not config.valid_subject(body.subject) or not re.fullmatch(r'[0-9a-f]{64}', body.binding_tag):
                raise HTTPException(422, '解除绑定请求无效，请重新读取账户状态。')
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute("SELECT id FROM channel_bindings WHERE channel=? AND scope_key=? AND subject_key=?",
                                 (config.scope.channel, config.scope.key, bindings._digest(body.subject))).fetchone()
                if row:
                    user, _ = bot_tasks.actor(db, config, body.subject, body.binding_tag)
                    bindings.unlink_for_actor(db, user, row['id'])
            result = {'state': 'unbound'}
        elif body.operation in {'task_menu', 'task_list', 'task_create'}:
            result = bot_tasks.execute(store, config, body)
        else:
            result = adapter.handle_operation(store, config, body)
        return JSONResponse(result)
