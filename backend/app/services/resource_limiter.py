"""资源并发闸门（T35）。

自用单机的资源假设很窄：编码/渲染这类重任务同时只能跑 **1** 个，
IO 类（下载、抽帧、校验）最多 **2** 个。超出的任务进入队列等待，
不是被拒绝也不是被丢弃 —— 队列顺序即提交顺序。

计数判定与入队在同一把锁内完成，避免并发提交时两个任务都看到"还有空位"。

内存压力：**暂停**，不是失败
----------------------------
T35 原文末句：「……**模拟高内存压力**。……**资源不足暂停/失败有说明**，
**不导致源素材或数据库损坏**。」

本机的口径（已与业主确认）：

* 内存不足时**不认领该重任务**，让它**留在队列里**（复用既有 ``QUEUED``），
  并**记下原因** —— 这就是"暂停"。**不新增错误码**：
  契约 §12 是 13 行、与 ``job_errors.RETRY_POLICY`` 一字不差 1:1，
  往里塞一条内存类码会同时破坏这两处（而且"暂停"本来就不是"失败"）。
* 判定只用**可用内存**这一个量，且**取不到就如实当"未知"**（``None``）——
  未知时**不拦**（把"没法量"当成"不足"是另一种撒谎）。
* 阈值是**本机工程默认、可在设置里调整并记录**（``DCC_MEMORY_RESERVE_MB``），
  与契约 §14 对磁盘的措辞同源：「阈值是首版本机工程默认，可在设置中调整并记录，
  **不是平台要求**」。

⚠️ 内存闸门只作用于 ``heavy``：IO 类任务占用小（下载/抽帧），
把它一起停掉会让"内存一紧张就什么都干不了"，反而更难恢复。
"""
from __future__ import annotations

import os
import threading
from collections import deque
from datetime import datetime, timezone

MAX_HEAVY_TASKS = 1
MAX_IO_TASKS = 2

RUNNING = "RUNNING"
QUEUED = "QUEUED"

#: 内存保留额（**本机工程默认**，不是平台要求）。可用内存低于它就暂停重任务。
DEFAULT_MEMORY_RESERVE_MB = 1024
#: 用设置覆盖保留额的环境变量名。
ENV_MEMORY_RESERVE_MB = "DCC_MEMORY_RESERVE_MB"

_LIMITS = {"heavy": MAX_HEAVY_TASKS, "io": MAX_IO_TASKS}


# --------------------------------------------------------------- 内存探针
def available_memory_bytes() -> int | None:
    """本机当前**可用物理内存**（字节）。取不到 ⇒ ``None``（**未知**，不是 0）。

    零新依赖：Windows 走 ``GlobalMemoryStatusEx``，Linux 读 ``/proc/meminfo``。
    其它平台 / 调用失败 ⇒ ``None``，由调用方按"未知"处理。

    ⚠️ 刻意**不返回 0** 兜底：0 会被读成"内存彻底耗尽"从而把重任务全停掉 ——
    一个探针的失败不该演变成产线停摆（"未知记 ``null`` 不记 0"的同一件事）。
    """
    try:
        if os.name == "nt":
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = _MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return None
            return int(st.ullAvailPhys)

        meminfo = "/proc/meminfo"
        if os.path.exists(meminfo):
            with open(meminfo, encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) * 1024
        return None
    except Exception:  # noqa: BLE001 - 探针失败 = 未知，绝不让它把闸门带崩
        return None


def _resolve_reserve_bytes(raw_mb: str | None) -> tuple[int, str]:
    """把设置里的 MB 值解析成字节；返回 ``(字节, 来源说明)``。

    配错了就退回出厂默认，**不静默变成 0**（0 会让闸门恒假）。
    """
    text = (raw_mb or "").strip()
    if not text:
        return DEFAULT_MEMORY_RESERVE_MB * 1024 * 1024, "default"
    try:
        mb = int(text)
    except ValueError:
        return DEFAULT_MEMORY_RESERVE_MB * 1024 * 1024, f"invalid:{text!r}"
    if mb <= 0:
        return DEFAULT_MEMORY_RESERVE_MB * 1024 * 1024, f"invalid:{text!r}"
    return mb * 1024 * 1024, f"env:{ENV_MEMORY_RESERVE_MB}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ResourceLimiter:
    """按类别限制并发的任务闸门（含内存压力下的**暂停**）。"""

    def __init__(self, limits: dict[str, int] | None = None, *,
                 memory_probe=None, memory_reserve_bytes: int | None = None,
                 guard_memory: bool = True) -> None:
        self._limits = dict(limits or _LIMITS)
        self._lock = threading.RLock()
        self._running: dict[str, list[str]] = {k: [] for k in self._limits}
        self._queued: dict[str, deque[str]] = {k: deque() for k in self._limits}
        self._guard_memory = bool(guard_memory)
        self._memory_probe = memory_probe or available_memory_bytes
        if memory_reserve_bytes is None:
            memory_reserve_bytes, source = _resolve_reserve_bytes(
                os.getenv(ENV_MEMORY_RESERVE_MB))
        else:
            source = "explicit"
        self._memory_reserve = int(memory_reserve_bytes)
        self._memory_source = source
        #: ``job_id -> {reason, available_bytes, reserve_bytes, kind, at}``（暂停说明）
        self._paused: dict[str, dict] = {}

    # ----------------------------------------------------------- 内部
    def _check_kind(self, kind: str) -> None:
        if kind not in self._limits:
            raise ValueError(f"未登记的任务类别: {kind!r}")

    def _note_pause(self, kind: str, task_id: str, reason: str,
                    available: int | None) -> None:
        self._paused[task_id] = {
            "reason": reason, "kind": kind, "at": _now_iso(),
            "available_bytes": available, "reserve_bytes": self._memory_reserve,
        }

    def _memory_ok(self) -> tuple[bool, int | None]:
        """``(是否放行, 可用字节)``；可用量为 ``None``（未知）时**放行**。

        ⚠️ 异常在**这里**兜，不只兜在出厂探针里：注入的探针（设置里的自定义探针、
        测试替身）炸掉也必须退化成"未知 ⇒ 放行"。否则一个探针的实现细节
        就能把整条产线停掉 —— 那正是本条要防的事。
        """
        if not self._guard_memory:
            return True, None
        try:
            avail = self._memory_probe()
        except Exception:  # noqa: BLE001 - 探针失败 = 未知，绝不让它把闸门带崩
            return True, None
        if avail is None:
            return True, None
        return int(avail) >= self._memory_reserve, int(avail)

    # ----------------------------------------------------------- 提交
    def submit(self, kind: str, task_id: str) -> str:
        """尝试运行；超出上限或内存不足则**排队**。重复提交同一任务不重复计数。

        内存不足时额外**记下原因**（``pause_reason`` / ``snapshot()`` 可读）——
        "排着队但没人知道为什么"正是 T35 要挡的那种状态。
        """
        self._check_kind(kind)
        with self._lock:
            if task_id in self._running[kind]:
                return RUNNING
            if task_id in self._queued[kind]:
                return QUEUED

            if kind == "heavy":
                ok, avail = self._memory_ok()
                if not ok:
                    # ⚠️ **刻意不进 ``_queued``**：这个任务等的不是"运行槽位"，是内存。
                    #    而且 worker 每次派活失败都会 ``remove`` 一次（它按 store 的队列
                    #    说话，闸门这边不留残影）—— 若把暂停任务塞进 ``_queued``，
                    #    那条 ``remove`` 会顺手把**暂停说明**一起抹掉，
                    #    于是"排着队但没人知道为什么"，正是本条要挡的。
                    self._note_pause(
                        kind, task_id,
                        f"内存不足，暂停该重任务：可用 {avail // (1024 * 1024)} MiB "
                        f"< 保留 {self._memory_reserve // (1024 * 1024)} MiB",
                        avail)
                    return QUEUED

            if len(self._running[kind]) < self._limits[kind]:
                self._running[kind].append(task_id)
                self._paused.pop(task_id, None)      # 放行了，暂停说明就该消失
                return RUNNING
            # 槽位已满：**排队**（顺序即提交顺序）。这不是"暂停"，不记原因 ——
            # "谁在等槽位"由作业表里的 ``QUEUED`` 行回答，闸门只回答"槽位满没满"。
            self._queued[kind].append(task_id)
            return QUEUED

    def release(self, kind: str, task_id: str) -> str | None:
        """释放一个正在运行的任务，并把队首任务提升为运行；返回被提升的任务 id。"""
        self._check_kind(kind)
        with self._lock:
            if task_id in self._running[kind]:
                self._running[kind].remove(task_id)
            self._paused.pop(task_id, None)
            if len(self._running[kind]) < self._limits[kind] and self._queued[kind]:
                promoted = self._queued[kind].popleft()
                self._running[kind].append(promoted)
                self._paused.pop(promoted, None)
                return promoted
            return None

    def remove(self, kind: str, task_id: str) -> bool:
        """把任务从队列中移除（用户取消排队任务时使用）。"""
        self._check_kind(kind)
        with self._lock:
            if task_id in self._queued[kind]:
                self._queued[kind].remove(task_id)
                self._paused.pop(task_id, None)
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

    def pause_reason(self, task_id: str) -> dict | None:
        """这个任务为什么没在跑（``None`` ⇒ 不是被暂停，只是还没轮到）。"""
        with self._lock:
            note = self._paused.get(task_id)
            return dict(note) if note else None

    def memory_state(self) -> dict:
        """内存闸门的当前状态（**可被外部观测**，不是只写在报告里）。"""
        with self._lock:
            ok, avail = self._memory_ok()
            return {
                "guard_enabled": self._guard_memory,
                "available_bytes": avail,
                "reserve_bytes": self._memory_reserve,
                "reserve_mb": self._memory_reserve // (1024 * 1024),
                "reserve_source": self._memory_source,
                "within_reserve": ok,
                "unknown": avail is None,
            }

    def snapshot(self) -> dict:
        with self._lock:
            snap: dict = {
                kind: {"running": len(self._running[kind]),
                       "queued": len(self._queued[kind])}
                for kind in self._limits
            }
            # 「暂停说明」：谁没在跑、为什么。T35 的"资源不足……**有说明**"就落在这里。
            snap["paused"] = dict(self._paused)
            return snap


__all__ = [
    "DEFAULT_MEMORY_RESERVE_MB",
    "ENV_MEMORY_RESERVE_MB",
    "MAX_HEAVY_TASKS",
    "MAX_IO_TASKS",
    "RUNNING",
    "QUEUED",
    "ResourceLimiter",
    "available_memory_bytes",
]
