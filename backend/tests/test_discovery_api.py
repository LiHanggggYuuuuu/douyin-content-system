"""P3 批次 3 测试：候选池 API 与来源健康报告（T10–T14）。

组织原则：**每条用例对应验收原文里的一句话**。

本文件里最要紧的一组是"自动发现可用"的判定 —— 它是 P3 关卡的**唯一硬条件**，
而它天然容易写成自证循环：

* 夹具跑通 ⇒ 可用（关卡原文直接禁止）
* 能力探测返回 200 ⇒ 可用（换了一副面孔的同一种错误：这一轮一条样本都没有）

两条错法都各有一条反向用例钉住。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from p22_fixtures import _ensure_schema, db_session  # noqa: F401

from app.main import app
from app.services.discovery import store
from app.services.discovery.contracts import (
    CapabilityHealth,
    DiscoveryCapability,
    DiscoveryItem,
    DiscoveryPage,
    DiscoveryStatus,
)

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


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


# ============================================================ 构造工具


def seed_health(session, capability, *, status=DiscoveryStatus.OK,
                is_fixture=False, configured=True, verified=True):
    """写一条能力健康条目（走真实落库路径）。"""
    from datetime import datetime

    entry = CapabilityHealth(
        capability=capability, status=status, provider="douyin",
        provider_version="1.0.0", configured=configured,
        last_verified_at=datetime(2026, 10, 1, 12, 0, 0) if verified else None,
        verify_query="男士项链 佩戴", returned_fields=["platform_video_id"],
        is_fixture=is_fixture,
    )
    store.record_capability_health(session, [entry])
    session.commit()


def seed_real_round(session, *, is_fixture=False, samples=("7001", "7002")):
    row = store.create_round(session, queries=("男士项链 佩戴",),
                             provider="douyin", provider_version="1.0.0",
                             is_fixture=is_fixture)
    page = DiscoveryPage(
        status=DiscoveryStatus.OK, provider="douyin", provider_version="1.0.0",
        capability=DiscoveryCapability.SEARCH,
        items=[DiscoveryItem(platform="douyin", platform_video_id=v,
                             source_url=f"https://www.douyin.com/video/{v}",
                             author_id="A1", author_name="作者", title="项链",
                             like_count=100, matched_by=["kw:x"])
               for v in samples],
    )
    store.persist_pages(session, pages={"search": page}, round_row=row)
    session.commit()
    return row


# ============================================================ T10 能力矩阵


def test_health_reports_four_capabilities_independently(client, db_session):
    """T10："四种能力独立呈现"。

    搜索通不能推出媒体也能用 —— 这正是矩阵存在的意义。
    """
    seed_health(db_session, DiscoveryCapability.SEARCH)
    seed_health(db_session, DiscoveryCapability.ACQUIRE_MEDIA,
                status=DiscoveryStatus.MEDIA_UNAVAILABLE, configured=False)

    body = client.get("/api/v1/discovery/health").json()
    caps = body["capabilities"]
    assert set(caps) == {"search", "list_author", "fetch_detail", "acquire_media"}
    assert caps["search"]["usable"] is True
    assert caps["acquire_media"]["usable"] is False
    assert body["usable"] == ["search"]


def test_unprobed_capability_is_not_reported_as_a_failure(client, db_session):
    """没测 ≠ 坏了。

    矩阵里缺失一个能力是有歧义的：看不出是"不支持"还是"这轮没测"。把没测的
    写成失败，一次被跳过的探测就会被读成一次能力故障，进而触发没必要的排查。
    """
    seed_health(db_session, DiscoveryCapability.SEARCH)
    body = client.get("/api/v1/discovery/health").json()

    assert set(body["unprobed"]) == {"list_author", "fetch_detail", "acquire_media"}
    assert all(body["capabilities"][c] is None for c in body["unprobed"])


def test_fixture_only_health_cannot_declare_auto_discovery_available(client, db_session):
    """⚠️ P3 关卡原文："夹具只证明内部处理正确"。

    少了这条，把 ``is_fixture`` 从判定里去掉同样能让"真实样本"那一条通过 ——
    那正是关卡点名禁止的自证循环。
    """
    for cap in (DiscoveryCapability.SEARCH, DiscoveryCapability.LIST_AUTHOR):
        seed_health(db_session, cap, is_fixture=True)
    seed_real_round(db_session, is_fixture=True)  # 夹具轮次，即使有"样本"也不算

    body = client.get("/api/v1/discovery/health").json()
    assert body["internal_ok"] is True, "夹具确实证明了内部处理正确"
    assert body["auto_discovery_available"] is False, "但不得据此宣布自动发现可用"
    assert body["evidence"]["has_real_samples"] is False
    assert body["evidence"]["rounds_with_real_samples"] == 0


def test_capability_ok_without_a_real_sample_is_not_enough(client, db_session):
    """能力实测 OK、但一条真实样本都没有 ⇒ 仍不可宣布可用。

    这是上一条的**另一种错法**：能力探测本身返回 200，就宣布"自动发现可用"，
    而这一轮其实什么都没取到。矩阵回答"能不能跑"，证据回答"到底取到没有"，
    两个问题不能互相顶替。
    """
    seed_health(db_session, DiscoveryCapability.SEARCH, is_fixture=False)

    body = client.get("/api/v1/discovery/health").json()
    assert body["usable"] == ["search"]
    assert body["evidence"]["has_real_samples"] is False
    assert body["auto_discovery_available"] is False
    assert "不得宣布" in body["evidence"]["note"]


def test_real_sample_evidence_declares_auto_discovery_available(client, db_session):
    """正向：真实（非夹具）能力 + 真实轮次有样本 ⇒ 可以宣布可用。"""
    seed_health(db_session, DiscoveryCapability.SEARCH, is_fixture=False)
    seed_real_round(db_session, is_fixture=False, samples=("7001", "7002", "7003"))

    body = client.get("/api/v1/discovery/health").json()
    assert body["evidence"]["has_real_samples"] is True
    assert body["evidence"]["rounds_with_real_samples"] == 1
    assert body["evidence"]["latest_sample_count"] == 3
    assert body["auto_discovery_available"] is True


def test_empty_round_does_not_inherit_samples_from_the_pool(client, db_session):
    """⚠️ 实测暴露的缺陷：轮次行上的计数是**全池口径**，不能用它判"本轮有样本"。

    ``DiscoveryRound.independent_sample_count`` 记的是"本轮结束时池子里有多少"
    （见 ``test_round_summary_numbers_come_from_the_database``）。如果拿它当
    "本轮取到了东西"，那么**什么都没找到**的第二轮，会因为池子里有第一轮留下的
    数据而自报有样本 —— 于是"自动发现可用"被历史数据顶真，而这正是最不该发生的
    那种假绿灯。本用例走**真实**轮次：第一轮有样本、第二轮空。
    """
    seed_health(db_session, DiscoveryCapability.SEARCH, is_fixture=False)
    seed_real_round(db_session, is_fixture=False, samples=("7001", "7002"))

    # 第二轮：真实的空结果（status=OK 但一条都没有）
    empty = store.create_round(db_session, queries=("没人搜的词",),
                               provider="douyin", provider_version="1.0.0",
                               is_fixture=False)
    store.persist_pages(db_session, pages={"search": DiscoveryPage(
        status=DiscoveryStatus.OK, provider="douyin", provider_version="1.0.0",
        capability=DiscoveryCapability.SEARCH, items=[])}, round_row=empty)
    db_session.commit()

    # 轮次行仍然是全池口径（这正是它不能用来判"本轮"的原因）
    db_session.refresh(empty)
    assert empty.independent_sample_count == 2, "全池口径：池里确实还有 2 条"

    body = client.get("/api/v1/discovery/health").json()
    assert body["evidence"]["rounds_with_real_samples"] == 1, \
        "只有第一轮真的取到过样本"
    assert body["evidence"]["latest_sample_count"] == 2
    assert body["evidence"]["latest_round_id"] != empty.id, \
        "最新的【有样本】轮次是第一轮，不是那个空轮次"


def test_media_capability_alone_cannot_declare_auto_discovery_available(client, db_session):
    """媒体能力可用不能替代"发现样本"。

    它能证明"能下载"，不能证明"发现环节取得到候选"。发现样本必须来自采集类能力。
    """
    seed_health(db_session, DiscoveryCapability.ACQUIRE_MEDIA, is_fixture=False)
    seed_real_round(db_session, is_fixture=False)

    body = client.get("/api/v1/discovery/health").json()
    assert body["capabilities"]["acquire_media"]["usable"] is True
    assert body["auto_discovery_available"] is False


# ============================================================ T12 来源与降级


def test_channel_without_identity_is_reported_as_not_configured(client, db_session):
    """T12："账号只有名称无有效 ID/链接时明确未配置"。"""
    store.upsert_channel(db_session, kind="AUTHOR", provider="douyin",
                         display_name="Feu", account_id=None, url=None,
                         note="选品表里只有名字")
    store.upsert_channel(db_session, kind="AUTHOR", provider="douyin",
                         display_name="已接通账号", account_id="MS4wLjABAAAA")
    db_session.commit()

    body = client.get("/api/v1/discovery/channels").json()
    by_name = {c["display_name"]: c for c in body["channels"]}
    assert by_name["Feu"]["config_state"] == "NOT_CONFIGURED"
    assert by_name["Feu"]["runnable"] is False
    assert by_name["已接通账号"]["config_state"] == "CONFIGURED"
    assert body["not_configured"], "未配置的必须单独列出来"


def test_manual_import_does_not_count_as_a_runnable_source(client, db_session):
    """人工导入是兜底，不是自动来源。

    把它算进"可用来源"，就会让"自动来源全挂"被误判成"还有来源可用"，
    于是降级不触发、自动发现验收被错误地当成不阻塞。
    """
    store.upsert_channel(db_session, kind="MANUAL_IMPORT", provider="local",
                         display_name="人工导入")
    # 关键词搜索是平台内置通道，不需要账号身份；要表达 T12 的"来源全挂"，
    # 必须**显式停用**它 —— 否则"自动来源还好的"才是事实。
    store.upsert_channel(db_session, channel_id="CH-S", kind="SEARCH",
                         provider="douyin", display_name="搜索", enabled=False)
    db_session.commit()

    body = client.get("/api/v1/discovery/channels").json()
    assert body["runnable"] == [], "人工导入与停用的搜索都不是可跑来源"
    assert body["decision"]["mode"] == "MANUAL_ONLY"
    assert body["decision"]["auto_discovery_blocked"] is True
    assert body["decision"]["next_step"]


def test_degrade_keeps_research_task_and_explains_manual_import(client, db_session):
    """T12："保留待研究任务并说明人工导入方式"。"""
    from app.models import ResearchTask

    db_session.add(ResearchTask(id="rt-1", purpose="DISCOVERY", status="DRAFT"))
    store.upsert_channel(db_session, kind="AUTHOR", provider="douyin",
                         display_name="Feu")  # 只有名字 ⇒ 未配置
    store.upsert_channel(db_session, channel_id="CH-S", kind="SEARCH",
                         provider="douyin", enabled=False)  # 搜索也停用
    db_session.commit()

    body = client.get("/api/v1/discovery/health").json()
    assert body["degrade"]["mode"] == "MANUAL_ONLY"
    assert body["degrade"]["research_task_kept"] is True
    assert body["degrade"]["auto_discovery_blocked"] is True
    assert "人工导入" in body["degrade"]["next_step"]
    assert body["research"]["open"] == 1, "任务必须还在库里，不能因为来源坏掉就丢"


def test_one_failed_source_does_not_take_down_the_others(client, db_session):
    """T12："停用搜索来源，保持对标来源可用 → 可用来源继续"。"""
    store.upsert_channel(db_session, channel_id="CH-A", kind="AUTHOR",
                         provider="douyin", display_name="对标A",
                         account_id="acc-a")
    store.upsert_channel(db_session, channel_id="CH-S", kind="SEARCH",
                         provider="douyin", display_name="搜索", enabled=False)
    db_session.commit()

    body = client.get("/api/v1/discovery/channels").json()
    assert body["decision"]["mode"] == "FULL"
    assert body["runnable"] == ["CH-A"], "剩下那个来源必须仍然可用"
    assert body["decision"]["failed_channels"] == ["CH-S"], "坏的那个单独退场"
    assert body["decision"]["auto_discovery_blocked"] is False

    # 再让唯一可用的那个也登录失效 —— 此时**才**该降级到人工导入
    store.record_channel_diagnosis(
        db_session, "CH-A", status=DiscoveryStatus.AUTH_REQUIRED,
        failure_reason="窗口要求人机验证")
    db_session.commit()
    after = client.get("/api/v1/discovery/channels").json()
    assert after["decision"]["mode"] == "MANUAL_ONLY"
    assert after["decision"]["auto_discovery_blocked"] is True


# ============================================================ 候选池


def test_candidates_hide_quarantined_rows_by_default(client, db_session):
    """契约 §5：无法标识的条目**保留可见、但默认不混进候选**。

    两个方向都要保证：默认看不见（不冒充可用候选），显式能看见（不等于被丢掉）。
    """
    seed_real_round(db_session, is_fixture=False, samples=("7001",))
    # 这条**没有**平台视频 ID，也没有可规范化出 ID 的链接 ⇒ 不可标识
    page = DiscoveryPage(
        status=DiscoveryStatus.OK, provider="douyin", provider_version="1.0.0",
        capability=DiscoveryCapability.SEARCH,
        items=[DiscoveryItem(platform="douyin", platform_video_id=None,
                             source_url=None, author_id="A9", author_name="某人",
                             title="没 ID 的残条目", matched_by=["kw:x"])],
    )
    round_row = store.create_round(db_session, queries=("x",), provider="douyin",
                                  provider_version="1.0.0", is_fixture=False)
    store.persist_pages(db_session, pages={"search": page}, round_row=round_row)
    db_session.commit()

    from app.models import DiscoveryCandidate
    from sqlalchemy import select

    bad = db_session.scalars(select(DiscoveryCandidate).where(
        DiscoveryCandidate.quarantined.is_(True))).first()
    assert bad is not None, "无身份条目必须落库（保留可见）"
    assert bad.platform_video_id is None
    assert bad.local_fingerprint, "无身份的行靠本地指纹兜底唯一性"
    db_session.commit()

    default = client.get("/api/v1/discovery/candidates").json()
    assert default["pool"]["quarantined"] == 1
    assert all(not i["quarantined"] for i in default["items"])

    shown = client.get("/api/v1/discovery/candidates",
                       params={"include_quarantined": True}).json()
    assert any(i["quarantined"] for i in shown["items"]), "显式开关必须能取回"


def test_candidate_detail_shows_score_and_coverage_side_by_side(client, db_session):
    """T14："页面同时显示分数和覆盖率"。

    归一化分不能与覆盖率互相顶替：只知前三项全分的样本归一化也是 100，
    但覆盖只有 30%，不能进高置信优先池。
    """
    from sqlalchemy import select
    from app.models import DiscoveryCandidate

    seed_real_round(db_session, is_fixture=False, samples=("7001",))
    row = db_session.scalars(select(DiscoveryCandidate)).first()
    row.adaptation = {"normalized_score": 100, "raw_score": 70}
    row.coverage = {"requested": 10, "received": 7, "coverage_ratio": 0.7}
    row.explainability = {"why": ["命中关键词：男士项链 佩戴"],
                          "missing_evidence": ["play_count"],
                          "sample_kind": "HOT_CANDIDATE"}
    row.tier = "INSUFFICIENT_COVERAGE"
    db_session.commit()

    body = client.get(f"/api/v1/discovery/candidates/{row.id}").json()
    assert body["adaptation"]["normalized_score"] == 100
    assert body["coverage"]["coverage_ratio"] == 0.7
    assert body["why_recommended"] == ["命中关键词：男士项链 佩戴"]
    assert body["missing_evidence"] == ["play_count"]
    assert body["sample_kind"] == "HOT_CANDIDATE"
    assert body["tier"] == "INSUFFICIENT_COVERAGE"
    assert body["occurrences"], "命中记录要能追到来源"
    assert body["metrics"]["play_count"] is None, "未知是 null，不是 0"


def test_unknown_metric_is_null_not_zero(client, db_session):
    """契约 §5："未知不是零"。"""
    from sqlalchemy import select
    from app.models import DiscoveryCandidate

    seed_real_round(db_session, is_fixture=False, samples=("7001",))
    row = db_session.scalars(select(DiscoveryCandidate)).first()
    assert row.play_count is None
    db_session.commit()

    body = client.get(f"/api/v1/discovery/candidates/{row.id}").json()
    m = body["metrics"]
    assert m["play_count"] is None and m["share_count"] is None


# ============================================================ 人工反馈（D-04）


def _one_candidate(db_session):
    from sqlalchemy import select
    from app.models import DiscoveryCandidate

    seed_real_round(db_session, is_fixture=False, samples=("7001",))
    return db_session.scalars(select(DiscoveryCandidate)).first()


def test_feedback_response_matches_detail_payload(client, db_session):
    """「提交反馈」的回报体必须与 GET 详情**同形**。

    前端拿到回报体是**整体替换**详情状态的。实测缺陷（2026-10-01 点测目视截图）：
    GET 详情传了 `with_occurrences=True`，POST 反馈却只传 `with_feedback=True`
    ⇒ 回报体里没有 `occurrences` 键 ⇒ 前端 `?? []` 兜成空数组 ⇒
    提交反馈后界面把刚还在的 1 条命中记录显示成「没有命中记录。」，
    而数据库里那条好好的 —— 症状是"反馈把历史抹了"，真因是两处各写各的开关。
    这里断言两条路径的键集合与命中记录都一致，而不是只断言某个字段存在。
    """
    row = _one_candidate(db_session)
    detail = client.get(f"/api/v1/discovery/candidates/{row.id}").json()
    resp = client.post(f"/api/v1/discovery/candidates/{row.id}/feedback",
                       json={"kind": "KEEP", "person": "业主", "reason": "对标品类"})
    assert resp.status_code == 200
    back = resp.json()["candidate"]
    assert set(back) == set(detail), (
        f"回报体与详情键集合不一致，缺 {sorted(set(detail) - set(back))}、"
        f"多 {sorted(set(back) - set(detail))}")
    # 「有 occurrences 键」还不够：要**内容**一致（空跑断言防不住这条）
    assert back["occurrences"] == detail["occurrences"] != [], (
        f"回报体里的命中记录必须与详情一致且非空："
        f"detail={len(detail['occurrences'])} 回报={len(back['occurrences'])}")
    # 反馈本身是追加的：回报体里能立刻看到，且历史没被覆盖
    assert [f["kind"] for f in back["feedback"]] == ["KEEP"]


def test_feedback_requires_a_reason(client, db_session):
    """D-04："收藏/拒绝记录理由"。没有理由的拒绝无法复盘。"""
    row = _one_candidate(db_session)
    resp = client.post(f"/api/v1/discovery/candidates/{row.id}/feedback",
                       json={"kind": "IRRELEVANT", "person": "业主", "reason": "  "})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "REASON_REQUIRED"


def test_feedback_rejects_unknown_kind(client, db_session):
    """反馈类型是白名单：写进去没人认得的类型等于丢数据。"""
    row = _one_candidate(db_session)
    resp = client.post(f"/api/v1/discovery/candidates/{row.id}/feedback",
                       json={"kind": "MAYBE_LATER", "person": "业主", "reason": "再说"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "UNKNOWN_FEEDBACK_KIND"


def test_feedback_is_appended_not_overwritten(client, db_session):
    """"先收藏、后否掉"的顺序本身就是判断依据，覆盖会让它消失。"""
    row = _one_candidate(db_session)
    client.post(f"/api/v1/discovery/candidates/{row.id}/feedback",
                json={"kind": "KEEP", "person": "业主", "reason": "结构好"})
    client.post(f"/api/v1/discovery/candidates/{row.id}/feedback",
                json={"kind": "IRRELEVANT", "person": "业主", "reason": "品类偏了"})

    body = client.get(f"/api/v1/discovery/candidates/{row.id}").json()
    kinds = [f["kind"] for f in body["feedback"]]
    assert sorted(kinds) == ["IRRELEVANT", "KEEP"], "两条都要在，不能只留最后一条"
    assert body["status"] == "REJECTED", "现状跟随最近一次反馈"


def test_feedback_does_not_change_scoring_weights(client, db_session):
    """P3.2："仅调整可审阅的偏好候选，不立即训练黑箱评分"。

    反馈只能改**现状**。它不得改写适配分/覆盖率这类评分产物 ——
    否则"人工点几下"就等于偷偷重训了评分。
    """
    row = _one_candidate(db_session)
    before = (row.adaptation, row.coverage, row.tier)
    resp = client.post(f"/api/v1/discovery/candidates/{row.id}/feedback",
                       json={"kind": "KEEP", "person": "业主", "reason": "好"})
    assert resp.json()["note"] == "反馈已追加；评分权重未被本次反馈改动"

    db_session.expire_all()
    after = (row.adaptation, row.coverage, row.tier)
    assert after == before


# ============================================================ 轮次


def test_rounds_expose_fixture_flag(client, db_session):
    """夹具轮次不能混进自动发现的证据里，界面必须能一眼分开。"""
    seed_real_round(db_session, is_fixture=True, samples=("8001",))
    seed_real_round(db_session, is_fixture=False, samples=("8002",))

    body = client.get("/api/v1/discovery/rounds").json()
    assert body["count"] == 2
    assert {r["is_fixture"] for r in body["items"]} == {True, False}
    assert body["evidence"]["rounds_with_real_samples"] == 1

    only_real = client.get("/api/v1/discovery/rounds",
                           params={"is_fixture": False}).json()
    assert only_real["count"] == 1


def test_missing_candidate_is_404_not_400(client):
    """界面要能分清"我传错了"和"它没了"。"""
    assert client.get("/api/v1/discovery/candidates/nope").status_code == 404
    assert client.get("/api/v1/discovery/rounds/nope").status_code == 404


# ============================================================ 命名空间守卫


def test_discovery_namespace_write_endpoints_are_only_feedback_and_channels():
    """``/api/v1/discovery`` 的写入口只有两个，且都**不碰源**。

    加这道守卫是因为这个命名空间里迟早会有人想顺手塞一个"跑一轮发现"或
    "改评分权重"的接口 —— 前者是分钟级重活（必须由任务驱动），后者违反
    P3.2"不立即训练黑箱评分"。两者都不该出现在这里。
    """
    spec = app.openapi()
    write_methods = {"post", "put", "patch", "delete"}
    writes: list[str] = []
    for path, operations in spec["paths"].items():
        if not path.startswith("/api/v1/discovery"):
            continue
        if set(operations) & write_methods:
            writes.append(path)
    assert writes == [
        "/api/v1/discovery/channels",
        "/api/v1/discovery/candidates/{candidate_id}/feedback",
    ], writes


def test_field_coverage_ratio_is_derived_on_the_production_path(client, db_session):
    """字段覆盖率必须**在生产路径上真的算得出来**。

    实测缺陷：``candidate_view`` 原来只读 ``coverage["coverage_ratio"]``，
    而 ``round.py`` 从不往 ``coverage`` 里写这个键（它写的是
    ``explainability.coverage_ratio``）⇒ 该字段在生产路径上**恒为 null**，
    界面会一直渲染「—」，没有任何测试会失败。原来那条用例手工塞了
    ``coverage_ratio``，恰好把这个缺口遮住了。
    """
    from sqlalchemy import select
    from app.models import DiscoveryCandidate

    seed_real_round(db_session, is_fixture=False, samples=("7001",))
    row = db_session.scalars(select(DiscoveryCandidate)).first()
    # 只写生产过程真的会写的键 —— 不塞 coverage_ratio
    row.coverage = {"requested": 10, "received": 7,
                    "missing_fields": ["play_count"],
                    "adaptation_coverage": 60.0,
                    "unknown_dimensions": ["play_count", "duration_ms"]}
    db_session.commit()

    body = client.get(f"/api/v1/discovery/candidates/{row.id}").json()
    assert body["coverage_ratio"] == 0.7, "要由 received/requested 现算"
    assert body["adaptation_coverage"] == 60.0, "适配覆盖率是另一个数，独立暴露"
    assert body["unknown_dimensions"] == ["play_count", "duration_ms"]


def test_field_coverage_ratio_is_null_when_there_is_nothing_to_measure(client, db_session):
    """没有任何可统计样本时返回 ``null``，**不能**返回 0。

    返回 0 会让界面显示「覆盖率 0%」，读起来像「拿到了但全缺」；
    事实是「没有视频样本，无从统计」（两者对应的处置完全不同）。
    """
    from sqlalchemy import select
    from app.models import DiscoveryCandidate

    seed_real_round(db_session, is_fixture=False, samples=("7001",))
    row = db_session.scalars(select(DiscoveryCandidate)).first()
    row.coverage = {"requested": 0, "received": 0, "missing_fields": ["like_count"]}
    db_session.commit()

    body = client.get(f"/api/v1/discovery/candidates/{row.id}").json()
    assert body["coverage_ratio"] is None


def test_channels_endpoint_shape_matches_health_payload(client, db_session):
    """``/channels`` 与 ``/health.channels`` 必须是**同一个形状**。

    实测缺陷：两条路径各自拼回报体，``/channels`` 用 ``items``、
    ``/health`` 用 ``channels``。前端按 ``items`` 读不到东西 →
    渲染时访问 ``undefined.length`` 抛错 → **整页白屏**
    （2026-10-01 点测：4 张截图 MD5 完全相同，全是空白页）。
    这是 P2「同一语义的回报体各写各的，必有一处漏字段」的同类问题，
    所以不只修调用方，而是让两条路径共用同一个构造器并断言相等。
    """
    store.upsert_channel(db_session, kind="AUTHOR", provider="douyin",
                         display_name="已接通", account_id="acc-1")
    store.upsert_channel(db_session, kind="AUTHOR", provider="douyin",
                         display_name="只有名字")
    db_session.commit()

    direct = client.get("/api/v1/discovery/channels").json()
    inside = client.get("/api/v1/discovery/health").json()["channels"]
    assert direct == inside, "两条路径的来源清单形状/取值必须完全一致"
    assert set(direct) == {"channels", "runnable", "not_configured",
                           "halted", "decision"}, sorted(direct)
    assert direct["channels"], "清单本身不能是空的（空列表会让上面的断言空跑）"
