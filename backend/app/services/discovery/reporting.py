"""来源健康与候选池报告的**单一**装配器（P3.2；验收 T10–T14）。

为什么单独一个模块、而且只有一个入口
------------------------------------
P2 的实测教训是"同一语义的回报体各写各的，必有一处漏字段"，后果是前端整体
覆盖状态后把开关**显示反**。这里的回报体会同时被 API、报告与前端消费，
所以装配只允许有一条路径 —— 每个字段都在这里出现且只出现一次。

三条不可动摇的口径
------------------
1. **"自动发现可用"以实测为准，且排除夹具**（T10 关卡原文："必须存在至少一个
   真实自动发现返回样本的证据，才可宣布自动发现可用；夹具只证明内部处理正确"）。
   本模块因此把"证据"独立算一次：`evidence.rounds_with_real_samples`。
2. **没测 ≠ 不可用**。矩阵里缺失的能力进 ``unprobed``，不写成失败 ——
   否则一次被跳过的探测会被读成一次能力故障（``CapabilityMatrix.unprobed``）。
3. **未知不补零**（契约 §5）。指标缺失就是 ``None``，覆盖率与归一化分分开报。
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...models import (
    DiscoveryCandidate,
    DiscoveryChannel as DiscoveryChannelModel,
    DiscoveryOccurrence,
    DiscoveryRound,
    ResearchTask,
)
from . import store
from .channels import (
    ChannelKind,
    ChannelRegistry,
    SourceChannel,
    health_from_channel,
    implicit_search_channel,
)
from .contracts import (
    COLLECTION_CAPABILITIES,
    CapabilityHealth,
    DiscoveryCapability,
    DiscoveryStatus,
)
from .douyin import DECLARED_CAPABILITIES, PROVIDER_NAME, PROVIDER_VERSION
from .provider import CapabilityMatrix, auto_discovery_available


def _cap(value: Any) -> DiscoveryCapability | None:
    try:
        return DiscoveryCapability(value)
    except (ValueError, TypeError):
        return None


def _status(value: Any) -> DiscoveryStatus:
    try:
        return DiscoveryStatus(value)
    except (ValueError, TypeError):
        return DiscoveryStatus.UNKNOWN_EMPTY


def source_channels(session: Session) -> list[SourceChannel]:
    """把人工维护列表（含"只有名字"的记录）转成通道对象。

    ⚠️ 不在这里过滤"未配置"的记录：T12 要求把"只有名称、无有效 ID/链接"
    明确显示为未配置，过滤掉就等于把这件事从界面上藏起来。
    """
    out: list[SourceChannel] = []
    rows = store.list_channels(session)
    # 关键词搜索是平台内置通道，不需要人工维护身份；清单里没有显式登记
    # ``kind=SEARCH`` 时补上它，否则一个空的维护清单会被读成"自动来源全不可用"。
    if not any(r.kind == ChannelKind.SEARCH.value for r in rows):
        out.append(implicit_search_channel(PROVIDER_NAME))
    for row in rows:
        out.append(SourceChannel(
            channel_id=row.id,
            kind=ChannelKind(row.kind),
            provider=row.provider,
            display_name=row.display_name,
            account_id=row.account_id,
            url=row.url,
            enabled=bool(row.enabled),
            note=row.note,
            status=_status(row.last_status) if row.last_status else None,
            failure_reason=row.failure_reason,
            last_checked_at=row.last_checked_at,
        ))
    return out


def channel_registry(session: Session) -> ChannelRegistry:
    return ChannelRegistry(channels=source_channels(session))


def capability_matrix(
    session: Session,
    *,
    declared: Mapping[DiscoveryCapability, bool] | None = None,
) -> CapabilityMatrix:
    """从落库的健康条目重建矩阵（每个能力取最新一条）。"""
    matrix = CapabilityMatrix(
        provider=PROVIDER_NAME,
        provider_version=PROVIDER_VERSION,
        declared=dict(declared or DECLARED_CAPABILITIES),
    )
    for row in store.latest_capability_health(session):
        cap = _cap(row.capability)
        if cap is None:
            continue
        matrix.add(CapabilityHealth(
            capability=cap,
            status=_status(row.status),
            provider=row.provider,
            provider_version=row.provider_version,
            configured=bool(row.configured),
            last_verified_at=row.verified_at,
            verify_query=row.verify_query,
            returned_fields=list(row.returned_fields or []),
            failure_reason=row.failure_reason,
            blocked_by=row.blocked_by,
            is_fixture=bool(row.is_fixture),
        ))
    return matrix


def real_sample_evidence(session: Session) -> dict[str, Any]:
    """**真实**（非夹具）自动发现样本的证据。

    与矩阵分开算：矩阵回答"四种能力现在能不能用"，这里回答"到底有没有真的
    取到过东西"。两者都要有，因为矩阵可以全是 ``OK`` 却一条样本都没有
    （能力通、返回空），那时宣布"自动发现可用"是没有依据的。

    ⚠️ **不读轮次行上的计数字段**。``DiscoveryRound.discovered_count`` /
    ``independent_sample_count`` 是**全池口径**（"本轮结束时池子里有多少"，
    见 ``test_round_summary_numbers_come_from_the_database``），不是"本轮取到了
    什么"。拿它判"本轮有真实样本"，会让一个**什么都没找到**的轮次因为池子里
    有历史数据而自报有样本 —— 于是 ``auto_discovery_available`` 被历史数据顶真。
    这里改为**从命中记录反查**：本轮写入的 ``discovery_occurrences`` 里，
    有多少条挂在本轮、且挂在**可标识**（非隔离）的候选上。
    """
    stmt = (
        select(
            DiscoveryRound.id,
            func.count(func.distinct(DiscoveryOccurrence.candidate_id)),
        )
        .join(DiscoveryOccurrence, DiscoveryOccurrence.round_id == DiscoveryRound.id)
        .join(DiscoveryCandidate, DiscoveryCandidate.id == DiscoveryOccurrence.candidate_id)
        .where(DiscoveryRound.is_fixture.is_(False))
        .where(DiscoveryCandidate.quarantined.is_(False))
        .group_by(DiscoveryRound.id, DiscoveryRound.started_at)
        .order_by(DiscoveryRound.started_at.desc())
    )
    rows = [(rid, int(n)) for rid, n in session.execute(stmt) if int(n) > 0]
    latest = rows[0] if rows else None
    return {
        "rounds_with_real_samples": len(rows),
        "latest_round_id": latest[0] if latest else None,
        "latest_sample_count": latest[1] if latest else 0,
        "has_real_samples": bool(rows),
        "note": (
            "夹具轮次与「能力通但返回空」都不计入这里"
            if rows else
            "尚无真实（非夹具）自动发现样本 —— 此时不得宣布自动发现可用"
        ),
    }


def _research_summary(session: Session) -> dict[str, Any]:
    """待研究任务是否被保留（T12："无可用来源时保留待研究任务"）。

    降级决策里 ``research_task_kept`` 恒为真，那是**声明**；这里给的是
    库里**实际**还剩多少条未完成任务，两者一起看才能证明任务真的没丢。
    """
    total = int(session.scalar(select(func.count(ResearchTask.id))) or 0)
    open_like = int(session.scalar(
        select(func.count(ResearchTask.id)).where(
            ResearchTask.status.notin_(["DONE", "CANCELLED"]))
    ) or 0)
    return {"total": total, "open": open_like}


def pool_summary(session: Session) -> dict[str, Any]:
    stats = store.pool_stats(session)
    return stats.as_dict()


def health_report(session: Session) -> dict[str, Any]:
    """来源健康总报告（T10 四能力矩阵 / T12 降级决策 / 候选池概览）。

    这是**唯一**的装配入口：API、报告脚本、前端都消费它的输出。
    """
    matrix = capability_matrix(session)
    registry = channel_registry(session)
    decision = registry.decide()
    evidence = real_sample_evidence(session)

    matrix_view = matrix.as_dict()
    # "内部处理正确"与"自动发现可用"是两件事，必须分开报：
    #   ① internal_ok —— 至少一个能力实测状态可用。**含夹具**，只说明我们的
    #      解析/分类/落库这条链路是通的（关卡原文："夹具只证明内部处理正确"）。
    #   ② auto_discovery_available —— 还必须**有真实（非夹具）样本**。
    #      少了 ②，"能力探测 200 ⇒ 可用"就会顶替"真的取到过东西"。
    internal_ok = any(h.usable for h in matrix.health.values())
    matrix_view["auto_discovery_available"] = bool(
        matrix_view["auto_discovery_available"] and evidence["has_real_samples"]
    )

    return {
        "provider": PROVIDER_NAME,
        "provider_version": PROVIDER_VERSION,
        "capabilities": matrix_view["capabilities"],
        "declared": matrix_view["declared"],
        "usable": matrix_view["usable"],
        "unprobed": matrix_view["unprobed"],
        "declaration_mismatches": matrix_view["declaration_mismatches"],
        #: 至少一个能力实测可用（含夹具）—— 只证明内部处理正确
        "internal_ok": internal_ok,
        #: 真实样本 + 能力实测都成立；**这才是**可以宣布"自动发现可用"的依据
        "auto_discovery_available": matrix_view["auto_discovery_available"],
        "evidence": evidence,
        "channels": registry.as_dict(),
        "degrade": decision.as_dict(),
        "research": _research_summary(session),
        "pool": pool_summary(session),
    }


def candidate_view(
    session: Session,
    candidate: DiscoveryCandidate,
    *,
    with_occurrences: bool = False,
    with_feedback: bool = False,
) -> dict[str, Any]:
    """候选的单条视图：分**基础字段**与**可解释性**两组。

    T14 要求"页面同时显示分数和覆盖率"，因此 ``adaptation`` 与 ``coverage``
    在这里必须并列出现，任何一个都不能被折进另一个。
    """
    view = candidate.to_dict()
    view["why_recommended"] = (candidate.explainability or {}).get("why") or []
    view["missing_evidence"] = (candidate.explainability or {}).get("missing_evidence") or []
    view["sample_kind"] = (candidate.explainability or {}).get("sample_kind")

    #: 字段覆盖率：本次采集**实际拿到**的字段占期望字段的比例。
    #: ⚠️ 原来只读 ``coverage["coverage_ratio"]``，而生产过程**没有任何一处写它**
    #: （``round.py`` 只往 ``explainability`` 里写同名键）⇒ 这个字段在生产路径上
    #: 恒为 ``null``，界面会一直显示「—」而没人发现。改为**由 requested/received
    #: 现算**，显式给了值才用它。``requested == 0``（没有视频样本）时如实返回
    #: ``None`` —— 那不是"覆盖率 0%"，是"没有可统计的样本"。
    cov = candidate.coverage or {}
    ratio = cov.get("coverage_ratio")
    if ratio is None and int(cov.get("requested") or 0) > 0:
        ratio = round(int(cov.get("received") or 0) / int(cov["requested"]), 4)
    view["coverage_ratio"] = ratio
    #: 适配覆盖率：**评分维度**里有证据的比例。与上面的字段覆盖率是**两个数**，
    #: 顶层各给一个键，界面不必去猜该读哪个（T14）。
    view["adaptation_coverage"] = cov.get("adaptation_coverage")
    view["unknown_dimensions"] = list(cov.get("unknown_dimensions") or [])
    if with_occurrences:
        view["occurrences"] = [o.to_dict() for o in store.list_occurrences(session, candidate.id)]
    if with_feedback:
        view["feedback"] = [f.to_dict() for f in store.list_feedback(session, candidate.id)]
    return view


def candidates_view(
    session: Session, rows: Sequence[DiscoveryCandidate]
) -> dict[str, Any]:
    """列表视图。**带出总数与隔离数** —— 只给一页数据会让界面没法自证"看见了全部"。"""
    stats = store.pool_stats(session)
    return {
        "items": [candidate_view(session, r) for r in rows],
        "count": len(rows),
        "pool": stats.as_dict(),
    }


__all__ = [
    "CAPABILITY_ORDER",
    "candidate_view",
    "candidates_view",
    "capability_matrix",
    "channel_registry",
    "health_report",
    "pool_summary",
    "real_sample_evidence",
    "source_channels",
]
