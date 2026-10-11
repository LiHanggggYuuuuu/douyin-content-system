"""指标快照、窗口选择与导入幂等 —— 契约 §3/§8/§9/§11；验收 **T27**、**T28**。

T27 原文：

    **准备：** 发布 A 的 24h 为播放 1000/赞 50、72h 为 2000/80；发布 B 的 24h 为 500/20，口径相同。
    **操作：** 查看 24h 分组，重复导入所有数据。
    **预期：** n=2，播放=1500、赞=70，点赞率=70/1500≈4.6667%；不是 n=3，也不是取
    两条点赞率的简单平均。重复导入不改变结果。

T28 原文：

    **准备：** 一次发布后 23h、25h、29h、31h 的快照，一周后才导入。
    **预期：** 24h 窗口选择 25h，23h 不在目标后，31h 超过 6h 容差；仅有 23h/31h
    时缺窗口，不插值。72h 容差 12h，7d 容差 24h，同样选目标后最早快照；导入时间无影响。

本模块的四条线
--------------

1. **窗口选择**（§8 末段）—— ``select_window_snapshot``：``T = published_at + 偏移``，
   候选 ``source_cutoff_at ∈ [T, T+容差]``，取**最早**；同刻多来源按权威优先级、再按
   ``revision`` 取最新有效修订；未配置优先级且**数值冲突** ⇒ ``AMBIGUOUS``（待核对），
   不自动选一条。
2. **去重聚合**（T27）—— ``aggregate_window``：**按 publication 去重**（每条只取该窗口
   一条快照），``n = 有有效快照的 publication 条数``，``加权赞播比 = Σlikes / Σplays``
   （**不是** ``Σ(like/play)/n`` 的简单平均）。
3. **批级幂等**（§9 第 3 段）—— ``get_or_create_batch``：同 ``(file_hash, mapping_version)``
   重复提交**返回原批**。
4. **行级幂等 / 修订**（§9 第 3 段 / §8 末段）—— ``decide_snapshot_action``：同业务键
   值相同 ⇒ ``SKIP``；值不同 ⇒ ``REVISE``（新 ``revision``，旧头 ``superseded_by`` 指向它）。

⚠️ 三条"不做"（本批边界，见 DC-03 §8）
---------------------------------------

* **不改旧 ``metrics`` 表、不改归因链路**（``services/attribution.py`` 继续读旧表）；
* **不插值**：某窗口无候选 ⇒ 记缺失（``MISSING``），**不**用相邻窗口的数值顶替；
* **不为阻塞编数据**：缺 ``source_cutoff_at`` 的数据**不得进入**窗口比较（§8 第 1 段）。
"""
from __future__ import annotations

import csv
import hashlib
import io
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from ..models import (
    SNAPSHOT_COUNT_COLUMNS, SNAPSHOT_METRIC_COLUMNS, SNAPSHOT_MONEY_COLUMNS,
    SNAPSHOT_RATE_COLUMNS, SNAPSHOT_SCOPES, MetricImportBatch, MetricSnapshot,
    Publication,
)

# ---------------------------------------------------------------- 错误码
#: 入参缺失/非法。
INVALID_FIELD = "INVALID_FIELD"
#: 缺 ``source_cutoff_at``（§8：缺截止时间的数据不得进入标准窗口比较）。
MISSING_CUTOFF = "MISSING_CUTOFF"
#: 一行里没有任何有效指标（§9「至少有一个有效指标」）。
NO_VALID_METRIC = "NO_VALID_METRIC"
#: 负数计数（§9「负数计数和 >1 比率拒绝」）。
NEGATIVE_VALUE = "NEGATIVE_VALUE"
#: 比率 >1（同上）。
RATE_OUT_OF_RANGE = "RATE_OUT_OF_RANGE"
#: 匹配不到 publication，或匹配到多条（§9「任何行匹配不明不自动写入」）。
UNMATCHED_PUBLICATION = "UNMATCHED_PUBLICATION"
AMBIGUOUS_PUBLICATION = "AMBIGUOUS_PUBLICATION"
#: 导入批不存在 / 状态不允许提交。
BATCH_NOT_FOUND = "BATCH_NOT_FOUND"
BATCH_ALREADY_COMMITTED = "BATCH_ALREADY_COMMITTED"
#: 提交时 ``selected_rows`` 里有批内不存在的行号。
ROW_NOT_IN_BATCH = "ROW_NOT_IN_BATCH"
#: T30：文件里有错误行（或只提交一部分）却没带 ``confirmed`` ⇒ 拒绝，**不写部分正确行**。
UNCONFIRMED_PARTIAL = "UNCONFIRMED_PARTIAL"
#: §9「值不同 → **待确认修订**」：存在会覆盖既有值的行而用户没确认 ⇒ 拒绝。
UNCONFIRMED_REVISION = "UNCONFIRMED_REVISION"
#: 非 ``publication`` 范围的行却带了 ``publication_id``（§8：product/account/store 范围无发布）。
SCOPE_PUBLICATION_MISMATCH = "SCOPE_PUBLICATION_MISMATCH"

# ---------------------------------------------------------------- 窗口口径（§8 + T28）
#: 窗口名 → (目标偏移, 容差)。容差与窗口一一对应：24h→6h、72h→12h、7d→24h（T28 逐字）。
WINDOW_SPECS: dict[str, tuple[timedelta, timedelta]] = {
    "24h": (timedelta(hours=24), timedelta(hours=6)),
    "72h": (timedelta(hours=72), timedelta(hours=12)),
    "7d": (timedelta(days=7), timedelta(hours=24)),
}

#: 窗口选择三态（§8）。``SELECTED`` 选中；``MISSING`` 无候选（不插值）；
#: ``AMBIGUOUS`` 同刻多来源且未配置优先级、数值冲突 ⇒ 待核对。
SELECTED = "SELECTED"
MISSING = "MISSING"
AMBIGUOUS = "AMBIGUOUS"

#: 行级幂等的三种动作。
INSERT = "INSERT"
SKIP = "SKIP"
REVISE = "REVISE"

#: 契约 §9 统一导入模板列（逐字）。
TEMPLATE_COLUMNS: tuple[str, ...] = (
    "publication_id", "platform_video_id", "account_id", "source_cutoff_at",
    "aggregation", "traffic_type", "plays", "likes", "comments", "shares",
    "favorites", "completion_rate", "product_impressions", "product_clicks",
    "paid_orders", "paid_revenue_fen", "refund_revenue_fen", "ad_spend_fen",
)
#: 可选列（不在契约模板里，但允许出现）：来源标识 / 口径版本 / 平台 / 区间端点 / 原始键 /
#: **范围**（§8 ``scope``，T29 的"店铺日订单"要靠它才能进来而不是被摊成视频订单）。
OPTIONAL_COLUMNS: tuple[str, ...] = (
    "source", "definition_version", "platform", "period_start", "period_end",
    "source_record_key", "observed_at", "scope", "scope_owner",
)
#: 契约 §8 `scope` 四值（与 `models.SNAPSHOT_SCOPES` 同源）。
JUST_PUBLICATION = "publication"
#: 行级判定结果的别名：预览时把"这行提交会怎样"标出来（T30「预览逐行指出问题」）。
WILL_INSERT = INSERT
WILL_SKIP = SKIP
WILL_REVISE = REVISE
#: T30：「未配置来源优先级的冲突等待处理」—— 同刻同业务键但**来源不同且数值不同**。
SOURCE_CONFLICT = "SOURCE_CONFLICT"
#: ``source`` 未给时的默认来源标识。
DEFAULT_SOURCE = "platform_csv"
#: 批状态。
BATCH_PREVIEW = "PREVIEW"
BATCH_COMMITTED = "COMMITTED"
BATCH_PARTIAL = "PARTIAL"
BATCH_REJECTED = "REJECTED"


class MetricError(RuntimeError):
    """指标导入/窗口分析被拒。``code`` 供 API 层映射状态码，``message`` 直接给人看。"""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


# ================================================================ 时间解析
def _to_dt(v: Any) -> datetime | None:
    """把 CSV 里的时间格子解析成 ``datetime``。空/解析不了 ⇒ ``None``（**不猜"现在"**）。"""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _num(v: Any) -> float | None:
    """数值格子解析。空 ⇒ ``None``（**未知记 null 不记 0**）。"""
    if v is None:
        return None
    s = str(v).strip()
    if s == "":
        return None
    return float(s)


def parse_rate(v: Any) -> float | None:
    """比率解析：``35%`` → 0.35；裸小数按**原值**（mapping 定义），不猜测。空 ⇒ None。"""
    if v is None:
        return None
    s = str(v).strip()
    if s == "":
        return None
    if s.endswith("%"):
        return float(s[:-1].strip()) / 100.0
    return float(s)


# ================================================================ 窗口选择
def _latest_effective(rows: Sequence[MetricSnapshot]) -> MetricSnapshot:
    """同一来源下的"最新有效修订"（§8）：优先未被取代的行，再取 ``revision`` 最大。"""
    effective = [r for r in rows if r.superseded_by is None] or list(rows)
    return max(effective, key=lambda r: r.revision)


def _metric_fingerprint(s: MetricSnapshot) -> tuple:
    """一行快照的"数值指纹"，用于判定同刻多来源**是否冲突**（§8「数值冲突 → 待核对」）。"""
    return tuple(getattr(s, c) for c in SNAPSHOT_METRIC_COLUMNS)


def select_window_snapshot(
    snapshots: Iterable[MetricSnapshot],
    published_at: datetime,
    window: str,
    *,
    source_priority: Sequence[str] | None = None,
) -> tuple[str, MetricSnapshot | None]:
    """按契约 §8 末段选窗口快照。返回 ``(状态, 快照或 None)``。

    规则：
      1. ``T = published_at + 窗口偏移``；候选 = ``source_cutoff_at ∈ [T, T+容差]``；
      2. 取候选里 ``source_cutoff_at`` **最早**的一批；
      3. 同刻多来源：配置了优先级 ⇒ 按优先级取；未配置 ⇒ **数值一致才可任取**，
         数值冲突 ⇒ ``AMBIGUOUS``（**待核对，不自动覆盖**）；
      4. 选定来源内再按 ``revision`` 取最新有效修订。
    """
    if window not in WINDOW_SPECS:
        raise MetricError(INVALID_FIELD, f"未知窗口：{window}",
                          f"可用窗口：{', '.join(WINDOW_SPECS)}")
    offset, tol = WINDOW_SPECS[window]
    target = published_at + offset
    upper = target + tol
    candidates = [s for s in snapshots
                  if s.source_cutoff_at is not None
                  and target <= s.source_cutoff_at <= upper]
    if not candidates:
        # §8/T28：无候选 ⇒ 记缺失，**不插值**。
        return MISSING, None

    earliest = min(s.source_cutoff_at for s in candidates)
    at_earliest = [s for s in candidates if s.source_cutoff_at == earliest]

    by_source: dict[str, list[MetricSnapshot]] = defaultdict(list)
    for s in at_earliest:
        by_source[s.source or ""].append(s)
    heads = {src: _latest_effective(rows) for src, rows in by_source.items()}

    if len(heads) == 1:
        return SELECTED, next(iter(heads.values()))

    if source_priority:
        order = {name: i for i, name in enumerate(source_priority)}
        ranked = sorted(heads.items(), key=lambda kv: order.get(kv[0], len(order)))
        # 优先级里**一个都没命中** ⇒ 视为"未配置"，走下面的冲突判定。
        if ranked[0][0] in order:
            return SELECTED, ranked[0][1]

    values = {_metric_fingerprint(s) for s in heads.values()}
    if len(values) == 1:
        # 数值一致 ⇒ 不构成冲突，取来源名稳定排序的第一条（确定性，便于复现）。
        return SELECTED, heads[sorted(heads)[0]]
    # §8：优先级未配置且数值冲突 ⇒ 待核对，不自动覆盖。
    return AMBIGUOUS, None


# ================================================================ 去重聚合（T27）
def aggregate_window(
    snapshots: Iterable[MetricSnapshot],
    published_at_by_publication: dict[str, datetime],
    window: str,
    *,
    source_priority: Sequence[str] | None = None,
) -> dict:
    """按 publication **去重**后做窗口聚合（T27）。返回聚合结果与**可解释的剔除清单**。

    ``n`` = 该窗口有有效快照的 publication 条数；不累加同一 publication 的多条快照。

    ⚠️ **范围隔离**（T29「店铺订单不能分摊成视频订单」）：只吃 ``scope=publication`` 的行。
    其余范围（product/account/store）**单独**列进 ``other_scopes`` 并写明原因 ——
    它们是**真实存在**的数字，既不能摊进视频口径，也不许被静默丢掉。

    选择逻辑与结论面（``metric_conclusion``）**共用** ``select_per_publication``，
    保证 T27 的聚合面与 T29 的结论面**不会各算一套**。
    """
    selected, excluded, other_rows = select_per_publication(
        snapshots, published_at_by_publication, window, source_priority=source_priority)
    plays = sum(s.plays for s in selected)
    likes = sum(s.likes for s in selected)

    return {
        "window": window,
        "n": len(selected),
        "plays": plays,
        "likes": likes,
        # §8「点赞播放比 = likes/plays」⇒ **加权**（Σ/Σ），不是逐条比率的平均。
        "like_play_ratio": (likes / plays) if plays else None,
        "selected_snapshot_ids": [s.id for s in selected],
        "excluded": excluded,
        # T29：非 publication 范围的行**在这里**，明示"它们没被摊进上面"。
        "other_scopes": [{"snapshot_id": s.id, "scope": s.scope,
                          "reason": "SCOPE_NOT_PUBLICATION"} for s in other_rows],
    }


def select_per_publication(
    snapshots: Iterable[MetricSnapshot],
    published_at_by_publication: dict[str, datetime],
    window: str,
    *,
    source_priority: Sequence[str] | None = None,
    include_nonpositive: bool = False,
) -> tuple[list[MetricSnapshot], list[dict], list[MetricSnapshot]]:
    """把 ``scope=publication`` 的快照按 publication 去重后**选出**窗口快照。

    返回 ``(选中的快照, 被剔除的发布, 非 publication 范围的行)`` —— 第三项给的是
    **快照对象**（调用方要按范围汇总它），是否对外暴露由调用方决定。
    T27 的聚合与 T29 的结论面共用这一份选择逻辑 —— 两处口径必须**同一份代码**，
    否则数字会分叉。

    ``include_nonpositive=True``（结论面用）时，"分母为 0 / 两值有缺"的行**留在选中里**：
    结论面要靠它们把"**明确 0**"与"**未知**"分开说（T29），过早剔除就分不清了。
    T27 的聚合侧（默认 ``False``）照旧把它们剔除并写明原因。
    """
    excluded: list[dict] = []
    other_scopes: list[MetricSnapshot] = []
    grouped: dict[str, list[MetricSnapshot]] = defaultdict(list)
    for s in snapshots:
        if (s.scope or JUST_PUBLICATION) != JUST_PUBLICATION:
            other_scopes.append(s)
            continue
        if s.publication_id:
            grouped[s.publication_id].append(s)
        else:
            excluded.append({"snapshot_id": s.id, "reason": "NO_PUBLICATION"})

    selected: list[MetricSnapshot] = []
    for pid in sorted(grouped):
        pub_at = published_at_by_publication.get(pid)
        if pub_at is None:
            excluded.append({"publication_id": pid, "reason": "NO_PUBLISHED_AT"})
            continue
        status, snap = select_window_snapshot(grouped[pid], pub_at, window,
                                              source_priority=source_priority)
        if status == MISSING:
            excluded.append({"publication_id": pid, "reason": "MISSING_WINDOW"})
            continue
        if status != SELECTED or snap is None:
            excluded.append({"publication_id": pid, "reason": status})
            continue
        if include_nonpositive:
            # 结论面：连"0 播放 / 缺一值"的窗口行也留着 —— 它们正是 0 与 null 的分界证据。
            selected.append(snap)
            continue
        # §8：点赞播放比需要 plays>0 且两值同范围同截止时刻。这里**只筛"用得上"的行**，
        # 但不过早把"缺指标"和"分母为 0"混为一谈 —— 那两种状态留给结论面分开说。
        if snap.plays is None or snap.likes is None:
            excluded.append({"publication_id": pid, "reason": "METRIC_MISSING",
                             "snapshot_id": snap.id})
            continue
        if snap.plays <= 0:
            excluded.append({"publication_id": pid, "reason": "PLAYS_NOT_POSITIVE",
                             "snapshot_id": snap.id})
            continue
        selected.append(snap)
    return selected, excluded, other_scopes


# ================================================================ 批级幂等（§9）
def compute_file_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def get_or_create_batch(
    db: Session, *, file_hash: str, mapping_version: str,
    filename: str | None = None, created_by: str | None = None,
) -> tuple[MetricImportBatch, bool]:
    """批级幂等：同 ``(file_hash, mapping_version)`` 返回**原批**（§9 第 3 段）。"""
    existing = (db.query(MetricImportBatch)
                .filter(MetricImportBatch.file_hash == file_hash,
                        MetricImportBatch.mapping_version == mapping_version)
                .one_or_none())
    if existing is not None:
        return existing, False
    batch = MetricImportBatch(
        id=str(uuid.uuid4()), file_hash=file_hash, mapping_version=mapping_version,
        filename=filename, status=BATCH_PREVIEW, created_by=created_by,
        created_at=datetime.now())
    db.add(batch)
    db.flush()
    return batch, True


# ================================================================ 行级幂等 / 修订（§9）
def _bizkey(s) -> tuple:
    """契约 §9 业务键：``(publication, source, source_cutoff_at, aggregation,
    definition_version)``。"""
    return (s.publication_id, s.source, s.source_cutoff_at, s.aggregation,
            s.definition_version)


def _snapshot_values(s) -> tuple:
    return tuple(getattr(s, c) for c in SNAPSHOT_METRIC_COLUMNS)


def decide_snapshot_action(
    db: Session, *, publication_id: str, source: str, source_cutoff_at: datetime,
    aggregation: str, definition_version: str, values: dict,
) -> tuple[str, MetricSnapshot | None]:
    """行级判定：``INSERT`` / ``SKIP``（同值）/ ``REVISE``（不同值 ⇒ 新修订）。

    §9 第 3 段：「业务键相同且值相同 → 重复跳过；值不同 → 待确认修订」。
    """
    rows = (db.query(MetricSnapshot)
            .filter(MetricSnapshot.publication_id == publication_id,
                    MetricSnapshot.source == source,
                    MetricSnapshot.source_cutoff_at == source_cutoff_at,
                    MetricSnapshot.aggregation == aggregation,
                    MetricSnapshot.definition_version == definition_version)
            .all())
    if not rows:
        return INSERT, None
    head = _latest_effective(rows)
    incoming = tuple(values.get(c) for c in SNAPSHOT_METRIC_COLUMNS)
    if tuple(getattr(head, c) for c in SNAPSHOT_METRIC_COLUMNS) == incoming:
        return SKIP, head
    return REVISE, head


# ================================================================ CSV 预览
def _cell(row: dict, key: str) -> str:
    v = row.get(key)
    return "" if v is None else str(v).strip()


def _iso(dt: datetime | None) -> str | None:
    """时间 → ISO 字符串。``staged_rows``/``raw`` 是 **JSON 列**，装不下 ``datetime``
    （SQLAlchemy 走 ``json.dumps``）⇒ 统一以 ISO 字符串暂存，提交时再解析回来。"""
    return None if dt is None else dt.isoformat()


def _resolve_publication(db: Session, row: dict) -> Publication:
    """§9：「publication_id 或平台视频＋账号必须能唯一匹配」，「匹配不明不自动写入」。"""
    pid = _cell(row, "publication_id")
    if pid:
        pub = db.get(Publication, pid)
        if pub is None:
            raise MetricError(UNMATCHED_PUBLICATION,
                              f"publication_id 不存在：{pid}", "先 POST /api/v1/publications")
        return pub
    pvid = _cell(row, "platform_video_id")
    acct = _cell(row, "account_id")
    platform = _cell(row, "platform")
    if pvid and acct:
        q = db.query(Publication).filter(Publication.account_id == acct,
                                         Publication.platform_video_id == pvid)
        if platform:
            q = q.filter(Publication.platform == platform)
        rows = q.all()
        if len(rows) == 1:
            return rows[0]
        if not rows:
            raise MetricError(UNMATCHED_PUBLICATION,
                              f"匹配不到发布：平台视频 {pvid} / 账号 {acct}",
                              "先登记发布，或补 publication_id")
        raise MetricError(AMBIGUOUS_PUBLICATION,
                          f"平台视频 {pvid} / 账号 {acct} 匹配到 {len(rows)} 条发布",
                          "补 platform 或改传 publication_id")
    raise MetricError(UNMATCHED_PUBLICATION,
                      "缺 publication_id，且平台视频ID/账号不全",
                      "至少给 publication_id，或同时给 platform_video_id + account_id")


def _normalize_row(db: Session, row: dict, mapping_version: str) -> dict:
    """把一原始 CSV 行校验并归一化成一个**可导入行**（失败抛 ``MetricError``）。

    §8 第 1 段的 ``scope`` 四值（publication/product/account/store）在这里落地：
    ``publication`` 范围必须有发布（走 ``_resolve_publication``）；其余三种范围
    **不得**带 ``publication_id``（§8「product/account/store 范围无发布」），
    且**必须显式**给 ``source``（用它承载店铺/账号/商品的标识，本表没有 owner 列）。
    ⇒ T29 的"一条店铺日订单"因此能进来，并在结论面**单独成组**、不被摊成视频订单。
    """
    scope = _cell(row, "scope") or JUST_PUBLICATION
    if scope not in SNAPSHOT_SCOPES:
        raise MetricError(INVALID_FIELD, f"scope 非法：{scope or '空'}",
                          "只接受 publication/product/account/store")
    if scope == JUST_PUBLICATION:
        pub = _resolve_publication(db, row)
        publication_id: str | None = pub.id
        video_out_id: int | None = pub.render_id
    else:
        if _cell(row, "publication_id"):
            raise MetricError(
                SCOPE_PUBLICATION_MISMATCH,
                f"scope={scope} 的行不该带 publication_id",
                "§8：product/account/store 范围无发布；把它从这一行去掉")
        if not _cell(row, "source"):
            raise MetricError(
                INVALID_FIELD,
                f"scope={scope} 必须显式给 source",
                "本表没有 owner 列；用 source 承载店铺/账号/商品的标识")
        publication_id = None
        video_out_id = None

    cutoff = _to_dt(row.get("source_cutoff_at"))
    if cutoff is None:
        # §8：缺截止时间的数据不得进入标准窗口比较。
        raise MetricError(MISSING_CUTOFF, "缺 source_cutoff_at（或解析不了）",
                          "窗口计算以 source_cutoff_at 为准")

    aggregation = _cell(row, "aggregation")
    if aggregation not in ("cumulative", "interval"):
        raise MetricError(INVALID_FIELD, f"aggregation 非法：{aggregation or '空'}",
                          "只接受 cumulative / interval")
    traffic_type = _cell(row, "traffic_type")
    if traffic_type not in ("organic", "paid", "mixed", "unknown"):
        raise MetricError(INVALID_FIELD, f"traffic_type 非法：{traffic_type or '空'}",
                          "只接受 organic/paid/mixed/unknown")

    values: dict[str, Any] = {}
    for col in SNAPSHOT_COUNT_COLUMNS + SNAPSHOT_MONEY_COLUMNS:
        v = _num(row.get(col))
        if v is not None:
            if v < 0:
                raise MetricError(NEGATIVE_VALUE, f"{col} 为负数：{v}", "负数计数/金额拒绝")
            values[col] = int(v)
    for col in SNAPSHOT_RATE_COLUMNS:
        v = parse_rate(row.get(col))
        if v is not None:
            if v < 0 or v > 1:
                raise MetricError(RATE_OUT_OF_RANGE, f"{col} 越界：{v}", "比率必须在 [0,1]")
            values[col] = v

    if not any(values.get(c) is not None for c in SNAPSHOT_METRIC_COLUMNS):
        # §9：至少有一个有效指标。
        raise MetricError(NO_VALID_METRIC, "该行没有任何有效指标", "至少给一个指标列")

    return {
        "publication_id": publication_id,
        "video_out_id": video_out_id,
        "scope": scope,
        "scope_owner": _cell(row, "scope_owner") or None,
        "source": _cell(row, "source") or DEFAULT_SOURCE,
        "source_record_key": _cell(row, "source_record_key") or None,
        # ⚠️ 以下时间一律存 **ISO 字符串**（JSON 列装不下 datetime），提交时解析回 datetime。
        "observed_at": _iso(_to_dt(row.get("observed_at")) or datetime.now()),
        "source_cutoff_at": _iso(cutoff),
        "period_start": _iso(_to_dt(row.get("period_start"))),
        "period_end": _iso(_to_dt(row.get("period_end"))),
        "aggregation": aggregation,
        "traffic_type": traffic_type,
        # ⚠️ 契约 §9 模板**没有** definition_version 列 ⇒ 口径版本取自 mapping_version
        #    （§9「平台导出单位不同则在 mapping_version 中转换」）。
        "definition_version": _cell(row, "definition_version") or mapping_version,
        "values": values,
        "raw": {k: row.get(k) for k in row},
    }


def _peer_sources(db: Session, r: dict, cutoff: datetime | None) -> list[dict]:
    """同一业务位的**其它来源**（T30「未配置来源优先级的冲突等待处理」）。

    业务位 = 同一 ``scope`` + ``publication_id`` + ``source_cutoff_at`` + ``aggregation``
    + ``definition_version``；来源不同即视为"另一条权威口径"，**不**在这里裁决谁对，
    只把它列出来交给用户（读取侧由 ``select_window_snapshot`` 判 ``AMBIGUOUS``）。
    """
    q = db.query(MetricSnapshot).filter(
        MetricSnapshot.source_cutoff_at == cutoff,
        MetricSnapshot.aggregation == r["aggregation"],
        MetricSnapshot.definition_version == r["definition_version"],
        MetricSnapshot.scope == r["scope"],
        MetricSnapshot.source != r["source"],
        MetricSnapshot.superseded_by.is_(None))
    if r["publication_id"] is None:
        q = q.filter(MetricSnapshot.publication_id.is_(None))
    else:
        q = q.filter(MetricSnapshot.publication_id == r["publication_id"])
    return [{"source": s.source, "snapshot_id": s.id,
             "values": {c: getattr(s, c) for c in SNAPSHOT_METRIC_COLUMNS}}
            for s in q.all()]


def _annotate_row(db: Session, r: dict) -> dict:
    """给一行标注"这一步提交会怎样"（T30 预览面）：``INSERT``/``SKIP``/``REVISE``。

    ``REVISE`` 附带 ``current_head``（现在库里那条是什么）—— 这是"待确认修订"的证据面；
    另附 ``source_conflict``（同业务位有别的来源）—— 这是"等优先级"的证据面。
    """
    cutoff = _to_dt(r["source_cutoff_at"])
    action, head = decide_snapshot_action(
        db, publication_id=r["publication_id"], source=r["source"],
        source_cutoff_at=cutoff, aggregation=r["aggregation"],
        definition_version=r["definition_version"], values=r["values"])
    out = dict(r)
    out["action"] = action
    if action == REVISE and head is not None:
        out["current_head"] = {
            "snapshot_id": head.id, "revision": head.revision,
            "values": {c: getattr(head, c) for c in SNAPSHOT_METRIC_COLUMNS},
        }
    peers = _peer_sources(db, r, cutoff)
    if peers:
        out["source_conflict"] = peers
    return out


def preview_import(
    db: Session, *, content: bytes, mapping_version: str,
    filename: str | None = None, created_by: str | None = None,
) -> dict:
    """§11 ``POST /metrics/import/preview``：解析 + 逐行校验，**不写业务快照**。

    幂等：同 ``(file_hash, mapping_version)`` 重复调用返回**同一批**（``reused=True``）。

    T30 的交互面在这一步落两样东西：
      * 每行标 ``action``（``INSERT``/``SKIP``/``REVISE``）与 ``source_conflict``（逐行指出问题）；
      * 汇总 ``pending_revisions`` / ``conflicts`` / ``confirmation_required`` —— 后者为真时，
        ``commit`` **必须**带 ``confirmed=true``，否则拒绝（"未经确认不写部分正确行"）。
    """
    if not mapping_version:
        raise MetricError(INVALID_FIELD, "缺 mapping_version", "口径版本必填")
    file_hash = compute_file_hash(content)
    batch, created = get_or_create_batch(
        db, file_hash=file_hash, mapping_version=mapping_version,
        filename=filename, created_by=created_by)
    if not created:
        # 同文件同映射 ⇒ 返回原批，**不重算**（§9 第 3 段第 1 句）。
        return _batch_view(batch, reused=True)

    text = content.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    staged: list[dict] = []
    errors: list[dict] = []
    total = 0
    for i, row in enumerate(reader, start=2):
        total += 1
        try:
            normalized = _normalize_row(db, row, mapping_version)
            staged.append({**_annotate_row(db, normalized), "row_no": i})
        except MetricError as exc:
            errors.append({"row": i, "code": exc.code, "message": exc.message})
        except (ValueError, TypeError) as exc:
            errors.append({"row": i, "code": INVALID_FIELD, "message": str(exc)[:120]})

    batch.staged_rows = staged
    batch.row_errors = errors
    batch.total_rows = total
    batch.importable_rows = len(staged)
    batch.error_rows = len(errors)
    db.flush()
    return _batch_view(batch, reused=False)


def pending_revisions_of(batch: MetricImportBatch) -> list[dict]:
    """批内**待确认修订**的行（§9「值不同 → 待确认修订」）。"""
    return [{"row": r["row_no"], "publication_id": r.get("publication_id"),
             "source": r.get("source"), "source_cutoff_at": r.get("source_cutoff_at"),
             "current_head": r.get("current_head")}
            for r in (batch.staged_rows or []) if r.get("action") == REVISE]


def conflicts_of(batch: MetricImportBatch) -> list[dict]:
    """批内**来源冲突**（同业务位有别的来源）的行（T30「未配置来源优先级的冲突等待处理」）。"""
    return [{"row": r["row_no"], "source": r.get("source"),
             "source_cutoff_at": r.get("source_cutoff_at"),
             "other_sources": [p["source"] for p in r.get("source_conflict", [])],
             "status": SOURCE_CONFLICT}
            for r in (batch.staged_rows or []) if r.get("source_conflict")]


def _batch_view(batch: MetricImportBatch, *, reused: bool) -> dict:
    staged = batch.staged_rows or []
    row_errors = batch.row_errors or []
    pending = pending_revisions_of(batch)
    conflicts = conflicts_of(batch)
    return {
        "batch_id": batch.id,
        "status": batch.status,
        "reused": reused,
        "total_rows": batch.total_rows,
        "importable_rows": batch.importable_rows,
        "error_rows": batch.error_rows,
        "row_errors": row_errors,
        "staged_rows": staged,
        # T30：提交前先把"会覆盖谁""和谁冲突"摆出来，并要求显式确认。
        "pending_revisions": pending,
        "conflicts": conflicts,
        "confirmation_required": bool(row_errors or pending),
        "partial_note": batch.partial_note,
    }


# ================================================================ 提交（写快照）
def commit_batch(
    db: Session, batch_id: str, *, selected_rows: Sequence[int] | None = None,
    confirmed: bool = False, revision_policy: str | None = None,
    partial_note: str | None = None,
) -> dict:
    """§11 ``POST /metrics/import/{id}/commit``：把（选中的）行**幂等**写成快照。

    * 行级幂等：同业务键同值 ⇒ ``SKIP``；不同值 ⇒ ``REVISE``（新 ``revision``，
      旧头 ``superseded_by`` 指向新行）。
    * **确认门槛**（T30 逐字「未经确认不写部分正确行」）：``confirmed=False`` 时，
      只要**文件里有错误行**、**只提交一部分**、或**存在待确认修订**，就拒绝
      （分别是 ``UNCONFIRMED_PARTIAL`` / ``UNCONFIRMED_PARTIAL`` / ``UNCONFIRMED_REVISION``），
      **不静默写入任何一行**。
    * 结果状态：全部行写入 ⇒ ``COMMITTED``；只写入一部分 ⇒ ``PARTIAL``（并记范围）；
      一行都没写入 ⇒ ``REJECTED``。
    """
    batch = db.get(MetricImportBatch, batch_id)
    if batch is None:
        raise MetricError(BATCH_NOT_FOUND, f"导入批不存在：{batch_id}")
    if batch.status in (BATCH_COMMITTED, BATCH_PARTIAL, BATCH_REJECTED):
        raise MetricError(BATCH_ALREADY_COMMITTED,
                          f"导入批已是终态：{batch.status}",
                          "同文件同映射重复提交应复用原批，而不是再提交一次")

    all_staged = list(batch.staged_rows or [])
    staged = list(all_staged)
    if selected_rows is not None:
        wanted = set(int(r) for r in selected_rows)
        known = {r["row_no"] for r in staged}
        unknown = wanted - known
        if unknown:
            raise MetricError(ROW_NOT_IN_BATCH,
                              f"行号不在批内：{sorted(unknown)}",
                              "只能提交预览里列出的可导入行")
        staged = [r for r in staged if r["row_no"] in wanted]

    # ---- 先算每行会怎样（判定与写库用同一份结果，避免"判一次写一次"错位）
    planned: list[tuple[dict, str, MetricSnapshot | None]] = []
    for r in staged:
        # ⚠️ staged_rows 里 ``source_cutoff_at`` 是 ISO **字符串**（JSON 列）⇒
        #    必须先解析回 ``datetime`` 再查库，否则与 datetime 列比较恒不等，
        #    行级幂等会退化成"永远 INSERT"（并在唯一键上撞红）。
        cutoff = _to_dt(r["source_cutoff_at"])
        action, head = decide_snapshot_action(
            db, publication_id=r["publication_id"], source=r["source"],
            source_cutoff_at=cutoff, aggregation=r["aggregation"],
            definition_version=r["definition_version"], values=r["values"])
        planned.append((r, action, head))

    # ---- T30 确认门槛：未经确认，**一行都不写**
    if not confirmed:
        if batch.error_rows:
            raise MetricError(
                UNCONFIRMED_PARTIAL,
                f"文件里有 {batch.error_rows} 行错误，未经确认不得写入其余正确行",
                "先修复并重新导入，或带 confirmed=true 明确接受部分导入")
        if len(staged) < len(all_staged):
            raise MetricError(
                UNCONFIRMED_PARTIAL,
                f"只选中 {len(staged)}/{len(all_staged)} 行，未经确认不得部分写入",
                "带 confirmed=true 明确接受部分导入，并给出范围说明")
        revising = [r["row_no"] for r, a, _ in planned if a is REVISE]
        if revising:
            raise MetricError(
                UNCONFIRMED_REVISION,
                f"以下行会覆盖既有值（待确认修订）：{sorted(revising)}",
                "带 confirmed=true 确认修订；原始证据与旧修订都会保留")

    inserted = skipped = revised = 0
    committed_row_nos: list[int] = []
    for r, action, head in planned:
        if action is SKIP:
            skipped += 1
            committed_row_nos.append(r["row_no"])
            continue
        revision = 1 if action is INSERT else head.revision + 1
        # staged_rows 里的时间是 ISO 字符串（JSON 列）⇒ 这里解析回 datetime。
        snap = MetricSnapshot(
            id=str(uuid.uuid4()), publication_id=r["publication_id"],
            video_out_id=r.get("video_out_id"), scope=r.get("scope", JUST_PUBLICATION),
            source=r["source"], source_record_key=r.get("source_record_key"),
            observed_at=_to_dt(r["observed_at"]),
            source_cutoff_at=_to_dt(r["source_cutoff_at"]),
            period_start=_to_dt(r.get("period_start")),
            period_end=_to_dt(r.get("period_end")),
            aggregation=r["aggregation"], traffic_type=r["traffic_type"],
            definition_version=r["definition_version"], revision=revision,
            import_batch_id=batch.id,
            # scope_owner 没有独立列 ⇒ 进 raw（它只是**证据**，不是聚合键）。
            raw={**(r.get("raw") or {}), "_scope_owner": r.get("scope_owner")},
            created_at=datetime.now(), **r["values"])
        db.add(snap)
        if action is REVISE:
            head.superseded_by = snap.id  # 修订保留旧版本：旧行不删，只被指向
            revised += 1
        else:
            inserted += 1
        committed_row_nos.append(r["row_no"])

    # 状态判定：全量 / 部分 / 全不写（T30 的 PARTIAL 范围记录在此落点）。
    if not staged:
        batch.status = BATCH_REJECTED
    elif len(staged) == len(all_staged) and not (batch.row_errors or []):
        batch.status = BATCH_COMMITTED
    else:
        batch.status = BATCH_PARTIAL
        batch.partial_note = partial_note or (
            f"提交行 {sorted(committed_row_nos)}；批内共 {len(all_staged)} 可导入行"
            + (f"、{batch.error_rows} 错误行未写入" if batch.error_rows else ""))
    batch.committed_rows = len(staged)
    batch.revision_policy = revision_policy
    batch.confirmed_at = datetime.now()
    db.flush()
    return {
        "batch_id": batch.id, "status": batch.status,
        "inserted": inserted, "skipped": skipped, "revised": revised,
        "committed_rows": committed_row_nos, "partial_note": batch.partial_note,
        "unwritten_error_rows": batch.error_rows or 0,
    }
