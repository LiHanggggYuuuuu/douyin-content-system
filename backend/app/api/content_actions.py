# -*- coding: utf-8 -*-
"""内容侧行动回执接口（P9.3）；T36 第三段；手册 §13 第 7 条。

判据原文：

    T36 第三段：「至少一个**经店主确认**的适当行动形成回执，**并被下一轮
    研究/拍摄任务引用**；可以是补拍或继续观察，不要求激活策略或改评分。」

契约 §11 **没有**为本功能单列端点。表尾注原文：

    「未列表的普通详情/列表GET可按同规范补充，**不得新增隐式业务动作**。」

这里的两条写端点都是**显式**的（店主主动登记一个决定、主动挂一条引用），
不是任何流程的隐藏副作用 —— 没有"生成任务书时顺手写一条回执"这种事。
逐条登记来源与对生产参数的影响：

| 端点 | 来源 | 对生产参数的影响 |
|---|---|---|
| ``POST /api/v1/content-actions`` | 显式新增（T36 第三段「形成回执」） | **无** —— 只写内容库的 ``content_action_receipts``，不碰选品库、不碰评分 |
| ``POST /api/v1/content-actions/{id}/refs`` | 显式新增（T36 第三段「被下一轮引用」） | **无** —— 只写引用关系，不改任务书正文 |
| ``GET /api/v1/content-actions`` | 补充（列表 GET） | 无 |

⚠️ **本文件没有任何"一条调用就能完成闭环"的端点**：
- 没有 `POST /content-actions/{id}/apply` —— 「不要求激活策略或改评分」，
  也就没有"应用"这个动作可做。
- 没有自动生成回执的入口 —— 回执必须写清 `decided_by`，服务层拒绝
  `system` / `auto` 这类占位名（DB 层同一条 CHECK 兜底）。
- 没有"撤销" —— 回执**只追加**，不改、不删。改主意是**再登记一条并指回旧的**
  （``supersedes_id``），旧的那条仍在链上 —— 于是"这个商品改过几次主意"是
  可数的，而不是被后一条悄悄覆盖掉。

⚠️ 路径守卫按**路径段**匹配：``/api/v1/content-actions`` 与
``/api/v1/content-evidence`` 是两个不同的段，前缀相同不代表同义
（P8.3 §3.8 的教训，P9.1 已沿用）。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from ..database import SessionLocal
from ..services import content_actions as CA

router = APIRouter(prefix="/api/v1", tags=["content-actions"])

#: 错误码 → HTTP 状态。语义与 P8/P9 前几批一致：
#: 422 = 改请求再试；404 = 对象不存在；409 = 先去改状态/换一轮。
_STATUS_BY_CODE = {
    "INVALID_FIELD": 422,
    "INVALID_ACTION": 422,
    "INVALID_BASIS": 422,
    "BASIS_REQUIRED": 422,
    "DECIDED_BY_REQUIRED": 422,
    "DECIDED_BY_NOT_HUMAN": 422,
    "PRODUCT_NOT_FOUND": 404,
    "BRIEF_NOT_FOUND": 404,
    "RECEIPT_NOT_FOUND": 404,
    "BASIS_NOT_FOUND": 404,
    "SUPERSEDE_TARGET_NOT_FOUND": 404,
    "CROSS_PRODUCT_REF": 409,
    "NOT_A_LATER_ROUND": 409,
    "BRIEF_WITHOUT_PRODUCT": 409,
    "ALREADY_SUPERSEDED": 409,
}


def _raise(exc: CA.ActionError) -> None:
    raise HTTPException(
        status_code=_STATUS_BY_CODE.get(exc.code, 400),
        detail={"code": exc.code, "message": exc.message, "hint": exc.hint},
    )


class ReceiptIn(BaseModel):
    """登记一条店主确认的行动回执。

    ⚠️ ``decided_by`` 是**唯一**必须由人填的字段，也是本功能最重要的一道门：
    它写不进来系统占位名（``system`` / ``auto`` / ``bot`` …）。
    """

    product_id: str = Field(..., min_length=1, max_length=36)
    #: ``RESHOOT``（补拍）或 ``KEEP_OBSERVING``（继续观察）。
    action: str = Field(..., min_length=1, max_length=24)
    #: 店主本人。不接受系统占位名。
    decided_by: str = Field(..., min_length=1, max_length=64)
    reason: str | None = Field(None, max_length=2000)
    #: 依据：``["analysis:<id>", "snapshot:<id>", ...]``，至少一项。
    basis: list[str] = Field(..., min_length=1)
    #: 这条回执是在哪一轮内容之后做出的（可空）。
    from_brief_id: str | None = Field(None, max_length=36)
    #: **改主意**时指向被取代的那条回执。不填 = 这是该议题的首条决定。
    #: ⚠️ 它**不进**幂等键：同一份决定换个取代目标仍是同一份决定。
    supersedes_id: str | None = Field(None, max_length=36)
    created_by: str | None = Field(None, max_length=64)


class RefIn(BaseModel):
    """把回执挂到**下一轮**任务书上。"""

    brief_id: str = Field(..., min_length=1, max_length=36)
    note: str | None = Field(None, max_length=2000)
    created_by: str | None = Field(None, max_length=64)


@router.post("/content-actions", status_code=201)
def create_receipt(payload: ReceiptIn, response: Response) -> dict:
    """登记行动回执。**同一份决定重复提交返回原回执**（200，不刷第二行）。"""
    db = SessionLocal()
    try:
        receipt, created = CA.create_receipt(
            db,
            product_id=payload.product_id,
            action=payload.action,
            decided_by=payload.decided_by,
            reason=payload.reason,
            basis=payload.basis,
            from_brief_id=payload.from_brief_id,
            supersedes_id=payload.supersedes_id,
            created_by=payload.created_by,
        )
        if not created:
            response.status_code = 200
        return {"created": created, "receipt": receipt.to_dict()}
    except CA.ActionError as exc:
        _raise(exc)
    finally:
        db.close()


@router.post("/content-actions/{receipt_id}/refs", status_code=201)
def link_to_brief(receipt_id: str, payload: RefIn, response: Response) -> dict:
    """把这条回执挂到下一轮任务书上。重复挂同一对返回原行（200）。"""
    db = SessionLocal()
    try:
        ref, created = CA.link_receipt(
            db, brief_id=payload.brief_id, receipt_id=receipt_id,
            note=payload.note, created_by=payload.created_by,
        )
        if not created:
            response.status_code = 200
        return {"created": created, "ref": ref.to_dict()}
    except CA.ActionError as exc:
        _raise(exc)
    finally:
        db.close()


@router.get("/content-actions")
def list_receipts(product_id: str = Query(..., min_length=1, max_length=36)) -> dict:
    """一个商品的全部行动回执 + 各自被哪几轮引用。**只读**。"""
    db = SessionLocal()
    try:
        return CA.describe(db, product_id)
    except CA.ActionError as exc:
        _raise(exc)
    finally:
        db.close()
