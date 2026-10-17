# DC-06 知识与策略生命周期：候选不写生效参数、20% 配额、冲突不自动淘汰（T32）

- 文档类型：设计变更记录（PRD §17）
- 状态：**已决定 —— 采用方案 A（新建 `knowledge_versions` / `strategy_versions` / `lifecycle_transitions`；生效参数只来自唯一 ACTIVE 策略；旧 P0 路径不动）**
- 决策时间：2026-10-17
- 决策人：实施方按业主既有裁定（「不改旧功能的策略语义，只把冲突如实上报」）执行；本批为 P8 批 2
- 关联：主 PRD §12 **L-03**、契约 **§3**（`knowledge_versions` / `strategy_versions`）、**§11**（三条端点）、验收 **T32**、实施手册 §12
- 上游：`DC-05-analysis-runs.md`（T31；本批的"知识"可由其分析结论派生）
- 证据来源：`工程升级/p8/evidence/_p8b2_inject.json`（24/24）、`_p8b2_live.json`（40/40）、`_p8b2_prod_readonly.json`

---

## 1. 现有要求

| 要求 | 出处 | 原文要点 |
|---|---|---|
| 四态状态机 | 主 PRD §12 L-03 | 「知识状态 `DRAFT（候选）→TRIAL（试验）→ACTIVE（启用）→RETIRED（停用）`」 |
| 候选零影响 | 主 PRD §12 L-03 | 「**候选不会写入生效参数**」 |
| 试验要限定边界 | 主 PRD §12 L-03 | 「人工确认开启试验时**限定**商品/品类/账号/模板版本、适用流量与窗口」 |
| 试用配比 | 主 PRD §12 L-03 | 「以及**最多影响20%的新内容计划**」 |
| 不动已批准脚本 | 主 PRD §12 L-03 | 「**不自动改变已批准脚本**」 |
| 知识必含字段 | 主 PRD §12 L-03 | 「结论、证据、限制、下一步动作、成功/失败条件、复查时间、人工锁定、**策略版本**」 |
| 到期只标记 | 主 PRD §12 L-03 | 「初始复查周期 30 天；**到期标记待复核，不因时间衰减就宣称事实变假**」 |
| 冲突不自动淘汰 | 主 PRD §12 L-03 | 「新旧证据冲突时**生成冲突待办，停止扩大使用**，**不能仅凭一次反转自动淘汰已启用知识**」 |
| 策略作用域 | 主 PRD §12 L-03 | 「策略作用只限于同硬条件下的**排序、推荐模板或提示**，**不允许绕过商品审核、事实、素材身份和质检**」 |
| 记录用了哪一版 | 主 PRD §12 L-03 | 「所有推荐**记录使用了哪一版策略**」 |
| 一键回退 | 主 PRD §12 L-03 | 「支持**一键退回上一版**」 |
| 配额不向上取整 | 验收 T32 | 「少量计划时**不向上取整突破配额**」 |
| 全链可追溯 | 验收 T32 | 「**批准、版本、作用域、操作者和回滚**均可追溯，**旧作品版本不变**」 |
| 两条表尾注 | 契约 §3 | `knowledge_versions` →「**候选不写生效策略**」；`strategy_versions` →「**启用/回滚留审计**」 |
| 三条端点 | 契约 §11 | `POST /knowledge/{id}/transition`（状态、scope、reason → **候选无生效参数**）；`POST /strategies/{id}/activate`（`expected_current_id` → **原子切版本**）；`POST /strategies/rollback`（`target_version,reason` → **不改旧历史**） |
| 关卡口径 | 实施手册 §12 | 「**候选不会改变生产参数**；…」 |

## 2. 缺口与实测证据（2026-10-17，`git HEAD = 1868f1b`）

| # | 判据 | 既有实现 | 缺口 |
|---|---|---|---|
| 1 | 四态状态机（英文四态） | 旧 `knowledges.status` 是**中文**四态（`候选/实验/定型/淘汰`） | **不是同一套**；语义、取值、迁移方向都不同 |
| 2 | 契约 §3 `knowledge_versions`（九列） | **表不存在** | 无表可挂 |
| 3 | 契约 §3 `strategy_versions`（六列） | **表不存在** | 无表可挂 |
| 4 | `POST /knowledge/{id}/transition` | **不存在**（只有 `/api/attribution/knowledge`，是另一条 P0 路径、用中文状态） | 无端点 |
| 5 | `POST /strategies/{id}/activate` | **不存在** | 无端点；"原子切版本"无从谈起 |
| 6 | `POST /strategies/rollback` | **不存在** | 无端点 |
| 7 | 「最多 20%」配额 | **无任何实现** | 从零建；且"少量计划不向上取整"需要显式的取整方向 |
| 8 | 冲突待办 | **无任何实现** | 从零建；且"只报不改"与"自动淘汰"必须能分辨 |
| 9 | 「生效参数」的唯一来源 | 旧 `decision_params` 由 `settle_knowledge` 写 | 与"候选不写生效参数"直接冲突（见下表） |
| 10 | `TRIAL` 这个字面量 | 只在 `TEMPLATE_STATUSES`（**模板**侧）出现 | 与知识无关，不能借用 |

### ★ 两处旧路径与 L-03 的直接冲突（真发现）

| 位置 | 旧行为 | L-03 原文 | 本批处理 |
|---|---|---|---|
| `services/knowledge.py` `_expire_surpassed`（**31–55 行**；第 52 行 `old.status = "淘汰"`） | 新结论"反超"时把已"定型"的知识**自动降级为"淘汰"**（只说"未锁定才处理"） | 「**不能仅凭一次反转自动淘汰已启用知识**」 | **未改**，登记未销 |
| `services/knowledge.py` `settle_knowledge`（**58 行起**；`status="候选"` 在 84/106 行，`DecisionParam` 写入在 **133–149 行**） | 新知识还在**"候选"**状态时，就**无条件**写/更新 `decision_params`（生效参数"模板分"） | 「**候选不会写入生效参数**」 | **未改**，登记未销 |

⚠️ 上表**逐行读过代码**，不是按函数名猜的：`status="候选"` 与 `DecisionParam(...)` 相隔不到 50 行且在同一事务里提交 —— "候选即写生效参数"是这段代码的实际行为，不是解读。

**两条兜底事实**（用来判断"能不能就这么放着"）：

1. `grep` 实测：`surpassed` / `auto_expire` / `settle_knowledge` / `decision_params` 在 `tests/*.py` 里**一处都搜不到** ⇒ 旧行为**零用例覆盖**。
2. 验收矩阵与实施手册里**零处**提及「反超 / 淘汰 / 自催眠 / 半衰期」⇒ 旧行为**不在任何判据里**，从未被判过。

⇒ 因此"不改"是有依据的：**它不是"已知缺陷赖着不改"，而是"未被任何判据约束的旧语义"**。改它属于另一功能的策略变更，应由业主决定；本批只负责**不把冲突藏起来**。

## 3. 替代方案

### 方案 A：新建三张表，生效参数只来自唯一 ACTIVE 策略（**选定**）

- `knowledge_versions`：契约八列同名 + `scope_keys` / `created_by` / `created_at`；
- `strategy_versions`：契约六列同名 + `version` / `status` / `created_by` / `created_at`；
- `lifecycle_transitions`：append-only 流水（`transition` / `trial_allocation` / `conflict_todo`）。

### 方案 B：复用旧 `knowledges` + `decision_params`，加列改造

**否决**。三条硬理由：

1. **状态取值冲突**：旧表是中文四态，改造要么改数据（破坏旧读路径），要么维护两套映射（迟早分叉）。而 `settle_knowledge` **正是在候选阶段写生效参数的**，要在同一张表上保证"候选不写生效参数"，等于把它整条逻辑翻掉 —— 那是另一个功能的策略变更。
2. **"至多一行 ACTIVE 策略"在旧模型里无处落**：`decision_params` 是"每键一行"的形态，没有"版本"概念，`expected_current_id` 这个乐观锁无从校验。
3. **回滚要求"不改旧历史"**：旧表是就地覆盖式写入，天然做不到"旧版本仍可解析"。

### 方案 C：状态机只写在服务层 `if` 里，不加数据库约束

**否决**。两个具体后果：

1. 「至多一行 ACTIVE」靠"先把旧置 INACTIVE、再把新置 ACTIVE"两句话 ⇒ **中间失败就留下两个 ACTIVE**，此后任何读参数的地方都拿到不确定结果。而"原子切版本"要防的就是这件事。
2. 「TRIAL 必须有作用域」只写在服务层 ⇒ 任何绕过服务层写库的路径（脚本、迁移回填、将来的批处理）都能造出"没边界的试用"。

## 4. 决定与理由（逐条对应 §2 的缺口）

| 缺口 | 决定 | 理由 / 反向对照 |
|---|---|---|
| 1–3 | **新建三表**，契约列**全部同名** | 契约是判据来源；改名会让"契约对不上实现"变成长期债务 |
| 4–6 | 契约 §11 三端点**落成同名路径**；另加 4 条**显式**端点并逐条登记 | 契约表尾注只允许"普通详情/列表 GET 按同规范补充，**不得新增隐式业务动作**" ⇒ 新增的四条都是显式动作，且**对生产参数零影响**（建出来就是 DRAFT / INACTIVE） |
| 7 | `trial_quota = floor(真实计划数 × 20%)` | 「最多」= 不许因样本小而放宽。注入 `quota_floor_to_ceil` / `_to_round` 各命中 |
| 8 | 冲突**只生成待办**，写一条 `kind='conflict_todo'` 流水，payload 带 `hold_expansion: True` | L-03 禁止"自动淘汰"。注入 `conflict_auto_retires_active` 命中 |
| 9 | `effective_parameters()` **只**读唯一 ACTIVE 策略 | 让"候选不写生效参数"变成**读取面的结构属性**，而不是调用方自觉。注入 `effective_reads_inactive_too` 命中 12 条 |
| 10 | 一律用英文四态常量；`TRIAL` 与模板侧的同名字面量**互不复用** | 两套域共用一个词最容易在日志里混淆 |
| 「TRIAL 必须有 scope」 | 服务层拦 + **数据库 CHECK** 拦（用整数列 `scope_keys`） | **PG 的 `json` 没有 `=`／`<>`** ⇒ `CHECK (scope <> '{}')` 在生产库上建不出来。注入 #16（只摘服务层）与 #22（只摘迁移）分别命中 |
| 「策略不得绕过审核」 | 顶层键白名单 + 键名禁区词（**切词整词**比对）+ 中文子串表 | 只有白名单挡不住 `template_hints.bypass_quality_gate`；只有禁区词挡不住 `{"anything": {...}}`。**不做子串匹配**是刻意的：否则 `interaction_factors` 里的 `fact` 会被误判，而"报警太吵就拆报警器"是这类检查的典型死法（注入 #14 反证了这条） |
| 「记录用了哪一版策略」 | `effective_parameters()` 回传 `strategy_version_id` + `version` + `rules_version` | — |
| 「一键回退」 | `rollback_strategy(target_version, reason, actor)`，`reason` 必填 | 回滚必须能回答"为什么退"。注入 `rollback_reason_optional` 命中 |
| 「全链可追溯」 | `lifecycle_transitions` append-only；每次迁移/分配/冲突各留一条 | 回滚只**追加**流水、不改旧行 |
| 「旧作品版本不变」 | 本模块**不写** `content_briefs` / `edit_plans` / `render_versions` | 用例 + 注入 `lifecycle_touches_edit_plans` 两层钉住 |

## 5. 落点

| 层 | 文件 |
|---|---|
| schema | `backend/app/models.py`（三表 + `KNOWLEDGE_TRANSITIONS` 唯一一份方向表） |
| 迁移 | `backend/alembic/versions/p8b2k0n0o0w1_knowledge_strategy.py`（守卫式纯新增；含契约字段映射表与三条安全决定） |
| 服务 | `backend/app/services/knowledge_strategy.py` |
| 接口 | `backend/app/api/knowledge_strategy.py`（`_STATUS_BY_CODE`：**422 = 改请求再试；409 = 先去改状态**） |
| 挂载 | `backend/app/main.py` |
| 夹具 | `backend/tests/legacy_db.py`（`NON_LEGACY_TABLES` 登记三表） |
| 用例 | `backend/tests/test_knowledge_strategy.py`（43 条，四层） |

## 6. ★ 决定之外：一处**真缺陷**及其修正（做注入准备时发现）

**缺陷**：`allocate_trial_plans` 用"提交并去重后的条数"当配额分母，而提交里可以混入**不存在**的 `plan_id`（它们会被拒并逐条报出，但**已经进了分母**）。

**后果**：12 条真计划 + 8 个幽灵 id ⇒ `floor(20×0.20) = 4`，而 **4/12 ≈ 33% > 20%**。L-03 的 20% 被"多写几个假 id"一条绕过。

**根因**：把"提交了多少条"当成了"有多少条新内容计划"。幽灵 id 不是计划。

**修正**：`quota = floor(len(eligible) × 0.20)`；`total_submitted` 仍如实回报（对账用），只是不再进分母。

**反向对照**（钉在 `test_trial_allocation_reports_missing_and_duplicate_plans`）：同一批真计划，**多塞 11 个幽灵 id 不能让配额变大**。

**为什么值得单独记一笔**：这个缺陷是在"为注入找靶子、先得说清正确分母是什么"的过程中发现的 —— 说明**故障注入的准备动作本身就有审计价值**，不只是验证手段。

---

## 附：本批**没有**做的事（避免被读成"已覆盖"）

1. 旧 P0 路径的两处 L-03 冲突 → 未改，已登记（等业主决定）。
2. 三张新表 → **未上生产**（`_p8b2_prod_readonly.json`：head `p7a1m0e0t0s1`、47 表、三表不存在）。
3. 策略参数的**值**层不做检查（只查键名）→ 刻意边界，理由见 §4。
4. 配额分母只算"本次提交里真实存在的计划"，不是"全库待产计划" → 当前口径更保守。
5. 知识与策略**没有界面落点** → 非判据，另行安排。
