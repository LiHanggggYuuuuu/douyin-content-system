"""资源并发闸门（T35）。

自用单机的资源假设很窄：编码/渲染这类重任务同时只能跑 **1** 个，
IO 类（下载、抽帧、校验）最多 **2** 个。超出的任务进入队列等待，
不是被拒绝也不是被丢弃 —— 队列顺序即提交顺序。

计数判定与入队在同一把锁内完成，避免并发提交时两个任务都看到"还有空位"。
"""
from __future__ import annotations

import threading
from collections import deque

MAX_HEAVY_TASKS = 1
MAX_IO_TASKS = 2

RUNNING = "RUNNING"
QUEUED = "QUEUED"

_LIMITS = {"heavy": MAX_HEAVY_TASKS, "io": MAX_IO_TASKS}


class ResourceLimiter:
    """按类别限制并发的任务闸门。"""

    def __init__(self, limits: dict[str, int] | None = None) -> None:
        self._limits = dict(limits or _LIMITS)
        self._lock = threading.RLock()
        self._running: dict[str, list[str]] = {k: [] for k in self._limits}
        self._queued: dict[str, deque[str]] = {k: deque() for k in self._limits}

    # ----------------------------------------------------------- 内部
    def _check_kind(self, kind: str) -> None:
        if kind not in self._limits:
            raise ValueError(f"未登记的任务类别: {kind!r}")

    # ----------------------------------------------------------- 提交
    def submit(self, kind: str, task_id: str) -> str:
        """尝试运行；超出上限则入队。重复提交同一任务不重复计数。"""
        self._check_kind(kind)
        with self._lock:
            if task_id in self._running[kind]:
                return RUNNING
            if task_id in self._queued[kind]:
                return QUEUED
            if len(self._running[kind]) < self._limits[kind]:
                self._running[kind].append(task_id)
                return RUNNING
            self._queued[kind].append(task_id)
            return QUEUED

    def release(self, kind: str, task_id: str) -> str | None:
        """释放一个正在运行的任务，并把队首任务提升为运行；返回被提升的任务 id。"""
        self._check_kind(kind)
        with self._lock:
            if task_id in self._running[kind]:
                self._running[kind].remove(task_id)
            if len(self._running[kind]) < self._limits[kind] and self._queued[kind]:
                promoted = self._queued[kind].popleft()
                self._running[kind].append(promoted)
                return promoted
            return None

    def remove(self, kind: str, task_id: str) -> bool:
        """把任务从队列中移除（用户取消排队任务时使用）。"""
        self._check_kind(kind)
        with self._lock:
            if task_id in self._queued[kind]:
                self._queued[kind].remove(task_id)
                return True
            return False

    # ----------------------------------------------------------- 观测
    def active(self, kind: str) -> int:
        self._check_kind(kind)
        with self._lock:
            return len(self._running[kind])

    def queued(self, kind: str) -> list[str]:
        self._check_kind(kind)
        with self._lock:
            return list(self._queued[kind])

    def running(self, kind: str) -> list[str]:
        self._check_kind(kind)
        with self._lock:
            return list(self._running[kind])

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {
                kind: {"running": len(self._running[kind]),
                       "queued": len(self._queued[kind])}
                for kind in self._limits
            }


__all__ = [
    "MAX_HEAVY_TASKS",
    "MAX_IO_TASKS",
    "RUNNING",
    "QUEUED",
    "ResourceLimiter",
]
