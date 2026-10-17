# -*- coding: utf-8 -*-
"""未完成项移交件接口（P9.2）；T36 预期；契约 §11 表尾注只允许普通 GET。

| 端点 | 来源 | 对生产参数的影响 |
|---|---|---|
| ``GET /api/v1/handover/{product_id}`` | 补充（详情 GET） | **无** —— 内部只调追溯，追溯本身只读 |

⚠️ 为什么不并进 ``/api/v1/trace``：追溯回答「**当时那一版用了什么**」，
移交件回答「**还差什么、谁来做**」。同一个命名空间会让读者以为后者也能当证据。
两者都是 GET，都改不了任何状态。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..database import SessionLocal
from ..services import handover as HO
from ..services import trace as TR

router = APIRouter(prefix="/api/v1", tags=["handover"])

#: 错误码 → HTTP 状态。沿用 P8/P9.1 的划分：422 改请求、404 对象不存在。
_STATUS_BY_CODE = {
    "INVALID_FIELD": 422,
    "ANCHOR_NOT_FOUND": 404,
}


def _raise(exc: TR.TraceError) -> None:
    raise HTTPException(
        status_code=_STATUS_BY_CODE.get(exc.code, 400),
        detail={"code": exc.code, "message": exc.message, "hint": exc.hint},
    )


@router.get("/handover/{product_id}")
def handover(product_id: str) -> dict:
    """一个商品的未完成项清单（谁来做、做完哪条会消失）。

    ``verdict`` 的封闭集合是 ``SOFTWARE_BLOCKED`` / ``WAITING_BUSINESS`` /
    ``READY_FOR_ACCEPTANCE`` —— **没有 PASS**，本端点从不颁发端到端通过。
    """
    db = SessionLocal()
    try:
        return {"ok": True, **HO.build(db, product_id)}
    except TR.TraceError as exc:
        _raise(exc)
    finally:
        db.close()
