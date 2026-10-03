"""镜头接口（契约 §11 ``PATCH /shots/{id}``；契约 §3 ``asset_shots``；
主 PRD §9 A 模块；验收 T21）。

**为什么单独一个模块**：实施手册 §3 要求「``backend/app/api/`` 沿用路由组织，
新增契约接口；**不把业务计算写在路由里**」。这里只做参数校验 + 状态码映射，
判断逻辑全在 ``services/asset_index.py``（``plan_shots`` / ``update_shot``）。

契约 §11 那一行的原文是：

    | PATCH /shots/{id} | 区间、variant_ids、确认状态、expected_version | 重新验证时长与身份 |

逐项落点：
- **区间** → ``start_ms`` / ``end_ms``（可只改一端）
- **variant_ids** → 该镜头画面里出现的规格集合（多商品显式标注，T21）
- **确认状态** → ``status``（``READY`` / ``NEEDS_REVIEW`` / ``EXCLUDED``）
- **expected_version** → 乐观并发；不符即 409，不覆盖别人的改动
- **重新验证时长与身份** → ``update_shot`` 里**现场重新探测原片时长**并重校规格存在性

⚠️ §11 同时写着「未列表的普通详情/列表 GET 可按同规范补充，**不得新增隐式业务动作**」——
所以本模块**只增了只读 GET**，没有另开"重新切分"之类的 POST：
重复导入同一文件时由上传链路自行补齐索引（见 ``api/assets.py``）。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Asset
from ..services import asset_index

router = APIRouter(prefix="/api/v1", tags=["asset-shots"])

#: ``AssetIndexError.code`` → HTTP 状态码。**未列出的码一律 400** ——
#: 但"未列出"不是"可以随便加"：新增码时必须回来补这张表，否则 404/409 会被
#: 压成 400，调用方分不清"没这条"与"参数错"。
_STATUS_BY_CODE = {
    "ASSET_NOT_FOUND": 404,
    "SHOT_NOT_FOUND": 404,
    "SHOT_VERSION_CONFLICT": 409,
}


def _asset_or_404(db: Session, asset_id: int) -> Asset:
    asset = db.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(404, "素材不存在")
    return asset


def _raise_for(exc: asset_index.AssetIndexError) -> None:
    raise HTTPException(_STATUS_BY_CODE.get(exc.code, 400), f"{exc.code}: {exc.message}")


@router.get("/assets/{asset_id}/shots")
def list_asset_shots(asset_id: int, db: Session = Depends(get_db)):
    """读回一条素材的镜头（T21「**口播边界可查看**」）。

    返回项里的关键字段：

    - ``start_ms`` / ``end_ms`` / ``duration_ms`` —— 区间（时间包含于原文件）
    - ``transcript_refs`` —— 落在该镜头里的**句边界**；每条带 ``clipped``
      标明这句话是否被镜头边界**切断**（切断的话直接按镜头裁切会破句）
    - ``quality`` —— 质量**信号**（不是评分）；``summary.worst_severity`` 是聚合
    - ``status`` —— ``READY`` / ``NEEDS_REVIEW`` / ``EXCLUDED``
    - ``boundary_producer`` —— 这条边界是谁给的（``ffmpeg:scdet@10`` / ``human:*``）
    - ``version`` —— ``PATCH`` 的 ``expected_version`` 要拿它对
    """
    asset = _asset_or_404(db, asset_id)
    shots = asset_index.list_shots(db, asset.id)
    return {"ok": True, "data": {
        "asset_id": asset.id,
        "filename": asset.filename,
        "identity_state": asset_index.identity_state(db, asset.id),
        "shot_count": len(shots),
        "shots": [s.to_dict() for s in shots],
    }}


class ShotPatch(BaseModel):
    """契约 §11 ``PATCH /shots/{id}`` 的入参（只写想改的字段）。"""

    expected_version: int
    start_ms: int | None = None
    end_ms: int | None = None
    variant_ids: list[str] | None = None
    #: 确认状态。**只有人能置 EXCLUDED** —— 自动流程永不产出它。
    status: str | None = Field(default=None, pattern="^(READY|NEEDS_REVIEW|EXCLUDED)$")
    #: 改边界的操作人（记进 ``boundary_producer`` 的 ``human:<actor>`` 后缀）
    actor: str | None = None


@router.patch("/shots/{shot_id}")
def patch_shot(shot_id: str, payload: ShotPatch, db: Session = Depends(get_db)):
    """人工调整镜头区间 / 商品集合 / 确认状态（契约 §11）。

    行为按契约是「**重新验证时长与身份**」：时长**现场重新探测原片**（不信库里
    那个可能过期的值），规格重新校验存在性。版本不符返回 409。
    """
    shot = asset_index.get_shot(db, shot_id)
    if shot is None:
        raise HTTPException(404, "镜头不存在")
    try:
        asset_index.update_shot(
            db, shot=shot, expected_version=payload.expected_version,
            start_ms=payload.start_ms, end_ms=payload.end_ms,
            variant_ids=payload.variant_ids, status=payload.status,
            actor=payload.actor)
    except asset_index.AssetIndexError as exc:
        db.rollback()
        _raise_for(exc)
    db.commit()
    db.refresh(shot)
    return {"ok": True, "data": shot.to_dict()}
