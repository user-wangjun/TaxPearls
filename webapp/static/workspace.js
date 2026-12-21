"use strict";
const workspace = document.querySelector("#appMain > .wrap");
const navToggle = document.getElementById("navToggle");
const workspaceNav = document.getElementById("nav");
const mobileNavToggle = document.getElementById("mobileNavToggle");
const navBackdrop = document.getElementById("navBackdrop");
const mobileNavQuery = window.matchMedia("(max-width: 760px)");
const drawerBackground = new Map();

const navSelection = workspaceNav.querySelector(".nav-selection");
if (navSelection && typeof ResizeObserver === "function") {
  let selectedButton = null;
  function syncNavSelection() {
    const button = workspaceNav.querySelector(":scope > button[data-panel].active, #universityNav button.active");
    if (button !== selectedButton) {
      if (selectedButton) resize.unobserve(selectedButton);
      selectedButton = button;
      if (button) resize.observe(button);
    }

    const rect = button?.getBoundingClientRect();
    if (!rect?.width || !rect.height) {
      navSelection.hidden = true;
      return;
    }
    const navRect = workspaceNav.getBoundingClientRect();
    // The drawer can scroll independently of the page.
    const top = rect.top - navRect.top - workspaceNav.clientTop + workspaceNav.scrollTop;
    // Desktop rows share the rail's CSS geometry. Only nested and mobile menus
    // need measured horizontal bounds as the drawer changes size.
    const rail = !mobileNavQuery.matches && button.parentElement === workspaceNav;
    navSelection.classList.toggle("rail-selection", rail);
    navSelection.style.left = rail ? "" : `${rect.left - navRect.left - workspaceNav.clientLeft + workspaceNav.scrollLeft}px`;
    navSelection.style.width = rail ? "" : `${rect.width}px`;
    navSelection.style.height = `${rect.height}px`;
    navSelection.style.transform = `translateY(${top}px)`;
    if (navSelection.hidden) navSelection.hidden = false;
  }
  const resize = new ResizeObserver(syncNavSelection);
  for (const node of [workspaceNav, ...workspaceNav.querySelectorAll(".nav-brand, .nav-heading")]) {
    resize.observe(node);
  }
  new MutationObserver(records => {
    if (records.some(record => record.target !== navSelection)) syncNavSelection();
  }).observe(workspaceNav, {subtree:true, childList:true, attributes:true, attributeFilter:["class", "hidden", "style"]});
}

function setNavCollapsed(collapsed) {
  const mobile = mobileNavQuery.matches, open = mobile && !collapsed;
  workspace.classList.toggle("nav-collapsed", collapsed);
  document.body.classList.toggle("mobile-nav-open", open);
  workspaceNav.inert = mobile && collapsed;
  workspaceNav.setAttribute("role", mobile ? "dialog" : "navigation");
  if (open) workspaceNav.setAttribute("aria-modal", "true");
  else workspaceNav.removeAttribute("aria-modal");
  navBackdrop.hidden = !open;
  mobileNavToggle.setAttribute("aria-expanded", String(open));
  navToggle.setAttribute("aria-expanded", String(!collapsed));
  const label = mobile ? "关闭导航菜单" : collapsed ? "展开侧边栏" : "收起侧边栏";
  navToggle.setAttribute("aria-label", label);
  navToggle.title = label;
  if (open) {
    for (const node of [...workspace.children, document.getElementById("appFooter")]) {
      if (!node || node === workspaceNav || node === navBackdrop || drawerBackground.has(node)) continue;
      drawerBackground.set(node, node.inert);
      node.inert = true;
    }
  } else {
    for (const [node, inert] of drawerBackground) node.inert = inert;
    drawerBackground.clear();
  }
}
let desktopNavCollapsed = true;
try {
  const savedNavCollapsed = localStorage.getItem("taxpearls.navCollapsed");
  if (savedNavCollapsed === "true" || savedNavCollapsed === "false") desktopNavCollapsed = savedNavCollapsed === "true";
} catch (_) {}
setNavCollapsed(mobileNavQuery.matches || desktopNavCollapsed);
function closeMobileNav() {
  setNavCollapsed(true);
  mobileNavToggle.focus({preventScroll:true});
}
mobileNavToggle.addEventListener("click", () => {
  setNavCollapsed(false);
  navToggle.focus({preventScroll:true});
});
navBackdrop.addEventListener("click", closeMobileNav);
navToggle.addEventListener("click", () => {
  if (mobileNavQuery.matches) return closeMobileNav();
  const collapsed = !workspace.classList.contains("nav-collapsed");
  desktopNavCollapsed = collapsed;
  setNavCollapsed(collapsed);
  try { localStorage.setItem("taxpearls.navCollapsed", String(collapsed)); } catch (_) {}
});
workspaceNav.addEventListener("click", event => {
  if (mobileNavQuery.matches && event.target.closest("button[data-panel], #universityNav button")) closeMobileNav();
});
document.addEventListener("keydown", event => {
  if (!mobileNavQuery.matches || workspace.classList.contains("nav-collapsed")) return;
  if (event.key === "Escape") { event.preventDefault(); closeMobileNav(); return; }
  if (event.key !== "Tab") return;
  const controls = [...workspaceNav.querySelectorAll('button, a[href], input, select, textarea, [tabindex="0"]')]
    .filter(node => !node.disabled && !node.closest("[inert]") && node.getClientRects().length);
  const first = controls[0], last = controls.at(-1);
  if (!first) return;
  if (!workspaceNav.contains(document.activeElement) || (event.shiftKey ? document.activeElement === first : document.activeElement === last)) {
    event.preventDefault(); (event.shiftKey ? last : first).focus();
  }
});
mobileNavQuery.addEventListener("change", () => {
  const focusInNav = workspaceNav.contains(document.activeElement);
  const focusOnOpener = document.activeElement === mobileNavToggle;
  setNavCollapsed(mobileNavQuery.matches || desktopNavCollapsed);
  if (mobileNavQuery.matches && focusInNav) mobileNavToggle.focus({preventScroll:true});
  else if (!mobileNavQuery.matches && focusOnOpener) navToggle.focus({preventScroll:true});
});
let dashboardData = {records:[],history:[],clients:[]}, knowledgeRules = [], selectedKnowledge = "";
/* ---------- 数字滚动（count-up）----------
   进视口才播；prefers-reduced-motion 时直接落终值。
   缓动 ease-out cubic：开头快、结尾慢停，符合"结果导向"。 */
const REDUCED_MOTION = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
function formatNumber(target,decimals){
  return Number(target).toLocaleString("zh-CN",{minimumFractionDigits:decimals,maximumFractionDigits:decimals});
}
function countUpText(node,target,{decimals=0,duration=380}={}){
  if(!Number.isFinite(target)){node.textContent=String(target);return;}
  const started=performance.now(),ease=t=>1-Math.pow(1-t,3);
  (function tick(now){
    const p=Math.min(((now||performance.now())-started)/duration,1);
    node.textContent=formatNumber(target*ease(p),decimals);
    if(p<1)requestAnimationFrame(tick);
  })();
}
function countUpWhenVisible(watch,node,target,{decimals=0,duration=380,delay=0}={}){
  if(REDUCED_MOTION||!("IntersectionObserver" in window)){
    node.textContent=formatNumber(Number.isFinite(target)?target:0,decimals);return;
  }
  const io=new IntersectionObserver(entries=>{
    if(entries.some(e=>e.isIntersecting)){io.disconnect();setTimeout(()=>countUpText(node,target,{decimals,duration}),delay);}
  },{threshold:.35});
  io.observe(watch);
}
const companyKey = r => r.taxpayer_id || r.company_name;
const metricSpecs = [["营业收入","营业收入"],["营业成本","营业成本"],["净利润","利润表.净利润"],["增值税应纳税额","增值税.应纳税额"]];
const metricOf = (r,key) => r.metrics[key];
const amount = m => m ? Number(m.value).toLocaleString("zh-CN", {minimumFractionDigits:2,maximumFractionDigits:2}) : "未提供";
function option(select,value,label) { const o=el("option",null,label);o.value=value;select.append(o); }
const SEARCHABLE_SELECT_MIN_OPTIONS = 9;
let dismissSelectPicker;

function enhanceSearchableSelect(select) {
  const caption = select.dataset.searchLabel;
  const popup = el("div", "select-picker");
  if (typeof popup.showPopover !== "function") return;

  const labels = Array.from(select.labels, label => [label, label.getAttribute("for")]);
  const wrap = el("span", "searchable-select");
  const toggle = el("button", "dropdown-toggle select-picker-toggle");
  toggle.id = select.id + "PickerToggle";
  toggle.type = "button";
  toggle.hidden = true;
  toggle.setAttribute("aria-haspopup", "listbox");
  toggle.setAttribute("aria-expanded", "false");

  const search = el("input", "select-picker-search");
  search.type = "search";
  search.autocomplete = "off";
  search.placeholder = "搜索" + caption;
  search.setAttribute("aria-label", search.placeholder);
  search.setAttribute("role", "combobox");
  search.setAttribute("aria-autocomplete", "list");
  search.setAttribute("aria-expanded", "false");

  const list = el("div", "select-picker-options");
  list.id = select.id + "PickerOptions";
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", caption);
  const empty = el("p", "select-picker-empty", "没有匹配的选项");
  empty.setAttribute("role", "status");
  for (const control of [toggle, search]) control.setAttribute("aria-controls", list.id);
  popup.setAttribute("popover", "manual");
  popup.append(search, list, empty);

  const viewport = window.visualViewport;
  let watch, active, matches = [];
  const chosen = () => select.selectedOptions[0];
  const getOptions = () => Array.from(select.options).filter(option =>
    !option.hidden && !option.closest("optgroup[hidden]"));
  const normalize = text => text.normalize("NFKC").toLocaleLowerCase().trim();

  function syncLabel() {
    toggle.setAttribute("aria-label", [caption, chosen()?.label].filter(Boolean).join(" "));
  }

  function setActive(row, reveal = false) {
    active?.removeAttribute("data-active");
    active = row;
    if (!row) {
      search.removeAttribute("aria-activedescendant");
      return;
    }
    row.dataset.active = "true";
    search.setAttribute("aria-activedescendant", row.id);
    if (reveal) {
      const bounds = row.getBoundingClientRect(), frame = list.getBoundingClientRect();
      if (bounds.top < frame.top) list.scrollTop += bounds.top - frame.top;
      if (bounds.bottom > frame.bottom) list.scrollTop += bounds.bottom - frame.bottom;
    }
  }

  function renderOptions() {
    const terms = normalize(search.value).split(/\s+/);
    const filtered = getOptions().filter(option => terms.every(term => normalize(option.label).includes(term)));
    const rows = filtered.map(option => {
      const row = el("div", "select-picker-option", option.label);
      row.id = list.id + "-" + option.index;
      row.dataset.index = option.index;
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", String(option.selected));
      if (option.matches(":disabled")) row.setAttribute("aria-disabled", "true");
      return row;
    });
    list.replaceChildren(...rows);
    empty.hidden = !!rows.length;
    matches = rows.filter(row => !row.hasAttribute("aria-disabled"));
    list.scrollTop = 0;
    setActive(matches.find(row => row.getAttribute("aria-selected") === "true") || matches[0]);
    position();
    if (watch) setActive(active, true);
  }

  function close(restoreFocus = false) {
    if (!watch) return;
    watch.abort();
    watch = null;
    dismissSelectPicker = null;
    popup.hidePopover();
    toggle.setAttribute("aria-expanded", "false");
    search.setAttribute("aria-expanded", "false");
    if (restoreFocus) toggle.focus({preventScroll: true});
  }

  function position() {
    if (!watch) return;
    const anchor = toggle.getBoundingClientRect();
    const edge = 12, gap = 6, maxHeight = 248;
    const left = (viewport?.offsetLeft ?? 0) + edge, top = (viewport?.offsetTop ?? 0) + edge;
    const right = left + (viewport?.width ?? innerWidth) - 2 * edge;
    const bottom = top + (viewport?.height ?? innerHeight) - 2 * edge;
    const below = bottom - anchor.bottom - gap, above = anchor.top - top - gap;
    const flip = below < maxHeight && above > below;
    const height = Math.min(maxHeight, flip ? above : below);
    if (toggle.matches(":disabled") || !anchor.width || height < 80 ||
        anchor.bottom <= top - edge || anchor.top >= bottom + edge) {
      close();
      return;
    }
    const width = Math.min(Math.max(anchor.width, 240), right - left);
    popup.style.width = width + "px";
    popup.style.maxHeight = height + "px";
    popup.style.left = Math.max(left, Math.min(anchor.left, right - width)) + "px";
    popup.style.top = (flip ? anchor.top - gap - popup.offsetHeight : anchor.bottom + gap) + "px";
  }

  function open(focusSearch) {
    dismissSelectPicker?.();
    dismissSelectPicker = close;
    watch = new AbortController();
    const {signal} = watch;
    search.value = "";
    popup.showPopover();
    toggle.setAttribute("aria-expanded", "true");
    search.setAttribute("aria-expanded", "true");
    renderOptions();
    if (signal.aborted) return;
    if (focusSearch) search.focus({preventScroll: true});

    const dismissOutside = event => {
      if (!toggle.contains(event.target) && !popup.contains(event.target)) close();
    };
    document.addEventListener("pointerdown", dismissOutside, {capture: true, signal});
    document.addEventListener("focusin", dismissOutside, {signal});
    window.addEventListener("scroll", event => {
      if (!popup.contains(event.target)) position();
    }, {capture: true, signal});
    window.addEventListener("resize", position, {signal});
    viewport?.addEventListener("scroll", position, {signal});
    viewport?.addEventListener("resize", position, {signal});
    const resize = new ResizeObserver(position);
    resize.observe(toggle);
    resize.observe(select.closest("fieldset") || wrap.parentElement);
    requestAnimationFrame(() => { if (!signal.aborted) position(); });
    const intersection = new IntersectionObserver(([entry]) => {
      if (!entry.intersectionRatio) close();
    });
    intersection.observe(toggle);
    signal.addEventListener("abort", () => {
      resize.disconnect();
      intersection.disconnect();
    }, {once: true});
  }

  function commit(row) {
    if (!matches.includes(row)) return;
    const index = Number(row.dataset.index);
    if (select.selectedIndex !== index) {
      select.selectedIndex = index;
      select.dispatchEvent(new Event("input", {bubbles: true}));
      select.dispatchEvent(new Event("change", {bubbles: true}));
    }
    syncLabel();
    close(true);
  }

  function onKey(event) {
    if (event.isComposing) return;
    if (event.key === "Escape" && watch) {
      event.preventDefault();
      event.stopPropagation();
      close(true);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!watch) {
        open(true);
      } else {
        search.focus({preventScroll: true});
        const index = matches.indexOf(active) + (event.key === "ArrowDown" ? 1 : -1);
        setActive(matches[Math.max(0, Math.min(index, matches.length - 1))], true);
      }
    } else if (event.key === "Enter" && event.target === search) {
      event.preventDefault();
      commit(active);
    }
  }

  function sync() {
    const enhanced = !select.hidden && getOptions().length >= SEARCHABLE_SELECT_MIN_OPTIONS;
    if (enhanced && !wrap.isConnected) {
      const focused = document.activeElement === select;
      select.before(wrap);
      wrap.append(select, toggle, popup);
      select.setAttribute("aria-hidden", "true");
      select.tabIndex = -1;
      for (const [label] of labels) label.htmlFor = toggle.id;
      toggle.hidden = false;
      if (focused) toggle.focus({preventScroll: true});
    } else if (!enhanced && wrap.isConnected) {
      const focused = wrap.contains(document.activeElement);
      close();
      wrap.replaceWith(select);
      select.removeAttribute("aria-hidden");
      select.removeAttribute("tabindex");
      for (const [label, original] of labels) {
        if (original === null) label.removeAttribute("for");
        else label.htmlFor = original;
      }
      if (focused) select.focus({preventScroll: true});
    }
    toggle.disabled = select.disabled;
    syncLabel();
    if (watch) {
      if (toggle.disabled) close();
      else renderOptions();
    }
  }

  toggle.addEventListener("focus", syncLabel);
  toggle.addEventListener("click", event => {
    if (watch) close(true);
    else open(event.pointerType !== "touch");
  });
  toggle.addEventListener("keydown", onKey);
  search.addEventListener("keydown", onKey);
  search.addEventListener("input", renderOptions);
  list.addEventListener("mousedown", event => {
    if (event.target.closest(".select-picker-option")) event.preventDefault();
  });
  list.addEventListener("click", event => commit(event.target.closest(".select-picker-option")));
  select.addEventListener("change", syncLabel);
  select.addEventListener("task-selection", syncLabel);
  new MutationObserver(sync).observe(select, {subtree: true, childList: true, characterData: true,
    attributeFilter: ["disabled", "hidden", "label", "selected", "value"]});
  sync();
}

document.querySelectorAll("select[data-search-label]").forEach(enhanceSearchableSelect);

function action(label,fn) { const b=el("button","btn re",label);b.addEventListener("click",fn);return b; }
let dashboardAuditRequest = 0;
async function openAudit(id, entry = {}) {
  const request = ++dashboardAuditRequest, navigation = panelLoadRequest, dashboard = dashboardRequest;
  const owner = currentUser?.id;
  const current = () => request === dashboardAuditRequest && navigation === panelLoadRequest
    && dashboard === dashboardRequest && currentUser?.id === owner;
  try {
    const [result] = await Promise.all([
      api("/api/audits/" + encodeURIComponent(id)),
      prepareWorkspacePanel("auditPanel")
    ]);
    if (current()) renderResult(result, entry);
  } catch (error) {
    if (current()) showError(error.message);
  }
}
function startClientUpload(){
  const client=dashboardData.clients.find(c=>c.taxpayer_id===$("dashboardCompany").value);
  selectedClientId=client?.id||"";switchPanel("uploadPanel");
}
$("dashboardUpload").addEventListener("click",()=>isCampusUser()?switchPanel("examPanel"):startClientUpload());
let dashboardRequest = 0;
// Vuelendar is mounted only inside this filter; the existing range API is unchanged.
function setupDashboardRange(){
  const rangeTrigger=$("dashboardDateRange"),calendar=$("dashboardRangeCalendar");
  let picker;
  function updateRangeDisplay(){
    const start=$("dashboardStart").value,end=$("dashboardEnd").value;
    $("dashboardDateRangeText").textContent=start&&end?`${start} 至 ${end}`:"全部期间";
  }
  function closeCalendar(focus=false){
    picker?.close?.();
    calendar.hidden=true;rangeTrigger.setAttribute("aria-expanded","false");
    if(focus)rangeTrigger.focus?.();
  }
  function complete(start,end){
    $("dashboardStart").value=start;$("dashboardEnd").value=end;
    updateRangeDisplay();
    $("dashboardCalendarHint").textContent=start?`已选 ${start} 至 ${end}，可继续调整`:"先选择开始日期，再选择结束日期";
    if (start && mobileNavQuery.matches) closeCalendar(true);
    void loadDashboard();
  }
  rangeTrigger.onclick=()=>{
    if(!calendar.hidden){closeCalendar();return;}
    const start=$("dashboardStart").value,end=$("dashboardEnd").value;
    $("dashboardCalendarHint").textContent="先选择开始日期，再选择结束日期";
    calendar.hidden=false;rangeTrigger.setAttribute("aria-expanded","true");
    picker ||= TaxPearlsLendar.mount($("dashboardLendarMount"),{onComplete:complete,
      onDraft:value=>{$("dashboardCalendarHint").textContent=`已选 ${value}，请选择结束日期`;}});
    picker.open(start,end,rangeTrigger);
  };
  $("dashboardCalendarCancel").onclick=()=>closeCalendar(true);
  $("dashboardCalendarClear").onclick=()=>{complete("","");picker?.open("","",rangeTrigger);};
  calendar.addEventListener("keydown",event=>{if(event.key==="Escape"){event.preventDefault();closeCalendar(true);}});
  document.addEventListener?.("pointerdown",event=>{if(!calendar.hidden&&!$("dashboardDateRangeField").contains(event.target))closeCalendar();});
  updateRangeDisplay();
}
setupDashboardRange();
async function loadDashboard(append = false) {
  if(isCampusUser())return loadCampusDashboard();
  const ticket = ++dashboardRequest, userId = currentUser.id;
  const body=$("dashboardBody");
  if (!append) body.replaceChildren(el("div","empty panel-loading dashboard-loading","正在读取企业业务数据……"));
  try {
    const company = $("dashboardCompany").value;
    const page = append ? dashboardData.page + 1 : 1;
    const query=new URLSearchParams({page});
    if(company)query.set("company",company);
    if($("dashboardStart").value&&$("dashboardEnd").value){query.set("start_date",$("dashboardStart").value);query.set("end_date",$("dashboardEnd").value);}
    const data = await api("/api/dashboard?"+query);
    if (ticket !== dashboardRequest || currentUser?.id !== userId) return;
    dashboardData = {...data, records:append ? [...dashboardData.records, ...data.records] : data.records};
    const select=$("dashboardCompany");select.textContent="";
    for (const item of data.companies) option(select,item.key,item.name);
    select.value=data.company;
    if (!data.companies.length) option(select,"","暂无企业数据");
    renderDashboard();
  } catch(e){if(ticket===dashboardRequest)body.replaceChildren(el("div","empty","数据加载失败："+e.message),action("重新加载",()=>loadDashboard()));}
}

$("dashboardCompany").addEventListener("change",()=>loadDashboard());
function section(title){const s=el("div","sheet");s.append(el("h2",null,title));return s;}
function renderDashboard(){
  const box=$("dashboardBody");box.textContent="";
  if(dashboardData.has_more) box.append(action("加载更早期间（已载入 "+dashboardData.records.length+" / "+dashboardData.total_periods+"）",()=>loadDashboard(true)));
  if(dashboardData.history_truncated) box.append(el("p","muted","最近审计显示最新 100 次；完整记录可在报告归档中检索。"));
  const rows=dashboardData.records.filter(r=>companyKey(r)===$("dashboardCompany").value);
  const r=rows[0];
  $("dashboardUpdated").textContent=r?"指标与风险："+r.period+" · 最近更新 "+r.audited_at:
    $("dashboardStart").value?"所选区间暂无检测记录，可调整或清空日期。":"暂无检测记录，请上传材料并完成检测。";
  if (!r) {
    const filtered = Boolean($("dashboardStart").value);
    const empty = el("div", "dashboard-empty");
    empty.append(
      el("h2", null, filtered ? "所选区间暂无检测记录" : "暂无检测记录"),
      el("p", "muted", filtered ? "清空筛选可查看其他期间。" : "上传材料并完成检测后，这里会显示经营指标和风险分布。"),
      filtered ? action("清空日期筛选", () => $("dashboardCalendarClear").click()) : action("上传材料", startClientUpload)
    );
    box.append(empty);
  }
  const kpis=el("div","kpi-grid");
  let amountLength = 0;
  metricSpecs.forEach(([label,key],i)=>{
    const m=r?metricOf(r,key):null,c=el("div","kpi");c.append(el("p","muted",label));
    const v=el("div","value");
    if(m){
      const num=el("span",null,"0");num.style.fontVariantNumeric="tabular-nums";
      amountLength = Math.max(amountLength, formatNumber(Number(m.value), 2).length);
      v.append(num,el("span","unit","元"));
      countUpWhenVisible(v,num,Number(m.value),{decimals:2,delay:i*30});
    } else v.textContent=r?amount(m):"暂无数据";
    c.append(v);kpis.append(c);
  });
  // Size the whole row from the longest final amount, independently of the count-up animation.
  if (amountLength) kpis.style.setProperty("--value-length", String(amountLength));
  box.append(kpis);
  const grid=el("div","dash-grid"),trend=section("经营数据趋势"),risk=section("风险预警及分布");
  trend.append(el("p","muted","按业务所属期间展示 · 每期采用最新审计数据"));
  if(r)renderTrend(trend,rows);
  else trend.append(emptyChart("暂无经营统计数据","完成检测后展示经营数据趋势"));
  renderRiskDistribution(risk,r);
  grid.append(trend,risk);box.append(grid);
  const recent=section("最近审计"),history=dashboardData.history.filter(a=>companyKey(a)===$("dashboardCompany").value);
  for(const row of history.slice(0,6)){const item=el("div","data-item"),txt=el("div");txt.append(el("div",null,row.company_name+" · "+row.period),el("p","muted",row.audited_at+" · 命中 "+row.summary.hit+" 项"));item.append(txt,action("查看报告",()=>openAudit(row.id)));recent.append(item);}
  if(!history.length){recent.append(el("p","empty","当前企业及区间暂无检测记录。"));recent.append($("dashboardStart").value?action("清空日期查看全部",()=>$("dashboardCalendarClear").click()):action("上传材料并检测",startClientUpload));}
  box.append(recent);
  box.append(el("p","source-note","仅展示完整落在所选区间内的审计期间；指标与风险采用区间内最近一次审计，同一期间仅取最新版本。历史版本仍保留在历史档案中。"));
}
const riskLevels = [
  ["high", "高风险", "#df6267"],
  ["medium", "中风险", "#e6a447"],
  ["low", "低风险", "#5789e8"]
];
function renderRiskDistribution(box, record) {
  box.classList.add("risk-chart-panel");
  const hits = (record?.risks || []).filter(finding => finding.status === "hit");
  const groups = riskLevels.map(([key, label, color]) => ({
    key, label, color, count: hits.filter(finding => finding.severity === key).length
  }));
  const layout = el("div", "risk-distribution"), chart = el("div", "risk-donut");
  const legend = el("div", "risk-levels");
  const total = hits.length;
  const svg = svgNode("svg", {viewBox:"0 0 180 180", role:"img",
    "aria-label": record ? "风险分布，共 " + total + " 项命中" : "暂无风险统计"});
  const ring = {cx:90, cy:90, r:66, fill:"none", "stroke-width":36};
  svg.append(svgNode("circle", {...ring, class:"risk-ring-track"}));

  const shares = groups.filter(group => group.count).map(group => group.count / total * 100);
  const gap = shares.length > 1 ? Math.min(.55, Math.min(...shares) * .12) : 0;
  let offset = 0;
  for (const group of groups) {
    if (!group.count) continue;
    const share = group.count / total * 100, visibleShare = share - gap;
    const dash = visibleShare + " " + (100 - visibleShare);
    const segment = svgNode("circle", {...ring, stroke:group.color, pathLength:100,
      "stroke-dasharray":dash, "stroke-dashoffset":-(offset + gap / 2), transform:"rotate(-90 90 90)"});
    if (!REDUCED_MOTION) {
      segment.style.strokeDasharray = "0 100";
      segment.style.transition = "stroke-dasharray .8s cubic-bezier(.22,1,.36,1)";
      requestAnimationFrame(() => requestAnimationFrame(() => { segment.style.strokeDasharray = dash; }));
    }
    svg.append(segment);
    offset += share;
  }
  svg.append(svgNode("text", {x:90,y:88,"text-anchor":"middle",class:"risk-total"}, record ? String(total) : "—"),
    svgNode("text", {x:90,y:112,"text-anchor":"middle",class:"risk-center-label"}, record ? "命中事项" : "暂无统计"));
  chart.append(svg);
  layout.append(chart, legend);
  box.append(layout);

  const actions = el("div", "risk-overview-actions");
  const detailButton = (label, filters = {}) =>
    action(label, () => openAudit(record.id, {...filters, record}));
  for (const {key, label, color, count} of groups) {
    const row = count ? detailButton("", {status:"hit", severity:key}) : el("div");
    row.classList.add("risk-level");
    const name = el("span", "risk-label", label);
    name.style.setProperty("--risk-color", color);
    row.append(name, el("strong", null, record ? count + " 项" : "—"));
    if (count) {
      const arrow = el("span", "risk-level-arrow", "›");
      arrow.setAttribute("aria-hidden", "true");
      row.append(arrow);
    }
    legend.append(row);
  }

  if (record?.risks.length) actions.append(detailButton("查看审计详情"));
  if (record?.alerts && hits.length) {
    const pending = record.alerts.pending_count;
    actions.append(detailButton(pending ? pending + " 项待核查" : "查看核查记录",
      {status:"hit", review:pending ? "pending" : "done"}));
  }
  const skipped = (record?.risks || []).filter(finding => finding.status === "skipped").length;
  if (skipped) actions.append(detailButton(skipped + " 项未执行", {status:"skipped"}));
  if (record?.alerts?.rule_updates?.length) {
    actions.append(detailButton("查看规则更新", {showRuleUpdates:true}));
  }
  if (actions.childElementCount) box.append(actions);
  const note = !record ? "完成检测后展示风险分布。" : !record.risks.length
    ? "本次检查没有命中或未执行事项。" : "";
  if (note) box.append(el("p", "source-note", note));
}

function svgNode(tag,attrs,text){const n=document.createElementNS("http://www.w3.org/2000/svg",tag);for(const [k,v]of Object.entries(attrs))n.setAttribute(k,v);if(text!==undefined)n.textContent=text;return n;}
// Only connect comparable, explicitly recognized period granularities.
function periodInfo(value){
  const range=value.match(/^(\d{4})-(\d{2})-(\d{2})\s*(?:至|~|—)\s*(\d{4})-(\d{2})-(\d{2})$/);
  if(range){
    const [,ys,ms,ds,ye,me,de]=range.map(Number),months=(ye-ys)*12+me-ms+1;
    const full=ds===1&&ms>=1&&ms<=12&&me>=1&&me<=12&&de===new Date(Date.UTC(ye,me,0)).getUTCDate();
    if(full&&months===1)return{group:"month",order:ys*12+ms};
    if(full&&months===3&&[1,4,7,10].includes(ms))return{group:"quarter",order:ys*4+Math.ceil(ms/3)};
    if(full&&months===6&&[1,7].includes(ms))return{group:"half",order:ys*2+Math.ceil(ms/6)};
    if(full&&months===12&&ms===1)return{group:"year",order:ys};
    return null;
  }
  let m=value.match(/^(\d{4})[-年/.](\d{1,2})月?$/);if(m&&+m[2]>=1&&+m[2]<=12)return {group:"month",order:+m[1]*12+ +m[2]};
  m=value.match(/^(\d{4})[- ]?Q([1-4])$/i);if(m)return{group:"quarter",order:+m[1]*4+ +m[2]};
  m=value.match(/^(\d{4})[- ]?H([12])$/i);if(m)return{group:"half",order:+m[1]*2+ +m[2]};
  m=value.match(/^(\d{4})年?$/);return m?{group:"year",order:+m[1]}:null;
}
function emptyChart(title,sub){
  /* 空状态占位图：与真实图表同尺寸同网格，明示"这里是空的"。 */
  const svg=svgNode("svg",{viewBox:"0 0 620 240",class:"chart",role:"img","aria-label":title});
  for(let i=0;i<4;i++)svg.append(svgNode("line",{x1:65,y1:30+i*53.3,x2:590,y2:30+i*53.3,stroke:"#edf0f6"}));
  svg.append(svgNode("text",{x:327,y:112,"text-anchor":"middle",class:"chart-empty-title"},title));
  svg.append(svgNode("text",{x:327,y:138,"text-anchor":"middle",class:"chart-empty-sub"},sub));
  return svg;
}
function renderTrend(box,rows){
  const selected=rows.length?periodInfo(rows[0].period):null;
  const data=selected?rows.filter(r=>periodInfo(r.period)?.group===selected.group).sort((a,b)=>periodInfo(a.period).order-periodInfo(b.period).order).slice(-8):[];
  if(data.length<2){box.append(emptyChart("暂无可比较的跨期数据","同一企业至少两个相同粒度的明确期间，才能连线比较"));return;}
  const svg=svgNode("svg",{viewBox:"0 0 620 240",class:"chart",role:"img","aria-label":"营业收入与营业成本趋势，单位元"});
  const values=data.flatMap(r=>["营业收入","营业成本"].map(k=>metricOf(r,k)).filter(Boolean).map(m=>Number(m.value)));
  if(!values.length){box.append(emptyChart("所选期间没有收入或成本数据","上传含利润表的材料后，这里会展示趋势折线图"));return;}
  const low=Math.min(0,...values),high=Math.max(1,...values),x=i=>65+i*520/(data.length-1),y=v=>190-(v-low)/(high-low)*160;
  const defs=svgNode("defs",{}),areaLayer=svgNode("g",{class:"trend-areas","aria-hidden":"true","pointer-events":"none"});
  svg.append(defs,areaLayer);
  for(let i=0;i<4;i++){const v=low+(high-low)*i/3,yy=y(v);svg.append(svgNode("line",{x1:65,y1:yy,x2:590,y2:yy,stroke:"#edf0f6"}),svgNode("text",{x:57,y:yy+4,"text-anchor":"end",class:"chart-label"},(v/10000).toFixed(1)+"万"));}
  /* 折线生长动画 + 悬停浮卡：线段 dashoffset 扫描展开、数据点沿线点亮；悬停出浮卡 + 竖向参考线。 */
  const SWEEP=800;
  box.classList.add("trend-chart-panel");
  const tooltip=el("div","risk-hover-card");tooltip.hidden=true;
  const guide=svgNode("line",{y1:22,y2:196,stroke:"#b9c7dd","stroke-dasharray":"3 4",class:"trend-guide"});
  svg.append(guide);
  function placeTrendTip(event,target){
    const bounds=box.getBoundingClientRect(),anchor=target.getBoundingClientRect();
    const px=event&&Number.isFinite(event.clientX)?event.clientX:anchor.left+anchor.width/2;
    const py=event&&Number.isFinite(event.clientY)?event.clientY:anchor.top+anchor.height/2;
    const w=tooltip.offsetWidth,h=tooltip.offsetHeight;
    tooltip.style.left=Math.max(8,Math.min(px-bounds.left+16,bounds.width-w-8))+"px";
    tooltip.style.top=Math.max(8,(py+h+16>innerHeight?py-bounds.top-h-12:py-bounds.top+16))+"px";
  }
  function bindTrendDot(hit,dot,p){
    const show=e=>{
      tooltip.replaceChildren();
      const heading=el("div","risk-hover-heading"),name=el("strong","risk-label",p.key);
      name.style.setProperty("--risk-color",p.color);
      heading.append(name,el("span",null,p.periodLabel));
      tooltip.append(heading,el("p","trend-hover-value",p.valueText));
      tooltip.hidden=false;
      guide.setAttribute("x1",p.x);guide.setAttribute("x2",p.x);
      dot.classList.add("is-active");guide.classList.add("is-active");
      placeTrendTip(e,hit);
    };
    const hide=()=>{tooltip.hidden=true;dot.classList.remove("is-active");guide.classList.remove("is-active");};
    hit.addEventListener("pointerenter",show);
    hit.addEventListener("pointermove",e=>{if(!tooltip.hidden)placeTrendTip(e,hit);});
    hit.addEventListener("pointerleave",hide);
    hit.addEventListener("focus",()=>show(null));
    hit.addEventListener("blur",hide);
  }
  for(const [key,color]of [["营业收入","#2865e8"],["营业成本","#6bbda9"]]){
    const pts=data.map((r,i)=>{const m=metricOf(r,key);return m?{x:x(i),y:y(Number(m.value)),i,periodLabel:r.period,valueText:amount(m)+" 元"}:null;});
    const areaId=key==="营业收入"?"dashboardTrendIncomeArea":"dashboardTrendCostArea",zeroY=y(0);
    const ys=pts.filter(Boolean).map(p=>p.y),gradientTop=Math.min(zeroY,...ys),gradientBottom=Math.max(gradientTop+1,zeroY,...ys);
    const gradient=svgNode("linearGradient",{id:areaId,gradientUnits:"userSpaceOnUse",x1:0,y1:gradientTop,x2:0,y2:gradientBottom});
    gradient.append(svgNode("stop",{offset:"0%","stop-color":color,class:"trend-area-start"}),svgNode("stop",{offset:"100%","stop-color":color,"stop-opacity":0}));
    const clipId=areaId+"Reveal",clip=svgNode("clipPath",{id:clipId,clipPathUnits:"userSpaceOnUse"});
    const reveal=svgNode("rect",{x:65,y:22,width:REDUCED_MOTION?520:0,height:174});clip.append(reveal);defs.append(gradient,clip);
    const areas=svgNode("g",{"clip-path":"url(#"+clipId+")"});areaLayer.append(areas);
    /* Each contiguous run closes to zero; missing metrics never receive a fill bridge. */
    let contiguous=[];
    const finishArea=()=>{
      if(contiguous.length>1){
        const first=contiguous[0],last=contiguous[contiguous.length-1];
        const d="M "+first.x+" "+zeroY+contiguous.map(p=>" L "+p.x+" "+p.y).join("")+" L "+last.x+" "+zeroY+" Z";
        areas.append(svgNode("path",{d,fill:"url(#"+areaId+")"}));
      }
      contiguous=[];
    };
    for(const p of pts){if(p)contiguous.push(p);else finishArea();}finishArea();
    if(!REDUCED_MOTION){reveal.style.transition="width "+SWEEP+"ms linear";requestAnimationFrame(()=>requestAnimationFrame(()=>{reveal.style.width="520px";}));}
    const segs=[];
    for(let j=0;j<pts.length-1;j++)if(pts[j]&&pts[j+1])segs.push([pts[j],pts[j+1]]);
    const spacing=segs.length?SWEEP/segs.length:0,dur=Math.round(spacing+150);
    segs.forEach((seg,k)=>{
      const line=svgNode("line",{x1:seg[0].x,y1:seg[0].y,x2:seg[1].x,y2:seg[1].y,stroke:color,"stroke-width":3,"stroke-linecap":"round"});
      svg.append(line);
      if(!REDUCED_MOTION){
        const len=Math.hypot(seg[1].x-seg[0].x,seg[1].y-seg[0].y);
        line.style.strokeDasharray=len+" "+len;line.style.strokeDashoffset=len;
        line.style.transition="stroke-dashoffset "+dur+"ms linear "+Math.round(k*spacing)+"ms";
        requestAnimationFrame(()=>requestAnimationFrame(()=>{line.style.strokeDashoffset="0";}));
      }
    });
    for(const p of pts){
      if(!p)continue;
      const dot=svgNode("circle",{cx:p.x,cy:p.y,r:5,fill:color,class:"trend-dot"});
      svg.append(dot);
      const hit=svgNode("circle",{cx:p.x,cy:p.y,r:14,tabindex:0,class:"trend-hit","aria-label":p.periodLabel+" "+key+"："+p.valueText});
      bindTrendDot(hit,dot,{x:p.x,key,color,periodLabel:p.periodLabel,valueText:p.valueText});
      svg.append(hit);
      if(!REDUCED_MOTION){
        dot.style.opacity="0";
        dot.style.transition="opacity .25s ease "+Math.round(p.i/(data.length-1)*SWEEP+180)+"ms";
        requestAnimationFrame(()=>requestAnimationFrame(()=>{dot.style.opacity="1";}));
        dot.addEventListener("transitionend",()=>{dot.style.opacity="";dot.style.transition="";},{once:true});
      }
    }
  }
  data.forEach((r,i)=>{const p=periodInfo(r.period),labels={month:()=>Math.floor((p.order-1)/12)+"-"+String((p.order-1)%12+1).padStart(2,"0"),quarter:()=>Math.floor((p.order-1)/4)+"Q"+((p.order-1)%4+1),half:()=>Math.floor((p.order-1)/2)+"H"+((p.order-1)%2+1),year:()=>String(p.order)};svg.append(svgNode("text",{x:x(i),y:224,"text-anchor":"middle",class:"chart-label"},labels[p.group]()));});
  const legend=el("div","legend");for(const [text,color]of [["营业收入","#2865e8"],["营业成本","#6bbda9"]]){const n=el("span",null,text);n.style.setProperty("--color",color);legend.append(n);}box.append(svg,legend,el("p","source-note","缺失指标不连线；仅比较相同期间粒度，最多展示最近 8 期。"),tooltip);
}
