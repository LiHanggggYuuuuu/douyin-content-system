"""素材索引与身份约束（实施手册 §3：「新增 services/asset_index.py —— 商品事实、
拍摄清单、**镜头索引与身份约束**」；契约 §3；主 PRD §9 A 模块）。

这个模块回答四个问题，全部围绕「这条素材到底是谁的、能不能拿去生产」：

1. **同一条片子重复导入怎么办** —— ``compute_content_hash`` / ``find_by_content_hash``
   （主 PRD §9「内容hash做精确去重」、T21「相同 hash 不重复占用」）。
2. **这条素材属于哪个商品/规格** —— ``declare_candidates`` / ``confirm_binding``
   （契约 §3 ``asset_products``，**多对多**；T21「多商品有显式标签」）。
3. **它的身份现在处于什么状态** —— ``identity_state``（``UNASSIGNED`` / ``CANDIDATE``
   / ``CONFIRMED``；主 PRD §9「无法确认则UNASSIGNED」）。
4. **它能不能进生产候选** —— ``check_assets_for_production``（主 PRD §9
   「reference绝不进入生产候选」「素材就绪门槛…允许用途确认」；T21
   「reference 永不作为生产素材」「未知商品需人工确认」）。

⚠️ 本模块**只依赖** ``..models``
--------------------------------
``source_eligibility`` 在**模块顶层**导入本模块，而 ``product_catalog`` 又在顶层
反向导入 ``source_eligibility``。所以这里**绝不能**导入 ``product_catalog``，
否则立刻成环。商品侧的东西（``ProductVariant``）直接从 ``..models`` 取，
它不反向依赖任何 service。
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from ..models import Asset, AssetProduct, ProductVariant

#: 主 PRD §9 原文给出的三类来源权利
RIGHTS_SCOPES = frozenset({"self_shot", "licensed", "reference"})

# ---- 绑定行上的身份状态（持久值只有这两个）----
#: 上传/录入时由**人**显式指认，尚未确认（契约 §11 的"身份候选"）
IDENTITY_CANDIDATE = "CANDIDATE"
#: 人工确认（P5.2「人工确认商品身份」），必须记 ``confirmed_by``
IDENTITY_CONFIRMED = "CONFIRMED"
IDENTITY_STATES = frozenset({IDENTITY_CANDIDATE, IDENTITY_CONFIRMED})

# ---- 素材级派生状态（**不落库**）----
#: 一条绑定行都没有 = 主 PRD §9 所说的 "UNASSIGNED"。
#: 刻意不建 ``variant_id=NULL`` 的行：唯一约束 ``(asset_id, variant_id)`` 对 NULL
#: 不生效，那会允许"同一素材多行 UNASSIGNED"这种无法约束的脏数据。
IDENTITY_UNASSIGNED = "UNASSIGNED"

#: 主 PRD §9「reference绝不进入生产候选」
PRODUCTION_FORBIDDEN_RIGHTS = frozenset({"reference"})

HASH_ALGO = "sha256"
_CHUNK = 1024 * 1024


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _new_id() -> str:
    return str(uuid.uuid4())


class AssetIndexError(Exception):
    """素材身份操作的失败。与 ``ProductCatalogError`` 同构（code/message/hint）。"""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


# ------------------------------------------------------------------ 内容去重
def compute_content_hash(path: str | Path) -> str:
    """流式算文件 sha256。**按字节**算 —— 同一条片子重命名/换目录后哈希不变。"""
    h = hashlib.new(HASH_ALGO)
    with open(path, "rb") as fh:
        while chunk := fh.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def find_by_content_hash(db, content_hash: str) -> Asset | None:
    """按内容哈希找已入库的原片。返回 None 表示这是一条新内容。"""
    if not content_hash:
        return None
    return (db.query(Asset)
            .filter(Asset.content_hash == content_hash)
            .order_by(Asset.id.asc())
            .first())


# ------------------------------------------------------------------ 身份绑定
def assert_variants_exist(db, variant_ids: Iterable[str]) -> list[str]:
    """校验规格存在，返回去重且保序的 id 列表。

    **单独暴露**是为了让调用方能在"写盘之前"就校验完 —— 上传接口若先落盘、
    再发现规格不存在，就会留下"接口报 400、素材却已经入库"的半截状态。
    """
    cleaned = [v for v in variant_ids if v]
    unknown = [v for v in cleaned if db.get(ProductVariant, v) is None]
    if unknown:
        raise AssetIndexError(
            "UNKNOWN_VARIANT",
            "以下规格不存在：" + "、".join(sorted(set(unknown))),
            "身份只能绑定到已录入的规格；请先在商品页建立该规格",
        )
    return list(dict.fromkeys(cleaned))


def declare_candidates(
    db, *, asset: Asset, variant_ids: Iterable[str], evidence: dict | None = None,
) -> list[AssetProduct]:
    """把若干规格登记为这条素材的**身份候选**（幂等）。

    - 规格 id 必须真实存在，否则 ``UNKNOWN_VARIANT``（**不静默丢弃** ——
      静默丢弃会让"我明明选了"和"系统没记"两种状态长得一样）。
    - 同一素材对同一规格只有一行；重复声明是**更新**而不是新增。
    - ⚠️ **不会把已 ``CONFIRMED`` 的行降级回 ``CANDIDATE``**：一次重复导入
      不该抹掉人已经做过的确认。要改身份请显式走 ``confirm_binding`` / ``unbind_binding``。
    - ⚠️ 这里**只**记录"有人指认"，不置 ``CONFIRMED``（主 PRD §9
      「不靠视觉自动确认身份」，同理也不靠上传动作自动确认）。
    """
    cleaned = assert_variants_exist(db, variant_ids)

    rows: list[AssetProduct] = []
    for vid in cleaned:
        row = (db.query(AssetProduct)
               .filter(AssetProduct.asset_id == asset.id,
                       AssetProduct.variant_id == vid)
               .first())
        if row is None:
            now = _utcnow()
            row = AssetProduct(
                id=_new_id(), asset_id=asset.id, variant_id=vid,
                identity_status=IDENTITY_CANDIDATE, evidence=evidence,
                confirmed_by=None, created_at=now, updated_at=now)
            db.add(row)
        else:
            # **具名 merge**，不整段覆盖：identity_status / confirmed_by 是别人的事实
            merged = dict(row.evidence or {})
            if evidence:
                merged.update(evidence)
            row.evidence = merged or None
            row.updated_at = _utcnow()
        rows.append(row)
    db.flush()
    return rows


def confirm_binding(
    db, *, asset: Asset, variant_id: str, confirmed_by: str,
    evidence: dict | None = None,
) -> AssetProduct:
    """人工确认身份（P5.2）。``confirmed_by`` **必填** —— 与
    ``product_catalog.confirm_arrival`` 同一口径：没有确认人的确认无法复盘。"""
    person = (confirmed_by or "").strip()
    if not person:
        raise AssetIndexError(
            "CONFIRMER_REQUIRED", "确认商品身份必须记录确认人",
            "T21 要求未知商品由人工确认，不能自动认定")
    if db.get(ProductVariant, variant_id) is None:
        raise AssetIndexError("UNKNOWN_VARIANT", f"规格 {variant_id} 不存在")

    row = (db.query(AssetProduct)
           .filter(AssetProduct.asset_id == asset.id,
                   AssetProduct.variant_id == variant_id)
           .first())
    now = _utcnow()
    if row is None:
        row = AssetProduct(id=_new_id(), asset_id=asset.id, variant_id=variant_id,
                           identity_status=IDENTITY_CONFIRMED, evidence=evidence,
                           confirmed_by=person, created_at=now, updated_at=now)
        db.add(row)
    else:
        row.identity_status = IDENTITY_CONFIRMED
        row.confirmed_by = person
        merged = dict(row.evidence or {})
        if evidence:
            merged.update(evidence)
        row.evidence = merged or None
        row.updated_at = now
    db.flush()
    return row


def unbind_binding(db, *, asset: Asset, variant_id: str) -> bool:
    """解除一条绑定。返回是否真的删掉了（不存在返回 False，不抛错）。"""
    row = (db.query(AssetProduct)
           .filter(AssetProduct.asset_id == asset.id,
                   AssetProduct.variant_id == variant_id)
           .first())
    if row is None:
        return False
    db.delete(row)
    db.flush()
    return True


def list_bindings(db, asset_id: int) -> list[dict]:
    """读回绑定，并带上 ``variant_key`` / ``product_id`` 方便界面直接显示。"""
    rows = (db.query(AssetProduct, ProductVariant)
            .outerjoin(ProductVariant, ProductVariant.id == AssetProduct.variant_id)
            .filter(AssetProduct.asset_id == asset_id)
            .order_by(AssetProduct.created_at.asc(), AssetProduct.id.asc())
            .all())
    out: list[dict] = []
    for binding, variant in rows:
        item = binding.to_dict()
        item["variant_key"] = variant.variant_key if variant else None
        item["product_id"] = variant.product_id if variant else None
        item["variant_exists"] = variant is not None
        out.append(item)
    return out


def identity_state(db, asset_id: int) -> str:
    """素材级身份状态（派生值）。

    ``CONFIRMED`` ⟸ 至少有一条绑定已人工确认
    ``CANDIDATE`` ⟸ 有绑定但都还没确认
    ``UNASSIGNED`` ⟸ 一条绑定都没有（主 PRD §9「无法确认则UNASSIGNED」）

    ⚠️ 一律**重新查库**，不缓存、不读内存里的对象状态 —— 否则「上一步刚写过」与
    「这一步读到了」会在同一个 session 里混为一谈。
    """
    statuses = {row[0] for row in
                db.query(AssetProduct.identity_status)
                .filter(AssetProduct.asset_id == asset_id).all()}
    if not statuses:
        return IDENTITY_UNASSIGNED
    if IDENTITY_CONFIRMED in statuses:
        return IDENTITY_CONFIRMED
    return IDENTITY_CANDIDATE


# ------------------------------------------------------------------ 生产可用性
@dataclass(frozen=True)
class AssetProductionDecision:
    """一组素材能否进入生产候选。``ok=False`` 时 ``code`` 指出**首类**原因。"""

    ok: bool
    code: str | None = None
    message: str = ""
    ui_action: str = ""
    offending: tuple[str, ...] = ()          # 触发该类原因的素材 id（字符串）
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "code": self.code, "message": self.message,
            "ui_action": self.ui_action, "offending": list(self.offending),
            "detail": self.detail,
        }


def check_assets_for_production(
    db, asset_ids: Iterable[int | str],
) -> AssetProductionDecision:
    """核验一组素材能否进入生产候选（主 PRD §9 / T21）。

    检查分四类，按**优先级**返回第一类非空的：
    1. ``ASSET_NOT_FOUND`` —— 素材不存在（**不跳过**：跳过等于把一条凭空消失的
       素材当成"没有用到"）。
    2. ``REFERENCE_ASSET_IN_PRODUCTION`` —— ``rights_scope == reference``。
    3. ``ASSET_RIGHTS_UNCONFIRMED`` —— ``rights_scope`` 为 NULL 或不在允许集合内。
       主 PRD §9 的就绪门槛含"允许用途确认"；未知用途**不得**当作已确认
       （与"未知记 null 不记 0"同族）。
    4. ``ASSET_IDENTITY_UNCONFIRMED`` —— 身份状态不是 ``CONFIRMED``
       （T21「未知商品需人工确认」；P5.2「未确认身份不得靠向量相似度进入正式剪辑」）。

    ⚠️ **职责边界**：这里只管"这条素材自己够不够格"，**不判**"它是不是目标规格的
    素材" —— 后者是 ``product_catalog.check_variant_scope`` 的职责（已接在
    ``source_eligibility`` 步骤 8.5）。
    """
    ordered: list[int] = []
    for raw in asset_ids:
        if raw in (None, ""):
            continue
        try:
            aid = int(raw)
        except (TypeError, ValueError):
            # 非法 id 视作"不存在"，但要如实报出来，不能静默丢掉
            ordered.append(-1)
            continue
        if aid not in ordered:
            ordered.append(aid)

    if not ordered:
        return AssetProductionDecision(ok=True, detail={"checked": 0})

    missing: list[str] = []
    reference: list[str] = []
    rights_unconfirmed: list[str] = []
    identity_unconfirmed: list[str] = []
    facts: dict[str, dict] = {}

    for aid in ordered:
        asset = None if aid < 0 else db.get(Asset, aid)
        key = str(aid)
        if asset is None:
            missing.append(key)
            facts[key] = {"exists": False}
            continue

        rights = asset.rights_scope
        state = identity_state(db, asset.id)
        facts[key] = {
            "exists": True, "filename": asset.filename,
            "rights_scope": rights, "identity_state": state,
            "status": asset.status,
        }
        if rights in PRODUCTION_FORBIDDEN_RIGHTS:
            reference.append(key)
        elif rights not in RIGHTS_SCOPES:
            rights_unconfirmed.append(key)
        if state != IDENTITY_CONFIRMED:
            identity_unconfirmed.append(key)

    detail = {"checked": len(ordered), "assets": facts}
    if missing:
        return AssetProductionDecision(
            ok=False, code="ASSET_NOT_FOUND",
            message="以下素材不存在：" + "、".join(missing),
            ui_action="刷新素材列表后重选；不要用已删除素材继续生产",
            offending=tuple(missing), detail=detail)
    if reference:
        return AssetProductionDecision(
            ok=False, code="REFERENCE_ASSET_IN_PRODUCTION",
            message="以下素材来源为 reference，永不作为生产素材：" + "、".join(reference),
            ui_action="改用店主实拍（self_shot）或已授权（licensed）素材",
            offending=tuple(reference), detail=detail)
    if rights_unconfirmed:
        return AssetProductionDecision(
            ok=False, code="ASSET_RIGHTS_UNCONFIRMED",
            message="以下素材未标注来源权利类型，用途未确认：" + "、".join(rights_unconfirmed),
            ui_action="为素材标注来源权利类型（self_shot / licensed / reference）",
            offending=tuple(rights_unconfirmed), detail=detail)
    if identity_unconfirmed:
        return AssetProductionDecision(
            ok=False, code="ASSET_IDENTITY_UNCONFIRMED",
            message="以下素材尚未人工确认商品身份：" + "、".join(identity_unconfirmed),
            ui_action="在素材详情里确认它属于哪个商品/规格",
            offending=tuple(identity_unconfirmed), detail=detail)

    return AssetProductionDecision(ok=True, detail=detail)


def validate_rights_scope(value: str | None) -> str | None:
    """校验来源权利类型。``None``/空串 = 未标注（保留 NULL，**不猜** self_shot）。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text not in RIGHTS_SCOPES:
        raise AssetIndexError(
            "UNKNOWN_RIGHTS_SCOPE",
            f"未知来源权利类型 {text!r}",
            f"允许值：{sorted(RIGHTS_SCOPES)}；无法确认请留空（记 NULL）",
        )
    return text


__all__ = [
    "AssetIndexError",
    "AssetProductionDecision",
    "HASH_ALGO",
    "IDENTITY_CANDIDATE",
    "IDENTITY_CONFIRMED",
    "IDENTITY_STATES",
    "IDENTITY_UNASSIGNED",
    "PRODUCTION_FORBIDDEN_RIGHTS",
    "RIGHTS_SCOPES",
    "assert_variants_exist",
    "check_assets_for_production",
    "compute_content_hash",
    "confirm_binding",
    "declare_candidates",
    "find_by_content_hash",
    "identity_state",
    "list_bindings",
    "unbind_binding",
    "validate_rights_scope",
]
