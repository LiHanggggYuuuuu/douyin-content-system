"""PostgreSQL 升级前备份。

为什么单独成模块：SQLite 可以用文件拷贝 + 一致性 API，Postgres 必须走
``pg_dump``，而且**连接参数不能出现在命令行**——命令行会被同机其他进程看到，
密码等于泄露。因此先把 URL 拆成 ``PG*`` 环境变量，再执行 ``pg_dump``。

本机实测：``pg_dump.exe`` 存在于 ``C:\\Program Files\\PostgreSQL\\17\\bin``，
但**不在 PATH 上**。所以必须做探测，否则会出现"工具其实装了但代码找不到"的
假故障（与 ENV-01 同类问题）。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# 常见安装根目录（Windows 官方安装器）
_WINDOWS_ROOTS = (
    Path("C:/Program Files/PostgreSQL"),
    Path("C:/Program Files (x86)/PostgreSQL"),
)


class PgToolingMissing(RuntimeError):
    """找不到 pg_dump，无法在升级前生成可信备份。"""


def discover_pg_dump() -> Path | None:
    """按 环境变量 → PATH → 常见安装目录（取版本最高）的顺序定位 pg_dump。"""
    explicit = os.getenv("PG_DUMP_BIN", "").strip()
    if explicit and Path(explicit).exists():
        return Path(explicit)

    found = shutil.which("pg_dump") or shutil.which("pg_dump.exe")
    if found:
        return Path(found)

    candidates: list[Path] = []
    for root in _WINDOWS_ROOTS:
        if root.is_dir():
            candidates.extend(root.glob("*/bin/pg_dump.exe"))
            candidates.extend(root.glob("*/bin/pg_dump"))
    if candidates:
        def key(path: Path) -> tuple:
            digits = [int(n) for n in "".join(
                ch if ch.isdigit() else " " for ch in path.parent.parent.name
            ).split()]
            return tuple(digits)

        return sorted(candidates, key=key)[-1]
    return None


def _pg_env(database_url: str) -> dict[str, str]:
    """把 SQLAlchemy URL 拆成 PG* 环境变量，避免密码进入 argv。"""
    from sqlalchemy.engine.url import make_url

    url = make_url(database_url)
    env = dict(os.environ)
    if url.host:
        env["PGHOST"] = url.host
    if url.port:
        env["PGPORT"] = str(url.port)
    if url.username:
        env["PGUSER"] = url.username
    if url.password:
        env["PGPASSWORD"] = url.password
    if url.database:
        env["PGDATABASE"] = url.database
    for key, value in (url.query or {}).items():
        if key == "sslmode":
            env["PGSSLMODE"] = str(value)
    return env


def backup_postgres(database_url: str, backup_dir: Path, *,
                    now: datetime | None = None,
                    timeout_s: int = 1800) -> Path:
    """生成 PostgreSQL 自定义格式备份，返回文件路径。

    失败一律抛异常：**宁可不升级，也不要在没有可恢复副本的情况下改 schema**。
    """
    pg_dump = discover_pg_dump()
    if pg_dump is None:
        raise PgToolingMissing(
            "未找到 pg_dump，无法在升级前备份 PostgreSQL。"
            "请设置环境变量 PG_DUMP_BIN 指向 pg_dump.exe，"
            "或把 PostgreSQL 的 bin 目录加入 PATH 后重试。"
        )

    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"dcc_pre_migration_{stamp}.dump"

    cmd = [str(pg_dump), "--format=custom", "--no-owner", "--no-acl",
           "--file", str(target)]
    result = subprocess.run(
        cmd, capture_output=True, text=True,
        env=_pg_env(database_url), timeout=timeout_s,
    )
    if result.returncode != 0:
        target.unlink(missing_ok=True)
        raise RuntimeError(
            f"pg_dump 失败（退出码 {result.returncode}）："
            f"{(result.stderr or '').strip()[:400]}"
        )
    if not target.exists() or target.stat().st_size == 0:
        raise RuntimeError("pg_dump 返回成功但备份文件为空，拒绝继续升级")

    logger.info("PostgreSQL 升级前备份完成 | %s (%d 字节)",
                target, target.stat().st_size)
    return target


def restore_command(backup_path: Path, database_url: str) -> list[str]:
    """给出人工恢复用的命令（不自动执行）。

    只用于报告与文档，把恢复路径写清楚，避免出事时才发现不知道怎么还原。
    """
    url = None
    try:
        from sqlalchemy.engine.url import make_url
        url = make_url(database_url)
    except Exception:  # pragma: no cover
        pass

    host = url.host if url else "<host>"
    port = url.port if url else "<port>"
    user = url.username if url else "<user>"
    name = url.database if url else "<db>"
    return [
        f"pg_restore --clean --if-exists --no-owner --no-acl \\",
        f"  --host {host} --port {port} --username {user} --dbname {name} \\",
        f"  \"{backup_path}\"",
    ]


__all__ = [
    "PgToolingMissing",
    "backup_postgres",
    "discover_pg_dump",
    "restore_command",
]
