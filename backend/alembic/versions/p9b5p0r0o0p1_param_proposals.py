"""P9 收尾之三：建议值落库 + 三条加固（第 25 支）

Revision ID: p9b5p0r0o0p1
Revises: p9a1r0e0c0i1
Create Date: 2026-10-24

本支一次性做四件事，**故意合成一支**而不是四支
------------------------------------------------

四件事都动同一片区域（参数与回执），分开上生产意味着四次备份、四次重启、
四次逐表比对。生产库操作的**风险与次数成正比**，不是与改动量成正比。

1. **新建 ``param_proposals``** —— 归因建议值落库，跨会话可找回。
   改造前它只活在 ``POST /api/attribution/run`` 的响应里，刷新即失
   （``P9.md`` §4.4.6 未销第 1 条：店主只能在"刚算完那一屏"确认）。
2. **``decision_params`` 加 ``confirmed_by`` / ``confirmed_at``** ——
   最近一次人工确认是谁、何时。此前挤在 ``last_evidence_ids`` 的 JSON 里，
   审计要解 JSON 才能回答（§4.4.7 未销第 2 条）。
3. **``content_action_receipts`` 加 ``supersedes_id``** —— 店主改主意时
   新回执指回被改的那条，不再靠 ``decided_at`` 猜谁生效（§3.7 未销第 5 条）。
4. **值域校验**（纯服务层，不涉及 DDL）—— 见 ``knowledge.apply_param``。

为什么过期**不写状态**
----------------------

``param_proposals.status`` 的封闭集合里**没有** ``expired``。过期由
``expires_at < now`` **派生**。写成状态就需要一个定时任务去扫，漏扫一次就
永远停在 ``pending`` —— 那正是「时间到了却没人处理」变成「系统说还没到」的
经典错误形状。派生永远不会漏。

为什么同键只能有一条 pending
-----------------------------

靠**部分唯一索引**（``WHERE status = 'pending'``），不是靠服务层一句承诺。
SQLite 3.8+ 与 PostgreSQL 都支持部分索引。没有它，"同键只保留最新一条待确认"
在并发或补录路径上随时会破。

⚠️ 旧建议**不删**：新建议进来时把同键旧 ``pending`` 标 ``superseded`` 并回填
``superseded_by_id``。物理删除会让"这条建议去哪了"变成无法回答的问题。

⚠️ 生产库注意
--------------

``content_action_receipts.supersedes_id`` 是**自引用外键**。SQLite 不支持
裸 ``ALTER TABLE ADD FOREIGN KEY``，所以那一支走 ``batch_alter_table``
（SQLite 侧重建表；PostgreSQL 侧仍是一条 ALTER，不会重建）。

``upgrade()`` 里**没有** ``drop_*`` —— 全部删除动作都在 ``downgrade()``。

⚠️ 本迁移必须**幂等**，不是可选项
----------------------------------

``p1a1f0c0d1e1_converge_schema`` 建表用的是 ``Base.metadata.sorted_tables``
（即**当前模型**）。于是空库从历史链升级时，``decision_params`` 一建出来就
已经带着 ``confirmed_by`` / ``confirmed_at`` —— 本迁移的 ``add_column``
会当场撞 ``duplicate column name``。

这是该仓库既有的迁移约定：「SQLite 兜底：新库由 create_all 建，此处 no-op」
（见 ``b7e3d9f2a1c4`` 注释）。所以每一处 DDL 前都要先问一句"它是不是已经在了"。

⚠️ 但**生产库不是空库**：它的 ``decision_params`` 是真·旧表，没有这两列，
所以 ``add_column`` 在生产库上是**真的会执行**的。幂等守卫不能省成"直接跳过"。
"""
from alembic import op
import sqlalchemy as sa


revision = "p9b5p0r0o0p1"
down_revision = "p9a1r0e0c0i1"
branch_labels = None
depends_on = None


_PENDING_PREDICATE = sa.text("status = 'pending'")


def _column_names(bind, table: str) -> set[str]:
    insp = sa.inspect(bind)
    if not insp.has_table(table):
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def _index_names(bind, table: str) -> set[str]:
    insp = sa.inspect(bind)
    if not insp.has_table(table):
        return set()
    return {i["name"] for i in insp.get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()

    # ---- 1. 待确认建议值 ------------------------------------------------
    if not sa.inspect(bind).has_table("param_proposals"):
        op.create_table(
            "param_proposals",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("param_type", sa.String(length=16), nullable=False),
            sa.Column("template_id", sa.Integer(), nullable=False),
            sa.Column("current_value", sa.Float(), nullable=True),
            sa.Column("proposed_value", sa.Float(), nullable=False),
            sa.Column("sample_count", sa.Integer(), nullable=False),
            sa.Column("locked", sa.Boolean(), nullable=False),
            sa.Column("source_analysis_id", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("ttl_days", sa.Integer(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("superseded_by_id", sa.String(length=36), nullable=True),
            sa.Column("confirmed_by", sa.String(length=64), nullable=True),
            sa.Column("confirmed_at", sa.DateTime(), nullable=True),
            sa.Column("confirmed_param_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.CheckConstraint(
                "status IN ('pending','confirmed','superseded')",
                name="ck_param_proposals_status"),
            sa.CheckConstraint(
                "proposed_value >= 0 AND proposed_value <= 1",
                name="ck_param_proposals_value_range"),
            sa.CheckConstraint("ttl_days >= 1", name="ck_param_proposals_ttl"),
            sa.CheckConstraint("length(trim(param_type)) > 0",
                               name="ck_param_proposals_type_present"),
        )
    # 同键最多一条 pending —— 靠部分唯一索引，不靠服务层自觉。
    if "uq_param_proposals_one_pending" not in _index_names(bind, "param_proposals"):
        op.create_index(
            "uq_param_proposals_one_pending", "param_proposals",
            ["param_type", "template_id"], unique=True,
            sqlite_where=_PENDING_PREDICATE,
            postgresql_where=_PENDING_PREDICATE,
        )
    if "ix_param_proposals_created" not in _index_names(bind, "param_proposals"):
        op.create_index("ix_param_proposals_created", "param_proposals",
                        ["created_at"], unique=False)

    # ---- 2. 最近一次人工确认（可空、无默认值：存量行从来没人确认过）----
    # 生产库：这两列真的不存在 ⇒ 会执行。空库：metadata 建表时已带上 ⇒ 跳过。
    dp_cols = _column_names(bind, "decision_params")
    if dp_cols:
        if "confirmed_by" not in dp_cols:
            op.add_column("decision_params",
                          sa.Column("confirmed_by", sa.String(length=64), nullable=True))
        if "confirmed_at" not in dp_cols:
            op.add_column("decision_params",
                          sa.Column("confirmed_at", sa.DateTime(), nullable=True))

    # ---- 3. 回执的「取代谁」----
    # batch_alter_table：SQLite 不支持裸 ADD FOREIGN KEY；PG 侧仍是一条 ALTER。
    if "supersedes_id" not in _column_names(bind, "content_action_receipts"):
        with op.batch_alter_table("content_action_receipts") as batch:
            batch.add_column(sa.Column("supersedes_id", sa.String(length=36), nullable=True))
            batch.create_foreign_key(
                "fk_content_action_receipts_supersedes",
                "content_action_receipts", ["supersedes_id"], ["id"],
                ondelete="SET NULL")
            batch.create_check_constraint(
                "ck_content_action_receipts_no_self_supersede",
                "supersedes_id IS NULL OR supersedes_id <> id")


def downgrade() -> None:
    # 反过来逐条撤。⚠️ 撤 ``supersedes_id`` 会丢掉「改主意」的关系 ——
    # 回执行本身还在，只是"谁取代了谁"这条信息没了。
    bind = op.get_bind()

    if "supersedes_id" in _column_names(bind, "content_action_receipts"):
        with op.batch_alter_table("content_action_receipts") as batch:
            batch.drop_constraint("ck_content_action_receipts_no_self_supersede",
                                  type_="check")
            batch.drop_constraint("fk_content_action_receipts_supersedes",
                                  type_="foreignkey")
            batch.drop_column("supersedes_id")

    dp_cols = _column_names(bind, "decision_params")
    if "confirmed_at" in dp_cols or "confirmed_by" in dp_cols:
        with op.batch_alter_table("decision_params") as batch:
            if "confirmed_at" in dp_cols:
                batch.drop_column("confirmed_at")
            if "confirmed_by" in dp_cols:
                batch.drop_column("confirmed_by")

    if "ix_param_proposals_created" in _index_names(bind, "param_proposals"):
        op.drop_index("ix_param_proposals_created", table_name="param_proposals")
    if "uq_param_proposals_one_pending" in _index_names(bind, "param_proposals"):
        op.drop_index("uq_param_proposals_one_pending", table_name="param_proposals")
    if sa.inspect(bind).has_table("param_proposals"):
        op.drop_table("param_proposals")
