"use strict";
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");

function element(tag = "div", className = "", text = "") {
  const node = {tag, children:[], classes:new Set((className || "").split(" ")), events:{}, value:"", disabled:false,
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; text = ""; },
    setAttribute() {}, removeAttribute() {}, reset() {}, close() {}, focus() {},
    reportValidity() { return !!this.value; },
    addEventListener(name, fn) { this.events[name] = fn; },
    querySelectorAll(selector) {
      const nested = descendants(this).slice(1);
      if (selector === "input" || selector === "input:checked") return nested.filter(item => item.tag === "input" && (selector === "input" || item.checked));
      if (selector.startsWith(".")) {
        const [className, child] = selector.slice(1).split(" ");
        const matches = nested.filter(item => item.classes.has(className));
        return child ? matches.flatMap(item => item.querySelectorAll(child)) : matches;
      }
      return [];
    },
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
    get textContent() { return text + this.children.map(item => item.textContent).join(""); },
    set textContent(value) { text = value; this.children = []; }};
  node.classList = {add(...values) { values.forEach(value => node.classes.add(value)); },
    remove(...values) { values.forEach(value => node.classes.delete(value)); }};
  return node;
}
function descendants(node) { return [node, ...node.children.flatMap(descendants)]; }
const tick = () => new Promise(resolve => setImmediate(resolve));
const saved = {operation:"balance",status:"ok",checked_at:"2026-10-12T15:14:37Z",
  balances:[{currency:"CNY",total:"14.89"}],message:"账户余额"};
const fresh = {...saved,checked_at:"2026-10-17T15:19:37Z",balances:[{currency:"CNY",total:"11.71"}]};

function harness() {
  const nodes = new Map(), pending = [];
  const $ = id => { if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id); };
  const context = {URL, Date, console};
  vm.createContext(context);
  vm.runInContext(fs.readFileSync("webapp/static/ai-keys.js", "utf8"), context);
  const controller = context.createAIKeyProbes({el:element, $, user:()=>({id:"admin",role:"platform_admin"}),
    api:(url, options)=>new Promise((resolve,reject)=>pending.push({url,options,resolve,reject}))});
  const catalog = {enabled:true,providers:[
    {id:"deepseek",name:"DeepSeek 官方",base_url:"https://api.deepseek.com",model:"deepseek-flash"},
    {id:"kimi",name:"Kimi 国内站",base_url:"https://api.moonshot.cn/v1"},
    {id:"aliyun",name:"阿里云百炼",base_url:"https://dashscope.aliyuncs.com/compatible-mode/v1"},
    {id:"other",name:"测试服务商",base_url:"https://other.example/v1",model:"other-model"}
  ],keys:[{id:"key-one",name:"wang",base_url:"https://api.deepseek.com",
    model:"deepseek-flash",masked_key:"••••",usages:[],health:null,balance:saved}]};
  return {controller,$,pending,catalog,
    brief:()=>descendants($("aiKeyCards")).find(node=>node.classes.has("probe-balance-brief")),
    money:()=>descendants($("aiKeyCards")).find(node=>node.tag==="button" && node.textContent==="查询金额")};
}

(async () => {
  const custom = harness();
  custom.$("aiKeyAddProvider").value = "custom";
  custom.$("aiKeyAddProvider").events.change();
  assert.equal(custom.$("aiKeyAddURL").value, "");
  assert.equal(custom.$("aiKeyAddModel").value, "");
  custom.$("aiKeyAddURL").value = "https://custom.example/v1";
  custom.$("aiKeyAddURL").events.input();
  assert.equal(custom.$("aiKeyAddProvider").value, "custom");
  custom.$("aiTemporaryProvider").value = "custom";
  custom.$("aiTemporaryProvider").events.change();
  assert.equal(custom.$("aiTemporaryURLField").hidden, false);
  assert.equal(custom.$("aiTemporaryURL").required, true);
  custom.$("aiTemporaryKey").value = "synthetic-temporary-key";
  custom.$("btnTemporaryHealth").events.click();
  assert.equal(custom.pending.length, 0, "empty URL must not submit or clear the key");
  assert.equal(custom.$("aiTemporaryKey").value, "synthetic-temporary-key");
  custom.$("aiTemporaryURL").value = "https://custom.example/v1";
  custom.$("btnTemporaryHealth").events.click();
  assert.equal(custom.pending.length, 0, "custom health needs an explicit model");
  custom.$("aiTemporaryModel").value = "custom-model";
  custom.$("btnTemporaryHealth").events.click();
  assert.equal(custom.$("aiTemporaryKey").value, "");
  assert.deepEqual(JSON.parse(custom.pending.shift().options.body), {operation:"health",provider:"custom",
    api_key:"synthetic-temporary-key",model:"custom-model",base_url:"https://custom.example/v1",balance_protocol:""});
  custom.$("aiTemporaryProvider").value = "deepseek";
  custom.$("aiTemporaryProvider").events.change();
  assert.equal(custom.$("aiTemporaryURLField").hidden, true);

  assert.equal(custom.$("aiTemporaryURL").disabled, true);
  custom.$("aiTemporaryKey").value = "synthetic-official-key";
  custom.$("btnTemporaryBalance").events.click();
  assert.equal(Object.hasOwn(JSON.parse(custom.pending.shift().options.body),"base_url"),false);
  custom.controller.reset();
  assert.equal(custom.$("aiTemporaryURL").value, "");
  assert.equal(custom.$("aiTemporaryURLField").hidden, true);

  const h = harness();
  const opening = h.controller.load();
  h.pending.shift().resolve(h.catalog); await tick();
  assert.equal(h.pending.length, 1, "opening must query the provider: " + h.$("aiKeyStatus").textContent);
  assert.equal(JSON.parse(h.pending[0].options.body).operation, "balance");
  assert.ok(!h.brief().textContent.includes("14.89"), "saved balance must never appear as current");
  assert.match(h.brief().textContent, /查询中/);
  h.pending.shift().resolve(fresh); await opening;
  assert.match(h.brief().textContent, /11.71/);
  for (const provider of h.catalog.providers) {
    for (const id of ["aiKeyAddProvider", "aiTemporaryProvider"]) {
      assert.ok(h.$(id).children.some(option => option.value === provider.id));
    }
    h.$("aiKeyAddProvider").value = provider.id;
    h.$("aiKeyAddProvider").events.change();
    assert.equal(h.$("aiKeyAddURL").value, provider.base_url);
    assert.equal(h.$("aiKeyAddModel").value, provider.model || "");
  }

  const fields = h.$("aiKeyCards").querySelector(".probe-usage-choices");
  const boxes = fields.querySelectorAll("input");
  const detection = h.$("aiKeyCards").querySelector(".probe-only-detection input");
  assert.equal(detection.checked, true);
  assert.ok(boxes.every(box => !box.disabled), "detection-only keys must still allow selecting business uses");
  boxes[0].checked = true; fields.events.change();
  assert.equal(detection.checked, false, "selecting a use must turn off detection-only");
  boxes[1].checked = true; fields.events.change();
  const saveUses = descendants(h.$("aiKeyCards")).find(node => node.tag === "button" && node.textContent === "保存用途");
  const savingUses = saveUses.events.click();
  assert.equal(h.pending[0].options.method, "PUT");
  assert.deepEqual(JSON.parse(h.pending[0].options.body).usages, ["extraction", "knowledge"]);
  h.pending.shift().reject(new Error("synthetic save failure")); await savingUses;
  assert.equal(saveUses.disabled, false, "failed saves must allow retry");
  boxes[0].checked = false; fields.events.change();
  assert.equal(detection.checked, false, "remaining uses must keep detection-only off");
  boxes[1].checked = false; fields.events.change();
  assert.equal(detection.checked, true, "clearing the last use restores detection-only");
  boxes[2].checked = true; fields.events.change();
  detection.checked = true; detection.events.change();
  assert.ok(boxes.every(box => !box.checked && !box.disabled), "detection-only clears uses without disabling them");
  const savingDetection = saveUses.events.click();
  assert.deepEqual(JSON.parse(h.pending[0].options.body).usages, []);
  h.pending.shift().reject(new Error("synthetic save failure")); await savingDetection;
  boxes[3].checked = true; fields.events.change();
  descendants(h.$("aiKeyCards")).find(node => node.tag === "button" && node.textContent === "取消").events.click();
  assert.equal(h.$("aiKeyCards").querySelector(".probe-only-detection input").checked, true, "cancel restores saved uses");
  console.log("AI key usages: direct multi-select, detection-only, payloads, retry and cancel passed.");

  const refreshing = h.$("btnRefreshAIKeys").events.click();
  h.pending.shift().resolve(h.catalog); await tick();
  assert.ok(!h.brief().textContent.includes("14.89"));
  h.pending.shift().resolve({operation:"balance",status:"network",message:"网络或 TLS 连接失败。",checked_at:fresh.checked_at});
  await refreshing;
  assert.match(h.brief().textContent, /查询失败/);
  assert.match(h.brief().textContent, /网络或 TLS/);
  assert.ok(!h.brief().textContent.includes("11.71") && !h.brief().textContent.includes("14.89"));
  assert.equal(h.money().disabled, false, "failed automatic queries must remain retryable");

  const retry = h.money().events.click();
  h.pending.shift().resolve(fresh); await retry;
  assert.match(h.brief().textContent, /11.71/);
  const failed = h.money().events.click();
  assert.ok(!h.brief().textContent.includes("11.71"));
  h.pending.shift().reject(new Error("检测过于频繁，请一分钟后重试。")); await failed;
  assert.match(h.brief().textContent, /查询失败/);
  assert.match(h.brief().textContent, /一分钟后重试/);
  assert.ok(!h.brief().textContent.includes("11.71"));

  // A newer list read wins even if the previous balance response arrives later.
  const oldLoad = h.controller.load(); h.pending.shift().resolve(h.catalog); await tick();
  const oldProbe = h.pending.shift();
  const newLoad = h.controller.load(); h.pending.shift().resolve(h.catalog); await tick();
  h.pending.shift().resolve(fresh); await newLoad;
  oldProbe.resolve({...fresh,balances:[{currency:"CNY",total:"999"}]}); await oldLoad;
  assert.match(h.brief().textContent, /11.71/);
  assert.ok(!h.brief().textContent.includes("999"));

  const leaving = h.controller.load(); h.pending.shift().resolve(h.catalog); await tick();
  const outstanding = h.pending.shift(); h.controller.reset();
  outstanding.resolve(fresh); await leaving;
  assert.equal(h.$("aiKeyCards").children.length,0, "logout must not restore balances");
  console.log("AI key balances: opening, refresh, failures, retry and stale-response protection passed.");

  const providers = harness();
  const loadProviders = providers.controller.load();
  providers.pending.shift().resolve({...providers.catalog, billing_accounts:[
    {id:"aliyun",name:"阿里云费用中心",configured:true},
    {id:"xai",name:"Grok API 预付余额",configured:true},
    {id:"aihubmix",name:"AIHubMix 钱包",configured:false}
  ], keys:[
    {...providers.catalog.keys[0], id:"kimi-key", base_url:"https://api.moonshot.cn/v1",
      balance_protocol:"auto", detected_balance_protocol:"kimi"},
    {...providers.catalog.keys[0], id:"aliyun-key", base_url:"https://dashscope.aliyuncs.com/compatible-mode/v1",
      balance_protocol:"auto", detected_balance_protocol:"aliyun"}]});
  await tick();
  assert.equal(providers.pending.length, 3);
  const kimiProbe = providers.pending.shift();
  assert.equal(JSON.parse(kimiProbe.options.body).key_id, "kimi-key");
  kimiProbe.resolve({...fresh, balances:[{currency:"CNY",total:"11.71",voucher:"13.71",cash:"-2"}]});
  const billing = providers.pending.shift();
  assert.equal(billing.url, kimiProbe.url);
  assert.deepEqual(JSON.parse(billing.options.body), {operation:"balance",billing_provider:"aliyun"});
  billing.resolve({...fresh, balances:[{currency:"CNY",total:"80",cash:"60"}]});
  const xai = providers.pending.shift();
  assert.equal(xai.url, kimiProbe.url);
  assert.deepEqual(JSON.parse(xai.options.body), {operation:"balance",billing_provider:"xai"});
  xai.resolve({...fresh, balances:[{currency:"USD",total:"18.25"}]});
  await loadProviders;
  assert.match(providers.$("aiKeyCards").textContent, /代金券余额 13\.71/);
  assert.match(providers.$("aiKeyCards").textContent, /见账户余额/);
  const accountArea = providers.$("aiBillingAccounts");
  assert.match(accountArea.textContent, /现金余额 60/);
  assert.match(accountArea.textContent, /USD 18\.25/);
  assert.doesNotMatch(accountArea.textContent, /AIHubMix/);
  assert.doesNotMatch(providers.$("aiKeyCards").textContent, /CNY 80/);
  assert.ok(descendants(accountArea).filter(node => node.tag === "button").every(button => !button.disabled));
  console.log("Kimi balance details and shared account billing queries passed.");

  const queued = harness();
  const loadQueued = queued.controller.load();
  const key = queued.catalog.keys[0];
  const customKey = {...key,base_url:"https://custom.example/v1",detected_balance_protocol:"unsupported"};
  queued.pending.shift().resolve({...queued.catalog, keys:[
    ...Array.from({length:4}, (_, index) => ({...key,id:`key-${index}`})),
    {...customKey,id:"unsupported",balance_protocol:"auto"},
    {...customKey,id:"compatible",balance_protocol:"credit_grants"},
    {...key,id:"last"},
  ]});
  await tick();
  assert.equal(queued.pending.length, 4, "limit automatic requests in flight");
  assert.match(queued.$("aiKeyCards").textContent, /未适配余额查询/);
  assert.match(queued.$("aiKeyCards").textContent, /等待查询/);
  queued.pending.shift().reject(new Error("upstream timeout")); await tick();
  assert.equal(queued.pending.length, 4, "continue after one failure");
  assert.equal(JSON.parse(queued.pending[3].options.body).key_id, "compatible");
  queued.controller.reset();
  for (const request of queued.pending.splice(0)) request.resolve(fresh);
  await loadQueued;
  assert.equal(queued.pending.length, 0, "cancel queued work when the view resets");
  console.log("Balance queue skips unsupported services, caps concurrency and stops on reset.");
})().catch(error => { console.error(error); process.exitCode = 1; });



