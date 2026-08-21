# 第七轮代码审查报告 · 第六轮遗留项修复验收

> 审查对象：`修复交付报告-20260821.md` 第七节（R6-1 P1 回归 + R6-2 前端瑕疵 + 2 项 nit）
> 审查方式：迁移脚本核验 + 数据库实态实测 + 接口分支实测 + 编译/类型检查
> 审查日期：2026-08-21

---

## 一、总结论

**第六轮提出的 4 项问题（含 1 项 P1 回归）已全部正确修复，未发现新问题。本轮是纯收尾轮，可以合入。**

特别值得肯定的是 R6-1 的处理方式：不仅补了迁移脚本，还**实际对存量 PG 库执行了迁移并复验**——这正是第六轮建议的「模型变更 → 核对存量 DDL → 补迁移」checklist 的完整闭环。

---

## 二、逐项验证结论

| 编号 | 问题 | 修复 | 独立复验 | 结论 |
|---|---|---|---|---|
| **R6-1（P1）** | nit8 改模型未迁移存量 PG 表 → 爆款导入 500 | 新增 `scripts/pg_viral_metrics_nullable.sql`（`DROP NOT NULL` ×3）并已执行 | PG `information_schema` 实测三列 `is_nullable=YES`；ORM 建行实测 id=11 插入成功，likes/comments/shares 落库为 `None` | ✅ 已闭环 |
| **R6-2** | `EditingCenter.tsx` `??` 链 fallback 死代码 | 改为 `o.segments?.length ? map : (asset_ids?.map ?? [])` | 代码审查：空 segments 正确退化到「素材N」占位，fallback 可达 | ✅ |
| nit① | retry 响应不含重置数 | `tasks.py` 各分支独立 return，breakdown-all 响应带 `reset_failed: n_reset` | 代码审查：compose 分支返回 task_id，breakdown-all 分支返回 task_id+reset_failed，无回退穿透 | ✅ |
| nit② | S4 校验允许 `start=""` 空串 | `start` 增加 strip 非空校验 | 实测：`start:""` → 400（提示非空字符串）；合法编辑 → 200 | ✅ |

---

## 三、验证记录（本审查独立复验）

| 检查项 | 结果 |
|---|---|
| 迁移脚本存在且幂等（`ALTER ... DROP NOT NULL` 可重复执行） | ✅ |
| PG 存量表三列 `is_nullable`（information_schema 实时查询） | ✅ YES×3 |
| ORM 建行（等价 import 路径）插入 None | ✅ 成功 |
| 后端 `py_compile`（api/models/scripts） | ✅ |
| nit② 分支实测（空 start 400 / 合法 200） | ✅ |
| 前端 `tsc -b` 严格检查 | ✅ |

---

## 四、补充核验：schema 已统一纳入 Alembic（修复方额外收尾）

审查期间发现修复方在 R6 之后还完成了 Alembic 收尾，一并核验：

| 检查项 | 结果 |
|---|---|
| 新迁移 `b7e3d9f2a1c4_add_folders_and_constraints.py` | ✅ 存在，down_revision 链正确（0a99c8d8ff52） |
| 迁移内容 | ✅ folders 表 + 素材外键（SET NULL）+ viral 三列 DROP NOT NULL，全部幂等；`_is_pg()` 方言保护，SQLite no-op |
| `alembic upgrade head` | ✅ `alembic_version = b7e3d9f2a1c4` 与库结构一致 |
| 库结构实测 | ✅ assets.folder_id is_nullable=YES、`fk_assets_folder` 外键存在 |
| downgrade | ✅ 完整（SET NOT NULL + DROP TABLE，方言保护） |

**评价**：把两处手工 SQL（`pg_add_folder_fk.sql`/`pg_viral_metrics_nullable.sql`）固化为 Alembic 迁移是正确方向——schema 变更不再散落手工脚本，后续改模型直接走 `alembic revision`。这与第六轮「改模型必须补迁移」的建议闭环衔接。

⚠️ 一个边缘备注：迁移中 SQLite 分支为 no-op，前提是「新库由 create_all 建（已含结构）」；若 SQLite 已有旧库（无 folders 表）则 upgrade 后仍缺表。SQLite 仅为兜底路径，当前 DATABASE_URL 指向 PG，无实际影响。

## 五、备注

1. **SQLite 用户注意**：`pg_viral_metrics_nullable.sql` 仅适用 PG。若有人切 SQLite 兜底且已建库，`viral_videos.likes` 等列同样存在 NOT NULL 拦截 NULL 的问题，需重建表（SQLite 无 `ALTER COLUMN DROP NOT NULL`）。当前 DATABASE_URL 指向 PG，无影响。
2. 迁移脚本命名/注释规范（说明 why + 幂等性 + 适用条件），与 `pg_add_folder_fk.sql` 风格一致，可作为后续所有存量库迁移的模板。

---

## 五、结论

- ✅ 四轮迭代（R4→R5→R6→R7）遗留项已全部清零：本轮无 Blocker、无 🟡、无新 nit。
- 📌 项目进入稳定状态。建议后续把「模型变更 → 存量 DDL 核对 → 幂等迁移脚本」这条规则加入 `MEMORY.md` 固化（本轮已实践，尚未正式记录），并在下次涉及 schema 变更时先跑一次 `information_schema` 检查。
