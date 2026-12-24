"use strict";
(() => {
  const $kg=id=>document.getElementById(id);
  let generation=0,owner=null,tasks=[],config=null,busy=false,last=null,requested=null,detail=null,reports=[];
  let taskMode=false,wholeTask=true,companions=[];
  let reviewDirty=false,historyRefresh=0;
  const factNames={FACT_CONFIRMED:"事实已核实",FACT_UNVERIFIED:"事实待核实",FACT_INCOMPLETE:"事实资料不足",NOT_COMPARABLE:"当前不可直接比较"};
  const riskNames={RISK_CANDIDATE:"待核查风险线索",NEEDS_REVIEW:"风险仍待核查",NEEDS_MORE_DATA:"风险评估需补充资料",NO_RISK_SIGNAL:"本项未触发风险线索",NOT_APPLICABLE:"本项不适用"};
  function reviewSection(){
    const root=$kg("kgVATReview");root.replaceChildren();reviewDirty=false;root.hidden=!detail||$kg("kgRule").value!=="VAT-R01";if(root.hidden)return;
    const saved=detail.vat_review_current?detail.check_reviews?.["VAT-R01"]||{}:{}, inputs={};
    root.append(el("h3",null,"申报取数与可比口径核对"),el("p","muted","按原表选择申报销售额并填写已核实信息。此核对不等于政策批准；资料变化后须重新确认。无从核实时可先本地查看缺口。"));
    function input(key,label,tag="input"){const wrap=el("label",null,label),node=el(tag);node.setAttribute("aria-label",label);if(tag==="input")node.type="text";node.value=saved[key]||"";wrap.append(node);root.append(wrap);inputs[key]=node;return node;}
    const mapping=input("mapping_record_id","申报销售额原表记录","select");option(mapping,"","请选择已核实的申报记录");
    for(const row of detail.processing.records.filter(r=>r.material_type==="vat_declaration"))option(mapping,row.id,`${row.form_name} · ${row.item_label} · 栏次${row.item_key||"待核对"} · ${row.field_sources?.declared_value?.source_label||row.column_scope||"列待核对"} · ${row.declared_value??"缺失"} · ${row.source_position}`);
    mapping.value=saved.mapping_record_id||"";
    input("form_revision","申报表版本（已核实）").maxLength=200;input("taxpayer_category","纳税人类型（已核实）").maxLength=200;input("basis","口径核对依据","textarea").maxLength=500;
    const comparable=input("comparable","两侧统计口径已核对可比");comparable.type="checkbox";comparable.checked=saved.comparable===true;
    const proof=input("zero_proof_file_id","零发生额证明原件（仅无票时）","select");option(proof,"","未提供零发生额证明");for(const doc of detail.documents.filter(d=>d.material_type==="invoice_detail"&&!d.records.length))option(proof,doc.id,doc.name);proof.value=saved.zero_proof_file_id||"";
    for(const node of Object.values(inputs))node.addEventListener("change",()=>{reviewDirty=true;});
    const save=el("button",null,"保存本项取数与口径核对");save.type="button";save.className="btn re";root.append(save);
    save.onclick=async()=>{if(busy)return;const ticket=++generation,identity=currentUser.id,id=detail.id;busy=true;$kg("kgEvidenceFields").disabled=true;buttons();try{const values=Object.fromEntries(Object.entries(inputs).map(([key,node])=>[key,key==="comparable"?node.checked:node.value.trim()]));await api(`/api/enterprise/input-tasks/${encodeURIComponent(id)}/vat-review`,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({...values,expected_revision:detail.revision})});const fresh=await api("/api/enterprise/input-tasks/"+encodeURIComponent(id));if(!current(ticket,identity))return;detail=fresh;const listed=tasks.find(t=>t.id===id);if(listed)listed.revision=fresh.revision;reviewDirty=false;savedChecks();restore();message("取数与口径核对已保存，请重新本地核查；旧报告保持原版本。");}catch(error){if(current(ticket,identity))message(error.message);}finally{if(current(ticket,identity)){busy=false;$kg("kgEvidenceFields").disabled=false;buttons();}}};
  }
  const regions={"11":"北京市","12":"天津市","13":"河北省","14":"山西省","15":"内蒙古自治区","21":"辽宁省","22":"吉林省","23":"黑龙江省","31":"上海市","32":"江苏省","33":"浙江省","34":"安徽省","35":"福建省","36":"江西省","37":"山东省","41":"河南省","42":"湖北省","43":"湖南省","44":"广东省","45":"广西壮族自治区","46":"海南省","50":"重庆市","51":"四川省","52":"贵州省","53":"云南省","54":"西藏自治区","61":"陕西省","62":"甘肃省","63":"青海省","64":"宁夏回族自治区","65":"新疆维吾尔自治区"};
  for(const [code,name]of Object.entries(regions))option($kg("kgRegion"),"CN-"+code,name);
  let regionEdited=false;
  const knownRegion=code=>code==="CN"||/^CN-\d{2}$/.test(code||"")&&!!regions[code.slice(3)];
  // 历史核查实际使用的地区；唯一时带入并固定，避免每换一条规则都要重选地区。
  function savedRegions(){return [...new Set(Object.values(detail?.tax_checks||{}).map(slot=>slot.bundle?.task?.region_code).filter(knownRegion))];}
  function applyTaskRegion(){if(!detail)return 0;const saved=savedRegions(),unique=saved.length===1;if(regionEdited)$kg("kgRegion").disabled=false;else{$kg("kgRegion").value=unique?saved[0]:"";$kg("kgRegion").disabled=unique;}return saved.length;}
  function current(ticket,identity){return generation===ticket&&currentUser?.id===identity&&$kg("knowledgePanel").classList.contains("active");}
  function message(text){$kg("kgRetrievalStatus").textContent=text;}
  function reset(){taskMode=false;wholeTask=true;companions=[];$kg("kgKnowledgeStatus").replaceChildren();reviewDirty=false;regionEdited=false;$kg("kgVATReview").replaceChildren();$kg("kgVATReview").hidden=true;window.RuleBindings?.reset();generation++;owner=null;tasks=[];config=null;last=null;requested=null;detail=null;reports=[];busy=false;$kg("kgEvidenceFields").disabled=false;for(const id of ["kgEvidenceResult","kgTaskChecks","kgReportVersions"])$kg(id).replaceChildren();$kg("kgReportStatus").textContent="";$kg("kgTask").replaceChildren();option($kg("kgTask"),"","仅检索政策，不读取企业资料");$kg("kgRule").replaceChildren();$kg("kgStart").value="";$kg("kgEnd").value="";$kg("kgRegion").value="";$kg("kgRegion").disabled=false;message("");buttons();}
  function syncInvestigation(keepChat=false){
    const task=$kg("kgTask").value,rule=wholeTask?"@task":$kg("kgRule").value;
    const checks=detail?.tax_checks||{},slots=wholeTask?Object.values(checks):[checks[rule]].filter(Boolean);
    const attached=companions.map(id=>tasks.find(row=>row.id===id)).filter(Boolean);
    // The upload panel and the graph can briefly hold different projections of
    // the same task. The list projection already contains the saved check
    // summary, so use it as a synchronization fallback while the detail
    // projection is being refreshed. Archive state is deliberately excluded.
    const summary=detail?.tax_check_summary||tasks.find(row=>row.id===task)?.checks||{};
    const savedCount=Object.keys(checks).length||Number(summary.total)||0;
    const selectedReady=slots.length>0;
    const ready=!!detail&&(wholeTask?savedCount>0:selectedReady);
    const reason=!task?"no_task":ready?"ready":detail?"no_saved_checks":"loading";
    window.setInvestigation?.(taskMode?{
      task,rule,historyRefresh,revision:detail?.revision,topic:wholeTask?"整次检查":checks[rule]?.bundle.check.topic,
      stale:slots.length>0&&slots.every(s=>s.stale),archived:!!detail?.completion,ready,
      readyReason:reason,checkCount:savedCount,checkTotal:Number(summary.total)||savedCount,
      company:detail?.task.company_name,attachments:attached.map(t=>({task_id:t.id,revision:t.revision})),
      stats:summary
    }:null,keepChat);
  }
  function buttons(){syncInvestigation();const task=$kg("kgTask").value;$kg("kgAnalyze").disabled=busy||!task||!detail||!!detail.completion||!config?.acceptance?.passed||!config?.ai_configured;for(const id of ["kgArchiveReport","kgRecheck"])$kg(id).disabled=busy||!detail||!!detail.completion||!Object.keys(detail.tax_checks||{}).length;$kg("kgBackToInputs").hidden=!task;$kg("kgBackToInputs").disabled=busy;}
  function reportList(){const root=$kg("kgReportVersions");root.replaceChildren();for(const row of reports){const line=el("p","kv",`报告 V${row.version} · 输入任务版本 ${row.input_revision} · ${row.created_at} `);for(const [format,label]of [["html","查看报告"],["pdf","下载 PDF"],["json","下载报告数据"]]){const a=el("a","kv",label);a.href=`/api/enterprise/input-tasks/${encodeURIComponent(detail.id)}/reports/${row.version}?format=${format}`;a.target="_blank";a.rel="noopener";line.append(a,document.createTextNode("　"));}root.append(line);}}
  function savedChecks(){const root=$kg("kgTaskChecks");root.replaceChildren();for(const [rid,slot]of Object.entries(detail?.tax_checks||{})){const b=el("button",null,slot.bundle.check.topic+(slot.stale?" · 资料更新待重检":slot.bundle.assessment?" · "+slot.bundle.assessment.business:" · 已保存"));b.type="button";b.classList.toggle("stale",!!slot.stale);b.onclick=()=>{if(busy)return;focusRule();$kg("kgRule").value=rid;restore();};root.append(b);}buttons();}
  function restore(){
    for(const id of ["kgTask","kgRule"])$kg(id).dispatchEvent(new Event("task-selection"));
    syncInvestigation();reviewSection();last=null;$kg("kgEvidenceResult").replaceChildren();const slot=detail?.tax_checks?.[$kg("kgRule").value];if(slot){regionEdited=false;$kg("kgRegion").value=slot.bundle.task.region_code||"";$kg("kgRegion").disabled=knownRegion(slot.bundle.task.region_code);show({...slot,revision:detail.revision,saved:true,cached:true});if(slot.stale)message("资料已更新：以下为历史核查结果，请重新核查后生成新报告。");}else{const count=applyTaskRegion();message(detail?(count>1?"已带入企业任务；历史核查使用了多个地区，请确认适用地区。":"已带入企业任务，请选择项目与地区后核查。"):"请选择政策检查项目。");}}
  async function selectTask(ticket=++generation,identity=currentUser?.id){
    for(const option of $kg("kgRule").querySelectorAll("[data-saved-only]"))option.remove();
    window.RuleBindings?.reset();const id=$kg("kgTask").value;detail=null;reviewSection();reports=[];last=null;$kg("kgEvidenceResult").replaceChildren();$kg("kgTaskChecks").replaceChildren();$kg("kgReportVersions").replaceChildren();$kg("kgReportStatus").textContent="";dates();buttons();if(!id)return;
    try{const [task,versions]=await Promise.all([api("/api/enterprise/input-tasks/"+encodeURIComponent(id)),api("/api/enterprise/input-tasks/"+encodeURIComponent(id)+"/reports").catch(()=>null)]);if(!current(ticket,identity)||$kg("kgTask").value!==id)return;detail=task;reports=versions||[];if(!versions)$kg("kgReportStatus").textContent="历史报告加载失败，请刷新重试。";await window.RuleBindings?.render(task,()=>activate());if(!current(ticket,identity))return;const listed=tasks.find(t=>t.id===id);if(listed)listed.revision=task.revision;savedChecks();reportList();for(const [rid,slot] of Object.entries(task.tax_checks||{})){
        if(!Array.from($kg("kgRule").options).some(o=>o.value===rid)){
          option($kg("kgRule"),rid,slot.bundle.check.topic+" · 已保存");
          $kg("kgRule").lastElementChild.dataset.savedOnly="true";
        }
      }
      if(!task.tax_checks?.[$kg("kgRule").value]){const first=Object.keys(task.tax_checks||{})[0];if(first)$kg("kgRule").value=first;}restore();}catch(error){if(current(ticket,identity))message(error.message);}finally{if(current(ticket,identity))buttons();}
  }
  function openTask(id){taskMode=true;wholeTask=true;companions=[];requested={id,owner:currentUser?.id};$kg("kgEvidencePanel").open=true;if($kg("knowledgePanel").classList.contains("active"))activate();else switchPanel("knowledgePanel");}
  async function activate(read=api,preview=null){
    const identity=currentUser?.id;if(!identity)return;
    const ticket=++generation;owner=identity;message("正在载入本地检索状态…");
    const fromWorkspace=requested?.owner===identity;
    const selected=$kg("kgRule").value,taskId=fromWorkspace?requested.id:$kg("kgTask").value;requested=null;
    const failures=[];
    async function load(label,url,fallback){
      try{return await read(url);}
      catch{failures.push(label+"加载失败（"+url+"），请刷新重试。");return fallback;}
    }
    try{
      const values=await Promise.all([
        load("检查项目","/api/knowledge/checks",[]),
        load("检索状态","/api/knowledge/retrieval/status?include_context=false",{acceptance:{passed:false}}),
        ["org_admin","accountant"].includes(currentUser.role)?load("企业任务","/api/enterprise/input-tasks?include_checks=true",[]):[],
        load("知识库状态","/api/knowledge/corpus/status",null)
      ]);
      // Give the graph a paint before populating a large rule selector.
      if(preview){
        await preview;
        await new Promise(resolve=>requestAnimationFrame(()=>setTimeout(resolve,0)));
      }
      if(!current(ticket,identity))return;
      const [rules,status,list,corpus]=values;tasks=list;config=status;
      const knowledgeStatus=$kg("kgKnowledgeStatus");knowledgeStatus.replaceChildren();
      for(const error of failures)knowledgeStatus.append(el("p","material-note",error));
      if(corpus)knowledgeStatus.append(el("p","muted",`知识库：政策 ${corpus.counts.Policy} 份 · 条款 ${corpus.counts.Clause} 条 · 当前规则 ${corpus.converted_current_rules}/${corpus.current_rules} 已同步 · 高校知识点 ${corpus.teaching_knowledge_points} 个 · 待更新教学版本 ${corpus.outdated_teaching_versions} 个。原文导入不等于政策适用审核。`));
      if(currentUser.role==="platform_admin"&&corpus?.manifest_available){
        const sync=el("button","btn re","同步规则、原文与高校知识点");sync.type="button";
        sync.onclick=async()=>{if(busy||!current(ticket,identity))return;busy=true;sync.disabled=true;buttons();
          try{await api("/api/knowledge/corpus/import",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({manifest_sha256:corpus.manifest_sha256})});if(current(ticket,identity)){busy=false;await loadKnowledge();}}
          catch(error){if(current(ticket,identity))message(error.message);}
          finally{if(current(ticket,identity)){busy=false;sync.disabled=false;buttons();}}
        };knowledgeStatus.append(sync);
      }
      $kg("kgRule").replaceChildren();for(const rule of rules)option($kg("kgRule"),rule.rule_id,rule.name+(rule.computation_converted?" · 计算已转换，政策待核实":rule.review_status==="approved"?"":" · 待审核"));
      if(rules.some(r=>r.rule_id===selected))$kg("kgRule").value=selected;
      else if(rules.some(r=>r.review_status==="approved"))$kg("kgRule").value=rules.find(r=>r.review_status==="approved").rule_id;
      $kg("kgTask").replaceChildren();option($kg("kgTask"),"","仅检索政策，不读取企业资料");for(const item of tasks)option($kg("kgTask"),item.id,item.task.company_name+" · "+item.task.start_date+" 至 "+item.task.end_date);
      if(tasks.some(t=>t.id===taskId))$kg("kgTask").value=taskId;
      // 只提示影响用户操作的问题；语义检索、验收和模型容量等内部状态不展示。
      message([status.semantic_status==="ready"?"":"本地语义检索未就绪，结果会明确标记",status.acceptance.passed?"":status.acceptance.reason||"平台检查尚未通过，暂不开放 AI 联调"].filter(Boolean).join("；"));
      companions=companions.filter(id=>tasks.some(t=>t.id===id));
      dates();buttons();await selectTask(ticket,identity);
      if(current(ticket,identity)&&fromWorkspace){
        graphTab(true);
        $kg("graphAssistant").scrollIntoView({block:"center"});
      }
      window.renderTaskTools?.();
      if(taskId&&!tasks.some(t=>t.id===taskId))message("该任务不存在或当前账号已无权访问，请重新选择。");
    }catch(error){if(current(ticket,identity))message(error.message);}
  }
  function dates(){const task=tasks.find(t=>t.id===$kg("kgTask").value);for(const [id,key]of [["kgStart","start_date"],["kgEnd","end_date"]]){$kg(id).readOnly=!!task;if(task)$kg(id).value=task.task[key];}buttons();}
  function section(title){const box=el("details","kg-evidence-section");box.append(el("summary",null,title));$kg("kgEvidenceResult").append(box);return box;}
  function show(result){
    last=result;const data=result.bundle,root=$kg("kgEvidenceResult");root.replaceChildren();
    if(detail?.policy_assessment&&typeof enterpriseMaterials!=="undefined")enterpriseMaterials.policyUI.view(root,detail.policy_assessment);
    if(!data.assessment&&data.check.conversion)root.append(el("p","material-note","内部规则事实计算："+({TRUE:"满足原筛查条件",FALSE:"未满足原筛查条件",UNKNOWN:"数据或口径不足"}[data.check.fact_evaluation]||"待核对")+"。规则审核、政策适用性和风险判断分别保留，不能作为违法认定。"));
    const states={ready:"材料完整，可辅助核查",needs_review:"存在待复核事项",insufficient:"证据不足"};
    root.append(el("h3",null,data.check.topic),el("p","material-note",result.stale?"资料已更新，以下为历史结果，须重新核查":states[data.bundle_status]||data.bundle_status),el("p","muted",data.task.data_scope==="synthetic"?"纯合成工程样本，不是真实政策或企业结论。":"结果保留数据和政策缺口，AI 分析作为待复核线索。"));
    if(data.assessment&&!result.stale){
      const a=data.assessment;
      for(const [heading,value] of [["业务事实",a.business],["政策适用性",a.policy],["风险判定",a.risk]]){
        root.append(el("h4",null,heading),el("p","kv",value));
      }
      root.append(el("p","material-note",a.review));
    }
    if(data.fact_assessment){const fact=data.fact_assessment,risk=result.ai?.risk_assessment||data.risk_assessment;if(!data.assessment)root.append(el("h4",null,"事实核验："+(factNames[fact.status]||fact.status)));if(fact.amount!==null&&fact.amount!==undefined)root.append(el("p","kv",`已核实差额：${fact.amount} ${fact.unit||""}（开票减申报，不是补税额）`));for(const trace of fact.calculation_trace||[])root.append(el("p","kv",`${trace.left_value} − ${trace.right_value} = ${trace.result}`));if(!data.assessment&&risk)root.append(el("h4",null,"风险评估："+(riskNames[risk.status]||risk.status)),el("p","muted",risk.scope||"风险判断不改变已核实事实。"));}
    const route=data.retrieval_trace;root.append(el("p","kv",`关系命中 ${route.relation_hits.length} 条 · 关键词命中 ${route.keyword_hits.length} 条 · 语义命中 ${route.semantic_hits.length} 条（${route.semantic_status==="ready"?"本地就绪":"未就绪"}）`));
    if(!data.assessment){const evaluation={TRUE:"满足本规则条件",FALSE:"不满足本规则条件",UNKNOWN:"条件尚不能确定"};root.append(el("p","kv","程序核对："+(evaluation[data.check.evaluation]||"待核对")+(data.check.disposition==="excluded"?"；触发排除例外":"")));}
    const facts=section("企业事实与取数来源（"+data.facts.length+"）");for(const fact of data.facts){facts.append(el("p","kv",fact.name+"："+(fact.state==="known"?fact.value+" "+(fact.unit||""):"未取得或待核实")),el("p","muted","检查期间："+fact.period_start+" 至 "+fact.period_end+" · 来源 "+(fact.source_ids.join("、")||"缺失")));if(fact.metric_period)facts.append(el("p","muted","来源实际期间："+fact.metric_period));if(fact.reference){const ref=fact.reference;facts.append(el("p","muted","参考依据："+[ref.publisher,ref.version,ref.source].filter(Boolean).join(" · ")),el("p","muted","参考适用范围："+[ref.region,ref.industry,ref.taxpayer_type,ref.business_scope,ref.start,ref.end,ref.definition].filter(Boolean).join(" · ")));}}
    const policies=section("政策条款与检索原因（"+data.policy_evidence.length+"）");for(const item of data.policy_evidence){const article=el("article","kg-clause");article.append(el("h4",null,item.title+" · "+item.clause_id),el("p","muted",item.link_review?item.link_review.label+" · "+item.link_review.scope:item.applicability==="context_only"?"仅供背景参考":"已核对本次时间和地区范围"),el("p","kg-original",item.text),el("p","muted",item.source_location+" · "+(item.effective_from||"日期待查")+" 至 "+(item.effective_to||"终止日期待查")));if(/^https?:\/\//i.test(item.source_url)){const a=el("a","kv","查看原文来源 ↗");a.href=item.source_url;a.target="_blank";a.rel="noopener noreferrer";article.append(a);}for(const match of item.retrieval_matches||[])article.append(el("p","muted",({relation:"图关系",keyword:"关键词",semantic:"本地语义"})[match.route]+"命中"));policies.append(article);}
    const exceptions=section("必要例外（"+data.exceptions.length+"）");for(const item of data.exceptions)exceptions.append(el("p","kv",item.name+" · "+({TRUE:"已触发",FALSE:"未触发",UNKNOWN:"是否触发待核实"})[item.trigger_state]),el("p","kg-original",item.description||"详见引用原文："+item.source_clause_ids.join("、")));
    const gaps=section("待补充与复核（"+data.gaps.length+"）");for(const gap of data.gaps)gaps.append(el("p","material-note",gap.message||gap.code));if(!data.gaps.length)gaps.append(el("p","muted","本次材料包没有已识别的缺口；不代表已经作出税务法律结论。"));
    const filtered=section("过滤与待核实线索");for(const item of route.excluded)filtered.append(el("p","muted",item.clause_id+"："+item.reasons.join("；")));for(const item of data.policy_leads)filtered.append(el("p","material-note",(item.link_review?item.title+" · "+item.link_review.label+" · "+item.link_review.scope:item.clause_id)+"："+item.reasons.join("；")),el("p","kg-original",item.text));
    if(data.batching.requires_joint_review||data.batching.unsplittable)root.append(el("p","material-note",`已按类别组织 ${data.batching.part_count} 批材料，跨批次依据需要联合复核。`));
    for(const batch of result.ai?.batches||[])root.append(el("p","muted",`${batch.part_number}/${data.batching.part_count} · ${batch.category_name}${batch.group?" · "+batch.group:""} · ${batch.status==="completed"?"已完成":"待复核"}`));
    if(result.ai?.usage?.length){const tokens=result.ai.usage.reduce((n,row)=>n+(row.usage?.total_tokens||0),0);root.append(el("p","muted",`本次 AI 上游用量：${tokens} Token；重复查看复用缓存。`));}
    if(result.ai?.agent_loop?.rounds?.length){
      const loop=result.ai.agent_loop,supplements=loop.supplemental_clauses||[];
      const applicable=supplements.filter(item=>item.applicability==="applicable").length;
      const trace=section(`自主检索规划轨迹 · ${loop.rounds_executed}/${loop.max_rounds} 轮 · ${loop.final_score} 分`);
      trace.append(el("p","material-note",`最终充分性得分：${loop.final_score}/100 · 补检 ${supplements.length} 条，其中适用 ${applicable} 条`));
      trace.append(el("p","muted","停止原因："+(loop.stop_reason_label||loop.stop_reason)));
      for(const round of loop.rounds){
        trace.append(el("p","kv",`第 ${round.round} 轮 · ${round.score} 分 · ${round.decision==="continue"?"继续补检":"停止"}`));
        for(const action of round.planned_actions||[]){
          trace.append(el("p","muted",action.action==="expand_graph"?"扩展图谱关联条款":`检索政策「${action.query}」`));
        }
        if(round.added_clause_ids?.length)trace.append(el("p","muted",`补检新增 ${round.added_clause_ids.length} 条`));
      }
      if(supplements.length){
        const clauses=section(`补检条款（${supplements.length}）`);
        for(const item of supplements){
          const status={applicable:"适用",context_only:"仅作背景",needs_review:"待复核"}[item.applicability];
          clauses.append(el("p","kv",[item.title,item.document_no,status].filter(Boolean).join(" · ")),el("p","kg-original",item.text));
        }
      }
    }
    if(result.ai){
      const claims=result.ai.assessments||[],hasCitations=claims.some(claim=>claim.clause_ids?.length);
      const ai=section("核查说明 · "+(result.ai.validated?(hasCitations?"引用已回查":"已整理待核事项"):"仍需复核"));
      ai.open=true;
      if(result.ai.reason)ai.append(el("p","material-note",result.ai.reason));
      for(const claim of claims){
        ai.append(el("p","kv",claim.text));
        const references=[];
        if(claim.clause_ids?.length)references.push("条款："+claim.clause_ids.join("、"));
        if(claim.source_ids?.length)references.push("企业来源："+claim.source_ids.join("、"));
        if(references.length)ai.append(el("p","muted",references.join("；")));
        if(claim.required_materials?.length)ai.append(el("p","muted","需补充或核实："+claim.required_materials.join("；")));
      }
    }
    const raw=section("完整材料包 JSON");raw.append(el("pre","kg-json",JSON.stringify(data,null,2)));
    const download=el("button",null,"导出本次材料包");download.type="button";download.onclick=()=>{const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:"application/json;charset=utf-8"})),a=el("a");a.href=url;a.download="evidence-"+data.bundle_id.slice(0,12)+".json";a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);};root.append(download);
    message(result.saved?"已保存检查版本 "+result.revision+(result.cached?"，复用未变化的检查结果":""):"仅查看本地政策检索，没有读取企业材料");
  }
  async function run(useAI){
    if(busy||!currentUser?.id)return;if(reviewDirty){message("请先保存本项取数与口径核对，再运行检查。");return;}if(!$kg("kgEvidenceForm").reportValidity())return;
    const ticket=++generation,identity=currentUser.id,task=tasks.find(t=>t.id===$kg("kgTask").value);
    busy=true;$kg("kgEvidenceFields").disabled=true;message(useAI?"正在基于本次材料包辅助分析…":"正在本地检索并核对材料…");
    try{const result=await api("/api/knowledge/retrieve",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({rule_id:$kg("kgRule").value,task_id:task?.id||null,expected_revision:task?.revision??null,region_code:$kg("kgRegion").value,period_start:$kg("kgStart").value||null,period_end:$kg("kgEnd").value||null,use_ai:useAI,...(useAI?{agent_max_rounds:3}:{})})});if(!current(ticket,identity))return;if(task){task.revision=result.revision;if(detail){detail.revision=result.revision;(detail.tax_checks??={})[result.bundle.check.rule_id]=result;savedChecks();}}show(result);if(task)await archiveReport(ticket,identity);}catch(error){if(current(ticket,identity))message(error.message);}finally{if(current(ticket,identity)){busy=false;$kg("kgEvidenceFields").disabled=false;buttons();}}
  }
  async function archiveReport(ticket=++generation,identity=currentUser?.id){
    if(!detail)return;const id=detail.id,manual=!busy;busy=true;buttons();$kg("kgReportStatus").textContent="正在冻结本次检查报告…";
    try{const row=await api(`/api/enterprise/input-tasks/${encodeURIComponent(id)}/reports`,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({expected_revision:detail.revision})});if(!current(ticket,identity))return;reports=[row,...reports.filter(r=>r.version!==row.version)];reportList();$kg("kgReportStatus").textContent=`已${row.cached?"复用":"生成"}报告 V${row.version}；包含本任务已保存的核查项目，未运行项目不作结论。`;}catch(error){if(current(ticket,identity))$kg("kgReportStatus").textContent="核查结果已保留，报告尚未更新："+error.message;}finally{if(manual&&current(ticket,identity)){busy=false;buttons();}}
  }
  async function recheck(){
    if(busy||!detail)return;const ticket=++generation,identity=currentUser.id,id=detail.id;busy=true;$kg("kgEvidenceFields").disabled=true;buttons();message("正在核对变化，只更新受影响项目，不调用 AI…");
    try{const result=await api(`/api/enterprise/input-tasks/${encodeURIComponent(id)}/recheck`,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({expected_revision:detail.revision})});if(!current(ticket,identity))return;historyRefresh++;detail.revision=result.revision;detail.tax_checks=result.tax_checks;detail.tax_check_summary=result.summary;detail.policy_assessment=result.policy_assessment;const task=tasks.find(t=>t.id===id);if(task)task.revision=result.revision;restore();savedChecks();message(`已更新 ${result.changed_rule_ids.length} 项，复用 ${result.reused_rule_ids.length} 项；本次未调用 AI。`);await archiveReport(ticket,identity);}catch(error){if(current(ticket,identity))message(error.message);}finally{if(current(ticket,identity)){busy=false;$kg("kgEvidenceFields").disabled=false;buttons();}}
  }
  $kg("kgTask").addEventListener("change",()=>{if(busy)return;taskMode=!!$kg("kgTask").value;wholeTask=true;companions=[];$kg("kgRegion").value="";$kg("kgRegion").disabled=false;regionEdited=false;selectTask();});$kg("kgRegion").addEventListener("change",()=>{regionEdited=true;});$kg("kgRule").addEventListener("change",()=>{if(!busy){focusRule();restore();}});$kg("kgReload").addEventListener("click",()=>{if(!busy)activate();});$kg("kgAnalyze").addEventListener("click",()=>run(true));$kg("kgEvidenceForm").addEventListener("submit",event=>{event.preventDefault();run(false);});
  $kg("kgArchiveReport").addEventListener("click",()=>{if(!busy)archiveReport();});
  $kg("kgRecheck").addEventListener("click",recheck);
  $kg("kgBackToInputs").addEventListener("click",()=>{if(busy||!detail)return;const id=detail.id;switchPanel("uploadPanel");coreInputs.openTask(id).catch(error=>showError(error.message));});
  function focusRule(){taskMode=!!detail;wholeTask=false;companions=[];}
  function mode(enabled){
    taskMode=enabled;wholeTask=true;companions=[];
    if(!enabled){$kg("kgTask").value="";$kg("kgTask").dispatchEvent(new Event("task-selection"));}
    if(!enabled&&detail&&!busy)selectTask();
    else syncInvestigation();
  }
  async function attach(ids){
    if(busy)return;
    taskMode=true;wholeTask=true;companions=ids.slice(1);
    const id=ids[0]||"";
    if(id!==$kg("kgTask").value||!detail){
      $kg("kgTask").value=id;
      await selectTask();
    }else syncInvestigation();
  }
  async function syncFiles(item,files){
    if(busy||reviewDirty||item.task!==detail?.id||item.revision!==detail.revision)
      throw new Error("任务状态已变化或有未保存的核对，附件未同步。");
    const ticket=++generation,identity=currentUser.id,id=item.task;
    const base="/api/enterprise/input-tasks/"+encodeURIComponent(id);
    const form=new FormData();
    form.append("material_type","supporting_material");
    form.append("expected_revision",String(item.revision));
    for(const file of files)form.append("files",file);
    busy=true;$kg("kgEvidenceFields").disabled=true;buttons();
    let uploaded;
    try{
      uploaded=await api(base+"/files",{method:"POST",body:form});
      if(!current(ticket,identity))return;
      if(uploaded.jobs?.some(j=>j.state==="failed"&&j.result_revision===uploaded.revision))
        throw new Error("附件解析失败，请在材料页核对。");
      const result=await api(base+"/recheck",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({expected_revision:uploaded.revision})});
      Object.assign(uploaded,{revision:result.revision,tax_checks:result.tax_checks,
        tax_check_summary:result.summary,policy_assessment:result.policy_assessment});
    }catch(error){
      throw new Error((uploaded?"原件已同步，重检未完成。":"未确认同步，请核对材料。")+error.message);
    }finally{
      if(current(ticket,identity)){
        busy=false;$kg("kgEvidenceFields").disabled=false;
        if(uploaded){
          detail=uploaded;
          const listed=tasks.find(t=>t.id===id);
          if(listed){listed.revision=detail.revision;listed.checks=detail.tax_check_summary;}
          syncInvestigation(true);restore();savedChecks();
          coreInputs?.applyChatTask(detail);
        }
        buttons();
      }
    }
  }
  async function review(item,change){
    if(busy||reviewDirty)throw new Error("请先完成当前核对，再复检原件。");
    if(!taskMode||companions.length||detail?.completion||detail?.id!==item.task||detail.revision!==item.revision)
      throw new Error("任务已变化，请重新引用。");
    const ticket=generation,identity=currentUser.id;
    busy=true;$kg("kgEvidenceFields").disabled=true;
    try{
      const saved=await coreInputs.prepareReview(detail,change);
      if(!current(ticket,identity)||!taskMode||$kg("kgTask").value!==saved.id)return;
      detail=saved;
      coreInputs.applyChatTask(saved);
      const listed=tasks.find(t=>t.id===saved.id);
      if(listed)listed.revision=saved.revision;
      savedChecks();restore();reportList();
      await window.RuleBindings?.render(saved,()=>activate());
    }finally{
      if(ticket===generation){busy=false;$kg("kgEvidenceFields").disabled=false;buttons();}
    }
  }
  function reviewResult(root,item,rows){
    const r=detail?.reinspection;
    if(!r?.dialog_id||item.archived||item.attachments.length||detail.id!==item.task||
       rows.findLast(row=>row.question)?.dialog_id!==r.dialog_id)return;
    const card=coreInputs.reviewCard(detail,r,()=>review(item,{confirm_review:r.id}).catch(error=>showError(error.message)));
    if(detail.reviewMessage)card.append(el("p","muted",detail.reviewMessage));
    root.append(card);
  }
  window.KnowledgeRetrieval={activate,reset,openTask,mode,attach,syncFiles,review,reviewResult,rows:()=>tasks};
})();
