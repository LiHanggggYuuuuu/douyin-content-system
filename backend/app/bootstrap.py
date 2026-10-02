"""启动链路唯一入口：受控迁移 → 种子数据。

``main.py`` 的 lifespan 只调用本模块。**不用** ``Base.metadata.create_all``：
它只建缺失表、不补列、不记录版本，实测已让生产库与模型脱节。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable

from . import config, migrations
from .migrations import MigrationOutcome, ensure_schema

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], "object"]


def bootstrap_database(
    *,
    database_url: str | None = None,
    session_factory: SessionFactory | None = None,
    backup_dir: Path | None = None,
    fault_after_revision: str | None = None,
) -> MigrationOutcome:
    """迁移到 head 后才写种子数据；迁移失败直接向上抛，由启动方决定是否中止。

    顺序不可调换：种子写入依赖迁移后的表结构，且迁移失败时不能留下
    半份业务数据（例如只写了一半标签字典）。
    """
    outcome = ensure_schema(
        database_url=database_url,
        backup_dir=backup_dir,
        fault_after_revision=fault_after_revision,
    )
    logger.info("数据库可见版本 | mode=%s head=%s applied=%s",
                outcome.mode, outcome.to_revision, list(outcome.applied_revisions))

    if session_factory is None:
        from .database import SessionLocal
        session_factory = SessionLocal

    with session_factory() as db:
        from .seed import seed_tags
        seed_tags(db)
    return outcome


def resolved_database_url() -> str:
    """当前进程实际使用的库地址（脱敏：仅暴露方言与文件名）。"""
    url = config.DATABASE_URL
    if url.startswith("sqlite:///"):
        return f"sqlite:///{Path(url[len('sqlite:///'):]).name}"
    head, _, _tail = url.partition("@")
    return head + "@***" if _tail else url


__all__ = ["bootstrap_database", "resolved_database_url", "migrations"]
