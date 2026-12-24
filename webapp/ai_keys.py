"""Encrypted administrator key registry and effective web-service credentials."""
from dataclasses import replace
import hashlib
import json
import secrets
from threading import Lock

from fastapi import HTTPException
from webapp.access import current_actor
from webapp import ai_probes, ai_balances
from src import ai_reasoning
from src.ai_providers import BALANCE_PROTOCOLS, balance_info, documented_capability
from src import ai_protocols

STORE_PROVIDER = lambda: None
_CONTEXT_LOCK = Lock()
_CONTEXT_ATTEMPTED = set()
USES = {'all': '通用（当前模型）', 'extraction': '材料提取兜底', 'knowledge': '知识问答',
        'report': '风险解读与报告', 'tutor': '教学答疑与备课出题', 'none': '仅检测'}
PROTOCOLS = set(BALANCE_PROTOCOLS)
BUSINESS_USES = ('extraction', 'knowledge', 'report', 'tutor')


def selected_usages(value):
    if value == 'all':
        return list(BUSINESS_USES)
    if value == 'none':
        return []
    if value in BUSINESS_USES:
        return [value]
    try:
        items = json.loads(value)
        if isinstance(items, list) and all(item in BUSINESS_USES for item in items):
            return [item for item in BUSINESS_USES if item in items]
    except (ValueError, TypeError):
        pass
    return []


def encode_usages(usage, usages):
    if usages is None:
        if usage not in USES:
            raise HTTPException(422, '用途无效。')
        return usage
    if (not isinstance(usages, list) or any(item not in BUSINESS_USES for item in usages) or
            len(set(usages)) != len(usages)):
        raise HTTPException(422, '请选择不重复的有效业务用途。')
    return json.dumps([item for item in BUSINESS_USES if item in usages])


def migrate(db):
    columns = {row['name'] for row in db.execute('PRAGMA table_info(ai_service_keys)')}
    for name, definition in [('usage', "TEXT NOT NULL DEFAULT 'all'"),
                             ('balance_protocol', "TEXT NOT NULL DEFAULT 'auto'"),
                             ('json_mode', 'INTEGER NOT NULL DEFAULT 1'),
                             ('vision', 'INTEGER NOT NULL DEFAULT 1'),
                             ('reasoning_effort', "TEXT NOT NULL DEFAULT ''"),
                             ('reasoning_protocol', "TEXT NOT NULL DEFAULT ''")]:
        if name not in columns:
            db.execute('ALTER TABLE ai_service_keys ADD COLUMN ' + name + ' ' + definition)
    if 'api_protocol' not in columns:
        db.execute("ALTER TABLE ai_service_keys ADD COLUMN api_protocol TEXT NOT NULL DEFAULT 'auto'")
    if 'balance_credentials' not in columns:
        db.execute('ALTER TABLE ai_service_keys ADD COLUMN balance_credentials TEXT')
    db.execute('''CREATE TABLE IF NOT EXISTS ai_key_priority
                  (credential_id TEXT PRIMARY KEY, sort_order INTEGER NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS ai_model_capabilities
                  (credential_id TEXT NOT NULL,model TEXT NOT NULL,capability TEXT NOT NULL,
                   checked_at TEXT NOT NULL,PRIMARY KEY(credential_id,model))''')


def _saved_settings(settings, row):
    return replace(settings, enabled=True, base_url=row['base_url'], model=row['model'],
                   api_key=row['secret_value'], backup_api_keys=(), json_mode=bool(row['json_mode']),
                   vision=bool(row['vision']), disable_thinking=bool(row['disable_thinking']),
                   reasoning_effort=row['reasoning_effort'], reasoning_protocol=row['reasoning_protocol'],
                   api_protocol=row['api_protocol'])


def credential_id(settings):
    return hashlib.sha256((settings.base_url.rstrip('/') + '\0' + settings.api_key).encode()).hexdigest()


def capability(db, settings):
    row = db.execute('SELECT capability,checked_at FROM ai_model_capabilities WHERE credential_id=? AND model=?',
                     (_capability_id(settings), settings.effective_model)).fetchone()
    recorded = ({**json.loads(row['capability']), 'checked_at': row['checked_at']} if row else
                ai_probes.reasoning_capability({}))
    documented = documented_capability(settings)
    legacy_claude_toggle = (recorded['state'] == 'toggle' and not recorded.get('effort_declared') and
                           documented.get('levels') and str(recorded.get('protocol', '')).startswith('anthropic') and
                           recorded.get('protocol') == documented.get('protocol'))
    if recorded['state'] == 'unknown' or legacy_claude_toggle:
        result = {**recorded, **documented}
        if legacy_claude_toggle:
            result['can_disable'] = recorded.get('can_disable') is True and documented.get('can_disable') is True
        return result
    return recorded


def save_capabilities(db, settings, data):
    cid = _capability_id(settings)
    db.execute('DELETE FROM ai_model_capabilities WHERE credential_id=?', (cid,))
    db.executemany('INSERT INTO ai_model_capabilities VALUES (?,?,?,?)',
                   [(cid, model, json.dumps(info), store_now()) for model, info in data.items()])


def _capability_id(settings):
    # Preserve existing Chat metadata; native protocols get their own evidence.
    cid, protocol = credential_id(settings), ai_protocols.resolve(settings)
    return cid if protocol == 'chat' else hashlib.sha256((cid + '\0' + protocol).encode()).hexdigest()


def context_budget(settings, store=None):
    """Budget the selected credential/model; reserve output, instructions and headroom."""
    store = store if store is not None else STORE_PROVIDER()
    info = {}
    if store is not None:
        with store.connect() as db:
            info = capability(db, settings)
        identity = (_capability_id(settings), settings.effective_model)
        if not info.get('context_window') and not settings.problem():
            with _CONTEXT_LOCK:
                refresh = identity not in _CONTEXT_ATTEMPTED
                _CONTEXT_ATTEMPTED.add(identity)
            if refresh:
                try:
                    data = ai_probes.models(settings, with_capabilities=True)['capabilities']
                    with store.connect() as db:
                        save_capabilities(db, settings, data)
                        info = capability(db, settings)
                except ai_probes.TransportError:
                    pass  # Unknown capacity stays explicitly labelled; never guess 1M.
    limits = ai_probes.context_capability(info)
    capacity = limits.get('context_window', 128000)
    output = min(settings.max_tokens, limits.get('max_output_tokens', settings.max_tokens))
    instructions, headroom = 8192, max(4096, capacity // 20)
    available = max(256, capacity - output - instructions - headroom)
    target = min(128000, capacity * 3 // 5, available)
    return {'model': settings.effective_model, 'context_window': limits.get('context_window'),
            'capacity_source': 'provider_models' if limits.get('context_window') else 'conservative_fallback',
            'planning_context_window': capacity, 'output_reserve': output,
            'instruction_reserve': instructions, 'safety_reserve': headroom,
            'input_budget': max(256, target), 'default_input_target': 128000, 'cache_tokens_included': True,
            'estimator': 'utf8_bytes_upper_bound', 'checked_at': info.get('checked_at')}


def _reasoning_settings(db, target, effort):
    chosen = target.reasoning_effort if effort is None else effort
    if chosen and not ai_reasoning.allowed(capability(db, target), chosen):
        raise HTTPException(422, '该模型未确认支持此思考程度，请从上游获取能力并选择可用档位。')
    if effort is None:
        if not _reasoning_valid(db, target):
            raise HTTPException(422, '已保存的思考配置与上游能力不符，请选择上游默认或重新获取能力。')
        return replace(target, disable_thinking=chosen == 'none') if chosen else target
    return replace(target, reasoning_effort=chosen,
                   reasoning_protocol=capability(db, target)['protocol'] if chosen != 'default' else '',
                   disable_thinking=chosen == 'none')


def _reasoning_valid(db, item):
    return _matches_reasoning(item, capability(db, item))


def _matches_reasoning(item, info):
    if not item.reasoning_effort:
        return not item.disable_thinking or info.get('can_disable') is not False
    return ai_reasoning.allowed(info, item.reasoning_effort) and (
        item.reasoning_effort == 'default' or info['protocol'] == item.reasoning_protocol)


def _entries(settings, db):
    removed = {row['id'] for row in db.execute('SELECT id FROM ai_key_exclusions')}
    saved = {row['id']: dict(row) for row in db.execute('SELECT * FROM ai_service_keys ORDER BY created_at,id')}
    entries, seen = [], set()
    for index, item in enumerate(ai_probes.configured(settings)):
        cid = credential_id(item)
        if cid in removed:
            continue
        row = saved.get(cid)
        if row:
            item = _saved_settings(settings, row)
        entries.append({'settings': item, 'name': row['name'] if row else
                        ('主用密钥' if item.api_key == settings.api_key.strip() else
                         f'备用密钥 {index if settings.api_key.strip() else index + 1}'),
                        'source': 'database' if row else 'environment',
                        'revision': row['revision'] if row else ai_probes.identity(item),
                        'usage': row['usage'] if row else 'all',
                        'balance_protocol': row['balance_protocol'] if row else 'auto',
                        'balance_credentials': json.loads(row['balance_credentials']) if row and row['balance_credentials'] else {}})
        seen.add(cid)
    for cid, row in saved.items():
        if cid in seen or cid in removed:
            continue
        item = _saved_settings(settings, row)
        entries.append({'settings': item, 'name': row['name'], 'source': 'database', 'revision': row['revision'],
                        'usage': row['usage'], 'balance_protocol': row['balance_protocol'],
                        'balance_credentials': json.loads(row['balance_credentials']) if row['balance_credentials'] else {}})
    for entry in entries:
        entry['usages'] = selected_usages(entry['usage'])
    priority = {row['credential_id']: row['sort_order'] for row in db.execute('SELECT * FROM ai_key_priority')}
    for entry in entries:
        entry['_priority'] = priority.get(credential_id(entry['settings']))
    if priority:
        entries.sort(key=lambda entry: priority.get(credential_id(entry['settings']), float('inf')))
    return entries


def order_revision(items):
    snapshot = [(index, ai_probes.identity(item['settings']), item['revision'], item.get('_priority'))
                for index, item in enumerate(items)]
    return hashlib.sha256(json.dumps(snapshot).encode()).hexdigest()


def reorder(store, user, settings, key_ids, revision):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current_actor(db, user, {'platform_admin'})
        items = _entries(settings, db)
        if order_revision(items) != revision:
            raise HTTPException(409, '密钥列表已变更，请刷新后重新排序。')
        lookup = {ai_probes.identity(item['settings']): item for item in items}
        if len(key_ids) != len(items) or set(key_ids) != set(lookup):
            raise HTTPException(422, '请为所有密钥指定不重复的顺序。')
        ordered = [lookup[key] for key in key_ids]
        db.execute('DELETE FROM ai_key_priority')
        db.executemany('INSERT INTO ai_key_priority(credential_id,sort_order) VALUES (?,?)',
                       [(credential_id(item['settings']), i) for i, item in enumerate(ordered)])
        store._log(db, user, 'ai_keys_reordered', 'ai_key', 'pool', json.dumps(key_ids))
        saved_items = _entries(settings, db)
    return {'order_revision': order_revision(saved_items)}


def in_pool(item, settings):
    return (item.base_url == settings.base_url and item.effective_model == settings.effective_model and
            ai_protocols.resolve(item) == ai_protocols.resolve(settings))


def entries(settings, store):
    with store.connect() as db:
        return _entries(settings, db)


def apply(settings, store=None, *, usage='all'):
    store = store if store is not None else STORE_PROVIDER()
    if store is None:
        return settings
    with store.connect() as db:
        items = _entries(settings, db)
        valid = {ai_probes.identity(entry['settings']) for entry in items if _reasoning_valid(db, entry['settings'])}
        has_priority = db.execute('SELECT 1 FROM ai_key_priority LIMIT 1').fetchone() is not None
    candidates = [entry for entry in items
                  if (in_pool(entry['settings'], settings) if entry['usage'] == 'all' else usage in entry['usages'])]
    if not has_priority:
        candidates.sort(key=lambda entry: entry['usage'] == 'all')
    selected = candidates[0]['settings'] if candidates else settings
    keys = tuple(dict.fromkeys(entry['settings'].api_key for entry in candidates
                              if same_profile(entry['settings'], selected) and ai_probes.identity(entry['settings']) in valid))
    return replace(selected, enabled=settings.enabled, api_key=keys[0] if keys else '', backup_api_keys=keys[1:])


def same_profile(left, right):
    return (left.base_url, left.effective_model, left.json_mode, left.disable_thinking, left.vision,
            left.reasoning_effort, left.reasoning_protocol, ai_protocols.resolve(left)) == (
        right.base_url, right.effective_model, right.json_mode, right.disable_thinking, right.vision,
        right.reasoning_effort, right.reasoning_protocol, ai_protocols.resolve(right))


def catalog(settings, store, user):
    with store.connect() as db:
        db.execute('BEGIN')
        items = _entries(settings, db)
        for entry in items:
            entry['capability'] = capability(db, entry['settings'])
    logs = store.list_ai_key_probes(user, [ai_probes.identity(entry['settings']) for entry in items])
    last = ai_probes.latest_results(logs)
    data = ai_probes.catalog(replace(settings, api_key='', backup_api_keys=()), [])
    data.update(order_revision=order_revision(items),
                usages=[{'id': key, 'name': name} for key, name in USES.items()],
                billing_accounts=ai_probes.billing_accounts(),
                balance_credential_providers=[{'id': key, **value} for key, value in ai_balances.CLOUDS.items()],
                default_base_url=settings.base_url, default_model=settings.model,
                default_api_protocol=settings.api_protocol,
                default_json_mode=settings.json_mode, default_vision=settings.vision,
                default_disable_thinking=settings.disable_thinking, default_reasoning_effort=ai_reasoning.mode(settings))
    for entry in items:
        info = entry['capability']
        row = ai_probes.catalog_key(entry['settings'], entry['name'], last)
        if not _matches_reasoning(entry['settings'], info):
            row['problem'] = '上游未确认支持已保存的思考程度，请编辑配置。'
        row.update(source=entry['source'], revision=entry['revision'],
                   in_call_pool=bool(entry['usages']) and (entry['usage'] != 'all' or
                   in_pool(entry['settings'], settings)),
                   usage=entry['usage'] if entry['usage'] in USES else 'multiple' if entry['usages'] else 'none',
                   usages=entry['usages'], detected_balance_protocol=row['balance_protocol'],
                   balance_protocol=entry['balance_protocol'],
                   json_mode=entry['settings'].json_mode, vision=entry['settings'].vision,
                   api_protocol=entry['settings'].api_protocol, resolved_api_protocol=ai_protocols.resolve(entry['settings']),
                   disable_thinking=entry['settings'].disable_thinking,
                   reasoning_effort=ai_reasoning.mode(entry['settings']), reasoning_capability=info,
                   reasoning_legacy=not entry['settings'].reasoning_effort)
        row.update(balance_info(entry['settings'], entry['balance_protocol']))
        row['balance_credentials_configured'] = bool(entry['balance_credentials'] and
            entry['balance_credentials'].get('provider') == row['resolved_balance_protocol'])
        row['balance_credentials_provider'] = entry['balance_credentials'].get('provider', '')
        data['keys'].append(row)
    return data


def add(store, user, settings, *, name, key, provider, model, base_url='', usage=None,
        balance_protocol='auto', json_mode=None, vision=None, disable_thinking=None, reasoning_effort=None, usages=None,
        api_protocol=None, balance_credentials=None):
    target = ai_probes.temporary(settings, provider, key.strip(), model.strip(), base_url)
    if base_url:
        target = replace(target, base_url=base_url.strip().rstrip('/'))
    target = replace(target, api_protocol=target.api_protocol if api_protocol is None else api_protocol,
                     json_mode=target.json_mode if json_mode is None else json_mode,
                     vision=target.vision if vision is None else vision,
                     disable_thinking=target.disable_thinking if disable_thinking is None else disable_thinking)
    usage = usage if usage is not None else 'all' if in_pool(target, settings) else 'none'
    usage = encode_usages(usage, usages)
    if balance_protocol not in PROTOCOLS:
        raise HTTPException(422, '用途或余额协议无效。')
    if not name.strip() or target.problem():
        raise HTTPException(422, '请填写名称、有效密钥和模型名称，并核对服务端接口配置。')
    cid, revision = credential_id(target), secrets.token_hex(16)
    try:
        balance_credentials = ai_balances.credentials(balance_credentials, balance_info(target, balance_protocol)['resolved_balance_protocol'])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current_actor(db, user, {'platform_admin'})
        target = _reasoning_settings(db, target, reasoning_effort)
        existing = _entries(settings, db)
        if any(credential_id(entry['settings']) == cid for entry in existing):
            raise HTTPException(409, '此接口的密钥已经存在，请勿重复加入。')
        if len(existing) >= 30:
            raise HTTPException(409, '密钥列表最多保留 30 把，请先移除不再使用的密钥。')
        if selected_usages(usage) and sum(bool(entry['usages']) and same_profile(entry['settings'], target) for entry in existing) >= 10:
            raise HTTPException(409, '同一业务接口和模型的主备密钥合计最多 10 把。')
        db.execute('DELETE FROM ai_key_exclusions WHERE id=?', (cid,))
        db.execute('''INSERT INTO ai_service_keys(id,name,base_url,model,secret_value,disable_thinking,revision,created_at,
                      usage,balance_protocol,json_mode,vision,reasoning_effort,reasoning_protocol,api_protocol,balance_credentials) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (cid, name.strip(), target.base_url, target.model,
                    db.field_codec.seal(target.api_key, 'ai_service_keys', 'secret_value', cid),
                    int(target.disable_thinking), revision, store_now(), usage, balance_protocol,
                    int(target.json_mode), int(target.vision), target.reasoning_effort, target.reasoning_protocol, target.api_protocol,
                    db.field_codec.seal(json.dumps(balance_credentials), 'ai_service_keys', 'balance_credentials', cid) if balance_credentials else None))
        store._log(db, user, 'ai_key_added', 'ai_key', ai_probes.identity(target),
                   json.dumps({'in_call_pool': in_pool(target, settings)}))
    return {'id': ai_probes.identity(target)}


def _find(db, user, settings, key_id, revision):
    current_actor(db, user, {'platform_admin'})
    entry = next((entry for entry in _entries(settings, db)
                  if ai_probes.identity(entry['settings']) == key_id), None)
    if entry is None:
        raise HTTPException(404, '密钥已移除或配置已变更，请刷新列表。')
    if entry['revision'] != revision:
        raise HTTPException(409, '密钥已被修改，请刷新后再操作。')
    return entry


def update(store, user, settings, key_id, revision, *, name=None, key='', base_url=None, model=None,
           usage=None, balance_protocol=None, json_mode=None, vision=None, disable_thinking=None, reasoning_effort=None, usages=None,
           api_protocol=None, balance_credentials=None, clear_balance_credentials=False):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        entry = _find(db, user, settings, key_id, revision)
        old = entry['settings']
        target = replace(old, api_key=key.strip() or old.api_key,
                         api_protocol=old.api_protocol if api_protocol is None else api_protocol,
                         base_url=old.base_url if base_url is None else base_url.strip().rstrip('/'),
                         model=old.model if model is None else model.strip(),
                         json_mode=old.json_mode if json_mode is None else json_mode,
                         vision=old.vision if vision is None else vision,
                         disable_thinking=old.disable_thinking if disable_thinking is None else disable_thinking)
        name = entry['name'] if name is None else name.strip()
        usage = entry['usage'] if usage is None else usage
        if usages is not None or usage != entry['usage']:
            usage = encode_usages(usage, usages)
        balance_protocol = entry['balance_protocol'] if balance_protocol is None else balance_protocol
        target = _reasoning_settings(db, target, reasoning_effort)
        if not name or target.problem() or balance_protocol not in PROTOCOLS:
            raise HTTPException(422, '请核对名称、接口地址、模型、密钥和用途。')
        try:
            balance_credentials = ai_balances.credentials(balance_credentials,
                balance_info(target, balance_protocol)['resolved_balance_protocol'], entry['balance_credentials'], clear=clear_balance_credentials)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        oldcid, cid = credential_id(old), credential_id(target)
        others = [item for item in _entries(settings, db) if credential_id(item['settings']) != oldcid]
        if any(credential_id(item['settings']) == cid for item in others):
            raise HTTPException(409, '此接口的密钥已存在，不能覆盖另一条记录。')
        if selected_usages(usage) and sum(bool(item['usages']) and same_profile(item['settings'], target) for item in others) >= 10:
            raise HTTPException(409, '同一服务配置的主备密钥最多 10 把。')
        if oldcid != cid:
            db.execute('UPDATE ai_key_priority SET credential_id=? WHERE credential_id=?', (cid, oldcid))
            db.execute('INSERT OR IGNORE INTO ai_key_exclusions(id,created_at) VALUES (?,?)', (oldcid, store_now()))
        db.execute('DELETE FROM ai_service_keys WHERE id=?', (oldcid,))
        db.execute('DELETE FROM ai_key_exclusions WHERE id=?', (cid,))
        newrevision = secrets.token_hex(16)
        db.execute('''INSERT INTO ai_service_keys(id,name,base_url,model,secret_value,disable_thinking,revision,created_at,
                      usage,balance_protocol,json_mode,vision,reasoning_effort,reasoning_protocol,api_protocol,balance_credentials) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (cid, name, target.base_url, target.model,
                    db.field_codec.seal(target.api_key, 'ai_service_keys', 'secret_value', cid),
                    int(target.disable_thinking), newrevision, store_now(), usage, balance_protocol,
                    int(target.json_mode), int(target.vision), target.reasoning_effort, target.reasoning_protocol, target.api_protocol,
                    db.field_codec.seal(json.dumps(balance_credentials), 'ai_service_keys', 'balance_credentials', cid) if balance_credentials else None))
        store._log(db, user, 'ai_key_updated', 'ai_key', ai_probes.identity(target),
                   json.dumps({'usage': usage, 'credential_changed': cid != oldcid}))
    return {'id': ai_probes.identity(target), 'revision': newrevision}


def reveal(store, user, settings, key_id, revision):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        entry = _find(db, user, settings, key_id, revision)
        store._log(db, user, 'ai_key_viewed', 'ai_key', key_id)
        return {'api_key': entry['settings'].api_key}


def remove(store, user, settings, key_id, revision):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current_actor(db, user, {'platform_admin'})
        target = next((entry for entry in _entries(settings, db)
                       if ai_probes.identity(entry['settings']) == key_id), None)
        if target is None:
            raise HTTPException(404, '密钥已移除或配置已变更，请刷新列表。')
        if target['revision'] != revision:
            raise HTTPException(409, '密钥已重新加入，请刷新后再决定是否删除。')
        cid = credential_id(target['settings'])
        # Exclusion also prevents an environment credential from reappearing on restart.
        db.execute('INSERT OR IGNORE INTO ai_key_exclusions(id,created_at) VALUES (?,?)', (cid, store_now()))
        db.execute('DELETE FROM ai_key_priority WHERE credential_id=?', (cid,))
        db.execute('DELETE FROM ai_service_keys WHERE id=?', (cid,))
        db.execute('DELETE FROM ai_model_capabilities WHERE credential_id=?', (cid,))
        store._log(db, user, 'ai_key_removed', 'ai_key', key_id)
    return {'removed': True}


def store_now():
    from datetime import UTC, datetime
    return datetime.now(UTC).isoformat(timespec='microseconds')
