"""素材身份接口（契约 §11、§3；主 PRD §9 A 模块；实施手册 P5.2）。

**为什么单独一个模块**：实施手册 §3 要求「``backend/app/api/`` 沿用路由组织，
新增契约接口；**不把业务计算写在路由里**」。这里只做参数校验 + 状态码映射，
判断逻辑全在 ``services/asset_index.py``。

**路径口径**：契约 §11 把确认动作放在 ``PATCH /shots/{id}``（"区间、variant_ids、
确认状态、expected_version"）。``asset_shots``（镜头层）尚未落地，所以本批先把
**素材级**的确认动作落在 ``PATCH /api/v1/assets/{id}/identity``；等镜头层建好后，
镜头级确认会另开 ``PATCH /api/v1/shots/{id}``，**不是**把这里改掉。

⚠️ 本模块**不提供**"按视觉相似度自动确认身份"的入口 —— 主 PRD §9 明令
「不靠视觉自动确认身份」。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Asset
from ..services import asset_index

router = APIRouter(prefix="/api/v1", tags=["asset-identity"])


def _asset_or_404(db: Session, asset_id: int) -> Asset:
    asset = db.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(404, "素材不存在")
    return asset


def _identity_payload(db: Session, asset: Asset) -> dict:
    return {
        "asset_id": asset.id,
        "filename": asset.filename,
        "rights_scope": asset.rights_scope,
        "shot_at": asset.shot_at.isoformat() if asset.shot_at else None,
        "license_note": asset.license_note,
        "content_hash": asset.content_hash,
        # 派生值：UNASSIGNED / CANDIDATE / CONFIRMED
        "identity_state": asset_index.identity_state(db, asset.id),
        "bindings": asset_index.list_bindings(db, asset.id),
    }


@router.get("/assets/{asset_id}/identity")
def get_asset_identity(asset_id: int, db: Session = Depends(get_db)):
    """读回身份与来源事实。``identity_state`` 是**派生值**，不落库。"""
    return {"ok": True, "data": _identity_payload(db, _asset_or_404(db, asset_id))}


class IdentityPatch(BaseModel):
    """契约 §11 ``PATCH /shots/{id}`` 的素材级对应物。"""

    variant_ids: list[str] = Field(default_factory=list)
    #: CANDIDATE（登记候选）或 CONFIRMED（人工确认）
    identity_status: str = Field(pattern="^(CANDIDATE|CONFIRMED)$")
    #: 确认人：identity_status == CONFIRMED 时**必填**
    confirmed_by: str | None = None
    evidence: dict | None = None


@router.patch("/assets/{asset_id}/identity")
def patch_asset_identity(asset_id: int, payload: IdentityPatch,
                         db: Session = Depends(get_db)):
    """登记身份候选，或人工确认身份。

    - ``CANDIDATE``：只登记"有人指认它属于该规格"，**不确认**。
    - ``CONFIRMED``：必须有 ``confirmed_by``；确认后该素材才可能进生产候选。
    """
    asset = _asset_or_404(db, asset_id)
    if not payload.variant_ids:
        raise HTTPException(400, "variant_ids 不能为空")
    if payload.identity_status == asset_index.IDENTITY_CONFIRMED:
        if not (payload.confirmed_by or "").strip():
            raise HTTPException(400, "确认商品身份必须提供 confirmed_by（谁确认的）")
        try:
            for vid in dict.fromkeys(payload.variant_ids):
                asset_index.confirm_binding(
                    db, asset=asset, variant_id=vid,
                    confirmed_by=payload.confirmed_by, evidence=payload.evidence)
        except asset_index.AssetIndexError as exc:
            db.rollback()
            raise HTTPException(400, f"{exc.code}: {exc.message}")
    else:
        try:
            asset_index.declare_candidates(
                db, asset=asset, variant_ids=payload.variant_ids,
                evidence=payload.evidence)
        except asset_index.AssetIndexError as exc:
            db.rollback()
            raise HTTPException(400, f"{exc.code}: {exc.message}")
    db.commit()
    db.refresh(asset)
    return {"ok": True, "data": _identity_payload(db, asset)}


@router.delete("/assets/{asset_id}/identity/{variant_id}")
def delete_asset_identity(asset_id: int, variant_id: str,
                          db: Session = Depends(get_db)):
    """解除一条身份绑定（不是删除素材）。"""
    asset = _asset_or_404(db, asset_id)
    removed = asset_index.unbind_binding(db, asset=asset, variant_id=variant_id)
    db.commit()
    db.refresh(asset)
    return {"ok": True, "data": {**_identity_payload(db, asset), "removed": removed}}
