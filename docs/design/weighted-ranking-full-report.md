# WeKnora 多维度加权排序：从前因到落地的完整报告

> 主题：把检索结果排序从"一组写死的常数"改造成"可配置、可观测、可实验的体系"。
> 本文覆盖：问题发现 → 上游推动 → 理论模型 → 代码实现 → 实验验证 → 断裂与重接 → 现状。
> 技术细节的权威版本见同目录 [weighted-ranking-deep-dive.md](weighted-ranking-deep-dive.md)；
> 上游问题清单见 [upstream-issues-register.md](upstream-issues-register.md)。

## 0. 摘要

一句话：**我们发现官方 chat 问答从不精排（rerank 死代码）、排序公式两处重复实现且已漂移、
其中一个因子（位置先验）数学上名不副实——前两条以 issue 推动官方在 #3675 落地修复，
第三条的分析直接决定了官方"整个移除该因子"的修法；同时在 fork 内把排序改造成四路加权、
三层优先级、逐位兼容的可实验体系，用三组对照实验证明了"接通 rerank 是最大单杠杆"
以及"MMR λ 的最优值不能从 chat 迁移到 agent"。**

### 大事记

| 日期 | 事件 |
|---|---|
| 2026-09-07 | fork 特性三连提交（加权复合分 / rerank_model_id / 前端按钮）；同日向上游提 **#3093**（排序核心双实现漂移） |
| 2026-09-08 | fork 侧 U-03 内核共享（searchutil）；agent-lab v1 评测 + arm3 发现（λ 不迁移） |
| 2026-09-10 | 上游 PR **#3150**（统一进 searchutil，第一次尝试） |
| 2026-09-21 | 维护者 lyingbug 关闭 #3150：分支过期（#3381 改名），但"去重仍值得做" |
| 2026-09-22 | 上游 PR **#3533**（第二次尝试，bit-identical 策略） |
| 2026-09-24 | 上游 issue **#3663**（位置先验的数学分析）；**官方 #3675 合并**：移除位置先验 + 统一进 `internal/reranking` |
| 2026-09-25 | lyingbug 在 #3663/#3533/#3093 三单同步回复，采纳"方案二" |
| 2026-10-05 | fork：effectiveRanking 接入 agent 检索路径（8ee3d8cc8）；时效 v5b 配对臂复验确认 rw010（71558e6df） |
| 2026-11-12 | v0.9 大合并后特性断裂被发现，HEAD **561f1ce70** 重接进官方共享内核 |
| 2026-11-26 | 相关收尾：#5983（纯图检索空 query 跳过 rerank）合入上游 |

---

## 1. 前因：官方排序体系的三层问题

### 1.1 官方排序是怎么工作的

WeKnora 检索链路是"向量 + 关键词双路 → RRF 融合 →（可选）rerank 模型精排 → 复合分 → MMR 去冗余 → 截断"。
精排后每个候选的最终分（v0.9 之前）：

```go
composite := 0.6*modelScore + 0.3*baseScore + 0.1*sourceWeight   // 写死
final     := applyMMR(reranked, k, 0.7)                          // λ=0.7 写死
```

- `modelScore` = rerank 模型相关性分；`baseScore` = RRF 检索分；`sourceWeight` = 来源权重
  （web_search=0.95，其余 1.0）；另有阈值兜底 0.15 全部硬编码，**没有任何配置入口**。

### 1.2 发现一：chat 链路的 rerank 从不生效（登记簿 U-01，P0）

- `PluginRerank` 开场检查 `RerankModelID == ""` 即跳过；
- chat 入口播种请求时**从不设置 RerankModelID**，只有智能体配置可设；
- 对照：search-only API 有完整解析（租户配置 → 自动选第一个可用 rerank 模型）——
  **同一服务两条入口行为不一致**。

后果：租户配置了 rerank 模型，普通知识库问答也从不精排；复合分、MMR、FAQ 加权整条链路
对聊天用户是**死代码**。所有池模式历史基线实为纯 RRF 排序。这是全部工作中收益最大的一个发现。

### 1.3 发现二：排序核心双实现且已漂移（U-03 → 上游 #3093）

同一套 `compositeScore` / `applyMMR` 在 `chat_pipeline/rerank.go` 与
`agent/tools/knowledge_search.go` 各有一份拷贝，且已漂移：

| | chat 管线 | agent 工具 |
|---|---|---|
| 位置先验 | 不施加 | 施加（±0.05） |
| MMR 结构 | 朴素逐候选冗余扫描 | 更快的增量 maxRedundancy 形式 |
| 其他 | — | 三个一行代理函数悬在 searchutil 上 |

### 1.4 发现三：位置先验名不副实（→ 上游 #3663）

`PositionPrior(startAt, endAt)` 名义上"靠前的 chunk 加分"，数学上等价于对
`chunkLen/(startAt + chunkLen)` 的钳制：

- 恒为正——所有 chunk 只加分不惩罚，乘子范围仅 [1.0, 1.05]；
- 当 `startAt ≤ 19×chunkLen` 时恒为满额 +0.05——默认 512 字符 chunk 下，
  **几乎所有真实文档的每个 chunk 都拿满分**；
- 结论：它实际是"近乎常数 +0.05"，且随 chunk 大小的波动与随位置的波动一样大，名不副实。

---

## 2. 上游往来：issue/PR 链与官方落地

我们的策略是"**分析开路，官方落地**"——不在上游 PR 里夹带 fork 特性，只用 issue 把
问题钉死、用最小 PR 证明方向可行：

1. **#3093**（09-07，issue）：报告双实现漂移，附 file:line 对照表；
2. **#3150**（09-10，PR）：统一进 `searchutil`，bit-identical 保持行为；
   lyingbug 09-21 关闭——分支过期（#3381 把 `knowledge_search.go` 改名），
   但明确说"去重仍值得做"；
3. **#3533**（09-22，PR）：按其提示二次尝试，位置先验留 agent 侧作为待决问题；
4. **#3663**（09-24，issue，lyingbug 主动要的后续）：位置先验的数学分析（§1.4），
   给出两个修法选项；
5. **lyingbug 09-25 回复**（三单同步）：

   > "Fixed by **#3675**, which took **option 2** and removed the position prior entirely.
   > The agent score is now `0.6×rerank + 0.3×retrieval + 0.1×source weight`
   > (`internal/reranking/rerank.go`)."

   官方选了"方案二"——**整个移除位置先验**，并把 rerank/复合分/MMR 收进共享包
   `internal/reranking`，chat 与 agent 两条路径共用。我们的两个 PR 被关闭（superseded），
   但 issue 的数学分析直接决定了官方的修法选择。

> 注：fork 侧 09-08 就做过自己的内核共享（searchutil，commit 8737ae75b），
> 比官方 #3675 早半个月——两边独立收敛到同一架构，也间接验证了方向。

---

## 3. 理论：把排序做成多信号融合体系

### 3.1 信号模型

把"最终分"从单一公式拆成**四路可配信号的加权融合 + 显式多样性项**：

```
final = w_m·model + w_b·base + w_s·source + w_r·recency     （复合分，权重可配）
MMR:  argmax (λ·relevance − (1−λ)·maxRedundancy)             （λ 可配，1.0=纯相关度）
recency = 2^(−ageDays / halfLifeDays)                        （半衰期可配，默认 180 天）
```

- **model**（rerank 相关性）：信息量最大的信号（实测 0.30–0.88）；
- **base**（RRF 检索分）：实测仅 0.008–0.011——旧公式 0.3×base 的贡献 ≈0.003，
  这解释了为什么"权重再平衡"是死胡同，而"接通 rerank"才是杠杆；
- **source**（来源）：同源候选间是常数偏移，不改变排序，只保留兼容；
- **recency**（时效）：文档业务日期的指数衰减——"最新的评级""当前持仓"类查询的刚需信号。

### 3.2 三条设计原则

1. **分布先行**：每个信号上线前先看 min/p50/p90 分布日志，再定权重——不拍脑袋；
2. **默认 = 旧值**：所有权重默认值就是旧常量（0.6/0.3/0.1、λ=0.7、recency=0），
   开关打开且不改参数时行为**逐位一致**——这是构造性保证，不是约定；
3. **零额外成本**：recency 复用检索期已批量取回的 Knowledge 行，不增加任何查询。

---

## 4. 代码落地

### 4.1 四件套

| # | 组件 | 解决什么 |
|---|---|---|
| 1 | **`rerank_model_id` 请求级字段**（显式 ID 或 `"auto"`） | 修 U-01 死代码：聊天一键接通精排，"auto" 复用 search-only 的选型逻辑 |
| 2 | **`enable_weighted_ranking` + `ranking` 权重对象** | 四路权重 + MMR λ + 半衰期；优先级 **请求级 > 租户级（tenants JSONB）> 旧常量**；无数据库迁移 |
| 3 | **recency 信号管线** | 检索装配期把 `knowledge` 业务时间盖进 `SearchResult.Metadata`，rerank 期解析衰减（新版 business_date 优先，updated_at 兜底） |
| 4 | **信号分布日志** | 每轮一条 `signal_distribution`（model/base/recency 各自 min/p50/p90），落实"分布先行" |

### 4.2 配置模型（internal/types/retrieval_config.go）

```go
type RankingConfig struct {
    RerankWeight        float64  // 默认 0.6（=旧常量）
    RetrievalWeight     float64  // 默认 0.3
    SourceWeight        float64  // 默认 0.1
    RecencyWeight       float64  // 默认 0：只铺管线+日志，池语料测不出
    RecencyHalfLifeDays int      // 默认 180
    MMRLambda           float64  // 默认 0.7；1.0=纯相关度
}
```

`Resolve()` 把未设字段回落到旧常量（on-默认 ≡ off 由网格遍历单测锁死）；
`Merge(override)` 逐字段"请求覆盖租户"，nil 安全。

### 4.3 双路径打分与穿透链路

- 关闭路径：旧 `compositeScore()` / `applyMMR(..., 0.7)` **一字未动**；
- 开启路径：加权复合分 + 配置 λ + recency 写入 Metadata 供观测；
- 穿透链路（照抄 kb-routing 四层范式）：
  `CreateKnowledgeQARequest` → `qaRequestContext` → `types.QARequest`
  → `session_knowledge_qa.go`（`tenantRanking.Merge(req.Ranking)`）→ PipelineRequest
  → 最终在 `internal/reranking.Rerank(opts.Ranking)` 生效——`Ranking` 零值 = 旧行为。

### 4.4 前端与快照

输入工具栏「精准排序」按钮（`VITE_ENABLE_WEIGHTED_RANKING` 门控）：点亮即带
`rerank_model_id:"auto"` + `enable_weighted_ranking:true`；状态经
`SessionLastRequestState.weighted_ranking_enabled` 落库，会话恢复不失忆
（开发中实测抓到并修掉的状态丢失 bug）；`streame.ts` 白名单显式拷贝（U-08 教训）。

### 4.5 红线：不动清单

FILTER_TOP_K、CHUNK_MERGE、任何数据库 schema 一律不动；agent 路径公式拷贝当时记录为
已知分叉（后被 8ee3d8cc8/561f1ce70 收编）。

---

## 5. 实验验证：数字说话

### 5.1 chat 三臂（eval-100 池模式，100 题配对，|Δ|<2 为噪声）

| 指标 | ① off（纯 RRF） | ② +rerank λ0.7 | ③ +rerank λ1.0 |
|---|---|---|---|
| EM / F1 | 47.0 / 65.8 | **53.1 / 71.3** | 47.5 / 65.3 |
| 金标 top3 / top5 / top10 | 70.5 / 77.0 / 87.0 | **83.2 / 90.3 / 93.4** | 81.8 / 85.9 / 89.4 |
| 金标全命中 | 90.0% | **90.8%** | 85.9% |

结论：**接通 rerank 是池模式最大单杠杆**（top3 +12.7、EM +6.1）；
**MMR λ=0.7 是功臣**——λ 提到 1.0 回吐 4–6 分（多样性惩罚挤掉的是同文档近重复，
护住了多跳题的第二篇金标，推翻了"多样性惩罚有害"的原假设）。
分布日志同时揭示权重再平衡是死胡同（见 §3.1 base 信号分析）。

### 5.2 agent-lab v1（arm3 发现：λ 最优值不迁移）

同一套标尺在 agent 模式跑三臂，结果**与 chat 相反**：λ=1.0（纯相关度）显著更好
（top3 +4.0 / top5 +4.5 / top10 +6.5 / 全命中 +6.0 / MRR +5.0，EM/F1 持平）。

机理：chat 只消费**一份**最终列表，多样性在守 top-k 名额；agent 每轮**自主重检索**，
不被单列表锁死——纯相关度排序反而赢。**结论：λ 不能全局一刀切，chat 与 agent 需要各自调参**
（这也是把 λ 做成请求级参数的直接理由）。

### 5.3 时效 v5b 复验（rw010 确认）

配对同日臂：**recency_weight=0.1（rw010）全面胜出** off（隐式 EM 70 vs 55、
隐式过期命中 0 vs 20）。跨基线绝对漂移（91.7→73.3）如实记录为观察项而非回归——
rerank 阶段重写结构性扰动该小标尺，同基线下 hotpot 100 题 +4.00 EM。

### 5.4 诚实的局限

单轮 r1（协议要求 r2 复验，+12 级差异不会被翻盘但流程要补）；引用宽度 28.9→11.5 的
confound（top10 对比部分受益于 RerankTopK 截断，top3/top5/EM/F1 不受影响）；
rerank 每问 +1 次模型调用（成本）；默认值仅在此标尺上验证；
单路检索分数不归一会让复合分饱和（上游 U-02，存量缺陷未修）。

---

## 6. 断裂与重接：v0.9 合并的教训

v0.9 大合并（b111cb132，上游 v0.9.0+129 PRs，含官方 #3675 的 `internal/reranking`）
之后，特性被**结构性切断**：构建 flag 关闭、handler 仍收 flag 但管线引擎无消费——
**用户可见 no-op**。排查确认：v0.8.2 整合后 `WithRanking` 被加载但下游无人读
（agent 路径验证死、chat 路径同重构丢消费者）。

三步重接：

| 提交 | 内容 |
|---|---|
| 8737ae75b（09-08，断裂前已有） | searchutil 共享内核：composite/recency/MMR 一份实现，chat 与 agent 共用 |
| 8ee3d8cc8（10-05） | `effectiveRanking()` 接入 agent 检索路径（search_knowledge 的 rerank 与 MMR） |
| **561f1ce70**（11-12，现 HEAD） | 接进官方共享内核：`reranking.Options.Ranking`（`types.ResolvedRanking`），非零值切换到 searchutil 加权内核（含 business_date 优先的 recency），**零值保持历史行为** |

重接后的架构：两条路径（chat 管线 / agent 工具）都流经 `internal/reranking.Rerank`，
加权开关在共用内核里生效——与官方 #3675 的共享包架构同构，fork 特性薄薄一层贴在上面。

教训入库：**大合并后每个二开 flag 必须验证"引擎侧消费者仍在"**，flag 开≠特性活。

---

## 7. 现状与后续

**现状**：上游已自带 0.6/0.3/0.1 共享内核（`internal/reranking/rerank.go`，无位置先验）；
fork 的加权体系在其之上全量可用（`enable_weighted_ranking` + `ranking` + `rerank_model_id`，
UI「精准排序」）。

**后续（待拍板/待办）**：

1. **U-01 回馈上游**：`rerank_model_id`（chat 链路不接 rerank 模型）在登记簿仍为
   "待回馈"——修法清晰、收益巨大，与已合的 #5983 同属 rerank 链，是下一个自然候选；
2. 登记簿 U-03 状态列需校准（上游已修，fork 侧已收编）；
3. r2 复验补流程；rerank 是否转 chat 默认（行为变更，需 owner 拍板）；
4. U-02（单路降级分数不归一 → 复合分饱和）仍未修，会影响加权体系的信号质量。

---

## 附录：索引

- **fork 关键提交**：8a77b068（加权复合分）/ 5d117c48（rerank_model_id）/ be7c1adb（前端按钮）/
  8737ae75b（searchutil 内核）/ 8ee3d8cc8（agent 路径接入）/ 561f1ce70（共享内核重接，HEAD）
- **上游单据**：#3093（issue 双实现漂移）/ #3150（PR 一试）/ #3533（PR 二试）/
  #3663（issue 位置先验分析）/ #3675（官方修复，已合）/ #5982+#5983（rerank 空查询，已合）
- **关键文件**：`internal/types/retrieval_config.go`（RankingConfig）/
  `internal/reranking/rerank.go`（共享内核+Options.Ranking）/
  `internal/searchutil/`（加权内核）/
  `internal/application/service/chat_pipeline/rerank.go`（chat 侧）/
  `internal/agent/tools/search_knowledge.go`（agent 侧）/
  `frontend/src/components/Input-field.vue`（精准排序按钮）
- **实验产物**：`evals/reports/weighted-ranking-v1-100.html` /
  `evals/reports/agent-lab-v1-100.html` / `evals/time/REPORT.md`（v5b）
- **测试**：`rerank_weighted_test.go` / `ranking_config_test.go`（奇偶性网格遍历、
  recency 数学、MMR 退化、Merge 优先级）
