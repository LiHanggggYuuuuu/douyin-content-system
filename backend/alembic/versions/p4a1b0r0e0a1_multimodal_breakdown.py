"""P4 多模态拆解：reference_videos / evidence_items / breakdown_versions /
template_families / template_versions

Revision ID: p4a1b0r0e0a1
Revises: p3a1d0i0s0c1
Create Date: 2026-10-02

契约 §3 / §6，主 PRD §6 E-01～E-02，实施手册 §8 P4。**纯新增表，不触及既有数据。**

七条决定表结构的关键规则（与 models.py 中同段注释一致）
-----------------------------------------------------
1. **拆解版本不可变**：``breakdown_versions`` 只追加。人工改一处口播识别后，
   "当时看到的是什么"必须还能翻出来 —— 覆盖旧行等于剪断追溯链。
2. **同输入幂等**：``unique(reference_id, input_hash)``。输入含媒体哈希 **与
   ``input_version``**：人工修订必须抬 ``input_version``，否则
   "同输入只有一份拆解"与"修订产生新版本"会互相打架。
3. **每个判断都能回到证据**：``evidence_items`` 是证据最小单位，
   segment 的 ``evidence_ids`` 指向它；**空证据只能作 hypothesis，不计共性**。
4. **音轨存在不等于有人声**（契约 §6）：``transcript_status`` 把
   ``NO_SPEECH``（成功）与 ``FAILED``（失败）分开。压成一个"失败"，
   无声片的正常结果就会被误报成故障。
5. **模板名不是唯一键**：``template_families`` 的内容唯一性由
   ``(category, mechanism, presentation)`` 承担，``name`` 可改。
6. **门槛未满只能出观察/试用**：``template_versions.status`` 由门槛判定写入；
   不足 10 条独立视频 / 3 作者 / 单作者 >40% 时**不得**写 ``CANDIDATE``。
7. **旧 ``templates`` 表保留不迁**（契约 §3）：P4 的模板是"分组 + 版本 + 门槛"
   的新口径，与旧表不是同一个概念。

外键一律 ``ON DELETE CASCADE``：证据/拆解/模板版本脱离其宿主没有意义。
但 ``reference_videos`` 本身**不**因其它表删除而删除（是输入，跨阶段复用）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p4a1b0r0e0a1"
down_revision: Union[str, None] = "p3a1d0i0s0c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    bind = op.get_bind()

    # ------------------------------------------------------------ 参考视频
    if not _has_table(bind, "reference_videos"):
        op.create_table(
            "reference_videos",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("platform", sa.String(32), nullable=False),
            sa.Column("platform_video_id", sa.String(128), nullable=False),
            sa.Column("title", sa.String(512), nullable=True),
            sa.Column("author_id", sa.String(128), nullable=True),
            sa.Column("published_at", sa.DateTime(), nullable=True),
            sa.Column("media_artifact_id", sa.String(36), nullable=True),
            # 只由服务端写入；API 不接受任意本机路径（契约 §11）
            sa.Column("media_path", sa.String(1024), nullable=True),
            sa.Column("media_sha256", sa.String(64), nullable=True),
            sa.Column("probe", sa.JSON(), nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=True),
            # 契约 §3/§11：参考视频恒 reference，永不进生产素材池
            sa.Column("rights_scope", sa.String(24), nullable=False,
                      server_default="reference"),
            # 合成夹具标记。判定"这条能不能进共性统计"时要能筛。
            sa.Column("is_synthetic", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
            sa.Column("note", sa.String(1024), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            # 契约 §3：unique(platform, platform_video_id) —— 平台内唯一，跨平台不合并
            sa.UniqueConstraint("platform", "platform_video_id",
                                name="uq_reference_videos_platform_video"),
        )
        op.create_index("ix_reference_videos_platform", "reference_videos", ["platform"])
        op.create_index("ix_reference_videos_author_id", "reference_videos", ["author_id"])
        op.create_index("ix_reference_videos_media_sha256", "reference_videos",
                        ["media_sha256"])
        op.create_index("ix_reference_videos_is_synthetic", "reference_videos",
                        ["is_synthetic"])

    # ------------------------------------------------------------ 证据最小单位
    if not _has_table(bind, "evidence_items"):
        op.create_table(
            "evidence_items",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("reference_id", sa.String(36), nullable=False),
            # SPOKEN / ONSCREEN_TEXT / VISUAL / PRODUCT / TRANSITION / SCENE / METADATA
            sa.Column("kind", sa.String(24), nullable=False),
            sa.Column("start_ms", sa.Integer(), nullable=False),
            sa.Column("end_ms", sa.Integer(), nullable=False),
            # 契约 §3："必须引用存在媒体/文本产物"（写库前校验非空）
            sa.Column("artifact_id", sa.String(256), nullable=False),
            sa.Column("text", sa.Text(), nullable=True),
            sa.Column("producer_version", sa.String(128), nullable=True),
            # AUTO / HUMAN_CONFIRMED / HUMAN_CORRECTED / REJECTED
            sa.Column("review_state", sa.String(24), nullable=False,
                      server_default="AUTO"),
            # 人工修正前的原值（只增不删）
            sa.Column("corrected_from", sa.Text(), nullable=True),
            sa.Column("corrected_by", sa.String(64), nullable=True),
            sa.Column("corrected_at", sa.DateTime(), nullable=True),
            sa.Column("note", sa.String(512), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["reference_id"], ["reference_videos.id"],
                                    ondelete="CASCADE"),
        )
        op.create_index("ix_evidence_items_reference_id", "evidence_items",
                        ["reference_id"])
        op.create_index("ix_evidence_items_review_state", "evidence_items",
                        ["review_state"])
        op.create_index("ix_evidence_items_ref_kind", "evidence_items",
                        ["reference_id", "kind"])
        op.create_index("ix_evidence_items_ref_start", "evidence_items",
                        ["reference_id", "start_ms"])

    # ------------------------------------------------------------ 拆解版本
    if not _has_table(bind, "breakdown_versions"):
        op.create_table(
            "breakdown_versions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("reference_id", sa.String(36), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("input_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("input_hash", sa.String(64), nullable=False),
            sa.Column("model_version", sa.String(128), nullable=True),
            sa.Column("prompt_version", sa.String(128), nullable=True),
            # RUNNING / DONE / FAILED / PARTIAL
            sa.Column("status", sa.String(24), nullable=False, server_default="DONE"),
            sa.Column("duration_ms", sa.Integer(), nullable=True),
            # NO_SPEECH 是成功、FAILED 才是失败（契约 §6）
            sa.Column("transcript_status", sa.String(24), nullable=False,
                      server_default="SKIPPED"),
            sa.Column("transcript_error", sa.String(512), nullable=True),
            sa.Column("vision_status", sa.String(24), nullable=False,
                      server_default="SKIPPED"),
            sa.Column("vision_error", sa.String(512), nullable=True),
            sa.Column("segments", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("unresolved", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("evidence_ids", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("producer_versions", sa.JSON(), nullable=True),
            # 人工修订链：指向被修订的那一版（旧版不删）
            sa.Column("revision_of", sa.String(36), nullable=True),
            sa.Column("revision_reason", sa.String(512), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["reference_id"], ["reference_videos.id"],
                                    ondelete="CASCADE"),
            # 契约 §3：unique(reference_id, input_hash)
            sa.UniqueConstraint("reference_id", "input_hash",
                                name="uq_breakdown_versions_ref_input"),
        )
        op.create_index("ix_breakdown_versions_reference_id", "breakdown_versions",
                        ["reference_id"])
        op.create_index("ix_breakdown_versions_status", "breakdown_versions", ["status"])
        op.create_index("ix_breakdown_versions_ref_version", "breakdown_versions",
                        ["reference_id", "version"])

    # ------------------------------------------------------------ 模板族
    if not _has_table(bind, "template_families"):
        op.create_table(
            "template_families",
            sa.Column("id", sa.String(36), primary_key=True),
            # 名称可改，**不作唯一内容键**（契约 §3）
            sa.Column("name", sa.String(256), nullable=False),
            sa.Column("category", sa.String(128), nullable=False),
            sa.Column("mechanism", sa.String(128), nullable=False),
            sa.Column("presentation", sa.String(128), nullable=False),
            sa.Column("note", sa.String(1024), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("category", "mechanism", "presentation",
                                name="uq_template_families_group"),
        )

    # ------------------------------------------------------------ 模板版本
    if not _has_table(bind, "template_versions"):
        op.create_table(
            "template_versions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("family_id", sa.String(36), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("group_key", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("sample_ids", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("breakdown_ids", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("sample_hash", sa.String(64), nullable=False),
            sa.Column("rule_version", sa.String(64), nullable=True),
            sa.Column("evidence_summary", sa.JSON(), nullable=True),
            sa.Column("feature_support", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("limitations", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("body", sa.JSON(), nullable=True),
            # 由门槛判定写入，调用方不得自选
            sa.Column("status", sa.String(24), nullable=False,
                      server_default="OBSERVATION"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["family_id"], ["template_families.id"],
                                    ondelete="CASCADE"),
            sa.UniqueConstraint("family_id", "version",
                                name="uq_template_versions_family_version"),
            # 同组同输入 hash 幂等
            sa.UniqueConstraint("family_id", "sample_hash",
                                name="uq_template_versions_sample_hash"),
        )
        op.create_index("ix_template_versions_family_id", "template_versions",
                        ["family_id"])
        op.create_index("ix_template_versions_status", "template_versions", ["status"])


def downgrade() -> None:
    # 只允许按依赖倒序整表回退；P4 的表是纯新增，不做列级回退。
    for name in ("template_versions", "template_families", "breakdown_versions",
                 "evidence_items", "reference_videos"):
        if _has_table(op.get_bind(), name):
            op.drop_table(name)
