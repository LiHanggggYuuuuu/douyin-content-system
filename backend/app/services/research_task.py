"""研究任务：固定本次输入版本（契约 §3 research_tasks；实施手册 §6 P2.2）。

要点
----
1. 任务书**冻结**输入版本：快照 id + 偏好版本写死在行上，之后源库变了也不改这一行。
   这样"这次研究用的是哪一版源数据"永远可回溯。
2. **研究不受可拍摄限制**（契约 §4）。未到货商品照样可以请求任务书，
   但任务书本身不得被当成"正式成片就绪"。
3. 不执行源 ``config.py`` 代码：偏好版本就是 ``SelectionReader`` 交上来的内容哈希。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

from ..models import (
    ContentProduct,
    ResearchTask,
    SelectionSnapshot,
    SelectionSyncState,
)
from .product_catalog import ProductCatalogError

PURPOSES = frozenset({"RESEARCH", "SHOOT_PREP", "BREAKDOWN", "REFERENCE_ANALYSIS"})
STATUSES = frozenset({"DRAFT", "READY", "RUNNING", "DONE", "CANCELLED"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _new_id() -> str:
    return str(uuid.uuid4())


@dataclass(frozen=True)
class FrozenInputs:
    snapshot_id: str | None
    preferences_version: str | None
    captured_at: datetime | None


def current_inputs(db, source_system: str = "selection-local") -> FrozenInputs:
    """取"最新成功快照"作为本次任务的冻结输入。"""
    state = (db.query(SelectionSyncState)
             .filter(SelectionSyncState.source_system == source_system).first())
    snapshot_id = state.latest_success_snapshot_id if state is not None else None
    if not snapshot_id:
        return FrozenInputs(None, None, None)
    snap = db.get(SelectionSnapshot, snapshot_id)
    if snap is None:
        return FrozenInputs(None, None, None)
    # 契约：只有完整快照才能作为正式输入；不完整的快照仍可研究，但必须显式标注
    return FrozenInputs(snap.id, snap.preferences_hash or None, snap.captured_at)


def create_research_task(
    db, *, purpose: str, products: Sequence[ContentProduct],
    snapshot_id: str | None = None, preferences_version: str | None = None,
    budget: dict | None = None, note: str | None = None,
    source_system: str = "selection-local",
) -> ResearchTask:
    """创建研究任务。**不做到货门控** —— 未到货可发现、拆解、做拍摄准备。"""
    if purpose not in PURPOSES:
        raise ProductCatalogError(
            "UNKNOWN_PURPOSE", f"未知任务目的 {purpose!r}",
            f"允许值：{sorted(PURPOSES)}")
    if not products:
        raise ProductCatalogError(
            "TARGETS_REQUIRED", "研究任务必须至少有一个目标商品")

    frozen = current_inputs(db, source_system)
    final_snapshot = snapshot_id or frozen.snapshot_id
    final_prefs = preferences_version or frozen.preferences_version
    if snapshot_id and snapshot_id != frozen.snapshot_id:
        # 显式指定旧快照是允许的（可复现历史研究），但必须真的存在
        if db.get(SelectionSnapshot, snapshot_id) is None:
            raise ProductCatalogError(
                "SNAPSHOT_NOT_FOUND", f"指定的快照 {snapshot_id} 不存在")

    now = _utcnow()
    task = ResearchTask(
        id=_new_id(), purpose=purpose,
        target_ids=[p.id for p in products],
        selection_snapshot_id=final_snapshot,
        preferences_version=final_prefs,
        budget=budget, status="DRAFT", note=note,
        created_at=now, updated_at=now,
    )
    db.add(task)
    db.flush()
    return task


def set_status(db, task: ResearchTask, status: str) -> ResearchTask:
    if status not in STATUSES:
        raise ProductCatalogError(
            "UNKNOWN_TASK_STATUS", f"未知任务状态 {status!r}",
            f"允许值：{sorted(STATUSES)}")
    task.status = status
    task.updated_at = _utcnow()
    db.flush()
    return task


def diff_inputs(db, task: ResearchTask, source_system: str = "selection-local"
                ) -> dict[str, Any]:
    """任务冻结输入与当前输入的差异。只报告，不自动改写已建任务。"""
    frozen = FrozenInputs(task.selection_snapshot_id, task.preferences_version, None)
    current = current_inputs(db, source_system)
    return {
        "task_snapshot_id": frozen.snapshot_id,
        "current_snapshot_id": current.snapshot_id,
        "snapshot_changed": frozen.snapshot_id != current.snapshot_id,
        "task_preferences_version": frozen.preferences_version,
        "current_preferences_version": current.preferences_version,
        "preferences_changed": frozen.preferences_version != current.preferences_version,
    }


__all__ = [
    "PURPOSES",
    "STATUSES",
    "FrozenInputs",
    "create_research_task",
    "current_inputs",
    "diff_inputs",
    "set_status",
]
