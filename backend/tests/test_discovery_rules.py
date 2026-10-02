"""P3 规则层测试（主 PRD §6 D 模块；实施手册 §7）。

覆盖验收用例中**属于纯规则**的部分：

- T10 四种能力独立呈现、健康状态与"未配置"；
- T11 `OK_EMPTY` / `UNKNOWN_EMPTY` 的区分与"不进负样本统计"；
- T12 通道暂停状态的归类；
- T13 查询 10×30 预算、平台内去重 / 跨平台不合并、命中原因保留、6/2/2 配额、
      单作者 ≤3、不足留空缺、待审核库不自动深拆；
- T14 适配分归一化与证据覆盖率（含甲/乙两个规定样例）；
- T15 经验百分位与并列平均秩、20/19 条分界、年龄桶、作者基线 9/10 条分界、
      无播放不推算互动率。
"""
from __future__ import annotations

import pytest

from app.services.discovery import contracts as C
from app.services.discovery import percentile as P
from app.services.discovery import query_plan as QP
from app.services.discovery import quota as Q
from app.services.discovery import scoring as S

# 注意：包 `discovery` 把子模块 `dedupe` 里的**同名函数**导出为包属性，
# 因此 `from app.services.discovery import dedupe` 拿到的是函数而非模块
# （`import ...dedupe as D` 同样被遮蔽）。这里直接从子模块按名导入。
from app.services.discovery.dedupe import (  # noqa: E402
    dedupe as group_items,
    merge_channels,
    suspected_reposts,
)


# ==================================================================== T10 契约


def test_ten_legal_statuses():
    """契约 §5 逐项列举 10 种合法状态，一个不多一个不少。"""
    assert len(C.LEGAL_STATUSES) == 10
    for name in (
        "OK", "OK_EMPTY", "PARTIAL", "AUTH_REQUIRED", "ACCESS_LIMITED",
        "NETWORK_ERROR", "SCHEMA_CHANGED", "MEDIA_UNAVAILABLE", "UNSUPPORTED",
        "UNKNOWN_EMPTY",
    ):
        assert hasattr(C.DiscoveryStatus, name)


def test_illegal_status_is_rejected():
    """白名单之外的状态是实现缺陷，必须早失败而不是静默通过。"""
    with pytest.raises(ValueError):
        C.DiscoveryPage(  # type: ignore[arg-type]
            status="SOMETHING_NEW", provider="p", provider_version="1",
            capability=C.DiscoveryCapability.SEARCH,
        )


def test_four_capabilities_are_independent():
    """T10：四种能力独立呈现 —— 搜索可用**不代表**媒体可用。"""
    assert len(C.COLLECTION_CAPABILITIES) == 4
    search = C.CapabilityHealth(
        capability=C.DiscoveryCapability.SEARCH, status=C.DiscoveryStatus.OK,
        provider="douyin-local", provider_version="v1", returned_fields=["title"],
    )
    media = C.CapabilityHealth(
        capability=C.DiscoveryCapability.ACQUIRE_MEDIA,
        status=C.DiscoveryStatus.UNSUPPORTED,
        provider="douyin-local", provider_version="v1",
        failure_reason="页内取 CDN 被 CORS 拦",
    )
    assert search.usable is True
    assert media.usable is False  # 不能因搜索可用就推定可下载
    assert media.as_dict()["returned_fields"] == []


def test_unconfigured_channel_is_not_usable():
    """T12：账号只有名称、没有有效 ID/链接 → 明确"未配置"，不可用。"""
    h = C.CapabilityHealth(
        capability=C.DiscoveryCapability.LIST_AUTHOR,
        status=C.DiscoveryStatus.OK,
        provider="douyin-local",
        configured=False,
        note="竞品店铺只有名称，链接为空",
    )
    assert h.usable is False
    assert h.as_dict()["configured"] is False


# ==================================================================== T11 空结果


def test_empty_without_health_evidence_is_unknown_empty():
    """T11：status=0 且 data 空、无其他可靠健康证据 → UNKNOWN_EMPTY。"""
    st = C.classify_empty(raw_status_code=0, data=[], health_control_passed=False)
    assert st is C.DiscoveryStatus.UNKNOWN_EMPTY


def test_empty_with_health_control_is_ok_empty():
    """T11：健康对照通过时才能判 OK_EMPTY。"""
    st = C.classify_empty(raw_status_code=0, data=[], health_control_passed=True)
    assert st is C.DiscoveryStatus.OK_EMPTY


def test_neither_empty_state_counts_as_negative_evidence():
    """T11：两种"空"都**不**进入商品市场判断的负样本统计。"""
    assert C.counts_as_negative_evidence(C.DiscoveryStatus.OK_EMPTY) is False
    assert C.counts_as_negative_evidence(C.DiscoveryStatus.UNKNOWN_EMPTY) is False
    assert C.counts_as_negative_evidence(C.DiscoveryStatus.OK) is True


def test_data_present_is_ok_regardless_of_control():
    st = C.classify_empty(raw_status_code=0, data=[{"a": 1}], health_control_passed=False)
    assert st is C.DiscoveryStatus.OK


# ==================================================================== T12 通道暂停


def test_auth_and_limited_halt_the_channel():
    """D-01：登录/访问限制/结构变化 → 暂停该通道，不无限重试。"""
    for st in (
        C.DiscoveryStatus.AUTH_REQUIRED,
        C.DiscoveryStatus.ACCESS_LIMITED,
        C.DiscoveryStatus.SCHEMA_CHANGED,
    ):
        assert C.is_channel_halted(st) is True
    assert C.is_channel_halted(C.DiscoveryStatus.OK) is False


# ==================================================================== 标识规范化


def test_video_id_normalized_from_standard_url():
    """契约 §5：缺 ID 但有可解析标准链接可规范化。"""
    assert C.normalize_video_id("douyin", "https://www.douyin.com/video/7300000000000000001") == "7300000000000000001"
    assert C.normalize_video_id("douyin", "https://www.douyin.com/note/7300000000000000002") == "7300000000000000002"
    assert C.normalize_video_id("douyin", "https://www.douyin.com/?modal_id=7300000000000000003") == "7300000000000000003"


def test_unidentifiable_item_is_quarantined_not_dropped():
    """契约 §5：仍无法标识 → quarantine（保留可见，不静默丢弃）。"""
    item = C.DiscoveryItem(platform="douyin", source_url="https://example.com/whatever")
    assert item.is_identifiable is False
    assert item.quarantine_reason() is C.QuarantineReason.NO_IDENTITY
    page = C.DiscoveryPage(
        status=C.DiscoveryStatus.OK, provider="p", provider_version="1",
        capability=C.DiscoveryCapability.SEARCH, items=[item],
    )
    assert len(page.quarantined) == 1
    assert page.identifiable == []


# ==================================================================== T14 适配分


def test_t14_sample_a_normalized_100_coverage_70():
    """T14 样本甲：仅已知前三项且全分 → 归一化 100、覆盖 70%。"""
    score = S.compute_adaptation({
        "category_relation": 30, "audience_style": 20, "content_form": 20,
        "problem_transferable": None, "resource_reproducible": None,
    })
    assert score.normalized == 100.0
    assert score.coverage == 70.0
    assert score.known_max == 70


def test_t14_sample_b_normalized_100_but_coverage_30():
    """T14 样本乙：只已知第一项且全分 → 归一化也是 100，但覆盖仅 30%。"""
    score = S.compute_adaptation({
        "category_relation": 30, "audience_style": None, "content_form": None,
        "problem_transferable": None, "resource_reproducible": None,
    })
    assert score.normalized == 100.0
    assert score.coverage == 30.0
    # 覆盖不足 → 不能进入高置信优先池（这正是 T14 要防的误判）
    assert score.tier is S.Tier.INSUFFICIENT_COVERAGE


def test_unknown_is_not_zero():
    """D-03：未知项为 null，不填 0 混淆未知与差。"""
    unknown = S.compute_adaptation({k: None for k in S.DIMENSION_MAX})
    assert unknown.normalized is None
    assert unknown.coverage == 0.0
    assert len(unknown.unknown_dimensions) == 5

    # 明确为 0（真的差）与未知是两回事
    zero = S.compute_adaptation({**{k: None for k in S.DIMENSION_MAX},
                                 "category_relation": 0})
    assert zero.coverage == 30.0
    assert zero.normalized == 0.0


def test_tier_thresholds():
    """已知完整得分 70 进优先、60–69 探索、低于 60 不自动深拆。"""
    full = {k: 0 for k in S.DIMENSION_MAX}
    assert S.compute_adaptation({**full, "category_relation": 30, "audience_style": 20,
                                 "content_form": 20}).tier is S.Tier.PRIORITY
    # 30 + 20 + 10 + 0 + 5 = 65（各维度都必须落在允许档位内）
    assert S.compute_adaptation({**full, "category_relation": 30, "audience_style": 20,
                                 "content_form": 10,
                                 "resource_reproducible": 5}).tier is S.Tier.EXPLORE
    assert S.compute_adaptation({**full, "category_relation": 30,
                                 "audience_style": 10}).tier is S.Tier.LOW


def test_dimension_level_is_validated():
    """档位是白名单：不允许实现里悄悄塞中间值。"""
    with pytest.raises(ValueError):
        S.compute_adaptation({"category_relation": 17})  # 30 档位里没有 17


def test_hard_conditions_precede_scoring():
    ok, reasons = S.hard_conditions(
        has_valid_identity=False, in_business_scope=True,
        is_duplicate=True, content_form=None,
    )
    assert ok is False
    assert reasons == ["NO_VALID_IDENTITY", "DUPLICATE"]


def test_conflicting_form_is_a_hard_fail_but_unknown_form_is_not():
    """D-03："非明确不适合的内容形式"—— 形式未知**不**因此拒绝。"""
    assert S.hard_conditions(has_valid_identity=True, in_business_scope=True,
                             is_duplicate=False, content_form="CONFLICT")[0] is False
    assert S.hard_conditions(has_valid_identity=True, in_business_scope=True,
                             is_duplicate=False, content_form=None)[0] is True


def test_explain_separates_known_and_missing():
    """D-03/实施手册 P3.2：界面要分开说"为什么推荐"与"缺哪些证据"。"""
    score = S.compute_adaptation({"category_relation": 30})
    lines = S.explain(score)
    assert any("category_relation=30/30" in ln for ln in lines)
    assert any("未知" in ln and "未按 0 计" in ln for ln in lines)
    assert any("证据覆盖率 30.0%" in ln for ln in lines)


# ==================================================================== T15 分位


def _peers(n: int, *, category: str = "cap", age: float = 3.0) -> list[P.Comparable]:
    return [
        P.Comparable(f"v{i:02d}", like_count=(i + 1) * 100, age_days=age,
                     category_key=category)
        for i in range(n)
    ]


def test_age_buckets():
    """T15：年龄桶按 0–7 / 8–30 / 31–90 天分。"""
    assert P.bucket_of(0) == "0-7"
    assert P.bucket_of(7) == "0-7"
    assert P.bucket_of(8) == "8-30"
    assert P.bucket_of(30) == "8-30"
    assert P.bucket_of(31) == "31-90"
    assert P.bucket_of(90) == "31-90"
    assert P.bucket_of(91) is None
    assert P.bucket_of(None) is None


def test_t15_twenty_samples_give_a_conclusion():
    """T15：20 条样本可以产生分位结论。"""
    peers = _peers(20)
    target = peers[-1]  # 点赞最高
    band = P.compare_performance(target, peers)
    assert band.band is P.Band.HIGH
    assert band.sample_size == 20
    assert band.percentile == 100.0  # 唯一最大值 → 平均秩 = n


def test_t15_nineteen_samples_refuse_a_conclusion():
    """T15：只留 19 条 → 不产生可靠同组分位结论。"""
    peers = _peers(19)
    band = P.compare_performance(peers[-1], peers)
    assert band.band is P.Band.UNVERIFIED
    assert band.sample_size == 19
    assert "19" in band.reason


def test_t15_ties_use_average_rank():
    """T15：并列取平均秩，不能让"并列第一"变成"唯一第一"。"""
    # 20 条里 18 条并列 1000，另有 500 与 5000
    peers = [P.Comparable("low", 500, 3.0, "cap")]
    peers += [P.Comparable(f"tie{i}", 1000, 3.0, "cap") for i in range(18)]
    peers += [P.Comparable("high", 5000, 3.0, "cap")]
    assert len(peers) == 20

    target = next(c for c in peers if c.platform_video_id == "tie0")
    band = P.compare_performance(target, peers)
    # 18 条并列占据第 2–19 名 → 平均秩 10.5 → 52.5%
    assert band.percentile == 52.5
    assert band.band is P.Band.MID
    assert "并列取平均秩" in band.reason


def test_high_band_label_never_says_baokuan():
    """D-03：≥80 百分位称"高互动候选"，**不称**"已验证爆款"。"""
    assert P.BAND_LABELS[P.Band.HIGH] == "高互动候选"
    assert "爆款" not in P.BAND_LABELS[P.Band.HIGH]
    assert P.BAND_LABELS[P.Band.UNVERIFIED] == "表现待验证"


def test_missing_like_or_age_is_unverified():
    peers = _peers(25)
    no_like = P.Comparable("x", None, 3.0, "cap")
    assert P.compare_performance(no_like, peers).band is P.Band.UNVERIFIED
    no_age = P.Comparable("y", 999, None, "cap")
    assert P.compare_performance(no_age, peers).band is P.Band.UNVERIFIED


def test_different_category_is_not_a_comparison_group():
    """分位必须同品类 —— 混入异品类会虚增样本数。"""
    peers = _peers(30, category="other")
    target = P.Comparable("t", 1500, 3.0, "cap")
    band = P.compare_performance(target, peers)
    assert band.sample_size == 0
    assert band.band is P.Band.UNVERIFIED


def test_no_play_count_means_no_engagement_rate():
    """T15：没有播放量不计算互动率，也不推算。"""
    e = P.engagement(play_count=None, like_count=1000, comment_count=50)
    assert e.rate is None
    assert "不推算" in (e.reason or "")

    ok = P.engagement(play_count=10000, like_count=1000, comment_count=50)
    assert ok.rate == pytest.approx(10.5)
    assert ok.formula == "comment+like / play"


def test_collect_and_share_are_separate_evidence():
    """D-03：收藏/分享作为单独证据，不临时换公式强凑总分。"""
    e = P.engagement(play_count=10000, like_count=100, collect_count=999, share_count=888)
    assert e.rate == pytest.approx(1.0)  # 收藏/分享没进分子
    assert e.separate["collect_count"] == 999
    assert e.separate["share_count"] == 888


def test_author_baseline_needs_ten_observations():
    """T15：作者基线分别 9 和 10 条 —— 9 条不展示，10 条展示。"""
    nine = [P.Comparable(f"a{i}", 100 * (i + 1), 5.0, "cap") for i in range(9)]
    b9 = P.author_baseline("au", nine, target_like=500)
    assert b9.displayable is False
    assert b9.ratio is None

    ten = nine + [P.Comparable("a9", 1000, 5.0, "cap")]
    b10 = P.author_baseline("au", ten, target_like=500)
    assert b10.displayable is True
    assert b10.observations == 10
    assert b10.ratio is not None


# ==================================================================== T13 去重


def _item(vid: str, *, platform: str = "douyin", **kw) -> C.DiscoveryItem:
    return C.DiscoveryItem(
        platform=platform, platform_video_id=vid,
        source_url=f"https://www.douyin.com/video/{vid}", **kw,
    )


def test_duplicate_discovery_adds_occurrence_but_not_sample():
    """D-04：重复发现增加来源记录与指标快照，**不增加独立样本数**。"""
    r = group_items([
        _item("7000000000000000001", matched_by=["kw:银饰"]),
        _item("7000000000000000001", matched_by=["author:abc"]),
        _item("7000000000000000001", matched_by=["kw:项链"]),
    ])
    assert r.independent_sample_count == 1
    assert r.raw_item_count == 3
    cluster = r.clusters[0]
    assert cluster.sample_count == 1
    assert len(cluster.occurrences) == 3
    # T13：保留所有命中原因
    assert cluster.matched_by == ["kw:银饰", "author:abc", "kw:项链"]


def test_same_string_id_on_two_platforms_is_not_merged():
    """T13：另一个平台返回相同字符串 ID —— 跨平台**不错误合并**。"""
    r = group_items([
        _item("123456789", platform="douyin"),
        _item("123456789", platform="kuaishou"),
    ])
    assert r.independent_sample_count == 2
    assert len(r.clusters) == 2


def test_quarantined_items_are_kept_visible():
    r = group_items([
        _item("7000000000000000002"),
        C.DiscoveryItem(platform="douyin", source_url=None),
    ])
    assert r.independent_sample_count == 1
    assert len(r.quarantined) == 1
    assert r.merge_ratio["quarantined"] == 1


def test_merge_channels_keeps_per_channel_occurrences():
    """D-01：两条主来源共用候选库，但各自来源记录要留着。"""
    a = group_items([_item("7000000000000000003", matched_by=["kw:x"])], channel="search")
    b = group_items([_item("7000000000000000003", matched_by=["author:y"])], channel="author")
    merged = merge_channels([a, b])
    assert merged.independent_sample_count == 1
    assert set(merged.clusters[0].channels) == {"search", "author"}
    assert merged.clusters[0].matched_by == ["kw:x", "author:y"]


def test_repost_hints_require_confirmation_and_never_auto_delete():
    """D-04：相似搬运**提示后确认**，不直接误删独立创作。"""
    hints = suspected_reposts([], file_hashes={"v1": "abc123", "v2": "abc123"})
    assert len(hints) == 1
    assert hints[0].status == "NEEDS_CONFIRMATION"


# ==================================================================== T13 配额


def _cand(cid: str, *, norm: float | None, cov: float, band: P.Band,
          author: str | None = None, pending: bool = False,
          prio: Q.SourcePriority = Q.SourcePriority.CATEGORY_EXPLORE) -> Q.CandidateRef:
    return Q.CandidateRef(
        candidate_id=cid, adaptation_normalized=norm, coverage=cov, band=band,
        author_id=author, in_pending_review=pending, source_priority=prio,
    )


def test_quota_is_six_two_two():
    """T13：6 条适配优先且表现较强、2 条对照、2 条探索。"""
    cands = (
        [_cand(f"p{i}", norm=90, cov=100, band=P.Band.HIGH, author=f"a{i}") for i in range(8)]
        + [_cand(f"c{i}", norm=80, cov=100, band=P.Band.MID, author=f"b{i}") for i in range(5)]
        + [_cand(f"e{i}", norm=65, cov=100, band=P.Band.MID, author=f"d{i}") for i in range(5)]
    )
    res = Q.select_deep_dive(cands)
    assert len(res.by_bucket["priority"]) == 6
    assert len(res.by_bucket["control"]) == 2
    assert len(res.by_bucket["explore"]) == 2
    assert len(res.selected) == Q.DEEP_DIVE_LIMIT
    assert res.unfilled == {}


def test_insufficient_bucket_stays_empty_and_is_not_borrowed():
    """T13：配比不足则空缺 —— 不跨桶挪用。"""
    cands = [_cand(f"p{i}", norm=90, cov=100, band=P.Band.HIGH, author=f"a{i}")
             for i in range(8)]
    res = Q.select_deep_dive(cands)
    assert len(res.by_bucket["priority"]) == 6
    assert res.unfilled["control"] == 2
    assert res.unfilled["explore"] == 2
    assert len(res.selected) == 6  # 没有拿 priority 的第 7、8 条去填
    assert any("留空缺" in n for n in res.notes)


def test_single_author_capped_at_three():
    """T13：单作者最多 3 条。"""
    cands = [_cand(f"p{i}", norm=90, cov=100, band=P.Band.HIGH, author="same")
             for i in range(8)]
    res = Q.select_deep_dive(cands)
    assert sum(1 for c in res.selected if c.author_id == "same") == 3
    assert len(res.skipped_author_cap) == 5


def test_author_breakthrough_is_explicit_and_flagged():
    """T13：专门作者研究可突破，但要标"作者案例"。"""
    cands = [_cand(f"p{i}", norm=90, cov=100, band=P.Band.HIGH, author="same")
             for i in range(8)]
    res = Q.select_deep_dive(cands, allow_author_breakthrough=True)
    assert sum(1 for c in res.selected if c.author_id == "same") == 6
    assert any("作者案例" in n for n in res.notes)


def test_pending_review_is_never_auto_deepened():
    """D-02：待审核库不逐条自动跑深拆。"""
    cands = [_cand(f"p{i}", norm=90, cov=100, band=P.Band.HIGH, pending=True)
             for i in range(4)]
    res = Q.select_deep_dive(cands)
    assert res.selected == []
    assert len(res.skipped_pending_review) == 4


def test_low_coverage_candidate_never_enters_quota():
    """覆盖不足的候选（T14 样本乙情形）不参与自动深拆。"""
    res = Q.select_deep_dive([_cand("x", norm=100, cov=30, band=P.Band.HIGH)])
    assert res.selected == []


def test_manual_add_requires_a_reason():
    """D-03：店主可手动保留，**需记录原因**。"""
    res = Q.QuotaResult()
    with pytest.raises(ValueError):
        Q.manual_add(res, _cand("m", norm=None, cov=0, band=P.Band.UNVERIFIED), reason="")
    Q.manual_add(res, _cand("m", norm=None, cov=0, band=P.Band.UNVERIFIED), reason="店主看好")
    assert [c.candidate_id for c in res.selected] == ["m"]


# ============================================================ D-02 查询计划


def test_query_budget_is_ten_by_thirty():
    """T13：最多 10 查询、每查询 30 样本。"""
    names = [f"商品{i}" for i in range(25)]
    plan = QP.build_plan(product_names=names)
    assert len(plan.queries) == QP.MAX_QUERIES == 10
    assert plan.budget.per_query_limit == 30
    assert plan.total_candidate_budget == 300
    assert sum(1 for d in plan.dropped if d.reason is QP.DropReason.OVER_BUDGET) == 15


def test_seeds_keep_origin_and_reason():
    """D-02：保留来源与生成原因。"""
    plan = QP.build_plan(
        product_names=["男士银项链"],
        category_synonyms=["银饰"],
        owner_styles=["冷淡风"],
        shootable_problems=["送男友"],
    )
    by_origin = {q.origin for q in plan.queries}
    assert by_origin == {
        QP.SeedOrigin.PRODUCT_NAME, QP.SeedOrigin.CATEGORY_SYNONYM,
        QP.SeedOrigin.OWNER_STYLE, QP.SeedOrigin.SHOOTABLE_PROBLEM,
    }
    assert all(q.reason for q in plan.queries)
    assert any(q.reason == "已明确的生产商品" for q in plan.queries)


def test_shop_name_serial_and_marketing_terms_are_dropped():
    """D-02：去除店铺名、流水号和不相关营销词。"""
    text, reason = QP.clean_seed("小李家银饰店 男士项链", shop_names=["小李家银饰店"])
    assert reason is QP.DropReason.SHOP_NAME
    assert QP.clean_seed("男士项链 SKU123456")[1] is QP.DropReason.SERIAL_NUMBER
    assert QP.clean_seed("男士项链 包邮")[1] is QP.DropReason.MARKETING_TERM
    ok, why = QP.clean_seed("男士纯银项链")
    assert (ok, why) == ("男士纯银项链", None)


def test_blacklisted_category_never_enters_the_plan():
    """D-02：黑名单品类不能自动加入计划。"""
    plan = QP.build_plan(
        product_names=["某商品"],
        product_category_of={"某商品": "禁售类"},
        blacklisted_categories=["禁售类"],
    )
    assert plan.queries == []
    assert plan.dropped[0].reason is QP.DropReason.BLACKLISTED_CATEGORY


def test_price_filter_off_by_default():
    """D-02：价格只在用户明确使用时作可选筛选。"""
    plan = QP.build_plan(product_names=["男士项链"])
    assert all(q.use_price_filter is False for q in plan.queries)
    assert all(q.price_range is None for q in plan.queries)


def test_unsupported_sort_is_marked_not_faked():
    """D-02：来源不支持排序时标明不可用，不伪造排序。"""
    plan = QP.build_plan(product_names=["男士项链"],
                         budget=QP.Budget(sort_available=False))
    assert any("不伪造排序" in n for n in plan.notes)
    assert "不做「综合排序」分配" in plan.budget.as_dict()["sort_note"]


def test_production_product_outranks_category_explore():
    """D-02 优先级：已明确的生产商品 > 用户点选 > 品类探索。"""
    plan = QP.build_plan(
        product_names=["生产品", "点选品"],
        owner_picked=["点选品"],
        category_synonyms=["探索词"],
    )
    prio = {q.text: q.priority for q in plan.queries}
    assert prio["生产品"] is QP.SourcePriority.PRODUCTION_PRODUCT
    assert prio["点选品"] is QP.SourcePriority.OWNER_PICKED
    assert prio["探索词"] is QP.SourcePriority.CATEGORY_EXPLORE
