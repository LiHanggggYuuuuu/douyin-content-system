"""P3 候选发现：discovery_channels / discovery_capability_health /
discovery_rounds / discovery_candidates / discovery_occurrences /
discovery_feedback / discovery_preference_proposals

Revision ID: p3a1d0i0s0c1
Revises: p2a2p0r0d0c1
Create Date: 2026-09-28

契约 §3 / §5，主 PRD §6 D-01～D-04，实施手册 §7 P3。纯新增表，不触及既有数据。

五条决定表结构的关键规则（与 models.py 中同段注释一致）
-----------------------------------------------------
1. **平台内去重、跨平台不合并**：``discovery_candidates`` 的 UniqueConstraint 是
   ``(platform, platform_video_id)``。注意含 NULL 的行在 SQL 里**不参与**唯一性
   判定 —— 这正好是我们想要的：无法标识的候选（``platform_video_id IS NULL``）
   可以有多行，但每行都 ``quarantined=1`` 且保留可见，由人工处理。
2. **重复发现增加来源记录与指标快照，不增加独立样本数**（D-04）：
   ``discovery_occurrences`` 追加式记录；样本数统计用候选行数。
3. **未知不是 0**（契约 §5）：指标列全部可空且**无 server_default**。
   写 ``server_default="0"`` 会让"没取到"在库层就被改写成"确实是 0"，
   而且事后无法区分 —— 这类错误一旦落库就无法回滚。
4. **无法标识不丢弃**：``quarantined`` + ``quarantine_reason``。
5. **反馈理由必填**：``discovery_feedback.reason`` 为 NOT NULL（无默认值）。

外键一律带 ``ON DELETE CASCADE``：反馈与命中记录脱离候选没有意义；
而候选本身**不**因轮次删除而删除（候选池跨轮次复用）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p3a1d0i0s0c1"
down_revision: Union[str, None] = "p2a2p0r0d0c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    bind = op.get_bind()

    # ------------------------------------------------------------ 来源通道
    if not _has_table(bind, "discovery_channels"):
        op.create_table(
            "discovery_channels",
            sa.Column("id", sa.String(36), primary_key=True),
            # SEARCH / AUTHOR / MANUAL_IMPORT
            sa.Column("kind", sa.String(24), nullable=False),
            sa.Column("provider", sa.String(32), nullable=False),
            # 只给人看，判定不走这一列
            sa.Column("display_name", sa.String(128), nullable=True),
            # 有效账号 ID / 链接：二者有一即算"已配置"
            sa.Column("account_id", sa.String(256), nullable=True),
            sa.Column("url", sa.String(512), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False,
                      server_default=sa.true()),
            sa.Column("note", sa.String(512), nullable=True),
            sa.Column("last_status", sa.String(32), nullable=True),
            sa.Column("failure_reason", sa.String(512), nullable=True),
            sa.Column("last_checked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_discovery_channels_kind", "discovery_channels", ["kind"])

    # ------------------------------------------------------------ 能力健康
    if not _has_table(bind, "discovery_capability_health"):
        op.create_table(
            "discovery_capability_health",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("provider", sa.String(32), nullable=False),
            sa.Column("provider_version", sa.String(32), nullable=True),
            sa.Column("capability", sa.String(32), nullable=False),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("configured", sa.Boolean(), nullable=False,
                      server_default=sa.true()),
            sa.Column("usable", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
            sa.Column("verify_query", sa.String(256), nullable=True),
            sa.Column("returned_fields", sa.JSON(), nullable=False),
            sa.Column("failure_reason", sa.String(512), nullable=True),
            sa.Column("blocked_by", sa.String(64), nullable=True),
            # 夹具证据必须可识别：判定"自动发现可用"时要排除它
            sa.Column("is_fixture", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
            sa.Column("round_id", sa.String(36), nullable=True),
            sa.Column("verified_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_dch_provider_capability", "discovery_capability_health",
                        ["provider", "capability", "verified_at"])
        op.create_index("ix_dch_is_fixture", "discovery_capability_health",
                        ["is_fixture"])

    # ------------------------------------------------------------ 轮次
    if not _has_table(bind, "discovery_rounds"):
        op.create_table(
            "discovery_rounds",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("mode", sa.String(16), nullable=False,
                      server_default="FULL"),
            sa.Column("status", sa.String(24), nullable=False,
                      server_default="RUNNING"),
            sa.Column("provider", sa.String(32), nullable=True),
            sa.Column("provider_version", sa.String(32), nullable=True),
            sa.Column("is_fixture", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
            sa.Column("queries", sa.JSON(), nullable=False),
            sa.Column("budget", sa.JSON(), nullable=True),
            sa.Column("degrade", sa.JSON(), nullable=True),
            sa.Column("stop_reason", sa.String(32), nullable=True),
            sa.Column("discovered_count", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("independent_sample_count", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("occurrence_count", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("quarantined_count", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("degrade_reason", sa.String(1024), nullable=True),
            sa.Column("research_task_id", sa.String(36), nullable=True),
            sa.Column("job_id", sa.String(36), nullable=True),
            sa.Column("note", sa.String(1024), nullable=True),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_discovery_rounds_status", "discovery_rounds",
                        ["status", "started_at"])
        op.create_index("ix_discovery_rounds_is_fixture", "discovery_rounds",
                        ["is_fixture"])

    # ------------------------------------------------------------ 候选池
    if not _has_table(bind, "discovery_candidates"):
        op.create_table(
            "discovery_candidates",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("platform", sa.String(16), nullable=False),
            sa.Column("platform_video_id", sa.String(64), nullable=True),
            # 平台 ID 取不到时的本地指纹（不是平台 ID，故不塞进上面那列）
            sa.Column("local_fingerprint", sa.String(32), nullable=True),
            sa.Column("source_url", sa.String(512), nullable=True),
            sa.Column("author_id", sa.String(256), nullable=True),
            sa.Column("author_name", sa.String(128), nullable=True),
            sa.Column("title", sa.String(1024), nullable=True),
            sa.Column("published_at", sa.DateTime(), nullable=True),
            # 指标：可空且无默认值 —— 未知不是 0（契约 §5）
            sa.Column("like_count", sa.Integer(), nullable=True),
            sa.Column("comment_count", sa.Integer(), nullable=True),
            sa.Column("collect_count", sa.Integer(), nullable=True),
            sa.Column("share_count", sa.Integer(), nullable=True),
            sa.Column("play_count", sa.Integer(), nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=True),
            sa.Column("matched_by", sa.JSON(), nullable=False),
            sa.Column("coverage", sa.JSON(), nullable=True),
            sa.Column("adaptation", sa.JSON(), nullable=True),
            sa.Column("performance", sa.JSON(), nullable=True),
            sa.Column("explainability", sa.JSON(), nullable=True),
            sa.Column("tier", sa.String(32), nullable=True),
            sa.Column("status", sa.String(32), nullable=False,
                      server_default="NEW"),
            # 恒为真：每行 = 一个独立样本
            sa.Column("independent_sample", sa.Boolean(), nullable=False,
                      server_default=sa.true()),
            sa.Column("occurrence_count", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("manual_added", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
            sa.Column("manual_reason", sa.String(512), nullable=True),
            sa.Column("quarantined", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
            sa.Column("quarantine_reason", sa.String(64), nullable=True),
            sa.Column("deep_dive_bucket", sa.String(16), nullable=True),
            sa.Column("first_round_id", sa.String(36), nullable=True),
            sa.Column("first_seen_at", sa.DateTime(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("platform", "platform_video_id",
                                name="uq_discovery_candidate_identity"),
            # NULL 不参与唯一性判定 ⇒ 可标识的行（fingerprint 恒为 NULL）
            # 不受影响；而"取不到 ID 的残缺条目"不会每轮各插一行
            sa.UniqueConstraint("platform", "local_fingerprint",
                                name="uq_discovery_candidate_local_fingerprint"),
        )
        op.create_index("ix_discovery_candidates_author", "discovery_candidates",
                        ["author_id"])
        op.create_index("ix_discovery_candidates_status", "discovery_candidates",
                        ["status"])
        op.create_index("ix_discovery_candidates_quarantined",
                        "discovery_candidates", ["quarantined"])
        op.create_index("ix_discovery_candidates_round", "discovery_candidates",
                        ["first_round_id"])
        op.create_index("ix_discovery_candidates_tier", "discovery_candidates",
                        ["tier"])

    # ------------------------------------------------------------ 命中记录
    if not _has_table(bind, "discovery_occurrences"):
        op.create_table(
            "discovery_occurrences",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("candidate_id", sa.String(36), nullable=False),
            sa.Column("round_id", sa.String(36), nullable=True),
            sa.Column("channel", sa.String(24), nullable=False),
            sa.Column("query_text", sa.String(255), nullable=True),
            sa.Column("author_ref", sa.String(256), nullable=True),
            sa.Column("matched_by", sa.JSON(), nullable=False),
            sa.Column("metrics", sa.JSON(), nullable=True),
            sa.Column("raw_artifact_id", sa.String(64), nullable=True),
            sa.Column("is_fixture", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
            sa.Column("captured_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["candidate_id"], ["discovery_candidates.id"],
                                    ondelete="CASCADE"),
        )
        op.create_index("ix_discovery_occurrences_candidate",
                        "discovery_occurrences", ["candidate_id"])
        op.create_index("ix_discovery_occurrences_captured",
                        "discovery_occurrences", ["captured_at"])

    # ------------------------------------------------------------ 反馈
    if not _has_table(bind, "discovery_feedback"):
        op.create_table(
            "discovery_feedback",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("candidate_id", sa.String(36), nullable=False),
            sa.Column("kind", sa.String(32), nullable=False),
            sa.Column("person", sa.String(64), nullable=False),
            # 理由必填：没有理由的拒绝无法复盘（D-04）
            sa.Column("reason", sa.String(1024), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["candidate_id"], ["discovery_candidates.id"],
                                    ondelete="CASCADE"),
        )
        op.create_index("ix_discovery_feedback_candidate", "discovery_feedback",
                        ["candidate_id"])
        op.create_index("ix_discovery_feedback_kind", "discovery_feedback",
                        ["kind", "created_at"])

    # ------------------------------------------------------------ 偏好候选
    if not _has_table(bind, "discovery_preference_proposals"):
        op.create_table(
            "discovery_preference_proposals",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("kind", sa.String(24), nullable=False),
            sa.Column("proposal", sa.JSON(), nullable=False),
            sa.Column("evidence", sa.JSON(), nullable=True),
            sa.Column("status", sa.String(24), nullable=False,
                      server_default="PENDING"),
            sa.Column("reviewed_by", sa.String(64), nullable=True),
            sa.Column("review_reason", sa.String(1024), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_dpp_status", "discovery_preference_proposals",
                        ["status"])


def downgrade() -> None:
    """按依赖倒序删除。仅删本 revision 新建的表。"""
    bind = op.get_bind()
    for name in ("discovery_preference_proposals", "discovery_feedback",
                 "discovery_occurrences", "discovery_candidates",
                 "discovery_rounds", "discovery_capability_health",
                 "discovery_channels"):
        if _has_table(bind, name):
            op.drop_table(name)
