"use strict";
const graphKinds={knowledge_point:["学习知识点","#41968b"],certificate:["教学证书","#5584b6"],company:["企业","#d49b38"],policy:["政策文件","#9970d2"],clause:["原文条款","#8562b1"],concept:["适用概念","#a16fbd"],condition:["判断条件","#d48453"],exception:["例外情形","#cf6a91"],audit:["审查记录","#5f87c4"],entity:["关联主体","#a16fbd"],relation:["股权/控制关系","#5f87c4"],trade:["关联交易","#d48453"],rule:["核对规则","#4278e8"],metric:["业务指标","#2da99a"],risk:["核对结果","#e77277"],law:["法条依据","#9970d2"],source:["材料来源","#7090ad"]};
let graphData={nodes:[],edges:[]},graphSelected=null,graphVisible=new Set(),graphPositions=new Map(),graphTransform={x:0,y:0,k:1},graphFocused=false,graphRequest=0,graphBusy=false;
const graphCanvas=$("graphCanvas");
const graphRuleLevels={national:"国家级规则",provincial:"省级规则",municipal:"市级规则",unspecified:"未标注级别"};
// Node details show business fields only; stored identifiers, hashes and source
// coordinates stay out of the panel. Unknown fields are never printed.
const NODE_FIELDS={
  policy:[["policy_title","政策名称"],["document_no","文号"],["issuer","发布机关"],["tax_type","税种"],["publish_date","发布日期"],["validity_status","政策效力"],["effective_from","适用起始"],["effective_to","适用终止"],["review_status","复核状态"]],
  clause:[["policy_title","所属政策"],["document_no","文号"],["issuer","发布机关"],["content","条款原文"],["validity_status","政策效力"],["effective_from","适用起始"],["effective_to","适用终止"],["period_note","期间说明"],["publish_date","发布日期"]],
  rule:[["rule_code","规则编号"],["category","规则类型"],["tax_type","税种"],["scope","适用范围"],["requirement","阈值说明"],["suggestion","排查建议"],["valid_from","适用起始"],["valid_to","适用终止"],["review_status","复核状态"]],
  condition:[["calculation_basis","计算口径"],["threshold_note","阈值说明"],["requirement","判定式"],["unit","指标单位"],["condition_source","条件来源"]],
  metric:[["unit","指标单位"],["requirement","取数口径"],["value_type","数值类型"],["value","指标值"],["source","材料来源"]],
  exception:[["description","例外说明"],["effect","触发后果"]],
  entity:[["entity_type","主体类型"],["description","说明"]]
};
const GENERIC_FIELDS=[["taxpayer_id","纳税人识别号"],["company_names","企业名称记录"],["audit_count","累计审查次数"],["audit_period","审查期间"],["audited_at","审查时间"],["audit_id","审查编号"],["rule_code","规则编号"],["document_no","文号"],["issuer","发布机关"],["unit","指标单位"],["reviewed_by","审核人"],["reviewed_at","审核时间"],["review_status","复核状态"],["validity_status","政策效力"],["effective_from","生效日期"],["effective_to","终止日期"],["valid_from","规则起始日期"],["valid_to","规则终止日期"],["value","指标值"],["period","所属期间"],["category","规则类型"],["tax_type","税种"],["status","核对结果"],["conclusion","结论"],["calculation","计算过程"],["reason","未执行原因"],["scope","适用范围"],["source","材料来源"],["requirement","取数要求"],["suggestion","排查建议"],["content","原文"]];
const NODE_VALUE_TEXT={
  review_status:{teaching_reference:"教学参考，按来源核对",candidate:"候选，尚未审核",approved:"已审核",unverified:"待核实",source_recorded:"来源已记录",legacy_unverified:"历史执行版本，政策关联待核实",rejected:"已驳回",retired:"已退役"},
  validity_status:{unverified:"效力待核实",in_force:"有效",partially_modified:"部分修订",repealed:"已废止",expired:"已失效"},
  condition_source:{pending:"来源待核实",statutory:"法定条件",internal_screening:"规则内置筛查条件（非法定标准）"},
  status:{hit:"风险命中",pass:"检查通过",skipped:"未执行"}
};
let graphAllowed=new Set();
let graphMatchedCount=0;
let graphFullLoad=null,graphFilterRequest=0,graphFilterTimer;
for(const [kind,[label,color]]of Object.entries(graphKinds)){const item=el("span",null,label);item.style.setProperty("--node-color",color);$("graphLegend").append(item);}
function graphCurrent(ticket,owner){return ticket===graphRequest&&currentUser?.id===owner&&$("knowledgePanel").classList.contains("active");}
function updateGraphLegend(){
  $("graphLegend").replaceChildren();for(const [kind,[label,color]]of Object.entries(graphKinds)){if(!graphData.nodes.some(n=>n.kind===kind))continue;const item=el("span",null,label);item.style.setProperty("--node-color",color);$("graphLegend").append(item);}
}
function updateGraphStats(){
  $("graphSummary").replaceChildren();for(const [num,label]of [[graphData.nodes.length,graphData.partial?"已载入节点":"知识节点"],[graphData.edges.length,graphData.partial?"已载入关联":"证据关联"]]){const item=el("div");item.append(el("strong",null,num),el("span",null,label));$("graphSummary").append(item);}
  $("graphCount").textContent=graphVisible.size?graphVisible.size+" 个节点 · "+graphData.edges.filter(e=>graphVisible.has(e.source)&&graphVisible.has(e.target)).length+" 条关系"+(graphMatchedCount>graphVisible.size?`；匹配 ${graphMatchedCount} 个节点，当前展示前 ${graphVisible.size} 个，可搜索全部知识或按地区缩小范围。`:""):graphData.partial?"正在载入政策关联…":"没有匹配的节点，请调整筛选";
}
function clearGraph(message=""){
  graphFullLoad=null;graphFilterRequest++;clearTimeout(graphFilterTimer);
  stopNodeQuestion();nodeQuestionHistory=[];nodeQuestionKey=null;setRagFollowup(null);
  graphSelected=null;graphData={nodes:[],edges:[]};graphVisible=new Set();graphAllowed=new Set();graphPositions=new Map();graphFocused=false;graphTransform={x:0,y:0,k:1};graphDrag=null;updateGraphRegions();
  for(const id of ["knowledgeDetail","graphMessages","graphSummary"])$(id).replaceChildren();
  graphCanvas.replaceChildren();graphCanvas.style.height="";graphCanvas.setAttribute("viewBox","0 0 960 680");
  $("graphCount").textContent=message;$("graphCoverage").textContent="";$("graphCoverage").hidden=true;
  $("graphAIStatus").textContent="尚未载入证据";$("graphSend").disabled=true;$("graphQuestion").value="";updateAIContext();
}
function invalidateGraph(){graphRequest++;clearGraph();if(typeof window!=="undefined")window.KnowledgeRetrieval?.reset();}
async function loadKnowledge({throwOnError=false,read=api}={}){
  if(!$("knowledgePanel").classList.contains("active"))return;
  const graph=loadGraph({throwOnError,read});
  if(typeof window!=="undefined"&&currentUser?.org_type!=="university")window.KnowledgeRetrieval?.activate(read,graph);
  await graph;
}
async function loadGraph({throwOnError=false,read=api}={}){
  const ticket=++graphRequest,owner=currentUser?.id;clearGraph("正在载入关系网络…");
  try{
    const params=new URLSearchParams();
    const initial=["knowledgeSearch","knowledgeCategory","graphRuleLevel","graphRegion","graphTaxType","graphPeriodStart","graphPeriodEnd"].every(id=>!$(id).value);
    const teaching=currentUser?.org_type==="university";
    if(initial){params.set("initial","1");if(!teaching)params.set("preview","1");}
    const data=await read(teaching?"/api/training/knowledge/graph"+(initial?"?initial=1":""):"/api/knowledge/graph"+(params.size?"?"+params:""));if(!graphCurrent(ticket,owner))return;
    graphData=data;graphSelected=data.preview_center||null;graphPositions=new Map();graphFocused=false;graphTransform={x:0,y:0,k:1};
    updateGraphLegend();
    if(data.boundary){$("graphCoverage").hidden=false;$("graphCoverage").textContent=data.boundary;}
    if(data.related_paths?.truncated){$("graphCoverage").hidden=false;$("graphCoverage").textContent=`关联方网络仅展示前 ${data.related_paths.shown} 条已复核关系候选路径，并非全部交易；G-001 的冻结结论仍基于全部路径，命中证据卡最多展示前 20 条。请结合原始台账核对其余路径。`;}
    $("graphAIStatus").textContent=data.ai.configured?"":"AI 尚未连接，请先配置模型。";$("graphAIStatus").hidden=data.ai.configured;
    $("graphSend").disabled=!data.ai.configured||graphBusy;
    updateGraphRegions();filterGraph(true);if(data.empty)$("graphCount").textContent="暂无关系数据。";
    if(data.partial&&!data.expandable_nodes)setTimeout(()=>{if(graphCurrent(ticket,owner)&&graphData===data)ensureGraphComplete();},0);
  }catch(e){if(graphCurrent(ticket,owner)){clearGraph(e.message);if(throwOnError)throw e;}}
}
async function ensureGraphComplete(){
  if(!graphData.partial)return true;
  if(graphFullLoad)return graphFullLoad;
  const ticket=graphRequest,owner=currentUser?.id,initial=graphData;
  const loading=(async()=>{
    try{
      const data=await api(currentUser?.org_type==="university"?"/api/training/knowledge/graph":"/api/knowledge/graph");
      if(!graphCurrent(ticket,owner)||graphData!==initial)return false;
      graphData=data;graphAllowed=new Set(data.nodes.map(n=>n.id));updateGraphLegend();updateGraphRegions();
      $("graphCoverage").hidden=!data.boundary;$("graphCoverage").textContent=data.boundary||"";
      if(!graphVisible.size||[...graphVisible].some(id=>!graphAllowed.has(id)))filterGraph(true);
      else{updateGraphStats();renderNode();}
      return true;
    }catch(e){
      if(graphCurrent(ticket,owner)){$("graphCoverage").hidden=false;$("graphCoverage").textContent="完整政策关联暂未载入，可刷新或重试搜索："+e.message;}
      return false;
    }finally{if(graphFullLoad===loading)graphFullLoad=null;}
  })();
  graphFullLoad=loading;return loading;
}
function updateGraphRegions(){
  const select=$("graphRegion"),previous=select.value;select.replaceChildren();option(select,"","全部地域");
  const rawRegions=Array.from(graphData.filter_options?.regions||new Set(graphData.nodes.filter(n=>n.kind==="rule"&&["provincial","municipal"].includes(n.rule_level)&&n.region).map(n=>n.region)));
  const regions=[...new Set(rawRegions.map(region=>/^CN-\d{2}-/.test(region)?region.slice(0,5):region))].sort((a,b)=>a.localeCompare(b,"zh-CN"));
  const labels={"CN-11":"北京市","CN-12":"天津市","CN-13":"河北省","CN-14":"山西省","CN-15":"内蒙古自治区","CN-21":"辽宁省","CN-22":"吉林省","CN-23":"黑龙江省","CN-31":"上海市","CN-32":"江苏省","CN-33":"浙江省","CN-34":"安徽省","CN-35":"福建省","CN-36":"江西省","CN-37":"山东省","CN-41":"河南省","CN-42":"湖北省","CN-43":"湖南省","CN-44":"广东省","CN-45":"广西壮族自治区","CN-46":"海南省","CN-50":"重庆市","CN-51":"四川省","CN-52":"贵州省","CN-53":"云南省","CN-54":"西藏自治区","CN-61":"陕西省","CN-62":"甘肃省","CN-63":"青海省","CN-64":"宁夏回族自治区","CN-65":"新疆维吾尔自治区"};
  for(const region of regions)option(select,region,labels[region]||region.replace(/^CN-[A-Z0-9]+(?:-)?/i,"地区"));
  if(regions.includes(previous))select.value=previous;
  updateGraphRegionAvailability();
  const taxes=$("graphTaxType"),previousTax=taxes.value;taxes.replaceChildren();option(taxes,"","全部税种");
  const types=Array.from(graphData.filter_options?.tax_types||new Set(graphData.nodes.map(n=>n.tax_type).filter(Boolean))).sort((a,b)=>a.localeCompare(b,"zh-CN"));
  for(const type of types)option(taxes,type,type);
  if(types.includes(previousTax))taxes.value=previousTax;
}
function updateGraphRegionAvailability(){const select=$("graphRegion"),useless=$("graphRuleLevel").value==="national";select.disabled=useless;if(useless&&select.value){select.value="";}}
for(const id of ["knowledgeSearch","knowledgeCategory","graphRuleLevel","graphRegion","graphTaxType","graphPeriodStart","graphPeriodEnd"]){
  const typing=id==="knowledgeSearch";
  $(id).addEventListener(typing?"input":"change",()=>{
    if(id==="graphRuleLevel")updateGraphRegionAvailability();
    if(id==="graphPeriodStart"||id==="graphPeriodEnd")updateGraphPeriodAll();
    const request=++graphFilterRequest,ticket=graphRequest,owner=currentUser?.id;
    clearTimeout(graphFilterTimer);
    const apply=async()=>{
      if(!graphCurrent(ticket,owner)||request!==graphFilterRequest||!await ensureGraphComplete()||request!==graphFilterRequest)return;
      graphFocused=false;graphTransform={x:0,y:0,k:1};filterGraph();
    };
    if(typing)graphFilterTimer=setTimeout(apply,150);
    else apply();
  });
}
function updateGraphPeriodAll(){const btn=$("graphPeriodAll");if(!btn)return;btn.hidden=!$("graphPeriodStart").value&&!$("graphPeriodEnd").value;}
$("graphPeriodAll").addEventListener("click",()=>{const hadValue=$("graphPeriodStart").value||$("graphPeriodEnd").value;$("graphPeriodStart").value="";$("graphPeriodEnd").value="";updateGraphPeriodAll();if(!hadValue)return;$("graphPeriodStart").dispatchEvent(new Event("change"));$("graphPeriodEnd").dispatchEvent(new Event("change"));});
updateGraphPeriodAll();
function neighbors(ids){const result=new Set(ids);for(const e of graphData.edges){if(ids.has(e.source))result.add(e.target);if(ids.has(e.target))result.add(e.source);}return new Set([...result].filter(id=>graphAllowed.has(id)));}
function limitGraphView(){
  graphMatchedCount=graphVisible.size;
  if(graphData.taxpayer_id||graphVisible.size<=240)return;
  const ordered=graphData.nodes.filter(n=>graphVisible.has(n.id));
  const importance=n=>({certificate:0,knowledge_point:1,rule:2,policy:3,metric:4}[n.kind]??5);
  ordered.sort((a,b)=>(a.id===graphSelected?-1:b.id===graphSelected?1:graphData.view==="public_teaching"?importance(a)-importance(b):0));
  graphVisible=new Set(ordered.slice(0,240).map(n=>n.id));
}
const GRAPH_CATEGORIES=["内部勾稽","外部交叉","指标偏离","关联方图"];
function updateGraphCategoryOptions(){const select=$("knowledgeCategory"),previous=select.value;select.replaceChildren();option(select,"","全部类型");for(const item of GRAPH_CATEGORIES)option(select,item,item);if(GRAPH_CATEGORIES.includes(previous))select.value=previous;}
updateGraphCategoryOptions();
function filterGraph(initialFocus=false){
  const query=$("knowledgeSearch").value.trim().toLowerCase(),category=$("knowledgeCategory").value,level=$("graphRuleLevel").value,region=$("graphRegion").value,taxType=$("graphTaxType").value,start=$("graphPeriodStart").value,end=$("graphPeriodEnd").value;
  const inPeriod=n=>{const from=n.effective_from||n.valid_from||"",to=n.effective_to||n.valid_to||"";return(!from&&!to)||(!end||!from||from<=end)&&(!start||!to||to>=start);};
  const matchesLevel=n=>!level||(level==="local"?["provincial","municipal"].includes(n.rule_level):(n.rule_level||"unspecified")===level);
  const matchesRegion=n=>!region||!["provincial","municipal"].includes(n.rule_level)||n.region===region||n.region.startsWith(region+"-");
  const matchesTax=n=>!taxType||!n.tax_type||n.tax_type===taxType;
  graphAllowed=new Set(graphData.nodes.filter(n=>inPeriod(n)&&matchesTax(n)&&(!["rule","risk"].includes(n.kind)||(matchesLevel(n)&&matchesRegion(n)))).map(n=>n.id));
  const candidates=graphData.nodes.filter(n=>graphAllowed.has(n.id)&&(!level||["rule","risk"].includes(n.kind)));
  let seeds=candidates.filter(n=>(!query||JSON.stringify(n).toLowerCase().includes(query))&&(!category||!GRAPH_CATEGORIES.includes(n.category)||n.category===category));
  graphVisible=neighbors(new Set(seeds.map(n=>n.id)));
  if(!graphSelected||!graphVisible.has(graphSelected))graphSelected=(graphData.view==="public_teaching"?seeds.find(n=>n.kind==="knowledge_point"):graphData.taxpayer_id?seeds.find(n=>n.kind==="risk"&&n.status==="hit")||seeds.find(n=>n.kind==="risk"):seeds.find(n=>n.kind==="rule"||n.kind==="risk"))?.id||seeds[0]?.id||null;
  if(initialFocus&&graphSelected){graphFocused=true;graphVisible=neighbors(new Set([graphSelected]));}
  limitGraphView();
  layoutGraph();drawGraph();renderNode();
}
function layoutGraph(){
  const nodes=graphData.nodes.filter(n=>graphVisible.has(n.id));
  if(!nodes.length){graphCanvas.style.height="";graphCanvas.setAttribute("viewBox","0 0 960 680");return;}
  if(nodes.length>160){
    nodes.forEach((node,i)=>graphPositions.set(node.id,{x:80+i%6*160,y:65+Math.floor(i/6)*90}));
    const height=Math.ceil(nodes.length/6)*90+40;graphCanvas.setAttribute("viewBox",`0 0 960 ${height}`);graphCanvas.style.height=height+"px";return;
  }
  if(graphFocused&&graphSelected&&nodes.length<=9){
    graphPositions.set(graphSelected,{x:480,y:335});const others=nodes.filter(n=>n.id!==graphSelected);
    const left=others.filter(n=>n.kind==="metric"||n.kind==="company"||n.kind==="source"),right=others.filter(n=>!left.includes(n));
    for(const [list,x]of [[left,170],[right,790]])list.forEach((n,i)=>graphPositions.set(n.id,{x,y:335+(i-(list.length-1)/2)*138}));
  }else{
    const groups=Object.keys(graphKinds).filter(k=>nodes.some(n=>n.kind===k));
    groups.forEach((kind,group)=>{const members=nodes.filter(n=>n.kind===kind),angle=group*2*Math.PI/groups.length-Math.PI/2,cx=480+Math.cos(angle)*220,cy=335+Math.sin(angle)*160;members.forEach((n,i)=>{const a=i*2.39996,r=22*Math.sqrt(i);graphPositions.set(n.id,{x:cx+Math.cos(a)*r,y:cy+Math.sin(a)*r});});});
    const links=graphData.edges.filter(e=>graphVisible.has(e.source)&&graphVisible.has(e.target));
    for(let step=0;step<140;step++){
      const force=new Map(nodes.map(n=>[n.id,{x:0,y:0}]));
      for(let i=0;i<nodes.length;i++)for(let j=i+1;j<nodes.length;j++){const a=graphPositions.get(nodes[i].id),b=graphPositions.get(nodes[j].id),dx=a.x-b.x,dy=a.y-b.y,d=Math.max(1,Math.hypot(dx,dy)),f=2600/(d*d);const fa=force.get(nodes[i].id),fb=force.get(nodes[j].id);fa.x+=dx/d*f;fa.y+=dy/d*f;fb.x-=dx/d*f;fb.y-=dy/d*f;}
      for(const e of links){const a=graphPositions.get(e.source),b=graphPositions.get(e.target),d=Math.max(1,Math.hypot(a.x-b.x,a.y-b.y)),f=(d-100)*.012;const fa=force.get(e.source),fb=force.get(e.target);fa.x-=(a.x-b.x)/d*f;fa.y-=(a.y-b.y)/d*f;fb.x+=(a.x-b.x)/d*f;fb.y+=(a.y-b.y)/d*f;}
      for(const n of nodes){const p=graphPositions.get(n.id),f=force.get(n.id);p.x=Math.max(45,Math.min(915,p.x+Math.max(-6,Math.min(6,f.x))));p.y=Math.max(45,Math.min(620,p.y+Math.max(-6,Math.min(6,f.y))));}
    }
  }
  if(innerWidth<=600&&graphFocused&&nodes.length<=9){
    const ordered=nodes.filter(n=>n.id!==graphSelected);ordered.splice(Math.floor(ordered.length/2),0,nodes.find(n=>n.id===graphSelected));
    ordered.forEach((n,i)=>graphPositions.set(n.id,{x:480,y:75+i*120}));
    graphCanvas.setAttribute("viewBox",`320 0 320 ${nodes.length*120+30}`);graphCanvas.style.height=(nodes.length*112+30)+"px";return;
  }
  graphCanvas.style.height="";
  if(graphFocused&&graphVisible.size<=9&&graphVisible.size){const points=[...graphVisible].map(id=>graphPositions.get(id));const minY=Math.min(...points.map(p=>p.y)),maxY=Math.max(...points.map(p=>p.y));graphCanvas.setAttribute("viewBox",`0 ${minY-110} 960 ${Math.max(350,maxY-minY+220)}`);}else graphCanvas.setAttribute("viewBox","0 0 960 680");
}
function drawGraph(){
  graphCanvas.replaceChildren();
  const defs=svgNode("defs",{}),shadow=svgNode("filter",{id:"nodeShadow",x:"-30%",y:"-40%",width:"160%",height:"190%"});shadow.append(svgNode("feDropShadow",{dx:0,dy:5,stdDeviation:7,"flood-color":"#233f68","flood-opacity":.09}));defs.append(shadow);graphCanvas.append(defs);
  const cards=graphFocused&&graphVisible.size<=9;

  const layer=svgNode("g",{transform:`translate(${graphTransform.x} ${graphTransform.y}) scale(${graphTransform.k})`});graphCanvas.append(layer);
  const near=graphSelected?neighbors(new Set([graphSelected])):new Set();
  for(const e of graphData.edges){if(!graphVisible.has(e.source)||!graphVisible.has(e.target))continue;const a=graphPositions.get(e.source),b=graphPositions.get(e.target),active=e.source===graphSelected||e.target===graphSelected;
    if(cards&&a.x===b.x){const down=b.y>a.y,sy=a.y+(down?44:-44),ty=b.y+(down?-44:44);layer.append(svgNode("path",{d:`M ${a.x+104} ${sy} C 630 ${sy}, 630 ${ty}, ${b.x+104} ${ty}`,fill:"none",stroke:"#9bb5da","stroke-width":1.5}));}else if(cards){const fromRight=b.x>a.x,sx=a.x+(fromRight?104:-104),tx=b.x+(fromRight?-104:104),mx=(sx+tx)/2;
      layer.append(svgNode("path",{d:`M ${sx} ${a.y} C ${mx} ${a.y}, ${mx} ${b.y}, ${tx} ${b.y}`,fill:"none",stroke:active?"#8eadd9":"#d8e3f1","stroke-width":2}));
      const lx=mx,ly=(a.y+b.y)/2;layer.append(svgNode("rect",{x:lx-29,y:ly-10,width:58,height:20,rx:10,fill:"#f2f6fc"}),svgNode("text",{x:lx,y:ly+4,"text-anchor":"middle",class:"edge-label"},e.label));
    }else layer.append(svgNode("line",{x1:a.x,y1:a.y,x2:b.x,y2:b.y,stroke:active?"#779bcf":"#d7e2ef","stroke-width":active?2:1,opacity:active?1:.55}));
  }

  for(const n of graphData.nodes){if(!graphVisible.has(n.id))continue;const p=graphPositions.get(n.id),selected=n.id===graphSelected,muted=graphSelected&&!near.has(n.id),color=graphKinds[n.kind][1],radius=n.kind==="rule"||n.kind==="company"?20:12;
    const g=svgNode("g",{transform:`translate(${p.x} ${p.y})`,class:"network-node",tabindex:0,role:"button","aria-label":graphKinds[n.kind][0]+"："+n.label,"data-node":n.id,opacity:muted?.45:1});
    if(cards){
      if(selected)g.append(svgNode("rect",{x:-111,y:-51,width:222,height:102,rx:21,fill:color,opacity:.09}));
      g.append(svgNode("rect",{x:-104,y:-44,width:208,height:88,rx:16,fill:selected?"#f4f8ff":"#fff",stroke:selected?color:"#dee7f2","stroke-width":selected?1.6:1,filter:"url(#nodeShadow)"}));
      g.append(svgNode("rect",{x:-88,y:-27,width:25,height:25,rx:8,fill:color,opacity:.12}),svgNode("text",{x:-75.5,y:-10,"text-anchor":"middle",fill:color,"font-size":13}, {policy:"§",clause:"¶",concept:"◉",condition:"?",exception:"!",audit:"▤",rule:"◇",metric:"≋",law:"§",risk:"!",source:"▤",company:"▥",entity:"◉",relation:"↔",trade:"¥"}[n.kind]));
      g.append(svgNode("text",{x:-54,y:-11,fill:color,"font-size":11,"font-weight":600},graphKinds[n.kind][0]+(n.kind==="rule"?" · "+(n.rule_code||n.id):"")));
      const label=n.label.replace(/[《》]/g,"");
      g.append(svgNode("text",{x:-88,y:13,fill:"#263c58","font-size":13,"font-weight":600},label.length>13?label.slice(0,13)+"…":label));
      const sub=n.kind==="rule"?graphRuleLevels[n.rule_level||"unspecified"]+(n.region?" · "+n.region:""):n.value!=null?Number(n.value).toLocaleString("zh-CN"):n.kind==="metric"?"查看取数要求":n.kind==="law"?"查看条文与官方来源":n.audit_period||n.period||n.category||"查看关联证据";
      g.append(svgNode("text",{x:-88,y:31,fill:"#8a9ab0","font-size":10},sub.length>21?sub.slice(0,21)+"…":sub));
    }else{
      if(selected)g.append(svgNode("circle",{r:radius+9,fill:color,opacity:.14}));g.append(svgNode("circle",{r:radius,fill:selected?color:"white",stroke:color,"stroke-width":selected?3:1.5}));
      g.append(svgNode("text",{"text-anchor":"middle",y:4,fill:selected?"white":color,"font-size":12,"font-weight":600},{policy:"§",clause:"¶",concept:"◉",condition:"?",exception:"!",audit:"▤",company:"▥",entity:"◉",relation:"↔",trade:"¥",rule:"◇",metric:"≋",risk:n.status==="hit"?"!":n.status==="pass"?"✓":"?",law:"§",source:"▤"}[n.kind]));
      if(selected||graphFocused||n.kind==="rule"||n.kind==="company")g.append(svgNode("text",{"text-anchor":"middle",y:radius+18,class:"node-label"},!selected&&!graphFocused&&n.kind==="rule"?(n.rule_code||n.id):n.label.length>13?n.label.slice(0,13)+"…":n.label));
    }
    if(!cards&&n.kind==="rule")g.append(svgNode("text",{"text-anchor":"middle",y:radius+31,class:"node-label"},graphRuleLevels[n.rule_level||"unspecified"]));
    g.append(svgNode("title",{},graphKinds[n.kind][0]+"："+n.label));g.addEventListener("click",()=>{if(!graphDragged)selectGraphNode(n.id);});g.addEventListener("keydown",e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();selectGraphNode(n.id);}});layer.append(g);
  }
  $("graphMode").textContent=graphFocused?"关联视图":"全景视图";
  $("graphOverview").classList.toggle("selected",!graphFocused);$("graphFocus").classList.toggle("selected",graphFocused);
  updateGraphStats();
}
function selectGraphNode(id){
  graphSelected=id;drawGraph();renderNode();
  if(graphData.partial&&!hasPreviewNeighborhood([id]))ensureGraphComplete();
}
function renderNode(){
  const box=$("knowledgeDetail"),n=graphData.nodes.find(n=>n.id===graphSelected);box.replaceChildren();updateAIContext();if(!n){box.append(el("p","empty","选择节点查看来源和关联。"));return;}
  const badge=el("span","node-kind",graphKinds[n.kind][0]);badge.style.color=graphKinds[n.kind][1];
  box.append(badge,el("h3",null,n.kind==="clause"&&n.policy_title?`《${n.policy_title}》${n.label}`:n.label));
  if(["rule","risk"].includes(n.kind)){box.append(el("p","ev-title","规则级别"),el("p","kv",graphRuleLevels[n.rule_level||"unspecified"]));if(n.region)box.append(el("p","ev-title","适用地域"),el("p","kv",n.region));}
  const shown=new Set();
  const field=(key,label)=>{if(shown.has(key)||n[key]===undefined||n[key]===null||n[key]==="")return;shown.add(key);const map=NODE_VALUE_TEXT[key];box.append(el("p","ev-title",key==="content"&&n.content_label?n.content_label:label),el("p","kv",map?(map[n[key]]||n[key]):n[key]));};
  for(const [key,label]of NODE_FIELDS[n.kind]||[])field(key,label);
  for(const [key,label]of GENERIC_FIELDS)field(key,label);
  if(n.audit_id||graphData.audit_id)box.append(action("打开审计证据",()=>openAudit(n.audit_id||graphData.audit_id)));
  for(const url of n.references||[]){if(!/^https?:\/\//i.test(url))continue;const a=el("a","kv","官方来源 ↗");a.href=url;a.target="_blank";a.rel="noopener noreferrer";box.append(a,el("br"));}
  box.append(el("p","ev-title","相邻节点"));for(const e of graphData.edges.filter(e=>e.source===n.id||e.target===n.id)){const other=graphData.nodes.find(v=>v.id===(e.source===n.id?e.target:e.source));if(!graphAllowed.has(other.id))continue;box.append(action(e.label+" · "+other.label,()=>{graphVisible.add(other.id);if(!graphPositions.has(other.id))layoutGraph();selectGraphNode(other.id);}));}
}
let investigation=null;
function studentTaskMode(){
  return currentUser?.org_type==="university"&&currentUser.education_role==="student"&&!currentUser.legacy_teaching;
}
let courseRows=[],courseLoad=0,courseStatus="";
function courseKey(row){return row.kind+":"+row.id;}
function courseLabel(row){return (row.kind==="paper"?"考试":"作业")+" · "+row.title;}
function selectCourseTasks(study){
  const draft=$("graphQuestion").value;
  closeTaskPicker();
  window.setInvestigation({study,ready:study.length>0});
  $("graphQuestion").value=draft;
  $("graphQuestion").focus();
}
async function loadCourseRows(){
  const ticket=++courseLoad,owner=currentUser.id,version=graphRequest;
  const active=()=>ticket===courseLoad&&graphCurrent(version,owner)&&studentTaskMode();
  courseRows=[];courseStatus="正在读取考试与作业…";
  const paint=()=>{
    if(!$("taskPicker").hidden)taskOptions($("taskChoices"),$("taskSearch").value);
    if(investigation?.study?.length===0)renderTaskTools();
  };
  paint();
  try{
    const {items}=await api("/api/training/tasks");
    if(!active())return;
    courseRows=items.filter(row=>["assignment","paper"].includes(row.kind)&&["published","closed"].includes(row.state));
    courseStatus="";
  }catch(error){if(!active())return;courseStatus="无法读取课程任务："+error.message;}
  paint();
}
function courseOptions(box,filter,limit){
  const chosen=investigation?.study||[],words=filter.trim().toLowerCase().split(/\s+/);
  box.replaceChildren();
  for(const row of courseRows){
    if(chosen.some(t=>courseKey(t)===courseKey(row)))continue;
    const label=courseLabel(row),progress=row.submitted_mine+"/"+row.question_count+" 题已交";
    const info=[row.course_name,progress,row.state==="closed"?"已截止":row.due_at?.slice(0,10)].filter(Boolean).join(" · ");
    if(!words.every(word=>(label+" "+info+(row.kind==="paper"?" 试卷":"")).toLowerCase().includes(word)))continue;
    const button=action(label,()=>selectCourseTasks([...chosen,row]));
    button.type="button";button.className="task-choice";button.disabled=chosen.length>=4;
    button.append(el("small","",button.disabled?"最多引用 4 项":info));box.append(button);
    if(box.childElementCount===limit)break;
  }
  if(!box.childElementCount)box.append(el("p","muted",courseStatus||(courseRows.length?"没有更多匹配的考试或作业":"暂无已开放的考试或作业")));
}
window.setInvestigation=(value,keepChat=false)=>{
  const changed=JSON.stringify(investigation)!==JSON.stringify(value);
  investigation=value;
  if(!changed)return;
  clearChatFiles();
  if(keepChat&&value){
    nodeQuestionKey=graphContextKey();
  }else $("graphQuestion").value="";
  closeTaskPicker();updateAIContext();
};
let chatFiles=[];
function clearChatFiles(){
  chatFiles=[];
  $("chatFileInput").value="";
  if($("chatFileDialog").open)$("chatFileDialog").close();
}
function investigationPath(item){
  return "/api/enterprise/input-tasks/"+encodeURIComponent(item.task)+"/investigation";
}
function showCheckSources(turn,citations){
  const panel=el("details","kg-evidence-section");
  panel.append(el("summary",null,"查看当时的依据"));
  for(const [name,ref] of Object.entries(citations)){
    panel.append(el("p","kv",name+" · "+(ref.topic||ref.title||"")+" "+(ref.期间||[]).join(" 至 ")));
    for(const row of ref.项目||[])panel.append(el("p","kv",row.名称+" · "+row.状态));
    for(const pair of ref.变化||[]){
      panel.append(el("strong","",pair.前期.join(" 至 ")+" → "+pair.后期.join(" 至 ")));
      for(const row of pair.项目)panel.append(el("p","kv",row.名称+" · "+row.变化));
    }
    if(ref.amount!=null)panel.append(el("p","kv","核查差额 "+ref.amount+" "+(ref.unit||"")));
    if(ref.版本)panel.append(el("p","muted","历史任务版本 V"+ref.版本));
    if(ref.task_id)panel.append(action("打开往期任务",()=>window.KnowledgeRetrieval.openTask(ref.task_id)));
    if(ref.text)panel.append(el("p","kv",(ref.clause_id||ref.source_position||"待核实材料")+" · "+ref.text));
    for(const gap of ref.缺口||[])if(gap.description||gap.reason)panel.append(el("p","muted",gap.description||gap.reason));
    for(const f of ref.facts||[])panel.append(el("p","kv",f.name+"："+(f.state==="known"?f.value+" "+(f.unit||""):"待核实")+" · "+(f.source_ids||[]).join("、")));
    if(ref.source_id)panel.append(el("p","muted","来源 "+ref.source_id+" · 待人工核实"));
    if(ref.evaluation)panel.append(el("p","muted","筛查条件："+({TRUE:"满足",FALSE:"未满足",UNKNOWN:"待核实"}[ref.evaluation]||ref.evaluation)));
  }
  turn.append(panel);
}
async function reviewAnswer(turn,item,row){
  const targets=row.review_choices;
  if(!targets?.length||item.archived||item.attachments?.length||!row.dialog_id)return reviewAction(turn,item,row);
  const state=el("p","muted","");
  turn.append(state);
  const run=async target=>{
    const {file_id,record_id,field}=target;
    state.textContent="正在请求复检 "+[target.file,target.position,target.label].join(" · ");
    try{
      await window.KnowledgeRetrieval.review(item,{reinspection:{file_id,record_id,field,
        dialog_id:row.dialog_id,reason:row.question.slice(0,300)}});
    }catch(error){state.textContent="未确认复检结果，"+error.message;reviewAction(turn,item,row);}
  };
  if(targets.length===1)return run(targets[0]);
  for(const t of targets)turn.append(action([t.file,t.position,t.subject,t.label].filter(Boolean).join(" · "),()=>run(t)));
}
function reviewAction(turn,item,row){
  if(!item.archived&&!item.attachments?.length&&row.dialog_id)turn.append(action("复检原件",async()=>{
    switchPanel("uploadPanel");await coreInputs.openTask(item.task,row);
  }));
}
async function loadInvestigation(item,key){
  const box=$("graphMessages"),anchor=el("details","kg-evidence-section");
  box.append(anchor);
  try{
    const rows=await api(investigationPath(item)+"?rule_id="+encodeURIComponent(item.rule)+"&compare="+encodeURIComponent(item.attachments.map(a=>a.task_id).join(",")));
    if(key!==nodeQuestionKey||!anchor.isConnected)return;
    if(!rows.length){anchor.remove();return;}
    anchor.append(el("summary",null,"调查记录 · "+rows.length+" 条"));
    anchor.open=rows.length<=3;
    for(const row of rows){
      const turn=el("div","ai-answer");
      turn.append(el("p","muted",new Date(row.time).toLocaleString("zh-CN",{hour12:false})+" · V"+row.revision+(row.note?" · "+row.note:"")));
      if(row.note){
        for(const change of row.changes|| (row.field?[row]:[])){
          const value=["unclear","conflict"].includes(change.status)?null:change.after??change.candidate;
          turn.append(el("p","",[change.file,change.position,change.subject,change.label||change.field,
            (typeof change.before==="object"?JSON.stringify(change.before):change.before)+" → "+(value==null?"待核实":typeof value==="object"?JSON.stringify(value):value),change.unit,row.field&&row.reason,row.actor_name||row.actor].filter(Boolean).join(" · ")));
        }
        if(row.dialog_id&&rows.some(t=>t.question&&t.dialog_id===row.dialog_id))turn.append(action("回到提问",()=>document.getElementById("dialog-"+row.dialog_id)?.scrollIntoView({block:"center"})));
      }
      if(row.question){
        turn.id="dialog-"+row.dialog_id;reviewAction(turn,item,row);
        turn.append(el("p","ai-question",row.question),el("div","ai-text",row.answer));
        showCheckSources(turn,row.citations);
      }
      anchor.append(turn);
    }
    window.KnowledgeRetrieval.reviewResult(box,item,rows);
    box.scrollTop=box.scrollHeight;
  }catch(error){if(key===nodeQuestionKey)anchor.textContent="记录加载失败："+error.message;}
}
function checkContext(item){
  const context=$("graphAIContext");
  $("graphSend").disabled=graphBusy||!item.ready||item.stale;
  if(item.study){
    context.textContent=item.ready?"已引用 "+item.study.length+" 项 · 仅使用已开放的成绩与解析":"选择考试或作业，或点击「＋」搜索";
    return;
  }
  if(!item.task){
    context.textContent="请点击「＋」引用已完成的检查任务";
    return;
  }
  let label;
  if(item.ready){
    label=(item.attachments.length?"跨期对比":item.topic)+" · V"+item.revision;
  }else if(item.readyReason==="loading"){
    label="正在同步检查结果…";
  }else if(item.readyReason==="no_saved_checks"&&item.checkTotal){
    label=`已生成 ${item.checkTotal} 项检查，正在同步图谱…`;
  }else{
    label="尚未完成检查，请先运行检查";
  }
  context.replaceChildren(el("strong","",label));
  if(item.attachments.length)context.append(el("span","muted"," · 共 "+(1+item.attachments.length)+" 次检查"));
  else if(item.stats&&item.ready)context.append(el("span","muted",`${item.stats.total} 项 · ${item.stats.clues} 条线索 · ${item.stats.needs_review} 待复核`));
  if(item.ready&&!item.archived&&!item.attachments.length)context.append(action("重检",()=>$('kgRecheck').click()));
  if(item.stale)context.append(el("span","muted"," 材料已更新，请先重检"));
  if(item.archived)context.append(el("span","muted"," 已归档 · 仍可追问"));
}

function leaveTask(mode){
  graphQuestionMode=mode;
  if(investigation?.study)window.setInvestigation(null);
  else if(investigation)window.KnowledgeRetrieval.mode(false);
  closeTaskPicker();updateAIContext();
}
function selectedTasks(){
  return investigation?.task?[investigation.task,...investigation.attachments.map(a=>a.task_id)]:[];
}
function taskPeriod(t){
  const year=t.start_date?.slice(0,4),month=Number(t.start_date?.slice(5,7));
  if(t.range_kind==="quarter")return year+" 年第"+"一二三四"[Math.floor((month-1)/3)]+"季度";
  if(t.range_kind==="month")return year+" 年 "+month+" 月";
  if(t.range_kind==="year")return year+" 年";
  return t.start_date+" 至 "+t.end_date;
}
function closeComposerTools(){
  $("composerTools").hidden=true;
  $("composerPlus").setAttribute("aria-expanded","false");
}
function closeTaskPicker(){
  closeComposerTools();
  $("taskPicker").hidden=true;
  $("taskChoices").replaceChildren();
  $("taskSearch").value="";
}
async function chooseTasks(ids){
  const draft=$("graphQuestion").value,owner=currentUser?.id;
  closeTaskPicker();
  await window.KnowledgeRetrieval.attach(ids);
  if(owner===currentUser?.id&&investigation?.task===(ids[0]||"")){
    $("graphQuestion").value=ids.length?draft:"";$("graphQuestion").focus();
  }
}
function taskOptions(box,filter="",limit=100){
  if(studentTaskMode())return courseOptions(box,filter,limit);
  const rows=window.KnowledgeRetrieval?.rows()||[],ids=selectedTasks();
  const first=rows.find(r=>r.id===ids[0]);
  const clean=s=>s.toLowerCase().replace(/\s/g,"");
  box.replaceChildren();
  for(const row of rows){
    if(ids.includes(row.id))continue;
    const t=row.task,period=taskPeriod(t),name=t.company_name;
    const month=Number(t.start_date?.slice(5,7)),quarter=Math.ceil(month/3);
    const aliases=[name,period,t.start_date,t.end_date,month+"月","第"+quarter+"季度","Q"+quarter];
    const query=filter.trim().toLowerCase().split(/\s+|(?<=\D)(?=\d{1,4}(?:年|月|季|-|$))/);
    if(!query.every(word=>clean(aliases.join(" ")).includes(word)))continue;
    const b=action(name,()=>chooseTasks([...ids,row.id]));
    b.type="button";b.className="task-choice";
    const blocked=first&&(!t.tax_no||t.tax_no!==first.task.tax_no);
    b.disabled=!!blocked||ids.length>=4||!!(first&&!row.checks?.total);
    b.append(el("small","",period+" · "+(blocked?"仅限同一企业":ids.length>=4?"最多引用 4 个任务":
      row.status==="archived"?"已归档":row.checks?.total?row.checks.total+" 项检查 · "+row.checks.clues+" 条线索":"尚未检查")));
    box.append(b);
    if(box.childElementCount===limit)break;
  }
  if(!box.childElementCount)box.append(el("p","muted",rows.length?"没有更多匹配的任务":"暂无可用任务，请先检查企业资料"));
}
function openTaskPicker(){
  if($("composerPlus").hidden||graphBusy)return;
  closeComposerTools();
  $("taskPicker").hidden=false;$("composerPlus").setAttribute("aria-expanded","true");
  if(studentTaskMode())void loadCourseRows();else taskOptions($("taskChoices"));
  $("taskSearch").focus();
}
function renderTaskTools(){
  const student=studentTaskMode();
  const allowed=(student||(currentUser?.org_type!=="university"&&["accountant","org_admin"].includes(currentUser?.role)))&&!graphData.audit_id&&!graphData.taxpayer_id;
  $("graphAskTask").querySelector("span").textContent=student?"考试作业":"企业核查";
  const label=student?"引用考试或作业":"引用任务";
  $("attachTask").setAttribute("aria-label",label);
  $("attachTask").querySelector("span").textContent=label;
  $("attachTask").querySelector("small").textContent=student?"搜索课程和任务":"搜索企业和检查期间";
  $("taskSearch").placeholder=student?"搜索课程、考试或作业":"搜索企业、年份、季度或月份";
  $("taskSearch").setAttribute("aria-label",student?"搜索考试或作业":"搜索检查任务");
  $("graphAskTask").hidden=$("composerPlus").hidden=!allowed;
  $("composerPlus").disabled=graphBusy;
  if(!allowed||graphBusy)closeTaskPicker();
  const ids=selectedTasks(),chips=$("taskChips"),box=$("graphMessages");
  const study=investigation?.study;
  chips.replaceChildren();chips.hidden=!ids.length&&!study?.length;
  const blocked=student?(study?.length?"":"请先引用考试或作业"):!ids.length?"请先引用任务":investigation.archived?"任务已归档":
    investigation.stale?"材料已更新，请先重检":!investigation.ready?(investigation.readyReason==="loading"?"正在同步检查结果…":investigation.checkTotal?`已生成 ${investigation.checkTotal} 项检查，正在同步图谱…`:"尚未完成检查，请先运行检查"):"";
  $("addTaskFile").disabled=graphBusy||!!blocked;
  $("chatUploadHint").textContent=blocked||"从设备选择文件";
  $("graphAssistant").classList.toggle("task-mode",!!investigation);
  if(!investigation||!allowed)return;
  if(study){
    for(const row of study){
      const chip=el("div","task-chip"),name=courseLabel(row);
      const link=action(name,openTaskPicker),remove=action("×",()=>selectCourseTasks(study.filter(t=>t!==row)));
      link.type=remove.type="button";link.title=name+" · 添加其他任务";
      remove.setAttribute("aria-label","解除引用 "+name);
      chip.append(link,remove);chips.append(chip);
    }
  }
  if(!ids.length&&!study?.length){
    box.replaceChildren(el("p","muted",student?"我的考试与作业":"最近检查任务"));
    const recent=el("div","task-list");box.append(recent);taskOptions(recent,"",4);
  }
  for(const id of ids){
    const row=window.KnowledgeRetrieval.rows().find(t=>t.id===id);
    if(!row)continue;
    const chip=el("div","task-chip"),name=row.task.company_name+" · "+taskPeriod(row.task);
    const link=action(name,async()=>{
      if(id!==ids[0])await chooseTasks([id,...ids.filter(k=>k!==id)]);
      $("kgEvidencePanel").open=true;$("kgEvidencePanel").scrollIntoView({block:"start"});
    });
    link.title=name+" · 查看检查详情";
    const remove=action("×",()=>chooseTasks(ids.filter(k=>k!==id)));
    remove.setAttribute("aria-label","解除引用 "+name);
    link.type=remove.type="button";chip.append(link,remove);chips.append(chip);
  }
  for(const file of chatFiles){
    const chip=el("div","task-chip"),label=el("span","chat-file-name","附件 · "+file.name);
    const remove=action("×",()=>{chatFiles=chatFiles.filter(f=>f!==file);renderTaskTools();});
    remove.type="button";remove.disabled=graphBusy;remove.setAttribute("aria-label","移除 "+file.name);
    chip.append(label,remove);chips.append(chip);chips.scrollTop=chips.scrollHeight;
  }
}
window.renderTaskTools=renderTaskTools;
$("composerPlus").onclick=()=>{
  if(!$("composerTools").hidden||!$("taskPicker").hidden)return closeTaskPicker();
  $("composerTools").hidden=false;
  $("composerPlus").setAttribute("aria-expanded","true");
  $("composerTools").querySelector("button:enabled").focus({preventScroll:true});
};
$("composerTools").onkeydown=e=>{
  if(e.key==="Escape"){e.preventDefault();closeComposerTools();$("composerPlus").focus();}
  if(e.key==="ArrowDown"||e.key==="ArrowUp"){
    e.preventDefault();
    const buttons=Array.from($("composerTools").querySelectorAll("button:enabled"));
    buttons[(buttons.indexOf(e.target)+1)%buttons.length].focus();
  }
};
$("attachTask").onclick=openTaskPicker;
$("addTaskFile").onclick=()=>{
  if(graphBusy||!investigation?.ready||investigation.stale||investigation.archived)return;
  closeTaskPicker();
  if(investigation.study){
    $("chatFileTarget").textContent=investigation.study.map(courseLabel).join("、");
    $("chatFilePolicy").textContent="附件只用于本轮答疑，不会提交作业或试卷。";
  }else{
    const row=window.KnowledgeRetrieval.rows().find(r=>r.id===investigation.task);
    $("chatFileTarget").textContent="同步至 "+investigation.company+(row?" · "+taskPeriod(row.task):"");
    $("chatFilePolicy").textContent="回答引用的原件会自动加入「额外材料」并触发本地重检。";
  }
  $("chatFileError").textContent="";$("chatFileInput").value="";
  $("chatFileNames").textContent="";$("chatFileDialog").showModal();
};
$("chatFilePick").onclick=()=>$("chatFileInput").click();
$("chatFileInput").onchange=()=>{
  $("chatFileError").textContent="";
  $("chatFileNames").textContent=Array.from($("chatFileInput").files,f=>f.name).join("、");
};
$("chatFileCancel").onclick=()=>$("chatFileDialog").close();
$("chatFileDialog").onclose=()=>{$("chatFileInput").value="";$("graphQuestion").focus();};
$("chatFileConfirm").onclick=()=>{
  const files=Array.from($("chatFileInput").files),error=$("chatFileError");
  if(!files.length)return error.textContent="请先选择材料。";
  if(files.length+chatFiles.length>3)return error.textContent="每次提问最多添加 3 份材料。";
  if(files.some(f=>!f.size||f.size>10*1024*1024||!/[.](pdf|xlsx?|csv|tsv)$/i.test(f.name)))
    return error.textContent="请选择支持的非空文件，每份不超过 10 MB。";
  const combined=[...chatFiles,...files];
  if(new Set(combined.map(f=>f.name)).size!==combined.length)return error.textContent="有同名文件，请核对后重新选择。";
  chatFiles.push(...files);$("chatFileDialog").close();renderTaskTools();
};
$("taskSearch").oninput=e=>taskOptions($("taskChoices"),e.target.value);
$("taskPicker").onkeydown=e=>{
  if(e.key==="Escape"){e.preventDefault();closeTaskPicker();$("graphQuestion").focus();}
  if(e.key==="Enter"&&e.target===$("taskSearch")){e.preventDefault();$("taskChoices").querySelector("button:enabled")?.click();}
};
if(!CSS.supports("field-sizing","content")){
  const question=$("graphQuestion");
  const fit=()=>{
    question.style.height="auto";
    question.style.height=question.scrollHeight+"px";
  };
  question.addEventListener("input",fit);
  question.addEventListener("focus",fit);
  $("graphQuestionForm").addEventListener("submit",()=>requestAnimationFrame(fit));
  new ResizeObserver(fit).observe($("graphQuestionForm"));
}
$("graphQuestion").addEventListener("keydown",e=>{
  if(e.key!=="Enter"||e.shiftKey||e.isComposing||e.keyCode===229||e.repeat)return;
  if(window.matchMedia("(pointer: coarse)").matches&&!e.ctrlKey&&!e.metaKey)return;
  e.preventDefault();
  if(!$("graphSend").disabled&&e.target.value.trim())$("graphQuestionForm").requestSubmit();
});
$("graphQuestion").addEventListener("input",e=>{
  const input=e.target,i=input.selectionStart;
  if(!e.isComposing&&!graphBusy&&!$("composerPlus").hidden&&i&&input.value[i-1]==="@"&&(i===1||!/[\w.]/.test(input.value[i-2]))){
    input.setRangeText("",i-1,i,"end");openTaskPicker();
  }
});
function dismissComposerTools(e){
  if($("taskPicker").hidden&&$("composerTools").hidden)return;
  if(!["taskPicker","composerTools","composerPlus"].some(id=>$(id).contains(e.target)))closeTaskPicker();
}
document.addEventListener("pointerdown",dismissComposerTools);
document.addEventListener("focusin",dismissComposerTools);
function graphRagMode(){return !investigation&&graphQuestionMode==="rag"&&!graphData.audit_id&&!graphData.taxpayer_id;}
function graphContextKey(){
  return [graphRequest,currentUser?.id,investigation?JSON.stringify(investigation):graphRagMode()?"rag":graphSelected].join(":");
}
function updateAIContext(){
  const n=graphData.nodes.find(n=>n.id===graphSelected),isPublic=!graphData.audit_id&&!graphData.taxpayer_id,rag=graphRagMode();
  const key=graphContextKey();
  if(key!==nodeQuestionKey){clearChatFiles();stopNodeQuestion();nodeQuestionKey=key;nodeQuestionHistory=[];setRagFollowup(null);$("graphMessages").replaceChildren();
    if(investigation?.ready&&!investigation.study)loadInvestigation(investigation,key);
  }
  $("graphQuestionModes").hidden=!isPublic;
  $("graphAskPublic").setAttribute("aria-pressed",String(rag));$("graphAskNode").setAttribute("aria-pressed",String(!investigation&&!rag));
  $("graphAskTask").setAttribute("aria-pressed",String(!!investigation));
  renderTaskTools();
  $("graphAIContext").textContent=rag?"公共税务知识 · 无需选择节点":n?"围绕："+n.label+(n.audit_period?" · "+n.audit_period:""):"请先在图谱中选择一个节点";
  $("graphSend").disabled=(!rag&&!n)||(!rag&&!graphData.ai?.configured)||graphBusy;
  const publicPrompts=["增值税进项税额抵扣有哪些规定？","小规模纳税人有哪些相关税务规定？","研发费用加计扣除有哪些规定？"];
  document.querySelectorAll(".ai-prompts [data-question]").forEach((button,i)=>{
    if(!button.dataset.nodeQuestion){button.dataset.nodeQuestion=button.dataset.question;button.dataset.nodeLabel=button.textContent;}
    if(investigation?.study){
      button.dataset.question=["请梳理我的任务进度和截止时间。","请根据已开放的解析总结我的易错点。","请给我一份有针对性的复习计划。"][i];
      button.textContent=["任务进度","易错点","复习建议"][i];return;
    }
    if(investigation){
      button.dataset.question=["请汇总当前检查的风险线索和依据。","还需要补充什么材料？","请对比往期，区分新增、持续、消失和无法比较的项目。"][i];
      button.textContent=["分析风险","所缺材料","对比往期"][i];return;
    }
    button.dataset.question=rag?publicPrompts[i]:button.dataset.nodeQuestion;
    button.textContent=rag?["进项抵扣","小规模纳税人","研发费用"][i]:button.dataset.nodeLabel;
  });
  if(investigation)checkContext(investigation);
}

function focusGraph(){if(!graphSelected)return;graphFocused=true;graphVisible=neighbors(new Set([graphSelected]));limitGraphView();layoutGraph();graphTransform={x:0,y:0,k:1};drawGraph();}
function hasPreviewNeighborhood(ids){
  const available=graphData.expandable_nodes;
  return available&&[...ids].every(id=>available.includes(id));
}
$("graphFocus").addEventListener("click",async()=>{
  if(graphSelected&&(hasPreviewNeighborhood([graphSelected])||await ensureGraphComplete()))focusGraph();
});
async function expandGraph(){
  if(!graphVisible.size)return;
  if(!hasPreviewNeighborhood(graphVisible)&&!await ensureGraphComplete())return;
  graphVisible=neighbors(graphVisible);
  if(!graphData.taxpayer_id&&!graphData.audit_id)limitGraphView();
  layoutGraph();drawGraph();
}
$("graphExpand").addEventListener("click",expandGraph);
function clearGraphFilters(){graphFilterRequest++;clearTimeout(graphFilterTimer);for(const id of ["knowledgeSearch","knowledgeCategory","graphRuleLevel","graphRegion","graphTaxType","graphPeriodStart","graphPeriodEnd"])$(id).value="";updateGraphRegions();updateGraphPeriodAll();}
$("graphOverview").addEventListener("click",async()=>{if(!await ensureGraphComplete())return;graphFocused=false;clearGraphFilters();graphTransform={x:0,y:0,k:1};filterGraph();});
$("graphCenter").addEventListener("click",()=>{graphTransform={x:0,y:0,k:1};layoutGraph();drawGraph();});
$("graphReset").addEventListener("click",()=>{clearGraphFilters();graphSelected=graphData.preview_center||null;graphFocused=false;graphDrag=null;graphDragged=false;graphPositions=new Map();graphTransform={x:0,y:0,k:1};filterGraph(true);graphTab(false);if(graphData.empty)$("graphCount").textContent="暂无关系数据。";});
function transformGraph(){
  const {x,y,k}=graphTransform;
  graphCanvas.lastElementChild?.setAttribute("transform",`translate(${x} ${y}) scale(${k})`);
}
function zoomGraph(factor,p={x:480,y:340}){const old=graphTransform.k,k=Math.max(.35,Math.min(3,old*factor));graphTransform.x=p.x-(p.x-graphTransform.x)*k/old;graphTransform.y=p.y-(p.y-graphTransform.y)*k/old;graphTransform.k=k;transformGraph();}
$("graphZoomIn").addEventListener("click",()=>zoomGraph(1.2));$("graphZoomOut").addEventListener("click",()=>zoomGraph(1/1.2));
function svgPoint(e){return new DOMPoint(e.clientX,e.clientY).matrixTransform(graphCanvas.getScreenCTM().inverse());}
graphCanvas.addEventListener("wheel",e=>{e.preventDefault();zoomGraph(e.deltaY<0?1.1:1/1.1,svgPoint(e));},{passive:false});
let graphDrag=null,graphDragged=false;
graphCanvas.addEventListener("pointerdown",e=>{if(e.button!==0)return;const p=svgPoint(e);graphDragged=false;graphDrag={id:e.target.closest("[data-node]")?.getAttribute("data-node"),p};});
window.addEventListener("pointermove",e=>{if(!graphDrag)return;const p=svgPoint(e),dx=p.x-graphDrag.p.x,dy=p.y-graphDrag.p.y;if(Math.abs(dx)+Math.abs(dy)>2)graphDragged=true;if(!graphDragged)return;graphDrag.p=p;if(graphDrag.id){const n=graphPositions.get(graphDrag.id);if(!n)return;n.x+=dx/graphTransform.k;n.y+=dy/graphTransform.k;drawGraph();}else{graphTransform.x+=dx;graphTransform.y+=dy;transformGraph();}});
window.addEventListener("pointerup",()=>{graphDrag=null;});window.addEventListener("pointercancel",()=>{graphDrag=null;});
function graphTab(ai){
  $("graphAssistant").hidden=!ai;$("knowledgeDetail").hidden=ai;
  $(ai?"graphContextRow":"inspectorHead").append($("inspectorExpand"));
  for(const [id,active] of [["nodeTab",!ai],["aiTab",ai]]){
    $(id).classList.toggle("active",active);
    $(id).setAttribute("aria-pressed",String(active));
  }
}
$("inspectorExpand").onclick=()=>{
  const button=$("inspectorExpand"),workspace=button.closest(".graph-workspace");
  const expanded=workspace.classList.toggle("graph-expanded");
  button.setAttribute("aria-expanded",String(expanded));
  button.title=expanded?"恢复图谱布局":"展开面板";
  button.setAttribute("aria-label",button.title);
  if(!expanded&&graphData.nodes.length){layoutGraph();drawGraph();}
  button.closest(".graph-inspector").scrollIntoView({block:"nearest"});
};
for(const slider of document.querySelectorAll("#knowledgePanel .graph-slider")){
  const choices=()=>Array.from(slider.querySelectorAll("button:not([hidden]):enabled"));
  slider.addEventListener("keydown",event=>{
    if(!["ArrowLeft","ArrowRight","Home","End"].includes(event.key))return;
    const items=choices(),i=items.indexOf(event.target);
    if(i<0)return;
    event.preventDefault();
    const next=event.key==="Home"?items[0]:event.key==="End"?items.at(-1):
      items[(i+(event.key==="ArrowRight"?1:-1)+items.length)%items.length];
    next.focus();next.click();
  });
  slider.addEventListener("pointerdown",event=>{
    if(!event.isPrimary||event.button!==0||!event.target.closest("button"))return;
    if(event.target.hasPointerCapture(event.pointerId))event.target.releasePointerCapture(event.pointerId);
    const start=event.clientX;
    const finish=e=>{
      if(event.pointerId!==e.pointerId)return;
      window.removeEventListener("pointerup",finish);
      window.removeEventListener("pointercancel",finish);
      if(e.type==="pointercancel"||Math.abs(e.clientX-start)<8)return;
      const target=choices().find(button=>{
        const r=button.getBoundingClientRect();
        return e.clientX>=r.left&&e.clientX<=r.right&&e.clientY>=r.top&&e.clientY<=r.bottom;
      });
      if(target&&target.getAttribute("aria-pressed")!=="true"){target.focus();target.click();}
    };
    window.addEventListener("pointerup",finish);
    window.addEventListener("pointercancel",finish);
  });
}
$("nodeTab").addEventListener("click",()=>graphTab(false));$("aiTab").addEventListener("click",()=>graphTab(true));
document.querySelectorAll("[data-question]").forEach(b=>b.addEventListener("click",()=>{setRagFollowup(null);$("graphQuestion").value=b.dataset.question;$("graphQuestion").focus();}));
let nodeQuestionController=null,nodeQuestionHistory=[],nodeQuestionKey=null,graphQuestionMode="rag",ragFollowup=null;
const ragFollowupDraft=el("div","ai-text"),ragFollowupLabel=el("span","muted");
const cancelRagFollowup=el("button","btn","取消补充");
cancelRagFollowup.type="button";
cancelRagFollowup.addEventListener("click",()=>{setRagFollowup(null);$("graphQuestion").focus();});
ragFollowupDraft.append(ragFollowupLabel,cancelRagFollowup);
ragFollowupDraft.hidden=true;
$("graphQuestionForm").insertBefore(ragFollowupDraft,$("graphComposer").parentElement);
function setRagFollowup(question){
  ragFollowup=question;
  ragFollowupDraft.hidden=!question;
  ragFollowupLabel.textContent=question?`正在补充「${question}」 `:"";
}
$("graphAskPublic").addEventListener("click",()=>leaveTask("rag"));
$("graphAskNode").addEventListener("click",()=>leaveTask("node"));
$("graphAskTask").addEventListener("click",()=>{
  if(studentTaskMode()){
    if(!investigation?.study)selectCourseTasks([]);
    void loadCourseRows();
  }else if(!investigation)window.KnowledgeRetrieval?.mode(true);
});
function stopNodeQuestion(){
  if(nodeQuestionController){nodeQuestionController.abort();nodeQuestionController=null;graphBusy=false;}
  $("graphStop").hidden=true;
}
$("graphStop").addEventListener("click",()=>{if(nodeQuestionController)nodeQuestionController.abort();});
const nodeGateLabels={answerable:"正在生成 · 引用待核对",clarify:"需要澄清",out_of_scope:"超出当前节点范围",insufficient:"当前依据不足"};
async function readNodeStream(response,onEvent){
  if(!response.ok){let body;try{body=await response.json();}catch{}throw new Error(typeof body?.detail==="string"?body.detail:"提问失败，请检查输入后重试。");}
  if(!response.body||!response.headers.get("content-type")?.includes("text/event-stream"))throw new Error("服务未返回问答流。");
  const reader=response.body.getReader(),decoder=new TextDecoder();let buffer="",done=false;
  try{
    while(true){
      const part=await reader.read();buffer+=decoder.decode(part.value||new Uint8Array(),{stream:!part.done});
      let lineEnd;while((lineEnd=buffer.indexOf("\n"))>=0){
        const line=buffer.slice(0,lineEnd).trimEnd();buffer=buffer.slice(lineEnd+1);
        if(!line.startsWith("data:"))continue;
        const event=JSON.parse(line.slice(5));onEvent(event);if(event.type==="done")done=true;
        if(event.type==="error")throw new Error(event.message);
      }
      if(buffer.length>1048576)throw new Error("回答过大，已停止。");
      if(part.done)break;
    }
    if(!done)throw new Error("连接中断，回答未完成，请重试。");
  }finally{await reader.cancel().catch(()=>{});reader.releaseLock();}
}
function citationLabels(sources){const map=new Map();for(const n of sources||[])if(n&&n.id)map.set(n.id,n.label||n.title||n.id);return map;}
function readableCitations(answer,map){
  return String(answer||"").replace(/\[([^\]\n]{1,200})\]/g,(all,raw)=>{
    const trimmed=raw.trim();
    if(/^节点ID\s*[:：]?\s*略?$/.test(trimmed))return all;
    const key=trimmed.replace(/^节点ID\s*[:：]?\s*/,"");
    return key&&map.has(key)?`[${map.get(key)}]`:all;
  });
}
function ragSourceCard(source){
  const details=el("details","ai-rag-source"),heading=el("summary",null,source.id+" · "+source.label);
  const version=source.version&&!/[a-f0-9]{12,}/i.test(source.version)?"版本 "+source.version:"";
  details.append(heading,el("p","muted",[source.issuer,source.document_no,version].filter(Boolean).join(" · ")));
  details.append(el("p","muted","适用时间："+(source.effective_from||"起始日期待核实")+" 至 "+(source.effective_to||"终止日期待核实")));
  const validity={unverified:"政策效力待核实",in_force:"库内记载有效，仍须核对时点",partially_modified:"部分修改",repealed:"已废止",expired:"已失效"};
  details.append(el("p","muted",(validity[source.validity_status]||"政策效力待核实")+" · "+(source.extraction_status==="verified"?"原文已复核":"原文待复核")));
  details.append(el("p","ai-text",source.content));
  const location=formatPolicySourceLocation(source.source_location);
  if(location)details.append(el("p","muted",location));
  if(/^https?:\/\//i.test(source.source_url||"")){const link=el("a",null,"查看来源网页 ↗");link.href=source.source_url;link.target="_blank";link.rel="noopener noreferrer";details.append(link);}
  return details;
}
function ragRetrievalProcess(manifest){
  const details=el("details","ai-reference-scope ai-retrieval-process");details.open=true;
  details.append(el("summary",null,"问题理解与检索过程"));
  if(manifest.question_received_at)details.append(el("p","muted","提问时间（北京时间）："+manifest.question_received_at.replace("T"," ").replace(/\+08:00$/,"")));
  const plan=manifest.query_planning,scope=manifest.scope||{};
  const periodText=p=>p.start===p.end?p.start:p.start+" 至 "+p.end;
  if(scope.date_source==="user_filter")details.append(el("p","muted","使用你指定的参考日期："+manifest.reference_date));
  else if(plan?.periods?.length){
    details.append(el("p","muted","识别时间（起止日期均包含）："));
    for(const range of plan.periods)details.append(el("p","muted",range.expression+" → "+periodText(range)));
  }else if(scope.periods?.length){
    details.append(el("p","muted","检索时间范围（起止日期均包含）："));
    for(const range of scope.periods)details.append(el("p","muted",periodText(range)));
  }else if(manifest.reference_date)details.append(el("p","muted","检索参考日期："+manifest.reference_date));
  else details.append(el("p","muted","未指定业务期间，将结合原文版本说明。"));
  if(plan?.status==="fallback")details.append(el("p","muted","本次问题整理未通过，已使用原始问题检索；请核对上方时间范围。"));
  if(plan?.facts?.length){
    details.append(el("p","muted","问题要点（原话摘录）："));
    for(const fact of plan.facts)details.append(el("p","muted",fact));
  }
  if(plan?.queries?.length){
    details.append(el("p","muted","辅助检索问题："));
    for(const query of plan.queries)details.append(el("p","muted",query));
  }
  if(manifest.supplement_queries?.length){
    details.append(el("p","muted","定向补检（第 "+manifest.retrieval_round+" 轮）"));
    for(const query of manifest.supplement_queries)details.append(el("p","muted",query));
  }
  else if(manifest.followup_queries?.length){
    details.append(el("p","muted","结合前文重新核对："+manifest.followup_queries.join("、")));
  }
  details.append(el("p","muted","已读取 "+manifest.node_ids.length+" 条原文，回答将结合下列来源："));
  return details;
}
function ragConditionReview(review){
  const details=el("details","ai-reference-scope ai-condition-review");
  const labels={passed:"已核对",revised:"已修订",clarify:"需补充事实",unavailable:"未完成",partial:"部分未完成"};
  details.append(el("summary",null,"条件核对 · "+(labels[review.status]||"未完成")));
  for(const report of review.parts?.length?review.parts:[review]){
    if(report!==review)details.append(el("p","ai-text",`${report.question} · ${labels[report.status]||"未完成"}`));
    for(const check of report.checks||[]){
      details.append(el("p","ai-text",check.note),el("p","muted",check.source_id+" · "+check.quote));
      if(check.known_facts?.length)details.append(el("p","muted","已知事实："+check.known_facts.join("；")));
      if(check.missing_facts?.length)details.append(el("p","muted","待补充："+check.missing_facts.join("；")));
    }
    for(const issue of report.issues||[])details.append(el("p","muted",issue));
  }
  return details;
}
function ragSourceChecks(event){
  const details=el("details","ai-reference-scope ai-source-checks");
  details.append(el("summary",null,"原文限制与例外 · "+event.source_checks.length+" 项待核对"),
    el("p","muted","以下来自检索候选原文，尚未判断是否适用于本题；正文引用与候选核对项分别列示。"));
  const sources=new Map((event.source_check_sources||[]).map(n=>[n.id,n]));
  for(const check of event.source_checks){
    const source=sources.get(check.source_id);
    details.append(el("p","muted",check.source_id+" · "+(source?.label||"原文核对项")),el("p","ai-text",check.text));
    if(/^https?:\/\//i.test(source?.source_url||"")){
      const link=el("a",null,"查看该项来源 ↗");link.href=source.source_url;link.target="_blank";link.rel="noopener noreferrer";details.append(link);
    }
  }
  return details;
}
let ragCardId=0;
// Keep stored turns within DialogueTurn limits. The current reply is sent in full.
function ragHistoryTurn(user,assistant){
  return {user:Array.from(user).slice(0,700).join(""),assistant:Array.from(assistant||"").slice(0,350).join("")};
}
function ragQuestionCard(parts, history, queries, onCardState){
  const card=el("div","rag-card");
  const confirmed=new Map();
  const pending=new Set(parts);
  const pages=parts.map((part,index)=>{
    const {multiple,options,help}=part.question_card;
    const page=el("div","rag-card-page");
    const fields=el("fieldset","rag-card-fields");
    const title=el("legend",null,part.answer);
    fields.append(title);
    const group="rag-choice-"+(++ragCardId);
    const choices=options.map(option=>{
      const label=el("label","rag-card-choice");
      const input=el("input");
      input.type=multiple?"checkbox":"radio";
      input.name=group;
      input.value=option;
      label.append(input,el("span",null,option));
      fields.append(label);
      return input;
    });
    const custom=el("textarea","rag-card-custom");
    custom.rows=2;
    custom.placeholder=choices.length?"或直接补充实际情况…":"请输入具体情况…";
    custom.setAttribute("aria-label","补充实际情况");
    const guide=el("details","rag-card-guide");
    guide.append(el("summary",null,"我不确定，怎么判断？"),el("p",null,help));
    const confirm=el("button","btn pdf rag-card-confirm","确认并继续");
    const skip=el("button","btn rag-card-skip","暂时跳过，分情况说明");
    const actions=el("div","rag-card-actions");
    confirm.type=skip.type="button";
    actions.append(confirm,skip);
    fields.append(custom,guide,actions);
    const summary=el("div","rag-card-summary");
    const edit=el("button","btn","修改");
    edit.type="button";
    edit.addEventListener("click",()=>{
      if(graphBusy)return;
      summary.hidden=true;
      fields.hidden=false;
      pending.add(part);
      onCardState("正在修改补充信息");
      (choices[0]||custom).focus();
    });
    summary.hidden=true;
    function value(){
      const selected=choices.filter(input=>input.checked).map(input=>input.value);
      return [...selected,custom.value.trim()].filter(Boolean).join("；");
    }
    function refresh(){confirm.disabled=!value();}
    fields.addEventListener("input",refresh);
    refresh();
    async function submit(scenarios){
      const question=scenarios?"这项暂时无法确认，请按不同情况说明。":value();
      if(!question||graphBusy||fields.disabled)return;
      fields.disabled=true;
      try{
        const context=history.slice(0,-1);
        let user=history.at(-1).user;
        for(const [other,answer] of confirmed){
          if(other===part)continue;
          context.push(ragHistoryTurn(user,other.answer));
          user=answer;
        }
        context.push(ragHistoryTurn(user,part.answer));
        const completed=await sendGraphQuestion({question,followup:part.question,memoryId:history.memoryId,history:context.slice(-5),scenarios,queries});
        if(completed){
          if(scenarios)confirmed.delete(part);
          else confirmed.set(part,question);
          fields.hidden=true;
          summary.replaceChildren(el("span",null,scenarios?"已跳过，按不同情况分析":question),edit);
          summary.hidden=false;
          pending.delete(part);
          if(pending.size)onCardState(`还有 ${pending.size} 项待补充`);
          else if(!confirmed.size)onCardState("已跳过追问");
          else onCardState(confirmed.size===parts.length?"已补充信息":"已补充部分信息，其余已跳过");
        }
      }finally{fields.disabled=false;}
    }
    confirm.addEventListener("click",()=>submit(false));
    skip.addEventListener("click",()=>submit(true));
    const header=el("div","rag-card-header");
    const step=parts.length>1?"第 "+(index+1)+" / "+parts.length+" 项":"补充信息";
    header.append(el("span",null,step+(multiple&&choices.length?" · 可多选":"")));
    if(parts.length>1){
      for(const [label,offset] of [["上一项",-1],["下一项",1]]){
        const move=el("button","btn",label);
        move.type="button";
        move.disabled=!parts[index+offset];
        move.addEventListener("click",()=>{
          page.hidden=true;
          pages[index+offset].hidden=false;
        });
        header.append(move);
      }
      page.append(header,el("p","muted",part.question));
    }else page.append(header);
    page.append(fields,summary);
    page.hidden=index!==0;
    card.append(page);
    return page;
  });
  return card;
}
function ragAnswerParts(container, parts, citationMap, review, history, queries, onCardState){
  const labels={answerable:"已回答",clarify:"需要补充",insufficient:"原文依据不足",out_of_scope:"超出税务知识范围"};
  const failed=new Set((review?.parts||[]).filter(part=>part.status==="unavailable").map(part=>part.id));
  container.replaceChildren();
  const questions=[];
  for(const part of parts){
    if(part.question_card&&history){
      questions.push({question:part.question,answer:part.question_card.question||part.answer,question_card:part.question_card});
      if(part.status==="clarify")continue;
    }
    const label=failed.has(part.id)?"条件核对未完成":labels[part.status];
    if(parts.length>1||!part.question_card)container.append(el("p","muted",`${label} · ${part.question}`));
    container.append(el("p","ai-text",readableCitations(part.answer,citationMap)));
    if(part.status==="clarify"){
      const reply=el("button","btn","补充这项");
      reply.type="button";
      reply.addEventListener("click",()=>{if(!graphBusy){setRagFollowup(part.question);$("graphQuestion").focus();}});
      container.append(reply);
    }
  }
  if(questions.length)container.append(ragQuestionCard(questions,history,queries,onCardState));
}
$("graphQuestionForm").addEventListener("submit",e=>{
  e.preventDefault();
  return sendGraphQuestion();
});
async function sendGraphQuestion(reply){
  const item=investigation;
  if(graphBusy||(item?(!item.ready||item.stale):(!graphRagMode()&&!graphSelected)))return;
  const draft=$("graphQuestion").value,question=reply?.question||draft.trim();if(!question)return;
  const node=graphSelected,audit=graphData.audit_id,taxpayer=graphData.taxpayer_id,version=graphRequest,owner=currentUser?.id;
  const publicMode=!audit&&!taxpayer,rag=graphRagMode(),controller=new AbortController(),key=nodeQuestionKey;
  const followup=rag?(reply?.followup||ragFollowup):null;
  const history=reply?.history||nodeQuestionHistory;
  let completed=false;
  nodeQuestionController=controller;
  const box=$("graphMessages"),turn=el("div","ai-answer"),state=el("p","muted",rag?"正在核对问题和上下文…":"正在读取节点及关联依据…"),text=el("div","ai-text","");
  turn.append(el("p","ai-question",question),state,text);box.append(turn);box.scrollTop=box.scrollHeight;
  graphBusy=true;$("graphSend").disabled=true;$("graphStop").hidden=false;
  // Keep the submitted question visible while retrieval runs and after it
  // finishes. Users can edit it for a follow-up instead of losing their input.
  const current=()=>graphCurrent(version,owner)&&nodeQuestionKey===key&&!controller.signal.aborted;
  let citationMap=new Map();
  const reviewedParts=new Map(),shownSources=new Set();
  function appendRagSources(sources){
    for(const source of sources){
      if(shownSources.has(source.id))continue;
      if(!shownSources.size)turn.append(el("p","muted ai-rag-heading","原文依据 · 展开查看"));
      shownSources.add(source.id);
      turn.append(ragSourceCard(source));
    }
  }
  try{
    if(item?.study){
      state.textContent="正在核对课程任务…";
      const form=new FormData();
      form.append("question",JSON.stringify({question,tasks:item.study.map(({kind,id})=>({kind,id})),history}));
      for(const file of chatFiles)form.append("files",file);
      renderTaskTools();
      const result=await api("/api/training/knowledge/task-ask",{method:"POST",signal:controller.signal,body:form});
      if(!current())return;
      text.textContent=result.answer;
      state.textContent="依据 · "+Object.values(result.citations).join("、");
      nodeQuestionHistory=[...history,{question,answer:result.answer.slice(0,1500)}].slice(-3);
      clearChatFiles();completed=true;
    }else if(item){
      const files=chatFiles.slice();
      const body=JSON.stringify({rule_id:item.rule,expected_revision:item.revision,attachments:item.attachments,question});
      let options={headers:{"Content-Type":"application/json"},body};
      state.textContent="正在核对检查记录…";
      if(files.length){
        renderTaskTools();
        const form=new FormData();form.append("question",body);
        for(const file of files)form.append("files",file);
        options={body:form};state.textContent="正在读取附件并核对检查记录…";
      }
      const result=await api(investigationPath(item)+(files.length?"/files":""),{method:"POST",signal:controller.signal,...options});
      if(!current())return;
      state.textContent="已保存 · V"+item.revision;text.textContent=result.answer;
      showCheckSources(turn,result.citations);completed=true;
      await reviewAnswer(turn,item,result);
      if(files.length){
        const used=files.filter((_,i)=>result.used_files.includes(i));
        clearChatFiles();renderTaskTools();
        if(!used.length)state.textContent+=" · 未引用附件，未同步";
        else{
          $("graphStop").hidden=true;
          state.textContent+=" · 正在同步并本地重检…";
          try{
            await window.KnowledgeRetrieval.syncFiles(item,used);
            state.textContent="已同步 "+used.map(f=>f.name).join("、")+" · 本地重检完成";
          }catch(error){state.textContent="回答已保存 · "+error.message;}
        }
      }
    }else if(publicMode){
      const body=rag?{question,conversation:history.slice()}:{question,previous_questions:history.slice()};
      if(rag&&!reply&&body.conversation.at(-1)?.assistant===""&&body.conversation.at(-1).user===question)
        body.conversation.pop();
      const memoryId=reply ? reply.memoryId : history.memoryId;
      if(rag&&memoryId)body.memory_id=memoryId;
      if(reply?.scenarios)body.scenarios=true;
      if(reply?.queries?.length)body.followup_queries=reply.queries;
      if(followup)body.followup_to=followup;
      if(!rag)body.node_id=node;
      // Match the API's UTF-8 body budget. Drop only fallback history, never the current question.
      const previous=rag?body.conversation:body.previous_questions;
      const encoder=new TextEncoder();
      while(previous.length&&encoder.encode(JSON.stringify(body)).length>24576)previous.shift();
      const response=await fetch(rag?"/api/knowledge/rag-ask":"/api/knowledge/node-ask",{method:"POST",credentials:"same-origin",signal:controller.signal,
        headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
      await readNodeStream(response,event=>{
        if(!current())return;
        // An interrupted stream has no trusted answer. Keep the accepted user turn only.
        if(rag&&event.memory_id&&(event.type==="context"||event.type==="error")){
          nodeQuestionHistory=[...body.conversation,ragHistoryTurn(question,"")].slice(-5);
          nodeQuestionHistory.memoryId=event.memory_id;
        }
        if(event.type==="context"){
          state.textContent=event.message;
          if(event.manifest.retrieval_round>1&&reviewedParts.size){
            reviewedParts.clear();
            shownSources.clear();
            text.replaceChildren();
            turn.querySelectorAll(".ai-rag-source,.ai-rag-heading").forEach(item=>item.remove());
          }
          citationMap=citationLabels(rag?(event.manifest.sources||[]):graphData.nodes);
          if(rag&&["not_run","conversation"].includes(event.manifest.retrieval_mode))return;
          turn.querySelectorAll(".ai-reference-scope").forEach(item=>item.remove());
          const details=rag?ragRetrievalProcess(event.manifest):el("details","ai-reference-scope");
          if(!rag)details.append(el("summary",null,"本次参考范围"));
          for(const id of event.manifest.node_ids){const n=event.manifest.sources?.find(n=>n.id===id)||graphData.nodes.find(n=>n.id===id);details.append(el("p","muted",n?.label||id));}
          if(event.manifest.message)details.append(el("p","muted",event.manifest.message));
          if(event.manifest.coverage?.omitted_candidates)details.append(el("p","muted","本次发送部分相关原文，尚未穷尽全部候选。"));
          if(event.manifest.capacity_source==="conservative_fallback")details.append(el("p","muted","模型未提供容量，使用保守容量限制。"));
          turn.insertBefore(details,text);
        }else if(event.type==="progress"&&event.message)state.textContent=event.message;
        else if(event.type==="gate")state.textContent=event.status==="out_of_scope"&&rag?"超出税务知识范围":nodeGateLabels[event.status]||"正在生成…";
        else if(event.type==="summary"&&event.text){const details=el("details","ai-reason-summary");details.append(el("summary",null,"回答依据说明"),el("p","ai-text",event.text));turn.insertBefore(details,text);}
        else if(event.type==="reviewed_part"&&rag){
          const nearBottom=box.scrollHeight-box.scrollTop-box.clientHeight<80;
          reviewedParts.set(event.part.id,event.part);
          ragAnswerParts(text,[...reviewedParts.values()].sort((a,b)=>a.id.localeCompare(b.id)),citationMap);
          appendRagSources(event.citations);
          state.textContent="已显示通过核对的回答 · 正在完成本轮";
          if(nearBottom)box.scrollTop=box.scrollHeight;
        }
        else if(event.type==="delta"&&!reviewedParts.size){const nearBottom=box.scrollHeight-box.scrollTop-box.clientHeight<80;text.textContent+=event.text;if(nearBottom)box.scrollTop=box.scrollHeight;}
        else if(event.type==="done"){
          if(rag&&event.status==="out_of_scope")nodeQuestionHistory=history;
          state.textContent=event.answer_source==="conversation"?"已完成 · 来自你的对话记录":
            event.status==="answerable"?(rag?"已完成 · 请结合引用原文核实":"已完成 · 引用节点已核对，原文状态请见来源"):event.status==="out_of_scope"&&rag?"超出税务知识范围":nodeGateLabels[event.status];
          const parts=rag?(event.parts||(event.status==="clarify"||event.question_card?[{...event,question:followup||question}]:null)):null;
          if(rag&&["answerable","clarify","insufficient"].includes(event.status)){
            const prompt=event.question_card?.question||parts?.find(part=>part.question_card)?.question_card.question;
            nodeQuestionHistory=[...body.conversation,ragHistoryTurn(question,prompt||event.answer)].slice(-5);
            if(event.memory_id)nodeQuestionHistory.memoryId=event.memory_id;
          }
          if(parts){
            ragAnswerParts(text,parts,citationMap,event.condition_review,nodeQuestionHistory,event.followup_queries,
              message=>{state.textContent=message;});
            const hasCard=parts.some(part=>part.question_card);
            if(hasCard){
              turn.querySelectorAll(".ai-retrieval-process").forEach(details=>{details.open=false;});
              const target=event.status==="answerable"?text:text.querySelector(".rag-card");
              if(target)box.scrollTop+=target.getBoundingClientRect().top-box.getBoundingClientRect().top-8;
            }
            if(event.status==="answerable"){
              if(hasCard)state.textContent="已说明适用条件 · 需要补充";
              else if(parts.some(part=>part.status==="clarify"))state.textContent="已回答部分问题 · 需要补充";
              else if(event.condition_review?.status==="partial")state.textContent="已回答部分问题 · 部分条件核对未完成";
              else if(parts.some(part=>part.status==="insufficient"))state.textContent="已回答部分问题 · 部分原文依据不足";
            }
          }else text.textContent=readableCitations(event.answer,citationMap);
          if(rag){
            setRagFollowup(null);
            appendRagSources(event.citations);
          }else if(event.citations.length){
            turn.append(el("p","muted","参考节点 · 点击查看"));
            for(const cited of event.citations)turn.append(action(cited.label,()=>{selectGraphNode(cited.id);focusGraph();renderNode();}));
          }
          if(rag&&event.condition_review)turn.append(ragConditionReview(event.condition_review));
          if(rag&&event.source_checks?.length)turn.append(ragSourceChecks(event));
          if(!rag&&event.status==="answerable")nodeQuestionHistory=[...nodeQuestionHistory,question.slice(0,500)].slice(-3);
          completed=true;
        }
      });
    }else{
      // Existing enterprise answers stay on their original, non-streaming endpoint.
      const result=await api("/api/knowledge/ask",{method:"POST",signal:controller.signal,headers:{"Content-Type":"application/json"},body:JSON.stringify({node_id:node,audit_id:audit,taxpayer_id:taxpayer,question})});
      if(!current())return;text.textContent=readableCitations(result.answer,citationLabels(graphData.nodes));state.textContent="已完成";
      for(const cited of result.citations)turn.append(action(cited.label,()=>{selectGraphNode(cited.id);focusGraph();renderNode();}));
    }
  }catch(err){
    if(graphCurrent(version,owner)&&nodeQuestionKey===key){
      state.textContent=controller.signal.aborted?"已停止 · 回答未完成":err.message;turn.dataset.incomplete="true";
      if(!reply&&$("graphQuestion").value==="")$("graphQuestion").value=draft;
    }
  }finally{
    if(nodeQuestionController===controller){nodeQuestionController=null;graphBusy=false;$("graphStop").hidden=true;updateAIContext();}
  }
  return completed;
}

let graphResizeTimer;window.addEventListener("resize",()=>{clearTimeout(graphResizeTimer);graphResizeTimer=setTimeout(()=>{if(graphData.nodes.length){layoutGraph();drawGraph();}},250);});
