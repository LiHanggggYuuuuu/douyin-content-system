"""PostgreSQL 升级前备份与"无备份拒绝升级"闸门。

实测背景：生产库是 PostgreSQL，``pg_dump.exe`` 存在于
``C:\\Program Files\\PostgreSQL\\17\\bin`` 但**不在 PATH**。这里覆盖探测、
凭证不进入命令行、以及找不到工具时必须拒绝迁移三条。
"""
from datetime import datetime
from pathlib import Path

import pytest

from app import migrations
from app.migrations import MigrationError, ensure_schema
from app.services import pg_backup
from app.services.pg_backup import PgToolingMissing


# --------------------------------------------------------------- 工具探测
def test_discovers_pg_dump_via_env_override(tmp_path, monkeypatch):
    fake = tmp_path / "pg_dump.exe"
    fake.write_bytes(b"stub")
    monkeypatch.setenv("PG_DUMP_BIN", str(fake))

    assert pg_backup.discover_pg_dump() == fake


def test_ignores_env_override_pointing_nowhere(tmp_path, monkeypatch):
    monkeypatch.setenv("PG_DUMP_BIN", str(tmp_path / "missing.exe"))
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))

    found = pg_backup.discover_pg_dump()

    assert found is None or found.exists(), "指向不存在的路径必须回退而不是直接采用"


def test_discovers_pg_dump_in_windows_install_tree(tmp_path, monkeypatch):
    bin_dir = tmp_path / "PostgreSQL" / "17" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "pg_dump.exe").write_bytes(b"stub")
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    monkeypatch.delenv("PG_DUMP_BIN", raising=False)
    monkeypatch.setattr(pg_backup, "_WINDOWS_ROOTS", (tmp_path / "PostgreSQL",))

    assert pg_backup.discover_pg_dump() == bin_dir / "pg_dump.exe"


def test_prefers_highest_version_when_multiple_installs(tmp_path, monkeypatch):
    for version in ("15", "17", "16"):
        d = tmp_path / "PostgreSQL" / version / "bin"
        d.mkdir(parents=True)
        (d / "pg_dump.exe").write_bytes(b"stub")
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    monkeypatch.delenv("PG_DUMP_BIN", raising=False)
    monkeypatch.setattr(pg_backup, "_WINDOWS_ROOTS", (tmp_path / "PostgreSQL",))

    found = pg_backup.discover_pg_dump()

    assert found.parent.parent.name == "17"


# --------------------------------------------------------------- 凭证安全
def test_connection_credentials_go_to_env_not_argv():
    """密码绝不能出现在命令行 —— 同机其他进程可以看到 argv。"""
    env = pg_backup._pg_env(
        "postgresql+psycopg://alice:s3cret@db.internal:5433/dcc?sslmode=require"
    )

    assert env["PGPASSWORD"] == "s3cret"
    assert env["PGUSER"] == "alice"
    assert env["PGHOST"] == "db.internal"
    assert env["PGPORT"] == "5433"
    assert env["PGDATABASE"] == "dcc"
    assert env["PGSSLMODE"] == "require"


def test_backup_command_contains_no_password(monkeypatch, tmp_path):
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env", {})
        target = Path(cmd[cmd.index("--file") + 1])
        target.write_bytes(b"dump")
        return type("R", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(pg_backup.subprocess, "run", fake_run)
    monkeypatch.setattr(pg_backup, "discover_pg_dump", lambda: tmp_path / "pg_dump.exe")

    pg_backup.backup_postgres(
        "postgresql+psycopg://alice:s3cret@127.0.0.1:5432/dcc",
        tmp_path, now=datetime(2026, 9, 16, 12, 30, 5),
    )

    joined = " ".join(captured["cmd"])
    assert "s3cret" not in joined, "密码不得进入 argv"
    assert captured["env"]["PGPASSWORD"] == "s3cret"
    assert captured["cmd"][1] == "--format=custom"


# --------------------------------------------------------------- 失败即拒绝
def test_backup_raises_when_tooling_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(pg_backup, "discover_pg_dump", lambda: None)

    with pytest.raises(PgToolingMissing) as excinfo:
        pg_backup.backup_postgres("postgresql+psycopg://u:p@h:5432/db", tmp_path)

    assert "PG_DUMP_BIN" in str(excinfo.value)


def test_backup_raises_and_removes_partial_file_on_failure(monkeypatch, tmp_path):
    real_run = pg_backup.subprocess.run

    def fake_run(cmd, **kwargs):
        # ⚠️ 只拦截 pg_dump 那一次调用。``pg_backup.subprocess`` **就是全局 subprocess
        # 模块**，所以 ``monkeypatch.setattr(..., "run", ...)`` 打的是**全局**的
        # ``subprocess.run`` —— 进程内任何别的地方调它都会拿到这个假实现。
        # 实测根因：失败分支里的 ``target.unlink()`` 会触发沙箱的 safe-delete 守卫，
        # 而守卫**自己也要调 subprocess.run**（argv 形如 ``[node, guard.cjs, "check",
        # "--target", path]``，**不含 ``--file``**）⇒ 被劫持后 ``cmd.index("--file")``
        # 抛 ValueError，shim fail-closed 直接 ``SystemExit(1)``，把一个"产品行为正确"
        # 的用例判成红。交回真实实现即可：这两条路互不相干。
        if "--file" not in cmd:
            return real_run(cmd, **kwargs)
        Path(cmd[cmd.index("--file") + 1]).write_bytes(b"partial")
        return type("R", (), {"returncode": 1, "stderr": "boom", "stdout": ""})()

    monkeypatch.setattr(pg_backup.subprocess, "run", fake_run)
    monkeypatch.setattr(pg_backup, "discover_pg_dump", lambda: tmp_path / "pg_dump.exe")

    with pytest.raises(RuntimeError):
        pg_backup.backup_postgres("postgresql+psycopg://u:p@h:5432/db", tmp_path)

    # 用例名承诺的"移除半成品"必须**真的被断言到**，否则它只是在测"抛不抛异常"
    # （把 ``target.unlink()`` 整行注释掉也照样绿 ⇒ 等于没测）。
    # 判据取**文件系统事实**，不问函数"你删了没"；沙箱下可能是真删、也可能是移入
    # 回收站 —— 两者都让原路径不再存在。
    assert list(tmp_path.glob("dcc_pre_migration_*.dump")) == [], \
        "失败后残留了半成品备份文件（本该被移除）"


def test_backup_raises_on_empty_dump(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        Path(cmd[cmd.index("--file") + 1]).write_bytes(b"")
        return type("R", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(pg_backup.subprocess, "run", fake_run)
    monkeypatch.setattr(pg_backup, "discover_pg_dump", lambda: tmp_path / "pg_dump.exe")

    with pytest.raises(RuntimeError, match="空"):
        pg_backup.backup_postgres("postgresql+psycopg://u:p@h:5432/db", tmp_path)


# --------------------------------------------------------------- 迁移闸门
@pytest.fixture
def fake_postgres_precheck(monkeypatch):
    """伪造"PostgreSQL 库待升级"的升级前检查，避免测试依赖真实 PG。"""
    monkeypatch.setattr(migrations, "missing_schema_items", lambda url=None: {
        "database_kind": "postgresql",
        "existing_tables": ["video_outs", "assets"],
        "missing_tables": ["jobs"],
        "missing_columns": {"video_outs": ["binding_state"]},
        "has_alembic_version": True,
        "current_revision": "b7e3d9f2a1c4",
    })


def test_postgres_migration_refused_without_backup_tool(fake_postgres_precheck,
                                                        monkeypatch, backup_dir):
    """找不到 pg_dump 时必须拒绝升级，而不是"先改了再说"。"""
    monkeypatch.setattr(pg_backup, "discover_pg_dump", lambda: None)

    with pytest.raises(MigrationError) as excinfo:
        ensure_schema(
            database_url="postgresql+psycopg://u:p@127.0.0.1:5432/dcc",
            backup_dir=backup_dir,
        )

    assert "pg_dump" in str(excinfo.value)


def test_postgres_migration_proceeds_when_backup_made(fake_postgres_precheck,
                                                      monkeypatch, tmp_path, backup_dir):
    """备份成功后才允许继续（此处让 alembic 因缺少真实库而失败，
    以证明流程已越过备份闸门）。"""
    calls: list[str] = []

    def fake_backup(url, directory, *, now=None, **kwargs):
        calls.append(url)
        target = Path(directory) / "dcc_pre_migration_fake.dump"
        Path(directory).mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"dump")
        return target

    monkeypatch.setattr(pg_backup, "backup_postgres", fake_backup)

    with pytest.raises(Exception) as excinfo:
        ensure_schema(
            database_url="postgresql+psycopg://u:p@127.0.0.1:5432/dcc",
            backup_dir=backup_dir,
        )

    assert calls, "必须先在升级前做备份"
    assert not isinstance(excinfo.value, MigrationError) or "备份" not in str(excinfo.value)


def test_allow_unverified_backup_passes_the_gate(fake_postgres_precheck, backup_dir):
    """管理员已自行备份时允许跳过自动备份：此时失败原因不应再是"备份闸门"。"""
    with pytest.raises(Exception) as excinfo:
        ensure_schema(
            database_url="postgresql+psycopg://nouser:nopass@127.0.0.1:5432/dcc",
            backup_dir=backup_dir,
            allow_unverified_backup=True,
        )

    assert "备份" not in str(excinfo.value), "跳过备份后不应再因备份问题失败"
