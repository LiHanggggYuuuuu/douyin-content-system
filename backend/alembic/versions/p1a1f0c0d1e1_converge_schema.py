"""P1 schema 收敛：补齐遗留库缺失的表与列，并把旧无商品作品标为 legacy_unbound

Revision ID: p1a1f0c0d1e1
Revises: b7e3d9f2a1c4
Create Date: 2026-09-16

背景（2026-09-16 实测，见 docs/implementation-reports/P0.md）
------------------------------------------------------------
生产库 ``data/dcc.db`` 从未被 Alembic 管辖：它没有 ``alembic_version``，
缺 ``tasks``/``folders`` 表，``video_outs`` 缺 6 列，``viral_videos`` 缺
``local_path``。历史链的 ``8a6bd247da3d`` 是空操作（假设库已由
``Base.metadata.create_all`` 建成），因此**空库从历史链升级后只有 ``tasks``**。

本 revision 做一次"收敛"：把库补齐到当前模型定义。它是幂等的，
对已达标的库重复执行无副作用。

为什么在迁移里用 metadata 建表
------------------------------
``PRE_P1_TABLES`` 是**冻结清单**，只覆盖 P1 之前就应该存在的表。用
``Table.create(bind)`` 保证列定义与模型完全一致，避免手写 11 张表时产生偏差。
版本权威仍是 Alembic：后续新增表一律在本文件之后用显式 ``op.create_table``。
这是一次性收敛动作，不是长期做法。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

import app.models  # noqa: F401  注册全部模型
from app.database import Base

revision: str = "p1a1f0c0d1e1"
down_revision: Union[str, None] = "b7e3d9f2a1c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# P1 之前就应该存在的表（冻结清单）
PRE_P1_TABLES = (
    "folders",
    "tags",
    "assets",
    "viral_videos",
    "templates",
    "video_outs",
    "metrics",
    "analyses",
    "knowledges",
    "decision_params",
    "tasks",
)

# 遗留库缺失列：(表, 列名, 类型)
LEGACY_COLUMN_GAPS = (
    ("video_outs", "publish_platform", sa.String(64)),
    ("video_outs", "publish_link", sa.String(512)),
    ("video_outs", "publish_title", sa.String(512)),
    ("video_outs", "segments", sa.JSON()),
    ("video_outs", "subtitles", sa.JSON()),
    ("video_outs", "copywriting", sa.JSON()),
    ("video_outs", "binding_state", sa.String(32)),
    ("viral_videos", "local_path", sa.String(1024)),
)

# 收敛后需要存在的索引：表 -> [(索引名, [列])]
REQUIRED_INDEXES = {
    "video_outs": [("ix_video_outs_binding_state", ["binding_state"])],
}

BACKFILL_LEGACY = (
    "UPDATE video_outs SET binding_state = 'LEGACY_UNBOUND' "
    "WHERE binding_state IS NULL OR binding_state = 'UNBOUND'"
)


def _table_names(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _column_names(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def _index_names(bind, table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()

    # 1) 幂等补建缺失表（按外键依赖顺序，避免 assets.folder_id 先于 folders）
    for table in Base.metadata.sorted_tables:
        if table.name in PRE_P1_TABLES and not sa.inspect(bind).has_table(table.name):
            table.create(bind)

    # 2) 迁移审计表（迁移基础设施，与业务表分开处理）
    log_table = Base.metadata.tables.get("schema_migrations_log")
    if log_table is not None and not sa.inspect(bind).has_table("schema_migrations_log"):
        log_table.create(bind)

    # 3) 幂等补列（create_all 不会 ALTER 已存在的表）
    for table, column, coltype in LEGACY_COLUMN_GAPS:
        if not sa.inspect(bind).has_table(table):
            continue
        if column in _column_names(bind, table):
            continue
        ddl_type = coltype.compile(dialect=bind.dialect)
        stmt = f'ALTER TABLE "{table}" ADD COLUMN "{column}" {ddl_type}'
        if column == "binding_state":
            stmt += " NOT NULL DEFAULT 'UNBOUND'"
        bind.exec_driver_sql(stmt)

    # 4) 旧无商品作品标 legacy_unbound。
    #    执行到此处时，video_outs 中的每一行都是 P1 之前的旧行，
    #    故一律标记；新行由应用写入时取默认值 UNBOUND。
    if sa.inspect(bind).has_table("video_outs"):
        bind.exec_driver_sql(BACKFILL_LEGACY)

    # 5) 补索引
    for table, indexes in REQUIRED_INDEXES.items():
        if not sa.inspect(bind).has_table(table):
            continue
        existing = _index_names(bind, table)
        for index_name, columns in indexes:
            if index_name in existing:
                continue
            cols = ", ".join(f'"{c}"' for c in columns)
            bind.exec_driver_sql(
                f'CREATE INDEX "{index_name}" ON "{table}" ({cols})'
            )


def downgrade() -> None:
    """回退只撤销本 revision 新增的列与索引。

    不 DROP 表：即使是本次补建的表也可能已承载数据，静默删除会丢数据。
    需要完整回退时请使用升级前备份（见 schema_migrations_log.backup_path）。
    """
    bind = op.get_bind()

    for table, indexes in REQUIRED_INDEXES.items():
        if not sa.inspect(bind).has_table(table):
            continue
        existing = _index_names(bind, table)
        for index_name, _ in indexes:
            if index_name in existing:
                bind.exec_driver_sql(f'DROP INDEX "{index_name}"')

    for table, column, _ in reversed(LEGACY_COLUMN_GAPS):
        if not sa.inspect(bind).has_table(table):
            continue
        if column in _column_names(bind, table):
            bind.exec_driver_sql(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
