"""内容商品与事实 API（实验手册 §6 P2.2）。

刻意的边界
----------
1. **本路由不写源审核状态**。T19 明确要求"内容端无法写审核状态"：
   这里没有任何入口能改 ``selection_items.selection_status`` 或源库。
2. **核验返回 200 不代表放行**。``POST /eligibility/check`` 的判定看 ``allowed``
   字段（铁律："API 返回 200 不等于业务成功"）。
3. **不提供"按名字合并商品"的入口**。同名只能被列出，由人工显式关联。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from .. import config
from ..database import SessionLocal
from ..models import (
    ContentProduct,
    ProductionGateCheck,
    ProductFactVersion,
    ProductVariant,
    ResearchTask,
    SourceProductLink,
)
from ..services import product_catalog as catalog
from ..services import research_task as research
from ..services import source_eligibility as eligibility
from ..services.selection_reader import SelectionReader, SelectionSourceError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["products"])

_ERROR_STATUS = {
    "SOURCE_ALREADY_LINKED": 409,
    "VARIANT_KEY_EXISTS": 409,
    "SOURCE_RECORD_NOT_SYNCED": 409,
    "SNAPSHOT_NOT_FOUND": 404,
    "VARIANT_NOT_ARRIVED": 409,
    "VARIANT_MISSING": 409,
}


def _iso(value) -> str | None:
    return value.isoformat(sep=" ", timespec="seconds") if value else None


def _reader() -> SelectionReader | None:
    path = getattr(config, "SELECTION_SOURCE_PATH", "") or ""
    if not path:
        return None
    return SelectionReader(path, source_system=getattr(
        config, "SELECTION_SOURCE_SYSTEM", "selection-local"))


def _fail(exc: catalog.ProductCatalogError) -> HTTPException:
    status = _ERROR_STATUS.get(exc.code, 400)
    return HTTPException(status, detail={
        "code": exc.code, "message": exc.message, "hint": exc.hint})


# ----------------------------------------------------------------- 序列化

def _link_brief(link: SourceProductLink | None) -> dict[str, Any] | None:
    if link is None:
        return None
    return {
        "id": link.id, "source_system": link.source_system,
        "source_record_id": link.source_record_id, "batch_id": link.batch_id,
        "present": link.present, "absent_since": _iso(link.absent_since),
        "last_seen_at": _iso(link.last_seen_at),
    }


def _variant_brief(db, variant: ProductVariant) -> dict[str, Any]:
    latest = catalog.latest_fact_version(db, variant)
    return {
        "id": variant.id,
        "product_id": variant.product_id,
        "variant_key": variant.variant_key,
        "attributes": variant.attributes or {},
        "merchant_product_id": variant.merchant_product_id,
        "merchant_sku_id": variant.merchant_sku_id,
        "physical_batch": variant.physical_batch,
        "arrival_state": variant.arrival_state,
        "arrival_confirmed_by": variant.arrival_confirmed_by,
        "arrival_confirmed_at": _iso(variant.arrival_confirmed_at),
        "latest_fact_version": None if latest is None else {
            "id": latest.id, "version": latest.version,
            "unknowns": latest.unknowns or [],
            "approved_at": _iso(latest.approved_at),
            "approved_by": latest.approved_by,
            "fields": sorted((latest.facts or {}).keys()),
        },
    }


def _fact_brief(row: ProductFactVersion) -> dict[str, Any]:
    return {
        "id": row.id, "variant_id": row.variant_id, "version": row.version,
        "facts": row.facts or {}, "unknowns": row.unknowns or [],
        "facts_hash": row.facts_hash,
        "approved_at": _iso(row.approved_at), "approved_by": row.approved_by,
        "created_at": _iso(row.created_at),
    }


def _product_brief(db, product: ContentProduct, *, with_variants: bool = False
                   ) -> dict[str, Any]:
    link = (db.get(SourceProductLink, product.primary_source_link_id)
            if product.primary_source_link_id else None)
    if link is None:
        links = (db.query(SourceProductLink)
                 .filter(SourceProductLink.content_product_id == product.id).all())
        link = links[0] if len(links) == 1 else None
    payload: dict[str, Any] = {
        "id": product.id, "name": product.name, "category": product.category,
        "production_state": product.production_state, "version": product.version,
        "note": product.note,
        "created_at": _iso(product.created_at), "updated_at": _iso(product.updated_at),
        "source_link": _link_brief(link),
        "same_name_count": len(catalog.find_same_name(db, product.name)),
    }
    if with_variants:
        variants = (db.query(ProductVariant)
                    .filter(ProductVariant.product_id == product.id)
                    .order_by(ProductVariant.variant_key).all())
        payload["variants"] = [_variant_brief(db, v) for v in variants]
    return payload


# ----------------------------------------------------------------- 商品

class ProductCreate(BaseModel):
    name: str = Field(min_length=1, max_length=512)
    category: str | None = None
    note: str | None = None


class ProductStateUpdate(BaseModel):
    state: str


class LinkRequest(BaseModel):
    source_record_id: str
    make_primary: bool = True
    reassign: bool = False


@router.get("/products")
def list_products(
    query: str | None = Query(None, description="按名称模糊匹配"),
    state: str | None = Query(None),
    limit: int = Query(100, ge=1, le=1000),
) -> dict[str, Any]:
    with SessionLocal() as db:
        q = db.query(ContentProduct)
        if query:
            q = q.filter(ContentProduct.name.like(f"%{query}%"))
        if state:
            q = q.filter(ContentProduct.production_state == state)
        rows = q.order_by(ContentProduct.created_at.desc()).limit(limit).all()
        return {"items": [_product_brief(db, p) for p in rows]}


@router.post("/products")
def create_product(payload: ProductCreate) -> dict[str, Any]:
    """新建商品。**同名不自动合并** —— 同名既有商品在 ``same_name_products`` 里返回。"""
    with SessionLocal() as db:
        try:
            product, same = catalog.create_product(
                db, name=payload.name, category=payload.category, note=payload.note)
        except catalog.ProductCatalogError as exc:
            raise _fail(exc) from exc
        db.commit()
        return {
            "product": _product_brief(db, product, with_variants=True),
            "same_name_products": [
                {"id": p.id, "name": p.name, "production_state": p.production_state,
                 "created_at": _iso(p.created_at)} for p in same],
            "merge_note": ("同名商品不会被自动合并；如需归并请人工在来源关联上做出选择"
                           if same else None),
        }


@router.get("/products/{product_id}")
def get_product(product_id: str) -> dict[str, Any]:
    with SessionLocal() as db:
        product = db.get(ContentProduct, product_id)
        if product is None:
            raise HTTPException(404, detail="商品不存在")
        payload = _product_brief(db, product, with_variants=True)
        links = (db.query(SourceProductLink)
                 .filter(SourceProductLink.content_product_id == product_id).all())
        payload["source_links"] = [_link_brief(x) for x in links]
        return payload


@router.post("/products/{product_id}/state")
def update_state(product_id: str, payload: ProductStateUpdate) -> dict[str, Any]:
    with SessionLocal() as db:
        product = db.get(ContentProduct, product_id)
        if product is None:
            raise HTTPException(404, detail="商品不存在")
        try:
            catalog.set_production_state(db, product, payload.state)
        except catalog.ProductCatalogError as exc:
            raise _fail(exc) from exc
        db.commit()
        return {"product": _product_brief(db, product, with_variants=True)}


@router.post("/products/{product_id}/link-source")
def link_source(product_id: str, payload: LinkRequest) -> dict[str, Any]:
    """把来源记录**显式**关联到该商品。这是"关联现有商品"的唯一入口。"""
    with SessionLocal() as db:
        product = db.get(ContentProduct, product_id)
        if product is None:
            raise HTTPException(404, detail="商品不存在")
        try:
            link = catalog.link_source_record(
                db, product=product, source_system=_source_system(),
                source_record_id=payload.source_record_id,
                make_primary=payload.make_primary, reassign=payload.reassign)
        except catalog.ProductCatalogError as exc:
            raise _fail(exc) from exc
        db.commit()
        return {"product": _product_brief(db, product, with_variants=True),
                "link": _link_brief(link)}


def _source_system() -> str:
    return getattr(config, "SELECTION_SOURCE_SYSTEM", "selection-local")


@router.get("/products/{product_id}/link-candidates")
def link_candidates(product_id: str, limit: int = Query(50, ge=1, le=500)
                    ) -> dict[str, Any]:
    """列出尚未关联任何内容商品的源商品记录，供人工选择关联目标。"""
    with SessionLocal() as db:
        product = db.get(ContentProduct, product_id)
        if product is None:
            raise HTTPException(404, detail="商品不存在")
        rows = (db.query(SourceProductLink)
                .filter(SourceProductLink.source_system == _source_system(),
                        SourceProductLink.content_product_id.is_(None))
                .order_by(SourceProductLink.source_record_id).limit(limit).all())
        return {
            "items": [{"source_record_id": r.source_record_id, "batch_id": r.batch_id,
                       "present": r.present, "last_snapshot_id": r.last_snapshot_id}
                      for r in rows],
            "note": "同名商品不会自动出现在这里；系统不做任何自动匹配",
        }


# ----------------------------------------------------------------- 规格

class VariantCreate(BaseModel):
    variant_key: str = Field(min_length=1, max_length=128)
    attributes: dict | None = None
    merchant_product_id: str | None = None
    merchant_sku_id: str | None = None
    physical_batch: str | None = None


class ArrivalConfirm(BaseModel):
    arrival_state: str
    confirmed_by: str


@router.post("/products/{product_id}/variants")
def create_variant(product_id: str, payload: VariantCreate) -> dict[str, Any]:
    with SessionLocal() as db:
        product = db.get(ContentProduct, product_id)
        if product is None:
            raise HTTPException(404, detail="商品不存在")
        try:
            variant = catalog.create_variant(
                db, product=product, variant_key=payload.variant_key,
                attributes=payload.attributes,
                merchant_product_id=payload.merchant_product_id,
                merchant_sku_id=payload.merchant_sku_id,
                physical_batch=payload.physical_batch)
        except catalog.ProductCatalogError as exc:
            raise _fail(exc) from exc
        db.commit()
        return {"variant": _variant_brief(db, variant)}


@router.get("/products/{product_id}/variants")
def list_variants(product_id: str) -> dict[str, Any]:
    with SessionLocal() as db:
        rows = (db.query(ProductVariant)
                .filter(ProductVariant.product_id == product_id)
                .order_by(ProductVariant.variant_key).all())
        return {"items": [_variant_brief(db, v) for v in rows]}


@router.post("/variants/{variant_id}/arrival")
def confirm_arrival(variant_id: str, payload: ArrivalConfirm) -> dict[str, Any]:
    """到货状态由店主输入；不存在按日期自动认定到货的路径。"""
    with SessionLocal() as db:
        variant = db.get(ProductVariant, variant_id)
        if variant is None:
            raise HTTPException(404, detail="规格不存在")
        try:
            catalog.confirm_arrival(db, variant, arrival_state=payload.arrival_state,
                                    confirmed_by=payload.confirmed_by)
        except catalog.ProductCatalogError as exc:
            raise _fail(exc) from exc
        db.commit()
        return {"variant": _variant_brief(db, variant)}


# ----------------------------------------------------------------- 事实

class FactCreate(BaseModel):
    facts: dict[str, Any]
    unknowns: list[str] = Field(default_factory=list)
    approve: bool = False
    approved_by: str | None = None


@router.post("/variants/{variant_id}/facts")
def create_facts(variant_id: str, payload: FactCreate) -> dict[str, Any]:
    with SessionLocal() as db:
        variant = db.get(ProductVariant, variant_id)
        if variant is None:
            raise HTTPException(404, detail="规格不存在")
        try:
            row = catalog.create_fact_version(
                db, variant=variant, facts=payload.facts,
                unknowns=payload.unknowns, approve=payload.approve,
                approved_by=payload.approved_by)
        except catalog.ProductCatalogError as exc:
            raise _fail(exc) from exc
        db.commit()
        return {"fact_version": _fact_brief(row)}


@router.get("/variants/{variant_id}/facts")
def list_facts(variant_id: str) -> dict[str, Any]:
    with SessionLocal() as db:
        rows = (db.query(ProductFactVersion)
                .filter(ProductFactVersion.variant_id == variant_id)
                .order_by(ProductFactVersion.version.desc()).all())
        return {"items": [_fact_brief(r) for r in rows]}


# ----------------------------------------------------------------- 核验

class EligibilityRequest(BaseModel):
    product_id: str
    checkpoint: str
    variant_id: str | None = None
    required_fact_fields: list[str] = Field(default_factory=list)
    #: 本次任务**实际用到的素材**分别归属哪个规格（T08：不同规格素材不可混用）。
    #: 传了就强制判定；不传则行为与接线前一致。
    used_variant_ids: list[str] = Field(default_factory=list)
    #: 本次任务**实际用到的素材** id（T21 / 主 PRD §9：reference 永不进生产候选、
    #: 素材就绪门槛含"身份确认"与"允许用途确认"）。传了就强制判定。
    used_asset_ids: list[str] = Field(default_factory=list)
    #: 本次任务**实际用到的镜头** id（T21「低质片保留但不可静默当合格」/ §10 硬过滤
    #: 「已就绪、没有排除区间」）。传了就强制判定 —— 排除区间与未处理质量问题都阻断。
    used_shot_ids: list[str] = Field(default_factory=list)


@router.post("/eligibility/check")
def check_eligibility(payload: EligibilityRequest) -> dict[str, Any]:
    """四个检查点之一。**判定看 allowed 字段，不看 HTTP 200。**"""
    if payload.checkpoint not in eligibility.CHECKPOINTS:
        raise HTTPException(400, detail={
            "code": "UNKNOWN_CHECKPOINT",
            "message": f"未知检查点 {payload.checkpoint!r}",
            "hint": f"允许值：{list(eligibility.CHECKPOINTS)}"})
    with SessionLocal() as db:
        product = db.get(ContentProduct, payload.product_id)
        if product is None:
            raise HTTPException(404, detail="商品不存在")
        variant = None
        if payload.variant_id:
            variant = db.get(ProductVariant, payload.variant_id)
            if variant is None:
                raise HTTPException(404, detail="规格不存在")
            if variant.product_id != product.id:
                raise HTTPException(400, detail={
                    "code": "VARIANT_PRODUCT_MISMATCH",
                    "message": "规格不属于该商品"})
        result = eligibility.evaluate(
            db, _reader(), product, checkpoint=payload.checkpoint,
            variant=variant, required_fact_fields=payload.required_fact_fields,
            used_variant_ids=payload.used_variant_ids,
            used_asset_ids=payload.used_asset_ids,
            used_shot_ids=payload.used_shot_ids)
        db.commit()
        out = result.as_dict()
        out["ok"] = result.allowed
        out["note"] = "HTTP 200 只表示核验已执行；是否放行请看 allowed 字段"
        return out


@router.get("/production-gate-checks")
def list_gate_checks(
    target_id: str | None = Query(None),
    checkpoint: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
) -> dict[str, Any]:
    with SessionLocal() as db:
        q = db.query(ProductionGateCheck)
        if target_id:
            q = q.filter(ProductionGateCheck.target_id == target_id)
        if checkpoint:
            q = q.filter(ProductionGateCheck.checkpoint == checkpoint)
        rows = q.order_by(ProductionGateCheck.checked_at.desc()).limit(limit).all()
        return {"items": [{
            "id": r.id, "checkpoint": r.checkpoint, "target_kind": r.target_kind,
            "target_id": r.target_id, "allowed": r.allowed,
            "reason_code": r.reason_code, "detail": r.detail or {},
            "source_reachable": r.source_reachable,
            "checked_at": _iso(r.checked_at),
        } for r in rows]}


# ----------------------------------------------------------------- 研究任务

class ResearchTaskCreate(BaseModel):
    purpose: str
    product_ids: list[str] = Field(min_length=1)
    note: str | None = None
    budget: dict | None = None


@router.post("/research-tasks")
def create_research_task(payload: ResearchTaskCreate) -> dict[str, Any]:
    with SessionLocal() as db:
        products = (db.query(ContentProduct)
                    .filter(ContentProduct.id.in_(payload.product_ids)).all())
        missing = sorted(set(payload.product_ids) - {p.id for p in products})
        if missing:
            raise HTTPException(404, detail={
                "code": "PRODUCT_NOT_FOUND", "message": f"商品不存在：{missing}"})
        try:
            task = research.create_research_task(
                db, purpose=payload.purpose, products=products,
                budget=payload.budget, note=payload.note,
                source_system=_source_system())
        except catalog.ProductCatalogError as exc:
            raise _fail(exc) from exc
        db.commit()
        return {
            "task": {
                "id": task.id, "purpose": task.purpose,
                "target_ids": task.target_ids or [],
                "selection_snapshot_id": task.selection_snapshot_id,
                "preferences_version": task.preferences_version,
                "status": task.status, "note": task.note,
                "created_at": _iso(task.created_at),
            },
            "note": "研究不受可拍摄限制：未到货商品也可以请求任务书",
        }


@router.get("/research-tasks")
def list_research_tasks(limit: int = Query(50, ge=1, le=500)) -> dict[str, Any]:
    with SessionLocal() as db:
        rows = (db.query(ResearchTask)
                .order_by(ResearchTask.created_at.desc()).limit(limit).all())
        return {"items": [{
            "id": r.id, "purpose": r.purpose, "target_ids": r.target_ids or [],
            "selection_snapshot_id": r.selection_snapshot_id,
            "preferences_version": r.preferences_version, "status": r.status,
            "created_at": _iso(r.created_at),
            "input_diff": research.diff_inputs(db, r, _source_system()),
        } for r in rows]}
