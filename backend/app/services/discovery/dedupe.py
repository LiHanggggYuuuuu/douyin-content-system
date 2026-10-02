"""跨通道去重与重复发现归并（主 PRD §6 D-04；验收 T13）。

规则原文
--------
- **跨通道按平台视频 ID 去重**；T13 特别钉住："另一个平台返回相同字符串 ID"
  时**跨平台不错误合并**（同一个数字串在两个平台是两条不同视频）。
- 重复发现**增加来源记录和指标快照，但不增加独立样本数**。
- 相似搬运通过文件 hash 与相似画面**提示后确认**，**不直接误删独立创作**。
- 保留所有**命中原因**（一个候选可能同时因关键词、对标账号、推荐位被命中）。

两个容易做反的点
----------------
1. **去重键必须是 ``(platform, platform_video_id)``**，不能只用 ID 字符串。
   只用字符串会把两个平台里恰好同号的视频错误合并成一条。
2. **重复 ≠ 删除**。"同一条视频被搜到两次"要保留两条发现记录（含各自的指标快照
   与命中原因），只是``独立样本数``不翻倍。这样"D-04 来源记录"才可追溯。
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Sequence

from .contracts import DiscoveryItem, QuarantineReason, utcnow


@dataclass
class Occurrence:
    """一次"发现"记录：某个通道在某时刻看到了这条视频。"""

    channel: str
    discovered_at: datetime = field(default_factory=utcnow)
    matched_by: list[str] = field(default_factory=list)
    raw_artifact_id: str | None = None
    #: 该次发现时的指标快照（同一条视频在不同时间指标会变）
    metrics: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "discovered_at": self.discovered_at.isoformat(),
            "matched_by": list(self.matched_by),
            "raw_artifact_id": self.raw_artifact_id,
            "metrics": dict(self.metrics),
        }


@dataclass
class Cluster:
    """同一平台同一视频的全部发现。**独立样本数恒为 1**。"""

    platform: str
    platform_video_id: str
    canonical: DiscoveryItem
    occurrences: list[Occurrence] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str]:
        return (self.platform.lower(), self.platform_video_id)

    @property
    def sample_count(self) -> int:
        """D-04：重复发现不增加独立样本数。"""
        return 1

    @property
    def channels(self) -> list[str]:
        return sorted({o.channel for o in self.occurrences})

    @property
    def matched_by(self) -> list[str]:
        """所有命中原因的并集，保持稳定顺序（T13：保留所有命中原因）。"""
        seen: list[str] = []
        for o in self.occurrences:
            for m in o.matched_by:
                if m not in seen:
                    seen.append(m)
        return seen

    def as_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "platform_video_id": self.platform_video_id,
            "title": self.canonical.title,
            "source_url": self.canonical.source_url,
            "author_id": self.canonical.author_id,
            "occurrences": [o.as_dict() for o in self.occurrences],
            "channels": self.channels,
            "matched_by": self.matched_by,
            "sample_count": self.sample_count,
        }


@dataclass
class RepostHint:
    """疑似搬运**提示**（不自动处理）。需人工确认后才谈合并或删除。"""

    left_video_id: str
    right_video_id: str
    reason: str
    status: str = "NEEDS_CONFIRMATION"

    def as_dict(self) -> dict[str, Any]:
        return {
            "left_video_id": self.left_video_id,
            "right_video_id": self.right_video_id,
            "reason": self.reason,
            "status": self.status,
        }


@dataclass
class DedupeResult:
    clusters: list[Cluster] = field(default_factory=list)
    quarantined: list[DiscoveryItem] = field(default_factory=list)
    #: **非视频节点**（搜索卡片等）。它们既不是候选，也不是"解析失败"：
    #: 归到 ``quarantined`` 会让"来源给了多少可用视频"这个数字失真。
    non_video: list[DiscoveryItem] = field(default_factory=list)
    repost_hints: list[RepostHint] = field(default_factory=list)
    raw_item_count: int = 0

    @property
    def independent_sample_count(self) -> int:
        return len(self.clusters)

    @property
    def merge_ratio(self) -> dict[str, int]:
        return {
            "raw_items": self.raw_item_count,
            "independent_samples": self.independent_sample_count,
            "duplicates_merged": self.raw_item_count - self.independent_sample_count
            - len(self.non_video),
            "quarantined": len(self.quarantined),
            "non_video_nodes": len(self.non_video),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "clusters": [c.as_dict() for c in self.clusters],
            "quarantined": [
                {
                    "platform": i.platform,
                    "platform_video_id": i.platform_video_id,
                    "source_url": i.source_url,
                    "reason": i.quarantine_reason().value if i.quarantine_reason() else None,
                }
                for i in self.quarantined
            ],
            "non_video": [
                {
                    "platform": i.platform,
                    "reason": i.quarantine_reason().value if i.quarantine_reason() else None,
                }
                for i in self.non_video
            ],
            "repost_hints": [h.as_dict() for h in self.repost_hints],
            **self.merge_ratio,
        }


def dedupe(
    items: Iterable[DiscoveryItem],
    *,
    channel: str = "search",
) -> DedupeResult:
    """按 ``(platform, platform_video_id)`` 归并，保留每次发现。

    无法标识的条目进入 ``quarantined``（保留可见、人工可处理），不静默丢弃。
    **非视频节点**（搜索卡片）另走 ``non_video``：它们不是候选，也不该被算作
    "隔离的候选" —— 隔离的是"来源给的东西没法用"，而卡片本来就是卡片。
    """
    clusters: "OrderedDict[tuple[str, str], Cluster]" = OrderedDict()
    quarantined: list[DiscoveryItem] = []
    non_video: list[DiscoveryItem] = []
    raw = 0

    for item in items:
        raw += 1
        if item.non_video:
            non_video.append(item)
            continue
        if not item.is_identifiable:
            quarantined.append(item)
            continue
        key = (item.platform.lower(), item.platform_video_id or "")
        occurrence = Occurrence(
            channel=channel,
            matched_by=list(item.matched_by),
            raw_artifact_id=item.raw_artifact_id,
            metrics={
                k: getattr(item, k)
                for k in ("like_count", "comment_count", "collect_count",
                          "share_count", "play_count")
            },
        )
        existing = clusters.get(key)
        if existing is None:
            clusters[key] = Cluster(
                platform=item.platform,
                platform_video_id=item.platform_video_id or "",
                canonical=item,
                occurrences=[occurrence],
            )
        else:
            # 重复发现：**追加来源记录**，不新增独立样本
            existing.occurrences.append(occurrence)

    return DedupeResult(
        clusters=list(clusters.values()),
        quarantined=quarantined,
        non_video=non_video,
        raw_item_count=raw,
    )


def merge_channels(results: Sequence[DedupeResult]) -> DedupeResult:
    """把多个通道的结果合成一个候选库（D-01：两条主来源共用候选库）。"""
    merged_items: list[DiscoveryItem] = []
    hints: list[RepostHint] = []
    quarantined: list[DiscoveryItem] = []
    non_video: list[DiscoveryItem] = []
    raw = 0
    for r in results:
        raw += r.raw_item_count
        quarantined.extend(r.quarantined)
        non_video.extend(r.non_video)
        hints.extend(r.repost_hints)
        for c in r.clusters:
            merged_items.append(c.canonical)
    out = dedupe(merged_items)
    # 合并后把各通道的 occurrence 还原回来（dedupe 只看 items，会丢失通道信息）
    index = {c.key: c for c in out.clusters}
    for r in results:
        for c in r.clusters:
            target = index.get(c.key)
            if target is None:
                continue
            target.occurrences = _merge_occurrences(target.occurrences, c.occurrences)
    out.repost_hints = hints
    out.quarantined = quarantined + out.quarantined
    out.non_video = non_video + out.non_video
    out.raw_item_count = raw
    return out


def _merge_occurrences(
    a: list[Occurrence], b: list[Occurrence]
) -> list[Occurrence]:
    seen = {(o.channel, o.discovered_at, tuple(o.matched_by)) for o in a}
    out = list(a)
    for o in b:
        k = (o.channel, o.discovered_at, tuple(o.matched_by))
        if k not in seen:
            seen.add(k)
            out.append(o)
    return out


def suspected_reposts(
    clusters: Sequence[Cluster],
    *,
    file_hashes: dict[str, str] | None = None,
    visual_similarity: dict[tuple[str, str], float] | None = None,
    similarity_threshold: float = 0.9,
) -> list[RepostHint]:
    """给出**疑似搬运提示**，不自动合并、不自动删除（D-04）。

    只有"文件 hash 相同"或"画面相似度超过阈值"时才提示，且状态恒为
    ``NEEDS_CONFIRMATION`` —— 独立创作的二次剪辑也可能画面相似。
    """
    hints: list[RepostHint] = []
    if file_hashes:
        by_hash: dict[str, list[str]] = {}
        for vid, h in file_hashes.items():
            by_hash.setdefault(h, []).append(vid)
        for h, vids in by_hash.items():
            if len(vids) > 1:
                for i in range(len(vids) - 1):
                    hints.append(
                        RepostHint(vids[i], vids[i + 1], f"文件 hash 相同（{h[:12]}…）")
                    )
    if visual_similarity:
        for (a, b), score in visual_similarity.items():
            if score >= similarity_threshold:
                hints.append(RepostHint(a, b, f"画面相似度 {score:.2f} ≥ {similarity_threshold}"))
    return hints


__all__ = [
    "Cluster",
    "DedupeResult",
    "Occurrence",
    "QuarantineReason",
    "RepostHint",
    "dedupe",
    "merge_channels",
    "suspected_reposts",
]
