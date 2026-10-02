"""候选池落库（P3 批次 3）。

这一层把"采集到的页面"变成"可以反复使用的候选库"。口径全部写在这里，
因为它们是**可能被记错**的地方：

1. **候选唯一性 = ``(platform, platform_video_id)``**：平台内去重、跨平台不
   合并（T13）。跨平台合并会把两个平台上各自的视频错当成同一条。
2. **重复发现 ≠ 新增样本**（D-04）：候选已存在时只追加一行
   ``discovery_occurrences``、``occurrence_count += 1``、``matched_by`` 取
   **并集**（命中原因不因去重而丢）。独立样本数统计一律用**候选行数**。
3. **未知不是 0**（契约 §5）：指标为 ``None`` 就写 NULL；如果这一轮取到了
   值而库里是 NULL，才更新。**绝不用 0 覆盖**，也绝不用 NULL 抹掉已有值 ——
   抹掉会把"上次取到了、这次没取到"变成"从来没有过"。
4. **无法标识的条目保留可见**：``quarantined=1`` + 原因 + 本地指纹
   （见 ``models.DiscoveryCandidate.local_fingerprint``）。
5. **非视频节点不建候选行**：搜索卡片是来源本来的形状，不是候选。
   它只进轮次统计（``non_video_count``）—— 把它们建成"无身份候选"会让
   "来源给了多少可用视频"这个数字失真。

本模块**不做网络访问**：pages 由调用方（provider / 探针脚本）取好传进来，
这样同一段落库逻辑既能被真实链路调用，也能被测试用夹具驱动。
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...models import (
    DiscoveryCandidate,
    DiscoveryCapabilityHealth as DiscoveryCapabilityHealthModel,
    DiscoveryChannel as DiscoveryChannelModel,
    DiscoveryFeedback,
    DiscoveryOccurrence,
    DiscoveryRound,
)
from .contracts import DiscoveryItem, DiscoveryPage, DiscoveryStatus, utcnow
# ⚠️ 必须**直接**从子模块导入函数，不能写 ``from . import dedupe`` 或
# ``import ...dedupe as X``：包的 ``__init__`` 把**函数** ``dedupe`` 绑到了包
# 属性上，后两种写法都走 ``getattr``，拿到的会是函数而不是模块（实测踩过）。
from .dedupe import Cluster, DedupeResult, dedupe as group_items

#: 轮次状态（白名单，避免写出"看起来在跑"的中间态）
ROUND_RUNNING = "RUNNING"
ROUND_DONE = "DONE"
ROUND_DEGRADED = "DEGRADED"
ROUND_FAILED = "FAILED"

#: 候选现状
CAND_STATUS_NEW = "NEW"


def _new_id() -> str:
    return str(uuid.uuid4())


def local_fingerprint(item: DiscoveryItem) -> str | None:
    """无法标识时的本地指纹；**能标识时恒为 ``None``**。

    为什么要区分：能标识的行由 ``platform_video_id`` 承担唯一性，指纹必须
    留空，否则一条视频一旦同时"有 ID"和"有指纹"，唯一约束就会互相打架。
    """
    if item.is_identifiable:
        return None
    blob = "|".join([
        (item.platform or "").lower(),
        (item.author_id or ""),
        (item.author_name or ""),
        (item.title or ""),
        (item.source_url or ""),
    ])
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------------------ 轮次


def create_round(
    session: Session,
    *,
    queries: Sequence[str] = (),
    mode: str = "FULL",
    provider: str | None = None,
    provider_version: str | None = None,
    is_fixture: bool = False,
    budget: Mapping[str, Any] | None = None,
    degrade: Mapping[str, Any] | None = None,
    degrade_reason: str | None = None,
    job_id: str | None = None,
    note: str | None = None,
) -> DiscoveryRound:
    row = DiscoveryRound(
        id=_new_id(), mode=mode, status=ROUND_RUNNING,
        provider=provider, provider_version=provider_version,
        is_fixture=is_fixture, queries=list(queries),
        budget=dict(budget) if budget else None,
        degrade=dict(degrade) if degrade else None,
        degrade_reason=degrade_reason, job_id=job_id, note=note,
        started_at=utcnow(),
    )
    session.add(row)
    session.flush()
    return row


@dataclass
class PersistOutcome:
    """一次落库的结果。**"做成了什么 / 没做成什么"分开报。**"""

    round_id: str
    new_candidates: int = 0
    updated_candidates: int = 0
    occurrences_added: int = 0
    quarantined_new: int = 0
    quarantined_merged: int = 0
    non_video_nodes: int = 0
    duplicate_hits: int = 0
    independent_sample_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "round_id": self.round_id,
            "new_candidates": self.new_candidates,
            "updated_candidates": self.updated_candidates,
            "occurrences_added": self.occurrences_added,
            "quarantined_new": self.quarantined_new,
            "quarantined_merged": self.quarantined_merged,
            "non_video_nodes": self.non_video_nodes,
            "duplicate_hits": self.duplicate_hits,
            "independent_sample_count": self.independent_sample_count,
        }


def persist_pages(
    session: Session,
    *,
    pages: Mapping[str, DiscoveryPage],
    round_row: DiscoveryRound,
    finish: bool = True,
    stop_reason: str | None = None,
) -> PersistOutcome:
    """把一轮的多个通道结果落进候选池（**幂等**：同一条视频再发现不会新增行）。

    ``pages`` 的键是通道名（``search`` / ``author`` / ``manual``）。通道名会
    写进命中记录：D-04 要求"重复发现增加来源记录"，而来源是哪个通道正是
    那条记录的核心内容。
    """
    outcome = PersistOutcome(round_id=round_row.id)
    is_fixture = bool(round_row.is_fixture)

    for channel, page in pages.items():
        if page.status is not DiscoveryStatus.OK:
            # 非 OK 的页面**不进候选池**：把"没取到"当成"取到空"会让下游
            # 以为这条查询确认了"没有需求"（T11 明令禁止）。
            continue
        result = group_items(page.items, channel=channel)
        outcome.non_video_nodes += len(result.non_video)
        _persist_dedupe_result(
            session, result, round_row=round_row, channel=channel,
            is_fixture=is_fixture, outcome=outcome, page=page,
        )

    _finalize_counts(session, outcome)
    if finish:
        _finish_round(session, round_row, outcome, stop_reason=stop_reason)
    return outcome


def _persist_dedupe_result(
    session: Session,
    result: DedupeResult,
    *,
    round_row: DiscoveryRound,
    channel: str,
    is_fixture: bool,
    outcome: PersistOutcome,
    page: DiscoveryPage | None = None,
) -> None:
    for cluster in result.clusters:
        row = _upsert_cluster(
            session, cluster, round_row=round_row, channel=channel,
            is_fixture=is_fixture, outcome=outcome, page=page,
        )
        outcome.occurrences_added += _append_occurrences(
            session, row, cluster, round_row=round_row, channel=channel,
            is_fixture=is_fixture,
        )
    for item in result.quarantined:
        row, created = _upsert_quarantine(
            session, item, round_row=round_row, channel=channel,
            is_fixture=is_fixture,
        )
        if created:
            outcome.quarantined_new += 1
        else:
            outcome.quarantined_merged += 1
        outcome.occurrences_added += _append_item_occurrence(
            session, row, item, round_row=round_row, channel=channel,
            is_fixture=is_fixture, metrics=_metrics_of(item),
        )


# ------------------------------------------------------------------ 候选


def _metrics_of(item: DiscoveryItem) -> dict[str, Any]:
    return {
        k: getattr(item, k, None)
        for k in ("like_count", "comment_count", "collect_count",
                  "share_count", "play_count", "duration_ms")
    }


def _upsert_cluster(
    session: Session,
    cluster: Cluster,
    *,
    round_row: DiscoveryRound,
    channel: str,
    is_fixture: bool,
    outcome: PersistOutcome,
    page: DiscoveryPage | None = None,
) -> DiscoveryCandidate:
    item = cluster.canonical
    row = session.scalar(
        select(DiscoveryCandidate).where(
            DiscoveryCandidate.platform == item.platform,
            DiscoveryCandidate.platform_video_id == item.platform_video_id,
        )
    )
    now = utcnow()
    if row is None:
        row = DiscoveryCandidate(
            id=_new_id(),
            platform=item.platform,
            platform_video_id=item.platform_video_id,
            local_fingerprint=None,
            source_url=item.source_url,
            author_id=item.author_id,
            author_name=item.author_name,
            title=item.title,
            published_at=item.published_at,
            matched_by=list(cluster.matched_by),
            coverage=page.coverage.as_dict() if page is not None else None,
            status=CAND_STATUS_NEW,
            first_round_id=round_row.id,
            first_seen_at=now,
            last_seen_at=now,
            occurrence_count=0,
        )
        _apply_metrics(row, item)
        session.add(row)
        session.flush()
        outcome.new_candidates += 1
    else:
        # 这一条是**已经存在的样本**再次被命中：算一次重复命中。
        # （"重复发现"是跨通道/跨轮次的事实，不能只在同一个 cluster 内部数 ——
        # 同一视频被搜索与对标账号各命中一次时，两个 cluster 各只有 1 次发现，
        # 只看 cluster 内部会得出"没有重复"的错误结论。）
        outcome.duplicate_hits += 1
        outcome.updated_candidates += 1
        # D-04：命中原因取并集，不因去重而丢
        merged = list(row.matched_by or [])
        for reason in cluster.matched_by:
            if reason not in merged:
                merged.append(reason)
        row.matched_by = merged
        # 只补空值，不用新观测覆盖已有值（覆盖会把历史抹成"从来没有过"）
        _fill_missing_metrics(row, item)
        if not row.source_url and item.source_url:
            row.source_url = item.source_url
        if not row.author_name and item.author_name:
            row.author_name = item.author_name
        if not row.title and item.title:
            row.title = item.title
        row.last_seen_at = now

    row.occurrence_count = int(row.occurrence_count or 0) + len(cluster.occurrences)
    if len(cluster.occurrences) > 1:
        outcome.duplicate_hits += len(cluster.occurrences) - 1
    session.flush()
    return row


def _upsert_quarantine(
    session: Session,
    item: DiscoveryItem,
    *,
    round_row: DiscoveryRound,
    channel: str,
    is_fixture: bool,
) -> tuple[DiscoveryCandidate, bool]:
    """无法标识的视频：按本地指纹复用同一行，避免每轮各插一行。"""
    fingerprint = local_fingerprint(item)
    row = session.scalar(
        select(DiscoveryCandidate).where(
            DiscoveryCandidate.platform == item.platform,
            DiscoveryCandidate.local_fingerprint == fingerprint,
        )
    )
    now = utcnow()
    if row is not None:
        row.last_seen_at = now
        row.occurrence_count = int(row.occurrence_count or 0) + 1
        session.flush()
        return row, False

    reason = item.quarantine_reason()
    row = DiscoveryCandidate(
        id=_new_id(),
        platform=item.platform,
        platform_video_id=None,
        local_fingerprint=fingerprint,
        source_url=item.source_url,
        author_id=item.author_id,
        author_name=item.author_name,
        title=item.title,
        published_at=item.published_at,
        matched_by=list(item.matched_by),
        status=CAND_STATUS_NEW,
        quarantined=True,
        quarantine_reason=reason.value if reason else None,
        first_round_id=round_row.id,
        first_seen_at=now,
        last_seen_at=now,
        occurrence_count=1,
    )
    _apply_metrics(row, item)
    session.add(row)
    session.flush()
    return row, True


def _apply_metrics(row: DiscoveryCandidate, item: DiscoveryItem) -> None:
    for name in ("like_count", "comment_count", "collect_count", "share_count",
                 "play_count", "duration_ms"):
        setattr(row, name, getattr(item, name, None))


def _fill_missing_metrics(row: DiscoveryCandidate, item: DiscoveryItem) -> None:
    for name in ("like_count", "comment_count", "collect_count", "share_count",
                 "play_count", "duration_ms"):
        current = getattr(row, name, None)
        incoming = getattr(item, name, None)
        if current is None and incoming is not None:
            setattr(row, name, incoming)


# ------------------------------------------------------------------ 命中记录


def _append_occurrences(
    session: Session,
    row: DiscoveryCandidate,
    cluster: Cluster,
    *,
    round_row: DiscoveryRound,
    channel: str,
    is_fixture: bool,
) -> int:
    added = 0
    for occ in cluster.occurrences:
        session.add(DiscoveryOccurrence(
            id=_new_id(), candidate_id=row.id, round_id=round_row.id,
            channel=channel,
            query_text=occ.matched_by[0] if occ.matched_by else None,
            matched_by=list(occ.matched_by),
            metrics={k: v for k, v in (occ.metrics or {}).items() if v is not None},
            raw_artifact_id=occ.raw_artifact_id,
            is_fixture=is_fixture,
            captured_at=occ.discovered_at,
        ))
        added += 1
    session.flush()
    return added


def _append_item_occurrence(
    session: Session,
    row: DiscoveryCandidate,
    item: DiscoveryItem,
    *,
    round_row: DiscoveryRound,
    channel: str,
    is_fixture: bool,
    metrics: Mapping[str, Any],
) -> int:
    session.add(DiscoveryOccurrence(
        id=_new_id(), candidate_id=row.id, round_id=round_row.id,
        channel=channel,
        query_text=item.matched_by[0] if item.matched_by else None,
        matched_by=list(item.matched_by),
        metrics={k: v for k, v in metrics.items() if v is not None},
        raw_artifact_id=item.raw_artifact_id,
        is_fixture=is_fixture,
        captured_at=utcnow(),
    ))
    session.flush()
    return 1


# ------------------------------------------------------------------ 收尾


def _finalize_counts(session: Session, outcome: PersistOutcome) -> None:
    """独立样本数一律**从库里数**，不用累加器 —— 累加器会把"已存在的行"
    也算成新样本，报出一个比实际大的数字。"""
    outcome.independent_sample_count = int(session.scalar(
        select(func.count(DiscoveryCandidate.id)).where(
            DiscoveryCandidate.quarantined.is_(False))
    ) or 0)


def _finish_round(
    session: Session,
    round_row: DiscoveryRound,
    outcome: PersistOutcome,
    *,
    stop_reason: str | None,
) -> None:
    round_row.discovered_count = int(session.scalar(
        select(func.count(DiscoveryCandidate.id))
    ) or 0)
    round_row.independent_sample_count = outcome.independent_sample_count
    round_row.occurrence_count = int(session.scalar(
        select(func.count(DiscoveryOccurrence.id))
    ) or 0)
    round_row.quarantined_count = int(session.scalar(
        select(func.count(DiscoveryCandidate.id)).where(
            DiscoveryCandidate.quarantined.is_(True))
    ) or 0)
    round_row.stop_reason = stop_reason
    round_row.status = ROUND_DONE
    round_row.finished_at = utcnow()
    session.flush()


# ------------------------------------------------------------------ 查询


def list_candidates(
    session: Session,
    *,
    platform: str | None = None,
    status: str | None = None,
    tier: str | None = None,
    author_id: str | None = None,
    include_quarantined: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> list[DiscoveryCandidate]:
    """列表查询。**默认不返回隔离行**，但可用 ``include_quarantined`` 取回。

    默认值这样选是因为：隔离行不该混进"候选"里让业主以为来源给了可用东西；
    而"看不见"又不等于"不存在"，所以必须留一个显式开关。
    """
    stmt = select(DiscoveryCandidate)
    if platform:
        stmt = stmt.where(DiscoveryCandidate.platform == platform)
    if status:
        stmt = stmt.where(DiscoveryCandidate.status == status)
    if tier:
        stmt = stmt.where(DiscoveryCandidate.tier == tier)
    if author_id:
        stmt = stmt.where(DiscoveryCandidate.author_id == author_id)
    if not include_quarantined:
        stmt = stmt.where(DiscoveryCandidate.quarantined.is_(False))
    stmt = stmt.order_by(DiscoveryCandidate.last_seen_at.desc(), DiscoveryCandidate.id)
    return list(session.scalars(stmt.offset(offset).limit(limit)))


def get_candidate(session: Session, candidate_id: str) -> DiscoveryCandidate | None:
    return session.get(DiscoveryCandidate, candidate_id)


def list_occurrences(
    session: Session, candidate_id: str
) -> list[DiscoveryOccurrence]:
    return list(session.scalars(
        select(DiscoveryOccurrence)
        .where(DiscoveryOccurrence.candidate_id == candidate_id)
        .order_by(DiscoveryOccurrence.captured_at.desc())
    ))


def list_feedback(session: Session, candidate_id: str) -> list[DiscoveryFeedback]:
    return list(session.scalars(
        select(DiscoveryFeedback)
        .where(DiscoveryFeedback.candidate_id == candidate_id)
        .order_by(DiscoveryFeedback.created_at.desc())
    ))


#: 反馈类型白名单（D-04 的五类）
FEEDBACK_KINDS: frozenset[str] = frozenset({
    "KEEP", "IRRELEVANT", "NOT_FILMABLE", "STRUCTURE_ONLY", "SAME_PRODUCT_PENDING",
})


class StoreError(RuntimeError):
    """落库层的可预期错误（路由层据此给 4xx 而不是 500）。"""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def add_feedback(
    session: Session,
    *,
    candidate_id: str,
    kind: str,
    person: str,
    reason: str,
) -> DiscoveryFeedback:
    """追加一条反馈。**理由必填** —— 没有理由的拒绝无法复盘（D-04）。"""
    if kind not in FEEDBACK_KINDS:
        raise StoreError("UNKNOWN_FEEDBACK_KIND", f"未知反馈类型：{kind}")
    if not (reason or "").strip():
        raise StoreError("REASON_REQUIRED", "反馈理由不能为空")
    if not (person or "").strip():
        raise StoreError("PERSON_REQUIRED", "反馈必须记录人")
    row = get_candidate(session, candidate_id)
    if row is None:
        raise StoreError("CANDIDATE_NOT_FOUND", f"候选不存在：{candidate_id}")
    fb = DiscoveryFeedback(
        id=_new_id(), candidate_id=candidate_id, kind=kind,
        person=person.strip(), reason=reason.strip(), created_at=utcnow(),
    )
    session.add(fb)
    session.flush()
    return fb


def set_status(
    session: Session, *, candidate_id: str, status: str
) -> DiscoveryCandidate:
    """改候选现状。白名单之外一律拒绝：写进去的状态没人认得，等于丢数据。"""
    allowed = {"NEW", "DEEP_DIVE", "KEPT", "REJECTED", "STRUCTURE_ONLY",
               "SAME_PRODUCT_PENDING"}
    if status not in allowed:
        raise StoreError("UNKNOWN_STATUS", f"未知候选状态：{status}")
    row = get_candidate(session, candidate_id)
    if row is None:
        raise StoreError("CANDIDATE_NOT_FOUND", f"候选不存在：{candidate_id}")
    row.status = status
    session.flush()
    return row


# ------------------------------------------------------------------ 轮次查询


def list_rounds(
    session: Session, *, limit: int = 20, is_fixture: bool | None = None
) -> list[DiscoveryRound]:
    stmt = select(DiscoveryRound)
    if is_fixture is not None:
        stmt = stmt.where(DiscoveryRound.is_fixture.is_(is_fixture))
    stmt = stmt.order_by(DiscoveryRound.started_at.desc())
    return list(session.scalars(stmt.limit(limit)))


def get_round(session: Session, round_id: str) -> DiscoveryRound | None:
    return session.get(DiscoveryRound, round_id)


@dataclass
class PoolStats:
    """候选池概览。"""

    total: int = 0
    identifiable: int = 0
    quarantined: int = 0
    by_status: dict[str, int] = field(default_factory=dict)
    by_tier: dict[str, int] = field(default_factory=dict)
    #: 隔离原因分布。只给一个"隔离 N 条"的数字是**不可处置**的：
    #: 「拿不到视频 ID」（来源没给 / 解析残了）与「不是视频」对应的动作完全不同 ——
    #: 前者要去看解析，后者本来就不用管。因此按原因分开计数。
    by_quarantine_reason: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "identifiable": self.identifiable,
            "quarantined": self.quarantined,
            "by_status": dict(self.by_status),
            "by_tier": dict(self.by_tier),
            "by_quarantine_reason": dict(self.by_quarantine_reason),
        }


def pool_stats(session: Session) -> PoolStats:
    stats = PoolStats()
    stats.total = int(session.scalar(
        select(func.count(DiscoveryCandidate.id))) or 0)
    stats.quarantined = int(session.scalar(
        select(func.count(DiscoveryCandidate.id)).where(
            DiscoveryCandidate.quarantined.is_(True))) or 0)
    stats.identifiable = stats.total - stats.quarantined
    for status, count in session.execute(
        select(DiscoveryCandidate.status, func.count(DiscoveryCandidate.id))
        .group_by(DiscoveryCandidate.status)
    ):
        stats.by_status[str(status)] = int(count)
    for tier, count in session.execute(
        select(DiscoveryCandidate.tier, func.count(DiscoveryCandidate.id))
        .group_by(DiscoveryCandidate.tier)
    ):
        stats.by_tier[str(tier)] = int(count)
    for reason, count in session.execute(
        select(DiscoveryCandidate.quarantine_reason,
               func.count(DiscoveryCandidate.id))
        .where(DiscoveryCandidate.quarantined.is_(True))
        .group_by(DiscoveryCandidate.quarantine_reason)
    ):
        stats.by_quarantine_reason[str(reason or "UNKNOWN")] = int(count)
    return stats


def iter_identifiable(items: Iterable[DiscoveryItem]) -> list[DiscoveryItem]:
    """只保留**可标识的视频**条目（非视频与无身份都排除）。"""
    return [i for i in items if not i.non_video and i.is_identifiable]


# ------------------------------------------------------------ 来源通道（人工维护）


def upsert_channel(
    session: Session,
    *,
    kind: str,
    provider: str,
    channel_id: str | None = None,
    display_name: str | None = None,
    account_id: str | None = None,
    url: str | None = None,
    enabled: bool = True,
    note: str | None = None,
) -> "DiscoveryChannelModel":
    """登记 / 更新一个来源通道。

    ⚠️ **不给 ``account_id`` / ``url`` 也允许入表**。这是刻意的：T12 要求
    "账号只有名称无有效 ID/链接时明确未配置"，如果在这里把无身份的记录拒掉，
    业主就看不到"我填了个名字但没接通"这件事 —— 它会被静默丢掉，而
    「已接通来源」与「写了名字的来源」在界面上就再也分不开了。
    """
    row = session.get(DiscoveryChannelModel, channel_id) if channel_id else None
    if row is None:
        row = DiscoveryChannelModel(id=channel_id or _new_id(), kind=kind,
                                    provider=provider)
        session.add(row)
    row.kind = kind
    row.provider = provider
    row.display_name = display_name
    row.account_id = account_id
    row.url = url
    row.enabled = enabled
    row.note = note
    row.updated_at = utcnow()
    session.flush()
    return row


def list_channels(session: Session) -> list["DiscoveryChannelModel"]:
    return list(session.scalars(
        select(DiscoveryChannelModel).order_by(
            DiscoveryChannelModel.kind, DiscoveryChannelModel.id)
    ))


def record_channel_diagnosis(
    session: Session,
    channel_id: str,
    *,
    status: DiscoveryStatus | str,
    failure_reason: str | None = None,
    checked_at: Any = None,
) -> "DiscoveryChannelModel | None":
    """把一次诊断结果写回通道（登录失效 / 限流 / 结构变化都要留痕）。"""
    row = session.get(DiscoveryChannelModel, channel_id)
    if row is None:
        return None
    row.last_status = status.value if isinstance(status, DiscoveryStatus) else str(status)
    row.failure_reason = failure_reason
    row.last_checked_at = checked_at or utcnow()
    row.updated_at = utcnow()
    session.flush()
    return row


# ------------------------------------------------------------ 能力健康


def record_capability_health(
    session: Session,
    entries: Iterable[Any],
    *,
    round_id: str | None = None,
) -> int:
    """记录一组能力健康条目（**追加**，不覆盖历史）。

    为什么保留历史而不是只留最新值：一次 ``OK`` 与一次 ``AUTH_REQUIRED``
    交替出现，本身就是"登录在反复失效"的证据。只存最新值会把这条线索抹掉。
    """
    n = 0
    for entry in entries:
        cap = getattr(entry, "capability", None)
        status = getattr(entry, "status", None)
        session.add(DiscoveryCapabilityHealthModel(
            id=_new_id(),
            provider=str(getattr(entry, "provider", "") or ""),
            provider_version=getattr(entry, "provider_version", None),
            capability=cap.value if hasattr(cap, "value") else str(cap),
            status=status.value if hasattr(status, "value") else str(status),
            configured=bool(getattr(entry, "configured", True)),
            usable=bool(getattr(entry, "usable", False)),
            verify_query=getattr(entry, "verify_query", None),
            returned_fields=list(getattr(entry, "returned_fields", []) or []),
            failure_reason=getattr(entry, "failure_reason", None),
            blocked_by=getattr(entry, "blocked_by", None),
            is_fixture=bool(getattr(entry, "is_fixture", False)),
            round_id=round_id,
            verified_at=getattr(entry, "last_verified_at", None) or utcnow(),
        ))
        n += 1
    session.flush()
    return n


def latest_capability_health(
    session: Session, *, provider: str | None = None
) -> list["DiscoveryCapabilityHealthModel"]:
    """每个能力取**最新一条**。

    ⚠️ 不用 ``max(id)`` 取最新：``id`` 是 UUID（字符串），字典序与时间无关，
    ``max(id)`` 拿到的是"字母最大的那条"，与"最近验证的那条"毫无关系。
    这里的做法是**按 ``verified_at`` 排序后逐能力取首条**。
    """
    stmt = select(DiscoveryCapabilityHealthModel).order_by(
        DiscoveryCapabilityHealthModel.verified_at.desc(),
        DiscoveryCapabilityHealthModel.id.desc(),
    )
    if provider:
        stmt = stmt.where(DiscoveryCapabilityHealthModel.provider == provider)
    seen: dict[str, Any] = {}
    for row in session.scalars(stmt):
        seen.setdefault(row.capability, row)
    return list(seen.values())
