"""内容任务书接口（契约 §11 ``POST /briefs`` / ``POST /briefs/{version}/approve``、
§3 ``content_briefs``；主 PRD §8 B-01/B-02；实施手册 P5.1；验收 T20）。

**为什么单独一个模块**：实施手册 §3 要求「``backend/app/api/`` 沿用路由组织，
新增契约接口；**不把业务计算写在路由里**」。这里只做参数校验 + 状态码映射，
结构生成全在 ``services/content_brief.py``。

契约 §11 那两行的原文是：

    | POST /briefs | variants,template_version,objective | 返回生成任务 |
    | POST /briefs/{version}/approve | 确认项 | 未确认事实拒绝 |

逐项落点：
- **variants** → ``variants``（字符串 id 或 ``{"variant_id","role"}``；B-02 要显式
  区分主商品与辅助商品）
- **template_version** → ``template_version``；缺省则用内置默认段落骨架，
  响应里 ``segments_source`` 会如实写 ``default``
- **objective** → ``objective``（写进正文的目标人群/情境）
- **返回生成任务** → 返回**完整任务书**（``body``）。⚠️ 这里刻意**没有**走作业框架：
  生成是纯本地计算（不调模型、不读媒体），毫秒级；套一层"提交作业 → 轮询"
  只会让 T20 的"打开就能看"变成"等一个作业"。**这不是把异步省掉**，
  而是这件事本来就不是异步的。将来若接了模型层，再按 P4 的作业框架改造。
- **未确认事实拒绝** → ``approve`` 里由 ``unknown_facts`` / ``fact_gaps`` 判定。

⚠️ §11 同时写着「未列表的普通详情/列表 GET 可按同规范补充，**不得新增隐式业务动作**」——
所以本模块只有 ``POST /briefs`` 与 ``POST /briefs/{id}/approve`` 两个写动作
（契约列出的那两行），外加只读 GET。

⚠️ **P5.1 第 4 条的"店主可勾选到货/已拍/待补拍"本批只做了一半**：
任务书里每镜带 ``shoot_state``（初始 ``NOT_STARTED``）与 ``required`` 标记，
但**没有**"改进度"的写端点 —— 契约 §11 没有列它，加一个就是"隐式业务动作"。
这一点已写进报告，不当作已完成。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..services import content_brief

router = APIRouter(prefix="/api/v1", tags=["content-briefs"])

#: ``ContentBriefError.code`` → HTTP 状态码。**未列出的码一律 400** ——
#: 但"未列出"不是"可以随便加"：新增码时必须回来补这张表。
_ERROR_STATUS = {
    "VARIANT_NOT_FOUND": 404,
    "TEMPLATE_VERSION_NOT_FOUND": 404,
    "BRIEF_NOT_FOUND": 404,
    "BRIEF_VERSION_CONFLICT": 409,
    "BRIEF_SUPERSEDED": 409,
}


def _fail(exc: content_brief.ContentBriefError) -> HTTPException:
    status = _ERROR_STATUS.get(exc.code, 400)
    return HTTPException(status, detail={
        "code": exc.code, "message": exc.message, "hint": exc.hint})


class BriefCreate(BaseModel):
    """契约 §11 ``POST /briefs`` 的入参。"""

    #: 规格 id 字符串，或 ``{"variant_id": …, "role": "primary"|"support"}``
    variants: list[Any] = Field(min_length=1)
    objective: str | None = None
    template_version: str | None = None
    created_by: str | None = None


class BriefApprove(BaseModel):
    approved_by: str
    #: 乐观锁：拿 ``GET /briefs/{id}`` 返回的 ``version`` 来对
    expected_version: int | None = None


@router.post("/briefs")
def create_brief(payload: BriefCreate, db: Session = Depends(get_db)):
    """生成一份内容任务书（T20「让店主仅看任务书就能准备一次拍摄」）。

    幂等：同样的输入不产生新版本，返回 ``reused=true`` 与已存在的那一行。
    输入变了才产生 ``version+1``，同业务键的旧行置 ``SUPERSEDED``。
    """
    try:
        out = content_brief.generate_brief(
            db, variants=payload.variants, objective=payload.objective,
            template_version_id=payload.template_version,
            created_by=payload.created_by)
    except content_brief.ContentBriefError as exc:
        db.rollback()
        raise _fail(exc)
    db.commit()
    brief = out["brief"]
    return {"ok": True, "data": {
        "brief": brief.to_dict(),
        "reused": out["reused"],
        "previous_version": out["previous_version"],
        # 禁词闸的自检结果：空列表 = 正文里没有"事实支撑不了"的断言
        "claim_audit": content_brief.audit_body(brief.body or {}),
    }}


@router.get("/briefs")
def list_content_briefs(status: str | None = None, limit: int = 50,
                        db: Session = Depends(get_db)):
    rows = content_brief.list_briefs(db, status=status, limit=limit)
    return {"ok": True, "data": {
        "count": len(rows), "items": [r.to_dict() for r in rows]}}


@router.get("/briefs/{brief_id}")
def get_content_brief(brief_id: str, db: Session = Depends(get_db)):
    row = content_brief.get_brief(db, brief_id)
    if row is None:
        raise HTTPException(404, detail={"code": "BRIEF_NOT_FOUND",
                                         "message": f"任务书不存在：{brief_id}"})
    return {"ok": True, "data": {
        "brief": row.to_dict(),
        "claim_audit": content_brief.audit_body(row.body or {}),
    }}


@router.post("/briefs/{brief_id}/approve")
def approve_content_brief(brief_id: str, payload: BriefApprove,
                          db: Session = Depends(get_db)):
    """批准任务书（契约 §11：**未确认事实拒绝**）。

    契约把路径写成 ``POST /briefs/{version}/approve`` —— 本实现里
    "一个版本 = 一行"，所以 ``{version}`` 就是这一行的 ``id``；
    版本号本身用 ``expected_version`` 做乐观锁。
    """
    row = content_brief.get_brief(db, brief_id)
    if row is None:
        raise HTTPException(404, detail={"code": "BRIEF_NOT_FOUND",
                                         "message": f"任务书不存在：{brief_id}"})
    try:
        content_brief.approve_brief(
            db, brief=row, approved_by=payload.approved_by,
            expected_version=payload.expected_version)
    except content_brief.ContentBriefError as exc:
        db.rollback()
        raise _fail(exc)
    db.commit()
    db.refresh(row)
    return {"ok": True, "data": row.to_dict()}
