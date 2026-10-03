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
本模块的写动作是**三个清单内**（``POST /briefs`` / ``POST /briefs/{id}/approve`` /
``PATCH /briefs/{id}/openings/{key}``〔契约 **v1.1** 新增行，见 DC-02〕）
加**一个清单外**（``PATCH /briefs/{id}/shots/{seq}``，见下），外加只读 GET。

⚠️ 第三个写动作（镜头进度）**契约 §11 没有列**，为什么仍然落地：

- **它是规格明写的显式动作**：实施手册 §9 **P5.1 第 4 条**「店主可勾选到货、已拍、
  待补拍」、**P5.2 第 4 条**「UI 提供补拍原因和一键回到对应任务书条目」。
  §11 禁的是"**隐式**业务动作"（没写进规格却偷偷改了业务状态），这里恰好相反。
- **它没有业务副作用**：不加作业、不动门控、不发布、不绕过任何检查，
  **不改变** ``content_briefs.body`` / ``body_hash`` —— 只是把店主的一个勾选存下来。
  与已列出的 ``PATCH /products/{id}``（"仅内容侧字段"）同型：对既有资源的字段编辑。
- **同类先例已在库中**：「到货由店主录入」同样是 §11 未列的动作，已按
  ``POST /variants/{id}/arrival`` 落地。

完整三条论证写在迁移 ``p5a1s0s0e0t4`` 的文件头。

⚠️ **"到货"不在这个端点里**：到货是商品/规格的属性（主 PRD 六状态），走既有的
``POST /api/v1/variants/{id}/arrival``；本模块返回的镜头里带**派生**的
``arrival_state`` 供界面展示，**不复制真相**（见 ``merge_shot_progress``）。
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
    # 开头候选编辑（T20「可独立修改」；契约 v1.1 新增行）
    "OPENING_NOT_FOUND": 404,
    # 镜头进度（P5.1 第 4 条）
    "SHOT_SEQ_NOT_FOUND": 404,
    "SHOT_STATE_VERSION_CONFLICT": 409,
    # 其余（BRIEF_HAS_NO_SHOT_LIST / BRIEF_HAS_NO_OPENINGS / UNKNOWN_SHOOT_STATE /
    # SHOOT_ACTOR_REQUIRED / OPENING_TEXT_REQUIRED / OPENING_ACTOR_REQUIRED /
    # OPENING_CLAIM_UNSUPPORTED）
    # 走默认 400：那是"请求本身不对"，不是"资源不存在"。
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
    """读一份任务书。

    ``data.brief`` 里除了任务书本身的字段，另有两块**给界面用**的东西：

    - ``shot_progress`` —— 逐条的拍摄进度行（``seq`` / ``shoot_state`` /
      ``reshoot_reason`` / ``version``）；**没有行 = 还没勾过**。
    - ``shot_list`` —— **合并后**的镜头清单（正文原有的字段 + 进度 + 派生的
      ``arrival_state``）。⚠️ ``data.brief.body.shot_list`` 是**正文原文**，
      不带进度；``_sha256(body) == body_hash`` 这个不变量靠它保持。
      两者语义不同，别混用。
    """
    row = content_brief.get_brief(db, brief_id)
    if row is None:
        raise HTTPException(404, detail={"code": "BRIEF_NOT_FOUND",
                                         "message": f"任务书不存在：{brief_id}"})
    return {"ok": True, "data": {
        "brief": content_brief.brief_view(db, row),
        "claim_audit": content_brief.audit_body(row.body or {}),
    }}


class ShotProgressPatch(BaseModel):
    """任务书镜头进度的入参（实施手册 §9 P5.1 第 4 条 / P5.2 第 4 条）。

    ``shoot_state`` 的取值用 ``pattern`` 钉住（HTTP 层 422 早拦），
    服务层 ``set_shot_state`` 另有一道同值校验（供非 HTTP 调用方）。
    """

    shoot_state: str = Field(pattern="^(NOT_STARTED|SHOT|NEEDS_RESHOOT)$")
    #: 谁勾的。必填 —— 无记名勾选事后追不回"当时是谁说拍好了"
    updated_by: str
    #: P5.2 第 4 条：补拍原因。可空（规格只说"UI 提供"，没说必填）
    reshoot_reason: str | None = None
    #: 乐观锁；``0`` = "我认为这条还没被记过进度"
    expected_version: int | None = None


@router.patch("/briefs/{brief_id}/shots/{seq}")
def set_brief_shot_progress(brief_id: str, seq: int, payload: ShotProgressPatch,
                            db: Session = Depends(get_db)):
    """记录任务书里某一镜的拍摄进度（"已拍 / 待补拍" + 补拍原因）。

    ⚠️ 这是**清单外**的写动作，理由见模块 docstring 与迁移 ``p5a1s0s0e0t4`` 文件头。
    ``seq`` 就是 ``body.shot_list[].seq``（从 1 起）—— P5.2 第 4 条要的
    "一键回到对应任务书条目"靠它定位。

    "到货"不在这里：它是商品/规格属性，走 ``POST /api/v1/variants/{id}/arrival``。
    """
    brief = content_brief.get_brief(db, brief_id)
    if brief is None:
        raise HTTPException(404, detail={"code": "BRIEF_NOT_FOUND",
                                         "message": f"任务书不存在：{brief_id}"})
    try:
        row = content_brief.set_shot_state(
            db, brief=brief, seq=seq, shoot_state=payload.shoot_state,
            updated_by=payload.updated_by,
            reshoot_reason=payload.reshoot_reason,
            expected_version=payload.expected_version)
    except content_brief.ContentBriefError as exc:
        db.rollback()
        raise _fail(exc)
    db.commit()
    merged = {s["seq"]: s for s in content_brief.merge_shot_progress(
        brief.body, content_brief.list_shot_states(db, brief.id))}
    return {"ok": True, "data": {
        "progress": row.to_dict(),
        "shot": merged.get(int(seq)),
    }}


class OpeningPatch(BaseModel):
    """开头候选文案的入参（T20「三个开头候选，可独立修改」；契约 v1.1 §11 新增行）。

    ⚠️ **只改 "怎么讲"，不改 "讲什么"**：``claim_ref`` / ``claim_text`` 不在入参里，
    由服务层保持不动（B-01：不得为了变体而虚构不同商品优点）。
    """

    #: 新的候选文案。非空；会过禁词闸（事实支撑不了的断言被拒）。
    text: str
    #: 谁改的。必填 —— 无记名改文案后无法追问"当时是谁改的"
    updated_by: str
    #: 乐观锁：拿 ``GET /briefs/{id}`` 返回的 ``version`` 来对
    expected_version: int | None = None


@router.patch("/briefs/{brief_id}/openings/{key}")
def edit_brief_opening(brief_id: str, key: str, payload: OpeningPatch,
                       db: Session = Depends(get_db)):
    """改某一个开头候选的文案（**产出任务书新版本**，旧版本仍可解析）。

    语义（与契约 v1.1 新增行、DC-02 §5.1 逐条对应）：

    - ``key`` ∈ ``body.openings[].id``（``open-1`` / ``open-2`` / ``open-3``）；
    - 新的版本 ``version = 同业务键最大版本 + 1``，旧行置 ``SUPERSEDED``，
      其 ``body`` / ``body_hash`` / 批准历史**一律不动**（旧版照常 ``GET`` 得到）；
    - 新版本**不带**批准标记（文案与"被批准的那份"已经不同）；
    - 新文案过禁词闸；与当前文案**逐字相同** ⇒ 不产生新版本（``reused=true``）。

    ⚠️ 这是**清单内**的写动作（契约 v1.1 已列）。为什么不能原地改 ``body``：
    ``body_hash`` 参与"同输入 ⇒ 复用同一份"的幂等，原地改会造成
    "同 ``(brief_key, body_hash)`` 下正文与哈希不一致"。论证见 DC-02 §3 方案 C。
    """
    brief = content_brief.get_brief(db, brief_id)
    if brief is None:
        raise HTTPException(404, detail={"code": "BRIEF_NOT_FOUND",
                                         "message": f"任务书不存在：{brief_id}"})
    try:
        out = content_brief.edit_opening(
            db, brief=brief, key=key, text=payload.text,
            updated_by=payload.updated_by,
            expected_version=payload.expected_version)
    except content_brief.ContentBriefError as exc:
        db.rollback()
        raise _fail(exc)
    db.commit()
    row = out["brief"]
    db.refresh(row)
    edit = next((e for e in (row.body or {}).get(
        content_brief.OPENING_EDITS_KEY) or [] if e.get("opening_key") == key), None)
    return {"ok": True, "data": {
        "brief": row.to_dict(),
        "reused": out["reused"],
        "previous_version": out["previous_version"],
        "opening": next((o for o in (row.body or {}).get("openings") or []
                         if o.get("id") == key), None),
        "edit": edit,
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
