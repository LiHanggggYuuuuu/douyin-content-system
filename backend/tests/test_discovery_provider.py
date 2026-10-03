"""P3 采集层测试（验收 T10 / T11 / T12）。

组织原则：**每条用例对应验收原文里的一句话**，且尽量让断言落在"能被证伪的
事实上"，而不是"代码里有个常量"。

⚠️ 关于夹具的自我限制：本文件全部用 :class:`FixtureBridge`，因此它只能证明
**内部处理正确**，不能证明来源可用（P3 关卡原文："夹具只证明内部处理正确"）。
"自动发现可用"的真实判定必须由 ``p3_2`` 实测脚本给出。
"""
from __future__ import annotations

import re

import pytest

from app.services.discovery import (
    COLLECTION_CAPABILITIES,
    ChannelKind,
    ChannelRegistry,
    ConfigState,
    DegradeMode,
    DiscoveryCapability,
    DiscoveryItem,
    DiscoveryPage,
    DiscoveryStatus,
    DouyinProvider,
    MediaState,
    QuarantineReason,
    RoundBudget,
    StopReasons,
    apply_diagnosis,
    auto_discovery_available,
    channel_from_selection_row,
    classify_empty,
    counts_as_negative_evidence,
    cursor_stalled,
    health_from_channel,
    looks_like_card,
    parse_aweme,
    registry_from_rows,
)
from app.services.discovery.bridge import (
    INSPECT_MARKER,
    STATE_BLOCKED,
    STATE_DONE,
    STATE_ERROR,
    STATE_PENDING,
    BridgeRecord,
    FixtureBridge,
    ProbeSpec,
    _unwrap,
    classify_host,
    classify_record,
    first_payload,
    navigation_plan,
    payload_is_nonempty,
    transport_fetch_called,
)


# ============================================================ 构造工具


def aweme(
    video_id: str,
    *,
    likes: int | None = 100,
    with_stats: bool = True,
    with_play: bool = False,
) -> dict:
    node: dict = {
        "aweme_id": video_id,
        "desc": f"示例文案 {video_id}",
        "create_time": 1750000000,
        "author": {"sec_uid": "SEC_ABC", "uid": "123", "nickname": "某作者"},
        "video": {"duration": 15000},
    }
    if with_stats:
        node["statistics"] = {
            "digg_count": likes,
            "comment_count": 10,
            "collect_count": 5,
            "share_count": 2,
        }
    if with_play:
        node["video"]["play_addr"] = {"url_list": ["https://cdn.example.com/v.mp4"]}
    return node


def search_body(items: list, *, status_code: int = 0) -> dict:
    return {"status_code": status_code, "data": items}


def record(
    probe_id: str,
    *,
    http_status: int = 200,
    body_kind: str = "JSON",
    status_code: int = 0,
    payload=None,
    nonempty: bool | None = None,
    login_tip: bool = False,
    state: str = STATE_DONE,
) -> BridgeRecord:
    return BridgeRecord(
        probe_id=probe_id,
        state=state,
        http_status=http_status,
        body_kind=body_kind,
        json_status_code=status_code,
        json_login_tip=login_tip,
        payload=payload,
        payload_nonempty=(
            payload_is_nonempty(payload) if nonempty is None else nonempty
        ),
        is_fixture=False,
    )


def provider_with(**responses) -> DouyinProvider:
    """按 ``probe_id`` 或端点路径给夹具响应。"""
    return DouyinProvider(bridge=FixtureBridge(responses=responses))


def provider_for_search(items: list) -> DouyinProvider:
    return DouyinProvider(
        bridge=FixtureBridge(responses={"/aweme/v1/web/general/search/single/":
                                        search_body(items)})
    )


# ============================================================ T10 能力矩阵


def test_four_capabilities_are_reported_independently():
    """T10：四种能力独立呈现 —— 搜索通不代表媒体能下。"""
    p = provider_for_search([aweme("7001")])
    matrix = p.capability_matrix(search_query="项链", video_id="7001")
    # 四种能力都要出现在矩阵里：缺失是有歧义的（"不支持"还是"没测"？）
    view = matrix.as_dict()
    assert set(view["capabilities"]) == {c.value for c in COLLECTION_CAPABILITIES}
    assert view["unprobed"] == ["list_author"]  # 这轮没探作者，要显式列出
    assert matrix.get(DiscoveryCapability.SEARCH).usable is True
    assert matrix.get(DiscoveryCapability.ACQUIRE_MEDIA).usable is False
    # 关键：媒体能力不因搜索可用而变可用
    assert DiscoveryCapability.ACQUIRE_MEDIA not in matrix.usable_capabilities


def test_media_capability_reports_a_reason_it_was_not_obtained():
    """T10：无下载能力时要显示**对应限制**，不能只说"失败"。"""
    p = provider_for_search([aweme("7001")])
    media = p.capability_matrix(search_query="x", video_id="7001").get(
        DiscoveryCapability.ACQUIRE_MEDIA
    )
    assert media.status is DiscoveryStatus.UNSUPPORTED
    assert media.failure_reason and "播放地址" in media.failure_reason


def test_media_blocked_by_cors_is_named_from_a_real_attempt():
    """媒体"不支持"必须来自一次现场尝试，而不是写在代码里的常量。

    夹具模拟"页内读 CDN 被跨域拦"：读取抛 TypeError 且没有 HTTP 状态。
    """
    p = DouyinProvider(bridge=FixtureBridge(responses={
        "/aweme/v1/web/aweme/detail/": {"aweme_detail": aweme("7001", with_play=True)},
        "media::7001": BridgeRecord(
            probe_id="media::7001", state=STATE_ERROR,
            error_name="TypeError", error="Failed to fetch", is_fixture=True,
        ),
    }))
    detail = p.fetch_detail("7001")  # 先取详情，才拿得到播放地址
    assert detail.play_url_seen is True
    media = p.acquire_media("7001", output_dir="")
    assert media.state is MediaState.UNSUPPORTED
    assert media.blocked_by == "cors"
    assert media.note and "跨域" in media.note


def test_media_readable_bytes_do_not_count_as_a_complete_file():
    """只取到 64KB 探活片段 —— 不能当成"拿到了素材"。"""
    p = DouyinProvider(bridge=FixtureBridge(responses={
        "/aweme/v1/web/aweme/detail/": {"aweme_detail": aweme("7002", with_play=True)},
        "media::7002": BridgeRecord(
            probe_id="media::7002", state=STATE_DONE, http_status=206,
            content_type="video/mp4", body_len=65536, body_kind="BINARY",
            payload_nonempty=True, is_fixture=True,
        ),
    }))
    p.fetch_detail("7002")
    media = p.acquire_media("7002", output_dir="")
    assert media.state is MediaState.PARTIAL
    assert media.usable is False
    assert media.bytes_written == 65536


def test_metadata_with_play_url_is_still_not_decomposable():
    """T10：不把"只有元数据"的任务当可拆解视频。"""
    detail_body = {"aweme_detail": aweme("7002", with_play=True)}
    p = provider_with(**{"/aweme/v1/web/aweme/detail/": detail_body})
    detail = p.fetch_detail("7002")
    assert detail.status is DiscoveryStatus.OK
    assert detail.play_url_seen is True  # 元数据里有播放地址
    assert detail.decomposable is False  # 但仍不可拆解
    assert detail.media_limitation()  # 且必须给出具体限制说明


def test_declared_unsupported_matches_observed_media_state():
    """声明与实测必须一致，否则矩阵会报出无意义的不一致项。

    如果哪天把 ``DECLARED_CAPABILITIES`` 里的媒体改成 True 却仍返回
    UNSUPPORTED，这条会失败 —— 这正是想要的：声明与实测的分歧必须有人
    处理，而不是被静默折叠掉。
    """
    p = DouyinProvider(bridge=FixtureBridge(responses={
        "/aweme/v1/web/general/search/single/": search_body([aweme("7001")]),
        "/aweme/v1/web/aweme/detail/": {"aweme_detail": aweme("7001")},
    }))
    matrix = p.capability_matrix(search_query="x", video_id="7001")
    assert matrix.declaration_mismatches() == []


def test_declaration_mismatch_fires_when_a_declared_capability_fails():
    """声明支持但实测失败 → 会被报出来（不是静默降级）。"""
    # 只给搜索夹具，详情探针必然失败
    p = provider_for_search([aweme("7001")])
    matrix = p.capability_matrix(search_query="x", video_id="7001")
    mismatches = matrix.declaration_mismatches()
    assert [m["capability"] for m in mismatches] == ["fetch_detail"]
    assert mismatches[0]["kind"] == "DECLARED_BUT_UNUSABLE"


def test_declaration_mismatch_is_reported_in_both_directions():
    """声明过时要能被发现：只报"声明支持但坏了"会漏掉"其实能跑"。"""
    from app.services.discovery.provider import CapabilityMatrix
    from app.services.discovery import CapabilityHealth

    matrix = CapabilityMatrix(provider="p", provider_version="1")
    matrix.declared = {
        DiscoveryCapability.SEARCH: False,
        DiscoveryCapability.ACQUIRE_MEDIA: True,
    }
    matrix.add(CapabilityHealth(
        capability=DiscoveryCapability.SEARCH, status=DiscoveryStatus.OK,
        provider="p", last_verified_at=__import__("datetime").datetime(2026, 9, 28),
    ))
    matrix.add(CapabilityHealth(
        capability=DiscoveryCapability.ACQUIRE_MEDIA,
        status=DiscoveryStatus.UNSUPPORTED, provider="p",
        failure_reason="cors",
    ))
    kinds = {m["kind"] for m in matrix.declaration_mismatches()}
    assert kinds == {"UNDECLARED_BUT_USABLE", "DECLARED_BUT_UNUSABLE"}


def test_declared_capability_without_a_probe_is_not_usable():
    """T10：声明 ≠ 可用。没实测过的能力不能进可用列表。"""
    p = provider_for_search([aweme("7001")])
    matrix = p.capability_matrix(search_query="项链")  # 未探测作者/详情
    assert DiscoveryCapability.SEARCH in matrix.usable_capabilities
    assert DiscoveryCapability.LIST_AUTHOR not in matrix.usable_capabilities
    assert DiscoveryCapability.FETCH_DETAIL not in matrix.usable_capabilities


def test_fixture_samples_cannot_declare_auto_discovery_available():
    """T10 关卡原文：夹具只证明内部处理正确，不证明来源可用。"""
    p = provider_for_search([aweme("7001")])
    assert p.is_fixture() is True
    matrix = p.capability_matrix(search_query="项链", video_id="7001")
    assert auto_discovery_available(matrix) is False


def test_real_sample_can_declare_auto_discovery_available():
    """规则本身要能判真：非夹具 + 命中 + 已验证 ⇒ 可宣布可用。

    （真实证据由 ``p3_2`` 实测脚本产出；此处只钉住判定规则。）
    """

    class RealishBridge:
        is_fixture = False

        def run_probes(self, specs):
            return {
                s.probe_id: record(
                    s.probe_id,
                    payload=search_body([aweme("7001")]),
                )
                for s in specs
            }

    p = DouyinProvider(bridge=RealishBridge())
    matrix = p.capability_matrix(search_query="项链", video_id="7001")
    assert auto_discovery_available(matrix) is True


def test_media_only_capability_cannot_justify_auto_discovery():
    """媒体能力不能替代发现样本：它证明能下载，不证明能取到候选。"""
    from app.services.discovery.provider import CapabilityMatrix
    from app.services.discovery import CapabilityHealth
    from datetime import datetime

    matrix = CapabilityMatrix(provider="p", provider_version="1")
    matrix.add(CapabilityHealth(
        capability=DiscoveryCapability.ACQUIRE_MEDIA, status=DiscoveryStatus.OK,
        provider="p", last_verified_at=datetime(2026, 9, 28),
    ))
    assert auto_discovery_available(matrix) is False


# ============================================================ T11 不确定空结果


def test_status_zero_with_empty_data_is_unknown_empty():
    """T11：status=0 + data=[] 且无其他健康证据 → UNKNOWN_EMPTY。"""
    p = provider_with(**{"/aweme/v1/web/general/search/single/": search_body([])})
    page = p.search("项链")
    assert page.status is DiscoveryStatus.UNKNOWN_EMPTY
    assert page.items == []


def test_active_empty_requires_evidence_not_inference():
    """T11：只有对照通过或来源显式声明，才能升级为 OK_EMPTY。"""
    assert classify_empty(raw_status_code=0, data=[], health_control_passed=False) \
        is DiscoveryStatus.UNKNOWN_EMPTY
    assert classify_empty(raw_status_code=0, data=[], health_control_passed=True) \
        is DiscoveryStatus.OK_EMPTY
    assert classify_empty(raw_status_code=0, data=[], health_control_passed=False,
                          explicit_normal_empty=True) is DiscoveryStatus.OK_EMPTY


def test_neither_empty_state_is_negative_evidence():
    """T11：两种空都不进商品市场判断的负样本统计。"""
    assert counts_as_negative_evidence(DiscoveryStatus.UNKNOWN_EMPTY) is False
    assert counts_as_negative_evidence(DiscoveryStatus.OK_EMPTY) is False
    assert counts_as_negative_evidence(DiscoveryStatus.OK) is True


def test_unknown_empty_page_does_not_continue_paging():
    """空/失败页继续翻页只会在同一故障上重复烧预算。"""
    from app.services.discovery.provider import STOP_ERROR, stop_after_page

    p = provider_with(**{"/aweme/v1/web/general/search/single/": search_body([])})
    page = p.search("项链")
    reason = stop_after_page(budget=RoundBudget(), previous_cursor=None, page=page)
    assert reason == STOP_ERROR


# ============================================================ T12 降级与兜底


def test_name_only_author_row_is_not_configured():
    """T12：只有名字且 URL 为空的记录不能当已接通来源。"""
    ch = channel_from_selection_row({"channel_id": "a1", "kind": "AUTHOR",
                                     "display_name": "Feu", "url": None})
    assert ch.config_state is ConfigState.NOT_CONFIGURED
    assert ch.runnable is False
    assert ch.has_identity is False


def test_blank_identity_is_treated_as_missing():
    """空白串也是"没有身份"，不能因为字段存在就算配置好了。"""
    ch = channel_from_selection_row({"channel_id": "a2", "kind": "AUTHOR",
                                     "display_name": "Feu", "url": "   ",
                                     "account_id": ""})
    assert ch.config_state is ConfigState.NOT_CONFIGURED


def test_search_disabled_author_channel_still_runs():
    """T12：停用搜索来源、保留对标来源 → 可用来源继续。"""
    search = channel_from_selection_row(
        {"channel_id": "s1", "kind": "SEARCH", "provider": "douyin", "enabled": False}
    )
    author = channel_from_selection_row(
        {"channel_id": "a1", "kind": "AUTHOR", "provider": "douyin",
         "display_name": "Feu", "url": "https://www.douyin.com/user/SEC_ABC"}
    )
    decision = ChannelRegistry(channels=[search, author]).decide()
    assert decision.mode is DegradeMode.FULL
    assert decision.runnable_channels == ["a1"]
    assert decision.auto_discovery_blocked is False


def test_one_halted_channel_does_not_take_down_the_others():
    """单个来源登录失效只让它自己退场。"""
    author = channel_from_selection_row(
        {"channel_id": "a1", "kind": "AUTHOR", "provider": "douyin",
         "account_id": "SEC_ABC"}
    )
    apply_diagnosis(author, status=DiscoveryStatus.AUTH_REQUIRED, reason="需登录")
    search = channel_from_selection_row(
        {"channel_id": "s1", "kind": "SEARCH", "provider": "douyin"}
    )
    decision = ChannelRegistry(channels=[author, search]).decide()
    assert decision.mode is DegradeMode.FULL
    assert decision.runnable_channels == ["s1"]
    assert decision.failed_channels == ["a1"]


def test_all_sources_limited_falls_back_to_manual_import():
    """T12：两者都受限 → 保留任务 + 说明人工导入方式 + 自动发现仍阻塞。"""
    author = channel_from_selection_row(
        {"channel_id": "a1", "kind": "AUTHOR", "provider": "douyin",
         "account_id": "SEC_ABC"}
    )
    apply_diagnosis(author, status=DiscoveryStatus.AUTH_REQUIRED, reason="需登录")
    search = channel_from_selection_row(
        {"channel_id": "s1", "kind": "SEARCH", "provider": "douyin"}
    )
    apply_diagnosis(search, status=DiscoveryStatus.ACCESS_LIMITED, reason="429")

    decision = ChannelRegistry(channels=[search, author]).decide()
    assert decision.mode is DegradeMode.MANUAL_ONLY
    assert decision.next_step and "人工导入" in decision.next_step
    assert decision.auto_discovery_blocked is True
    assert decision.research_task_kept is True
    assert decision.runnable_channels == []


def test_manual_import_channel_is_not_an_automatic_source():
    """人工导入是兜底通道，不能把"自动来源全挂"算成"还有来源可用"。"""
    imported = channel_from_selection_row(
        {"channel_id": "m1", "kind": "MANUAL_IMPORT", "provider": "local"}
    )
    decision = ChannelRegistry(channels=[imported]).decide()
    assert decision.mode is DegradeMode.MANUAL_ONLY


def test_not_configured_channel_health_says_unconfigured():
    """T12 要求"明确未配置"，且要与"配置了但坏了"分开。"""
    ch = channel_from_selection_row({"channel_id": "a3", "kind": "AUTHOR",
                                     "display_name": "只有名字"})
    health = health_from_channel(ch, DiscoveryCapability.LIST_AUTHOR)
    assert health.configured is False
    assert health.usable is False
    assert health.status is DiscoveryStatus.UNSUPPORTED


def test_registry_from_rows_summarizes_states():
    reg = registry_from_rows([
        {"channel_id": "a1", "kind": "AUTHOR", "display_name": "有链接",
         "url": "https://www.douyin.com/user/SEC"},
        {"channel_id": "a2", "kind": "AUTHOR", "display_name": "只有名字"},
    ])
    summary = reg.as_dict()
    assert summary["runnable"] == ["a1"]
    assert summary["not_configured"] == ["a2"]


# ============================================================ 预算与游标


def test_budget_is_checked_before_the_request():
    """P3.1：先检查轮预算与取消 —— 超限要表现成"没发请求"，不是"多发一次"。"""
    p = provider_for_search([aweme("7001")])
    budget = RoundBudget(max_queries=1)
    pages, _ = p.run_round(queries=["a", "b", "c"], budget=budget)
    assert budget.queries_used == 1
    assert pages[-1].stop_reason == StopReasons.BUDGET
    assert pages[-1].items == []


def test_each_query_is_clamped_to_thirty_samples():
    """T13：每查询最多 30 个样本 —— 来源给多了要截断并如实记录。"""
    many = [aweme(f"80{i:03d}") for i in range(40)]
    p = provider_for_search(many)
    budget = RoundBudget()
    pages, _ = p.run_round(queries=["a"], budget=budget)
    assert len(pages[0].items) == 30
    assert budget.samples_seen == 30


def test_cancel_stops_the_round():
    """P3.1："先检查轮预算与取消"。"""
    p = provider_for_search([aweme("7001")])
    budget = RoundBudget()
    budget.cancel("用户取消")
    pages, _ = p.run_round(queries=["a", "b"], budget=budget)
    assert pages[0].stop_reason == StopReasons.CANCELLED
    assert budget.queries_used == 0


def test_budget_rejects_nonsense_limits():
    with pytest.raises(ValueError):
        RoundBudget(max_queries=0)
    with pytest.raises(ValueError):
        RoundBudget(per_query_limit=0)


def test_cursor_stall_is_distinct_from_no_more_pages():
    """游标停滞 ≠ 没有下一页：混为一谈会掩盖真实翻页故障。"""
    assert cursor_stalled("abc", "abc") is True
    assert cursor_stalled("abc", "def") is False
    assert cursor_stalled("abc", None) is False
    assert cursor_stalled(None, "abc") is False


def test_no_more_pages_stop_reason():
    from app.services.discovery.provider import STOP_NO_MORE, stop_after_page
    from app.services.discovery import DiscoveryPage

    page = DiscoveryPage(status=DiscoveryStatus.OK, provider="douyin",
                         provider_version="1", capability=DiscoveryCapability.SEARCH,
                         has_more=False, next_cursor=None)
    assert stop_after_page(budget=RoundBudget(), previous_cursor="x",
                           page=page) == STOP_NO_MORE


# ============================================================ 传输层映射


def test_payload_is_looked_up_in_three_locations():
    """只看 ``data`` 会把成功响应误判成空 —— 作者增量在顶层。"""
    assert first_payload({"aweme_list": [1]}) == ([1], "aweme_list")
    assert first_payload({"aweme_detail": {"a": 1}})[1] == "aweme_detail"
    assert first_payload({"data": {"x": 1}})[1] == "data"
    assert first_payload({"status_code": 0}) == (None, None)


def test_nonempty_payload_detection_is_recursive():
    assert payload_is_nonempty([]) is False
    assert payload_is_nonempty({"aweme_list": []}) is False
    assert payload_is_nonempty({"word_list": [1]}) is True


def test_eval_result_is_unwrapped_twice():
    """实测包装层级：``{"result": {"result": 值}}``。只剥一层会拿到包装字典。"""
    assert _unwrap({"result": {"result": "hello"}}) == "hello"
    assert _unwrap({"result": "plain"}) == "plain"
    assert _unwrap(None) is None


def test_http_403_and_429_are_access_limited():
    assert classify_record(record("p", http_status=403)) is DiscoveryStatus.ACCESS_LIMITED
    assert classify_record(record("p", http_status=429)) is DiscoveryStatus.ACCESS_LIMITED


def test_non_json_body_means_schema_changed():
    assert classify_record(record("p", body_kind="NON_JSON")) \
        is DiscoveryStatus.SCHEMA_CHANGED


def test_login_tip_means_auth_required():
    assert classify_record(record("p", login_tip=True)) is DiscoveryStatus.AUTH_REQUIRED
    assert classify_record(record("p", status_code=8)) is DiscoveryStatus.AUTH_REQUIRED


def test_truncated_read_is_reported_as_it_is():
    """读取窗口内未完成 → 出错；不得静默当成"没有结果"。"""
    assert classify_record(record("p", state="pending")) is DiscoveryStatus.NETWORK_ERROR


def test_search_result_wrapper_is_unwrapped():
    """搜索结果可能是 ``{"aweme_info": {...}}`` 包装，不剥会让字段全空。"""
    node = {"aweme_info": aweme("7003")}
    item = parse_aweme(node)
    assert item is not None and item.platform_video_id == "7003"


def test_missing_metrics_stay_null_and_are_not_zero():
    """契约 §5：未知 ≠ 0。补 0 会把未知混进"表现差"。"""
    item = parse_aweme(aweme("7004", with_stats=False))
    assert item.like_count is None
    assert item.comment_count is None
    assert item.play_count is None


def test_page_coverage_lists_missing_fields():
    p = provider_for_search([aweme("7005", with_stats=False)])
    page = p.search("项链")
    assert page.coverage.requested == len(page.items) * 10
    assert "like_count" in page.coverage.missing_fields
    assert "platform_video_id" not in page.coverage.missing_fields


def test_provider_version_is_on_every_page():
    """T10：每项记录适配器版本，否则事后无法判断结论出自哪一版。"""
    p = provider_for_search([aweme("7006")])
    page = p.search("项链")
    assert page.provider == "douyin"
    assert page.provider_version


def test_matched_by_records_the_reason():
    """D-04：要能说出"为什么这条进了候选"。"""
    p = provider_for_search([aweme("7007")])
    page = p.search("男士项链")
    assert page.items[0].matched_by == ["kw:男士项链"]


def test_unidentifiable_item_is_kept_for_quarantine_not_dropped():
    """无 ID 的条目要保留可见（quarantine），丢弃会让问题在报告里消失。"""
    p = provider_for_search([{"desc": "没有 aweme_id 的对象"}])
    page = p.search("项链")
    assert len(page.items) == 1
    assert page.items[0].is_identifiable is False
    assert len(page.quarantined) == 1


def test_network_error_record_is_not_ok():
    assert classify_record(record("p", state=STATE_ERROR)) \
        is DiscoveryStatus.NETWORK_ERROR
    assert classify_record(None) is DiscoveryStatus.NETWORK_ERROR


# ============================================================ 预取一致性


def test_planned_specs_match_what_the_methods_request():
    """``plan_specs`` 与方法必须产生**同一个 probe_id**。

    不一致的后果不是报错，而是**静默落空**：预取灌了 A 键、方法去读 B 键，
    于是每个方法各自又发一次请求 —— 真实桥接下这意味着重复导航，甚至因为
    上下文不跨进程而全部失败，且没有任何报错指向真正原因。
    """
    p = provider_for_search([aweme("7001")])
    planned = {s.probe_id for s in p.plan_specs(
        queries=["项链"], author_ids=["SEC_X"], video_ids=["7001"])}
    requested = {
        p._search_spec("项链").probe_id,
        p._author_spec("SEC_X").probe_id,
        p._detail_spec("7001").probe_id,
        p._health_spec().probe_id,
    }
    assert requested <= planned


def test_prefetch_fills_cache_and_methods_read_it():
    """预取之后，各方法不得再向桥接发请求。"""

    class CountingBridge:
        is_fixture = True

        def __init__(self):
            self.calls = 0

        def run_probes(self, specs):
            self.calls += 1
            return {s.probe_id: record(s.probe_id,
                                       payload=search_body([aweme("7001")]))
                    for s in specs}

    bridge = CountingBridge()
    p = DouyinProvider(bridge=bridge)
    p.prefetch(p.plan_specs(queries=["项链"], video_ids=["7001"]))
    assert bridge.calls == 1
    p.search("项链")
    p.fetch_detail("7001")
    p.health()
    assert bridge.calls == 1, "预取之后不应再有新的桥接调用"


def test_search_page_uses_cache_after_prefetch():
    """缓存命中时页面内容与直连一致（缓存不能改变语义）。"""
    body = search_body([aweme("7001"), aweme("7002")])
    p = DouyinProvider(bridge=FixtureBridge(responses={
        "/aweme/v1/web/general/search/single/": body}))
    p.prefetch(p.plan_specs(queries=["项链"], include_health=False))
    page = p.search("项链")
    assert [i.platform_video_id for i in page.items] == ["7001", "7002"]
    assert page.status is DiscoveryStatus.OK


# ============================================================ 真实桥接的进程/文件边界


def test_execute_keeps_results_when_temp_cleanup_fails(tmp_path, monkeypatch):
    """清理临时文件失败**不得**吞掉已经取到的结果。

    实测踩过：后台 daemon 继承了 stdout/stderr 文件句柄，``TemporaryDirectory``
    退出时删除失败抛 ``PermissionError``（WinError 32），batch 其实跑完了，
    结果却因为清理异常被整个丢掉，只留下"探针 batch 失败"的假象。
    """
    from app.services.discovery.bridge import AgentBrowserBridge

    fake = tmp_path / "fake_agent_browser.py"
    fake.write_text(
        "import sys\n"
        "sys.stdin.read()\n"
        "sys.stdout.write('[[{\"result\":{\"result\":\"ok\"}}]]')\n",
        encoding="utf-8",
    )

    real_unlink = __import__("pathlib").Path.unlink

    def _explode(self, *a, **kw):  # noqa: ANN001
        raise PermissionError(32, "另一个程序正在使用此文件")

    monkeypatch.setattr(__import__("pathlib").Path, "unlink", _explode)
    try:
        b = AgentBrowserBridge(node_bin=__import__("sys").executable,
                               agent_browser_js=str(fake), session="t",
                               timeout_s=60)
        # ⚠️ 不能用 ``[["open"]]``：**不带 URL 的 open 会重启浏览器**，现在被
        #    守卫直接拒掉（见 test_bare_open_is_refused_loudly）。本用例关心的是
        #    "清理临时文件失败会不会吞掉结果"，命令内容无关。
        out = b._execute([["eval", "1"]])
    finally:
        monkeypatch.setattr(__import__("pathlib").Path, "unlink", real_unlink)

    assert out == [[{"result": {"result": "ok"}}]], "清理失败不得影响结果返回"


# ============================================================ 传输层调度（补读轮）


def _bridge(**kw):
    from app.services.discovery.bridge import AgentBrowserBridge

    # hold_lock=False：这些用例要的是**批次内容**，不该去碰真实的锁目录。
    # 锁本身由 tests/test_browser_lock.py 用真子进程单独验收。
    kw.setdefault("hold_lock", False)
    return AgentBrowserBridge(node_bin="node", agent_browser_js="ab.js",
                              session="t", **kw)


def _specs(n: int) -> list[ProbeSpec]:
    return [ProbeSpec(probe_id=f"p{i}", path="/x/", params={},
                      capability=DiscoveryCapability.SEARCH) for i in range(n)]


def _is_start(cmd: list) -> bool:
    return cmd[0] == "eval" and "return 'started';" in cmd[1]


def _probe_of(cmd: list, specs: list[ProbeSpec]) -> str | None:
    if cmd[0] != "eval":
        return None
    for s in specs:
        if f'"{s.probe_id}"' in cmd[1]:
            return s.probe_id
    # 兜底：``provider.search()`` 这类路径的 probe_id 由适配器生成，不在预构造的
    # ``p0..p63`` 里。只在固定列表里找会**静默匹配失败** ⇒ 假返回变成"未完成"，
    # 用例测到的是夹具自己的毛病，不是被测代码的毛病（本轮真踩过）。
    # 命令里 probe_id 的两种写法：``window.__dcc["<id>"]``（发起）
    # 与 ``s["<id>"]``（读取），都含 ``__dcc``。
    if "__dcc" not in cmd[1]:
        return None
    m = re.search(r'(?:window\.__dcc|s)\["([^"]+)"\]', cmd[1])
    return m.group(1) if m else None


def _results_for(batch, *, specs, complete_after):
    """构造 batch 结果：某探针的第 N 次读取之后才完成（更早的读取一律 pending）。"""
    import json as _json

    results = []
    seen: dict[str, int] = {}
    for cmd in batch:
        if _is_start(cmd):
            results.append({"result": {"result": "started"}})
            continue
        pid = _probe_of(cmd, specs)
        if pid is None:
            results.append({"result": {"result": None}})
            continue
        seen[pid] = seen.get(pid, 0) + 1
        if seen[pid] > complete_after.get(pid, 0):
            rec = _json.dumps({"state": STATE_DONE, "http_status": 200,
                               "payload": {"aweme_list": [{"aweme_id": pid}]},
                               "payload_nonempty": True})
        else:
            rec = _json.dumps({"state": STATE_PENDING})
        results.append({"result": {"result": rec}})
    return results


# ------------------------------------------------- 上下文守卫（2026-10-01 修复）


def _is_inspect(cmd: list) -> bool:
    """这条命令是不是"读页面上下文"（靠标记识别，不靠"第几条"）。"""
    return cmd[0] == "eval" and INSPECT_MARKER in cmd[1]


def _ctx_reply(host: str | None = "www.douyin.com") -> list:
    """上下文批次的假返回：**只有 inspect 那一条**的 JSON。

    ⚠️ 以前这里返回两条（``[open 的空返回, inspect 的 JSON]``）—— 那是照着
    ``read_context`` 里那句**不带 URL 的 ``open``** 写的，而那句在真实浏览器上
    是**重启浏览器**（见 ``b14_no_browser_relaunch_anywhere``）。批次形状改成
    一条之后，桩也必须跟着改，否则桩会继续"替"被测代码保留那个动作。
    """
    import json as _json

    payload = _json.dumps({
        "marker": INSPECT_MARKER,
        "hostname": host or "",
        "href": f"https://{host}/" if host else "about:blank",
        "origin": f"https://{host}" if host else "null",
        "ready_state": "complete",
        "title": "T",
    })
    # 真实批次是**一条**命令（只发 eval）；这里如实只回一条。
    return [{"result": {"result": payload}}]


def _all_done(batch) -> list:
    """取数批次的假返回：所有探针都已完成（200 + 非空载荷）。"""
    import json as _json

    results = []
    for cmd in batch:
        if _is_start(cmd):
            results.append({"result": {"result": "started"}})
            continue
        pid = _probe_of(cmd, _ALL_SPECS)
        if pid is None:
            results.append({"result": {"result": None}})
            continue
        results.append({"result": {"result": _json.dumps({
            "state": STATE_DONE, "http_status": 200,
            "origin_host": "www.douyin.com",
            # ``body_kind`` 必须写：真实探针在 JSON 解析成功时会写 ``'JSON'``，
            # 漏掉它 ``classify_record`` 会落到兜底分支判成 SCHEMA_CHANGED。
            # 夹具形状与真实记录不一致 ⇒ 测出来的失败是夹具的毛病。
            "body_kind": "JSON",
            "payload": {"aweme_list": [{"aweme_id": pid}]},
            "payload_nonempty": True})}})
    return results


#: ``_all_done`` 需要知道是哪些 probe_id 被读了。测试里探针 id 形如 ``p<N>``，
#: 直接按 id 形态识别，省去在每条用例里再传一遍 specs。
_ALL_SPECS: list[ProbeSpec] = _specs(64)


def _all_failed(batch) -> list:
    """取数批次的假返回：所有探针在**连接层**就失败（fetch 抛 TypeError）。

    对应实测现场：页面稳稳在 ``www.douyin.com`` 上，请求确实发出去了，
    但返回的是 ``state=error`` + ``err=Failed to fetch`` —— 与"风控返回 403"
    是**完全不同的两类**，必须能从证据里区分开。
    """
    import json as _json

    results = []
    for cmd in batch:
        if _is_start(cmd):
            results.append({"result": {"result": "started"}})
            continue
        pid = _probe_of(cmd, _ALL_SPECS)
        if pid is None:
            results.append({"result": {"result": None}})
            continue
        results.append({"result": {"result": _json.dumps({
            "state": STATE_ERROR,
            "origin_host": "www.douyin.com",
            "err_name": "TypeError",
            "err": "Failed to fetch"})}})
    return results


def _stub_execute(b, *, host="www.douyin.com", results_for=None, sink=None):
    """给桥接装一个"会区分批次类型"的假 ``_execute``。

    这是本轮修复带来的**必要**测试改造：真实桥接现在会先发一个**只读**的上下文
    批次，再发取数批次。旧的"一个 lambda 回所有批次"无法表达这个区别，
    会把上下文批次也当成取数批次 ⇒ 测出"探针没发出去"这种假故障。

    参数：
    * ``host`` —— 上下文批次回报的主机名（``None`` ⇒ 空白页）；
    * ``results_for`` —— 取数批次的返回（默认全部完成）；
    * ``sink`` —— 收到 ``{"batches": [...]}``，用来数"发了几批"。
    """
    def fake(batch):
        if sink is not None:
            sink.setdefault("batches", []).append(list(batch))
        if any(_is_inspect(c) for c in batch):
            # 初始化批次（force/navigate）里没有 inspect 后的导航 → 仍回 host
            return _ctx_reply(host)
        return (results_for or _all_done)(batch)

    b._execute = fake
    return fake


def _probe_batches(sink: dict) -> list[list]:
    """从 sink 里挑出"取数批次"（含探针发起的那些）。"""
    return [b for b in sink.get("batches", [])
            if any(_is_start(c) for c in b)]


# ============================================ 失败之后还能不能查（实测事故）

def test_failure_diagnosis_carries_origin_and_error_name():
    """⚠️ 实测事故（2026-10-01 20:14 受控检查）：适配器把失败记录削成
    ``{state, detail, endpoint}``，``origin_host`` / ``error_name`` 全被丢掉，
    于是那一次 ``NETWORK_ERROR`` 变成**无法证伪**的结论 ——
    既分不清"被风控拦"与"连接被重置"，也分不清"页面被甩走导致相对路径打偏"。

    脚本层再丢一次（``preflight`` 原本只记 ``status``），就彻底查无可查，
    只能**整轮重跑**一次才能知道原因。这条用例钉住的正是这个可查性。
    """
    b = _bridge()
    _stub_execute(b, results_for=_all_failed)
    page = DouyinProvider(bridge=b).search("项链", limit=5)
    assert page.status is DiscoveryStatus.NETWORK_ERROR
    assert page.error is not None, "失败必须带诊断，不能是 None"
    assert page.error["origin_host"] == "www.douyin.com", page.error
    assert page.error["error_name"] == "TypeError", page.error
    assert page.error["detail"] == "Failed to fetch", page.error
    assert page.error["endpoint"].startswith("/aweme/"), page.error


def test_successful_page_is_not_flagged_as_failed():
    """反向锚点：成功时 ``page.error`` 必须是 ``None``。

    没有这条，上面那条可以靠"无条件写诊断"蒙过去。
    """
    b = _bridge()
    _stub_execute(b)
    page = DouyinProvider(bridge=b).search("项链", limit=5)
    assert page.status is DiscoveryStatus.OK
    assert page.error is None, page.error


def test_absent_record_is_diagnosed_rather_than_silently_none():
    """桥接**什么都没返回**（``record is None``）时必须留 ``no-record``。

    这一类恰恰最需要诊断：它同时涵盖"请求压根没发出去"和"发了但一条都没读到"
    —— 记成 ``None`` 就再也分不开了。
    """
    from app.services.discovery.douyin import _record_diagnosis

    spec = ProbeSpec(
        probe_id="p-diag", path="/aweme/v1/web/general/search/single/",
        params={}, capability=DiscoveryCapability.SEARCH)
    diag = _record_diagnosis(None, spec)
    assert diag is not None, "没拿到记录时也必须留痕"
    assert diag["detail"] == "no-record", diag
    assert diag["endpoint"] == spec.path, diag


def test_pending_record_keeps_state_so_unread_differs_from_failed():
    """``pending``（没读到）与 ``error``（发出去失败了）必须能从证据里分开。

    它们的 ``detail`` 可能都是空，所以判据只能落在 ``state`` 上 ——
    这条用例保护的就是这个字段不被"统一成一句失败文案"。
    """
    from app.services.discovery.douyin import _record_diagnosis

    spec = ProbeSpec(
        probe_id="p-pending", path="/aweme/v1/web/general/search/single/",
        params={}, capability=DiscoveryCapability.SEARCH)
    diag = _record_diagnosis(
        BridgeRecord(probe_id="p-pending", state=STATE_PENDING,
                     extra={"read_attempts_used": 6}), spec)
    assert diag is not None and diag["state"] == STATE_PENDING, diag
    assert diag["read_attempts_used"] == 6, diag
    # 2026-10-02：未落定必须带"是哪一种未落定"的依据，不能只有一句 state。
    assert "never_appeared" in diag and "transport" in diag, diag
    assert diag["detail"], "未落定的 detail 不许是空的"


def _collect_with(reads, *, watch=None, primary=None, spec=None):
    """直接调 ``AgentBrowserBridge._collect``：``reads`` 是页内每次读取的返回体。"""
    import json as _json

    from app.services.discovery.bridge import AgentBrowserBridge

    spec = spec or _specs(1)[0]
    results = [{"result": {"result": r}} for r in reads]
    idxs = list(range(len(reads)))
    watch_index = None
    if watch is not None:
        results.append({"result": {"result": watch}})
        watch_index = len(results) - 1
    return AgentBrowserBridge._collect(
        spec, results, idxs,
        primary_reads=primary if primary is not None else len(reads),
        watch_index=watch_index,
    )


def test_probe_script_is_bounded_and_marks_fetch_called(monkeypatch):
    """探针必须①有界 ②在调用 fetch **之前**置位 ``fetch_called``。

    ⚠️ 这条的存在理由（2026-10-02 受控检查实测）：两个探针在 22.5s 的读取窗口里
    始终 ``pending``，诊断里 ``origin_host`` / ``error_name`` 全是 ``null`` ⇒
    "自动发现不可用"这句话**没有可证伪的依据**。未落定有三种成因 ——
    "请求压根没发出"、"发出了被挂住"、"跑完了读不到" —— 其中前两种只能靠
    ``fetch_called`` 与"有界超时"分开。
    """
    from app.services.discovery.bridge import _probe_start_js, probe_timeout_ms

    spec = _specs(1)[0]

    monkeypatch.delenv("DCC_PROBE_TIMEOUT_MS", raising=False)
    assert probe_timeout_ms() == 20000, "默认必须有界"
    js = _probe_start_js(spec, send_uifid=True)
    assert "AbortController" in js and "signal:_ac?_ac.signal:undefined" in js, js
    assert "clearTimeout" in js, "落定后必须清掉超时计时器"
    assert "states:[]" in js, "旁挂时间线（只增不删）必须存在"
    assert js.index("_called();") < js.index("fetch("), (
        "fetch_called 必须在调用 fetch **之前**置位，否则分不清'没发出'与'没回来'")

    # 可覆盖：离线验收要靠它把"有界超时"这条分支真的走到（否则是测不到的常量）
    monkeypatch.setenv("DCC_PROBE_TIMEOUT_MS", "1")
    assert probe_timeout_ms() == 1
    assert "timeout_ms:1," in _probe_start_js(spec, send_uifid=True)

    # 非法值回默认，不抛
    monkeypatch.setenv("DCC_PROBE_TIMEOUT_MS", "abc")
    assert probe_timeout_ms() == 20000


def test_never_appeared_differs_from_still_pending():
    """「记录从没出现」与「记录存在但一直 pending」必须能分开。

    两者的排查方向**完全相反**：前者说明探针脚本根本没跑成（CSP / eval 失败），
    后者说明请求发出去了但没回来（网络 / 风控 / Service Worker）。旧实现两者都
    退化成"没有结果"，于是结论只能是不可证伪的一句 NETWORK_ERROR。
    """
    import json as _json

    absent = _json.dumps({"dcc_read": "no-record"})
    pending_rec = _json.dumps({"dcc_read": "record",
                               "record": {"state": STATE_PENDING}})

    hidden = _collect_with([absent, absent])
    assert hidden.state == STATE_PENDING
    assert hidden.extra["never_appeared"] is True, hidden.extra
    assert "从未出现" in hidden.extra["note"], hidden.extra

    hung = _collect_with([pending_rec, pending_rec])
    assert hung.state == STATE_PENDING
    assert hung.extra["never_appeared"] is False, hung.extra
    assert "未落定" in hung.extra["note"], hung.extra

    # 反向锚点：真读到结果时 never_appeared 必须是 False，
    # 否则这个判据会被"一律 True"蒙过去。
    done = _collect_with([_json.dumps(
        {"dcc_read": "record",
         "record": {"state": STATE_DONE, "http_status": 200}})])
    assert done.state == STATE_DONE
    assert done.extra["never_appeared"] is False, done.extra


def test_transport_facts_are_recorded_and_never_invented():
    """页内传输事实要进证据；**取不到时不许编**。

    这是"未落定"唯一可查的环境依据：fetch 到底有没有被调用、发起至今多久、
    是否被 Service Worker 接管（SW 卡住会让 fetch 一直不返回，表现得和网络不通
    一模一样）、页面在不在前台。
    """
    import json as _json

    watch = _json.dumps({
        "probe_id": "p0", "path": "/x/",
        "meta": {"started_at": 1, "timeout_ms": 20000, "fetch_called": True,
                 "states": ["started@0"], "pending_ms": 22000},
        "online": True, "visibility": "visible", "ready_state": "complete",
        "sw_controlled": True, "sw_script": "https://x/sw.js",
        "entries": [], "entries_total": 0,
    })
    pending_rec = _json.dumps({"dcc_read": "record",
                               "record": {"state": STATE_PENDING}})

    rec = _collect_with([pending_rec], watch=watch)
    got = rec.extra["transport"]
    assert got["meta"]["fetch_called"] is True, got
    assert got["meta"]["pending_ms"] == 22000, got
    assert got["sw_controlled"] is True, got

    # 观测读拿不到 ⇒ 不写这个键（凭空造事实比不写更糟）
    blind = _collect_with([pending_rec], watch="THREW:boom")
    assert "transport" not in blind.extra, blind.extra


def test_transport_fetch_called_is_three_state():
    """``fetch_called`` 必须是**三态**：True / False / None（取不到）。

    把 ``None`` 并进 ``False`` = 把"我没看到"说成"没有发生"，
    正是"看不清 ≠ 没做"那条铁律的反面。非布尔值也**不许**强转。
    """
    assert transport_fetch_called(None) is None
    assert transport_fetch_called("THREW:boom") is None
    assert transport_fetch_called({}) is None
    assert transport_fetch_called({"meta": {}}) is None
    assert transport_fetch_called({"meta": {"fetch_called": False}}) is False
    assert transport_fetch_called({"meta": {"fetch_called": True}}) is True
    # 非布尔不许强转（1 / "yes" 都不是"证据"）
    assert transport_fetch_called({"meta": {"fetch_called": 1}}) is None
    assert transport_fetch_called({"meta": {"fetch_called": "yes"}}) is None


def _pending_watch(*, fetch_called=None, pending_ms=22000, states=()):
    import json as _json

    meta = {"started_at": 1, "timeout_ms": 20000, "states": list(states),
            "pending_ms": pending_ms}
    if fetch_called is not None:
        meta["fetch_called"] = fetch_called
    return _json.dumps({"probe_id": "p0", "path": "/x/", "meta": meta,
                        "sw_controlled": False})


def test_pending_note_separates_request_never_sent_from_hung():
    """⚠️ 2026-10-03 实测缺口：``pending`` 里两种成因**排查方向相反**，结论却逐字相同。

    ①「请求压根没发出」—— 脚本 / CSP / 页内执行错误；
    ②「发出去了被挂住」—— 网络 / 风控 / Service Worker。

    旧实现对两者都写"既无响应、也无异常"：在①的情形下这句**与事实相反**
    （压根没有请求可响应），而且把排查方向指向网络。判据只有页内 ``fetch_called``。
    """
    import json as _json

    rec = _json.dumps({"dcc_read": "record", "record": {"state": STATE_PENDING}})

    never_sent = _collect_with([rec, rec], watch=_pending_watch(fetch_called=False))
    hung = _collect_with([rec, rec], watch=_pending_watch(fetch_called=True))

    # 两者在 state / never_appeared 上**完全不可分** —— 判别只能靠结论与传输事实
    assert never_sent.state == hung.state == STATE_PENDING
    assert never_sent.extra["never_appeared"] is False
    assert hung.extra["never_appeared"] is False

    assert never_sent.extra["note"] != hung.extra["note"], "两种成因的结论必须不同"
    assert "从未发出" in never_sent.extra["note"], never_sent.extra["note"]
    assert "无响应" not in never_sent.extra["note"], (
        "请求压根没发出时不许写『无响应』—— 没有请求可响应")
    assert "已发出" in hung.extra["note"], hung.extra["note"]
    assert never_sent.extra["transport"]["meta"]["fetch_called"] is False
    assert hung.extra["transport"]["meta"]["fetch_called"] is True

    # 反向对照（判别力**只**来自 fetch_called）：把 fetch_called 钉住，
    # 其余字段全改（挂住时长、状态线都不同）⇒ 结论必须**逐字相同**。
    a = _collect_with([rec, rec], watch=_pending_watch(
        fetch_called=True, pending_ms=1000, states=["started@0"]))
    b = _collect_with([rec, rec], watch=_pending_watch(
        fetch_called=True, pending_ms=999999, states=["started@0", "x@1"]))
    assert a.extra["note"] == b.extra["note"], "结论不许被无关字段带走"

    # 观测读拿不到 ⇒ 两个方向都不许声称，必须明写"无法判定"
    blind = _collect_with([rec, rec], watch="THREW:boom")
    assert "无法判定" in blind.extra["note"], blind.extra["note"]
    assert "从未发出" not in blind.extra["note"]
    assert "已发出" not in blind.extra["note"]
    assert "transport" not in blind.extra


def test_pending_diagnosis_detail_never_claims_the_request_was_sent():
    """``_record_diagnosis`` 的契约是"**只摆事实、不下结论**"，pending 时更不许写死"已发起"。

    旧文案 ``记录未落定：探针已发起，读取窗口内既无响应也无异常`` 在
    ``fetch_called=False`` 时是一句**假事实**。三条分支必须与 ``fetch_called`` 三态一致。
    """
    from app.services.discovery.douyin import _record_diagnosis

    spec = ProbeSpec(
        probe_id="p0", path="/aweme/v1/web/general/search/single/",
        params={}, capability=DiscoveryCapability.SEARCH)

    def _rec(fetch_called):
        transport = None
        if fetch_called is not None:
            transport = {"meta": {"fetch_called": fetch_called}}
        return BridgeRecord(probe_id="p0", state=STATE_PENDING,
                            extra={"read_attempts_used": 9, "transport": transport})

    never_sent = _record_diagnosis(_rec(False), spec)
    hung = _record_diagnosis(_rec(True), spec)
    blind = _record_diagnosis(_rec(None), spec)

    assert "探针已发起" not in never_sent["detail"], never_sent["detail"]
    assert "未被调用" in never_sent["detail"], never_sent["detail"]
    assert "无响应" not in never_sent["detail"], never_sent["detail"]
    assert "已调用" in hung["detail"], hung["detail"]
    assert "无法判定" in blind["detail"], blind["detail"]
    # 三态必须两两不同，否则等于没分
    assert len({never_sent["detail"], hung["detail"], blind["detail"]}) == 3
    for d in (never_sent, hung, blind):
        assert "未落定" in d["detail"], d["detail"]  # 仍要认得是"未落定"
        assert d["state"] == STATE_PENDING, d
    assert never_sent["transport"]["meta"]["fetch_called"] is False
    assert blind["transport"] is None

    # 反向锚点：真成功时不产生诊断（否则上面几条可靠"无条件写诊断"蒙过去）
    assert _record_diagnosis(
        BridgeRecord(probe_id="p0", state=STATE_DONE), spec) is None


def test_sweep_rounds_read_every_probe_after_all_starts():
    """⚠️ 实测暴露的调度缺陷：每个探针只读"自己那一段窗口"。

    探针是**串行发起**的，所以排在后面的探针晚开始；而排在前面的重请求
    （搜索一次可返回 800KB+）可能整段窗口都没跑完 —— 实测真实跑批里
    「男士项链 佩戴」就被记成 ``NETWORK_ERROR``（记录 state 其实仍是
    ``pending``，即根本没读到，不是请求失败）。

    因此末尾必须有补读轮，且补读要**轮转覆盖每一个探针**（不是只补最后一个）。
    """
    specs = _specs(3)
    # 显式 keep_open=False：本用例验证的是"补读轮"的排布，需要末尾那个 close
    # 作为哨兵来切出 tail。**不能靠默认值**——默认值现在是"不关"（见下一条用例）。
    b = _bridge(read_attempts=2, sweep_rounds=3, keep_open=False)
    seen: dict = {}
    _stub_execute(b, sink=seen)
    b.run_probes(specs)
    batch = _probe_batches(seen)[0]

    starts = [i for i, c in enumerate(batch) if _is_start(c)]
    assert len(starts) == 3, "每个探针各发起一次"

    n = len(specs)
    assert batch[-1] == ["close"]
    tail = batch[-(3 * (1 + n) + 1):-1]  # 去掉末尾 close
    assert len(tail) == 3 * (1 + n), "补读轮数 × (1 次等待 + 每个探针读一次)"
    for r in range(3):
        chunk = tail[r * (1 + n):(r + 1) * (1 + n)]
        assert chunk[0][0] == "wait"
        assert [c[0] for c in chunk[1:]] == ["eval"] * n
        assert [_probe_of(c, specs) for c in chunk[1:]] == [s.probe_id for s in specs], \
            "补读必须轮转覆盖每个探针"


def test_slow_probe_is_caught_by_the_sweep_not_misreported():
    """慢响应必须由补读救回，并在证据里留下 ``resolved_by=sweep``。

    只断言"最终状态是 done"不够 —— 那样分不清是**补读真的生效**，还是
    这条路径压根没被走到（P2 教训：行为变更必须实测路径被执行）。
    """
    specs = _specs(2)
    b = _bridge(read_attempts=2, sweep_rounds=3)
    _stub_execute(b, results_for=lambda batch: _results_for(
        batch, specs=specs, complete_after={"p0": 2}))
    out = b.run_probes(specs)

    assert out["p0"].state == STATE_DONE
    assert out["p0"].extra["resolved_by"] == "sweep", "慢的那条走的是补读"
    assert out["p1"].extra["resolved_by"] == "primary", "正常的那条走主窗口"
    assert out["p0"].extra["read_attempts_used"] == 2 + 3


def test_probe_unfinished_even_after_sweep_is_reported_as_network_error():
    """补读不是万能遮羞布：真没结果就必须如实报错。

    这条是上一条的**反向对照**。少了它，把 ``_collect`` 改成"读不到也报
    done"同样能让上一条通过 —— 那才是真正的欺骗。
    """
    specs = _specs(2)
    b = _bridge(read_attempts=2, sweep_rounds=3)
    _stub_execute(b, results_for=lambda batch: _results_for(
        batch, specs=specs, complete_after={"p0": 99, "p1": 99}))
    out = b.run_probes(specs)

    assert out["p0"].state == STATE_PENDING
    assert out["p0"].extra["resolved_by"] is None
    assert classify_record(out["p0"]) is DiscoveryStatus.NETWORK_ERROR


# ============================================================ 卡片 ≠ 视频


#: 实测到的搜索卡片节点（键名照抄 p3_6 诊断证据，值只留判据需要的部分）
def search_card(*, card_type: str = "hotspot") -> dict:
    return {
        "card_id": "card-1",
        "card_type": card_type,
        "card_style_type": 1,
        "sub_card_list": [],
        "ecom_goods_list": [],
        "words_query_record": {"words": []},
        "aweme_list": [aweme("8100")],  # 卡片把视频放在**自己的**列表里
    }


def test_search_card_node_is_not_treated_as_a_video():
    """实测：搜索返回的 ``data`` 是**混合列表**，10 条里 1 条是卡片。

    卡片顶层是 ``card_type``/``card_id``/``sub_card_list``…，压根没有
    ``aweme_id`` 这一层。它必须被记为**非视频**，而不是"视频但没 ID"。
    """
    assert looks_like_card(search_card()) is True

    item = parse_aweme(search_card())
    assert item is not None
    assert item.non_video is True
    assert item.is_identifiable is False
    assert item.quarantine_reason() is QuarantineReason.NOT_A_VIDEO


def test_video_without_id_is_not_mislabelled_as_a_card():
    """反向对照：**是视频但没 ID**（解析残了）不能被写成"卡片"。

    少了这条，把 ``looks_like_card`` 直接改成常量 ``True`` 也能让上一条通过 ——
    那会把"来源给的东西解析残了"这个真缺陷藏进"来源本来就这样"。
    """
    broken = {"desc": "看起来是视频但没有 aweme_id", "author": {"nickname": "某人"}}
    assert looks_like_card(broken) is False
    item = parse_aweme(broken)
    assert item is not None and item.non_video is False
    assert item.quarantine_reason() is QuarantineReason.NO_IDENTITY


def test_a_real_video_carrying_card_keys_is_still_a_video():
    """判据顺序：先认 ``aweme_info``/``aweme_id``，再认卡片标记。

    反过来写会把"带卡片字段的视频"判成非视频 —— 那是**丢样本**，比多报
    一个卡片严重得多。
    """
    node = aweme("8101")
    node["card_type"] = "video_card"
    assert looks_like_card(node) is False
    assert parse_aweme(node).non_video is False


def test_card_nodes_do_not_pollute_field_coverage():
    """卡片不该参与视频字段覆盖率。

    实测踩过：搜索页报"10 个字段全缺"，看数据才发现 9 条视频是齐的，
    差别只是列表里混了 1 条卡片 —— 假象会掩盖真正的字段缺失。
    """
    videos = [aweme(f"82{i:02d}") for i in range(9)]
    page = DiscoveryPage(
        status=DiscoveryStatus.OK, provider="douyin", provider_version="1.0.0",
        capability=DiscoveryCapability.SEARCH,
        items=[parse_aweme(n) for n in videos + [search_card()]],
    )
    assert len(page.items) == 10
    assert len(page.video_items) == 9
    assert len(page.non_video_items) == 1
    assert "platform_video_id" not in page.coverage.missing_fields, \
        "视频条目是有 ID 的，不能因为混了一条卡片就说 ID 缺失"

    d = page.as_dict()
    assert d["non_video_count"] == 1
    assert sum(1 for i in d["items"] if i["non_video"]) == 1


def test_all_card_page_reports_no_video_samples():
    """整页都是卡片 → 不能报成"字段全覆盖"，也不能报成"有可用样本"。"""
    from app.services.discovery.douyin import _field_coverage

    items = [parse_aweme(search_card(card_type=f"t{i}")) for i in range(3)]
    page = DiscoveryPage(
        status=DiscoveryStatus.OK, provider="douyin", provider_version="1.0.0",
        capability=DiscoveryCapability.SEARCH,
        items=items,
        coverage=_field_coverage(items),
    )
    assert page.video_items == []
    assert page.identifiable == []
    assert page.coverage.requested == 0
    assert page.coverage.missing_fields, "没有视频样本时字段应报为全缺"


def test_read_script_clears_the_store_entry():
    """读一次即清，并且返回体必须带**判别器**。

    清的理由：补读轮会轮转重读每个探针；若不清，已完成的重探针（搜索一次可返回
    800KB+）每轮都会被重新 ``JSON.stringify`` —— 实测一轮 batch 的输出因此
    涨到 16MB、耗时多出数分钟，而那几轮几乎不带来新信息。

    判别器的理由（2026-10-02 受控检查实测）：旧写法读不到就返回 ``null``，
    于是「页内从没写上记录」与「记录存在但一直 pending」在证据里**长得一样**
    —— 而这两者的排查方向完全相反。所以返回体必须能区分
    ``record`` / ``no-record`` / ``no-store`` 三种情况。
    """
    from app.services.discovery.bridge import _read_js

    js = _read_js("p0")
    assert 'delete s["p0"]' in js, "读完必须清掉页内记录"
    assert "dcc_read:'record',record:v" in js, "读取仍要返回记录本身"
    assert "dcc_read:'no-store'" in js, "页内存储不存在必须能被区分出来"
    assert "dcc_read:'no-record'" in js, "页内没有这个键必须能被区分出来"
    assert "return v?JSON.stringify" not in js, "旧写法会在补读轮里重复序列化"
    assert "return null" not in js, "裸 null 会让两种未落定成因无法区分"


def test_keep_open_omits_close_so_a_verified_window_is_reused():
    """保持窗口：业主实测"每次开窗都可能要求人机验证"。

    关掉窗口等于把人工验证的成果一起丢掉 —— 下一次跑批要在新窗口里重验。
    需要连续跑批时必须能复用同一个已验证窗口。

    ⚠️ 2026-10-01 追加：**不关**现在是**默认**，不是要主动打开的可选项。
    原因不是"方便"，而是**关窗的代价由人承担**：agent-browser 的守护进程拥有
    它启动的 Chrome 进程树，守护进程退出会连窗口一起终止（官方文档 core:428 /
    1456），所以一句 `close` 会带走业主正在这个窗口里做的登录。
    这里同时钉住两件事：① 默认不关；② 允许显式关（不然就变成"永远关不掉"）。
    """
    for keep_open, expect_close in ((False, True), (True, False)):
        specs = _specs(1)
        b = _bridge(read_attempts=1, sweep_rounds=0, keep_open=keep_open)
        seen: dict = {}
        _stub_execute(b, sink=seen)
        b.run_probes(specs)
        batch = _probe_batches(seen)[0]
        assert (batch[-1] == ["close"]) is expect_close


def test_keep_open_defaults_to_true_so_a_closed_window_cannot_be_a_default():
    """默认必须是"不关"：默认值不能有"关掉人的登录窗口"这个副作用。

    反向对照：``keep_open=False`` 时**必须**仍然能关（否则就成了"永远关不掉"，
    一个 bug 换成另一个 bug）。
    """
    from app.services.discovery.bridge import AgentBrowserBridge

    default_bridge = _bridge(read_attempts=1, sweep_rounds=0)
    assert default_bridge.keep_open is True, (
        "默认值必须是 True：这个默认值曾导致业主正在登录的窗口被脚本关掉")
    assert AgentBrowserBridge.__dataclass_fields__["keep_open"].default is True

    seen: dict = {}
    _stub_execute(default_bridge, sink=seen)
    default_bridge.run_probes(_specs(1))
    assert not any("close" in b for b in seen["batches"]), "默认不得关窗"

    closable = _bridge(read_attempts=1, sweep_rounds=0, keep_open=False)
    seen2: dict = {}
    _stub_execute(closable, sink=seen2)
    closable.run_probes(_specs(1))
    assert _probe_batches(seen2)[0][-1] == ["close"], (
        "显式 keep_open=False 时必须真的关 —— 否则是「永远关不掉」这个反向 bug")


def test_launch_argv_persists_login_state_with_restore():
    """``--restore`` 必须在启动参数里。

    业主实测：抖音页面**每次新开窗都可能要求扫码/人机验证**。不带 ``--restore``
    就没有登录态复用，表现为"每跑一批都要人重扫一次码"——这不是偶发故障，
    是每次取证都要付的稳定成本。``--session`` 也必须是稳定键，否则存与取不在
    同一把钥匙上。
    """
    spec = _specs(1)[0]
    assert spec is not None

    argv = _bridge(restore=True)._argv()
    assert "--restore" in argv, argv
    assert "--session" in argv and argv[argv.index("--session") + 1] == "t"
    assert "--headed" in argv, "无头会被验证码中间页挡住（业主实测）"
    assert argv[-2:] == ["batch", "--json"]

    # 显式关掉时才不带 —— 反向对照，避免把开关写成常量
    assert "--restore" not in _bridge(restore=False)._argv()


def test_launch_argv_uses_persistent_profile_when_given():
    """``--profile`` 必须在启动参数里，并指向**固定**目录。

    为什么要专门钉住：默认配置下 agent-browser 每次守护进程重启都换一个临时
    配置目录，登录态活不过一轮。V5 三组对照实测（零外网，被测站点是本机自起的
    HTTP 服务）：默认 ⇒ cookie 与 localStorage **全丢**（复现业主"总让我登录"
    的痛点）；``--profile <固定目录>`` ⇒ 两者都存活。

    这个开关一旦漏拼或拼错，症状只是"每次都要重新登录"，从结果很难反推 ——
    所以必须可断言。
    """
    argv = _bridge(profile="C:/tmp/disc-profile")._argv()
    assert "--profile" in argv, argv
    assert argv[argv.index("--profile") + 1] == "C:/tmp/disc-profile"

    # 不带时不能凭空加 —— 反向对照，避免把开关写成常量
    assert "--profile" not in _bridge(profile=None)._argv()


def test_navigation_holds_the_login_page_instead_of_yanking_it_back():
    """页面停在登录/验证域时**必须保持原页** —— 这是本轮修复的核心。

    ⚠️ 2026-10-01 业主原话：「我一开始登录，浏览器就被关掉 / 跳走」。真实故障链：

    1. 风控把页面甩到 ``lf-zt.douyin.com``（验证域），或用户点进 ``login.douyin.com``；
    2. 旧实现把「不在业务主机上就 ``location.href = 业务站``」焊进了**每一个**
       取数批次；
    3. 于是下一次预检重试（60s 后）就把用户正在填的登录页**强制拉走**；
    4. 用户再登录、再被拉走 …… 循环。用户描述成"浏览器反复重启"，
       实际是同一棵 Chrome 进程树里页面被反复夺走。

    这条用例取代了旧的 ``test_navigation_returns_to_business_host_from_risk_control_domain``
    —— 旧用例要求"验证域必须导航回业务站"，那是**把故障锁死成规格**。
    "永远停在验证域"与"每轮强制拉走"不是仅有的两个选择：正确行为是
    **保持原页 + 停止业务请求 + 等人**，恢复走显式入口（见下一条用例）。
    """
    from app.services.discovery.bridge import _navigate_js

    js = _navigate_js("https://www.douyin.com/")   # force 默认 False
    assert "held-for-user" in js and "navigating" in js
    assert "location.hostname" in js, "必须用 hostname —— host 带端口会漏判"
    assert "indexOf('douyin.com')" not in js, (
        "不得退回整域子串匹配：那会把验证域也算作'已在本站'")

    # 用 node 跑一遍**真实生成的 JS**，断言"页面没被改动"这件事本身
    # （只断言 JS 里出现某个字符串，测不出方向对不对）
    cases = _run_navigate_js(force=False)
    by_host = {c["host"]: c for c in cases}
    assert by_host["www.douyin.com"]["result"] == "already-on-business"
    assert by_host["www.douyin.com"]["navigated"] is False, "业务站上不该重刷页面"
    for host in ("lf-zt.douyin.com", "login.douyin.com"):
        assert by_host[host]["navigated"] is False, f"{host} 上的页面被夺走了"
        assert by_host[host]["result"] == "held-for-user"
    assert by_host["about:blank"]["navigated"] is True, "空白页要能初始化"


def test_explicit_resume_can_leave_the_login_page_once():
    """反向对照：人工确认之后，**允许**一次从验证页返回业务站。

    少了这条，"保持原页"就退化成"永远出不去" —— 那是把 bug 换个方向。
    """
    from app.services.discovery.bridge import _navigate_js

    js = _navigate_js("https://www.douyin.com/", force=True)
    assert "navigating-forced" in js, js

    cases = _run_navigate_js(force=True)
    by_host = {c["host"]: c for c in cases}
    for host in ("lf-zt.douyin.com", "login.douyin.com"):
        assert by_host[host]["navigated"] is True, f"{host} 上应能显式恢复"
        assert by_host[host]["after"] == "https://www.douyin.com/"


def test_lookalike_hosts_are_never_treated_as_business():
    """恶意/相似域不得被当成业务站 —— 保持旧用例里这一半的检查。"""
    from app.services.discovery.bridge import BUSINESS_HOSTS

    assert "www.douyin.com" in BUSINESS_HOSTS
    for not_business in ("lf-zt.douyin.com", "m.douyin.com",
                         "www.douyin.com.evil.test", "evil-douyin.com"):
        assert not_business not in BUSINESS_HOSTS, not_business

    cases = _run_navigate_js(force=False)
    by_host = {c["host"]: c for c in cases}
    for host in ("www.douyin.com.evil.test", "evil.test"):
        assert by_host[host]["navigated"] is False, f"{host} 不该被信任"

    assert classify_host("www.douyin.com") == "business"
    assert classify_host("lf-zt.douyin.com") == "user-wait"
    assert classify_host("anything.douyin.com") == "user-wait", "未知抖音子域按'不要动'处理"
    assert classify_host("evil.test") == "unknown"
    assert classify_host("") == "blank"


def test_non_business_context_sends_zero_business_requests():
    """⚠️ B02 的核心断言：页面不在业务域时，**业务请求数为 0**。

    只断言"状态是 AUTH_REQUIRED"不够 —— 那样分不清"守卫真的拦下了"与
    "请求发出去了、碰巧被拒"。所以既要看记录里的 ``requests_sent``，
    也要看**取数批次压根没发**（批次计数）。
    """
    for host, action in (("lf-zt.douyin.com", "wait_user"),
                         ("login.douyin.com", "wait_user"),
                         ("some.other.site", "context_mismatch")):
        specs = _specs(2)
        b = _bridge(read_attempts=1, sweep_rounds=0)
        sink: dict = {}
        _stub_execute(b, host=host, sink=sink)
        out = b.run_probes(specs)

        assert not _probe_batches(sink), (
            f"{host}：探针批次被发了出去 —— 这正是打断用户验证的动作")
        for spec in specs:
            rec = out[spec.probe_id]
            assert rec.state == STATE_BLOCKED, host
            assert rec.extra["requests_sent"] == 0, host
            assert rec.extra["blocked_host"] == host
            assert classify_record(rec) is DiscoveryStatus.AUTH_REQUIRED, host
        assert b.command_count == 0

    # 反向对照：业务域上必须**照常**发探针，否则"拦住"和"全坏"分不开
    b2 = _bridge(read_attempts=1, sweep_rounds=0)
    sink2: dict = {}
    _stub_execute(b2, host="www.douyin.com", sink=sink2)
    out2 = b2.run_probes(_specs(2))
    assert _probe_batches(sink2), "业务域上必须照常取数"
    assert all(r.state == STATE_DONE for r in out2.values())


def test_probe_batches_never_contain_a_navigation_command():
    """取数批次里**不得**再有 ``location.href`` 写入。

    这是"把页面准备与业务取数拆开"这条修复的**结构断言**：
    只要导航语句还留在取数批次里，将来某次改动就又会把用户的验证页夺走。
    """
    b = _bridge(read_attempts=1, sweep_rounds=0)
    sink: dict = {}
    _stub_execute(b, host="www.douyin.com", sink=sink)
    b.run_probes(_specs(2))

    probe_batches = _probe_batches(sink)
    assert probe_batches
    for batch in probe_batches:
        for cmd in batch:
            if cmd[0] == "eval":
                assert "location.href=" not in cmd[1], (
                    "取数批次里出现了导航写入 —— 会夺走用户正在验证的页面")


def _run_navigate_js(*, force: bool) -> list[dict]:
    """用 node 执行**真实生成**的导航 JS，返回每个主机名的实际结果。

    只断言"JS 里出现了某个字符串"测不出方向；这里断言的是
    "执行完之后 ``location.href`` 有没有被改动"这个**可证伪的事实**。
    """
    import json as _json
    import subprocess

    from app.services.discovery.bridge import _navigate_js

    node = _test_node_bin()
    if node is None:
        pytest.skip("本机没有可用的 node，跳过真实 JS 执行")
    probe = """
const fs=require('fs'); const js=JSON.parse(fs.readFileSync(0,'utf8'));
const hosts=['www.douyin.com','lf-zt.douyin.com','login.douyin.com','about:blank',
             'www.douyin.com.evil.test','evil.test'];
const out=[];
for(const h of hosts){
  global.location=h==='about:blank'?{hostname:'',href:'about:blank'}
                                      :{hostname:h,href:'https://'+h+'/challenge'};
  const before=location.href;
  let result;
  try{ result=eval(js); }catch(e){ result='THREW:'+e.message; }
  out.push({host:h,result,navigated:location.href!==before,after:location.href});
}
console.log(JSON.stringify(out));
"""
    proc = subprocess.run(
        [node, "-e", probe],
        input=_json.dumps(_navigate_js("https://www.douyin.com/", force=force)),
        text=True, capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr[-600:]
    return _json.loads(proc.stdout)


def _test_node_bin() -> str | None:
    from app.services import runtime_env

    try:
        return runtime_env.discover_node_bin()
    except Exception:  # noqa: BLE001
        return None


def test_navigation_target_is_still_the_business_start_url():
    """反向锚点：修好"必须导航"之后，目标 URL 不能被顺手改掉。"""
    from app.services.discovery.bridge import _navigate_js

    js = _navigate_js("https://www.douyin.com/")
    assert '"https://www.douyin.com/"' in js, js


def test_default_profile_dir_is_stable_and_overridable(monkeypatch):
    """固定目录必须**稳定**：路径一变，等于从来没保存过登录态。

    同时要能被环境变量覆盖 —— 取证脚本用独立目录，免得与手工登录的窗口互踩。
    """
    from pathlib import Path

    from app.services.discovery.bridge import PROFILE_ENV, default_profile_dir

    monkeypatch.delenv(PROFILE_ENV, raising=False)
    first = default_profile_dir()
    assert first, "默认路径不能为空"
    assert first == default_profile_dir(), "两次调用必须给出同一路径"
    assert Path(first).is_absolute(), first
    # 浏览器运行态数据（含登录凭据，可达数百 MB）不该落在任何 Git 仓库里
    assert "抖音视频内容产出" not in first, first
    assert "工程升级" not in first, first

    monkeypatch.setenv(PROFILE_ENV, r"D:\tmp\override-profile")
    assert default_profile_dir() == r"D:\tmp\override-profile"


# ==================================================== 凭证优先级（2026-10-01 事故）

PROFILE_SESSION = ".douyin.com::sessionid"


def _fake_profile(tmp_path, *, login: bool = True, junk: bool = False) -> str:
    """造一个"固定配置目录"：只需 ``Default/Network/Cookies`` 这一个库。"""
    import sqlite3

    net = tmp_path / "Default" / "Network"
    net.mkdir(parents=True)
    db = net / "Cookies"
    if junk:  # 制造"读不出来"：不是合法 SQLite 库
        db.write_bytes(b"not a database")
        return str(tmp_path)
    con = sqlite3.connect(db)
    con.execute("create table cookies (host_key text, name text, path text, "
                "expires_utc integer, last_update_utc integer, encrypted_value blob)")
    rows = ([(".douyin.com", "sessionid", "/", 0, 0, b"v10"),
             (".douyin.com", "ttwid", "/", 0, 0, b"v10")] if login
            else [("www.google.com", "_GRECAPTCHA", "/", 0, 0, b"v10")])
    con.executemany("insert into cookies values (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return str(tmp_path)


def test_profile_has_douyin_session_reads_the_fixed_profile(tmp_path):
    """能不能判"profile 里已经有登录态"，是这次事故的**修法核心**。"""
    from app.services.discovery.bridge import profile_has_douyin_session

    assert profile_has_douyin_session(_fake_profile(tmp_path, login=True)) is True
    assert profile_has_douyin_session(
        _fake_profile(tmp_path / "b", login=False)) is False
    assert profile_has_douyin_session(None) is None
    # 读不出来 ⇒ None（不是 False）。方向很重要：调用方要据此**倒向不注入**。
    assert profile_has_douyin_session(
        _fake_profile(tmp_path / "c", junk=True)) is None


def test_stale_external_credentials_do_not_overwrite_a_logged_in_profile(tmp_path):
    """**本次事故的回归用例**：外部凭证不得覆盖 profile 里已有的登录态。

    故障链（2026-10-01 实测）：证据脚本把一个月前的 cookie 文件
    （``tools/douyin-downloader/.cookies.json``，mtime 2026-08-31）交给桥接层，
    桥接层照单 ``cookies set`` ⇒ 把业主当天真人登录建立的会话**静默覆盖**成
    失效会话 ⇒ 服务端回 ``login_tip`` ⇒ ``AUTH_REQUIRED`` ⇒ 症状表现为
    "业主反复登录，脚本永远说未登录"。

    危害在**静默**：覆盖不报错，日志里只有一行 ``[OK] 凭证文件可读``。

    ⚠️ 2026-10-01 加固：现在**默认（profile-only 策略）就根本不注入**，
    连"要不要覆盖"这个判断都不进入 —— 少一条分支就少一次静默的机会。
    这里两条路径都钉住：默认策略不注入；显式 external 策略下也不许覆盖已登录 profile。
    """
    prof = _fake_profile(tmp_path, login=True)

    # ① 默认策略：外部凭证完全不参与
    default_b = _bridge(cookies={"sessionid": "stale", "sid_guard": "stale"},
                        profile=prof)
    inject0, decision0 = default_b._injection_plan()
    assert inject0 is False, "默认 profile-only 策略下不得注入外部凭证"
    assert decision0["policy"] == "profile-only"
    assert decision0["reason"] == "profile-only-policy"

    # ② 显式 external 策略：仍然不许覆盖已登录的 profile
    b = _bridge(cookies={"sessionid": "stale", "sid_guard": "stale"},
                profile=prof, credential_policy="external")
    inject, decision = b._injection_plan()
    assert inject is False, "profile 已登录时不得注入外部凭证"
    assert decision["source"] == "profile"
    assert decision["reason"] == "skipped-profile-logged-in"

    # 决策必须落到批次上 —— 只断言决策对象会漏掉"其实还是注入了"
    seen: dict = {}
    _stub_execute(b, sink=seen)
    b.run_probes(_specs(1))
    assert not [c for b_ in seen["batches"] for c in b_ if c and c[0] == "cookies"], seen
    assert b.credential_decision["source"] == "profile", b.credential_decision


def test_external_credentials_are_still_used_when_profile_has_no_login(tmp_path):
    """反向对照：**显式要求**导入外部凭证、且 profile 里确实没有登录态时，必须注入。

    否则就是"一个 bug 换成另一个 bug"（从"覆盖可用登录态"变成"永远没有登录态"）。
    没有它，上面那条用例用一句 ``return False`` 就能骗过。

    ⚠️ 2026-10-01 行为变更（R4）：**默认不再注入**。这条用例因此必须显式传
    ``credential_policy="external"`` —— 它证明的是"显式导入这条路仍然通"，
    而不是"默认会偷偷注入"。默认行为由下一条用例单独钉住。
    """
    prof = _fake_profile(tmp_path, login=False)
    b = _bridge(cookies={"sessionid": "x"}, profile=prof,
                credential_policy="external")

    inject, decision = b._injection_plan()
    assert inject is True
    assert decision["reason"] == "injected-explicit-external"

    seen: dict = {}
    _stub_execute(b, sink=seen)
    b.run_probes(_specs(1))
    assert [c for b_ in seen["batches"] for c in b_ if c and c[0] == "cookies"], seen

    # 没有 profile（临时目录）时同样要注入：那是外部凭证唯一的用武之地
    plain = _bridge(cookies={"sessionid": "x"}, profile=None,
                    credential_policy="external")
    inject2, decision2 = plain._injection_plan()
    assert inject2 is True and decision2["reason"] == "injected-no-profile"


def test_default_policy_never_injects_external_credentials(tmp_path):
    """**R4 的核心**：正常采集不依赖 ``.cookies.json``，不会静默注入旧 jar。

    旧逻辑的第 5 条规则是"有 profile 但没检出 sessionid ⇒ 注入"。问题在于
    "没检出"与"没有"是两件事：profile 未建库 / 库被 Chrome 独占 / 库刚被清过，
    都会表现为"没检出" —— 而那一刻恰恰是最不该用一份**一个月前的**会话
    去覆盖用户现场的时刻。

    所以默认策略下，无论 profile 检出与否，外部凭证一律不参与。
    """
    for profile_state in (True, False):
        prof = _fake_profile(tmp_path / f"p{profile_state}", login=profile_state)
        b = _bridge(cookies={"sessionid": "stale"}, profile=prof)
        inject, decision = b._injection_plan()
        assert inject is False, f"profile_state={profile_state} 时仍不得注入"
        assert decision["source"] == "profile-only"
        assert decision["reason"] == "profile-only-policy"
        assert b.credential_policy == "profile-only", "默认策略必须是 profile-only"


def test_unreadable_profile_is_treated_as_logged_in(tmp_path):
    """读不出 profile 时**倒向不注入**：宁可少用一份外部凭证，也不覆盖。

    典型场景正是 Chrome 正持有 Cookies 库（在跑）。若这里倒向"注入"，
    就等于在用户窗口还开着的时候去改写他的登录态 —— 这次事故的成因。

    ⚠️ 2026-10-01（R4）：默认策略下压根不走这条分支（见
    ``test_default_policy_never_injects_external_credentials``）。这条用例守的是
    **显式导入**路径上的同一个方向：读不出来时也必须倒向"不注入"。
    """
    prof = _fake_profile(tmp_path, junk=True)
    b = _bridge(cookies={"sessionid": "x"}, profile=prof,
                credential_policy="external")
    inject, decision = b._injection_plan()
    assert inject is False
    assert decision["reason"] == "skipped-profile-unreadable"


def test_restore_snapshot_is_not_replayed_over_a_persistent_profile():
    """``--restore`` 快照不得覆盖固定配置目录 —— 这是**第二个**污染源。

    官方文档（core:1971）：配了 ``--restore`` 时**状态在导航前被加载**。而那个
    快照（``~/.agent-browser/sessions/<session>-<session>.json``）一旦装进了旧的
    登录态，就会在下一次启动时覆盖 profile 里更新的登录态 —— 实测事故里它存的是
    一个月前的 ``sessionid``。两个持久化机制同时开着时，**旧的那份会赢**。

    反向对照：显式 ``restore_with_profile=True`` 时仍可回放；没有 profile 时
    ``--restore`` 必须保留（V5 实测证明它是临时目录模式下登录态唯一的依靠）。
    """
    with_profile = _bridge(restore=True, profile="C:/tmp/p")._argv()
    assert "--profile" in with_profile
    assert "--restore" not in with_profile, (
        "有固定配置目录时不得回放 restore 快照：旧快照会盖掉新登录态")

    forced = _bridge(restore=True, profile="C:/tmp/p",
                     restore_with_profile=True)._argv()
    assert "--restore" in forced, "显式要求时必须还能回放（反向对照）"

    no_profile = _bridge(restore=True, profile=None)._argv()
    assert "--restore" in no_profile, "无 profile 时是临时目录模式，必须保留"


# ==========================================================================
# hold_until：单进程两步编排（等人工确认 → 原地继续）
#
# 背景（B13 真实检查实测到的缺陷）：`--mode prepare` 的**进程一退出**，
# agent-browser 的守护进程就会在几十秒内自行退出，并**带走整棵 Chrome 进程树**
# —— 人工刚验证好的窗口正好丢在"开窗等人"与"受控检查"两步之间的空档里。
# 所以等待必须能被"信号"打断，并且**整段只取一次锁**。
# ==========================================================================
def test_hold_until_returns_as_soon_as_the_confirmation_appears():
    """信号一到就**原地**继续，不等满 max_seconds。"""
    b = _bridge()
    issued: list[list] = []
    state = {"waits": 0}

    def fake_execute(batch):
        issued.append(list(batch))
        state["waits"] += 1
        return []

    b._execute = fake_execute  # type: ignore[assignment]
    res = b.hold_until(lambda: state["waits"] >= 2, chunk_seconds=1,
                       max_seconds=60)
    assert res["ready"] is True and res["timed_out"] is False
    assert res["ticks"] == 2, res          # 第 3 次判断即命中，不再多发等待块
    assert all(c == [["wait", "1000"]] for c in issued), issued


def test_hold_until_timeout_issues_no_command_at_all():
    """max_seconds=0 且信号未到 ⇒ 一次命令都不发，如实报超时。"""
    b = _bridge()
    issued: list[list] = []
    b._execute = lambda batch: (issued.append(list(batch)) or [])  # type: ignore
    res = b.hold_until(lambda: False, chunk_seconds=1, max_seconds=0)
    assert res["ready"] is False and res["timed_out"] is True
    assert res["ticks"] == 0 and issued == []


def test_hold_until_only_issues_wait_commands():
    """等待期间**绝不能**出现导航或取数命令 —— 这是"不打扰人工"的硬约束。"""
    b = _bridge()
    issued: list[list] = []
    b._execute = lambda batch: (issued.append(list(batch)) or [])  # type: ignore
    res = b.hold_until(lambda: len(issued) >= 3, chunk_seconds=1,
                       max_seconds=60)
    assert res["ready"] is True and res["ticks"] == 3
    flat = [cmd for batch in issued for cmd in batch]
    assert flat and all(cmd[0] == "wait" for cmd in flat), flat
    assert not any(cmd[0] in {"open", "close", "cookies", "eval"} for cmd in flat)


def test_hold_until_takes_the_lock_once_for_the_whole_wait(monkeypatch):
    """整段等待只取**一次**锁。

    否则两块之间会留出一段"没人持锁"的空档 —— 那正是"人工刚验证好的窗口被
    另一个入口夺走"的成因（``hold()`` 每次调用各取一次锁，不能用来做轮询）。
    """
    import contextlib as _contextlib

    from app.services.discovery import browser_lock as bl

    acquired: list[dict] = []

    @_contextlib.contextmanager
    def fake_acquire(**kw):
        acquired.append(kw)
        yield

    monkeypatch.setattr(bl, "acquire_browser_lock", fake_acquire)
    b = _bridge(hold_lock=True)
    state = {"waits": 0}

    def fake_execute(batch):
        state["waits"] += 1
        return []

    b._execute = fake_execute  # type: ignore[assignment]
    res = b.hold_until(lambda: state["waits"] >= 3, chunk_seconds=1,
                       max_seconds=60)
    assert res["ready"] is True and res["ticks"] == 3
    assert len(acquired) == 1, acquired


# ==========================================================================
# 不带 URL 的 `open` = **重启浏览器**
#
# 这是 2026-10-01 B13 真实检查时实测到的**真故障**（业主原话：「我发现一直在
# 快速的开关网页」「我一开始登录，浏览器就被关掉」）。零抖音流量的对照实验
# （`p3/scripts/_b13_probe_open.sh`）给出的事实：
#
#   | 命令                | launched | relaunchedBrowser | targetId |
#   |---------------------|----------|-------------------|----------|
#   | `open about:blank`  | false    | false             | 不变     |
#   | `open`（无参）      | **true** | **true**          | **换新** |
#   | 仅 `eval`           | —        | —                 | 不变     |
#
# 而 `read_context()` 第一句就是无参 `open`，且它被 `prepare_session()` 每次
# 调用 ⇒ 每读一次上下文就换掉整棵浏览器。
# ==========================================================================
def test_read_context_sends_no_browser_command_except_the_probe():
    """``read_context`` **只发一条 eval**，不得夹带任何 ``open``。

    这条断言直接对应上面那张表：只要 read_context 里再出现一次无参 ``open``，
    真实浏览器就会被重启一次，人工正在验证的页面就没了。
    """
    b = _bridge()
    seen: list[list] = []
    b._run_batch = lambda batch: (seen.append([list(c) for c in batch])  # type: ignore
                                  or _ctx_reply("www.douyin.com"))
    ctx = b.read_context()
    assert ctx["hostname"] == "www.douyin.com"
    assert len(seen) == 1, seen
    assert [c[0] for c in seen[0]] == ["eval"], seen
    assert INSPECT_MARKER in seen[0][0][1], "读上下文靠的是页内探针，不是开窗"


def test_bare_open_is_refused_loudly_before_anything_runs():
    """无参 ``open`` 在**跑命令之前**就被拒 —— 且守卫位于 ``_execute``。

    为什么专门断言"在 ``_execute`` 里"：离线验收替换的是 :meth:`_run_batch`。
    守卫若写在被替换的那一层，离线就会把它一起绕过去，断言语义变成空跑
    （本轮就踩过一次：B14 的 launch_hash 一度恒为空）。
    """
    b = _bridge()
    called: list = []
    b._run_batch = lambda batch: (called.append(list(batch)) or [])  # type: ignore

    with pytest.raises(RuntimeError, match="不带 URL 的 open"):
        b._execute([["open"]])
    assert called == [], "必须在真的去跑命令之前拦住"

    # 反向对照：**带 URL** 的 open 是导航语义，允许
    b._execute([["open", "about:blank"]])
    assert called == [[["open", "about:blank"]]]


def test_launch_hash_change_is_visible_even_when_pid_and_config_are_not():
    """``daemon_pid`` 与 ``config_hash`` 对"浏览器被换了一棵进程树"是**盲的**。

    实测 19:16 那一轮：``daemon_pids_seen=[18280]``、``config_changed=False``，
    而页面确实被换成了新的空白页（``targetId`` 从 ``8167…`` 换到 ``22F84B…``）。
    所以必须单独看 ``launchHash`` / ``relaunchedBrowser`` —— 否则最要命的那个
    故障反而进不了证据。
    """
    def _reply(hashed: int, relaunched: bool) -> list:
        return [{"result": {"result": "x", "lifecycle": {
            "relaunchedBrowser": relaunched,
            "effectiveLaunch": {"launchHash": hashed}}}}]

    b = _bridge()
    replies = [_reply(111, False), _reply(222, True)]
    b._run_batch = lambda batch: replies.pop(0)  # type: ignore

    b._execute([["eval", "1"]])
    b._record_lifecycle("probe", {})
    first = b.lifecycle_summary()
    assert first["browser_relaunched_midway"] is False
    assert first["browser_relaunches"] == 0

    b._execute([["eval", "1"]])
    b._record_lifecycle("probe", {})
    after = b.lifecycle_summary()
    assert after["launch_hashes_seen"] == ["111", "222"]
    assert after["browser_relaunched_midway"] is True
    assert after["browser_relaunches"] == 1
    # 反证：只看旧的两个判据，什么都看不出来
    assert after["daemon_restarted_midway"] is False
    assert after["config_changed_midway"] is False


def test_tab_gone_is_a_distinct_state_never_treated_as_a_blank_page():
    """``--pin-tab`` 下绑定页被关掉 ⇒ ``tab_gone``，**不得**当空白页处理。

    当成空白页的后果：顺手开一个新页、把人工刚验证好的那一页丢掉，而且是静默的
    （这正是官方文档说要避免的"silently acting on another tab"）。
    """
    from app.services.discovery.bridge import navigation_plan

    b = _bridge()
    b._run_batch = lambda batch: [  # type: ignore
        {"error": {"code": "tab_gone", "message": "bound tab is gone"}}]
    ctx = b.read_context()
    assert ctx["tab_gone"] is True and ctx["readable"] is False

    plan = navigation_plan(ctx, start_url="https://www.douyin.com/")
    assert plan["action"] == "context_mismatch", plan
    assert plan["reason"] == "tab-gone-binding-lost"


def test_pin_tab_is_on_by_default_and_can_be_turned_off():
    """会话必须**严格绑定**到自己那个标签页（``--pin-tab``，默认开）。

    不带它时，绑定页一旦不可用，会话会**静默回退到相邻标签页**（官方文档
    ``--pin-tab`` 节原文）。实测正是如此：同一轮里 ``targetId`` 连换三次，
    其中一次是业主刚登录的 ``www.douyin.com``，后续批次却读到了空白页 ——
    "我在登录，脚本却在操作别的页"。
    """
    argv = _bridge()._argv()
    assert "--pin-tab" in argv, argv
    # 反向对照：可以显式关掉（避免把开关写死成常量）
    assert "--pin-tab" not in _bridge(pin_tab=False)._argv()

