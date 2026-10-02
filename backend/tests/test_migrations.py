"""T03 迁移覆盖旧数据。

三路输入（空库 / 已达 head 的当前库 / 缺 tasks 与 folders 的遗留库）各执行两次，
外加一次可注入节点的中断后重试；检查版本、表字段、数据保留与 legacy_unbound 标记。
"""
from pathlib import Path

import pytest

from app import migrations
from app.migrations import (
    LEGACY_SOURCE_REVISION,
    P1_CONVERGENCE_REVISION,
    MigrationInterrupted,
    ensure_schema,
)

from legacy_db import (
    LEGACY_TABLES,
    build_legacy_db,
    column_names,
    query_rows,
    row_count,
    table_names,
)

HEAD_COLUMNS_VIDEO_OUTS = {
    "publish_platform", "publish_link", "publish_title",
    "segments", "subtitles", "copywriting", "binding_state",
}


def _db_path(sqlite_url: str) -> Path:
    return Path(sqlite_url[len("sqlite:///"):])


# --------------------------------------------------------------- 版本图
def test_revision_graph_has_single_head(tmp_path, backup_dir, sqlite_url):
    """版本链必须是单一 head，避免升级歧义。"""
    heads = migrations.head_revisions(sqlite_url)
    assert len(heads) == 1


def test_legacy_source_revision_precedes_p1(sqlite_url):
    """遗留库要 adopt 到的历史 head 必须早于 P1 新增版本。"""
    order = migrations.revision_order(sqlite_url)
    assert order.index(LEGACY_SOURCE_REVISION) < order.index(P1_CONVERGENCE_REVISION)


# --------------------------------------------------------------- 空库
def test_fresh_db_converges_to_head(tmp_path, backup_dir, sqlite_url):
    db = _db_path(sqlite_url)
    out = ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)

    assert out.mode == "FRESH"
    assert out.adopted is False
    assert out.to_revision == migrations.head_revisions(sqlite_url)[0]
    assert out.applied_revisions, "空库必须实际执行迁移"
    # 空库无可丢失数据 → 不做升级前备份，但必须给出原因
    assert out.backup_path is None and out.skipped_backup_reason

    tables = table_names(db)
    missing = set(migrations.model_table_names()) - tables
    assert not missing, f"空库升级后仍缺表: {sorted(missing)}"
    assert HEAD_COLUMNS_VIDEO_OUTS <= column_names(db, "video_outs")
    assert "local_path" in column_names(db, "viral_videos")
    assert row_count(db, "schema_migrations_log") >= 1


def test_second_run_on_current_db_is_noop(tmp_path, backup_dir, sqlite_url):
    db = _db_path(sqlite_url)
    ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)
    tables_before = table_names(db)

    out = ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)

    assert out.mode == "CURRENT"
    assert out.applied_revisions == ()
    assert table_names(db) == tables_before
    assert row_count(db, "assets") == 0


# --------------------------------------------------------------- 遗留库
def test_legacy_db_is_adopted_then_migrated(tmp_path, backup_dir, sqlite_url):
    db = _db_path(sqlite_url)
    build_legacy_db(db)
    assert "alembic_version" not in table_names(db), "夹具应模拟未受管库"
    assert table_names(db) == set(LEGACY_TABLES)
    assert migrations.current_revision(sqlite_url) is None

    out = ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)

    assert out.mode == "ADOPTED"
    assert out.adopted is True
    assert out.from_revision == LEGACY_SOURCE_REVISION
    assert out.to_revision == migrations.head_revisions(sqlite_url)[0]
    assert migrations.current_revision(sqlite_url) == out.to_revision

    tables = table_names(db)
    for t in ("tasks", "folders", "jobs", "job_stages", "job_artifacts"):
        assert t in tables, f"遗留库升级后仍缺表 {t}"
    assert HEAD_COLUMNS_VIDEO_OUTS <= column_names(db, "video_outs")
    assert set(LEGACY_TABLES) <= tables, "升级不得删除既有业务表"


def test_legacy_rows_preserved_and_marked_legacy_unbound(tmp_path, backup_dir, sqlite_url):
    db = _db_path(sqlite_url)
    build_legacy_db(db)

    ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)

    # 旧关系保留，无重复
    assert row_count(db, "assets") == 1
    assert row_count(db, "video_outs") == 2

    rows = query_rows(db, "SELECT id, status, binding_state FROM video_outs ORDER BY id")
    assert [r[0] for r in rows] == [1, 2]
    assert [r[1] for r in rows] == ["已发布", "待微调"], "旧状态字符串不得被改写"
    assert {r[2] for r in rows} == {"LEGACY_UNBOUND"}, "旧无商品作品必须标 legacy_unbound"


def test_second_run_on_legacy_db_is_idempotent(tmp_path, backup_dir, sqlite_url):
    db = _db_path(sqlite_url)
    build_legacy_db(db)
    ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)

    out = ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)

    assert out.mode == "CURRENT"
    assert out.applied_revisions == ()
    assert row_count(db, "video_outs") == 2
    assert row_count(db, "assets") == 1
    rows = query_rows(db, "SELECT binding_state FROM video_outs")
    assert {r[0] for r in rows} == {"LEGACY_UNBOUND"}


# --------------------------------------------------------------- 升级前备份
def test_backup_written_before_upgrade(tmp_path, backup_dir, sqlite_url):
    db = _db_path(sqlite_url)
    build_legacy_db(db)

    out = ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)

    assert out.backup_path is not None, "有数据的库升级前必须备份"
    backup = Path(out.backup_path)
    assert backup.exists()
    # 备份必须是升级前快照：仍无 alembic_version，且旧行还在
    assert "alembic_version" not in table_names(backup)
    assert row_count(backup, "video_outs") == 2
    assert migrations.sqlite_integrity_ok(backup) is True


def test_backup_not_created_when_nothing_to_lose(tmp_path, backup_dir, sqlite_url):
    out = ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)
    assert out.backup_path is None
    assert out.skipped_backup_reason


# --------------------------------------------------------------- 中断恢复
def test_interrupted_migration_can_resume(tmp_path, backup_dir, sqlite_url):
    """在 P1 收敛版本之后注入故障：升级中断，重试可继续且数据无损。"""
    db = _db_path(sqlite_url)
    build_legacy_db(db)

    with pytest.raises(MigrationInterrupted):
        ensure_schema(
            database_url=sqlite_url,
            backup_dir=backup_dir,
            fault_after_revision=P1_CONVERGENCE_REVISION,
        )

    mid = migrations.current_revision(sqlite_url)
    assert mid == P1_CONVERGENCE_REVISION, "中断点应停在已完成的版本上"
    assert row_count(db, "video_outs") == 2, "中断不得丢数据"

    out = ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)

    assert out.mode == "UPGRADED"
    assert out.from_revision == P1_CONVERGENCE_REVISION
    assert out.to_revision == migrations.head_revisions(sqlite_url)[0]
    assert P1_CONVERGENCE_REVISION not in out.applied_revisions, "已完成版本不得重复执行"
    assert row_count(db, "video_outs") == 2
    assert HEAD_COLUMNS_VIDEO_OUTS <= column_names(db, "video_outs")
    assert "jobs" in table_names(db)


# --------------------------------------------------------------- 升级前检查
def test_missing_schema_items_reports_gap_for_legacy_db(tmp_path, backup_dir, sqlite_url):
    db = _db_path(sqlite_url)
    build_legacy_db(db)

    report = migrations.missing_schema_items(sqlite_url)

    assert "tasks" in report["missing_tables"]
    assert "publish_platform" in report["missing_columns"]["video_outs"]
    assert report["has_alembic_version"] is False

    ensure_schema(database_url=sqlite_url, backup_dir=backup_dir)

    after = migrations.missing_schema_items(sqlite_url)
    assert after["missing_tables"] == []
    assert after["missing_columns"] == {}
    assert after["has_alembic_version"] is True
