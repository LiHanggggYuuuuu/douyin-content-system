"""热度比较边界：经验百分位、年龄桶与作者基线（主 PRD §6 D-03；验收 T15）。

原文规则
--------
- 可比较样本数 **≥20** 时，在同品类、发布年龄桶（0–7 天、8–30 天、31–90 天）中，
  按**可用点赞数的经验百分位**分高 / 中 / 低；**≥80 百分位**称"高互动候选"，
  **不称**"已验证爆款"。**并列取平均秩**。
- 比较组不足 20 或缺时间 / 指标时显示**"表现待验证"**，仍可作为表达参考。
- 有播放与明确口径时才算互动 / 播放；**无播放不推算**。
- 收藏 / 分享作为**单独证据**，不临时换公式强凑总分。
- 作者基线至少有 **10** 条同形式、可比观察年龄作品才展示；否则不输出
  "超出作者平均几倍"。

三条防"看起来很科学"的护栏
--------------------------
1. **样本不足就不给结论**：19 条和 20 条之间是"不给结论 / 给结论"的分界，
   不能靠插值或"差不多"跨过去。
2. **并列取平均秩**：不能让"并列第一"变成"唯一第一"，否则 20 个相同点赞数
   会被判成极端分位。
3. **无播放不推算互动率**：分母缺失时宁可 ``None``，也不拿点赞数除以任何
   代用分母。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Sequence

#: 发布年龄桶（天）—— (下界, 上界)，闭区间
AGE_BUCKETS: tuple[tuple[int, int], ...] = ((0, 7), (8, 30), (31, 90))

#: 可比较样本数下限。低于此值一律"表现待验证"
MIN_COMPARABLE_SAMPLE: int = 20

#: "高互动候选"的经验百分位门槛
HIGH_PERCENTILE: float = 80.0
MID_PERCENTILE: float = 50.0

#: 作者基线所需的最少同形式观察条数
MIN_AUTHOR_OBSERVATIONS: int = 10


class Band(str, Enum):
    """表现分档。注意 ``UNVERIFIED`` 不是"低"，是"还没法比"。"""

    HIGH = "HIGH"  # ≥80 百分位 —— "高互动候选"
    MID = "MID"
    LOW = "LOW"
    UNVERIFIED = "UNVERIFIED"  # 样本不足或缺时间/指标


#: 界面文案必须用这两个词，不能升级成"爆款"（D-03 明确要求）
BAND_LABELS: dict[Band, str] = {
    Band.HIGH: "高互动候选",
    Band.MID: "表现中等",
    Band.LOW: "表现偏低",
    Band.UNVERIFIED: "表现待验证",
}


@dataclass
class Comparable:
    """参与同组比较的一条样本。"""

    platform_video_id: str
    like_count: int | None
    age_days: float | None
    category_key: str | None = None


@dataclass
class PerformanceBand:
    """某条样本的表现分档结果。"""

    band: Band
    percentile: float | None = None
    sample_size: int = 0
    bucket: str | None = None
    like_count: int | None = None
    reason: str = ""
    #: 除了点赞以外的单独证据（D-03：不并入总分）
    separate_evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return BAND_LABELS[self.band]

    def as_dict(self) -> dict[str, Any]:
        return {
            "band": self.band.value,
            "label": self.label,
            "percentile": self.percentile,
            "sample_size": self.sample_size,
            "bucket": self.bucket,
            "like_count": self.like_count,
            "reason": self.reason,
            "separate_evidence": dict(self.separate_evidence),
        }


def bucket_of(age_days: float | None) -> str | None:
    """发布年龄桶。超出 0–90 天或未知 → ``None``（不归入任何桶）。"""
    if age_days is None or age_days < 0:
        return None
    for low, high in AGE_BUCKETS:
        if low <= age_days <= high:
            return f"{low}-{high}"
    return None


def empirical_percentile(values: Sequence[float], value: float) -> float:
    """经验百分位（0–100），**并列取平均秩**。

    口径：``below`` = 严格小于 ``value`` 的个数；``equal`` = 相等的个数。
    并列项占据第 ``below+1`` 到 ``below+equal`` 名，其**平均秩**为
    ``below + (equal + 1) / 2``；百分位 = 平均秩 ÷ n × 100。

    由此：唯一最大值 = 100、唯一最小值 ≈ 100/n、全部并列 ≈ 50。
    """
    n = len(values)
    if n == 0:
        raise ValueError("经验百分位需要至少一个样本")
    below = sum(1 for v in values if v < value)
    equal = sum(1 for v in values if v == value)
    if equal == 0:
        # value 不在样本内：用其应插入位置的中点秩
        return round((below + 0.5) / n * 100, 2)
    avg_rank = below + (equal + 1) / 2.0
    return round(avg_rank / n * 100, 2)


def band_for_percentile(p: float) -> Band:
    if p >= HIGH_PERCENTILE:
        return Band.HIGH
    if p >= MID_PERCENTILE:
        return Band.MID
    return Band.LOW


def compare_performance(
    target: Comparable,
    group: Sequence[Comparable],
    *,
    now_age_days: float | None = None,
) -> PerformanceBand:
    """在**同品类、同年龄桶**的比较组里给 ``target`` 定位。

    ``group`` 是本批次内可比较的候选集；同品类 + 同年龄桶即为同组，
    **目标自身也计入组内**（T15 的"20 条样本"指的就是该组规模）。
    组内样本数少于 ``MIN_COMPARABLE_SAMPLE`` 时一律"表现待验证"。
    """
    bucket = bucket_of(target.age_days if now_age_days is None else now_age_days)
    if bucket is None:
        return PerformanceBand(
            band=Band.UNVERIFIED,
            like_count=target.like_count,
            reason="缺发布年龄或超出 0–90 天，无法归入比较桶",
        )

    # 比较组 = 同品类、同年龄桶内**全部有可用点赞数**的样本（含目标自身）。
    # 品类**严格相等**才算同组：把"未知品类"混进已知品类的比较组会抬高样本数，
    # 从而在证据不足时给出看似可靠的分位。
    peers = [
        c
        for c in group
        if c.category_key == target.category_key
        and bucket_of(c.age_days) == bucket
        and c.like_count is not None
    ]
    sample_size = len(peers)

    if target.like_count is None:
        return PerformanceBand(
            band=Band.UNVERIFIED,
            sample_size=sample_size,
            bucket=bucket,
            reason="缺可用点赞数，不推算表现",
        )
    if sample_size < MIN_COMPARABLE_SAMPLE:
        return PerformanceBand(
            band=Band.UNVERIFIED,
            sample_size=sample_size,
            bucket=bucket,
            like_count=target.like_count,
            reason=f"同品类同年龄桶可比样本仅 {sample_size} 条（<{MIN_COMPARABLE_SAMPLE}），表现待验证",
        )

    values = [float(c.like_count) for c in peers if c.like_count is not None]
    p = empirical_percentile(values, float(target.like_count))
    band = band_for_percentile(p)
    return PerformanceBand(
        band=band,
        percentile=p,
        sample_size=sample_size,
        bucket=bucket,
        like_count=target.like_count,
        reason=(
            f"同品类同年龄桶 {sample_size} 条样本中位于第 {p} 百分位"
            + ("（并列取平均秩）" if values.count(float(target.like_count)) > 1 else "")
        ),
    )


# ------------------------------------------------------------------ 互动率


@dataclass
class Engagement:
    """互动 / 播放口径。**无播放一律不算**。"""

    rate: float | None = None
    formula: str | None = None
    reason: str | None = None
    #: 收藏、分享单独列出，不并入 rate（D-03）
    separate: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "rate": self.rate,
            "formula": self.formula,
            "reason": self.reason,
            "separate": dict(self.separate),
        }


def engagement(
    *,
    play_count: int | None,
    like_count: int | None = None,
    comment_count: int | None = None,
    collect_count: int | None = None,
    share_count: int | None = None,
) -> Engagement:
    """只在**有播放数**时计算互动率；否则返回 ``None`` 并说明原因。

    收藏 / 分享不参与分子计算，只作为单独证据列出。
    """
    separate = {"collect_count": collect_count, "share_count": share_count}
    if play_count is None:
        return Engagement(
            rate=None,
            formula=None,
            reason="无播放数据，不推算互动率",
            separate=separate,
        )
    if play_count <= 0:
        return Engagement(
            rate=None,
            formula=None,
            reason="播放数为 0 或非法，不计算比率",
            separate=separate,
        )
    parts = [("like", like_count), ("comment", comment_count)]
    known = {k: v for k, v in parts if v is not None}
    if not known:
        return Engagement(
            rate=None,
            formula=None,
            reason="缺点赞与评论，无法计算互动率",
            separate=separate,
        )
    numerator = sum(known.values())
    formula = "+".join(sorted(known)) + " / play"
    return Engagement(
        rate=round(numerator / play_count * 100, 4),
        formula=formula,
        reason=None,
        separate=separate,
    )


# ------------------------------------------------------------------ 作者基线


@dataclass
class AuthorBaseline:
    """作者基线。样本不足时**不输出**提升结论。"""

    author_id: str
    observations: int
    median_like: float | None = None
    target_like: int | None = None
    ratio: float | None = None
    displayable: bool = False
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "author_id": self.author_id,
            "observations": self.observations,
            "median_like": self.median_like,
            "target_like": self.target_like,
            "ratio": self.ratio,
            "displayable": self.displayable,
            "reason": self.reason,
        }


def author_baseline(
    author_id: str,
    observations: Sequence[Comparable],
    *,
    target_like: int | None = None,
    form_key: str | None = None,
) -> AuthorBaseline:
    """作者基线：少于 ``MIN_AUTHOR_OBSERVATIONS`` 条**不展示**。

    只统计有可用点赞数、且年龄在可比窗口内的作品。
    """
    usable = [
        c
        for c in observations
        if c.like_count is not None and bucket_of(c.age_days) is not None
    ]
    n = len(usable)
    if n < MIN_AUTHOR_OBSERVATIONS:
        return AuthorBaseline(
            author_id=author_id,
            observations=n,
            target_like=target_like,
            displayable=False,
            reason=f"可比观察仅 {n} 条（<{MIN_AUTHOR_OBSERVATIONS}），不输出超出作者平均的结论",
        )

    likes = sorted(float(c.like_count) for c in usable if c.like_count is not None)
    mid = len(likes) // 2
    median = likes[mid] if len(likes) % 2 else (likes[mid - 1] + likes[mid]) / 2
    ratio: float | None = None
    if target_like is not None and median > 0:
        ratio = round(target_like / median, 3)
    return AuthorBaseline(
        author_id=author_id,
        observations=n,
        median_like=median,
        target_like=target_like,
        ratio=ratio,
        displayable=True,
        reason=f"基于 {n} 条同形式可比观察",
    )
