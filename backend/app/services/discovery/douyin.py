"""抖音来源适配器（实施手册 §7 P3.1；验收 T10 / T11 / T12）。

职责边界
--------
本模块只做**两件事**：把 :class:`BridgeRecord` 的传输层事实翻译成契约类型；
以及**如实报告**四种能力各自的状态。它**不做**去重、不判配额、不算适配分
—— 那些是规则层的事，混在一起会让"来源坏了"和"算法判错了"无法区分。

三条来自实测结论的硬规定
------------------------
1. **媒体能力必须如实标 UNSUPPORTED**（T10）：V3 实测页内取 CDN 会被跨域策略
   拦。此时正确做法是给出**具体限制**，而不是伪造一个空文件让下游以为拿到了
   素材。因此 :attr:`DECLARED_CAPABILITIES` 里 ``acquire_media`` 声明为
   ``False`` —— 声明与实际一致，能力矩阵就不会报"声明支持但不可用"。
2. **载荷位置要试三处**：热搜/搜索在 ``data``，作者增量在顶层 ``aweme_list``，
   视频详情在顶层 ``aweme_detail``。只看 ``data`` 会把成功响应误判成空，
   进而产出一个假的 ``UNKNOWN_EMPTY``。
3. **指标缺失一律 ``None``，不补 0**（契约 §5）：抖音返回里
   ``statistics`` 可能整个不存在；填 0 会让"未知"混进"表现差"。

适配器版本随每条记录一起返回（T10 要求"每项记录适配器版本"）—— 否则事后
无法判断某个结论是哪一版适配器给出的。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

from .bridge import (
    DOUYIN_BASE_PARAMS,
    DOUYIN_ENDPOINTS,
    STATE_DONE,
    STATE_PENDING,
    BridgeRecord,
    PageBridge,
    ProbeSpec,
    classify_record,
    transport_fetch_called,
)
from .contracts import (
    CapabilityHealth,
    Coverage,
    DiscoveryCapability,
    DiscoveryItem,
    DiscoveryPage,
    DiscoveryStatus,
    Evidence,
    MediaResult,
    MediaState,
    ReferenceDetail,
    utcnow,
)
from .provider import CapabilityMatrix, RoundBudget

#: 适配器标识与版本（版本进每条记录；改动映射逻辑时必须递增）
PROVIDER_NAME = "douyin"
PROVIDER_VERSION = "1.0.0"

#: 平台标识
PLATFORM = "douyin"

#: 适配器**声明**的能力。媒体为 False 是实测结论，不是保守估计。
DECLARED_CAPABILITIES: dict[DiscoveryCapability, bool] = {
    DiscoveryCapability.SEARCH: True,
    DiscoveryCapability.LIST_AUTHOR: True,
    DiscoveryCapability.FETCH_DETAIL: True,
    DiscoveryCapability.ACQUIRE_MEDIA: False,
}

#: 搜索排序口径 → 抖音 ``sort_type`` 取值
SORT_TYPE_BY_NAME: dict[str, int] = {
    "relevance": 0,  # 综合
    "most_like": 1,  # 最多点赞
    "latest": 2,  # 最新发布
}

#: 时间范围 → 抖音 ``publish_time`` 取值
PUBLISH_TIME_BY_NAME: dict[str, int] = {
    "unlimited": 0,
    "day": 1,
    "week": 7,
    "half_year": 180,
}

#: 采集时希望拿到的字段（用于算覆盖率；缺哪些要如实列出）
EXPECTED_FIELDS: tuple[str, ...] = (
    "platform_video_id",
    "author_id",
    "title",
    "published_at",
    "like_count",
    "comment_count",
    "collect_count",
    "share_count",
    "play_count",
    "duration_ms",
)

#: 媒体不可用的说明（T10："无下载能力时显示对应限制"）
MEDIA_UNSUPPORTED_NOTE = (
    "该来源不支持在页面上下文内下载媒体：播放地址落在 CDN 域名，"
    "跨域策略阻止页内读取。请改用本机下载工具取原始文件后再导入。"
)


def _int_or_none(value: Any) -> int | None:
    """严格取整：``None``/非数字/布尔一律返回 ``None``，**绝不返回 0 兜底**。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _epoch_to_dt(value: Any) -> datetime | None:
    """秒级时间戳 → naive UTC。超出合理区间一律 ``None``（不猜）。"""
    seconds = _int_or_none(value)
    if seconds is None or seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return None


def _dig(node: Any, *path: str) -> Any:
    """按路径安全取值（任一层不是字典就给 ``None``）。"""
    cur = node
    for key in path:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(key)
    return cur


def _unwrap_item(node: Any) -> Mapping[str, Any] | None:
    """把搜索结果项剥到真正的视频对象。

    实测搜索结果里既有裸对象，也有 ``{"aweme_info": {...}}`` 包装；
    不剥这一层会让所有字段都取成 ``None``，表现为"搜到了但字段全空"。
    """
    if not isinstance(node, Mapping):
        return None
    info = node.get("aweme_info")
    if isinstance(info, Mapping):
        return info
    return node


#: 卡片类节点的标记键（实测取自搜索返回的 ``data`` 列表，见
#: ``p3/evidence/p3_6_unidentifiable_diagnosis.json``）
CARD_MARKERS: tuple[str, ...] = (
    "card_type", "card_id", "card_style_type", "card_unique_name",
    "sub_card_list", "ecom_goods_list", "words_query_record",
)


def looks_like_card(node: Any) -> bool:
    """判断搜索节点是不是**卡片**（非视频），而不是视频。

    为什么必须与"取不到 ID"分开：搜索返回的 ``data`` 是**混合列表**，
    视频与卡片混在一起。实测 10 条里 1 条是卡片 —— 它的顶层键是
    ``card_type``/``card_id``/``sub_card_list``/``ecom_goods_list``…，
    **压根没有 ``aweme_id`` 这一层**（它把视频放在自己的 ``aweme_list`` 里）。

    两条判据的顺序很关键：

    1. 先看有没有 ``aweme_info`` 包装（有 → 是视频，只是包了一层）；
    2. 再看有没有 ``aweme_id``（有 → 是视频）。

    只有"两样都没有、却带着卡片标记"才判为卡片。反过来写（先看卡片标记）
    会把带标记的视频误判成非视频，那是**丢样本**，比多报一个卡片严重得多。
    """
    if not isinstance(node, Mapping):
        return False
    if isinstance(node.get("aweme_info"), Mapping):
        return False
    if node.get("aweme_id"):
        return False
    return any(node.get(k) is not None for k in CARD_MARKERS)


def artifact_id(payload: Any) -> str:
    """原始响应的产物 ID（脱敏后存本机产物库时的引用键）。

    只存引用不存正文：正文可能带页内标识与凭证痕迹，落进业务表会污染数据。
    """
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return "raw_" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def parse_aweme(node: Any, *, matched_by: Iterable[str] = ()) -> DiscoveryItem | None:
    """把一条抖音视频对象转成 :class:`DiscoveryItem`。

    取不到的字段留 ``None``；无法标识的记录照样返回（由调用方 quarantine），
    **不在这里丢弃** —— 丢弃会让"来源给了东西但没法用"这件事在报告里消失。
    """
    aweme = _unwrap_item(node)
    if aweme is None:
        return None
    stats = aweme.get("statistics")
    video = aweme.get("video")
    author = aweme.get("author")
    return DiscoveryItem(
        platform=PLATFORM,
        platform_video_id=(str(aweme["aweme_id"]) if aweme.get("aweme_id") else None),
        source_url=(
            f"https://www.douyin.com/video/{aweme['aweme_id']}"
            if aweme.get("aweme_id")
            else None
        ),
        author_id=(
            str(_dig(author, "sec_uid") or _dig(author, "uid"))
            if _dig(author, "sec_uid") or _dig(author, "uid")
            else None
        ),
        author_name=(_dig(author, "nickname") or None),
        title=(aweme.get("desc") or None),
        published_at=_epoch_to_dt(aweme.get("create_time")),
        like_count=_int_or_none(_dig(stats, "digg_count")),
        comment_count=_int_or_none(_dig(stats, "comment_count")),
        collect_count=_int_or_none(_dig(stats, "collect_count")),
        share_count=_int_or_none(_dig(stats, "share_count")),
        play_count=_int_or_none(_dig(stats, "play_count")),
        matched_by=list(matched_by),
        non_video=looks_like_card(node),
    )


def _field_coverage(items: Sequence[DiscoveryItem]) -> Coverage:
    """统计本页**实际**拿到的字段。

    ``requested`` 是"期望字段数 × 条目数"，``received`` 是非空值个数。
    用逐条统计而不是"有没有这个键"，因为抖音经常给出键但值为空。

    ⚠️ **只统计视频条目**：卡片条目本来就不该有视频字段，把它算进去会让
    整页的 ``missing_fields`` 变成"10 个字段全缺"—— 而实际上 9 条视频是
    齐的。这个假象会反过来掩盖真正的字段缺失（实测踩过：搜索页报"全缺"，
    作者页报"不缺"，看数据才发现差别只是搜索页多了一条卡片）。
    """
    video_items = [i for i in items if not i.non_video]
    if not video_items:
        return Coverage(requested=0, received=0, missing_fields=list(EXPECTED_FIELDS))
    requested = len(EXPECTED_FIELDS) * len(video_items)
    received = 0
    missing: set[str] = set()
    for item in video_items:
        for name in EXPECTED_FIELDS:
            if getattr(item, name, None) is not None:
                received += 1
            else:
                missing.add(name)
    return Coverage(
        requested=requested,
        received=received,
        missing_fields=[n for n in EXPECTED_FIELDS if n in missing],
    )


def extract_items(payload: Any) -> list[Any]:
    """从载荷里取出条目列表。

    载荷可能是列表（作者增量 / 搜索），也可能是单个对象（详情），
    也可能是 ``{"aweme_list": [...]}`` 这种再包一层。
    """
    if payload is None:
        return []
    if isinstance(payload, list):
        return payload
    if isinstance(payload, Mapping):
        for key in ("aweme_list", "data", "list"):
            inner = payload.get(key)
            if isinstance(inner, list):
                return inner
        return [payload]
    return []


def _record_diagnosis(
    record: BridgeRecord | None, spec: ProbeSpec
) -> dict[str, Any] | None:
    """失败时把**定位根因所需的事实**全部带出来；成功时返回 ``None``。

    ⚠️ 实测教训（2026-10-01 20:14 那次受控检查）：这里原本只写
    ``{state, detail, endpoint}``，把 ``origin_host`` / ``error_name`` /
    ``http_status`` 全丢了。于是那一次 ``NETWORK_ERROR`` 成了一句**无法证伪**
    的结论 —— 既分不清"被风控拦"与"相对路径打到了别的域"，也分不清
    "连接被重置（``TypeError``）"与"服务端 5xx"。

    这里刻意**只摆事实、不下结论**：判定交给 :func:`classify_record`
    （以及 :meth:`BridgeRecord.looks_like_cors_block`），诊断只负责
    让"为什么"在证据里可查。
    """
    if record is None:
        # 桥接层**什么都没返回**——这是最需要诊断的一类，不能记成 None。
        return {"state": None, "detail": "no-record", "endpoint": spec.path}
    if record.state == STATE_DONE:
        return None
    detail = record.error
    if record.state == STATE_PENDING:
        # ⚠️ 2026-10-02：``pending`` 的 ``detail`` 原来是空的，于是"没落定"这句
        # 结论**没有可证伪的内容**。这里按**未落定的种类**写清楚，并附页内传输
        # 事实（``transport``）—— 请求到底发出去没有、挂了多久、状态迁移到哪一步。
        #
        # ⚠️ 2026-10-03 订正：本分支原来一律写"**探针已发起**，读取窗口内既无响应
        # 也无异常"。而这句在 ``fetch_called=False`` 时**与事实相反**（压根没有
        # 请求可响应），把排查方向指向网络，正好与"请求没发出"（脚本 / CSP / 页内
        # 执行错误）相反。本函数的契约是"**只摆事实、不下结论**"，所以这里只在
        # 事实**存在**时才写它；观测读拿不到就明写"无法判定"，**不替它挑一种**。
        if record.extra.get("never_appeared"):
            detail = ("页内从未出现该记录：探针脚本没有写入任何结果"
                      "（fetch 可能压根没被执行）")
        else:
            fetch_called = transport_fetch_called(record.extra.get("transport"))
            if fetch_called is False:
                detail = ("记录未落定：页内 fetch 未被调用（请求从未发出）—— "
                          "方向是探针脚本 / CSP / 页内执行错误，不是网络")
            elif fetch_called is True:
                detail = ("记录未落定：fetch 已调用，读取窗口内既无响应也无异常"
                          "（网络 / 风控 / Service Worker）")
            else:
                detail = ("记录未落定：页内观测读不可用，"
                          "无法判定 fetch 是否被调用过（不替它挑一种成因）")
    return {
        "state": record.state,
        "detail": detail,
        "error_name": record.error_name,
        "http_status": record.http_status,
        "content_type": record.content_type,
        "body_kind": record.body_kind,
        # 请求**实际发到了哪个 origin** —— 与 http_status 合看，
        # 才能把"风控真拦"与"页面被甩到验证域后相对路径打偏"分开。
        "origin_host": record.extra.get("origin_host"),
        "endpoint": spec.path,
        "elapsed_ms": record.elapsed_ms,
        "resolved_by": record.extra.get("resolved_by"),
        "read_attempts_used": record.extra.get("read_attempts_used"),
        # 未落定时的三条依据（见 bridge._collect / _transport_js）。
        "never_appeared": record.extra.get("never_appeared"),
        "aborted": record.extra.get("aborted"),
        "timeout_ms": record.extra.get("timeout_ms"),
        "note": record.extra.get("note"),
        "transport": record.extra.get("transport"),
    }


def _page_from_record(
    record: BridgeRecord | None,
    *,
    spec: ProbeSpec,
    capability: DiscoveryCapability,
    matched_by_for: Any,
) -> DiscoveryPage:
    """把一次取数结果装成 :class:`DiscoveryPage`。"""
    status = classify_record(record)
    items: list[DiscoveryItem] = []
    if status is DiscoveryStatus.OK and record is not None:
        for node in extract_items(record.payload):
            item = parse_aweme(node, matched_by=matched_by_for(node))
            if item is not None:
                items.append(item)
    coverage = _field_coverage(items)
    return DiscoveryPage(
        status=status,
        provider=PROVIDER_NAME,
        provider_version=PROVIDER_VERSION,
        capability=capability,
        items=items,
        next_cursor=(
            str(record.extra.get("next_cursor"))
            if record and record.extra.get("next_cursor") is not None
            else None
        ),
        has_more=bool(record.extra.get("has_more")) if record else False,
        coverage=coverage,
        evidence=Evidence(
            captured_at=utcnow(),
            raw_artifact_id=artifact_id(record.payload) if record else None,
        ),
        error=_record_diagnosis(record, spec),
    )


@dataclass
class DouyinProvider:
    """抖音适配器。所有取数都经过 :class:`PageBridge`（可真实可夹具）。"""

    bridge: PageBridge
    name: str = PROVIDER_NAME
    version: str = PROVIDER_VERSION
    base_params: Mapping[str, str] = field(
        default_factory=lambda: dict(DOUYIN_BASE_PARAMS)
    )
    #: 未显式给账号时，``list_author`` 需要的平台账号标识
    verified_at: datetime | None = None
    #: 最近一次 ``fetch_detail`` 见到的播放地址。
    #: ``acquire_media`` 只有拿到地址才能**真的去试**；试过之后"不支持"才是
    #: 实测结论，而不是写在代码里的一句断言（断言常量证明不了路径被执行）。
    _play_urls: dict[str, str] = field(default_factory=dict, repr=False)
    #: 预取缓存：真实桥接的上下文**不跨 CLI 进程**，所以一轮探针必须在
    #: **同一次 batch** 里跑完。``prefetch()`` 先灌满这个缓存，各方法再从这里读，
    #: 单方法调用（未预取时）仍会自己发一次请求。
    _records: dict[str, BridgeRecord] = field(default_factory=dict, repr=False)
    _media_cache: dict[str, MediaResult] = field(default_factory=dict, repr=False)

    # -------------------------------------------------------------- 声明

    def capabilities(self) -> dict[DiscoveryCapability, bool]:
        return dict(DECLARED_CAPABILITIES)

    def is_fixture(self) -> bool:
        return bool(getattr(self.bridge, "is_fixture", False))

    # -------------------------------------------------------------- 采集

    def _spec(
        self,
        probe_id: str,
        capability: DiscoveryCapability,
        path: str,
        params: Mapping[str, Any],
        *,
        send_uifid: bool = False,
        label: str = "",
    ) -> ProbeSpec:
        merged = {**self.base_params, **params}
        return ProbeSpec(
            probe_id=probe_id,
            path=path,
            params={k: v for k, v in merged.items() if v is not None},
            capability=capability,
            send_uifid=send_uifid,
            label=label,
        )

    def _fetch(self, spec: ProbeSpec) -> BridgeRecord | None:
        """取一次结果：**优先读预取缓存**，没有才自己发一次请求（并回填缓存）。

        这条缓存是"一次 batch 跑完一轮"的关键：真实桥接的上下文不跨 CLI 进程，
        逐个方法各发一次请求既慢又会重复导航。回填则保证同一条数据不会为了
        "先看结果再决定"而被取两次。
        """
        if spec.probe_id in self._records:
            return self._records[spec.probe_id]
        fetched = self.bridge.run_probes([spec])
        self._records.update(fetched)
        return fetched.get(spec.probe_id)

    def prefetch(self, specs: Sequence[ProbeSpec]) -> dict[str, BridgeRecord]:
        """**一次** batch 跑完所有给定探针，灌进缓存。"""
        self._records.update(self.bridge.run_probes(specs))
        return self._records

    # ---- 规约构造：plan_specs 与方法必须共用同一套 probe_id，否则预取会静默落空

    def _search_spec(self, query: str, *, cursor: str | None = None, limit: int = 30,
                     sort: str | None = None, time_filter: str | None = None) -> ProbeSpec:
        return self._spec(
            probe_id=f"search::{query}::{cursor or 0}",
            capability=DiscoveryCapability.SEARCH,
            path=DOUYIN_ENDPOINTS["search"],
            params={
                "keyword": query,
                "search_channel": "aweme_video_web",
                "sort_type": SORT_TYPE_BY_NAME.get(sort or "relevance", 0),
                "publish_time": PUBLISH_TIME_BY_NAME.get(time_filter or "unlimited", 0),
                "search_source": "normal_search",
                "query_correct_type": "1",
                "is_filter_search": 0,
                "offset": cursor or 0,
                "count": limit,
            },
            label=f"关键词搜索「{query}」",
        )

    def _author_spec(self, author_id: str, *, cursor: str | None = None) -> ProbeSpec:
        return self._spec(
            probe_id=f"author::{author_id}::{cursor or 0}",
            capability=DiscoveryCapability.LIST_AUTHOR,
            path=DOUYIN_ENDPOINTS["list_author"],
            params={"sec_user_id": author_id, "max_cursor": cursor or 0, "count": 20},
            label=f"对标账号增量（{author_id[:8]}…）",
        )

    def _detail_spec(self, platform_video_id: str) -> ProbeSpec:
        return self._spec(
            probe_id=f"detail::{platform_video_id}",
            capability=DiscoveryCapability.FETCH_DETAIL,
            path=DOUYIN_ENDPOINTS["fetch_detail"],
            params={"aid": "6383", "aweme_id": platform_video_id},
            send_uifid=True,
            label=f"视频详情（{platform_video_id}）",
        )

    def _health_spec(self) -> ProbeSpec:
        return self._spec(
            probe_id="health::hot",
            capability=DiscoveryCapability.HEALTH,
            path=DOUYIN_ENDPOINTS["health"],
            params={"count": 20},
            label="健康对照·热搜榜",
        )

    def plan_specs(
        self,
        *,
        queries: Sequence[str] = (),
        author_ids: Sequence[str] = (),
        video_ids: Sequence[str] = (),
        include_health: bool = True,
        sort: str | None = None,
        time_filter: str | None = None,
        limit: int = 30,
    ) -> list[ProbeSpec]:
        """给一轮探针规约出**全部**探针，供 :meth:`prefetch` 一次跑完。"""
        specs: list[ProbeSpec] = []
        if include_health:
            specs.append(self._health_spec())
        specs += [self._search_spec(q, sort=sort, time_filter=time_filter, limit=limit)
                  for q in queries]
        specs += [self._author_spec(a) for a in author_ids]
        specs += [self._detail_spec(v) for v in video_ids]
        return specs

    def search(
        self,
        query: str,
        *,
        cursor: str | None = None,
        limit: int = 30,
        sort: str | None = None,
        time_filter: str | None = None,
    ) -> DiscoveryPage:
        """关键词搜索。"""
        spec = self._search_spec(query, cursor=cursor, limit=limit, sort=sort,
                                 time_filter=time_filter)
        return _page_from_record(
            self._fetch(spec),
            spec=spec,
            capability=DiscoveryCapability.SEARCH,
            matched_by_for=lambda node: [f"kw:{query}"],
        )

    def list_author(
        self, author_id: str, *, cursor: str | None = None, since: str | None = None
    ) -> DiscoveryPage:
        """对标账号增量。"""
        spec = self._author_spec(author_id, cursor=cursor)
        return _page_from_record(
            self._fetch(spec),
            spec=spec,
            capability=DiscoveryCapability.LIST_AUTHOR,
            matched_by_for=lambda node: [f"author:{author_id}"],
        )

    def fetch_detail(self, platform_video_id: str) -> ReferenceDetail:
        """单条视频详情。"""
        spec = self._detail_spec(platform_video_id)
        record = self._fetch(spec)
        status = classify_record(record)
        payload = record.payload if record and status is DiscoveryStatus.OK else None
        aweme = _unwrap_item(payload) if payload is not None else None
        if aweme is None:
            return ReferenceDetail(
                platform=PLATFORM,
                platform_video_id=platform_video_id,
                status=status,
                provider=PROVIDER_NAME,
                provider_version=PROVIDER_VERSION,
                source_url=f"https://www.douyin.com/video/{platform_video_id}",
                evidence=Evidence(captured_at=utcnow()),
                error=(
                    {"state": record.state, "detail": record.error} if record else None
                ),
                note="未取到详情载荷",
            )
        item = parse_aweme(aweme)
        stats = aweme.get("statistics")
        video = aweme.get("video")
        url_list = _dig(video, "play_addr", "url_list")
        if url_list:
            # 记下来，供 acquire_media 真的去试一次（不落盘、不入证据）
            self._play_urls[platform_video_id] = str(url_list[0])
        detail = ReferenceDetail(
            platform=PLATFORM,
            platform_video_id=platform_video_id,
            status=status,
            provider=PROVIDER_NAME,
            provider_version=PROVIDER_VERSION,
            source_url=f"https://www.douyin.com/video/{platform_video_id}",
            author_id=item.author_id if item else None,
            author_name=item.author_name if item else None,
            title=item.title if item else None,
            description=(aweme.get("desc") or None),
            published_at=item.published_at if item else None,
            duration_ms=_int_or_none(_dig(video, "duration")),
            like_count=_int_or_none(_dig(stats, "digg_count")),
            comment_count=_int_or_none(_dig(stats, "comment_count")),
            collect_count=_int_or_none(_dig(stats, "collect_count")),
            share_count=_int_or_none(_dig(stats, "share_count")),
            play_count=_int_or_none(_dig(stats, "play_count")),
            # 有播放地址只是**元数据**，不等于拿到了可拆解文件
            play_url_seen=bool(url_list),
            media=MediaResult(
                state=MediaState.UNSUPPORTED,
                reference_id=platform_video_id,
                # 本次只取详情，**没有**单独尝试下载 ⇒ 不能在这里断言原因。
                # 真正的原因由 acquire_media 现场试出来（见其 docstring）。
                note="本次仅取详情，未单独尝试下载媒体",
            ),
            evidence=Evidence(
                captured_at=utcnow(),
                raw_artifact_id=artifact_id(aweme),
            ),
        )

        return detail

    def acquire_media(self, reference_id: str, output_dir: str) -> MediaResult:
        """尝试取媒体文件（**真的去取一次**，不落盘）。

        为什么要真的试：把"媒体不支持"写成返回值里的常量，是**自证循环** ——
        断言一个常量等于没有验证任何东西。因此这里必须有播放地址时先发一次
        64KB 的 Range 请求，让结论由传输层事实支撑。

        取数成功也只报 ``PARTIAL``：64KB 不是完整视频，把它当"拿到了素材"
        会让下游拆解任务拿一个截断文件去跑。
        """
        url = self._play_urls.get(reference_id)
        if not url:
            return MediaResult(
                state=MediaState.UNSUPPORTED,
                reference_id=reference_id,
                note="未取到播放地址，因此未尝试下载（先取详情再试）",
            )
        if reference_id in self._media_cache:
            return self._media_cache[reference_id]

        spec = ProbeSpec(
            probe_id=f"media::{reference_id}",
            path=url,
            params={},
            capability=DiscoveryCapability.ACQUIRE_MEDIA,
            mode="range",
            label=f"媒体直连探活（{reference_id}）",
        )
        record = self._fetch(spec)

        result = self._result_for_media_attempt(reference_id, record)
        self._media_cache[reference_id] = result
        return result

    def _result_for_media_attempt(
        self, reference_id: str, record: BridgeRecord | None
    ) -> MediaResult:
        if record is not None and record.http_status in (200, 206) and record.payload_nonempty:
            return MediaResult(
                state=MediaState.PARTIAL,
                reference_id=reference_id,
                bytes_written=record.body_len,
                content_type=record.content_type,
                blocked_by=None,
                note=(
                    f"页内可读 CDN 字节（HTTP {record.http_status}，"
                    f"{record.body_len} 字节）；但这只是探活片段，"
                    "完整文件请用本机下载工具获取后再导入"
                ),
            )

        blocked = "cors" if (record is None or record.looks_like_cors_block()) else "http"
        return MediaResult(
            state=MediaState.UNSUPPORTED if blocked == "cors" else MediaState.UNAVAILABLE,
            reference_id=reference_id,
            content_type=record.content_type if record else None,
            blocked_by=blocked,
            note=(
                MEDIA_UNSUPPORTED_NOTE
                if blocked == "cors"
                else f"媒体地址本次不可用（HTTP {record.http_status if record else '无响应'}）"
            ),
        )

    # -------------------------------------------------------------- 健康

    def health(self) -> CapabilityHealth:
        """整体健康：以热搜榜作为"网络 + 签名链路"的对照。

        注意它**只**证明链路健康，不代表任何一种采集能力可用（T10）——
        所以返回的 ``capability`` 是 ``HEALTH`` 而不是 ``SEARCH``。
        """
        spec = self._health_spec()
        record = self._fetch(spec)
        status = classify_record(record)
        payload = record.payload if record else None
        fields = sorted(payload.keys())[:24] if isinstance(payload, Mapping) else []
        return CapabilityHealth(
            capability=DiscoveryCapability.HEALTH,
            status=status,
            provider=PROVIDER_NAME,
            provider_version=PROVIDER_VERSION,
            configured=True,
            last_verified_at=utcnow() if record and record.finished else None,
            verify_query="hot_search_list(count=20)",
            returned_fields=fields,
            failure_reason=(record.error if record and record.error else None),
            note="仅证明网络与签名链路健康，不等价于任一采集能力可用",
        )

    def health_control_passed(self) -> bool:
        """:func:`classify_empty` 需要的"健康对照通过"。"""
        return self.health().status is DiscoveryStatus.OK

    # -------------------------------------------------------------- 一轮取数

    def run_round(
        self,
        *,
        queries: Sequence[str],
        author_ids: Sequence[str] = (),
        budget: RoundBudget | None = None,
        sort: str | None = None,
        time_filter: str | None = None,
    ) -> tuple[list[DiscoveryPage], RoundBudget]:
        """跑一轮发现，**先查预算再动手**（P3.1）。

        返回的是"各查询的原始页"而不是"合并后的候选池"：去重与配额属规则层，
        在这里做会让两件事的失败无法区分。
        """
        budget = budget or RoundBudget()
        pages: list[DiscoveryPage] = []

        for query in queries:
            reason = budget.stop_reason()
            if reason:
                pages.append(self._aborted(capability=DiscoveryCapability.SEARCH,
                                           reason=reason))
                break
            budget.reserve_query()
            page = self.search(query, limit=budget.per_query_limit,
                               sort=sort, time_filter=time_filter)
            page.items = budget.clamp_page(page.items)
            page.stop_reason = self._page_stop(budget, None, page)
            pages.append(page)

        for author_id in author_ids:
            reason = budget.stop_reason()
            if reason:
                pages.append(self._aborted(capability=DiscoveryCapability.LIST_AUTHOR,
                                           reason=reason))
                break
            budget.reserve_query()
            page = self.list_author(author_id)
            page.items = budget.clamp_page(page.items)
            page.stop_reason = self._page_stop(budget, None, page)
            pages.append(page)

        return pages, budget

    @staticmethod
    def _page_stop(
        budget: RoundBudget, previous_cursor: str | None, page: DiscoveryPage
    ) -> str | None:
        from .provider import stop_after_page

        return stop_after_page(budget=budget, previous_cursor=previous_cursor, page=page)

    @staticmethod
    def _aborted(*, capability: DiscoveryCapability, reason: str) -> DiscoveryPage:
        """预算用尽 / 取消后追加的**收尾页**。

        保留它而不是直接不发：否则报告里看不出"这一轮是被预算截断的"，
        会被误读成"没有更多结果"。
        """
        return DiscoveryPage(
            status=DiscoveryStatus.OK,
            provider=PROVIDER_NAME,
            provider_version=PROVIDER_VERSION,
            capability=capability,
            items=[],
            stop_reason=reason,
            evidence=Evidence(captured_at=utcnow()),
        )

    # -------------------------------------------------------------- 能力矩阵

    def capability_matrix(
        self,
        *,
        search_query: str | None = None,
        author_id: str | None = None,
        video_id: str | None = None,
    ) -> CapabilityMatrix:
        """**实测**四种能力，产出独立健康矩阵（T10）。

        四种能力分别真实调用一次；媒体能力在没有下载通路时直接给出
        ``UNSUPPORTED`` 而不假装尝试。

        四个条目走**同一个构造器** ``_entry``：P2 的教训是"同语义的回报体
        各写各的，必有一处漏字段"，而这里漏掉 ``is_fixture`` 的后果尤其重
        —— 那会让夹具样本被当成真实证据（正是关卡禁止的）。
        """
        matrix = CapabilityMatrix(
            provider=self.name,
            provider_version=self.version,
            declared=self.capabilities(),
        )
        fixture = self.is_fixture()

        def _entry(
            capability: DiscoveryCapability,
            *,
            status: DiscoveryStatus,
            last_verified_at: datetime | None,
            verify_query: str,
            configured: bool = True,
            returned_fields: Sequence[str] = (),
            failure_reason: str | None = None,
            blocked_by: str | None = None,
            note: str | None = None,
        ) -> CapabilityHealth:
            return CapabilityHealth(
                capability=capability,
                status=status,
                provider=self.name,
                provider_version=self.version,
                configured=configured,
                last_verified_at=last_verified_at,
                verify_query=verify_query,
                returned_fields=list(returned_fields),
                failure_reason=failure_reason,
                blocked_by=blocked_by,
                # 夹具标记在这里统一落位，任何新增条目都不会漏
                is_fixture=fixture,
                note=(
                    note
                    if not fixture
                    else (note + "；" if note else "") + "样本来自夹具，仅证明内部处理正确"
                ),
            )

        if search_query:
            page = self.search(search_query, limit=5)
            matrix.add(_entry(
                DiscoveryCapability.SEARCH,
                status=page.status,
                last_verified_at=page.evidence.captured_at,
                verify_query=f"search({search_query!r})",
                returned_fields=[
                    k for k in ("platform_video_id", "author_id", "title",
                                "published_at", "like_count")
                    if any(getattr(i, k, None) is not None for i in page.items)
                ],
                failure_reason=(
                    None if page.status is DiscoveryStatus.OK
                    else f"status={page.status.value}"
                ),
                note=f"返回 {len(page.items)} 条",
            ))

        if author_id:
            page = self.list_author(author_id)
            matrix.add(_entry(
                DiscoveryCapability.LIST_AUTHOR,
                status=page.status,
                last_verified_at=page.evidence.captured_at,
                verify_query=f"list_author({author_id[:8]}…)",
                failure_reason=(
                    None if page.status is DiscoveryStatus.OK
                    else f"status={page.status.value}"
                ),
                note=f"返回 {len(page.items)} 条",
            ))

        if video_id:
            detail = self.fetch_detail(video_id)
            matrix.add(_entry(
                DiscoveryCapability.FETCH_DETAIL,
                status=detail.status,
                last_verified_at=detail.evidence.captured_at,
                verify_query=f"fetch_detail({video_id})",
                failure_reason=(
                    None if detail.status is DiscoveryStatus.OK
                    else f"status={detail.status.value}"
                ),
                note=(
                    None if detail.status is DiscoveryStatus.OK
                    else detail.media_limitation()
                ),
            ))

        # 媒体能力：真的去试一次，再如实报告（不假装尝试、也不空口断言）
        media = self.acquire_media(video_id or "unknown", output_dir="")
        media_status = {
            MediaState.OK: DiscoveryStatus.OK,
            MediaState.PARTIAL: DiscoveryStatus.PARTIAL,
            MediaState.UNAVAILABLE: DiscoveryStatus.MEDIA_UNAVAILABLE,
            MediaState.UNSUPPORTED: DiscoveryStatus.UNSUPPORTED,
        }[media.state]
        matrix.add(_entry(
            DiscoveryCapability.ACQUIRE_MEDIA,
            status=media_status,
            last_verified_at=utcnow(),
            verify_query="acquire_media(range 0-65535)",
            blocked_by=media.blocked_by,
            failure_reason=media.note if not media.usable else None,
            note=(
                "声明为不支持，与实测一致" if not media.usable
                else "实测可读：声明可能已过时（见声明不一致项）"
            ),
        ))
        return matrix


def author_since_cutoff(days: int, *, now: datetime | None = None) -> datetime:
    """``list_author`` 的增量起点（naive UTC，与本工程其它模块一致）。"""
    base = now or utcnow()
    return base - timedelta(days=days)


def collect_identifiable(pages: Sequence[DiscoveryPage]) -> list[DiscoveryItem]:
    """汇总所有可标识条目（不在此去重；去重是规则层 ``dedupe`` 的职责）。"""
    out: list[DiscoveryItem] = []
    for page in pages:
        out.extend(page.identifiable)
    return out
