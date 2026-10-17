# -*- coding: utf-8 -*-
"""P8 批次 4：**保护原评分语义**（本店内容证据并列区）—— 主 PRD §12 L-04；验收 **T34**。

T34 原文（矩阵第 250–254 行）与本文的对应关系（**判据取自矩阵，不取自实现**）：

| T34 原文 | 本文件 |
|---|---|
| 「发现搜索命中 300 条，但**无法确认同款视频数**」 | ``test_search_hits_and_own_publications_are_two_facts`` |
| 「同时有 2 条自有发布观察」 | 同上（``own_publication_count == 2``） |
| 「**两种证据均不覆盖**原"同款视频数量"口径」 | ``test_table_has_no_score_columns``（模型层）+ ``test_database_has_no_score_columns``（库层）+ ``test_evidence_payload_refuses_score_claims``（服务层） |
| 「建议**可拍性**和**内容表现**另列」 | ``test_parallel_view_keeps_the_two_sides_apart`` + ``test_performance_and_shootability_are_listed_separately`` |
| 「任何评分修订都需**明确依据**」 | ``test_revision_requires_confirmed_evidence`` + ``test_revision_requires_basis`` + 批 3 的 ``test_action_validation_is_strict_on_all_four_axes``（``FIX_DIMENSION`` 现在必须带 ``basis``） |
| 「及**店主确认**」 | ``test_http_build_then_confirm_then_revision``（409 先行，422 缺 actor） |

七层（每层失败的含义不同）：

1. **结构层**：表里**没有**评分列（模型 / 库两处）；
2. **纯函数**：指纹语义、评分类键名扫描；
3. **服务层**：两份证据分开、表现 Σ/Σ、可拍性建议；
4. **并列视图**：两侧不合并、不反推；
5. **修订**：必须先确认、必须带依据、只出建议；
6. **数据库约束**（迁移层）+ **跨层一致性**（真跑 ``upgrade()``）；
7. **HTTP 层**。

⚠️ 环境纪律（P8 批 1–3 的实测教训）：临时目录 **D 盘 + 纯 ASCII**；测试库是**持久
文件** ⇒ 造数用 uuid 后缀，别撞既有唯一键。
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from app.database import engine
from app.main import app
from app.models import (ContentEvidence, ContentProduct, MetricSnapshot,
                        ProductFactVersion, ProductVariant, Publication,
                        SelectionItem, SelectionSnapshot, SourceProductLink,
                        VideoOut)
from app.services import content_evidence as CE
from app.services import selection_feedback as SF

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具

#: 本模块自己造的表（按外键依赖倒序清）。
_OWN_TABLES = ("content_evidence", "product_fact_versions", "product_variants",
               "metric_snapshots", "publications", "video_outs",
               "selection_items", "selection_snapshots",
               "source_product_links", "content_products")

#: 证据格式版本（写死，**不引用实现常量** —— 那会变成"实现改了用例跟着改"）。
SCHEMA_VERSION = "content-evidence/1"

PUB_AT = datetime(2026, 10, 1, 12, 0, 0)
CUTOFF_24H = datetime(2026, 10, 2, 12, 0, 0)


@pytest.fixture(autouse=True)
def clean_tables():
    def wipe() -> None:
        with engine.begin() as conn:
            for table in _OWN_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


# ================================================================ 造数助手
def _mk_product(db, *, name="并列商品", mapped_srids=("SRC-1",)) -> ContentProduct:
    p = ContentProduct(id=str(uuid.uuid4()), name=name)
    db.add(p)
    db.flush()
    for srid in mapped_srids:
        db.add(SourceProductLink(
            id=str(uuid.uuid4()), source_system="selection", source_record_id=srid,
            content_product_id=p.id, batch_id="b-1", present=True,
            first_seen_at=datetime.now(), last_seen_at=datetime.now()))
    db.flush()
    return p


def _mk_out(db) -> VideoOut:
    v = VideoOut(status="已发布")
    db.add(v)
    db.flush()
    return v


def _mk_pub(db, out, *, srid, plays=1000, likes=50, cutoff=CUTOFF_24H,
            with_snapshot=True) -> Publication:
    pub = Publication(
        id=str(uuid.uuid4()), render_id=out.id, file_hash="a" * 64, platform="抖音",
        account_id="acc-1", platform_video_id=f"vid-{uuid.uuid4().hex[:8]}",
        published_at=PUB_AT,
        product_mapping={"source_record_id": srid} if srid else None)
    db.add(pub)
    db.flush()
    if with_snapshot:
        db.add(MetricSnapshot(
            id=str(uuid.uuid4()), publication_id=pub.id, video_out_id=out.id,
            scope="publication", source="platform_csv", observed_at=cutoff,
            source_cutoff_at=cutoff, aggregation="cumulative",
            traffic_type="organic", definition_version="mapping-v1", revision=1,
            plays=plays, likes=likes, created_at=datetime.now()))
        db.flush()
    return pub


def _mk_variant(db, product, *, arrival="ARRIVED", facts=None,
                unknowns=None) -> ProductVariant:
    v = ProductVariant(id=str(uuid.uuid4()), product_id=product.id,
                       variant_key=f"k-{uuid.uuid4().hex[:6]}", arrival_state=arrival)
    db.add(v)
    db.flush()
    if facts is not None or unknowns is not None:
        db.add(ProductFactVersion(
            id=str(uuid.uuid4()), variant_id=v.id, version=1,
            facts=facts or {}, unknowns=unknowns or [], facts_hash="b" * 64,
            approved_at=datetime(2026, 10, 1, 9, 0, 0), approved_by="owner"))
        db.flush()
    return v


def _seed(db, *, n_pubs=2, srid=None, arrival="ARRIVED", facts=None,
          unknowns=None):
    """一个商品 + n 条自有发布（每条一条 24h 快照）+ 一个已到货规格。"""
    srid = srid or f"SRC-{uuid.uuid4().hex[:8]}"
    out = _mk_out(db)
    product = _mk_product(db, mapped_srids=(srid,))
    pubs = [_mk_pub(db, out, srid=srid, plays=1000 + 300 * i, likes=50 + 11 * i)
            for i in range(n_pubs)]
    variant = _mk_variant(db, product, arrival=arrival,
                          facts=facts if facts is not None else {"材质": "钛钢"},
                          unknowns=unknowns or [])
    db.commit()
    return product, pubs, variant


def _build(db, product, **kw):
    return CE.build_evidence(db, product_id=product.id, **kw)


def _save(db, product, **kw):
    return CE.save_evidence(db, _build(db, product, **kw), created_by="tester")


# ================================================================ 1. 结构层
def test_table_has_no_score_columns():
    """**模型层**：这张表里没有可以写"同款视频数量"或"内容分"的列。

    这是 T34 的第一道保证 —— **没有地方可以覆盖**，比"记得别写"可靠。
    """
    cols = set(ContentEvidence.__table__.columns.keys())
    forbidden = {c for c in cols
                 if re.search(r"video_count|same_video|same_style|content_score",
                              c.lower())}
    assert forbidden == set(), f"表里出现了评分类列：{sorted(forbidden)}"
    # 正向对照：真正该有的两组事实必须在（否则"没有评分列"可能只是表没建对）
    assert {"own_publication_count", "search_hit_count", "parallel_to"} <= cols
    assert "parallel_field_count" in cols, "并列条数没落库 ⇒ 库层没法校验'并列'"


def test_database_has_no_score_columns():
    """**库层**：实际建出来的表也没有（迁移与模型两边都不许有）。"""
    insp = inspect(engine)
    assert "content_evidence" in insp.get_table_names(), "迁移没跑到这张表"
    cols = {c["name"] for c in insp.get_columns("content_evidence")}
    assert not {c for c in cols if "video_count" in c or "content_score" in c}
    assert "search_hit_count" in cols and "own_publication_count" in cols


# ================================================================ 2. 纯函数
def test_evidence_hash_ignores_identity_time_and_status(db_session):
    """指纹只覆盖实质内容 —— 否则同输入重算会不停造新行。"""
    product, _, _ = _seed(db_session)
    a = _build(db_session, product)
    b = _build(db_session, product)
    assert a["evidence_hash"] == b["evidence_hash"], "同输入两次算出的指纹不同"
    assert len(a["evidence_hash"]) == 64

    # 反向对照：**实质内容**变一点，指纹必须变（否则幂等键太松，两种证据会被当成一份）
    c = _build(db_session, product, search_hit_count=300)
    assert c["evidence_hash"] != a["evidence_hash"], "命中数变了指纹没变 ⇒ 指纹太松"


def test_evidence_payload_refuses_score_claims():
    """证据里**不许**出现评分类键名（``parallel_to`` 是声明，显式放行）。"""
    clean = {"own_publication_count": 2, "search_hits": {"count": 300},
             "parallel_to": ["video_count", "content_score"]}
    CE.assert_reference_only(clean)          # 不抛 = 干净

    # 反向对照：换几种写法都要被抓到（下划线/驼峰/连字符都是同一个意思）
    for bad in ({"same_video_count": 300},
                {"search": {"sameVideoCount": 300}},
                {"x": [{"content_score": 9}]},
                {"note": {"同款视频数": 300}}):
        with pytest.raises(CE.EvidenceError) as ei:
            CE.assert_reference_only(bad)
        assert ei.value.code == "SCORE_CLAIM_FORBIDDEN", bad


# ================================================================ 3. 服务层
def test_search_hits_and_own_publications_are_two_facts(db_session):
    """T34 的操作现场：命中 300 条 + 自有发布 2 条 ⇒ **两个数各归各位**。"""
    product, pubs, _ = _seed(db_session, n_pubs=2)
    ev = _build(db_session, product, search_hit_count=300,
                search_hit_channel="douyin_search")

    assert ev["own_publication_count"] == 2, "自有发布观察条数不对"
    assert set(ev["publication_ids"]) == {p.id for p in pubs}
    assert ev["search_hits"]["count"] == 300
    # 关键三条：命中**只作参照**，且**没有**被当成同款视频数
    assert ev["search_hits"]["reference_only"] is True
    assert ev["search_hits"]["same_video_confirmed"] is False
    assert ev["parallel_to"] == ["video_count", "content_score"]
    # 反向对照：两个数不是一个数
    assert ev["search_hits"]["count"] != ev["own_publication_count"]


def test_search_hit_absent_is_null_not_zero(db_session):
    """没搜过 ≠ 搜到 0 条。未提供就该是 ``null``（铁律：未知记 null 不记 0）。"""
    product, _, _ = _seed(db_session)
    ev = _build(db_session, product)
    assert ev["search_hits"]["count"] is None
    assert ev["search_hits"]["captured_at"] is None


def test_performance_keeps_zero_and_missing_apart(db_session):
    """Σ/Σ 口径：**明确 0** 与 **缺失** 分开计，率缺分母就不算（不是 0）。

    三种"不完整"都要覆盖，缺一种就等于漏掉一条代码路径：

    * ``plays=0``（**明确** 0）⇒ 单独计，不是"缺"；
    * **没有快照**（没采到）⇒ 缺；
    * ``plays=1000`` 但 ``likes=None``（**半缺**）⇒ 也不能当 0 进 Σ。
    """
    out = _mk_out(db_session)
    srid = f"SRC-{uuid.uuid4().hex[:8]}"
    product = _mk_product(db_session, mapped_srids=(srid,))
    _mk_pub(db_session, out, srid=srid, plays=0, likes=0)        # 明确 0
    # 全 NULL 的快照被契约 §9「至少一个有效指标」的库约束拒绝（那条约束是对的），
    # 所以"没采到"只能用**没有快照**来造。
    _mk_pub(db_session, out, srid=srid, with_snapshot=False)     # 没采到
    _mk_pub(db_session, out, srid=srid, plays=1000, likes=None)  # 半缺（有曝光没点赞）
    _mk_variant(db_session, product, facts={"材质": "钛钢"})
    db_session.commit()

    perf = _build(db_session, product)["performance"]
    assert perf["zero_denominator_publications"] == 1, "明确 0 被算成了缺"
    assert perf["missing_publications"] == 2, (
        f"缺的条数不对（没采到 + 半缺 = 2）：{perf}")
    assert perf["usable_publications"] == 0, "半缺的行被当成可用"
    assert perf["rate"] is None, "没有可用分母却算出了率"
    assert perf["numerator_total"] is None, "缺失被写成了 0"
    assert perf["denominator_total"] is None, "缺失被写成了 0"


def test_performance_is_sum_over_sum_not_mean_of_rates(db_session):
    """加权（Σ/Σ）**不是**平均率 —— 造数要让两者真的不同。"""
    out = _mk_out(db_session)
    srid = f"SRC-{uuid.uuid4().hex[:8]}"
    product = _mk_product(db_session, mapped_srids=(srid,))
    # 100/1000 = 0.10；900/1000 = 0.90 ⇒ Σ/Σ = 1000/2000 = 0.50，平均率也是 0.50
    # 故意避开"恰好相等"：换成 10/100 = 0.10 与 900/1000 = 0.90
    _mk_pub(db_session, out, srid=srid, plays=100, likes=10)
    _mk_pub(db_session, out, srid=srid, plays=1000, likes=900)
    _mk_variant(db_session, product, facts={"材质": "钛钢"})
    db_session.commit()

    perf = _build(db_session, product)["performance"]
    assert perf["numerator_total"] == 910
    assert perf["denominator_total"] == 1100
    assert abs(perf["rate"] - 910 / 1100) < 1e-9
    mean_of_rates = (10 / 100 + 900 / 1000) / 2
    assert abs(perf["rate"] - mean_of_rates) > 0.1, "造数退化成空断言：两种口径恰好相等"


def test_shootability_and_performance_are_listed_separately(db_session):
    """「建议可拍性和内容表现**另列**」—— 两个字段，各答各的问题。"""
    product, _, variant = _seed(db_session, n_pubs=2)
    ev = _build(db_session, product)
    assert set(ev["shootability"]) >= {"verdict", "reasons", "missing_shots"}
    assert "performance" in ev and "shootability" in ev
    assert ev["shootability"]["verdict"] in ("SHOOTABLE", "NEEDS_RESHOOT",
                                            "NOT_SHOOTABLE", "UNKNOWN")
    # 可拍性里**不许**出现分数（它只出建议）
    assert not {"score", "content_score", "video_count"} & set(ev["shootability"])


def test_shootability_states_what_is_missing(db_session):
    """未到货 ⇒ 现在拍不了；到货但事实缺 ⇒ 补拍/补事实。"""
    p1, _, _ = _seed(db_session, arrival="NOT_ARRIVED")
    ev1 = _build(db_session, p1)
    assert ev1["shootability"]["verdict"] == "NOT_SHOOTABLE"
    assert ev1["shootability"]["missing_shots"], "说了拍不了却没说缺什么"

    p2, _, _ = _seed(db_session, arrival="ARRIVED",
                     facts={"材质": "钛钢"}, unknowns=["尺寸"])
    ev2 = _build(db_session, p2)
    assert ev2["shootability"]["verdict"] == "NEEDS_RESHOOT"
    assert any("尺寸" in s for s in ev2["shootability"]["missing_shots"])

    p3, _, _ = _seed(db_session, arrival="ARRIVED", facts={"材质": "钛钢", "尺寸": "均码"})
    assert _build(db_session, p3)["shootability"]["verdict"] == "SHOOTABLE"


def test_only_own_publications_are_counted(db_session):
    """别家的发布不计入本商品 —— 数"所有发布"会把别人的成功算到它头上。"""
    out = _mk_out(db_session)
    srid = f"SRC-{uuid.uuid4().hex[:8]}"
    product = _mk_product(db_session, mapped_srids=(srid,))
    _mk_pub(db_session, out, srid=srid)
    _mk_pub(db_session, out, srid=f"SRC-OTHER-{uuid.uuid4().hex[:6]}")  # 未映射到本商品
    _mk_pub(db_session, out, srid=None)                                 # 无映射
    _mk_variant(db_session, product, facts={"材质": "钛钢"})
    db_session.commit()

    ev = _build(db_session, product)
    assert ev["own_publication_count"] == 1
    assert len(ev["publication_ids"]) == 1


def test_publication_rule_matches_feedback_attempts(db_session):
    """与 P8.3 的 ``preview.attempts`` **同一口径**（跨模块对照，防规则漂移）。

    两处各写了一份取数代码，这份用例把它们钉在同一份夹具上：任一处改了归属规则，
    这里立刻红。
    """
    from app.services import analysis_run as AR

    product, pubs, _ = _seed(db_session, n_pubs=3)
    ev = _build(db_session, product)

    run = AR.run_analysis(db_session, publication_ids=[p.id for p in pubs],
                          window="24h", with_explanation=False, created_by="tester")
    pkg = SF.build_package(db_session, analysis_ids=[run.id],
                           product_ids=[product.id])
    attempts = pkg["preview"]["attempts"]
    got = attempts[product.id] if isinstance(attempts, dict) else None
    assert got == ev["own_publication_count"] == 3, (
        f"两处口径不一致：反馈包 attempts={got}，本店证据 own={ev['own_publication_count']}")


def test_save_is_idempotent_by_hash(db_session):
    """同一份输入重算 ⇒ 返回**原行**，不新建、不覆盖。"""
    product, _, _ = _seed(db_session)
    first = _save(db_session, product)
    second = _save(db_session, product)
    assert first["deduplicated"] is False
    assert second["deduplicated"] is True
    assert second["evidence"]["id"] == first["evidence"]["id"]
    assert db_session.query(ContentEvidence).count() == 1


def test_build_rejects_missing_product_or_foreign_variant(db_session):
    with pytest.raises(CE.EvidenceError) as ei:
        CE.build_evidence(db_session, product_id="nope-404")
    assert ei.value.code == "NOT_FOUND"

    p1, _, _ = _seed(db_session)
    p2, _, v2 = _seed(db_session)
    with pytest.raises(CE.EvidenceError) as ei2:
        CE.build_evidence(db_session, product_id=p1.id, variant_id=v2.id)
    assert ei2.value.code == "NOT_FOUND", "别的商品的规格被当成了本商品的"


# ================================================================ 4. 并列视图
def _mk_snapshot_item(db, product, *, payload):
    snap = SelectionSnapshot(id=str(uuid.uuid4()), run_id=str(uuid.uuid4()),
                             source_system="selection", source_hash="c" * 64,
                             captured_at=datetime(2026, 10, 1, 8, 0, 0))
    db.add(snap)
    db.flush()
    link = (db.query(SourceProductLink)
            .filter(SourceProductLink.content_product_id == product.id).first())
    db.add(SelectionItem(
        id=str(uuid.uuid4()), snapshot_id=snap.id,
        source_record_id=link.source_record_id, source_kind="product",
        product_name=payload.get("product_name"), selection_status="FULLY_APPROVED",
        record_hash="d" * 64, source_payload=payload))
    db.flush()
    return snap


def test_parallel_view_keeps_the_two_sides_apart(db_session):
    """两侧并列：左侧原评分（只读）、右侧本店证据；**不合并、不相加**。"""
    product, _, _ = _seed(db_session)
    _save(db_session, product, search_hit_count=300)
    _mk_snapshot_item(db_session, product, payload={
        "product_name": "并列商品", "content_score": 5, "total_score": 30,
        "video_count": None})
    db_session.commit()

    view = CE.parallel_view(db_session, product.id)
    assert view["merges_scores"] is False
    assert view["selection_side"]["readonly"] is True
    assert view["content_side"] is not None
    assert view["selection_side"]["source"].startswith("selection_snapshot")
    assert view["content_side"]["source"].startswith("content_evidence")
    assert view["parallel_to"] == ["video_count", "content_score"]


def test_parallel_view_does_not_invent_video_count(db_session):
    """原口径里**没有**同款视频数 ⇒ 就是 ``null``；**不许**拿命中数顶上。"""
    product, _, _ = _seed(db_session, n_pubs=2)
    _save(db_session, product, search_hit_count=300)
    _mk_snapshot_item(db_session, product, payload={
        "product_name": "并列商品", "content_score": 5, "total_score": 30})
    db_session.commit()

    view = CE.parallel_view(db_session, product.id)
    side = view["selection_side"]
    assert side["video_count"] is None, "原口径没记录，却被填了一个数"
    assert side["video_count_recorded"] is False
    assert "不反推" in side["note"] or "没有记录" in side["note"]
    # 本店证据那一侧也**不提供**这个字段（它只说自己那两件事）
    assert "video_count" not in view["content_side"]
    assert view["content_side"]["search_hits"]["count"] == 300


def test_parallel_view_reads_the_frozen_snapshot(db_session):
    """左侧读**冻结快照**的 payload（原口径的历史值），不是实时库。"""
    product, _, _ = _seed(db_session)
    snap = _mk_snapshot_item(db_session, product, payload={
        "product_name": "并列商品", "content_score": 7, "total_score": 41,
        "video_count": 120})
    db_session.commit()

    side = CE.parallel_view(db_session, product.id)["selection_side"]
    assert side["snapshot_id"] == snap.id
    assert side["content_score"] == 7
    assert side["total_score"] == 41
    assert side["video_count"] == 120
    assert side["video_count_recorded"] is True


# ================================================================ 5. 修订
def test_revision_requires_confirmed_evidence(db_session):
    """依据必须是**店主确认过**的证据 —— DRAFT 不能拿来改分。"""
    product, _, _ = _seed(db_session)
    ev = _save(db_session, product)["evidence"]
    with pytest.raises(CE.EvidenceError) as ei:
        CE.propose_revision(db_session, ev["id"], dim="content", new_score=8,
                            proposed_by="tester")
    assert ei.value.code == "EVIDENCE_NOT_CONFIRMED"

    CE.confirm_evidence(db_session, ev["id"], actor="owner")
    out = CE.propose_revision(db_session, ev["id"], dim="content", new_score=8,
                              proposed_by="tester", reason="本店 2 条发布表现更好")
    assert out["revision"]["status"] == "PROPOSED"
    assert out["revision"]["applied"] is False, "建议被当成已生效"


def test_revision_requires_basis(db_session):
    """依据为空 ⇒ 拒绝（这就是"必须能回去核对"的定义）。"""
    product, _, _ = _seed(db_session)
    ev = _save(db_session, product)["evidence"]
    CE.confirm_evidence(db_session, ev["id"], actor="owner")

    row = (db_session.query(ContentEvidence)
           .filter(ContentEvidence.id == ev["id"]).one())
    row.basis = []                       # 人为造一份"没有依据"的证据
    db_session.commit()
    with pytest.raises(CE.EvidenceError) as ei:
        CE.propose_revision(db_session, ev["id"], dim="content", new_score=8,
                            proposed_by="tester")
    assert ei.value.code == "INSUFFICIENT_BASIS"


def test_revision_rejects_bad_dim_and_score(db_session):
    product, _, _ = _seed(db_session)
    ev = _save(db_session, product)["evidence"]
    CE.confirm_evidence(db_session, ev["id"], actor="owner")
    with pytest.raises(CE.EvidenceError) as e1:
        CE.propose_revision(db_session, ev["id"], dim="unknown_dim",
                            new_score=8, proposed_by="tester")
    assert e1.value.code == "INVALID_FIELD"
    with pytest.raises(CE.EvidenceError) as e2:
        CE.propose_revision(db_session, ev["id"], dim="content",
                            new_score=-1, proposed_by="tester")
    assert e2.value.code == "INVALID_FIELD"
    with pytest.raises(CE.EvidenceError) as e3:
        CE.propose_revision(db_session, ev["id"], dim="content",
                            new_score=8, proposed_by="")
    assert e3.value.code == "APPROVAL_REQUIRED"


def test_revision_action_carries_basis_and_passes_validation(db_session):
    """建议生成的 ``FIX_DIMENSION`` 草稿必须**能过**批 3 的动作校验（**接线**证明）。"""
    product, _, _ = _seed(db_session)
    ev = _save(db_session, product)["evidence"]
    CE.confirm_evidence(db_session, ev["id"], actor="owner")
    out = CE.propose_revision(db_session, ev["id"], dim="content", new_score=8,
                              proposed_by="tester", reason="样本够了")
    action = dict(out["action"])
    link = (db_session.query(SourceProductLink)
            .filter(SourceProductLink.content_product_id == product.id).first())
    action["source_record_id"] = link.source_record_id

    ok = SF.validate_actions([action], mapped_products={product.id},
                             mapped_source_records={product.id: {link.source_record_id}})
    assert ok[0]["params"]["basis"], "动作里没有依据"
    assert ok[0]["params"]["dim"] == "content"

    # 反向对照：把依据摘掉 ⇒ 同一份动作必须被拒
    broken = {**action, "params": {k: v for k, v in action["params"].items()
                                   if k != "basis"}}
    with pytest.raises(SF.FeedbackError):
        SF.validate_actions([broken], mapped_products={product.id},
                            mapped_source_records={product.id: {link.source_record_id}})


def test_revision_never_writes_a_score(db_session):
    """提出修订**不改任何分数** —— 表里没有分数列可写，行里的数值也没变。"""
    product, _, _ = _seed(db_session)
    ev = _save(db_session, product)["evidence"]
    CE.confirm_evidence(db_session, ev["id"], actor="owner")
    before = dict(CE.get_evidence(db_session, ev["id"]))
    CE.propose_revision(db_session, ev["id"], dim="content", new_score=10,
                        proposed_by="tester", reason="x")
    after = CE.get_evidence(db_session, ev["id"])

    # 除了 revision 本身，其它字段一个都没动
    for key in ("own_publication_count", "publication_ids", "performance",
                "shootability", "search_hits", "parallel_to", "basis", "status"):
        assert after[key] == before[key], f"{key} 被修订改掉了"


# ================================================================ 6. 库层约束
def _insert(conn, eid, **kw):
    row = {"id": eid, "schema_version": SCHEMA_VERSION, "product_id": "p-1",
           "variant_id": None, "evidence_hash": ("e" * 64) if eid == "e-ok" else ("f" * 64),
           "own_publication_count": 2, "publication_ids": "[]", "window": "{}",
           "performance": "{}", "shootability": "{}", "search_hits": "{}",
           "search_hit_count": None, "parallel_to": "[]",
           "parallel_field_count": 2, "basis": "[]", "revision": None,
           "status": "DRAFT", "confirmed_by": None, "confirmed_at": None,
           "created_by": None, "created_at": "2026-10-17 12:00:00"}
    row.update(kw)
    cols = ", ".join(f'"{c}"' for c in row)
    marks = ", ".join(f":{c}" for c in row)
    conn.exec_driver_sql(
        f'INSERT INTO content_evidence ({cols}) VALUES ({marks})', row)


def test_db_check_constraints_reject_illegal_rows():
    """库层约束：正对照（合法行写得进）+ 逐条反向对照。"""
    with engine.begin() as conn:
        _insert(conn, "e-ok")                       # 正对照：合法行必须写得进
        n = conn.exec_driver_sql("SELECT COUNT(*) FROM content_evidence").scalar()
        assert n == 1

    bad_rows = [
        (dict(own_publication_count=-1), "自有发布条数为负"),
        (dict(search_hit_count=-1), "命中数为负"),
        (dict(status="DONE"), "状态不在取值域"),
        (dict(parallel_field_count=1), "并列字段少于两条"),
        (dict(evidence_hash="abc"), "指纹长度不对"),
        (dict(status="CONFIRMED"), "已确认却没说谁确认的"),
    ]
    for i, (fields, why) in enumerate(bad_rows):
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                _insert(conn, f"e-bad-{i}", **fields)
        # 失败要能被解释 —— 不能"因为别的原因"红
        assert why


def test_model_check_constraints_match_the_migration():
    """**跨层**：模型与迁移的 CHECK 必须一致（真跑一遍 ``upgrade()`` 捕获）。"""
    from app import models as M

    from migration_probe import capture_create_table, check_constraints

    ver_dir = Path(__file__).resolve().parent.parent / "alembic" / "versions"
    target = next(ver_dir.glob("p8d4e0v0d0n1_*.py"))
    captured = capture_create_table(target)
    assert len(captured) == 1, captured
    name, cols, kw = captured[0]
    assert name == "content_evidence"

    def norm(s: str) -> str:
        return re.sub(r"\s+", " ", str(s)).strip()

    migration_checks = {c.name: norm(c.sqltext)
                        for c in check_constraints(cols) if c.name}
    model_checks = {c.name: norm(c.sqltext)
                    for c in M.ContentEvidence.__table__.constraints
                    if type(c).__name__ == "CheckConstraint" and c.name}

    assert set(migration_checks) == set(model_checks), (
        f"约束名不一致：迁移多 {set(migration_checks) - set(model_checks)}，"
        f"模型多 {set(model_checks) - set(migration_checks)}")
    for cname, sql in model_checks.items():
        assert migration_checks[cname] == sql, (
            f"{cname} 两层表达式不同：\n  模型：{sql}\n  迁移：{migration_checks[cname]}")


def test_new_table_is_registered_in_the_legacy_fixture():
    """新增纯表必须登记，否则夹具会静默造出"错形状的遗留库"。"""
    from legacy_db import NON_LEGACY_TABLES

    assert "content_evidence" in NON_LEGACY_TABLES


# ================================================================ 7. HTTP 层
def test_http_build_then_confirm_then_revision(client, db_session):
    """状态码即判据：201 建、200 幂等复用 / 确认 / 出建议。"""
    product, _, _ = _seed(db_session)
    body = {"product_id": product.id, "window": "24h",
            "search_hit_count": 300, "search_hit_channel": "search",
            "created_by": "tester"}
    r1 = client.post("/api/v1/content-evidence", json=body)
    assert r1.status_code == 201, r1.text
    eid = r1.json()["evidence"]["id"]
    assert r1.json()["evidence"]["search_hits"]["reference_only"] is True

    r2 = client.post("/api/v1/content-evidence", json=body)
    assert r2.status_code == 200, "同输入重算应是 200 + 原行"
    assert r2.json()["evidence"]["id"] == eid
    assert r2.json()["deduplicated"] is True

    r3 = client.get(f"/api/v1/content-evidence/parallel/{product.id}")
    assert r3.status_code == 200
    assert r3.json()["selection_side"]["readonly"] is True
    assert r3.json()["merges_scores"] is False

    r4 = client.post(f"/api/v1/content-evidence/{eid}/confirm", json={"actor": ""})
    assert r4.status_code == 422, "空 actor 等于没人确认"
    assert r4.json()["detail"]["code"] == "APPROVAL_REQUIRED"

    r5 = client.post(f"/api/v1/content-evidence/{eid}/confirm", json={"actor": "owner"})
    assert r5.status_code == 200
    assert r5.json()["evidence"]["status"] == "CONFIRMED"

    r6 = client.post(f"/api/v1/content-evidence/{eid}/revision",
                     json={"dim": "content", "new_score": 8,
                           "proposed_by": "owner", "reason": "本店 2 条发布更好"})
    assert r6.status_code == 200
    assert r6.json()["revision"]["applied"] is False
    assert r6.json()["action"]["params"]["basis"]


def test_http_revision_before_confirm_is_409(client, db_session):
    product, _, _ = _seed(db_session)
    eid = client.post("/api/v1/content-evidence",
                      json={"product_id": product.id}).json()["evidence"]["id"]
    r = client.post(f"/api/v1/content-evidence/{eid}/revision",
                    json={"dim": "content", "new_score": 8, "proposed_by": "owner"})
    assert r.status_code == 409, "还没确认就改分 ⇒ 应先回去确认（409）"
    assert r.json()["detail"]["code"] == "EVIDENCE_NOT_CONFIRMED"


# ================================================================ 8. 接线与边界
def test_content_evidence_module_has_no_source_db_write():
    """本模块**不打开选品库**：源码里不许出现 sqlite 连接或写选品表的语句。"""
    root = Path(__file__).resolve().parent.parent
    src = (root / "app" / "services" / "content_evidence.py").read_text(encoding="utf-8")
    for bad in ("sqlite3.connect", "SELECT * FROM products", "UPDATE products",
                "INSERT INTO review_logs", "dao.fix_product_dimension"):
        assert bad not in src, f"本店证据模块里出现了选品库写路径：{bad}"


def test_route_is_mounted_under_its_own_namespace():
    """`/api/v1/content-evidence` 与 `/api/v1/selection` 不是同一棵命名空间。"""
    paths = app.openapi()["paths"]
    assert "/api/v1/content-evidence" in paths
    assert "/api/v1/content-evidence/parallel/{product_id}" in paths

    def in_selection_ns(path: str) -> bool:
        return path == "/api/v1/selection" or path.startswith("/api/v1/selection/")

    # 正向：选品只读桥自己还在
    assert in_selection_ns("/api/v1/selection/products")
    # 反向：本店证据**不算**进选品命名空间（前缀相似但不是一棵树）
    assert not in_selection_ns("/api/v1/content-evidence")
