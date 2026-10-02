"""DiscoveryProvider 契约（契约 §5）与能力健康。

契约原文给出的方法签名
----------------------
``search(query, cursor?, limit, sort, time_filter) -> DiscoveryPage``
``list_author(author_id, cursor?, since?) -> DiscoveryPage``
``fetch_detail(platform_video_id) -> ReferenceDetail``
``acquire_media(reference_id, output_dir) -> MediaResult``
``health() -> CapabilityHealth``

本模块只定义**数据结构与判定规则**，不发起任何网络请求。具体适配器
（抖音等）实现同一组方法，并把结果装进这里的类型。

三条容易做错、已被验收用例钉住的规则
-----------------------------------
1. **四种能力独立呈现**（T10）：搜索 / 对标账号 / 详情 / 媒体各自有状态，
   不能因为搜索可用就推定"媒体可下载"。有搜索结果不代表能下载。
2. **空结果必须区分两种**（T11）：``OK_EMPTY``（来源明确返回正常空结果，
   且健康对照通过）与 ``UNKNOWN_EMPTY``（``status_code=0`` 且 ``data`` 空，
   无法区分原因）。**两者都不进入"市场无需求"的负样本统计** ——
   "没搜到"从来不等于"没有需求"。
3. **指标一律可为 ``null``，默认不补 0**（契约 §5）：未知与"确实是 0"
   是两件事，补 0 会把未知混进"表现差"。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Sequence


class DiscoveryCapability(str, Enum):
    """契约 §5 的五种能力。前四种是"采集能力"，health 是自检。"""

    SEARCH = "search"
    LIST_AUTHOR = "list_author"
    FETCH_DETAIL = "fetch_detail"
    ACQUIRE_MEDIA = "acquire_media"
    HEALTH = "health"


#: 四种需要独立呈现健康状态的采集能力（T10 要求"四种能力独立呈现"）
COLLECTION_CAPABILITIES: tuple[DiscoveryCapability, ...] = (
    DiscoveryCapability.SEARCH,
    DiscoveryCapability.LIST_AUTHOR,
    DiscoveryCapability.FETCH_DETAIL,
    DiscoveryCapability.ACQUIRE_MEDIA,
)


class DiscoveryStatus(str, Enum):
    """契约 §5 列出的 10 种合法状态。

    契约原文逐项列举：``OK、OK_EMPTY、PARTIAL、AUTH_REQUIRED、ACCESS_LIMITED、
    NETWORK_ERROR、SCHEMA_CHANGED、MEDIA_UNAVAILABLE、UNSUPPORTED、UNKNOWN_EMPTY``。
    """

    OK = "OK"
    OK_EMPTY = "OK_EMPTY"
    PARTIAL = "PARTIAL"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    ACCESS_LIMITED = "ACCESS_LIMITED"
    NETWORK_ERROR = "NETWORK_ERROR"
    SCHEMA_CHANGED = "SCHEMA_CHANGED"
    MEDIA_UNAVAILABLE = "MEDIA_UNAVAILABLE"
    UNSUPPORTED = "UNSUPPORTED"
    UNKNOWN_EMPTY = "UNKNOWN_EMPTY"


#: 白名单式校验：任何不在其中的状态都是实现缺陷，不应静默通过
LEGAL_STATUSES: frozenset[DiscoveryStatus] = frozenset(DiscoveryStatus)

#: 两种"空"状态。二者都**不**构成"市场无需求"的证据（T11）。
EMPTY_STATUSES: frozenset[DiscoveryStatus] = frozenset(
    {DiscoveryStatus.OK_EMPTY, DiscoveryStatus.UNKNOWN_EMPTY}
)

#: 需要暂停通道、等待人工处理（登录 / 访问限制）的状态（D-01）。
#: 这些状态**不得**无限重试，也不得回退缓存冒充新鲜结果。
CHANNEL_HALT_STATUSES: frozenset[DiscoveryStatus] = frozenset(
    {
        DiscoveryStatus.AUTH_REQUIRED,
        DiscoveryStatus.ACCESS_LIMITED,
        DiscoveryStatus.SCHEMA_CHANGED,
    }
)

#: 可用于"负样本 / 市场判断"统计的状态。"空"与失败都不在其中。
NEGATIVE_EVIDENCE_STATUSES: frozenset[DiscoveryStatus] = frozenset({DiscoveryStatus.OK})


def counts_as_negative_evidence(status: DiscoveryStatus) -> bool:
    """该次调用能否用作"市场没有需求"的证据。

    T11 明确：``OK_EMPTY`` 与 ``UNKNOWN_EMPTY`` **都不进入**商品市场判断的
    负样本统计；各类失败同样不能。只有真正取到样本的 ``OK`` 才带市场信息。
    """
    return status in NEGATIVE_EVIDENCE_STATUSES


def is_channel_halted(status: DiscoveryStatus) -> bool:
    """是否属于"暂停该通道"的状态（登录/限制/结构变化）。"""
    return status in CHANNEL_HALT_STATUSES


# ------------------------------------------------------------------ 视频标识


#: 抖音标准视频链接里的 ID 形态（``/video/<数字>`` 或 ``/note/<数字>``）
_DOUYIN_ID_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"/(?:video|note)/(\d{5,})"),
    re.compile(r"[?&]modal_id=(\d{5,})"),
    re.compile(r"[?&]aweme_id=(\d{5,})"),
)

#: 各平台"平台内唯一标识"的字段名（契约 §5：统一 item 最小字段）
PLATFORM_ID_FIELD = "platform_video_id"


def normalize_video_id(platform: str, url: str | None) -> str | None:
    """从标准链接里规范化出平台视频 ID。

    契约 §5："缺 ID 但有可解析标准链接可规范化；仍无法标识 → quarantine"。
    只做**从链接读 ID**这一件事，不猜测、不构造。
    """
    if not url:
        return None
    if (platform or "").lower() == "douyin":
        for pattern in _DOUYIN_ID_PATTERNS:
            m = pattern.search(url)
            if m:
                return m.group(1)
    return None


class QuarantineReason(str, Enum):
    """候选被隔离的原因。隔离是**保留**而非丢弃 —— 记录可见、人工可处理。"""

    NO_IDENTITY = "NO_IDENTITY"  # 既无平台 ID，也无法从链接规范化
    #: 条目本身不是视频（搜索结果里的卡片类节点）。它与"视频解析残了"是
    #: 两回事：前者是来源本来的形状，后者是缺陷 —— 混为一谈会让"来源给了
    #: 多少可用视频"这个问题失去答案。
    NOT_A_VIDEO = "NOT_A_VIDEO"


@dataclass
class DiscoveryItem:
    """统一候选条目。

    契约 §5：最小字段是 ``platform`` / ``platform_video_id`` / ``source_url``；
    **指标都可为 ``null``，默认不补 0**。
    """

    platform: str
    platform_video_id: str | None = None
    source_url: str | None = None
    author_id: str | None = None
    author_name: str | None = None
    title: str | None = None
    published_at: datetime | None = None
    #: 指标：``None`` = 未知（不是 0）
    like_count: int | None = None
    comment_count: int | None = None
    collect_count: int | None = None
    share_count: int | None = None
    play_count: int | None = None
    #: 本次命中的原因（D-04：重复发现要保留所有命中原因）
    matched_by: list[str] = field(default_factory=list)
    #: 原始快照的引用（跨任务原始响应脱敏后存本机产物库）
    raw_artifact_id: str | None = None
    #: 该节点**本身不是视频**（搜索卡片/话题卡/直播卡…）。
    #:
    #: 为什么不用"取不到 ID"来表达：搜索结果是一个**混合列表**，视频与卡片混在
    #: 一起（实测：10 条里 1 条是卡片，顶层键是 ``card_type``/``card_id``/
    #: ``sub_card_list``，压根没有 ``aweme_id`` 这一层）。若把"非视频"与
    #: "视频但解析残了"都记成 ``NO_IDENTITY``，就没法回答"来源到底给了多少
    #: 可用视频"——而这两个数字的处置方式完全不同：前者是来源本来的形状，
    #: 后者是缺陷。
    non_video: bool = False

    def __post_init__(self) -> None:
        if self.platform_video_id is None:
            self.platform_video_id = normalize_video_id(self.platform, self.source_url)

    @property
    def identity(self) -> tuple[str, str] | None:
        """平台内唯一键。``None`` 表示无法标识（应 quarantine）。"""
        if not self.platform or not self.platform_video_id:
            return None
        return (self.platform.lower(), self.platform_video_id)

    @property
    def is_identifiable(self) -> bool:
        return self.identity is not None

    def quarantine_reason(self) -> QuarantineReason | None:
        """隔离原因。**非视频**要与非视频的原因分开报，不能笼统写"无身份"。"""
        if self.non_video:
            return QuarantineReason.NOT_A_VIDEO
        if not self.is_identifiable:
            return QuarantineReason.NO_IDENTITY
        return None


@dataclass
class Coverage:
    """一次调用的字段覆盖情况（契约 §5 的 ``coverage``）。"""

    requested: int = 0
    received: int = 0
    missing_fields: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested,
            "received": self.received,
            "missing_fields": list(self.missing_fields),
        }


@dataclass
class Evidence:
    """采集证据：什么时候取的、原始产物在哪（契约 §5 的 ``evidence``）。"""

    captured_at: datetime | None = None
    raw_artifact_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "captured_at": self.captured_at.isoformat() if self.captured_at else None,
            "raw_artifact_id": self.raw_artifact_id,
        }


@dataclass
class DiscoveryPage:
    """一次分页采集的结果（契约 §5 的 ``DiscoveryPage``）。"""

    status: DiscoveryStatus
    provider: str
    provider_version: str
    capability: DiscoveryCapability | str
    items: list[DiscoveryItem] = field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False
    coverage: Coverage = field(default_factory=Coverage)
    evidence: Evidence = field(default_factory=Evidence)
    error: Mapping[str, Any] | None = None
    #: 停止原因（契约 §5：游标不前进或达预算时停止并记录 stop_reason）
    stop_reason: str | None = None

    def __post_init__(self) -> None:
        # 白名单之外的状态是实现缺陷，早失败胜过静默通过
        if self.status not in LEGAL_STATUSES:
            raise ValueError(f"非法发现状态：{self.status!r}")

    @property
    def identifiable(self) -> list[DiscoveryItem]:
        return [i for i in self.items if i.is_identifiable]

    @property
    def quarantined(self) -> list[DiscoveryItem]:
        return [i for i in self.items if not i.is_identifiable]

    @property
    def video_items(self) -> list[DiscoveryItem]:
        """**是视频**的条目（无论能否标识）。覆盖率只应该在这批上算。"""
        return [i for i in self.items if not i.non_video]

    @property
    def non_video_items(self) -> list[DiscoveryItem]:
        """混在列表里的非视频节点（搜索卡片等）。保留可见、单独计数。"""
        return [i for i in self.items if i.non_video]

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "provider": self.provider,
            "provider_version": self.provider_version,
            "capability": self.capability.value
            if isinstance(self.capability, DiscoveryCapability)
            else str(self.capability),
            "items": [
                {
                    "platform": i.platform,
                    "platform_video_id": i.platform_video_id,
                    "source_url": i.source_url,
                    "author_id": i.author_id,
                    "title": i.title,
                    "like_count": i.like_count,
                    "matched_by": list(i.matched_by),
                    "non_video": i.non_video,
                }
                for i in self.items
            ],
            #: 非视频条目的数量与理由必须**单独可见**：它既不是"候选"，
            #: 也不是"解析失败"，混进 items 里数会因为无法标识而被误读。
            "non_video_count": len(self.non_video_items),
            "quarantined_count": len(self.quarantined),
            "next_cursor": self.next_cursor,
            "has_more": self.has_more,
            "coverage": self.coverage.as_dict(),
            "evidence": self.evidence.as_dict(),
            "error": dict(self.error) if self.error else None,
            "stop_reason": self.stop_reason,
        }


# ------------------------------------------------------------------ 空结果判定


def classify_empty(
    *,
    raw_status_code: int | None,
    data: Sequence[Any] | None,
    health_control_passed: bool,
    explicit_normal_empty: bool = False,
) -> DiscoveryStatus:
    """区分 ``OK_EMPTY`` 与 ``UNKNOWN_EMPTY``（T11）。

    - ``raw_status_code == 0`` 且 ``data`` 为空且**没有其他可靠健康证据**
      → ``UNKNOWN_EMPTY``（不得声称"没有需求 / 没有爆款"）；
    - 只有**健康对照通过**且来源明确返回正常空结果时 → ``OK_EMPTY``。

    ``explicit_normal_empty`` 需要调用方**显式**给出"来源自己说了这是正常空结果"
    的依据（例如响应里带明确的"无结果"标志），不能由"data 为空"反推。
    """
    if data:
        return DiscoveryStatus.OK
    trustworthy = bool(health_control_passed) or bool(explicit_normal_empty)
    if raw_status_code in (0, None) and not trustworthy:
        return DiscoveryStatus.UNKNOWN_EMPTY
    return DiscoveryStatus.OK_EMPTY if trustworthy else DiscoveryStatus.UNKNOWN_EMPTY


# ------------------------------------------------------------------ 能力健康


# ------------------------------------------------------------------ 详情与媒体


class MediaState(str, Enum):
    """媒体获取的结果分类（T10："无下载能力时显示对应限制"）。"""

    OK = "OK"  # 拿到可用的本地文件
    UNSUPPORTED = "UNSUPPORTED"  # 该通道本身不支持下载（如页内 CDN 被 CORS 拦）
    UNAVAILABLE = "UNAVAILABLE"  # 支持下载但本次拿不到（链接失效 / 需登录）
    PARTIAL = "PARTIAL"  # 拿到部分字节，不足以当作可拆解文件


#: 只有这三种媒体状态才允许把任务当作"可拆解视频"
_DECOMPOSABLE_MEDIA: frozenset[MediaState] = frozenset({MediaState.OK})


@dataclass
class ReferenceDetail:
    """单条参考视频的详情（契约 §5 的 ``fetch_detail`` 返回）。

    ``has_media`` **不表示**"有播放链接"，而表示"拿到了可拆解的本地媒体文件"。
    这两件事分开的理由见 T10：只有元数据（播放链接、时长）**不足以**做拆解，
    把"有元数据"当成"可拆解"会让下游拆解任务全部空跑。
    """

    platform: str
    platform_video_id: str
    status: DiscoveryStatus
    provider: str
    provider_version: str | None = None
    source_url: str | None = None
    author_id: str | None = None
    author_name: str | None = None
    title: str | None = None
    description: str | None = None
    published_at: datetime | None = None
    duration_ms: int | None = None
    like_count: int | None = None
    comment_count: int | None = None
    collect_count: int | None = None
    share_count: int | None = None
    play_count: int | None = None
    #: 采集时能看到的播放地址（**这是元数据，不是可拆解文件**）
    play_url_seen: bool | None = None
    media: MediaResult | None = None
    evidence: Evidence = field(default_factory=Evidence)
    error: Mapping[str, Any] | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        if self.status not in LEGAL_STATUSES:
            raise ValueError(f"非法发现状态：{self.status!r}")

    @property
    def media_state(self) -> MediaState:
        return self.media.state if self.media else MediaState.UNAVAILABLE

    @property
    def decomposable(self) -> bool:
        """能否进入拆解环节。

        T10 的措辞是"不把只有元数据的任务当可拆解视频"，因此这里**只认
        真正拿到本地媒体文件**，元数据齐备不算。
        """
        return self.media is not None and self.media.state in _DECOMPOSABLE_MEDIA

    def media_limitation(self) -> str | None:
        """媒体不可用时要对用户显示的**具体限制**（不能只说"失败"）。"""
        if self.decomposable:
            return None
        if self.media is None:
            return "本次未尝试获取媒体文件"
        return self.media.note or {
            MediaState.UNSUPPORTED: "该来源不支持媒体下载（页内地址受跨域限制）",
            MediaState.UNAVAILABLE: "媒体地址本次不可用（可能已失效或需登录）",
            MediaState.PARTIAL: "只取到部分字节，不足以作为可拆解文件",
        }.get(self.media.state, "媒体不可用")

    def as_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "platform_video_id": self.platform_video_id,
            "status": self.status.value,
            "provider": self.provider,
            "provider_version": self.provider_version,
            "source_url": self.source_url,
            "author_id": self.author_id,
            "title": self.title,
            "duration_ms": self.duration_ms,
            "like_count": self.like_count,
            "play_url_seen": self.play_url_seen,
            "media_state": self.media_state.value,
            "decomposable": self.decomposable,
            "media_limitation": self.media_limitation(),
            "evidence": self.evidence.as_dict(),
        }


@dataclass
class MediaResult:
    """媒体获取结果（契约 §5 的 ``acquire_media`` 返回）。

    ``state=UNSUPPORTED`` 是**合法且常见**的结论，不是错误：V3 实测页内取 CDN
    会被跨域策略拦，此时正确做法是**如实标注限制**，而不是伪造一个空文件让
    下游以为拿到了素材。
    """

    state: MediaState
    reference_id: str | None = None
    path: str | None = None
    bytes_written: int | None = None
    content_type: str | None = None
    blocked_by: str | None = None
    note: str | None = None

    @property
    def usable(self) -> bool:
        return self.state in _DECOMPOSABLE_MEDIA

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "reference_id": self.reference_id,
            "path": self.path,
            "bytes_written": self.bytes_written,
            "content_type": self.content_type,
            "blocked_by": self.blocked_by,
            "note": self.note,
        }


@dataclass
class CapabilityHealth:
    """单个能力的健康状态（D-01：健康状态、最近验证时间、验证查询、返回字段、失败原因）。"""

    capability: DiscoveryCapability | str
    status: DiscoveryStatus
    provider: str
    provider_version: str | None = None
    #: 该能力是否已配置好（如对标账号：只有名称无链接 → 未配置）
    configured: bool = True
    last_verified_at: datetime | None = None
    #: 验证用查询（D-01：健康状态要能复现）
    verify_query: str | None = None
    returned_fields: list[str] = field(default_factory=list)
    failure_reason: str | None = None
    #: 被什么挡住（如媒体能力的 ``cors``）。T10 要求"无下载能力时显示对应限制"，
    #: 只有一句"失败"不足以让人知道该换哪条路。
    blocked_by: str | None = None
    #: 本次验证是否由**夹具**完成。夹具只能证明内部处理正确，
    #: 因此它支撑的健康条目**不得**用来宣布"自动发现可用"（P3 关卡原文）。
    is_fixture: bool = False
    note: str | None = None

    @property
    def usable(self) -> bool:
        """该能力当前是否可用。未配置 / 需登录 / 受限 一律不可用。"""
        if not self.configured:
            return False
        return self.status in {DiscoveryStatus.OK, DiscoveryStatus.OK_EMPTY, DiscoveryStatus.PARTIAL}

    def as_dict(self) -> dict[str, Any]:
        return {
            "capability": self.capability.value
            if isinstance(self.capability, DiscoveryCapability)
            else str(self.capability),
            "status": self.status.value,
            "provider": self.provider,
            "provider_version": self.provider_version,
            "configured": self.configured,
            "usable": self.usable,
            "last_verified_at": self.last_verified_at.isoformat()
            if self.last_verified_at
            else None,
            "verify_query": self.verify_query,
            "returned_fields": list(self.returned_fields),
            "failure_reason": self.failure_reason,
            "blocked_by": self.blocked_by,
            "is_fixture": self.is_fixture,
            "note": self.note,
        }


def utcnow() -> datetime:
    """与本工程其它模块一致：naive UTC。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)
