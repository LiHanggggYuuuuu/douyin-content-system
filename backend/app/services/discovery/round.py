"""一轮发现的编排：计划 → 采集 → 落库 → 评分 → 配额（P3.1/P3.2；T13–T15）。

这个模块只做**编排**，规则本体都在别处：
``query_plan`` 生成查询、``provider`` 定预算与停止原因、``store`` 负责幂等落库、
``scoring``/``percentile``/``quota`` 负责判断。这样每一段的规则都能被单独测，
也不会出现"同一条规则在两个地方各写一遍、改了一处漏一处"。

四条写在这里、且**不允许下游绕过**的口径
----------------------------------------
1. **降级先于采集**（T12）。来源全不可用时**一个网络请求都不发**，
   轮次直接记 ``DEGRADED`` 并保留待研究任务 —— 不能先打一通请求再说"反正都失败了"。
2. **预算在发起请求前检查**（T13）。每查询 30 样本、每轮 10 查询是**上限**，
   到了就收尾（``BUDGET_EXHAUSTED``），不是为了凑满。
3. **未知不补零**（契约 §5）。评分只吃调用方明确给出的维度；没给就是未知，
   覆盖率随之下降，档位退到 ``INSUFFICIENT_COVERAGE``，而不是悄悄按 0 分算。
4. **本模块不取数**。``provider`` 由调用方注入，测试用夹具、生产用真实桥接，
   两者走的是同一条编排路径 —— 免得"夹具跑通的路径"和"生产跑的路径"不是一条。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import DiscoveryCandidate
from . import store
from .channels import ChannelRegistry, DegradeMode, implicit_search_channel
from .contracts import DiscoveryStatus, utcnow
from .percentile import (
    Band,
    Comparable,
    compare_performance,
    author_baseline,
    bucket_of as age_bucket_of,
)
from .provider import BudgetExhausted, RoundBudget, StopReasons
from .query_plan import Budget, QueryPlan, build_plan
from .quota import Bucket, CandidateRef, QuotaResult, SourcePriority, select_deep_dive
from .scoring import (
    AdaptationScore,
    ScoreStage,
    compute_adaptation,
    explain,
)

#: 通道名（写进命中记录，D-04 要能追出"是哪条路发现的"）
CHANNEL_SEARCH = "search"
CHANNEL_AUTHOR = "author"
CHANNEL_MANUAL = "manual"

#: 评估输入：``(platform, platform_video_id) -> {维度名: 分数或 DimensionScore}``
Assessments = Mapping[tuple[str, str], Mapping[str, Any]]


def _key(platform: str | None, video_id: str | None) -> tuple[str, str] | None:
    if not platform or not video_id:
        return None
    return (platform.lower(), video_id)


@dataclass
class RoundOutcome:
    """一轮的**完整**回报：做成了什么、没做成什么，分开写。"""

    round_id: str
    mode: str
    status: str
    plan: dict[str, Any] = field(default_factory=dict)
    degrade: dict[str, Any] = field(default_factory=dict)
    budget: dict[str, Any] = field(default_factory=dict)
    #: 各通道的实测结果（通道名 → {status, count, stop_reason}）
    channels: dict[str, dict[str, Any]] = field(default_factory=dict)
    persist: dict[str, Any] = field(default_factory=dict)
    scoring: dict[str, Any] = field(default_factory=dict)
    quota: dict[str, Any] = field(default_factory=dict)
    stop_reason: str | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "round_id": self.round_id,
            "mode": self.mode,
            "status": self.status,
            "plan": dict(self.plan),
            "degrade": dict(self.degrade),
            "budget": dict(self.budget),
            "channels": {k: dict(v) for k, v in self.channels.items()},
            "persist": dict(self.persist),
            "scoring": dict(self.scoring),
            "quota": dict(self.quota),
            "stop_reason": self.stop_reason,
            "notes": list(self.notes),
        }


# ------------------------------------------------------------------ 采集


def _collect(
    provider: Any,
    plan: QueryPlan,
    *,
    author_ids: Sequence[str],
    budget: RoundBudget,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], str | None, list[str]]:
    """按计划发起采集。返回 ``(通道→页面, 通道回报, 停止原因, 备注)``。"""
    pages: dict[str, Any] = {}
    channels: dict[str, dict[str, Any]] = {}
    notes: list[str] = []

    for query in plan.queries:
        try:
            limit = budget.reserve_query()
        except BudgetExhausted as exc:
            notes.append(f"预算用尽，剩余查询未发起：{exc}")
            break
        page = provider.search(query.text, limit=limit)
        name = f"{CHANNEL_SEARCH}:{query.text}"
        # ⚠️ 契约"每查询最多 30 个样本"由**这里**强制，不能只靠请求参数：
        # ``limit`` 只是我们向来源要多少，来源完全可以给更多（实测一页返回过
        # 50+ 条）。不裁剪就等于把"上限"交给来源决定。
        raw_count = len(page.items)
        page.items = budget.clamp_page(page.items)
        pages[name] = page
        channels[name] = {
            "kind": CHANNEL_SEARCH, "query": query.text,
            "status": page.status.value, "count": len(page.items),
            "returned_count": raw_count,
            "truncated": raw_count > len(page.items),
            "created_by": query.origin.value if hasattr(query.origin, "value") else str(query.origin),
            "priority": int(query.priority) if query.priority is not None else None,
        }
        if page.status not in (DiscoveryStatus.OK, DiscoveryStatus.OK_EMPTY,
                               DiscoveryStatus.PARTIAL):
            notes.append(f"搜索「{query.text}」返回 {page.status.value}，本轮按原样记录")

    for author_id in author_ids:
        if budget.exhausted or budget.cancelled:
            notes.append("预算用尽，剩余对标账号未发起")
            break
        page = provider.list_author(author_id)
        name = f"{CHANNEL_AUTHOR}:{author_id}"
        pages[name] = page
        channels[name] = {
            "kind": CHANNEL_AUTHOR, "author_id": author_id,
            "status": page.status.value, "count": len(page.items),
        }

    return pages, channels, budget.stop_reason(), notes


def run_round(
    session: Session,
    provider: Any,
    *,
    registry: ChannelRegistry | None = None,
    product_names: Iterable[str] = (),
    category_synonyms: Iterable[str] = (),
    owner_styles: Iterable[str] = (),
    shootable_problems: Iterable[str] = (),
    author_ids: Sequence[str] = (),
    manual_pages: Mapping[str, Any] | None = None,
    budget: Budget | None = None,
    assessments: Assessments | None = None,
    category_key: str | None = None,
    now: datetime | None = None,
    job_id: str | None = None,
) -> RoundOutcome:
    """跑一轮发现。

    ``manual_pages`` 是人工导入的参考片（T12 的兜底通道）：即使自动来源全挂，
    它也能让后续模块继续 —— 但**不会**让 ``auto_discovery_available`` 变成真，
    因为人工导入不是自动发现。
    """
    if registry is None:
        # 没有显式来源清单时，唯一默认可用的自动来源是**平台关键词搜索**
        # （它不需要账号身份）。对标账号必须由人工维护，不会凭空出现（T12）。
        registry = ChannelRegistry(channels=[implicit_search_channel(
            str(getattr(provider, "name", "douyin")))])
    reg = registry
    decision = reg.decide()
    is_fixture = bool(getattr(provider, "is_fixture", lambda: False)())
    plan = build_plan(
        product_names=product_names,
        category_synonyms=category_synonyms,
        owner_styles=owner_styles,
        shootable_problems=shootable_problems,
        budget=budget,
    )

    round_row = store.create_round(
        session,
        queries=[q.text for q in plan.queries],
        provider=str(getattr(provider, "name", "")),
        provider_version=str(getattr(provider, "version", "")),
        is_fixture=is_fixture,
        mode=decision.mode.value,
        degrade=decision.as_dict(),
        degrade_reason=decision.reason,
        job_id=job_id,
        note="；".join(plan.notes[:2]),
    )

    pages: dict[str, Any] = dict(manual_pages or {})
    channels: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    stop_reason: str | None = None
    rbudget = RoundBudget(
        max_queries=plan.budget.max_queries,
        per_query_limit=plan.budget.per_query_limit,
    )

    if decision.mode is DegradeMode.MANUAL_ONLY:
        # T12：来源全不可用 ⇒ **一个请求都不发**，保留待研究任务。
        stop_reason = None
        notes.append(
            f"自动来源全部不可用（{decision.reason}），本轮未发起任何自动请求；"
            f"下一步：{decision.next_step}"
        )
    else:
        if manual_pages:
            notes.append("本轮同时接受了人工导入的参考片（兜底通道）")
        collected, channels, stop_reason, cnotes = _collect(
            provider, plan, author_ids=author_ids, budget=rbudget,
        )
        pages.update(collected)
        notes.extend(cnotes)

    outcome = store.persist_pages(
        session, pages=pages, round_row=round_row,
        stop_reason=stop_reason,
    )
    round_row.mode = decision.mode.value
    round_row.status = (
        store.ROUND_DEGRADED if decision.mode is DegradeMode.MANUAL_ONLY
        else store.ROUND_DONE
    )
    if decision.mode is DegradeMode.MANUAL_ONLY:
        round_row.note = (round_row.note or "") + "｜降级：人工导入兜底"
    session.flush()

    scoring_view = score_round(
        session, round_id=round_row.id,
        assessments=assessments or {}, category_key=category_key, now=now,
    )
    quota_view = select_deep_dive_for_round(session, round_id=round_row.id)

    return RoundOutcome(
        round_id=round_row.id,
        mode=decision.mode.value,
        status=round_row.status,
        plan=plan.as_dict(),
        degrade=decision.as_dict(),
        budget=rbudget.as_dict(),
        channels=channels,
        persist=outcome.as_dict(),
        scoring=scoring_view,
        quota=quota_view,
        stop_reason=stop_reason,
        notes=notes,
    )


# ------------------------------------------------------------------ 评分


def _age_days(published_at: datetime | None, now: datetime) -> float | None:
    if published_at is None:
        return None
    delta = now - published_at
    return round(delta.total_seconds() / 86400.0, 3)


def score_round(
    session: Session,
    *,
    round_id: str,
    assessments: Assessments,
    category_key: str | None = None,
    stage: ScoreStage = ScoreStage.COARSE,
    now: datetime | None = None,
    author_threshold: int = 10,
) -> dict[str, Any]:
    """给本轮候选算适配分、覆盖率、表现分档与可解释性，并落库。

    ``assessments`` 只包含**明确知道**的维度（``None`` 也会被当成未知）。
    未知维度让覆盖率下降，从而档位退回 ``INSUFFICIENT_COVERAGE`` —— 这是刻意的：
    "只看到一项且恰好满分"不该被当成高置信候选（T14 的样本乙）。
    """
    moment = now or utcnow()
    rows = list(session.scalars(
        select(DiscoveryCandidate).where(
            DiscoveryCandidate.first_round_id == round_id)
    ))
    comparable: list[Comparable] = []
    for row in rows:
        comparable.append(Comparable(
            platform_video_id=row.platform_video_id or row.id,
            like_count=row.like_count,
            age_days=_age_days(row.published_at, moment),
            category_key=category_key,
        ))

    tiers: dict[str, int] = {}
    bands: dict[str, int] = {}
    scored = 0
    for row in rows:
        key = _key(row.platform, row.platform_video_id)
        dims = dict(assessments.get(key, {})) if key else {}
        score: AdaptationScore = compute_adaptation(dims, stage=stage)
        row.adaptation = score.as_dict()
        # 覆盖率与适配分是**一对**数：T14 要求页面同时显示，谁也不许顶替谁
        row.coverage = {
            **(row.coverage or {}),
            "adaptation_coverage": score.coverage,
            "known_max": score.known_max,
            "unknown_dimensions": list(score.unknown_dimensions),
            "score_stage": stage.value,
        }
        row.tier = score.tier.value
        tiers[score.tier.value] = tiers.get(score.tier.value, 0) + 1
        if score.known_max:
            scored += 1

        target = Comparable(
            platform_video_id=row.platform_video_id or row.id,
            like_count=row.like_count,
            age_days=_age_days(row.published_at, moment),
            category_key=category_key,
        )
        band = compare_performance(target, comparable)
        row.performance = band.as_dict()
        bands[band.band.value] = bands.get(band.band.value, 0) + 1

        row.explainability = {
            "why": explain(score),
            "missing_evidence": list(score.unknown_dimensions),
            # 文案只用"高互动候选"，不升级成"爆款"（D-03 明确要求）
            "sample_kind": "HOT_CANDIDATE" if band.band is Band.HIGH
            else ("MANUAL_TRIAL" if band.band is Band.UNVERIFIED else "NORMAL"),
            "band_label": band.label,
            "band_reason": band.reason,
            "coverage_ratio": score.coverage,
        }

    session.flush()
    return {
        "round_id": round_id,
        "candidates": len(rows),
        "scored_with_known_dimensions": scored,
        "by_tier": tiers,
        "by_band": bands,
        "stage": stage.value,
        "note": (
            "覆盖不足的候选不进优先池；未知维度按未知计，未按 0 分算"
        ),
    }


# ------------------------------------------------------------------ 深拆配额


def select_deep_dive_for_round(
    session: Session, *, round_id: str
) -> dict[str, Any]:
    """按 6/2/2 选本轮深拆批次并写回 ``deep_dive_bucket``。

    不足**留空缺**，不跨桶挪用、不按作者突破硬凑（T13）。
    """
    rows = list(session.scalars(
        select(DiscoveryCandidate).where(
            DiscoveryCandidate.first_round_id == round_id)
    ))
    refs: list[CandidateRef] = []
    by_id: dict[str, DiscoveryCandidate] = {}
    for row in rows:
        refs.append(CandidateRef(
            candidate_id=row.id,
            adaptation_normalized=(row.adaptation or {}).get("normalized"),
            coverage=float((row.adaptation or {}).get("coverage") or 0.0),
            band=_band_of(row),
            author_id=row.author_id,
            source_priority=SourcePriority.CATEGORY_EXPLORE,
            in_pending_review=row.status == "SAME_PRODUCT_PENDING",
            owner_kept=row.status == "KEPT",
        ))
        by_id[row.id] = row

    result: QuotaResult = select_deep_dive(refs)
    # ⚠️ 桶名取自枚举（``priority``/``control``/``explore``，**小写**），
    # 不能手写大写字符串：那会让 ``by_bucket`` 取不到键，于是所有候选的
    # ``deep_dive_bucket`` 都是空 —— 一个**静默失效**（不报错、只是什么都没写）。
    for bucket in Bucket:
        for cid in result.by_bucket.get(bucket.value, []):
            by_id[cid].deep_dive_bucket = bucket.name
    session.flush()
    view = result.as_dict()
    view["round_id"] = round_id
    return view


def _band_of(row: DiscoveryCandidate) -> Band:
    try:
        return Band((row.performance or {}).get("band") or "UNVERIFIED")
    except ValueError:  # pragma: no cover - 落库值受控，兜底只为不中断整轮
        return Band.UNVERIFIED


# ------------------------------------------------------------------ 作者基线


def author_baselines(
    session: Session, *, author_ids: Sequence[str], now: datetime | None = None
) -> dict[str, Any]:
    """按作者算基线（T15：作者基线分别为 9 和 10 条时结论不同）。

    少于 ``MIN_AUTHOR_OBSERVATIONS`` 一律"样本不足"，不给结论 ——
    "这个作者平时 5 千赞"这种话，在只有 9 条观察时是不该说出口的。
    """
    moment = now or utcnow()
    out: dict[str, Any] = {}
    for author_id in author_ids:
        rows = list(session.scalars(
            select(DiscoveryCandidate).where(
                DiscoveryCandidate.author_id == author_id)
        ))
        observations = [
            Comparable(platform_video_id=r.platform_video_id or r.id,
                       like_count=r.like_count,
                       age_days=_age_days(r.published_at, moment))
            for r in rows if r.like_count is not None
        ]
        baseline = author_baseline(author_id, observations)
        out[author_id] = baseline.as_dict()
    return out


__all__ = [
    "CHANNEL_AUTHOR",
    "CHANNEL_MANUAL",
    "CHANNEL_SEARCH",
    "RoundOutcome",
    "age_bucket_of",
    "author_baselines",
    "run_round",
    "score_round",
    "select_deep_dive_for_round",
]
