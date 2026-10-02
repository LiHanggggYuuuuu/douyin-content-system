"""内容侧运维 API。

与本工程其他路由的区别：这里放的是**内容工程自家的存储运维**，既不读源、
也不碰业务语义。第一个成员是快照保留策略（默认 60 天）。

为什么单独一个命名空间
----------------------
``/api/v1/selection`` 有一条自我声明式守卫（见
``tests/test_source_eligibility.py::test_selection_namespace_exposes_only_one_write_endpoint``）：
「该命名空间唯一的写入口是 ``/sync``，不存在任何"改源"接口」。
保留策略确实是个写端点（删内容侧快照），把它塞进 ``/selection`` 会让那句
声明变成假的。因此放到这里，由命名本身表明"内容侧自家运维"。

两条与 ``/sync`` 一致的口径
---------------------------
1. **HTTP 200 不代表已完成业务动作**。执行接口默认 ``dry_run=true``，
   是否真的删除必须看返回体的 ``dry_run`` 字段。
2. **破坏性动作默认拒绝**。删除必须由调用方显式传 ``dry_run=false``；
   且当计划会删光所有快照时，服务层直接抛错拒绝执行。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from .. import config
from ..database import SessionLocal
from ..services.snapshot_retention import (
    DEFAULT_RETENTION_DAYS,
    RetentionError,
    apply_retention,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/maintenance", tags=["maintenance"])


def _retention_days(retention_days: int | None) -> int:
    """显式传参 > 配置默认值。传参只改变本次计算口径，不改系统设置。"""
    if retention_days is None:
        return int(getattr(config, "SELECTION_SNAPSHOT_RETENTION_DAYS",
                           DEFAULT_RETENTION_DAYS))
    return retention_days


def _retention_payload(outcome) -> dict[str, Any]:
    """保留策略的**统一**回报体：预览与执行两个端点必须共用这一个构造器。

    为什么不能各写各的：``auto_prune_enabled`` 是"策略状态"而不是"本次结果"，
    预览端点加了、执行端点忘了加，前端在执行后用返回值**整体覆盖**卡片数据，
    「自动清理」一栏就会从「已开启」翻成「未开启（手动触发）」——
    而配置其实一直没变。这不是显示瑕疵，是**破坏性动作之后给出误导性自报**：
    业主会以为手动清理把自动清理关掉了，转而去查一个不存在的配置问题。
    （2026-09-28 前端点测实测，见 P2 报告 §22。）
    """
    payload = outcome.as_dict()
    payload["auto_prune_enabled"] = bool(
        getattr(config, "SELECTION_SNAPSHOT_AUTO_PRUNE", False))
    return payload


@router.get("/snapshot-retention")
def preview_snapshot_retention(
    retention_days: int | None = Query(None, ge=0, le=3650),
) -> dict[str, Any]:
    """预览快照保留策略：**只计算、不写入**。

    回报每一份快照是留还是删、以及「为什么留」（``reason``）。
    这是决策入口 —— 先看清楚会删什么，再决定是否执行。
    """
    days = _retention_days(retention_days)
    with SessionLocal() as db:
        try:
            outcome = apply_retention(db, retention_days=days, dry_run=True)
        except RetentionError as exc:
            raise HTTPException(status_code=409, detail={
                "code": "RETENTION_REFUSED",
                "message": str(exc),
                "hint": "先修正保留天数，或检查快照表是否异常",
            }) from exc
    return _retention_payload(outcome)


@router.post("/snapshot-retention/prune")
def run_snapshot_retention(
    dry_run: bool = Query(True),
    retention_days: int | None = Query(None, ge=0, le=3650),
) -> dict[str, Any]:
    """执行快照保留策略。

    ``dry_run`` **默认为 true** —— 这个接口默认只回报计划、不删数据。
    真正删除必须显式传 ``dry_run=false``。
    """
    days = _retention_days(retention_days)
    with SessionLocal() as db:
        try:
            outcome = apply_retention(db, retention_days=days, dry_run=dry_run)
        except RetentionError as exc:
            raise HTTPException(status_code=409, detail={
                "code": "RETENTION_REFUSED",
                "message": str(exc),
                "hint": "拒绝执行是一次保护：计划删除全部快照时一律不执行",
            }) from exc
    payload = _retention_payload(outcome)
    payload["ok"] = True
    payload["note"] = (
        "HTTP 200 只表示本次调用已完成；是否真的删除请看 dry_run 字段"
    )
    return payload
