"use strict";
async function readCoreCheckStream(response,onEvent) {
  if(!response.body?.getReader)throw new Error("浏览器无法读取检查进度，请更新浏览器后重试。");
  const reader=response.body.getReader(),decoder=new TextDecoder();let buffer="",terminal=null;
  function consume(line){
    if(!line.trim())return;
    const event=JSON.parse(line);
    if(terminal)throw new Error("检查进度格式无效，请重新读取任务。");
    if(event.type==="error")throw Object.assign(new Error(event.message||"检查未完成，请重新读取任务。"),{status:event.status});
    if(event.type==="complete")terminal=event;
    return onEvent(event);
  }
  try{
    while(true){
      const {done,value}=await reader.read();buffer+=decoder.decode(value,{stream:!done});
      if(buffer.length>16*1024*1024)throw new Error("检查结果过大，请重新读取任务。");
      let end;while((end=buffer.indexOf("\n"))>=0){const line=buffer.slice(0,end);buffer=buffer.slice(end+1);if(consume(line)===false)return;}
      if(done)break;
    }
    if(buffer.trim())consume(buffer);
    if(!terminal)throw new Error("检查连接中断，已完成项目仍已保存，请重新读取任务后继续。");
    return terminal;
  }finally{await reader.cancel().catch(()=>{});reader.releaseLock();}
}

function createCoreInputs({api, el, $, user, showError, continueCheck=()=>{}, policyUI=()=>null}) {
  let linkedTask;
  try { linkedTask = new URLSearchParams(globalThis.location?.search || "").get("input_task"); } catch (_) {}
  const base = "/api/enterprise/input-tasks";
  let current = null, busy = false, dirty = false, generation = 0, policyCatalog=null;
  let checkFoldScope=null,checkPage=0;const checkFolds=new Map(),CHECK_PAGE_SIZE=5;
  let reportState=null,activeCheck=null;
  let formOwner = user()?.id, clients=[], scopeDirty=false, attempted=false;
  const uploadStates=new Map(),uploadViews=new Map(),fileDetails=new Map(),waitingUploads=[];
  let activeUpload=null,uploadRun=null,currentUpload=null,uploadsPaused=false;
  let jobPoll=null;
  const resumeKey=()=>"taxpearls-core-input-task:"+user()?.id;
  function rememberTask(id){try{if(id)globalThis.sessionStorage?.setItem(resumeKey(),id);else globalThis.sessionStorage?.removeItem(resumeKey());}catch{}}
  const activeJob=()=>current?.jobs?.find(job=>["queued","running"].includes(job.state));
  const fileJob=fileId=>current?.jobs?.[0]?.files?.find(file=>file.file_id===fileId);
  async function refreshProcessing(){
    const owner=user()?.id,ticket=generation,id=current?.id,revision=current?.revision;
    if(!id||busy||activeUpload||dirty||scopeDirty)return;
    const status=await api(base+"/"+encodeURIComponent(id)+"/jobs");
    if(owner!==user()?.id||ticket!==generation||id!==current?.id||revision!==current?.revision)return;
    const pending=status.jobs.some(job=>["queued","running"].includes(job.state));
    if(status.revision!==revision||!pending){
      const result=await api(base+"/"+encodeURIComponent(id));
      if(owner!==user()?.id||ticket!==generation||id!==current?.id||revision!==current?.revision||busy||dirty||scopeDirty)return;
      current=result;
      if(!activeJob())for(const [kind,state] of uploadStates){if(state.phase==="processing"){
        const failures=(current.jobs?.[0]?.files||[]).filter(file=>file.state==="failed"&&current.source_options[file.file_id]?.material_type===kind);
        uploadStatus(kind,{phase:failures.length?"error":"done",percent:failures.length?null:100,text:failures.length?`${failures.length} 份处理失败，原件和其他成功结果已保存，可重试失败文件。`:"文件处理完成，结果已保存，请核对来源与内容。"});
      }}
      scopeWrite();render();
      if(!activeJob())void history().catch(()=>{});
    }else{current.jobs=status.jobs;render();}
    taskControls(false);
  }
  function scheduleProcessing(){
    clearTimeout(jobPoll);jobPoll=null;
    if(!activeJob()||uploadRun)return;
    jobPoll=setTimeout(async()=>{try{await refreshProcessing();}catch(error){if(current)$("coreActionStatus").textContent="进度读取失败，可重新读取任务："+error.message;}finally{scheduleProcessing();}},1000);
  }
  function renderJobProgress(){
    const root=$("coreTaskResult"),job=current?.jobs?.[0];
    let status=root.querySelector?.(".core-job-progress");
    if(!status){status=el("div","core-job-progress");root.append(status);}
    status.replaceChildren();if(!job)return;
    const labels={queued:"排队中",running:"处理中",done:"成功",failed:"失败，可重试",superseded:"版本已变化，请重新整理"};
    const summary=el("p","material-note",`材料处理：${labels[job.state]||job.state}`);summary.setAttribute("role","status");status.append(summary);
    for(const file of job.files||[]){const name=current.source_options[file.file_id]?.original_name||file.file_id;status.append(el("p","muted",`${name} · ${labels[file.state]||file.state}${file.reused?" · 已复用有效结果":""}`));}
    if(job.state==="failed")status.append(button("重试失败文件",()=>action(()=>api(base+"/"+current.id+"/jobs/"+job.id+"/retry",json({expected_revision:current.revision})),true)));
  }
  function paintUpload(kind){
    const view=uploadViews.get(kind);if(!view)return;
    const state=uploadStates.get(kind),count=waitingUploads.filter(item=>item.kind===kind).reduce((n,item)=>n+item.files.length,0);
    view.root.hidden=!state&&!count;view.root.dataset.phase=state?.phase||"waiting";
    view.text.textContent=state?.text||"等待前一批资料处理完成。";
    view.bar.hidden=state?.phase==="review"||state?.phase==="error";
    if(state?.percent===null)view.bar.removeAttribute("value");else view.bar.value=state?.percent||0;
    view.waiting.hidden=!count;view.waiting.textContent=count?`${uploadsPaused?"已暂停，等待上传":"等待上传"} ${count} 份（尚未发送）`:"";
    view.controls.hidden=!count;view.resume.hidden=!uploadsPaused;
  }
  function paintUploads(){for(const kind of uploadViews.keys())paintUpload(kind);}
  function uploadStatus(kind,state){
    uploadStates.set(kind,state);paintUpload(kind);
  }
  function taskControls(locked){
    locked=locked||!!activeJob();
    $("coreTaskForm").disabled=locked;
    $("coreTaskForm").querySelectorAll("button,input,select").forEach(n=>{n.disabled=locked||!!current?.completion&&n.id!=="coreCreateTask";});
    $("coreTaskResult").querySelectorAll("fieldset,button,input,select").forEach(n=>{
      n.disabled=locked?!(n.coreUploadPicker&&(uploadRun||activeJob())||n.coreUploadQueueControl):!!n.corePageDisabled;
    });
  }
  function clearWaiting(kind){
    for(let i=waitingUploads.length-1;i>=0;i--)if(waitingUploads[i].kind===kind)waitingUploads.splice(i,1)[0].finish(false);
    if(!waitingUploads.length)uploadsPaused=false;paintUploads();
  }
  async function resumeUploads(){
    if(busy||uploadRun||!waitingUploads.length)return;
    // The failed batch may already have been saved. Refresh its revision first;
    // resume only the files that have never been sent, not the failed batch.
    if(await action(()=>api(base+"/"+current.id),true,true)){uploadsPaused=false;paintUploads();return drainUploads();}
  }
  async function drainUploads(){
    if(uploadRun||busy||uploadsPaused||!waitingUploads.length||!enabled())return;
    const run={owner:user()?.id,ticket:generation,id:current.id};uploadRun=run;
    const valid=()=>uploadRun===run&&run.owner===user()?.id&&run.ticket===generation&&current?.id===run.id&&enabled();
    try{
      while(waitingUploads.length&&valid()&&!uploadsPaused){
        const item=waitingUploads.shift();currentUpload=item;paintUploads();
        const ok=await action(async()=>{
          if(scopeDirty)await saveScope();
          const form=new FormData();form.append("material_type",item.kind);form.append("expected_revision",current.revision);
          form.append("mapping_mode","ai");form.append("ocr","1");item.files.forEach(file=>form.append("files",file));
          const result=await sendUpload(base+"/"+run.id+"/files",form,item.kind,item.files.length);item.received=true;return result;
        },true,true);
        if(!valid())return;
        item.finish(!!ok);currentUpload=null;
        // Continue revision-changing uploads only after the reducer has committed.
        // Saved jobs keep running and can be recovered after a page refresh.
        while(ok&&valid()&&activeJob()){
          taskControls(true);await new Promise(resolve=>setTimeout(resolve,400));
          if(valid())await refreshProcessing();
        }
        if(!ok)uploadsPaused=waitingUploads.length>0;
        paintUploads();if(!ok)break;
      }
    }catch(error){uploadsPaused=waitingUploads.length>0;showError("处理状态未确认，请重新读取任务："+error.message);}
    finally{if(uploadRun===run){uploadRun=null;currentUpload=null;taskControls(busy);paintUploads();scheduleProcessing();}}
  }
  function queueUpload(kind,files){
    if(!files.length||!current||!enabled())return;
    if(busy&&!uploadRun){showError("正在保存任务，请稍后再添加文件。");return;}
    if(dirty){showError("请先保存资料口径核对，再补传资料。");return;}
    const pending=[...waitingUploads.flatMap(item=>item.files),...(currentUpload&&!currentUpload.received?currentUpload.files:[])];
    if(files.some(file=>!file.size||file.size>50*1024*1024)){showError("单份文件须非空且不超过 50MB。");return;}
    if((current.files||[]).filter(file=>!file.deleted_at).length+pending.length+files.length>60){showError("已保存、正在上传和等待上传的文件合计不能超过 60 份。");return;}
    if([...pending,...files].reduce((n,file)=>n+file.size,0)>200*1024*1024){showError("正在上传和等待上传的文件合计不能超过 200MB。");return;}
    const result=new Promise(finish=>waitingUploads.push({kind,files,finish,received:false}));
    paintUploads();void drainUploads();return result;
  }
  globalThis.addEventListener?.("beforeunload",event=>{if(currentUpload||waitingUploads.length){event.preventDefault();event.returnValue="";}});
  function sendUpload(url,form,kind,count){
    const owner=user()?.id,ticket=generation,valid=()=>owner===user()?.id&&ticket===generation&&enabled();
    const update=state=>{if(valid())uploadStatus(kind,state);};
    update({phase:"uploading",percent:0,text:`正在上传 ${count} 个文件 · 0%`});
    return new Promise((resolve,reject)=>{
      const request=new XMLHttpRequest();activeUpload=request;request.open("POST",url);request.setRequestHeader("Prefer","respond-async");
      const failed=message=>{if(activeUpload===request)activeUpload=null;update({phase:"error",percent:0,text:message});reject(new Error(message));};
      request.upload.onprogress=event=>{
        const percent=event.lengthComputable&&event.total>0?Math.min(100,Math.floor(event.loaded/event.total*100)):null;
        update({phase:"uploading",percent,text:`正在上传 ${count} 个文件${percent===null?"":` · ${percent}%`}`});
      };
      request.upload.onload=()=>update({phase:"processing",percent:null,text:"文件已传输，正在保存和解析，请稍候……"});
      request.onload=()=>{
        let result;try{result=JSON.parse(request.responseText);}catch{failed("未收到有效处理结果，请重新读取任务核对。");return;}
        if(request.status<200||request.status>=300){
          const detail=result?.detail,message=Array.isArray(detail)?detail.map(item=>item.msg||"字段校验失败").join("；"):detail;
          failed(typeof message==="string"?message:`请求失败（${request.status}），请重新读取任务核对。`);return;
        }
        if(!result||typeof result.id!=="string"||!result.task||!result.processing){failed("处理结果不完整，请重新读取任务核对。");return;}
        if(activeUpload===request)activeUpload=null;
        if(result.jobs?.some(job=>["queued","running"].includes(job.state))){update({phase:"processing",percent:null,text:`${count} 个原件已保存，已进入处理队列。`});resolve(result);return;}
        const pending=result.upload_review?.pending_files||[];
        update({phase:pending.length?"review":"done",percent:pending.length?null:100,text:pending.length?`原件已保存；${pending.join("、")} 尚待识别或类别、来源核对，不能视为该类资料已确认。`:`${count} 个文件已保存并返回识别候选，请核对下方材料类别、内容和期间。`});resolve(result);
      };
      request.onerror=()=>failed("连接中断，上传结果未确认，请重新读取任务核对后再重试。");
      request.onabort=()=>failed("上传已中断，请重新读取任务核对。");
      request.send(form);
    });
  }
  let checkProgress=null;
  let regionTaskId=null,regionEdited=false;
  const regions={"CN-11":"北京市","CN-12":"天津市","CN-13":"河北省","CN-14":"山西省","CN-15":"内蒙古自治区","CN-21":"辽宁省","CN-22":"吉林省","CN-23":"黑龙江省","CN-31":"上海市","CN-32":"江苏省","CN-33":"浙江省","CN-34":"安徽省","CN-35":"福建省","CN-36":"江西省","CN-37":"山东省","CN-41":"河南省","CN-42":"湖北省","CN-43":"湖南省","CN-44":"广东省","CN-45":"广西壮族自治区","CN-46":"海南省","CN-50":"重庆市","CN-51":"四川省","CN-52":"贵州省","CN-53":"云南省","CN-54":"西藏自治区","CN-61":"陕西省","CN-62":"甘肃省","CN-63":"青海省","CN-64":"宁夏回族自治区","CN-65":"新疆维吾尔自治区"};
  for(const [value,name] of Object.entries(regions)){const option=el("option","",name);option.value=value;$("coreRegion").append(option);}
  $("coreRegion").addEventListener("change",()=>{regionEdited=true;$("coreRegion").setAttribute("aria-invalid","false");});
  const taxpayerTypes={"":"未选择：先按通用方式核对",general:"一般纳税人",small_scale:"小规模纳税人"};
  $("coreTaxpayerType").addEventListener("change",()=>{scopeDirty=true;$("coreTaxpayerType").setAttribute("aria-invalid","false");});
  const scopeIds={company_name:"coreCompanyName",tax_no:"coreTaxNo",start_date:"coreStart",end_date:"coreEnd"};
  const rangeKind=$("coreRangeKind"),rangeMonth=$("coreRangeMonth"),rangeYear=$("coreRangeYear"),rangeQuarter=$("coreRangeQuarter");
  const rangeTrigger=$("coreDateRange"),calendar=$("coreRangeCalendar");
  let rangePicker;
  if(!rangeKind.value)rangeKind.value="custom";
  const pad=n=>String(n).padStart(2,"0"),lastDay=(y,m)=>new Date(Date.UTC(y,m,0)).getUTCDate();
  function updateRangeDisplay(){
    const start=$("coreStart").value,end=$("coreEnd").value,custom=rangeKind.value==="custom";
    $("coreDateRangeText").textContent=start||end?`${start||"待选择起始日"} 至 ${end||"待选择终止日"}`:custom?"选择起始和终止日期":"选择上方期间后显示区间";
    rangeTrigger.setAttribute("aria-readonly",String(!custom));
  }
  function closeCalendar(focus=false){rangePicker?.close?.();calendar.hidden=true;rangeTrigger.setAttribute("aria-expanded","false");if(focus)rangeTrigger.focus?.();}
  rangeTrigger.onclick=()=>{
    if(rangeKind.value!=="custom")return;
    if(!calendar.hidden){closeCalendar();return;}
    calendar.hidden=false;rangeTrigger.setAttribute("aria-expanded","true");
    $("coreCalendarHint").textContent="先选择开始日期，再选择结束日期";
    rangePicker ||= TaxPearlsLendar.mount($("coreLendarMount"),{
      onDraft:value=>{$("coreCalendarHint").textContent=`已选 ${value}，请选择结束日期`;},
      onComplete:(start,end)=>{
        $("coreStart").value=start;$("coreEnd").value=end;writePeriodInputs(start);scopeDirty=true;
        updateRangeDisplay();$("coreCalendarHint").textContent=`已选 ${start} 至 ${end}，可继续调整`;
        displayErrors(attempted?validateScope():{});
      }
    });
    rangePicker.open($("coreStart").value,$("coreEnd").value,rangeTrigger);
  };
  $("coreCalendarCancel").onclick=()=>closeCalendar(true);
  $("coreCalendarClear").onclick=()=>{
    $("coreStart").value=$("coreEnd").value="";writePeriodInputs("");scopeDirty=true;
    updateRangeDisplay();$("coreCalendarHint").textContent="先选择开始日期，再选择结束日期";
    rangePicker?.open("","",rangeTrigger);displayErrors(attempted?validateScope():{});
  };
  calendar.addEventListener("keydown",event=>{if(event.key==="Escape"){event.preventDefault();closeCalendar(true);}});
  document.addEventListener?.("pointerdown",event=>{if(!calendar.hidden&&!$("coreDateRangeField").contains(event.target))closeCalendar();});
  function writePeriodInputs(start){
    rangeMonth.value=start?start.slice(0,7):"";rangeYear.value=start?start.slice(0,4):"";
    rangeQuarter.value=start?String(Math.floor((Number(start.slice(5,7))-1)/3)+1):"1";}
  function selectedRange(kind){
    const [monthYear,month]=rangeMonth.value.split("-").map(Number),year=kind==="month"?monthYear:Number(rangeYear.value),quarter=Number(rangeQuarter.value);
    if(!Number.isInteger(year)||year<1||year>9999)return null;
    const y=String(year).padStart(4,"0");
    if(kind==="month"&&month>=1&&month<=12)return [`${y}-${pad(month)}-01`,`${y}-${pad(month)}-${pad(lastDay(year,month))}`];
    if(kind==="quarter"&&quarter>=1&&quarter<=4){const sm=(quarter-1)*3+1,em=sm+2;return [`${y}-${pad(sm)}-01`,`${y}-${pad(em)}-${pad(lastDay(year,em))}`];}
    if(kind==="year")return [`${y}-01-01`,`${y}-12-31`];return null;}
  function syncRange(){
    const kind=rangeKind.value||"custom",custom=kind==="custom";
    $("coreRangeMonthField").hidden=kind!=="month";$("coreRangeYearField").hidden=!["quarter","year"].includes(kind);$("coreRangeQuarterField").hidden=kind!=="quarter";
    $("coreStart").readOnly=!custom;$("coreEnd").readOnly=!custom;
    closeCalendar();if(custom){updateRangeDisplay();return;}
    const range=selectedRange(kind);
    $("coreStart").value=range?.[0]||"";$("coreEnd").value=range?.[1]||"";updateRangeDisplay();}
  const scopeRead=()=>({...Object.fromEntries(Object.entries(scopeIds).map(([key,id])=>[key,$(id).value.trim()])),range_kind:rangeKind.value||"custom",taxpayer_type:$("coreTaxpayerType").value||""});
  const scopeWrite=()=>{for(const [key,id] of Object.entries(scopeIds))$(id).value=current.task[key]||"";const kind=current.task.range_kind||current.range_kind;rangeKind.value=["month","quarter","year","custom"].includes(kind)?kind:"custom";$("coreTaxpayerType").value=Object.hasOwn(taxpayerTypes,current.task.taxpayer_type||"")?(current.task.taxpayer_type||""):"";$("coreTaxpayerType").setAttribute("aria-invalid","false");writePeriodInputs(current.task.start_date||"");syncRange();$("coreClient").value=clients.some(c=>c.id===current.task.company_id)?current.task.company_id:"";scopeDirty=false;
    if(regionTaskId!==current.id){const saved=[...new Set(Object.values(current.tax_checks||{}).map(s=>s.bundle?.task?.region_code).filter(code=>code==="CN"||regions[code]))];$("coreRegion").value=saved.length===1&&saved[0]!=="CN"?saved[0]:"";regionTaskId=current.id;regionEdited=false;}
  };
  const deleteDialog=$("coreDeleteDialog");let deleteDecision=null;
  deleteDialog.addEventListener("close",()=>{const resolve=deleteDecision;deleteDecision=null;resolve?.(deleteDialog.returnValue==="delete");});
  $("coreDeleteCancel").onclick=()=>deleteDialog.close("cancel");
  $("coreDeleteConfirm").onclick=()=>deleteDialog.close("delete");
  deleteDialog.addEventListener("keydown",event=>{
    if(event.key!=="Tab")return;
    const cancel=$("coreDeleteCancel"),confirm=$("coreDeleteConfirm");
    if(event.shiftKey&&event.target===cancel){event.preventDefault();confirm.focus();}
    else if(!event.shiftKey&&event.target===confirm){event.preventDefault();cancel.focus();}
  });
  function confirmDelete(name,file=false){
    if(deleteDecision)return Promise.resolve(false);
    $("coreDeleteTitle").textContent=file?"删除上传材料":"删除本次任务";
    $("coreDeletePrompt").textContent=file?"确认删除材料":"确认永久删除任务";
    $("coreDeleteDescription").textContent=file?"此文件原件将被删除，并从当前任务中移除其解析记录；删除后无法再下载原件。":"上传原件、解析与核对历史、任务内报告将一并删除，无法在本系统恢复。";
    $("coreDeleteBackupNote").textContent=file?"已有报告和历史核对记录保留，受影响的检查需重检；备份及下载副本不受影响。":"企业档案和其他任务保留；已有备份及下载副本不受影响。";
    $("coreDeleteTaskName").textContent=name;deleteDialog.returnValue="";
    return new Promise(resolve=>{deleteDecision=resolve;deleteDialog.showModal();});
  }
  const identityDialog=$("coreIdentityDialog");let identityDecision=null,identityRead=null,identityValidate=null;
  identityDialog.addEventListener("close",()=>{const resolve=identityDecision;identityDecision=null;const read=identityRead;identityRead=identityValidate=null;resolve?.(identityDialog.returnValue==="apply"?read?.():null);});
  $("coreIdentityCancel").onclick=()=>identityDialog.close("cancel");
  $("coreIdentityConfirm").onclick=()=>identityValidate?.();
  identityDialog.addEventListener("keydown",event=>{
    if(event.key!=="Tab")return;
    const focusable=[...identityDialog.querySelectorAll("input,button")].filter(n=>!n.disabled);
    const first=focusable[0]||$("coreIdentityCancel"),last=focusable.at(-1)||$("coreIdentityConfirm");
    if(event.shiftKey&&event.target===first){event.preventDefault();last.focus();}
    else if(!event.shiftKey&&event.target===last){event.preventDefault();first.focus();}
  });
  const identityToken=(key,value)=>{const text=String(value||"").normalize("NFKC").replace(/\s/g,"");return key==="tax_no"?text.toUpperCase():text;};
  function identityChoices(key){
    if(key==="period")return (current?.scope_period_candidates||[]).map(p=>({...p,value:`${p.start_date} 至 ${p.end_date}`,sources:(p.sources||[]).map(s=>({...s,file_name:current.documents.find(d=>d.id===s.file_id)?.name||s.file_id}))}));
    const groups=new Map();
    for(const choice of current?.scope_identity_candidates?.[key]||[])if(choice.selectable!==false)
      for(const value of choice.alternatives||[choice.value]){
        const token=identityToken(key,value);if(!token)continue;
        if(!groups.has(token))groups.set(token,{value,sources:[]});
        const sources=groups.get(token).sources;
        for(const source of choice.sources||[])if(!sources.some(s=>s.file_id===source.file_id&&s.position===source.position))sources.push(source);
      }
    return [...groups.values()];
  }
  function identitySources(sources){
    const files=new Map();
    for(const source of sources){
      const id=source.file_id||source.file_name;
      if(!files.has(id))files.set(id,{name:source.file_name||id,positions:new Set(),review:false});
      const file=files.get(id);file.positions.add(source.position||"来源待核对");file.review ||= !!source.needs_review;
    }
    const details=el("details","core-identity-sources"),list=el("ul");
    details.append(el("summary","",`查看来源（${files.size} 个文件 · ${[...files.values()].reduce((n,f)=>n+f.positions.size,0)} 处）`));
    for(const file of files.values()){
      const pages=[],other=[];
      for(const pos of file.positions){const match=pos.match(/第(\d+)页/);if(match)pages.push(Number(match[1]));else other.push(pos);}
      const sorted=[...new Set(pages)].sort((a,b)=>a-b),ranges=[];
      for(let i=0;i<sorted.length;i++){const first=sorted[i];let last=first;while(sorted[i+1]===last+1)last=sorted[++i];ranges.push(first===last?String(first):`${first}–${last}`);}
      const positions=[...(ranges.length?[`第 ${ranges.slice(0,4).join("、")}${ranges.length>4?"等":""} 页`]:[]),...other.slice(0,3)];
      if(other.length>3)positions.push(`等 ${other.length} 处`);
      list.append(el("li","",`${file.name} · ${positions.join("；")}${file.review?"（待核对候选）":""}`));
    }
    details.append(list);return details;
  }
  function identityDiff(value,other){
    const node=el("span"),text=String(value||"未填写"),reference=String(other||"");
    let first=0,last=text.length,end=reference.length;
    while(first<last&&first<end&&text[first]===reference[first])first++;
    while(last>first&&end>first&&text[last-1]===reference[end-1]){last--;end--;}
    node.append(el("span","",text.slice(0,first)),el("mark","core-identity-different",text.slice(first,last)),el("span","",text.slice(last)));return node;
  }
  function identityFieldErrors(value){
    const errors={};
    if(!value.company_name?.trim())errors.company_name="请填写企业名称，或从材料读取后核对。";
    else if(value.company_name.trim().length>200)errors.company_name="企业名称不得超过200字。";
    if(!value.tax_no?.replace(/\s/g,""))errors.tax_no="请填写税号，或从材料读取后核对。";
    else if(!/^[A-Za-z0-9]{8,20}$/.test(value.tax_no.replace(/\s/g,"")))errors.tax_no="税号须为8至20位字母或数字。";
    return errors;
  }
  function confirmIdentity(keys,before,preferred={}){
    if(identityDecision)return Promise.resolve(null);
    const list=$("coreIdentityChanges"),readers=[],notice=$("coreIdentityValidation"),id=current.id,revision=current.revision;
    let checking=false;list.replaceChildren();notice.textContent="";notice.hidden=true;
    const fields=keys.flatMap(key=>key==="period"?["start_date","end_date"]:[key]);
    const read=()=>Object.assign({},...readers.map(r=>{
      if(r.key!=="period")return {[r.key]:r.read()};
      const choice=identityChoices("period").find(p=>p.value===r.read());
      return {start_date:choice?.start_date||"",end_date:choice?.end_date||"",range_kind:"custom"};
    }));
    const errors=()=>{
      const value={...before,...read()},all={...identityErrors(value),...identityFieldErrors(value)};
      if(keys.includes("period"))for(const key of ["start_date","end_date"]){
        const date=new Date(value[key]+"T00:00:00Z");
        if(!/^\d{4}-\d{2}-\d{2}$/.test(value[key])||!Number.isFinite(date.getTime())||date.toISOString().slice(0,10)!==value[key])all[key]="请选择材料中的完整检查区间。";
      }
      if(keys.includes("period")&&value.start_date>value.end_date)all.end_date="检查终止日不能早于起始日。";
      return Object.fromEntries(Object.entries(all).filter(([key])=>fields.includes(key)));
    };
    const show=messages=>{notice.textContent=Object.values(messages).join("；");notice.hidden=!notice.textContent;};
    const update=()=>{const messages=errors();show(messages);$("coreIdentityConfirm").disabled=checking||!!Object.keys(messages).length;return messages;};
    for(const key of keys){
      const label={company_name:"企业名称",tax_no:"本企业税号",period:"检查区间"}[key],choices=identityChoices(key),row=el("section","core-identity-change");
      const previousValue=key==="period"?(before.start_date||before.end_date?`${before.start_date||"待选择起始日"} 至 ${before.end_date||"待选择终止日"}`:""):before[key];
      const previous=el("p","core-identity-current");previous.append(el("span","","当前填写："),identityDiff(previousValue,choices.length===1?choices[0].value:previousValue));row.append(el("h3","",label),previous);
      const radios=[];
      for(const choice of choices){
        const option=el("label","core-identity-option"),radio=el("input"),info=el("span");radio.type="radio";radio.name="coreIdentityChoice_"+key;radio.value=choice.value;
        radio.setAttribute("aria-label",`${label}采用${choice.value}`);
        radio.checked=preferred[key]?identityToken(key,preferred[key])===identityToken(key,choice.value):choices.length===1;
        info.append(identityDiff(choice.value,previousValue));
        if(choice.sources.some(s=>s.needs_review))info.append(el("small","muted","含待核对的识别候选"));
        option.append(radio,info);row.append(option,identitySources(choice.sources));radios.push(radio);
        radio.addEventListener("change",()=>{for(const r of radios)r.checked=r===radio;update();});
      }
      if(!choices.length){
        row.append(el("p","material-note","当前来源尚不能确定本企业信息。发票购销双方不作为企业候选，请先核对购销方向或补充余额表、申报表。"));
        row.append(identitySources((current?.scope_identity_candidates?.[key]||[]).flatMap(c=>c.sources||[])));
      }
      readers.push({key,read:()=>radios.find(r=>r.checked)?.value});list.append(row);
    }
    update();identityRead=read;identityDialog.returnValue="";
    identityValidate=async()=>{
      if(checking||Object.keys(update()).length)return;
      const pending=identityDecision,values=read();checking=true;$("coreIdentityConfirm").disabled=true;
      const radios=[...identityDialog.querySelectorAll("input")];radios.forEach(n=>n.disabled=true);
      notice.textContent="正在校验所选企业信息与检查区间…";notice.hidden=false;
      try{
        const result=await api(base+"/"+encodeURIComponent(id)+"/identity-validation",json({company_name:values.company_name??before.company_name,tax_no:values.tax_no??before.tax_no,...(keys.includes("period")?{start_date:values.start_date,end_date:values.end_date,range_kind:values.range_kind}:{}),fields,expected_revision:revision}));
        if(identityDecision!==pending)return;
        if(result.valid!==true||Object.keys(result.errors||{}).length){show(Object.keys(result.errors||{}).length?result.errors:{validation:"所选字段校验未通过，请重新核对。"});return;}
        identityDialog.close("apply");
      }catch(error){if(identityDecision===pending)show({validation:error.message});}
      finally{if(identityDecision===pending){checking=false;radios.forEach(n=>n.disabled=false);$("coreIdentityConfirm").disabled=!!Object.keys(errors()).length;}}
    };
    return new Promise(resolve=>{identityDecision=resolve;identityDialog.showModal();});
  }
  const fieldErrors={};
  for(const [key,id] of Object.entries(scopeIds)){
    const error=el("small","core-field-error");error.id=id+"Error";error.hidden=true;$(id).setAttribute("aria-describedby",error.id);if(["start_date","end_date"].includes(key))$("coreDateRangeField").append(error);else $(id).after?.(error);fieldErrors[key]=error;
    $(id).addEventListener("input",()=>{scopeDirty=true;const errors=validateScope();displayErrors(attempted?errors:Object.fromEntries(Object.entries(errors).filter(([field])=>scopeRead()[field])),attempted?Object.keys(scopeIds):key==="start_date"?[key,"end_date"]:[key]);});
  }
  rangeTrigger.setAttribute("aria-describedby","coreStartError coreEndError");
  const rangeError=el("small","core-field-error");rangeError.id="coreRangeKindError";rangeError.hidden=true;rangeKind.setAttribute("aria-describedby",rangeError.id);rangeKind.after?.(rangeError);fieldErrors.range_kind=rangeError;
  const taxpayerError=el("small","core-field-error");taxpayerError.id="coreTaxpayerTypeError";taxpayerError.hidden=true;$("coreTaxpayerType").setAttribute("aria-describedby",taxpayerError.id);$("coreTaxpayerType").after?.(taxpayerError);fieldErrors.taxpayer_type=taxpayerError;
  $("coreTaxpayerType").addEventListener("change",()=>{scopeDirty=true;const errors=validateScope();displayErrors(attempted?errors:Object.fromEntries(Object.entries(errors).filter(([field])=>scopeRead()[field])),attempted?[...Object.keys(scopeIds),"taxpayer_type"]:"taxpayer_type");});
  function validateRange(value){
    const kind=value.range_kind||"custom",errors={};
    if(!["month","quarter","year","custom"].includes(kind)){errors.range_kind="检查范围方式无效。";return errors;}
    if(kind==="custom"||!value.start_date||!value.end_date||value.start_date>value.end_date)return errors;
    const [ys,ms,ds]=value.start_date.split("-").map(Number),[ye,me,de]=value.end_date.split("-").map(Number);
    const aligned=kind==="month"?(ds===1&&ys===ye&&ms===me&&de===lastDay(ye,me)):
      kind==="quarter"?(ds===1&&[1,4,7,10].includes(ms)&&ye===ys&&me===ms+2&&de===lastDay(ye,me)):
      (ys===ye&&ms===1&&ds===1&&me===12&&de===31);
    if(!aligned)errors.range_kind=`按${{month:"月份",quarter:"季度",year:"年度"}[kind]}检查时，起止日期须覆盖完整自然${{month:"月",quarter:"季度",year:"年度"}[kind]}。`;
    return errors;}
  function validateScope(){const value=scopeRead(),errors=identityFieldErrors(value);if(!value.taxpayer_type)errors.taxpayer_type="请选择纳税人身份。";for(const [key,label] of Object.entries({start_date:"检查起始日",end_date:"检查终止日"}))if(!value[key])errors[key]="请填写"+label+"，或从材料读取后核对。";
    const selected=clients.find(c=>c.id===$("coreClient").value);if(selected&&value.tax_no.replace(/\s/g,"").toUpperCase()!==selected.taxpayer_id.replace(/\s/g,"").toUpperCase())errors.tax_no="所选企业与填写税号不一致，请核对或切换为新企业。";
    if(value.start_date&&value.end_date&&value.start_date>value.end_date)errors.end_date="检查终止日不能早于起始日。";
    Object.assign(errors,validateRange(value),identityErrors(value));return errors;}
  function identityErrors(value){
    const errors={},candidates=current?.scope_identity_candidates||{};
    for(const key of ["company_name","tax_no"]){
      const choices=candidates[key]||[];
      if(value[key]&&choices.some(c=>!(c.alternatives||[c.value]).some(v=>identityToken(key,v)===identityToken(key,value[key]))))
        errors[key]=`${key==="company_name"?"企业名称":"税号"}与材料识别结果不同，请查看差异并对照原件确认。`;
    }return errors;
  }
  const identityLinks={};
  function renderIdentityCandidates(){
    const actions=$("coreIdentityActions");actions.replaceChildren();actions.hidden=true;
    const candidates=current?.scope_identity_candidates||{},unique={};
    const owner=user()?.id,ticket=generation,id=current?.id,revision=current?.revision;
    const apply=async (keys,preferred={})=>{
      if(busy||!enabled()||owner!==user()?.id||ticket!==generation||current?.id!==id||current?.revision!==revision)return;
      const before=scopeRead(),selectedClient=$("coreClient").value,values=await confirmIdentity(keys,before,preferred);
      if(!values||Object.values(values).some(v=>!v))return;
      if(busy||!enabled()||owner!==user()?.id||ticket!==generation||current?.id!==id||current?.revision!==revision)return;
      if(JSON.stringify(scopeRead())!==JSON.stringify(before)||$("coreClient").value!==selectedClient){showError("表单已变化，请重新选择文件识别值并确认。");return;}
      const changes=Object.entries(values).filter(([key,value])=>identityToken(key,before[key])!==identityToken(key,value));
      if(!changes.length)return;
      for(const [key,value] of changes)if(key==="range_kind")rangeKind.value=value;else $(scopeIds[key]).value=value;
      if(keys.includes("period")){writePeriodInputs(values.start_date);syncRange();closeCalendar();}
      const selected=clients.find(c=>c.id===$("coreClient").value);
      if(selected&&identityToken("tax_no",selected.taxpayer_id)!==identityToken("tax_no",$("coreTaxNo").value))$("coreClient").value="";
      scopeDirty=true;const errors=validateScope();displayErrors(attempted?errors:Object.fromEntries(Object.entries(errors).filter(([key])=>scopeRead()[key])));
    };
    for(const key of ["company_name","tax_no"]){
      const box=$(scopeIds[key]+"Candidates"),checks=candidates[key]||[],choices=identityChoices(key);box.replaceChildren();box.hidden=!checks.length;identityLinks[key]=null;
      if(!checks.length)continue;
      const agreed=choices.filter(choice=>checks.every(c=>(c.alternatives||[c.value]).some(v=>identityToken(key,v)===identityToken(key,choice.value))));
      if(agreed.length===1)unique[key]=agreed[0].value;
      const link=button("查看差异",()=>apply([key]));link.className="core-identity-link";box.append(link);identityLinks[key]=link;
    }
    const periods=identityChoices("period"),periodBox=$("corePeriodCandidates");periodBox.replaceChildren();periodBox.hidden=!periods.length;
    if(periods.length){const link=button("查看期间候选",()=>apply(["period"]));link.className="core-identity-link";periodBox.append(link);}
    if(unique.company_name&&unique.tax_no){
      actions.hidden=false;actions.append(button("一键采用文件信息",()=>apply(["company_name","tax_no",...(periods.length?["period"]:[])],unique)));
    }
  }
  function inputFor(key){return key==="range_kind"?rangeKind:key==="taxpayer_type"?$("coreTaxpayerType"):["start_date","end_date"].includes(key)?rangeTrigger:$(scopeIds[key]);}
  function displayErrors(errors,keys=[...Object.keys(scopeIds),"taxpayer_type"]){for(const key of [...new Set([...keys,"range_kind","taxpayer_type"])]){if(!fieldErrors[key])continue;const message=errors[key]||"";fieldErrors[key].textContent=message;fieldErrors[key].hidden=!message;inputFor(key)?.setAttribute?.("aria-invalid",String(!!message));}rangeTrigger.setAttribute("aria-invalid",String(!fieldErrors.start_date.hidden||!fieldErrors.end_date.hidden));for(const key of ["company_name","tax_no"])if(identityLinks[key])identityLinks[key].textContent=identityErrors(scopeRead())[key]?"查看差异":"查看识别结果";}
  rangeKind.addEventListener("change",()=>{scopeDirty=true;writePeriodInputs($("coreStart").value);syncRange();displayErrors(attempted?validateScope():{});});
  for(const input of [rangeMonth,rangeYear,rangeQuarter])input.addEventListener("change",()=>{scopeDirty=true;syncRange();displayErrors(attempted?validateScope():{});});
  syncRange();
  $("coreClient").onchange=()=>{const company=clients.find(c=>c.id===$("coreClient").value);$("coreCompanyName").value=company?.name||"";$("coreTaxNo").value=company?.taxpayer_id||"";scopeDirty=true;displayErrors(attempted?validateScope():identityErrors(scopeRead()));};
  async function saveScope(confirm=false){const owner=user()?.id,ticket=generation;const result=await api(base+"/"+current.id+"/scope",json({...scopeRead(),client_id:$("coreClient").value||null,expected_revision:current.revision,confirm}));if(owner!==user()?.id||ticket!==generation)throw new Error("会话已变化，请重新读取任务。");current=result;scopeDirty=false;return result;}
  async function startCheck(){
    if(busy)return;if(dirty){showError("请先保存资料口径核对，再开始检查。");return;}
    attempted=true;const errors=validateScope();displayErrors(errors);
    if(Object.keys(errors).length){inputFor(Object.keys(errors)[0]).focus?.();return;}
    const region=$("coreRegion").value||"CN";
    if(region!=="CN"&&!regions[region]){const message="企业所在地选项无效，请重新选择；也可留空，先匹配国家级政策。";$("coreRegion").setAttribute("aria-invalid","true");$("coreActionStatus").textContent=message;showError(message);$("coreRegion").focus?.();return;}
    const taxpayerType=$("coreTaxpayerType").value||"";
    if(!taxpayerType||!Object.hasOwn(taxpayerTypes,taxpayerType)){const message=taxpayerType?"纳税人身份选项无效，请重新选择。":"请选择纳税人身份。";$("coreTaxpayerType").setAttribute("aria-invalid","true");$("coreActionStatus").textContent=message;showError(message);$("coreTaxpayerType").focus?.();return;}
    const checksUrl=`/api/knowledge/checks?enterprise=true&taxpayer_type=${encodeURIComponent(taxpayerType)}`;
    const owner=user()?.id,ticket=generation,id=current.id;
    const valid=()=>owner===user()?.id&&ticket===generation&&enabled()&&current?.id===id;
    const stage=message=>{checkProgress.message=message;renderChecks();};
    checkProgress={id,message:"正在读取检查项目与平台状态…",pending:[],done:0,total:0};checkPage=0;renderChecks();
    $("coreCheckResult").scrollIntoView?.({block:"start",behavior:"smooth"});
    await action(async()=>{
      const [rules,status]=await Promise.all([api(checksUrl),api("/api/knowledge/retrieval/status")]);
      if(!valid())return current;
      if(!Array.isArray(rules)||!rules.length)throw new Error("尚无可用检查项目，请先配置核查规则。");
      if(!status.ai_configured)throw new Error("尚未配置 AI 服务，请先完成 AI 服务配置后重新开始检查。");
      if(!status.acceptance?.passed){
        checkProgress.platformBlocked=true;
        if(status.acceptance?.code==="version_changed")
          throw new Error("平台知识检索的检测结果已过期。请联系平台管理员在「平台检查」中点击「立即重新检测」，通过后再开始检查。无需重新上传材料。");
        throw new Error(status.acceptance?.reason||"平台检查尚未通过，暂不能进行 AI 检查。");
      }
      stage("正在核对企业与检查区间…");
      const previous=current;
      try{await saveScope(true);}
      catch(error){
        if(!valid()||error.status!==409)throw error;
        const latest=await api(base+"/"+encodeURIComponent(id));
        if(!valid())return current;
        // Only retry a direct parser completion. Never apply a stale form over another edit.
        const job=latest.jobs?.[0];
        const fields=["company_id","company_name","tax_no","taxpayer_type","range_kind","start_date","end_date"];
        if(latest.id!==id||latest.completion||job?.state!=="done"||job.input_revision!==previous.revision||
           job.result_revision!==latest.revision||latest.revision!==previous.revision+1||
           fields.some(key=>previous.task[key]!==latest.task[key]))throw error;
        current=latest;
        await saveScope(true);
      }
      if(!valid())return current;
      if(Object.keys(current.scope_errors||{}).length||current.task.scope_confirmed===false)
        throw new Error("企业与检查区间尚未核对通过，请补全页面提示后重试。");
      checkProgress.pending=rules.map(r=>r.name);checkProgress.total=rules.length;
      stage("正在读取本轮资料并组装检查依据…");
      const controller=new AbortController();activeCheck=controller;let timer;
      const watch=()=>{clearTimeout(timer);timer=setTimeout(()=>controller.abort(),300000);};
      const completed=new Set(),saved=new Set();let partial=false;watch();
      try{await api("/api/knowledge/check-runs",{...json({task_id:id,expected_revision:current.revision,
        rule_ids:rules.map(rule=>rule.rule_id),region_code:region,use_ai:true,agent_max_rounds:3}),signal:controller.signal,
        onEvent:event=>{
          if(!valid())return false;watch();
          if(event.type==="started")stage(`正在准备检查依据，准备好后逐项分析（最多同时 ${event.concurrency} 项）…`);
          if(event.type==="prepared")stage(`已准备 ${event.prepared}/${event.total} 项检查依据，已完成 ${completed.size} 项分析…`);
          if(event.type!=="result")return;
          const result=event.result;current.revision=result.revision;(current.tax_checks??={})[event.rule_id]=result;
          if(result.saved && result.bundle?.check?.rule_id===event.rule_id && !result.stale)saved.add(event.rule_id);
          if(event.completed)completed.add(event.rule_id);
          checkProgress.done=completed.size;checkProgress.pending=rules.filter(rule=>!completed.has(rule.rule_id)).map(rule=>rule.name);
          stage(`已保存 ${completed.size}/${rules.length} 项检查结果，其余项目正在处理…`);
        }});}
      catch(error){
        if(controller.signal.aborted&&valid())throw new Error("AI 分析等待超时，服务端可能仍在处理。请重新读取最新任务确认结果，避免重复发起检查。");
        // Only a full set of saved rule results can support a report after a batch failure.
        if(error.status!==502||!rules.every(r=>saved.has(r.rule_id)))throw error;
        partial=true;
      }
      finally{clearTimeout(timer);if(activeCheck===controller)activeCheck=null;}
      if(!valid())return current;
      if(!partial&&completed.size!==rules.length)throw new Error("部分检查尚未完成，请重新读取已保存结果后继续。");
      stage("正在保存并核对检查结果…");
      const fresh=await api(base+"/"+encodeURIComponent(id));if(!valid())return current;
      if(fresh.revision!==current.revision)throw new Error("资料已变化，请重新读取后检查。");
      current=fresh;stage("正在生成检查报告…");
      const report=reportForTask();report.creating=true;
      try{await saveReport(fresh,report);if(!valid())return current;checkProgress.message=partial?`业务核对结果已保存，报告已生成。仍有 ${rules.length-completed.size} 项 AI 分析未完成，需复核。`:"检查流程已完成，报告已生成，请查看报告和待复核事项。";}
      catch(error){if(valid()){report.createError=error.message;checkProgress.message="检查结果已保存，报告尚未生成，请点击生成检查报告重试。";}}
      finally{report.creating=false;}
      if(!valid())return current;
      checkProgress.complete=true;checkProgress.revision=fresh.revision;return fresh;
    },true);
    if(valid()){renderChecks();$("coreCheckResult").scrollIntoView?.({block:"start",behavior:"smooth"});}
  }
  const archiveTime=value=>new Date(value).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false});
  function reportForTask(){
    if(!reportState||reportState.taskId!==current?.id||reportState.owner!==user()?.id)
      reportState={taskId:current?.id,owner:user()?.id,rows:[],loadedRevision:null,loading:false,creating:false,loadError:"",createError:""};
    return reportState;
  }
  function reportCurrent(state,ticket){return reportState===state&&generation===ticket&&current?.id===state.taskId&&user()?.id===state.owner;}
  async function loadReports(state){
    const ticket=generation,revision=current.revision,request=state.listRequest=(state.listRequest||0)+1;state.loading=true;state.loadError="";
    const valid=()=>reportCurrent(state,ticket)&&state.listRequest===request;
    try{
      const rows=await api(base+"/"+encodeURIComponent(state.taskId)+"/reports");
      if(valid()){if(!Array.isArray(rows))throw new Error("报告列表格式无效，请重试。");state.rows=rows;}
    }catch(error){if(valid())state.loadError=error.message;}
    finally{if(valid()){state.loading=false;state.loadedRevision=revision;renderChecks();}}
  }
  async function saveReport(task,state){
    const ticket=generation,row=await api(base+"/"+encodeURIComponent(task.id)+"/reports",json({expected_revision:task.revision}));
    if(!reportCurrent(state,ticket))return;
    state.listRequest=(state.listRequest||0)+1;state.loading=false;
    state.rows=[row,...state.rows.filter(r=>r.version!==row.version)];state.loadedRevision=task.revision;
    state.confirmedRevision=task.revision;state.confirmedVersion=row.version;state.createError="";state.loadError="";
  }
  async function generateReport(){
    if(busy||!current||current.completion)return;
    if(dirty||scopeDirty){showError("请先保存资料与检查区间，再生成检查报告。");return;}
    const state=reportForTask(),ticket=generation;if(state.creating||state.loading)return;
    busy=true;state.creating=true;state.createError="";taskControls(true);renderChecks();
    try{await saveReport(current,state);}
    catch(error){if(reportCurrent(state,ticket))state.createError=error.message;}
    finally{state.creating=false;if(reportCurrent(state,ticket)){busy=false;taskControls(false);renderChecks();}}
  }
  function renderReportActions(root){
    const state=reportForTask();
    if(!busy&&!state.loading&&state.loadedRevision!==current.revision)void loadReports(state);
    const box=el("section","core-report-actions");box.setAttribute("aria-label","检查报告");
    box.append(el("h4","","检查报告"));
    const completed=current.completion,latest=completed?state.rows.find(r=>r.version===completed.report_version):state.rows[0];
    const checkFailed=checkProgress?.id===current.id&&Boolean(checkProgress.error);
    const matches=latest&&(completed?latest.content_hash===completed.content_hash:!state.createError&&!checkFailed&&(latest.input_revision===current.revision||state.confirmedRevision===current.revision&&state.confirmedVersion===latest.version));
    const actions=el("div","core-report-buttons");
    const create=button(state.creating?"正在生成报告…":latest?"更新检查报告":"生成检查报告",generateReport);
    create.disabled=busy||state.loading||dirty||scopeDirty;if(!completed)actions.append(create);
    if(latest){
      const reportMessage=completed?"任务已完成并归档，以下为归档时的检查报告；待复核事项仍保留。":matches?"报告已就绪，包含已保存的检查结果与待复核事项。":checkFailed?"本次检查未完成，以下为上次保存的报告。":state.createError?"本次报告更新失败，以下为上次保存的报告。":"资料或检查结果已更新，以下为上次报告；请更新报告获取当前结果。";
      box.append(el("p",matches?"muted":"material-note",reportMessage));
      for(const [format,label] of [["html",matches?"查看报告":"查看上次报告"],["pdf",matches?"下载 PDF":"下载上次报告 PDF"]]){
        const link=el("a","btn re",label);link.href=base+"/"+encodeURIComponent(state.taskId)+"/reports/"+latest.version+"?format="+format;link.target="_blank";link.rel="noopener noreferrer";actions.append(link);
      }
    }else box.append(el("p","muted",state.creating?"正在整理并保存检查报告…":busy?"本轮检查结束后会自动生成报告。":"可将已保存的检查结果生成报告；未完成的检查不作结论。"));
    if(!completed){
      const complete=button("完成任务并归档",()=>{
        if(busy||dirty||scopeDirty||!matches||currentUpload||waitingUploads.length){showError("请先保存全部修改、完成上传并更新检查报告，再归档任务。");return;}
        return action(()=>api(base+"/"+encodeURIComponent(current.id)+"/complete",json({expected_revision:current.revision,report_version:latest.version})));
      });
      complete.disabled=busy||state.loading||dirty||scopeDirty||!matches||!!currentUpload||!!waitingUploads.length;actions.append(complete);
      box.append(el("p","muted","归档将结束本次任务并保留当前报告及待复核事项，不代表检查通过。后续补传或重检可重新打开任务。"));
    }
    box.append(actions);
    if(state.loading)box.append(el("p","muted","正在读取报告…"));
    if(state.loadError){box.append(el("p","material-note","报告读取失败："+state.loadError));const retry=button("重试读取报告",()=>{state.loadedRevision=null;renderChecks();});retry.disabled=busy;box.append(retry);}
    if(state.createError)box.append(el("p","material-note","检查结果已保留，报告生成失败："+state.createError));
    root.append(box);
  }
  function checkDisclosure(key,label,className=""){
    const details=el("details",("core-check-disclosure "+className).trim()),heading=el("summary","",label);
    const toggle=el("span","core-check-toggle");heading.append(toggle);details.append(heading);
    details.open=checkFolds.get(key)===true;
    const sync=()=>{checkFolds.set(key,details.open);heading.setAttribute("aria-expanded",String(details.open));toggle.textContent=details.open?"收起":"展开";};
    // Handle the title once, including native keyboard activation, without a second default toggle.
    heading.onclick=event=>{event.preventDefault();details.open=!details.open;sync();};
    details.addEventListener("toggle",event=>{if(event.target===details&&details.isConnected)sync();});sync();
    return {details,heading,close:()=>{details.open=false;sync();heading.focus?.({preventScroll:true});heading.scrollIntoView?.({block:"nearest"});}};
  }
  function legacyCheck(slot){
    return !["category_and_source_v1","category_and_source_v2"].includes(slot.bundle?.batching?.strategy)||!slot.bundle?.batching?.model_context;
  }
  function checkReviewState(slot){
    const pack=slot.bundle,ai=slot.ai;
    if(slot.stale)return {label:"资料有变化，待重检",action:"请点击「开始检查」，按更新后的资料重新分析。"};
    if(legacyCheck(slot))return {label:"旧版结果，需重新检查",action:"请点击「开始检查」，生成当前流程的检查结果。"};
    if(!ai)return {label:"尚未完成 AI 分析",action:"请点击「开始检查」完成分析。"};
    const batches=(ai.batches||[]).filter(b=>b.status!=="split");
    if(!ai.validated){
      const invalid=batches.some(b=>b.status==="invalid");
      const incomplete=batches.some(b=>b.status==="failed"||b.status==="pending")||pack.batching?.unsplittable;
      return {label:invalid?"AI 结果校验未通过":incomplete?"AI 分析未完成":"AI 结果尚未通过校验",
        action:"请重新开始检查；如仍失败，请联系管理员。"};
    }
    if(ai.status!=="needs_review")return {label:"AI 分析已完成"};
    const codes=(pack.gaps||[]).map(g=>g.code||"");
    const facts=(pack.facts||[]).some(f=>f.state!=="known")||codes.some(c=>/^(metric_|comparability_)/.test(c));
    const policy=codes.some(c=>/^(policy_|rule_|relationship_|change_|required_clause_|entity_|exception_)/.test(c));
    return {label:facts&&policy?"资料与依据待核实":facts?"资料待核实":policy?"依据待核实":batches.length>1?"分批分析已完成，需综合核实":"分析已完成，需人工核实",
      action:facts&&policy?"请核对下方数据来源、统计口径及政策适用条件。":facts?"请核对下方数据来源和统计口径，必要时补充或更正资料。":policy?"请核实下方政策依据和适用条件。":"请结合下方材料与依据核实分析结论。"};
  }
  function renderReviewGaps(card,pack,legacy,foldKey){
    const categories=new Map([
      ["facts",{name:"指标与材料",hint:"展开查看具体指标，并在下方核对数据与材料来源；未取得有效值不一定是少上传了文件。",groups:new Map()}],
      ["policy",{name:"政策与规则",hint:"这些是政策效力、适用范围或关联关系的核实事项，需要核实依据，不能仅靠补传企业材料解决。",groups:new Map()}],
      ["system",{name:"系统处理",hint:"这些是处理过程中留下的限制或错误，请结合本次处理状态核对。",groups:new Map()}],
      ["other",{name:"其他核实事项",hint:"请核对以下事项及其对应对象。",groups:new Map()}]
    ]);
    const facts=new Map((pack.facts||[]).map(f=>[f.metric_id,f.name||f.metric_id]));
    const policies=new Map([...(pack.policy_evidence||[]),...(pack.policy_leads||[])].map(p=>[p.clause_id,p]));
    const conditions=new Map((pack.conditions||[]).map(c=>[c.condition_id,c]));
    const exceptions=new Map((pack.exceptions||[]).map(e=>[e.exception_id,e]));
    const relationships=new Map((pack.relationships||[]).map(r=>[r.relationship_id,r]));
    const archived=new Set();
    const policyName=id=>{const p=policies.get(id);return p?[p.title,p.source_location,id].filter(Boolean).join(" · "):id;};
    const metricName=id=>facts.get(id)||pack.metric_definitions?.[id]?.name||id;
    for(const gap of pack.gaps||[]){
      if(!gap.message)continue;
      if(legacy&&gap.code?.startsWith("budget_")){archived.add(gap.message);continue;}
      const kind=/^(metric_|comparability_)/.test(gap.code||"")?"facts":/^(budget_|semantic_|retrieval_)/.test(gap.code||"")?"system":/^(policy_|rule_|relationship_|change_|required_clause_|entity_|exception_)/.test(gap.code||"")?"policy":"other";
      const category=categories.get(kind),key=JSON.stringify([gap.code||"",gap.message.trim()]);
      if(!category.groups.has(key))category.groups.set(key,{message:gap.message.trim(),objects:new Map()});
      let object="本项检查";
      if(gap.metric_id)object=metricName(gap.metric_id);
      else if(gap.clause_id)object=policyName(gap.clause_id)+(gap.relationship_id?" · 关联记录 "+gap.relationship_id:"");
      else if(gap.condition_id){const c=conditions.get(gap.condition_id);object=c?[metricName(c.left_metric_id),metricName(c.right_metric_id)].filter(Boolean).join(" 与 "):gap.condition_id;}
      else if(gap.relationship_id){const r=relationships.get(gap.relationship_id);object=r?[policyName(r.from_id),policyName(r.to_id)].filter(Boolean).join(" → "):"关联记录 "+gap.relationship_id;}
      else if(gap.exception_id)object=exceptions.get(gap.exception_id)?.name||"例外记录 "+gap.exception_id;
      else if(gap.entity_id)object="适用主体 "+gap.entity_id;
      else if(gap.rule_id)object=pack.check.topic||gap.rule_id;
      // Deduplicate the same issue and source while retaining separate source records with equal labels.
      const identity=JSON.stringify([gap.metric_id,gap.clause_id,gap.condition_id,gap.relationship_id,gap.exception_id,gap.entity_id,gap.rule_id]);
      category.groups.get(key).objects.set(identity,object);
    }
    const active=[...categories.values()].filter(c=>c.groups.size);
    const count=c=>[...c.groups.values()].reduce((sum,g)=>sum+g.objects.size,0);
    if(active.length)card.append(el("p","material-note","待核实："+active.map(c=>`${c.name} ${count(c)} 项`).join("；")+"。同类原因已合并，可展开查看具体对象。"));
    for(const [kind,category] of categories){
      if(!category.groups.size)continue;
      const {details}=checkDisclosure(`${foldKey}:gaps:${kind}`,`${category.name}：${category.groups.size} 类问题 · ${count(category)} 项`,"material-card");
      details.append(el("p","muted",category.hint));
      for(const group of category.groups.values()){
        details.append(el("p","material-note",group.message));
        const list=el("ul","muted");for(const object of group.objects.values())list.append(el("li","",object));
        details.append(list);
      }
      card.append(details);
    }
    if(legacy&&pack.batching?.unsplittable&&!archived.size)archived.add("旧版分批记录：当时未能在预算内组织完整上下文。");
    return archived;
  }
  function renderChecks(){
    const root=$("coreCheckResult");root.replaceChildren();
    const scope=JSON.stringify([user()?.id,current?.id]);if(scope!==checkFoldScope){checkFolds.clear();checkFoldScope=scope;checkPage=0;}
    const progress=current&&checkProgress&&checkProgress.id===current.id&&(!checkProgress.complete||checkProgress.revision===current.revision)?checkProgress:null,checks=Object.values(current?.tax_checks||{}).filter(slot=>slot.bundle);
    const pages=Math.max(1,Math.ceil(checks.length/CHECK_PAGE_SIZE));checkPage=Math.max(0,Math.min(checkPage,pages-1));
    root.hidden=!progress&&!checks.length;if(root.hidden)return;
    root.append(el("h3","",progress?.error?"检查未完成":progress&&!progress.complete?"正在检查":"检查结果"));
    const message=progress?.error||progress?.message;
    const statusClass=progress?.error?"material-note":"muted";
    const status=el("p",message?statusClass:"muted core-material-hint",message||"以下为本任务已保存的检查结果。");
    status.setAttribute("role","status");root.append(status);
    if(progress?.total)root.append(el("p","muted",`本轮已完成 ${progress.done}/${progress.total} 项。未完成不等于通过。`));
    if(progress?.error&&progress.pending.length){
      const {details:pending}=checkDisclosure("pending",`尚未完成 ${progress.pending.length} 项（展开查看）`);
      const list=el("ul","muted");for(const name of progress.pending)list.append(el("li","",name));
      pending.append(list);root.append(pending);
    }
    if(progress?.error&&!progress.platformBlocked)root.append(button("重新读取最新任务",()=>{checkProgress=null;return action(()=>api(base+"/"+encodeURIComponent(current.id)));}));
    if(checks.length)renderReportActions(root);
    const legacyCount=checks.filter(slot=>slot.bundle&&legacyCheck(slot)).length;
    if(legacyCount)root.append(el("p","material-note",`已保存的检查中有 ${legacyCount} 项旧版结果，需点击「开始检查」重新生成。重新读取任务不会自动重算。`));
    const pager=position=>{
      const nav=el("nav","core-pagination core-check-pagination");nav.setAttribute("aria-label",`检查结果分页（${position}）`);
      const move=delta=>{checkPage+=delta;renderChecks();root.setAttribute("tabindex","-1");root.focus?.({preventScroll:true});root.scrollIntoView?.({block:"start"});};
      const previous=button("上一页",()=>move(-1)),next=button("下一页",()=>move(1));previous.disabled=checkPage===0;next.disabled=checkPage===pages-1;
      const description=el("span","muted",`共 ${checks.length} 项 · 第 ${checkPage+1}/${pages} 页 · ${checkPage*CHECK_PAGE_SIZE+1}–${Math.min((checkPage+1)*CHECK_PAGE_SIZE,checks.length)} 项`);
      nav.append(previous,description,next);return nav;
    };
    if(pages>1)root.append(pager("顶部"));
    for(const slot of checks.slice(checkPage*CHECK_PAGE_SIZE,(checkPage+1)*CHECK_PAGE_SIZE)){
      const pack=slot.bundle,ai=slot.ai;if(!pack)continue;
      const legacy=legacyCheck(slot);
      const review=checkReviewState(slot);
      const foldKey=`rule:${pack.check.rule_id}`,{details:card,close}=checkDisclosure(foldKey,`${pack.check.topic} · ${review.label}`,"material-card");
      if(review.action)card.append(el("p","muted",review.action));
      if(slot.stale)card.append(el("p","material-note","以下是历史结果，不能代表当前资料。请重新开始检查。"));
      if(legacy)card.append(el("p","material-note","这份结果生成于旧版检查流程，尚未按当前容量和分类批次重检。请点击「开始检查」重新生成；以下缺口为当时记录。"));
      if(!legacy&&ai&&(ai.reason||!ai.validated)){
        const {details:processing}=checkDisclosure(`${foldKey}:processing`,slot.stale?"历史处理详情":"处理详情");
        if(ai.reason&&!(pack.gaps||[]).some(g=>g.message===ai.reason))processing.append(el("p","material-note",ai.reason));
        if(!ai.validated&&!ai.reason&&!(ai.batches||[]).some(b=>b.reason))processing.append(el("p","muted","本次结果未记录具体失败原因。"));
        if(ai.batches?.length){
          const active=ai.batches.filter(b=>b.status!=="split"),total=Math.max(pack.batching.part_count,active.length);
          processing.append(el("p","muted",`分析批次：已完成 ${active.filter(b=>b.status==="completed").length}/${total} 批`));
          const labels={completed:"已完成",split:"容量不足，已自动细分",invalid:"结果校验未通过",failed:"分析失败",pending:"尚未分析"};
          for(const batch of ai.batches){
            const name=`批次 ${batch.part_number} · ${batch.category_name}${batch.group?" · "+batch.group:""}`;
            processing.append(el("p","muted",`${name} · ${labels[batch.status]||"状态待确认"}`));
            if(["failed","invalid"].includes(batch.status)&&batch.reason)processing.append(el("p","material-note",`${name}：${batch.reason}`));
          }
        }
        card.append(processing);
      }
      const assessments=legacy?checkDisclosure(`${foldKey}:assessments`,"历史分析说明（仅供追溯）").details:card;
      if(legacy&&ai?.assessments?.length)card.append(assessments);
      for(const item of ai?.batch_summary?.assessments||ai?.assessments||[]){
        assessments.append(el("p","",item.text));
        if(item.required_materials?.length)assessments.append(el("p","material-note","需补充或核实："+item.required_materials.join("；")));
      }
      const initialBatches=ai?.batch_results||[];
      const deltaBatches=ai?.agent_loop?.delta_batch_results||[];
      if(!legacy&&ai?.batch_summary&&(initialBatches.length>1||deltaBatches.length)){
        const evidenceBatches=[
          ...initialBatches.map((batch,index)=>[`第 ${index+1} 批`,batch.assessments]),
          ...deltaBatches.map(batch=>[`第 ${batch.round} 轮补检`,batch.assessments]),
        ].filter(([,items])=>items?.length);
        if(evidenceBatches.length){
          const {details:parts}=checkDisclosure(`${foldKey}:batch-evidence`,"各批分析与引用追溯");
          for(const [label,items] of evidenceBatches){
            parts.append(el("p","muted",label));
            for(const item of items)parts.append(el("p","",item.text));
          }
          card.append(parts);
        }
      }
      if(!legacy&&ai?.agent_loop?.rounds?.length){
        const loop=ai.agent_loop,supplements=loop.supplemental_clauses||[];
        const applicable=supplements.filter(item=>item.applicability==="applicable").length;
        const {details:trace}=checkDisclosure(`${foldKey}:agent-loop`,`自主检索规划轨迹 · ${loop.rounds_executed}/${loop.max_rounds} 轮 · ${loop.final_score} 分`);
        trace.append(el("p","material-note",`最终充分性得分：${loop.final_score} / 100 分（阈值 ${loop.score_threshold??85} 分）· 补检 ${supplements.length} 条，其中适用 ${applicable} 条`));
        trace.append(el("p","muted","停止原因："+(loop.stop_reason_label||loop.stop_reason||"已完成")));
        const checkNames={tax_type_aligned:"税种一致",core_behavior_covered:"核心行为覆盖",exceptions_grounded:"例外原文完备",cross_references_resolved:"引文关联补齐",supporting_clues_covered:"佐证线索覆盖"};
        for(const round of loop.rounds){
          const bd=round.score_breakdown||{};
          trace.append(el("p","",`第 ${round.round} 轮 · 总分 ${round.score} 分（程序 ${bd.deterministic??0}/60 + 清单 ${bd.checklist??0}/40）· ${round.decision==="continue"?"继续补检":"停止"}`));
          const flags=Object.entries(checkNames).map(([k,label])=>`${round.checklist?.[k]?"✓":"✗"} ${label}`).join(" · ");
          trace.append(el("p","muted","核对清单："+flags));
          for(const act of round.planned_actions||[]){
            const target=act.action==="expand_graph"?"扩展图谱关联条款":`检索政策「${act.query}」`;
            trace.append(el("p","muted",`规划动作：${target}${act.reason?" — "+act.reason:""}`));
          }
          if((round.planned_actions||[]).length||round.retrieved_count||round.added_clause_ids?.length||round.rejected_clause_ids?.length){
            const rs=round.rejection_summary||{},reasons=[rs.tax_type_mismatch&&`税种不符 ${rs.tax_type_mismatch}`,rs.out_of_period&&`期间不符 ${rs.out_of_period}`,rs.region_mismatch&&`地区不符 ${rs.region_mismatch}`].filter(Boolean);
            const reasonText=reasons.length?`（${reasons.join("、")}）`:"";
            trace.append(el("p","muted",`检索结果：候选 ${round.retrieved_count??0} 条 · 补检新增 ${round.added_clause_ids?.length||0} 条 · 淘汰 ${round.rejected_clause_ids?.length||0} 条${reasonText}`));
          }
        }
        card.append(trace);
      }
      const archived=renderReviewGaps(card,pack,legacy,foldKey);
      if(legacy&&ai?.reason)archived.add(ai.reason);
      if(archived.size){const {details:history}=checkDisclosure(`${foldKey}:history`,"旧版处理记录（仅供追溯）");for(const message of archived)history.append(el("p","muted",message));card.append(history);}
      const {details:facts}=checkDisclosure(`${foldKey}:facts`,"核对数据与材料来源");
      for(const fact of pack.facts||[]){
        facts.append(el("p","",`${fact.name}：${fact.state==="known"?amount(fact.value)+" "+(fact.unit||""):"待补充或核实"}`));
        for(const source of fact.source_ids||[]){
          const row=current.processing.records.find(r=>r.id===source),doc=current.documents.find(d=>d.id===(row?.source_file_id||source.replace(/^file:/,"")));
          if(doc)facts.append(el("p","muted",[doc.name,row?.source_position].filter(Boolean).join(" · ")));
        }
      }
      card.append(facts);
      const {details:basis}=checkDisclosure(`${foldKey}:basis`,"参考依据与核实事项");
      const seenBasis=new Set();
      for(const item of [...(pack.policy_evidence||[]),...(pack.policy_leads||[]),...(ai?.agent_loop?.supplemental_clauses||[])]){
        if(!item.clause_id||seenBasis.has(item.clause_id))continue;
        seenBasis.add(item.clause_id);
        const status={applicable:"适用",context_only:"仅作背景",needs_review:"待复核"}[item.applicability];
        const round=item.discovered_in_round?`第 ${item.discovered_in_round} 轮自主补检`:"";
        basis.append(el("p","",[item.title,item.document_no,status,round].filter(Boolean).join(" · ")),el("p","muted",item.text));
        if(/^https?:\/\//i.test(item.source_url||"")){const link=el("a","","查看原文");link.href=item.source_url;link.target="_blank";link.rel="noopener noreferrer";basis.append(link);}
      }
      card.append(basis,button("收起本项",close));root.append(card);
    }
    if(pages>1)root.append(pager("底部"));
    root.append(el("p","muted","AI 分析仅辅助核查，分析完成不代表检查通过。地方政策需确认企业所在地后核查。"));
    if(checks.length){const evidence=button("查看知识依据图谱",()=>continueCheck(current.id));evidence.disabled=busy;root.append(evidence);}
  }

  const enabled = () => ["org_admin", "accountant"].includes(user()?.role);
  const states = {needs_completion:"待补充或核对",ready_for_analysis:"资料已就绪，可继续核查",parsing:"正在解析"};
  const kinds = {account_balance:"科目余额表",vat_declaration:"增值税申报表",invoice_detail:"发票明细"};
  const materialNames={...kinds,supporting_material:"额外材料"};
  const json = value => ({method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(value)});
  const button = (text, fn) => {const n=el("button","btn re",text);n.type="button";n.onclick=fn;return n;};
  function clearScope(){regionTaskId=null;regionEdited=false;$("coreRegion").value="";$("coreRegion").setAttribute("aria-invalid","false");$("coreTaxpayerType").value="";$("coreTaxpayerType").setAttribute("aria-invalid","false");for(const id of Object.values(scopeIds))$(id).value="";rangeKind.value="custom";writePeriodInputs("");syncRange();$("coreClient").value="";scopeDirty=attempted=false;displayErrors({});}
  function reset() {reviewLink=null;clearTimeout(jobPoll);jobPoll=null;activeCheck?.abort();activeCheck=null;regionEdited=false;reportState=null;checkFolds.clear();checkFoldScope=null;checkPage=0;checkProgress=null;$("coreCheckResult").replaceChildren();$("coreCheckResult").hidden=true;$("coreActionStatus").replaceChildren();generation++;activeUpload?.abort();activeUpload=null;currentUpload?.finish(false);waitingUploads.splice(0).forEach(item=>item.finish(false));uploadRun=currentUpload=null;uploadsPaused=false;uploadStates.clear();uploadViews.clear();fileDetails.clear();current=null;busy=dirty=scopeDirty=attempted=false;closeCalendar();if(deleteDialog.open)deleteDialog.close("cancel");if(identityDialog.open)identityDialog.close("cancel");displayErrors({});renderIdentityCandidates();clients=[];$("coreClient").replaceChildren();$("coreTaskResult").replaceChildren();$("coreTaskHistory").replaceChildren();taskControls(false);if(formOwner!==user()?.id||!enabled())clearScope();formOwner=user()?.id;}
  async function action(fn, saving=false, uploading=false, regionForNewTask=null) {
    if(busy||!enabled())return;
    if(waitingUploads.length&&!uploading){showError("还有等待上传的文件，请先继续上传或清除待上传文件。");return;}
    if((dirty||scopeDirty&&current)&&!saving){showError("存在未保存的资料口径核对，请先保存后再补传、创建或读取任务。");return;}
    busy=true;taskControls(true);$("coreActionStatus").textContent="正在处理，请稍候…";
    const owner=user()?.id, ticket=generation, previousId=current?.id;
    try {const result=await fn();if(owner===user()?.id&&ticket===generation&&enabled()){if(previousId!==result.id){reviewLink=null;attempted=false;uploadStates.clear();if(regionForNewTask!==null){$("coreRegion").value=regionForNewTask;regionTaskId=result.id;regionEdited=false;}}current=result;rememberTask(result.id);dirty=false;scopeWrite();render();$("coreActionStatus").textContent="";taskControls(true);history().catch(error=>{if(owner===user()?.id&&ticket===generation)$("coreActionStatus").textContent="任务已更新，但历史列表未能刷新："+error.message;});return true;}}
    catch(error){if(owner===user()?.id&&ticket===generation){$("coreActionStatus").textContent=error.message;if(checkProgress?.id===current?.id&&!checkProgress.complete){checkProgress.error=error.message;}showError(error.message);}}
    finally{if(ticket===generation){busy=false;taskControls(false);renderChecks();scheduleProcessing();}}
  }
  async function removeCurrent(){
    if(busy||!current||user()?.role!=="org_admin")return;
    if(waitingUploads.length){showError("请先处理或清除等待上传的文件，再删除任务。");return;}
    const owner=user()?.id,ticket=generation,id=current.id,revision=current.revision;
    const approved=await confirmDelete(current.task.company_name||"待识别企业");
    if(!approved||busy||ticket!==generation||owner!==user()?.id||user()?.role!=="org_admin"||current?.id!==id)return;
    busy=true;$("coreTaskForm").disabled=true;$("coreTaskResult").querySelectorAll("button,input,select").forEach(n=>n.disabled=true);
    try{
      const result=await api(base+"/"+encodeURIComponent(id),{...json({expected_revision:revision,confirm:true}),method:"DELETE"});
      if(ticket!==generation||owner!==user()?.id||current?.id!==id)return;
      if(result.deleted!==true||result.id!==id)throw new Error("任务删除未完成，请重新读取后核对。");
      rememberTask(null);current=null;dirty=false;clearScope();render();$("coreTaskHistory").replaceChildren();await history();
    }catch(error){if(ticket===generation&&owner===user()?.id)showError(error.message);}
    finally{if(ticket===generation){busy=false;$("coreTaskForm").disabled=false;$("coreTaskResult").querySelectorAll("fieldset,button,input,select").forEach(n=>n.disabled=!!n.corePageDisabled);}}
  }
  async function removeFile(fileId,name){
    if(busy||!current||current.completion||user()?.role!=="org_admin")return;
    if(dirty||scopeDirty){showError("请先保存资料和检查区间，再删除材料。");return;}
    if(waitingUploads.length){showError("请先处理或清除等待上传的文件，再删除材料。");return;}
    const owner=user()?.id,ticket=generation,id=current.id,revision=current.revision;
    const approved=await confirmDelete(name,true);
    if(!approved||busy||ticket!==generation||owner!==user()?.id||current?.id!==id||user()?.role!=="org_admin")return;
    if(current.revision!==revision){showError("任务版本已变化，请重新读取后再删除材料。");return;}
    const ok=await action(()=>api(base+"/"+encodeURIComponent(id)+"/files/"+encodeURIComponent(fileId),{...json({expected_revision:revision,confirm:true}),method:"DELETE"}));
    if(ok&&ticket===generation&&owner===user()?.id){uploadStates.clear();paintUploads();}
  }
  $("coreCreateTask").onclick=()=>{if(dirty){showError("请先保存资料口径核对。");return;}attempted=false;displayErrors({});return action(()=>api(base,json({...scopeRead(),client_id:$("coreClient").value||null})),true,false,regionEdited?$("coreRegion").value:"");};
  function select(label, choices, value, caption=label) {
    const wrap=el("label","field",caption),input=el("select");input.setAttribute("aria-label",label);
    for(const [v,name] of choices){const o=el("option","",name);o.value=v;input.append(o);}input.value=value||"";wrap.append(input);return {wrap,input};
  }
  function field(label, type, value, caption=label) {const wrap=el("label",type==="checkbox"?"core-check":"field"),input=el("input");input.type=type;input.value=value||"";input.setAttribute("aria-label",label);if(type==="checkbox")wrap.append(input,el("span","",caption));else{wrap.append(el("span","",caption),input);}return {wrap,input};}
  // Format decimal strings without passing through Number (invoice identifiers and amounts can be long).
  function amount(value) {if(value===null||value===undefined||value==="")return "待识别";if(typeof value==="object")return "借方 "+amount(value.debit)+" / 贷方 "+amount(value.credit);return String(value).replace(/^([-+]?\d+)(\.\d+)?$/,(_,whole,fraction)=>whole.replace(/\B(?=(\d{3})+(?!\d))/g,",")+(fraction||""));}
  let reviewLink=null;
  async function prepareReview(task,change){
    const saved=await api(base+"/"+task.id+"/prepare",json({expected_revision:task.revision,...change}));
    const r=saved.reinspection,request=change.reinspection;
    if(saved.id!==task.id||!r||saved.revision<=task.revision||
      (request ? r.revision!==saved.revision||["file_id","record_id","field","dialog_id"].some(k=>r[k]!==request[k])
               : r.id!==change.confirm_review||r.status!=="confirmed")){
      throw new Error("未收到本次操作对应的复检结果，请重新读取任务。");
    }
    return change.confirm_review?updateChecks(saved):saved;
  }
  async function inspectField(doc,record,key,caption){
    const link=reviewLink?.task===current.id?reviewLink:null;
    const src=record.field_sources?.[key];
    const reason=prompt([doc.name,src?.extracted_source?.position||src?.position||record.source_position,caption,"请填写复检原因"].join(" · "),link?.question?.slice(0,300)||"")?.trim();
    if(!reason)return;
    const reinspection={file_id:doc.id,record_id:record.id,field:key,reason,...(link?{dialog_id:link.dialog_id}:{})};
    if(await action(()=>prepareReview(current,{reinspection}))){
      reviewLink=null;$("coreReviewResult")?.scrollIntoView({block:"center"});
    }
  }
  async function updateChecks(saved){
    if(Object.keys(saved.pending_reviews||{}).length){
      saved.reviewMessage="已保存，仍有待复核字段，暂未重检。";return saved;
    }
    if(!Object.keys(saved.tax_checks||{}).length)return saved;
    const url=base+"/"+saved.id;
    try{
      const result=await api(url+"/recheck",json({expected_revision:saved.revision}));
      const fresh=await api(url);
      fresh.reviewMessage="已重检 "+result.changed_rule_ids.length+" 项，沿用 "+result.reused_rule_ids.length+" 项。更新项如需 AI 分析，请点击开始检查。";
      return fresh;
    }catch(error){saved.reviewMessage="已保存，重检或刷新未完成，请重新读取任务。"+error.message;return saved;}
  }
  function renderReview(root){
    if(reviewLink?.task===current.id&&!current.completion){
      root.append(el("p","material-note","已关联提问 · "+reviewLink.question+"。展开对应材料，在该行「查看来源」中选择复检字段。"),
        button("取消关联",event=>{reviewLink=null;event.currentTarget.previousElementSibling.remove();event.currentTarget.remove();}));
    }
    const last=current.reinspection,pending=Object.values(current.pending_reviews||{});
    if(current.reviewMessage)root.append(el("p","material-note",current.reviewMessage));
    for(const r of [...pending,...(last&&!pending.some(p=>p.id===last.id)?[last]:[])]){
      const box=reviewCard(current,r,()=>action(()=>prepareReview(current,{confirm_review:r.id})));
      if(r.id===last?.id)box.id="coreReviewResult";
      root.append(box);
    }
  }
  function reviewCard(task,r,confirm){
    const active=!!task.pending_reviews?.[r.id];
    const box=el("section","material-card");
    box.append(el("h4","",r.status==="confirmed"?"已订正":active?r.result:"复检记录 · "+r.result),
      el("p","",[r.file,r.position,r.subject,r.label||r.field,r.unit].filter(Boolean).join(" · ")),
      el("p","",`原识别 ${amount(r.original)} · 复检前 ${amount(r.before)} · ${r.status==="unclear"||r.status==="conflict"?"无法确认":"复检 "+amount(r.candidate)+(r.delta!=null?" · 差额 "+amount(r.delta):"")}`),
      el("p","muted",[r.reason,r.method,archiveTime(r.confirmed_at||r.time),r.confirmed_name||r.confirmed_by||r.operator_name||r.operator,...Object.values(r.affected).map(topic=>"关联检查 "+topic)].join(" · ")));
    const a=el("a","btn re","查看原件");a.target="_blank";a.rel="noopener";
    a.href=base+"/"+task.id+"/originals/"+r.file_id+"?preview=true&position="+encodeURIComponent(r.position)+"#target";box.append(a);
    if(active&&!task.completion){
      if(r.status==="different"&&r.revision===task.revision)box.append(button("确认订正并重新核查",confirm));
      else box.append(el("p","material-note","请重新复检。原件不清或有冲突时，请排除该文件并补传清晰原件。"));
    }
    return box;
  }
  function recordTable(doc, options, reviewed, statuses, directions, prepared, corrections) {
    const wrap=el("div","core-records"),scroll=el("div","core-table-scroll"),table=el("table","core-record-table"),head=el("thead"),header=el("tr"),body=el("tbody");
    const invoice=doc.material_type==="invoice_detail",editable=invoice&&(doc.ticket_workbook||doc.name.toLowerCase().endsWith(".pdf"));
    if(doc.material_type==="vat_declaration")table.className+=" core-vat-table";
    const columns=invoice?[["票号 / 来源","invoice_no"],["开票日期","issue_date"],["购销方向","direction"],["不含税金额","amount_excluding_tax"],["税额","tax_amount"],["价税合计","amount_including_tax"]]:doc.material_type==="account_balance"?[["科目 / 来源","account_name"],["期初余额","opening_balance"],["本期借方","current_debit"],["本期贷方","current_credit"],["期末余额","closing_balance"]]:[["项目 / 来源","item_label"],["申报金额","declared_value"]];
    if(invoice&&!editable)columns.push(["红蓝字状态","red_letter_status"],["作废状态","void_status"]);
    const numeric=new Set(["amount_excluding_tax","tax_amount","amount_including_tax","opening_balance","current_debit","current_credit","closing_balance","declared_value"]);
    const labels=[...columns.map(([name])=>name),...(editable?["红蓝字状态","作废状态"]:[])];
    for(const [index,name] of labels.entries()){const th=el("th",numeric.has(columns[index]?.[1])?"core-number":"",name);th.setAttribute("scope","col");header.append(th);}head.append(header);table.append(head,body);table.setAttribute("aria-label",doc.name+" 解析候选记录");scroll.append(table);wrap.append(scroll);
    const rows=doc.records.map(record=>{
      const row=el("tr"),fields=[],source=el("details","core-record-source");
      source.append(el("summary","","查看来源"),el("p","muted",record.source_position||"来源位置待识别"));
      if(Object.keys(record.manual_corrections||{}).length)source.append(el("p","muted","人工修正已保存；原件和原识别值保留。"));
      const invalidate=()=>{dirty=true;reviewed.input.checked=false;reviewed.updateState();};
      const targets=[];
      function inlineField(key,caption,side=null){
        if(!side)targets.push([key,caption]);
        const extracted=Object.hasOwn(record.parsed_values||{},key)?record.parsed_values[key]:record[key];
        const original=(side?extracted?.[side]:extracted)??"",saved=(side?record[key]?.[side]:record[key])??"";
        const label=caption+(side?(side==="debit"?"（借方）":"（贷方）"):""),input=el("input","core-cell-input");
        const display=value=>value===""||value===null||value===undefined?"":numeric.has(key)?amount(value):String(value);
        input.type=key==="issue_date"?"date":"text";input.value=display(saved);input.placeholder="待识别";
        input.setAttribute("aria-label",doc.name+" · "+record.source_position+" "+label+"修正");input.title="对照原件直接修改，保存核对后生效";
        if(numeric.has(key))input.inputMode="decimal";
        const read=()=>numeric.has(key)?input.value.replace(/[,，]/g,""):input.value;
        const proof=el("p","muted"),refreshProof=()=>{proof.replaceChildren(el("span","",label+" · 原识别值："),el("span","",display(original)||"未识别"));
          if(String(saved)!==String(original))proof.append(el("span",""," · 已保存修正："),el("span","",display(saved)||"留空"));
          if(read()!==String(saved))proof.append(el("span",""," · 未保存修正："),el("span","",display(read())||"留空"));};
        input.addEventListener("focus",()=>{if(numeric.has(key)){input.value=read();input.select?.();}});
        input.addEventListener("blur",()=>{input.value=display(read());});
        input.addEventListener("input",()=>{invalidate();refreshProof();});source.append(proof);refreshProof();
        const info=record.field_sources?.[key],quote=info?.extracted_source?.quote||info?.quote;
        if(quote)source.append(el("p","muted","识别引文："+quote));
        fields.push({key,side,input,original,read,restore:()=>{input.value=display(original);refreshProof();}});return input;
      }
      for(const [index,[name,key]] of columns.entries()){
        const value=record[key],cell=el("td",numeric.has(key)?"core-number":"");cell.setAttribute("data-label",name);
        if(key==="direction"){
          const automatic=Object.hasOwn(record,"automatic_direction")?record.automatic_direction:prepared.get(record.id)?.direction??record.direction;
          const label=({input:"进项",output:"销项","进项":"进项","销项":"销项"})[automatic]||"待核对";
          const choice=select(doc.name+" · "+record.source_position+" · "+(record.invoice_no||"票号待核对")+" 购销方向",[["","自动 · "+label],["input","进项"],["output","销项"]],options.invoice_directions?.[record.id],"");
          choice.input.className="core-direction-select";choice.input.title="默认自动判断；可仅核对本条发票，保存后生效。";
          choice.input.addEventListener("change",()=>{dirty=true;reviewed.input.checked=false;reviewed.updateState();});
          cell.append(choice.wrap);directions.push({id:record.id,input:choice.input});
        }else if(doc.parse_fingerprint&&(numeric.has(key)||["invoice_no","issue_date","account_name","item_label"].includes(key))){
          const caption=({invoice_no:"票号",account_name:"科目名称",item_label:"申报项目"})[key]||name;
          if(value&&typeof value==="object")for(const side of ["debit","credit"]){const label=el("label","core-cell-balance");label.append(el("span","",side==="debit"?"借方":"贷方"),inlineField(key,caption,side));cell.append(label);}
          else cell.append(inlineField(key,caption));
        }else cell.append(el("span","",numeric.has(key)?amount(value):value===null||value===undefined||value===""?"待识别":String(value)));
        if(index===0)cell.append(source);row.append(cell);
      }
      if(doc.parse_fingerprint){
        const extra=invoice?[["销售方税号","seller_tax_no"],["购买方税号","buyer_tax_no"]]:doc.material_type==="account_balance"?[["科目编码","account_code"]]:[["栏次编码","item_key"],["金额栏次","column_scope"]];
        for(const [caption,key] of extra){const label=el("label","core-cell-source-field");label.append(el("span","",caption),inlineField(key,caption));source.append(label);}
        if(targets.length){
          const pick=el("select");pick.setAttribute("aria-label","复检字段");
          for(const type of ["input","change"])pick.addEventListener(type,event=>event.stopPropagation());
          for(const [key,caption] of targets){const opt=el("option","",caption);opt.value=key;pick.append(opt);}
          source.append(pick,button("复检原件",()=>inspectField(doc,record,pick.value,pick.selectedOptions[0].textContent)));
        }
        source.append(button("恢复本条识别值",()=>{for(const f of fields)f.restore();invalidate();}));corrections.push({id:record.id,fields});
      }else source.append(el("p","material-note","此材料为旧版识别结果，请先点击下方“保存核对并重新整理资料”，完成后即可在表格中修改。"));
      if(editable){
        const prefix=doc.name+" · "+record.source_position+" · "+(record.invoice_no||"票号待核对"),confirmed=options.invoice_statuses?.[record.id]||{},parsed=record.parsed_invoice_statuses||record;
        const red=select(prefix+" 红蓝字状态",[["","待核实"],["蓝字","蓝字"],["红字","红字"]],confirmed.red_letter_status||parsed.red_letter_status,"");
        const voided=select(prefix+" 作废状态",[["","待核实"],["正常","正常"],["未作废","未作废"],["作废","作废"],["已作废","已作废"]],confirmed.void_status||parsed.void_status,"");
        for(const [i,f] of [red,voided].entries()){const cell=el("td");cell.setAttribute("data-label",labels[columns.length+i]);cell.append(f.wrap);row.append(cell);f.input.addEventListener("change",()=>{reviewed.input.checked=false;reviewed.updateState();});}statuses.push({id:record.id,red,voided});
      }
      return row;
    });
    let page=0;const size=10,pages=Math.max(1,Math.ceil(rows.length/size)),pager=el("div","core-pagination"),description=el("span","muted"),previous=button("上一页",()=>{page--;draw();}),next=button("下一页",()=>{page++;draw();});description.setAttribute("aria-live","polite");
    function draw(){body.replaceChildren(...rows.slice(page*size,(page+1)*size));description.textContent=rows.length?`${page*size+1}–${Math.min((page+1)*size,rows.length)} / ${rows.length} 条 · 第 ${page+1} / ${pages} 页`:"尚未识别到记录，请查看来源说明并核对原件。";previous.disabled=previous.corePageDisabled=page===0;next.disabled=next.corePageDisabled=page>=pages-1;}
    pager.append(description);if(pages>1)pager.append(previous,next);wrap.append(pager);draw();return wrap;
  }
  function renderDedup(root){
    const result=current.processing?.deduplication;if(!result)return;
    const counts=result.counts,box=el("section","material-card");
    box.append(el("h4","","自动去重核对"),el("p","",`本次 ${counts.total} 条 · 新增 ${counts.new} 条 · 历史已有 ${counts.historical_duplicate} 条 · 本次重复 ${counts.task_duplicate} 条 · 版本冲突 ${counts.conflict} 条 · 身份信息不足 ${counts.unverified} 条`),
      el("p","muted","重复来源会保留，本次计算只取一份。历史已有记录仍可用于本次检查；已完成报告保持原版本。不同覆盖期间的余额表、申报表不能直接相加。"));
    const detail=el("details"),summary=el("summary","","查看去重明细与历史来源"),list=el("div");detail.append(summary,list);box.append(detail);root.append(box);
    const labels={new:"新增",historical_duplicate:"历史已有，本次保留",task_duplicate:"本次重复，只计一次",conflict:"版本冲突，待核对",unverified:"身份信息不足，未自动合并",superseded:"已采用其他版本"};
    const valueLabels={issue_date:"开票日期",amount_excluding_tax:"不含税金额",tax_amount:"税额",amount_including_tax:"价税合计",red_letter_status:"红蓝字状态",void_status:"作废状态",opening_balance:"期初余额",current_debit:"本期借方",current_credit:"本期贷方",closing_balance:"期末余额",declared_value:"申报数值",unit:"单位"};
    const valuesText=record=>Object.entries(valueLabels).filter(([key])=>record&&key in record).map(([key,label])=>{
      const value=record[key],text=value&&typeof value==="object"?`借方 ${value.debit??"未取得"}，贷方 ${value.credit??"未取得"}`:value??"未取得";
      return `${label}：${text}`;
    }).join("；");
    let shown=0;
    const more=button("继续查看去重明细",()=>paint());
    function paint(){
      for(const entry of result.records.slice(shown,shown+50)){
        const row=el("div","core-dedup-record"),doc=current.documents.find(d=>d.id===entry.file_id),record=current.processing.records.find(r=>r.id===entry.source_record_id);
        row.append(el("p","",`${doc?.name||entry.file_id} · ${entry.position||"位置待核对"} · ${labels[entry.status]||entry.status}`));
        if(entry.status==="conflict"){
          row.append(el("p","muted","本条记录 · "+valuesText(record)));
        }
        for(const source of entry.historical_sources||[]){
          row.append(el("p","muted",`${source.completed?"已完成任务":"历史任务"} · ${(source.period||[]).join(" 至 ")} · ${source.file_name||"历史文件"} · ${source.position||""}${entry.status==="conflict"?" · "+valuesText(source.values):""}`),
            button("打开来源任务",()=>{if(dirty||scopeDirty){showError("请先保存当前修改，再查看来源任务。");return;}return openTask(source.task_id);}));
        }
        if(entry.status==="conflict"&&!current.completion){
          const choose=button("采用本条记录的版本",()=>{
            if(dirty||scopeDirty){showError("请先保存当前修改，再核对冲突版本。");return;}
            choose.disabled=true;
            const confirm=button("已核对原件，确认采用此版本",()=>action(()=>api(base+"/"+encodeURIComponent(current.id)+"/deduplication/resolve",json({expected_revision:current.revision,source_record_id:entry.source_record_id,expected_versions:entry.conflict_versions,confirm:true}))));
            const cancel=button("取消采用",()=>{confirm.disabled=true;cancel.disabled=true;choose.disabled=false;});row.append(confirm,cancel);
          });row.append(choose);
        }
        list.append(row);
      }
      shown=Math.min(shown+50,result.records.length);more.hidden=shown>=result.records.length;
    }
    paint();detail.append(more);
  }
  function uploadControl(kind,name){
    const pick=el("input");pick.type="file";pick.multiple=true;
    pick.accept=kind==="supporting_material"?".xlsx,.xls,.csv,.tsv,.pdf,.png,.jpg,.jpeg,.tif,.tiff":kind==="invoice_detail"?".xlsx,.xls,.xml,.pdf":".xlsx,.xls,.pdf";pick.setAttribute("aria-label",name+"上传");
    pick.coreUploadPicker=true;pick.onchange=()=>{const files=Array.from(pick.files);pick.value="";return queueUpload(kind,files);};
    const status=el("div","core-upload-status"),bar=el("progress"),statusText=el("p");status.hidden=true;status.dataset.phase="idle";
    bar.max=100;bar.value=0;bar.setAttribute("aria-label",name+"文件传输进度");statusText.setAttribute("role","status");statusText.setAttribute("aria-live","polite");
    const waiting=el("p","core-upload-waiting"),controls=el("div","core-upload-queue-actions"),resume=button("读取任务并继续上传",resumeUploads),remove=button("清除待上传",()=>clearWaiting(kind));
    waiting.setAttribute("role","status");resume.coreUploadQueueControl=remove.coreUploadQueueControl=true;controls.append(resume,remove);
    status.append(bar,statusText,waiting,controls);uploadViews.set(kind,{root:status,bar,text:statusText,waiting,controls,resume});paintUpload(kind);
    const upload=el("div","core-upload-control");pick.disabled=busy&&!uploadRun;upload.append(pick,status);
    return upload;
  }
  function uploadedFiles(kind,name){
    const files=(current.files||[]).filter(file=>!file.deleted_at&&(current.source_options[file.id]?.material_type||current.documents.find(doc=>doc.id===file.id)?.material_type)===kind);
    const wrap=el("div","core-uploaded-files");wrap.append(el("p","muted",`已上传 ${files.length} 份。`));
    if(!files.length)return wrap;
    const list=el("ul");list.setAttribute("aria-label",name+"已上传文件");
    for(const file of files){
      const doc=current.documents.find(item=>item.id===file.id),options=current.source_options[file.id]||{},filename=options.original_name||doc?.name||file.name;
      const row=el("li"),title=el("p","core-uploaded-name",filename),actions=el("div","core-uploaded-actions");
      const processing=fileJob(file.id),labels={queued:"排队中",running:"处理中",failed:"处理失败，可重试",superseded:"任务版本已变化"};
      const state=options.excluded?"已排除":labels[processing?.state]||(!doc?"待解析":doc.issues?.length?"处理成功，待核对":options.source_reviewed?"处理成功，已人工核对":"处理成功，待核对");
      row.append(title,el("p","muted",`${file.size?Math.max(1,Math.ceil(file.size/1024))+" KB · ":""}${state}`));
      if(doc){const inspect=button("查看解析",()=>{const detail=fileDetails.get(file.id);if(!detail)return;detail.open=true;checkFolds.set("document:"+file.id,true);detail.children[0]?.focus?.();detail.scrollIntoView?.({block:"start",behavior:"smooth"});});inspect.setAttribute("aria-label","查看解析："+filename);actions.append(inspect);}
      const href=base+"/"+encodeURIComponent(current.id)+"/originals/"+encodeURIComponent(file.id);
      if(/\.(xlsx?|pdf|png|jpe?g)$/i.test(filename)){const preview=el("a","btn re","查看原件");preview.href=href+"?preview=true";preview.target="_blank";preview.rel="noopener noreferrer";preview.setAttribute("aria-label","查看原件："+filename);actions.append(preview);}
      const download=el("a","btn re","下载");download.href=href;download.setAttribute("aria-label","下载材料："+filename);actions.append(download);
      if(user()?.role==="org_admin"){const remove=button("删除",()=>removeFile(file.id,filename));remove.setAttribute("aria-label","删除材料："+filename);remove.className+=" core-uploaded-delete";actions.append(remove);}
      row.append(actions);list.append(row);
    }
    wrap.append(list);return wrap;
  }
  function render() {
    uploadViews.clear();fileDetails.clear();
    const root=$("coreTaskResult");root.replaceChildren();renderIdentityCandidates();renderChecks();if(!current)return;
    renderJobProgress();
    const task=current.task,p=current.processing,prepared=new Map(p.records.map(r=>[r.id,r])),parsedCount=current.documents.reduce((sum,d)=>sum+d.records.length,0),scopePending=Object.keys(current.scope_errors||{}).length>0;
    const rangeLabels={month:"按月",quarter:"按季度",year:"按年度",custom:"自定义起止日"};
    root.append(el("h3","",`${task.company_name||"待识别企业"} · ${task.tax_no||"税号待填写"}`),el("p","muted",`${task.start_date||"起始日待确认"} 至 ${task.end_date||"终止日待确认"} · ${rangeLabels[task.range_kind||current.range_kind]||""}`),
      el("p",p.status==="ready_for_analysis"?"":"material-note",states[p.status]||p.status),el("p","muted core-material-hint",Object.keys(current.tax_checks||{}).length?"检查结果见上方；资料更新后需重新检查。":"资料已保存。核对后点击开始检查，自动检索依据并进行 AI 辅助分析。"));
    renderReview(root);renderDedup(root);
    if(current.completion){
      const archived=current.completion;
      const actions=el("div","core-actions");
      actions.append(button("重新打开任务",()=>{const reason=prompt("请填写重新打开任务的原因")?.trim();if(reason)return action(()=>api(base+"/"+encodeURIComponent(current.id)+"/reopen",json({expected_revision:current.revision,reason})));}),
        button("重新读取任务",()=>action(()=>api(base+"/"+encodeURIComponent(current.id)))));
      root.append(el("p","material-note",`已完成并归档 · 报告 V${archived.report_version} · ${archiveTime(archived.completed_at)}`),
        el("p","muted","本次任务已结束，材料与报告已保留。归档不代表检查通过；需要补传或重检时请先重新打开任务。"),
        actions);
      if(current.documents.length){
        const originals=el("section","core-archive-originals"),links=el("div","core-archive-downloads");
        originals.append(el("h4","","已保留的原件"));
        for(const doc of current.documents){const link=el("a","btn re","下载原件 · "+doc.name);link.href=base+"/"+encodeURIComponent(current.id)+"/originals/"+encodeURIComponent(doc.id);links.append(link);}
        originals.append(links);root.append(originals);
      }
      return;
    }
    const actions=el("div","core-actions");actions.append(button("重新读取任务",()=>action(()=>api(base+"/"+current.id))));
    actions.append(button("保存企业与检查区间",()=>{if(dirty){showError("请先保存资料口径核对，再保存企业与检查区间。");return;}return action(()=>saveScope(),true);}));
    const next=button("开始检查",startCheck);actions.append(next);root.append(el("p","muted core-material-hint","开始检查前，请确保各资料栏上传的文件与对应资料类型一致。"),actions,el("p","muted core-material-hint","点击开始检查后，自动检索知识依据、整理材料上下文并调用已配置的 AI，在本页展示结果。"));
    if(user()?.role==="org_admin"){const remove=button("删除本次任务",removeCurrent);remove.style.color="var(--red,#b42318)";actions.append(remove);}
    const origins=task.scope_origins||{};for(const [key,origin] of Object.entries(origins))if(origin.kind==="file"&&["company_name","tax_no"].includes(key))root.append(el("p","muted",`${{company_name:"企业名称",tax_no:"税号"}[key]}已从文件读取：${(origin.sources||[]).map(s=>`${current.documents.find(d=>d.id===s.file_id)?.name||s.file_id} · ${s.position}`).join("；")}，请核对后开始检查。`));
    displayErrors(attempted?current.scope_errors||{}:Object.fromEntries(Object.entries(current.scope_errors||{}).filter(([key])=>scopeRead()[key])));
    const saved=Object.values(current.tax_checks||{});
    if(saved.length){
      const staleCount=saved.filter(slot=>slot.stale).length;
      const staleNote=staleCount?"，"+staleCount+" 项因资料变化待重检":"";
      root.append(el("p","material-note","已保存 "+saved.length+" 项核查"+staleNote+"。结果见上方。"));
    }
    const slots=el("div","core-slots");
    for(const [kind,name] of Object.entries(kinds)) {
      const card=el("section","material-card");card.append(el("h4","",name+"（必传）"));
      card.append(el("p","muted",kind==="account_balance"?"Excel / PDF 科目汇总余额；不是逐笔明细账。":kind==="vat_declaration"?"Excel / PDF 主表及适用附表，可多文件合并期间。":"Excel / PDF 发票 / 数电 XML，须覆盖进销项；按开具日期统计。"));
      card.append(uploadControl(kind,name),uploadedFiles(kind,name));slots.append(card);
    }
    root.append(slots);
    const supporting=el("section","core-supporting");supporting.setAttribute("aria-label","额外材料（选传）");
    supporting.append(el("h4","","额外材料（选传）"),el("p","muted core-material-hint","补充合同、凭证、业务说明等佐证材料，归入当前任务。支持 PDF、Excel、CSV/TSV 和图片，可多次追加。"),
      uploadControl("supporting_material","额外材料"),uploadedFiles("supporting_material","额外材料"),el("p","muted core-material-hint","额外材料不替代上方三类核心资料；补传后请核对内容并重新检查。"));
    root.append(supporting);
    const excluded=(current.files||[]).filter(file=>current.source_options[file.id]?.excluded&&!file.deleted_at);
    if(excluded.length){const box=el("section","material-card");box.append(el("h4","","已排除的资料（原件保留，可恢复）"));for(const file of excluded){const options=current.source_options[file.id];box.append(el("p","muted",options.original_name),button("恢复资料："+options.original_name,()=>{
        const change_reason=prompt("请填写恢复材料的原因")?.trim();
        if(change_reason)return action(async()=>updateChecks(await api(base+"/"+current.id+"/prepare",json({expected_revision:current.revision,change_reason,source_options:{[file.id]:{excluded:false,ocr:true}},mapping_mode:"ai"}))));
      }));}root.append(box);}
    const review=el("fieldset");review.disabled=busy;
    review.addEventListener("input",()=>{dirty=true;});review.addEventListener("change",()=>{dirty=true;});
    review.append(el("legend","","资料口径核对"),el("p","muted core-material-hint","一致的文件识别信息会自动填入，请对照原件核对，发现错误可直接修改。表格单元格留空表示缺失，不当作零。人工修正不改写原件，原识别值保留在“查看来源”。一个文件的统一口径会应用到其所有工作表。所有材料须在所选检查区间内；区间外或日期无法识别的记录会保留原值与来源位置，但不纳入本次检查。"));
    const applicable=field("本期适用附表名称（以分号分隔）","text",(task.applicable_forms||[]).join("；"));
    const scopeKnown=field("已核实本期适用附表清单（如无适用附表，也须明确确认）","checkbox","");scopeKnown.input.checked=task.applicable_forms!==null;
    const formScope=el("details","core-metadata");formScope.append(el("summary","","申报附表适用范围（核对申报表时填写）"),applicable.wrap,scopeKnown.wrap);
    review.append(el("p","core-candidate-count",`已解析候选 ${parsedCount} 条`),el("p","muted core-material-hint",scopePending?"先核对下方文件候选，并补全企业与检查区间，再整理标准记录；候选条数不代表资料已齐全。":"下方按文件展示解析候选，尚需核对原件；标准记录、重复来源和检查区间以整理结果为准。"));
    const editors=[];
    for(const doc of current.documents){
      const card=el("details","core-document"),options=current.source_options[doc.id]||{},meta=options.confirmed_metadata||{};
      fileDetails.set(doc.id,card);
      const foldKey="document:"+doc.id;card.open=checkFolds.get(foldKey)===true;
      const heading=el("summary","core-document-heading"),supporting=doc.material_type==="supporting_material";
      heading.append(el("span","core-file-name",doc.name),el("span","core-file-state",`${materialNames[doc.material_type]} · ${supporting?(doc.excerpts||[]).length+" 处文字来源":doc.records.length+" 条候选"} · ${options.source_reviewed?"已人工核对":"待核对"}`));card.append(heading);
      const syncFold=()=>{checkFolds.set(foldKey,card.open);heading.setAttribute("aria-expanded",String(card.open));};
      heading.onclick=event=>{event.preventDefault();card.open=!card.open;syncFold();};
      card.addEventListener("toggle",event=>{if(event.target===card&&card.isConnected)syncFold();});syncFold();
      const content=el("div","core-document-body"),download=el("a","btn re","下载原件");download.href=base+"/"+current.id+"/originals/"+doc.id;content.append(download);card.append(content);
      if(supporting){
        content.append(el("p","muted","文字或 OCR 候选仅作佐证，请核对内容、企业与期间。"));
        const reviewed=field(doc.name+" 已对照原件核实额外材料内容与本次任务的关联","checkbox","","已对照原件核实内容与本次任务的关联");reviewed.input.checked=!!options.source_reviewed;
        const exclude=field(doc.name+" 排除此资料（原件与历史版本保留）","checkbox","","排除此资料（原件与历史版本保留）");exclude.input.checked=!!options.excluded;
        reviewed.input.addEventListener("change",()=>{heading.children[1].textContent=`额外材料 · ${(doc.excerpts||[]).length} 处文字来源 · ${reviewed.input.checked?"已人工核对":"待核对"}`;});
        content.append(reviewed.wrap,exclude.wrap);
        for(const excerpt of doc.excerpts||[]){const source=el("details");source.append(el("summary","",excerpt.source_position+(excerpt.origin==="ocr_candidate"?" · OCR 候选":"")),el("p","core-supporting-text",excerpt.text));content.append(source);}
        for(const problem of doc.issues||[])content.append(el("p","material-note",[problem.message,problem.source_position].filter(Boolean).join(" · ")));
        content.append(el("p","core-checksum",`SHA-256 ${doc.sha256}`));review.append(card);editors.push({id:doc.id,exclude,reviewed,supporting:true});continue;
      }
      const metadata=el("details","core-metadata");metadata.append(el("summary","","文件口径与排除设置（选填）"),el("p","muted","识别值一致时自动填入，人工修改优先。留空沿用各条记录的识别值。"));
      const grid=el("div","material-company"+(doc.material_type==="invoice_detail"?" core-invoice-metadata":""));
      const unit=select(doc.name+" 确认单位",[["","沿用识别值"],["元","元"],["千元","千元"],["万元","万元"],["亿元","亿元"]],meta.unit,"金额单位");
      const start=field(doc.name+" 确认覆盖起始日","date",meta.period_start,"覆盖起始日"),end=field(doc.name+" 确认覆盖终止日","date",meta.period_end,"覆盖终止日");
      const form=select(doc.name+" 确认表单类型",[["","沿用识别值"],["main","主表"],["supplement","附表"]],meta.form_type,"表单类型");
      grid.append(unit.wrap,start.wrap,end.wrap);if(doc.material_type==="vat_declaration")grid.append(form.wrap);
      const exclude=field(doc.name+" 排除此资料（原件与历史版本保留）","checkbox","","排除此资料（原件与历史版本保留）");exclude.input.checked=!!options.excluded;metadata.append(grid,exclude.wrap);content.append(metadata);
      const reviewed=field(doc.name+" 已对照原页核实提取候选的字段、金额、购销方和所属期","checkbox","","已对照原页核实字段、金额、购销方和所属期");reviewed.input.checked=!!options.source_reviewed;
      reviewed.updateState=()=>{heading.children[1].textContent=`${kinds[doc.material_type]} · ${doc.records.length} 条候选 · ${reviewed.input.checked?"已人工核对":"待核对"}`;};reviewed.input.addEventListener("change",reviewed.updateState);
      const originalParts=doc.parts.map(part=>({...part,...part.parsed_metadata}));
      const metadataLabels=[];
      for(const [key,label,valid,apply] of [
        ["unit","单位",value=>["元","千元","万元","亿元"].includes(value),value=>{if(!meta.unit)unit.input.value=value;}],
        ["period","期间",value=>Array.isArray(value)&&value.length===2&&value.every(d=>/^\d{4}-\d{2}-\d{2}$/.test(d))&&value[0]<=value[1],value=>{if(!meta.period_start&&!meta.period_end)[start.input.value,end.input.value]=value;}],
        ...(doc.material_type==="vat_declaration"?[["form_type","表单类型",value=>["main","supplement"].includes(value),value=>{if(!meta.form_type)form.input.value=value;}]]:[])
      ]){
        const values=new Map();let missing=false;
        for(const part of originalParts){const value=part[key];if(valid(value))values.set(JSON.stringify(value),value);else missing=true;}
        if(values.size===1&&!missing){
          const value=[...values.values()][0];apply(value);
          metadataLabels.push(label+"："+(Array.isArray(value)?value.join(" 至 "):({main:"主表",supplement:"附表"}[value]||value)));
        }else metadataLabels.push(label+"："+(values.size>1?"多个识别值，不统一填入":values.size?"部分来源未识别，不统一填入":"未识别"));
      }
      metadata.append(el("p","muted","原识别信息 · "+metadataLabels.join("；")));
      const statuses=[],directions=[],corrections=[];
      if(doc.material_type==="invoice_detail"&&(doc.ticket_workbook||doc.name.toLowerCase().endsWith(".pdf"))){
        content.append(el("p","material-note","票面未记载的红蓝字、作废状态须逐票核实；留空会保留资料缺口。单张发票不能证明整期进销项齐全。"));
      }
      content.append(el("p","muted","金额按原单位修改，原值与修正见「查看来源」。修改后请重新勾选核对并保存。"),recordTable(doc,options,reviewed,statuses,directions,prepared,corrections));
      content.append(reviewed.wrap);
      for(const f of [unit,start,end,form])f.input.addEventListener("change",()=>{reviewed.input.checked=false;reviewed.updateState();});
      const parts=el("details"),summary=el("summary","","识别到的来源口径");parts.append(summary);
      parts.append(el("p","core-checksum",`SHA-256 ${doc.sha256}`));
      for(const part of originalParts)parts.append(el("p","muted",`${part.name} · ${{main:"主表",supplement:"附表"}[part.form_type]||"表单类型待核对"} · ${part.period?.join(" 至 ")||"期间未识别"} · ${part.unit||"单位未识别"}`));content.append(parts);
      review.append(card);editors.push({id:doc.id,unit,start,end,form,exclude,reviewed,statuses,directions,corrections,ocr:doc.records.length?options.ocr!==false:true,fingerprint:doc.parse_fingerprint});
    }
    review.append(formScope);
    let readVAT=null;
    const vatRows=(current.processing.records||[]).filter(r=>r.material_type==="vat_declaration"&&r.field_sources?.declared_value||r.material_type==="business_metric"&&r.audit_id&&r.metric_name==="增值税.销售额"&&r.field_sources?.value);
    if(vatRows.length){
      const saved=current.vat_review_current?current.check_reviews?.["VAT-R01"]||{}:{},inputs={};let touched=false;
      const panel=el("details","core-metadata");panel.open=!current.vat_review_current;
      panel.append(el("summary","","增值税销售额取数与可比口径"),el("p","muted","选择与销项发票比较的申报原表记录，核实表单版本、纳税人类型及调整口径。未知时留空，本项会保留待核对；这不代表政策适用性已获批准。"));
      function add(key,label,kind="text",choices){const control=choices?select(label,choices,saved[key]||""):field(label,kind,saved[key]||"");if(kind==="checkbox")control.input.checked=saved[key]===true;control.input.maxLength=key==="basis"?500:200;inputs[key]=control.input;control.input.addEventListener("change",()=>{touched=true;dirty=true;});panel.append(control.wrap);return control.input;}
      add("mapping_record_id","申报销售额原表记录","text",[["","请选择已核实的申报记录"],...vatRows.map(r=>[r.id,r.material_type==="business_metric"?`已关联完整底稿 · ${r.metric_name} · ${r.value} · ${r.source_position}`:`${r.form_name||"申报表"} · ${r.item_label||r.item_key||"项目待核对"} · ${r.column_scope||r.field_sources.declared_value.source_label||"列待核对"} · ${r.declared_value??"缺失"} · ${r.source_position||""}`])]);
      add("form_revision","申报表版本（已核实）");add("taxpayer_category","纳税人类型（已核实）");add("basis","口径核对依据");add("comparable","两侧统计口径已核对可比","checkbox");
      add("zero_proof_file_id","零发生额证明原件（仅无票时）","text",[["","未提供零发生额证明"],...current.documents.filter(d=>d.material_type==="invoice_detail"&&!d.records.length).map(d=>[d.id,d.name])]);
      readVAT=()=>touched?Object.fromEntries(Object.entries(inputs).map(([key,node])=>[key,key==="comparable"?node.checked:node.value.trim()])):null;
      review.append(panel);
    }
    let readPolicy=null;
    if(policyCatalog&&policyUI()){
      const policy=el("details","core-policy"),panel=el("div");policy.append(el("summary","","政策条件（选填）"),panel);review.append(policy);
      readPolicy=policyUI().editor(panel,policyCatalog,current.policy_input,current.policy_assessment,()=>{dirty=true;},()=>{dirty=true;},()=>{});
      panel.append(el("p","muted",`目录来源核对截至 ${policyCatalog.checked_as_of}；政策条件与本任务资料版本绑定，单独复核，不替代知识图谱的规则审核。`));
      if(current.policy_error)panel.append(el("p","material-note",current.policy_error));
    }
    function readCorrections(e){const records={};for(const row of e.corrections){const values={};for(const f of row.fields){if(f.side){values[f.key]??={};values[f.key][f.side]=f.read();}else values[f.key]=f.read();}for(const key of Object.keys(values)){const fields=row.fields.filter(f=>f.key===key);if(fields.every(f=>f.read()===String(f.original)))delete values[key];}if(Object.keys(values).length)records[row.id]=values;}return records;}
    const save=button("保存核对并重新整理资料",()=>{const policyInput=readPolicy?.(),vatInput=readVAT?.();return action(async()=>{if(scopeDirty)await saveScope();const options={};for(const e of editors)options[e.id]=e.supporting?{excluded:e.exclude.input.checked,source_reviewed:e.reviewed.input.checked,ocr:true}:{excluded:e.exclude.input.checked,source_reviewed:e.reviewed.input.checked,ocr:e.ocr,...(e.fingerprint?{record_corrections:readCorrections(e),corrections_fingerprint:e.fingerprint}:{}),invoice_directions:Object.fromEntries(e.directions.filter(d=>d.input.value).map(d=>[d.id,d.input.value])),invoice_statuses:Object.fromEntries(e.statuses.map(s=>[s.id,{red_letter_status:s.red.input.value,void_status:s.voided.input.value}])),confirmed_metadata:{unit:e.unit.input.value,period_start:e.start.input.value,period_end:e.end.input.value,form_type:e.form.input.value}};
      const changed=Object.entries(options).some(([id,o])=>{
        const old=current.source_options[id]||{};
        return !!old.excluded!==o.excluded||["record_corrections","invoice_directions","invoice_statuses","confirmed_metadata"].some(key=>{
          const a=old[key]||{},b=o[key]||{};
          return [...new Set([...Object.keys(a),...Object.keys(b)])].some(k=>JSON.stringify(a[k]||null)!==JSON.stringify(b[k]||null));
        });
      });
      const change_reason=changed?prompt("请填写修改依据或排除原因")?.trim():undefined;
      if(changed&&!change_reason)throw new Error("未填写原因，修改未保存。");
      const saved=await api(base+"/"+current.id+"/prepare",{...json({expected_revision:current.revision,change_reason,applicable_forms:scopeKnown.input.checked?applicable.input.value.split(/[;；]/).map(s=>s.trim()).filter(Boolean):null,source_options:options,mapping_mode:"ai",...(readPolicy?{policy_input:policyInput}:{}),...(vatInput?{vat_review:vatInput}:{})}),headers:{"Content-Type":"application/json",...(changed?{}:{"Prefer":"respond-async"})}});
      return changed?updateChecks(saved):saved;},true);});review.append(save);root.append(review);
    const problems=el("section","enterprise-feedback"+(p.issues.length?" blocking":""));problems.append(el("h4","",scopePending?"资料缺口与冲突（待核对检查范围）":`资料缺口与冲突（${p.issues.length}）`));if(scopePending)problems.append(el("p","","企业或检查区间尚未完整，资料完整性与区间冲突检查尚未完成；请先补全并保存范围。"));
    const issueGroups=new Map();for(const item of p.issues){const key=JSON.stringify([item.code,item.message]);if(!issueGroups.has(key))issueGroups.set(key,[]);issueGroups.get(key).push(item);}
    for(const items of issueGroups.values()){
      const locations=items.map(item=>[current.documents.find(d=>d.id===item.source_file_id)?.name,item.source_position].filter(Boolean).join(" · "));
      if(items.length===1)problems.append(el("p","",[items[0].message,locations[0]].filter(Boolean).join(" · ")));
      else{const group=el("details");group.append(el("summary","",`${items[0].message}（${items.length} 处）`));for(const location of locations)group.append(el("p","muted",location||"任务整体口径"));problems.append(group);}
    }root.append(problems);
    if(p.notices.length){const notes=el("details");notes.append(el("summary","",`来源说明（${p.notices.length}）`));for(const n of p.notices)notes.append(el("p","muted",n.message+(n.source_position?" · "+n.source_position:"")));root.append(notes);}
  }
  let refreshRequest=0;
  async function history(){
    const owner=user()?.id,ticket=generation,rows=await api(base);
    if(owner===user()?.id&&ticket===generation&&enabled())renderHistory(rows);
  }
  function renderHistory(rows){
    const root=$("coreTaskHistory");root.replaceChildren();for(const archived of [false,true]){const group=rows.filter(row=>(row.status==="archived")===archived);if(archived&&!group.length)continue;root.append(el("h3","",archived?"已完成并归档的任务":"继续资料处理任务"));for(const row of group)root.append(button(`${row.task.company_name||"待识别企业"} · ${row.task.start_date||"待确认"} 至 ${row.task.end_date||"待确认"} · ${archived?"已完成并归档":states[row.status]||row.status}`,()=>action(()=>api(base+"/"+row.id))));}
  }
  async function refresh({read=api}={}){
    const request=++refreshRequest;
    if(formOwner!==user()?.id){reset();clearScope();formOwner=user()?.id;}
    $("coreInputs").hidden=!enabled();
    if(!enabled())return;
    const owner=user()?.id,ticket=generation;
    const [config,rows,tasks]=await Promise.all([
      policyUI()?read("/api/enterprise/materials/config"):null,
      read("/api/clients"),read(base)
    ]);
    if(request!==refreshRequest||owner!==user()?.id||ticket!==generation||!enabled())return;
    if(config)policyCatalog=config.policy_catalog;
    clients=rows;
    const select=$("coreClient"),selected=select.value;
    const empty=el("option","","新企业 / 从文件读取");empty.value="";select.replaceChildren(empty);
    for(const c of clients){const option=el("option","",c.name+" · "+c.taxpayer_id);option.value=c.id;select.append(option);}
    select.value=selected;
    renderHistory(tasks);
    if(current)return;
    if(linkedTask&&/^[0-9a-f]{32}$/.test(linkedTask)){
      const id=linkedTask;linkedTask=null;await openTask(id);return;
    }
    let saved;
    try{saved=globalThis.sessionStorage?.getItem(resumeKey());}catch{}
    if(saved)await openTask(saved);
  }
  async function openTask(id,dialog=null){
    const opened=await action(()=>api(base+"/"+encodeURIComponent(id)));
    if(opened&&(dialog||reviewLink)){
      reviewLink=dialog?{task:id,dialog_id:dialog.dialog_id,question:dialog.question}:null;
      render();
      if(dialog)$("coreTaskResult").scrollIntoView?.({block:"start"});
    }
    return opened;
  }
  function applyChatTask(task){
    if(current?.id!==task.id||task.revision<=current.revision||busy||dirty||scopeDirty||uploadRun||waitingUploads.length)return;
    current=task;render();
  }
  return {refresh,reset,openTask,applyChatTask,prepareReview,reviewCard};
}
