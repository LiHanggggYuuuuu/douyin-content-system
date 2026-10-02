"""运行时依赖探测（ENV-01）。

早期版本把 Node 与 agent-browser 的绝对路径写死在 ``config.py`` 与 ``start.sh``
里，机器上 Node 目录一升级（``22.22.2`` → ``22.22.2-3``）就静默失效，
表现为"功能突然不可用但没有任何提示"。

本模块把依赖发现改成**探测式**，并统一产出可展示的依赖报告：

* 找到 → ``ok=True``，``detail`` 给出实际路径或版本；
* 找不到 → ``ok=False``，``fix_hint`` 给出可执行的修复方式。

探测结果不缓存敏感信息，``database`` 只暴露方言与文件名，避免连接串进日志。
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

# 本机托管运行时的默认根目录；可用环境变量覆盖，便于换机或换版本
DEFAULT_NODE_ROOT = Path.home() / ".workbuddy" / "binaries" / "node" / "versions"

_DIGITS = re.compile(r"(\d+)")


def version_key(name: str):
    """版本目录排序键：``22.22.2-3`` 应排在 ``22.22.2`` 之后。

    用"数字段 + 后缀数字"组成元组，非数字名退化为 0，不抛异常。
    """
    parts = [int(n) for n in _DIGITS.findall(name)]
    if not parts:
        return (0,)
    return tuple(parts)


def _node_root() -> Path:
    override = os.getenv("WORKBUDDY_NODE_ROOT", "").strip()
    return Path(override) if override else DEFAULT_NODE_ROOT


def discover_node_bin() -> Path | None:
    """定位 node 可执行文件。

    优先级：显式 ``NODE_BIN``（存在才采用）→ 托管根目录下版本最高的 ``*/node.exe``
    → 系统 PATH。显式配置指向不存在的路径时会**回退**而不是直接失败，
    这正是旧实现出问题的地方。
    """
    explicit = os.getenv("NODE_BIN", "").strip()
    if explicit:
        path = Path(explicit)
        if path.exists():
            return path

    root = _node_root()
    if root.is_dir():
        candidates = sorted(
            (d / "node.exe" for d in root.iterdir() if d.is_dir() and (d / "node.exe").exists()),
            key=lambda p: version_key(p.parent.name),
        )
        if candidates:
            return candidates[-1]
        candidates = sorted(
            (d / "bin" / "node" for d in root.iterdir() if (d / "bin" / "node").exists()),
            key=lambda p: version_key(p.parent.parent.name),
        )
        if candidates:
            return candidates[-1]

    system = shutil.which("node") or shutil.which("node.exe")
    return Path(system) if system else None


def discover_agent_browser_js() -> Path | None:
    """定位 agent-browser 入口 JS。"""
    explicit = os.getenv("AGENT_BROWSER_JS", "").strip()
    if explicit:
        path = Path(explicit)
        if path.exists():
            return path

    root = _node_root()
    if root.is_dir():
        found = sorted(
            root.glob("*/node_modules/agent-browser/bin/agent-browser.js"),
            key=lambda p: version_key(p.parent.parent.parent.name),
        )
        if found:
            return found[-1]
        found = sorted(root.glob("*/node_modules/agent-browser/**/*.js"))
        if found:
            return found[0]
    return None


def _binary(name: str, env_key: str, *, extra: list[Path] | None = None) -> Path | None:
    explicit = os.getenv(env_key, "").strip()
    if explicit and Path(explicit).exists():
        return Path(explicit)
    for candidate in extra or []:
        if candidate.exists():
            return candidate
    system = shutil.which(name) or shutil.which(f"{name}.exe")
    return Path(system) if system else None


@dataclass(frozen=True)
class DependencyStatus:
    """单个依赖的探测结果。"""

    name: str
    ok: bool
    detail: str
    fix_hint: str = ""
    required: bool = True


def describe_database(url: str) -> str:
    """把连接串压缩成"方言:文件名"，**绝不**回显账号、密码或主机。

    依赖报告可能进日志、进页面、进验收证据包，所以这里必须只给最小信息。
    """
    dialect = url.split("://", 1)[0] if "://" in url else "unknown"
    dialect = dialect.split("+", 1)[0]
    if url.startswith("sqlite:///"):
        path = url[len("sqlite:///"):]
        name = path.rsplit("/", 1)[-1] or ":memory:"
        return f"{dialect}:{name}"
    return dialect


def _project_dir() -> Path:
    from .. import config
    return config.PROJECT_DIR


def probe_runtime() -> list[DependencyStatus]:
    """探测全部运行时依赖，返回可直接展示的报告。"""
    from .. import config

    report: list[DependencyStatus] = []

    # --- Python（本进程）
    report.append(DependencyStatus(
        name="python",
        ok=True,
        detail=f"{sys.version.split()[0]} @ {sys.executable}",
        required=True,
    ))

    # --- Node：仅浏览器类能力需要，缺失不判核心服务失败
    node = discover_node_bin()
    report.append(DependencyStatus(
        name="node",
        ok=node is not None,
        detail=str(node) if node else "未找到",
        fix_hint=("" if node else
                  "设置环境变量 NODE_BIN 指向 node.exe，或确认 "
                  f"{_node_root()} 下存在版本目录"),
        required=False,
    ))

    # --- agent-browser（抖音链接解析用）
    ab = discover_agent_browser_js()
    report.append(DependencyStatus(
        name="agent_browser",
        ok=ab is not None,
        detail=str(ab) if ab else "未找到",
        fix_hint=("" if ab else
                  "设置 AGENT_BROWSER_JS，或安装 agent-browser 后检查 "
                  "WORKBUDDY_NODE_ROOT 指向正确"),
        required=False,
    ))

    # --- FFmpeg / FFprobe
    tools = _project_dir() / "tools" / "ffmpeg"
    for name, env_key in (("ffmpeg", "FFMPEG_BIN"), ("ffprobe", "FFPROBE_BIN")):
        found = _binary(name, env_key,
                        extra=[tools / f"{name}.exe", tools / "bin" / f"{name}.exe"])
        report.append(DependencyStatus(
            name=name,
            ok=found is not None,
            detail=str(found) if found else "未找到",
            fix_hint=("" if found else
                      f"设置 {env_key} 指向 {name}.exe，或把可执行文件放到 {tools}"),
            required=True,
        ))

    # --- 数据目录可写
    data_dir = config.DATA_DIR
    writable = False
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        writable = True
    except OSError:
        writable = False
    report.append(DependencyStatus(
        name="data_dir",
        ok=writable,
        detail=str(data_dir),
        fix_hint=("" if writable else
                  "检查 DCC_DATA_DIR 指向的目录是否存在且当前用户可写"),
        required=True,
    ))

    # --- 数据库（脱敏：只给方言与文件名）
    try:
        detail = describe_database(config.DATABASE_URL)
        db_ok = True
        fix = ""
    except Exception:  # pragma: no cover - 配置异常兜底
        detail = "配置不可解析"
        db_ok = False
        fix = "检查 DATABASE_URL 配置"
    report.append(DependencyStatus(
        name="database",
        ok=db_ok,
        detail=detail,
        fix_hint=fix,
        required=True,
    ))

    return report


def required_failures() -> list[DependencyStatus]:
    return [d for d in probe_runtime() if d.required and not d.ok]


_CACHE: list[DependencyStatus] | None = None


def cached_report(*, refresh: bool = False) -> list[DependencyStatus]:
    global _CACHE
    if _CACHE is None or refresh:
        _CACHE = probe_runtime()
    return _CACHE


def reset_cache() -> None:
    global _CACHE
    _CACHE = None


__all__ = [
    "DEFAULT_NODE_ROOT",
    "DependencyStatus",
    "cached_report",
    "describe_database",
    "discover_agent_browser_js",
    "discover_node_bin",
    "probe_runtime",
    "required_failures",
    "reset_cache",
    "version_key",
]
