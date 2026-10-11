# DC-05 分析运行：程序算数、模型只解释（T31）

- 文档类型：设计变更记录（PRD §17）
- 状态：**已决定 —— 采用方案 A（新增 `analysis_runs` 冻结运行表 + 独立解释阶段；模型输出只作审计、不作算术）**
- 决策时间：2026-10-11
- 决策人：店主（经 AskUserQuestion 选定「生产库迁移 P7.1」，随后指令 `继续推进` 进入 P8；本批为 P8 批 1）
- 关联：主 PRD §12 L-01 / L-02、§13（耗时操作返回任务 ID）、契约 §3（`analysis_runs`）、§11（`POST /analyses`）、§8（窗口）、§14（分位数与"高互动候选"）、验收 **T31**
- 上游：`DC-03-metric-snapshots.md`（快照与窗口）、`DC-04-metric-conclusions-and-confirmation.md`（七条指标可计算性）
- 证据来源：`工程升级/p8/evidence/_p8b1_live.json`、`_p8b1_inject.json`

---

## 1. 现有要求

| 要求 | 出处 | 原文要点 |
|---|---|---|
| 冻结分析数据集 | 主 PRD §12 L-01 | 「程序先形成**冻结分析数据集**…模型**只引用已提供的结果解释，不重新心算或补缺失数据**」 |
| 少样本不越权 | 主 PRD §12 L-02 | 「每组**不足 5 个独立 Publication 只输出观察**；达到 5 条也只具备生成候选行动的资格，**不代表显著**」 |
| 率的分子分母 | 主 PRD §12 L-02 | 「率指标同时显示总分子/总分母」「缺原始分子分母则不汇总成加权率」 |
| 结论关联证据 | 验收 T31 | 「模型的数值与程序结果一致，结论关联证据，不从点赞推断销量或因果」 |
| 不可比不混算 | 验收 T31 | 「不可比样本不混算，剔除原因可见」 |
| 面板差异要展示 | 主 PRD §12 L-02 | 「价格、优惠、库存和主要卖点版本要展示差异」 |
| 冻结输入、重跑独立 | 契约 §3 表尾注 | 「冻结输入，重跑生成独立运行」 |
| 端点形态 | 契约 §11 | `POST /analyses` → 「**返回 job，冻结有效快照**」 |
| 分位数 | 契约 §14 | 「排名从 1 开始，并列取平均排名；`percentile=100×(rank−1)/(n−1)`」；「n 不足 20 不用于"高互动候选"标签」「结果 ≥80 可贴该标签，**不能称为成交爆款**」 |
| 耗时操作 | 主 PRD §13 | 「耗时操作返回任务 ID，刷新页面后可继续查看」 |

## 2. 缺口与实测证据（2026-10-11，`git HEAD = 9f272e1`）

| # | 判据 | 既有实现 | 缺口 |
|---|---|---|---|
| 1 | 冻结分析数据集 | 无任何"运行"实体 | **无表可挂**：`analyses` 是旧版成片分析，与「一次分析运行」不是一回事 |
| 2 | 4/5 条闸门 | 无样本充分性判定 | 完全未实现 |
| 3 | 率指标总分子/总分母 | `metric_snapshot.aggregate_window` 只给 `value` | 缺分子分母的**分别**计数（T29 已建 `_rate_stats`，但结论面未接） |
| 4 | 数值一致性审计 | 无 | 模型写什么就是什么，**编一个数没人拦** |
| 5 | 越权表述 | 无 | 「统计显著」「导致」「爆款」可以随便写 |
| 6 | 剔除原因可见 | `metric_snapshot` 有 `EX_*` 原因码 | 分析层面**未呈现**「不可比的没并进来」 |
| 7 | 分位数/标签 | 无 | 完全未实现 |
| 8 | 契约 §11 端点 | 无 `/analyses` | 无落点 |

## 3. 替代方案

### 方案 A：新增 `analysis_runs` + 独立解释阶段，模型只做审计对象（**选定**）

- **一张新表** `analysis_runs`（契约 §3 定名），存 `dataset_hash` / `snapshot_ids` / **`dataset`（冻结的有效值）** / `window` / `cohort_rule` / `stats` / `exclusions` / `verdict` / `model_output` / `model_status` / `analysis_version`；
- 新服务 `app/services/analysis_run.py`：冻结 → 分组 → 统计 → 剔除 → 判定 → 解释 → 审计；
- 新作业类型 `analysis`（`POST /api/v1/analyses` 返回 job，走持久作业中心）；
- 解释阶段**可缺席**：模型不可用 ⇒ `model_status=NOT_EVALUATED`，**运行照常产出**。

### 方案 B：复用旧 `analyses` 表加列

否决。旧表的主键是"成片"（`video_out`），语义是"这条视频的分析结果"；
而本判据的对象是"**一次运行**"（同输入可重跑、重跑产新行）。两者是**一对多**，
在旧表上加列会把"重跑生成独立运行"退化成一个 `UPDATE`，直接违反契约 §3 表尾注。

### 方案 C：在接口层直接跑分析并同步返回结果

否决。冻结 + 统计 + 模型解释是耗时操作（真链路实测模型一段约 5s），
违反 §13「耗时操作返回任务 ID」；且同步返回会把"重跑"变成"重复请求"。

## 4. 决定与理由（逐条对应上面 §2 的 8 个缺口）

1. **`dataset` 与 `dataset_hash` 并存**：`snapshot_ids` 只是**指针**，快照被修订后会漂；
   真正让"冻结输入"成立的是运行时逐条固定下来的**有效值** `dataset`，哈希对它取
   ⇒ **同输入同 hash、值被改则 hash 变**。`test_revision_changes_dataset_hash` 钉这条。
2. **`dataset_hash` 上不放唯一约束**：这就是"重跑生成独立运行"的落点 ——
   同输入再跑得到**新的一行**（同 hash），历史运行只增不改。
3. **`verdict` 的取值域里刻意没有 `SIGNIFICANT`**：「统计显著」这个结论
   **在类型层面就写不出来** —— 不靠文案劝阻，靠在 DB 的 `CHECK` 上拦。
   ⚠️ 两层都要测：库里的 CHECK 是**迁移**建的（测试库走 alembic），
   模型层的 `__table_args__` 是 `create_all` 用的；只测一层会漏掉另一层漂移。
4. **剔除不是丢弃**：非主要分组的统计**仍在** `stats.groups` 里，
   `exclusions` 只明说"它们**没被并进**主要分组、以及属于哪一组"。
5. **率指标任一操作数缺失 ⇒ `value=None`**，且 `MISSING_NUMERATOR` / `MISSING_DENOMINATOR` /
   `MISSING_BOTH` **三态分别计数**（T29 既定纪律）；齐备时给 **Σ分子/Σ分母**（不是逐条比率的平均）。
6. **数值一致性审计的允许集合 = 「程序实际喂给模型的数字」**：
   ⚠️ 见 §6 的**真缺陷修正**。模型文本里出现、而**没被给过**的数字 ⇒ 记进
   `model_output.numeric_audit.unknown_numbers`，`model_status` 落 `FAILED`。
7. **越权表述词法护栏**：`统计显著 / 显著 / 证明因果 / 导致 / 归因于 / 推断销量 / 爆款`
   ⇒ `claim_audit` 命中即记，运行落 `FAILED`。**明确标成"护栏"而不是"保证"** ——
   换一种说法就能绕过，报告里不许把它写成证明。
8. **不分叉窗口代码**：冻结时**复用** `metric_snapshot.select_per_publication`
   （T27/T29 同一份代码），避免"分析用一套窗口、导入用另一套"。

## 5. 落点

| 文件 | 性质 |
|---|---|
| `backend/app/models.py` | 加 `AnalysisRun` + `ANALYSIS_VERDICTS` / `MODEL_STATUSES` |
| `backend/alembic/versions/p8a1a0n0a0l1_analysis_runs.py` | 新迁移（head `p7a1m0e0t0s1` → `p8a1a0n0a0l1`） |
| `backend/app/services/analysis_run.py` | 新建（冻结/统计/判定/解释/审计） |
| `backend/app/services/job_handlers.py` | 加 `ANALYSIS_STAGE` + `handle_analysis` |
| `backend/app/api/analyses.py` | 新建（3 个端点） |
| `backend/app/main.py` | 挂路由 |
| `backend/tests/legacy_db.py` | `NON_LEGACY_TABLES` 登记 `analysis_runs` |
| `backend/tests/test_analysis_run.py` | 新建（34 条） |
| `backend/tests/test_job_handlers.py` | 登记表钉子用例同步（新增 `analysis` 是**故意的**接线变更） |

## 6. ★ 决定之外：一处**真缺陷**及其修正（由真链路发现）

**现象**：真链路证据（真 DeepSeek 解释器）第一轮跑出
`model_status=FAILED`，`unknown_numbers=['1','1','24','9900','9900','9900']` ——
而那段解释**逐字复述提示词给过的东西**：

| 越界数字 | 实际来源 |
|---|---|
| `1` ×2 | 组键 `account_id="acc-1"`、`product_mapping='{"product_id":"P-1"}'` |
| `24` | 提示词里的窗口 `"24h"` |
| `9900` ×3 | `differences` 里的 `'{"price_fen":9900}'` |

**根因**：允许集合只按**结构**遍历 `stats`，取不到**包在字符串里**的数字。
于是"模型复述被给过的数字"被判成"编数"，**每一篇合规输出都会 FAILED**。

**修正**：`audit_numbers(text, stats, *, prompt_text=...)` —— 允许集合 = `stats` ∪
**实际发给模型的那段数据（用户消息）里出现过的数字**。语义不变（仍要求"只能引用被给过的"），
但不再误伤。**不含 system 提示词**：那里的 `1) 2)` `n<5` 是指令不是数据。

**已配反向对照**（铁律 68）：`test_prompt_given_numbers_are_allowed_but_fabrication_is_not`
同时钉住"给过的必须放过"与"没给过的必须拦住"；`test_explain_run_does_not_fail_on_legitimate_prompt_numbers`
在真实管线上再钉一次，并配"编一个 37% 就该 FAILED"的正反对照。

**边界（如实登记）**：这是**下界**保证 —— 它证明"没有凭空多出来的数"，
**不能**证明"引用没错位"（把中位数写成 total 的数字，它抓不住）。
