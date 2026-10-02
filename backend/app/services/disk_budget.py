"""磁盘预检（契约 §14）。

三条硬规则：

1. **分别按目标卷估算**新增写入 E，已存在文件不重复计入；
2. 保留余量 ``R = max(2GiB, 卷容量的 5%)``，只有 ``free >= E + R`` 才允许开始；
3. **无法估算就必须要求人工确认**空间预算 —— 宁可停下来问，不要写到一半失败。

压缩输出按 ``配置码率 × 时长 ÷ 8`` 再乘 1.2 的余量；未知过程按最坏中间格式估算。
阈值是首版本机工程默认值，可在设置中调整并需记录，不是平台要求。
"""
from __future__ import annotations

import errno
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

GIB = 1024 ** 3
MIB = 1024 ** 2

# 首版默认阈值（可在设置中调整）
DEFAULT_RESERVE_FLOOR_BYTES = 2 * GIB
DEFAULT_RESERVE_RATIO = 0.05
DEFAULT_OUTPUT_MARGIN = 0.2

# 未知过程的"最坏中间格式"字节率（ProRes 422 HQ 1080p 量级）
WORST_CASE_INTERMEDIATE_KBPS = 220_000

# 磁盘写满：POSIX ENOSPC/EDQUOT + Windows 112 (ERROR_DISK_FULL)
_DISK_LOW_ERRNOS: set[int] = {errno.ENOSPC, 112}
for _name in ("EDQUOT", "ENOSPC"):
    _code = getattr(errno, _name, None)
    if isinstance(_code, int):
        _DISK_LOW_ERRNOS.add(_code)


# --------------------------------------------------------------- 估算
def reserve_bytes(volume_capacity_bytes: int, *,
                  floor_bytes: int = DEFAULT_RESERVE_FLOOR_BYTES,
                  ratio: float = DEFAULT_RESERVE_RATIO) -> int:
    """保留余量 R = max(下限, 卷容量 × 比例)。"""
    return max(int(floor_bytes), int(volume_capacity_bytes * ratio))


def estimate_output_bytes(bitrate_kbps: int, duration_seconds: float, *,
                          margin: float = DEFAULT_OUTPUT_MARGIN) -> int:
    """压缩输出估算：码率 × 时长 ÷ 8，再加余量。"""
    raw = bitrate_kbps * 1000 * duration_seconds / 8
    return int(raw * (1 + margin))


def estimate_intermediate_bytes(duration_seconds: float, *,
                                worst_case_kbps: int = WORST_CASE_INTERMEDIATE_KBPS
                                ) -> int:
    """无法确定过程时，按最坏中间格式估算（故意保守）。"""
    return int(worst_case_kbps * 1000 * duration_seconds / 8)


# --------------------------------------------------------------- 计划
@dataclass
class DiskPlan:
    """一次作业的新增写入预算。"""

    _items: list[tuple[str, int]] = field(default_factory=list, repr=False)
    _skipped: list[str] = field(default_factory=list, repr=False)
    needs_manual_confirmation: bool = False

    def add(self, label: str, byte_count: int, *, path: Path | str | None = None) -> None:
        """登记一项已知大小的新增写入；``path`` 已存在则跳过（不重复计）。"""
        if path is not None and Path(path).exists():
            self._skipped.append(label)
            return
        self._items.append((label, max(0, int(byte_count))))

    def add_unestimable(self, label: str) -> None:
        """登记无法估算的步骤：要求人工确认空间预算。"""
        self._items.append((label, 0))
        self.needs_manual_confirmation = True

    @property
    def new_write_bytes(self) -> int:
        return sum(size for _, size in self._items)

    @property
    def items(self) -> tuple[tuple[str, int], ...]:
        return tuple(self._items)

    @property
    def skipped_existing(self) -> tuple[str, ...]:
        return tuple(self._skipped)


@dataclass(frozen=True)
class DiskDecision:
    ok: bool
    required_bytes: int
    reserve_bytes: int
    shortfall_bytes: int
    requires_manual_confirmation: bool = False


def plan_check(free_bytes: int, plan: DiskPlan, volume_capacity_bytes: int, *,
               floor_bytes: int = DEFAULT_RESERVE_FLOOR_BYTES,
               ratio: float = DEFAULT_RESERVE_RATIO) -> DiskDecision:
    """判定是否可以开始。空间不足或存在无法估算的步骤都不放行。"""
    required = plan.new_write_bytes
    reserve = reserve_bytes(volume_capacity_bytes, floor_bytes=floor_bytes, ratio=ratio)
    threshold = required + reserve
    shortfall = max(0, threshold - free_bytes)
    ok = (not plan.needs_manual_confirmation) and shortfall == 0
    return DiskDecision(
        ok=ok,
        required_bytes=required,
        reserve_bytes=reserve,
        shortfall_bytes=shortfall,
        requires_manual_confirmation=plan.needs_manual_confirmation,
    )


# --------------------------------------------------------------- 运行中失败
def is_no_space_error(exc: BaseException | None) -> bool:
    """判断异常链上是否存在"空间不足"。

    运行中的实际写入失败仍按 DISK_LOW 处理，因此需要能穿透 ffmpeg / 子进程
    包装抛出的外层异常。
    """
    seen: set[int] = set()
    cursor: BaseException | None = exc
    while cursor is not None and id(cursor) not in seen:
        seen.add(id(cursor))
        code = getattr(cursor, "errno", None)
        if isinstance(code, int) and code in _DISK_LOW_ERRNOS:
            return True
        for arg in getattr(cursor, "args", ()) or ():
            if isinstance(arg, int) and arg in _DISK_LOW_ERRNOS:
                return True
        for arg in getattr(cursor, "args", ()) or ():
            if isinstance(arg, OSError) and is_no_space_error(arg):
                return True
        cursor = cursor.__cause__ or cursor.__context__
    return False


__all__ = [
    "GIB",
    "MIB",
    "DEFAULT_OUTPUT_MARGIN",
    "DEFAULT_RESERVE_FLOOR_BYTES",
    "DEFAULT_RESERVE_RATIO",
    "WORST_CASE_INTERMEDIATE_KBPS",
    "DiskPlan",
    "DiskDecision",
    "estimate_intermediate_bytes",
    "estimate_output_bytes",
    "is_no_space_error",
    "plan_check",
    "reserve_bytes",
]
