"""P6.3 渲染编排：``video_outs`` 扩展 ``render_command``（编码命令摘要）

Revision ID: p6a1r0e0n0d1
Revises: p6a1e0d0i0t1
Create Date: 2026-10-04

本条迁移对应 **T23（时间轴、字幕与节拍）** 与 **实施手册 §10 P6.2**：

    实施手册 §10 P6.2 原文（节选）：

        使用**参数数组**调用进程，验证中文、空格及特殊字符路径；**保存编码命令摘要**。

⇒ "保存编码命令摘要"需要一个落点。契约 §3 的 ``render_versions`` 表尚未建
（P5 批次 7 的迁移头里已论证过这一点，本批同样不动它），所以按契约 §3 那句
「新增表或扩展列映射上述概念，实施者需在迁移报告中逐项说明映射」，
落在 ``video_outs.render_command``（JSON）。

逐项映射
--------

| 契约 §3 ``render_versions`` 字段 | 本次落点 |
|---|---|
| ``plan_id`` | ``video_outs.plan_id``（P6.1 已加） |
| ``file_hash`` / ``actual_duration_ms`` / ``technical_report`` / ``review_report`` / ``status`` | 维持 P5 批次 7 的扩展列映射 |
| —（实现新增，无契约对应）| **``video_outs.render_command``**：本次渲染实际用的 FFmpeg 步骤（**参数数组**的逐条摘要 + 返回码 + ``plan_hash``）。它不是契约字段，是**证据列**：回答"这份成片到底是**哪一份计划**、用**哪几条命令**渲染出来的"。 |

内容形状（由 ``render_plan.render`` 写入）::

    {"plan_hash": "<sha256>", "mode": "ffmpeg",
     "steps": [{"step": "normalize_0", "summary": "'ffmpeg' -y -i ..."}, ...],
     "returncodes": [{"step": "normalize_0", "returncode": 0}, ...],
     "ffmpeg": "<ffmpeg 可执行文件路径>"}

三条安全决定
------------

1. **纯新增、可空、无回填**：老成片当时**没有**渲染命令这个事实，留 NULL 是**正确的
   历史事实**，不拿"现在跑一遍的命令"回填（那会为旧数据编造当时不存在的观测）。
2. **JSON 而非 TEXT**：摘要本身是结构化的（分步骤 + 返回码），存 JSON 才能被下游
   程序读；压成一段文本就只能给人看。
3. **不加索引**：这一列只按行 id 读，从不按它检索。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p6a1r0e0n0d1"
down_revision: Union[str, None] = "p6a1e0d0i0t1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("video_outs"):
        return
    cols = {c["name"] for c in insp.get_columns("video_outs")}
    if "render_command" not in cols:
        op.add_column("video_outs", sa.Column("render_command", sa.JSON(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("video_outs"):
        return
    cols = {c["name"] for c in insp.get_columns("video_outs")}
    if "render_command" in cols:
        op.drop_column("video_outs", "render_command")
