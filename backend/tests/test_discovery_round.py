"""P3 批次 3 测试：一轮发现的编排（T12 / T13 / T14 / T15）。

跑的是**夹具 provider**，但走的是**生产同一条编排路径**：``run_round`` 不知道
自己在跟夹具还是真浏览器说话。这一点很重要 —— 否则"夹具跑通的路径"与
"真跑时走的路径"不是同一条，夹具就白测了。

（夹具只能证明内部处理正确，不能用来宣布自动发现可用；那条判定由
``/api/v1/discovery/health`` 的 ``auto_discovery_discovery`` 字段负责，
已有独立用例钉住。）
"""
from __future__ import annotations

import time
import uuid

import pytest

from p22_fixtures import _ensure_schema, db_session  # noqa: F401

from app.services.discovery import round as R
from app.services.discovery import store
from app.services.discovery.bridge import FixtureBridge
from app.services.discovery.channels import (
    ChannelKind,
    ChannelRegistry,
    SourceChannel,
)
from app.services.discovery.contracts import (
    DiscoveryCapability,
    DiscoveryItem,
    DiscoveryPage,
    DiscoveryStatus,
)
from app.services.discovery.douyin import DouyinProvider
from app.services.discovery.quota import DEEP_DIVE_LIMIT, MAX_QUERIES, PER_QUERY_LIMIT

DISCOVERY_TABLES = (
    "discovery_occurrences", "discovery_feedback", "discovery_candidates",
    "discovery_rounds", "discovery_capability_health", "discovery_channels",
    "discovery_preference_proposals",
)


@pytest.fixture(autouse=True)
def clean_discovery_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in DISCOVERY_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


# ============================================================ 夹具 provider


#: 发布距今 3 天 —— 落在 0–7 天的年龄桶里，才可能进入同组比较（T15）
RECENT_CREATE_TIME = int(time.time()) - 3 * 86400


def aweme(video_id: str, *, likes: int | None = 100, author: str = "SEC_A",
          create_time: int | None = None) -> dict:
    node = {
        "aweme_id": video_id,
        "desc": f"示例文案 {video_id}",
        "create_time": RECENT_CREATE_TIME if create_time is None else create_time,
        "author": {"sec_uid": author, "uid": "1", "nickname": "作者"},
        "video": {"duration": 15000},
    }
    if likes is not None:
        node["statistics"] = {"digg_count": likes, "comment_count": 10,
                              "collect_count": 5, "share_count": 2}
    return node


SEARCH_PATH = "/aweme/v1/web/general/search/single/"


def fixture_provider(nodes: list[dict]) -> DouyinProvider:
    return DouyinProvider(bridge=FixtureBridge(
        responses={SEARCH_PATH: {"status_code": 0, "data": nodes}}))


class ExplodingProvider:
    """一旦被调用就报错 —— 用来证明"降级时一个请求都没发"。"""

    name = "douyin"
    version = "1.0.0"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def is_fixture(self) -> bool:
        return False

    def search(self, *a, **kw):
        self.calls.append("search")
        raise AssertionError("降级时不得发起任何请求")

    def list_author(self, *a, **kw):
        self.calls.append("list_author")
        raise AssertionError("降级时不得发起任何请求")


def run(session, provider, **kw):
    return R.run_round(session, provider, **kw)


# ============================================================ T13 预算与查询


def test_one_round_never_exceeds_the_query_budget(db_session):
    """T13："最多 10 查询"。上限是**预算**，不是要凑满。"""
    provider = fixture_provider([aweme("7001")])
    seeds = [f"种子{i}" for i in range(MAX_QUERIES + 5)]

    out = run(db_session, provider, category_synonyms=seeds)

    assert len(out.plan["queries"]) == MAX_QUERIES
    assert out.plan["dropped"], "超出的必须是**显式丢弃**，不能静默消失"
    assert any(d["reason"] == "OVER_BUDGET" for d in out.plan["dropped"])


def test_one_query_never_yields_more_than_thirty_samples(db_session):
    """T13："每查询最多 30 个样本"。

    ⚠️ 由编排层强制，不能只靠请求参数 —— ``limit`` 是"我要多少"，
    来源给多少是另一回事（实测一页回过 50+ 条）。
    """
    nodes = [aweme(f"71{i:03d}") for i in range(50)]
    out = run(db_session, fixture_provider(nodes),
              category_synonyms=["男士项链"], budget=None)

    ch = next(v for k, v in out.channels.items() if k.startswith("search:"))
    assert ch["returned_count"] == 50
    assert ch["count"] == PER_QUERY_LIMIT == 30
    assert ch["truncated"] is True, "裁剪必须在证据里留痕"


def test_the_same_video_from_two_queries_adds_occurrences_not_samples(db_session):
    """T13 + D-04：重复发现**保留所有命中原因**，但不增加独立样本数。"""
    provider = fixture_provider([aweme("7001")])
    out = run(db_session, provider, category_synonyms=["项链", "男链"])

    assert len(store.list_candidates(db_session)) == 1, "同一条视频只有一行"
    row = store.list_candidates(db_session)[0]
    assert row.occurrence_count == 2, "两次命中都要留痕"
    assert {"kw:项链", "kw:男链"} <= set(row.matched_by), \
        "命中原因不因去重而丢（两个查询都要留下）"
    assert len(store.list_occurrences(db_session, row.id)) == 2


def test_same_id_on_two_platforms_is_not_merged(db_session):
    """T13："跨平台不错误合并"。

    去重键必须带平台。只用视频 ID 字符串会把两个平台的视频错当成同一条。
    """
    from app.services.discovery.dedupe import dedupe as group_items

    items = [
        DiscoveryItem(platform="douyin", platform_video_id="X1", title="抖音的"),
        DiscoveryItem(platform="kuaishou", platform_video_id="X1", title="快手的"),
    ]
    result = group_items(items, channel="manual")
    assert len(result.clusters) == 2, "平台不同就是两条独立样本"
    assert {c.key for c in result.clusters} == {("douyin", "X1"), ("kuaishou", "X1")}


def test_stop_reason_is_recorded_when_the_budget_runs_out(db_session):
    """T13：预算用尽要**如实记 `BUDGET_EXHAUSTED`**，不是悄悄停下。"""
    from app.services.discovery.provider import StopReasons
    from app.services.discovery.query_plan import Budget

    provider = fixture_provider([aweme("7001")])
    out = run(db_session, provider, category_synonyms=["A", "B", "C", "D"],
              budget=Budget(max_queries=2, per_query_limit=30))

    assert out.budget["queries_used"] == 2
    assert out.stop_reason == StopReasons.BUDGET
    assert out.budget["stop_reason"] == StopReasons.BUDGET


# ============================================================ T12 降级


def test_degraded_round_sends_no_request_and_keeps_the_research_task(db_session):
    """T12："无可用来源时保留待研究任务并说明人工导入方式"。

    关键在 `ExplodingProvider`：**一个请求都不许发**。先打一通再报失败，
    等于让业主为一次注定失败的调用等待，也把"没接通"和"接通了但坏了"混为一谈。
    """
    from app.models import ResearchTask

    task_id = f"rt-{uuid.uuid4().hex[:8]}"
    db_session.add(ResearchTask(id=task_id, purpose="DISCOVERY", status="DRAFT"))
    db_session.commit()

    # 清单里**没有**可用来源：作者只有名字（未配置）、搜索也停用 ⇒ 应降级
    registry = ChannelRegistry(channels=[
        SourceChannel(channel_id="CH-A", kind=ChannelKind.AUTHOR,
                      provider="douyin", display_name="Feu"),
        SourceChannel(channel_id="CH-S", kind=ChannelKind.SEARCH,
                      provider="douyin", enabled=False),
    ])
    provider = ExplodingProvider()
    out = run(db_session, provider, registry=registry,
              category_synonyms=["项链"])

    assert provider.calls == [], "降级轮不得发起任何自动请求"
    assert out.mode == "MANUAL_ONLY"
    assert out.status == store.ROUND_DEGRADED
    assert out.degrade["auto_discovery_blocked"] is True
    assert out.degrade["research_task_kept"] is True
    assert "人工导入" in out.degrade["next_step"]
    assert any("未发起任何自动请求" in n for n in out.notes)

    row = store.get_round(db_session, out.round_id)
    assert row.degrade_reason, "降级理由必须落库（人话），不能只留在内存里"

    kept = db_session.get(ResearchTask, task_id)
    assert kept is not None and kept.status == "DRAFT", \
        "来源坏掉不得连带丢掉待研究任务"


def test_manual_import_pages_still_flow_through_when_automatic_sources_are_down(db_session):
    """T12：人工导入可继续后续模块，但**不**因此让自动发现验收通过。"""
    registry = ChannelRegistry(channels=[SourceChannel(
        channel_id="CH-A", kind=ChannelKind.AUTHOR, provider="douyin",
        display_name="Feu")])
    manual = DiscoveryPage(
        status=DiscoveryStatus.OK, provider="local", provider_version="1.0.0",
        capability=DiscoveryCapability.FETCH_DETAIL,
        items=[DiscoveryItem(platform="local", platform_video_id="L1",
                             title="人工导入的参考片", matched_by=["manual:导入"])],
    )
    out = run(db_session, ExplodingProvider(), registry=registry,
              manual_pages={"manual": manual})

    assert out.mode == "MANUAL_ONLY"
    assert out.persist["new_candidates"] == 1, "兜底通道要把活干下去"
    row = store.get_round(db_session, out.round_id)
    assert row.is_fixture is False
    assert out.degrade["auto_discovery_blocked"] is True, \
        "人工导入顶上了，但自动发现验收仍然阻塞"


# ============================================================ T14 评分


def _score_one(db_session, provider, dims, *, stage=None):
    out = run(db_session, provider, category_synonyms=["项链"])
    R.score_round(db_session, round_id=out.round_id,
                  assessments={("douyin", "7001"): dims},
                  **({"stage": stage} if stage else {}))
    row = store.list_candidates(db_session)[0]
    return row


def test_unknown_dimensions_lower_coverage_and_block_the_priority_pool(db_session):
    """T14 的样本乙：只知第一项且全分 ⇒ 归一化 100，但覆盖率只有 30%。

    "只看到一项且恰好满分"不能进高置信优先池。
    """
    row = _score_one(db_session, fixture_provider([aweme("7001")]),
                     {"category_relation": 30})

    assert row.adaptation["normalized"] == 100
    assert row.adaptation["coverage"] == 30
    assert row.tier == "INSUFFICIENT_COVERAGE"
    assert "audience_style" in row.explainability["missing_evidence"]


def test_full_known_dimensions_land_in_the_priority_pool(db_session):
    """T14：已知完整得分 70 ⇒ 优先池；同时分数与覆盖率都要在。"""
    row = _score_one(db_session, fixture_provider([aweme("7001")]), {
        "category_relation": 30, "audience_style": 20, "content_form": 0,
        "problem_transferable": 20, "resource_reproducible": 0,
    })

    assert row.adaptation["normalized"] == 70
    assert row.adaptation["coverage"] == 100
    assert row.tier == "PRIORITY"
    assert row.coverage["adaptation_coverage"] == 100, "覆盖率必须与分数并列可读"


def test_unknown_is_not_counted_as_zero(db_session):
    """契约 §5：未知不补零。

    把未知当 0 会让"没看到"变成"看到了很差"，直接把候选压进退档。
    """
    row = _score_one(db_session, fixture_provider([aweme("7001")]),
                     {"category_relation": 30})
    dims = row.adaptation["dimensions"]
    assert dims["audience_style"]["score"] is None, "缺证据的维度是 null，不是 0"
    assert dims["audience_style"]["max"] == 20
    # 归一化只按已知维度算：30/30 = 100
    assert dims["category_relation"]["score"] == 30
    assert row.adaptation["known_max"] == 30


def test_metrics_are_null_when_the_source_omits_them(db_session):
    """契约 §5：来源没给就是 null。"""
    out = run(db_session, fixture_provider([aweme("7001", likes=None)]),
              category_synonyms=["项链"])
    row = store.list_candidates(db_session)[0]
    assert row.like_count is None, "库里的未知是 NULL"
    assert row.performance["band"] == "UNVERIFIED"
    assert row.performance["label"] == "表现待验证"


def test_high_percentile_is_worded_as_candidate_not_hit(db_session):
    """D-03：文案是"高互动候选"，不能升级成"爆款"。

    语言一升级，一个同组比较的结论就会被读成市场结论。
    """
    nodes = [aweme(f"72{i:03d}", likes=i * 10) for i in range(25)]
    out = run(db_session, fixture_provider(nodes), category_synonyms=["项链"])
    R.score_round(db_session, round_id=out.round_id, assessments={})

    row = next(r for r in store.list_candidates(db_session, limit=100)
               if r.platform_video_id == "72024")
    assert row.performance["band"] == "HIGH"
    assert row.performance["label"] == "高互动候选"
    assert "爆" not in row.performance["label"]
    assert row.explainability["sample_kind"] == "HOT_CANDIDATE"


def test_small_group_stays_unverified(db_session):
    """T15："样本不足不产生可靠同组分位结论"。"""
    nodes = [aweme(f"73{i:03d}", likes=i) for i in range(19)]  # 19 < 20
    out = run(db_session, fixture_provider(nodes), category_synonyms=["项链"])
    R.score_round(db_session, round_id=out.round_id, assessments={})

    rows = store.list_candidates(db_session, limit=100)
    assert {r.performance["band"] for r in rows} == {"UNVERIFIED"}
    assert all("可比样本仅 19 条" in r.performance["reason"] for r in rows)


# ============================================================ T13 深拆配额


FULL_DIMS = {"category_relation": 30, "audience_style": 20, "content_form": 20,
             "problem_transferable": 20, "resource_reproducible": 10}


def test_deep_dive_quota_leaves_gaps_instead_of_padding(db_session):
    """T13："配比不足不强行凑齐" —— 只有 1 条候选时，其余名额**留空缺**。

    留空缺不是缺陷，是要求：从别的桶挪人来凑满 10 条，会让"本轮有多少条值得
    深拆"这个数字失去意义。
    """
    out = run(db_session, fixture_provider([aweme("7001")]),
              category_synonyms=["项链"])
    R.score_round(db_session, round_id=out.round_id,
                  assessments={("douyin", "7001"): FULL_DIMS})
    view = R.select_deep_dive_for_round(db_session, round_id=out.round_id)

    assert view["total"] == 1 <= DEEP_DIVE_LIMIT
    assert view["unfilled"], "只有 1 条候选时必须留空缺，不跨桶挪用"
    assert any("留空缺" in n for n in view["notes"])


def test_author_cap_blocks_the_fourth_video_of_one_author(db_session):
    """T13："单作者最多 3 条"。

    造 20 条同组样本（同品类、同 0–7 天年龄桶）让分位有意义，其中点赞最高的
    4 条都出自同一个作者 —— 它们都够进优先桶，但第 4 条必须被作者上限挡下。
    """
    nodes = [aweme(f"74{i:03d}", likes=100 + i, author="SEC_CAP")
             for i in range(20)]
    out = run(db_session, fixture_provider(nodes), category_synonyms=["项链"])
    R.score_round(db_session, round_id=out.round_id, assessments={
        ("douyin", f"74{i:03d}"): FULL_DIMS for i in range(20)})
    view = R.select_deep_dive_for_round(db_session, round_id=out.round_id)

    priority = view["by_bucket"]["priority"]
    assert len(priority) == 3, f"同一作者最多 3 条进深拆，实际 {len(priority)}"
    assert view["skipped_author_cap"], "被作者上限挡下的条目要留痕"
    assert view["total"] <= DEEP_DIVE_LIMIT

    # 选中的必须真的写回候选行 —— 否则"选了"只存在于回报里，界面上看不见
    db_session.expire_all()
    marked = {r.deep_dive_bucket for r in store.list_candidates(db_session, limit=100)}
    assert marked == {"PRIORITY", None}, marked


# ============================================================ T15 作者基线


def test_author_baseline_withholds_conclusions_at_nine_observations(db_session):
    """T15："作者基线分别为 9 和 10 条"—— 9 条不给结论，10 条才给。"""
    from datetime import timedelta

    from app.models import DiscoveryCandidate

    run(db_session, fixture_provider([aweme("7001", author="SEC_A")]),
        category_synonyms=["项链"])
    anchor = store.list_candidates(db_session)[0].published_at
    # 凑到 10 条可比观察（含轮次里那一条）：同为 SEC_A、同在 0–7 天年龄桶
    for i in range(9):
        db_session.add(DiscoveryCandidate(
            id=f"c{i}", platform="douyin", platform_video_id=f"9{i:03d}",
            author_id="SEC_A", like_count=100 + i,
            published_at=anchor - timedelta(hours=1), status="NEW",
        ))
    db_session.commit()

    now = anchor
    ten = R.author_baselines(db_session, author_ids=["SEC_A"], now=now)
    assert ten["SEC_A"]["observations"] == 10
    assert ten["SEC_A"]["displayable"] is True

    # 少一条 ⇒ 9 条，结论必须收回
    db_session.delete(db_session.get(DiscoveryCandidate, "c0"))
    db_session.commit()
    nine = R.author_baselines(db_session, author_ids=["SEC_A"], now=now)
    assert nine["SEC_A"]["observations"] == 9
    assert nine["SEC_A"]["displayable"] is False
    assert "9" in nine["SEC_A"]["reason"]


# ============================================================ 夹具轮次标记


def test_fixture_round_is_flagged_so_it_cannot_become_evidence(db_session):
    """夹具跑通可以（证明内部处理正确），但轮次必须**带上夹具标记**。"""
    out = run(db_session, fixture_provider([aweme("7001")]),
              category_synonyms=["项链"])
    row = store.get_round(db_session, out.round_id)
    assert row.is_fixture is True, "夹具轮次必须自报夹具身份"

    shown = store.list_rounds(db_session, is_fixture=False)
    assert shown == [], "夹具轮次不得混进「真实轮次」的查询结果里"
