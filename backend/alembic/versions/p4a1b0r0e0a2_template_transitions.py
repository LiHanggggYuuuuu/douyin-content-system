"""P4 模板状态迁移记录：template_transitions

Revision ID: p4a1b0r0e0a2
Revises: p4a1b0r0e0a1
Create Date: 2026-10-02

契约 §11：``POST /template-versions/{id}/transition`` 的输入含
``target_state`` / ``reason`` / ``expected_version``。后两项需要一个落点，
否则就是"要了但不用"：业主填的理由回显一次即消失，事后无法回答
"这个观察版是谁、凭什么、什么时候被改成试用版的"。

**纯新增表，不触及既有数据**；与 ``template_versions`` 同属"只增不改"家族。

三条表结构决定
--------------
1. **append-only**：迁移是事件，不是状态字段的覆写。同一版本可以被
   OBSERVATION → TRIAL → ACTIVE 走多步，每一步都要留一行。
2. ``expected_version`` 记**发起时看到的版本号**（乐观锁依据），
   不是迁移后的版本 —— 这样并发改过才能事后看出来。
3. ``reason`` **非空**（模型层为必填列）。和 discovery 的人工反馈同理：
   没有理由的迁移无法复盘，而复盘正是这一跳存在的意义。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p4a1b0r0e0a2"
down_revision: Union[str, None] = "p4a1b0r0e0a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind, "template_transitions"):
        return
    op.create_table(
        "template_transitions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("version_id", sa.String(36), nullable=False),
        sa.Column("from_status", sa.String(24), nullable=False),
        sa.Column("to_status", sa.String(24), nullable=False),
        # 人工动作必须留名
        sa.Column("person", sa.String(64), nullable=True),
        # 没有理由的迁移无法复盘（必填）
        sa.Column("reason", sa.String(512), nullable=False),
        # 发起时看到的版本号（乐观锁）
        sa.Column("expected_version", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["version_id"], ["template_versions.id"],
                                ondelete="CASCADE"),
    )
    op.create_index("ix_template_transitions_version_id", "template_transitions",
                    ["version_id"])
    op.create_index("ix_template_transitions_version", "template_transitions",
                    ["version_id", "created_at"])


def downgrade() -> None:
    if _has_table(op.get_bind(), "template_transitions"):
        op.drop_table("template_transitions")
