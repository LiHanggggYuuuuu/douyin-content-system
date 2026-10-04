"""P6.1 统一剪辑计划：新建 ``edit_plans`` + ``video_outs`` 扩展 ``plan_id``

Revision ID: p6a1e0d0i0t1
Revises: p6a1q0g0a0t1
Create Date: 2026-10-04

本条迁移对应 **主 PRD §10（剪辑与最终文件）** 与 **契约 §3 / §7 / §11**：

    契约 §3 原文：

        | edit_plans | id,brief_id,version,input_hash,seed,segments,
          quality_constraints,status | **严格引用asset_shot及区间** |

    契约 §7 原文（EditPlan 文档形状）：

        {"brief_version_id", "template_version_id", "fact_version_ids", "seed",
         "segments":[{section_id,shot_id,asset_id,source_in_ms,source_out_ms,
                      timeline_in_ms,variant_ids,audio_mode,claim_ids,
                      match_reasons,required}],
         "bgm","subtitles","render","status","missing_sections"}

⚠️ **为什么这次真的建表，而 P5 批次 7 只加了扩展列**

P5 批次 7 的迁移 ``p6a1q0g0a0t1`` 文件头里写得很清楚：当时不加 ``render_versions`` /
``plan_id``，理由是「``render_versions.plan_id`` 指向的 ``edit_plans`` **还不存在** ——
现在建只能让 ``plan_id`` 悬空」。**本批把那张表建起来，这个理由随之消失**，
所以同一批把 ``video_outs.plan_id`` 一起补上，把当时如实标缺的那一格填掉。

逐项映射（契约要求的"说明映射"）
--------------------------------

| 契约 ``edit_plans`` 字段 | 本次落点 |
|---|---|
| ``id`` | 同名列（``String(36)``） |
| ``brief_id`` | 同名列（``String(36)``，带索引；**不建外键**，见下表后说明） |
| ``version`` | 同名列（同一任务书的第几版计划，``CHECK > 0``） |
| ``input_hash`` | 同名列（镜头池指纹，``planning.compute_input_version``） |
| ``seed`` | 同名列 |
| ``segments`` | 同名列（JSON；每项**严格引用 ``asset_shot`` 的 id 与区间**） |
| ``quality_constraints`` | 同名列（JSON：``required_sections`` / ``missing_sections`` / ``render`` / ``bgm``） |
| ``status`` | 同名列（``NEEDS_INPUT`` / ``NEEDS_REVIEW`` / ``SUPERSEDED``） |
| —（新增列）| ``brief_version``：钉住"照着任务书哪一版排的"，参与幂等键 |
| —（新增列）| ``source_refs``：冻结 ``template_version_id`` / ``fact_version_ids``（T35 的 ``STALE_INPUT`` 判据要用） |
| —（新增列）| ``created_by`` / ``created_at`` / ``updated_at``：审计 |

| 契约 ``render_versions`` 字段 | 本次落点 |
|---|---|
| ``plan_id`` | **``video_outs.plan_id``**（可空、带索引）—— P5 批次 7 如实标缺的那一格 |
| 其余（``file_hash`` / ``actual_duration_ms`` / ``technical_report`` / ``review_report`` / ``status``） | 维持 P5 批次 7 的扩展列映射，本批不动 |

三条安全决定
------------

1. **纯新增**：新建一张表 + 给 ``video_outs`` 加**一个可空列**；**无回填、无改既有列、无搬迁**。
   ``plan_id`` 留 NULL 是**正确的历史事实**（旧成片当时确实没有计划），不编造。
2. **幂等键落成唯一约束**（``brief_id, brief_version, input_hash, seed``）：同一输入重复
   ``POST /edit-plans`` 必须命中同一行 —— 否则"重放一次请求就多一版计划"，
   而"计划版本"是下游 ``render_versions`` 与发布绑定的锚点。
3. **``status`` 加 ``CHECK``**：取值集合写进数据库，不只写在服务层 ``if`` 里 ——
   服务层的 ``if`` 只有一条路径守得住。

⚠️ **不建外键**（``brief_id`` 用字符串）：与 ``content_briefs`` / ``asset_shots`` /
``asset_products`` 一致 —— 计划是**一次性输入的快照**，不应因上游删除而级联消失。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p6a1e0d0i0t1"
down_revision: Union[str, None] = "p6a1q0g0a0t1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PLAN_STATUSES = ("NEEDS_INPUT", "NEEDS_REVIEW", "SUPERSEDED")


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("edit_plans"):
        op.create_table(
            "edit_plans",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("brief_id", sa.String(36), nullable=False),
            sa.Column("brief_version", sa.Integer(), nullable=False,
                      server_default="1"),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("input_hash", sa.String(64), nullable=False),
            sa.Column("seed", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("segments", sa.JSON(), nullable=True),
            sa.Column("quality_constraints", sa.JSON(), nullable=True),
            sa.Column("status", sa.String(24), nullable=False,
                      server_default="NEEDS_REVIEW"),
            sa.Column("source_refs", sa.JSON(), nullable=True),
            sa.Column("created_by", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("brief_id", "brief_version", "input_hash", "seed",
                                name="uq_edit_plans_input"),
            sa.CheckConstraint("version > 0", name="ck_edit_plans_version_positive"),
            sa.CheckConstraint(
                "status IN ('" + "','".join(_PLAN_STATUSES) + "')",
                name="ck_edit_plans_status"),
        )
        op.create_index("ix_edit_plans_brief_id", "edit_plans", ["brief_id"])
        op.create_index("ix_edit_plans_input_hash", "edit_plans", ["input_hash"])
        op.create_index("ix_edit_plans_status", "edit_plans", ["status"])

    if insp.has_table("video_outs"):
        cols = {c["name"] for c in insp.get_columns("video_outs")}
        if "plan_id" not in cols:
            op.add_column("video_outs",
                          sa.Column("plan_id", sa.String(36), nullable=True))
        idx = {i["name"] for i in sa.inspect(bind).get_indexes("video_outs")}
        if "ix_video_outs_plan_id" not in idx:
            op.create_index("ix_video_outs_plan_id", "video_outs", ["plan_id"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("video_outs"):
        cols = {c["name"] for c in insp.get_columns("video_outs")}
        if "plan_id" in cols:
            op.drop_column("video_outs", "plan_id")
    if insp.has_table("edit_plans"):
        op.drop_table("edit_plans")
