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
    SNAPSHOT_RATE_COLUMNS, MetricImportBatch, MetricSnapshot, Publication,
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
#: 可选列（不在契约模板里，但允许出现）：来源标识 / 口径版本 / 平台 / 区间端点 / 原始键。
OPTIONAL_COLUMNS: tuple[str, ...] = (
    "source", "definition_version", "platform", "period_start", "period_end",
    "source_record_key", "observed_at",
)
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
    """
    grouped: dict[str, list[MetricSnapshot]] = defaultdict(list)
    for s in snapshots:
        if s.publication_id:
            grouped[s.publication_id].append(s)

    n = 0
    plays = 0
    likes = 0
    selected_ids: list[str] = []
    excluded: list[dict] = []

    for pid in sorted(grouped):
        pub_at = published_at_by_publication.get(pid)
        if pub_at is None:
            excluded.append({"publication_id": pid, "reason": "NO_PUBLISHED_AT"})
            continue
        status, snap = select_window_snapshot(grouped[pid], pub_at, window,
                                              source_priority=source_priority)
        if status is not MISSING and status is not SELECTED:
            excluded.append({"publication_id": pid, "reason": status})
            continue
        if snap is None:
            excluded.append({"publication_id": pid, "reason": "MISSING_WINDOW"})
            continue
        # §8：点赞播放比需要 plays>0 且两值同范围同截止时刻。
        if snap.plays is None or snap.likes is None:
            excluded.append({"publication_id": pid, "reason": "METRIC_MISSING",
                             "snapshot_id": snap.id})
            continue
        if snap.plays <= 0:
            excluded.append({"publication_id": pid, "reason": "PLAYS_NOT_POSITIVE",
                             "snapshot_id": snap.id})
            continue
        n += 1
        plays += snap.plays
        likes += snap.likes
        selected_ids.append(snap.id)

    return {
        "window": window,
        "n": n,
        "plays": plays,
        "likes": likes,
        # §8「点赞播放比 = likes/plays」⇒ **加权**（Σ/Σ），不是逐条比率的平均。
        "like_play_ratio": (likes / plays) if plays else None,
        "selected_snapshot_ids": selected_ids,
        "excluded": excluded,
    }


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
    """把一原始 CSV 行校验并归一化成一个**可导入行**（失败抛 ``MetricError``）。"""
    pub = _resolve_publication(db, row)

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
        "publication_id": pub.id,
        "video_out_id": pub.render_id,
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


def preview_import(
    db: Session, *, content: bytes, mapping_version: str,
    filename: str | None = None, created_by: str | None = None,
) -> dict:
    """§11 ``POST /metrics/import/preview``：解析 + 逐行校验，**不写业务快照**。

    幂等：同 ``(file_hash, mapping_version)`` 重复调用返回**同一批**（``reused=True``）。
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
            staged.append({**_normalize_row(db, row, mapping_version),
                           "row_no": i})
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


def _batch_view(batch: MetricImportBatch, *, reused: bool) -> dict:
    return {
        "batch_id": batch.id,
        "status": batch.status,
        "reused": reused,
        "total_rows": batch.total_rows,
        "importable_rows": batch.importable_rows,
        "error_rows": batch.error_rows,
        "row_errors": batch.row_errors or [],
        "staged_rows": batch.staged_rows or [],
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

    staged = list(batch.staged_rows or [])
    if selected_rows is not None:
        wanted = set(int(r) for r in selected_rows)
        known = {r["row_no"] for r in staged}
        unknown = wanted - known
        if unknown:
            raise MetricError(ROW_NOT_IN_BATCH,
                              f"行号不在批内：{sorted(unknown)}",
                              "只能提交预览里列出的可导入行")
        staged = [r for r in staged if r["row_no"] in wanted]

    inserted = skipped = revised = 0
    committed_row_nos: list[int] = []
    for r in staged:
        # ⚠️ staged_rows 里 ``source_cutoff_at`` 是 ISO **字符串**（JSON 列）⇒
        #    必须先解析回 ``datetime`` 再查库，否则与 datetime 列比较恒不等，
        #    行级幂等会退化成"永远 INSERT"（并在唯一键上撞红）。
        cutoff = _to_dt(r["source_cutoff_at"])
        action, head = decide_snapshot_action(
            db, publication_id=r["publication_id"], source=r["source"],
            source_cutoff_at=cutoff, aggregation=r["aggregation"],
            definition_version=r["definition_version"], values=r["values"])
        if action is SKIP:
            skipped += 1
            committed_row_nos.append(r["row_no"])
            continue
        revision = 1 if action is INSERT else head.revision + 1
        # staged_rows 里的时间是 ISO 字符串（JSON 列）⇒ 这里解析回 datetime。
        snap = MetricSnapshot(
            id=str(uuid.uuid4()), publication_id=r["publication_id"],
            video_out_id=r.get("video_out_id"), scope="publication",
            source=r["source"], source_record_key=r.get("source_record_key"),
            observed_at=_to_dt(r["observed_at"]),
            source_cutoff_at=_to_dt(r["source_cutoff_at"]),
            period_start=_to_dt(r.get("period_start")),
            period_end=_to_dt(r.get("period_end")),
            aggregation=r["aggregation"], traffic_type=r["traffic_type"],
            definition_version=r["definition_version"], revision=revision,
            import_batch_id=batch.id, raw=r.get("raw"),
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
    elif len(staged) == len(batch.staged_rows or []) and not (batch.row_errors or []):
        batch.status = BATCH_COMMITTED
    else:
        batch.status = BATCH_PARTIAL
        batch.partial_note = partial_note or (
            f"提交行 {sorted(committed_row_nos)}；批内共 {len(batch.staged_rows or [])} 可导入行")
    batch.committed_rows = len(staged)
    batch.revision_policy = revision_policy
    batch.confirmed_at = datetime.now()
    db.flush()
    return {
        "batch_id": batch.id, "status": batch.status,
        "inserted": inserted, "skipped": skipped, "revised": revised,
        "committed_rows": committed_row_nos, "partial_note": batch.partial_note,
    }
