"""选品快照保留策略（默认 60 天）。

为什么需要
----------
``selection_snapshots`` / ``selection_items`` 是**不可变**的：每同步一轮就整份留档
（1156 条 × 每轮）。这是"快照不可变 + 幂等"设计的必然结果，不是缺陷，但会随
同步次数**线性增长**——长期跑下去，光是历史快照就会占满磁盘，而其中绝大多数
已经没有业务价值。

本模块提供**有保护的**清理：默认保留 60 天，并且**永不删除**下面任何一类快照。

不可删除集（保护原因，按判定优先级排列）
----------------------------------------
1. ``LATEST_SUCCESS_POINTER`` —— 最新成功指针指向的快照。
   它是"当前真相"，删掉等于把工作台的眼睛挖掉。
2. ``REFERENCED_BY_RESEARCH_TASK`` —— 被研究任务冻结引用的快照。
   ``research_tasks.selection_snapshot_id`` 是**功能性依赖**：任务要复现/重跑，
   必须能取回当时的选品条目。删了快照，任务就成了无法复现的空壳。
3. ``REFERENCED_BY_ACTIVE_RUN`` —— 仍在 RUNNING 的同步轮次产出的快照。
   本轮还没结束就去删它自己的产物，是自伤。
4. ``NEWEST_SNAPSHOT`` —— 按 ``captured_at`` 最新的那一份（安全网，见下）。
5. ``WITHIN_RETENTION_WINDOW`` —— 落在保留窗口内的快照。

**安全网说明**：如果系统长期没有同步（比如停了一个季度），指针可能为空、
研究任务也可能为零，此时窗口外的快照会被全部判定为可删——那会把库清空。
因此第 4 条无条件保留"最新一份"，保证任何情况下**库中至少留有一份快照**。

允许悬空、但会如实报告的两类引用
--------------------------------
这两类是**审计留痕**，其行内的判定结论（`allowed` / `reason_code` / `checked_at`）
本身就是完整信息，快照 id 只是"当时看的是哪份数据"的溯源线索。删掉快照后
引用会悬空，本模块**不修改审计行**，只把悬空数量算出来报告：

- ``production_gate_checks.snapshot_id``
- ``selection_sync_runs.snapshot_id``

必须清空的一类引用
------------------
``source_product_links.last_snapshot_id`` 是**活的运行态指针**，且经
``GET /api/v1/selection/links`` 直接暴露给前端。悬空指针会让界面显示一个
指向已删除快照的 id——这是"看起来正常但其实是错的"，比报错更危险。
因此对被清理的快照，这里会把这些指针**置空**并报告条数。
（记录是否在场由 ``present`` / ``absent_since`` / ``last_seen_at`` 承载，
置空 ``last_snapshot_id`` 不损失业务语义。）

自动执行
--------
``SELECTION_SNAPSHOT_AUTO_PRUNE`` **默认开启**（业主 2026-09-17 决定：60 天窗口，
系统已常态投产，不应依赖人工记得来点一下）。开启是安全的，因为有三重保险：
保护集（最新成功指针 / 研究任务引用 / 运行中轮次）、**至少保留一份**的兜底、
以及"只在整轮成功同步已提交之后执行、失败不回滚同步"的时序。

人工入口依然保留，用于**先看清再决定**：
``GET  /api/v1/maintenance/snapshot-retention`` 预览、
``POST /api/v1/maintenance/snapshot-retention/prune`` 执行（``dry_run`` 默认 true）。
设 ``SELECTION_SNAPSHOT_AUTO_PRUNE=0`` 可临时关闭自动执行。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select, update

from ..models import (
    ProductionGateCheck,
    ResearchTask,
    SelectionItem,
    SelectionSnapshot,
    SelectionSyncRun,
    SelectionSyncState,
    SourceProductLink,
)

logger = logging.getLogger(__name__)

# 默认保留窗口。契约未规定具体天数，60 天由业主 2026-09-17 指定。
DEFAULT_RETENTION_DAYS = 60

# 保护原因码（外部可见，勿随意改名——前端与报告会引用）
KEEP_LATEST_POINTER = "LATEST_SUCCESS_POINTER"
KEEP_RESEARCH_TASK = "REFERENCED_BY_RESEARCH_TASK"
KEEP_ACTIVE_RUN = "REFERENCED_BY_ACTIVE_RUN"
KEEP_NEWEST = "NEWEST_SNAPSHOT"
KEEP_IN_WINDOW = "WITHIN_RETENTION_WINDOW"

ACTION_KEEP = "KEEP"
ACTION_PRUNE = "PRUNE"

_RUNNING = "RUNNING"


class RetentionError(RuntimeError):
    """保留策略拒绝执行（保护性失败）。"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class SnapshotDecision:
    """单份快照的处置决定。``reason`` 仅在 ``action == KEEP`` 时有意义。"""

    snapshot_id: str
    captured_at: datetime
    is_complete: bool
    item_count: int
    age_days: int
    action: str
    reason: str | None

    def as_dict(self) -> dict:
        return {
            "snapshot_id": self.snapshot_id,
            "captured_at": self.captured_at.isoformat(),
            "is_complete": self.is_complete,
            "item_count": self.item_count,
            "age_days": self.age_days,
            "action": self.action,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RetentionOutcome:
    """一次保留策略计算/执行的结果。``dry_run`` 为真时**未做任何写入**。"""

    retention_days: int
    cutoff: datetime
    evaluated_at: datetime
    dry_run: bool
    total_snapshots: int
    keep_count: int
    prune_count: int
    items_pruned: int
    snapshots_pruned: int
    links_unpinned: int
    dangling_gate_check_refs: int
    dangling_run_refs: int
    keep_reasons: dict
    decisions: tuple

    def as_dict(self) -> dict:
        return {
            "retention_days": self.retention_days,
            "cutoff": self.cutoff.isoformat(),
            "evaluated_at": self.evaluated_at.isoformat(),
            "dry_run": self.dry_run,
            "total_snapshots": self.total_snapshots,
            "keep_count": self.keep_count,
            "prune_count": self.prune_count,
            "items_pruned": self.items_pruned,
            "snapshots_pruned": self.snapshots_pruned,
            "links_unpinned": self.links_unpinned,
            "dangling_gate_check_refs": self.dangling_gate_check_refs,
            "dangling_run_refs": self.dangling_run_refs,
            "keep_reasons": dict(self.keep_reasons),
            "decisions": [d.as_dict() for d in self.decisions],
            "note": (
                "dry_run=true 只做计算，未删除任何数据；真正删除请显式传 dry_run=false"
            ),
        }


# --------------------------------------------------------------------- 计划

def plan_retention(
    db,
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
) -> tuple[list[SnapshotDecision], datetime, datetime]:
    """只读计算每份快照的处置，返回 ``(decisions, cutoff, evaluated_at)``。"""
    if retention_days < 0:
        raise RetentionError(f"保留天数不得为负：{retention_days}")

    evaluated_at = now or _utcnow()
    cutoff = evaluated_at - timedelta(days=retention_days)

    snaps = db.execute(
        select(SelectionSnapshot).order_by(SelectionSnapshot.captured_at)
    ).scalars().all()

    if not snaps:
        return [], cutoff, evaluated_at

    # 保护集：最新成功指针
    pointer_ids = {
        sid
        for (sid,) in db.execute(
            select(SelectionSyncState.latest_success_snapshot_id).where(
                SelectionSyncState.latest_success_snapshot_id.is_not(None)
            )
        ).all()
    }

    # 保护集：研究任务冻结引用
    task_refs = {
        sid
        for (sid,) in db.execute(
            select(ResearchTask.selection_snapshot_id).where(
                ResearchTask.selection_snapshot_id.is_not(None)
            )
        ).all()
    }

    # 保护集：仍在运行轮次的产物
    active_refs = {
        sid
        for (sid,) in db.execute(
            select(SelectionSyncRun.snapshot_id).where(
                SelectionSyncRun.status == _RUNNING,
                SelectionSyncRun.snapshot_id.is_not(None),
            )
        ).all()
    }

    newest_id = snaps[-1].id  # 已按 captured_at 升序

    # 条目数一次查完，避免 N+1
    counts = dict(
        db.execute(
            select(SelectionItem.snapshot_id, func.count())
            .group_by(SelectionItem.snapshot_id)
        ).all()
    )

    decisions: list[SnapshotDecision] = []
    for snap in snaps:
        age_days = max(0, (evaluated_at - snap.captured_at).days)
        item_count = int(counts.get(snap.id, 0))

        reason: str | None = None
        if snap.id in pointer_ids:
            reason = KEEP_LATEST_POINTER
        elif snap.id in task_refs:
            reason = KEEP_RESEARCH_TASK
        elif snap.id in active_refs:
            reason = KEEP_ACTIVE_RUN
        elif snap.captured_at >= cutoff:
            # 窗口内优先报"在窗口内"——比"它恰好是最新一份"更有信息量。
            # NEWEST 只用于窗口外兜底（见下）。
            reason = KEEP_IN_WINDOW
        elif snap.id == newest_id:
            reason = KEEP_NEWEST

        decisions.append(SnapshotDecision(
            snapshot_id=snap.id,
            captured_at=snap.captured_at,
            is_complete=bool(snap.is_complete),
            item_count=item_count,
            age_days=age_days,
            action=ACTION_KEEP if reason else ACTION_PRUNE,
            reason=reason,
        ))
    return decisions, cutoff, evaluated_at


# --------------------------------------------------------------------- 执行

def apply_retention(
    db,
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
    dry_run: bool = True,
) -> RetentionOutcome:
    """计算并（在 ``dry_run=False`` 时）执行清理。

    ``dry_run=True``（默认）**不产生任何写入**——只回报"将会删什么"。
    """
    decisions, cutoff, evaluated_at = plan_retention(
        db, retention_days=retention_days, now=now
    )

    prune_ids = [d.snapshot_id for d in decisions if d.action == ACTION_PRUNE]
    keep_reasons: dict[str, int] = {}
    for d in decisions:
        if d.reason:
            keep_reasons[d.reason] = keep_reasons.get(d.reason, 0) + 1

    # 防御性兜底（当前不可达，因为 NEWEST 已保证至少留一份）。
    # 保留它的意义在于：若将来有人改动保护规则、误删 NEWEST 那条分支，
    # 这里会**先抛出**而不是静默把库清空 —— 破坏性动作宁可失败。
    if prune_ids and len(prune_ids) == len(decisions):
        raise RetentionError(
            "拒绝执行：本次计划将删除全部快照（可能是保留天数配置错误或时间基准错误）"
        )

    items_pruned = sum(d.item_count for d in decisions if d.action == ACTION_PRUNE)
    links_unpinned = 0
    dangling_gates = 0
    dangling_runs = 0
    snapshots_pruned = 0

    if prune_ids and not dry_run:
        # 悬空引用（先算，删完就算不出来了）
        dangling_gates = int(db.execute(
            select(func.count()).select_from(ProductionGateCheck).where(
                ProductionGateCheck.snapshot_id.in_(prune_ids)
            )
        ).scalar() or 0)
        dangling_runs = int(db.execute(
            select(func.count()).select_from(SelectionSyncRun).where(
                SelectionSyncRun.snapshot_id.in_(prune_ids)
            )
        ).scalar() or 0)

        # 活指针置空：挂在已删快照上的 last_snapshot_id 会让界面显示假 id
        links_unpinned = int(db.execute(
            update(SourceProductLink)
            .where(SourceProductLink.last_snapshot_id.in_(prune_ids))
            .values(last_snapshot_id=None)
        ).rowcount or 0)

        # 先子后父（FK 虽为 CASCADE，显式删除才能在两类后端上行为一致）
        db.execute(delete(SelectionItem).where(SelectionItem.snapshot_id.in_(prune_ids)))
        snapshots_pruned = int(db.execute(
            delete(SelectionSnapshot).where(SelectionSnapshot.id.in_(prune_ids))
        ).rowcount or 0)
        db.commit()
        logger.info(
            "快照保留策略已执行：删除 %d 份快照 / %d 条条目，置空 %d 个活指针（保留 %d 天）",
            snapshots_pruned, items_pruned, links_unpinned, retention_days,
        )
    elif prune_ids:
        dangling_gates = int(db.execute(
            select(func.count()).select_from(ProductionGateCheck).where(
                ProductionGateCheck.snapshot_id.in_(prune_ids)
            )
        ).scalar() or 0)
        dangling_runs = int(db.execute(
            select(func.count()).select_from(SelectionSyncRun).where(
                SelectionSyncRun.snapshot_id.in_(prune_ids)
            )
        ).scalar() or 0)
        links_unpinned = int(db.execute(
            select(func.count()).select_from(SourceProductLink).where(
                SourceProductLink.last_snapshot_id.in_(prune_ids)
            )
        ).scalar() or 0)

    return RetentionOutcome(
        retention_days=retention_days,
        cutoff=cutoff,
        evaluated_at=evaluated_at,
        dry_run=dry_run,
        total_snapshots=len(decisions),
        keep_count=len(decisions) - len(prune_ids),
        prune_count=len(prune_ids),
        items_pruned=items_pruned,
        snapshots_pruned=snapshots_pruned,
        links_unpinned=links_unpinned,
        dangling_gate_check_refs=dangling_gates,
        dangling_run_refs=dangling_runs,
        keep_reasons=keep_reasons,
        decisions=tuple(decisions),
    )


__all__ = [
    "ACTION_KEEP",
    "ACTION_PRUNE",
    "DEFAULT_RETENTION_DAYS",
    "KEEP_ACTIVE_RUN",
    "KEEP_IN_WINDOW",
    "KEEP_LATEST_POINTER",
    "KEEP_NEWEST",
    "KEEP_RESEARCH_TASK",
    "RetentionError",
    "RetentionOutcome",
    "SnapshotDecision",
    "apply_retention",
    "plan_retention",
]
