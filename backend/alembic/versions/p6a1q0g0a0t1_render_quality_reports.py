"""P6 成片质量门控：``video_outs`` 扩展 ``quality_report`` / ``review_report``

Revision ID: p6a1q0g0a0t1
Revises: p5a1s0s0e0t4
Create Date: 2026-10-03

本条迁移对应 **主 PRD §10 C-03（成片质检与发布）** 与 **契约 §3 / §11**：

    主 PRD §10 C-03：「自动必检：可完整解码、存在目标音视频流、实际时长与计划差
    ≤max(100ms, 2帧)、字幕不越界、无必需段丢失、商品身份无冲突、所有事实版本仍有效。
    异常导致 QUALITY_FAILED，不自动标记可发布。人工复核：……初期每条必审；
    保存勾选项和修改原因。」

契约 §3 的目标实体是 ``render_versions(id, plan_id, file_hash, path,
actual_duration_ms, technical_report, review_report, status)``。

⚠️ **为什么这次不建 ``render_versions``，而是给 ``video_outs`` 加两列**

契约 §3 表尾原文：

    「现有 assets/templates/**video_outs**/metrics/analyses/knowledges 保留。
      新增表或**扩展列**映射上述概念，**实施者需在迁移报告中逐项说明映射**。」

所以"扩展列映射概念"是契约**明写允许**的做法。选择它的理由：

1. **``render_versions.plan_id`` 指向的 ``edit_plans`` 还不存在**（P6.1 才落）。
   现在建 ``render_versions`` 只能让 ``plan_id`` 悬空或加一个契约里没有的
   "可空免计划"语义 —— 那是**把故障写进规格**。
2. **当前唯一的真实渲染路径是 ``editing.compose()``**，它写的是 ``video_outs``
   （主 PRD §3「成片 | 保留 FFmpeg直出…」）。质检要**真的接在产线上**，
   就得先落在产线实际写的那张表上，否则又是一颗"建好了没人调用"的死代码
   （本项目已因此踩过三次：``check_variant_scope``、``assert_shot_ready_for_production``）。
3. 两列都是 **nullable 纯新增**：不动任何既有列、不回填、旧行零影响，
   旧成片（含 ``LEGACY_UNBOUND``）照常可看可下载。

逐项映射（契约要求的"说明映射"）
--------------------------------

| 契约 ``render_versions`` 字段 | 本次落点 |
|---|---|
| ``file_hash`` | 不新增列 —— 报告内 ``technical.file_hash``（发布绑定用的最终文件哈希；成片库里已有 ``file_path``） |
| ``actual_duration_ms`` | 不新增列 —— 报告内 ``technical.media.duration_ms``（ffprobe 实测） |
| ``technical_report`` | **``video_outs.quality_report``**（机械必检，JSON） |
| ``review_report`` | **``video_outs.review_report``**（人工复核勾选+决定+原因+复核人，JSON） |
| ``status`` | 不新增 —— 沿用 ``video_outs.status``；质检结果**不自动**改它（"不自动标记可发布"） |
| ``plan_id`` | 暂缺 —— P6.1 落 ``edit_plans`` 时一并建立；届时两列整体迁入 ``render_versions`` |

三条安全决定
------------

1. **纯新增两列、可空** —— 无回填、无 ``ALTER`` 既有列、无数据搬迁。
2. **两列分开、不合成一列** —— 主 PRD 原文「机械通过独立于人工内容审核」；
   合成一列则事后无法证明"人工那层到底做没做"。
3. **不加索引** —— 这两列只按行读取，没有按内容检索的场景，加索引只是负担。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p6a1q0g0a0t1"
down_revision: Union[str, None] = "p5a1s0s0e0t4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NEW_COLUMNS = ("quality_report", "review_report")


def _existing_columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("video_outs"):
        return
    have = _existing_columns(bind, "video_outs")
    for col in _NEW_COLUMNS:
        if col in have:
            continue
        op.add_column("video_outs", sa.Column(col, sa.JSON(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("video_outs"):
        return
    have = _existing_columns(bind, "video_outs")
    for col in reversed(_NEW_COLUMNS):
        if col in have:
            op.drop_column("video_outs", col)
