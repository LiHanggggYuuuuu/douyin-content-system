# -*- coding: utf-8 -*-
"""本店内容证据接口（P8.4）；主 PRD §12 L-04 第二段；验收 T34。

契约 §11 **没有**为本功能单列端点。契约 §11 表尾注：

    「未列表的普通详情/列表GET可按同规范补充，**不得新增隐式业务动作**。」

所以本文件的每条端点都在下面登记来源与"对生产参数的影响"：

| 端点 | 来源 | 对生产参数的影响 |
|---|---|---|
| ``POST /api/v1/content-evidence`` | 显式新增（建一份并列证据） | **无** —— 只写内容库的 ``content_evidence``，**不碰选品库** |
| ``GET /api/v1/content-evidence`` | 补充（列表 GET） | 无 |
| ``GET /api/v1/content-evidence/{id}`` | 补充（详情 GET） | 无 |
| ``GET /api/v1/content-evidence/parallel/{product_id}`` | 显式新增（**并列视图**） | **无** —— 两侧都只读 |
| ``POST /api/v1/content-evidence/{id}/confirm`` | 显式新增（店主确认） | **无** —— 只把 ``DRAFT`` 变 ``CONFIRMED`` |
| ``POST /api/v1/content-evidence/{id}/revision`` | 显式新增（**建议**修订） | **无** —— 只产出建议与动作草稿，改分仍走 P8.3 反馈包 + 回执 |

⚠️ 为什么"改分"不在这里：T34「任何评分修订都需**明确依据及店主确认**」。
本文件只提供"依据"（证据 + ``basis``）与"草稿"；真正改分由选品侧应用器在店主回执后
执行（``工程升级/p8/scripts/p8b3_selection_applier.py``，走 ``db.dao`` 既有函数）。
内容侧**不打开选品库**写句柄，这条边界与 P8.3 一致。

⚠️ ``/api/v1/content-evidence`` 与 ``/api/v1/selection`` **不是**同一棵命名空间：
前者是本店证据（内容库），后者是选品**数据**只读桥。守卫按**路径段**匹配
（P8.3 §3.8 的教训）。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from ..database import SessionLocal
from ..services import content_evidence as CE
from ..services import selection_feedback as SF

router = APIRouter(prefix="/api/v1", tags=["content-evidence"])

#: 错误码 → HTTP 状态。语义与 P8.3 一致：
#: 422 = 改请求再试；404 = 对象不存在；409 = 先去改状态。
_STATUS_BY_CODE = {
    "INVALID_FIELD": 422,
    "SCORE_CLAIM_FORBIDDEN": 422,
    "INSUFFICIENT_BASIS": 422,
    "APPROVAL_REQUIRED": 422,
    "NOT_FOUND": 404,
    "EVIDENCE_NOT_CONFIRMED": 409,
}


def _raise(exc: SF.FeedbackError) -> None:
    raise HTTPException(
        status_code=_STATUS_BY_CODE.get(exc.code, 400),
        detail={"code": exc.code, "message": exc.message, "hint": exc.hint},
    )


class BuildIn(BaseModel):
    """建一份本店内容证据。

    ``search_hit_count`` 是**参照**（我们去搜过、搜到多少条结果），**不是**同款视频数；
    不传就记 ``null``（"没搜"与"搜到 0 条"不是一回事）。
    """

    product_id: str
    variant_id: str | None = None
    #: 指标窗口名（与 ``metric_snapshots.period`` 同一取值域，如 ``24h`` / ``7d``）。
    window: str = "24h"
    search_hit_count: int | None = None
    search_hit_channel: str | None = None
    created_by: str | None = None
    #: ``False`` 时只算不落库（预览）。
    persist: bool = True


class ConfirmIn(BaseModel):
    actor: str = ""


class RevisionIn(BaseModel):
    """建议修订。**必须**先确认证据（``POST /{id}/confirm``）。"""

    dim: str
    new_score: float
    proposed_by: str
    reason: str = ""


@router.post("/content-evidence", status_code=201)
def build_content_evidence(payload: BuildIn, response: Response) -> dict:
    db = SessionLocal()
    try:
        built = CE.build_evidence(
            db, product_id=payload.product_id, window=payload.window,
            variant_id=payload.variant_id,
            search_hit_count=payload.search_hit_count,
            search_hit_channel=payload.search_hit_channel,
        )
        if not payload.persist:
            return {"ok": True, "evidence": built, "persisted": False}
        out = CE.save_evidence(db, built, created_by=payload.created_by)
        if out["deduplicated"]:
            # 同输入重算 ⇒ 返回原行（语义同 P8.3 的"重复导出返回原包"）。
            response.status_code = 200
        return {"ok": True, "persisted": True, **out}
    except SF.FeedbackError as exc:
        _raise(exc)
    finally:
        db.close()


@router.get("/content-evidence")
def list_content_evidence(product_id: str | None = None, limit: int = 50) -> dict:
    db = SessionLocal()
    try:
        rows = CE.list_evidence(db, product_id=product_id, limit=limit)
        return {"ok": True, "items": rows, "count": len(rows)}
    finally:
        db.close()


@router.get("/content-evidence/{evidence_id}")
def get_content_evidence(evidence_id: str) -> dict:
    db = SessionLocal()
    try:
        return {"ok": True, "evidence": CE.get_evidence(db, evidence_id)}
    except SF.FeedbackError as exc:
        _raise(exc)
    finally:
        db.close()


@router.get("/content-evidence/parallel/{product_id}")
def parallel_content_evidence(product_id: str, evidence_id: str | None = None) -> dict:
    db = SessionLocal()
    try:
        return {"ok": True, **CE.parallel_view(db, product_id, evidence_id=evidence_id)}
    except SF.FeedbackError as exc:
        _raise(exc)
    finally:
        db.close()


@router.post("/content-evidence/{evidence_id}/confirm")
def confirm_content_evidence(evidence_id: str, payload: ConfirmIn) -> dict:
    db = SessionLocal()
    try:
        return {"ok": True,
                "evidence": CE.confirm_evidence(db, evidence_id, actor=payload.actor)}
    except SF.FeedbackError as exc:
        _raise(exc)
    finally:
        db.close()


@router.post("/content-evidence/{evidence_id}/revision")
def propose_content_revision(evidence_id: str, payload: RevisionIn) -> dict:
    db = SessionLocal()
    try:
        return {"ok": True,
                **CE.propose_revision(db, evidence_id, dim=payload.dim,
                                      new_score=payload.new_score,
                                      proposed_by=payload.proposed_by,
                                      reason=payload.reason)}
    except SF.FeedbackError as exc:
        _raise(exc)
    finally:
        db.close()
