"""P5 镜头层：``asset_shots``（契约 §3；主 PRD §9 A 模块）

Revision ID: p5a1s0s0e0t2
Revises: p5a1s0s0e0t1
Create Date: 2026-10-03

契约 §3 原文要求「**新增表或扩展列映射上述概念**，实施者需在迁移报告中逐项说明
映射」。本迁移是 ``asset_shots`` 那一行的落地：

| 契约 §3 概念 | 本次落点 |
|---|---|
| ``asset_shots(id,asset_id,start_ms,end_ms,variant_ids,tags,quality,transcript_refs,status)`` | **新增表** ``asset_shots`` |
| 约束「**时间包含于原文件**」 | 三条 ``CHECK``：``start_ms>=0`` / ``end_ms>start_ms`` / ``end_ms<=source_duration_ms`` |
| 主 PRD §9「素材分为文件、镜头、可用语句三个层次…镜头保存起止、主体、构图、动作、质量、商品集合」 | ``start_ms/end_ms`` + ``tags`` + ``quality`` + ``variant_ids`` |
| 主 PRD §9「语句保存转写、词时间戳或句边界、人工修正」 | ``transcript_refs``（句边界） |
| 主 PRD §9「用户可确认可用区间或排除区间」 | ``status``（``READY`` / ``NEEDS_REVIEW`` / ``EXCLUDED``） |
| 契约 §11 ``PATCH /shots/{id}`` 入参含 ``expected_version`` | ``version`` |
| 主 PRD §8「**分镜自动检测并非真值**，用户可调整边界」 | ``boundary_producer`` |

**契约核心字段之外新增的三列**（``source_duration_ms`` / ``boundary_producer`` /
``version``）分别由「让包含关系可被 DB 约束」「让边界来源可辨」「让乐观并发可表达」
三条要求逼出来，均已在模型层 docstring 逐条说明。它们**不改变**契约给的任何语义。

五条安全决定
------------
1. **纯新增表，不动任何既有表** —— 无回填、无 ``ALTER``、旧行零影响。
2. **``source_duration_ms`` 是"切分当时据以校验的时长"，不是当前时长** ——
   ffprobe 与 ``assets.duration`` 是两个来源；把它固化下来，越界判定才可复盘。
3. **"时间包含于原文件"落成 DB 级 ``CHECK`` 而不是只在服务层校验** ——
   服务层的校验只保护"经过这个函数"的写入；约束保护的是**这张表**。
4. ``variant_ids`` / ``tags`` / ``transcript_refs`` 用 ``JSON`` 且默认空数组 ——
   契约把它们写成集合语义；用分隔符拼字符串事后无法查询也无法约束。
5. ``quality`` **可空** —— 质量探测失败时存 NULL 表示"没取到"，而不是存一个
   ``{}`` 让人误读成"探测过、没问题"（"未知记 null 不记 0"同族）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p5a1s0s0e0t2"
down_revision: Union[str, None] = "p5a1s0s0e0t1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def _index_names(bind, table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind, "asset_shots"):
        return
    op.create_table(
        "asset_shots",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("asset_id", sa.Integer(), nullable=False),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("end_ms", sa.Integer(), nullable=False),
        sa.Column("source_duration_ms", sa.Integer(), nullable=False),
        sa.Column("variant_ids", sa.JSON(), nullable=False),
        sa.Column("tags", sa.JSON(), nullable=False),
        sa.Column("quality", sa.JSON(), nullable=True),
        sa.Column("transcript_refs", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("boundary_producer", sa.String(64), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="CASCADE"),
        # 「时间包含于原文件」的结构化表达（见文件头第 3 条）
        sa.CheckConstraint("start_ms >= 0", name="ck_asset_shots_start_nonneg"),
        sa.CheckConstraint("end_ms > start_ms", name="ck_asset_shots_end_after_start"),
        sa.CheckConstraint("end_ms <= source_duration_ms",
                           name="ck_asset_shots_within_source"),
        sa.CheckConstraint("source_duration_ms > 0",
                           name="ck_asset_shots_source_positive"),
    )
    op.create_index("ix_asset_shots_asset_id", "asset_shots", ["asset_id"])
    op.create_index("ix_asset_shots_status", "asset_shots", ["status"])


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_table(bind, "asset_shots"):
        return
    indexes = _index_names(bind, "asset_shots")
    for name in ("ix_asset_shots_status", "ix_asset_shots_asset_id"):
        if name in indexes:
            op.drop_index(name, table_name="asset_shots")
    op.drop_table("asset_shots")
