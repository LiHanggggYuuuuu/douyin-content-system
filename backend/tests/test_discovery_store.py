"""P3 批次 3 测试：候选池落库（T13 / T14 + 契约 §5、D-04）。

组织原则与 P3 其他测试一致：**每条用例对应验收原文里的一句话**，断言落在
"能被证伪的事实"上，而不是"代码里有个常量"。

这里刻意用 ``DiscoveryItem`` 直接构造条目（不经 ``parse_aweme``）：
本文件验证的是**落库语义**，用平台载荷反而会把"解析对不对"混进来。
"""
from __future__ import annotations

import pytest

# 复用 P2.2 的建表夹具（bootstrap 建全量表），并清理发现相关表
from p22_fixtures import _ensure_schema, db_session  # noqa: F401

from app.services.discovery import store
from app.services.discovery.contracts import (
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


# ============================================================ 构造工具


def item(video_id: str | None, *, platform: str = "douyin", title: str = "示例",
         author_id: str = "A1", matched_by: tuple[str, ...] = ("kw:项链",),
         likes: int | None = 100, non_video: bool = False,
         source_url: str | None = None) -> DiscoveryItem:
    return DiscoveryItem(
        platform=platform,
        platform_video_id=video_id,
        source_url=source_url or (f"https://www.douyin.com/video/{video_id}"
                                  if video_id else None),
        author_id=author_id,
        author_name="作者",
        title=title,
        like_count=likes,
        matched_by=list(matched_by),
        non_video=non_video,
    )


def page(items, *, status=DiscoveryStatus.OK,
         capability=DiscoveryCapability.SEARCH) -> DiscoveryPage:
    return DiscoveryPage(
        status=status, provider="douyin", provider_version="1.0.0",
        capability=capability, items=list(items),
    )


def run_round(session, pages, *, is_fixture=False, queries=("项链",)):
    row = store.create_round(session, queries=queries, provider="douyin",
                             provider_version="1.0.0", is_fixture=is_fixture)
    return row, store.persist_pages(session, pages=pages, round_row=row)


# ============================================================ 去重与去重后计数


def test_same_video_from_two_channels_is_one_candidate(db_session):
    """D-04：**重复发现增加来源记录与指标快照，不增加独立样本数**。

    同一视频被搜索与对标账号各命中一次 → 候选 1 行、命中记录 2 行，
    且两条命中原因都要留下（T13「保留所有命中原因」）。
    """
    _, out = run_round(db_session, {
        "search": page([item("V1", matched_by=("kw:项链",))]),
        "author": page([item("V1", matched_by=("author:Feu",))]),
    })

    assert out.new_candidates == 1
    assert out.updated_candidates == 1
    assert out.occurrences_added == 2
    assert out.duplicate_hits == 1

    rows = store.list_candidates(db_session)
    assert len(rows) == 1, "候选只有一行"
    assert rows[0].occurrence_count == 2
    assert sorted(rows[0].matched_by) == ["author:Feu", "kw:项链"], \
        "命中原因取并集，不因去重而丢"
    assert out.independent_sample_count == 1


def test_same_video_id_on_two_platforms_is_not_merged(db_session):
    """T13：**按平台内视频 ID 去重，跨平台不合并**。

    只用视频 ID 字符串会把两个平台的视频错当成同一条。
    """
    _, out = run_round(db_session, {
        "search": page([
            item("V9", platform="douyin"),
            item("V9", platform="other"),
        ]),
    })
    assert out.new_candidates == 2
    assert len({(r.platform, r.platform_video_id)
                for r in store.list_candidates(db_session)}) == 2


def test_second_round_does_not_create_a_new_sample(db_session):
    """再跑一轮同样的结果：候选数不变，命中记录再 +1。"""
    run_round(db_session, {"search": page([item("V1")])})
    _, out2 = run_round(db_session, {"search": page([item("V1")])})

    assert out2.new_candidates == 0
    assert out2.updated_candidates == 1
    assert out2.independent_sample_count == 1, "重复发现不增加独立样本数"
    assert store.list_candidates(db_session)[0].occurrence_count == 2


# ============================================================ 未知不是 0


def test_unknown_metrics_stay_null_not_zero(db_session):
    """契约 §5：未知写 NULL，**不补 0**。补 0 会把"没取到"混进"表现差"。"""
    run_round(db_session, {"search": page([item("V1", likes=None)])})
    row = store.list_candidates(db_session)[0]
    assert row.like_count is None
    assert row.comment_count is None


def test_later_round_fills_missing_but_never_overwrites(db_session):
    """后续轮次取到了值 → 补上；取不到 → **不得抹掉已有值**。

    抹掉会把"上次取到了、这次没取到"变成"从来没有过"。
    """
    run_round(db_session, {"search": page([item("V1", likes=None)])})
    run_round(db_session, {"search": page([item("V1", likes=777)])})
    assert store.list_candidates(db_session)[0].like_count == 777

    run_round(db_session, {"search": page([item("V1", likes=None)])})
    assert store.list_candidates(db_session)[0].like_count == 777, \
        "这一轮没取到，不能把上一轮的数字抹成 NULL"


# ============================================================ 空与失败


def test_non_ok_page_does_not_enter_the_pool(db_session):
    """T11：把"没取到"当成"取到空"，会让下游以为这条查询确认了"没有需求"。"""
    for status in (DiscoveryStatus.UNKNOWN_EMPTY, DiscoveryStatus.NETWORK_ERROR,
                   DiscoveryStatus.ACCESS_LIMITED):
        db_session.query(store.DiscoveryCandidate).delete()
        _, out = run_round(db_session, {"search": page([item("V1")], status=status)})
        assert out.new_candidates == 0, f"{status.value} 不该进候选池"
        assert store.list_candidates(db_session) == []


# ============================================================ 非视频与隔离


def test_non_video_nodes_are_counted_but_never_become_candidates(db_session):
    """搜索卡片不是候选。建成"无身份候选"会让"来源给了多少可用视频"失真。"""
    _, out = run_round(db_session, {
        "search": page([item("V1"), item(None, non_video=True, title="热搜卡")]),
    })
    assert out.non_video_nodes == 1
    assert out.new_candidates == 1
    assert [r.platform_video_id for r in store.list_candidates(db_session)] == ["V1"]


def test_unidentifiable_video_is_kept_visible_with_a_reason(db_session):
    """契约 §5：无法标识的条目**不丢弃**，保留可见 + 记原因。"""
    _, out = run_round(db_session, {"search": page([item(None, title="残缺条目")])})
    assert out.quarantined_new == 1

    rows = store.list_candidates(db_session, include_quarantined=True)
    assert len(rows) == 1
    assert rows[0].quarantined is True
    assert rows[0].quarantine_reason == "NO_IDENTITY"
    assert rows[0].local_fingerprint, "无法标识时必须落本地指纹"


def test_same_broken_entry_next_round_reuses_the_row(db_session):
    """同一残缺条目下一轮**复用同一行**，不每轮各插一行。

    没有这条，候选池会被同一堆取不到 ID 的垃圾一轮一轮撑大。
    """
    run_round(db_session, {"search": page([item(None, title="残缺条目")])})
    _, out2 = run_round(db_session, {"search": page([item(None, title="残缺条目")])})

    assert out2.quarantined_new == 0
    assert out2.quarantined_merged == 1
    rows = store.list_candidates(db_session, include_quarantined=True)
    assert len(rows) == 1
    assert rows[0].occurrence_count == 2


def test_quarantined_rows_are_hidden_by_default_but_retrievable(db_session):
    """隔离行默认不出现在候选列表里（免得被当成可用来源），但必须取得回。"""
    run_round(db_session, {
        "search": page([item("V1"), item(None, title="残缺条目")]),
    })
    assert len(store.list_candidates(db_session)) == 1
    assert len(store.list_candidates(db_session, include_quarantined=True)) == 2

    stats = store.pool_stats(db_session)
    assert stats.total == 2 and stats.quarantined == 1 and stats.identifiable == 1


def test_fixture_round_is_marked_on_every_row_it_writes(db_session):
    """夹具必须可识别：判定"自动发现可用"时要能把它排除掉。"""
    row, out = run_round(db_session, {"search": page([item("V1")])},
                         is_fixture=True)
    assert row.is_fixture is True
    occ = store.list_occurrences(db_session, store.list_candidates(db_session)[0].id)
    assert occ and all(o.is_fixture for o in occ)


# ============================================================ 反馈


def test_feedback_requires_reason_and_person(db_session):
    """D-04：反馈要"记录人和理由"。没有理由的拒绝无法复盘。"""
    run_round(db_session, {"search": page([item("V1")])})
    cid = store.list_candidates(db_session)[0].id

    with pytest.raises(store.StoreError) as e1:
        store.add_feedback(db_session, candidate_id=cid, kind="IRRELEVANT",
                           person="张三", reason="   ")
    assert e1.value.code == "REASON_REQUIRED"

    with pytest.raises(store.StoreError) as e2:
        store.add_feedback(db_session, candidate_id=cid, kind="IRRELEVANT",
                           person="", reason="不相关")
    assert e2.value.code == "PERSON_REQUIRED"

    with pytest.raises(store.StoreError) as e3:
        store.add_feedback(db_session, candidate_id=cid, kind="WHATEVER",
                           person="张三", reason="不相关")
    assert e3.value.code == "UNKNOWN_FEEDBACK_KIND"


def test_feedback_is_append_only(db_session):
    """反馈是**追加**的事件记录，不覆盖历史：改主意也要留着上一次的判断。"""
    run_round(db_session, {"search": page([item("V1")])})
    cid = store.list_candidates(db_session)[0].id
    store.add_feedback(db_session, candidate_id=cid, kind="KEEP",
                       person="张三", reason="适合拍")
    store.add_feedback(db_session, candidate_id=cid, kind="IRRELEVANT",
                       person="李四", reason="跑题了")
    assert len(store.list_feedback(db_session, cid)) == 2


def test_status_change_rejects_unknown_values(db_session):
    run_round(db_session, {"search": page([item("V1")])})
    cid = store.list_candidates(db_session)[0].id
    assert store.set_status(db_session, candidate_id=cid, status="KEPT").status == "KEPT"
    with pytest.raises(store.StoreError) as e:
        store.set_status(db_session, candidate_id=cid, status="MAYBE_LATER")
    assert e.value.code == "UNKNOWN_STATUS"


def test_round_summary_numbers_come_from_the_database(db_session):
    """轮次上的计数必须**从库里数**，不能用"本轮新增"累加器。

    用累加器会把已存在的行算成新样本，报出一个比实际大的数字。
    """
    run_round(db_session, {"search": page([item("V1")])})
    row, out = run_round(db_session, {"search": page([item("V1"), item("V2")])})
    assert row.discovered_count == 2, "库里一共 2 个候选"
    assert row.independent_sample_count == 2
    assert out.new_candidates == 1, "本轮只新增 1 个"
