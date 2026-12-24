'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { resolve } = require('node:path');
const lark = require('@larksuiteoapi/node-sdk');
const { loadFeishuEnv, readConfig, safeLogger, createDispatcher } = require('./bot.cjs');

const env = { TAXPEARLS_FEISHU_APP_ID: 'cli_test', TAXPEARLS_FEISHU_APP_SECRET: 'synthetic-secret' };
const actionsOf = card => card.elements.find(item => item.tag === 'action').actions;
const bodyText = card => card.elements[1].columns[0].elements[0].text.content;

function fixture(options = {}, configEnv = {}) {
  const calls = [], logs = [];
  const client = { im: { message: { create: async request => {
    calls.push(request); return { code: 0, data: { message_id: 'om_reply' } };
  } } } };
  const config = readConfig({ ...env, ...configEnv });
  return { calls, logs, client, config, ...createDispatcher(config, client, { log: s => logs.push(s), ...options }) };
}
function event(type, body, header = {}) {
  return { schema: '2.0', header: { app_id: 'cli_test', event_type: type, event_id: 'evt_1', tenant_key: 'tenant_test', ...header }, event: body };
}
function message(patch = {}) {
  return event('im.message.receive_v1', {
    sender: { sender_id: { open_id: 'ou_test' }, sender_type: 'user', tenant_key: 'tenant_test' },
    message: { message_id: 'om_input', chat_id: 'oc_test', chat_type: 'p2p', message_type: 'text', content: JSON.stringify({ text: '菜单' }), ...patch },
  });
}
const dispatch = (f, e) => f.dispatcher.invoke(e, { needCheck: false }); // Authenticated WS dispatch contract.
async function menu(f) {
  await dispatch(f, message()); await f.drain();
  return JSON.parse(f.calls[0].data.content);
}

test('native shortcut labels route distinct actions through authenticated private messages',async()=>{
  const commands=[];
  const f=fixture({binding:{menu:async(...args)=>{commands.push(args);return {};}}});
  for(const [label,command] of [['唤出菜单','menu'],['账户状态','status'],['使用帮助','help']]) {
    await dispatch(f,message({message_id:'om_'+command,content:JSON.stringify({text:label})}));
    await f.drain();
    assert.deepEqual(commands.at(-1).slice(0,4),['ou_test','oc_test','om_'+command,command]);
  }
  await dispatch(f,message({chat_type:'group',content:JSON.stringify({text:'绑定状态'})}));
  await f.drain();assert.equal(commands.length,3);
});
function click(value, patch = {}) {
  return event('card.action.trigger', { operator: { open_id: 'ou_test', tenant_key: 'tenant_test' }, context: { open_chat_id: 'oc_test', open_message_id: 'om_reply' }, action: { tag: 'button', value }, ...patch });
}
function entered(eventId = 'visit_1') {
  return event('im.chat.access_event.bot_p2p_chat_entered_v1', {
    chat_id: 'oc_test', operator_id: { open_id: 'ou_test' },
  }, { event_id: eventId });
}
function firstConversation() {
  return { uuid: 'first_1', type: 'event_callback', event: {
    type: 'p2p_chat_create', app_id: 'cli_test', tenant_key: 'tenant_test', chat_id: 'oc_test',
    user: { open_id: 'ou_test' }, operator: { open_id: 'ou_test' },
  } };
}

test('entering a conversation sends the menu without a text message', async () => {
  const f = fixture(); await dispatch(f, entered()); await f.drain();
  assert.equal(f.calls.length, 1);
  const card = JSON.parse(f.calls[0].data.content);
  assert.match(bodyText(card), /请直接选择/);
  assert.equal((await dispatch(f, click(actionsOf(card)[0].value))).toast.type, 'success');
});
test('account status and help do not suppress an automatic binding menu', async () => {
  for (const label of ['账户状态', '使用帮助']) {
    const f = fixture({ binding: { menu: async (_subject, _chat, _id, command) => ({ command }) } });
    await dispatch(f, message({ content: JSON.stringify({ text: label }) }));
    await f.drain();
    await dispatch(f, entered());
    await f.drain();
    await dispatch(f, entered('visit_2'));
    await f.drain();
    assert.equal(f.calls.length, 2);
    assert.equal(JSON.parse(f.calls[1].data.content).command, 'menu');
  }
});
test('first creation and repeated enter events share the same automatic menu suppression', async () => {
  const f = fixture();
  await Promise.all([dispatch(f, firstConversation()), dispatch(f, entered()), dispatch(f, entered('visit_2'))]);
  await f.drain(); await dispatch(f, entered('visit_3')); await f.drain();
  assert.equal(f.calls.length, 1);
});
test('reopening refreshes an expired menu while manual messages still work', async () => {
  let stamp = 1000; const f = fixture({ now: () => stamp });
  await menu(f); await dispatch(f, entered()); await f.drain(); assert.equal(f.calls.length, 1);
  stamp += 600001; await dispatch(f, entered('visit_2')); await f.drain(); assert.equal(f.calls.length, 2);
  await dispatch(f, message({ message_id: 'om_new' })); await f.drain(); assert.equal(f.calls.length, 3);
});
test('enter events cannot bypass application, user, tenant or chat validation', async () => {
  const f = fixture({}, { TAXPEARLS_FEISHU_TENANT_KEY: 'tenant_test', TAXPEARLS_FEISHU_ALLOWED_OPEN_IDS: 'ou_test' });
  const foreign = entered(); foreign.header.app_id = 'cli_other';
  const tenant = entered(); tenant.header.tenant_key = 'tenant_other';
  const user = entered(); user.event.operator_id.open_id = 'ou_other';
  const malformed = entered(); delete malformed.event.operator_id;
  const chat = entered(); chat.event.chat_id = 'bad';
  const noId = entered(); noId.header.event_id = '';
  for (const value of [foreign, tenant, user, malformed, chat, noId]) await dispatch(f, value);
  await f.drain(); assert.equal(f.calls.length, 0);
});
test('automatic send failures permit retry without waiting for the suppression window', async () => {
  const f = fixture(); let attempt = 0;
  f.client.im.message.create = async request => {
    f.calls.push(request);
    if (++attempt === 1) throw new Error('synthetic');
    return { code: 0, data: { message_id: 'om_retry' } };
  };
  await dispatch(f, entered()); await f.drain(); await dispatch(f, entered()); await f.drain();
  assert.equal(f.calls.length, 2);
  assert.equal(f.calls[0].data.uuid, f.calls[1].data.uuid);
});
test('automatic menus are isolated per user and chat', async () => {
  const f = fixture(); const other = entered('visit_other');
  other.event.chat_id = 'oc_other'; other.event.operator_id.open_id = 'ou_other';
  await dispatch(f, entered()); await dispatch(f, other); await f.drain(); assert.equal(f.calls.length, 2);
});

test('only bot settings are read from the root .env and service overrides win', t => {
  t.mock.method(fs, 'readFileSync', file => {
    assert.equal(file, resolve(__dirname, '../../.env'));
    return [
      'TAXPEARLS_FEISHU_APP_ID=cli_file',
      'TAXPEARLS_FEISHU_APP_SECRET="file#secret"',
      'TAXPEARLS_FEISHU_TENANT_KEY=tenant_test',
      'TAXPEARLS_FEISHU_ALLOWED_OPEN_IDS=ou_1, ou_2',
      'TAXPEARLS_FEISHU_BINDING_ENABLED=1',
      'TAXPEARLS_FEISHU_BRIDGE_URL=http://127.0.0.1:8000',
      'TAXPEARLS_FEISHU_BRIDGE_KEY=' + 'ab'.repeat(32),
      'TAXPEARLS_FIELD_KEY=website-only',
    ].join('\n');
  });
  const service = { TAXPEARLS_FEISHU_APP_ID: 'cli_service' };
  const values = loadFeishuEnv(service);
  assert.equal(values.TAXPEARLS_FIELD_KEY, undefined);
  assert.equal(service.TAXPEARLS_FEISHU_APP_SECRET, undefined);
  const config = readConfig(values);
  assert.equal(config.appId, 'cli_service');
  assert.equal(config.appSecret, 'file#secret');
  assert.equal(config.tenantKey, 'tenant_test');
  assert.deepEqual([...config.allowedOpenIds], ['ou_1', 'ou_2']);
  assert.equal(config.binding.base, 'http://127.0.0.1:8000');
  assert.equal(config.binding.key.length, 32);
  assert.throws(() => readConfig(loadFeishuEnv({ TAXPEARLS_FEISHU_APP_SECRET: '' })), /项目根目录/);
});
test('service variables work without a root .env, other read errors are surfaced', t => {
  let code = 'ENOENT';
  t.mock.method(fs, 'readFileSync', () => { throw Object.assign(new Error(), { code }); });
  assert.deepEqual(readConfig(loadFeishuEnv(env)), readConfig(env));
  code = 'EACCES';
  assert.throws(() => loadFeishuEnv(env), { code });
});
test('missing credentials fail without printing values', () => {
  assert.throws(() => readConfig({ TAXPEARLS_FEISHU_APP_SECRET: 'secret-not-for-logs' }),
    error => error.message.includes('项目根目录 .env') && !error.message.includes('secret-not-for-logs'));
  assert.throws(() => readConfig({ ...env, TAXPEARLS_FEISHU_APP_ID: 'https://example.com' }));
});
test('SDK logs never forward credentials, payloads, URLs or errors', () => {
  const logs = [], logger = safeLogger(s => logs.push(s));
  for (const method of ['trace', 'debug', 'info', 'warn', 'error']) logger[method]('synthetic-secret', { content: 'private-body' });
  assert.equal(logs.length, 2);
  assert.ok(logs.every(s => !s.includes('synthetic-secret') && !s.includes('private-body')));
});
test('a private message creates a real SDK request containing the three approved entries', async () => {
  const f = fixture(); const card = await menu(f);
  assert.deepEqual(actionsOf(card).map(a => a.text.content), ['创建任务', '进行中的任务', '已完成的任务']);
  assert.equal(f.calls[0].params.receive_id_type, 'chat_id');
  assert.equal(f.calls[0].data.receive_id, 'oc_test');
  assert.match(bodyText(card), /尚未接入真实任务/);
});
test('all three card buttons return an immediate toast and replacement card', async () => {
  const f = fixture(); const card = await menu(f);
  assert.equal(card.elements[0].background_style, 'cus-heading');
  assert.equal(card.elements[1].background_style, 'cus-card');
  assert.equal(card.config.style.color['cus-card'].dark_mode, 'rgba(33,40,48,1)');
  for (const action of actionsOf(card)) {
    const result = await dispatch(f, click(action.value));
    assert.equal(result.toast.type, 'success');
    assert.equal(result.card.type, 'raw');
    assert.deepEqual(result.card.data.config, card.config);
    assert.equal(result.card.data.elements[1].background_style, 'cus-card');
    assert.ok(bodyText(result.card.data).includes(action.text.content));
  }
  assert.equal(f.calls.length, 1); // Callbacks have no business side effects or additional API calls.
});
test('duplicate and concurrent message events send only one card', async () => {
  const f = fixture();
  await Promise.all([dispatch(f, message()), dispatch(f, message()), dispatch(f, message())]);
  await f.drain(); assert.equal(f.calls.length, 1);
});
test('slow outgoing HTTP does not block event acknowledgment', async () => {
  const f = fixture(); let release;
  f.client.im.message.create = () => new Promise(resolve => { release = resolve; });
  await dispatch(f, message());
  assert.equal(typeof release, 'function');
  release({ code: 0, data: { message_id: 'om_reply' } }); await f.drain();
});
test('groups, bots, files and foreign app events are ignored', async () => {
  const f = fixture();
  const bot = message(); bot.event.sender.sender_type = 'app';
  const foreign = message(); foreign.header.app_id = 'cli_other';
  const malformed = message(); malformed.event.sender.sender_id.open_id = undefined;
  for (const e of [message({ chat_type: 'group' }), message({ message_type: 'file' }), bot, foreign, malformed]) await dispatch(f, e);
  await f.drain(); assert.equal(f.calls.length, 0);
});
test('optional tenant and tester restrictions apply to messages and clicks', async () => {
  const f = fixture({}, { TAXPEARLS_FEISHU_TENANT_KEY: 'tenant_test', TAXPEARLS_FEISHU_ALLOWED_OPEN_IDS: 'ou_test' });
  const wrongTenant = message(); wrongTenant.header.tenant_key = 'tenant_other';
  const wrongUser = message(); wrongUser.event.sender.sender_id.open_id = 'ou_other';
  await dispatch(f, wrongTenant); await dispatch(f, wrongUser); assert.equal(f.calls.length, 0);
  const card = await menu(f);
  const response = await dispatch(f, click(actionsOf(card)[0].value, { operator: { open_id: 'ou_other', tenant_key: 'tenant_test' } }));
  assert.equal(response.toast.type, 'warning');
});
test('tampered, expired, forwarded and malformed buttons cannot update a card', async () => {
  let stamp = 1000; const f = fixture({ now: () => stamp }); const card = await menu(f);
  const value = actionsOf(card)[0].value;
  for (const e of [click({ ...value, signature: 'wrong' }), click(value, { context: { open_chat_id: 'oc_other' } }), click(value, { operator: { open_id: 'ou_other' } }), click(null)]) {
    assert.equal((await dispatch(f, e)).toast.type, 'warning');
  }
  stamp += 600001;
  assert.equal((await dispatch(f, click(value))).toast.type, 'warning');
});
test('restart invalidates old probe cards', async () => {
  const f = fixture(), other = fixture(); const card = await menu(f);
  assert.equal((await dispatch(other, click(actionsOf(card)[0].value))).toast.type, 'warning');
});
test('API rejection is reported as failure and redelivery keeps the same idempotency key', async () => {
  const f = fixture(); let attempt = 0;
  f.client.im.message.create = async request => {
    f.calls.push(request); return ++attempt === 1 ? { code: 99991672 } : { code: 0, data: { message_id: 'om_reply' } };
  };
  await dispatch(f, message()); await f.drain(); await dispatch(f, message()); await f.drain();
  assert.equal(f.calls.length, 2); assert.equal(f.calls[0].data.uuid, f.calls[1].data.uuid);
  assert.ok(f.logs.some(s => s.includes('delivery_failed')));
});
test('bounded dedup storage recovers after expiry', async () => {
  let stamp = 1000; const f = fixture({ capacity: 1, now: () => stamp });
  await menu(f); await dispatch(f, message({ message_id: 'om_second' })); await f.drain(); assert.equal(f.calls.length, 1);
  stamp += 600001; await dispatch(f, message({ message_id: 'om_second' })); await f.drain(); assert.equal(f.calls.length, 2);
});
test('installed SDK carries a new card callback through a WebSocket event frame and encodes its response', async () => {
  const f = fixture(); const card = await menu(f);
  const ws = new lark.WSClient({ appId: f.config.appId, appSecret: f.config.appSecret, logger: safeLogger(() => {}) });
  try {
    ws.eventDispatcher = f.dispatcher;
    const replies = []; ws.sendMessage = frame => replies.push(frame);
    await ws.handleEventData({ headers: Object.entries({ type: 'event', message_id: 'frame_1', trace_id: 'trace_1', sum: '1', seq: '0' }).map(([key, value]) => ({ key, value })), payload: Buffer.from(JSON.stringify(click(actionsOf(card)[0].value))) });
    assert.equal(replies.length, 1);
    const envelope = JSON.parse(Buffer.from(replies[0].payload).toString());
    assert.equal(envelope.code, 200);
    const result = JSON.parse(Buffer.from(envelope.data, 'base64').toString());
    assert.equal(result.toast.type, 'success'); assert.equal(result.card.type, 'raw');
  } finally { ws.close({ force: true }); }
});
