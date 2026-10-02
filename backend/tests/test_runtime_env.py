"""T02 依赖探测：缺失时必须给出可执行的修复路径，而不是抛一个看不懂的错。

ENV-01 的背景：``start.sh`` 与 ``config.py`` 把 Node 路径写死成
``.../node/versions/22.22.2/node.exe``，而本机实际目录是 ``22.22.2-3``，
因此写死路径已失效。本模块把它改为探测式。
"""
import os
from pathlib import Path

import pytest

from app.services import runtime_env


def _fake_tree(root: Path, *versions: str) -> None:
    for version in versions:
        d = root / version
        d.mkdir(parents=True, exist_ok=True)
        (d / "node.exe").write_bytes(b"stub")


# --------------------------------------------------------------- 版本排序
def test_version_key_prefers_newer_and_handles_suffix():
    ordered = sorted(["22.22.2", "22.22.2-3", "20.11.1", "22.23.0"],
                     key=runtime_env.version_key)
    assert ordered == ["20.11.1", "22.22.2", "22.22.2-3", "22.23.0"]


def test_version_key_tolerates_non_numeric_names():
    assert runtime_env.version_key("misc") == runtime_env.version_key("0")


# --------------------------------------------------------------- Node 探测
def test_discovers_node_exe_in_nested_version_dir(tmp_path, monkeypatch):
    _fake_tree(tmp_path, "22.22.2", "22.22.2-3")
    monkeypatch.setenv("WORKBUDDY_NODE_ROOT", str(tmp_path))
    monkeypatch.delenv("NODE_BIN", raising=False)

    found = runtime_env.discover_node_bin()

    assert found is not None
    assert found.name == "node.exe"
    assert found.parent.name == "22.22.2-3", "应选中版本更新的目录"


def test_explicit_env_override_wins(tmp_path, monkeypatch):
    explicit = tmp_path / "custom-node.exe"
    explicit.write_bytes(b"stub")
    _fake_tree(tmp_path / "versions", "22.22.2-3")
    monkeypatch.setenv("NODE_BIN", str(explicit))

    assert runtime_env.discover_node_bin() == explicit


def test_env_override_pointing_nowhere_falls_back_to_search(tmp_path, monkeypatch):
    _fake_tree(tmp_path, "22.22.2-3")
    monkeypatch.setenv("WORKBUDDY_NODE_ROOT", str(tmp_path))
    monkeypatch.setenv("NODE_BIN", str(tmp_path / "missing.exe"))

    found = runtime_env.discover_node_bin()

    assert found is not None and found.exists()


def _no_node_anywhere(monkeypatch, tmp_path) -> None:
    """隔离所有发现路径：环境变量、托管目录、系统 PATH。"""
    monkeypatch.setenv("WORKBUDDY_NODE_ROOT", str(tmp_path / "empty"))
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    monkeypatch.delenv("NODE_BIN", raising=False)


def test_missing_node_returns_none(tmp_path, monkeypatch):
    _no_node_anywhere(monkeypatch, tmp_path)
    assert runtime_env.discover_node_bin() is None


# --------------------------------------------------------------- agent-browser
def test_discovers_agent_browser_js(tmp_path, monkeypatch):
    js = (tmp_path / "22.22.2-3" / "node_modules" / "agent-browser" / "bin")
    js.mkdir(parents=True)
    (js / "agent-browser.js").write_text("//stub", encoding="utf-8")
    monkeypatch.setenv("WORKBUDDY_NODE_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENT_BROWSER_JS", raising=False)

    found = runtime_env.discover_agent_browser_js()

    assert found is not None and found.name == "agent-browser.js"


# --------------------------------------------------------------- 依赖报告
def test_report_marks_missing_dependency_with_fix_hint(tmp_path, monkeypatch):
    _no_node_anywhere(monkeypatch, tmp_path)

    report = runtime_env.probe_runtime()

    node = next(d for d in report if d.name == "node")
    assert node.ok is False
    assert node.fix_hint, "缺失依赖必须带修复指引"
    assert "NODE_BIN" in node.fix_hint


def test_report_marks_present_dependency_ok(tmp_path, monkeypatch):
    _fake_tree(tmp_path, "22.22.2-3")
    monkeypatch.setenv("WORKBUDDY_NODE_ROOT", str(tmp_path))
    monkeypatch.delenv("NODE_BIN", raising=False)

    node = next(d for d in runtime_env.probe_runtime() if d.name == "node")

    assert node.ok is True
    assert "22.22.2-3" in node.detail


def test_report_covers_expected_dependencies():
    names = {d.name for d in runtime_env.probe_runtime()}
    assert {"python", "node", "ffmpeg", "ffprobe", "database", "data_dir"} <= names


def test_database_description_hides_credentials():
    """依赖报告可能进日志与证据包，连接串必须被压缩成方言+文件名。"""
    described = runtime_env.describe_database(
        "postgresql+psycopg://user:secret@db.internal:5432/prod"
    )
    assert described == "postgresql"
    assert "secret" not in described
    assert "db.internal" not in described

    sqlite = runtime_env.describe_database("sqlite:///D:/data/dcc.db")
    assert sqlite == "sqlite:dcc.db"


def test_report_never_leaks_credentials(monkeypatch):
    blob = " ".join(
        f"{d.name} {d.detail} {d.fix_hint}" for d in runtime_env.probe_runtime()
    )
    assert "secret" not in blob
    assert "postgresql+psycopg" not in blob


def test_node_absent_is_not_fatal_for_core_service(tmp_path, monkeypatch):
    """Node 缺失只影响浏览器类能力，不应让核心服务判死不启动。"""
    _no_node_anywhere(monkeypatch, tmp_path)

    node = next(d for d in runtime_env.probe_runtime() if d.name == "node")

    assert node.ok is False
    assert node.required is False
