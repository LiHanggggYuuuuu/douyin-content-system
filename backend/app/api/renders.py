"""成片质量门控接口（主 PRD §10 C-03；契约 §3 ``render_versions``、§11、§12）。

**为什么单独一个模块**：实施手册 §3 要求「``backend/app/api/`` 沿用路由组织，
新增契约接口；**不把业务计算写在路由里**」。这里只做参数校验 + 状态码映射，
判据全在 ``services/quality_gate.py``。

契约 §11 那一行原文：

    | POST /renders/{id}/review | 检查项、决定、reason | 明确待修/批准 |

⚠️ **路径里的 ``{video_out_id}`` 是 render id 的"当前替身"** —— 契约 §3 的目标
实体 ``render_versions`` 要等 P6.1 落 ``edit_plans`` 时才建（理由与逐项映射写在
迁移 ``p6a1q0g0a0t1`` 的文件头）。接口形状按契约走，资源先用 ``video_outs.id``。

三个端点，各自的"合法性"
------------------------

1. ``GET /renders/{id}/quality`` —— **只读**。契约 §11 表尾「未列表的普通详情/
   列表 GET 可按同规范补充」⇒ 允许，且**无副作用**（不自动重跑）。

2. ``POST /renders/{id}/quality`` —— **清单外的写动作**，按 P5 批 5/6 的同一纪律
   逐条论证它不是"隐式业务动作"：
   - ① 它只回写**这条资源自己的报告字段**（``quality_report``，文件变化时失效旧人工批准），不是业务状态：
     不改 ``status``、不加作业、不动生产门控、不发布、不改任何别的对象的字段；
   - ② 与**已列出**的 ``POST /renders/{id}/review`` 同源同族：review 是人对
     同一份报告的确认，check 是机器重新产出这份报告，二者作用于同一组字段；
   - ③ 有同类先例：``POST /variants/{id}/arrival``（"到货"）、
     ``PATCH /products/{id}``（"仅内容侧字段"）都是"对既有资源自己字段的显式写"；
   - ④ **替代方案（把重跑塞进 review）是错的** —— 那等于"复核人在看一份会在
     复核过程中变的报告"。审阅对象与被审阅对象必须分开，否则"我看到的是哪一版"
     就说不清。

3. ``POST /renders/{id}/review`` —— 契约 §11 **已列出**。

⚠️ 契约 §11 还写着「**不得新增隐式业务动作**」。「隐式」指的是"没写进规格、
却偷偷改了业务状态"。本模块三个端点都不改业务状态；``publishable`` 只是**算出来
的结论**，不是被写回去的状态位 —— 主 PRD §10 C-03 原文「异常导致 QUALITY_FAILED，
**不自动标记可发布**」，所以这里连 ``video_outs.status`` 都不碰。
"""
from __future__ import annotations

from dataclasses import replace

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import EditPlan, VideoOut
from ..services import quality_gate as qg

router = APIRouter(prefix="/api/v1", tags=["renders"])


def _video_out_or_404(db: Session, video_out_id: int) -> VideoOut:
    vo = db.get(VideoOut, video_out_id)
    if vo is None:
        raise HTTPException(404, "成片不存在")
    return vo


def _quality_payload(db: Session, vo: VideoOut) -> dict:
    """这条成片的完整可审阅视图。

    除了两份报告，还带上**复核清单本身**（项 id / 中文标签 / 来源）与**该成片所依据
    计划允许的退回指向范围** —— 界面要用它们渲染勾选位与指向候选。**清单只从后端
    常量来**，前端不许自己写死一份：两处清单各自演化，迟早对不上。
    """
    scope = _plan_scope(db, vo.plan_id)
    return {
        "video_out_id": vo.id,
        "file_path": vo.file_path,
        "status": vo.status,
        "plan_id": vo.plan_id,
        # 机械必检与人工复核**分字段返回**（原文：机械通过独立于人工内容审核）
        "quality_report": vo.quality_report,
        "review_report": vo.review_report,
        # 复核清单 = C-03 八项 + T25 补充四项（后端单一来源）
        "review_items": list(qg.REVIEW_ITEMS),
        "review_labels": dict(qg.REVIEW_LABELS),
        "review_sources": dict(qg.REVIEW_SOURCES),
        # 计划允许的指向范围（``None`` = 这条成片没有关联计划，界面要如实说明）
        "plan_scope": None if scope is None else {
            "plan_id": scope["plan_id"],
            "shot_ids": sorted(scope["shot_ids"]),
            "asset_ids": sorted(scope["asset_ids"]),
            "fact_version_ids": sorted(scope["fact_version_ids"]),
        },
    }


@router.get("/renders/{video_out_id}/quality")
def get_quality(video_out_id: int, db: Session = Depends(get_db)):
    """读回这条成片已落盘的质量报告（**不自动重跑**：GET 不许有副作用）。

    ``quality_report`` 为 ``null`` 表示**这条路还没跑过**，而不是"跑过了没问题"：
    两者必须能从响应里分清，否则"没判"会被读成"判过了"。
    """
    vo = _video_out_or_404(db, video_out_id)
    return {"ok": True, "data": _quality_payload(db, vo)}


class QualityRun(BaseModel):
    """重跑机械必检的入参（**全部可选**）。

    ``plan`` 给契约 §7 形状的 EditPlan；给了之后"计划时长 / 字幕越界 / 必需段"
    这些判据才有得判。不给就是"只用契约 §10 C-02 的默认规格判文件本身"。
    """

    plan: dict | None = None
    #: 渲染**实际**包含的段落 id。**必须由调用方提供** —— 不许用计划自证计划。
    output_sections: list[str] | None = None
    asset_ids: list[int] | None = None
    fact_version_ids: list[str] | None = None
    safe_area: list[float] | None = None


def _spec_of(payload: QualityRun) -> qg.RenderSpec:
    safe = qg.DEFAULT_SAFE_AREA
    if payload.safe_area is not None:
        if len(payload.safe_area) != 4 or any(not (0.0 <= v <= 1.0) for v in payload.safe_area):
            raise HTTPException(400, "INVALID_FILTER: safe_area 必须是 4 个 0–1 之间的数")
        safe = tuple(float(v) for v in payload.safe_area)  # type: ignore[assignment]

    if payload.plan is not None:
        spec = qg.spec_from_plan(payload.plan, output_sections=payload.output_sections,
                                 safe_area=safe)
    else:
        spec = qg.RenderSpec(
            output_sections=None if payload.output_sections is None
            else tuple(payload.output_sections),
            safe_area=safe,
        )
    if payload.asset_ids is not None:
        spec = replace(spec, asset_ids=tuple(payload.asset_ids))
    if payload.fact_version_ids is not None:
        spec = replace(spec, fact_version_ids=tuple(payload.fact_version_ids))
    return spec


@router.post("/renders/{video_out_id}/quality")
def run_quality(video_out_id: int, payload: QualityRun | None = None,
                db: Session = Depends(get_db)):
    """重跑机械必检（+ 业务必检）并把报告写回这条成片。

    ⚠️ **只写报告字段**：不改 ``status``、不发布、不动门控。``publishable``
    是算出来的结论。
    """
    vo = _video_out_or_404(db, video_out_id)
    if not vo.file_path:
        raise HTTPException(404, "MEDIA_MISSING: 这条成片没有文件路径，无从质检")
    spec = _spec_of(payload or QualityRun())
    verdict = qg.gate_file(vo.file_path, spec, db=db)
    vo.quality_report = verdict.as_dict()
    review = qg.ReviewReport.from_stored(vo.review_report)
    if (review is not None and review.approved
            and (not verdict.technical.file_hash
                 or review.file_hash != verdict.technical.file_hash)):
        vo.review_report = None
    db.commit()
    db.refresh(vo)
    return {"ok": True, "data": _quality_payload(db, vo)}


class RejectionIn(BaseModel):
    """一条退回指向：**具体镜头 / 素材 / 事实版本** 至少落一个。

    主 PRD §10 C-03 / T25 原文「关键项任何一项失败都退回具体镜头/事实」。
    形状校验在 ``quality_gate.build_review``；**"这条指向是否属于本成片所依据的
    计划"** 在下面 ``_check_rejections_within_plan`` 单独判（那一步要连库）。
    """

    item: str
    shot_id: str | None = None
    asset_id: int | None = None
    fact_version_id: str | None = None
    note: str = ""


class ReviewSubmit(BaseModel):
    """契约 §11 ``POST /renders/{id}/review`` 的入参（检查项、决定、reason）。"""

    #: 复选项：键取 ``quality_gate.REVIEW_ITEMS``（C-03 八项 + T25 补充四项）。
    checks: dict[str, bool] = Field(default_factory=dict)
    decision: str = Field(pattern="^(APPROVED|NEEDS_FIX|REJECTED)$")
    reason: str = ""
    reviewer: str = Field(min_length=1)
    #: 退回指向（非批准决定下，每个判 False 的项都必须有至少一条）。
    rejections: list[RejectionIn] = Field(default_factory=list)


def _plan_scope(db: Session, plan_id: str | None) -> dict | None:
    """读回该成片依据的计划，给出**允许被退回指向**的三类 id 集合。

    ⚠️ 只读 ``edit_plans`` 那一行（``to_document()`` 的契约 §7 形状），
    **不去查**它引用的镜头/素材当前是否还在库 —— 这里判的是"指向是否属于这份
    计划的输入"，不是"指向是否真实存在"。两件事，别混。
    """
    if not plan_id:
        return None
    plan = db.get(EditPlan, str(plan_id))
    if plan is None:
        return None
    doc = plan.to_document()
    segs = doc.get("segments") or []

    def _as_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    shot_ids = {str(s["shot_id"]) for s in segs if s.get("shot_id")}
    asset_ids = {i for i in (_as_int(s.get("asset_id")) for s in segs) if i is not None}
    fact_ids = {str(v) for v in (doc.get("fact_version_ids") or [])}
    return {"plan_id": plan.id, "shot_ids": shot_ids, "asset_ids": asset_ids,
            "fact_version_ids": fact_ids}


def _check_rejections_within_plan(db: Session, vo: VideoOut,
                                  rejections: list[RejectionIn]) -> dict:
    """校验退回指向落在**本成片所依据的计划**之内。返回"到底做没做这次校验"。

    ⚠️ 三态：没有计划（``plan_id`` 为空或计划已不在库）时**不做**这项校验，
    如实返回 ``checked=False`` 与原因 —— 不许把它写成"校验通过"。没做校验的
    退回照样能落库（那时人给的指向无从机器核对），但结论里必须看得见这件事。
    """
    scope = _plan_scope(db, vo.plan_id)
    if scope is None:
        return {"checked": False,
                "reason": "该成片没有关联计划（plan_id 为空或计划不在库），未做计划内指向校验",
                "plan_id": vo.plan_id}

    outside: list[str] = []
    for r in rejections:
        if r.shot_id is not None and str(r.shot_id) not in scope["shot_ids"]:
            outside.append(f"{r.item}: shot_id={r.shot_id} 不在计划 {scope['plan_id']} 的镜头里")
        if r.asset_id is not None and r.asset_id not in scope["asset_ids"]:
            outside.append(f"{r.item}: asset_id={r.asset_id} 不在计划 {scope['plan_id']} 的素材里")
        if r.fact_version_id is not None and str(r.fact_version_id) not in scope["fact_version_ids"]:
            outside.append(
                f"{r.item}: fact_version_id={r.fact_version_id} 不是计划 {scope['plan_id']} 钉住的事实版本")
    if outside:
        raise HTTPException(400, "INVALID_REVIEW: 退回指向不属于该计划 —— " + "；".join(outside))

    return {"checked": True, "plan_id": scope["plan_id"],
            "checked_against": {"shot_ids": sorted(scope["shot_ids"]),
                                "asset_ids": sorted(scope["asset_ids"]),
                                "fact_version_ids": sorted(scope["fact_version_ids"])}}


@router.post("/renders/{video_out_id}/review")
def submit_review(video_out_id: int, payload: ReviewSubmit,
                  db: Session = Depends(get_db)):
    """人工复核签署（主 PRD §10 C-03「初期每条必审；保存勾选项和修改原因」）。

    ⚠️ **任一项为假却标 APPROVED 会被拒收（400）** —— 原文「关键项任何一项失败
    都退回具体镜头/事实；**不能平均打分掩盖串货或虚假承诺**」。
    非批准决定下，每个判 False 的项还必须带至少一条**结构化退回指向**。
    """
    vo = _video_out_or_404(db, video_out_id)
    rejections = [r.model_dump() for r in payload.rejections]
    try:
        review = qg.build_review(checks=payload.checks, decision=payload.decision,
                                 reason=payload.reason, reviewer=payload.reviewer,
                                 rejections=rejections)
    except qg.QualityGateError as exc:
        raise HTTPException(400, f"INVALID_REVIEW: {exc}") from exc

    # 形状过了再看指向落在哪：不属于本计划的退回拒收（不入库）
    scope = _check_rejections_within_plan(db, vo, payload.rejections)

    if review.approved:
        current_hash = qg.file_hash_of(vo.file_path) if vo.file_path else None
        if current_hash is None:
            raise HTTPException(409, "MEDIA_MISSING: 成片文件不可读，无法签署人工批准")
        quality_hash = ((vo.quality_report or {}).get("technical") or {}).get("file_hash")
        if quality_hash is not None and current_hash != quality_hash:
            raise HTTPException(409, "STALE_RENDER: 当前文件未经过本次质检，请先重新质检再复核")
        review = replace(review, file_hash=current_hash)

    vo.review_report = review.as_dict()
    db.commit()
    db.refresh(vo)

    data = _quality_payload(db, vo)
    # 能否发布 = 落盘的机械报告 + **本次**复核结论（不拿库里旧复核顶替）
    data["verdict"] = qg.publishable_from_stored(vo.quality_report, review)
    # 这次退回到底有没有做过"计划内"校验，如实放在响应里（不是"校验通过"）
    data["rejection_scope"] = scope
    return {"ok": True, "data": data}
