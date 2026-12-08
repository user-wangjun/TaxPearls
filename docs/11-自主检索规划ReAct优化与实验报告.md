# 知识图谱自主检索规划（Bounded ReAct KG-RAG）优化与实验报告

本文记录 Knowledge Graph ReAct 自主检索规划模块的设计与实验验证。

## 1. 背景与优化目标

在 TaxPearls 企业财税合规核查场景中，原有知识图谱检索流程采用“规则上下文 + 单轮固定混合检索”模式（Baseline）：一次打包后直接送入 LLM 进行分析与引用校验。在 **4C4G VPS 部署约束**与本地轻量量化向量模型 **`BAAI/bge-small-zh-v1.5`（ONNX）** 条件下，单轮检索存在三类局限：

1. **缺口无法自主补救**：当首轮打包仅命中规则主干或缺失例外情形、下级条款及配套定义时，无法依据程序缺口或企业额外佐证线索二次补检。
2. **跨税种与失效噪声干扰**：轻量向量模型对跨税种语义近邻（如房产税免税与增值税免税）区分度有限，易将无关税种条款带入有限的上下文窗口。
3. **推理过程黑盒**：用户界面仅展示最终依据与提示，缺少“思考缺口 → 规划检索/图谱扩展 → 过滤观察 → 充分性评分 → 停机”的规划轨迹透明度。

本次优化在不引入重型第三方编排框架的前提下，实现了一套**有界、缺口驱动、确定性护栏约束的 ReAct（Reasoning + Acting）自主检索规划闭环**，并通过 **V1（初始接入）→ V2（早停/去重/容错调优）→ V3（图谱审核就绪 + 闭包章壳兜底）** 三轮真实数据库实测完成迭代验证。

---

## 2. 核心修改内容

所有代码改动位于独立工作区 `D:\CodeWorkspace\TaxPearls-agentic-rag` 的 `risk-and-reports-agentic-rag` 分支，核心架构保持原有“程序规则确定性判断不可被 LLM 推翻”和“只读材料包哈希不可变”边界。

### 2.1 有界 ReAct 编排引擎（`src/kg_retrieval/agent_loop.py`，新增 1,089 行）

1. **受控轮次与资源预算**：
   - 参数范围 `MIN_ROUNDS = 1`、`MAX_ROUNDS = 5`；调优后默认轮次 `DEFAULT_MAX_ROUNDS = 3`（接口默认 `1` 保持向后兼容，前端 UI 默认传 `3`）。
   - 单动作候选上限 `MAX_CANDIDATES_PER_ACTION = 5`，单轮最大新增有效条文 `MAX_CLAUSES_PER_ROUND = 6`，单轮增量正文字节上限 `MAX_ROUND_TEXT_BYTES = 18000`，全局受 `deadline` 与 `max_calls` 控制。
2. **适配小向量模型与 4C4G 内存的提示词与紧凑负载**：
   - `REFLECT_AND_PLAN_PROMPT`：要求严格 JSON 输出 `checklist`（5 项布尔核查状态）和 `missing_legal_needs`（每轮最多 2 个动作），禁止针对 `metric_missing` / `comparability_pending` 等企业财务数据缺失发起法规检索，限制生成 15–35 字书面化法条检索短语（上限 80 字）并避开数字/文号/敏感标识。
   - `DELTA_ANALYSIS_PROMPT`：仅围绕本轮新增且通过本地校验的条款出具 `insufficient_evidence` 类型补充说明，明确引用 `clause_ids`，不得推翻程序 `check.evaluation`。
   - `build_reflect_payload()`：仅传递前 15 条已召回条款摘要（截断 `100` 字）、前 5 条佐证材料摘要、前 6 条已校验结论摘要及图谱未展开前沿（`graph_frontier`），不传多轮完整聊天历史。
3. **两类受限自主工具与多重噪声过滤**：
   - `retrieve_policy()`：执行本地关键字（SQLite FTS5）+ 语义向量（`bge-small-zh-v1.5`）RRF 融合检索，并在 Top-K 截断前执行**早期税种预过滤**（允许目标税种、`TAX_ADMIN`/`ACCOUNTING`/`SOCIAL_INSURANCE` 支撑税种、未拆分 `MIXED` 税种，剔除明确跨税种政策并计入 `tax_rejected_ids`）。
   - `graph_frontier()` 与 `expand_graph()`：沿 `AMENDS`、`REPEALS`、`INTERPRETS`、`SUPPLEMENTS`、`HAS_EXCEPTION`、`HAS_SUBCLAUSE`、`APPLIES_TO`、`PROVIDES_CONTEXT`（含 `Entity <- APPLIES_TO - TaxRule <- DERIVES_RULE/PROVIDES_CONTEXT - Clause` 2 跳路径）探测与扩展未展开条款；当通过 `candidate` 非 `HAS_SUBCLAUSE` 边扩展时附加人工复核标记。
   - `_is_heading_shell()`：在 `_neighbor_clauses()`、`retrieve_policy()` 以及 `observe_candidates()`（拦截经由 `dependency_closure` / `parent_clause_id` 间接带入的目录节点）中过滤“第 X 编/章/节”纯标题壳节点。
   - `observe_candidates()`：对新增候选执行 `relation_search.dependency_closure` + `applicability.check`（校验有效期间、失效/废止与适用地区），输出分类拦截计数（`tax_type_mismatch` / `out_of_period` / `region_mismatch` / `other`）。
   - `StoreRetriever`：每次工具调用使用短生命周期 `store.connect()`，不在等待外部 LLM HTTP 响应期间持有 SQLite 连接。
4. **反注入与去重校验（`validate_reflection()`）**：
   - 校验所有 `anchor_id` 逐字来自 `allowed_anchor_ids`；拦截 `query`/`keywords` 中的数字、条文号（如“第X条”）及 15/18/20 位敏感证件/税号。
   - 除精确动作签名去重外，新增中文二元字符（bigram）Jaccard 近似去重（`NEAR_DUPLICATE_QUERY_THRESHOLD = 0.72`），阻断仅增删修饰词的跨轮或同轮重复检索。
   - 在 `run()` 中引入 **1 次带错重试**：若反思输出未通过格式或安全校验，附带 `validation_retry_hint` 重试 1 次；若仍失败，触发 `reflect_fallback` 并**保留上一轮已核验得分与清单**（不再清零）。
5. **100 分混合评估与 8 类停机/熔断策略**：
   - **程序确定性分（60 分）**：税种纯净度 15 + 必选依赖与变更链 20 + 例外与期间覆盖 15 + 佐证材料线索覆盖 10（`deterministic_score()`）。
   - **清单评估分（40 分）**：`tax_type_aligned`、`core_behavior_covered`、`exceptions_grounded`、`cross_references_resolved`、`supporting_clues_covered` 各占 8 分。
   - **早停与熔断原因（`STOP_REASON_LABELS`）**：
     - `score_sufficient`：总分 $\ge 85$ 且 `tax_type_aligned` 与 `core_behavior_covered` 均为 `true`（缺一不可）；
     - `score_converged`：第 2 轮起得分未超过历史最佳得分（在税种与核心行为对齐前提下收敛止损）；
     - `fact_blocked` / `no_actionable_gap`：无后续可执行法规补检动作（区分仅因企业财务资料缺失受阻或已无缺口）；
     - `no_new_valid_clauses` / `round_limit_reached` / `budget_exhausted` / `reflect_fallback` / `delta_fallback`。

### 2.2 后端服务、缓存与报告衔接

| 文件 | 主要修改 | 关键位置 |
| :--- | :--- | :--- |
| [webapp/knowledge_evidence.py](../webapp/knowledge_evidence.py) | `RetrievalBody` 新增 `agent_max_rounds`（1–5）；`analysis_profile()` 在多轮时将 `agent_loop.VERSION` 与轮次纳入指纹；`analyze()` 在首轮全部分批校验通过后启动 `agent_loop.run()`，并通过 `outbound.prepare`/`compact` 与 `validate_answer` 执行增量 `delta_analyze`；`validate_saved_analysis()` 复验所有 `delta_batch_results` 与汇总；`POST /api/knowledge/retrieve` 仅在 `agent_max_rounds > 1` 时注入 `StoreRetriever`（保持单轮 mock 兼容）；同步合入 `taxpayer_type` 过滤 | `agent_max_rounds`、`analyze`、`validate_saved_analysis`、`register` |
| [webapp/knowledge_runs.py](../webapp/knowledge_runs.py) | `CheckRunBody` 新增 `agent_max_rounds`；缓存命中校验对齐多轮 `analysis_profile`；多线程执行 `work()` 时按轮数传入 `StoreRetriever`；同步包含纳税人身份规则校验 | `CheckRunBody`、`start` |
| [webapp/core_reports.py](../webapp/core_reports.py#L29-L36) | `report_evidence(slot)` 将 `ai.agent_loop.supplemental_clauses` 中被 `ai.assessments` 实际引用的新增条款合并至正式导出报告依据列表（按 `clause_id` 去重） | `report_evidence` |

### 2.3 前端交互展示

| 文件 | 主要修改 | 关键位置 |
| :--- | :--- | :--- |
| [webapp/static/core-inputs.js](../webapp/static/core-inputs.js) | 批量 AI 核查默认传入 `agent_max_rounds: 3`；每个核查项增加可折叠卡片 `自主检索规划轨迹 · X/Y 轮 · Z 分`，展示总分拆解（程序 `/60` + 清单 `/40`）、停止原因、5 项清单勾选状态、规划动作、候选/新增/淘汰分桶原因；并在 `参考依据与核实事项` 中合并标注 `第 N 轮自主补检` 条款 | `agent_max_rounds:3`、轨迹折叠区 |
| [webapp/static/knowledge-retrieval.js](../webapp/static/knowledge-retrieval.js) | 知识检索面板启用 AI 时默认传入 `agent_max_rounds: 3`，并在 `show(result)` 中渲染逐轮规划轨迹与新增条款清单 | `agent_max_rounds:3`、`show` |

### 2.4 配套测试与协同图谱改动说明

- **[tests/test_agent_loop.py](../tests/test_agent_loop.py)**（新增自主检索与 HTTP 集成测试）：
  - `AgentLoopUnitTests`（9 项）：跨税种预过滤拦截、3 轮多跳 ReAct 至 `score_sufficient`、高分但 `tax_type_aligned=False` 禁止早停、`fact_blocked`/`budget_exhausted`/`round_limit_reached`、`validate_reflection` 防伪造锚点/数字/重复、章壳全路径过滤（含 `dependency_closure`）、二元词近似查询去重、`score_converged` 收敛早停、反思错误重试恢复与 `reflect_fallback` 保分；
  - `AgentLoopHTTPTests`（1 项）：覆盖 `/api/knowledge/retrieve`、`/api/knowledge/check-runs`、`validate_saved_analysis`、`core_reports.report_evidence` 导出与 `/recheck` 哈希不变性；
  - `StructuralAndTaxTypeTests`（3 项）：覆盖候选/已审核边复核提示区分、房产税 `PROPERTY` 检索与 `MIXED` 未拆分/已拆分税种过滤。
- **同分支图谱与规则配套提交**：本分支（`risk-and-reports-agentic-rag`）另包含 `87b7fce`（图谱关系显式审核 CLI/API 与全注册税种核查）与 `c660669`（六税两费映射与 `MIXED` 税种修复）两次提交，以及当前工作区内规则包 `R-001`~`R-030`、公共政策快照与纳税人身份过滤等未提交协同改动。

---

## 3. 真实数据集与实验环境说明

所有对比实验均基于真实业务数据库 [instance/taxpearls.db](file:///D:/CodeWorkspace/TaxPearls/instance/taxpearls.db) 的**只读备份临时副本**运行（绝不回写正式库），向量模型使用本地 `D:\CodeWorkspace\TaxPearls\instance\models\bge-small-zh-v1.5-onnx`（`BAAI/bge-small-zh-v1.5`），推理模型使用实时 `deepseek-flash`（`input_budget=128000`、`output_reserve=8192`）。

### 3.1 真实知识图谱数据集规模

在 **V1 / V2 阶段**（图谱修复前），全库包含 `155` 份政策、`2,350` 条条款、`1,257` 条规则、`13,189` 条图谱关系与 `470` 条例外；当时 **全部 `13,189` 条 `Relationship` 与规则均为 `candidate` 状态（`approved = 0`）**。

在 **V3 阶段**（图谱审核与规范化后），只读核查真实库表结构规模如下：

| 数据表 | 总记录数 | 状态 / 分类明细 |
| :--- | ---: | :--- |
| **`Policy`**（政策文件） | **159** | 效力状态：`in_force` 78、`unverified` 46、`repealed` 20、`partially_modified` 11、`expired` 4 |
| | | 税种分布：`VAT` 116、`PIT` 8、`ACCOUNTING` 8、`TAX_ADMIN` 6、`企业所得税` 5、`URBAN_MAINTENANCE` 4、`MIXED` 4、`增值税` 3、`EIT` 2、`房产税` 1、`契税` 1、`SOCIAL_INSURANCE` 1 |
| **`Clause`**（法条原文） | **2,388** | 提取状态：`verified` 2,190、`parsed` 116、`needs_review` 82 |
| **`TaxRule`**（核查规则） | **1,269** | `approved` 30（业务规则 `R-001`~`R-030` 已核验）、`candidate` 1,239 |
| **`Relationship`**（图谱关系） | **14,517** | **全部 `approved`（14,517 / 14,517）**：`USES_METRIC` 4,032、`HAS_CONDITION` 3,739、`HAS_CLAUSE` 2,388、`APPLIES_TO` 1,410、`DERIVES_RULE` 1,218、`HAS_SUBCLAUSE` 1,076、`HAS_EXCEPTION` 470、`PROVIDES_CONTEXT` 102、`SUPPLEMENTS` 51、`REPEALS` 20、`AMENDS` 6、`SAME_SOURCE_URL` 3、`INTERPRETS` 2 |
| **`Condition` / `Exception` / `Metric`** | **3,740 / 470 / 4,004** | 结构化规则条件、例外与计算指标 |
| **`Entity` / `PolicyReview`** | **27 / 113** | 适用主体节点 27 个、政策区间与覆盖复核记录 113 条 |

### 3.2 评测集构成

1. **税种预过滤微基准（4 个真实跨税种探测点）**：
   - `PROPERTY`：「房产税免税优惠适用条件」（关键词：`房产税`, `免税`）
   - `EIT`：「研发费用税前加计扣除委托境外比例」（关键词：`研发费用`, `加计扣除`, `委托境外`）
   - `PIT`：「个人所得税津贴补贴免征范围」（关键词：`个人所得税`, `津贴`, `免征`）
   - `VAT`：「增值税小规模纳税人免税优惠标准」（关键词：`增值税`, `小规模纳税人`, `免税`）
2. **端到端真实规则 A/B 测试集（V1/V2 为 C1–C5，V3 扩展为 C1–C6；期间均为 `2026-01-01` 至 `2026-03-31`）**：

| 用例编号 | 核查主题 | 税种 | 地区 | V1/V2 规则 ID | V3 规则 ID（状态） | 模拟佐证材料线索（`supporting_materials`） |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **C1_VAT_REV** | 账面收入与增值税销售额差异 | `VAT` | `CN-44` | `R-001@2.0:converted:d30fb9986b82df0c` | `R-001@2.0:converted:568992b575463176`（`approved`） | 混合销售业务及免税项目收入核算边界待核实 |
| **C2_VAT_INPUT** | 存货采购进项与采购成本税率不符 | `VAT` | `CN-44` | `R-014@2.0:converted:c552e7ee28a47295` | `R-014@2.0:converted:cd6ea52d990aaa29`（`approved`） | 农产品采购及免税项目进项转出处理待核实 |
| **C3_VAT_CALC** | 一般计税应纳税额账申勾稽 | `VAT` | `CN-44` | `R-002@2.0:converted:e24a0b187e954cb3` | `R-002@2.0:converted:4c2657ad2682f439`（`approved`） | 无（纯规则检查） |
| **C4_EIT_RD** | 研发费用税前加计扣除政策 | `EIT` | `CN` | `migration:rule:9dee8d3fc894ba2a893aa08f1d472fa5` | 同左（`candidate`） | 委托境外研发费用及不适用行业例外待核实 |
| **C5_PIT_EXEMPT** | 个人所得税法第四条免税所得 | `PIT` | `CN` | `migration:rule:8c4f0063c667f51aff00164a260cf02e` | 同左（`candidate`） | 员工补贴、津贴与福利费免税界定待核实 |
| **C6_PIT_SALARY** *(V3 新增)* | 工资表与个税工资申报差异 | `PIT` | `CN` | — | `R-018@2.0:converted:e0a1d2e806344b9e`（`approved`） | 全年一次性奖金及劳务报酬与工资薪金口径区分待核实 |

---

## 4. 对比实验数据与演进分析

### 4.1 本地税种预过滤微基准（V1 阶段实测）

在 `2,350` 条法条向量同步后，测试 `retrieve_policy(limit=25)` 在 RRF 融合后截断前的跨税种过滤效果：

| 目标税种 | 融合总候选数 | 跨税种直接拦截数（拦截率） | 保留条文数 | 检索过滤总耗时 |
| :--- | ---: | ---: | ---: | ---: |
| `PROPERTY`（房产税） | 47 | **43（91.5%）** | 4 | 185.1 ms |
| `EIT`（企业所得税） | 35 | **19（54.3%）** | 16 | 169.8 ms |
| `PIT`（个人所得税） | 43 | 5（11.6%） | 25 | 226.9 ms |
| `VAT`（增值税） | 45 | 1（2.2%） | 25 | 212.4 ms |

结论：本地预过滤在约 **170–227 ms** 内即可完成混合召回与跨税种净化，有效防止轻量向量模型被占比最高的增值税/个税条文淹没。

### 4.2 阶段演进：V1（4 轮未调优）vs V2（3 轮调优）vs Baseline

对应原始数据见 [ab_results.json](file:///C:/Users/13640/.gemini/antigravity/brain/0cac9260-f61f-482c-9c61-29b8086198a5/scratch/ab_results.json) 与 [ab_results_v2.json](file:///C:/Users/13640/.gemini/antigravity/brain/0cac9260-f61f-482c-9c61-29b8086198a5/scratch/ab_results_v2.json)。

| 样本 | 模式 | 轮次 / 停止原因 | 得分轨迹 | 新增有效条文与质量 | 耗时 | 调用 / Token |
| :--- | :--- | :--- | :--- | :--- | ---: | ---: |
| **C1_VAT_REV** | Baseline (V2 同库) | 1 轮 | — | +0 条（基础 35 条） | 98.84s | 6 / 52,812 |
| | V1 (4 轮) | 3 轮 / `reflect_fallback` | `59→77→51`（第 3 轮失败清零） | +12 条（增值税法等） | 94.22s | 7 / 104,433 |
| | **V2 (3 轮)** | 3 轮 / `round_limit_reached` | **`59→72→79`**（单调升、0 降级） | **+12 条**（增值税法 5 条 + 广东/财税36号 7 条） | 112.40s | 7 / 111,118 |
| **C2_VAT_INPUT** | Baseline (V2 同库) | 1 轮 | — | +0 条（基础 14 条） | 35.38s | 2 / 22,575 |
| | V1 (4 轮) | 4 轮 / `round_limit_reached` | `59→77→77→77` | +12 条（第 4 轮因近似查询拉入酱油/棉纺/淀粉公告） | 91.91s | 9 / 99,726 |
| | **V2 (3 轮)** | 3 轮 / `round_limit_reached` | **`59→72→80`** | **+10 条**（增值税法及实施条例等，**消除无关行业公告**） | 104.32s | **7 / 83,769 (-16.0%)** |
| **C3_VAT_CALC** | Baseline (V2 同库) | 1 轮 | — | +0 条（基础 32 条） | 46.81s | 3 / 31,196 |
| | V1 (4 轮) | 4 轮 / `round_limit_reached` | `71→75→75→75` | +17 条（含 3 个纯章节标题壳节点） | 102.98s | 10 / 95,730 |
| | **V2 (3 轮)** | 3 轮 / `round_limit_reached` | **`71→79→79`** | **+8 条**（**0 章壳**，补出征管法第 26/27 条） | **67.38s (-34.6%)** | **8 / 67,155 (-29.8%)** |
| **C4_EIT_RD** | Baseline (V2 同库) | 1 轮 | — | +0 条（基础 7 条） | 73.81s | 7 / 71,313 |
| | V1 (4 轮) | 1 轮 / `no_new_valid_clauses` | `55` | +0 条（无增量即时熔断） | 96.04s | 8 / 78,207 |
| | **V2 (3 轮)** | 1 轮 / `no_new_valid_clauses` | `55` | +0 条（无增量即时熔断） | 108.36s | 8 / 82,000 |
| **C5_PIT_EXEMPT** | Baseline (V2 同库) | 1 轮 | — | +0 条（基础 18 条） | 114.59s | 6 / 75,583 |
| | V1 (4 轮) | Round 1 上游校验失败跳过 | — | 校验失败 | 83.05s | 4 / 54,394 |
| | **V2 (3 轮)** | **2 轮 / `no_new_valid_clauses`** | **`64→72`** | **+6 条**（个税实施条例 4 条 + 修正决定 + 社保法，**拦掉 9 条跨税种噪声**） | 129.70s (+13.2%) | 9 / 102,470 (+35.6%) |

**V2 相对 V1 核心改进成效**：
- **C1–C4 汇总**：LLM 调用从 34 次降至 **30 次（-11.8%）**，总 Token 从 37.81 万降至 **34.40 万（-9.0%，仅相当于同库基线的 1.93×）**；全部 5 个样本 `validate_saved_analysis` 100% 通过、0 次 `reflect_fallback`。
- **残留小瑕疵**：V2 中 C2 因 `dependency_closure` 仍带入 1 条 `第三章 应纳税额`，促使随后在 `observe_candidates` 增加第 2 道 `_is_heading_shell` 拦截。

### 4.3 V3 实测：图谱关系全面 `approved` + 规则更新 + 章壳兜底后表现

对应原始数据见 [ab_results_v3.json](file:///C:/Users/13640/.gemini/antigravity/brain/0cac9260-f61f-482c-9c61-29b8086198a5/scratch/ab_results_v3.json)。当 `taxpearls.db` 完成图谱关系全量审核与核心规则激活后：

| 样本 | 规则状态 / 基础打包 | 模式 | 轮次 / 停止原因 | 得分轨迹 | 新增有效条文与过滤明细 | 耗时 | 调用 / Token |
| :--- | :--- | :--- | :--- | :--- | :--- | ---: | ---: |
| **C1_VAT_REV** | `approved` / `ev=36, leads=27, parts=5, gaps=12` | Before | 1 轮 | — | +0 | 99.57s | 5 / 77,633 |
| | | **After V3** | **2 轮 / `no_actionable_gap`** | `70→76`（确定性 **60/60**） | **+6**（增值税法第 15/18/19/20/22 条 + 暂行条例第 19 条；拦跨税种 1） | **111.58s (+12.1%)** | 8 / 104,312 (+34.4%) |
| **C2_VAT_INPUT** | `approved` / `ev=24, leads=11, parts=7, gaps=13` | Before | 1 轮 | — | +0 | 104.96s | 7 / 97,757 |
| | | **After V3** | 3 轮 / `round_limit_reached` | `70→76→76`（确定性 **60/60**） | **+8**（财税 36 号 5 条 + 广东公告 2 条 + 解读 1 条；拦过期 4） | 242.07s | 15 / 199,645 |
| **C3_VAT_CALC** | `approved` / `ev=36, leads=20, parts=5, gaps=15` | Before | 1 轮 | — | +0 | 66.39s | 5 / 71,230 |
| | | **After V3** | **3 轮 / `score_sufficient`** | **`82→83→99`**（清单 **40/40** + 确定性 **59/60**） | **+11**（财税 36 号 10 条 + 留抵退税公告 1 条；拦过期 1） | 127.46s | 10 / 131,806 |
| **C4_EIT_RD** | `candidate` / `ev=10, leads=1, parts=6, gaps=37` | Before | 1 轮 | — | +0 | 81.49s | 6 / 71,749 |
| | | **After V3** | **1 轮 / `no_new_valid_clauses`** | `59` | +0（首轮图谱扩展无未见新条文即停止） | 83.75s (+2.8%) | 7 / 74,633 (+4.0%) |
| **C5_PIT_EXEMPT** | `candidate` / `ev=31, leads=5, parts=10, gaps=24` | Before | 1 轮 | — | +0 | 201.58s | 10 / 136,712 |
| | | **After V3** | 3 轮 / `round_limit_reached` | `55→74→74` | **+11**（个税实施条例 5 条 + 专项附加扣除 2 条 + 修正决定 2 条 + 扣缴办法；**拦跨税种 11**） | 220.10s (+9.2%) | 15 / 196,270 (+43.6%) |
| **C6_PIT_SALARY** | `approved` / `ev=22, leads=4, parts=3, gaps=5` | Before | 1 轮 | — | +0 | 51.86s | 3 / 44,047 |
| | | **After V3** | **1 轮 / `no_new_valid_clauses`** | `70` | +0（`gaps` 仅 5 个，首轮扩展无新条文） | 120.48s | 7 / 78,233 |

**V3 核心突破与边界观察**：
1. **首轮打包直接变厚**：C1–C3 基础 `policy_evidence` 从 V1/V2 的 `0` 跃升至 `24–36` 条，`gaps` 从 `35–42` 降至 `12–15`；C1/C2 确定性分均达到 **`60/60` 满分**，C3 达到 **`59/60`**。
2. **闭环早停全面验证**：C3 在第 3 轮首次触发 **`score_sufficient`（99 分）** 自动停止；C1 在第 2 轮触发 **`no_actionable_gap`** 收口，仅增加 12 秒（+12.1%）耗时。
3. **章节壳彻底清零**：6 个样本累计增补 **36 条**有效条文，**0 条纯章/节标题壳漏出**；全部 6/6 样本通过 `validate_saved_analysis`，0 次降级失败。
4. **已知运行代价与后续观察点**：
   - 当规则/图谱审核完备导致基础 `base_evidence` 暴增后，第 1 轮本身批次数（5–10 批）增加，使部分复杂规则总耗时拉长至 220–242 秒，后续可通过前端异步进度条流式执行或按需缩小高基数规则首轮打包容量优化。
   - 对 `gaps` 较少但仍有佐证线索的规则（如 C4、C6），规划器首轮倾向优先尝试 `expand_graph`，若图谱边已全部覆盖则会直接触发 `no_new_valid_clauses` 而不再自动回退 `retrieve_policy`（可作为后续小步优化项）。

---

## 5. 本地验证记录与限制声明

- **静态检查与核心回归（最近一次代码编辑后执行）**：
  - `scripts/check_project.py --static-only` 通过（exit 0，含 AST 解析、依赖一致性、Ruff 与前端 `.cjs` 契约检查）。
  - `scripts/check_project.py --tests-only test_agent_loop.py test_policy_graph.py test_kg_retrieval.py` 共 **106 项全部通过**（`OK`, `skipped=3`，跳过项为标准无模型测试环境下的可选向量测试）。
- **全关联模块回归（V2 调优定版后执行）**：
  - `scripts/check_project.py --tests-only test_agent_loop.py test_kg_retrieval.py test_knowledge_runs.py test_retrieval_checks.py test_analysis_context.py test_query_planning.py test_core_inputs.py` 共 **198 项全部通过**（`OK`, `skipped=4`）。
- **验证边界声明**：以上结果来自本地单元测试、HTTP 集成测试及只读隔离库副本上针对真实模型/真实图谱数据的离线与联网对照测试，**尚未包含真实浏览器界面交互验收及 4C4G 生产容器高并发压测，不等同于线上最终验收**。正式合入主线并部署后，须按既有流程重新生成离线检索验收报告以更新 `implementation_fingerprint()` 门禁状态。
