"""P8.2 知识与策略生命周期：新建 ``knowledge_versions`` / ``strategy_versions`` / ``lifecycle_transitions``

Revision ID: p8b2k0n0o0w1
Revises: p8a1a0n0a0l1
Create Date: 2026-10-11

本条迁移对应 **契约 §3 / §11** 与验收 **T32**：

    PRD §12 L-03 原文（逐句都是判据）:

        「知识状态 ``DRAFT（候选）→TRIAL（试验）→ACTIVE（启用）→RETIRED（停用）``。
          **候选不会写入生效参数**。人工确认开启试验时**限定**商品/品类/账号/模板版本、
          适用流量与窗口，以及**最多影响20%的新内容计划**；**不自动改变已批准脚本**。」
        「每条知识包含结论、证据、限制、下一步动作、成功/失败条件、复查时间、人工锁定、
          **策略版本**。初始复查周期 30 天；到期标记待复核，**不因时间衰减就宣称事实变假**。
          **新旧证据冲突时生成冲突待办，停止扩大使用，不能仅凭一次反转自动淘汰已启用知识**。」
        「策略作用只限于同硬条件下的排序、推荐模板或提示…所有推荐**记录使用了哪一版策略**，
          支持**一键退回上一版**。」

    契约 §3 实体原文:

        | knowledge_versions | id,family_id,version,status,scope,evidence,action,review_at,locked
          | **候选不写生效策略** |
        | strategy_versions | id,parent_id,knowledge_version_ids,parameters,activated_by,activated_at
          | **启用/回滚留审计** |

    契约 §11 端点（本批落其中三个）:

        | POST /knowledge/{id}/transition | 状态、scope、reason | 候选无生效参数 |
        | POST /strategies/{id}/activate | expected_current_id | 原子切版本 |
        | POST /strategies/rollback | target_version,reason | 不改旧历史 |

契约 §3 字段 → 落点逐项映射
----------------------------

**``knowledge_versions``**

| 契约 §3 字段 | 本次落点 |
|---|---|
| ``id`` | 同名列（``String(36)``） |
| ``family_id`` | 同名列（``String(36)``，带索引）—— 版本族的键 |
| ``version`` | 同名列（``Integer``）；与 ``family_id`` 组成 **UNIQUE** ⇒ 版本不可变 |
| ``status`` | 同名列（``String(16)``，``CHECK`` 四态） |
| ``scope`` | 同名列（``JSON``：商品/品类/账号/模板版本/流量/窗口） |
| ``evidence`` | 同名列（``JSON``：结论/指标/n/分析运行 id/限制/冲突） |
| ``action`` | 同名列（``JSON``：建议/``target``/``direction``/成败判据/下一步） |
| ``review_at`` | 同名列（``DateTime`` 可空） |
| ``locked`` | 同名列（``Boolean``） |
| —（实现新增） | ``scope_keys``：``scope`` 的键个数。存在的**唯一**理由是让"TRIAL 必须有 scope"这条约束在 SQLite 与 PG 上都能表达（见安全决定 3） |
| —（实现新增） | ``created_by`` / ``created_at``：留痕 |

**``strategy_versions``**

| 契约 §3 字段 | 本次落点 |
|---|---|
| ``id`` | 同名列 |
| ``parent_id`` | 同名列（首版 NULL；回滚不改这条链） |
| ``knowledge_version_ids`` | 同名列（``JSON`` 数组） |
| ``parameters`` | 同名列（``JSON``：排序/推荐模板/提示）—— **生效参数的唯一来源** |
| ``activated_by`` / ``activated_at`` | 同名列（**历史事实**，停用不清空） |
| —（实现新增） | ``version``：单调递增版本号。回滚端点按它指定目标；乐观锁也用它 |
| —（实现新增） | ``status``：``INACTIVE``/``ACTIVE``/``RETIRED``。契约只要求"留审计"，但"当前生效的是哪一版"必须可查，否则 ``expected_current_id`` 无从校验 |
| —（实现新增） | ``created_by`` / ``created_at`` |

**``lifecycle_transitions``**（契约 §3 **未单列**；映射说明）

契约对这两张表的表尾注分别是「候选不写生效策略」「启用/回滚留审计」，T32 又要求
「批准、版本、作用域、操作者和回滚**均可追溯**」。追溯需要一个 **append-only** 落点，
而契约对既有 ``template_transitions`` 就是同一先例（模板状态变更也单独成表）。
本表**只留痕、不做业务判断**，覆盖三类条目：
``transition``（状态迁移）/ ``trial_allocation``（试用配额分配）/ ``conflict_todo``（冲突待办）。

三条安全决定
------------

1. **"最多一行 ACTIVE"落在数据库上，不靠服务层的两句话**。
   ``strategy_versions`` 上建**部分唯一索引**（``WHERE status='ACTIVE'``）。
   若只靠"先把旧的置 INACTIVE、再把新的置 ACTIVE"，中间失败就会留下**两个 ACTIVE**，
   此后任何读参数的地方都会拿到不确定结果 —— 而这正是"原子切版本"要防的事。

2. **``activated_by``/``activated_at`` 停用时不删**。
   它们是**历史事实**：清掉就等于"从来没人启用过"，审计链断掉。
   所以 CHECK 只写单向蕴含 ``status='ACTIVE' ⇒ activated_by IS NOT NULL``。

3. **"TRIAL 必须有 scope"用整数列判，不用 JSON 判**。
   最自然的写法是 ``CHECK (status <> 'TRIAL' OR scope <> '{}')``，但 **PG 的 ``json``
   类型没有 ``=``／``<>`` 运算符**（只有 ``jsonb`` 有），这条在生产库上会直接建不出来。
   改成服务写库时算好的 ``scope_keys``（键个数）⇒ SQLite 与 PG 都能判，
   且约束从"服务层 if"升到 **数据库层**。

迁移风格与 P7/P8.1 一致：**守卫式纯新增**（``if not has_table`` 幂等、不动既有列、无 DROP）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p8b2k0n0o0w1"
down_revision: Union[str, None] = "p8a1a0n0a0l1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: 与 `app/models.py` **同源**。刻意**再写一遍字面量**：迁移要能独立于应用演进
#: （模型日后再加取值时，本迁移仍应描述它当年建出的形状）。
#: ⚠️ 但"``DRAFT→TRIAL→ACTIVE→RETIRED`` 是唯一方向"这一条是**语义底线**。
_KNOWLEDGE_STATUSES = ("DRAFT", "TRIAL", "ACTIVE", "RETIRED")
_STRATEGY_STATUSES = ("INACTIVE", "ACTIVE", "RETIRED")
_LIFECYCLE_KINDS = ("transition", "trial_allocation", "conflict_todo")


def _in_list(col: str, values: Sequence[str]) -> str:
    return f"{col} IN ('" + "','".join(values) + "')"


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("knowledge_versions"):
        op.create_table(
            "knowledge_versions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("family_id", sa.String(36), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="DRAFT"),
            sa.Column("scope", sa.JSON(), nullable=False),
            sa.Column("scope_keys", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("evidence", sa.JSON(), nullable=False),
            sa.Column("action", sa.JSON(), nullable=False),
            sa.Column("review_at", sa.DateTime(), nullable=True),
            sa.Column("locked", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_by", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("family_id", "version",
                                name="uq_knowledge_versions_family_version"),
            sa.CheckConstraint(_in_list("status", _KNOWLEDGE_STATUSES),
                               name="ck_knowledge_versions_status"),
            sa.CheckConstraint("version > 0",
                               name="ck_knowledge_versions_version_positive"),
            sa.CheckConstraint("scope_keys >= 0",
                               name="ck_knowledge_versions_scope_keys"),
            # 安全决定 3：TRIAL 必须有边界（无 scope 的试用 = 无边界地生效）。
            sa.CheckConstraint("status <> 'TRIAL' OR scope_keys > 0",
                               name="ck_knowledge_versions_trial_scope"),
        )
        op.create_index("ix_knowledge_versions_family", "knowledge_versions",
                        ["family_id", "version"])
        op.create_index("ix_knowledge_versions_family_id", "knowledge_versions",
                        ["family_id"])
        op.create_index("ix_knowledge_versions_status", "knowledge_versions", ["status"])

    if not insp.has_table("strategy_versions"):
        op.create_table(
            "strategy_versions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("parent_id", sa.String(36), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("knowledge_version_ids", sa.JSON(), nullable=False),
            sa.Column("parameters", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="INACTIVE"),
            sa.Column("activated_by", sa.String(64), nullable=True),
            sa.Column("activated_at", sa.DateTime(), nullable=True),
            sa.Column("created_by", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("version", name="uq_strategy_versions_version"),
            sa.CheckConstraint(_in_list("status", _STRATEGY_STATUSES),
                               name="ck_strategy_versions_status"),
            sa.CheckConstraint("version > 0",
                               name="ck_strategy_versions_version_positive"),
            # 安全决定 2：单向蕴含（历史事实不清空）。
            sa.CheckConstraint("status <> 'ACTIVE' OR activated_by IS NOT NULL",
                               name="ck_strategy_versions_active_actor"),
        )
        op.create_index("ix_strategy_versions_status", "strategy_versions", ["status"])
        # 安全决定 1：**至多一行 ACTIVE**，落在数据库上。
        op.create_index("uq_strategy_versions_single_active", "strategy_versions",
                        ["status"], unique=True,
                        sqlite_where=sa.text("status = 'ACTIVE'"),
                        postgresql_where=sa.text("status = 'ACTIVE'"))

    if not insp.has_table("lifecycle_transitions"):
        op.create_table(
            "lifecycle_transitions",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("entity_type", sa.String(16), nullable=False),
            sa.Column("entity_id", sa.String(36), nullable=False),
            sa.Column("kind", sa.String(24), nullable=False, server_default="transition"),
            sa.Column("from_status", sa.String(16), nullable=True),
            sa.Column("to_status", sa.String(16), nullable=True),
            sa.Column("expected_version", sa.Integer(), nullable=True),
            sa.Column("scope", sa.JSON(), nullable=False),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("actor", sa.String(64), nullable=True),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.CheckConstraint("entity_type IN ('knowledge','strategy')",
                               name="ck_lifecycle_transitions_entity"),
            sa.CheckConstraint(_in_list("kind", _LIFECYCLE_KINDS),
                               name="ck_lifecycle_transitions_kind"),
        )
        op.create_index("ix_lifecycle_transitions_entity", "lifecycle_transitions",
                        ["entity_type", "entity_id", "created_at"])
        op.create_index("ix_lifecycle_transitions_entity_id", "lifecycle_transitions",
                        ["entity_id"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("lifecycle_transitions"):
        op.drop_table("lifecycle_transitions")
    if insp.has_table("strategy_versions"):
        op.drop_table("strategy_versions")
    if insp.has_table("knowledge_versions"):
        op.drop_table("knowledge_versions")
