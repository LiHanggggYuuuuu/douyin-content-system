"""只读选品同步事务（契约 §2）。

契约规定的固定顺序
------------------
``read → validate → normalize → hash → 写 Snapshot 及 Items → upsert 源记录映射
→ 把本轮未出现记录标 absent → 切换最新成功指针``

两条不可妥协的约束
------------------
1. **失败 run 不得污染最后一次成功**。因此 run 行先用独立事务落库，
   业务写入再开一个可回滚的事务；任一步失败只回滚业务写入，
   run 行仍留痕（状态 FAILED + 错误码），且**指针与 absent 一律不动**。
2. **只有完整成功快照才允许标记"源记录消失"**。半成功同步里标 absent 会把
   临时故障放大成"商品被下架"，这是最危险的误判之一。

关于"源记录消失"的取舍（有意为之，两道守卫）
--------------------------------------------
契约允许"源 schema 可识别的空表"成功，但要求"空表导致所有旧记录 absent 需显著提示"。
本实现把该口径推广成两道守卫，任一命中即判本轮不完整、**不标任何 absent、不推进指针**：

1. **源表全空**：读到 0 条 products 而内容侧已有映射。
2. **消失比例异常**（``MASS_ABSENCE_RATIO``）：本轮未出现的历史记录占比超过阈值。
   阈值默认 30%，且映射样本数需达到 ``MASS_ABSENCE_MIN_TRACKED`` 才启用
   （样本太少时比例没有统计意义，避免小库误伤）。

理由：源选品库是**活库**——由选品工程的定时任务每周一、四写入，
因此必然出现"新旧交替"的中间态；而"源库被换成旧副本 / 被清空 / 挂载错库"
与"商品真的批量下架"在数据上不可区分。宁可让工作台显著提示人去确认，
也不自动把成批商品判为消失。判断依据是"消失比例突变"而非单条记录：
个别记录真的被撤回时，正常轮次的比例远低于阈值，仍会如实标记。
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from sqlalchemy import select

from ..models import (
    SelectionItem,
    SelectionSnapshot,
    SelectionSyncRun,
    SelectionSyncState,
    SourceProductLink,
)

logger = logging.getLogger(__name__)

STATUS_RUNNING = "RUNNING"
STATUS_SUCCESS = "SUCCESS"
STATUS_FAILED = "FAILED"

# 消失比例守卫：映射样本数达到 MIN_TRACKED 后，单轮未出现记录超过 RATIO 即判不完整。
# 取值理由见模块 docstring —— 这是"活库被换掉"与"商品批量下架"的分界线，
# 宁可保守（少标 absent、交人确认），也不把成批商品误判为消失。
MASS_ABSENCE_RATIO = 0.30
MASS_ABSENCE_MIN_TRACKED = 10


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class SyncOutcome:
    run_id: str
    status: str
    error_code: str | None
    error_message: str | None
    snapshot_id: str | None
    records_read: int
    records_written: int
    absent_marked: int
    is_complete: bool
    empty_source_warning: bool
    source_review_complete: bool
    source_hash: str | None
    pointer_advanced: bool
    incomplete_reason: str | None = None
    # 附带执行的快照保留策略结果（未开启自动清理时恒为 0）
    retention_pruned: int = 0
    retention_kept: int = 0
    retention_error: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _new_id() -> str:
    return str(uuid.uuid4())


def _get_state(db, source_system: str) -> SelectionSyncState:
    state = db.execute(
        select(SelectionSyncState).where(SelectionSyncState.source_system == source_system)
    ).scalar_one_or_none()
    if state is None:
        state = SelectionSyncState(source_system=source_system, updated_at=_utcnow())
        db.add(state)
        db.flush()
    return state


def latest_success_snapshot(db, source_system: str) -> SelectionSnapshot | None:
    """读取"最新成功快照"。生产门控必须走这里，不能拿内容侧缓存当权威。"""
    state = db.execute(
        select(SelectionSyncState).where(SelectionSyncState.source_system == source_system)
    ).scalar_one_or_none()
    if state is None or not state.latest_success_snapshot_id:
        return None
    return db.get(SelectionSnapshot, state.latest_success_snapshot_id)


def _finalise_failure(db, run_id: str, code: str, message: str) -> None:
    """独立事务记录失败：业务写入已回滚，但失败必须留痕。"""
    db.rollback()
    run = db.get(SelectionSyncRun, run_id)
    if run is None:
        return
    run.status = STATUS_FAILED
    run.error_code = code
    run.error_message = message[:512]
    run.finished_at = _utcnow()
    db.commit()


def sync_source(
    db,
    reader,
    *,
    source_system: str | None = None,
    trigger: str = "MANUAL",
    captured_at: datetime | None = None,
) -> SyncOutcome:
    """执行一轮只读同步。失败不抛异常（除编程错误），一律以 outcome 表达。"""
    from .selection_reader import SOURCE_SYSTEM, SelectionSourceError

    system = source_system or SOURCE_SYSTEM
    run_id = _new_id()
    started = _utcnow()

    # 步骤 0：run 行独立提交，确保失败也能留痕
    run = SelectionSyncRun(
        id=run_id, source_system=system, trigger=trigger,
        status=STATUS_RUNNING, started_at=started,
    )

    db.add(run)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise

    snapshot = None
    try:
        snapshot = reader.read(captured_at=captured_at)

        existing_links = db.execute(
            select(SourceProductLink).where(SourceProductLink.source_system == system)
        ).scalars().all()
        link_by_id = {link.source_record_id: link for link in existing_links}

        # 映射与消失候选（在两道守卫之前算出，供守卫共用）
        present_ids = {rec.source_record_id for rec in snapshot.products}
        tracked_total = len(link_by_id)
        absent_candidates = {rid for rid in link_by_id if rid not in present_ids}
        absent_ratio = (len(absent_candidates) / tracked_total) if tracked_total else 0.0

        # 守卫 1：已有映射却读到空 products，不能当成"全部商品消失"
        products_empty = len(snapshot.products) == 0
        empty_source_warning = bool(snapshot.empty_tables)
        would_absent_all = products_empty and bool(link_by_id)

        # 守卫 2：消失比例突变 —— 更像"源库被换/被清"而不是"商品批量下架"
        mass_absence = (
            tracked_total >= MASS_ABSENCE_MIN_TRACKED
            and bool(absent_candidates)
            and absent_ratio > MASS_ABSENCE_RATIO
        )

        is_complete = not (would_absent_all or mass_absence)

        notes: list[str] = []
        if snapshot.empty_tables:
            notes.append("源表为空：" + ", ".join(snapshot.empty_tables))
        if would_absent_all:
            notes.append("源 products 为空但内容侧已有映射，本轮判定为不完整，未标记任何记录消失")
        if mass_absence:
            notes.append(
                "源记录消失比例异常（%d/%d = %.0f%% > 阈值 %.0f%%）：本轮判定为不完整，"
                "未标记任何记录消失，请人工确认源库是否被替换、清空或挂载错库"
                % (len(absent_candidates), tracked_total,
                   absent_ratio * 100, MASS_ABSENCE_RATIO * 100)
            )

        incomplete_reason: str | None = None
        if would_absent_all:
            incomplete_reason = "SOURCE_EMPTY"
        elif mass_absence:
            incomplete_reason = "MASS_ABSENCE_SUSPECTED"

        snapshot_id = _new_id()
        snap_row = SelectionSnapshot(
            id=snapshot_id,
            run_id=run_id,
            schema_version="1.0",
            source_system=system,
            source_db_identity=snapshot.source_db_identity,
            captured_at=snapshot.captured_at,
            source_hash=snapshot.source_hash,
            preferences_hash=snapshot.preferences_hash,
            is_complete=is_complete,
            source_review_complete=snapshot.source_review_complete,
            missing_fields=snapshot.columns.missing_fields,
            note="；".join(notes) or None,
        )
        db.add(snap_row)
        db.flush()

        written = 0
        for rec in snapshot.records:
            db.add(SelectionItem(
                id=_new_id(),
                snapshot_id=snapshot_id,
                source_record_id=rec.source_record_id,
                source_kind=rec.source_kind,
                batch_id=rec.batch_id,
                product_name=(rec.product_name[:512] if rec.product_name else None),
                selection_status=rec.selection_status,
                retracted_at=rec.retracted_at,
                unknown_dimensions=rec.unknown_dimensions,
                record_hash=_record_hash(rec),
                source_payload=rec.raw,
            ))
            written += 1

        # upsert 源记录映射（只对 products 建映射；趋势/品类是佐证不是商品）
        # present_ids 已在上方守卫处算好，这里直接复用，避免两处口径漂移。
        for rec in snapshot.products:
            link = link_by_id.get(rec.source_record_id)
            if link is None:
                db.add(SourceProductLink(
                    id=_new_id(),
                    source_system=system,
                    source_record_id=rec.source_record_id,
                    batch_id=rec.batch_id,
                    last_snapshot_id=snapshot_id,
                    present=True,
                    first_seen_at=started,
                    last_seen_at=started,
                ))
            else:
                link.batch_id = rec.batch_id
                link.last_snapshot_id = snapshot_id
                link.present = True
                link.absent_since = None
                link.last_seen_at = started

        # 标记消失：**仅当本轮完整**
        absent_marked = 0
        if is_complete:
            for link in existing_links:
                if link.source_record_id not in present_ids and link.present:
                    link.present = False
                    link.absent_since = started
                    absent_marked += 1

        if is_complete:
            state = _get_state(db, system)
            state.latest_success_run_id = run_id
            state.latest_success_snapshot_id = snapshot_id
            state.latest_success_at = started
            state.updated_at = started

        run.snapshot_id = snapshot_id
        run.records_read = len(snapshot.records)
        run.records_written = written
        run.absent_marked = absent_marked
        run.empty_source_warning = empty_source_warning
        run.status = STATUS_SUCCESS
        run.finished_at = _utcnow()
        db.commit()

        # 快照保留策略：默认**开启**（业主 2026-09-17 决定），
        # 但只在整轮成功同步**已提交之后**顺带执行一次。
        # 清理失败绝不影响本轮的同步结论（同步已提交），只如实回报错误。
        retention_pruned = 0
        retention_kept = 0
        retention_error = None
        if is_complete:
            try:
                from .. import config
                if getattr(config, "SELECTION_SNAPSHOT_AUTO_PRUNE", False):
                    from .snapshot_retention import apply_retention

                    outcome = apply_retention(
                        db,
                        retention_days=getattr(
                            config, "SELECTION_SNAPSHOT_RETENTION_DAYS", 60
                        ),
                        dry_run=False,
                    )
                    retention_pruned = outcome.snapshots_pruned
                    retention_kept = outcome.keep_count
            except Exception as exc:  # noqa: BLE001 - 清理是附加动作，不得污染同步结论
                retention_error = repr(exc)[:200]
                logger.warning("快照保留策略执行失败（不影响本轮同步）：%s", exc)

        return SyncOutcome(
            run_id=run_id, status=STATUS_SUCCESS, error_code=None, error_message=None,
            snapshot_id=snapshot_id, records_read=len(snapshot.records),
            records_written=written, absent_marked=absent_marked,
            is_complete=is_complete, empty_source_warning=empty_source_warning,
            source_review_complete=snapshot.source_review_complete,
            source_hash=snapshot.source_hash, pointer_advanced=is_complete,
            incomplete_reason=incomplete_reason,
            retention_pruned=retention_pruned, retention_kept=retention_kept,
            retention_error=retention_error,
        )

    except SelectionSourceError as exc:
        _finalise_failure(db, run_id, exc.code, exc.hint or exc.message)
        return SyncOutcome(
            run_id=run_id, status=STATUS_FAILED, error_code=exc.code,
            error_message=exc.message, snapshot_id=None, records_read=0,
            records_written=0, absent_marked=0, is_complete=False,
            empty_source_warning=False, source_review_complete=False,
            source_hash=None, pointer_advanced=False,
        )
    except Exception as exc:  # noqa: BLE001 - 必须留痕后再抛
        logger.exception("选品同步内部错误")
        _finalise_failure(db, run_id, "INTERNAL_ERROR", repr(exc))
        return SyncOutcome(
            run_id=run_id, status=STATUS_FAILED, error_code="INTERNAL_ERROR",
            error_message=repr(exc)[:512], snapshot_id=None, records_read=0,
            records_written=0, absent_marked=0, is_complete=False,
            empty_source_warning=False, source_review_complete=False,
            source_hash=None, pointer_advanced=False,
        )


def _record_hash(rec) -> str:
    import hashlib

    payload = repr(sorted(rec.normalized().items(), key=lambda kv: kv[0]))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


__all__ = [
    "STATUS_FAILED",
    "STATUS_RUNNING",
    "STATUS_SUCCESS",
    "SyncOutcome",
    "latest_success_snapshot",
    "sync_source",
]
