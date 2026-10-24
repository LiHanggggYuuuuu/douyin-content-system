"""内容侧**行动回执**与**下一轮引用**（T36 第三段；手册 §13 第 7 条）。

判据原文（逐字取自正本）::

    T36 第三段：至少一个经店主确认的适当行动形成回执，并被下一轮研究/拍摄
    任务引用；可以是补拍或继续观察，不要求激活策略或改评分。

这个模块只做三件事，每件都有明确的**不该它做**的边界：

| 做 | 不做 |
|---|---|
| 登记店主确认的行动（``RESHOOT`` / ``KEEP_OBSERVING``） | **不代替店主决定** —— ``decided_by`` 必填，且拒绝系统占位名 |
| 把回执挂到**下一轮**任务书上，并校验"确实是下一轮" | 不改任务书正文（``body`` 不可变，见 ``ContentBriefReceiptRef`` 文档） |
| 双向查询：这条回执被哪几轮引用 / 这一轮引用了哪些回执 | 不判"行动有没有效果" —— 那是下一轮指标的事 |

三条设计纪律
------------

1. **不存派生状态**。回执表没有 ``status`` / ``applied`` —— "有没有被引用"
   由引用表算出来。存一份就会有两个真相，且必然有一个是旧的。
2. **不重复 trace 的遍历**。``receipts_of_product`` / ``refs_of_brief``
   就是给 ``services.trace`` 调用的；追溯那边不再另写一套查询。
3. **时间取服务端**。``decided_at`` 不接受调用方传入：
   一旦允许"补记昨天的决定"，「必须是下一轮」这条判定就可以被一个
   填早的日期绕过。回执是**此刻做的决定**，不是补考的答卷。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from .. import models

SCHEMA_VERSION = models.ACTION_SCHEMA_VERSION
ACTIONS: tuple[str, ...] = models.ACTION_KINDS
ACTIONS_DONE_WHEN: dict[str, str] = models.ACTION_DONE_WHEN
RESERVED_ACTORS: tuple[str, ...] = models.RESERVED_ACTORS

#: 依据可以指向的四类事实。**封闭集合**，与 ``services.trace`` 的
#: ``ANCHOR_KINDS`` 用同一套 kind 名（``analysis`` / ``snapshot`` /
#: ``publication`` / ``feedback``），避免"同一个东西两个叫法"。
BASIS_KINDS: tuple[str, ...] = ("analysis", "snapshot", "publication", "feedback")

#: ``decided_at`` 与服务端时钟的允许偏差。只用来拦"明显填错年份"，
#: 不是业务判定 —— 回执时间由服务端取，这个字段只做护栏。
_CLOCK_SKEW = timedelta(seconds=60)


class ActionError(Exception):
    """带错误码的业务异常（与 ``trace.TraceError`` 同形，便于接口层统一映射）。"""

    def __init__(self, code: str, message: str, hint: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


def _now() -> datetime:
    return datetime.utcnow()


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _new_id() -> str:
    return str(uuid.uuid4())


# ================================================================ 依据
def _parse_basis(basis: Any) -> list[str]:
    """把依据规范化成 ``["kind:id", ...]``。

    ⚠️ 只接受 **``"kind:id"`` 字符串**，不接受 ``{"kind":..,"id":..}`` 字典：
    两种形态并存时，"排序后取哈希"就会因为形态不同而算出两个哈希，
    幂等悄悄失效。一种形态、一条路径。
    """
    if basis is None:
        raise ActionError("BASIS_REQUIRED",
                          "行动回执必须带依据（至少一项分析、快照、发布或反馈包）",
                          hint="没有依据的「适当行动」无法追溯，也说不清凭什么这么定")
    if not isinstance(basis, (list, tuple)):
        raise ActionError("INVALID_BASIS", "basis 必须是数组",
                          hint='每项形如 "analysis:<id>" / "snapshot:<id>"')
    out: list[str] = []
    for raw in basis:
        if not isinstance(raw, str) or ":" not in raw:
            raise ActionError("INVALID_BASIS", f"依据项格式不对：{raw!r}",
                              hint='每项形如 "analysis:<id>"')
        kind, _, ident = raw.partition(":")
        kind = kind.strip()
        ident = ident.strip()
        if kind not in BASIS_KINDS:
            raise ActionError("INVALID_BASIS", f"未知的依据类型：{kind}",
                              hint=f"只接受 {', '.join(BASIS_KINDS)}")
        if not ident:
            raise ActionError("INVALID_BASIS", f"依据项缺少 id：{raw!r}")
        token = f"{kind}:{ident}"
        if token not in out:
            out.append(token)
    if not out:
        raise ActionError("BASIS_REQUIRED", "basis 是空数组 ⇒ 等于没有依据")
    return sorted(out)


def _check_basis_exists(db: Session, basis: list[str]) -> None:
    """依据必须**真的存在**。指向一个不存在的分析，等于引用一个不存在的理由。"""
    models_by_kind = {
        "analysis": models.AnalysisRun,
        "snapshot": models.MetricSnapshot,
        "publication": models.Publication,
        "feedback": models.SelectionFeedback,
    }
    for token in basis:
        kind, _, ident = token.partition(":")
        model = models_by_kind[kind]
        if db.get(model, ident) is None:
            raise ActionError("BASIS_NOT_FOUND",
                              f"依据里引用的 {kind} {ident} 不存在",
                              hint="依据必须指向本库真实存在的行，不能只写一个看起来像 id 的字符串")


def compute_receipt_hash(*, product_id: str, action: str, basis: list[str],
                         decided_by: str, reason: str | None) -> str:
    """回执幂等键。

    ⚠️ **不含** ``id`` / ``decided_at`` / ``created_at``：幂等的键必须是
    "**这份决定**"，不是"**这次请求**"。把时间算进去，每次提交都是新哈希
    ⇒「同一份决定重复提交返回原回执」永远不成立（P8.3 踩过同形坑：
    ``content_evidence`` 的 ``captured_at`` 取服务端时间，幂等永不成立）。
    """
    payload = {
        "product_id": product_id,
        "action": action,
        # ⚠️ ``set`` 去重是**这里**的责任，不是调用方的：
        #    同一个依据写了两次仍应得到同一个幂等键。交给调用方去重，
        #    迟早有一个入口忘了去重，于是"重复提交返回原回执"在那条路径上失效。
        "basis": sorted(set(basis)),
        "decided_by": decided_by.strip(),
        "reason": (reason or "").strip(),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ================================================================ 登记
def create_receipt(db: Session, *, product_id: str, action: str,
                   decided_by: str, reason: str | None = None,
                   basis: Any = None, from_brief_id: str | None = None,
                   supersedes_id: str | None = None,
                   created_by: str | None = None) -> tuple[models.ContentActionReceipt, bool]:
    """登记一条**店主确认的**行动回执。

    返回 ``(回执, 是否新建)``。同一份决定重复提交返回**原回执**
    （``created=False``），不刷第二行。

    ``supersedes_id``：店主**改主意**时指回被改的那条。三条约束：

    1. 被指的回执必须存在（``SUPERSEDE_TARGET_NOT_FOUND``）；
    2. 必须同商品（``CROSS_PRODUCT_REF``）—— 跨商品"取代"没有业务含义；
    3. **被指的那条不能已经被别的回执取代过**（``ALREADY_SUPERSEDED``）。
       允许的话，同一个旧决定会挂出两个"最新"，那等于取消取代关系本身。

    链式取代（A→B→C）是**允许**的：改两次主意很正常，每次指回上一次。
    """
    if not product_id or not str(product_id).strip():
        raise ActionError("INVALID_FIELD", "product_id 不能为空")
    product = db.get(models.ContentProduct, str(product_id))
    if product is None:
        raise ActionError("PRODUCT_NOT_FOUND", f"商品 {product_id} 不存在")

    action = (action or "").strip().upper()
    if action not in ACTIONS:
        raise ActionError("INVALID_ACTION", f"未知的行动：{action or '（空）'}",
                          hint=("T36 只要求「补拍」或「继续观察」，"
                                f"封闭集合是 {', '.join(ACTIONS)}；"
                                "策略激活与评分修订各有归口，不在这里"))

    # 「经店主确认」的第一道门：说得出是谁，且不是系统自己在批自己。
    who = (decided_by or "").strip()
    if not who:
        raise ActionError("DECIDED_BY_REQUIRED",
                          "行动回执必须写清是哪位店主确认的",
                          hint="系统不能自己确认自己的建议 —— 那正是 T36 要防的事")
    if who.lower() in RESERVED_ACTORS:
        raise ActionError("DECIDED_BY_NOT_HUMAN",
                          f"{who!r} 是系统占位名，不能作为确认人",
                          hint="请填店主本人的标识（姓名、账号或手机号后四位）")

    tokens = _parse_basis(basis)
    _check_basis_exists(db, tokens)

    if from_brief_id:
        prev = db.get(models.ContentBrief, str(from_brief_id))
        if prev is None:
            raise ActionError("BRIEF_NOT_FOUND", f"来源任务书 {from_brief_id} 不存在")
        if str(product_id) not in {str(x) for x in (prev.product_ids or [])}:
            raise ActionError("CROSS_PRODUCT_REF",
                              f"任务书 {from_brief_id} 不属于商品 {product_id}",
                              hint="一条回执只能挂在自己商品的任务书上")

    # 「取代谁」：先校验干净，再决定要不要新建。
    supersede_target = None
    if supersedes_id:
        supersede_target = db.get(models.ContentActionReceipt, str(supersedes_id))
        if supersede_target is None:
            raise ActionError("SUPERSEDE_TARGET_NOT_FOUND",
                              f"被取代的回执 {supersedes_id} 不存在",
                              hint="改主意要用**新回执**指回**旧回执**；旧的那条必须还在")
        if str(supersede_target.product_id) != str(product_id):
            raise ActionError("CROSS_PRODUCT_REF",
                              "被取代的回执不属于同一个商品",
                              hint="跨商品的「取代」没有业务含义 —— 两个商品的决定互不相干")
        already = db.query(models.ContentActionReceipt).filter(
            models.ContentActionReceipt.supersedes_id == supersede_target.id
        ).one_or_none()
        if already is not None:
            raise ActionError("ALREADY_SUPERSEDED",
                              f"回执 {supersede_target.id} 已经被 {already.id} 取代过",
                              hint="请直接取代那条更新的回执（最新的一条才是当前决定）")

    receipt_hash = compute_receipt_hash(
        product_id=str(product_id), action=action, basis=tokens,
        decided_by=who, reason=reason)

    existing = db.query(models.ContentActionReceipt).filter(
        models.ContentActionReceipt.receipt_hash == receipt_hash).one_or_none()
    if existing is not None:
        return existing, False

    receipt = models.ContentActionReceipt(
        id=_new_id(), schema_version=SCHEMA_VERSION,
        product_id=str(product_id), action=action,
        decided_by=who, decided_at=_now(),
        reason=reason, basis=tokens, basis_count=len(tokens),
        from_brief_id=str(from_brief_id) if from_brief_id else None,
        supersedes_id=str(supersede_target.id) if supersede_target else None,
        receipt_hash=receipt_hash, created_by=created_by,
        created_at=_now(),
    )
    db.add(receipt)
    db.commit()
    db.refresh(receipt)
    return receipt, True


# ================================================================ 引用
def _is_a_later_round(db: Session, brief: models.ContentBrief,
                      receipt: models.ContentActionReceipt) -> bool:
    """这一轮任务书是否**晚于**这条回执。

    ⚠️ 这里**刻意没有**「如果是同一行就直接拒」那条单独判断，是实测结论：
    同一行必然同 ``brief_key`` 且版本号相等 ⇒ 下面的 ``>`` 自然为 False。
    单独写一条时，注入去掉它**没有任何用例变红**（版本比较接住了）——
    那就是一段永远为真、永远不可证伪的保险。留它会让后来者以为这里有两道防线，
    实际只有一道，而其中一道从来没被检验过（铁律 68 的反面）。

    三种情形：

    1. 同一份任务书链（``brief_key`` 相同）⇒ 比 **版本号**，不比时间。
       版本号是业务顺序；时间可能因为补录/迁移/钟差而失真。
       同一行落在这里 ⇒ 版本相等 ⇒ 拒。
    2. 不同任务书链 ⇒ 比 ``created_at >= decided_at``。
       **用 ``>=`` 而不是 ``>``**：两者常常落在同一秒（服务端时间精度到秒），
       用 ``>`` 会把真实发生的"当天就排下一轮"误判成倒序。
    3. 时间缺失 ⇒ 拒（宁可让人补，也不放一条判不了的关系进去）。
    """
    prev = None
    if receipt.from_brief_id:
        prev = db.get(models.ContentBrief, str(receipt.from_brief_id))
    if prev is not None and prev.brief_key and brief.brief_key \
            and prev.brief_key == brief.brief_key:
        return (brief.version or 0) > (prev.version or 0)

    if brief.created_at is None or receipt.decided_at is None:
        return False
    return brief.created_at >= receipt.decided_at


def link_receipt(db: Session, *, brief_id: str, receipt_id: str,
                 note: str | None = None,
                 created_by: str | None = None) -> tuple[models.ContentBriefReceiptRef, bool]:
    """把一条回执挂到**下一轮**任务书上。

    返回 ``(引用行, 是否新建)``；重复挂同一对返回原行，不刷副本。
    """
    brief = db.get(models.ContentBrief, str(brief_id)) if brief_id else None
    if brief is None:
        raise ActionError("BRIEF_NOT_FOUND", f"任务书 {brief_id} 不存在")
    receipt = db.get(models.ContentActionReceipt, str(receipt_id)) if receipt_id else None
    if receipt is None:
        raise ActionError("RECEIPT_NOT_FOUND", f"行动回执 {receipt_id} 不存在")

    brief_products = {str(x) for x in (brief.product_ids or [])}
    if not brief_products:
        raise ActionError("BRIEF_WITHOUT_PRODUCT",
                          f"任务书 {brief_id} 没有商品归属 ⇒ 无法判断是否同商品",
                          hint="先修任务书的 product_ids，再挂引用")
    if str(receipt.product_id) not in brief_products:
        raise ActionError("CROSS_PRODUCT_REF",
                          f"回执属于商品 {receipt.product_id}，"
                          f"而任务书属于 {sorted(brief_products)}",
                          hint="跨商品引用会让追溯指到另一条链上")

    if not _is_a_later_round(db, brief, receipt):
        raise ActionError(
            "NOT_A_LATER_ROUND",
            f"任务书 {brief_id}（v{brief.version}）不晚于回执 {receipt_id}",
            hint=("T36 要求的是「被**下一轮**研究/拍摄任务引用」。"
                  "请在回执之后生成的那一轮任务书上挂引用 —— "
                  "把回执挂到它之前的那一轮，等于事后补一条好看的关系"))

    existing = db.query(models.ContentBriefReceiptRef).filter(
        models.ContentBriefReceiptRef.brief_id == brief.id,
        models.ContentBriefReceiptRef.receipt_id == receipt.id).one_or_none()
    if existing is not None:
        return existing, False

    ref = models.ContentBriefReceiptRef(
        id=_new_id(), brief_id=brief.id, receipt_id=receipt.id,
        note=note, created_by=created_by, created_at=_now())
    db.add(ref)
    db.commit()
    db.refresh(ref)
    return ref, True


# ================================================================ 查询
def receipts_of_product(db: Session, product_id: str) -> list[models.ContentActionReceipt]:
    rows = db.query(models.ContentActionReceipt).filter(
        models.ContentActionReceipt.product_id == str(product_id)).all()
    rows.sort(key=lambda r: (r.decided_at or datetime.min, r.id))
    return rows


def refs_of_brief(db: Session, brief_id: str) -> list[models.ContentBriefReceiptRef]:
    rows = db.query(models.ContentBriefReceiptRef).filter(
        models.ContentBriefReceiptRef.brief_id == str(brief_id)).all()
    rows.sort(key=lambda r: (r.created_at or datetime.min, r.id))
    return rows


def refs_of_receipt(db: Session, receipt_id: str) -> list[models.ContentBriefReceiptRef]:
    rows = db.query(models.ContentBriefReceiptRef).filter(
        models.ContentBriefReceiptRef.receipt_id == str(receipt_id)).all()
    rows.sort(key=lambda r: (r.created_at or datetime.min, r.id))
    return rows


def refs_map_of_product(db: Session, product_id: str,
                        receipt_ids: list[str] | None = None
                        ) -> dict[str, list[models.ContentBriefReceiptRef]]:
    """``receipt_id -> [引用行]``，只含本商品的回执。

    ⚠️ 一次查完再分组，不在循环里逐条查引用（N+1）。
    ``receipt_ids`` 可由调用方传入，避免调用者刚查过一遍又查一遍。
    """
    if receipt_ids is None:
        receipt_ids = [r.id for r in receipts_of_product(db, product_id)]
    if not receipt_ids:
        return {}
    rows = db.query(models.ContentBriefReceiptRef).filter(
        models.ContentBriefReceiptRef.receipt_id.in_(receipt_ids)).all()
    out: dict[str, list[models.ContentBriefReceiptRef]] = {}
    for row in rows:
        out.setdefault(str(row.receipt_id), []).append(row)
    for bucket in out.values():
        bucket.sort(key=lambda r: (r.created_at or datetime.min, r.id))
    return out


def describe(db: Session, product_id: str) -> dict[str, Any]:
    """一个商品的行动闭环全景（给接口与移交件共用）。"""
    if db.get(models.ContentProduct, str(product_id)) is None:
        # ⚠️ 不存在就报错，**不返回空列表**：空列表会被读成
        #    「这个商品还没做决定」，而实际是「这个商品根本不存在」。
        #    与 trace 的「找不到锚点报错而不是空链」同一条纪律。
        raise ActionError("PRODUCT_NOT_FOUND", f"商品 {product_id} 不存在")
    receipts = receipts_of_product(db, product_id)
    refs = refs_map_of_product(db, product_id)
    items: list[dict[str, Any]] = []
    for r in receipts:
        cited = refs.get(str(r.id), [])
        row = r.to_dict()
        row["cited_by"] = [
            {"brief_id": c.brief_id, "note": c.note,
             "via": "content_brief_receipt_refs.brief_id"}
            for c in cited
        ]
        row["cited_count"] = len(cited)
        items.append(row)
    return {
        "schema_version": SCHEMA_VERSION,
        "product_id": str(product_id),
        "receipts": items,
        "counts": {
            "receipts": len(receipts),
            "cited": sum(1 for i in items if i["cited_count"]),
            "uncited": sum(1 for i in items if not i["cited_count"]),
        },
        "note": ("「被引用」只说明下一轮任务书**指回了**这条回执，"
                 "不说明这一轮做得更好 —— 经营效果要比下一轮的真实指标。"),
    }
