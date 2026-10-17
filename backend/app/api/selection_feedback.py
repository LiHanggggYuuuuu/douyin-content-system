# -*- coding: utf-8 -*-
"""选品反馈包接口（P8.3）；契约 §11 ``POST /selection-feedback/export``；验收 T33。

契约 §11 原文行：

    | POST /selection-feedback/export | analysis_ids,product_ids | **JSON＋Markdown本机包** |

契约 §11 表尾注：

    「未列表的普通详情/列表GET可按同规范补充，**不得新增隐式业务动作**。」

所以本文件只有**一条**契约内端点，其余是显式登记的补充：

| 端点 | 来源 | 对生产参数的影响 |
|---|---|---|
| ``POST /api/v1/selection-feedback/export`` | **契约 §11 同名** | **无** —— 只生成本机包与一行记录 |
| ``GET /api/v1/selection-feedback`` | 补充（列表 GET） | 无 |
| ``GET /api/v1/selection-feedback/{id}`` | 补充（详情 GET） | 无 |
| ``GET /api/v1/selection-feedback/{id}/audit`` | 补充（对账 GET） | 无 |
| ``POST /api/v1/selection-feedback/{id}/receipt`` | **契约外显式新增** | **无** —— 只写内容库的 ``selection_feedback.receipt``，**不碰选品库** |

⚠️ 为什么 ``receipt`` 这条落在**内容侧**而不是选品侧：契约 §13 末句「内容侧通过
**显式导入回执**同步显示状态，**不主动改选品库**」。回执由选品侧应用器生成
（``工程升级/p8/scripts/p8b3_selection_applier.py``，走 ``db.dao`` 既有函数并写
``review_logs``），内容侧只**接收并显示**它。
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from ..config import DATA_DIR
from ..database import SessionLocal
from ..services import selection_feedback as SF

router = APIRouter(prefix="/api/v1", tags=["selection-feedback"])

#: 本机包落盘目录。可用 ``DCC_FEEDBACK_DIR`` 覆盖（探针要写到隔离目录里）。
def _export_dir() -> Path:
    return Path(os.getenv("DCC_FEEDBACK_DIR", DATA_DIR / "selection-feedback"))


#: 错误码 → HTTP 状态。两类的区别是**调用方该做什么**：
#: 422 = 改请求再试（字段/结构问题）；409 = 先去改状态或改对象（冲突）。
_STATUS_BY_CODE = {
    "INVALID_FIELD": 422,
    "UNMAPPED_PRODUCT": 422,
    "PACKAGE_CARRIES_EXECUTABLE": 422,
    "NOT_FOUND": 404,
    "RECEIPT_MISMATCH": 409,
    "CONFLICT_STATE": 409,
}


def _raise(exc: SF.FeedbackError) -> None:
    raise HTTPException(
        status_code=_STATUS_BY_CODE.get(exc.code, 400),
        detail={"code": exc.code, "message": exc.message, "hint": exc.hint},
    )


class ActionIn(BaseModel):
    """建议动作。``action_type`` 必须在白名单内，参数键与选品侧业务函数签名一一对应。"""

    action_type: str = Field(..., description="FIX_DIMENSION/SET_STATUS/RETRACT/RECOVER/NO_CHANGE")
    product_id: str
    source_record_id: str | None = None
    params: dict = Field(default_factory=dict)
    reason: str = ""


class ExportIn(BaseModel):
    """契约 §11 的入参：``analysis_ids,product_ids``。

    ``actions`` 与 ``limitation_notes`` 是**显式补充**（契约没列，但不给就无法表达
    "内容侧建议改什么"与"已知限制"）。不给 ``actions`` 时服务生成 ``NO_CHANGE``
    （契约 §14「若决定不改变经营参数，也记录原因」）。
    """

    analysis_ids: list[str] = Field(..., min_length=1)
    product_ids: list[str] = Field(default_factory=list)
    actions: list[ActionIn] | None = None
    limitation_notes: list[str] = Field(default_factory=list)
    created_by: str | None = None
    #: ``False`` 时只算包不落盘（预览用）。默认落盘 —— 契约 §11 要求"本机包"。
    write_files: bool = True


class ReceiptIn(BaseModel):
    """回执。契约 §13：「receipt 含 feedback_id、applied_actions、actor、time」。

    ``applied_actions`` **可以是空列表**（店主决定不改），但键不能缺。
    """

    receipt: dict


@router.post("/selection-feedback/export")
def export_selection_feedback(payload: ExportIn, response: Response) -> dict:
    """导出反馈包（**JSON＋Markdown 本机包**）。

    状态码区分两件事（正文里也有 ``deduplicated``，但状态码让调用方**不必解析正文**）：

    * ``201``：新建了一份包；
    * ``200``：**同输入已经导出过**，返回的是原包（契约 §13「重复包只显示既有回执」）。
    """
    actions = ([a.model_dump() for a in payload.actions]
               if payload.actions is not None else None)
    db = SessionLocal()
    try:
        out = SF.export_package(
            db, analysis_ids=payload.analysis_ids, product_ids=payload.product_ids,
            actions=actions, created_by=payload.created_by,
            limitation_notes=payload.limitation_notes,
            out_dir=_export_dir() if payload.write_files else None,
            write_files=payload.write_files)
    except SF.FeedbackError as exc:
        _raise(exc)
    finally:
        db.close()
    response.status_code = 200 if out["deduplicated"] else 201
    return {"ok": True, "data": out}


@router.get("/selection-feedback")
def list_selection_feedback(limit: int = 50, status: str | None = None) -> dict:
    db = SessionLocal()
    try:
        rows = SF.list_feedbacks(db, limit=limit, status=status)
    finally:
        db.close()
    return {"ok": True, "data": {"items": rows, "count": len(rows)}}


@router.get("/selection-feedback/{feedback_id}")
def get_selection_feedback(feedback_id: str) -> dict:
    db = SessionLocal()
    try:
        row = SF.get_feedback(db, feedback_id)
    except SF.FeedbackError as exc:
        _raise(exc)
    finally:
        db.close()
    return {"ok": True, "data": {"feedback": row}}


@router.get("/selection-feedback/{feedback_id}/audit")
def audit_selection_feedback(feedback_id: str) -> dict:
    """对账：应用了几条、跳过几条、失败几条，**有没有同一条被应用两次**。"""
    db = SessionLocal()
    try:
        row = SF.feedback_audit(db, feedback_id)
    except SF.FeedbackError as exc:
        _raise(exc)
    finally:
        db.close()
    return {"ok": True, "data": row}


@router.post("/selection-feedback/{feedback_id}/receipt")
def import_selection_feedback_receipt(feedback_id: str, payload: ReceiptIn) -> dict:
    """**显式导入回执**（契约 §13 末句）。重复导入返回原回执，**不重复应用**。"""
    db = SessionLocal()
    try:
        out = SF.import_receipt(db, feedback_id=feedback_id, receipt=payload.receipt)
    except SF.FeedbackError as exc:
        _raise(exc)
    finally:
        db.close()
    return {"ok": True, "data": out}
