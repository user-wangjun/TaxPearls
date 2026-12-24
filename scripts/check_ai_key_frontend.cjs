"use strict";
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");

function element(tag = "div", className = "", text = "") {
  const node = {tag, children:[], classes:new Set((className || "").split(" ")), events:{}, attrs:{}, style:{}, value:"", disabled:false,
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; text = ""; },
    setAttribute(name,value) { this.attrs[name]=value; }, removeAttribute(name) { delete this.attrs[name]; },
    reset() {}, close() {}, showModal() { this.open=true; }, focus() { this.focused=true; }, scrollIntoView() {},
    getBoundingClientRect() { return this.rect || {left:30,top:100,bottom:146,width:240}; },
    contains(item) { return descendants(this).includes(item); },
    showPopover() { this.popoverOpen=true; }, hidePopover() { this.popoverOpen=false; },
    dispatchEvent(event) { this.events[event.type]?.(event); },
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
    get selectedOptions() { return this.children.filter(item => item.value === this.value); },
    get textContent() { return text + this.children.map(item => item.textContent).join(""); },
    set textContent(value) { text = value; this.children = []; }};
  node.classList = {add(...values) { values.forEach(value => node.classes.add(value)); },
    remove(...values) { values.forEach(value => node.classes.delete(value)); },
    toggle(value,on) { if (on) node.classes.add(value); else node.classes.delete(value); }};
  return node;
}
function descendants(node) { return [node, ...node.children.flatMap(descendants)]; }
const tick = () => new Promise(resolve => setImmediate(resolve));
const shell = fs.readFileSync("webapp/static/console.js", "utf8");
const saved = {operation:"balance",status:"ok",checked_at:"2026-10-12T15:14:37Z",
  balances:[{currency:"CNY",total:"14.89"}],message:"账户余额"};
const fresh = {...saved,checked_at:"2026-10-17T15:19:37Z",balances:[{currency:"CNY",total:"11.71"}]};

function harness() {
  const nodes = new Map(), pending = [], windowEvents={};
  const $ = id => { if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id); };
  const context = {URL, Date, console, Event, AbortController, setTimeout, clearTimeout, innerWidth:1024, innerHeight:768,
    addEventListener(name,fn) { windowEvents[name]=fn; }};
  vm.createContext(context);
  vm.runInContext(shell.slice(shell.indexOf("function startAIKeyCatalog("), shell.indexOf("function switchPanel(")), context);
  vm.runInContext(fs.readFileSync("webapp/static/ai-keys.js", "utf8"), context);
  context.api = (url, options)=>new Promise((resolve,reject)=>pending.push({url,options,resolve,reject}));
  const controller = context.createAIKeyProbes({el:element, $, user:()=>({id:"admin",role:"platform_admin"}), api:context.api});
  const mockProviders = [
    {id:"deepseek",name:"DeepSeek 官方",base_url:"https://api.deepseek.com",model:"deepseek-flash"},
    {id:"kimi",name:"Kimi 国内站",base_url:"https://api.moonshot.cn/v1"},
    {id:"aliyun",name:"阿里云百炼",base_url:"https://dashscope.aliyuncs.com/compatible-mode/v1"},
    {id:"other",name:"测试服务商",base_url:"https://other.example/v1",model:"other-model"}
  ];
  for (const id of ["aiKeyAddProvider","aiTemporaryProvider"]) $(id+"Picker").append($(id+"Toggle"),$(id+"Menu"));
  $("aiKeyAddForm").append(element("div","probe-editor-body"));
  const catalog = {enabled:true,providers:mockProviders,keys:[{id:"key-one",name:"wang",base_url:"https://api.deepseek.com",
    model:"deepseek-flash",masked_key:"••••",usages:[],health:null,balance:saved}]};
  return {controller,$,pending,catalog,context,windowEvents,
    brief:()=>descendants($("aiKeyCards")).find(node=>node.classes.has("probe-balance-brief")),
    money:()=>descendants($("aiKeyCards")).find(node=>node.tag==="button" && node.textContent==="查询金额")};
}

(async () => {
  {
    const {controller, $, catalog, context, pending} = harness();
    let ready, expire;
    Object.assign(context, {
      currentUser:{role:"platform_admin",id:"admin"}, panelLoadRequest:1, pendingPanelMessage:null,
      preparedPanels:new Set(), panelLoadTickets:new WeakMap(), $, el:element,
      setTimeout:fn=>{expire=fn;}, clearTimeout(){},
      prepareWorkspacePanel:()=>new Promise(resolve=>{ready=resolve;}),
      switchPanel:(id, request)=>controller.load(request)
    });
    $("aiKeysPanel").before = () => {};
    context.deferWorkspacePanel("aiKeysPanel", 1, "admin");
    const first = pending.shift();
    assert.equal(first.url, "/api/admin/ai-keys", "start the list while the panel script is loading");
    first.resolve({...catalog,keys:[]});
    await tick();
    assert.equal($("aiKeyCards").children.length, 0);
    ready(); await tick();
    assert.equal(pending.length, 0, "opening must reuse the first request");
    assert.match($("aiKeyStatus").textContent, /0 把/);
    const refresh = $("btnRefreshAIKeys"), retry = refresh.events.click();
    const slow = pending.shift();
    assert.ok(refresh.disabled && $("aiKeyCards").inert);
    expire();
    assert.ok(slow.options.signal.aborted);
    slow.reject(new Error("无法连接服务器"));
    await retry;
    assert.match($("aiKeyStatus").textContent, /超时.*刷新/);
    assert.equal(refresh.disabled, false);
    assert.equal($("aiKeyCards").children.length, 0);
    const leaving = refresh.events.click(), stale = pending.shift();
    controller.reset();
    assert.ok(stale.options.signal.aborted);
    stale.resolve(catalog); await leaving;
    assert.equal($("aiKeyStatus").textContent, "");
    assert.equal(pending.length, 0);
  }
  {
    const order = harness();
    const list = order.$("aiKeyCards");
    const loading = order.controller.load();
    const base = {...order.catalog.keys[0], balance_protocol:"disabled"};
    order.pending.shift().resolve({...order.catalog, order_revision:"v1",
      keys:[base, {...base,id:"key-two",name:"second"}, {...base,id:"key-three",name:"third"}]});
    await loading;
    const third = list.children[2], rank = third.querySelector(".probe-rank");
    rank.value = "0";
    const moving = rank.events.change();
    const request = order.pending.shift();
    assert.equal(request.url, "/api/admin/ai-keys/order");
    assert.deepEqual(JSON.parse(request.options.body), {revision:"v1",key_ids:["key-three","key-one","key-two"]});
    assert.ok(rank.disabled);
    request.resolve({order_revision:"v2"});
    await moving;
    assert.equal(list.children[0],third);
    assert.deepEqual(Array.from(list.children, card=>card.querySelector(".probe-rank").value), ["0","1","2"]);
    rank.value = "2";
    const retry = rank.events.change();
    const failed = order.pending.shift();
    assert.equal(JSON.parse(failed.options.body).revision,"v2");
    failed.reject(new Error("请刷新"));
    await retry;
    assert.equal(rank.value,"0");
    assert.equal(list.children[0],third);
    assert.match(order.$("aiKeyStatus").textContent,/请刷新/);
    assert.equal(order.pending.length,0);
  }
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
    api_key:"synthetic-temporary-key",model:"custom-model",base_url:"https://custom.example/v1",balance_protocol:"auto",api_protocol:"auto"});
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
      assert.ok(descendants(h.$(id)).some(option => option.value === provider.id));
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
  assert.ok(h.$("aiKeyCards").inert);
  assert.match(h.$("aiKeyCards").textContent, /wang/);
  assert.match(h.$("aiKeyStatus").textContent, /上次读取/);
  h.pending.shift().resolve(h.catalog); await tick();
  assert.equal(h.$("aiKeyCards").inert, false);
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
  const sharedBilling = providers.pending.shift();
  assert.equal(sharedBilling.url, kimiProbe.url);
  assert.deepEqual(JSON.parse(sharedBilling.options.body), {operation:"balance",billing_provider:"aliyun"});
  sharedBilling.resolve({...fresh, balances:[{currency:"CNY",total:"80",cash:"60"}]});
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
  const presets = harness();
  const openingPresets = presets.controller.load();
  presets.pending.shift().resolve({...presets.catalog,keys:[], providers:[
    {id:"moonshot",name:"Kimi",base_url:"https://api.moonshot.cn/v1",model:"",balance_protocol:"moonshot"},
    {id:"siliconflow",name:"硅基流动",base_url:"https://api.siliconflow.cn/v1",model:"",balance_protocol:"unsupported",balance_message:"余额接口已下线"},
    {id:"dashscope",name:"百炼",base_url:"https://dashscope.aliyuncs.com/compatible-mode/v1",model:"qwen-plus",
      workspace_domain:"cn-beijing.maas.aliyuncs.com",reasoning_effort:"none",json_mode:true,
      model_profiles:{"qwen-plus":{state:"toggle",levels:[],can_enable:true,can_disable:true,protocol:"dashscope",source:"official_docs"}}},
    {id:"minimax",name:"MiniMax",base_url:"https://api.minimax.cn/v1",aliases:["https://api.minimaxi.com/v1"],
      model:"MiniMax-M3.1-Flash",json_mode:false,key_hint:"使用国内 API key",docs_url:"https://platform.minimax.cn/docs/api-reference/text-openai-api",
      model_profiles:{"MiniMax-M3.1-Flash":{state:"levels",levels:["low","high","max"],can_enable:true,can_disable:false,protocol:"minimax",source:"official_docs"}}},
    {id:"openai",name:"OpenAI",group:"international",base_url:"https://api.openai.com/v1",api_protocol:"responses",model:"",
      model_profiles:{"gpt-5":{state:"levels",levels:["minimal","low","medium","high"],can_enable:true,can_disable:false,protocol:"reasoning_effort"},
        "gpt-6.1-sol":{state:"levels",levels:["low","medium","high","xhigh","max"],can_enable:true,can_disable:false,protocol:"reasoning_effort"},
        "gpt-4.1":{state:"unsupported",levels:[],can_enable:false,can_disable:false,source:"official_docs"},
        "gpt-5.4-pro":{state:"levels",levels:["medium","high","xhigh"],can_enable:true,can_disable:false,api_protocols:["responses"]}}},
    {id:"anthropic",name:"Claude",group:"international",base_url:"https://api.anthropic.com/v1",api_protocol:"anthropic",json_mode:false,
      model_profiles:{"claude-opus-5-5":{state:"levels",levels:["low","medium","high","xhigh","max"],can_enable:true,can_disable:false,protocol:"anthropic_adaptive",source:"official_docs"}}},
    {id:"gemini",name:"Gemini",group:"international",base_url:"https://generativelanguage.googleapis.com/v1beta",api_protocol:"gemini",
      model_profiles:{"gemini-4-argon":{state:"levels",levels:["low","medium","high"],can_enable:true,can_disable:false,protocol:"gemini_level"},
        "gemini-2.5-flash":{state:"toggle",levels:[],can_enable:true,can_disable:true,protocol:"gemini_budget"}}}
  ], api_protocols:["auto","chat","responses","anthropic","gemini"].map(id=>({id,name:id})),
    balance_protocols:[{id:"auto",name:"自动识别"},{id:"moonshot",name:"Kimi 余额"},
    {id:"newapi",name:"New API 令牌额度"},{id:"disabled",name:"不查询"}]});
  await openingPresets;
  assert.ok(descendants(presets.$("aiKeyAddProvider")).some(item=>item.value==="moonshot"));
  assert.ok(presets.$("aiTemporaryProtocol").children.some(item=>item.value==="newapi"));
  presets.$("aiKeyAddProvider").value = "moonshot";
  presets.$("aiKeyAddProvider").events.change();
  assert.equal(presets.$("aiKeyAddURL").value,"https://api.moonshot.cn/v1");
  assert.equal(presets.$("aiKeyAddModel").value,"");
  assert.equal(presets.$("aiKeyEditProtocol").value,"auto");
  presets.$("aiKeyEditProtocol").value = "newapi"; presets.$("aiKeyEditProtocol").events.change();
  assert.match(presets.$("aiKeyBalanceHint").textContent,/原始额度单位/);
  presets.$("aiKeyAddURL").value = "https://proxy.example/v1"; presets.$("aiKeyAddURL").events.input();
  assert.equal(presets.$("aiKeyAddProvider").value,"custom");
  presets.$("aiTemporaryProvider").value = "siliconflow"; presets.$("aiTemporaryProvider").events.change();
  assert.match(presets.$("aiTemporaryBalanceHint").textContent,/已下线/);
  presets.$("aiTemporaryProvider").value = "moonshot"; presets.$("aiTemporaryProvider").events.change();
  presets.$("aiTemporaryKey").value = "synthetic-kimi-key";
  presets.$("btnTemporaryBalance").events.click();
  assert.deepEqual(JSON.parse(presets.pending.shift().options.body), {operation:"balance",provider:"moonshot",
    api_key:"synthetic-kimi-key",model:"",balance_protocol:"auto",api_protocol:"auto"});
  const domesticGroup = presets.$("aiKeyAddProvider").children.find(item=>item.tag==="optgroup");
  assert.equal(domesticGroup.label,"国内模型服务");
  const providerButton=presets.$("aiKeyAddProviderToggle"), providerMenu=presets.$("aiKeyAddProviderMenu");
  const keydown=key=>providerButton.events.keydown({key,preventDefault(){},stopPropagation(){}});
  providerButton.events.click();
  assert.equal(providerMenu.hidden,false); assert.equal(providerMenu.popoverOpen,true);
  assert.equal(providerButton.attrs["aria-expanded"],"true");
  assert.ok(parseFloat(providerMenu.style.maxHeight)<=360,"provider list must have a bounded scrolling viewport");
  keydown("End"); keydown("Enter");
  assert.equal(presets.$("aiKeyAddProvider").value,"custom");
  assert.equal(presets.$("aiKeyAddProviderValue").textContent,"自定义 / 兼容服务");
  assert.equal(providerMenu.hidden,true); assert.equal(providerButton.focused,true);
  providerButton.events.click(); keydown("Home"); keydown("ArrowDown"); keydown("Enter");
  assert.equal(presets.$("aiKeyAddProvider").value,"moonshot");
  assert.equal(presets.$("aiKeyAddURL").value,"https://api.moonshot.cn/v1");
  providerButton.events.click(); keydown("End"); keydown("Escape");
  assert.equal(presets.$("aiKeyAddProvider").value,"moonshot","Escape must discard the highlighted choice");
  presets.$("aiTemporaryProviderToggle").events.click();
  assert.equal(providerMenu.hidden,true,"only one provider list may be open");
  presets.windowEvents.pointerdown({target:element()});
  assert.equal(presets.$("aiTemporaryProviderMenu").hidden,true);
  presets.context.innerWidth=390; presets.context.innerHeight=600;
  providerButton.rect={left:260,top:490,bottom:536,width:100}; providerButton.events.click();
  assert.ok(parseFloat(providerMenu.style.left)+parseFloat(providerMenu.style.width)<=378,"narrow menus must stay inside viewport");
  assert.equal(providerMenu.style.top,"auto","near the bottom, the menu must open upward");
  presets.windowEvents.resize(); assert.equal(providerMenu.hidden,true);
  presets.context.innerWidth=1024; presets.context.innerHeight=768;
  console.log("Provider picker: bounded viewport, keyboard commit/cancel, linked defaults, outside close and narrow-screen positioning passed.");
  presets.$("aiKeyAddProvider").value = "dashscope"; presets.$("aiKeyAddProvider").events.change();
  assert.equal(presets.$("aiKeyAddModel").value,"qwen-plus");
  assert.equal(presets.$("aiKeyReasoning").value,"none");
  assert.ok(presets.$("aiKeyReasoning").children.some(item=>item.value==="none" && !item.disabled));
  presets.$("aiKeyAddURL").value = "https://workspace-123.cn-beijing.maas.aliyuncs.com/compatible-mode/v1";
  presets.$("aiKeyAddURL").events.input();
  assert.equal(presets.$("aiKeyAddProvider").value,"dashscope");
  assert.equal(presets.$("aiKeyReasoning").value,"none");
  presets.$("aiKeyAddProvider").value = "minimax"; presets.$("aiKeyAddProvider").events.change();
  assert.equal(presets.$("aiKeyEditJSON").checked,false);
  assert.equal(presets.$("aiKeyAddModel").value,"MiniMax-M3.1-Flash");
  assert.ok(!presets.$("aiKeyReasoning").children.some(item=>item.value==="none"));
  assert.match(presets.$("aiKeyProviderHint").textContent,/国内 API key/);
  presets.$("aiKeyAddURL").value="https://api.minimaxi.com/v1"; presets.$("aiKeyAddURL").events.input();
  assert.equal(presets.$("aiKeyAddProvider").value,"minimax");
  presets.$("aiKeyAddURL").value="https://proxy.example/v1"; presets.$("aiKeyAddURL").events.input();
  assert.ok(!presets.$("aiKeyReasoning").children.some(item=>item.value==="high"));

  assert.equal(presets.$("aiKeyAPIProtocol").children.length,5);
  for (const [provider, protocol] of [["openai","responses"],["anthropic","anthropic"],["gemini","gemini"]]) {
    presets.$("aiKeyAddProvider").value=provider; presets.$("aiKeyAddProvider").events.change();
    assert.equal(presets.$("aiKeyAPIProtocol").value,protocol);
    presets.$("aiTemporaryProvider").value=provider; presets.$("aiTemporaryProvider").events.change();
    assert.equal(presets.$("aiTemporaryAPIProtocol").value,protocol);
    if (provider === "anthropic") assert.equal(presets.$("aiKeyEditJSON").checked,false);
  }
  presets.$("aiKeyAddProvider").value="anthropic"; presets.$("aiKeyAddProvider").events.change();
  presets.$("aiKeyAddModel").value="claude-opus-5-5"; presets.$("aiKeyAddModel").events.input();
  assert.ok(presets.$("aiKeyReasoning").children.some(item=>item.value==="max"));
  assert.ok(!presets.$("aiKeyReasoning").children.some(item=>item.value==="none"));
  presets.$("aiKeyAPIProtocol").value="auto"; presets.$("aiKeyAPIProtocol").events.change();
  assert.ok(presets.$("aiKeyReasoning").children.some(item=>item.value==="max"));
  presets.$("aiKeyAPIProtocol").value="chat"; presets.$("aiKeyAPIProtocol").events.change();
  assert.ok(!presets.$("aiKeyReasoning").children.some(item=>item.value==="max"));
  presets.$("aiKeyAddProvider").value="gemini"; presets.$("aiKeyAddProvider").events.change();
  presets.$("aiKeyAddModel").value="models/gemini-4-argon"; presets.$("aiKeyAddModel").events.input();
  assert.ok(presets.$("aiKeyReasoning").children.some(item=>item.value==="medium"));
  assert.ok(!presets.$("aiKeyReasoning").children.some(item=>item.value==="none"));
  presets.$("aiKeyAddModel").value="gemini-2.5-flash"; presets.$("aiKeyAddModel").events.input();
  assert.ok(presets.$("aiKeyReasoning").children.some(item=>item.value==="none"));
  assert.ok(presets.$("aiKeyReasoning").children.some(item=>item.value==="enabled"));
  assert.ok(!presets.$("aiKeyReasoning").children.some(item=>item.value==="high"));
  console.log("Claude/Gemini controls: native protocols, mandatory thinking, model prefix and budget-only switches passed.");
  presets.$("aiKeyAddProvider").value="openai"; presets.$("aiKeyAddProvider").events.change();
  assert.equal(presets.$("aiKeyReasoning").disabled,true);
  assert.equal(presets.$("aiKeyReasoning").children[0].textContent,"请先选择模型");
  presets.$("aiKeyAddModel").value="gpt-6.1-sol"; presets.$("aiKeyAddModel").events.input();
  assert.equal(presets.$("aiKeyReasoning").disabled,false);
  assert.ok(presets.$("aiKeyReasoning").children.some(item=>item.value==="max"));
  assert.ok(!presets.$("aiKeyReasoning").children.some(item=>item.value==="none"));
  presets.$("aiKeyAddModel").value="gpt-4.1"; presets.$("aiKeyAddModel").events.input();
  assert.equal(presets.$("aiKeyReasoning").disabled,true);
  assert.match(presets.$("aiKeyReasoningStatus").textContent,/不支持调节/);
  presets.$("aiKeyAddModel").value="gpt-5.4-pro"; presets.$("aiKeyAddModel").events.input();
  presets.$("aiKeyAPIProtocol").value="chat"; presets.$("aiKeyAPIProtocol").events.change();
  assert.equal(presets.$("aiKeyReasoning").disabled,true);
  assert.match(presets.$("aiKeyReasoningStatus").textContent,/Responses/);
  presets.$("aiKeyAPIProtocol").value="responses"; presets.$("aiKeyAPIProtocol").events.change();
  assert.equal(presets.$("aiKeyReasoning").disabled,false);
  presets.$("aiKeyAddModel").value="gpt-5"; presets.$("aiKeyAddModel").events.input();
  assert.ok(presets.$("aiKeyReasoning").children.some(item=>item.value==="high"));
  presets.$("aiKeyAPIProtocol").value="gemini"; presets.$("aiKeyAPIProtocol").events.change();
  assert.ok(!presets.$("aiKeyReasoning").children.some(item=>item.value==="high"),"model capabilities belong to a protocol");
  presets.$("aiKeyAPIProtocol").value="responses"; presets.$("aiKeyAPIProtocol").events.change();
  presets.$("aiKeyAddDialog").open=true;
  presets.$("aiKeyAddSecret").value="synthetic-openai-key";
  const unknownMetadata=presets.$("btnFetchAIModels").events.click();
  presets.pending.shift().resolve({models:["gpt-5"],capabilities:{"gpt-5":{state:"unknown",levels:[]}}});
  await unknownMetadata;
  assert.ok(presets.$("aiKeyReasoning").children.some(item=>item.value==="high"),"unknown upstream metadata must not hide documented levels");
  console.log("Reasoning levels: model required, modern GPT grades, unsupported models, protocol constraints and unknown metadata fallback passed.");
  const fetchingModels=presets.$("btnFetchAIModels").events.click();
  assert.equal(JSON.parse(presets.pending[0].options.body).api_protocol,"responses");
  presets.$("aiKeyAPIProtocol").value="chat"; presets.$("aiKeyAPIProtocol").events.change();
  presets.pending.shift().resolve({models:["stale-model"],capabilities:{}}); await fetchingModels;
  assert.ok(!presets.$("aiKeyModelChoices").textContent.includes("stale-model"),"protocol changes invalidate in-flight model results");
  const only=element("label","probe-only-detection"), onlyBox=element("input"); onlyBox.checked=true; only.append(onlyBox);
  presets.$("aiKeyAddUsage").append(only);
  presets.$("aiKeyAddName").value="OpenAI protocol test";
  const savingProtocol=presets.$("aiKeyAddForm").events.submit({preventDefault(){}});
  assert.equal(JSON.parse(presets.pending[0].options.body).api_protocol,"chat");
  presets.pending.shift().reject(new Error("synthetic save failure")); await savingProtocol;
  presets.$("aiTemporaryKey").value="synthetic-gemini-key"; presets.$("aiTemporaryModel").value="gemini-test";
  presets.$("btnTemporaryHealth").events.click();
  assert.equal(JSON.parse(presets.pending.shift().options.body).api_protocol,"gemini");
  console.log("Native protocols: provider defaults, independent selection, save/probe payloads and stale model response isolation passed.");

  for (const status of ["unsupported", "disabled"]) {
    const noBalance = harness(), loading = noBalance.controller.load();
    noBalance.pending.shift().resolve({...noBalance.catalog,keys:[{
      ...noBalance.catalog.keys[0],resolved_balance_protocol:status,balance_message:"可单独测活"}]});
    await loading;
    assert.equal(noBalance.pending.length,0,"unavailable balance queries must not be sent on opening");
    assert.equal(noBalance.money().disabled,true);
    assert.ok(!noBalance.brief().textContent.includes("查询失败"));
    assert.ok(!noBalance.brief().classes.has("probe-failed"));
    assert.ok(!noBalance.brief().textContent.includes("14.89"));
    const health = descendants(noBalance.$("aiKeyCards")).find(node=>node.tag==="button" && node.textContent==="测活");
    assert.equal(health.disabled,false,"balance support must not affect health checks");
  }
  console.log("AI provider presets: shared catalog, URL fill, protocol hints, unavailable balances and health independence passed.");
  console.log("Domestic providers: grouped choices, model defaults, official reasoning modes, workspace URLs, aliases and credential hints passed.");

  const billing=harness(), billingOpen=billing.controller.load();
  const cloudKey={...billing.catalog.keys[0],base_url:"https://dashscope.aliyuncs.com/compatible-mode/v1",model:"qwen-plus",
    revision:"saved-revision",balance_protocol:"auto",resolved_balance_protocol:"aliyun",balance_credentials_required:true,
    balance_credentials_configured:false,balance_console_url:"https://usercenter2.aliyun.com/"};
  billing.pending.shift().resolve({...billing.catalog,keys:[cloudKey],providers:[
    {id:"dashscope",name:"百炼",base_url:cloudKey.base_url,model:"qwen-plus",balance_protocol:"aliyun"},
    {id:"qianfan",name:"千帆",base_url:"https://qianfan.baidubce.com/v2",balance_protocol:"baidu"}],
    balance_credential_providers:[{id:"aliyun",name:"阿里云账户余额",permission:"bss:DescribeAcccount",docs:"https://help.aliyun.com/"}],
    balance_protocols:[{id:"auto",name:"自动识别"},{id:"aliyun",name:"阿里云"},{id:"disabled",name:"不查询"}]});
  await billingOpen;
  assert.equal(billing.pending.length,0,"missing cloud credentials must not send a balance query");
  assert.match(billing.brief().textContent,/待配置余额凭证/);
  assert.ok(!billing.brief().textContent.includes("14.89"));
  const editBilling=descendants(billing.$("aiKeyCards")).find(node=>node.tag==="button" && node.textContent==="编辑");
  editBilling.events.click();
  assert.equal(billing.$("aiKeyBalanceCredentials").hidden,false);
  billing.$("aiKeyBalanceAccessID").value="synthetic-cloud-id";
  await billing.$("aiKeyAddForm").events.submit({preventDefault(){}});
  assert.equal(billing.pending.length,0,"partial billing credentials must not submit");
  assert.match(billing.$("aiKeyAddStatus").textContent,/同时填写/);
  billing.$("aiKeyBalanceAccessSecret").value="synthetic-cloud-secret";
  const savingBilling=billing.$("aiKeyAddForm").events.submit({preventDefault(){}});
  assert.deepEqual(JSON.parse(billing.pending[0].options.body).balance_credentials,
    {access_key_id:"synthetic-cloud-id",access_key_secret:"synthetic-cloud-secret"});
  assert.equal(billing.$("aiKeyBalanceAccessID").value,"");
  assert.equal(billing.$("aiKeyBalanceAccessSecret").value,"");
  billing.pending.shift().reject(new Error("synthetic failure")); await savingBilling;
  cloudKey.balance_credentials_configured=true;
  editBilling.events.click();
  assert.equal(billing.$("aiKeyBalanceClearField").hidden,false);
  assert.equal(billing.$("aiKeyBalanceAccessSecret").value,"");
  billing.$("aiKeyBalanceClear").checked=true; billing.$("aiKeyBalanceClear").events.change();
  const clearingBilling=billing.$("aiKeyAddForm").events.submit({preventDefault(){}});
  assert.equal(JSON.parse(billing.pending[0].options.body).clear_balance_credentials,true);
  assert.equal(Object.hasOwn(JSON.parse(billing.pending[0].options.body),"balance_credentials"),false);
  billing.pending.shift().reject(new Error("synthetic failure")); await clearingBilling;
  billing.$("aiTemporaryProvider").value="qianfan"; billing.$("aiTemporaryProvider").events.change();
  assert.equal(billing.$("aiTemporaryBalanceCredentials").hidden,false);
  billing.$("aiTemporaryBalanceAccessID").value="temporary-cloud-id";
  billing.$("aiTemporaryBalanceAccessSecret").value="temporary-cloud-secret";
  billing.$("btnTemporaryBalance").events.click();
  const temporaryCloud=JSON.parse(billing.pending.shift().options.body);
  assert.equal(temporaryCloud.api_key,"");
  assert.deepEqual(temporaryCloud.balance_credentials,{access_key_id:"temporary-cloud-id",access_key_secret:"temporary-cloud-secret"});
  assert.equal(billing.$("aiTemporaryBalanceAccessSecret").value,"");
  billing.$("aiTemporaryBalanceAccessSecret").value="unsubmitted-secret";
  billing.$("aiTemporaryProvider").value="dashscope"; billing.$("aiTemporaryProvider").events.change();
  assert.equal(billing.$("aiTemporaryBalanceAccessSecret").value,"");
  console.log("Cloud balances: missing credentials, independent fields, paired input, save/clear payloads, temporary queries and provider isolation passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });



