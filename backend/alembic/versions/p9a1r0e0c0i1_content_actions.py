"""P9.3 内容侧行动回执 + 任务书引用（T36 第三段）

Revision ID: p9a1r0e0c0i1
Revises: p8d4e0v0d0n1
Create Date: 2026-10-17

对应判据（两处原文，逐字取自正本）：

    T36 第三段（``04-验收用例与追踪矩阵.md`` 第 270 行）:

        「至少一个经店主确认的适当行动形成回执，并被下一轮研究/拍摄任务引用；
          可以是补拍或继续观察，不要求激活策略或改评分。」

    手册 §13 第 7 条:

        「店主对反馈包作出确认；生成一份可追溯的回执，并在下一轮研究/拍摄
          任务中引用；不为闭环强行改分。」

为什么是**两张表**而不是"给 content_briefs 加一列"
---------------------------------------------------

「被下一轮引用」的主语是**任务书**，不是回执。若只在回执上写一个
``referenced_by_brief_id``，一条回执就只能被**一轮**引用 —— 而实际上
"继续观察"这个决定往往会被连续几轮引用。所以关系落在**引用表**上，
一对多自然成立。

另一条路是写进 ``content_briefs.body``。**不走那条路**，理由与
``content_brief_shot_states`` 完全相同（那张表当年已论证过）：
``body`` 是不可变正文，``body_hash`` 参与幂等判定；把可追加的引用塞进去，
「补录一条引用」会变成「生成了一份新任务书」⇒ body_hash 变 ⇒ 幂等失效
⇒ 旧计划全部待复核。一个补录动作炸掉一条已完成的链。

为什么回执表**没有** score_delta / strategy_version_id
------------------------------------------------------

「不要求激活策略或改评分」——同 ``content_evidence`` 不带 ``video_count``
的思路：**不违反的最可靠方式是表达不出来**。谁想在这里记一个分差，
得先改迁移、改模型、过三条用例（``tests/test_content_actions.py`` 里
``test_receipt_has_no_score_or_strategy_columns`` 逐列扫）。

三个落地细节
------------

1. ``basis_count`` 是**整数列**而不是 ``CHECK (basis <> '[]')``：
   PostgreSQL 的 ``json`` 类型没有 ``=``/``<>`` 运算符，那条 CHECK 在
   生产库上建不出来（P8.2 踩过，见 ``parallel_field_count``）。
2. ``decided_by`` 有**人名校验**（``ck_content_action_receipts_decided_by_human``）：
   ``system`` / ``auto`` / ``bot`` 之类的占位写不进来。这是「经店主确认」
   的结构保证 —— 靠文档约定守不住，靠列约束守得住。
3. 引用表**两个外键都建**（``ON DELETE CASCADE``）：引用是从属状态；
   而 ``content_action_receipts.from_brief_id`` **不建外键** —— 它是
   "当时依据哪一轮"，属于输入快照，任务书删了它仍应留着。

本批**没有**改任何既有表：``content_briefs`` / ``content_evidence`` /
``selection_feedback`` 一列未动。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "p9a1r0e0c0i1"
down_revision = "p8d4e0v0d0n1"
branch_labels = None
depends_on = None


#: 刻意**再写一遍字面量**：迁移要能独立于应用演进（P8 四批同一做法）。
_ACTION_KINDS = ("RESHOOT", "KEEP_OBSERVING")
_RESERVED_ACTORS = ("system", "auto", "bot", "scheduler", "api", "platform",
                    "anonymous", "unknown")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    joined = "','".join(values)
    return f"{column} IN ('{joined}')"


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("content_action_receipts"):
        return

    op.create_table(
        "content_action_receipts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("schema_version", sa.String(32), nullable=False),
        sa.Column("product_id", sa.String(36), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("basis", sa.JSON(), nullable=False),
        sa.Column("basis_count", sa.Integer(), nullable=False),
        sa.Column("from_brief_id", sa.String(36), nullable=True),
        sa.Column("receipt_hash", sa.String(64), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("receipt_hash", name="uq_content_action_receipts_hash"),
        sa.CheckConstraint(_in_list("action", _ACTION_KINDS),
                           name="ck_content_action_receipts_action"),
        sa.CheckConstraint("length(receipt_hash) = 64",
                           name="ck_content_action_receipts_hash_len"),
        sa.CheckConstraint("length(trim(decided_by)) > 0",
                           name="ck_content_action_receipts_decided_by_present"),
        sa.CheckConstraint(
            "lower(trim(decided_by)) NOT IN ('" + "','".join(_RESERVED_ACTORS) + "')",
            name="ck_content_action_receipts_decided_by_human"),
        sa.CheckConstraint("basis_count >= 1",
                           name="ck_content_action_receipts_basis_present"),
    )
    op.create_index("ix_content_action_receipts_product",
                    "content_action_receipts", ["product_id", "decided_at"])

    op.create_table(
        "content_brief_receipt_refs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("brief_id", sa.String(36), nullable=False),
        sa.Column("receipt_id", sa.String(36), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["brief_id"], ["content_briefs.id"],
                                ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["receipt_id"], ["content_action_receipts.id"],
                                ondelete="CASCADE"),
        sa.UniqueConstraint("brief_id", "receipt_id",
                            name="uq_brief_receipt_refs_pair"),
    )
    #: 只建 ``receipt_id`` 单列索引：``(brief_id, receipt_id)`` 的唯一约束
    #: 已覆盖 ``brief_id`` 前缀，再建一条是冗余。
    op.create_index("ix_brief_receipt_refs_receipt", "content_brief_receipt_refs",
                    ["receipt_id"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("content_brief_receipt_refs"):
        return
    op.drop_index("ix_brief_receipt_refs_receipt",
                  table_name="content_brief_receipt_refs")
    op.drop_table("content_brief_receipt_refs")
    op.drop_index("ix_content_action_receipts_product",
                  table_name="content_action_receipts")
    op.drop_table("content_action_receipts")
