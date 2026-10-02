"""作业 API（契约 §11）。

``GET /jobs``、``GET /jobs/{id}`` 刷新后持续可查；``retry``/``cancel`` 必须校验
当前状态与输入，不能对任意作业无脑执行。

两条刻意的设计：

* **不编造百分比** —— 目前阶段粒度只到"阶段名 + 状态"，所以 ``progress`` 明确
  标记为未知；给出一个假进度比不给更坏。
* **界面动作来自错误分类表** —— ``ui_action`` 直接取契约 §12，避免前端各自写文案。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from ..database import SessionLocal
from ..services.job_errors import classify
from ..services.job_store import (
    JobStatus,
    JobStore,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])

store = JobStore(SessionLocal)

# 处于这些状态时，用户可执行的动作
_CANCELLABLE = {JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.RETRY_WAIT,
                JobStatus.WAITING_INPUT}
_RETRYABLE = {JobStatus.FAILED}


def _iso(value) -> str | None:
    return value.isoformat(sep=" ", timespec="seconds") if value else None


def _summary(job) -> dict[str, Any]:
    return {
        "id": job.id,
        "type": job.type,
        "status": job.status,
        "attempt": job.attempt,
        "active_stage": job.active_stage,
        "input_hash": job.input_hash,
        "cancel_requested": job.cancel_requested,
        "last_heartbeat_at": _iso(job.heartbeat_at),
        "lease_expires_at": _iso(job.lease_expires_at),
        "next_run_at": _iso(job.next_run_at),
        "created_at": _iso(job.created_at),
        "updated_at": _iso(job.updated_at),
        "error_code": job.error_code,
        "error_message": job.error_message,
        "ui_action": classify(job.error_code).ui_action if job.error_code else None,
        # 作业自述：产出结论（哪个 breakdown_id / 多少段 / 多少条证据）。
        # 没有它，界面只知道"成功"，还得靠"反查最新一版"去猜是哪一版 ——
        # 而同一条参考视频本来就会有多版，猜必然出错。
        "summary": job.payload_summary,
    }


def _available_actions(job) -> list[str]:
    actions: list[str] = []
    if job.status in _CANCELLABLE:
        actions.append("cancel")
    if job.status in _RETRYABLE:
        actions.append("retry")
    if job.status == JobStatus.WAITING_INPUT:
        actions.append("reopen")   # 人工处理后放回队列
    return actions


@router.get("")
def list_jobs(
    status: str = Query("", description="按状态过滤，留空为全部"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    items = store.list_jobs(limit=limit, offset=offset, status=status or None)
    return {
        "ok": True,
        "data": {
            "items": [_summary(j) for j in items],
            "counts": store.counts_by_status(),
            "limit": limit,
            "offset": offset,
        },
    }


@router.get("/{job_id}")
def get_job(job_id: str):
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "作业不存在")

    stages = []
    for stage in store.stages(job_id):
        artifacts = store.stage_artifacts(job_id, stage.stage_name, stage.input_hash)
        stages.append({
            "stage_name": stage.stage_name,
            "input_hash": stage.input_hash,
            "status": stage.status,
            "attempt": stage.attempt,
            "started_at": _iso(stage.started_at),
            "finished_at": _iso(stage.finished_at),
            "error": stage.error,
            "artifacts": [
                {
                    "path_relative_to_data_root": a.path_relative_to_data_root,
                    "sha256": a.sha256,
                    "size": a.size,
                    "media_type": a.media_type,
                    "commit_state": a.commit_state,
                }
                for a in artifacts
            ],
        })

    data = _summary(job)
    data["stages"] = stages
    data["available_actions"] = _available_actions(job)
    # 阶段粒度不足以给出可信百分比：显式标记未知，不编造进度
    data["progress"] = {"kind": "unknown", "reason": "当前仅有阶段级进度"}
    return {"ok": True, "data": data}


@router.post("/{job_id}/cancel")
def cancel_job(job_id: str):
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "作业不存在")
    if job.status not in _CANCELLABLE:
        raise HTTPException(409, f"当前状态不可取消：{job.status}")

    new_status = store.request_cancel(job_id)
    return {"ok": True, "data": {"id": job_id, "status": new_status}}


@router.post("/{job_id}/retry")
def retry_job(job_id: str):
    """失败重试：必须换新幂等键，否则会被 (type, idempotency_key) 去重挡住。"""
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "作业不存在")
    if job.status != JobStatus.FAILED:
        raise HTTPException(409, f"仅失败作业可重试（当前: {job.status}）")

    ok = store.requeue_failed(job_id, new_idempotency_key=f"retry-{job_id[:8]}-{job.attempt}")
    if not ok:
        raise HTTPException(409, "作业状态已变化，重试未生效")
    return {"ok": True, "data": {"id": job_id, "status": JobStatus.QUEUED}}


@router.post("/{job_id}/reopen")
def reopen_job(job_id: str):
    """人工处理完依赖后，把 WAITING_INPUT 放回队列重新校验输入。"""
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "作业不存在")
    if job.status != JobStatus.WAITING_INPUT:
        raise HTTPException(409, f"仅待人工处理的作业可放回队列（当前: {job.status}）")

    if not store.requeue_waiting_input(job_id):
        raise HTTPException(409, "作业状态已变化，放回未生效")
    return {"ok": True, "data": {"id": job_id, "status": JobStatus.QUEUED}}


__all__ = ["router", "store"]
