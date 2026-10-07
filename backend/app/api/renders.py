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
   - ① 它只回写**这条资源自己的报告字段**（``quality_report``），不是业务状态：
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
from ..models import VideoOut
from ..services import quality_gate as qg

router = APIRouter(prefix="/api/v1", tags=["renders"])


def _video_out_or_404(db: Session, video_out_id: int) -> VideoOut:
    vo = db.get(VideoOut, video_out_id)
    if vo is None:
        raise HTTPException(404, "成片不存在")
    return vo


def _quality_payload(vo: VideoOut) -> dict:
    return {
        "video_out_id": vo.id,
        "file_path": vo.file_path,
        "status": vo.status,
        # 机械必检与人工复核**分字段返回**（原文：机械通过独立于人工内容审核）
        "quality_report": vo.quality_report,
        "review_report": vo.review_report,
    }


@router.get("/renders/{video_out_id}/quality")
def get_quality(video_out_id: int, db: Session = Depends(get_db)):
    """读回这条成片已落盘的质量报告（**不自动重跑**：GET 不许有副作用）。

    ``quality_report`` 为 ``null`` 表示**这条路还没跑过**，而不是"跑过了没问题"：
    两者必须能从响应里分清，否则"没判"会被读成"判过了"。
    """
    vo = _video_out_or_404(db, video_out_id)
    return {"ok": True, "data": _quality_payload(vo)}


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
    db.commit()
    db.refresh(vo)
    return {"ok": True, "data": _quality_payload(vo)}


class ReviewSubmit(BaseModel):
    """契约 §11 ``POST /renders/{id}/review`` 的入参（检查项、决定、reason）。"""

    #: 复选项：键取 ``quality_gate.REVIEW_ITEMS``（C-03 八项 + T25 补充四项）。
    checks: dict[str, bool] = Field(default_factory=dict)
    decision: str = Field(pattern="^(APPROVED|NEEDS_FIX|REJECTED)$")
    reason: str = ""
    reviewer: str = Field(min_length=1)


@router.post("/renders/{video_out_id}/review")
def submit_review(video_out_id: int, payload: ReviewSubmit,
                  db: Session = Depends(get_db)):
    """人工复核签署（主 PRD §10 C-03「初期每条必审；保存勾选项和修改原因」）。

    ⚠️ **任一项为假却标 APPROVED 会被拒收（400）** —— 原文「关键项任何一项失败
    都退回具体镜头/事实；**不能平均打分掩盖串货或虚假承诺**」。
    """
    vo = _video_out_or_404(db, video_out_id)
    try:
        review = qg.build_review(checks=payload.checks, decision=payload.decision,
                                 reason=payload.reason, reviewer=payload.reviewer)
    except qg.QualityGateError as exc:
        raise HTTPException(400, f"INVALID_REVIEW: {exc}") from exc

    vo.review_report = review.as_dict()
    db.commit()
    db.refresh(vo)

    data = _quality_payload(vo)
    # 能否发布 = 落盘的机械报告 + **本次**复核结论（不拿库里旧复核顶替）
    data["verdict"] = qg.publishable_from_stored(vo.quality_report, review)
    data["review_items"] = list(qg.REVIEW_ITEMS)
    data["review_labels"] = dict(qg.REVIEW_LABELS)
    return {"ok": True, "data": data}
