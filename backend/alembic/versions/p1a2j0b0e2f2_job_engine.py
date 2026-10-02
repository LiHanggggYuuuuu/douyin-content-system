"""P1 作业引擎：jobs / job_stages / job_artifacts

Revision ID: p1a2j0b0e2f2
Revises: p1a1f0c0d1e1
Create Date: 2026-09-16

契约 §10 Job 与阶段执行合同。纯新增表，显式建表便于审计；
不用 metadata 批量建表，避免以后新增无关表被动进入本 revision。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p1a2j0b0e2f2"
down_revision: Union[str, None] = "p1a1f0c0d1e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    bind = op.get_bind()

    if not _has_table(bind, "jobs"):
        op.create_table(
            "jobs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("type", sa.String(64), nullable=False),
            sa.Column("input_payload", sa.JSON(), nullable=True),
            sa.Column("input_hash", sa.String(64), nullable=False, server_default=""),
            sa.Column("idempotency_key", sa.String(128), nullable=True),
            sa.Column("retry_of", sa.String(36), nullable=True),
            sa.Column("status", sa.String(24), nullable=False, server_default="QUEUED"),
            sa.Column("active_stage", sa.String(64), nullable=True),
            sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("error_code", sa.String(64), nullable=True),
            sa.Column("error_message", sa.String(512), nullable=True),
            sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("owner_token", sa.String(36), nullable=True),
            sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
            sa.Column("heartbeat_at", sa.DateTime(), nullable=True),
            sa.Column("next_run_at", sa.DateTime(), nullable=True),
            sa.Column("payload_summary", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("type", "idempotency_key", name="uq_jobs_type_idempotency_key"),
        )
        op.create_index("ix_jobs_type", "jobs", ["type"])
        op.create_index("ix_jobs_status", "jobs", ["status"])
        op.create_index("ix_jobs_owner_token", "jobs", ["owner_token"])
        op.create_index("ix_jobs_lease_expires_at", "jobs", ["lease_expires_at"])
        op.create_index("ix_jobs_next_run_at", "jobs", ["next_run_at"])
        op.create_index("ix_jobs_input_hash", "jobs", ["input_hash"])
        op.create_index("ix_jobs_created_at", "jobs", ["created_at"])

    if not _has_table(bind, "job_stages"):
        op.create_table(
            "job_stages",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("job_id", sa.String(36),
                      sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
            sa.Column("stage_name", sa.String(64), nullable=False),
            sa.Column("input_hash", sa.String(64), nullable=False, server_default=""),
            sa.Column("status", sa.String(24), nullable=False, server_default="PENDING"),
            sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("artifact_manifest", sa.JSON(), nullable=True),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("error", sa.String(512), nullable=True),
            sa.UniqueConstraint("job_id", "stage_name", "input_hash",
                                name="uq_job_stages_job_stage_input"),
        )
        op.create_index("ix_job_stages_job_id", "job_stages", ["job_id"])

    if not _has_table(bind, "job_artifacts"):
        op.create_table(
            "job_artifacts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("job_id", sa.String(36),
                      sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
            sa.Column("stage_name", sa.String(64), nullable=False),
            sa.Column("temp_path", sa.String(1024), nullable=True),
            sa.Column("path_relative_to_data_root", sa.String(1024), nullable=False),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("media_type", sa.String(64), nullable=False, server_default=""),
            sa.Column("producer_version", sa.String(64), nullable=False, server_default=""),
            sa.Column("commit_state", sa.String(24), nullable=False, server_default="PENDING"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("committed_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_job_artifacts_job_id", "job_artifacts", ["job_id"])
        op.create_index("ix_job_artifacts_sha256", "job_artifacts", ["sha256"])
        op.create_index("ix_job_artifacts_commit_state", "job_artifacts", ["commit_state"])
        op.create_index("ix_job_artifacts_job_stage", "job_artifacts",
                        ["job_id", "stage_name"])


def downgrade() -> None:
    """纯新增表：按依赖倒序删除，不触及既有业务数据。"""
    bind = op.get_bind()
    for name in ("job_artifacts", "job_stages", "jobs"):
        if _has_table(bind, name):
            op.drop_table(name)
