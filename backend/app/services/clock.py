"""可注入时钟。

租约与心跳的语义必须在测试里被确定性验证（T04 要求 20s/120s/15s 可验证），
所以生产代码不直接调用 ``datetime.now()``，而是走本模块的 Clock。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    """时间来源协议。"""

    def now(self) -> datetime:  # pragma: no cover - 协议声明
        ...


@dataclass
class SystemClock:
    """真实时钟（UTC，去掉时区信息以匹配库中 naive DateTime 列）。"""

    def now(self) -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass
class ManualClock:
    """测试时钟：显式推进，不依赖真实等待。"""

    _now: datetime
    _advances: list[float] = field(default_factory=list, repr=False)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> datetime:
        self._now = self._now + timedelta(seconds=seconds)
        self._advances.append(seconds)
        return self._now

    def set(self, moment: datetime) -> None:
        self._now = moment


__all__ = ["Clock", "SystemClock", "ManualClock"]
