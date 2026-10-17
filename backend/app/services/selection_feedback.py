# -*- coding: utf-8 -*-
"""选品反馈包与幂等回执（P8.3）；契约 §3 / §13 / §11；验收 **T33**。

T33 原文（矩阵，逐句都是判据）：

    「**操作：** 导出包含商品/来源记录/分析/窗口证据的反馈包，选品侧预览，
      店主确认一次，再重复导入。
      **预期：** ①通过原业务函数应用并写 review_log；②内容侧**无 SQL 写源库**；
      ③第二次返回**原 receipt**，不重复加分。④未知商品映射**不自动应用**；
      ⑤内容侧**显式导入回执**后更新显示。」

五条判据在本模块的落点：

| 判据 | 落点 |
|---|---|
| ① 通过原业务函数应用并写 review_log | **不在本模块** —— 应用发生在**选品侧**（`工程升级/p8/scripts/p8b3_selection_applier.py`），只调 `db.dao` 的四个既有函数。本模块只**生成结构化动作**（``action_type`` 白名单），不含任何 SQL |
| ② 内容侧无 SQL 写源库 | 本模块对 ``selection.db`` **一次也不打开**。源数据来自内容库自己的表（快照/发布/商品映射）；选品侧只读走 ``SelectionReader``（``mode=ro``+``query_only``） |
| ③ 第二次返回原 receipt | ``import_receipt``：行上已有回执 ⇒ **返回原回执**，不覆盖、不重复应用；``receipt_hash`` 另有唯一约束兜并发 |
| ④ 未知商品映射不自动应用 | ``source_links[].mapping_status=UNMAPPED`` 的条目**结构上不会进** ``proposed_actions``（``build_package`` 按映射过滤），并作为一条 limitation 明写 |
| ⑤ 显式导入回执后更新显示 | ``import_receipt`` 写 ``status=RECEIPT_IMPORTED`` + ``receipt_actor/at``；``GET`` 直接可见 |

契约 §13 的两句话决定了本模块的两条硬边界：

1. 「所有字段为建议证据，**不携带直接 SQL 或执行命令**。」
   ⇒ ``action_type`` 是**白名单枚举**（见 ``models.FEEDBACK_ACTION_TYPES``），
   每个取值对应选品侧一个既有业务函数。**包里没有"执行什么"的字段**，
   所以"塞一段 SQL 进去"在类型层就写不出来。``assert_no_sql`` 是第二道（防自由文本里
   夹带整条语句），不是第一道。
2. 「重复包**只显示既有回执**，不能重复加分。」
   ⇒ 导出的幂等键是 ``package_hash``（**语义指纹**，不含 id/时间）；
   导入的幂等键是 ``receipt_hash``。两者都是**数据库唯一约束**，
   不是"先查有没有再插入"。

⚠️ **本模块不做的事**（刻意）：
   * 不判断"该不该改分" —— 那是店主的判断（T34「任何评分修订都需明确依据及店主确认」）；
   * 不生成"统计显著"类结论 —— T31/§12 L-02 已封在 ``ANALYSIS_VERDICTS`` 里；
   * 不把 ``UNMAPPED`` 的源记录"顺手"映射到某个商品 —— 那就是"未知映射自动应用"。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from .. import models

#: 反馈包格式版本。与 ``models.FEEDBACK_SCHEMA_VERSION`` 同源 —— 但**不在迁移里**读它
#: （迁移是历史，见 ``p8c3f0e0d0b1`` 的注释）。
SCHEMA_VERSION = models.FEEDBACK_SCHEMA_VERSION

#: 建议动作白名单的**权威来源**在模型层（迁移里也写了一遍字面量）。
ACTION_TYPES = models.FEEDBACK_ACTION_TYPES

#: 判定"这段文本里夹带了一整条 SQL 语句"的模式。**必须带动词+对象**才命中 ——
#: 只匹配 ``update`` 这个词会把 ``"update the price"`` 这种正常理由判成 SQL。
_SQL_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"\bINSERT\s+INTO\b",
    r"\bUPDATE\s+[\w\"'`\.\[\]]+\s+SET\b",
    r"\bDELETE\s+FROM\b",
    r"\bDROP\s+(TABLE|INDEX|VIEW)\b",
    r"\bALTER\s+TABLE\b",
    r"\bTRUNCATE\s+TABLE\b",
    r"\bCREATE\s+(TABLE|INDEX|VIEW)\b",
    r"\bATTACH\s+DATABASE\b",
    r"\bPRAGMA\s+\w+\s*=",
    r"\bEXEC(UTE)?\s*\(",
))

#: 键名里出现这些**整词**，说明这份包在尝试携带"要执行的东西"。
_SQL_KEY_TOKENS = frozenset({
    "sql", "statement", "stmt", "command", "cmd", "script", "shell",
    "exec", "execute", "subprocess", "eval",
})

#: ``FIX_DIMENSION`` 的参数键。``dim``/``new_score`` 与
#: ``dao.fix_product_dimension`` 的签名一一对应；``basis`` 是**本批（P8.4/T34）新增**：
#: 「任何评分修订都需**明确依据**及店主确认」—— ``reason`` 是给人看的说明，
#: ``basis`` 是**可核对的证据引用**（``[{kind, id}]``）。二者不是一回事。
#: ⚠️ 应用器**不**把 ``basis`` 喂给 ``dao``（它只读 ``dim``/``new_score``），
#: 依据留在包里与回执里，供事后追。
_FIX_DIMENSION_KEYS = frozenset({"dim", "new_score", "basis"})
#: ``SET_STATUS`` 的参数键（与 ``dao.update_product_status`` 对应）。
_SET_STATUS_KEYS = frozenset({"status"})
#: ``RETRACT`` / ``RECOVER`` 的参数键（只要理由，理由在 action 顶层）。
_REASON_ONLY_KEYS: frozenset[str] = frozenset()

#: 各动作类型**允许**的参数键。多一个键就报错 —— 因为应用器会把它原样喂给 dao 函数，
#: 多余的键意味着"包里承诺了某个应用器不会执行的东西"（静默丢失）。
_ACTION_PARAM_KEYS: dict[str, frozenset[str]] = {
    "FIX_DIMENSION": _FIX_DIMENSION_KEYS,
    "SET_STATUS": _SET_STATUS_KEYS,
    "RETRACT": _REASON_ONLY_KEYS,
    "RECOVER": _REASON_ONLY_KEYS,
    "NO_CHANGE": _REASON_ONLY_KEYS,
}


class FeedbackError(RuntimeError):
    """带机器可读 ``code`` 的失败。API 层按 ``code`` 映射 HTTP 状态。"""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "hint": self.hint}


# ================================================================ 规范化与指纹
def canonical_json(obj: Any) -> str:
    """确定性 JSON：键排序、无多余空白、不转义非 ASCII。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


#: **package_hash 覆盖的字段** —— 也就是"这份输入的实质内容"。
#:
#: 刻意**不含** ``id`` / ``created_at`` / ``export_files`` / ``status`` / ``receipt*``：
#: 那些是"这一次导出发生了什么"，不是"这份输入是什么"。含进去的话，每次导出都是新
#: hash ⇒ 契约 §13「重复包只显示既有回执」永远不成立。
_HASHED_FIELDS = (
    "schema_version", "source_links", "product_ids", "analysis_ids",
    "metric_windows", "evidence_refs", "findings", "limitations",
    "proposed_actions", "preview",
)


def compute_package_hash(package: dict) -> str:
    """对包的**实质内容**取指纹（sha256 hex）。同输入同值。"""
    payload = {k: package.get(k) for k in _HASHED_FIELDS}
    return _sha256_text(canonical_json(payload))


def compute_receipt_hash(receipt: dict) -> str:
    """对回执取指纹。同一份回执（含 applied_actions 的每一项）同值。"""
    return _sha256_text(canonical_json(receipt))


# ================================================================ 包里不许带 SQL
def _walk(node: Any, path: str = "") -> Iterable[tuple[str, Any]]:
    yield path, node
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, (list, tuple)):
        for i, v in enumerate(node):
            yield from _walk(v, f"{path}[{i}]")


def find_sql_payload(payload: Any) -> list[str]:
    """返回**像要执行的东西**的落点列表（空表示干净）。

    两条判据（都要求"整词/整句"，不做子串匹配）：

    1. **键名**里出现 ``sql`` / ``statement`` / ``command`` / ``shell`` 之类的整词；
    2. **字符串值**里出现带动词+对象的完整 SQL 语句（``INSERT INTO`` / ``UPDATE x SET`` …）。

    ⚠️ 只做第 2 条会漏掉 ``{"sql": "..."}`` 这种"键就是意图"的写法；
    只做第 1 条会漏掉 ``{"note": "run: DELETE FROM products"}``。
    """
    hits: list[str] = []
    for path, node in _walk(payload):
        if isinstance(node, dict):
            for key in node:
                tokens = re.split(r"[^a-z0-9]+", str(key).lower())
                if _SQL_KEY_TOKENS.intersection(tokens):
                    hits.append(f"{path}.{key}: 键名像执行指令")
        if isinstance(node, str):
            for pat in _SQL_PATTERNS:
                if pat.search(node):
                    hits.append(f"{path}: 文本里含整条 SQL（{pat.pattern}）")
                    break
    return hits


def assert_no_sql(payload: Any) -> None:
    hits = find_sql_payload(payload)
    if hits:
        raise FeedbackError(
            "PACKAGE_CARRIES_EXECUTABLE",
            "反馈包里出现了执行指令：{}".format("; ".join(hits[:3])),
            "契约 §13「所有字段为建议证据，不携带直接 SQL 或执行命令」")


# ================================================================ 动作校验
def validate_basis(basis: Any, *, where: str = "basis") -> list[dict]:
    """校验**证据引用**：非空数组，每条是 ``{kind, id}`` 且两者都非空。

    这是 T34「任何评分修订都需**明确依据**」的落点。为什么不能只靠 ``reason``：

    * ``reason`` 是一句话（"样本够了"），事后**无法核对**它指的是哪次分析、哪个窗口；
    * ``basis`` 是 ``[{"kind": "analysis_run", "id": "..."}]``，能一路回到
      ``analysis_runs`` 的冻结输入与指标窗口。

    ``kind`` 不设白名单：证据种类会随阶段增长（分析运行 / 指标快照 / 本店内容证据 /
    反馈回执…），现在锁死取值域只会逼着下一个人来改判据；但 ``kind`` 与 ``id``
    **都必须非空**，"空引用"没有意义。
    """
    if not isinstance(basis, (list, tuple)) or not basis:
        raise FeedbackError(
            "INSUFFICIENT_BASIS", f"{where} 为空",
            "T34：评分修订必须给出可核对的证据引用（[{kind, id}]）；"
            "一句话的 reason 只算说明，不算依据")
    out: list[dict] = []
    for j, item in enumerate(basis):
        if not isinstance(item, dict):
            raise FeedbackError("INVALID_FIELD", f"{where}[{j}] 不是对象",
                                '每条证据引用形如 {"kind": "...", "id": "..."}')
        kind = str(item.get("kind") or "").strip()
        ident = str(item.get("id") or "").strip()
        if not kind or not ident:
            raise FeedbackError(
                "INSUFFICIENT_BASIS",
                f"{where}[{j}] 的 kind/id 有空值：kind={kind!r} id={ident!r}",
                "空的证据引用等于没有依据")
        out.append({"kind": kind, "id": ident})
    return out


def validate_actions(actions: Sequence[dict], *, mapped_products: set[str],
                     mapped_source_records: dict[str, set[str]] | None = None) -> list[dict]:
    """逐条校验建议动作，返回**规范化副本**。

    五道检查，每一道都对应一条判据：

    1. ``action_type`` 在白名单内 ⇒ 包里不可能出现"执行某段 SQL"；
    2. ``product_id`` 必须在 ``mapped_products`` 里；
    3. **``source_record_id`` 必须是这个商品已映射的源记录** ⇒ 否则可以对 A 商品发一个
       指向 B（未映射）源记录的改分动作，应用器就会去改一个"不知道是谁"的商品；
    4. ``params`` 的键必须与该动作类型允许的键**完全一致**（不多不少）⇒ 应用器不会
       静默丢掉它没实现的参数；
    5. 非 ``NO_CHANGE`` 的动作必须有非空 ``reason`` ⇒ "为什么改"不能空着；
    6. **``FIX_DIMENSION`` 必须带非空 ``basis``（证据引用）** ⇒ T34「任何评分修订都需
       **明确依据**」。``reason`` 是一句话，``basis`` 是能回去核对的 ``{kind, id}``。
    """
    out: list[dict] = []
    for i, raw in enumerate(actions or []):
        if not isinstance(raw, dict):
            raise FeedbackError("INVALID_FIELD", f"proposed_actions[{i}] 不是对象")
        atype = raw.get("action_type")
        if atype not in _ACTION_PARAM_KEYS:
            raise FeedbackError(
                "INVALID_FIELD",
                f"未知动作类型 {atype!r}",
                f"允许：{', '.join(ACTION_TYPES)}"
                "（每个取值对应选品侧一个既有业务函数；包里没有'执行什么'的自由度）")
        pid = raw.get("product_id")
        if not pid or pid not in mapped_products:
            raise FeedbackError(
                "UNMAPPED_PRODUCT",
                f"动作指向的商品 {pid!r} 不在**已映射**的商品里",
                "T33「未知商品映射不自动应用」：先显式建立源记录↔商品映射，再提动作")
        params = raw.get("params") or {}
        if not isinstance(params, dict):
            raise FeedbackError("INVALID_FIELD", f"proposed_actions[{i}].params 不是对象")
        allowed = _ACTION_PARAM_KEYS[atype]
        extra = set(params) - allowed
        missing = allowed - set(params)
        if extra or missing:
            raise FeedbackError(
                "INVALID_FIELD",
                f"{atype} 的参数键不匹配：多 {sorted(extra)}，少 {sorted(missing)}",
                f"该类型只允许 {sorted(allowed)}（与选品侧业务函数签名一一对应）")
        reason = (raw.get("reason") or "").strip()
        if atype != "NO_CHANGE" and not reason:
            raise FeedbackError(
                "INVALID_FIELD", f"{atype} 缺 reason",
                "T34「任何评分修订都需明确依据及店主确认」—— 依据不能空着")
        if atype == "FIX_DIMENSION":
            validate_basis(params.get("basis"), where=f"proposed_actions[{i}].params.basis")
        srid = raw.get("source_record_id")
        if atype != "NO_CHANGE":
            if not srid:
                # 选品侧的业务函数吃的是**选品库的商品 id**（= 源记录 id），
                # 不是内容侧的 ``content_products.id``。包里不写这一项，应用器就只能
                # 靠"猜一个同名商品"去落地 —— 那就是"未知映射自动应用"。
                raise FeedbackError(
                    "INVALID_FIELD", f"{atype} 缺 source_record_id",
                    "应用器要用它调选品侧业务函数（选品库 products.id）")
            allowed_srids = (mapped_source_records or {}).get(str(pid))
            if allowed_srids is not None and srid not in allowed_srids:
                raise FeedbackError(
                    "UNMAPPED_PRODUCT",
                    f"源记录 {srid!r} 并未映射到商品 {pid!r}",
                    "只允许对**该商品已映射的源记录**发动作 —— "
                    "否则会把分加到另一个商品上")
        out.append({
            "action_type": atype,
            "product_id": pid,
            "source_record_id": srid,
            "params": dict(params),
            "reason": reason,
            #: 应用器必须**逐条**回报这条的结果（applied/skipped/failed），不能只回一个总数。
            "requires_owner_confirmation": True,
        })
    return out


# ================================================================ 组装包
def _product_names(db: Session, product_ids: Sequence[str]) -> dict[str, str]:
    if not product_ids:
        return {}
    rows = (db.query(models.ContentProduct)
            .filter(models.ContentProduct.id.in_(list(product_ids))).all())
    return {p.id: p.name for p in rows}


def _mapping_index(db: Session, product_ids: Sequence[str]) -> dict[str, dict]:
    """``content_product_id`` → 该商品已映射的源记录（``source_record_id`` 集合）。"""
    if not product_ids:
        return {}
    rows = (db.query(models.SourceProductLink)
            .filter(models.SourceProductLink.content_product_id.in_(list(product_ids)))
            .all())
    idx: dict[str, dict] = {}
    for link in rows:
        idx.setdefault(link.content_product_id, {
            "source_system": link.source_system,
            "source_record_ids": set(),
            "batch_ids": set(),
        })
        idx[link.content_product_id]["source_record_ids"].add(link.source_record_id)
        if link.batch_id:
            idx[link.content_product_id]["batch_ids"].add(link.batch_id)
    return idx


def _variants_and_facts(db: Session, product_ids: Sequence[str]) -> dict[str, dict]:
    """可拍性素材：到货状态 + 最新事实版本里的键（**不臆造值**）。"""
    if not product_ids:
        return {}
    variants = (db.query(models.ProductVariant)
                .filter(models.ProductVariant.product_id.in_(list(product_ids))).all())
    out: dict[str, dict] = {}
    for v in variants:
        slot = out.setdefault(v.product_id, {"arrival_states": [], "fact_keys": [],
                                             "approved_fact_versions": []})
        slot["arrival_states"].append(v.arrival_state)
        fact = (db.query(models.ProductFactVersion)
                .filter(models.ProductFactVersion.variant_id == v.id)
                .order_by(models.ProductFactVersion.version.desc()).first())
        if fact is not None:
            slot["fact_keys"] = sorted(set(slot["fact_keys"]) | set((fact.facts or {}).keys()))
            slot["approved_fact_versions"].append(
                {"variant_id": v.id, "version": fact.version,
                 "approved": fact.approved_at is not None})
    return out


def _attempts_by_product(db: Session, product_ids: Sequence[str]) -> dict[str, int]:
    """**做了几次尝试** = 该商品已发布几条（``publications`` 按 ``product_mapping`` 归到商品）。

    只数**已关联到该商品**的发布 —— 数"所有发布"会把别家的成功算到它头上。
    """
    if not product_ids:
        return {}
    links = (db.query(models.SourceProductLink)
             .filter(models.SourceProductLink.content_product_id.in_(list(product_ids)))
             .all())
    by_product: dict[str, set[str]] = {}
    for link in links:
        by_product.setdefault(link.content_product_id, set()).add(link.source_record_id)
    mapping: dict[str, set[str]] = {}
    for pid, srids in by_product.items():
        mapping[pid] = srids

    counts = {pid: 0 for pid in product_ids}
    if not mapping:
        return counts
    pubs = db.query(models.Publication).all()
    for pub in pubs:
        pm = pub.product_mapping or {}
        srid = pm.get("source_record_id") if isinstance(pm, dict) else None
        for pid, srids in mapping.items():
            if srid and srid in srids:
                counts[pid] = counts.get(pid, 0) + 1
    return counts


def build_package(db: Session, *, analysis_ids: Sequence[str],
                  product_ids: Sequence[str] | None = None,
                  actions: Sequence[dict] | None = None,
                  created_by: str | None = None,
                  limitation_notes: Sequence[str] | None = None) -> dict:
    """组装反馈包（**不落库、不落盘**）。``export_package`` 才写。

    包的结构严格按契约 §13 第一段的十一项 + 第二段的预览摘要。
    """
    aids = [a for a in dict.fromkeys(analysis_ids or []) if a]
    if not aids:
        raise FeedbackError("INVALID_FIELD", "analysis_ids 为空",
                            "反馈包必须能追溯到具体分析运行（T33「包含…分析…证据」）")
    runs = (db.query(models.AnalysisRun)
            .filter(models.AnalysisRun.id.in_(aids)).all())
    by_id = {r.id: r for r in runs}
    missing = [a for a in aids if a not in by_id]
    if missing:
        raise FeedbackError("NOT_FOUND", f"分析运行不存在：{', '.join(missing[:5])}",
                            "先跑 POST /api/v1/analyses")
    ordered_runs = [by_id[a] for a in aids]

    pids = [p for p in dict.fromkeys(product_ids or []) if p]
    names = _product_names(db, pids)
    unknown_products = [p for p in pids if p not in names]
    if unknown_products:
        raise FeedbackError("NOT_FOUND",
                            f"内容商品不存在：{', '.join(unknown_products[:5])}",
                            "先 POST /api/v1/products 建内容商品")
    mapping = _mapping_index(db, pids)

    # ---------------------------------------------------------- metric_windows
    metric_windows: list[dict] = []
    source_links: list[dict] = []
    unmapped: list[str] = []
    publications: set[str] = set()
    snapshots: set[str] = set()
    for run in ordered_runs:
        for row in (run.dataset or []):
            pub_id = row.get("publication_id")
            if pub_id:
                publications.add(pub_id)
            if row.get("snapshot_id"):
                snapshots.add(row["snapshot_id"])
            metric_windows.append({
                "analysis_run_id": run.id,
                "publication_id": pub_id,
                "platform_video_id": row.get("platform_video_id"),
                "window": (run.window or {}).get("name"),
                "source_cutoff_at": row.get("source_cutoff_at"),
                "aggregation": row.get("aggregation"),
                "traffic_type": row.get("traffic_type"),
                "source": row.get("source"),
                "revision": row.get("revision"),
                "metric_snapshot_id": row.get("snapshot_id"),
                # 指标值**逐项照抄**（含 None）。不把 None 写成 0 —— 那会把
                # "没采到"说成"是 0"（T29 的「0 与 null 分开」同一个道理）。
                **{c: row.get(c) for c in models.SNAPSHOT_METRIC_COLUMNS},
            })
            pm = row.get("product_mapping") or {}
            srid = pm.get("source_record_id") if isinstance(pm, dict) else None
            matched = None
            for pid, slot in mapping.items():
                if srid and srid in slot["source_record_ids"]:
                    matched = pid
                    break
            status = "MAPPED" if matched else "UNMAPPED"
            entry = {
                "source_system": (mapping.get(matched, {}) or {}).get("source_system"),
                "source_record_id": srid,
                "content_product_id": matched,
                "mapping_status": status,
                "publication_id": pub_id,
                "product_mapping": pm or None,
            }
            source_links.append(entry)
            if status == "UNMAPPED":
                unmapped.append(srid or f"(无 source_record_id) publication={pub_id}")

    # 去重（同一 source_record 可能出现在多个运行里）
    dedup_links: dict[tuple, dict] = {}
    for e in source_links:
        key = (e.get("source_system"), e.get("source_record_id"),
               e.get("content_product_id"), e.get("mapping_status"))
        dedup_links.setdefault(key, e)
    source_links = list(dedup_links.values())

    mapped_products = {e["content_product_id"] for e in source_links
                       if e["mapping_status"] == "MAPPED" and e["content_product_id"]}
    # 再并上"显式给了商品 id、且该商品确有已映射源记录"的那些 —— 它们这次可能没有
    # 可比样本（n=0），但"建议继续观察"恰恰是这一刻最该给的建议。``NO_CHANGE``
    # 零写入，不受"未知映射不得动作"的限制；**改动型动作**另由 ``mapped_srids`` 逐条卡住。
    mapped_products |= {pid for pid in pids
                        if (mapping.get(pid, {}) or {}).get("source_record_ids")}

    # ---------------------------------------------------------------- findings
    findings: list[dict] = []
    limitations: list[str] = []
    for run in ordered_runs:
        stats = run.stats or {}
        groups = stats.get("groups") or []
        idx = stats.get("primary_group_index")
        primary = groups[idx] if groups and idx is not None and idx < len(groups) else {}
        findings.append({
            "analysis_run_id": run.id,
            "window": (run.window or {}).get("name"),
            "verdict": run.verdict,
            "n": primary.get("n"),
            "primary_group": primary.get("key") or primary.get("group"),
            "high_engagement_label": stats.get("high_engagement_label"),
            # 模型解释**只作为引用**，不改判 verdict（T31「程序算数、模型只解释」）。
            "explanation_status": run.model_status,
            "explanation": ((run.model_output or {}).get("conclusion")
                            if isinstance(run.model_output, dict) else None),
        })
        if run.verdict == "NOT_EVALUATED":
            limitations.append(
                f"{run.id}：样本不足以判断（verdict=NOT_EVALUATED）——"
                "不构成「该商品不行」的结论")
        elif run.verdict == "OBSERVATION":
            limitations.append(
                f"{run.id}：仅观察（n={primary.get('n')}）—— 可提假设，不可称统计显著")
        if run.model_status not in ("OK", "SKIPPED"):
            limitations.append(
                f"{run.id}：模型解释未产出（model_status={run.model_status}）——"
                "不影响程序统计，但缺少可读解释")
        for ex in (run.exclusions or []):
            limitations.append(
                "剔除：" + str(ex.get("reason")) + "（"
                + str(ex.get("publication_id") or ex.get("snapshot_id")) + "）")
        if not (run.stats or {}).get("groups"):
            limitations.append(f"{run.id}：没有可比分组 —— 不可比样本不混算")

    if unmapped:
        limitations.append(
            "未知商品映射（不自动应用）：" + "、".join(sorted(set(unmapped))[:5]))

    # ------------------------------------------------------- shootability/cost
    facts = _variants_and_facts(db, pids)
    attempts = _attempts_by_product(db, pids)
    shoot_note = None
    if not facts:
        shoot_note = "内容侧还没有该商品的规格/事实记录"
        limitations.append("可拍性：无规格或事实记录，记为未知（不记 0）")
    if not any(slot.get("fact_keys") for slot in facts.values()):
        shoot_note = shoot_note or "事实版本里没有可拍性字段"
    limitations.append("拍摄成本：内容侧**没有成本字段**，记为 null（不臆造）")
    for note in (limitation_notes or []):
        limitations.append(str(note))

    # ------------------------------------------------------- proposed_actions
    #: ``content_product_id`` → 它**已映射**的源记录集合。动作里的 ``source_record_id``
    #: 必须落在这个集合里 —— 否则可以对 A 商品发一个指向 B 源记录的动作。
    mapped_srids = {pid: set(slot["source_record_ids"])
                    for pid, slot in mapping.items() if pid in mapped_products}
    if actions is None:
        # 契约 §14：「首次真实小闭环允许产生'补拍/核对/继续观察'反馈，
        # **无须强行改分或激活策略**；若决定不改变经营参数，也记录原因。」
        # ⇒ 缺省建议是"不改"，而不是"编一个改分动作"。
        verdicts = {f["verdict"] for f in findings}
        reason = ("继续观察：样本不足以判断" if verdicts and verdicts <= {"NOT_EVALUATED"}
                  else "维持现有经营参数：受控尝试结果不足以支撑修订")
        norm_actions = validate_actions(
            [{"action_type": "NO_CHANGE", "product_id": pid,
              "params": {}, "reason": reason} for pid in sorted(mapped_products)],
            mapped_products=mapped_products, mapped_source_records=mapped_srids)
    else:
        norm_actions = validate_actions(actions, mapped_products=mapped_products,
                                       mapped_source_records=mapped_srids)

    # ---------------------------------------------------------------- preview
    # 契约 §13 第二段的**六个问句**，逐项一个键 —— 不多不少。
    preview = {
        "products": [
            {"content_product_id": pid, "name": names.get(pid),
             "mapped_source_records": sorted(
                 mapping.get(pid, {}).get("source_record_ids") or []),
             "variant_count": len(facts.get(pid, {}).get("arrival_states") or []),
             "attempts": attempts.get(pid, 0)}
            for pid in sorted(pids)
        ],
        "videos_windows": sorted(
            {f"{w['platform_video_id'] or w['publication_id']}@{w['window']}"
             for w in metric_windows}),
        "attempts": attempts,
        "shootability_and_cost": {
            "arrival_states": sorted({s for slot in facts.values()
                                      for s in slot.get("arrival_states") or []}),
            "fact_keys": sorted({k for slot in facts.values()
                                 for k in slot.get("fact_keys") or []}),
            "shootability": "UNKNOWN" if not facts else "RECORDED",
            "cost": None,          # 契约要求的"成本"没有数据源 ⇒ null，不记 0
            "note": shoot_note,
        },
        "attribution": {
            "traffic_types": sorted({w["traffic_type"] for w in metric_windows
                                     if w.get("traffic_type")}),
            "click_evidence_available": any(
                w.get("product_clicks") is not None for w in metric_windows),
            "conversion_evidence_available": any(
                w.get("orders") is not None or w.get("gmv_fen") is not None
                for w in metric_windows),
            # 「点击/成交证据是否可归属」—— 口径由 T27/T28 决定：必须是**同一条发布**的
            # 窗口内快照。所以这里直接引用 analysis_run 的 cohort 规则与剔除原因。
            "attributable": all(
                (w.get("publication_id") and w.get("source_cutoff_at"))
                for w in metric_windows) if metric_windows else False,
            "note": "可归属 = 每条指标都能指到具体发布与窗口（同一条 publication 的窗口内快照）",
        },
        "suggested_changes": [
            {"action_type": a["action_type"], "product_id": a["product_id"],
             "reason": a["reason"], "params": dict(a["params"])}
            for a in norm_actions
        ],
    }

    package = {
        "schema_version": SCHEMA_VERSION,
        "source_links": source_links,
        "product_ids": sorted(pids),
        "analysis_ids": aids,
        "metric_windows": metric_windows,
        "evidence_refs": {
            "analysis_runs": aids,
            "metric_snapshots": sorted(snapshots),
            "publications": sorted(publications),
        },
        "findings": findings,
        "limitations": limitations,
        "proposed_actions": norm_actions,
        "preview": preview,
    }
    # 最后一道：包**不得携带执行指令**（契约 §13 第一段末句）。
    assert_no_sql(package)
    return package


# ================================================================ 落盘（JSON + MD）
def _markdown(package: dict, feedback_id: str, created_at: str) -> str:
    """人读版：选品侧店主直接看的那一份（契约 §13 第二段的六个问句）。"""
    pv = package.get("preview") or {}
    lines = [f"# 选品反馈包 {feedback_id}", "",
             f"- 生成时间：{created_at}",
             f"- 格式版本：{package.get('schema_version')}",
             f"- 分析运行：{', '.join(package.get('analysis_ids') or [])}", ""]
    lines += ["## 哪个商品", ""]
    for p in pv.get("products") or []:
        lines.append(f"- **{p.get('name')}**（`{p.get('content_product_id')}`）"
                     f"，规格 {p.get('variant_count')} 个，已发布 {p.get('attempts')} 次")
    lines += ["", "## 哪些视频 / 窗口", ""]
    for w in pv.get("videos_windows") or []:
        lines.append(f"- {w}")
    lines += ["", "## 做了几次尝试", ""]
    for pid, n in (pv.get("attempts") or {}).items():
        lines.append(f"- `{pid}`：{n} 次")
    sc = pv.get("shootability_and_cost") or {}
    lines += ["", "## 可拍性与成本", "",
              f"- 到货状态：{', '.join(sc.get('arrival_states') or []) or '未知'}",
              f"- 事实字段：{', '.join(sc.get('fact_keys') or []) or '无'}",
              f"- 拍摄成本：{'未记录（null）' if sc.get('cost') is None else sc.get('cost')}"]
    at = pv.get("attribution") or {}
    lines += ["", "## 点击/成交证据是否可归属", "",
              f"- 流量类型：{', '.join(at.get('traffic_types') or []) or '未知'}",
              f"- 有点击证据：{'是' if at.get('click_evidence_available') else '否'}",
              f"- 有成交证据：{'是' if at.get('conversion_evidence_available') else '否'}",
              f"- 可归属：{'是' if at.get('attributable') else '否'}",
              f"- 口径：{at.get('note')}"]
    lines += ["", "## 建议改什么", ""]
    for a in pv.get("suggested_changes") or []:
        params = json.dumps(a.get("params") or {}, ensure_ascii=False)
        lines.append(f"- `{a.get('action_type')}` → `{a.get('product_id')}` {params}"
                     f" —— {a.get('reason') or '（无理由）'}")
    lines += ["", "## 限制（**这些不是结论**）", ""]
    for lim in package.get("limitations") or []:
        lines.append(f"- {lim}")
    lines += ["", "## 结论（逐条可对账到分析运行）", ""]
    for f in package.get("findings") or []:
        lines.append(f"- `{f.get('analysis_run_id')}` 窗口 {f.get('window')}："
                     f"**{f.get('verdict')}**（n={f.get('n')}）"
                     + (f" — {f.get('explanation')}" if f.get("explanation") else ""))
    lines += ["", "---", "",
              "本包只含建议证据，**不含任何 SQL 或执行命令**。",
              "应用时须由店主在选品侧确认，并通过选品侧既有业务函数写入"
              "（内容侧不写选品库）。", ""]
    return "\n".join(lines)


def _write_files(package: dict, *, feedback_id: str, created_at: str,
                 out_dir: Path) -> list[dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    full = {"feedback_id": feedback_id, "created_at": created_at, **package}
    json_text = json.dumps(full, ensure_ascii=False, indent=2, sort_keys=True)
    md_text = _markdown(package, feedback_id, created_at)
    files: list[dict] = []
    for fmt, name, text in (("json", f"{feedback_id}.json", json_text),
                            ("markdown", f"{feedback_id}.md", md_text)):
        path = out_dir / name
        # ⚠️ 必须 ``write_bytes``：Windows 上 ``write_text`` 会把 ``\n`` 写成 ``\r\n``，
        # 记录下来的 sha256/bytes 与实际文件对不上（P8.3 首轮实测差 15 字节）。
        raw = text.encode("utf-8")
        path.write_bytes(raw)
        files.append({"format": fmt, "path": str(path),
                      "sha256": _sha256_text(text),
                      "bytes": len(raw)})
    return files


# ================================================================ 导出（幂等）
def export_package(db: Session, *, analysis_ids: Sequence[str],
                   product_ids: Sequence[str] | None = None,
                   actions: Sequence[dict] | None = None,
                   created_by: str | None = None,
                   limitation_notes: Sequence[str] | None = None,
                   out_dir: Path | str | None = None,
                   write_files: bool = True) -> dict:
    """导出反馈包。**同输入重复导出返回原包**（契约 §13「重复包只显示既有回执」）。

    返回 ``{"feedback": <row dict>, "deduplicated": bool, "markdown": str}``。
    """
    package = build_package(db, analysis_ids=analysis_ids, product_ids=product_ids,
                            actions=actions, created_by=created_by,
                            limitation_notes=limitation_notes)
    phash = compute_package_hash(package)
    existing = (db.query(models.SelectionFeedback)
                .filter(models.SelectionFeedback.package_hash == phash).first())
    if existing is not None:
        return {"feedback": existing.to_dict(), "deduplicated": True,
                "markdown": _markdown(package, existing.id,
                                      _iso(existing.created_at) or "")}

    feedback_id = str(uuid.uuid4())
    now = _now()
    created_at = _iso(now) or ""
    files: list[dict] = []
    if write_files and out_dir:
        files = _write_files(package, feedback_id=feedback_id,
                             created_at=created_at, out_dir=Path(out_dir))

    row = models.SelectionFeedback(
        id=feedback_id,
        schema_version=SCHEMA_VERSION,
        package_hash=phash,
        source_links=package["source_links"],
        product_ids=package["product_ids"],
        analysis_ids=package["analysis_ids"],
        metric_windows=package["metric_windows"],
        evidence_refs=package["evidence_refs"],
        findings=package["findings"],
        limitations=package["limitations"],
        proposed_actions=package["proposed_actions"],
        preview=package["preview"],
        export_files=files,
        status="EXPORTED",
        created_by=created_by,
        created_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"feedback": row.to_dict(), "deduplicated": False,
            "markdown": _markdown(package, feedback_id, created_at)}


# ================================================================ 回执（幂等）
_RECEIPT_REQUIRED = ("feedback_id", "applied_actions", "actor", "time")


def validate_receipt(receipt: dict, *, feedback_id: str) -> dict:
    """校验回执四要素（契约 §13：「receipt 含 feedback_id、applied_actions、actor、time」）。

    ⚠️ ``applied_actions`` **允许是空列表**（店主决定不改），但**不允许缺这个键** ——
    缺键和"没应用"是两件事：前者说明应用器没跑完，后者是店主的决定。
    """
    if not isinstance(receipt, dict):
        raise FeedbackError("INVALID_FIELD", "receipt 不是对象")
    missing = [k for k in _RECEIPT_REQUIRED if k not in receipt]
    if missing:
        raise FeedbackError("INVALID_FIELD", f"回执缺字段：{', '.join(missing)}",
                            f"契约 §13 要求回执含 {', '.join(_RECEIPT_REQUIRED)}")
    if receipt["feedback_id"] != feedback_id:
        raise FeedbackError(
            "RECEIPT_MISMATCH",
            f"回执里的 feedback_id={receipt['feedback_id']!r} 与路径 {feedback_id!r} 不一致",
            "回执必须回给**它自己那一份包**；拿 A 包的回执导入 B 包就是错误的分账")
    if not str(receipt.get("actor") or "").strip():
        raise FeedbackError("INVALID_FIELD", "回执缺 actor（谁确认的）",
                            "T32/T33 都要求操作者可追溯；空串不是'匿名'，是'没记'")
    if not str(receipt.get("time") or "").strip():
        raise FeedbackError("INVALID_FIELD", "回执缺 time（什么时候确认的）")
    actions = receipt["applied_actions"]
    if not isinstance(actions, list):
        raise FeedbackError("INVALID_FIELD", "applied_actions 必须是列表",
                            "空列表表示'店主决定不改'，与'没跑应用器'不是一回事")
    for i, act in enumerate(actions):
        if not isinstance(act, dict):
            raise FeedbackError("INVALID_FIELD", f"applied_actions[{i}] 不是对象")
        if act.get("action_type") and act["action_type"] not in ACTION_TYPES:
            raise FeedbackError("INVALID_FIELD",
                                f"applied_actions[{i}] 的动作类型 {act['action_type']!r} 未知")
        #: ``outcome`` 必须是三态之一（铁律 18）—— 不许用"没有字段"表示成功。
        outcome = act.get("outcome")
        if outcome not in ("APPLIED", "SKIPPED", "FAILED"):
            raise FeedbackError(
                "INVALID_FIELD", f"applied_actions[{i}].outcome={outcome!r}",
                "只允许 APPLIED / SKIPPED / FAILED（三态，不许用缺字段表示成功）")
    assert_no_sql(receipt)
    return receipt


def import_receipt(db: Session, *, feedback_id: str, receipt: dict,
                   actor: str | None = None) -> dict:
    """导入回执。**第二次返回原回执，不重复应用**（T33 第三条判据）。

    三条分支，顺序有讲究：

    1. 行上**已经有回执** ⇒ 原样返回（``idempotent=True``）。**不覆盖** ——
       覆盖会抹掉"第一次店主确认了什么"这段历史；
    2. 该 ``receipt_hash`` 已被**另一行**占用 ⇒ ``RECEIPT_MISMATCH``。
       这是一份回执被导给了两份包，账会分错；
    3. 否则写入并置 ``status=RECEIPT_IMPORTED``。

    ⚠️ 第 1 条**不看新回执内容是否相同**：契约说"重复包只显示既有回执"，
    所以即便送来一份内容不同的回执，第一次的那份仍然是权威记录；差异体现在
    返回的 ``conflicting=True`` 上，由人处理（不静默覆盖、也不静默忽略）。
    """
    row = db.get(models.SelectionFeedback, feedback_id)
    if row is None:
        raise FeedbackError("NOT_FOUND", f"反馈包不存在：{feedback_id}")

    validate_receipt(receipt, feedback_id=feedback_id)
    rhash = compute_receipt_hash(receipt)

    if row.receipt is not None:
        return {"feedback": row.to_dict(), "idempotent": True,
                "conflicting": compute_receipt_hash(row.receipt) != rhash}

    other = (db.query(models.SelectionFeedback)
             .filter(models.SelectionFeedback.receipt_hash == rhash,
                     models.SelectionFeedback.id != feedback_id).first())
    if other is not None:
        raise FeedbackError(
            "RECEIPT_MISMATCH",
            f"这份回执已经被反馈包 {other.id} 用过",
            "一份回执只能对应一份包；请核对是不是把回执导错了包")

    row.receipt = receipt
    row.receipt_hash = rhash
    row.receipt_actor = str(receipt["actor"]).strip()
    row.receipt_at = _parse_time(receipt["time"])
    row.status = "RECEIPT_IMPORTED"
    db.commit()
    db.refresh(row)
    return {"feedback": row.to_dict(), "idempotent": False, "conflicting": False}


def _parse_time(value: Any) -> datetime:
    """回执时间：ISO 字符串 ⇒ datetime；解析不了就**报错**，不猜成"现在"。"""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception as exc:  # noqa: BLE001
        raise FeedbackError("INVALID_FIELD", f"回执 time 不是可解析的时间：{value!r}",
                            "用 ISO 8601（如 2026-10-17T12:00:00）") from exc


# ================================================================ 查询
def get_feedback(db: Session, feedback_id: str) -> dict:
    row = db.get(models.SelectionFeedback, feedback_id)
    if row is None:
        raise FeedbackError("NOT_FOUND", f"反馈包不存在：{feedback_id}")
    return row.to_dict()


def list_feedbacks(db: Session, *, limit: int = 50, status: str | None = None) -> list[dict]:
    q = db.query(models.SelectionFeedback)
    if status:
        q = q.filter(models.SelectionFeedback.status == status)
    rows = q.order_by(models.SelectionFeedback.created_at.desc()).limit(limit).all()
    return [r.to_dict() for r in rows]


def feedback_audit(db: Session, feedback_id: str) -> dict:
    """对账视图：这份包**收到了什么**、**应用器回报了什么**、**有没有自相矛盾**。

    存在的理由：T33 说"第二次返回原 receipt，**不重复加分**"。只看 ``status`` 看不出
    "有没有加两次"；这里把 ``applied_actions`` 按动作聚合，重复的应用会在这里显形
    （同一 ``(action_type, product_id)`` 出现两次）。
    """
    fb = get_feedback(db, feedback_id)
    receipt = fb.get("receipt") or {}
    seen: dict[tuple, int] = {}
    for act in receipt.get("applied_actions") or []:
        key = (act.get("action_type"), act.get("product_id") or act.get("target"))
        seen[key] = seen.get(key, 0) + 1
    duplicates = [f"{k[0]}@{k[1]} x{v}" for k, v in seen.items() if v > 1]
    return {
        "feedback_id": feedback_id,
        "status": fb["status"],
        "has_receipt": bool(fb.get("receipt")),
        "receipt_actor": fb.get("receipt_actor"),
        "receipt_at": fb.get("receipt_at"),
        "applied": sum(1 for a in receipt.get("applied_actions") or []
                       if a.get("outcome") == "APPLIED"),
        "skipped": sum(1 for a in receipt.get("applied_actions") or []
                       if a.get("outcome") == "SKIPPED"),
        "failed": sum(1 for a in receipt.get("applied_actions") or []
                      if a.get("outcome") == "FAILED"),
        "duplicate_applications": duplicates,
        "consistent": not duplicates,
    }
