"""P8.4 本店内容证据：新建 ``content_evidence``（T34 并列区）

Revision ID: p8d4e0v0d0n1
Revises: p8c3f0e0d0b1
Create Date: 2026-10-17

本条迁移对应 **主 PRD §12 L-04 第二段** 与验收 **T34**：

    T34 原文:

        「**操作：** 发现搜索命中 300 条，但**无法确认同款视频数**；同时有 2 条
          自有发布观察。
          **预期：** 两种证据均**不覆盖**原"同款视频数量"口径；建议可拍性和内容
          表现**另列**，任何评分修订都需**明确依据及店主确认**。」

    L-04 原文（第二段）:

        「**不得**把"采到30条视频"转换为全平台 video_count，不把内容分和同一份
          反馈重复加权，也不因单条低播放自动拒绝商品。首版**保留原评分**，引入
          **并列**"本店内容证据"字段；积累真实数据后再由设计者制定评分改版。」

为什么这张表**没有** ``video_count`` / ``same_video_count`` / ``content_score``
---------------------------------------------------------------------------

这是本批最重要的决定，所以写在迁移文件里（迁移是最不容易被随手改的地方）：

**"不覆盖原口径"最可靠的实现方式是"没有地方可以覆盖"。**

- 若本表带一列 ``same_video_count``，那么"别把搜索命中的 300 写进去"就只能靠
  调用方自觉 + 代码评审 —— 而这类守则在换人、加脚本之后必然失守。
- 不带这一列，则任何想写"同款视频数"的代码都**没有落点**：要写就得先加列，
  而加列会被三条用例抓到（模型层 / 库层 / 服务层，见
  ``tests/test_content_evidence.py``）。

同理，``content_score`` 不在本表里 —— 内容侧只出**建议修订**与**回执**，
真正改分仍走 P8.3 的 ``FIX_DIMENSION`` 动作 + 店主回执。

两列必须一起读，不能相加
------------------------

| 列 | 它是什么 | 它**不是**什么 |
|---|---|---|
| ``own_publication_count`` | **本店**已发布、且能归到本商品的条数 | 不是平台上的同款视频数 |
| ``search_hit_count`` | 搜索**命中**条数（参照） | **不是**同款视频数（T34 的前提就是"命中 300 也无法确认"） |

``parallel_field_count`` 是给库层用的整数列（= 2），因为 **PostgreSQL 的 ``json``
没有 ``=``/``<>`` 运算符**，``CHECK (parallel_to <> '[]')`` 在生产库上建不出来
（这条坑 P8.2 已踩过，见 ``p8b2k0n0o0w1_knowledge_strategy.py``）。

安全决定（三条）
----------------

1. **幂等靠 ``evidence_hash`` 唯一约束**，不靠"先查再插" —— 并发重算不会插两行。
2. **``CONFIRMED`` 单向蕴含确认人/时间**（``ck_content_evidence_confirmed_present``），
   反向不约束：``DRAFT`` 时这两列为空由服务层保证，写成双向会让"撤回一次错确认"
   变成不可表达的运维动作。
3. **不加"已拒绝 / 部分确认"状态**：本表只有"录进来"与"店主确认过"两态。
   修订是不是被接受，看 ``revision.status`` 与 P8.3 的回执，不在这张表上表达。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "p8d4e0v0d0n1"
down_revision = "p8c3f0e0d0b1"
branch_labels = None
depends_on = None


#: 刻意**再写一遍字面量**：迁移要能独立于应用演进（P8.2/P8.3 同一做法）。
_EVIDENCE_STATUSES = ("DRAFT", "CONFIRMED")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    joined = "','".join(values)
    return f"{column} IN ('{joined}')"


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("content_evidence"):
        return

    op.create_table(
        "content_evidence",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("schema_version", sa.String(32), nullable=False),
        sa.Column("product_id", sa.String(36), nullable=False),
        sa.Column("variant_id", sa.String(36), nullable=True),
        sa.Column("evidence_hash", sa.String(64), nullable=False),
        sa.Column("own_publication_count", sa.Integer(), nullable=False),
        sa.Column("publication_ids", sa.JSON(), nullable=False),
        sa.Column("window", sa.JSON(), nullable=False),
        sa.Column("performance", sa.JSON(), nullable=False),
        sa.Column("shootability", sa.JSON(), nullable=False),
        sa.Column("search_hits", sa.JSON(), nullable=False),
        sa.Column("search_hit_count", sa.Integer(), nullable=True),
        sa.Column("parallel_to", sa.JSON(), nullable=False),
        sa.Column("parallel_field_count", sa.Integer(), nullable=False),
        sa.Column("basis", sa.JSON(), nullable=False),
        sa.Column("revision", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("confirmed_by", sa.String(64), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("evidence_hash", name="uq_content_evidence_hash"),
        sa.CheckConstraint("own_publication_count >= 0",
                           name="ck_content_evidence_pub_count_non_negative"),
        sa.CheckConstraint("search_hit_count IS NULL OR search_hit_count >= 0",
                           name="ck_content_evidence_hit_count_non_negative"),
        sa.CheckConstraint(_in_list("status", _EVIDENCE_STATUSES),
                           name="ck_content_evidence_status"),
        sa.CheckConstraint("parallel_field_count >= 2",
                           name="ck_content_evidence_parallel_count"),
        sa.CheckConstraint("length(evidence_hash) = 64",
                           name="ck_content_evidence_hash_len"),
        sa.CheckConstraint(
            "status <> 'CONFIRMED' OR (confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL)",
            name="ck_content_evidence_confirmed_present"),
    )
    op.create_index("ix_content_evidence_product", "content_evidence",
                    ["product_id", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("content_evidence"):
        return
    op.drop_index("ix_content_evidence_product", table_name="content_evidence")
    op.drop_table("content_evidence")
