"""剪辑计划接口（契约 §3 ``edit_plans`` / §7 ``EditPlan契约`` / §11；主 PRD §10；T22/T23）。

**为什么单独一个模块**：实施手册 §3 要求「``backend/app/api/`` 沿用路由组织，
新增契约接口；**不把业务计算写在路由里**」。这里只做入参校验 + 状态码映射，
排计划全在 ``services/edit_plan.py``。

契约 §11 的那一行原文：

    | POST /edit-plans | brief_version,seed | 缺必需段返回可审阅缺口，**不渲染** |

两个端点，各自的"合法性"
------------------------

1. ``POST /edit-plans`` —— 契约 §11 **已列出**。行为逐字对齐：
   - 返回**可审阅缺口**（``missing_sections``），**不渲染**（本模块不碰 ``video_outs``）；
   - **幂等**：同一 ``brief_version`` + 同一镜头池指纹 + 同一 ``seed`` ⇒ 命中同一行
     （``created=false``），不产生新计划版本。

2. ``GET /edit-plans`` / ``GET /edit-plans/{id}`` —— **只读**。契约 §11 表尾
   「未列表的普通详情/列表 GET 可按同规范补充，**不得新增隐式业务动作**」⇒ 允许，
   且**无副作用**（不重排、不落库；候选明细是**重算**出来的只读快照）。

3. ``POST /edit-plans/{plan_id}/render`` —— T23 的渲染入口（契约 §11 新增的显式动作）。
   行为逐字对齐 T23：**FFmpeg 直出与剪映草稿读同一份 EditPlan**；节拍取**实际 BGM** 的
   节拍点；卡点**不切断口播**；字幕按**可配置内部安全区**排版。
   - 缺必需段的计划（``NEEDS_INPUT``）⇒ **拒绝渲染**（``409 PLAN_NEEDS_INPUT``）；
   - ``dry_run=true`` ⇒ 只回"将会怎么做"，**零副作用**。
   业务逻辑全在 ``services/render_plan.py``；本模块只做状态码映射。
   - **T35**：计划批准后上游输入已变 ⇒ ``409 STALE_INPUT``（**不沿用旧批准**），
     响应体里 ``changes`` 列明变了哪几项。

4. ``GET /edit-plans/{id}/freshness`` —— **只读**（T35）。契约 §11 表尾「未列表的普通
   详情/列表 GET 可按同规范补充，**不得新增隐式业务动作**」⇒ 允许：它**只回答一个问题**
   （输入还新不新鲜），不重排、不改 status、不落库。判定全在 ``services/plan_freshness.py``。

⚠️ **入参口径的一处解释（写出来免得日后对不上账）**
--------------------------------------------------
契约里 ``brief_version`` 是简写（契约 §7 的文档里叫 ``brief_version_id``）。本工程的任务书
实体是 ``content_briefs``，它的**每一版是一个独立行**（``content_brief.generate_brief`` 出新版时
``id=_new_id()``，旧行置 ``SUPERSEDED``；业务键 ``brief_key`` 才跨版本稳定）。
⇒ ``content_briefs.id`` **已经唯一确定某一版**，不存在"一个 id 下挂多个 version"。

因此本端点的口径是：

- ``brief_id``（必填）—— **具体哪一版**任务书（即 ``content_briefs.id``）；
- ``brief_version``（可选）—— 期望的版本号，**只做一致性校验**：给了且与该行的 ``version``
  不符 ⇒ ``404 BRIEF_VERSION_NOT_FOUND``（防止调用方拿着旧缓存的行 id 还以为是最新的）。

❌ **不把"不传 version = 自动取最新版"做进来** —— 那需要按 ``brief_key`` 反查最新行，
而从"某一版"到"最新版"是**调用方的选择**（``GET /briefs`` 列表里第一行就是最新）。
让 POST 替调用方猜"你要的是最新版"，会把"给旧版补排一次计划"这件事变成做不到。
**若正本口径不同，以正本为准**（本节已把解释留在代码里）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import ContentBrief
from ..services import edit_plan, plan_freshness, render_plan

router = APIRouter(prefix="/api/v1", tags=["edit-plans"])

#: ``EditPlanError.code`` → HTTP 状态码。**未列出的码一律 400** ——
#: 但"未列出"不是"可以随便加"：新增码时必须回来补这张表（与 content_briefs 同约定）。
_ERROR_STATUS = {
    "BRIEF_NOT_FOUND": 404,
    "BRIEF_VERSION_NOT_FOUND": 404,
    "PLAN_NOT_FOUND": 404,
    # T23 渲染：缺必需段是**状态冲突**（计划本身合法，只是不具备渲染条件）⇒ 409
    "PLAN_NEEDS_INPUT": 409,
    "PLAN_PRODUCTION_BLOCKED": 409,
    # 素材文件缺失：同样是"当前状态不允许"，不是请求写错 ⇒ 409
    "ASSET_FILE_MISSING": 409,
    # T35：计划批准后输入已变 ⇒ 状态冲突（计划本身合法，只是**不能再按旧批准渲染**）⇒ 409
    "STALE_INPUT": 409,
    "FFMPEG_FAILED": 500,
    "OUTPUT_MISSING": 500,
    # 其余（BRIEF_HAS_NO_SHOT_LIST / BAD_MODE）走默认 400：那是"请求本身不对"。
}


def _fail(code: str, message: str, hint: str = "",
          extra: dict | None = None) -> HTTPException:
    detail: dict = {"code": code, "message": message, "hint": hint}
    # T35：``STALE_INPUT`` 这类错误自带结构化明细（变了哪几项），原样透出给界面
    if extra:
        detail.update(extra)
    return HTTPException(_ERROR_STATUS.get(code, 400), detail=detail)


class PlanCreate(BaseModel):
    """契约 §11 ``POST /edit-plans`` 的入参。"""

    brief_id: str = Field(min_length=1)
    #: 期望的任务书版本号；**只做一致性校验**（不传就不校验）。见模块 docstring 的口径解释。
    brief_version: int | None = None
    seed: int = 0
    #: 探索概率，默认 0（**默认确定性**）。>0 时只在硬过滤通过池内抽样（T22 原文）。
    explore_probability: float = 0.0
    created_by: str | None = None


def _resolve_brief(db: Session, brief_id: str, version: int | None) -> ContentBrief:
    """按 **行 id** 取任务书；``version`` 给了就校验一致（见模块 docstring）。"""
    brief = db.get(ContentBrief, brief_id)
    if brief is None:
        raise _fail("BRIEF_NOT_FOUND", f"任务书不存在：{brief_id}",
                    "先 GET /api/v1/briefs 确认 brief_id")
    if version is not None and brief.version != version:
        raise _fail("BRIEF_VERSION_NOT_FOUND",
                    f"任务书 {brief_id} 的版本是 {brief.version}，不是 {version}",
                    "每一版任务书是**独立一行**；要另一版请用那一版的 id")
    return brief


@router.post("/edit-plans")
def create_edit_plan(payload: PlanCreate, db: Session = Depends(get_db)):
    """按任务书排一版统一剪辑计划（**缺必需段则返回缺口，不渲染**）。"""
    brief = _resolve_brief(db, payload.brief_id, payload.brief_version)
    try:
        plan, created = edit_plan.create_plan(
            db, brief=brief, seed=payload.seed,
            explore_probability=payload.explore_probability,
            created_by=payload.created_by)
    except edit_plan.EditPlanError as exc:
        db.rollback()
        raise _fail(exc.code, exc.message, exc.hint)
    return {"ok": True, "data": {
        "plan_id": plan.id, "status": plan.status, "created": created,
        "version": plan.version, "brief_version": plan.brief_version,
        "input_hash": plan.input_hash, "seed": plan.seed,
        # 契约 §11「缺必需段返回**可审阅缺口**」—— 缺口就在这份文档里，直接可读
        "missing_sections": (plan.quality_constraints or {}).get("missing_sections", []),
        "segment_count": len(plan.segments or []),
        "total_duration_ms": plan.total_duration_ms,
        "document": plan.to_document(),
    }}


@router.get("/edit-plans")
def list_edit_plans(brief_id: str | None = None, status: str | None = None,
                    limit: int = 50, db: Session = Depends(get_db)):
    rows = edit_plan.list_plans(db, brief_id=brief_id, status=status, limit=limit)
    return {"ok": True, "data": {
        "count": len(rows),
        "items": [{"id": p.id, "brief_id": p.brief_id,
                   "brief_version": p.brief_version, "version": p.version,
                   "status": p.status, "seed": p.seed,
                   "segment_count": len(p.segments or []),
                   "total_duration_ms": p.total_duration_ms,
                   "created_at": p.created_at.isoformat() if p.created_at else None}
                  for p in rows]}}


@router.get("/edit-plans/{plan_id}")
def get_edit_plan(plan_id: str, db: Session = Depends(get_db)):
    """读一份计划：契约 §7 的文档 + **只读**的候选明细（店主据此预览/替换候选）。"""
    plan = edit_plan.get_plan(db, plan_id)
    if plan is None:
        raise _fail("PLAN_NOT_FOUND", f"计划不存在：{plan_id}", "先 GET /api/v1/edit-plans 列表")
    doc = edit_plan.plan_document(db, plan)
    return {"ok": True, "data": {
        "plan": plan.to_dict(), "document": doc,
        "missing_sections": doc.get("missing_sections", []),
        "candidates": doc.get("candidates", []),
        # ⚠️ 只读端点**不渲染**、不改 status；这里回一个显式的"没有副作用"标记
        "side_effects": None,
    }}


@router.get("/edit-plans/{plan_id}/freshness")
def get_plan_freshness(plan_id: str, verify_files: bool = True,
                       db: Session = Depends(get_db)):
    """**只读**回答：这份计划冻结的输入，现在还是不是那些输入？（T35）

    判决对象是计划当时**冻结下来**的上游输入（事实/模板/素材文件/任务书/镜头池），
    与"此刻的真相"之间的差异。**只读**：不重排、不改 status、不落库（同 GET 详情约定）。

    ⚠️ **三态，别把"没判"读成"通过"**：

    * ``evaluated=false`` —— 该计划没有冻结快照（本批之前建的），**没有做判定**；
    * ``evaluated=true, stale=false`` —— 判过，输入没变；
    * ``evaluated=true, stale=true`` —— 判过，输入变了（``changes`` 逐项列明）。

    ``verify_files=false`` ⇒ **不读盘**（只比库列 + 文件存在性），供列表类只读展示；
    默认 ``true`` ⇒ 逐个素材**重新算 sha256**（同名文件被覆盖也能发现）。
    """
    plan = edit_plan.get_plan(db, plan_id)
    if plan is None:
        raise _fail("PLAN_NOT_FOUND", f"计划不存在：{plan_id}", "先 GET /api/v1/edit-plans 列表")
    report = plan_freshness.check_plan_freshness(db, plan, verify_files=verify_files)
    return {"ok": True, "data": {
        "plan_id": plan.id,
        "evaluated": report["evaluated"], "stale": report["stale"],
        "verify_files": report["verify_files"], "checked": report["checked"],
        "changes": report["changes"], "remedy": report.get("remedy"),
        "reason": report.get("reason"), "digest": report.get("digest"),
        # ⚠️ 与 GET 详情一样，显式声明"没有副作用"
        "side_effects": None,
    }}


class RenderRequest(BaseModel):
    """``POST /edit-plans/{plan_id}/render`` 的入参（T23）。

    ⚠️ ``dry_run=True`` 时**只回答"将会怎么做"**（解析结果 + 命令摘要 + 字幕几何），
    **不落 ``video_outs``、不建草稿目录、不写临时文件**。
    """

    #: ``ffmpeg`` 直出 mp4；``draft`` 生成剪映草稿。二者读**同一份**计划。
    mode: str = Field(default="ffmpeg", pattern="^(ffmpeg|draft)$")
    dry_run: bool = False
    add_subtitle: bool = True
    #: 是否按 BGM 的**真实节拍**卡点（不切断口播）。
    beat_sync: bool = True
    draft_name: str | None = None


@router.post("/edit-plans/{plan_id}/render")
def render_edit_plan(plan_id: str, payload: RenderRequest | None = None,
                     db: Session = Depends(get_db)):
    """按计划渲染（FFmpeg 直出 / 剪映草稿）。缺必需段的计划**拒绝渲染**。"""
    payload = payload or RenderRequest()
    plan = edit_plan.get_plan(db, plan_id)
    if plan is None:
        raise _fail("PLAN_NOT_FOUND", f"计划不存在：{plan_id}", "先 GET /api/v1/edit-plans 列表")
    try:
        result = render_plan.render(
            db, plan, mode=payload.mode, dry_run=payload.dry_run,
            add_subtitle=payload.add_subtitle, beat_sync=payload.beat_sync,
            draft_name=payload.draft_name)
    except render_plan.RenderError as exc:
        db.rollback()
        # T35：STALE_INPUT 自带"变了哪几项"，透出给界面（其余码没有这个属性）
        changes = getattr(exc, "changes", None)
        raise _fail(exc.code, exc.message, exc.hint,
                    {"changes": changes} if changes else None)
    return {"ok": bool(result.get("ok")), "data": result}
