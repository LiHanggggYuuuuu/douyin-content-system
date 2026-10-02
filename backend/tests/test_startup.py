"""启动链路：受控迁移必须先于种子数据，迁移失败不得继续启动。

对应 T02「本机启动与隔离」中"不把历史通过记录当作今天结果"与 T03 的启动接入部分。
"""
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import bootstrap
from app.migrations import P1_CONVERGENCE_REVISION, MigrationInterrupted

from legacy_db import build_legacy_db, row_count, table_names


def _factory(sqlite_url: str):
    engine = create_engine(sqlite_url, connect_args={"check_same_thread": False})
    return sessionmaker(bind=engine)


def _names(sqlite_url: str) -> int:
    from app.models import Tag
    db = _factory(sqlite_url)()
    try:
        return db.query(Tag).count()
    finally:
        db.close()


def _db_path(sqlite_url: str) -> Path:
    return Path(sqlite_url[len("sqlite:///"):])


def test_bootstrap_migrates_then_seeds(tmp_path, backup_dir, sqlite_url):
    build_legacy_db(_db_path(sqlite_url))

    outcome = bootstrap.bootstrap_database(
        database_url=sqlite_url, session_factory=_factory(sqlite_url), backup_dir=backup_dir
    )

    assert outcome.mode == "ADOPTED"
    assert "jobs" in table_names(_db_path(sqlite_url))
    assert _names(sqlite_url) == 56, "标签字典种子必须在迁移之后写入"


def test_bootstrap_is_idempotent(tmp_path, backup_dir, sqlite_url):
    build_legacy_db(_db_path(sqlite_url))
    bootstrap.bootstrap_database(
        database_url=sqlite_url, session_factory=_factory(sqlite_url), backup_dir=backup_dir
    )

    second = bootstrap.bootstrap_database(
        database_url=sqlite_url, session_factory=_factory(sqlite_url), backup_dir=backup_dir
    )

    assert second.mode == "CURRENT"
    assert _names(sqlite_url) == 56, "重复启动不得产生重复标签"
    assert row_count(_db_path(sqlite_url), "video_outs") == 2


def test_bootstrap_refuses_to_start_when_migration_fails(tmp_path, backup_dir, sqlite_url):
    build_legacy_db(_db_path(sqlite_url))

    with pytest.raises(MigrationInterrupted):
        bootstrap.bootstrap_database(
            database_url=sqlite_url,
            session_factory=_factory(sqlite_url),
            backup_dir=backup_dir,
            fault_after_revision=P1_CONVERGENCE_REVISION,
        )

    assert _names(sqlite_url) == 0, "迁移未完成时不得写入种子数据"
