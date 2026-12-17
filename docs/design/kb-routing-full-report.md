# 知识库自动路由（kb-routing）二开全记录

> 完整版汇报文档。依据：`docs/design/kb-routing-deep-dive.md`（深潜记录）、fork 源码
> （kbpaamc/main = v5.1 完整实现线；本地 v090-plus 检出）、`evals/reports/routing-v11-100.html`
> （eval-100 原始报告）、`docs/upstream-issues-register.md`（U-05/08/09/09b/12）、
> `docs/design/four-track-roadmap.md`（主题 1）、git 提交链（8a84cb3cc…f0e64d708）。
> 本文在该深潜记录基础上补齐：演进时间线、v2 决策层全貌、评测原始数字、
> **v090-plus 现状核查（2026-12-18，含 v0.9.0 合并造成的断点清单与移植指南）**。
> 注：2026-11-12 NTP 校时前的 git 提交日期带机器钟漂移，本文时间以提交先后顺序为准。

## 0. 一页总结（汇报口径）

- **解决什么问题**：官方"快速问答"在用户未手选知识库时，默认把**租户全部知识库**塞进检索
  范围（内置伪智能体 builtin-quick-answer 填充，用户不可见）。评估租户 541 个库，检索池巨大、
  跨题干扰严重；agent 链路更把全库清单渲染进每轮提示词，曾引发**单题 219k token、40 题 26 分钟
  烧穿约 1 亿 token 打爆账户**的生产事故（详见 §1.2）。
- **方案**：kb-routing——在服务层入口做一次**前置范围决策**：不选库且开关开启时，自动挑出与
  问题最相关的 top-K 个库再检索。三层决策链（v2）：**字典短路（零延迟）→ LLM 读目录选库 →
  内容向量质心回退**。显式选择（手选库/@提及/agent 范围）**永远优先，路由不介入**。
- **效果**：eval-100 实测 540 候选库中 **top-1 命中 96%、top-3 命中 97%**；答案质量与 oracle
  （人工指定正确库）配对持平（EM +1.0 / F1 −1.3，±2 噪声带内）；真实 UI 端到端验证通过。
- **工程价值**：路由是范围层决策，改写 `knowledgeBaseIDs` 后对检索/排序/合并管线**完全透明**，
  与加权排序（排序层）等特性正交可叠加；决策经 SSE `kb_router` 事件全程可观测。
- **现状**：完整实现在 **kbpaamc/main（v5.1 线）**；v090-plus 上机制代码、前端开关、请求管道
  全部存活，但 **3 处服务层接线在 v0.9.0 官方优先合并中被切断**（§7），特性处于
  "开关全通、终点断路"状态，重接工作量小（3 处摘移）。

## 1. 问题背景

### 1.1 官方行为：不选库 = 全库检索（upstream U-09）

官方没有"路由"概念，相关行为散落三处（深潜记录 §3 的结论，仍成立）：

1. **范围默认值**：builtin-quick-answer 伪智能体（前端 `BUILTIN_QUICK_ANSWER_ID`）默认填入
   全部知识库 → 未选库 = 全库检索，无任何提示（upstream issue 台账 U-09，P2）；
2. **聊天请求 DTO** 只有范围类参数（knowledge_base_ids / knowledge_ids），没有任何
   "自动缩小范围"的机制；
3. **前端选择器**是浏览型（点卡片 = 跳详情页），用户缺少把单库选进对话范围的便捷入口——
   进一步放大"全库默认"的影响面。

多库检索本身官方支持（HybridSearch 按 KB 分组并行），但候选集越大队干扰越强。

### 1.2 代价实测：token 灾难与检索干扰

- **agent 链路 token 事故（U-09b 证据，2026-09-08/09 实测）**：`kb_selection_mode=all` 的智能体
  在 541 库租户上，`formatKnowledgeBaseList`（internal/agent/prompts.go:129）把全部 KB 逐个渲染
  进用户消息 `<runtime_context>`（每库含 id/名称/描述 + 最多 2 篇近期文档摘要），**无总量上限**。
  实测第一轮用户消息 = **219,319 token**，超过 200k 窗口 → provider 截断输入（prompt=175,640，
  finish=length，内容为空）→ 空答 nudge 循环 15 轮 → 迭代耗尽。**单题烧掉约 260 万 token**；
  评估事故中 40 题 26 分钟烧穿约 1 亿 token，账户 402（DeepSeek，2026-09-08 03:08）。
  **开启 kb-routing 的同批问题完全不受影响**（范围收窄到 3 库后用户消息约 1.9k token）。
- **检索干扰**：评估租户 541 库（多数派嵌入模型组 540 库参与路由打分），跨题语料互相干扰，
  金标被话题相近库的段落挤占 top-k。

## 2. 设计原理

### 2.1 定位：服务层前置决策，对管线透明

路由**不是管线插件**，而是服务层入口处的一次前置范围决策：在管线触发前改写
`knowledgeBaseIDs`，对下游（CHUNK_SEARCH_PARALLEL → RERANK → MERGE → FILTER_TOP_K → LLM）
完全透明。这是它能与任何检索/排序特性**正交叠加**的原因——四主题路线图中"路由（主题 1）是
其余三个的地基：改写（2）改变路由与检索的输入质量，排序（3）作用在路由选出的候选集上，
版本管理（4）改变候选集构成"。

```
前端 Input-field.vue 路由开关（VITE_ENABLE_KB_ROUTING 门控）
  └→ streame.ts 白名单拷贝 enable_kb_routing
       └→ SSE POST /api/v1/knowledge-chat/:id
            handler/session/qa.go：请求 DTO → reqCtx → QARequest.EnableKBRouting
             服务层 session_knowledge_qa.go 门控（唯一决策点）：
               EnableKBRouting && 无显式 KB/文档/标签范围
                 → routeKnowledgeBases()（kb_router.go）
                     ↳ 三层决策链（v2）：dict 短路 → LLM 目录选库 → 质心回退
                     ↳ 选出的库替换 knowledgeBaseIDs 继续常规管线
                     ↳ SSE tool_call 事件 kb_router（含各库得分与方法，可观测）
             之后照常走官方管线（零改动）
```

### 2.2 核心取舍：白名单式收窄

与时间感知检索同构的思路——不碰向量库/关键词库的过滤语法，把"该检索哪些库"收敛成一个
库 ID 列表，直接改写请求范围：

- 十个检索后端零改动；范围决策与检索/排序解耦；
- 决策可观测（SSE 事件 + 日志）；失败路径明确（回退原行为，绝不放大故障）；
- 与显式选择互斥：请求带 knowledge_base_ids / knowledge_ids / @提及标签范围时，路由直接不介入。

### 2.3 三层决策链（v2 定稿，kb_router_llm.go + kb_router.go）

```
显式选择 > 字典短路 > LLM 目录选库 > 质心回退
```

| 层 | 机制 | 时延 | 适用面 | 失败行为 |
|---|---|---|---|---|
| **字典短路** | 查询分词对库名+描述的覆盖 ≥0.6 且领先第二名 1.5× → 直接选该库 | 零（无模型调用） | 库名/描述含明确主题词的命中 | 不满足阈值 → 下落 |
| **LLM 目录选库** | 字典排序预筛 top-40 目录（名称+描述）→ 一次 chat 调用 → 严格 JSON `{"kb_indexes":[..]}` | 一次 LLM 调用（15s 超时） | 生产形态的主题命名库 | 模型不可用/调用失败/输出不可解析 → 下落 |
| **质心回退（v1.1）** | 问题向量 vs 各库文档摘要向量取**最大余弦相似度** | 冷缓存首问贵（批量嵌入） | 编号库名等无语义信号的场景 | 返回失败原因，回退原行为 |

决策方法记录在 `KBRoutingInfo.Method`（dict / llm / centroid），随 SSE `kb_router` 事件外发。

**为什么保留质心层**：hotpot 评估租户的 500 库是编号名（hotpot-eval-hp-XXXX），LLM 的诚实回答
是"信息不足"（思考文本原话）——此场景本就该由质心层接管，回退链的设计正为此。

### 2.4 质心层细节（v1.1，kb_router.go）

```
候选集   = 租户全部 KB（v1 不做用户可见性过滤——代码内有警告注释，生产化必改）
预处理   = 按嵌入模型分组，只保留"多数派模型组"（跨模型向量不可比，少数派跳过并记日志）
摘要缓存 = kbCentroidCache（TTL 默认 15 分钟）：每个 KB 的文档摘要批量嵌入
           摘要 = 标题+描述+文件名+manual 内容头部 400 字（docDigest）——
           库的身份来自它实际装了什么，而非（常常空泛的）描述
打分     = cosineSimilarity(问题向量, 各文档摘要向量) 取最大值 = KBScore
选择     = 降序取 top-K（默认 3），低于 minScore（默认 0.25）的丢弃但永远保留 top-1
外发     = SSE tool_call 事件 kb_router，含各库得分
```

问题向量复用检索层的 `GetQueryEmbedding`——与正式检索同一模型同一缓存，不额外调用。

**v1 → v1.1 的关键教训（写进代码注释的实测结论）**：v1.0 用质心**均值**打分，实测金标库
输给话题相近库——一个库的 10 段摘要里多半是干扰段落，均值把金标文档稀释到 1/10 权重。
v1.1 改为**每文档最大相似度**（max-doc）：一个库只要有一篇文档与问题强相关就该入选。
`foldBestPerKB`（kb_router.go:311）是逐文档打分迭代期的折叠函数，现行实现直接在库内循环取
best，该函数仅测试引用，属演进遗迹。

### 2.5 门控原则与开关穿透

**显式选择永远优先**（chat 与 agent 两条链路同一原则）：

- chat 门控（kbpaamc/main session_knowledge_qa.go:109-120）：
  `req.EnableKBRouting && len(knowledgeBaseIDs)==0 && len(knowledgeIDs)==0 && len(req.TagScopes)==0`
- agent 门控（kbpaamc/main session_agent_qa.go:408-431）：`kb_selection_mode=all` 的智能体且
  本请求无显式选择时收窄；**路由结果与能力过滤后的允许范围求交**，确保不引入 agent 工具集
  无法检索的库；交集为空则保持原范围。

**请求级开关四层穿透**（"请求级二开开关"的通用管道）：

```
CreateKnowledgeQARequest.enable_kb_routing（handler/session/types.go:66-69）
  → qaRequestContext（qa.go:79/532）→ QARequest（kbpaamc/main qa_request.go:83）
  → 服务层门控 → SessionLastRequestState.kb_routing_enabled（会话快照，qa.go:2109）
前端：Input-field.vue 路由按钮（仅快速问答可点，agent 模式置灰）→ streame.ts 白名单 →
      settings store toggleKbRouting（开启时清空手选库，与手选互斥）→ 快照恢复
```

### 2.6 可观测性

- SSE `tool_call` 事件 `kb_router`：`{selected: [{kb_id, name, score}], skipped_candidates,
  method}`，chat 与 agent 两条链路事件形状完全一致（`emitKBRoutingEvent` /
  `emitAgentKBRoutingEvent` 双胞胎实现），前端与评估 harness 无需模式特判；
- 日志：`kb_router: query routed to N/M KBs (top score X)`；
- 失败原因记录在 `KBRoutingInfo.Reason`（list_failed / no_candidates / too_many_candidates /
  query_embed_failed / no_valid_centroids / llm_no_match）。

## 3. 开发过程与踩坑（时间线）

接力棒次序（深潜记录口径：第 3 棒真实 UI 实测，第 4 棒续建并写深潜文档；v2 为后续独立一轮）。
提交链（feature/kb-routing 分支快照 @ c6721e345 + main 线续建）：

| 提交 | 日期* | 内容 |
|---|---|---|
| 4be47281d | 09-06 | HotpotQA 基线评估 harness（灌库/批量问答/EM/F1+支持命中打分） |
| a5df51f3e / 5e15306e7 / 868e7c1b9 | 09-06 | HTML 报告生成器（逐题下钻）、共享池模式+排位感知指标、标准嵌套评估集 |
| 8a84cb3cc | 09-07 | **v1.1 内容向量路由器落地**（请求级 opt-in；质心均值方案在评估中失败后直接以 max-doc 落地） |
| 412fa1b86 | 09-07 | **eval-100 结果：top-1 96% / top-3 97%，答案质量与 oracle 持平** |
| 0b294bc7b | 09-07 | 评估 manifest 与运行 JSONL 入 git（科学记录，防单机丢失） |
| 4990b1cbd → c6721e345 | 09-07 | 前端全链路 6 连击：flag 门控 UI → 移入输入工具栏 → agent 选中时置灰 → i18n 对齐 → 快速问答模式下开关永久禁用修复 → **三缺陷修复（见下）** |
| 772328bd0 | 09-07 | 深潜设计文档（weighted-ranking 与 kb-routing 双篇） |
| 27f7b5e5f | 09-08 | **agent 链路接入**：'all' 范围收窄 + 能力交集保护 + 同形事件 |
| 8d67d941b | 09-08 | agent 评估 on 臂结果（off 臂被 402 阻断，§5.2） |
| e22b9b9f7 / 0bbaf42d7 / f0e64d708 | 10-05 | **v2 决策层**：推理模型容忍（1024→2048 token 预算+reasoning 通道解析）→ temp 0.3 对齐 → 字典冷启动+LLM 目录选库落地 |
| b8b0f60e9 | 10-05 | v2 记录文档（链设计、hybrid 温度陷阱、目录信号边界） |

\* 机器钟漂移期日期，以提交先后为准。

**真实 UI 测试揪出的三个缺陷（c6721e345）**——所有"请求级二开开关"的通用雷区，
后续的精准排序按钮逐条照方抓药规避：

1. **streame.ts 白名单丢字段**：`enable_kb_routing` 在网络层静默蒸发（upstream U-08 的直接
   受害者——前端逐字段手工拷贝重建请求体的脆弱设计）；
2. **路由前提永假**：builtin-quick-answer 默认填全部库，"未手选库"的后端判定永远不成立——
   修复为该伪智能体的全库填充不视为显式选择；
3. **开关不持久**：未随 SessionLastRequestState 快照，跨页面导航即丢。

**v2 开发中的两堂实测课**：

1. **hybrid 模型 temp=0 陷阱**：deepseek-v4-flash 在 temp=0 时转入长思考，2048 tokens 全烧在
   reasoning、content 为空；temp=0.3（与 query_understand 的已知良好调用对齐）162-267 tokens
   即出 content。路由调用必须 0.3。配套加固：token 预算给到 2048（思考头寸+答案），JSON 解析
   双通道兜底（content 优先、reasoning 回退）。
2. **目录必须有主题信号**：编号库名场景 LLM 无法决策（诚实回答"信息不足"）——回退链的
   设计正为此；v2 的适用面是生产形态的主题命名库。

## 4. 代码地图

完整实现线（kbpaamc/main = v5.1）。**v090-plus 差异见 §7**。

| 层 | 文件:行 | 内容 |
|---|---|---|
| 路由机制 | `internal/application/service/kb_router.go`（~386 行） | 常量/旋钮 :28-39；KBScore :42；KBRoutingInfo（含 Method）:50-58；质心缓存 :60-70；routeKnowledgeBases 主流程 :110-233（候选 :113、上限 2000 :121、v2 挂点 :129、多数派模型组 :135-151、并发补缓存 :154-168、问题向量 :171-181、max-doc 打分 :183-207、top-K 选择 :214-227）；computeKBCentroid :245-276；docDigest :282-306；foldBestPerKB（遗迹，仅测试引用）:311-323；SSE 事件双胞胎 :335-357 / :363-385 |
| v2 决策层 | `internal/application/service/kb_router_llm.go`（~277 行） | 旋钮与阈值 :28-43（字典 0.6/1.5×、2048 tokens、15s 超时、最多选 5、目录 40 条）；dictScoreKBs 分词覆盖 :67-101；llmRouteKnowledgeBases :107-241（字典短路 :117-130、目录构建 :134-166、模型解析 :168-172、提示词 :174-187、调用 :189-203、双通道解析 :209-218、序号→库 ID :220-233）；kbRouterLLMModel（显式覆盖→租户首个 KnowledgeQA 模型，rerank-auto 先例）:245-259；parseKBRouterSelection :261-276 |
| chat 门控 | `session_knowledge_qa.go:109-120`（main） | 唯一决策点；门控条件+范围改写；:240 emit 事件 |
| agent 门控 | `session_agent_qa.go:408-431`（main） | 'all' 范围收窄；**与能力过滤允许范围求交**；同形事件外发 |
| 请求管道 | `handler/session/types.go:66-69`、`qa.go:79/532`、`types/qa_request.go:83`（main）、`types/session.go`（快照） | enable_kb_routing 四层穿透 |
| 前端 | `frontend/src/components/Input-field.vue:3285-3298`（路由按钮+agent 冲突置灰）、`api/chat/streame.ts:158-159`（白名单拷贝）、`stores/settings.ts:29/108/181/340`（持久化+与手选互斥）、`features/common/flags.ts:26-29`（VITE_ENABLE_KB_ROUTING）、i18n 六语言、tool-icons | 全链路 |
| 测试 | `kb_router_test.go`（5 个：排序/digest 三态/fold）、`kb_router_llm_test.go`（4 个：字典排序/空查询/JSON 解析/env 开关） | 纯函数单测 |
| 评估 | `evals/hotpot/`（harness）、`evals/reports/routing-v11-100.html`（eval-100）、`pool-vs-small-v2.html` | §5 |

环境变量旋钮：`KB_ROUTER_TOP_K`（默认 3）、`KB_ROUTER_MIN_SCORE`（默认 0.25）、
`KB_ROUTER_CACHE_TTL_MIN`（默认 15 分钟）、`KB_ROUTER_LLM`（0/false 关 v2 层）、
`KB_ROUTER_LLM_MODEL_ID`（默认租户首个 KnowledgeQA 模型）、`KB_ROUTER_LLM_MAX_CATALOG`
（默认 40）。

## 5. 评测验证

### 5.1 eval-100：路由 vs oracle 配对（routing-v11-100.html，2026-09-07）

样本：HotpotQA 派生 100 题（seed=42 首 100），540 候选库（评估租户 541 库的多数派嵌入模型组），
路由 top-3 vs oracle（显式指定金标库）：

| 指标 | oracle | 路由 top-3 | 差值 |
|---|---|---|---|
| EM 精确匹配率 | 47.0% | **48.0%** | +1.0 |
| F1 平均分 | 68.3 | 66.9 | −1.3 |
| 金标段落全命中 | 95.0% | 94.0% | −1.0 |
| 金标零命中 | 5.0% | 6.0% | +1.0 |
| MRR（首个金标排位倒数） | 90.2 | 87.1 | −3.1 |
| 平均引用文档数（宽度） | 9.5 | 18.5 | +9.0 |
| 金标进引用第 1 位 / 前 3 / 前 5 | 43.5/74.5/88.0 | 41.5/71.0/81.0 | −2.0/−3.5/−7.0 |

**路由选库命中率：top-1 96/100、top-3 97/100。** 答案质量两臂均在 ±2 噪声带内——
**路由近似无损**；引用宽度变大是 top-3 范围（vs oracle 单库）的自然结果。

### 5.2 agent 链路（8d67d941b，2026-09-08）

路由 on（kb=all 智能体，541→3 库/题）：EM/F1 与池范围基线持平；检索指标略低
（MRR 81.1 vs 86.7、top3 75.5 vs 78.0、零命中 14% vs 11%）——**3 库路由用一点召回换范围
确定性**。配对 off 臂与复跑因 provider 402（§1.2 事故同一账户）未能完成，invalid JSONL 已
清除，事故已记录待充值后补跑。

### 5.3 端到端与确定性

- 用户浏览器实测通过（第 3 棒）；第 4 棒无头 Chromium 复验登录→开关→提问链路正常；
- 用户手测（Ken Pruitt 题）：路由两次独立运行选中**同一批 3 库、同分 0.693/0.676**——
  决策确定性实测确认；
- v2 生产租户（10000）实测："白内障手术门诊量" → LLM 层 1/10 选中眼科库 → 答案落在眼科库
  文档，端到端正确。

### 5.4 有效的边界（何时会输）

- **主题撞车的干扰库**：路由按库级内容相似选库，其他题的库若整体主题与题面词高度相似
  （如多个"立法机构"库）会一起入选挤占小检索池名额——用户手测中"路由+排序双开"臂因此漏掉
  金标而仅排序臂答对。这是 top-K 质心相似度的固有权衡；评估的 96% 是 100 题统计，单题方差真实。
- **冷缓存首问慢**：541 库质心批量嵌入 36-38s，且实测引发阿里云 429 连环（upstream U-05：
  embedding 批量调用无退避节流）。v2 的字典短路/LLM 层正是对该痛点的架构性回应；
- **候选集不过滤用户可见性**（v1 租户全量，代码有警告注释）——多租户生产化前必须修。

### 5.5 与加权排序的协同

路由（范围层）与 rerank（排序层）正交：路由缩小候选面降低干扰基数，rerank 在候选内精排。
手测中"双开"臂翻车属单题方差而非机制冲突；统计上两特性各自独立开启、独立评估
（各自的 on/off 配对实验都做了）。

## 6. 官方 vs 二开对比

| 维度 | 官方 | 二开 kb-routing |
|---|---|---|
| 未选库时范围 | 全租户库（不可见，U-09） | 三层决策链选 top-K |
| 范围决策可观测 | 无 | SSE kb_router 事件（含各库得分与方法） |
| 显式选择 | 支持 | 支持，且**永远优先**（路由不介入） |
| 范围可控性 | 仅全库或手选 | 三档：手选 > 路由 > 全库 |
| token 经济学 | agent 'all' 模式无上限渲染（§1.2 事故） | 收窄后用户消息 ~1.9k token |
| 调参 | — | 六个 env 旋钮（top-K/阈值/TTL/v2 开关/模型/目录上限） |

## 7. 现状核查与移植指南（v090-plus，2026-12-18）

### 7.1 存活部分（实测核对）

- 机制文件：`kb_router.go`（386 行）+ `kb_router_llm.go`（277 行）+ 9 个单测——随
  kbpaamc/main 经 b111cb132 合并存续，编译健康（cosineSimilarity 等依赖均在）；
- 前端全链路：Input-field.vue 路由按钮（:3285-3298）、streame.ts 白名单（:158-159）、
  settings store、flags、六语言 i18n、tool-icons——全部在位；
- 请求管道前半段：DTO 字段（types.go:66-69）→ reqCtx（qa.go:79/532）→ 会话快照
  （qa.go:2109 / types/session.go:369）。

### 7.2 断点（b111cb132 v0.9.0 官方优先合并的代价）

v0.9.0 上游重写了两个服务文件，合并按"官方优先"解冲突，fork 侧的接线被丢弃：

| 断点 | kbpaamc/main（完整） | v090-plus（现状） |
|---|---|---|
| QARequest 字段 | `types/qa_request.go:83` EnableKBRouting | **无此字段** |
| chat 门控 | `session_knowledge_qa.go:109-120` + :240 事件 | **无**（文件已被上游版本替换） |
| agent 门控 | `session_agent_qa.go:408-431`（含能力交集） | **无** |

净效果：**UI 开关能点、请求字段能传、快照能存，但服务层无人消费——路由永不触发**
（"开关全通、终点断路"）。与时间感知检索在 v0.9.0 合并中的遭遇同型（机制文件存活、
调用点被切）；加权排序同型断点已于 561f1ce70 重接入共享重排内核，kb-routing 是下一个
同法可治的对象。

### 7.3 重接清单（v5.1 → v090-plus 摘移 3 处）

1. `types/qa_request.go` 补 `EnableKBRouting bool`（照抄 main :83）；
2. chat 门控：把 main `session_knowledge_qa.go:109-120`（门控+范围改写）与 `:240`（事件）
   适配进 v0.9.0 新版同名文件的对应位置（范围解析之后、buildSearchTargets 之前）；
3. agent 门控：把 main `session_agent_qa.go:408-431` 适配进 v0.9.0 新版 buildAgentConfig
   的库范围解析之后（保留能力交集逻辑）。

机制文件与前端无需改动；重接后用 eval harness 配对复跑（5.3 的确定性手测可作冒烟）。

## 8. 生产化前置清单

1. **候选库可见性过滤**（必做）：v1/v2 候选是租户全量，未按用户权限过滤——路由把用户带进
   同事私有库即泄露。以门户列表接口同源的可见性为准过滤（代码内已有警告注释，
   four-track-roadmap 跟踪）；
2. **冷缓存与持久化**（U-12）：质心缓存内存态 TTL 15 分钟、重启即空——需预热任务或向量缓存
   落盘；批量嵌入需退避节流（U-05）；
3. **参数按租户标定**：top-K=3 / minScore=0.25 / 字典 0.6/1.5× 仅在评估租户标定，
   生产租户库分布不同需观察 SSE 分数分布再调；
4. v2 遗留：SSE 事件 method 字段的前端呈现；无描述库的目录行优化（可用 GeneratedProfile
   gist 补目录描述）；
5. agent 评估 off 臂补跑（provider 402 中断，§5.2）。

## 附录 A：提交清单

```
8a84cb3cc feat(kb-routing): v1.1 content-vector KB router with request-level opt-in
412fa1b86 docs(kb-routing): eval-100 routing results — 96% top-1, answer quality at oracle parity
0b294bc7b chore(evals): track manifests and run results in git
4990b1cbd feat(frontend): KB-routing UI behind VITE_ENABLE_KB_ROUTING flag
a466086c4 fix(frontend): move KB-routing toggle to the input toolbar
15a8c280d fix(frontend): disable KB-routing toggle while an agent is selected
be6b9f087 fix(i18n): align KB-routing tooltip with the UI's mode naming
fc284dbe9 fix(frontend): KB-routing toggle was permanently disabled in quick-answer mode
c6721e345 fix(kb-routing): three defects found by the first real UI test
772328bd0 docs: deep-dive design docs for weighted ranking and kb-routing
27f7b5e5f feat(agent): kb-routing narrows the agent 'all' KB scope
8d67d941b eval(agent): kb-routing on-arm results; off-arm blocked by provider 402
e22b9b9f7 fix(kb-routing): reasoning-model tolerance — 1024-token budget, parse the reasoning channel
0bbaf42d7 fix(kb-routing): temperature 0.3 aligns the router call with the known-good query_understand invocation
f0e64d708 feat(kb-routing): v2 decision layer — LLM catalog selection with dictionary cold-start
b8b0f60e9 docs(kb-routing): v2 decision layer record
```

## 附录 B：使用方式

```jsonc
// API：不选库 + 开路由（显式选择时不生效）
{"query":"...", "enable_kb_routing": true}   // knowledge_base_ids 留空
```

- UI：输入工具栏路由开关（构建需 `VITE_ENABLE_KB_ROUTING=1`；仅快速问答可点，agent 模式置灰；
  开启时清空手选库，与手选互斥）；
- 观测：SSE `tool_call` 事件 `kb_router`（selected 列表含得分与 method）；
  日志 `grep -a "query routed" /tmp/weknora-server-*.log`；
- 调参：六个 env 见 §4 末尾；关闭 v2 层回到纯质心路由 `KB_ROUTER_LLM=0`。
