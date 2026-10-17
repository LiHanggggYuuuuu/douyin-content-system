# -*- coding: utf-8 -*-
"""本店内容证据：**并列**在原评分旁边，不覆盖它（T34 / 主 PRD §12 L-04）。

T34 原文：

    发现搜索命中 300 条，但**无法确认同款视频数**；同时有 2 条自有发布观察。
    两种证据均**不覆盖**原"同款视频数量"口径；建议可拍性和内容表现**另列**，
    任何评分修订都需**明确依据及店主确认**。

本模块只做三件事
----------------

1. **另列**：把"本店自己的发布观察"（几条、哪个窗口、表现如何）与"可拍性建议"
   组装成一份**并列证据**，落在 ``content_evidence`` 表。
2. **不覆盖**：这张表**没有** ``video_count`` / ``same_video_count`` /
   ``content_score`` 任何一列。搜索命中也只能进 ``search_hits``，并且永远带
   ``reference_only=true`` / ``same_video_confirmed=false``。
3. **不擅自改分**：``propose_revision`` 产出的是一份**建议** + 一个待确认的
   ``FIX_DIMENSION`` 动作（带 ``basis``）。真正改分仍要走 P8.3 的反馈包 + 店主回执。

三条边界（都是刻意的）
----------------------

* **搜索命中不等于同款视频数。** T34 的前提就是"命中 300 条也确认不了同款视频数"。
  所以命中数只能当"我们去搜过、搜到多少条结果"的**参照**，不能进任何评分输入。
  ``search_hit_count`` 为 ``None`` 时**记 null 不记 0**（"没搜"与"搜到 0 条"不是一回事）。
* **自有发布观察也不等于同款视频数。** 2 条自有发布说明"我们试过 2 次"，
  不说明平台上只有 2 条同款视频。
* **建议修订不是改分。** 本模块**不打开选品库**（一次都不），改分由选品侧应用器
  在店主确认后执行（见 ``工程升级/p8/scripts/p8b3_selection_applier.py``）。

为什么 ``own_publication_count`` 与 ``attempts`` 是同一口径
-----------------------------------------------------------

P8.3 的 ``preview.attempts``（"做了几次尝试"）也是按
``publications.product_mapping.source_record_id ∈ 该商品已映射源记录`` 数的。
两处必须**同一口径**，否则同一件事会有两个数。本模块不复制那段逻辑的"另一种写法"，
而是用 ``test_evidence_publication_rule_matches_feedback_attempts`` 把两条路径钉在
同一份夹具上 —— 规则一旦漂移，用例立刻红。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from .. import models
from . import metric_snapshot as MS
from . import selection_feedback as SF

SCHEMA_VERSION = models.EVIDENCE_SCHEMA_VERSION

#: 修订允许指向的评分维度（选品库 ``products`` 的六个维度列）。
REVISION_DIMS: tuple[str, ...] = (
    "content", "visual", "reputation", "profit", "competition", "trend",
)

#: 一个"本店关键词"都不许出现在**证据正文**里 —— 出现就说明有人又在把搜索命中
#: 当同款视频数用。``parallel_to`` 是**声明**（说明并列在哪两个字段旁边），
#: 由 ``assert_reference_only`` 显式放行。
_FORBIDDEN_KEYS = (
    "video_count", "same_video_count", "same_style_count", "同款视频数",
    "同款数量", "content_score",
)

#: 指纹覆盖的字段（**不含** id/时间/状态/确认人）。
_HASHED_FIELDS = (
    "schema_version", "product_id", "variant_id", "own_publication_count",
    "publication_ids", "window", "performance", "shootability", "search_hits",
    "parallel_to", "basis",
)


class EvidenceError(SF.FeedbackError):
    """与 ``selection_feedback.FeedbackError`` 同一套 ``code``，便于复用 HTTP 映射。"""


# ================================================================ 规范化
def canonical_json(obj: Any) -> str:
    return SF.canonical_json(obj)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _tokey(name: str) -> str:
    """键名规范化：``sameVideoCount`` / ``same-video-count`` 都要能被抓到。"""
    out = []
    for ch in str(name):
        if ch.isupper():
            out.append("_")
            out.append(ch.lower())
        elif ch in "-. ":
            out.append("_")
        else:
            out.append(ch)
    text = "".join(out).lower()
    return text.replace("__", "_")


def find_score_claims(payload: Any, *, allow_keys: Sequence[str] = ()) -> list[str]:
    """扫出"把证据说成评分"的键名。返回命中路径列表（空 = 干净）。"""
    allowed = {_tokey(k) for k in allow_keys}
    hits: list[str] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                key = _tokey(k)
                here = f"{path}.{k}" if path else str(k)
                if key not in allowed and any(t in key for t in _FORBIDDEN_KEYS):
                    hits.append(here)
                walk(v, here)
        elif isinstance(node, (list, tuple)):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")

    walk(payload, "")
    return hits


def assert_reference_only(payload: dict, *, where: str = "evidence") -> None:
    """证据里不许出现"评分类"键名（``parallel_to`` 除外）。

    为什么用**键名**判：本模块的返回值是给人和程序一起看的 JSON，字段名就是承诺。
    一旦有人加一个 ``same_video_count`` 字段，读的人会自然把它当原口径 ——
    那正是 T34 要防的"覆盖"（哪怕数据库里没这一列）。
    """
    hits = find_score_claims(payload, allow_keys=("parallel_to",))
    if hits:
        raise EvidenceError(
            "SCORE_CLAIM_FORBIDDEN",
            f"{where} 里出现了评分类字段：{', '.join(hits[:5])}",
            "T34：两种证据均不覆盖原口径 —— 证据里不许出现 "
            f"{'/'.join(_FORBIDDEN_KEYS[:3])} 一类字段名；并列关系用 parallel_to 声明")


# ================================================================ 取数
def publications_of(db: Session, product_ids: Sequence[str]) -> dict[str, list]:
    """商品 → 归到它的发布。

    归属规则与 P8.3 ``selection_feedback._attempts_by_product`` **同一份**：
    ``publications.product_mapping.source_record_id`` 必须在该商品已映射的源记录里。
    数"所有发布"会把别家的成功算到它头上。
    """
    pids = [p for p in dict.fromkeys(product_ids or []) if p]
    out: dict[str, list] = {p: [] for p in pids}
    if not pids:
        return out
    links = (db.query(models.SourceProductLink)
             .filter(models.SourceProductLink.content_product_id.in_(pids)).all())
    srids: dict[str, set[str]] = {}
    for link in links:
        srids.setdefault(link.content_product_id, set()).add(link.source_record_id)
    if not srids:
        return out
    for pub in db.query(models.Publication).all():
        pm = pub.product_mapping or {}
        srid = pm.get("source_record_id") if isinstance(pm, dict) else None
        if not srid:
            continue
        for pid, allowed in srids.items():
            if srid in allowed:
                out.setdefault(pid, []).append(pub)
    for pid in out:
        out[pid].sort(key=lambda p: (p.published_at or datetime.min, p.id))
    return out


def _window_of(pubs: Sequence, snapshots: Sequence, window: str):
    """选窗口快照（**复用** T27/T29/T31 的同一份选择逻辑）。"""
    published_at = {p.id: p.published_at for p in pubs if p.published_at}
    return MS.select_per_publication(
        snapshots, published_at, window, include_nonpositive=True)


def _performance(pubs: Sequence, selected: Sequence, excluded: Sequence,
                 other_scopes: Sequence) -> dict:
    """内容表现：Σ 分子 / Σ 分母 + 每条发布的可用性（**null 不写 0**）。

    与 T29 同一口径：**分母缺就不算率**（``rate=None``），而不是把缺失当 0。
    """
    rows: list[dict] = []
    num = 0
    den = 0
    usable = 0
    zero_den = 0
    for s in selected:
        plays = s.plays
        likes = s.likes
        row = {
            "publication_id": s.publication_id,
            "metric_snapshot_id": s.id,
            "observed_at": _iso(s.observed_at),
            "source_cutoff_at": _iso(s.source_cutoff_at),
            "period_start": _iso(s.period_start),
            "period_end": _iso(s.period_end),
            **{c: getattr(s, c, None) for c in models.SNAPSHOT_METRIC_COLUMNS},
        }
        rows.append(row)
        if plays is None or likes is None:
            continue                       # 缺分子或分母 ⇒ 不进 Σ（不是 0）
        if plays <= 0:
            zero_den += 1                  # 明确 0 ⇒ 单独计，也不是"缺"
            continue
        num += int(likes)
        den += int(plays)
        usable += 1
    return {
        "numerator_total": num if usable else None,
        "denominator_total": den if usable else None,
        "rate": (num / den) if den else None,
        "usable_publications": usable,
        "zero_denominator_publications": zero_den,
        "missing_publications": len(pubs) - usable - zero_den,
        "per_publication": rows,
        "excluded": [{"publication_id": e.get("publication_id"),
                      "reason": e.get("reason")} for e in (excluded or [])],
        # 非 publication 范围的快照不参与本商品的"自有发布"口径；如实报条数。
        "ignored_non_publication_rows": len(list(other_scopes or [])),
    }


def _shootability(db: Session, product_id: str, variant_id: str | None) -> dict:
    """可拍性**建议**（不出分）。

    与 ``content_brief`` 的 ``shootable`` 布尔是两件事：那个是门控用的"能不能进生产"，
    这里是给人看的"现在拍会缺什么"。取值域见 ``models.SHOOTABILITY_VERDICTS``。
    """
    q = db.query(models.ProductVariant).filter(
        models.ProductVariant.product_id == product_id)
    if variant_id:
        q = q.filter(models.ProductVariant.id == variant_id)
    variants = q.all()
    if not variants:
        return {"verdict": "UNKNOWN",
                "reasons": ["没有规格记录（先建规格，否则不知道拍哪一个）"],
                "missing_shots": []}

    arrived = [v for v in variants if v.arrival_state in ("ARRIVED", "IN_STOCK")]
    reasons: list[str] = []
    missing_shots: list[str] = []
    fact_versions: list[dict] = []
    for v in variants:
        fact = (db.query(models.ProductFactVersion)
                .filter(models.ProductFactVersion.variant_id == v.id)
                .order_by(models.ProductFactVersion.version.desc()).first())
        if fact is None:
            missing_shots.append(f"{v.id}：没有已确认事实版本")
            fact_versions.append({"variant_id": v.id, "version": None})
            continue
        facts = fact.facts or {}
        unknowns = [k for k in (fact.unknowns or []) if k not in facts]
        if unknowns:
            missing_shots.append(f"{v.id}：事实缺口 {', '.join(sorted(unknowns)[:5])}")
        fact_versions.append({"variant_id": v.id, "version": fact.version,
                              "approved": fact.approved_at is not None,
                              "unknowns": sorted(unknowns)})

    if not arrived:
        return {"verdict": "NOT_SHOOTABLE",
                "reasons": [f"{len(variants)} 个规格均未到货（现在拍不了）"],
                "missing_shots": ["整件商品：未到货"],
                "fact_versions": fact_versions}
    if missing_shots:
        reasons.append("已到货，但事实/镜头有缺口 —— 拍出来会缺卖点镜头")
        return {"verdict": "NEEDS_RESHOOT", "reasons": reasons,
                "missing_shots": missing_shots, "fact_versions": fact_versions}
    reasons.append("已到货且事实齐备")
    return {"verdict": "SHOOTABLE", "reasons": reasons,
            "missing_shots": [], "fact_versions": fact_versions}


# ================================================================ 组装
def build_evidence(db: Session, *, product_id: str, window: str = "24h",
                   variant_id: str | None = None,
                   search_hit_count: int | None = None,
                   search_hit_channel: str | None = None,
                   search_hit_captured_at: str | None = None) -> dict:
    """组装一份本店内容证据（**不落库**）。``save_evidence`` 才写。"""
    pid = (product_id or "").strip()
    if not pid:
        raise EvidenceError("INVALID_FIELD", "product_id 为空",
                            "本店内容证据必须挂在一个内容商品上")
    product = db.query(models.ContentProduct).filter(
        models.ContentProduct.id == pid).first()
    if product is None:
        raise EvidenceError("NOT_FOUND", f"内容商品不存在：{pid}",
                            "先 POST /api/v1/products 建内容商品")
    if variant_id:
        exists = (db.query(models.ProductVariant)
                  .filter(models.ProductVariant.id == variant_id,
                          models.ProductVariant.product_id == pid).first())
        if exists is None:
            raise EvidenceError("NOT_FOUND",
                                f"规格 {variant_id!r} 不属于商品 {pid!r}",
                                "规格 id 与商品必须匹配")
    if search_hit_count is not None:
        if not isinstance(search_hit_count, int) or isinstance(search_hit_count, bool):
            raise EvidenceError("INVALID_FIELD", "search_hit_count 必须是整数或 null",
                                "命中数是计数，不是比例")
        if search_hit_count < 0:
            raise EvidenceError("INVALID_FIELD", "search_hit_count 不能为负")

    pubs = publications_of(db, [pid])[pid]
    pub_ids = [p.id for p in pubs]

    snapshots: list = []
    if pub_ids:
        snapshots = (db.query(models.MetricSnapshot)
                     .filter(models.MetricSnapshot.publication_id.in_(pub_ids))
                     .all())
    selected, excluded, other_scopes = _window_of(pubs, snapshots, window)

    performance = _performance(pubs, selected, excluded, other_scopes)
    performance["window"] = window

    shootability = _shootability(db, pid, variant_id)

    search_hits = {
        # **参照**：我们去搜过、搜到多少条结果。
        "count": search_hit_count,
        "channel": search_hit_channel,
        # ⚠️ **不写 ``_now()``**：捕获时间若在服务端"现在"取，同一份输入每次算出的
        # 指纹都不同 ⇒ ``evidence_hash`` 幂等永不成立（本批首轮用例抓到的真缺陷）。
        "captured_at": search_hit_captured_at,
        # T34 的前提：无法确认 ⇒ 永远是 false。要改成 true，得有**另一份**证据，
        # 而不是把命中数改个名字。
        "same_video_confirmed": False,
        "reference_only": True,
        "note": ("搜索命中数**不是**同款视频数；未确认时记 null，不记 0。"
                 "原「同款视频数量」口径不受本行影响。"),
    }

    basis: list[dict] = [{"kind": "content_product", "id": pid}]
    for p in pubs:
        basis.append({"kind": "publication", "id": p.id})
    for s in selected:
        basis.append({"kind": "metric_snapshot", "id": s.id})
    for fv in shootability.get("fact_versions") or []:
        if fv.get("version") is not None:
            basis.append({"kind": "product_fact_version",
                          "id": f"{fv['variant_id']}@{fv['version']}"})

    payload = {
        "schema_version": SCHEMA_VERSION,
        "product_id": pid,
        "product_name": product.name,
        "variant_id": variant_id,
        "own_publication_count": len(pubs),
        "publication_ids": pub_ids,
        "window": {
            "name": window,
            "start": None,
            "end": None,
            "scope": "publication",
            "source_cutoff_at": max(
                (_iso(s.source_cutoff_at) for s in selected
                 if s.source_cutoff_at), default=None),
        },
        "performance": performance,
        "shootability": shootability,
        "search_hits": search_hits,
        # 并列声明：**只说明并列关系，不赋任何值**。
        "parallel_to": list(models.PARALLEL_FIELDS),
        "basis": basis,
    }
    assert_reference_only(payload, where=f"content_evidence[{pid}]")
    payload["evidence_hash"] = compute_evidence_hash(payload)
    return payload


def compute_evidence_hash(payload: dict) -> str:
    """语义指纹。**不含** id / created_at / status / confirmed_* / revision。"""
    body = {k: payload.get(k) for k in _HASHED_FIELDS}
    return _sha256_text(canonical_json(body))


def save_evidence(db: Session, payload: dict, *, created_by: str | None = None) -> dict:
    """落库。同 ``evidence_hash`` 第二次调用返回**原行**（不新建、不覆盖）。"""
    digest = payload.get("evidence_hash") or compute_evidence_hash(payload)
    row = (db.query(models.ContentEvidence)
           .filter(models.ContentEvidence.evidence_hash == digest).first())
    if row is not None:
        return {"evidence": row.to_dict(), "deduplicated": True}

    row = models.ContentEvidence(
        id=_sha256_text(f"{digest}:{_now().isoformat()}")[:36],
        schema_version=payload.get("schema_version") or SCHEMA_VERSION,
        product_id=payload["product_id"],
        variant_id=payload.get("variant_id"),
        evidence_hash=digest,
        own_publication_count=int(payload.get("own_publication_count") or 0),
        publication_ids=list(payload.get("publication_ids") or []),
        window=dict(payload.get("window") or {}),
        performance=dict(payload.get("performance") or {}),
        shootability=dict(payload.get("shootability") or {}),
        search_hits=dict(payload.get("search_hits") or {}),
        search_hit_count=(payload.get("search_hits") or {}).get("count"),
        parallel_to=list(payload.get("parallel_to") or models.PARALLEL_FIELDS),
        parallel_field_count=len(payload.get("parallel_to") or models.PARALLEL_FIELDS),
        basis=list(payload.get("basis") or []),
        status="DRAFT",
        created_by=created_by,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"evidence": row.to_dict(), "deduplicated": False}


def get_evidence(db: Session, evidence_id: str) -> dict:
    row = (db.query(models.ContentEvidence)
           .filter(models.ContentEvidence.id == evidence_id).first())
    if row is None:
        raise EvidenceError("NOT_FOUND", f"内容证据不存在：{evidence_id}")
    return row.to_dict()


def list_evidence(db: Session, *, product_id: str | None = None,
                  limit: int = 50) -> list[dict]:
    q = db.query(models.ContentEvidence)
    if product_id:
        q = q.filter(models.ContentEvidence.product_id == product_id)
    rows = (q.order_by(models.ContentEvidence.created_at.desc())
            .limit(max(1, min(int(limit or 50), 200))).all())
    return [r.to_dict() for r in rows]


def confirm_evidence(db: Session, evidence_id: str, *, actor: str) -> dict:
    """店主确认这份证据。**不改任何分值**，只是把 ``DRAFT`` 变 ``CONFIRMED``。"""
    who = (actor or "").strip()
    if not who:
        raise EvidenceError("APPROVAL_REQUIRED", "确认需要 actor",
                            "「店主确认」要能说出是谁 —— 空串等于没人确认")
    row = (db.query(models.ContentEvidence)
           .filter(models.ContentEvidence.id == evidence_id).first())
    if row is None:
        raise EvidenceError("NOT_FOUND", f"内容证据不存在：{evidence_id}")
    if row.status == "CONFIRMED":
        return {**row.to_dict(), "already_confirmed": True}
    row.status = "CONFIRMED"
    row.confirmed_by = who
    row.confirmed_at = _now()
    db.commit()
    db.refresh(row)
    return {**row.to_dict(), "already_confirmed": False}


# ================================================================ 并列视图
def parallel_view(db: Session, product_id: str, *,
                  evidence_id: str | None = None) -> dict:
    """把"原评分"与"本店内容证据"**两侧并列**摆出来，各自标明来源。

    ``selection_side`` 来自**冻结快照**（``selection_items.source_payload``），不是实时库：
    这一侧是**原口径的历史值**，只读；本模块不打开选品库。
    """
    pid = (product_id or "").strip()
    if not pid:
        raise EvidenceError("INVALID_FIELD", "product_id 为空")

    if evidence_id:
        ev = get_evidence(db, evidence_id)
        if ev["product_id"] != pid:
            raise EvidenceError("INVALID_FIELD",
                                f"证据 {evidence_id} 不属于商品 {pid}")
    else:
        rows = list_evidence(db, product_id=pid, limit=1)
        ev = rows[0] if rows else None

    links = (db.query(models.SourceProductLink)
             .filter(models.SourceProductLink.content_product_id == pid).all())
    srids = [l.source_record_id for l in links]
    item = None
    snapshot = None
    if srids:
        item = (db.query(models.SelectionItem)
                .filter(models.SelectionItem.source_record_id.in_(srids),
                        models.SelectionItem.source_kind == "product")
                .order_by(models.SelectionItem.id.desc()).first())
        if item is not None:
            snapshot = (db.query(models.SelectionSnapshot)
                        .filter(models.SelectionSnapshot.id == item.snapshot_id).first())

    payload = dict((item.source_payload if item else {}) or {})
    # ⚠️ 只**读**快照里已有的值；没有就写 null 并显式说明未记录。
    #    绝不在这里"按搜索命中反推"一个同款视频数出来（L-04 第一句）。
    raw_video_count = payload.get("video_count")
    selection_side = {
        "source": "selection_snapshot（冻结，只读）",
        "readonly": True,
        "snapshot_id": snapshot.id if snapshot else None,
        "captured_at": _iso(snapshot.captured_at) if snapshot else None,
        "source_record_id": item.source_record_id if item else None,
        "product_name": (payload.get("product_name")
                         or (item.product_name if item else None)),
        "status": item.selection_status if item else None,
        # 原口径：同款视频数量。**没有就 null**，不猜、不反推、不用搜索命中顶。
        "video_count": raw_video_count,
        "video_count_recorded": raw_video_count is not None,
        "content_score": payload.get("content_score"),
        "total_score": payload.get("total_score"),
        "uncertainty": payload.get("uncertainty"),
        "dimensions": {k: payload.get(k) for k in (
            "trend_score", "competition_score", "profit_score", "content_score",
            "differentiation_score", "visual_score", "reputation_score")},
        "note": ("原评分口径**未修改**；本侧只读。"
                 if raw_video_count is not None else
                 "原口径里**没有记录**同款视频数量（null）—— 本侧不反推、不补值。"),
    }

    content_side = None
    if ev:
        content_side = {
            "source": "content_evidence（本店证据，并列）",
            "evidence_id": ev["id"],
            "status": ev["status"],
            "own_publication_count": ev["own_publication_count"],
            "performance": ev["performance"],
            "shootability": ev["shootability"],
            "search_hits": ev["search_hits"],
            "revision": ev.get("revision"),
            "note": ("**另列**：本侧是「我们自己的发布观察」与「可拍性建议」，"
                     "不是评分，也不替代左侧任何字段。"),
        }

    return {
        "product_id": pid,
        "selection_side": selection_side,
        "content_side": content_side,
        "parallel_to": list(models.PARALLEL_FIELDS),
        "merges_scores": False,
        "note": ("两侧**并列**：左侧是原评分（只读），右侧是本店内容证据。"
                 "二者不合并、不相加、不互相覆盖 —— T34 / L-04 第二段。"),
    }


# ================================================================ 建议修订
def propose_revision(db: Session, evidence_id: str, *, dim: str,
                     new_score: float, proposed_by: str,
                     reason: str = "") -> dict:
    """据这份证据提出**建议修订**。返回 ``{revision, action}`` —— **都不改分**。

    三条前置（对应 T34 后半句「任何评分修订都需明确依据及店主确认」）：

    1. 证据必须存在；
    2. 证据必须已被店主 **``CONFIRMED``**（依据得是确认过的）；
    3. ``basis`` 必须非空（证据引用可核对）。

    ``action`` 是交给 P8.3 反馈包的 ``FIX_DIMENSION`` 草稿（含 ``basis``）；
    它在包里仍要过 ``validate_actions``，执行仍要店主回执。
    """
    row = (db.query(models.ContentEvidence)
           .filter(models.ContentEvidence.id == evidence_id).first())
    if row is None:
        raise EvidenceError("NOT_FOUND", f"内容证据不存在：{evidence_id}")
    who = (proposed_by or "").strip()
    if not who:
        raise EvidenceError("APPROVAL_REQUIRED", "提出修订需要 proposed_by",
                            "「谁提的」要能追溯")
    if dim not in REVISION_DIMS:
        raise EvidenceError("INVALID_FIELD", f"未知维度 {dim!r}",
                            f"允许：{', '.join(REVISION_DIMS)}")
    try:
        score = float(new_score)
    except (TypeError, ValueError):
        raise EvidenceError("INVALID_FIELD", f"new_score 非法：{new_score!r}")
    if score < 0:
        raise EvidenceError("INVALID_FIELD", "new_score 不能为负")

    try:
        basis = SF.validate_basis(row.basis, where="content_evidence.basis")
    except SF.FeedbackError as exc:
        # 统一成 ``EvidenceError``（同一套 ``code``），调用方不必分辨两个异常类。
        raise EvidenceError(exc.code, exc.message, exc.hint) from exc
    if row.status != "CONFIRMED":
        raise EvidenceError(
            "EVIDENCE_NOT_CONFIRMED",
            f"证据 {evidence_id} 还是 {row.status}，不能作为修订依据",
            "先 POST /content-evidence/{id}/confirm（店主确认），再提修订")

    revision = {
        "dim": dim,
        "new_score": score,
        "basis": basis + [{"kind": "content_evidence", "id": row.id}],
        "reason": (reason or "").strip(),
        "status": "PROPOSED",
        "proposed_by": who,
        "proposed_at": _iso(_now()),
        # 明确写清"这只是建议"——免得下游把它当已生效。
        "applied": False,
    }
    row.revision = revision
    db.commit()
    db.refresh(row)

    action = {
        "action_type": "FIX_DIMENSION",
        "product_id": row.product_id,
        "source_record_id": None,       # 由调用方按已映射源记录填（防跨商品）
        "params": {"dim": dim, "new_score": score, "basis": revision["basis"]},
        "reason": revision["reason"] or f"据本店内容证据 {row.id} 提出修订",
        "requires_owner_confirmation": True,
    }
    return {"revision": revision, "action": action,
            "evidence": row.to_dict()}
