# 第六轮代码审查报告 · 第五轮应修项修复验收

> 审查对象：`修复交付报告-20260821.md` 第六节（S1~S5 + 9 项 nit 全部处理）
> 审查方式：逐项重读改动源码 + 边界用例实测 + 数据库行为实测 + 编译/类型检查
> 审查日期：2026-08-21

---

## 一、总结论

**第五轮提出的 5 项 🟡 + 9 项 nit 中，14 项已正确修复，但发现 1 项 P1 级回归（R6-1）——nit8 改模型未迁移存量 PG 表，导致爆款导入功能直接不可用。** 这是本轮唯一的实质问题，其余修复均验证通过。

另外前端 `EditingCenter.tsx` 的 nit4 修复存在一处 `??` 链逻辑瑕疵（R6-2，fallback 为死代码，影响极小）。

---

## 二、逐项验证结论

| 编号 | 修复 | 源码验证 | 实测 | 结论 |
|---|---|---|---|---|
| **S1** | 选材先建可用池再兜底 | `editing.py` 67-92 行：`pool` 剔除「不可用」，兜底 `pool[:limit]` | 全不可用 → `[]` ✅；混合池不可用被排除 ✅ | ✅ |
| **S2** | 重试覆盖失败项 | `viral.py` 207-213 行 `reset_failed_breakdowns` + `tasks.py` 52-55 行调用 | 函数重置逻辑正确（测试数据插入被 R6-1 拦截，见下） | ✅（逻辑） |
| **S3** | 进度回调写库保护 | `task_queue.py` 88-105 行整体 try/except + warning | 代码审查确认无异常外泄路径 | ✅ |
| **S4** | 模板编辑结构校验 | `viral.py` 324-333 行：structure 须 list、每项 segment(str 非空)+start(str)；时长>0 | 非 list → 422、缺 start → 400、时长 0 → 400、合法 → 200（实测全分支） | ✅ |
| **S5** | 时间衰减多路径触发 | `api/editing.py` 46-51 行：compose 提交前触发，异常不阻塞 | 代码确认（函数内延迟导入，无循环依赖） | ✅ |
| nit1 | OverviewBar 双分支 | `DataCenter.tsx` 44-48 行：模板更优/非模板更优+建议 | 代码确认 | ✅ |
| nit2 | 模板对比显示名称 | `attribution.py` 91 行返回 `template_names`；前端 315/366 行使用 | 代码确认 | ✅ |
| nit3 | 爆款互动列 | `ViralCenter.tsx` 149/166-168 行 | 代码确认 | ✅ |
| nit4 | 历史预览真实段名 | `editing.py` 349 行返回 segments；前端 193-194 行 | ⚠️ 有 `??` 链瑕疵（见 R6-2） | ⚠️ |
| nit5 | fix_paths 覆盖爆款路径 | `fix_paths.py` 25 行加 `viral_videos.local_path` | 代码确认 | ✅ |
| nit6 | folder_id 外键 | `models.py` 43-45 行 FK(ondelete=SET NULL) + `scripts/pg_add_folder_fk.sql` 幂等迁移 | 代码确认 | ✅ |
| nit7 | retry 快照缺失防御 | `tasks.py` 43-45 行缺失即 422 | 代码确认 | ✅ |
| nit8 | 互动字段 None 语义 | `models.py` 105-107 行 nullable+default=None | 🔴 **存量 PG 表未迁移，导入 500（见 R6-1）** | ❌ |
| nit9 | selected 冗余属性 | `AssetLibrary.tsx` 已删除 | grep 确认 | ✅ |

---

## 三、🔴 新发现问题（P1 回归，需立即处理）

### R6-1：nit8 改模型但存量 PG 表未迁移 → 爆款导入 500

- **位置**：`models.py` 105-107 行（ViralVideo.likes/comments/shares 改 `nullable=True, default=None`）vs 存量 PG 表结构未变
- **实测**：PG `information_schema` 显示三列仍为 `is_nullable=NO`；直接 INSERT NULL 抛 `psycopg.errors.NotNullViolation`。任何新建 ViralVideo 路径（`POST /api/viral/import` 本地导入、`import-url` 链接导入）都会在 commit 时 500。
- **Why**：`Base.metadata.create_all` 只建新表不 ALTER 旧表；本轮之前模型 default=0，插入的是 0 不触发约束；本轮改 default=None 后插入显式 NULL，撞上存量 NOT NULL。
- **影响**：环节②入口直接不可用（本地/链接导入都挂），属 P1。
- **修复建议**（任选其一）：
  1. 补一个幂等迁移脚本（仿照 `pg_add_folder_fk.sql`）：
     ```sql
     ALTER TABLE viral_videos
         ALTER COLUMN likes DROP NOT NULL,
         ALTER COLUMN comments DROP NOT NULL,
         ALTER COLUMN shares DROP NOT NULL;
     ```
  2. 若不想迁移：模型恢复 `default=0` 非空，前端以 `v.likes === null || v.likes === 0` 显示「未采集」——但会失去「真为 0」与「未采集」的区分。
- **SQLite 用户同受影响**：存量表 `likes INTEGER NOT NULL` 同样拦截 NULL，需表重建（SQLite 无 ALTER COLUMN）。

---

## 四、💭 Nit

1. **R6-2 `EditingCenter.tsx` 193-194 行 `??` 链 fallback 是死代码**：`(o.segments ?? []).map(...) ?? o.asset_ids?.map(...) ?? []` —— 空数组为 truthy，`??` 左侧非 null/undefined 时不取右侧，因此 segments 为 null 时结果是 `[]`（段列表空白）而非退化的「素材N」。建议改 `(o.segments?.length ? o.segments.map(...) : (o.asset_ids?.map(...) ?? []))`。影响极小（新版成片均有 segments）。
2. **retry breakdown-all 响应不含重置数**：`tasks.py` 52-55 行算了 `n_reset` 但未放进响应，前端无法提示「已重置 N 条失败项」。建议加入 `data`。
3. **S4 校验允许 `start=""` 空字符串**：`isinstance(seg.get("start"), str)` 不拦空串；`_parse_segment_range("")` 走默认 3s，不会崩，可不改（记录语义即可）。

---

## 五、验证记录（本审查独立复验）

| 检查项 | 结果 |
|---|---|
| 后端 `py_compile` 全部改动文件 | ✅ |
| S1 边界实测（全不可用/混合池） | ✅ 通过 |
| S4 四分支实测（422/400/400/200） | ✅ 通过 |
| PG 表结构 + NULL 插入实测 | ❌ 复现 NotNullViolation（R6-1） |
| 前端 `tsc -b` 严格检查 | ✅ |

---

## 六、结论与建议

- ✅ **S1~S5 与 8/9 项 nit 修复扎实**，尤其 S1（实测双场景）、S4（四分支实测）、S6（FK + 幂等迁移脚本）处理规范。
- 🔴 **R6-1 必须立即修**：一行 SQL 迁移（DROP NOT NULL ×3）或模型回退，否则环节②入口不可用。建议修完补一条 `POST /api/viral/import` 冒烟。
- 💭 其余两项 nit 可顺手处理（R6-2 一行改动）。

**总评**：修复方向正确、边界处理较前几轮明显成熟；本轮唯一失手在「改模型→未联动存量库」——这是 SQLAlchemy + 已投产库的经典坑，建议把「模型变更 → 检查存量表 DDL → 补迁移」固化为每次改模型的 checklist。
