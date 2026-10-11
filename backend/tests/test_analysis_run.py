"""P8 批次 1：分析运行 —— 程序算数、模型只解释（PRD §12 L-01/L-02；契约 §3；验收 **T31**）。

T31 原文逐条对应本文件的哪一组（**判据取自矩阵原文**，不是取自实现）：

| T31 原文 | 本文件 |
|---|---|
| 「分别提供 4 和 5 条同口径成熟发布」 | ``test_t31_four_is_observation`` / ``test_t31_five_is_candidate`` |
| 「4 条仅观察」 | ``test_t31_four_is_observation`` |
| 「5 条可提行动候选但不称统计显著」 | ``test_t31_five_is_candidate``（并断言"显著"在取值域里根本不存在） |
| 「混入不同商品/账号/投放类型」→「不可比样本不混算」 | ``test_t31_incomparable_not_mixed`` |
| 「及缺窗口样本」→「剔除原因可见」 | ``test_t31_missing_window_reason_visible`` |
| 「模型的数值与程序结果一致」 | ``test_t31_model_number_not_in_program_is_caught`` |
| 「结论关联证据」 | ``test_t31_evidence_refs_are_program_generated`` |
| 「不称统计显著 / 不从点赞推断销量或因果」 | ``test_t31_forbidden_claims_are_flagged`` |
| （L-02）「率指标同时显示总分子/总分母；缺原始分子分母则不汇总成加权率」 | ``test_t31_rate_needs_both_operands`` |
| （§14）「并列取平均排名」 | ``test_percentile_ties_take_average_rank`` |
| （§14）「n 不足 20 不用于高互动候选标签」 | ``test_high_engagement_label_requires_twenty`` |

另有：契约 §3「**冻结输入，重跑生成独立运行**」、数据库层"显著写不进去"的**反向对照**、
以及 HTTP 层（``POST /api/v1/analyses`` 返回 job）。

三层都测：纯函数（``percentile_table``/``audit_numbers``/``compute_stats``）、
服务层（``run_analysis``）、HTTP 层。**除模型解释外不打桩**；解释用**注入的假 explainer**，
因此本文件**不发网络请求**。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.main import app
from app.models import AnalysisRun, MetricSnapshot, Publication, VideoOut

from app.services import analysis_run as AR

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

#: 本模块要清的库表（快照 → 发布 → 成片；analysis_runs 独立）。
_P8_TABLES = ("analysis_runs", "metric_snapshots", "publications", "video_outs")

#: 发布基准时刻。所有截止时间都由它加偏移得到 —— **不写绝对值**，免得把某个具体日期当判据。
PUB_AT = datetime(2026, 9, 1, 12, 0, 0)
#: 24h 窗口：目标 = 发布 + 24h，容差 6h ⇒ 截止落在 [+24h, +30h] 才算命中。
WINDOW = "24h"
#: 默认同口径三元组 —— 4/5 条"同口径"样本共用它。
SAME = {"aggregation": "cumulative", "definition_version": "v1",
        "traffic_type": "organic"}


@pytest.fixture(autouse=True)
def clean_p8_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _P8_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


# ================================================================ 造数
def _make_publication(db, *, account_id="acc-1", product=None, traffic_type="organic",
                      platform_video_id=None, render_id=None) -> Publication:
    """建一条发布（含它依赖的 ``video_outs`` 行）。"""
    if render_id is None:
        vo = VideoOut(status="已发布")
        db.add(vo)
        db.flush()
        render_id = vo.id
    pub = Publication(
        id=str(uuid.uuid4()), render_id=render_id, file_hash="a" * 64,
        platform="douyin", account_id=account_id,
        platform_video_id=platform_video_id or uuid.uuid4().hex,
        published_at=PUB_AT,
        product_mapping=product if product is not None else {"product_id": "P-1"},
        price_context={"price_fen": 9900},
        traffic_type=traffic_type, status="PUBLISHED",
    )
    db.add(pub)
    db.flush()
    return pub


def _make_snapshot(db, pub: Publication, *, offset_hours=25.0, aggregation=None,
                   definition_version=None, traffic_type=None, source="platform_csv",
                   **metrics) -> MetricSnapshot:
    """建一条落在窗口内的快照（默认 +25h，命中 24h 窗）。"""
    snap = MetricSnapshot(
        id=str(uuid.uuid4()), publication_id=pub.id, scope="publication",
        source=source, observed_at=PUB_AT + timedelta(hours=offset_hours + 1),
        source_cutoff_at=PUB_AT + timedelta(hours=offset_hours),
        aggregation=aggregation or SAME["aggregation"],
        definition_version=definition_version or SAME["definition_version"],
        traffic_type=traffic_type or SAME["traffic_type"],
        revision=1,
        **metrics,
    )
    db.add(snap)
    db.flush()
    return snap


def _cohort(db, n: int, *, start=0, **snapshot_metrics):
    """造 ``n`` 条**完全同口径**的成熟发布（各一条窗口快照）。

    指标默认给"点赞/播放"，便于像 §14 那样算分位数；可用 ``snapshot_metrics`` 覆盖。
    """
    pubs = []
    for i in range(n):
        pub = _make_publication(db, product={"product_id": "P-1"},
                                platform_video_id=f"vid-{start + i}")
        metrics = {"plays": 1000 + i * 100, "likes": 50 + i * 5}
        metrics.update(snapshot_metrics)
        _make_snapshot(db, pub, **metrics)
        pubs.append(pub)
    db.commit()
    return pubs


def _fake_explainer(payload):
    """返回一个假的 explainer：忽略提示词，固定回 ``payload``。"""
    def _call(messages):
        assert messages and messages[0]["role"] == "system"
        return payload
    return _call


# ================================================================ T31：4 / 5 条闸门
def test_t31_four_is_observation(db_session):
    """T31「4 条仅观察」。"""
    pubs = _cohort(db_session, 4)
    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, with_explanation=False)
    assert run.stats["primary_n"] == 4
    assert run.verdict == "OBSERVATION"
    assert run.stats["groups"][0]["verdict"] == "OBSERVATION"


def test_t31_five_is_candidate(db_session):
    """T31「5 条可提行动候选**但不称统计显著**」。"""
    pubs = _cohort(db_session, 5)
    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, with_explanation=False)
    assert run.stats["primary_n"] == 5
    assert run.verdict == "ACTION_CANDIDATE"
    # 「不称显著」不是靠文案，是靠**取值域里没有这个词**。
    assert "SIGNIFICANT" not in AR.models.ANALYSIS_VERDICTS
    blob = AR.canonical_json(run.stats)
    assert "显著" not in blob and "SIGNIFICANT" not in blob


def test_t31_significant_verdict_is_rejected_by_db():
    """**反向对照**：把"显著"直接写进数据库必须被拒 —— 证明上面那条不是空断言。

    如果 ``ck_analysis_runs_verdict`` 被摘掉（或取值集合里偷偷放进 ``SIGNIFICANT``），
    本用例会红；而"只在服务层 if 拦"是拦不住绕过服务层的写入的。
    """
    from app.database import engine

    cols = ("id,dataset_hash,snapshot_ids,dataset,window,cohort_rule,stats,exclusions,"
            "verdict,model_status,analysis_version")

    def insert(rid: str, verdict: str) -> None:
        sql = (f"INSERT INTO analysis_runs ({cols}) VALUES "
               f"('{rid}','{'a' * 64}','[]','[]','{{}}','{{}}','{{}}','[]',"
               f"'{verdict}','SKIPPED','v')")
        with engine.begin() as conn:
            conn.exec_driver_sql(sql)

    with pytest.raises(IntegrityError):
        insert("x-bad", "SIGNIFICANT")
    # **正对照**：合法取值写得进去 —— 否则"全被拒"也可能只是"表根本写不进去"。
    insert("x-ok", "OBSERVATION")
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM analysis_runs WHERE id IN ('x-bad','x-ok')")


# ================================================================ T31：不可比 / 缺窗口
def test_t31_incomparable_not_mixed(db_session):
    """「混入不同商品/账号/投放类型」⇒ 不混算，且**剔除原因可见**。"""
    same = _cohort(db_session, 5)                       # 同口径 5 条
    other = _make_publication(db_session, account_id="acc-2",
                              product={"product_id": "P-9"},
                              platform_video_id="vid-other")
    _make_snapshot(db_session, other, plays=999, likes=99)
    db_session.commit()

    ids = [p.id for p in same] + [other.id]
    run = AR.run_analysis(db_session, publication_ids=ids, window=WINDOW,
                          with_explanation=False)

    # 主要组仍是那 5 条同口径的 —— 不同口径的**没有并进来**。
    assert run.stats["primary_n"] == 5
    assert run.verdict == "ACTION_CANDIDATE"
    assert other.id not in run.stats["groups"][0]["publication_ids"]
    # 它的统计**没丢**：自成一组。
    assert len(run.stats["groups"]) == 2
    # 而且**原因可见**（写明它属于哪一组、为什么不并入）。
    inc = [e for e in run.exclusions if e.get("reason") == AR.EX_NOT_COMPARABLE]
    assert inc and inc[0]["publication_id"] == other.id
    assert other.id not in AR.canonical_json(run.stats["groups"][0]["metrics"])


def test_t31_missing_window_reason_visible(db_session):
    """「缺窗口样本」⇒ 剔除原因可见（``MISSING_WINDOW``），且**不插值**。"""
    pubs = _cohort(db_session, 5)
    # 再建一条：只有 23h 的快照（24h 窗要求 [+24h,+30h]）⇒ 缺窗口。
    late = _make_publication(db_session, platform_video_id="vid-23h")
    _make_snapshot(db_session, late, offset_hours=23.0, plays=500, likes=20)
    db_session.commit()

    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs] + [late.id],
                          window=WINDOW, with_explanation=False)
    assert run.stats["primary_n"] == 5
    reasons = {e.get("publication_id"): e.get("reason") for e in run.exclusions}
    assert reasons.get(late.id) == AR.EX_MISSING_WINDOW
    # 不插值：那条 23h 的快照**没有**进任何分组。
    assert late.id not in AR.canonical_json(run.stats["groups"])


def test_t31_zero_and_null_are_told_apart(db_session):
    """承接 T29「0 与 null 分开」：明确 0 与未知，在分析面也不能糊成一样。"""
    pubs = _cohort(db_session, 5)
    zeroed = _make_publication(db_session, platform_video_id="vid-zero")
    _make_snapshot(db_session, zeroed, plays=0, likes=0)          # 明确 0
    unknown = _make_publication(db_session, platform_video_id="vid-null")
    _make_snapshot(db_session, unknown, likes=7)                  # plays 缺失 = 未知
    db_session.commit()

    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs] + [zeroed.id,
                                                                             unknown.id],
                          window=WINDOW, with_explanation=False)
    rate = run.stats["groups"][0]["metrics"]["like_play_ratio"]
    # 有样本缺分母 ⇒ **不出加权值**（不拿有效子集近似）。
    assert rate["status"] == "MISSING_DENOMINATOR"
    assert rate["value"] is None
    assert rate["missing_denominator_n"] == 1
    # "明确 0 播放"与"未知播放"是两回事：0 会被计入分母合计，未知不会。
    assert rate["denominator_total"] is None


# ================================================================ T31：模型只解释
def test_t31_model_number_not_in_program_is_caught(db_session):
    """「模型的数值与程序结果一致」—— 编造的数字必须被抓出来，且**不改变判定**。"""
    pubs = _cohort(db_session, 5)
    bad = _fake_explainer({"facts": ["累计点赞 1234567 次"], "hypotheses": [],
                           "actions": [], "limitations": []})
    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, explainer=bad)
    assert run.model_status == "FAILED"
    assert "1234567" in run.model_output["numeric_audit"]["unknown_numbers"]
    # ⚠️ **判定不受解释影响**：数值是程序算的，解释坏掉不改变样本充分性结论。
    assert run.verdict == "ACTION_CANDIDATE"


def test_t31_model_quoting_program_numbers_is_ok(db_session):
    """**正对照**：引用程序算出的数字 ⇒ ``OK``。

    没有这条，"上面那句 FAILED" 也可能只是"所有解释都失败"，什么也证明不了。
    """
    pubs = _cohort(db_session, 5)
    run0 = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                           window=WINDOW, with_explanation=False)
    likes = run0.stats["groups"][0]["metrics"]["likes"]
    good = _fake_explainer({
        "facts": [f"有效样本数 {likes['valid_n']} 条，点赞中位数 {likes['median']}，"
                  f"合计 {likes['total']}"],
        "hypotheses": ["开头节奏可能是差异来源（待验证）"],
        "actions": ["再积累同口径样本到 5 条以上再比较"],
        "limitations": ["本批不足以判断因果"],
    })
    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, explainer=good)
    assert run.model_status == "OK", run.model_output
    assert run.model_output["numeric_audit"]["unknown_numbers"] == []


def test_t31_forbidden_claims_are_flagged(db_session):
    """「不称统计显著」「不从点赞推断销量或因果」—— 护栏命中即 ``FAILED`` 并留痕。"""
    pubs = _cohort(db_session, 5)
    bad = _fake_explainer({"facts": ["本组样本显著提升"], "hypotheses": [],
                           "actions": ["该模板导致转化上升"], "limitations": []})
    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, explainer=bad)
    assert run.model_status == "FAILED"
    hits = {h["pattern"] for h in run.model_output["claim_audit"]["hits"]}
    assert "显著" in hits and "导致" in hits


def test_t31_evidence_refs_are_program_generated(db_session):
    """「结论关联证据」：证据引用由**程序**给，且指向本运行的样本与指标。"""
    pubs = _cohort(db_session, 5)
    good = _fake_explainer({"facts": ["观察"], "hypotheses": [], "actions": [],
                            "limitations": []})
    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, explainer=good)
    refs = run.model_output["evidence_refs"]
    assert refs["analysis_run_id"] == run.id
    assert set(refs["publication_ids"]) == {p.id for p in pubs}
    assert set(refs["sample_snapshot_ids"]) == set(run.snapshot_ids)
    assert "likes" in refs["metric_names"]


def test_model_unavailable_does_not_fail_the_run(db_session):
    """模型不可用 ⇒ ``NOT_EVALUATED``（**不是**分析失败）：数值照常产出。"""
    pubs = _cohort(db_session, 5)

    def boom(messages):
        raise RuntimeError("DEEPSEEK_API_KEY 未配置")

    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, explainer=boom)
    assert run.model_status == "NOT_EVALUATED"
    assert run.verdict == "ACTION_CANDIDATE"
    assert run.stats["primary_n"] == 5


# ================================================================ L-02 / §14 细节
def test_t31_rate_needs_both_operands(db_session):
    """L-02「率指标同时显示总分子/总分母」；齐备时必须给**加权**值（Σ/Σ，不是比率均值）。

    ⚠️ 造数刻意让**每条的比率都不相同**：``_cohort`` 的默认数据（``likes=50+5i`` /
    ``plays=1000+100i``）会让每条都恰好等于 0.05 ⇒ 加权值 == 简单平均，这条断言就退化成
    恒真的空断言（首次运行正是这样红的）。所以这里逐行给不同的分子/分母。
    """
    likes = [50, 100, 150, 200, 250]
    plays = [1000, 1100, 1200, 1300, 1400]
    pubs = []
    for i in range(5):
        pub = _make_publication(db_session, product={"product_id": "P-1"},
                                platform_video_id=f"vid-rate-{i}")
        _make_snapshot(db_session, pub, plays=plays[i], likes=likes[i])
        pubs.append(pub)
    db_session.commit()

    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, with_explanation=False)
    rate = run.stats["groups"][0]["metrics"]["like_play_ratio"]
    assert rate["status"] == "OK"
    assert rate["numerator_total"] == sum(likes)
    assert rate["denominator_total"] == sum(plays)
    assert rate["value"] == pytest.approx(sum(likes) / sum(plays))
    # 不是逐条比率的简单平均（L-02 与 T27 同一条纪律）。两者必须真的不同，否则本断言无效。
    simple_mean = sum(l / p for l, p in zip(likes, plays)) / 5
    assert rate["value"] != pytest.approx(simple_mean)


def test_percentile_ties_take_average_rank():
    """§14「排名从 1 开始，并列取平均排名；percentile=100×(rank−1)/(n−1)」。"""
    table = AR.percentile_table([10, 20, 20, 40])
    ranks = [t["rank"] for t in table]
    assert ranks == [1.0, 2.5, 2.5, 4.0]
    assert table[1]["percentile"] == pytest.approx(100 * (2.5 - 1) / 3)
    assert table[3]["percentile"] == pytest.approx(100.0)
    # n<2 时分母为 0 ⇒ 不编一个数出来。
    assert AR.percentile_table([5])[0]["percentile"] is None


def test_high_engagement_label_requires_twenty():
    """§14「n 不足 20 不用于高互动候选标签」。"""
    rows = [{"likes": i} for i in range(19)]
    assert AR._high_engagement_label(rows) == ""
    rows20 = [{"likes": i} for i in range(20)]
    assert AR._high_engagement_label(rows20) == "高互动候选"


def test_rate_without_raw_operands_is_not_aggregated():
    """L-02：缺原始分子分母 ⇒ **不合成加权率**；``completion_rate`` 是值型，不带分子分母。"""
    rows = [{"likes": 1, "plays": 10}, {"likes": None, "plays": 20}]
    st = AR._rate_stats(rows, "likes", "plays")
    assert st["status"] == "MISSING_NUMERATOR" and st["value"] is None
    st2 = AR._rate_stats([{"likes": 1, "plays": None}], "likes", "plays")
    assert st2["status"] == "MISSING_DENOMINATOR" and st2["value"] is None
    st3 = AR._rate_stats([{"likes": None, "plays": None}], "likes", "plays")
    assert st3["status"] == "MISSING_BOTH"


def test_value_only_rate_is_median_only(db_session):
    """``completion_rate`` 没有原始分子分母 ⇒ 标 ``median_only``，不冒充加权率。"""
    pubs = _cohort(db_session, 5, completion_rate=0.4)
    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, with_explanation=False)
    cr = run.stats["groups"][0]["metrics"]["completion_rate"]
    assert cr["aggregation"] == "median_only"
    assert "numerator_total" not in cr


# ================================================================ 契约 §3：冻结 / 重跑
def test_rerun_creates_independent_run_with_same_hash(db_session):
    """契约 §3「**冻结输入，重跑生成独立运行**」。"""
    pubs = _cohort(db_session, 5)
    ids = [p.id for p in pubs]
    a = AR.run_analysis(db_session, publication_ids=ids, window=WINDOW,
                        with_explanation=False)
    b = AR.run_analysis(db_session, publication_ids=ids, window=WINDOW,
                        with_explanation=False)
    assert a.id != b.id                       # 独立运行
    assert a.dataset_hash == b.dataset_hash   # 同输入同哈希
    assert db_session.query(AnalysisRun).count() == 2   # 旧运行没被覆盖


def test_revision_changes_dataset_hash(db_session):
    """「冻结输入」的判据：输入变了，哈希就得变（不能只存 id —— 修订后 id 不变）。"""
    pubs = _cohort(db_session, 5)
    ids = [p.id for p in pubs]
    a = AR.run_analysis(db_session, publication_ids=ids, window=WINDOW,
                        with_explanation=False)
    snap = db_session.query(MetricSnapshot).filter(
        MetricSnapshot.publication_id == ids[0]).one()
    snap.likes = snap.likes + 1000        # 同 id、同业务键，只是数值被修订
    db_session.commit()
    b = AR.run_analysis(db_session, publication_ids=ids, window=WINDOW,
                        with_explanation=False)
    assert a.dataset_hash != b.dataset_hash
    assert a.snapshot_ids == b.snapshot_ids   # 指针没变，值变了 ⇒ 哈希必须变


def test_window_selection_reuses_metric_snapshot_code(db_session):
    """窗口选择必须与 T27/T29 **同一份代码**：把 23h 的样本也算进 window 就说明分叉了。"""
    pubs = _cohort(db_session, 5)
    only_late = _make_publication(db_session, platform_video_id="vid-31h")
    _make_snapshot(db_session, only_late, offset_hours=31.0, plays=10, likes=1)  # >30h
    db_session.commit()
    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs] + [only_late.id],
                          window=WINDOW, with_explanation=False)
    reasons = {e.get("publication_id"): e.get("reason") for e in run.exclusions}
    assert reasons.get(only_late.id) == AR.EX_MISSING_WINDOW


# ================================================================ HTTP 层
def test_post_analyses_returns_job(client, db_session):
    """契约 §11：``POST /analyses`` **返回 job**（不是分析结果）。"""
    pubs = _cohort(db_session, 5)
    resp = client.post("/api/v1/analyses", json={
        "window": WINDOW, "publication_ids": [p.id for p in pubs],
    })
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["ok"] is True and body["job_id"]
    assert body["poll"] == f"/api/v1/jobs/{body['job_id']}"


def test_post_analyses_rejects_unknown_window(client, db_session):
    pubs = _cohort(db_session, 5)
    resp = client.post("/api/v1/analyses", json={
        "window": "48h", "publication_ids": [p.id for p in pubs]})
    assert resp.status_code == 422
    assert "48h" in resp.text


def test_get_analysis_404_for_unknown_run(client):
    resp = client.get("/api/v1/analyses/does-not-exist")
    assert resp.status_code == 404


def test_list_analyses_includes_the_run(client, db_session):
    pubs = _cohort(db_session, 5)
    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, with_explanation=False)
    resp = client.get("/api/v1/analyses")
    assert resp.status_code == 200
    ids = [r["id"] for r in resp.json()["items"]]
    assert run.id in ids
    detail = client.get(f"/api/v1/analyses/{run.id}")
    assert detail.status_code == 200
    assert detail.json()["run"]["verdict"] == "ACTION_CANDIDATE"


def test_unknown_publication_is_a_clear_error(db_session):
    with pytest.raises(AR.AnalysisError) as exc:
        AR.run_analysis(db_session, publication_ids=["nope"], window=WINDOW,
                        with_explanation=False)
    assert exc.value.code == "NOT_FOUND"


def test_analysis_run_table_registered_as_non_legacy():
    """夹具登记检查：**新增纯表必须登记** ``NON_LEGACY_TABLES``（P7 批 1 的教训）。

    不登记就会被静默造出一张形状错误的"遗留库"，而所有迁移用例照常全绿。
    """
    import legacy_db

    assert "analysis_runs" in legacy_db.NON_LEGACY_TABLES
    # 也确认夹具自校验真的会抓未登记的表（而不是恰好"没报错"）。
    created = {"analysis_runs", "definitely_not_registered"}
    uncovered = created - set(legacy_db.LEGACY_TABLES) - set(legacy_db.NON_LEGACY_TABLES)
    assert uncovered == {"definitely_not_registered"}


def test_dataset_hash_is_stable_across_input_order(db_session):
    """输入顺序不影响哈希（否则"同输入"要看调用方心情）。"""
    pubs = _cohort(db_session, 5)
    ids = [p.id for p in pubs]
    a = AR.freeze_dataset(db_session, publication_ids=ids, window=WINDOW)
    b = AR.freeze_dataset(db_session, publication_ids=list(reversed(ids)), window=WINDOW)
    assert AR.dataset_hash(a["dataset"]) == AR.dataset_hash(b["dataset"])


def test_snapshot_ids_sorted_in_dataset(db_session):
    pubs = _cohort(db_session, 5)
    frozen = AR.freeze_dataset(db_session, publication_ids=[p.id for p in pubs],
                               window=WINDOW)
    assert frozen["snapshot_ids"] == sorted(frozen["snapshot_ids"])
    assert len(frozen["dataset"]) == 5


def test_display_differences_are_shown_not_excluded(db_session):
    """L-02「价格…要展示差异」：价格不同 ⇒ 进 ``differences``，**不因此剔除**。"""
    pubs = _cohort(db_session, 5)
    snap = db_session.query(MetricSnapshot).first()
    pub = db_session.get(Publication, snap.publication_id)
    pub.price_context = {"price_fen": 12300}
    db_session.commit()
    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window=WINDOW, with_explanation=False)
    assert run.stats["primary_n"] == 5                     # 没被剔除
    diffs = run.stats["groups"][0]["differences"]
    assert "price_context" in diffs and len(diffs["price_context"]) == 2


def test_audit_numbers_catches_fabrication_directly():
    """数值审计的**直接**反向对照（不经过模型）：编造的数一定进 unknown。"""
    stats = {"groups": [{"n": 5, "sample_snapshot_ids": ["a"],
                         "metrics": {"likes": {"median": 12.0, "total": 60}}}]}
    ok = AR.audit_numbers("中位数 12，合计 60，样本 5", stats)
    assert ok["ok"] and ok["unknown_numbers"] == []
    bad = AR.audit_numbers("中位数 12，转化率高达 37%", stats)
    assert not bad["ok"] and "37%" in bad["unknown_numbers"]


def test_prompt_given_numbers_are_allowed_but_fabrication_is_not():
    """允许集合 = **程序实际喂给模型的数字**；放宽它**不能**让审计变空。

    真链路实测：模型合规复述提示词里给过的 ``acc-1`` / ``P-1`` / ``24h`` /
    ``{"price_fen":9900}``，却被判 ``unknown=['1','1','24','9900',...]`` ⇒ 运行落
    ``FAILED``。根因是只按结构遍历 ``stats``，取不到**包在字符串里**的数字。
    本条把两边都钉住：给过的必须放过，没给过的必须拦住。
    """
    stats = {"groups": [{"n": 5, "sample_snapshot_ids": ["a"],
                         "metrics": {"likes": {"median": 12.0, "total": 60}}}]}
    prompt = AR.canonical_json({
        "window": "24h",
        "groups": stats["groups"],
        "differences": {"price_context": ['{"price_fen":9900}']},
        "key": {"account_id": "acc-1", "product_mapping": '{"product_id":"P-1"}'},
    })

    # ① 复述被给过的数字（含嵌在字面量里的）⇒ 一个都不许标。
    echo = ("窗口 24 小时；组键 account_id=acc-1、product_mapping={\"product_id\":\"P-1\"}；"
            "价格 price_fen=9900；样本 5，中位数 12，合计 60")
    good = AR.audit_numbers(echo, stats, prompt_text=prompt)
    assert good["ok"], f"合规复述被误判：{good['unknown_numbers']}"
    assert good["unknown_numbers"] == []

    # ② **反向对照**：提示词里没有的数，照样拦住 —— 否则上面的放宽就是把审计作废。
    bad = AR.audit_numbers("价格 9900，退款 8888 元", stats, prompt_text=prompt)
    assert bad["unknown_numbers"] == ["8888"], bad["unknown_numbers"]
    # ③ 不传 prompt_text 时行为不变（老语义：只认程序算出来的 stats）。
    legacy = AR.audit_numbers("窗口 24 小时", stats)
    assert legacy["unknown_numbers"] == ["24"]


def test_explain_run_does_not_fail_on_legitimate_prompt_numbers(db_session):
    """**端到端**：模型逐字复述提示词给过的东西 ⇒ ``model_status=OK``（不是 FAILED）。

    这条是上面那条的"长在真实管线里"的版本：提示词由 ``build_explain_messages``
    现造（不是测试手搓的），走 ``explain_run`` 全流程。
    """
    pubs = _cohort(db_session, 5)
    snap = db_session.query(MetricSnapshot).first()
    db_session.get(Publication, snap.publication_id).price_context = {"price_fen": 9900}
    db_session.commit()

    frozen = AR.freeze_dataset(db_session, publication_ids=[p.id for p in pubs],
                               window=WINDOW)
    stats = AR.compute_stats(frozen["dataset"], AR.DEFAULT_REQUIRE_SAME)
    exclusions = AR.build_exclusions(stats, frozen["dataset"], frozen["exclusions"])

    quote = ("窗口为 24h；组键 account_id=acc-1、product_mapping={\"product_id\":\"P-1\"}；"
             "价格上下文记录 {\"price_fen\":9900}")
    explainer = _fake_explainer({"facts": [quote], "hypotheses": [], "actions": [],
                                 "limitations": []})
    out, status = AR.explain_run(stats, exclusions, WINDOW, explainer=explainer)
    assert out["numeric_audit"]["unknown_numbers"] == [], out["numeric_audit"]
    assert status == "OK"

    # **反向对照**：同一批数据上，编一个数就该落 FAILED —— 证明上一句不是空断言。
    liar = _fake_explainer({"facts": [quote + "，转化率 37%"], "hypotheses": [],
                            "actions": [], "limitations": []})
    out2, status2 = AR.explain_run(stats, exclusions, WINDOW, explainer=liar)
    assert status2 == "FAILED"
    assert "37%" in out2["numeric_audit"]["unknown_numbers"]


def test_sqlite_schema_has_the_enum_constraints():
    """schema 层确认：约束真的落到了**库里**（不是只在模型定义里）。

    ⚠️ **两层必须分开测**：测试库是走 **alembic 迁移**建的（`_ensure_schema` →
    `bootstrap_database`），所以库里那句 CHECK 来自**迁移文件的字面量**，而不是
    `models.py` 的 `__table_args__`。本用例测的是**迁移层**；`models.py` 那一层由
    `test_model_check_constraint_matches_verdict_domain` 单独测。
    只测一层，另一层怎么漂都看不出来 —— 批 1 首次故障注入正栽在这个盲区上。
    """
    from app.database import engine

    with engine.begin() as conn:
        row = conn.execute(text(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='analysis_runs'"
        )).first()
    assert row is not None, "analysis_runs 表不存在 —— 夹具/迁移没跑到 head"
    ddl = row[0]
    assert "ck_analysis_runs_verdict" in ddl
    for v in ("NOT_EVALUATED", "OBSERVATION", "ACTION_CANDIDATE"):
        assert f"'{v}'" in ddl, f"迁移建出的 CHECK 里缺 {v}"
    # 「统计显著」在库层面就写不进去。
    assert "SIGNIFICANT" not in ddl


def test_model_check_constraint_matches_verdict_domain():
    """**模型层**的反向对照：``ck_analysis_runs_verdict`` 的取值集合必须**恰好**是
    ``ANALYSIS_VERDICTS``，且 ``SIGNIFICANT`` 一定不在其中。

    这条存在的唯一理由：库里那句 CHECK 是**迁移**建出来的，把 SIGNIFICANT 塞进
    ``models.py`` 的常量，**库里纹丝不动、用例照样绿**（批 1 首次注入的实测结果）。
    所以这里直接对 ``Base.metadata`` 里的约束文本断言 —— 再往
    ``ANALYSIS_VERDICTS`` 里加 SIGNIFICANT，本用例必须红。
    """
    from app.models import ANALYSIS_VERDICTS

    assert "SIGNIFICANT" not in ANALYSIS_VERDICTS
    cks = [c for c in AnalysisRun.__table__.constraints
           if getattr(c, "name", "") == "ck_analysis_runs_verdict"]
    assert len(cks) == 1, "模型上找不到 ck_analysis_runs_verdict"
    sql = str(cks[0].sqltext)
    for v in ANALYSIS_VERDICTS:
        assert f"'{v}'" in sql, f"模型 CHECK 里缺 {v}"
    assert "SIGNIFICANT" not in sql


def test_migration_verdict_literal_matches_model():
    """**跨层**一致性：迁移文件里的取值字面量必须与 ``models.py`` 的常量一致。

    迁移刻意**再写一遍字面量**（不 import 模型常量）—— 这是对的（迁移要能独立于应用演进），
    但代价是"两处可能各改各的"。本用例把这两处钉在一起：任何一处被单方面改动都变红。
    """
    import importlib.util

    from app.models import ANALYSIS_VERDICTS, MODEL_STATUSES

    ver = Path(__file__).resolve().parent.parent / "alembic" / "versions"
    target = next(ver.glob("p8a1a0n0a0l1_*.py"))
    spec = importlib.util.spec_from_file_location("_p8migration_probe", target)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert tuple(mod._VERDICTS) == tuple(ANALYSIS_VERDICTS)
    assert tuple(mod._MODEL_STATUSES) == tuple(MODEL_STATUSES)

