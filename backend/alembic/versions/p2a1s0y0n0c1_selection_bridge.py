"""P2 只读选品桥：sync_runs / snapshots / items / source_product_links / sync_state

Revision ID: p2a1s0y0n0c1
Revises: p1a2j0b0e2f2
Create Date: 2026-09-17

契约 §2 所有权与同步 + §3 核心数据实体。

设计要点
--------
1. 纯新增表，不触及既有业务数据。
2. ``selection_snapshots`` 与 ``selection_items`` **不可变**：主键为随机 id，
   写入后不再 UPDATE，只用新快照表达变化。这样"最新成功指针"才是可回溯的。
3. "最新成功指针"放在 ``selection_sync_state`` 单行表里。契约要求
   "切换最新成功指针" 必须是原子的一步；单独一张表比在 runs 里按时间排序更明确，
   也让"失败 run 不得推进指针"成为可断言的约束。
4. ``source_product_links.present`` 只在**完整成功**的快照里才允许被置为 false
   （契约：不把未出现记录在半成功同步中标 absent）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p2a1s0y0n0c1"
down_revision: Union[str, None] = "p1a2j0b0e2f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    bind = op.get_bind()

    if not _has_table(bind, "selection_sync_runs"):
        op.create_table(
            "selection_sync_runs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("source_system", sa.String(64), nullable=False),
            sa.Column("trigger", sa.String(16), nullable=False, server_default="MANUAL"),
            sa.Column("status", sa.String(16), nullable=False, server_default="RUNNING"),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("error_code", sa.String(64), nullable=True),
            sa.Column("error_message", sa.String(512), nullable=True),
            sa.Column("snapshot_id", sa.String(36), nullable=True),
            sa.Column("records_read", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("records_written", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("absent_marked", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("empty_source_warning", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
        )
        op.create_index("ix_selection_sync_runs_started_at",
                        "selection_sync_runs", ["started_at"])
        op.create_index("ix_selection_sync_runs_status",
                        "selection_sync_runs", ["status"])

    if not _has_table(bind, "selection_snapshots"):
        op.create_table(
            "selection_snapshots",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("run_id", sa.String(36), nullable=False),
            sa.Column("schema_version", sa.String(16), nullable=False, server_default="1.0"),
            sa.Column("source_system", sa.String(64), nullable=False),
            sa.Column("source_db_identity", sa.String(128), nullable=False, server_default=""),
            sa.Column("captured_at", sa.DateTime(), nullable=False),
            sa.Column("source_hash", sa.String(64), nullable=False),
            sa.Column("preferences_hash", sa.String(64), nullable=False, server_default=""),
            sa.Column("is_complete", sa.Boolean(), nullable=False,
                      server_default=sa.true()),
            sa.Column("source_review_complete", sa.Boolean(), nullable=False,
                      server_default=sa.true()),
            sa.Column("missing_fields", sa.JSON(), nullable=True),
            sa.Column("note", sa.String(512), nullable=True),
        )
        op.create_index("ix_selection_snapshots_source_hash",
                        "selection_snapshots", ["source_hash"])

    if not _has_table(bind, "selection_items"):
        op.create_table(
            "selection_items",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("snapshot_id", sa.String(36),
                      sa.ForeignKey("selection_snapshots.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("source_record_id", sa.String(64), nullable=False),
            sa.Column("source_kind", sa.String(24), nullable=False),
            sa.Column("batch_id", sa.String(64), nullable=True),
            sa.Column("product_name", sa.String(512), nullable=True),
            sa.Column("selection_status", sa.String(32), nullable=True),
            sa.Column("retracted_at", sa.DateTime(), nullable=True),
            sa.Column("unknown_dimensions", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
            sa.Column("record_hash", sa.String(64), nullable=False),
            sa.Column("source_payload", sa.JSON(), nullable=False),
            sa.UniqueConstraint("snapshot_id", "source_record_id", "source_kind",
                                name="uq_selection_items_snapshot_record"),
        )
        op.create_index("ix_selection_items_snapshot_id", "selection_items", ["snapshot_id"])
        op.create_index("ix_selection_items_source_record_id",
                        "selection_items", ["source_record_id"])
        op.create_index("ix_selection_items_kind", "selection_items", ["source_kind"])

    if not _has_table(bind, "source_product_links"):
        op.create_table(
            "source_product_links",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("source_system", sa.String(64), nullable=False),
            sa.Column("source_record_id", sa.String(64), nullable=False),
            sa.Column("content_product_id", sa.String(36), nullable=True),
            sa.Column("batch_id", sa.String(64), nullable=True),
            sa.Column("last_snapshot_id", sa.String(36), nullable=True),
            sa.Column("present", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("absent_since", sa.DateTime(), nullable=True),
            sa.Column("first_seen_at", sa.DateTime(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("source_system", "source_record_id",
                                name="uq_source_product_links_system_record"),
        )
        op.create_index("ix_source_product_links_content_product_id",
                        "source_product_links", ["content_product_id"])
        op.create_index("ix_source_product_links_present",
                        "source_product_links", ["present"])

    if not _has_table(bind, "selection_sync_state"):
        op.create_table(
            "selection_sync_state",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("source_system", sa.String(64), nullable=False),
            sa.Column("latest_success_run_id", sa.String(36), nullable=True),
            sa.Column("latest_success_snapshot_id", sa.String(36), nullable=True),
            sa.Column("latest_success_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("source_system", name="uq_selection_sync_state_system"),
        )


def downgrade() -> None:
    """按依赖倒序删除。仅删本 revision 新建的表，不动既有业务表。"""
    bind = op.get_bind()
    for name in ("selection_sync_state", "source_product_links", "selection_items",
                 "selection_snapshots", "selection_sync_runs"):
        if _has_table(bind, name):
            op.drop_table(name)
