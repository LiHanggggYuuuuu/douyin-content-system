"""每轮深拆配额选择（主 PRD §6 D-03；验收 T13）。

规则原文
--------
- 默认每轮**最多 10 个查询、每查询 30 个候选、最多 10 条深拆**；
  上限是**资源预算**而非必须凑足数量。
- 配额：**6 条**"适配优先且表现较强"、**2 条**"适配但普通表现的对照"、
  **2 条**探索。**不足则空缺**，用户可手动补选。
- 同一作者原则上**不超过 3 条**；专门作者研究可突破但标"作者案例"，
  不据此形成通用模板。
- 待审核库**不逐条自动跑深拆**。

两个反直觉但必须遵守的点
------------------------
1. **不足就空缺，不跨桶挪用**。某桶候选不够时，不能把别的桶的塞进来凑满 10 条 ——
   6/2/2 的意义正是保证"有对照、有探索"，挪用会让批次结构失真。
2. **单个作者上限优先于凑满**。宁可少选，也不让一个作者占掉半个批次。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Sequence

from .percentile import Band

class Bucket(str, Enum):
    PRIORITY = "priority"  # 适配优先且表现较强
    CONTROL = "control"  # 适配但普通表现的对照
    EXPLORE = "explore"  # 探索


#: 每轮深拆总上限（资源预算，非目标）
DEEP_DIVE_LIMIT: int = 10

#: 每查询候选上限（D-02）
PER_QUERY_LIMIT: int = 30

#: 每轮查询上限（D-02）
MAX_QUERIES: int = 10

#: 配额三桶：(桶, 条数)
QUOTA: tuple[tuple[Bucket, int], ...] = (
    (Bucket.PRIORITY, 6),
    (Bucket.CONTROL, 2),
    (Bucket.EXPLORE, 2),
)

#: 单作者默认上限
MAX_PER_AUTHOR: int = 3


class SourcePriority(int, Enum):
    """D-02 的任务优先级：已明确的生产商品 > 用户点选的验证商品 > 品类探索。"""

    PRODUCTION_PRODUCT = 0  # 已明确的生产商品
    OWNER_PICKED = 1  # 用户点选的验证商品
    CATEGORY_EXPLORE = 2  # 品类探索


@dataclass
class CandidateRef:
    """参与配额选择的候选（只带选择所需字段，便于测试）。"""

    candidate_id: str
    #: 归一化适配分（None = 无法评估）
    adaptation_normalized: float | None = None
    #: 证据覆盖率
    coverage: float = 0.0
    #: 表现分档
    band: Band = Band.UNVERIFIED
    author_id: str | None = None
    #: 任务优先级（越小越优先）
    source_priority: SourcePriority = SourcePriority.CATEGORY_EXPLORE
    #: 是否被待审核库引用（待审核库不自动跑深拆）
    in_pending_review: bool = False
    #: 店主手动保留（需记录原因）
    owner_kept: bool = False
    note: str | None = None


def bucket_of(c: CandidateRef) -> Bucket | None:
    """把候选分到 6/2/2 的某一桶。``None`` = 不参与自动配额。"""
    if c.in_pending_review:
        return None
    if c.adaptation_normalized is None or c.coverage < 60.0:
        return None
    if c.adaptation_normalized >= 70.0:
        # 适配优先：表现强 → priority；表现普通 → control（对照）
        return Bucket.PRIORITY if c.band is Band.HIGH else Bucket.CONTROL
    if c.adaptation_normalized >= 60.0:
        return Bucket.EXPLORE
    return None


@dataclass
class QuotaResult:
    selected: list[CandidateRef] = field(default_factory=list)
    by_bucket: dict[str, list[str]] = field(default_factory=dict)
    unfilled: dict[str, int] = field(default_factory=dict)
    skipped_author_cap: list[str] = field(default_factory=list)
    skipped_pending_review: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "selected": [c.candidate_id for c in self.selected],
            "by_bucket": {k: list(v) for k, v in self.by_bucket.items()},
            "unfilled": dict(self.unfilled),
            "skipped_author_cap": list(self.skipped_author_cap),
            "skipped_pending_review": list(self.skipped_pending_review),
            "notes": list(self.notes),
            "total": len(self.selected),
        }


def _sort_key(c: CandidateRef) -> tuple:
    """桶内排序：任务优先级 → 适配分高 → 覆盖率 → id 稳定。"""
    return (
        int(c.source_priority),
        -(c.adaptation_normalized or 0.0),
        -c.coverage,
        c.candidate_id,
    )


def select_deep_dive(
    candidates: Iterable[CandidateRef],
    *,
    allow_author_breakthrough: bool = False,
    max_per_author: int = MAX_PER_AUTHOR,
    limit: int = DEEP_DIVE_LIMIT,
) -> QuotaResult:
    """按 6/2/2 选深拆批次。不足**留空缺**，不挪用。"""
    cands = list(candidates)
    result = QuotaResult()
    counts: dict[str, int] = {b.value: 0 for b, _ in QUOTA}
    result.by_bucket = {b.value: [] for b, _ in QUOTA}

    # 待审核库引用的一律不自动深拆（D-02）
    usable: list[CandidateRef] = []
    for c in cands:
        if c.in_pending_review:
            result.skipped_pending_review.append(c.candidate_id)
            continue
        usable.append(c)

    for bucket, quota in QUOTA:
        pool = sorted(
            (c for c in usable if bucket_of(c) is bucket), key=_sort_key
        )
        for c in pool:
            if counts[bucket.value] >= quota:
                break
            if len(result.selected) >= limit:
                break
            if c.author_id and not allow_author_breakthrough:
                used = sum(
                    1 for s in result.selected if s.author_id == c.author_id
                )
                if used >= max_per_author:
                    result.skipped_author_cap.append(c.candidate_id)
                    continue
            result.selected.append(c)
            result.by_bucket[bucket.value].append(c.candidate_id)
            counts[bucket.value] += 1

        unfilled = quota - counts[bucket.value]
        if unfilled > 0:
            result.unfilled[bucket.value] = unfilled
            result.notes.append(
                f"{bucket.value} 桶只选到 {counts[bucket.value]}/{quota} 条，"
                f"缺 {unfilled} 条**留空缺**（不跨桶挪用）"
            )

    if allow_author_breakthrough:
        result.notes.append("启用作者突破：相关条目应标注为「作者案例」，不据此形成通用模板")
    return result


def manual_add(
    result: QuotaResult,
    candidate: CandidateRef,
    *,
    reason: str,
    limit: int = DEEP_DIVE_LIMIT,
) -> QuotaResult:
    """店主手动补选（D-03：可手动保留，**需记录原因**）。"""
    if not reason or not reason.strip():
        raise ValueError("手动补选必须记录原因")
    if len(result.selected) >= limit:
        result.notes.append(f"已达深拆上限 {limit}，{candidate.candidate_id} 未加入")
        return result
    if any(s.candidate_id == candidate.candidate_id for s in result.selected):
        result.notes.append(f"{candidate.candidate_id} 已在批次内，跳过")
        return result
    candidate.note = reason
    result.selected.append(candidate)
    result.by_bucket.setdefault("manual", []).append(candidate.candidate_id)
    result.notes.append(f"手动补选 {candidate.candidate_id}：{reason}")
    return result


__all__ = [
    "Bucket",
    "CandidateRef",
    "DEEP_DIVE_LIMIT",
    "MAX_PER_AUTHOR",
    "MAX_QUERIES",
    "PER_QUERY_LIMIT",
    "QUOTA",
    "QuotaResult",
    "SourcePriority",
    "bucket_of",
    "manual_add",
    "select_deep_dive",
]
