# DC-03 指标快照、导入幂等与窗口口径（T27 / T28）

- 文档类型：设计变更记录（PRD §17）
- 状态：**已批准 —— 采用方案 A（新增 `metric_snapshots` + `metric_import_batches` 两张表，旧 `metrics` 不动）**
- 决策时间：2026-10-11
- 决策人：店主（经 AskUserQuestion 选定「P7 软件实现：T27–T30」）
- 关联：契约 §3（`metric_snapshots` / `metric_import_batches` 实体）、契约 §8（指标口径与窗口）、契约 §9（CSV 合同）、契约 §11（`POST /metrics/import/preview`、`POST /metrics/import/{id}/commit`）、验收 **T27**、**T28**（本批）；T29 / T30（同表，后续批）
- 证据来源：`docs/implementation-reports/P1.md` §4（T35 前身）、`backend/app/models.py:198`、`backend/app/api/publish.py:216`、`backend/app/services/attribution.py`

---

## 1. 现有要求

| 要求 | 出处 | 原文要点 |
|---|---|---|
| 快照带**窗口口径字段** | 契约 §8 第 1 段 | 「每个快照包含 observed_at、source_cutoff_at、period_start/end、aggregation、scope、traffic_type、definition_version」 |
| **窗口计算以 `source_cutoff_at` 为准** | 契约 §8 第 1 段 | 「observed_at 是录入/采集时间，窗口计算以 source_cutoff_at 为准；**缺截止时间的数据不得进入标准窗口比较**」 |
| **窗口选择规则** | 契约 §8 末段 | 「目标 T=published_at+24h/72h/7d；选 source_cutoff_at ∈ [T, T+tolerance] 最早有效快照……窗口快照选定后分析运行冻结具体 ID」 |
| 多来源冲突**不最后写入获胜** | 契约 §8 末段 | 「多 source 相同时按用户已配置的权威来源优先级，再按 revision 取最新有效修订；优先级未配置且数值冲突 → 待核对，不自动覆盖」 |
| 统一导入模板列 | 契约 §9 第 1 段 | 18 列（`publication_id, platform_video_id, account_id, source_cutoff_at, aggregation, traffic_type, plays, likes, comments, shares, favorites, completion_rate, product_impressions, product_clicks, paid_orders, paid_revenue_fen, refund_revenue_fen, ad_spend_fen`） |
| **指标可空，至少一个有效指标** | 契约 §9 第 2 段 | 「所有指标可空，至少有一个有效指标；时间与口径必填」 |
| **负数计数与 >1 比率拒绝** | 契约 §9 第 2 段 | 「负数计数和 >1 比率拒绝」 |
| **同文件同映射幂等** | 契约 §9 第 3 段 / §3 | 「相同文件 hash＋mapping_version 重复提交返回原 import_batch」 |
| **同业务键同值跳过、不同值待修订** | 契约 §9 第 3 段 | 「业务键 (publication,source,source_cutoff_at,aggregation,definition_version) 相同且值相同 → 重复跳过；值不同 → 待确认修订」 |
| **快照不得累加成样本** | 验收 T27 逐字 | 「n=2，播放=1500、赞=70，点赞率=70/1500≈4.6667%；不是 n=3，也不是取两条点赞率的简单平均。重复导入不改变结果」 |
| **窗口用来源截止时间** | 验收 T28 逐字 | 「24h 窗口选择 25h，23h 不在目标后，31h 超过 6h 容差；仅有 23h/31h 时缺窗口，不插值。72h 容差 12h，7d 容差 24h，同样选目标后最早快照；**导入时间无影响**」 |

## 2. 缺口与实测证据（2026-10-11，`git HEAD = 03ff2cc`）

对既有代码逐项核对（**只读**，未改任何文件）：

| # | 契约要求 | 既有实现 | 缺口 |
|---|---|---|---|
| 1 | 快照带 `source_cutoff_at` 等口径字段 | `models.Metrics`（`models.py:198`）只有 `fetch_time`（录入时间） | **无任何窗口/口径字段**。`fetch_time` 是 `default=func.now()` 的录入时刻，**不能**当 `source_cutoff_at` 用（§8 明写二者不同） |
| 2 | 窗口选择 `T=+24h/72h/7d` + 容差 | `services/attribution.py` 只做**早晚时段**分桶（`collect_time_grouped`），无窗口概念 | **无窗口选择** |
| 3 | 指标 0 与 null 分开 | `play/like/comment/share/favorite/follow_gain` 均 `mapped_column(Integer, default=0)`（`models.py:212-217`） | **未知被写成 0**（T29 的反面）。默认 0 使「明确零点击」与「未知点击」在下游无法区分 |
| 4 | 同文件同映射幂等 | `api/publish.py:216 import_metrics` 每行无条件 `db.add(Metrics(...))` | **无幂等**：重复导入同一 CSV 直接新增行 ⇒ 违反 T27「重复导入不改变结果」 |
| 5 | 唯一匹配（publication_id 或 平台视频＋账号） | `_resolve_video_out()` 按 `video_out_id` 精确、否则**按标题模糊匹配**（`title in publish_title or 反向`） | **匹配不明也写入**，违反 §9「任何行匹配不明不自动写入」 |
| 6 | 同业务键不同值 → 待确认修订 + 原始证据 | 无 `revision` 概念 | **无修订链、无原始证据留存**（T30 的反面） |
| 7 | 指标挂到 publication | `Metrics.publication_id`（P6.4 加，可空） | 已有，可复用；但**快照层**尚未建立 |
| 8 | 去重聚合（Σlikes/Σplays，非简单平均） | `attribution.collect_grouped` 算 `sum(rates)/len(rates)`（**简单平均**） | **口径不同**：契约 §8「点赞播放比 = likes/plays，两值同范围同截止时刻」⇒ 必须**加权**（Σ/Σ）。既有实现是另一条链路，**本批不改它**，新表另起 |

> 结论：**T27 与 T28 在既有实现里没有任何落点**（不是"部分满足"，而是"无表可挂"）。这是一个**验收条目级别**的新增，不是体验优化。

## 3. 替代方案

### 方案 A：新增 `metric_snapshots` + `metric_import_batches` 两张表（**选定**）

- `metric_snapshots` = 契约 §3 的指标快照实体（§8 口径字段 + §9 业务键）；
- `metric_import_batches` = 契约 §3 的导入批实体（§9 幂等键）；
- 旧 `metrics` 表**一行不改、一列不改** —— 它继续服务既有归因界面（`services/attribution.py`）；

### 方案 B：在旧 `metrics` 表上**加列**（`source_cutoff_at`/`revision`/`aggregation`…）

- 优点：无新表。
- 缺点：**语义混淆**。旧 `metrics` 的"一行"从来就是"一次录入的累计值"，没有窗口、没有截止时间、没有修订链；在同一张表里混装"旧口径行（无从补 `source_cutoff_at`）"与"新口径快照"，会让每条查询都要先 `WHERE source_cutoff_at IS NOT NULL` 分叉，且**旧行永远进不了窗口比较**（§8「缺截止时间的数据不得进入标准窗口比较」）—— 这等于把"不可比"藏在同一张表里。**否决。**

### 方案 C：`metric_snapshots.values` 用单个 JSON 列（照抄 §3 的 `values` 字段名）

- 优点：改动最小、字段名逐字对齐契约。
- 缺点：**无法在 SQL 层做加权聚合与约束**。T27 要「Σlikes/Σplays」，T29 要「0 与 null 分开」「负数拒绝」「>1 比率拒绝」；JSON 列里这些都只能拉到 Python 里算，且 **"未知"与"零"在 JSON 里极易又被写成 0**。契约 §3 表尾明写「**索引键和关联键须结构化**，不能把所有对象塞入一个任意 JSON 表」—— 指标值是被聚合、被约束的实体，属结构化面。**取值口径**因此落成**可空数值列**（NULL = 未知），JSON 只用于**留原始证据**。**否决**（作为主存储）。

### 方案 D：只做窗口服务、不做导入批表（先满足 T28）

- 优点：范围更小。
- 缺点：**T27 无法成立**。T27 的判据是「重复导入所有数据 ⇒ n 仍为 2」—— 这**必须**在导入入口上有幂等；没有 `metric_import_batches` 的 `file_hash+mapping_version` 键，重复导入只能靠"逐行比对快照业务键"，可行但会把"这一整批是重复的"退化成一堆逐行判断，且 §9 明写「相同文件 hash＋mapping_version 重复提交**返回原 import_batch**」（要求返回**同一个批对象**）。**否决。**

## 4. 方案对比

| 维度 | A 新表 | B 加列旧表 | C 单 JSON 列 | D 只做窗口 |
|---|---|---|---|---|
| 满足 T27（重复导入不改结果） | **是** | 是 | 是 | 否 |
| 满足 T28（窗口用截止时间） | **是** | 是 | 是 | 是 |
| 0 与 null 可分（T29） | **是** | 是 | 弱 | 是 |
| 旧行与新快照**语义不混** | **是** | **否** | 是 | 是 |
| SQL 层可约束（负数/>1/至少一指标） | **是** | 部分 | 否 | 是 |
| 旧 `metrics`/归因链路零风险 | **是** | 否 | 是 | 是 |
| 契约定名的实体**都在** | **是** | 否 | 部分 | **否** |
| schema 变更 | **两张新表** | 旧表多列 | 一张新表 | 一张新表 |

## 5. 决策记录（2026-10-11）

**采用方案 A。** 新增 `metric_snapshots` 与 `metric_import_batches`，**纯新增**（无回填、无改既有列）。旧 `metrics` 表继续存在，本批**不迁移它的数据、不改它的语义**。

### 5.1 契约 §3 字段 → 落点逐项映射（迁移报告须引此表）

`metric_snapshots`：

| 契约 §3 字段 | 本次落点 | 依据 |
|---|---|---|
| `id` | 同名列 `String(36)` PK | — |
| `publication_id` | 同名列 `String(36)`，可空、带索引 | §8 `scope=publication` 时必填；`product/account/store` 范围无发布 |
| `source` | 同名列 `String(64)` 非空 | §8「多 source 相同时按权威来源优先级」需要"来源"可辨 |
| `source_record_key` | 同名列 `String(128)` 可空 | 平台原始行号/键，用于**原始证据**回溯 |
| `observed_at` | 同名列 `DateTime` 非空 | §8 第 1 段 |
| `period` | 拆为 `period_start` / `period_end` + `source_cutoff_at`（均 `DateTime`） | §8「period_start/end」+「窗口计算以 source_cutoff_at 为准」——**拆开**才能索引与比较 |
| `scope` | 同名列 `String(16)` 非空 | §8 `publication/product/account/store` |
| `values` | 拆为**可空数值列**：`plays/likes/comments/shares/favorites/completion_rate/product_impressions/product_clicks/paid_orders/paid_revenue_fen/refund_revenue_fen/ad_spend_fen` | §9 模板列 + §8 指标表；**NULL=未知**（T29） |
| `definitions` | 拆为 `definition_version`＋`aggregation`＋`traffic_type`（§8 口径三元组）；另留 `raw` JSON 存**原始行** | §8/§9；JSON 只做证据，不做主存储（方案 C 论证） |
| `revision` | 同名列 `Integer` 非空、默认 1 | §8「按 revision 取最新有效修订」 |
| —（实现新增） | `superseded_by` `String(36)` 可空 | "修订保留旧版本"（§3）⇒ 用链指针保留历史，不删旧行 |
| —（实现新增） | `import_batch_id` `String(36)` 可空、带索引 | 回溯"这条快照是哪一批导入产生的"（§9 幂等与 §9 PARTIAL） |
| —（实现新增） | `video_out_id` `Integer` 可空 | 与既有 `metrics.video_out_id` 对齐，便于按作品查快照 |

**唯一约束**（§3「业务键唯一；修订保留旧版本」）：
`unique(publication_id, source, source_cutoff_at, aggregation, definition_version, revision)`
—— 前五列即 §9 业务键，加 `revision` 使"同键不同值"以**新修订**并存，而不是覆盖。

**取值约束**（§9「负数计数和 >1 比率拒绝」「至少有一个有效指标」）：

- `aggregation IN ('cumulative','interval')`
- `traffic_type IN ('organic','paid','mixed','unknown')`
- `scope IN ('publication','product','account','store')`
- `revision >= 1`
- 每个计数/金额列 `IS NULL OR >= 0`（负数拒绝）；
- `completion_rate IS NULL OR (>= 0 AND <= 1)`（比率 >1 拒绝）；
- **至少一个有效指标**：`plays/likes/comments/shares/favorites/completion_rate/product_impressions/product_clicks/paid_orders/paid_revenue_fen/refund_revenue_fen/ad_spend_fen` 中**至少一列非空**。

`metric_import_batches`：

| 契约 §3 字段 | 本次落点 |
|---|---|
| `id` | 同名列 `String(36)` PK |
| `file_hash` | 同名列 `String(64)` 非空 |
| `mapping_version` | 同名列 `String(64)` 非空 |
| `status` | 同名列 `String(16)` 非空（`PREVIEW`/`COMMITTED`/`PARTIAL`/`REJECTED`） |
| `row_errors` | 同名列 `JSON` 可空（逐行问题，T30 预览用） |
| `confirmed_at` | 同名列 `DateTime` 可空 |
| —（实现新增） | `filename` / `total_rows` / `importable_rows` / `committed_rows` / `error_rows` / `partial_note` / `created_at` / `created_by` / `dry_run` 与 `revision_policy`：留痕与范围记录 |

**唯一约束**（§3「同文件同映射重复幂等」）：`unique(file_hash, mapping_version)`。

### 5.2 幂等与修订的**两条不同粒度**（关键：不要把两者混为一谈）

| 层次 | 键 | 命中后的动作 | 出处 |
|---|---|---|---|
| **批级** | `(file_hash, mapping_version)` | 返回**原 import_batch**，不再解析写入 | §9 第 3 段第 1 句；§3 `metric_import_batches` |
| **行级** | 业务键 `(publication, source, source_cutoff_at, aggregation, definition_version)` | 值**相同** → 跳过；值**不同** → 新增 `revision+1` 并把旧头 `superseded_by` 指向它（**待确认修订**） | §9 第 3 段第 2 句；§8 末段 |

> T27 的「重复导入不改变结果」由**批级幂等**直接保证：第二次导入同一文件 `(file_hash, mapping_version)` 相同 ⇒ 返回原 batch、`imported=0`。**行级幂等**是它的第二道保险（即便文件字节变了、业务键值相同也跳过）。

### 5.3 窗口选择：为什么以 `source_cutoff_at` 而非 `observed_at` 分窗

T28 逐字要求「**导入时间无影响**」。若用 `observed_at`（录入时刻）分窗，一周后导入的 23h/25h/29h/31h 快照会被全部归到"导入那一刻"，24h 窗口里就会出现 4 条 —— 与 T27「快照不得累加成样本」直接冲突。因此：

1. `T = published_at + {24h, 72h, 7d}`；
2. 容差 `{6h, 12h, 24h}`（与窗口一一对应）；
3. **候选** = 该 publication 下 `source_cutoff_at ∈ [T, T+tol]` 的快照；
4. 取 `source_cutoff_at` **最早**的有效快照（同刻多来源再按 §8 权威来源优先级、再按 `revision` 取最新有效修订）；
5. **无候选 ⇒ 该窗口对这条 publication 记缺失，不插值**（T28「不插值」）。

### 5.4 去重聚合口径（T27 的数值必须能复现）

分析某个窗口组时：

1. **按 publication 去重**：每条 publication 在该窗口**只取一条**快照（§5.3 选出）；
2. `n` = 该窗口**有有效快照的 publication 条数**（**不是快照行数**）；
3. `总播放 = Σ plays`、`总点赞 = Σ likes`；
4. `加权赞播比 = Σlikes / Σplays`（§8「点赞播放比 = likes/plays，两值同范围同截止时刻」）—— **不是** `Σ(like/play)/n` 的简单平均。

**T27 复现**：A 有 24h(1000/50) 与 72h(2000/80)，B 有 24h(500/20)。
- 24h 组：A 的 72h 快照 `source_cutoff_at` 落在 72h 窗口，**不进** 24h 组 ⇒ A 只贡献 (1000/50)；
- `n = 2`（A、B 各一条 24h）；`总播放 = 1000+500 = 1500`；`总点赞 = 50+20 = 70`；
- `加权赞播比 = 70/1500 = 0.046666…≈ 0.046667`；
- 重复导入后：批级幂等返回原 batch ⇒ `n` **仍为 2**。

## 6. 影响

| 面 | 影响 |
|---|---|
| `metrics` 表 | **零改动**（无列增删、无数据迁移） |
| 归因链路 `services/attribution.py` | **零改动**（继续读 `metrics`，口径不同是**已知并存**，见 §2 第 8 行） |
| 数据库迁移 | **两张新表**，纯新增、可重入（`sa.inspect` 判存在）；守卫式核验见 P7 报告"生产库"一节 |
| 新增 API | 契约 §11 `POST /metrics/import/preview`、`POST /metrics/import/{id}/commit`（**本批落 preview 的幂等与写快照；commit 的"部分提交/修订确认"面在 T30 批补全**） |
| `publications` | 只读引用（`publication_id`），不新增列 |
| 前端 | 本批**不做界面**（P7 的界面探针单列一批，见台账"未销"） |

## 7. 回滚方式

- 两张新表可**整体 `downgrade`**（`op.drop_table`），**不影响** `metrics`/`publications`/归因链路；
- 服务与路由可整体回退（删 `services/metric_snapshot.py` 与对应端点）；
- 已写入的快照行随表删除而消失（它们是**新表独有**数据，不牵连旧表）。

## 8. 仍然成立的约束 / 待确认

1. **`metrics` 与 `metric_snapshots` 并存期间的"两处真相"** —— 本批**不合并**。§2 第 8 行已登记：既有归因读旧表、新窗口分析读新表，二者口径不同是**已声明**的并存状态，不是遗漏。合并是后续独立议题（需先有"把旧行补上 `source_cutoff_at`"的**合法**办法；旧行**没有**截止时间 ⇒ 按 §8 它们**本就不得进入窗口比较**，不得为合并而编造截止时间）。
2. **权威来源优先级尚未配置** —— §8「优先级未配置且数值冲突 → 待核对，不自动覆盖」。本批的窗口选择在**同刻多来源冲突且未配置优先级**时，**返回"待核对"标记**而不是自动选一条（T30 批把"待核对"的处理入口补齐）。
3. **本批不含**：完整映射预览 UI、`commit` 的部分导入范围选择、`T29` 的 organic/paid/mixed 分组分析、`T30` 的修订确认入口 —— 均登记为后续批次，**不并入本批"通过"**。
4. **`completion_rate` 只有百分比而没有分子分母**时**不得**加权合并（§8 表「加权完播率」行）—— 本批快照表**保留** `completion_rate` 原值，**不**在快照层伪造 `completed_views`。
