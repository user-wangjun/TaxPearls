"use strict";

function createAIKeyProbes({api, el, $, user}) {
  let revision = 0;
  let pendingCatalog = null;
  let adding = false;
  let editing = null, editorEpoch = 0, defaults = {};
  const billingProtocols = new Set(["aliyun", "baidu", "tencent", "volcengine"]);
  let editorBillingProtocol = "", temporaryBillingProtocol = "";
  let modelsEpoch = 0;
  let upstreamModels = [], activeModel = -1;
  let modelCapabilities = {}, capabilityCredential = "", revealedSavedKey = "";
  const billingSection = $("aiBillingSection"), billingAccounts = $("aiBillingAccounts");
  const effortLabels = {default:"上游默认",none:"关闭思考",enabled:"开启思考",
    minimal:"极低（minimal）",low:"低（low）",medium:"中（medium）",high:"高（high）",
    xhigh:"超高（xhigh）",max:"最大（max）"};
  function credentialContext() {
    const secret = $("aiKeyAddSecret").value.trim();
    return JSON.stringify([$("aiKeyAddURL").value.trim().replace(/\/+$/, ""),
      editing && (!secret || secret === revealedSavedKey) ? "saved:" + editing.id : "draft:" + secret,
      $("aiKeyAPIProtocol").value || "auto"]);
  }
  function currentCapability() {
    const model = $("aiKeyAddModel").value.trim();
    const item = preset(addressPreset($("aiKeyAddURL").value)), protocol = $("aiKeyAPIProtocol").value || "auto";
    const native = {anthropic:"anthropic",gemini:"gemini"}[item?.id];
    const allowed = native ? ["auto",native] : item?.id === "openai" ? ["auto","chat","responses"] : ["auto","chat"];
    const documented = allowed.includes(protocol) ? item?.model_profiles?.[item?.id === "gemini" ? model.replace(/^models\//, "") : model] : null;
    if (documented?.api_protocols && !documented.api_protocols.includes(protocol === "auto" ? "chat" : protocol)) {
      return {state:"protocol_mismatch",levels:[]};
    }
    const fallback = info => {
      const legacyToggle = info?.state === "toggle" && !info.effort_declared && documented?.levels?.length &&
        info.protocol?.startsWith("anthropic") && info.protocol === documented.protocol;
      if (info?.state && info.state !== "unknown" && !legacyToggle) return info;
      const result = {...(info || {state:"unknown",levels:[]}), ...(documented || {})};
      if (legacyToggle) result.can_disable = info.can_disable === true && documented.can_disable === true;
      return result;
    };
    if (capabilityCredential === credentialContext()) return fallback(modelCapabilities[model]);
    if (editing && model === editing.model && $("aiKeyAddURL").value.trim().replace(/\/+$/, "") === editing.base_url &&
        ($("aiKeyAPIProtocol").value || "auto") === (editing.api_protocol || "auto") &&
        (!$("aiKeyAddSecret").value.trim() || $("aiKeyAddSecret").value.trim() === revealedSavedKey)) return fallback(editing.reasoning_capability);
    return fallback(null);
  }
  function renderReasoning(value=$("aiKeyReasoning").value || "default") {
    const model = $("aiKeyAddModel").value.trim(), info = currentCapability(), select = $("aiKeyReasoning");
    if (!model) value = "default";
    const modes = ["default", ...(info.can_disable === true ? ["none"] : []),
      ...(info.can_enable === true && (!info.levels?.length || value === "enabled") ? ["enabled"] : []), ...(info.levels || [])];
    select.replaceChildren();
    const defaultLabel = !model ? "请先选择模型" : info.state === "unsupported" ? "此模型不支持思考等级" :
      info.state === "protocol_mismatch" ? "请先切换调用协议" : info.state === "unknown" ? "未识别可用等级" : effortLabels.default;
    for (const mode of modes) { const option = el("option",null,mode === "default" ? defaultLabel : effortLabels[mode]); option.value = mode; select.append(option); }
    if (!modes.includes(value)) {
      const legacy = editing?.reasoning_legacy && value === editing.reasoning_effort && info.state === "unknown";
      const option = el("option",null,(effortLabels[value] || value) + (legacy ? "（原配置，未确认支持）" : "（未确认支持，请更换）"));
      option.value = value; option.disabled = !legacy; select.append(option);
    }
    select.value = value;
    select.disabled = modes.length === 1 && value === "default";
    const message = {unknown:"当前模型尚未确认可用思考等级，暂按上游默认调用。",
      unsupported:"该模型不支持调节思考等级，无需配置。",
      protocol_mismatch:"该模型需使用 OpenAI Responses，请先切换调用协议。",
      toggle:"仅支持思考开关，不提供等级调节。",
      levels:(info.levels || []).includes("medium") ? "仅展示上游支持的等级。" : "此模型不提供 medium（中）档。"};
    $("aiKeyReasoningStatus").textContent = !model ? "先填写或从上游选择模型，再显示该模型支持的思考等级。" : (message[info.state] || message.unknown) +
      (info.can_enable && info.can_disable === false ? " 必须开启思考，不能关闭。" : "") +
      (info.source === "official_docs" ? " 参数依据官方文档，账号权限仍须测活确认。" : "");
  }
  const usages = [["extraction","材料提取兜底"],["knowledge","知识问答"],
    ["report","风险解读与报告"],["tutor","教学答疑与备课出题"]];
  function usageName(values) { return values.length ? values.map(value=>usages.find(item=>item[0]===value)?.[1] || value).join("、") : "仅检测"; }
  function usageChoices(container, values=[], name="") {
    container.replaceChildren();
    const fields = el("fieldset", "probe-usage-choices"), legend = el("legend",null,"业务用途（可多选）");
    fields.append(legend);
    for (const [value, label] of usages) {
      const item = el("label"), box = el("input"); box.type="checkbox"; box.value=value; box.checked=values.includes(value);
      if (name) box.name=name;
      item.append(box,el("span",null,label)); fields.append(item);
    }
    const only = el("label", "probe-only-detection"), toggle = el("input"); toggle.type="checkbox"; toggle.checked=!values.length;
    only.append(toggle,el("span",null,"仅检测（不参与业务调用）"));
    // Business choices remain clickable even when this key is detection-only.
    fields.addEventListener("change", () => { toggle.checked=!fields.querySelectorAll("input:checked").length; });
    toggle.addEventListener("change", () => {
      if (toggle.checked) for (const box of fields.querySelectorAll("input")) box.checked=false;
    });
    container.append(fields,only);
    return () => toggle.checked ? [] : [...fields.querySelectorAll("input:checked")].map(box=>box.value);
  }
  let editorUsages = () => [];
  function preset(id) { return (defaults.providers || []).find(item => item.id === id); }
  const providerFields = ["aiKeyAddProvider", "aiTemporaryProvider"];
  const providerGroups = [["domestic","国内模型服务"],["international","其他模型服务"]];
  const providerPickers = new Map();
  function closeProviderMenus() {
    for (const [id, picker] of providerPickers) {
      const menu = $(id + "Menu");
      const wasOpen = picker.open; picker.open = false;
      if (wasOpen && menu.hidePopover) menu.hidePopover();
      menu.hidden = true;
      $(id + "Toggle").setAttribute("aria-expanded", "false");
      $(id + "Toggle").removeAttribute("aria-activedescendant");
    }
  }
  function syncProviderPickers() {
    for (const [id, picker] of providerPickers) {
      const selected = picker.options.find(item => item.value === $(id).value);
      $(id + "Value").textContent = selected?.name || "当前配置地址";
      $(id + "Toggle").title = selected?.name || "当前配置地址";
      for (const item of picker.options) item.node.setAttribute("aria-selected", String(item === selected));
    }
  }
  function highlightProvider(id, index, scroll=true) {
    const picker = providerPickers.get(id);
    if (!picker.options.length) return;
    picker.active = (index + picker.options.length) % picker.options.length;
    picker.options.forEach((item, position) => item.node.classList.toggle("is-active", position === picker.active));
    const option = picker.options[picker.active].node;
    $(id + "Toggle").setAttribute("aria-activedescendant", option.id);
    if (scroll) {
      const menu = $(id + "Menu"), top = option.offsetTop, bottom = top + option.offsetHeight;
      // Scroll this list only: scrollIntoView also moves the dialog behind a
      // top-layer popup and can immediately dismiss the newly opened menu.
      if (top < menu.scrollTop) menu.scrollTop = top;
      else if (bottom > menu.scrollTop + menu.clientHeight) menu.scrollTop = bottom - menu.clientHeight;
    }
  }
  function openProviderMenu(id) {
    closeProviderMenus(); closeModelChoices();
    const picker = providerPickers.get(id), menu = $(id + "Menu"), toggle = $(id + "Toggle");
    if (!picker.options.length) return;
    const rect = toggle.getBoundingClientRect(), width = globalThis.innerWidth || 1024,
      height = globalThis.innerHeight || 768, below = height - rect.bottom - 12, above = rect.top - 12;
    const upward = below < 220 && above > below;
    menu.style.width = Math.min(Math.max(rect.width, 300), width - 24) + "px";
    menu.style.left = Math.max(12, Math.min(rect.left, width - parseFloat(menu.style.width) - 12)) + "px";
    menu.style.maxHeight = Math.max(80, Math.min(360, height * 0.5, upward ? above : below)) + "px";
    menu.style.top = upward ? "auto" : rect.bottom + 6 + "px";
    menu.style.bottom = upward ? height - rect.top + 6 + "px" : "auto";
    menu.hidden = false;
    if (menu.showPopover) menu.showPopover();
    picker.open = true; toggle.setAttribute("aria-expanded", "true");
    highlightProvider(id, Math.max(0, picker.options.findIndex(item => item.value === $(id).value)));
  }
  function chooseProvider(id, index) {
    const option = providerPickers.get(id).options[index];
    if (!option) return;
    $(id).value = option.value; closeProviderMenus();
    $(id).dispatchEvent(new Event("change", {bubbles:true}));
    $(id + "Toggle").focus({preventScroll:true});
  }
  function renderProviderMenu(id) {
    const picker = providerPickers.get(id), menu = $(id + "Menu");
    picker.options = []; menu.replaceChildren();
    const add = (value, name) => {
      const option = el("button", "probe-provider-option", name), index = picker.options.length;
      option.type = "button"; option.tabIndex = -1; option.id = id + "Option-" + index;
      option.setAttribute("role", "option"); option.setAttribute("aria-label", name);
      option.addEventListener("pointerdown", event => event.preventDefault());
      option.addEventListener("click", () => chooseProvider(id, index));
      option.addEventListener("pointermove", () => highlightProvider(id, index, false));
      picker.options.push({value,name,node:option}); menu.append(option);
    };
    add("configured", "当前配置地址");
    for (const [group, label] of providerGroups) {
      const choices = (defaults.providers || []).filter(item => (item.group || "domestic") === group);
      if (!choices.length) continue;
      const section = el("div", "probe-provider-group", label);
      section.setAttribute("role", "presentation"); menu.append(section);
      for (const item of choices) add(item.id, item.name);
    }
    add("custom", "自定义 / 兼容服务");
    syncProviderPickers();
  }
  for (const id of providerFields) {
    const toggle = $(id + "Toggle");
    providerPickers.set(id, {options:[],active:0,open:false}); $(id + "Menu").hidden = true;
    toggle.addEventListener("click", () => providerPickers.get(id).open ? closeProviderMenus() : openProviderMenu(id));
    toggle.addEventListener("keydown", event => {
      const picker = providerPickers.get(id);
      if (["ArrowDown","ArrowUp","Home","End"].includes(event.key)) {
        event.preventDefault();
        if (!picker.open) {
          openProviderMenu(id);
          if (event.key === "Home" || event.key === "End") highlightProvider(id, event.key === "Home" ? 0 : picker.options.length - 1);
        } else highlightProvider(id, event.key === "Home" ? 0 : event.key === "End" ? picker.options.length - 1 :
          picker.active + (event.key === "ArrowDown" ? 1 : -1));
      } else if (picker.open && ["Enter"," "].includes(event.key)) {
        event.preventDefault(); chooseProvider(id, picker.active);
      } else if (picker.open && event.key === "Escape") {
        event.preventDefault(); event.stopPropagation(); closeProviderMenus();
      } else if (event.key === "Tab") closeProviderMenus();
    });
    $(id + "Picker").addEventListener("focusout", event => {
      if (!$(id + "Picker").contains(event.relatedTarget)) closeProviderMenus();
    });
  }
  globalThis.addEventListener?.("pointerdown", event => {
    for (const [id, picker] of providerPickers) {
      if (picker.open && !$(id + "Picker").contains(event.target)) closeProviderMenus();
    }
  });
  globalThis.addEventListener?.("resize", closeProviderMenus);
  globalThis.addEventListener?.("scroll", event => {
    if (![...providerPickers.keys()].some(id => $(id + "Menu").contains(event.target))) closeProviderMenus();
  }, true);
  function refreshPresets() {
    closeProviderMenus();
    for (const id of providerFields) {
      const select = $(id), selected = select.value || "configured";
      select.replaceChildren();
      const configured = el("option",null,"当前配置地址"); configured.value = "configured"; select.append(configured);
      for (const [group, label] of providerGroups) {
        const choices = el("optgroup"); choices.label = label;
        for (const item of defaults.providers || []) {
          if ((item.group || "domestic") !== group) continue;
          const option = el("option",null,item.name); option.value = item.id; choices.append(option);
        }
        if (choices.children.length) select.append(choices);
      }
      const custom = el("option",null,"自定义 / 兼容服务"); custom.value = "custom"; select.append(custom);
      select.value = selected;
      renderProviderMenu(id);
    }
    for (const id of ["aiKeyEditProtocol", "aiTemporaryProtocol"]) {
      const select = $(id), selected = select.value || "auto";
      if (defaults.balance_protocols) {
        select.replaceChildren();
        for (const item of defaults.balance_protocols) {
          const option = el("option",null,item.name); option.value = item.id; select.append(option);
        }
      }
      select.value = selected;
    }
    for (const id of ["aiKeyAPIProtocol", "aiTemporaryAPIProtocol"]) {
      const select = $(id), selected = select.value || "auto";
      if (defaults.api_protocols) {
        select.replaceChildren();
        for (const item of defaults.api_protocols) {
          const option = el("option",null,item.name); option.value = item.id; select.append(option);
        }
      }
      select.value = selected;
    }
    balanceHints();
  }
  function balanceHints() {
    syncProviderPickers();
    const editorPreset = preset(addressPreset($("aiKeyAddURL").value));
    const temporaryPreset = preset($("aiTemporaryProvider").value === "configured"
      ? addressPreset(defaults.default_base_url || "") : $("aiTemporaryProvider").value === "custom"
        ? addressPreset($("aiTemporaryURL").value) : $("aiTemporaryProvider").value);
    for (const [id, protocol, item] of [["aiKeyBalanceHint",$("aiKeyEditProtocol").value,editorPreset],
      ["aiTemporaryBalanceHint",$("aiTemporaryProtocol").value,temporaryPreset]]) {
      $(id).textContent = protocol === "disabled" ? "不查询余额；仍可测活和用于业务。" :
        protocol === "newapi" ? "显示站点原始额度单位，不自动换算为人民币或美元。" :
        billingProtocols.has(protocol === "auto" ? item?.balance_protocol : protocol) ? "云账户余额需要独立查询凭证；资源包、套餐余量请到控制台查看。" :
        protocol === "auto" ? item?.balance_message || (item ? "按服务商协议查询；账户余额与密钥额度分别展示。" :
          "自定义服务请按其文档选择余额协议；兼容模型调用不代表兼容余额查询。") : "按所选协议查询，金额与币种以接口定义为准。";
    }
    for (const [id, item] of [["aiKeyProviderHint",editorPreset],["aiTemporaryProviderHint",temporaryPreset]]) {
      const hint = $(id); hint.replaceChildren();
      if (!item) continue;
      hint.append(el("span",null,item.key_hint || ""));
      if (item.docs_url) {
        const link = el("a",null," 官方接入说明"); link.href = item.docs_url; link.target = "_blank"; link.rel = "noopener noreferrer";
        hint.append(link);
      }
    }
    billingHints("aiKey", editorPreset, $("aiKeyEditProtocol").value);
    billingHints("aiTemporary", temporaryPreset, $("aiTemporaryProtocol").value);
  }
  function billingHints(prefix, item, selected) {
    const protocol = selected === "auto" ? item?.balance_protocol : selected;
    const cloud = (defaults.balance_credential_providers || []).find(row => row.id === protocol);
    const previous = prefix === "aiKey" ? editorBillingProtocol : temporaryBillingProtocol;
    if (previous !== protocol) {
      $(prefix + "BalanceAccessID").value = ""; $(prefix + "BalanceAccessSecret").value = "";
      if (prefix === "aiKey") $("aiKeyBalanceClear").checked = false;
    }
    if (prefix === "aiKey") editorBillingProtocol = protocol;
    else temporaryBillingProtocol = protocol;
    $(prefix + "BalanceCredentials").hidden = !billingProtocols.has(protocol);
    const saved = prefix === "aiKey" && (editing?.balance_credentials_provider === protocol ||
      editing?.balance_credentials_configured && editing.resolved_balance_protocol === protocol);
    if (prefix === "aiKey") $("aiKeyBalanceClearField").hidden = !saved;
    for (const suffix of ["BalanceAccessID", "BalanceAccessSecret"]) {
      $(prefix + suffix).disabled = prefix === "aiKey" && $("aiKeyBalanceClear").checked;
      $(prefix + suffix).placeholder = saved ? "已加密保存；留空沿用，替换须同时填写两项" : "填写独立的余额查询凭证";
    }
    const hint = $(prefix + "BalanceCredentialHint"); hint.replaceChildren();
    if (!billingProtocols.has(protocol)) return;
    hint.append(el("span",null,(cloud?.name || "云账户余额") + "。" + (saved ? "凭证已加密保存，不回显。" : "") +
      "请使用仅有余额查询权限的凭证" + (cloud?.permission ? `（${cloud.permission}）` : "") + "；与模型 API key 分开使用。" +
      (prefix === "aiTemporary" ? "仅查账户余额时，临时 API key 和模型可留空。" : saved ? "两项留空沿用已保存凭证，替换须同时填写两项。" : "两项留空可先保存模型配置，之后再补。")));
    if (cloud?.docs) {
      const link=el("a",null," 余额接口说明"); link.href=cloud.docs; link.target="_blank"; link.rel="noopener noreferrer"; hint.append(link);
    }
  }
  function readBillingCredentials(prefix) {
    if ($(prefix + "BalanceCredentials").hidden) return null;
    const access_key_id = $(prefix + "BalanceAccessID").value.trim(), access_key_secret = $(prefix + "BalanceAccessSecret").value.trim();
    if (!access_key_id && !access_key_secret) return null;
    if (!access_key_id || !access_key_secret) throw new Error("余额查询凭证须同时填写 ID 和 Secret。");
    return {access_key_id,access_key_secret};
  }
  function clearBillingInputs(prefix) {
    $(prefix + "BalanceAccessID").value=""; $(prefix + "BalanceAccessSecret").value="";
  }
  function reset() {
    closeProviderMenus();
    revision++;
    pendingCatalog?.controller.abort();
    pendingCatalog = null;
    $("btnRefreshAIKeys").disabled = false;
    $("aiKeyCards").inert = false;
    $("aiKeyCards").replaceChildren();
    billingSection.hidden = true;
    billingAccounts.replaceChildren();
    $("aiTemporaryKey").value = "";
    clearBillingInputs("aiTemporary");
    $("aiTemporaryURL").value = "";
    $("aiTemporaryProvider").value = "configured";
    $("aiTemporaryModel").value = ""; $("aiTemporaryProtocol").value = "auto";
    $("aiTemporaryAPIProtocol").value = "auto";
    temporaryAddress(); balanceHints();
    $("aiTemporaryResult").replaceChildren();
    $("aiKeyStatus").textContent = "";
    $("aiKeyAddForm").reset();
    if ($("aiKeyAddDialog").open) $("aiKeyAddDialog").close();
    clearEditor();
  }
  function current(token, owner) {
    return token === revision && user()?.id === owner && user()?.role === "platform_admin";
  }
  function summarize(summary, result, operation) {
    if (!summary) return;
    summary.replaceChildren();
    summary.classList.remove("probe-ok", "probe-failed");
    if (operation === "health") {
      const labels = {ok:"可用",invalid_key:"密钥失效",insufficient_balance:"余额不足",
        forbidden:"权限不足",rate_limited:"限流",timeout:"超时",network:"连接失败"};
      summary.textContent = result ? labels[result.status] || "检测失败" : "待检测";
    } else {
      const informational = ["unsupported", "disabled", "needs_credentials"].includes(result?.status);
      summary.append(el("span", "muted", ["key_limit","key_quota"].includes(result?.scope) ? "密钥额度" : result?.scope === "account" ? "账户余额" : "余额 / 额度"));
      summary.append(el("strong", "probe-balance-value", result?.status === "ok" && result.balances
        ? result.balances.map(item => item.total === null ? "未设额度上限" : `${item.currency} ${item.total}`).join(" / ")
        : result?.status === "needs_credentials" ? "待配置余额凭证" : result?.status === "unsupported" ? "暂不支持查询" : result?.status === "disabled" ? "未启用查询" : result ? "余额查询失败" : "尚未查询"));
      if (result?.status !== "ok" && result?.message) summary.append(el("span", informational ? "muted" : "probe-failed", result.message));
      if (result?.checked_at) summary.append(el("span", "muted probe-checked",
        (informational ? "检查于 " : result.status === "ok" ? "查询于 " : "失败于 ") + new Date(result.checked_at).toLocaleString("zh-CN", {hour12:false})));
    }
    if (result) {
      summary.title = result.message;
      if (!["unsupported", "disabled", "needs_credentials"].includes(result.status)) summary.classList.add(result.status === "ok" && result.available !== false ? "probe-ok" : "probe-failed");
    }
  }
  function display(box, result, operation, summary) {
    summarize(summary, result, operation);
    box.replaceChildren();
    if (!result) { box.append(el("p", "muted", operation === "health" ? "尚未测活" : "尚未查询金额")); return; }
    box.append(el("p", ["unsupported", "disabled", "needs_credentials"].includes(result.status) ? "muted" : result.status === "ok" ? "probe-ok" : "probe-failed",
      (operation === "health" ? "测活：" : "金额：") + result.message));
    if (result.status === "ok" && result.balances) {
      for (const balance of result.balances) {
        box.append(el("p", "probe-amount", balance.total === null
          ? "未设置密钥额度上限（账户余额未查询）" : `${balance.currency} ${balance.total}`));
        const detail = [];
        if (balance.granted !== undefined) detail.push("赠金 " + balance.granted);
        if (balance.topped_up !== undefined) detail.push("充值余额 " + balance.topped_up);
        if (balance.voucher !== undefined) detail.push("代金券余额 " + balance.voucher);
        if (balance.cash !== undefined) detail.push("现金余额 " + balance.cash);
        if (balance.usage !== undefined) detail.push("累计用量 " + balance.usage);
        for (const [field,label] of [["credit","可用信控额度"],["bank_credit","网商银行信用额度"],["credit_limit","信控上限"],["frozen","冻结金额"],["arrears","欠费金额"]]) {
          if (balance[field] !== undefined) detail.push(label + " " + balance[field]);
        }
        if (detail.length) box.append(el("p", "muted", detail.join(" · ") + " " + balance.currency));
      }
      if (result.available === false) box.append(el("p", "probe-failed", "服务商报告当前账户无可用余额。"));
    }
    if (result.source) box.append(el("p", "muted", "来源：" + result.source));
    if (!result.checked_at) return;
    const date = new Date(result.checked_at).toLocaleString("zh-CN", {hour12:false});
    box.append(el("p", "muted", `${date} · ${result.elapsed_ms} ms` +
      (result.http_status ? ` · HTTP ${result.http_status}` : "") +
      (result.protocol ? ` · 协议 ${result.protocol}` : "")));
  }
  async function probe(body, box, button, summary) {
    const {operation} = body;
    const token = revision, owner = user()?.id;
    button.disabled = true;
    box.replaceChildren(el("p", "muted", operation === "health" ? "正在测活…" : "正在查询金额…"));
    if (summary) {
      summary.textContent = operation === "health" ? "检测中…" : "查询中…";
      summary.classList.remove("probe-ok", "probe-failed"); summary.removeAttribute("title");
    }
    try {
      const result = await api("/api/admin/ai-keys/probe", {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)
      });
      if (current(token, owner)) display(box, result, operation, summary);
    } catch (err) {
      if (current(token, owner)) {
        const message = err.message || "请求失败，请重试。";
        box.replaceChildren(el("p", "probe-failed", (operation === "balance" ? "余额查询失败：" : "检测失败：") + message));
        if (summary) {
          summary.textContent = (operation === "balance" ? "余额查询失败：" + message : "检测失败");
          summary.classList.add("probe-failed");
        }
      }
    } finally { if (current(token, owner)) button.disabled = false; }
  }
  function renderBillingAccount(account) {
    const row = el("article"), heading = el("div", "probe-heading");
    const result = el("div");
    result.setAttribute("role", "status");
    heading.append(el("h4", null, account.name));
    row.append(heading, result);
    billingAccounts.append(row);
    if (!account.configured) {
      result.append(el("p", "muted", "配置服务端账户查询凭据后可查询。"));
      return;
    }
    const button = el("button", "btn pdf", "查询余额");
    button.type = "button";
    button.disabled = true;
    result.append(el("p", "muted", "等待查询…"));
    const query = () => probe({operation:"balance", billing_provider:account.id}, result, button);
    button.addEventListener("click", query);
    heading.append(button);
    return query;
  }
  function addRankSelector(rows, data, key, card, title, token, owner) {
    const rank = el("select", "probe-rank");
    rank.setAttribute("aria-label", key.name + " 的调用顺序");
    data.keys.forEach((_, i) => {
      const option = el("option", null, "第 " + (i + 1) + " 位");
      option.value = String(i);
      rank.append(option);
    });
    const row = {key, card, rank};
    rank.value = String(rows.length);
    rows.push(row);
    title.append(rank);
    rank.addEventListener("change", async () => {
      const to = Number(rank.value), from = rows.indexOf(row);
      if (from === to || rank.disabled || !current(token, owner)) return;
      const next = rows.slice();
      next.splice(from, 1);
      next.splice(to, 0, row);
      rows.forEach(item => { item.rank.disabled = true; });
      const status = $("aiKeyStatus"), previous = status.textContent;
      status.textContent = "正在保存调用顺序…";
      try {
        const result = await api("/api/admin/ai-keys/order", {
          method:"POST", headers:{"Content-Type":"application/json"},
          body:JSON.stringify({revision:data.order_revision, key_ids:next.map(item => item.key.id)})
        });
        if (!current(token, owner)) return;
        data.order_revision = result.order_revision;
        rows.splice(0, rows.length, ...next);
        $("aiKeyCards").replaceChildren(...rows.map(item => item.card));
        status.textContent = previous;
      } catch (err) {
        if (current(token, owner)) status.textContent = "排序失败：" + err.message;
      } finally {
        if (current(token, owner)) {
          rows.forEach((item, i) => { item.rank.value = String(i); item.rank.disabled = false; });
          rank.focus();
        }
      }
    });
  }

  async function load(catalog = null, refreshing = false) {
    if (user()?.role !== "platform_admin") return;
    const token = ++revision, owner = user().id;
    pendingCatalog?.controller.abort();
    const cards = $("aiKeyCards"), refresh = $("btnRefreshAIKeys");
    const keepCards = refreshing && cards.children.length > 0;
    refresh.disabled = true;
    cards.inert = true;
    $("aiTemporaryKey").value = ""; $("aiTemporaryResult").replaceChildren();
    billingSection.hidden = true;
    billingAccounts.replaceChildren();
    clearBillingInputs("aiTemporary");
    $("aiKeyStatus").textContent = keepCards ? "正在刷新，当前显示上次读取的配置…" : "正在读取密钥配置…";
    if (!keepCards) cards.replaceChildren();
    try {
      // A tab opened before the update can still have the previous console script.
      const request = catalog || globalThis.startAIKeyCatalog?.(api);
      pendingCatalog = request;
      const {data, error} = request ? await request.result : {data:await api("/api/admin/ai-keys")};
      if (!current(token, owner)) return;
      if (request?.controller.signal.aborted) throw new Error("读取密钥配置超时，请点击刷新重试。");
      if (error) throw error;
      cards.replaceChildren();
      cards.inert = false;
      refresh.disabled = false;
      pendingCatalog = null;
      defaults = data;
      refreshPresets();
      temporaryAddress();
      $("aiKeyStatus").textContent = `${data.keys.length} 把密钥 · 业务 AI ${data.enabled ? "已启用" : "未启用，可手动检测"}`;
      if (!data.keys.length) $("aiKeyCards").append(el("p", "muted", "服务端尚未配置密钥，可使用下面的临时密钥检测。"));
      const balanceQueries = [], rows = [];
      const providers = new Set(data.keys.map(key => key.detected_balance_protocol));
      const accounts = (data.billing_accounts || []).filter(account => account.configured || providers.has(account.id));
      const billingProviders = new Set(accounts.map(account => account.id));
      for (const key of data.keys) {
        const card = el("article", "sheet probe-card");
        const identity = el("div", "probe-identity"), icon = el("span", "probe-service-icon", "AI");
        try { const host = new URL(key.base_url).hostname; icon.textContent = host === "api.deepseek.com" ? "DS" : host === "openrouter.ai" ? "OR" : "AI"; } catch (_) {}
        icon.setAttribute("aria-hidden", "true");
        const info = el("div", "probe-info"), title = el("div", "probe-title"), badge = el("span", "probe-badge");
        badge.setAttribute("role", "status");
        if (data.keys.length > 1) addRankSelector(rows, data, key, card, title, token, owner);
        title.append(el("h3", null, key.name), badge);
        info.append(title, el("p", "probe-endpoint", key.base_url || "接口配置待核对"),
          el("p", "muted probe-model", key.model + " · " + key.masked_key));
        identity.append(icon, info);
        const brief = el("div", "probe-balance-brief");
        brief.setAttribute("role", "status");
        const actions = el("div", "probe-actions"), health = el("div", "probe-result"), balance = el("div", "probe-result");
        const test = el("button", "btn", "测活"), money = el("button", "btn pdf", "查询金额"),
          edit = el("button", "btn pdf", "编辑"), drop = el("button", "btn probe-delete", "删除");
        test.type = money.type = edit.type = drop.type = "button";
        test.disabled = !!key.problem;
        test.addEventListener("click", () => probe({key_id:key.id, operation:"health"}, health, test, badge));
        const queryBalance = () => probe({key_id:key.id, operation:"balance"}, balance, money, brief);
        money.addEventListener("click", queryBalance);
        edit.addEventListener("click", () => openEditor(key));
        const purpose = el("details", "probe-purpose"), summary = el("summary",null,usageName(key.usages));
        summary.setAttribute("aria-label", "修改用途：" + usageName(key.usages));
        const chooser = el("div", "probe-usage-popover"), choices = el("div");
        let readChoices = usageChoices(choices,key.usages);
        const savePurpose = el("button","btn pdf","保存用途"), cancelPurpose = el("button","btn pdf","取消");
        savePurpose.type=cancelPurpose.type="button";
        const choiceActions=el("div","probe-header-actions");choiceActions.append(cancelPurpose,savePurpose);
        const choiceStatus=el("p","muted");choiceStatus.setAttribute("role","status");
        chooser.append(choices,choiceStatus,choiceActions);purpose.append(summary,chooser);
        cancelPurpose.addEventListener("click",()=>{purpose.open=false; readChoices=usageChoices(choices,key.usages); choiceStatus.textContent="";});
        purpose.addEventListener("toggle",()=>{
          if (purpose.open) $("aiKeyCards").querySelectorAll(".probe-purpose").forEach(item=>{if(item!==purpose)item.open=false;});
        });
        savePurpose.addEventListener("click", async () => {
          const token = revision, owner = user()?.id;
          const selected = readChoices();
          if (!selected.length && !choices.querySelector(".probe-only-detection input").checked) { choiceStatus.textContent="请勾选业务用途，或开启仅检测。";return; }
          savePurpose.disabled = true; choiceStatus.textContent="正在保存…";
          try {
            await api("/api/admin/ai-keys/" + encodeURIComponent(key.id), {method:"PUT",
              headers:{"Content-Type":"application/json"}, body:JSON.stringify({revision:key.revision, usages:selected})});
            if (current(token, owner)) await load();
          } catch (err) {
            if (current(token, owner)) choiceStatus.textContent = "用途保存失败：" + err.message;
          } finally { savePurpose.disabled = false; }
        });
        drop.addEventListener("click", async () => {
          if (!confirm(`从本系统删除「${key.name}」？后续网页调用将不再使用它。`)) return;
          const owner = user()?.id;
          drop.disabled = true;
          try {
            await api("/api/admin/ai-keys/" + encodeURIComponent(key.id), {
              method:"DELETE", headers:{"Content-Type":"application/json"}, body:JSON.stringify({revision:key.revision})
            });
            if (user()?.id === owner && user()?.role === "platform_admin") await load();
          } catch (err) {
            if (user()?.id === owner) $("aiKeyStatus").textContent = "删除失败：" + err.message;
          } finally { drop.disabled = false; }
        });
        const separateBilling = key.balance_protocol === "auto" && key.detected_balance_protocol !== "openrouter" &&
          billingProviders.has(key.detected_balance_protocol) && !key.balance_credentials_configured &&
          (!key.balance_credentials_required || accounts.some(account => account.id === key.detected_balance_protocol && account.configured));
        const resolvedBalance = key.resolved_balance_protocol ||
          (key.balance_protocol === "auto" ? key.detected_balance_protocol : key.balance_protocol);
        const unsupported = resolvedBalance === "unsupported";
        const disabled = resolvedBalance === "disabled";
        actions.append(test);
        if (!separateBilling) actions.append(money);
        actions.append(edit, drop);
        const details = el("details", "probe-details"), detailBody = el("div", "probe-detail-body");
        details.append(el("summary", null, "检测详情")); detailBody.append(health, balance); details.append(detailBody);
        card.append(identity, brief, purpose, actions, details);
        if (key.balance_console_url) {
          const consoleLink=el("a","probe-console-link","到服务商控制台查看余额 / 套餐");
          consoleLink.href=key.balance_console_url; consoleLink.target="_blank"; consoleLink.rel="noopener noreferrer"; card.append(consoleLink);
        }
        if (key.problem) { card.append(el("p", "probe-failed probe-config-problem", key.problem)); details.open = true; }
        display(health, key.health, "health", badge);
        $("aiKeyCards").append(card);
        if (separateBilling) brief.textContent = "见账户余额";
        else if (key.balance_credentials_required && !key.balance_credentials_configured && !disabled) {
          money.disabled = true;
          money.title = "请先编辑密钥，配置独立的余额查询凭证。";
          display(balance, {status:"needs_credentials",message:money.title,scope:"account"}, "balance", brief);
        } else if (unsupported || disabled) {
          money.disabled = true;
          money.title = key.balance_message || (disabled ? "已关闭余额查询。" : "未适配余额查询。");
          display(balance, {status:resolvedBalance, message:money.title}, "balance", brief);
        } else {
          money.disabled = true;
          brief.textContent = "等待查询…";
          balanceQueries.push(queryBalance);
        }
      }
      billingSection.hidden = !accounts.length;
      balanceQueries.push(...accounts.map(renderBillingAccount).filter(Boolean));
      const nextBalance = async () => {
        while (current(token, owner) && balanceQueries.length) await balanceQueries.shift()();
      };
      await Promise.all(Array.from({length:Math.min(4, balanceQueries.length)}, nextBalance));
    } catch (err) {
      if (!current(token, owner)) return;
      pendingCatalog = null;
      cards.replaceChildren();
      cards.inert = false;
      refresh.disabled = false;
      $("aiKeyStatus").textContent = err.message;
    }
  }
  $("btnRefreshAIKeys").addEventListener("click", () => load(null, true));
  function clearEditor() {
    closeProviderMenus();
    editing = null; editorEpoch++;
    $("aiKeyAddForm").reset(); $("aiKeyAddSecret").type = "password";
    $("aiKeyAddSecret").value = ""; $("btnRevealAIKey").textContent = "查看 key";
    clearBillingInputs("aiKey"); $("aiKeyBalanceClear").checked=false; editorBillingProtocol="";
    $("btnRevealAIKey").disabled = false;
    revealedSavedKey = "";
    $("aiKeyAddForm").querySelectorAll("details").forEach(item => { item.open = false; });
    clearModels();
  }
  function clearModels() {
    modelsEpoch++;
    upstreamModels = []; activeModel = -1;
    closeModelChoices(); $("aiKeyModelChoices").replaceChildren(); $("btnChooseAIModel").hidden = true;
    $("aiKeyModelStatus").textContent = ""; $("btnFetchAIModels").disabled = false;
    modelCapabilities = {}; capabilityCredential = "";
    renderReasoning();
  }
  for (const id of ["aiKeyAddURL", "aiKeyAddSecret"]) $(id).addEventListener("input", () => {
    if (id === "aiKeyAddURL") {
      $("aiKeyAddProvider").value = addressPreset($(id).value);
      const known = preset($("aiKeyAddProvider").value);
      if (known) $("aiKeyAPIProtocol").value = known.api_protocol || "auto";
    }
    clearModels();
    const item = id === "aiKeyAddURL" ? preset($("aiKeyAddProvider").value) : null;
    renderReasoning(item?.model === $("aiKeyAddModel").value.trim() ? item.reasoning_effort || "default" : "default");
    balanceHints();
  });
  $("aiKeyAPIProtocol").addEventListener("change", () => { clearModels(); renderReasoning("default"); });
  function addressPreset(value) {
    const url = value.trim().replace(/\/+$/, "");
    const match = (defaults.providers || []).find(item => {
      if ([item.base_url, ...(item.aliases || [])].some(address => address.replace(/\/+$/, "") === url)) return true;
      if (!item.workspace_domain) return false;
      try {
        const parsed = new URL(url), suffix = "." + item.workspace_domain;
        const workspace = parsed.hostname.slice(0, -suffix.length);
        return parsed.protocol === "https:" && (!parsed.port || parsed.port === "443") &&
          !parsed.username && !parsed.password && !parsed.search && !parsed.hash &&
          parsed.hostname.endsWith(suffix) && /^[a-z0-9-]+$/i.test(workspace) &&
          parsed.pathname.replace(/\/+$/, "") === new URL(item.base_url).pathname;
      } catch (_) { return false; }
    });
    if (match) return match.id;
    if (url === (defaults.default_base_url || "").replace(/\/+$/, "")) return "configured";
    return "custom";
  }
  function closeModelChoices() {
    $("aiKeyModelChoices").hidden = true;
    $("aiKeyAddModel").setAttribute("aria-expanded", "false");
    $("btnChooseAIModel").setAttribute("aria-expanded", "false");
    $("aiKeyAddModel").removeAttribute("aria-activedescendant");
  }
  function highlightModel(index) {
    activeModel = (index + upstreamModels.length) % upstreamModels.length;
    [...$("aiKeyModelChoices").children].forEach((option, i) => option.classList.toggle("is-active", i === activeModel));
    const option = $("aiKeyModelChoices").children[activeModel];
    $("aiKeyAddModel").setAttribute("aria-activedescendant", option.id);
    option.scrollIntoView({block:"nearest"});
  }
  function openModelChoices() {
    if (!upstreamModels.length) return;
    closeProviderMenus();
    [...$("aiKeyModelChoices").children].forEach((option, i) => option.setAttribute("aria-selected", String(upstreamModels[i] === $("aiKeyAddModel").value)));
    $("aiKeyModelChoices").hidden = false;
    $("aiKeyAddModel").setAttribute("aria-expanded", "true");
    $("btnChooseAIModel").setAttribute("aria-expanded", "true");
    highlightModel(Math.max(0, upstreamModels.indexOf($("aiKeyAddModel").value)));
  }
  function chooseModel(index) {
    $("aiKeyAddModel").value = upstreamModels[index];
    [...$("aiKeyModelChoices").children].forEach((option, i) => option.setAttribute("aria-selected", String(i === index)));
    closeModelChoices(); renderReasoning("default"); $("aiKeyAddModel").focus({preventScroll:true});
  }
  $("aiKeyAddModel").addEventListener("input", () => { closeModelChoices(); renderReasoning("default"); });
  $("btnChooseAIModel").addEventListener("click", () => {
    if ($("aiKeyModelChoices").hidden) { $("aiKeyAddModel").focus({preventScroll:true}); openModelChoices(); }
    else closeModelChoices();
  });
  $("aiKeyAddModel").addEventListener("keydown", event => {
    if (!upstreamModels.length) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if ($("aiKeyModelChoices").hidden) openModelChoices();
      else highlightModel(activeModel + (event.key === "ArrowDown" ? 1 : -1));
    } else if (!$("aiKeyModelChoices").hidden && event.key === "Enter") {
      event.preventDefault(); chooseModel(activeModel);
    } else if (!$("aiKeyModelChoices").hidden && event.key === "Escape") {
      event.preventDefault(); event.stopPropagation(); closeModelChoices();
    } else if (event.key === "Tab") closeModelChoices();
  });
  $("aiKeyAddDialog").addEventListener("pointerdown", event => {
    if (!event.target.closest(".probe-model-combobox")) closeModelChoices();
  });
  $("btnFetchAIModels").addEventListener("click", async () => {
    if (adding || user()?.role !== "platform_admin") return;
    const body = {base_url:$("aiKeyAddURL").value.trim(), api_key:$("aiKeyAddSecret").value.trim(),
      api_protocol:$("aiKeyAPIProtocol").value || "auto"};
    if (!body.base_url || (!body.api_key && !editing)) { $("aiKeyModelStatus").textContent = "请先填写接口 URL 和 key。"; return; }
    if (editing) { body.key_id = editing.id; body.revision = editing.revision; }
    clearModels();
    const token = editorEpoch, requestToken = modelsEpoch, owner = user()?.id;
    const valid = () => token === editorEpoch && requestToken === modelsEpoch &&
      user()?.id === owner && user()?.role === "platform_admin" && $("aiKeyAddDialog").open && !adding;
    $("btnFetchAIModels").disabled = true; $("aiKeyModelStatus").textContent = "正在从上游获取…";
    try {
      const data = await api("/api/admin/ai-keys/models", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
      if (!valid()) return;
      modelCapabilities = data.capabilities || {}; capabilityCredential = credentialContext();
      renderReasoning();
      upstreamModels = data.models;
      const choices = $("aiKeyModelChoices");
      for (const [index, model] of upstreamModels.entries()) {
        const option = el("button", "probe-model-option", model); option.type = "button"; option.tabIndex = -1;
        option.id = "aiKeyModelOption-" + index; option.setAttribute("role", "option");
        option.setAttribute("aria-selected", String(model === $("aiKeyAddModel").value));
        option.addEventListener("click", () => chooseModel(index)); choices.append(option);
      }
      $("btnChooseAIModel").hidden = !upstreamModels.length;
      $("aiKeyModelStatus").textContent = data.models.length ? `获取到 ${data.models.length} 个模型，请选择；也可手动填写。` : "上游返回了空模型列表，可手动填写。";
    } catch (err) { if (valid()) $("aiKeyModelStatus").textContent = err.message + (err.message.includes("手动填写") ? "" : " 可手动填写模型名称。"); }
    finally { if (valid()) $("btnFetchAIModels").disabled = false; }
  });
  function openEditor(key=null) {
    if (user()?.role !== "platform_admin" || adding) return;
    clearEditor(); editing = key;
    $("aiKeyAddTitle").textContent = key ? "编辑密钥" : "加入密钥";
    $("btnSaveAIKey").textContent = key ? "保存修改" : "加入密钥";
    $("aiKeyAddName").value = key?.name || "";
    $("aiKeyAddURL").value = key?.base_url || defaults.default_base_url || "";
    $("aiKeyAddProvider").value = addressPreset($("aiKeyAddURL").value);
    $("aiKeyAddModel").value = key?.model || defaults.default_model || "";
    editorUsages = usageChoices($("aiKeyAddUsage"),key?.usages || [],"ai-business-usage");
    $("aiKeyEditProtocol").value = key?.balance_protocol || "auto";
    $("aiKeyAPIProtocol").value = key?.api_protocol || defaults.default_api_protocol || "auto";
    balanceHints();
    $("aiKeyEditJSON").checked = key?.json_mode ?? defaults.default_json_mode ?? true;
    $("aiKeyEditVision").checked = key?.vision ?? defaults.default_vision ?? false;
    renderReasoning(key?.reasoning_effort || "default");
    $("aiKeyAddSecret").required = !key;
    $("aiKeyAddSecret").placeholder = key ? "已保存；留空保持原 key" : "填写 API key";
    $("btnRevealAIKey").hidden = !key;
    $("aiKeyAddStatus").textContent = ""; $("aiKeyAddDialog").showModal();
    $("aiKeyAddForm").querySelector(".probe-editor-body").scrollTop = 0;
  }
  $("btnAddAIKey").addEventListener("click", () => openEditor());
  $("btnCancelAIKey").addEventListener("click", () => { if (!adding) $("aiKeyAddDialog").close(); });
  $("aiKeyAddDialog").addEventListener("cancel", event => { if (adding) event.preventDefault(); });
  $("aiKeyAddDialog").addEventListener("close", clearEditor);
  $("aiKeyAddProvider").addEventListener("change", () => {
    clearModels();
    const provider = $("aiKeyAddProvider").value;
    const item = preset(provider);
    $("aiKeyAddURL").value = item?.base_url || (provider === "configured" ? defaults.default_base_url || "" : "");
    $("aiKeyAddModel").value = item?.model || (provider === "configured" ? defaults.default_model || "" : "");
    $("aiKeyAPIProtocol").value = item?.api_protocol || (provider === "configured" ? defaults.default_api_protocol || "auto" : "auto");
    $("aiKeyEditProtocol").value = "auto"; balanceHints();
    $("aiKeyEditJSON").checked = item?.json_mode ?? (provider === "configured" ? defaults.default_json_mode ?? true : true);
    $("aiKeyEditVision").checked = false;
    renderReasoning(item?.reasoning_effort || "default");
    if (provider === "custom") $("aiKeyAddURL").focus();
  });
  $("btnRevealAIKey").addEventListener("click", async () => {
    if (!editing || adding) return;
    if ($("aiKeyAddSecret").type === "text") { $("aiKeyAddSecret").type = "password"; $("btnRevealAIKey").textContent = "查看 key"; return; }
    const token = editorEpoch, key = editing, owner = user()?.id;
    $("btnRevealAIKey").disabled = true;
    try {
      if (!$("aiKeyAddSecret").value) {
        const result = await api("/api/admin/ai-keys/" + encodeURIComponent(key.id) + "/reveal", {method:"POST",
          headers:{"Content-Type":"application/json"}, body:JSON.stringify({revision:key.revision})});
        if (token !== editorEpoch || owner !== user()?.id || !$("aiKeyAddDialog").open) return;
        revealedSavedKey = result.api_key;
        if (!$("aiKeyAddSecret").value) $("aiKeyAddSecret").value = result.api_key;
      }
      if (token === editorEpoch && owner === user()?.id) { $("aiKeyAddSecret").type = "text"; $("btnRevealAIKey").textContent = "隐藏 key"; }
    } catch (err) { if (token === editorEpoch && owner === user()?.id) $("aiKeyAddStatus").textContent = err.message; }
    finally { if (token === editorEpoch) $("btnRevealAIKey").disabled = false; }
  });
  $("aiKeyAddForm").addEventListener("submit", async event => {
    event.preventDefault();
    if (adding || user()?.role !== "platform_admin") return;
    renderReasoning();
    if ($("aiKeyReasoning").selectedOptions[0]?.disabled) { $("aiKeyAddStatus").textContent = "当前模型未确认支持此思考程度，请在更多设置中选择可用档位。"; return; }
    const owner = user().id, key = editing, token = editorEpoch;
    const selectedUsages = editorUsages();
    if (!selectedUsages.length && !$("aiKeyAddUsage").querySelector(".probe-only-detection input").checked) { $("aiKeyAddStatus").textContent="请勾选业务用途，或开启仅检测。"; return; }
    const body = {name:$("aiKeyAddName").value.trim(), api_key:$("aiKeyAddSecret").value.trim(),
      base_url:$("aiKeyAddURL").value.trim(), model:$("aiKeyAddModel").value.trim(),
      usages:selectedUsages, balance_protocol:$("aiKeyEditProtocol").value,
      api_protocol:$("aiKeyAPIProtocol").value || "auto",
      json_mode:$("aiKeyEditJSON").checked, vision:$("aiKeyEditVision").checked,
      reasoning_effort:$("aiKeyReasoning").value};
    try {
      const credential = readBillingCredentials("aiKey");
      if (credential) body.balance_credentials = credential;
      if (key && $("aiKeyBalanceClear").checked) body.clear_balance_credentials = true;
    } catch (error) { $("aiKeyAddStatus").textContent=error.message; return; }
    if (editing?.reasoning_legacy && currentCapability().state === "unknown" && body.reasoning_effort === editing.reasoning_effort) delete body.reasoning_effort;
    if (key) body.revision = key.revision;
    else body.provider = $("aiKeyAddProvider").value;
    clearModels(); adding = true; $("btnFetchAIModels").disabled = true; $("btnSaveAIKey").disabled = true; $("btnCancelAIKey").disabled = true;
    $("aiKeyAddSecret").value = ""; $("aiKeyAddStatus").textContent = "正在加密保存…";
    clearBillingInputs("aiKey");
    try {
      await api("/api/admin/ai-keys" + (key ? "/" + encodeURIComponent(key.id) : ""), {method:key ? "PUT" : "POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
      if (user()?.id === owner && user()?.role === "platform_admin" && token === editorEpoch) { $("aiKeyAddDialog").close(); await load(); }
    } catch (err) { if (user()?.id === owner && token === editorEpoch) $("aiKeyAddStatus").textContent = "保存失败：" + err.message; }
    finally { adding = false; $("btnFetchAIModels").disabled = false; $("btnSaveAIKey").disabled = false; $("btnCancelAIKey").disabled = false; }
  });
  function temporaryAddress() {
    const custom = $("aiTemporaryProvider").value === "custom";
    $("aiTemporaryURLField").hidden = !custom;
    $("aiTemporaryURL").disabled = !custom;
    $("aiTemporaryURL").required = custom;
  }
  $("aiTemporaryProvider").addEventListener("change", () => {
    temporaryAddress();
    $("aiTemporaryModel").value = preset($("aiTemporaryProvider").value)?.model || "";
    $("aiTemporaryAPIProtocol").value = preset($("aiTemporaryProvider").value)?.api_protocol || "auto";
    $("aiTemporaryProtocol").value = "auto"; balanceHints();
    $("aiTemporaryResult").replaceChildren();
  });
  for (const id of ["aiTemporaryURL", "aiTemporaryModel", "aiTemporaryProtocol", "aiTemporaryAPIProtocol"]) {
    $(id).addEventListener(id.endsWith("Protocol") ? "change" : "input", () => { $("aiTemporaryResult").replaceChildren(); balanceHints(); });
  }
  $("aiKeyEditProtocol").addEventListener("change", balanceHints);
  $("aiKeyBalanceClear").addEventListener("change", () => { clearBillingInputs("aiKey"); balanceHints(); });
  for (const operation of ["health", "balance"]) {
    const button = $(operation === "health" ? "btnTemporaryHealth" : "btnTemporaryBalance");
    button.addEventListener("click", () => {
      const key = $("aiTemporaryKey").value.trim();
      const cloudBalance = operation === "balance" && billingProtocols.has(temporaryBillingProtocol);
      if (!key && !cloudBalance) { $("aiTemporaryResult").replaceChildren(el("p", "probe-failed", "请先填写临时密钥。")); return; }
      const body = {operation, api_key:key, provider:$("aiTemporaryProvider").value,
        api_protocol:$("aiTemporaryAPIProtocol").value || "auto",
        model:$("aiTemporaryModel").value.trim(), balance_protocol:$("aiTemporaryProtocol").value};
      if (cloudBalance) {
        try {
          const credential=readBillingCredentials("aiTemporary");
          if (!credential) throw new Error("请填写本次余额查询凭证的 ID 和 Secret。");
          body.balance_credentials=credential;
        } catch (error) { $("aiTemporaryResult").replaceChildren(el("p","probe-failed",error.message)); return; }
      }
      if (body.provider === "custom") {
        $("aiTemporaryURL").value = $("aiTemporaryURL").value.trim();
        if (!$("aiTemporaryURL").reportValidity()) return;
        body.base_url = $("aiTemporaryURL").value;
      }
      if (operation === "health" && body.provider !== "configured" && !body.model) {
        $("aiTemporaryResult").replaceChildren(el("p", "probe-failed", "请先填写模型名称。")); return;
      }
      $("aiTemporaryKey").value = ""; clearBillingInputs("aiTemporary"); probe(body, $("aiTemporaryResult"), button);
    });
  }
  return {load, reset};
}
