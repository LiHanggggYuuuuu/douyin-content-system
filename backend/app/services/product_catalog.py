"""内容商品、规格与事实（契约 §3；实施手册 §6 P2.2）。

三条刻意的约束
--------------
1. **同名不自动合并**：``create_product`` 永远新建。同名商品只能通过
   ``find_same_name`` 被**显式**看到，再人工决定"关联到哪个"。
   系统不存在任何"按名字合并"的路径。
2. **规格身份靠显式键**：``variant_key`` 是人工给出并唯一约束的；
   ``attributes`` 只是描述性 JSON，**不参与身份判定**。
   同规格重复录入会**报错**，要求人工确认，而不是静默合并。
3. **事实必须带来源**：``FACT_SOURCES`` 之外一律拒绝，特别是
   ``REFERENCE_SCRIPT`` —— T18 要求"不能凭参考口播新增商品事实"。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from ..models import (
    ContentProduct,
    ProductFactVersion,
    ProductVariant,
    SourceProductLink,
)
from .source_eligibility import (
    ARRIVAL_STATES,
    FACT_SOURCES,
    FORBIDDEN_FACT_SOURCES,
)

PRODUCTION_STATES = frozenset({
    "DRAFT", "CANDIDATE", "RESEARCH", "PREP", "READY", "PUBLISHED", "ARCHIVED",
})
# 只有已到货的规格才允许把商品推进到这两态（T18）
READY_STATES = frozenset({"READY", "PUBLISHED"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _new_id() -> str:
    return str(uuid.uuid4())


class ProductCatalogError(Exception):
    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


@dataclass(frozen=True)
class VariantScopeDecision:
    """特定变体任务能否使用给定素材（T08：不能静默使用另一链长素材）。"""

    ok: bool
    offending: tuple[str, ...] = ()
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "offending": list(self.offending), "reason": self.reason}


# ------------------------------------------------------------------ 商品

def find_same_name(db, name: str) -> list[ContentProduct]:
    """列出同名商品。**只用于展示给人工决定，绝不用于自动合并。**"""
    norm = (name or "").strip()
    if not norm:
        return []
    return (db.query(ContentProduct)
            .filter(ContentProduct.name == norm)
            .order_by(ContentProduct.created_at).all())


def create_product(
    db, *, name: str, category: str | None = None, note: str | None = None,
) -> tuple[ContentProduct, list[ContentProduct]]:
    """新建内容商品。返回 ``(新商品, 同名既有商品列表)``。

    同名既有商品不为空时**不报错、也不合并** —— 契约要求"源同名不自动合并"，
    所以新建是默认行为，调用方负责把同名项展示给人工确认。
    """
    norm = (name or "").strip()
    if not norm:
        raise ProductCatalogError("NAME_REQUIRED", "商品名不能为空")
    if len(norm) > 512:
        raise ProductCatalogError("NAME_TOO_LONG", "商品名超过 512 字符")

    same = find_same_name(db, norm)
    now = _utcnow()
    product = ContentProduct(
        id=_new_id(), name=norm, category=category, production_state="DRAFT",
        version=1, note=note, created_at=now, updated_at=now,
    )
    db.add(product)
    db.flush()
    return product, same


def link_source_record(
    db, *, product: ContentProduct, source_system: str, source_record_id: str,
    make_primary: bool = True, reassign: bool = False,
) -> SourceProductLink:
    """把来源记录**显式**关联到内容商品。

    一条来源记录只能指向一个内容商品；已被别的商品占用时默认报错，
    必须 ``reassign=True`` 才能改挂 —— 避免"最后写入者获胜"。
    """
    link = (db.query(SourceProductLink)
            .filter(SourceProductLink.source_system == source_system,
                    SourceProductLink.source_record_id == source_record_id)
            .first())
    if link is None:
        raise ProductCatalogError(
            "SOURCE_RECORD_NOT_SYNCED",
            f"来源记录 {source_record_id} 尚未出现在任何已同步快照中",
            "请先执行一次选品同步",
        )
    if link.content_product_id and link.content_product_id != product.id and not reassign:
        raise ProductCatalogError(
            "SOURCE_ALREADY_LINKED",
            f"来源记录 {source_record_id} 已关联到商品 {link.content_product_id}",
            "如需改挂，请显式确认 reassign",
        )
    link.content_product_id = product.id
    if make_primary:
        product.primary_source_link_id = link.id
    product.updated_at = _utcnow()
    db.flush()
    return link


def set_production_state(db, product: ContentProduct, state: str) -> ContentProduct:
    """变更生产资格状态。推进到"就绪/已发布"要求存在已到货规格。"""
    if state not in PRODUCTION_STATES:
        raise ProductCatalogError(
            "UNKNOWN_PRODUCTION_STATE",
            f"未知生产状态 {state!r}", f"允许值：{sorted(PRODUCTION_STATES)}")
    if state in READY_STATES:
        variants = (db.query(ProductVariant)
                    .filter(ProductVariant.product_id == product.id).all())
        if not variants:
            raise ProductCatalogError(
                "VARIANT_MISSING", "没有明确规格的商品不能标记为就绪")
        if not any(v.arrival_state == "ARRIVED" for v in variants):
            raise ProductCatalogError(
                "VARIANT_NOT_ARRIVED",
                "没有任何已到货规格，不能标为正式实拍成片就绪",
                "到货状态由店主确认后重试")
    product.production_state = state
    product.version += 1
    product.updated_at = _utcnow()
    db.flush()
    return product


# ------------------------------------------------------------------ 规格

def create_variant(
    db, *, product: ContentProduct, variant_key: str,
    attributes: dict | None = None,
    merchant_product_id: str | None = None,
    merchant_sku_id: str | None = None,
    physical_batch: str | None = None,
) -> ProductVariant:
    """新建规格。``variant_key`` 是**人工确认**的显式身份键。

    SKU 一律按字符串保存：``"007"`` 必须原样保留前导零，
    不接受整数化，也不做任何数值归一。
    """
    key = (variant_key or "").strip()
    if not key:
        raise ProductCatalogError(
            "VARIANT_KEY_REQUIRED",
            "variant_key 不能为空",
            "规格身份必须由人工给出显式键，JSON 属性不能替代",
        )
    for field_name, value in (("merchant_product_id", merchant_product_id),
                              ("merchant_sku_id", merchant_sku_id),
                              ("physical_batch", physical_batch)):
        if value is not None and not isinstance(value, str):
            raise ProductCatalogError(
                "ID_MUST_BE_STRING",
                f"{field_name} 必须是字符串（避免前导零丢失），收到 {type(value).__name__}",
            )

    existing = (db.query(ProductVariant)
                .filter(ProductVariant.product_id == product.id,
                        ProductVariant.variant_key == key).first())
    if existing is not None:
        raise ProductCatalogError(
            "VARIANT_KEY_EXISTS",
            f"商品 {product.name} 已有规格 {key}（同规格需人工确认）",
            "如确为同一规格，请直接使用既有规格；如不同，请给出可区分的 variant_key",
        )

    now = _utcnow()
    variant = ProductVariant(
        id=_new_id(), product_id=product.id, variant_key=key,
        attributes=attributes, merchant_product_id=merchant_product_id,
        merchant_sku_id=merchant_sku_id, physical_batch=physical_batch,
        arrival_state="UNKNOWN", created_at=now, updated_at=now,
    )
    db.add(variant)
    db.flush()
    return variant


def confirm_arrival(
    db, variant: ProductVariant, *, arrival_state: str, confirmed_by: str,
) -> ProductVariant:
    """到货状态**只由店主输入**。不存在按日期自动认定到货的路径。"""
    if arrival_state not in ARRIVAL_STATES:
        raise ProductCatalogError(
            "UNKNOWN_ARRIVAL_STATE",
            f"未知到货状态 {arrival_state!r}", f"允许值：{sorted(ARRIVAL_STATES)}")
    if not (confirmed_by or "").strip():
        raise ProductCatalogError(
            "CONFIRMER_REQUIRED", "到货状态必须记录确认人",
            "T18 要求实际状态由店主输入，不能自动认定")
    variant.arrival_state = arrival_state
    variant.arrival_confirmed_at = _utcnow()
    variant.arrival_confirmed_by = confirmed_by.strip()
    variant.updated_at = _utcnow()
    db.flush()
    return variant


def check_variant_scope(
    *, target_variant_id: str, provided_variant_ids: Iterable[str],
    sibling_variant_ids: Iterable[str],
) -> VariantScopeDecision:
    """T08：特定变体任务不得静默使用同一商品**另一规格**的素材。

    只拒绝"同商品的兄弟规格"；其它商品的素材由更上游的选择逻辑负责。
    """
    siblings = set(sibling_variant_ids)
    provided = {v for v in provided_variant_ids if v}
    offending = sorted((provided & siblings) - {target_variant_id})
    if offending:
        return VariantScopeDecision(
            ok=False, offending=tuple(offending),
            reason="使用了同一商品其它规格的素材；规格不同时素材不可混用",
        )
    return VariantScopeDecision(ok=True)


# ------------------------------------------------------------------ 事实

def _facts_hash(facts: dict, unknowns: Sequence[str]) -> str:
    payload = json.dumps(
        {"facts": {k: facts[k] for k in sorted(facts)},
         "unknowns": sorted(unknowns)},
        ensure_ascii=False, sort_keys=True, default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def create_fact_version(
    db, *, variant: ProductVariant, facts: dict[str, Any],
    unknowns: Sequence[str] = (), approved_by: str | None = None,
    approve: bool = False,
) -> ProductFactVersion:
    """新建事实版本（**不可变**，修订产生新版本）。

    每个字段形如 ``{"value": ..., "source": "OWNER_MEASURED", "evidence": [...]}``。
    ``source`` 必须属于 ``FACT_SOURCES``；``REFERENCE_SCRIPT`` 一类
    「参考口播」来源被明确拒绝 —— 参考影片里说的卖点不是本店商品的事实。
    """
    if not isinstance(facts, dict):
        raise ProductCatalogError("FACTS_MUST_BE_MAPPING", "facts 必须是字段到取值的映射")

    for name, entry in facts.items():
        if not isinstance(entry, dict):
            raise ProductCatalogError(
                "FACT_ENTRY_INVALID",
                f"事实字段 {name} 必须带来源，形如 {{'value': ..., 'source': ...}}",
                "无来源的数字无法作为事实证据")
        source = entry.get("source")
        if source in FORBIDDEN_FACT_SOURCES:
            raise ProductCatalogError(
                "FACT_SOURCE_FORBIDDEN",
                f"字段 {name} 的来源 {source!r} 不被允许",
                "参考口播/模型推断不能作为本店商品事实；请用店主确认、实测或源记录",
            )
        if source not in FACT_SOURCES:
            raise ProductCatalogError(
                "FACT_SOURCE_UNKNOWN",
                f"字段 {name} 的来源 {source!r} 不在允许集合内",
                f"允许值：{sorted(FACT_SOURCES)}",
            )

    unknown_list = sorted({str(u) for u in unknowns})
    conflict = sorted(set(facts) & set(unknown_list))
    if conflict:
        raise ProductCatalogError(
            "FACT_UNKNOWN_CONFLICT",
            f"字段同时被列为已确认与待确认：{conflict}",
            "同一字段不能既在 facts 又在 unknowns")

    last = (db.query(ProductFactVersion)
            .filter(ProductFactVersion.variant_id == variant.id)
            .order_by(ProductFactVersion.version.desc()).first())
    version = (last.version + 1) if last is not None else 1
    now = _utcnow()
    row = ProductFactVersion(
        id=_new_id(), variant_id=variant.id, version=version,
        facts=facts, unknowns=unknown_list, facts_hash=_facts_hash(facts, unknown_list),
        approved_at=now if approve else None,
        approved_by=(approved_by.strip() if approve and approved_by else None),
        created_at=now,
    )
    if approve and not (approved_by or "").strip():
        raise ProductCatalogError(
            "APPROVER_REQUIRED", "确认事实版本必须记录确认人")
    db.add(row)
    db.flush()
    return row


def latest_fact_version(db, variant: ProductVariant) -> ProductFactVersion | None:
    return (db.query(ProductFactVersion)
            .filter(ProductFactVersion.variant_id == variant.id)
            .order_by(ProductFactVersion.version.desc()).first())


def unlockable_fields(fields: Iterable[str], facts: dict[str, Any]) -> list[str]:
    """T18「证据补齐后仅对应字段解锁」：只解锁本次真的补了证据的字段。"""
    return sorted(f for f in fields
                  if f in facts and (facts[f] or {}).get("evidence"))


__all__ = [
    "PRODUCTION_STATES",
    "READY_STATES",
    "ProductCatalogError",
    "VariantScopeDecision",
    "check_variant_scope",
    "confirm_arrival",
    "create_fact_version",
    "create_product",
    "create_variant",
    "find_same_name",
    "latest_fact_version",
    "link_source_record",
    "set_production_state",
    "unlockable_fields",
]
