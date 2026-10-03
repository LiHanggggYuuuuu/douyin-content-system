"""源资格实时核验（契约 §4 商品门控；实施手册 §6 P2.2）。

四处检查点
----------
``SUBMIT``（提交）→ ``START``（开始运行）→ ``FINAL_CONFIRM``（生成最终可发布版本）
→ ``PUBLISH``（标记发布）。四处**都必须**重新核验源状态，不允许"提交时通过就一直有效"。

两条硬规则
----------
1. **撤回优先于保留的 APPROVED 字符串**：源侧撤回时往往 ``status`` 仍是
   ``FULLY_APPROVED``（T09 明确模拟这一情形）。因此判定顺序里
   ``retracted_at`` 必须**先于** ``status`` 检查，不能反过来。
2. **源不可用不得回退缓存**：实时读取失败一律 ``SOURCE_UNAVAILABLE``，
   转为 ``WAITING_INPUT``。绝不使用 TTL 内快照冒充"最新确认"。

口径说明（需店主知悉的判断）
--------------------------
契约 §4 列出 ``production_allowed`` 需全部满足的项，其中含"本店商品可拍摄"；
而 T18 又要求"未到货可发现、拆解、做拍摄准备"。两者并存时的取舍：

- ``SUBMIT`` / ``START``：未到货**放行**（研究与拍摄准备不受限制），但记录警告；
- ``FINAL_CONFIRM`` / ``PUBLISH``：未到货**阻断**（"不能标为正式实拍成片就绪"）。

即：到货状态只约束"正式成片就绪与发布"，不约束研究与拍摄准备。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Sequence

from ..models import ContentProduct, ProductionGateCheck, ProductFactVersion, ProductVariant
from .selection_reader import (
    LiveProductState,
    SelectionReader,
    SelectionSourceError,
)

CHECKPOINTS = ("SUBMIT", "START", "FINAL_CONFIRM", "PUBLISH")
# 需要"正式实拍成片就绪"语义的检查点 —— 到货状态在这两处才成为硬条件
READY_CHECKPOINTS = frozenset({"FINAL_CONFIRM", "PUBLISH"})
RESEARCH_CHECKPOINTS = frozenset({"SUBMIT", "START"})

TARGET_PRODUCT = "PRODUCT"
TARGET_VARIANT = "VARIANT"

ARRIVAL_STATES = frozenset({"UNKNOWN", "NOT_ARRIVED", "PARTIALLY_ARRIVED", "ARRIVED"})

# 允许写入商品事实的证据来源。REFERENCE_* 被**明确排除**：
# T18 要求"不能凭参考口播新增商品事实"。
FACT_SOURCES = frozenset({"OWNER_CONFIRMED", "OWNER_MEASURED", "SOURCE_RECORD"})
FORBIDDEN_FACT_SOURCES = frozenset({"REFERENCE_SCRIPT", "REFERENCE_SPOKEN", "MODEL_INFERRED"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _new_id() -> str:
    return str(uuid.uuid4())


# --------------------------------------------------------------- 判定结果

@dataclass(frozen=True)
class EligibilityResult:
    allowed: bool
    checkpoint: str
    reason_code: str | None = None
    message: str = ""
    ui_action: str | None = None
    source_reachable: bool = True
    waiting_input: bool = False
    warnings: tuple[str, ...] = ()
    live: LiveProductState | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "checkpoint": self.checkpoint,
            "reason_code": self.reason_code,
            "message": self.message,
            "ui_action": self.ui_action,
            "source_reachable": self.source_reachable,
            "waiting_input": self.waiting_input,
            "warnings": list(self.warnings),
            "detail": self.detail,
            "live": None if self.live is None else {
                "source_record_id": self.live.source_record_id,
                "exists": self.live.exists,
                "selection_status": self.live.selection_status,
                "retracted_at": (self.live.retracted_at.isoformat(sep=" ", timespec="seconds")
                                 if self.live.retracted_at else None),
                "unknown_dimensions": self.live.unknown_dimensions,
                "review_integrity_ok": self.live.review_integrity_ok,
                "db_identity": self.live.db_identity,
            },
        }


# --------------------------------------------------------------- 事实比较

@dataclass(frozen=True)
class StaleReport:
    """被脚本引用的事实与当前事实版本的差异（契约 §4）。"""

    stale: bool
    changed_fields: tuple[str, ...] = ()
    missing_fields: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "stale": self.stale,
            "changed_fields": list(self.changed_fields),
            "missing_fields": list(self.missing_fields),
        }


def compare_referenced_facts(
    fact_version: ProductFactVersion,
    referenced: dict[str, Any],
) -> StaleReport:
    """只比较**被引用**的字段 —— 未涉及的变化不强制所有视频重做。"""
    facts = fact_version.facts or {}
    changed: list[str] = []
    missing: list[str] = []
    for name, expected in referenced.items():
        entry = facts.get(name)
        if entry is None:
            missing.append(name)
            continue
        current = entry.get("value") if isinstance(entry, dict) else entry
        if current != expected:
            changed.append(name)
    return StaleReport(
        stale=bool(changed or missing),
        changed_fields=tuple(sorted(changed)),
        missing_fields=tuple(sorted(missing)),
    )


# --------------------------------------------------------------- 核验主体

def _record(
    db,
    *,
    checkpoint: str,
    target_kind: str,
    target_id: str,
    allowed: bool,
    reason_code: str | None,
    detail: dict,
    source_reachable: bool,
    snapshot_id: str | None,
) -> None:
    """把每次判定写进留痕表。契约要求"审批失效会阻止新的生产动作"可审计。"""
    db.add(ProductionGateCheck(
        id=_new_id(), checkpoint=checkpoint, target_kind=target_kind,
        target_id=target_id, allowed=allowed, reason_code=reason_code,
        detail=detail, source_reachable=source_reachable,
        snapshot_id=snapshot_id, checked_at=_utcnow(),
    ))


def _blocked(
    db, *, checkpoint: str, target_kind: str, target_id: str,
    code: str, message: str, ui_action: str,
    source_reachable: bool = True, waiting_input: bool = False,
    warnings: tuple[str, ...] = (), live: LiveProductState | None = None,
    detail: dict | None = None, snapshot_id: str | None = None,
) -> EligibilityResult:
    payload = dict(detail or {})
    _record(db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            allowed=False, reason_code=code, detail=payload,
            source_reachable=source_reachable, snapshot_id=snapshot_id)
    return EligibilityResult(
        allowed=False, checkpoint=checkpoint, reason_code=code, message=message,
        ui_action=ui_action, source_reachable=source_reachable,
        waiting_input=waiting_input, warnings=warnings, live=live, detail=payload)


def evaluate(
    db,
    reader: SelectionReader | None,
    product: ContentProduct,
    *,
    checkpoint: str,
    variant: ProductVariant | None = None,
    required_fact_fields: Sequence[str] = (),
    fact_version: ProductFactVersion | None = None,
    snapshot_id: str | None = None,
    used_variant_ids: Sequence[str] = (),
    used_asset_ids: Sequence[int | str] = (),
    used_shot_ids: Sequence[int | str] = (),
) -> EligibilityResult:
    """在一个检查点上核验源资格与商品事实。**每次调用都实时读源。**

    ``used_variant_ids``：本次任务**实际用到的素材**各自归属的规格 id。
    非空时会在四个检查点上强制执行 T08 的"不得使用同商品其它规格素材"。
    默认空 ⇒ 行为与接线前完全一致（向后兼容）。

    ``used_asset_ids``：本次任务**实际用到的素材** id。非空时会核验每条素材自己的
    来源权利类型与身份确认状态（T21、主 PRD §9、§10 C-01 硬过滤"非参考素材"）。
    默认空 ⇒ 行为与接线前完全一致（向后兼容）。

    ``used_shot_ids``：本次任务**实际用到的镜头** id。非空时核验每条镜头自己是否就绪
    （T21「低质片保留但不可静默当合格」、§10 硬过滤"已就绪、没有排除区间"）。
    默认空 ⇒ 行为与接线前完全一致（向后兼容）。
    """
    if checkpoint not in CHECKPOINTS:
        raise ValueError(f"未知检查点：{checkpoint!r}，应为 {CHECKPOINTS} 之一")

    target_kind = TARGET_VARIANT if variant is not None else TARGET_PRODUCT
    target_id = variant.id if variant is not None else product.id

    # ---- 步骤 1：找出来源记录 id（内容侧只读映射，不写源） ----
    from ..models import SourceProductLink

    link = None
    if product.primary_source_link_id:
        link = db.get(SourceProductLink, product.primary_source_link_id)
    if link is None:
        links = (db.query(SourceProductLink)
                 .filter(SourceProductLink.content_product_id == product.id)
                 .all())
        if len(links) == 1:
            link = links[0]
        elif len(links) > 1:
            return _blocked(
                db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
                code="SOURCE_LINK_AMBIGUOUS",
                message="该商品关联了多条来源记录，无法确定以哪一条为资格依据",
                ui_action="请先指定主来源记录",
                detail={"link_ids": sorted(x.id for x in links)})

    if link is None:
        return _blocked(
            db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            code="SOURCE_LINK_MISSING",
            message="该商品尚未关联任何来源记录，无法核验源资格",
            ui_action="请先显式关联来源记录")

    # ---- 步骤 2：实时读源（失败即 WAITING_INPUT，不得回退缓存） ----
    if reader is None:
        return _blocked(
            db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            code="SOURCE_UNAVAILABLE",
            message="未配置选品源路径，无法进行实时源核验",
            ui_action="由管理员设置选品源路径后重试",
            source_reachable=False, waiting_input=True,
            detail={"source_record_id": link.source_record_id})

    try:
        live = reader.read_product_state(link.source_record_id)
    except SelectionSourceError as exc:
        return _blocked(
            db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            code=exc.code if exc.code in ("SOURCE_BUSY", "SCHEMA_MISMATCH",
                                          "UNSUPPORTED_STATUS") else "SOURCE_UNAVAILABLE",
            message=f"实时源核验失败：{exc.message}",
            ui_action="等待来源恢复后重试；不使用缓存快照代替最新确认",
            source_reachable=False, waiting_input=True,
            detail={"source_error": exc.code, "hint": exc.hint,
                    "source_record_id": link.source_record_id})

    base_detail = {
        "source_record_id": link.source_record_id,
        "source_system": link.source_system,
        "present_in_last_snapshot": link.present,
        "live_status": live.selection_status,
        "live_retracted_at": (live.retracted_at.isoformat(sep=" ", timespec="seconds")
                              if live.retracted_at else None),
        "live_unknown_dimensions": live.unknown_dimensions,
    }

    # ---- 步骤 3：映射侧消失（上一轮完整快照里已判 absent） ----
    if not link.present:
        return _blocked(
            db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            code="SOURCE_RECORD_ABSENT",
            message="上一轮完整快照已确认该源记录从源库消失",
            ui_action="该商品不得继续生产；如需恢复请走选品流程",
            live=live, detail=base_detail)

    if not live.exists:
        return _blocked(
            db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            code="SOURCE_RECORD_ABSENT",
            message="实时核验时源库中已查不到该记录",
            ui_action="以最新源为准；确认后可标记该商品为来源消失",
            live=live, detail=base_detail)

    # ---- 步骤 4：审核完整性列缺失 → 连"是否撤回"都无法判断 ----
    if not live.review_integrity_ok:
        return _blocked(
            db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            code="SOURCE_REVIEW_INCOMPLETE",
            message="源库缺少审核完整性列（如 retracted_at），无法判断是否已被撤回",
            ui_action="要求选品工程补齐审核完整性列；在此之前阻止一切生产动作",
            live=live, detail=base_detail)

    # ---- 步骤 5：**撤回优先于保留的 APPROVED 字符串** ----
    if live.retracted_at is not None:
        return _blocked(
            db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            code="SOURCE_RETRACTED",
            message=("源侧已撤回该商品"
                     f"（{live.retracted_at.isoformat(sep=' ', timespec='seconds')}）"
                     f"，即使 status 仍为 {live.selection_status!r} 也不得继续生产"),
            ui_action="停止新的生产动作；已有成片与证据保留，人工恢复需走选品流程",
            live=live,
            detail={**base_detail, "retract_overrides_status": True})

    # ---- 步骤 6：状态必须是已通过 ----
    if live.selection_status != "FULLY_APPROVED":
        return _blocked(
            db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            code="SOURCE_STATUS_NOT_APPROVED",
            message=f"源状态为 {live.selection_status!r}，未达到 FULLY_APPROVED",
            ui_action="等待选品侧完成审核",
            live=live, detail=base_detail)

    # ---- 步骤 7：维度缺失未补 → 只能待补资料 ----
    if live.unknown_dimensions:
        return _blocked(
            db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            code="SOURCE_DIMENSIONS_UNKNOWN",
            message="源商品的关键维度缺失未补（missing_dims 为空/未记录）",
            ui_action="请选品侧补齐维度资料后再进入正式生产",
            live=live, detail=base_detail)

    warnings: list[str] = []

    # ---- 步骤 8：规格明确 ----
    if variant is None:
        variants = (db.query(ProductVariant)
                    .filter(ProductVariant.product_id == product.id).all())
        if not variants:
            return _blocked(
                db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
                code="VARIANT_MISSING",
                message="该商品尚无明确规格（款式/SKU），不能进入生产",
                ui_action="请先录入规格与 SKU",
                live=live, detail=base_detail)

    # ---- 步骤 8.5：素材归属规格（T08：不得静默使用同一商品**另一规格**的素材） ----
    #
    # `product_catalog.check_variant_scope()` 早已实现，但此前**全库零调用点** ——
    # 一条"已实现却不生效"的约束，比没有更危险（看起来有门，实际门是画上去的）。
    # 这里把它接进生产门控：四个检查点**都**会判定，且判定结果落进
    # `production_gate_checks` 留痕（放行也留痕，否则"查过没有"无法审计）。
    #
    # ⚠️ **函数内导入**：`product_catalog` 在模块顶层反向导入了本模块（其 line 29），
    #    在这里写顶层 import 会构成循环导入。
    scope_detail: dict[str, Any] = {}
    if variant is not None and used_variant_ids:
        from .product_catalog import check_variant_scope

        siblings = [row[0] for row in db.query(ProductVariant.id)
                    .filter(ProductVariant.product_id == product.id).all()]
        scope = check_variant_scope(
            target_variant_id=variant.id,
            provided_variant_ids=used_variant_ids,
            sibling_variant_ids=siblings)
        if not scope.ok:
            return _blocked(
                db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
                code="VARIANT_SCOPE_VIOLATION",
                message=("本次使用的素材属于同一商品的其它规格："
                         + "、".join(scope.offending)),
                ui_action="改用目标规格自己的素材；同一商品不同规格的素材不可混用",
                live=live,
                detail={**base_detail, "target_variant_id": variant.id,
                        "offending_variant_ids": list(scope.offending),
                        "used_variant_ids": sorted({v for v in used_variant_ids if v})})
        scope_detail = {
            "used_variant_ids": sorted({v for v in used_variant_ids if v}),
            "sibling_variant_count": len(siblings),
        }

    # ---- 步骤 8.6：素材自身的身份与来源权利（T21 / 主 PRD §9 / §10 C-01） ----
    #
    # §10 C-01 的硬过滤第一条就是"非参考素材"，主 PRD §9 写着
    # "reference绝不进入生产候选"、"素材就绪门槛：…**身份确认**、允许用途确认"。
    # 这些约束此前**任何地方都判不了** —— 素材上根本没有任何权利/身份字段。
    # P5 批次 2 先把字段补上（`assets.rights_scope` + `asset_products`），
    # 这一步才第一次让它们**真的生效**（而不是又一个"看起来有门"的约束）。
    #
    # ⚠️ **函数内导入**：与 8.5 保持同一形状。`asset_index` 目前只依赖 `..models`，
    #    顶层导入也不会成环；但把"素材侧"整体留在函数体内，是为了让
    #    `asset_index` 将来可以自由复用商品侧模块而不连锁成环。
    asset_detail: dict[str, Any] = {}
    if used_asset_ids:
        from .asset_index import check_assets_for_production

        decision = check_assets_for_production(db, used_asset_ids)
        if not decision.ok:
            return _blocked(
                db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
                code=decision.code or "ASSET_NOT_PRODUCTION_READY",
                message=decision.message,
                ui_action=decision.ui_action,
                live=live,
                detail={**base_detail,
                        "offending_asset_ids": list(decision.offending),
                        "assets": decision.detail.get("assets", {})})
        asset_detail = {
            "checked_asset_ids": sorted(
                {str(a) for a in used_asset_ids if a not in (None, "")}),
            "checked_asset_count": int(decision.detail.get("checked", 0)),
        }

    # ---- 步骤 8.7：镜头的就绪状态（T21 / §10 硬过滤「已就绪、没有排除区间」） ----
    #
    # 主 PRD §9「素材就绪门槛…可用时间区间非空、关键质量问题已处理」与 §10 硬过滤
    # 都是**镜头级**的判定。`assert_shot_ready_for_production` 早已实现，但此前
    # **全库零调用点**（和 8.5 的 `check_variant_scope` 一样，是"画上去的门"）。
    # 这一步让它第一次真的挡住生产动作。
    #
    # ⚠️ **函数内导入**：与 8.5/8.6 同一形状，保持"素材侧整体留在函数体内"。
    shot_detail: dict[str, Any] = {}
    if used_shot_ids:
        from .asset_index import check_shots_for_production

        decision = check_shots_for_production(db, used_shot_ids)
        if not decision.ok:
            return _blocked(
                db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
                code=decision.code or "SHOT_NOT_READY",
                message=decision.message,
                ui_action=decision.ui_action,
                live=live,
                detail={**base_detail,
                        "offending_shot_ids": list(decision.offending),
                        "shots": decision.detail.get("shots", {})})
        shot_detail = {
            "checked_shot_ids": sorted(
                {str(s) for s in used_shot_ids if s not in (None, "")}),
            "checked_shot_count": int(decision.detail.get("checked", 0)),
        }

    # ---- 步骤 9：到货状态（只在"正式成片就绪/发布"才成为硬条件） ----
    arrival = variant.arrival_state if variant is not None else None
    if variant is not None:
        if arrival not in ARRIVAL_STATES:
            return _blocked(
                db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
                code="ARRIVAL_STATE_INVALID",
                message=f"到货状态 {arrival!r} 不在允许集合内",
                ui_action="由店主重新确认到货状态",
                live=live, detail={**base_detail, "arrival_state": arrival})
        if arrival != "ARRIVED":
            if checkpoint in READY_CHECKPOINTS:
                return _blocked(
                    db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
                    code="VARIANT_NOT_ARRIVED",
                    message=f"规格 {variant.variant_key} 的到货状态为 {arrival}，不能标为正式实拍成片就绪",
                    ui_action="研究与拍摄准备可以继续；到货由店主确认后再继续该检查点",
                    live=live, detail={**base_detail, "arrival_state": arrival})
            warnings.append(
                f"规格 {variant.variant_key} 尚未到货（{arrival}）：可做研究与拍摄准备，"
                "但不得标为正式实拍成片就绪"
            )

    # ---- 步骤 10：脚本所用事实已确认 ----
    if required_fact_fields:
        version = fact_version
        if version is None:
            version = (db.query(ProductFactVersion)
                       .filter(ProductFactVersion.variant_id == (variant.id if variant else ""))
                       .order_by(ProductFactVersion.version.desc()).first())
        if version is None:
            return _blocked(
                db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
                code="FACTS_MISSING",
                message="该规格尚无事实版本，脚本引用的商品事实无从确认",
                ui_action="请录入并确认商品事实",
                live=live,
                detail={**base_detail, "required_fact_fields": list(required_fact_fields)})

        raw_facts = version.facts or {}
        facts = {k: (v.get("value") if isinstance(v, dict) else v)
                 for k, v in raw_facts.items()}
        unknowns = set(version.unknowns or [])
        report = compare_referenced_facts(version, {
            name: facts.get(name) for name in required_fact_fields})
        unconfirmed = sorted(set(report.changed_fields) | set(report.missing_fields)
                             | (set(required_fact_fields) & unknowns))
        if unconfirmed:
            return _blocked(
                db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
                code="FACTS_UNCONFIRMED",
                message="脚本引用的商品事实尚未确认：" + "、".join(unconfirmed),
                ui_action="补齐可核对证据后逐一确认；未确认前不得进入该检查点",
                live=live,
                detail={**base_detail, "fact_version": version.version,
                        "unconfirmed_fields": unconfirmed})

    # ---- 全部通过 ----
    detail = {**base_detail, "checkpoint": checkpoint, **scope_detail,
              **asset_detail, **shot_detail}
    if variant is not None:
        detail["variant_key"] = variant.variant_key
        detail["arrival_state"] = variant.arrival_state
    _record(db, checkpoint=checkpoint, target_kind=target_kind, target_id=target_id,
            allowed=True, reason_code=None, detail=detail,
            source_reachable=True, snapshot_id=snapshot_id)
    return EligibilityResult(
        allowed=True, checkpoint=checkpoint, reason_code=None,
        message="源资格与商品事实均满足该检查点要求",
        ui_action=None, source_reachable=True, warnings=tuple(warnings),
        live=live, detail=detail)


__all__ = [
    "ARRIVAL_STATES",
    "CHECKPOINTS",
    "EligibilityResult",
    "FACT_SOURCES",
    "FORBIDDEN_FACT_SOURCES",
    "READY_CHECKPOINTS",
    "RESEARCH_CHECKPOINTS",
    "StaleReport",
    "TARGET_PRODUCT",
    "TARGET_VARIANT",
    "compare_referenced_facts",
    "evaluate",
]
