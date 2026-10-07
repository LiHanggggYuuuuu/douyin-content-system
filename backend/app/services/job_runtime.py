"""当前进程里那个「作业执行循环」的句柄（供健康检查与 API 读取）。

为什么不放 `app.state`：`api/health.py` 需要在**不 import `main`** 的前提下读到它
（否则 `main` → `api.health` → `main` 成环，且 FastAPI 的 lifespan 与路由注册顺序
会让这个环在某些导入路径下真的炸）。所以用这个极小的模块级注册表：
`main.lifespan` 启动时 `register(...)`、关闭时 `unregister()`。

为什么要有它，而不是"报告里写一句执行循环已启动"：
P1.3 把作业中心的底座实现了，但**接线**一直缺着 —— 结果是
`/api/v1/jobs` 永远空、作业中心页面永远"暂无任务"，
而真正干活的是另一套**进程内** `task_queue`。
一个"跑了但看不出来"的循环，和没跑是一样的；所以这里让它**可观测**：
健康检查直接读它的存活状态，页面/脚本可以据此判断"异步作业到底会不会被推进"。
"""
from __future__ import annotations

import os
import threading
from datetime import datetime, timezone
from typing import Any

from .job_store import LEASE_SECONDS, SCAN_SECONDS, JobStore

_lock = threading.Lock()
_state: dict[str, Any] = {
    "registered": False,
    "running": False,
    "types": [],
    "started_at": None,
    "enabled_by_config": None,
}


def _env_seconds(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        # 配错了就退回契约值，不静默变成 0（scan=0 会变成**忙轮询**，
        # 把一个"省电"的开关写成"烧 CPU"，且症状是"机器变慢"而不是报错）。
        return default


def get_store() -> JobStore:
    """进程内共享的 `JobStore`（无状态，但复用一份可避免各处重复装配）。

    `scan_seconds` 与 `lease_seconds` 允许用环境变量覆盖，**在调用时读**而不是
    在 import 时读：测试要把扫描间隔压到 1s 才能不靠 sleep 15s 等结果，
    而 import 期求值会让 monkeypatch 失效（本项目已有这类教训）。
    """
    global _store
    with _lock:
        if _store is None:
            from ..database import SessionLocal
            _store = JobStore(
                SessionLocal,
                lease_seconds=_env_seconds("DCC_JOB_LEASE_SECONDS", LEASE_SECONDS),
                scan_seconds=_env_seconds("DCC_JOB_SCAN_SECONDS", SCAN_SECONDS),
            )
        return _store


def reset_store() -> None:
    """丢弃已装配的 store（仅供测试；生产没有调用点）。"""
    global _store
    with _lock:
        _store = None


_store: JobStore | None = None


# --------------------------------------------------------------- 资源闸门
_limiter: Any = None


def attach_limiter(limiter: Any) -> None:
    """把进程里那个资源闸门挂上来（``None`` = 摘掉）。

    为什么不像 worker 那样塞进 ``_state``：闸门的快照是**活的**
    （可用内存每秒都在变），必须**每次读时问它**，不能注册时抓一份快照存着 ——
    存下来的那份会以"冻结的那一刻"回答所有后续提问。
    """
    global _limiter
    with _lock:
        _limiter = limiter


def limiter_snapshot() -> dict | None:
    """闸门当前状态（没挂闸门 ⇒ ``None``，不编一份假的）。"""
    with _lock:
        limiter = _limiter
    if limiter is None:
        return None
    return {"gate": limiter.snapshot(), "memory": limiter.memory_state()}


def reset_limiter() -> None:
    """仅供测试：摘掉已挂的闸门。"""
    attach_limiter(None)


def register(worker: Any, *, types: list[str], enabled_by_config: bool) -> None:
    with _lock:
        _state.update({
            "registered": True,
            "running": bool(worker is not None and worker.is_running),
            "types": sorted(types),
            "started_at": (datetime.now(timezone.utc).isoformat(timespec="seconds")
                           if worker is not None and worker.is_running else None),
            "enabled_by_config": bool(enabled_by_config),
        })


def touch(worker: Any) -> None:
    """刷新"是否在跑"（循环线程可能刚刚开始/已经退出）。"""
    with _lock:
        if _state["registered"]:
            _state["running"] = bool(worker is not None and worker.is_running)


def unregister() -> None:
    with _lock:
        _state.update({"registered": False, "running": False, "types": [],
                       "started_at": None, "enabled_by_config": None})


def snapshot() -> dict[str, Any]:
    with _lock:
        return dict(_state)


__all__ = ["attach_limiter", "get_store", "limiter_snapshot", "register",
           "reset_limiter", "reset_store", "snapshot", "touch", "unregister"]
