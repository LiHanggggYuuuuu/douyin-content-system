# -*- coding: utf-8 -*-
"""全链路追溯接口（P9.1）；主 PRD §17 全链路完成定义末句；验收 T36。

契约 §11 没有为追溯单列端点，表尾注只允许「未列表的普通详情/列表 GET 可按同规范补充，
**不得新增隐式业务动作**」。因此本文件**只有 GET**：

| 端点 | 来源 | 对生产参数的影响 |
|---|---|---|
| ``GET /api/v1/trace/{anchor_kind}/{anchor_id}`` | 补充（详情 GET） | **无** —— 整条链只读重建，一个写操作都没有 |
| ``GET /api/v1/trace/product/{product_id}/summary`` | 补充（列表 GET） | 无 |

⚠️ **为什么没有 POST**：追溯一旦能写，它就不再是证据。要改状态请走各业务端点，
改完再回来追溯 —— 追溯只回答"当时那一版用了什么"。

⚠️ ``/api/v1/trace`` 与 ``/api/v1/selection``、``/api/v1/selection-feedback``、
``/api/v1/content-evidence`` **都不是**同一棵命名空间。守卫按**路径段**匹配
（P8.3 §3.8 的教训：前缀匹配会把 ``selection-feedback`` 误算进 ``selection``）。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from ..database import SessionLocal
from ..services import trace as TR

router = APIRouter(prefix="/api/v1", tags=["trace"])

#: 错误码 → HTTP 状态。语义沿用 P8 的划分：
#: 422 = 改请求再试；404 = 对象不存在；409 = 数据本身接不上，先去补那一环。
_STATUS_BY_CODE = {
    "INVALID_FIELD": 422,
    "ANCHOR_KIND_UNKNOWN": 422,
    "ANCHOR_NOT_FOUND": 404,
    "BRIEF_NOT_FOUND": 409,
    "PLAN_NOT_FOUND": 409,
    "BRIEF_WITHOUT_PRODUCT": 409,
    "RENDER_WITHOUT_PLAN": 409,
    "ANALYSIS_WITHOUT_SNAPSHOT": 409,
    "ANALYSIS_WITHOUT_PUBLICATION": 409,
    "FEEDBACK_WITHOUT_ANALYSIS": 409,
    "FEEDBACK_WITHOUT_SNAPSHOT": 409,
    "CHAIN_BROKEN_AT_RENDER": 409,
    # 多条候选时**不替你挑一条**：挑错就是"沿错误链追溯"。
    "AMBIGUOUS_ANCHOR": 409,
}


def _raise(exc: TR.TraceError) -> None:
    raise HTTPException(
        status_code=_STATUS_BY_CODE.get(exc.code, 400),
        detail={"code": exc.code, "message": exc.message, "hint": exc.hint},
    )


@router.get("/trace/product/{product_id}/summary")
def product_summary(product_id: str) -> dict:
    """一个商品下**每条**内容的阶段（不合并成一句"已完成"）。"""
    db = SessionLocal()
    try:
        return {"ok": True, **TR.trace_product_summary(db, product_id)}
    except TR.TraceError as exc:
        _raise(exc)
    finally:
        db.close()


@router.get("/trace/{anchor_kind}/{anchor_id}")
def trace_one(anchor_kind: str, anchor_id: str,
              check_files: bool = Query(
                  True, description="是否 stat 原片文件（批量场景可关，避免网络盘拖慢）")) -> dict:
    """从任意结果出发，重建它的全部输入版本。

    ``anchor_kind`` 见服务层的 ``ANCHOR_KINDS``（封闭集合）。
    """
    db = SessionLocal()
    try:
        return {"ok": True, **TR.trace_chain(
            db, anchor_kind=anchor_kind, anchor_id=anchor_id,
            check_files=check_files)}
    except TR.TraceError as exc:
        _raise(exc)
    finally:
        db.close()
