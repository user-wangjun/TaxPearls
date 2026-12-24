"use strict";
function createRetrievalChecks({api,el,$,user,active}) {
  const base="/api/platform/retrieval-checks",root=$("retrievalChecksAdmin");
  let epoch=0,timer=null,snapshot=null,busy=false,dirty=false,scheduleRevision=null;
  const labels={queued:"排队中",running:"检测中",passed:"通过",failed:"未通过",error:"执行失败",interrupted:"已中断"};
  const names={K01:"按规则关系找条款",K02:"关键词检索",K03:"换一种说法检索",K04:"保留例外",K05:"政策局部修订",K06:"历史期间适用",K07:"排除已过期政策",K08:"地区适用范围",K09:"未核实来源",K10:"多路检索去重",K11:"缺数据不影响无关项目",K12:"长原文和例外完整性",K13:"跨材料统计口径"};
  const date=value=>value?new Date(value).toLocaleString("zh-CN",{hour12:false}):"—";
  const duration=row=>Number.isFinite(row?.duration_ms)?` · 用时 ${(row.duration_ms/1000).toFixed(2)} 秒`:"";
  const valid=(ticket,owner)=>ticket===epoch&&owner===user()?.id&&user()?.role==="platform_admin"&&active();
  function reset(){clearProgress();epoch++;clearTimeout(timer);timer=null;snapshot=null;busy=dirty=false;root.hidden=true;for(const id of ["retrievalCheckStatus","retrievalCheckVersion","retrievalSummary","ocrSummary","ocrVersion"])$(id).textContent="";$("retrievalCheckHistory").replaceChildren();$("retrievalCheckResults").replaceChildren();}
  function clearProgress(){
    $("retrievalCheckStatus").className="";
    for(const id of ["retrieval","ocr"]){
      $(id+"Progress").value=0;
      $(id+"Card").className="";
    }
  }
  function button(text,action){const node=el("button","btn re",text);node.type="button";node.onclick=action;return node;}
  const ocrNames={O01:"发票票号、日期与价税合计",O02:"申报表栏次与本月金额",O03:"余额表科目与借贷金额",O04:"本地识别超时保护"};
  function counts(group){
    return group?.case_count ? `通过 ${group.passed_count}/${group.case_count} 项` : "无结果";
  }
  function renderGroup(target, title, group, error, isOcr){
    const box=el("details",""), summary=el("summary","",title+" · "+counts(group));
    box.open=!!error||!group?.gate_passed;
    box.append(summary);
    if(error)box.append(el("p","material-note",error));
    if(group?.case_count){
      if(isOcr){
        box.append(el("p","muted","合成扫描件须保留金额引文、原页位置和人工核对要求。"));
      }else{
        const m=group.metrics||{};
        const percentages=[["应找条款召回率",m.recall],["相关条款准确率",m.precision],["例外覆盖率",m.exception_coverage],["来源可追溯率",m.source_traceability]];
        box.append(el("p","muted",percentages.map(([name,v])=>name+" "+(typeof v==="number"?(v*100).toFixed(1)+"%":"—")).join(" · ")));
      }
      for(const item of group.cases||[]){
        const label=(isOcr?ocrNames:names)[item.id]||"检查案例";
        const detail=el("details","retrieval-check-case");
        detail.append(el("summary","",`${item.passed?"通过":"未通过"} · ${item.id} ${label}`));
        if(!isOcr){
          detail.append(el("p","muted",`预期条款：${item.expected?.join("、")||"不应形成适用依据"}`),el("p","muted",`实际条款：${item.actual?.join("、")||"无"}`));
        }else if(item.passed){
          detail.append(el("p","muted",item.id==="O04"?"超时后已停止本地识别，未返回候选。":"关键字段与预期一致，候选保留原页证据，仍需人工核对。"));
        }
        for(const failure of item.failures||[])detail.append(el("p","material-note",failure));
        box.append(detail);
      }
    }
    target.append(box);
  }
  function resultLabel(row){
    return (row.legacy?"旧版仅检索 · ":"")+(labels[row.status]||row.status);
  }
  function renderReport(value){
    const target=$("retrievalCheckResults");target.replaceChildren();
    const report=value.report;
    target.append(el("h3","","检测详情 · "+resultLabel(value)),el("p","muted",`完成时间：${date(value.finished_at)}${duration(value)} · 检索版本 ${value.source_version?.slice(0,12)||"—"} · OCR 版本 ${report?.ocr?.version?.slice(0,12)||"—"}`));
    if(value.error&&value.error!==report?.retrieval_error&&value.error!==report?.ocr?.error)target.append(el("p","material-note",value.error));
    if(!report||!Object.keys(report).length)return;
    renderGroup(target,"知识检索检查",report,report.retrieval_error,false);
    renderGroup(target,"材料解析/OCR检查",report.ocr,report.ocr?.error||(!report.ocr?"旧版报告未检查 OCR，请重新检测。":""),true);
    target.append(el("p","muted","以上仅为合成案例结果，真实企业材料和政策仍需核对。"));
  }
  async function details(id){
    const ticket=epoch,owner=user()?.id;
    try{const row=await api(base+"/"+encodeURIComponent(id));if(valid(ticket,owner))renderReport(row);}
    catch(error){if(valid(ticket,owner))$("retrievalCheckStatus").textContent="检测详情读取失败："+error.message;}
  }
  const suites=[["retrieval",names],["ocr",ocrNames]];
  const totalCases=suites.reduce((sum,[,cases])=>sum+Object.keys(cases).length,0);
  function renderProgress(row){
    const progress=row.progress||{}, queued=row.status==="queued";
    let completed=0;
    for(const [id,tests] of suites){
      const keys=Object.keys(tests),done=keys.filter(key=>typeof progress[key]==="boolean");
      const failed=done.filter(key=>!progress[key]).length;
      const next=keys[done.length];
      completed+=done.length;
      const state=queued?"排队中":!next?"已完成":!done.length?"正在准备模型和首项检查":`下一项 ${next} ${tests[next]}`;
      $(id+"Card").className=failed?"is-failed":!next?"is-passed":"";
      $(id+"Summary").textContent=`${done.length}/${keys.length} · ${state}${failed?" · "+failed+" 项未通过":""}`;
      $(id+"Progress").value=done.length;
    }
    $("retrievalCheckStatus").className="";
    $("retrievalCheckStatus").textContent=queued?"已排队，等待开始检查…":completed===totalCases?
      `已完成 ${completed}/${totalCases} 项，正在核对版本…`:`检测中 · 已完成 ${completed}/${totalCases} 项`;
    $("retrievalCheckRun").disabled=true;
    $("retrievalCheckRun").textContent=queued?"已排队":"检测中…";
    $("retrievalCheckResults").hidden=true;
  }
  function render(data){
    snapshot=data;root.hidden=false;
    const gate=data.gate, latest=data.history.find(row=>row.id===gate.run_id);
    if(data.active){
      renderProgress(data.active);
    }else{
      $("retrievalCheckRun").textContent="立即重新检测";
      $("retrievalCheckResults").hidden=false;
      $("retrievalCheckStatus").className=gate.passed?"is-passed":latest?"is-failed":"";
      $("retrievalCheckStatus").textContent=gate.passed?`平台已就绪 · ${totalCases}/${totalCases} 项通过${duration(latest)}`:
        "平台未就绪。"+(!gate.retrieval||["error","interrupted"].includes(gate.code)?gate.reason||"":"");
      for(const [id,part,passed,total] of [["retrieval",gate.retrieval,latest?.passed_count,latest?.case_count],["ocr",gate.ocr,latest?.ocr_passed_count,latest?.ocr_count]]){
        $(id+"Summary").textContent=part?.passed&&total?`通过 ${passed}/${total} 项`:part?.reason||"尚未检测";
        $(id+"Card").className=part?.passed?"is-passed":part?"is-failed":"";
        $(id+"Progress").value=part?.passed?passed:0;
      }
    }
    $("retrievalCheckVersion").textContent=`${data.model||"检索模型未就绪"} · ${data.current_version?.slice(0,12)||"文件不完整"}`;
    $("ocrVersion").textContent=data.ocr_version?"自训练金额识别模型：TaxPearls OCR V5.2":"请检查本地 OCR 环境或样本";
    $("retrievalCheckRun").disabled=busy||!!data.active;
    $("retrievalCheckSave").disabled=busy;
    if(!dirty){scheduleRevision=data.schedule.revision;$("retrievalCheckEnabled").checked=data.schedule.enabled;$("retrievalCheckHours").value=String(data.schedule.interval_hours);}
    $("retrievalCheckNext").textContent=data.schedule.enabled?`下次定时检测：${date(data.schedule.next_due)}`:"定时检测未开启。";
    const history=$("retrievalCheckHistory");history.replaceChildren();
    for(const row of data.history){
      const line=el("div","data-item"),text=el("div");text.append(el("p","",`${resultLabel(row)} · ${row.trigger==="manual"?"手动":"定时"} · ${date(row.created_at)}${duration(row)}`),el("p","muted",`检索 ${row.case_count?row.passed_count+"/"+row.case_count:"—"} · OCR ${row.ocr_count?row.ocr_passed_count+"/"+row.ocr_count:"—"}`));
      if(row.error)text.append(el("p","material-note",row.error));
      line.append(text);if(!data.active)line.append(button("查看结果",()=>details(row.id)));history.append(line);
    }
    if(!data.history.length)history.append(el("p","muted","还没有后台检测记录，点击「立即重新检测」生成当前版本的报告。"));
  }
  // During a run fetch just its small progress record, never reload models or history on each tick.
  async function follow(id,ticket,owner){
    if(!valid(ticket,owner)||busy)return;
    try{
      const row=await api(base+"/"+encodeURIComponent(id));
      if(!valid(ticket,owner)||busy)return;
      if(!["queued","running"].includes(row.status))return load(api,row);
      renderProgress(row);
      timer=setTimeout(()=>follow(id,ticket,owner),200);
    }catch(error){
      if(!valid(ticket,owner)||busy)return;
      $("retrievalCheckStatus").textContent="暂时无法获取进度，正在重试…";
      timer=setTimeout(()=>load(),1000);
    }
  }
  async function load(read=api,finished=null){
    if(busy)return;
    clearTimeout(timer);
    if(user()?.role!=="platform_admin"||!active()){reset();return;}
    const ticket=++epoch,owner=user().id;root.hidden=false;
    try{
      const data=await read(base);if(!valid(ticket,owner))return;
      const previous=snapshot?.history?.find(row=>!["queued","running"].includes(row.status))?.id;
      render(data);
      const latest=data.history.find(row=>!["queued","running"].includes(row.status));
      if(data.active){
        timer=setTimeout(()=>follow(data.active.id,ticket,owner),200);
        return;
      }
      if(latest&&latest.id===finished?.id)renderReport(finished);
      else if(latest&&latest.id!==previous)await details(latest.id);
      if(valid(ticket,owner)&&!busy)timer=setTimeout(load,30000);
    }catch(error){if(valid(ticket,owner))$("retrievalCheckStatus").textContent="检测状态读取失败："+error.message;}
  }
  async function mutate(path,options){
    if(busy||user()?.role!=="platform_admin"||!active())return;
    const ticket=++epoch,owner=user().id;busy=true;clearTimeout(timer);
    $("retrievalCheckRun").disabled=$("retrievalCheckSave").disabled=true;
    try{
      const result=await api(path,options);if(!valid(ticket,owner))return;
      busy=false;
      if(options.method==="POST"&&result.id){
        renderProgress(result);
        $("retrievalCheckSave").disabled=false;
        return follow(result.id,ticket,owner);
      }
      dirty=false;await load();
    }
    catch(error){if(valid(ticket,owner)){$("retrievalCheckStatus").textContent=error.message;busy=false;$("retrievalCheckRun").disabled=!!snapshot?.active;$("retrievalCheckSave").disabled=false;}}
  }
  $("retrievalCheckRun").onclick=()=>mutate(base,{method:"POST"});
  $("retrievalCheckRefresh").onclick=()=>{dirty=false;return load();};
  $("retrievalCheckEnabled").onchange=$("retrievalCheckHours").oninput=()=>{dirty=true;};
  $("retrievalCheckSave").onclick=()=>{
    if(!snapshot)return;
    const hours=Number($("retrievalCheckHours").value);
    if(!Number.isInteger(hours)||hours<1||hours>720){$("retrievalCheckStatus").textContent="检测间隔须为 1–720 小时的整数。";return;}
    return mutate(base+"/schedule",{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled:$("retrievalCheckEnabled").checked,interval_hours:hours,revision:scheduleRevision})});
  };
  return {load,reset};
}
