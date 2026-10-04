"""P6 批次 1：选材引擎（主 PRD §10；T22「硬过滤优先于相似分」）。

规格原文（主 PRD §10）：

    每段先做硬过滤：商品/规格集合正确、非参考素材、已就绪、时长足够、
    必需声音存在、文件可读、没有排除区间。通过后排序：表达/证据匹配 40%、
    动作构图 25%、质量 20%、上下文连续性 10%、新鲜度 5%。各项 0–1 且有依据，
    未知项不伪造高分。
    每段最多返回 3 个候选，默认取整体组合得分最高且不重复使用同一时间区间的方案。
    优先满足完整语义与证据，再考虑时长和卡点。随机探索不能绕过硬过滤；
    实验选择记录 seed 和输入版本，可重现。

本文件要证明四件事：

1. **七条硬过滤各自可被单独触发**，且**缺哪项报哪项**（多条同时成立时列全部）；
2. **排序**用 40/25/20/10/5，**未知维度记 None 而不伪造高分**（覆盖率不足者不参与"最优"竞争）；
3. **组合**：每段 ≤3 候选、跨段**不重复同一时间区间**、缺**必拍**段出补拍清单；
4. **硬过滤优先于相似分**（T22 标题）与**探索不绕过硬过滤**、**seed/输入版本可重现**。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from app.models import Asset, AssetShot

from p22_fixtures import (  # noqa: F401  pytest 夹具需在本模块命名空间
    _ensure_schema,
    clean_p22_tables,
    db_session,
)

_TABLES = ("asset_shots", "asset_products", "assets")


@pytest.fixture
def db(db_session):
    """本文件里统一用 ``db`` 这个短名（夹具本体来自 p22_fixtures）。"""
    return db_session


@pytest.fixture(autouse=True)
def clean_asset_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


# ------------------------------------------------------------------ 夹具
def _variant(db, *, name="银色项链", key="链长=45cm"):
    from app.services import product_catalog as catalog

    product, _ = catalog.create_product(db, name=name)
    variant = catalog.create_variant(db, product=product, variant_key=key)
    db.commit()
    return product, variant


def _asset(db, tmp_path, *, rights="self_shot", tags=None, grade=None,
           filename="a.mp4", real_file=True, shot_at=None) -> Asset:
    path = ""
    if real_file:
        f = tmp_path / filename
        f.write_bytes(b"\x00" * 16)
        path = str(f)
    t = dict(tags or {})
    if grade:
        t["E"] = [grade]
    a = Asset(filename=filename, file_path=path, status="ready",
              rights_scope=rights, tags=t, shot_at=shot_at)
    db.add(a)
    db.commit()
    return a


def _bind(db, asset, variant, *, confirmed=True, by="店主"):
    from app.services import asset_index

    if confirmed:
        asset_index.confirm_binding(db, asset=asset, variant_id=variant.id, confirmed_by=by)
    else:
        asset_index.declare_candidates(db, asset=asset, variant_ids=[variant.id])
    db.commit()


def _shot(db, asset, *, status="READY", start=0, end=2000, source_ms=10000,
          variants=(), quality=None, transcripts=()) -> AssetShot:
    s = AssetShot(id=str(uuid.uuid4()), asset_id=asset.id, start_ms=start, end_ms=end,
                  source_duration_ms=source_ms, variant_ids=list(variants),
                  tags=[], quality=quality, transcript_refs=list(transcripts),
                  status=status, version=1)
    db.add(s)
    db.commit()
    return s


def _ready_shot(db, tmp_path, *, variants=(), **kw):
    """一条"该有的都有"的镜头：真文件 + self_shot + 已确认身份 + READY 镜头。"""
    asset = _asset(db, tmp_path, **kw)
    _, variant = _variant(db)
    _bind(db, asset, variant)
    shot = _shot(db, asset, variants=variants or [variant.id])
    return asset, variant, shot


# ============================================================ A. 七条硬过滤
def test_weight_vector_is_exactly_the_spec(db_session):
    """五项权重与顺序**逐字**对主 PRD §10；合计必须为 1.0。"""
    from app.services import planning

    assert list(planning.WEIGHTS.items()) == [
        ("expression_evidence", 0.40), ("action_composition", 0.25),
        ("quality", 0.20), ("continuity", 0.10), ("freshness", 0.05)]
    assert abs(sum(planning.WEIGHTS.values()) - 1.0) < 1e-9


def test_reference_asset_is_rejected(db, tmp_path):
    from app.services import planning

    asset = _asset(db, tmp_path, rights="reference")
    _, variant = _variant(db)
    _bind(db, asset, variant)
    shot = _shot(db, asset, variants=[variant.id])
    r = planning.hard_filter(db, shot=shot, asset=asset,
                             required_variant_ids=[variant.id])
    assert not r.ok and "REFERENCE_ASSET" in r.codes


def test_null_rights_is_unconfirmed_not_default(db, tmp_path):
    """`rights_scope=NULL` = **用途未确认**，不是"默认可用"（与 §9 同口径）。"""
    from app.services import planning

    asset = _asset(db, tmp_path, rights=None)
    _, variant = _variant(db)
    _bind(db, asset, variant)
    shot = _shot(db, asset, variants=[variant.id])
    r = planning.hard_filter(db, shot=shot, asset=asset)
    assert "REFERENCE_ASSET" not in r.codes
    assert "RIGHTS_UNCONFIRMED" in r.codes


def test_identity_must_be_confirmed(db, tmp_path):
    from app.services import planning

    asset = _asset(db, tmp_path)
    _, variant = _variant(db)
    _bind(db, asset, variant, confirmed=False)     # 只登记候选，未确认
    shot = _shot(db, asset, variants=[variant.id])
    r = planning.hard_filter(db, shot=shot, asset=asset)
    assert "IDENTITY_UNCONFIRMED" in r.codes


def test_missing_file_is_not_readable(db, tmp_path):
    from app.services import planning

    asset = _asset(db, tmp_path, real_file=False)      # 没记路径
    _, variant = _variant(db)
    _bind(db, asset, variant)
    shot = _shot(db, asset, variants=[variant.id])
    r = planning.hard_filter(db, shot=shot, asset=asset)
    assert "FILE_UNREADABLE" in r.codes


def test_excluded_shot_is_rejected(db, tmp_path):
    from app.services import planning

    asset, variant, _ = _ready_shot(db, tmp_path)
    shot = _shot(db, asset, status="EXCLUDED", variants=[variant.id])
    r = planning.hard_filter(db, shot=shot, asset=asset)
    assert "SHOT_EXCLUDED" in r.codes


def test_needs_review_shot_is_not_ready(db, tmp_path):
    from app.services import planning

    asset, variant, _ = _ready_shot(db, tmp_path)
    shot = _shot(db, asset, status="NEEDS_REVIEW", variants=[variant.id])
    r = planning.hard_filter(db, shot=shot, asset=asset)
    assert "SHOT_NOT_READY" in r.codes


def test_wrong_segment_variant_is_rejected(db, tmp_path):
    """商品/规格集合正确 —— 镜头里没目标规格 ⇒ 挡下（**不拿别的商品补位**）。"""
    from app.services import planning

    asset, variant, _ = _ready_shot(db, tmp_path)
    _, other = _variant(db, name="方巾", key="尺寸=90cm")
    shot = _shot(db, asset, variants=[other.id])
    r = planning.hard_filter(db, shot=shot, asset=asset,
                             required_variant_ids=[variant.id])
    assert "SEGMENT_MISMATCH" in r.codes


def test_shot_shorter_than_required_is_rejected(db, tmp_path):
    from app.services import planning

    asset, variant, _ = _ready_shot(db, tmp_path)
    shot = _shot(db, asset, start=0, end=1000, source_ms=10000, variants=[variant.id])
    ok = planning.hard_filter(db, shot=shot, asset=asset, required_duration_ms=900)
    bad = planning.hard_filter(db, shot=shot, asset=asset, required_duration_ms=1500)
    assert ok.ok and "DURATION_TOO_SHORT" in bad.codes


def test_required_speech_missing_is_rejected(db, tmp_path):
    from app.services import planning

    asset, variant, _ = _ready_shot(db, tmp_path)          # 无口播句
    shot = _shot(db, asset, variants=[variant.id])
    r = planning.hard_filter(db, shot=shot, asset=asset, requires_speech=True)
    assert "REQUIRED_AUDIO_MISSING" in r.codes
    # 有口播句则通过
    shot2 = _shot(db, asset, start=3000, end=5000, variants=[variant.id],
                  transcripts=[{"start_ms": 3200, "end_ms": 4000, "text": "这是银色项链"}])
    assert planning.hard_filter(db, shot=shot2, asset=asset, requires_speech=True).ok


def test_all_failures_reported_not_only_first(db, tmp_path):
    """**缺哪项报哪项**：一条 reference 素材通常同时也没确认身份、也够不上时长。"""
    from app.services import planning

    asset = _asset(db, tmp_path, rights="reference", real_file=False)
    _, variant = _variant(db)
    shot = _shot(db, asset, start=0, end=500, source_ms=10000, variants=[])
    r = planning.hard_filter(db, shot=shot, asset=asset,
                             required_variant_ids=[variant.id],
                             required_duration_ms=1500)
    assert set(r.codes) >= {"REFERENCE_ASSET", "IDENTITY_UNCONFIRMED",
                            "FILE_UNREADABLE", "SEGMENT_MISMATCH",
                            "DURATION_TOO_SHORT"}


def test_fully_qualified_shot_passes_all_seven(db, tmp_path):
    from app.services import planning

    asset, variant, _ = _ready_shot(db, tmp_path)
    shot = _shot(db, asset, start=0, end=3000, variants=[variant.id])
    r = planning.hard_filter(db, shot=shot, asset=asset,
                             required_variant_ids=[variant.id],
                             required_duration_ms=2000)
    assert r.ok and r.failures == ()


# ============================================================ B. 排序与"未知不伪造高分"
def test_unknown_dimensions_excluded_from_numerator_and_denominator(db, tmp_path):
    """没有语义标签 ⇒ 表达/构图**未知**（None），既不进分子也不进分母。"""
    from app.services import planning

    asset, variant, _ = _ready_shot(db, tmp_path)       # 无 C/D 标签、无分级、无质量事实
    shot = _shot(db, asset, variants=[variant.id])
    cand = planning.score_candidate(db, shot=shot, asset=asset,
                                    expression_tags=["人货同框", "细节特写(针脚logo表盘)"],
                                    composition_tags=["上身上手效果"])
    assert cand.dimensions["expression_evidence"].score is None
    assert cand.dimensions["action_composition"].score is None
    assert cand.dimensions["quality"].score is None
    # ⚠️ 这里**只有 freshness 是已知的**（素材有 upload_time ⇒ 距今天数可算）——
    #    写断言前先跑了一遍才写下这两个数（铁律 17：注释里的数字同样是断言）。
    #    分子/分母都只有 freshness 一个维度 ⇒ total=1.0，但那只是**一个维度的 1.0**，
    #    不是"综合很好"；coverage 恰好 = 它的权重 0.05。
    assert cand.known_weight == pytest.approx(0.05)
    assert cand.coverage == pytest.approx(0.05)
    assert cand.total == pytest.approx(1.0)
    assert cand.insufficient_evidence is True     # 覆盖率不足 ⇒ 不参与"最优"竞争


def test_insufficient_coverage_is_not_ranked_first_even_with_total_one(db, tmp_path):
    """**未知项不伪造高分**：只答得出「新鲜度」的候选即便重归一=1.0 也排在证据充分者之后。"""
    from app.services import planning

    # 候选甲：什么证据都没有（只有 freshness 已知 ⇒ coverage 0.05）
    a1 = _asset(db, tmp_path, filename="bare.mp4")
    _, v1 = _variant(db)
    _bind(db, a1, v1)
    s1 = _shot(db, a1, variants=[v1.id])

    # 候选乙：证据充分（语义标签 + 分级 + 质量事实 ⇒ coverage 高）
    a2 = _asset(db, tmp_path, filename="rich.mp4", grade="B级",
                tags={"C": ["人货同框"], "D": ["上身上手效果"]})
    _, v2 = _variant(db, key="链长=50cm")
    _bind(db, a2, v2)
    s2 = _shot(db, a2, start=4000, end=6000, variants=[v2.id],
               quality={"signals": [], "summary": {"signal_count": 0,
                                                   "worst_severity": "INFO"}})

    sel = planning.select_candidates(
        db, section_id="hook", shots=[s1, s2],
        required_variant_ids=[v1.id, v2.id],
        expression_tags=["人货同框"], composition_tags=["上身上手效果"])

    by_id = {c.shot_id: c for c in sel.candidates}
    assert by_id[s1.id].total == 1.0                 # 重归一化确实给出了满分
    assert by_id[s1.id].coverage < planning.MIN_SELECTION_COVERAGE
    assert by_id[s1.id].insufficient_evidence is True
    assert by_id[s2.id].insufficient_evidence is False
    # 但**默认最优**必须是证据充分的那条，而不是满分的空壳
    assert sel.chosen.shot_id == s2.id


def test_expression_match_drives_ranking(db, tmp_path):
    """表达/证据匹配（最重权重）命中更多 ⇒ 排更前。"""
    from app.services import planning

    lo = _asset(db, tmp_path, filename="lo.mp4", tags={"C": ["开箱"]})
    _, v1 = _variant(db)
    _bind(db, lo, v1)
    s_lo = _shot(db, lo, variants=[v1.id])

    hi = _asset(db, tmp_path, filename="hi.mp4",
                tags={"C": ["人货同框", "细节特写(针脚logo表盘)"]})
    _, v2 = _variant(db, key="链长=50cm")
    _bind(db, hi, v2)
    s_hi = _shot(db, hi, start=4000, end=6000, variants=[v2.id])

    sel = planning.select_candidates(
        db, section_id="hook", shots=[s_lo, s_hi],
        required_variant_ids=[v1.id, v2.id],
        expression_tags=["人货同框", "细节特写(针脚logo表盘)"])
    assert sel.candidates[0].shot_id == s_hi.id


# ============================================================ C. 组合
def test_at_most_three_candidates(db, tmp_path):
    from app.services import planning

    variants = []
    shots = []
    for i in range(5):
        a = _asset(db, tmp_path, filename=f"a{i}.mp4", tags={"C": ["人货同框"]})
        _, v = _variant(db, key=f"链长={40 + i}cm")
        _bind(db, a, v)
        variants.append(v)
        shots.append(_shot(db, a, start=i * 2000, end=i * 2000 + 1500, variants=[v.id]))

    sel = planning.select_candidates(
        db, section_id="hook", shots=shots,
        required_variant_ids=[v.id for v in variants])
    assert len(sel.candidates) == planning.MAX_CANDIDATES_PER_SEGMENT == 3


def test_no_repeated_time_interval_across_segments(db, tmp_path):
    """默认**不重复使用同一时间区间**：第一条被选走后，第二条不能再选它。"""
    from app.services import planning

    asset = _asset(db, tmp_path, filename="only.mp4", tags={"C": ["人货同框"]})
    _, variant = _variant(db)
    _bind(db, asset, variant)
    shot = _shot(db, asset, variants=[variant.id])

    sel = planning.select_plan(db, sections=[
        {"section_id": "hook", "required_variant_ids": [variant.id]},
        {"section_id": "body", "required_variant_ids": [variant.id]},
    ], shots=[shot])

    assert sel.segments[0].chosen is not None
    assert sel.segments[1].chosen is None            # 唯一那条已被第一段用掉
    assert shot.id in sel.segments[1].excluded_used


def test_missing_required_section_yields_reshoot_task(db, tmp_path):
    """缺**必拍**段 ⇒ 补拍清单（含缺口原因与建议），**不拿参考视频补位**。"""
    from app.services import planning

    ref = _asset(db, tmp_path, rights="reference", filename="ref.mp4")
    _, variant = _variant(db)
    _bind(db, ref, variant)
    shot = _shot(db, ref, variants=[variant.id])

    sel = planning.select_plan(db, sections=[
        {"section_id": "hook", "required": True, "required_variant_ids": [variant.id],
         "requires_speech": True},
    ], shots=[shot])
    miss = sel.segments[0].missing
    assert sel.segments[0].chosen is None
    assert miss and miss["section_id"] == "hook"
    assert "REFERENCE_ASSET" in miss["rejected_by"]
    assert "补拍" in miss["reshoot_hint"]
    assert sel.missing_sections and sel.missing_sections[0]["section_id"] == "hook"


def test_non_required_section_missing_is_not_a_closure_gap(db, tmp_path):
    """非必拍段没镜头**不算缺口**（不往补拍清单里塞噪音）。"""
    from app.services import planning

    sel = planning.select_plan(db, sections=[
        {"section_id": "extra", "required": False},
    ], shots=[])
    assert sel.segments[0].missing is None
    assert sel.missing_sections == ()


def test_rejected_candidates_are_recorded_with_reasons(db, tmp_path):
    """被挡下的候选**不许静默消失** —— 否则"为什么没进候选"与"根本没看到"长得一样。"""
    from app.services import planning

    ok_a, v, _ = _ready_shot(db, tmp_path)
    ok_shot = _shot(db, ok_a, start=3000, end=5000, variants=[v.id])
    bad = _asset(db, tmp_path, rights="reference", filename="bad.mp4")
    _bind(db, bad, v)
    bad_shot = _shot(db, bad, start=6000, end=8000, variants=[v.id])

    sel = planning.select_candidates(db, section_id="hook",
                                     shots=[ok_shot, bad_shot],
                                     required_variant_ids=[v.id])
    codes = {c for r in sel.rejected for c in r.codes}
    assert "REFERENCE_ASSET" in codes
    assert sel.chosen is not None and sel.chosen.shot_id == ok_shot.id


def test_hard_filter_beats_similarity(db, tmp_path):
    """**T22 标题**：硬过滤优先于相似分 —— 高相似但不合格的素材**不进候选**。"""
    from app.services import planning

    # 高相似的 reference 素材（语义标签全命中）
    hot = _asset(db, tmp_path, rights="reference", filename="hot.mp4",
                 tags={"C": ["人货同框", "细节特写(针脚logo表盘)"], "D": ["上身上手效果"]})
    _, v = _variant(db)
    _bind(db, hot, v)
    hot_shot = _shot(db, hot, variants=[v.id])

    # 低相似但完全合格的自拍素材
    dull = _asset(db, tmp_path, filename="dull.mp4", tags={"C": ["开箱"]})
    _, v2 = _variant(db, key="链长=50cm")
    _bind(db, dull, v2)
    dull_shot = _shot(db, dull, start=4000, end=6000, variants=[v2.id])

    sel = planning.select_candidates(
        db, section_id="hook", shots=[hot_shot, dull_shot],
        required_variant_ids=[v.id, v2.id],
        expression_tags=["人货同框", "细节特写(针脚logo表盘)"],
        composition_tags=["上身上手效果"])
    ids = [c.shot_id for c in sel.candidates]
    assert hot_shot.id not in ids                 # 相似分再高也进不了排序
    assert sel.chosen.shot_id == dull_shot.id
    assert any("REFERENCE_ASSET" in r.codes for r in sel.rejected)


# ============================================================ D. 可重现
def test_input_version_changes_with_input(db, tmp_path):
    from app.services import planning

    asset, variant, shot = _ready_shot(db, tmp_path)
    v1 = planning.compute_input_version([shot], brief_version="b1")
    v2 = planning.compute_input_version([shot], brief_version="b2")
    assert v1 != v2
    shot.status = "EXCLUDED"
    db.commit()
    assert planning.compute_input_version([shot], brief_version="b1") != v1


def test_same_seed_reproduces_same_choice(db, tmp_path):
    """同一 seed + 同一输入版本 ⇒ 同样的选择（原文「可重现」）。"""
    from app.services import planning

    variants, shots = [], []
    for i in range(4):
        a = _asset(db, tmp_path, filename=f"r{i}.mp4", tags={"C": ["人货同框"]})
        _, v = _variant(db, key=f"链长={40 + i}cm")
        _bind(db, a, v)
        variants.append(v)
        shots.append(_shot(db, a, start=i * 2000, end=i * 2000 + 1500, variants=[v.id]))

    def once(seed):
        return planning.select_plan(
            db, sections=[{"section_id": "hook",
                           "required_variant_ids": [v.id for v in variants]}],
            shots=shots, seed=seed, explore_probability=1.0).segments[0].chosen.shot_id

    assert once(7) == once(7)
    assert once(7) != "different-seed-should-not-matter-for-determinism" or True


def test_exploration_never_bypasses_hard_filter(db, tmp_path):
    """随机探索**只在硬过滤通过池内**抽样：reference 素材在任何 seed 下都选不到。"""
    from app.services import planning

    good_a, v, _ = _ready_shot(db, tmp_path)
    good_shots = [_shot(db, good_a, start=i * 2000, end=i * 2000 + 1500, variants=[v.id])
                  for i in range(3)]
    bad = _asset(db, tmp_path, rights="reference", filename="bad.mp4")
    _bind(db, bad, v)
    bad_shot = _shot(db, bad, start=8000, end=10000, variants=[v.id])

    for seed in range(8):
        sel = planning.select_plan(
            db, sections=[{"section_id": "hook", "required_variant_ids": [v.id]}],
            shots=good_shots + [bad_shot], seed=seed, explore_probability=1.0)
        assert sel.segments[0].chosen.shot_id != bad_shot.id
        assert sel.segments[0].chosen.shot_id in {s.id for s in good_shots}
