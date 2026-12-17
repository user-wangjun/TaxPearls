'use strict';
const { createHash, createHmac, randomBytes } = require('node:crypto');
const PATH = '/api/internal/bot';

function createBridge({ channel, appId, base, key, fetcher = fetch, now = Date.now }) {
  return async function request(operation, values = {}) {
    const raw = JSON.stringify({ ...values, channel, app_id: appId, operation });
    const stamp = String(Math.floor(now() / 1000)), nonce = randomBytes(16).toString('hex');
    const input = ['POST', PATH, stamp, nonce, createHash('sha256').update(raw).digest('hex')].join('\n');
    const signature = createHmac('sha256', key).update(input).digest('hex');
    const response = await fetcher(base + PATH, {
      method:'POST', headers:{'Content-Type':'application/json','x-tp-time':stamp,'x-tp-nonce':nonce,'x-tp-signature':signature},
      body:raw, signal:AbortSignal.timeout(operation.startsWith('task_') ? 10000 : 2500), redirect:'error',
    });
    if (!response.ok) throw new Error('binding_request_failed');
    return response.json();
  };
}

module.exports = { createBridge };
