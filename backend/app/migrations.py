"""受控迁移入口（P1.1）。

**权威迁移路径的判定结论**

Alembic 是 schema 版本的**唯一权威**，启动时由本模块驱动，
``Base.metadata.create_all`` 不再作为 schema 权威（它只建缺失表、不补列、不记录版本，
实测已导致生产库与模型脱节：缺 ``tasks``/``folders``，``video_outs`` 缺 6 列）。

每次迁移固定执行六步：

1. **升级前检查** —— 对比模型与库，列出缺失表/缺失列/是否受 Alembic 管辖；
2. **升级前备份** —— SQLite 用 ``sqlite3.backup`` API 生成一致副本并校验完整性；
3. **基线判定** —— 空库从 base 起跑；未受管且非空的库先 stamp 到历史 head（adopt），
   保证历史链的语义被正确继承，而不是盲目重放假设"库已由 create_all 建成"的旧迁移；
4. **逐版本升级** —— 逐 revision 升级，可注入故障点用于验证中断恢复；
5. **升级后校验** —— 复核缺失项必须清空且版本等于 head，否则抛错；
6. **写入审计** —— ``schema_migrations_log`` 记录一次尝试（含备份路径与应用的版本）。

迁移失败时不掩盖：抛 ``MigrationError``，由调用方决定是否启动服务。
"""
from __future__ import annotations

import logging
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

from . import config as app_config
from .database import Base

import app.models  # noqa: F401  注册全部模型

logger = logging.getLogger(__name__)

# 历史链上"库已由 create_all 建成"所对应的最后一版；未受管库 adopt 到此处
LEGACY_SOURCE_REVISION = "b7e3d9f2a1c4"
# P1 新增版本
P1_CONVERGENCE_REVISION = "p1a1f0c0d1e1"
P1_JOB_ENGINE_REVISION = "p1a2j0b0e2f2"

SCRIPT_LOCATION = Path(__file__).resolve().parent.parent / "alembic"

# 迁移可能被 SQLite 锁（WAL + 其他连接）阻塞，给足超时但不无限等待
_SQLITE_TIMEOUT_S = 30.0


class MigrationError(RuntimeError):
    """迁移失败。调用方不得在未处理时继续启动服务。"""


class MigrationInterrupted(MigrationError):
    """在注入的故障点主动中断（仅用于验证中断恢复）。"""


@dataclass(frozen=True)
class MigrationOutcome:
    mode: str                                   # FRESH / CURRENT / ADOPTED / UPGRADED
    from_revision: str | None
    to_revision: str | None
    applied_revisions: tuple[str, ...]
    backup_path: str | None
    adopted: bool
    skipped_backup_reason: str | None
    database_kind: str
    duration_ms: int
    pre_check: dict[str, Any] = field(default_factory=dict)
    post_check: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "from_revision": self.from_revision,
            "to_revision": self.to_revision,
            "applied_revisions": list(self.applied_revisions),
            "backup_path": self.backup_path,
            "adopted": self.adopted,
            "skipped_backup_reason": self.skipped_backup_reason,
            "database_kind": self.database_kind,
            "duration_ms": self.duration_ms,
            "pre_check": self.pre_check,
            "post_check": self.post_check,
        }


# ------------------------------------------------------------------ 基础工具
def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _resolve_url(database_url: str | None) -> str:
    return database_url or app_config.DATABASE_URL


def _kind(url: str) -> str:
    return "sqlite" if url.startswith("sqlite") else "postgresql" if "postgres" in url else "other"


def sqlite_path_of(database_url: str) -> Path | None:
    """从 sqlalchemy URL 取 SQLite 文件路径（仅本地文件库）。"""
    if not database_url.startswith("sqlite:///"):
        return None
    return Path(unquote(database_url[len("sqlite:///"):]))


def model_table_names() -> list[str]:
    return sorted(Base.metadata.tables)


def alembic_config(database_url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(SCRIPT_LOCATION))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def _script(database_url: str) -> ScriptDirectory:
    backend_dir = str(SCRIPT_LOCATION.parent)
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    return ScriptDirectory.from_config(alembic_config(database_url))


def head_revisions(database_url: str | None = None) -> tuple[str, ...]:
    return tuple(_script(_resolve_url(database_url)).get_heads())


def revision_order(database_url: str | None = None) -> list[str]:
    """按由旧到新返回全部 revision id。"""
    script = _script(_resolve_url(database_url))
    return [s.revision for s in reversed(list(script.walk_revisions()))]


def current_revision(database_url: str | None = None) -> str | None:
    engine = sa.create_engine(_resolve_url(database_url))
    try:
        with engine.connect() as conn:
            return MigrationContext.configure(conn).get_current_revision()
    finally:
        engine.dispose()


def sqlite_integrity_ok(db_path: Path) -> bool:
    if not Path(db_path).exists():
        return False
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def missing_schema_items(database_url: str | None = None) -> dict[str, Any]:
    """升级前检查：模型 vs 实际库的差异清单。"""
    url = _resolve_url(database_url)
    engine = sa.create_engine(url)
    try:
        insp = sa.inspect(engine)
        existing = set(insp.get_table_names())
        model = set(model_table_names())
        missing_tables = sorted(model - existing)
        missing_columns: dict[str, list[str]] = {}
        for table in sorted(model & existing):
            model_cols = {c.name for c in Base.metadata.tables[table].columns}
            db_cols = {c["name"] for c in insp.get_columns(table)}
            gap = sorted(model_cols - db_cols)
            if gap:
                missing_columns[table] = gap
        has_version = "alembic_version" in existing
    finally:
        engine.dispose()
    return {
        "database_kind": _kind(url),
        "existing_tables": sorted(existing),
        "missing_tables": missing_tables,
        "missing_columns": missing_columns,
        "has_alembic_version": has_version,
        "current_revision": current_revision(url) if has_version else None,
    }


# ------------------------------------------------------------------ 备份
def backup_sqlite(db_path: Path, backup_dir: Path, now: datetime | None = None) -> Path:
    """用 SQLite backup API 生成一致副本（不复制 WAL 中的半提交状态）。"""
    now = now or _utcnow()
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"dcc_pre_migration_{stamp}.db"
    seq = 1
    while dest.exists():
        dest = backup_dir / f"dcc_pre_migration_{stamp}_{seq}.db"
        seq += 1

    src = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=_SQLITE_TIMEOUT_S)
    try:
        dst = sqlite3.connect(dest.as_posix(), timeout=_SQLITE_TIMEOUT_S)
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()

    if not sqlite_integrity_ok(dest):  # 备份不可用等同于没有备份
        raise MigrationError(f"升级前备份完整性校验失败: {dest}")
    return dest


# ------------------------------------------------------------------ 主入口
def ensure_schema(
    *,
    database_url: str | None = None,
    backup_dir: Path | None = None,
    fault_after_revision: str | None = None,
    backup: bool = True,
    allow_unverified_backup: bool = False,
) -> MigrationOutcome:
    """把库升级到 head。返回本次尝试的完整结果。

    Args:
        database_url: 目标库；缺省用 ``app.config.DATABASE_URL``。
        backup_dir: 备份目录，缺省 ``backend/backups``。
        fault_after_revision: 在完成该 revision 后主动中断（验证中断恢复用）。
        backup: 是否做升级前备份。
        allow_unverified_backup: 非 SQLite 方言尚未实现自动备份，
            为 True 时记录原因并继续（需管理员自行备份）。
    """
    url = _resolve_url(database_url)
    kind = _kind(url)
    backup_dir = Path(backup_dir) if backup_dir else Path(app_config.BACKUP_DIR)
    started = _utcnow()
    t0 = time.perf_counter()

    pre = missing_schema_items(url)
    existing_business = set(pre["existing_tables"]) & set(model_table_names())
    is_empty = not existing_business
    had_version = pre["has_alembic_version"]
    needs_work = bool(pre["missing_tables"] or pre["missing_columns"]) or not had_version

    if not needs_work:
        outcome = MigrationOutcome(
            mode="CURRENT",
            from_revision=pre["current_revision"],
            to_revision=pre["current_revision"],
            applied_revisions=(),
            backup_path=None,
            adopted=False,
            skipped_backup_reason="schema 已与 head 一致，无需升级",
            database_kind=kind,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            pre_check=pre,
            post_check=pre,
        )
        _record(outcome, database_url=url, started=started, success=True, error=None)
        return outcome

    mode = "FRESH" if is_empty else ("ADOPTED" if not had_version else "UPGRADED")

    # ---- 升级前备份
    backup_path: Path | None = None
    skip_reason: str | None = None
    if not backup:
        skip_reason = "调用方显式关闭备份"
    elif is_empty:
        skip_reason = "空库无可丢失业务数据，跳过升级前备份"
    elif kind == "postgresql":
        # PostgreSQL：必须走 pg_dump 生成可恢复副本。找不到工具就拒绝升级，
        # 不允许"先改了再说"——生产库含真实业务数据。
        if allow_unverified_backup:
            skip_reason = "调用方确认跳过升级前备份（需管理员自行备份）"
        else:
            try:
                from .services.pg_backup import backup_postgres
                backup_path = backup_postgres(url, backup_dir, now=started)
            except Exception as exc:  # noqa: BLE001 - 统一转为迁移错误
                raise MigrationError(f"PostgreSQL 升级前备份失败：{exc}") from exc
    elif kind != "sqlite":
        if not allow_unverified_backup:
            raise MigrationError(
                f"{kind} 方言的自动升级前备份尚未实现（未在本机验证）。"
                "请先由管理员按 PG 工具链完成备份，再以 allow_unverified_backup=True 继续。"
            )
        skip_reason = f"{kind} 方言自动备份未实现，已由调用方确认跳过"
    else:
        db_path = sqlite_path_of(url)
        if db_path is None or not db_path.exists():
            raise MigrationError(f"SQLite 库文件不存在，拒绝迁移: {db_path}")
        backup_path = backup_sqlite(db_path, backup_dir, now=started)
        logger.info("升级前备份完成 | %s", backup_path)

    cfg = alembic_config(url)
    from_revision = pre["current_revision"]
    adopted = False
    applied: list[str] = []

    try:
        # ---- 基线判定：未受管且有数据的库先 adopt
        if not had_version and not is_empty:
            command.stamp(cfg, LEGACY_SOURCE_REVISION)
            adopted = True
            from_revision = LEGACY_SOURCE_REVISION
            logger.info("库未受 Alembic 管辖，已 stamp 至 %s", LEGACY_SOURCE_REVISION)

        order = revision_order(url)
        start = 0 if from_revision is None else order.index(from_revision) + 1
        for rev in order[start:]:
            command.upgrade(cfg, rev)
            applied.append(rev)
            if fault_after_revision and rev == fault_after_revision:
                raise MigrationInterrupted(
                    f"已在完成 {rev} 后按注入要求中断（验证中断恢复）"
                )

        to_revision = current_revision(url)
        post = missing_schema_items(url)
        if post["missing_tables"] or post["missing_columns"]:
            raise MigrationError(
                "升级后校验未通过，库与模型仍不一致："
                f"缺表={post['missing_tables']} 缺列={post['missing_columns']}"
            )
        heads = set(head_revisions(url))
        if to_revision not in heads:
            raise MigrationError(f"升级后版本 {to_revision} 不在 head {sorted(heads)} 中")

        outcome = MigrationOutcome(
            mode=mode,
            from_revision=from_revision,
            to_revision=to_revision,
            applied_revisions=tuple(applied),
            backup_path=str(backup_path) if backup_path else None,
            adopted=adopted,
            skipped_backup_reason=skip_reason,
            database_kind=kind,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            pre_check=pre,
            post_check=post,
        )
        _record(outcome, database_url=url, started=started, success=True, error=None)
        return outcome

    except Exception as exc:
        _record(
            MigrationOutcome(
                mode=mode,
                from_revision=from_revision,
                to_revision=current_revision(url),
                applied_revisions=tuple(applied),
                backup_path=str(backup_path) if backup_path else None,
                adopted=adopted,
                skipped_backup_reason=skip_reason,
                database_kind=kind,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                pre_check=pre,
                post_check={},
            ),
            database_url=url,
            started=started,
            success=False,
            error=str(exc)[:500],
        )
        if isinstance(exc, MigrationError):
            raise
        raise MigrationError(f"迁移失败（已停在 {current_revision(url)}）: {exc}") from exc


def _record(outcome: MigrationOutcome, *, database_url: str, started: datetime,
            success: bool, error: str | None) -> None:
    """写审计记录。表不存在或写失败不掩盖迁移结果，但要留下日志。"""
    try:
        engine = sa.create_engine(database_url)
        try:
            with engine.begin() as conn:
                if not sa.inspect(conn).has_table("schema_migrations_log"):
                    logger.warning("schema_migrations_log 不存在，跳过迁移审计写入 | mode=%s", outcome.mode)
                    return
                conn.execute(
                    sa.text(
                        "INSERT INTO schema_migrations_log (mode, from_revision, to_revision,"
                        " applied_revisions, backup_path, skipped_backup_reason, adopted,"
                        " started_at, finished_at, duration_ms, success, error)"
                        " VALUES (:mode, :frm, :to, :applied, :backup, :skip, :adopted,"
                        " :started, :finished, :ms, :success, :error)"
                    ),
                    {
                        "mode": outcome.mode,
                        "frm": outcome.from_revision,
                        "to": outcome.to_revision,
                        "applied": _json_list(outcome.applied_revisions),
                        "backup": outcome.backup_path,
                        "skip": outcome.skipped_backup_reason,
                        "adopted": outcome.adopted,
                        "started": _iso(started),
                        "finished": _iso(_utcnow()),
                        "ms": outcome.duration_ms,
                        "success": success,
                        "error": error,
                    },
                )
        finally:
            engine.dispose()
    except Exception:  # noqa: BLE001  审计失败不应掩盖迁移本身的结果
        logger.warning("迁移审计写入失败（忽略）", exc_info=True)


def _iso(value: datetime) -> str:
    """SQLite 用文本存时间；显式 ISO 字符串避免依赖已弃用的 datetime 适配器。"""
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


def _json_list(values: Iterable[str]) -> str:
    import json
    return json.dumps(list(values), ensure_ascii=False)
