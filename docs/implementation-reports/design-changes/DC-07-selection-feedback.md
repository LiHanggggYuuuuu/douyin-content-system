# DC-07 选品反馈包与幂等回执：内容侧只出证据，选品侧走原业务函数（T33）

- 文档类型：设计变更记录（PRD §17）
- 状态：**已决定 —— 采用方案 A（内容库新建 `selection_feedback` 单表；导出 `package_hash` 幂等；应用由**独立进程**在选品侧用 `dao` 四个既有业务函数完成；内容侧只显式导入回执）**
- 决策时间：2026-10-17
- 决策人：实施方按业主既有裁定（「内容侧不写选品库」「未知映射不自动应用」）执行；本批为 P8 批 3
- 关联：主 PRD §12 **L-04**、契约 **§3**（`selection_feedback`）、**§11**（`POST /selection-feedback/export`）、**§13**（反馈协议全文）、**§14**、验收 **T33**
- 上游：`DC-04-metric-conclusions-and-confirmation.md`（指标窗口与可计算性）、`DC-05-analysis-runs.md`（T31 分析运行，本包的 `analysis_run_ids` 来自它）
- 平行：`DC-06-knowledge-strategy.md`（T32；`findings` 可派生为知识候选）
- 证据来源：`工程升级/p8/evidence/_p8b3_inject.json`（24/24）、`_p8b3_live.json`（40/40）、`_p8b3_prod_readonly.json`

---

## 1. 现有要求

| 要求 | 出处 | 原文要点 |
|---|---|---|
| 反馈包内容 | 主 PRD §12 L-04 | 「生成 SelectionFeedback 包：关联源记录/本店商品、视频与窗口、曝光/点击/成交可用性、内容可拍性、拍摄成本、可复用模板数、受控尝试结果、限制与建议」 |
| 处理方式 | 主 PRD §12 L-04 | 「店主在选品侧查看后**通过既有修正/审核流程**处理，记录 **feedback_id 防重复应用**」 |
| 表的字段与表尾注 | 契约 §3 | `selection_feedback` ｜ `id,source_links,product_ids,analysis_ids,findings,limitations,status,receipt` ｜ **feedback_id 幂等应用** |
| 包字段清单 | 契约 §13 第 1 段 | 「反馈包含 schema_version、feedback_id、created_at、source_record_ids、content_product_ids、analysis_run_ids、metric_windows、evidence_refs、findings、limitations、proposed_actions」 |
| **禁止携带 SQL** | 契约 §13 第 1 段 | 「**所有字段为建议证据，不携带直接SQL或执行命令**」 |
| 选品侧要看到的六个问句 | 契约 §13 第 2 段 | 「哪个商品、哪些视频/窗口、做了几次尝试、可拍性与成本、点击/成交证据是否可归属、建议改什么」 |
| 应用与回执 | 契约 §13 第 2 段 | 「店主确认后**通过现有业务函数**写入修正和 review_log；生成 receipt 含 feedback_id、applied_actions、actor、time」 |
| 幂等 | 契约 §13 第 2 段 | 「**重复包只显示既有回执，不能重复加分**」 |
| 内容侧边界 | 契约 §13 第 2 段 | 「内容侧通过**显式导入回执**同步显示状态，**不主动改选品库**」 |
| 端点 | 契约 §11 | `POST /selection-feedback/export` ｜ `analysis_ids,product_ids` → **JSON＋Markdown 本机包** |
| 表尾注 | 契约 §11 | 「未列表的普通详情/列表 GET 可按同规范补充，**不得新增隐式业务动作**」 |
| 首轮闭环允许"不改" | 契约 §14 | 「首次真实小样本闭环允许产生"补拍/核对/继续观察"反馈，**无须强行改分或激活策略**；**若决定不改变经营参数，也记录原因**」 |
| 关卡口径 | 实施手册 §12 | 「…**反馈可追溯到具体发布与指标窗口，重复应用不重复加分**」 |
| 验收 | T33 | 见 §2 逐条 |

## 2. T33 判据拆成五条（本批的验收骨架）

| # | 原文 | 本批的判定方式 |
|---|---|---|
| ① | 「通过**原业务函数**应用并写 review_log」 | 应用器**只**调 `dao.fix_product_dimension` / `update_product_status` / `retract_product` / `recover_product`；源码扫描钉住"零裸写" |
| ② | 「内容侧**无 SQL 写源库**」 | 两条独立证明：源库文件**逐字节不变**（含 `-wal`/`-shm`）＋ 内容侧源码无写选品表的语句 |
| ③ | 「第二次返回**原 receipt**，不重复加分」 | `receipt_hash` 唯一约束 + 应用器在**源库**侧查 `review_logs` 标记，两次都返回同一份回执，`review_logs` 行数不变 |
| ④ | 「**未知商品映射不自动应用**」 | 未映射源记录**结构上**进不了 `proposed_actions`；应用器再独立兜底一次 |
| ⑤ | 「内容侧**显式导入回执**后更新显示」 | `POST /selection-feedback/{id}/receipt` → 状态 `EXPORTED → RECEIPT_IMPORTED`，停服后读库核对 |

## 3. 缺口与实测证据（2026-10-17，`git HEAD = 61c3386`）

| # | 判据 | 既有实现 | 缺口 |
|---|---|---|---|
| 1 | 契约 §3 `selection_feedback`（八列） | **表不存在** | 无表可挂 |
| 2 | `POST /selection-feedback/export` | **不存在** | 无端点；"JSON＋Markdown 本机包"无落点 |
| 3 | 回执导入端点 | **不存在** | 无端点 |
| 4 | feedback_id 幂等 | **无任何实现** | 从零建；且"幂等"必须落在**加分的那一侧**才有意义 |
| 5 | 选品侧应用器 | 选品工程有 `db/dao.py` 的四个业务函数，但**没有任何调用方** | 从零建；且不能新建写路径 |
| 6 | `review_logs` 表 | 已存在（`id,batch_id,product_id,action,user_comment,reviewed_at`） | 可直接复用 —— 但 `user_comment` 要能承载 `feedback_id` 才能防重复 |
| 7 | 「包里不许有 SQL」 | 无任何实现 | 需要**可执行的**检查，不是文档承诺 |
| 8 | 内容侧访问选品库的方式 | `app/services/selection_reader.py`（`SelectionReader`，只读桥，`/api/v1/selection/*`） | 已有只读通道；**不得**扩成可写 |

**关键既有事实（决定了方案能有多简单）**：

1. 选品库 `products` 的主键是 `id`，而内容侧 `SelectionReader` 把 `source_record_id` 取成 `str(row["id"])`（`selection_reader.py:407`）⇒ **源记录 id == 选品库 `products.id`**，应用器不需要再建映射表。
2. 四个业务函数内部都 `UPDATE products` + `INSERT INTO review_logs (..., user_comment)` ⇒ 「写 review_log」是**既有函数的副作用**，不是应用器要额外做的事。
3. `review_logs.user_comment` 是自由文本 ⇒ 可以把 `feedback:<id>` 写进去当**幂等键**，不必给选品库加表（给别人的库加表属于跨库改 schema，本批不做）。

## 4. 决策：方案 A

**在内容库新建一张 `selection_feedback`；导出幂等靠 `package_hash` 唯一；应用由独立进程在选品侧用 `dao` 完成；内容侧只导入回执。**

### 4.1 为什么是"一张表"而不是"包 + 回执两张表"

契约 §3 给的是**一行八列**（`receipt` 是列不是表）。拆两张表会引入"包和回执可能不同步"的新状态，而本功能最怕的恰恰是"状态说不清"。一行两阶段（`EXPORTED` / `RECEIPT_IMPORTED`）能表达全部需要的东西。

### 4.2 为什么幂等键是 `package_hash` 而不是 `feedback_id`

T33 ③「第二次返回**原 receipt**」的前提是**第二次能认出"这是同一个包"**。若按 `feedback_id` 判，第二次导出会生成新的 `feedback_id`（每次请求都会），永远认不出。所以对**实质内容**取 sha256：

- 参与指纹的 10 个字段：`schema_version`、`source_links`、`product_ids`、`analysis_ids`、`metric_windows`、`evidence_refs`、`findings`、`limitations`、`proposed_actions`、`preview`；
- **不参与**：`id`、`created_at`、`export_files`、`status`、`receipt*`。

> ⚠️ 这条是全批最容易写反的一处。把 `id`/`created_at` 算进指纹 ⇒ 每次导出都是新 hash ⇒ 幂等永不成立，而**单元测试里"导出两次"照样能过**（因为两次都成功）。注入 `hash_includes_identity_and_time` 专钉它。

### 4.3 为什么"不许带 SQL"要做成可执行检查

契约 §13 那句是硬禁令。文档里写一句"我们不携带 SQL"是**没有约束力的**（谁都可以以后加一个 `note` 字段）。所以做成两道：

1. **类型层**：`ACTION_TYPES = (FIX_DIMENSION, SET_STATUS, RETRACT, RECOVER, NO_CHANGE)`，`_ACTION_PARAM_KEYS` 是**封闭**字典 —— 「执行一条 SQL」这种动作**写不出来**（没有对应的动作类型）。
2. **结构层**：`assert_no_sql` 双判据扫描整包 ——
   - **键名侧**：键名按 `_`/`-`/`.` 切词后整词命中 `sql/statement/stmt/command/cmd/script/shell/exec/execute/subprocess/eval`；
   - **文本侧**：字符串里出现 10 种语句形状（`INSERT INTO` / `UPDATE x SET` / `DELETE FROM` / `DROP TABLE` / `ALTER TABLE` / `TRUNCATE TABLE` / `CREATE TABLE` / `ATTACH DATABASE` / `PRAGMA x=` / `EXEC(`）。

> ⚠️ **两侧缺一不可**：只留键名侧，`{"note": "DELETE FROM products"}` 能过；只留文本侧，`{"sql": ...}` 这种"键本身就是意图"的写法能过。注入 #2/#3 分别摘掉一侧，各红一次。

### 4.4 为什么"未知映射"要挡在**结构层**而不是靠调用方

T33 ④ 最容易做成"应用的时候判断一下"。那样的话，包里仍然会有指向未知商品的动作 —— 只是没人执行。**下游一换人、一改脚本，就会执行。**

所以：`validate_actions` 让 `UNMAPPED` 源记录**根本进不了** `proposed_actions`；未映射事实只出现在 `source_links[].mapping_status` 与 `limitations` 里（"哪些没对上"必须看得见）。

应用器再独立兜底一次（`SKIPPED`）：它是**另一个进程**，不能让"上游写对了"成为唯一防线。

### 4.5 为什么应用要放在**选品侧**的独立进程里

「内容侧不主动改选品库」是契约原话。让内容侧服务直连 `selection.db` 写，哪怕只写一行，也把这条边界破了 —— 而且破了以后很难再证明它没破。

所以应用器是 `工程升级/p8/scripts/p8b3_selection_applier.py`：**独立脚本、独立进程、在选品侧跑**、显式 `--allow-live` 才碰活库。内容侧的服务**一次也不打开** `selection.db` 的写句柄。

### 4.6 `NO_CHANGE` 为什么不写 `review_logs`

契约 §14 说「若决定不改变经营参数，**也记录原因**」—— 记录在**包**里（`proposed_actions[0].reason` + `preview.suggested_changes`），不在 `review_logs` 里。

理由：`review_logs` 的 `action` 列是选品侧的口径表（`MANUAL_FIX` / `REVOKED` / `RECOVER` / 状态名）。往里写一条"什么都没改"的记录，会污染 `missing_dims` / `diagnose` 这类按 `review_logs` 统计的既有读数 —— 为了满足一句"记录原因"，把别人的统计口径搞坏，是赔本买卖。

### 4.7 `ck_selection_feedback_receipt_present` 为什么是**单向**蕴含

```
status <> 'RECEIPT_IMPORTED'
  OR (receipt IS NOT NULL AND receipt_actor IS NOT NULL AND receipt_at IS NOT NULL)
```

- **单向**：到了 `RECEIPT_IMPORTED` 就必须有回执、有确认人、有确认时间（否则状态页会显示一个"没有回执的已回执"）；
- **不写成双向**：`EXPORTED` 时"回执必须为空"由服务层保证。写成双向后，"撤回一个导错的回执"这个运维动作就**不可表达**了（只能删行）。

### 4.8 回执重复导入：**不覆盖**，只标 `conflicting`

同一 `feedback_id` 第二次导入：

- 回执**内容相同** ⇒ 返回原回执，`idempotent: true`；
- 回执**内容不同** ⇒ **仍然返回原回执**，但带 `conflicting: true` + 差异字段名。

不覆盖的理由：第一次回执是**店主确认过的事实**，第二次的差异是**新信息**。覆盖会让"谁在什么时候确认了什么"变成可篡改的 —— 而这正是审计要防的。

### 4.9 被否掉的方案

| 方案 | 否掉的理由 |
|---|---|
| 内容侧直连 `selection.db` 写 | 直接违反契约 §13「不主动改选品库」；且无法用"文件未变"来证明 |
| 给选品库加 `feedback_applied` 表 | 跨库改 schema；且活库 `selection.db` 有固定更新节奏（周一/四 10:00），加表要动别人的迁移体系 |
| 用 `feedback_id` 做幂等键 | 见 4.2：认不出"同一个包" |
| 应用时判断"是否映射" | 见 4.4：结构上挡不住 |
| 回执覆盖写入 | 见 4.8：审计事实不可篡改 |
| `NO_CHANGE` 写 `review_logs` | 见 4.6：污染既有统计口径 |

## 5. 契约 §3 字段映射

| 契约列 | 落成 | 说明 |
|---|---|---|
| `id` | `id`（PK，36） | = `feedback_id` |
| `source_links` | `source_links`（JSON） | `[{source_system, source_record_id, content_product_id, mapping_status, batch_id}]` |
| `product_ids` | `product_ids`（JSON） | 去重、排序 |
| `analysis_ids` | `analysis_ids`（JSON） | |
| `findings` | `findings`（JSON） | 每条带 `analysis_run_id` / `verdict` / `n` |
| `limitations` | `limitations`（JSON） | **分开列**：`NOT_EVALUATED` / `OBSERVATION` / `UNMAPPED` / `NO_SNAPSHOT` 各占一条 |
| `status` | `status`（String + CHECK） | `EXPORTED` / `RECEIPT_IMPORTED` |
| `receipt` | `receipt`（JSON） | 四键：`feedback_id` / `applied_actions` / `actor` / `time` |

实施者新增列（逐项说明理由）：

| 新增列 | 理由 |
|---|---|
| `schema_version` | 契约 §13 第一项。格式变了就要新版适配器，不能默默按新格式读旧包 |
| `package_hash` | 幂等导出的键（唯一约束）。契约没给列名，但"重复包只显示既有回执"必须有物理落点 |
| `metric_windows` / `evidence_refs` / `proposed_actions` / `preview` | 契约 §13 第一段的字段，§3 的八列里没有单列 |
| `export_files` | 契约 §11「JSON＋Markdown **本机包**」—— 要能说出"落在哪两个文件、多大、sha256" |
| `receipt_hash` / `receipt_actor` / `receipt_at` | 幂等导入的键 + "谁确认的、什么时候"必须可**查询**，不能只埋在 JSON 里 |
| `created_by` / `created_at` | 与既有表一致 |

## 6. 本设计**不覆盖**的范围（刻意的边界）

| 不覆盖 | 说明 |
|---|---|
| `preview.shootability_and_cost.cost` **恒为 `null`** | 选品库没有拍摄成本字段。按铁律「未知记 `null` 不记 `0`」 |
| `_attempts_by_product` 依赖 `publications.product_mapping.source_record_id` | 该键缺失时该发布**不计入尝试次数**（偏保守：宁可说"做了 0 次"也不虚报） |
| **不做单位嗅探** | 包里的数值单位由 `mapping_version` 决定，不在本功能里猜 |
| **没有界面落点** | 判据在接口层；界面的展示另议（与 P8 批 1/批 2 同一性质） |
| **真实选品库上的应用** | 本批只在**副本库**上证明"走原业务函数"。活库需业主在选品侧执行（`--allow-live` 默认拒绝） |
| **"预览后修复并重新导入"的端到端用例** | 与 T30 同一性质的真缺口，如实登记为未销 |

## 7. 结论

- T33 五条判据全部有可复跑的落点：30 条用例、24 条注入、40 条真链路断言。
- 「内容侧无 SQL 写源库」有**两条独立证明**（文件字节 + 源码扫描），不是一句承诺。
- 「不重复加分」的幂等检查落在**加分的那一侧**（源库 `review_logs`），不是落在内容侧的表上。
- 本记录只宣布**软件实现这一层**成立。
