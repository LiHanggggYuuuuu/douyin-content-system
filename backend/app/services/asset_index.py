"""素材索引与身份约束（实施手册 §3：「新增 services/asset_index.py —— 商品事实、
拍摄清单、**镜头索引与身份约束**」；契约 §3；主 PRD §9 A 模块）。

这个模块回答五个问题，全部围绕「这条素材到底是谁的、能不能拿去生产」：

1. **同一条片子重复导入怎么办** —— ``compute_content_hash`` / ``find_by_content_hash``
   （主 PRD §9「内容hash做精确去重」、T21「相同 hash 不重复占用」）。
2. **这条素材属于哪个商品/规格** —— ``declare_candidates`` / ``confirm_binding``
   （契约 §3 ``asset_products``，**多对多**；T21「多商品有显式标签」）。
3. **它的身份现在处于什么状态** —— ``identity_state``（``UNASSIGNED`` / ``CANDIDATE``
   / ``CONFIRMED``；主 PRD §9「无法确认则UNASSIGNED」）。
4. **它能不能进生产候选** —— ``check_assets_for_production``（主 PRD §9
   「reference绝不进入生产候选」「素材就绪门槛…允许用途确认」；T21
   「reference 永不作为生产素材」「未知商品需人工确认」）。
5. **它能被拆成哪些可用镜头、每段质量如何、说到哪句话** —— ``plan_shots`` /
   ``replace_shots_for_asset`` / ``update_shot``（契约 §3 ``asset_shots``；
   主 PRD §9「素材分为文件、镜头、可用语句三个层次」；T21「片段时间合法且
   口播边界可查看。低质片保留但不可静默当合格」）。

⚠️ 本模块**只依赖** ``..models``（外加 ``.multimodal`` 的只读能力）
---------------------------------------------------------------
``source_eligibility`` 在**模块顶层**导入本模块，而 ``product_catalog`` 又在顶层
反向导入 ``source_eligibility``。所以这里**绝不能**导入 ``product_catalog``，
否则立刻成环。商品侧的东西（``ProductVariant``）直接从 ``..models`` 取，
它不反向依赖任何 service。

``.multimodal``（P4 的切分/转写层）**不反向导入**本模块，所以镜头层可以复用它的
``media.detect_scenes`` / ``contracts.merge_boundaries`` / ``asr.transcribe`` ——
**不重造**已有的切镜头与转写实现（这是本批次最容易犯的错：另写一套 scdet 解析）。
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .. import config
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

#: 能进入生产候选的权利类型 —— 是上面那个集合的**补集**（此处 = self_shot / licensed）。
#: 刻意由两个集合相减得出，不另写一份字面量：否则将来加一类权利时会漏改一处、
#: 于是"允许"与"禁止"两份清单悄悄打架。
ALLOWED_PRODUCTION_RIGHTS = frozenset(RIGHTS_SCOPES - PRODUCTION_FORBIDDEN_RIGHTS)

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


# =================================================================== 素材就绪门槛
# 主 PRD §9 原文：
#   「素材就绪门槛：**文件可读、身份确认、允许用途确认、可用时间区间非空、
#     关键质量问题已处理**。产品事实或规格变化时只标记相关镜头需复核，不删除素材。」
#
# 这一节把上面五条落成**一个可判定、可复算、可证伪**的函数。它此前**没有落点** ——
# 同一个门槛在 `check_assets_for_production`（服务层）、`source_eligibility`（门控）、
# 素材列表（界面）三处各写一半，等于"三处口径、无人对账"。
# 并且 §10 的硬过滤第一条「**非参考素材**」、主 PRD §9「reference绝不进入生产候选」
# 与「已就绪、没有排除区间」，都落在这里。

#: 就绪门槛的五项（顺序即主 PRD §9 的原文顺序）
READINESS_FILE = "file_readable"
READINESS_IDENTITY = "identity_confirmed"
READINESS_RIGHTS = "rights_confirmed"
READINESS_INTERVAL = "time_interval_present"
READINESS_QUALITY = "quality_handled"
READINESS_ITEMS = (
    READINESS_FILE, READINESS_IDENTITY, READINESS_RIGHTS,
    READINESS_INTERVAL, READINESS_QUALITY,
)

#: 每一项"不满足"时给人看的一句人话（界面直接显示，不暴露内部字段名）
READINESS_LABELS = {
    READINESS_FILE: "文件不可读",
    READINESS_IDENTITY: "商品身份未确认",
    READINESS_RIGHTS: "允许用途未确认",
    READINESS_INTERVAL: "没有可用的时间区间",
    READINESS_QUALITY: "存在未处理的质量问题",
}


@dataclass(frozen=True)
class AssetReadiness:
    """一条素材是否够上生产（主 PRD §9「素材就绪门槛」五条）。

    ``items`` 是**逐项的真假**，不是分数 —— 与 §9「不把单一阈值当最终观感评分」
    同一纪律：少哪一项就报哪一项，别折算成一个"就绪度 80%"让下游去猜。
    """

    ready: bool
    items: dict[str, bool]
    missing: tuple[str, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "items": dict(self.items),
            "missing": list(self.missing),
            "missing_labels": [READINESS_LABELS[k] for k in self.missing],
            "detail": self.detail,
        }


def _shot_pool(shots: Iterable[Any]) -> tuple[list[Any], list[Any]]:
    """把镜头分成（可用的 / 未处理的）。

    - **可用** = 没被排除、且区间非倒置（DB 有 CHECK，这里再判一次是因为调用方
      可能传进来还没落库的对象）。
    - **未处理** = ``NEEDS_REVIEW``（探测到了 WARNING/BLOCKING 信号，或探测本身没跑成）。
      ``EXCLUDED`` **不算未处理** —— 排除是**人做过的处理动作**（主 PRD §9
      「用户可确认可用区间或排除区间」），已处理过的不该继续挡路。
    """
    usable: list[Any] = []
    pending: list[Any] = []
    for s in shots:
        status = getattr(s, "status", None)
        if status == SHOT_NEEDS_REVIEW:
            pending.append(s)
        if status != SHOT_EXCLUDED and int(s.end_ms) > int(s.start_ms):
            usable.append(s)
    return usable, pending


def _derive_readiness(
    asset: Any, *, identity: str, shots: Iterable[Any], check_file: bool,
) -> AssetReadiness:
    path = getattr(asset, "file_path", None) or ""
    if not path:
        file_readable = False
    elif check_file:
        file_readable = Path(path).is_file()
    else:
        # 只看"有没有记路径"，不碰文件系统。供**纯库上下文**使用（例如还没落盘的
        # 测试夹具），此时如实把 fact 标成"未探"而不是假装读过了。
        file_readable = True

    rights = getattr(asset, "rights_scope", None)
    rights_ok = rights in ALLOWED_PRODUCTION_RIGHTS

    all_shots = list(shots)
    usable, pending = _shot_pool(all_shots)
    interval_ok = bool(usable)
    quality_ok = bool(all_shots) and not pending

    items = {
        READINESS_FILE: bool(file_readable),
        READINESS_IDENTITY: identity == IDENTITY_CONFIRMED,
        READINESS_RIGHTS: bool(rights_ok),
        READINESS_INTERVAL: interval_ok,
        READINESS_QUALITY: bool(quality_ok),
    }
    missing = tuple(k for k in READINESS_ITEMS if not items[k])
    detail = {
        "asset_id": getattr(asset, "id", None),
        "file_path": path or None,
        "file_checked": bool(check_file),
        "identity_state": identity,
        "rights_scope": rights,
        "usable_shot_count": len(usable),
        "pending_quality_shot_count": len(pending),
    }
    return AssetReadiness(ready=not missing, items=items, missing=missing, detail=detail)


def assess_asset_readiness(
    db, asset: Any, *, check_file: bool = True,
) -> AssetReadiness:
    """单条素材的就绪门槛（主 PRD §9）。

    ``check_file=True``（默认）会**真的探一次文件系统** —— "文件可读"这一条
    只有真读了才算数；``check_file=False`` 只判"有没有记路径"，供纯库上下文。
    """
    shots = list_shots(db, asset.id)
    return _derive_readiness(
        asset, identity=identity_state(db, asset.id), shots=shots, check_file=check_file)


def assess_assets_readiness(
    db, assets: Iterable[Any], *, check_file: bool = True,
) -> dict[int, AssetReadiness]:
    """批量版（列表用）。**两条批量查询**取齐身份与镜头，避免每条素材各查两次。"""
    rows = list(assets)
    ids = [a.id for a in rows]
    out: dict[int, AssetReadiness] = {}
    if not ids:
        return out

    from ..models import AssetShot

    statuses: dict[int, set[str]] = {}
    for aid, st in (db.query(AssetProduct.asset_id, AssetProduct.identity_status)
                    .filter(AssetProduct.asset_id.in_(ids)).all()):
        statuses.setdefault(aid, set()).add(st)

    shots_by_asset: dict[int, list[Any]] = {}
    for shot in (db.query(AssetShot)
                 .filter(AssetShot.asset_id.in_(ids))
                 .order_by(AssetShot.asset_id.asc(),
                           AssetShot.start_ms.asc(), AssetShot.id.asc())
                 .all()):
        shots_by_asset.setdefault(shot.asset_id, []).append(shot)

    for asset in rows:
        known = statuses.get(asset.id, set())
        if IDENTITY_CONFIRMED in known:
            identity = IDENTITY_CONFIRMED
        elif known:
            identity = IDENTITY_CANDIDATE
        else:
            identity = IDENTITY_UNASSIGNED
        out[asset.id] = _derive_readiness(
            asset, identity=identity, shots=shots_by_asset.get(asset.id, []),
            check_file=check_file)
    return out


def production_candidate_ids(db, asset_ids: Iterable[int]) -> list[int]:
    """从一批素材里挑出**够上生产**的那些 id（保序）。

    与 ``check_assets_for_production`` 的分工：那个回答"能不能"，这个回答"有哪些能"。
    检索/选材要的是后者 —— 它不该因为池子里混进一条参考素材就整批拒绝。
    """
    ordered: list[int] = []
    for raw in asset_ids:
        if raw not in (None, ""):
            try:
                aid = int(raw)
            except (TypeError, ValueError):
                continue
            if aid not in ordered:
                ordered.append(aid)
    if not ordered:
        return []
    assets = {a.id: a for a in db.query(Asset).filter(Asset.id.in_(ordered)).all()}
    readiness = assess_assets_readiness(db, assets.values())
    return [aid for aid in ordered
            if aid in assets and readiness[aid].ready]


# =================================================================== 镜头层
# 契约 §3 ``asset_shots``；主 PRD §9 A 模块；实施手册 P5.2；验收 T21。
#
# 设计上刻意**只复用、不重造**：
#   - 切镜头  → ``multimodal.media.detect_scenes``（已经过 P4 实测标定，且会如实上报
#               "放宽了阈值"这件事）
#   - 合边界  → ``multimodal.contracts.merge_boundaries``（切点为硬边界、语音为软边界）
#   - 口播    → ``multimodal.asr.transcribe``（**把"无声成功"与"ASR 失败"分开**的那个转写器）
# 本层新增的只有：**质量信号**、**句边界到镜头的归属**、**时间合法性**、
# **可人工调整的版本化边界**。

#: 镜头状态。``EXCLUDED`` 是**人的动作**（主 PRD §9「用户可确认可用区间或排除区间」），
#: 自动流程**永远不会**自己产出它。
SHOT_READY = "READY"
SHOT_NEEDS_REVIEW = "NEEDS_REVIEW"
SHOT_EXCLUDED = "EXCLUDED"
SHOT_STATUSES = frozenset({SHOT_READY, SHOT_NEEDS_REVIEW, SHOT_EXCLUDED})

#: 质量信号种类（主 PRD §9 原文逐项：「解码错误、黑帧、冻结、严重模糊、音频削波、
#: 可懂度问题」，外加一条**取不到判据**时的 ``*_UNAVAILABLE``）。
QUALITY_KINDS = frozenset({
    "DECODE_ERROR",          # 解码错误
    "BLACK_FRAME",           # 黑帧
    "FREEZE",                # 冻结
    "BLUR",                  # 严重模糊
    "BLUR_UNAVAILABLE",      # 模糊判据取不到（**三态**，不当作"不模糊"）
    "AUDIO_CLIPPING",        # 音频削波
    "SPEECH_UNINTELLIGIBLE", # 可懂度问题
})

#: 严重度。只有 ``BLOCKING`` 表示"这段根本不能用"；``WARNING`` 一律交人确认。
SEV_INFO = "INFO"
SEV_WARNING = "WARNING"
SEV_BLOCKING = "BLOCKING"

#: 阈值（**都是信号阈值，不是观感评分** —— 主 PRD §9 原文如此要求）
#: 模糊：Laplacian 方差，**在固定分析宽度下算**（分辨率不变时该指标才可比）。
#: 标定（2026-10-03，分析宽度 360px，ffmpeg 9.0 + cv2 4.10）：
#:   纯色 0.00 ／ testsrc2+gblur σ6 = 1.48 ／ 真实片 gblur σ16 = 2.15
#:   ／ 真实片 gblur σ8 = 5.48 ／ 真实片 gblur σ4 = 22.77
#:   ‖ 真实片清晰帧 = 254.35 ／ testsrc2 清晰帧 = 830.35
#: 取 100：最"清晰"的模糊样本 22.77（低 4.4 倍）、最"模糊"的清晰样本 254.35（高 2.5 倍）。
BLUR_ANALYSIS_WIDTH = 360
BLUR_LAPLACIAN_VAR_WARN = 100.0
#: 削波：volumedetect 的 max_volume 离 0 dB 多近算踩顶。
AUDIO_CLIPPING_MAX_DB = -0.5
#: 黑帧/冻结：低于这个时长的事件不报（避免把转场黑场当问题）。
MIN_EVENT_MS = 100
#: 冻结：freezedetect 的噪声门与最小时长（与 probe.freeze_signal 同口径）。
FREEZE_NOISE = "-50dB"
FREEZE_MIN_DURATION_S = 1.0

#: ``boundary_producer`` 的前缀：人改过的边界重跑时**必须保留**（主 PRD §8
#: 「分镜自动检测并非真值，用户可调整边界；调整产生新版本并使受影响分析失效」）。
HUMAN_BOUNDARY_PREFIX = "human:"


def _overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


@dataclass(frozen=True)
class QualitySignal:
    """一条质量信号。**不是评分** —— 自带 ``producer`` 与原始 ``detail``。

    主 PRD §9：「自动检测产生信号和证据，不把单一阈值当最终观感评分」。
    所以这里同时给出"是什么"与"凭什么"：``kind`` + ``detail`` 里的原始度量 +
    ``producer``（哪个滤镜/哪个模型算的）。界面照原样展示，由人判断。
    """

    kind: str
    severity: str
    start_ms: int
    end_ms: int
    detail: dict
    producer: str

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "severity": self.severity,
            "start_ms": self.start_ms, "end_ms": self.end_ms,
            "detail": dict(self.detail), "producer": self.producer,
        }


@dataclass(frozen=True)
class ShotDraft:
    """一个待落库的镜头（``plan_shots`` 的产物，尚未写库）。"""

    start_ms: int
    end_ms: int
    variant_ids: tuple[str, ...]
    tags: tuple[str, ...]
    quality: dict | None
    transcript_refs: tuple[dict, ...]
    status: str
    boundary_producer: str

    @property
    def duration_ms(self) -> int:
        return int(self.end_ms) - int(self.start_ms)

    def to_dict(self) -> dict:
        return {
            "start_ms": self.start_ms, "end_ms": self.end_ms,
            "duration_ms": self.duration_ms, "variant_ids": list(self.variant_ids),
            "tags": list(self.tags), "quality": self.quality,
            "transcript_refs": [dict(t) for t in self.transcript_refs],
            "status": self.status, "boundary_producer": self.boundary_producer,
        }


@dataclass(frozen=True)
class ShotPlan:
    """一次镜头规划的完整结果（含**探测过程的如实记录**）。

    ``probe_status`` 三态（**不把"没取到"压成"没问题"**）：

    - ``OK``      —— 切分与全部质量探测都拿到了结果
    - ``PARTIAL`` —— 切分成功，但有质量探测失败（``notes`` 里逐条说明失败项）
    - ``FAILED``  —— 切分本身失败 ⇒ 退回"整片一段"，并在 ``notes`` 里说明
    """

    duration_ms: int
    spans: tuple[tuple[int, int], ...]
    drafts: tuple[ShotDraft, ...]
    signals: tuple[QualitySignal, ...]
    transcript_status: str | None
    probe_status: str
    scene_meta: dict
    notes: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "duration_ms": self.duration_ms,
            "spans": [list(s) for s in self.spans],
            "drafts": [d.to_dict() for d in self.drafts],
            "signals": [s.to_dict() for s in self.signals],
            "transcript_status": self.transcript_status,
            "probe_status": self.probe_status,
            "scene_meta": self.scene_meta,
            "notes": list(self.notes),
        }


# ------------------------------------------------------------------ 媒体探测
def _ffmpeg_blob(args: list[str], timeout: int = 300) -> tuple[str, int]:
    """跑一次 ffmpeg，把 stderr+stdout 合起来返回（事件都打在 stderr）。"""
    import subprocess

    try:
        out = subprocess.run([config.FFMPEG_BIN, "-hide_banner", *args],
                             capture_output=True, text=True, timeout=timeout,
                             encoding="utf-8", errors="ignore")
    except subprocess.TimeoutExpired as exc:
        return f"TIMEOUT: {exc}", -1
    return (out.stderr or "") + "\n" + (out.stdout or ""), out.returncode


def _decode_errors(path: str | Path, timeout: int = 300) -> tuple[int, str]:
    """整片解码一遍，统计错误行。返回 ``(错误行数, 样例)``。

    ⚠️ "能 ffprobe 出元数据"**不等于**"能解码到底" —— 容器头部完好、中段损坏的
    文件探测得过、播不出来。所以这里真的解一遍。
    """
    blob, rc = _ffmpeg_blob(["-v", "error", "-i", str(path), "-f", "null", "-"], timeout)
    if rc == -1:
        return -1, blob[:300]
    lines = [ln.strip() for ln in blob.splitlines()
             if ln.strip() and not ln.startswith("TIMEOUT")]
    return len(lines), " | ".join(lines[:3])[:300]


def _interval_events(path: str | Path, vf: str, pattern: str,
                     timeout: int = 300) -> list[tuple[int, int]]:
    """用某个滤镜扫整片，抽出 ``(start_ms, end_ms)`` 区间。

    ``pattern`` 里两个捕获组分别是起点秒与终点秒。抽不到起点的事件（如一直冻到
    文件结束、没有 ``freeze_end``）用 ``-1`` 表示终点，由调用方补成片尾。
    """
    blob, _rc = _ffmpeg_blob(["-i", str(path), "-vf", vf, "-an", "-f", "null", "-"],
                             timeout)
    return _parse_intervals(blob, pattern)


def _parse_intervals(blob: str, pattern: str) -> list[tuple[int, int]]:
    """从 ffmpeg 日志里抽 ``(start_ms, end_ms)``；终点缺失记 ``-1``。"""
    import re

    out: list[tuple[int, int]] = []
    for m in re.finditer(pattern, blob):
        try:
            s = float(m.group(1))
        except (TypeError, ValueError):
            continue
        e: float | None = None
        if m.lastindex and m.lastindex >= 2:
            try:
                e = float(m.group(2))
            except (TypeError, ValueError):
                e = None
        out.append((int(round(s * 1000)), -1 if e is None else int(round(e * 1000))))
    out.sort()
    return out


#: 黑帧与冻结**共用一次解码**（两个都是直通式视频滤镜）。原先各扫一遍整片，
#: 一条 64 秒 1080p 素材要多解一遍码 —— 这两条信号没有任何理由各占一次全片解码。
QUALITY_VF = ("blackdetect=d=0.1:pic_th=0.98,"
              f"freezedetect=n={FREEZE_NOISE}:d={FREEZE_MIN_DURATION_S}")
_BLACK_RE = r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)"


def _quality_pass(path: str | Path, timeout: int = 300) -> tuple[list[tuple[int, int]],
                                                                list[tuple[int, int]],
                                                                int]:
    """一次解码同时取黑帧与冻结区间。返回 ``(黑帧, 冻结, ffmpeg 退出码)``。

    ⚠️ 返回值里带 **退出码** 是刻意的：如果这一趟本身没跑成（超时/解码错），
    两个列表都会是空的 —— 而"空"会被读成"**没有**黑帧、**没有**冻结"。
    调用方必须凭退出码把这种情况判为"探测失败"，不能让"没取到"伪装成"干净"。
    """
    blob, rc = _ffmpeg_blob(["-i", str(path), "-vf", QUALITY_VF, "-an",
                             "-f", "null", "-"], timeout)
    return _parse_intervals(blob, _BLACK_RE), _parse_freeze(blob), rc


def _parse_freeze(blob: str) -> list[tuple[int, int]]:
    """冻结区间。输出是**两条**独立日志行（``freeze_start`` / ``freeze_end``），
    不是同一行里的一对 —— 所以按出现顺序配对，不能用一个正则吃两列。
    """
    import re

    starts = sorted(int(round(float(m.group(1)) * 1000)) for m in
                    re.finditer(r"freezedetect\.freeze_start:\s*([\d.]+)", blob))
    ends = sorted(int(round(float(m.group(1)) * 1000)) for m in
                  re.finditer(r"freezedetect\.freeze_end:\s*([\d.]+)", blob))
    out: list[tuple[int, int]] = []
    for idx, s in enumerate(starts):
        # 没有配对的 freeze_end ⇒ 冻结一直持续到文件结束
        out.append((s, ends[idx] if idx < len(ends) else -1))
    out.sort()
    return out


def _blur_variance(frame_path: str | Path) -> float | None:
    """单帧的 Laplacian 方差。cv2 不可用时返回 ``None``（**不返回 0**）。"""
    try:
        import cv2
    except ImportError:
        return None
    img = cv2.imread(str(frame_path), cv2.IMREAD_GRAYSCALE)
    if img is None or img.size == 0:
        return None
    try:
        h = int(round(img.shape[0] * BLUR_ANALYSIS_WIDTH / img.shape[1]))
        img = cv2.resize(img, (BLUR_ANALYSIS_WIDTH, h), interpolation=cv2.INTER_AREA)
        return float(cv2.Laplacian(img, cv2.CV_64F).var())
    except Exception:                      # noqa: BLE001 — 取不到就是取不到
        return None


# ------------------------------------------------------------------ 口播归属
def map_transcripts_to_shots(
    spans: Iterable[tuple[int, int]],
    transcript_segments: Iterable[Any],
) -> list[tuple[dict, ...]]:
    """把口播**句边界**归属到镜头（T21「口播边界可查看」）。

    归属规则：**按句子中点落在哪个镜头**。刻意不用"有交集就算"——
    那句话会让一个横跨两次转场的句子同时出现在两个镜头里，
    于是"这一段说了什么"变成两处都能答、且答案不同。
    中点归属保证：每一句**恰好**属于一段。

    ``clipped=True`` 表示这句话在本镜头里**没说完**（句子起止超出了镜头区间）——
    它是给下游编辑链的显式警告：直接按镜头裁切会**切断句子**
    （主 PRD §10 C-01「没有排除区间」、T23「不为卡点切断口播句子」）。
    """
    segs: list[dict] = []
    for raw in transcript_segments:
        if isinstance(raw, dict):
            s, e, text = raw.get("start_ms"), raw.get("end_ms"), raw.get("text", "")
        else:
            s, e, text = getattr(raw, "start_ms", None), getattr(raw, "end_ms", None), \
                getattr(raw, "text", "")
        if s is None or e is None:
            continue
        s, e = int(s), int(e)
        if e <= s:
            continue
        segs.append({"start_ms": s, "end_ms": e, "text": str(text)})
    segs.sort(key=lambda x: (x["start_ms"], x["end_ms"]))

    out: list[list[dict]] = [[] for _ in spans]
    for seg in segs:
        mid = (seg["start_ms"] + seg["end_ms"]) // 2
        for idx, (a, b) in enumerate(spans):
            if a <= mid < b:
                ref = dict(seg)
                ref["clipped"] = bool(seg["start_ms"] < a or seg["end_ms"] > b)
                out[idx].append(ref)
                break
    return [tuple(items) for items in out]


# ------------------------------------------------------------------ 规划
def plan_shots(
    path: str | Path,
    *,
    duration_ms: int | None = None,
    variant_ids: Iterable[str] = (),
    scene_threshold: float | None = None,
    min_segment_ms: int | None = None,
    frames_dir: str | Path | None = None,
    transcript: Any = None,
    probe_audio: bool = True,
) -> ShotPlan:
    """把一条素材规划成镜头（**只读，不写库**）。

    ``transcript`` 可注入（测试用）；为 ``None`` 时自己跑 ``asr.transcribe``。
    传入 ``TranscriptResult`` 时，``status`` 会被如实记进 ``transcript_status`` ——
    **"转写器炸了"与"这条片子没人说话"必须在结果里长得不一样**（P4/T16 的口径）。

    ``probe_audio=False`` 供调用方在已知无音轨时跳过电平与转写（省两次 ffmpeg）。
    """
    from .multimodal import asr, contracts, media

    src = Path(path)
    notes: list[str] = []
    signals: list[QualitySignal] = []
    failed_probes: list[str] = []

    # ---- 1) 时长：以**本次探测**为准（并作为落库的 source_duration_ms）
    try:
        info = media.probe_streams(src)
        dur = int(info["duration_ms"])
        has_audio = bool(info.get("has_audio"))
    except media.MediaError as exc:
        raise AssetIndexError("MEDIA_UNREADABLE", f"素材不可读：{exc}",
                              "文件缺失或不是可解码的媒体；请重新上传")
    if duration_ms is not None and int(duration_ms) > 0:
        dur = int(duration_ms)
    if dur <= 0:
        return ShotPlan(duration_ms=0, spans=(), drafts=(), signals=(),  # type: ignore[arg-type]
                        transcript_status=None, probe_status="FAILED",
                        scene_meta={}, notes=("原片时长为 0，无法切分镜头",))

    # ---- 2) 转写（先跑，因为语音边界是切分的一条输入）
    tr = transcript
    if tr is None and probe_audio and has_audio:
        tr = asr.transcribe(src)
    transcript_status = getattr(tr, "status", None)
    if tr is not None and not getattr(tr, "succeeded", True):
        failed_probes.append("transcribe")

    # ---- 3) 切分（复用 P4 的 scdet；放宽阈值必须如实上报）
    scenes = media.detect_scenes(src, threshold=(scene_threshold if scene_threshold
                                                 is not None else media.DEFAULT_SCENE_THRESHOLD))
    cuts = [c["at_ms"] for c in scenes.get("cuts", [])]
    speech_spans = [{"start_ms": s.start_ms, "end_ms": s.end_ms} for s in getattr(tr, "segments", ())]
    if scenes.get("relaxed"):
        notes.append(f"场景切分阈值已放宽：{scenes.get('attempts')} "
                     f"（放宽这件事必须可见，不静默换参）")
    cut_producer = f"ffmpeg:scdet@{scenes.get('threshold')}"
    if not scenes.get("ok"):
        failed_probes.append("scene_detect")
        notes.append(f"场景切分失败：{scenes.get('error')} ⇒ 退回整片一段（需人工调整边界）")

    spans = contracts.merge_boundaries(
        duration_ms=dur, cuts_ms=cuts,
        speech_spans=[(s["start_ms"], s["end_ms"]) for s in speech_spans],
        min_segment_ms=(min_segment_ms if min_segment_ms is not None
                        else 1200))
    if not spans:
        spans = [(0, dur)]
        notes.append("切分未产出任何区间 ⇒ 退回整片一段")

    # ---- 4) 质量信号（整片扫一次，再按区间归属）
    err_count, err_sample = _decode_errors(src)
    if err_count < 0:
        failed_probes.append("decode")
        notes.append(f"解码检查未跑成：{err_sample}")
    elif err_count:
        signals.append(QualitySignal(
            "DECODE_ERROR", SEV_BLOCKING, 0, dur,
            {"error_lines": err_count, "sample": err_sample},
            "ffmpeg -v error"))

    # ⚠️ 一次解码同时取黑帧与冻结。rc != 0 时**两个列表都不可信** ——
    #    空列表会被读成"没有黑帧、没有冻结"，而真相可能是"这趟根本没跑成"。
    #    所以先把两条探测都标成失败，再尽力解析已拿到的部分。
    black_iv, freeze_iv, qrc = _quality_pass(src)
    if qrc != 0:
        failed_probes.extend(["blackdetect", "freezedetect"])
        notes.append(f"黑帧/冻结检测未跑成（ffmpeg 退出码 {qrc}）⇒ "
                     "本次**不给出**「无黑帧 / 无冻结」的结论")

    for s, e in black_iv:
        end = dur if e < 0 else e
        if qrc == 0 and end - s >= MIN_EVENT_MS:   # 转场黑场只有几毫秒，不当问题报
            signals.append(QualitySignal(
                "BLACK_FRAME", SEV_WARNING, s, end,
                {"min_duration_s": 0.1, "pic_th": 0.98}, "ffmpeg:blackdetect"))

    for s, e in freeze_iv:
        end = dur if e < 0 else e
        if qrc == 0 and end - s >= MIN_EVENT_MS:
            signals.append(QualitySignal(
                "FREEZE", SEV_WARNING, s, end,
                {"noise": FREEZE_NOISE, "min_duration_s": FREEZE_MIN_DURATION_S},
                "ffmpeg:freezedetect"))

    if has_audio and probe_audio:
        try:
            level = media.audio_level(src, seconds=min(30, max(1, dur // 1000)))
            mx = level.get("max_volume_db")
            if isinstance(mx, (int, float)) and mx >= AUDIO_CLIPPING_MAX_DB:
                signals.append(QualitySignal(
                    "AUDIO_CLIPPING", SEV_WARNING, 0, dur,
                    {"max_volume_db": mx, "threshold_db": AUDIO_CLIPPING_MAX_DB,
                     "mean_volume_db": level.get("mean_volume_db")},
                    "ffmpeg:volumedetect"))
        except Exception as exc:                               # noqa: BLE001
            failed_probes.append("audio_level")
            notes.append(f"音频电平探测失败：{type(exc).__name__}: {exc}")

        # 可懂度：**有音轨、电平不支持静音，转写却一个字都没给出来** ——
        # 这正是 asr.py 里那条"可能是纯音乐无人声，也可能是漏识别"。它是
        # 一个信号（交人复核），不是"这条片子没人声"的结论。
        if transcript_status == "NO_SPEECH" and not getattr(tr, "silence_corroborated", False):
            mean = ((getattr(tr, "audio_level", None) or {}).get("mean_volume_db"))
            signals.append(QualitySignal(
                "SPEECH_UNINTELLIGIBLE", SEV_WARNING, 0, dur,
                {"transcript_status": transcript_status, "mean_volume_db": mean,
                 "reason": "音轨有能量但未取得任何口播段：可能纯音乐，也可能漏识别"},
                "whisper:small+volumedetect"))

    # ---- 5) 模糊：逐镜头抽一帧算（blurdetect 只给整片均值，给不了逐段）
    blur_by_index: dict[int, float | None] = {}
    try:
        import tempfile as _tf

        from . import probe as _probe

        base = Path(frames_dir) if frames_dir else Path(_tf.mkdtemp(prefix="dcc_shots_"))
        base.mkdir(parents=True, exist_ok=True)
        for idx, (a, b) in enumerate(spans):
            fp = base / f"shot_{idx:03d}.jpg"
            try:
                ok = _probe.extract_frame(src, fp, time_sec=(a + (b - a) / 2) / 1000.0)
            except Exception:                                  # noqa: BLE001
                ok = False
            blur_by_index[idx] = _blur_variance(fp) if ok else None
    except Exception as exc:                                   # noqa: BLE001
        failed_probes.append("blur")
        blur_by_index = {}
        notes.append(f"模糊检测失败：{type(exc).__name__}: {exc}")

    # ---- 6) 组装
    refs = map_transcripts_to_shots(spans, getattr(tr, "segments", ()))
    drafts: list[ShotDraft] = []
    for idx, (a, b) in enumerate(spans):
        span_signals = [s for s in signals if _overlaps(s.start_ms, s.end_ms, a, b)]
        bv = blur_by_index.get(idx) if blur_by_index else None
        if blur_by_index:
            if bv is None:
                span_signals.append(QualitySignal(
                    "BLUR_UNAVAILABLE", SEV_INFO, a, b,
                    {"reason": "未取到该镜头画面帧，模糊**无法判定**（不等于不模糊）"},
                    "asset_index:blur"))
            elif bv < BLUR_LAPLACIAN_VAR_WARN:
                span_signals.append(QualitySignal(
                    "BLUR", SEV_WARNING, a, b,
                    {"laplacian_var": round(bv, 3), "threshold": BLUR_LAPLACIAN_VAR_WARN,
                     "analysis_width": BLUR_ANALYSIS_WIDTH},
                    "cv2:laplacian"))
        span_signals.sort(key=lambda s: (s.start_ms, s.kind))

        ref = refs[idx]
        tags: list[str] = []
        # ``no_audio`` 说的是**容器事实**（这条片子有没有音轨），
        # ``has_speech`` / ``silent`` 说的是**观测事实**（有没有落到口播句边界）。
        # 两者维度不同，所以可以并存 —— 不写成 if/elif 那种互斥写法。
        if not has_audio:
            tags.append("no_audio")
        if ref:
            tags.append("has_speech")
        elif has_audio:
            tags.append("silent")
        vid_list = list(dict.fromkeys(v for v in variant_ids if v))
        if len(vid_list) > 1:
            tags.append("multi_product")

        quality = {
            "signals": [s.to_dict() for s in span_signals],
            "summary": {
                "signal_count": len(span_signals),
                "worst_severity": _worst_severity(span_signals),
                "blur_laplacian_var": (round(bv, 3) if isinstance(bv, float) else None),
                "has_speech": bool(ref),
                "transcript_status": transcript_status,
            },
        }
        status = SHOT_NEEDS_REVIEW if any(
            s.severity in (SEV_WARNING, SEV_BLOCKING) for s in span_signals) else SHOT_READY
        if not scenes.get("ok"):
            status = SHOT_NEEDS_REVIEW
        drafts.append(ShotDraft(
            start_ms=a, end_ms=b, variant_ids=tuple(vid_list), tags=tuple(tags),
            quality=quality, transcript_refs=ref, status=status,
            boundary_producer=cut_producer if scenes.get("ok") else "fallback:whole_file"))

    if failed_probes:
        probe_status = "PARTIAL"
        notes.append("以下探测未取得结果：" + "、".join(sorted(set(failed_probes))))
    else:
        probe_status = "OK" if scenes.get("ok") else "FAILED"

    return ShotPlan(
        duration_ms=dur, spans=tuple(spans), drafts=tuple(drafts),
        signals=tuple(signals), transcript_status=transcript_status,
        probe_status=probe_status,
        scene_meta={"threshold": scenes.get("threshold"), "relaxed": bool(scenes.get("relaxed")),
                    "attempts": scenes.get("attempts"), "cut_count": len(cuts),
                    "cuts_ms": list(cuts)},
        notes=tuple(notes))


def _worst_severity(signals: Iterable[QualitySignal]) -> str | None:
    order = {SEV_INFO: 1, SEV_WARNING: 2, SEV_BLOCKING: 3}
    worst: str | None = None
    for s in signals:
        if worst is None or order.get(s.severity, 0) > order.get(worst, 0):
            worst = s.severity
    return worst


# ------------------------------------------------------------------ 落库
def replace_shots_for_asset(
    db, *, asset: Asset, plan: ShotPlan, preserve_human: bool = True,
) -> list[Any]:
    """把一条素材的镜头整体写库（删旧插新）。

    ⚠️ ``preserve_human=True``（默认）时，``boundary_producer`` 以 ``human:`` 开头的
    镜头**原样保留**（不删不覆盖）—— 主 PRD §8：「分镜自动检测并非真值，用户可调整
    边界」。重跑自动切分把人工调好的边界冲掉，是这条规则最容易踩的反面。
    """
    from ..models import AssetShot

    existing = (db.query(AssetShot)
                .filter(AssetShot.asset_id == asset.id)
                .order_by(AssetShot.start_ms.asc(), AssetShot.id.asc())
                .all())
    kept: list[Any] = []
    for row in existing:
        if preserve_human and (row.boundary_producer or "").startswith(HUMAN_BOUNDARY_PREFIX):
            kept.append(row)
            continue
        db.delete(row)
    db.flush()

    for d in plan.drafts:
        # 与人工保留的镜头**整体重合**的自动段跳过：否则会出现"人工段 + 原样自动段"
        # 两条完全相同的区间，界面上一段镜头显示两次。
        if any(r.start_ms == d.start_ms and r.end_ms == d.end_ms for r in kept):
            continue
        db.add(AssetShot(
            id=_new_id(), asset_id=asset.id,
            start_ms=d.start_ms, end_ms=d.end_ms,
            source_duration_ms=plan.duration_ms,
            variant_ids=list(d.variant_ids), tags=list(d.tags),
            quality=d.quality, transcript_refs=[dict(t) for t in d.transcript_refs],
            status=d.status, boundary_producer=d.boundary_producer, version=1,
            created_at=_utcnow(), updated_at=_utcnow()))
    db.flush()
    return list_shots(db, asset.id)


def list_shots(db, asset_id: int) -> list[Any]:
    """按时间顺序读回一条素材的镜头。"""
    from ..models import AssetShot

    return (db.query(AssetShot)
            .filter(AssetShot.asset_id == asset_id)
            .order_by(AssetShot.start_ms.asc(), AssetShot.id.asc())
            .all())


def get_shot(db, shot_id: str) -> Any:
    from ..models import AssetShot

    return db.get(AssetShot, shot_id)


def update_shot(
    db, *, shot: Any, expected_version: int,
    start_ms: int | None = None, end_ms: int | None = None,
    variant_ids: Iterable[str] | None = None,
    status: str | None = None, actor: str | None = None,
) -> Any:
    """人工调整镜头（契约 §11 ``PATCH /shots/{id}``）。

    契约给的入参是「区间、variant_ids、确认状态、expected_version」，行为是
    「**重新验证时长与身份**」。逐项落法：

    - **重新验证时长** —— 现场**重新探测原片**取当前时长，而不是信数据库里那个
      可能已经过期的 ``source_duration_ms``。文件被换掉时，旧的越界区间必须当场
      报错，而不是靠一个陈旧的时长"通过校验"。校验通过后再把新时长写回去。
    - **重新验证身份** —— ``variant_ids`` 走 ``assert_variants_exist``，
      不存在的规格**拒绝**（不静默丢弃）。
    - ``expected_version`` —— 乐观并发。版本不符即 ``SHOT_VERSION_CONFLICT``，
      **不覆盖**别人的改动。

    ⚠️ 区间一旦改动，``boundary_producer`` 记为 ``human:<actor>`` 并 ``version+1``
    （主 PRD §8「调整产生新版本」）。
    """
    from ..models import AssetShot

    if shot is None:
        raise AssetIndexError("SHOT_NOT_FOUND", f"镜头 {getattr(shot, 'id', None)} 不存在")
    if int(expected_version) != int(shot.version):
        raise AssetIndexError(
            "SHOT_VERSION_CONFLICT",
            f"镜头已被改动：期望版本 {expected_version}，当前版本 {shot.version}",
            "请刷新后基于最新版本重新提交")

    asset = db.get(Asset, shot.asset_id)
    if asset is None:
        raise AssetIndexError("ASSET_NOT_FOUND", f"镜头所属素材 {shot.asset_id} 不存在")

    # ---- 重新验证时长（**现场探测**，不信旧值）
    from .multimodal import media as _media
    try:
        fresh_ms = int(_media.probe_streams(Path(asset.file_path))["duration_ms"])
    except Exception as exc:                                   # noqa: BLE001
        raise AssetIndexError(
            "MEDIA_UNREADABLE", f"原片不可读，无法重新验证时长：{exc}",
            "文件可能已被移动或损坏")
    if fresh_ms <= 0:
        raise AssetIndexError("MEDIA_UNREADABLE", "原片时长探测为 0，无法验证区间")

    new_start = int(shot.start_ms if start_ms is None else start_ms)
    new_end = int(shot.end_ms if end_ms is None else end_ms)
    if new_start < 0 or new_end <= new_start:
        raise AssetIndexError(
            "SHOT_TIME_INVALID",
            f"镜头区间非法：{new_start} → {new_end}（要求 0 ≤ start < end）")
    if new_end > fresh_ms:
        raise AssetIndexError(
            "SHOT_TIME_OUT_OF_RANGE",
            f"镜头区间 {new_start}–{new_end}ms 超出原片时长 {fresh_ms}ms",
            "时间必须包含于原文件")

    new_variants: list[str] | None = None
    if variant_ids is not None:
        new_variants = assert_variants_exist(db, variant_ids)

    if status is not None:
        if status not in SHOT_STATUSES:
            raise AssetIndexError(
                "UNKNOWN_SHOT_STATUS", f"未知镜头状态 {status!r}",
                f"允许值：{sorted(SHOT_STATUSES)}")

    boundary_changed = (new_start != int(shot.start_ms)) or (new_end != int(shot.end_ms))
    shot.start_ms, shot.end_ms = new_start, new_end
    shot.source_duration_ms = fresh_ms
    if new_variants is not None:
        shot.variant_ids = list(new_variants)
        tags = [t for t in (shot.tags or []) if t != "multi_product"]
        if len(new_variants) > 1:
            tags.append("multi_product")
        shot.tags = tags
    if status is not None:
        shot.status = status
    if boundary_changed:
        shot.boundary_producer = f"{HUMAN_BOUNDARY_PREFIX}{(actor or 'unspecified').strip() or 'unspecified'}"
        # 区间变了 ⇒ 落在里面的口播归属也要重算（否则"口播边界"指向旧区间）
        shot.transcript_refs = [dict(t) for t in
                                map_transcripts_to_shots([(new_start, new_end)],
                                                         shot.transcript_refs or [])[0]]
    shot.version = int(shot.version) + 1
    shot.updated_at = _utcnow()
    db.flush()
    return shot


def assert_shot_ready_for_production(shot: Any) -> None:
    """镜头能否进入生产（P6 选材的钩子）。

    T21「**低质片保留但不可静默当合格**」的落点：镜头照原样留在库里，
    但 ``EXCLUDED`` 与 ``NEEDS_REVIEW``（即探测到了 WARNING/BLOCKING 信号、
    或探测本身没跑成）**都不能**被当成可用镜头静默选走。

    ⚠️ **职责边界**：这里只判"这个镜头自己够不够格"，
    **不判**素材级的来源/身份（那是 ``check_assets_for_production``），
    也**不判**"静音的镜头能不能顶替必需口播段落"（那是内容任务书/P6 的职责 ——
    同一个静音特写镜头，用在"佩戴展示"上合法、用在"必需口播"上非法，
    这个判断离不开"它被用在哪一段"）。
    """
    if shot is None:
        raise AssetIndexError("SHOT_NOT_FOUND", "镜头不存在")
    if shot.status == SHOT_EXCLUDED:
        raise AssetIndexError(
            "SHOT_EXCLUDED", f"镜头 {shot.id} 已被排除，不可用于生产",
            "在素材库里改回可用区间，或换一个镜头")
    if shot.status != SHOT_READY:
        worst = ((shot.quality or {}).get("summary") or {}).get("worst_severity")
        kinds = [s.get("kind") for s in ((shot.quality or {}).get("signals") or [])]
        raise AssetIndexError(
            "SHOT_NOT_READY",
            f"镜头 {shot.id} 状态为 {shot.status}（最差信号 {worst}：{kinds}）",
            "先在素材库里确认该区间可用或已排除；低质镜头不得静默当合格")


@dataclass(frozen=True)
class ShotProductionDecision:
    """一组镜头能否进入生产。``ok=False`` 时 ``code`` 指出**首类**原因。"""

    ok: bool
    code: str | None = None
    message: str = ""
    ui_action: str = ""
    offending: tuple[str, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "code": self.code, "message": self.message,
            "ui_action": self.ui_action, "offending": list(self.offending),
            "detail": self.detail,
        }


def check_shots_for_production(
    db, shot_ids: Iterable[int | str],
) -> ShotProductionDecision:
    """核验一组镜头能否进入生产（主 PRD §9 / §10 硬过滤「已就绪、没有排除区间」；

    T21「低质片保留但不可静默当合格」）。

    检查按**优先级**返回第一类非空的：
    1. ``SHOT_NOT_FOUND`` —— 镜头不存在（**不跳过**：跳过等于把一条凭空消失的
       镜头当成"没用到"）。
    2. ``SHOT_EXCLUDED`` —— 人已把这条区间排除（主 PRD §9「用户可…排除区间」）。
    3. ``SHOT_NOT_READY`` —— 状态不是 ``READY``（探测到质量信号、或探测没跑成）。

    ⚠️ 这三条**全部**通过 ``assert_shot_ready_for_production`` 判定 —— 不另写一份口径。
    那个函数此前是"留好的钩子、全库零调用点"，本函数是它的**第一个真实调用者**
    （再由 ``source_eligibility`` 步骤 8.7 接进生产门控）。
    """
    ordered: list[str] = []
    for raw in shot_ids:
        if raw in (None, ""):
            continue
        key = str(raw)
        if key not in ordered:
            ordered.append(key)

    if not ordered:
        return ShotProductionDecision(ok=True, detail={"checked": 0})

    missing: list[str] = []
    excluded: list[str] = []
    not_ready: list[str] = []
    facts: dict[str, dict] = {}

    from ..models import AssetShot

    for sid in ordered:
        shot = db.get(AssetShot, sid)
        if shot is None:
            missing.append(sid)
            facts[sid] = {"exists": False}
            continue
        facts[sid] = {
            "exists": True, "asset_id": shot.asset_id, "status": shot.status,
            "start_ms": shot.start_ms, "end_ms": shot.end_ms,
            "worst_severity": ((shot.quality or {}).get("summary") or {}).get("worst_severity"),
        }
        if shot.status == SHOT_EXCLUDED:
            excluded.append(sid)
            continue
        try:
            assert_shot_ready_for_production(shot)
        except AssetIndexError as exc:
            not_ready.append(sid)
            facts[sid]["reason_code"] = exc.code

    detail = {"checked": len(ordered), "shots": facts}
    if missing:
        return ShotProductionDecision(
            ok=False, code="SHOT_NOT_FOUND",
            message="以下镜头不存在：" + "、".join(missing),
            ui_action="刷新素材库后重选；不要用已删除的镜头继续生产",
            offending=tuple(missing), detail=detail)
    if excluded:
        return ShotProductionDecision(
            ok=False, code="SHOT_EXCLUDED",
            message="以下镜头已被排除，不可用于生产：" + "、".join(excluded),
            ui_action="在素材库里改用可用区间，或换一个镜头",
            offending=tuple(excluded), detail=detail)
    if not_ready:
        return ShotProductionDecision(
            ok=False, code="SHOT_NOT_READY",
            message="以下镜头尚未就绪（低质信号未处理或探测未跑成）：" + "、".join(not_ready),
            ui_action="先在素材库里确认该区间可用或已排除；低质镜头不得静默当合格",
            offending=tuple(not_ready), detail=detail)

    return ShotProductionDecision(ok=True, detail=detail)


__all__ = [
    "ALLOWED_PRODUCTION_RIGHTS",
    "AssetIndexError",
    "AssetProductionDecision",
    "AssetReadiness",
    "AUDIO_CLIPPING_MAX_DB",
    "BLUR_ANALYSIS_WIDTH",
    "BLUR_LAPLACIAN_VAR_WARN",
    "FREEZE_MIN_DURATION_S",
    "FREEZE_NOISE",
    "HASH_ALGO",
    "HUMAN_BOUNDARY_PREFIX",
    "IDENTITY_CANDIDATE",
    "IDENTITY_CONFIRMED",
    "IDENTITY_STATES",
    "IDENTITY_UNASSIGNED",
    "MIN_EVENT_MS",
    "PRODUCTION_FORBIDDEN_RIGHTS",
    "QUALITY_KINDS",
    "READINESS_FILE",
    "READINESS_IDENTITY",
    "READINESS_INTERVAL",
    "READINESS_ITEMS",
    "READINESS_LABELS",
    "READINESS_QUALITY",
    "READINESS_RIGHTS",
    "RIGHTS_SCOPES",
    "SEV_BLOCKING",
    "SEV_INFO",
    "SEV_WARNING",
    "SHOT_EXCLUDED",
    "SHOT_NEEDS_REVIEW",
    "SHOT_READY",
    "SHOT_STATUSES",
    "QualitySignal",
    "ShotDraft",
    "ShotPlan",
    "ShotProductionDecision",
    "assert_shot_ready_for_production",
    "assert_variants_exist",
    "assess_asset_readiness",
    "assess_assets_readiness",
    "check_assets_for_production",
    "check_shots_for_production",
    "compute_content_hash",
    "confirm_binding",
    "declare_candidates",
    "find_by_content_hash",
    "get_shot",
    "identity_state",
    "list_bindings",
    "list_shots",
    "map_transcripts_to_shots",
    "plan_shots",
    "production_candidate_ids",
    "replace_shots_for_asset",
    "unbind_binding",
    "update_shot",
    "validate_rights_scope",
]
