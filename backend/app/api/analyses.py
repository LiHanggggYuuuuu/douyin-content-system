# -*- coding: utf-8 -*-
"""分析运行接口（P8.1；契约 §11 ``POST /analyses``；验收 T31）。

契约 §11 原文：

    | POST /analyses | window,cohort,publication_ids | **返回 job，冻结有效快照** |

两条按契约来的决定：

1. **返回 job，不返回"分析结果"**。分析走**持久作业中心**：冻结快照、跑统计、调模型解释
   可能需要几秒到几十秒，不能让调用方吊在一次 HTTP 连接上（PRD §13「耗时操作返回任务 ID，
   刷新页面后可继续查看，不能依赖单次 HTTP 连接保持执行」）。
2. **每次提交是一条新作业**。契约 §3 要求「**重跑生成独立运行**」⇒ 不能像拆解那样按输入
   指纹去重 —— 去重会把"再跑一次"变成一个静默的空操作，与契约直接冲突。
   所以幂等键里带一次性 nonce，语义是"这次请求"，不是"这份输入"。
"""
from __future__ import annotations

import hashlib
import uuid

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..database import SessionLocal
from ..services import analysis_run as AR
from ..services import job_runtime
from ..services import metric_snapshot as MS

router = APIRouter(prefix="/api/v1", tags=["analyses"])


class AnalysisCreate(BaseModel):
    """契约 §11 的入参：``window,cohort,publication_ids``。"""

    window: str = Field(..., description="窗口名：24h / 72h / 7d（契约 §8）")
    publication_ids: list[str] = Field(..., min_length=1)
    #: 可比性规则。缺省用 L-02 首版：同商品/同账号/同流量类型/同口径。
    cohort_rule: dict | None = None
    #: 是否调模型解释。关掉只影响 ``model_output``，**不影响统计与判定**。
    with_explanation: bool = True
    created_by: str | None = None


def _job_key(window: str, publication_ids: list[str], nonce: str) -> str:
    """构造作业幂等键。

    ⚠️ **按"散列后再拼"构造，而不是"拼完再截断"**：`jobs.idempotency_key` 是
    ``String(128)``，而发布 id 是 36 字符的 UUID —— 直接拼 ``analysis:{window}:{ids}``
    在几十条发布时轻松越界，真 PG 上会 500（T26 已经踩过一次同类的坑：
    ``{ref}:{sha}:force:{uuid4}`` = 144 字符）。
    这里把"输入指纹 + 一次性 nonce"一起 sha256，长度**恒定为 9+40=49 字符**，
    不依赖调用方给多少条 id。
    """
    fingerprint = hashlib.sha256(
        ("|".join([window, *sorted(publication_ids), nonce])).encode("utf-8")).hexdigest()
    return f"analysis:{fingerprint[:40]}"


@router.post("/analyses", status_code=202)
def create_analysis(body: AnalysisCreate):
    """提交一次分析运行。**返回作业**（202），不是分析结果。"""
    if body.window not in MS.WINDOW_SPECS:
        raise HTTPException(status_code=422, detail={
            "code": "INVALID_FIELD",
            "message": f"未知窗口：{body.window}",
            "hint": f"可用窗口：{', '.join(MS.WINDOW_SPECS)}"})

    payload = {
        "window": body.window,
        "publication_ids": list(body.publication_ids),
        "cohort_rule": body.cohort_rule or {},
        "with_explanation": bool(body.with_explanation),
        "created_by": body.created_by,
    }
    # 每次请求一个 nonce ⇒ 每次都是新作业（契约 §3「重跑生成独立运行」）。
    key = _job_key(body.window, payload["publication_ids"], uuid.uuid4().hex)
    store_ = job_runtime.get_store()
    job_id = store_.create("analysis", payload, idempotency_key=key)
    job = store_.get(job_id)
    return {
        "ok": True,
        "job_id": job_id,
        "job_status": job.status if job else None,
        "poll": f"/api/v1/jobs/{job_id}",
        "note": "分析已交给持久作业中心；轮询作业详情取 run_id，"
                "再用 GET /api/v1/analyses/{run_id} 看分组统计与剔除原因。"
                "**每次提交都会生成一条独立的分析运行**（契约 §3「重跑生成独立运行」）。",
    }


@router.get("/analyses")
def list_analyses(limit: int = 50):
    """历史运行（只增不改；按时间倒序）。"""
    with SessionLocal() as db:
        return {"ok": True, "items": AR.list_runs(db, limit=max(1, min(limit, 200)))}


@router.get("/analyses/{run_id}")
def get_analysis(run_id: str):
    with SessionLocal() as db:
        try:
            return {"ok": True, "run": AR.get_run(db, run_id)}
        except AR.AnalysisError as exc:
            raise HTTPException(status_code=404, detail={
                "code": exc.code, "message": exc.message}) from exc
