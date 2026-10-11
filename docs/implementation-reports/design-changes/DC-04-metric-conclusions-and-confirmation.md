# DC-04 结论面与导入确认（T29 / T30）

- 文档类型：设计变更记录（PRD §17）
- 状态：**已决定 —— 采用方案 A（新增"结论面"服务 + 在原导入链路上**接线激活**确认门槛；无 schema 变更）**
- 决策时间：2026-10-11
- 决策人：店主（经 AskUserQuestion 选定「P7 软件实现：T27–T30」；本批为 P7 批 2）
- 关联：契约 §8（指标口径与窗口、指标表）、§9（CSV 合同）、§11（`POST /metrics/import/preview`、`POST /metrics/import/{id}/commit`）、验收 **T29**、**T30**
- 上游：`DC-03-metric-snapshots.md`（批 1 建表与窗口/幂等）
- 证据来源：`工程升级/p7/evidence/_p7b2_gap_probe.txt`（十项缺口逐条取证，只读，未改任何文件）

---

## 1. 现有要求

| 要求 | 出处 | 原文要点 |
|---|---|---|
| 结论面六条 | 验收 T29 | 「0 与 null 分开；缺分母不计算比例；店铺订单不能分摊成视频订单；organic/paid/mixed/unknown 分组。平台已有比例但未知分母不可加权合并；不能通过减广告数据凭空构造自然结果。」 |
| 导入交互六条 | 验收 T30 | 「预览逐行指出问题，未经确认不写部分正确行；确认部分导入必须明确记录范围。同值幂等，不同值保存 revision 和原始证据；未配置来源优先级的冲突等待处理，不能最后写入者获胜。」 |
| 指标表（7 条） | 契约 §8 | 点赞播放比／商品点击率／每千播放商品点击／点击支付率／加权完播率／ROAS／贡献估算，各带**前置条件** |
| 0 与 null | 契约 §1 / §9 / §8 | 「未知记 null 不记 0」；「所有指标可空」；「平台不提供完播分母时保留原率和定义，不伪造 completed_views」 |
| 范围 | 契约 §8 第 1 段 | `scope=publication/product/account/store`；「店铺销量不可摊到视频」 |
| 冲突不自动覆盖 | 契约 §8 末段 | 「优先级未配置且**数值冲突 → 待核对**，不自动覆盖」 |
| 值不同 → 待确认修订 | 契约 §9 第 3 段 | 「业务键相同且值相同 → 重复跳过；值不同 → **待确认修订**」 |
| 部分导入留痕 | 契约 §9 第 3 段 | 「用户确认部分导入后记录 PARTIAL」 |

## 2. 缺口与实测证据（2026-10-11，`git HEAD = f1fc462`）

`_p7b2_gap_probe.txt` 逐条取证，摘要（**十项**，全部是"无面可循"而非"部分满足"）：

| # | 判据 | 既有实现 | 缺口 |
|---|---|---|---|
| 1 | 0 与 null 分开（结论层） | 批 1 只在**存储/校验**层分开（`_num` 空⇒None、0 原样） | **结论层**没有任何地方把它呈现出来 |
| 2 | 缺分母不计算比例 | 只算了 §8 七条里的 **1 条**（`like_play_ratio`） | 其余 6 条只在列名里出现，**无计算** |
| 3 | 店铺订单不分摊 | `commit_batch` **写死** `scope="publication"`；`aggregate_window` **不按 scope 过滤** | 店铺行**根本无法入库**；即便有也会被当视频行 |
| 4 | traffic 分组 | `aggregate_window` 返回体**无 traffic_type 维度** | **完全未实现** |
| 5 | 仅有百分比不得加权合并 | 无识别、无守卫（旧 `attribution.py` 反而在做比率平均） | **完全未实现** |
| 6 | 不得减法构造 organic | 无任何显式拒绝/标注 | **无守卫** |
| 7 | 未经确认不写部分正确行 | `commit_batch(..., confirmed=False)` 声明了但**函数体从不引用** | 死参数 |
| 8 | 预览指出"待确认修订" | `_batch_view` 原样返回 `staged_rows`，**不标** INSERT/SKIP/REVISE | 预览里看不见 |
| 9 | 冲突等待处理 | 窗口侧有 `AMBIGUOUS` ✓；**导入侧无**"待核对"面 | 用户看不到"这里有来源冲突" |
| 10 | T30 交互面 | 前端 15 个页面**无**指标导入/预览页；`api.ts` 未注册 `/api/v1/metrics/*` | 无落点 |

## 3. 替代方案

### 方案 A：新增结论面服务 + 在原导入链路上**接线**确认门槛（**选定**）

- 新模块 `app/services/metric_conclusion.py`（T29）；
- `metric_snapshot.py` **就地**扩展：导入支持 `scope`、预览标注 `action`/`source_conflict`、
  提交激活 `confirmed` 门槛（T30）；
- 新增 `GET /api/v1/metrics/conclusions`、`GET /api/v1/metrics/batches/{id}`；
- 前端新增「指标导入与结论」页；
- **无 schema 变更**（`scope` 列与四值 CHECK 在批 1 已建，`publication_id` 本就可空）。

### 方案 B：新建一张"结论表"把每次结论物化下来

- 优点：可追溯"某次分析当时算出来的是什么"。
- 缺点：契约 §8 只说"分析运行**冻结具体 ID**"（冻结的是**快照 ID**，不是结论行）；结论是
  **纯函数**（同一批快照必然同一结论），物化只会引入"结论与快照不同步"的新风险，
  且要新增表 + 迁移 + 与冻结语义对齐。**否决**（当前无需求支撑）。

### 方案 C：给 `metric_snapshots` 加 `scope_owner_id` 并重建唯一约束

- 优点：非 publication 范围有了 owner 列，多店铺可区分。
- 缺点：**需要重建唯一约束**（SQLite 上要整表复制），风险与收益不成比例；
  T29 的验收样例是**一条**店铺日订单，现有键（`publication_id` 为空 + `source`）已能唯一标识。
  **暂缓**，登记为未销（见 §8）。
- 现状处置：非 publication 范围**必须显式给 `source`**（用它承载店铺/账号/商品标识），
  写进校验（缺则 `INVALID_FIELD`），并在导入页与报告里声明。

### 方案 D：只加接口不激活 `confirmed`

- 缺点：等于把 T30 的"未经确认不写部分正确行"继续留成死参数 —— **明知有判据而不接**。**否决**。

## 4. 方案对比

| 维度 | A 结论面+接线（选定） | B 物化结论表 | C 加 owner 列 | D 只加接口 |
|---|---|---|---|---|
| 满足 T29 六条 | **是** | 是 | 是 | 是 |
| 满足 T30 六条 | **是** | 是 | 是 | **否**（确认门槛仍是死参数） |
| schema 变更 | **无** | 一张新表 | 加列 + 重建唯一约束 | 无 |
| 与批 1 的口径**同源** | **是**（共用 `select_per_publication`） | 否（多一份状态） | 是 | 是 |
| 旧 `metrics` 零风险 | **是** | 是 | 是 | 是 |
| 回滚成本 | 删模块 + 还原两处接线 | 删表 + 迁移 | 迁移 | 小但判据不达 |

## 5. 决策记录（2026-10-11）

**采用方案 A。** 三条关键：

### 5.1 结论与样本**同源**（否则两面数字会分叉）

`conclusions()` 与 `aggregate_window()` **共用** `select_per_publication`。区别只有一处：
结论面传 `include_nonpositive=True`，让"分母为 0 / 缺一值"的窗口行**留在手里**——
只有留着它们，才分得清 `ZERO_DENOMINATOR`（明确 0）与 `MISSING_DENOMINATOR`（未知）。
**样本 `cohort` 仍按 §8 的 `plays>0` 口径**，因此与 T27 的数字**逐字一致**（有用例锁死）。

### 5.2 "算不出来"必须**分成几种**报（T29 的判据就在这个区分上）

| 原因码 | 含义 |
|---|---|
| `COMPUTED` | 算出来了 |
| `ZERO_DENOMINATOR` | 分母**明确为 0** ⇒ 不计算（"一条明确零点击"） |
| `MISSING_DENOMINATOR` | 分母**未知（NULL）** ⇒ 不计算（"一条未知点击"） |
| `MISSING_NUMERATOR` | 分子未知 ⇒ 不计算 |
| `MISSING_BOTH` | 分子分母双双未知 ⇒ 不计算 |
| `NO_RAW_NUMERATOR` | 只有百分比、没有原始分子 ⇒ **不合并**，只回原率（加权完播率） |
| `INCOMPLETE` | 费用项缺失 ⇒ 只展示已知项（贡献估算） |

⚠️ 实现坑（已踩）：**分子分母的缺失必须各自独立计数**。若写成"分子缺就 `continue`"，
分母缺不缺失就永远看不到，`MISSING_BOTH` 会退化成 `MISSING_NUMERATOR` —— 解释失真。

### 5.3 三条"不许"

1. **不许摊**：`aggregate_window`/`conclusions` 只吃 `scope=publication` 的行；非 publication 范围
   **单独成组**回报（不是丢掉），且 `allocation.allocated_to_video` 恒 `false`。
2. **不许减法**：`organic` 只来自 `traffic_type='organic'` 的行；没有自然流量行时是
   `n=0 / plays=None`（未知），**不是**"总量 − paid"。`organic_derivation.allowed` 恒 `false`。
3. **不许伪造完成数**：加权完播率恒 `NOT_COMPUTABLE/NO_RAW_NUMERATOR`，只回原率。

### 5.4 T30 的确认门槛**激活**（这是行为变更，必须写明）

| 提交情形 | `confirmed=false` | `confirmed=true` |
|---|---|---|
| 文件**有错误行** | 拒绝 `UNCONFIRMED_PARTIAL`，**一行不写** | 写可导入行，状态 `PARTIAL` + 范围说明 |
| 只提交**一部分**行 | 拒绝 `UNCONFIRMED_PARTIAL` | 写选中行，`PARTIAL` + 范围 |
| 含**待确认修订**（值不同） | 拒绝 `UNCONFIRMED_REVISION`，旧值不动 | 写新 `revision`，旧行 `superseded_by` 指向它，`raw` 留原始证据 |
| 全部同值重复 | 正常 `SKIP`（**不**要求确认） | 同左 |
| 全部新增且无错 | 正常 `COMMITTED` | 同左 |

⚠️ 批 1 的 `confirmed` 是**死参数**；批 2 把它接上 ⇒ 批 1 的**三条用例**因行为变更而
显式改为传 `confirmed=True`（`test_row_errors_are_reported_and_not_written`、
`test_row_level_revision_on_different_values`、`test_partial_commit_records_its_scope`）。
这是**判据驱动**的改动，不是为了让测试变绿而放宽断言。

## 6. 影响

| 面 | 影响 |
|---|---|
| 数据库 | **零 schema 变更**（无迁移、无新表 ⇒ `tests/legacy_db.py` 的 `NON_LEGACY_TABLES` **无需**新增） |
| `metric_snapshot.py` | 就地扩展：导入支持 `scope`；预览标注 `action`/`source_conflict`；提交激活确认门槛；聚合按 scope 隔离 |
| 新增 | `services/metric_conclusion.py`；端点 `GET /metrics/conclusions`、`GET /metrics/batches/{id}` |
| 旧 `metrics` / `attribution.py` | **零改动**（并存口径不变，见 DC-03 §2 第 8 行） |
| 前端 | 新增页「指标导入与结论」（`pages/MetricsImport.tsx` + `metricsImportApi.ts`），只调 `/api/v1/metrics/*` |
| 已写入数据 | 无回填、无改写；仅新增 `scope != publication` 的行成为**可能** |

## 7. 回滚方式

- 删 `app/services/metric_conclusion.py` 与两个只读端点 ⇒ 结论面消失，导入链路不受影响；
- 还原 `metric_snapshot.py` 的三处接线 ⇒ 回到批 1 行为（`confirmed` 重新成为死参数）；
- **无迁移** ⇒ 无 downgrade 步骤；
- 前端删页面 + 还原 `App.tsx` 两行即可。

## 8. 仍然成立的约束 / 待确认（不并入本批"通过"）

1. **非 publication 范围没有 owner 列** —— 一件发布/一个店铺的标识靠调用方**显式给 `source`**
   （校验会拦"没给 source"）。多店铺同刻同来源的**共存**能力受限，见方案 C，登记为后续议题；
2. **`source_priority` 仍无配置入口** —— 本批只把"冲突"**摆出来**并保证读取侧判 `AMBIGUOUS`
   （"不是最后写入者获胜"），**没有**新增优先级配置界面（沿用 ctx 未销清单）；
3. **结论面是只读 API** —— 本批**不含**结论面的可视化探针（沿用"界面探针单列一批"）；
4. **`completed_views` 原始列不存在** ⇒ 加权完播率恒不可算；这是**如实**的，不是缺陷；
5. **真实数据闭环**仍属 P6 关卡那半（等业务事件 / BLK-04），**不因本批而改变**。
