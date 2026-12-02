"""P6 批次 7：成片质量门控（主 PRD §10 C-03 / 契约 §3、§7、§11、§12）。

规格原文（主 PRD §10 C-03）：

    自动必检：**可完整解码、存在目标音视频流、实际时长与计划差≤max(100ms, 2帧)、
    字幕不越界、无必需段丢失、商品身份无冲突、所有事实版本仍有效**。
    异常导致 QUALITY_FAILED，**不自动标记可发布**。
    人工复核：商品/规格正确、口播自然可懂、句子完整、字幕正确、展示看得清、
    音乐不盖人声、颜色真实、开头与后文承诺一致。**初期每条必审；保存勾选项和修改原因。**

契约 §3 的目标实体是 ``render_versions(…, technical_report, review_report, status)``；
本批把两份报告落在 ``video_outs`` 的两个**扩展列**上（契约 §3 明写允许，逐项映射见
迁移 ``p6a1q0g0a0t1`` 的文件头）。

本文件要证明四件事
------------------

1. **十一条机械判据逐条可判**，且"判不了"（``NOT_EVALUATED``）与"判过了没问题"
   （``OK``）**从不混为一谈** —— 这是本批最容易写错、也最要命的地方：
   没有编辑计划时，"计划时长 / 字幕越界 / 必需段"三项都判不了；
   若拿"没有失败"当"通过"，"没有计划"就会被读成"计划没问题"。
2. **判据独立取源**：渲染实际包含哪些段落**必须由调用方给**，
   不许"缺省等于计划里的段落"（那是拿计划自证计划）。
3. **业务必检复用既有口径**（``asset_index`` / ``product_catalog``），
   且失败时如实上报 ``ASSET_IDENTITY_UNKNOWN`` / ``STALE_INPUT``，不塌成笼统的 QUALITY_FAILED。
4. **人工复核不许被平均分掩盖**：任一项为假却标 ``APPROVED`` 必须被拒收。

真实媒体那组（最后一节）用**真 ffmpeg** 产物，证明探测/解码/流式头判定不是空跑；
其中"截断文件"一条配了**反向对照**（去掉 ``-xerror`` 时 exit=0），
证明 ``decode_ok`` 的失败不是碰巧。
"""
from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app
from app.models import Asset, EditPlan, VideoOut
from app.services import asset_index as ai
from app.services import product_catalog as catalog
from app.services import quality_gate as qg

from p22_fixtures import (  # noqa: F401  pytest 夹具需在本模块命名空间
    _ensure_schema,
    clean_p22_tables,
    db_session,
    make_ready_product,
    source,
)

_WIPE = ("edit_plans", "video_outs", "asset_products", "assets")


@pytest.fixture(autouse=True)
def clean_qg_tables():
    """清空本批用到的表（子表在前：``asset_products`` 对 ``assets`` 有 CASCADE）。"""
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _WIPE:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


# ------------------------------------------------------------------ 小工具
def _media(**kw):
    """一份"处处合规"的探测结果；用例只覆盖自己关心的键。"""
    base = {
        "ok": True, "error": None, "has_video": True, "has_audio": True,
        "width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 30000,
        "video_codec": "h264", "pixel_format": "yuv420p", "audio_codec": "aac",
        "file_size": 1024, "faststart": True,
    }
    base.update(kw)
    return base


def _stub(monkeypatch, *, media=None, decode=(True, "")):
    monkeypatch.setattr(qg, "probe_media", lambda *_a, **_k: dict(media or _media()))
    monkeypatch.setattr(qg, "decode_ok", lambda *_a, **_k: decode)


def _fully_planned_spec(**kw) -> qg.RenderSpec:
    """一份"三项也判得了"的规格：有计划时长、无字幕、无必需段、给了实际段落。"""
    params = dict(plan_present=True, duration_ms=30000, subtitle_boxes=(),
                  required_sections=(), output_sections=())
    params.update(kw)
    return qg.RenderSpec(**params)


def _asset(db, *, filename="a.mp4", rights="self_shot", path=None):
    """建一条素材。

    ⚠️ 用 ``path is not None`` 而不是 ``path or 默认值`` —— 后者会把"故意传空字符串"
    悄悄换成默认路径，于是那条用例什么都没测到（P5 批 6 踩过）。
    """
    resolved = path if path is not None else f"D:/media/{filename}"
    a = Asset(filename=filename, file_path=resolved, duration=12.0, width=1080,
              height=1920, fps=30.0, has_audio=True, status="ready",
              content_hash=uuid.uuid4().hex[:16], rights_scope=rights)
    db.add(a)
    db.flush()
    return a


def _confirm(db, asset, variant_id):
    ai.declare_candidates(db, asset=asset, variant_ids=[variant_id])
    ai.confirm_binding(db, asset=asset, variant_id=variant_id, confirmed_by="店主张三")
    db.flush()


# ================================================================== A 机械判据
def test_all_mechanical_checks_pass_without_a_plan(monkeypatch):
    """没有计划时：文件本身的七条判 OK，三项计划相关的判**未判**。"""
    _stub(monkeypatch)
    rep = qg.check_technical("x.mp4", qg.RenderSpec())
    assert [rep.items[k].status for k in
            (qg.CHECK_DECODE, qg.CHECK_VIDEO_STREAM, qg.CHECK_AUDIO_STREAM,
             qg.CHECK_RESOLUTION, qg.CHECK_FPS, qg.CHECK_CODEC,
             qg.CHECK_PIXEL_FORMAT, qg.CHECK_FASTSTART)] == [qg.OK] * 8
    assert rep.items[qg.CHECK_DURATION].status == qg.NOT_EVALUATED
    assert rep.items[qg.CHECK_SUBTITLE_BOUNDS].status == qg.NOT_EVALUATED
    assert rep.items[qg.CHECK_REQUIRED_SECTIONS].status == qg.NOT_EVALUATED
    assert rep.ok is True
    assert rep.fully_evaluated is False, "没判过的项不许算判过了"


def test_decode_failure_comes_from_the_decode_step(monkeypatch):
    _stub(monkeypatch, decode=(False, "corrupt input packet"))
    rep = qg.check_technical("x.mp4", qg.RenderSpec())
    assert rep.items[qg.CHECK_DECODE].status == qg.FAILED
    assert "corrupt" in rep.items[qg.CHECK_DECODE].detail
    assert rep.ok is False


def test_probe_failure_fails_decode_and_stops_claiming_the_rest(monkeypatch):
    """探测失败 ⇒ 解码直接判失败，其余读不出实测值的判**未判**（不是"通过"）。"""
    _stub(monkeypatch, media=_media(ok=False, error="ffprobe 返回非零",
                                   width=None, height=None, fps=None,
                                   video_codec=None, pixel_format=None,
                                   audio_codec=None, faststart=None,
                                   has_video=False, has_audio=False))
    rep = qg.check_technical("x.mp4", qg.RenderSpec())
    assert rep.items[qg.CHECK_DECODE].status == qg.FAILED
    assert rep.items[qg.CHECK_VIDEO_STREAM].status == qg.FAILED
    assert rep.items[qg.CHECK_RESOLUTION].status == qg.NOT_EVALUATED
    assert rep.items[qg.CHECK_FASTSTART].status == qg.NOT_EVALUATED


def test_missing_video_stream_is_reported_while_audio_is_still_described(monkeypatch):
    _stub(monkeypatch, media=_media(has_video=False, width=None, height=None,
                                   fps=None, video_codec=None, pixel_format=None))
    rep = qg.check_technical("x.mp4", qg.RenderSpec())
    assert rep.items[qg.CHECK_VIDEO_STREAM].status == qg.FAILED
    assert rep.items[qg.CHECK_AUDIO_STREAM].status == qg.OK


def test_missing_audio_fails_when_audio_is_required(monkeypatch):
    _stub(monkeypatch, media=_media(has_audio=False, audio_codec=None))
    rep = qg.check_technical("x.mp4", qg.RenderSpec(require_audio=True))
    assert rep.items[qg.CHECK_AUDIO_STREAM].status == qg.FAILED


def test_audio_check_is_not_evaluated_when_the_plan_does_not_require_it(monkeypatch):
    _stub(monkeypatch, media=_media(has_audio=False, audio_codec=None))
    rep = qg.check_technical("x.mp4", qg.RenderSpec(require_audio=False))
    assert rep.items[qg.CHECK_AUDIO_STREAM].status == qg.NOT_EVALUATED


def test_resolution_mismatch_fails_and_reports_both_numbers(monkeypatch):
    _stub(monkeypatch, media=_media(width=640, height=360))
    rep = qg.check_technical("x.mp4", qg.RenderSpec())
    item = rep.items[qg.CHECK_RESOLUTION]
    assert item.status == qg.FAILED
    assert item.measured == [640, 360]
    assert item.expected == [1080, 1920]


def test_fps_tolerance_is_applied(monkeypatch):
    _stub(monkeypatch, media=_media(fps=29.97))
    assert qg.check_technical("x.mp4", qg.RenderSpec()).items[qg.CHECK_FPS].status == qg.OK
    _stub(monkeypatch, media=_media(fps=25.0))
    assert qg.check_technical("x.mp4", qg.RenderSpec()).items[qg.CHECK_FPS].status == qg.FAILED


@pytest.mark.parametrize("kw,key", [
    ({"video_codec": "hevc"}, qg.CHECK_CODEC),
    ({"pixel_format": "yuv444p"}, qg.CHECK_PIXEL_FORMAT),
])
def test_codec_and_pixel_format_are_compared_as_strings(monkeypatch, kw, key):
    """编码/像素格式是字符串 —— 不能拿 float() 去比（会直接抛 ValueError）。"""
    _stub(monkeypatch, media=_media(**kw))
    assert qg.check_technical("x.mp4", qg.RenderSpec()).items[key].status == qg.FAILED


def test_faststart_false_fails_and_unknown_is_not_evaluated(monkeypatch):
    _stub(monkeypatch, media=_media(faststart=False))
    assert qg.check_technical("x.mp4", qg.RenderSpec()).items[qg.CHECK_FASTSTART].status == qg.FAILED
    _stub(monkeypatch, media=_media(faststart=None))
    assert qg.check_technical("x.mp4", qg.RenderSpec()).items[qg.CHECK_FASTSTART].status == qg.NOT_EVALUATED


def test_duration_delta_tolerance_follows_max_100ms_and_two_frames(monkeypatch):
    spec = _fully_planned_spec(duration_ms=30000)   # 30fps ⇒ 2 帧 = 66.7ms ⇒ 容差取 100ms
    assert spec.duration_tolerance_ms() == 100.0
    _stub(monkeypatch, media=_media(duration_ms=30050))
    assert qg.check_technical("x.mp4", spec).items[qg.CHECK_DURATION].status == qg.OK
    _stub(monkeypatch, media=_media(duration_ms=30200))
    item = qg.check_technical("x.mp4", spec).items[qg.CHECK_DURATION]
    assert item.status == qg.FAILED
    assert item.measured["delta_ms"] == 200


def test_duration_is_not_evaluated_when_either_side_is_unknown(monkeypatch):
    _stub(monkeypatch)
    # 计划没给时长
    assert qg.check_technical("x.mp4", qg.RenderSpec(plan_present=True)).items[
        qg.CHECK_DURATION].status == qg.NOT_EVALUATED
    # 没有计划
    assert qg.check_technical("x.mp4", qg.RenderSpec()).items[
        qg.CHECK_DURATION].status == qg.NOT_EVALUATED
    # 文件时长读不出来
    _stub(monkeypatch, media=_media(duration_ms=None))
    assert qg.check_technical("x.mp4", _fully_planned_spec()).items[
        qg.CHECK_DURATION].status == qg.NOT_EVALUATED


def test_subtitle_boxes_inside_the_safe_area_pass(monkeypatch):
    _stub(monkeypatch)
    spec = _fully_planned_spec(subtitle_boxes=((0.10, 0.60, 0.80, 0.75),))
    item = qg.check_technical("x.mp4", spec).items[qg.CHECK_SUBTITLE_BOUNDS]
    assert item.status == qg.OK
    assert item.measured["boxes"] == 1


def test_subtitle_box_outside_the_safe_area_fails_and_names_the_box(monkeypatch):
    _stub(monkeypatch)
    outside = (0.05, 0.90, 0.90, 0.98)
    spec = _fully_planned_spec(subtitle_boxes=((0.10, 0.60, 0.80, 0.75), outside))
    item = qg.check_technical("x.mp4", spec).items[qg.CHECK_SUBTITLE_BOUNDS]
    assert item.status == qg.FAILED
    assert item.measured["outside"] == [list(outside)]
    assert item.expected["safe_area"] == list(qg.DEFAULT_SAFE_AREA)


def test_empty_subtitle_list_is_ok_not_unjudged(monkeypatch):
    """**"计划说没有字幕"与"没法判字幕"是两回事** —— 前者是空真的通过。"""
    _stub(monkeypatch)
    item = qg.check_technical("x.mp4", _fully_planned_spec(subtitle_boxes=())
                              ).items[qg.CHECK_SUBTITLE_BOUNDS]
    assert item.status == qg.OK
    assert item.measured["boxes"] == 0


def test_subtitle_check_is_unjudged_when_geometry_is_missing(monkeypatch):
    _stub(monkeypatch)
    spec = _fully_planned_spec(subtitle_boxes=None)   # 有计划，但计划没给几何
    item = qg.check_technical("x.mp4", spec).items[qg.CHECK_SUBTITLE_BOUNDS]
    assert item.status == qg.NOT_EVALUATED


def test_required_section_missing_fails(monkeypatch):
    _stub(monkeypatch)
    spec = _fully_planned_spec(required_sections=("hook", "body"),
                               output_sections=("hook",))
    item = qg.check_technical("x.mp4", spec).items[qg.CHECK_REQUIRED_SECTIONS]
    assert item.status == qg.FAILED
    assert item.expected["missing"] == ["body"]


def test_required_sections_are_unjudged_when_output_sections_are_not_supplied(monkeypatch):
    """⭐ 判据必须独立取源。

    契约 §7 的计划里**有** ``segments``；如果这里"缺省就等于计划里的段落"，
    那么"计划说有几段"就会变成"渲染出来就有几段"，这条判据永远成立（恒真空断言）。
    """
    _stub(monkeypatch)
    spec = _fully_planned_spec(required_sections=("hook",), output_sections=None)
    item = qg.check_technical("x.mp4", spec).items[qg.CHECK_REQUIRED_SECTIONS]
    assert item.status == qg.NOT_EVALUATED
    assert "不允许用计划自证" in item.detail


def test_required_sections_is_ok_when_nothing_is_required(monkeypatch):
    _stub(monkeypatch)
    spec = _fully_planned_spec(required_sections=(), output_sections=())
    assert qg.check_technical("x.mp4", spec).items[
        qg.CHECK_REQUIRED_SECTIONS].status == qg.OK


# ================================================================== B 计划解析
def test_plan_duration_uses_the_timeline_end_not_the_sum():
    """契约 §7：「时间线按确定后的真实片段时长累加，**转场重叠必须扣除**」。

    两段各 5000ms、但第二段从 4000ms 就开始（重叠 1000ms）⇒ 末端 9000，不是 10000。
    """
    plan = {"segments": [
        {"section_id": "a", "source_in_ms": 0, "source_out_ms": 5000, "timeline_in_ms": 0},
        {"section_id": "b", "source_in_ms": 0, "source_out_ms": 5000, "timeline_in_ms": 4000},
    ]}
    assert qg.plan_duration_ms(plan) == 9000


def test_plan_duration_falls_back_to_sum_without_timeline_positions():
    plan = {"segments": [
        {"source_in_ms": 0, "source_out_ms": 5000},
        {"source_in_ms": 1000, "source_out_ms": 3000},
    ]}
    assert qg.plan_duration_ms(plan) == 7000


def test_plan_duration_is_null_when_nothing_usable():
    assert qg.plan_duration_ms({"segments": []}) is None
    assert qg.plan_duration_ms({}) is None
    assert qg.plan_duration_ms({"segments": [{"source_in_ms": 5, "source_out_ms": 5}]}) is None


def test_spec_from_plan_reads_the_contract_render_block_and_required_segments():
    plan = {
        "render": {"width": 720, "height": 1280, "fps": 25, "codec": "h264",
                   "pixel_format": "yuv420p"},
        "segments": [
            {"section_id": "hook", "asset_id": "3", "required": True,
             "source_in_ms": 0, "source_out_ms": 2000, "timeline_in_ms": 0},
            {"section_id": "cta", "asset_id": 5, "required": False,
             "source_in_ms": 0, "source_out_ms": 1000, "timeline_in_ms": 2000},
        ],
        "fact_version_ids": ["f1", "f2"],
    }
    spec = qg.spec_from_plan(plan)
    assert (spec.width, spec.height, spec.fps) == (720, 1280, 25.0)
    assert spec.plan_present is True
    assert spec.duration_ms == 3000
    assert spec.required_sections == ("hook",)
    assert spec.asset_ids == (3, 5)
    assert spec.fact_version_ids == ("f1", "f2")


def test_spec_from_plan_never_borrows_plan_segments_as_the_render_output():
    plan = {"segments": [{"section_id": "hook", "required": True,
                          "source_in_ms": 0, "source_out_ms": 1000,
                          "timeline_in_ms": 0}]}
    assert qg.spec_from_plan(plan).output_sections is None
    assert qg.spec_from_plan(plan, output_sections=["hook"]).output_sections == ("hook",)


@pytest.mark.parametrize("subtitles", [
    None,                                       # 字段缺失
    [],                                         # 计划明确说没有字幕
    [{"start_ms": 0}],                          # 有字幕但没几何
    [{"x0": 0.1, "y0": 0.6, "x1": 1.4, "y1": 0.7}],   # 几何不在 0–1
])
def test_spec_from_plan_subtitle_geometry_is_only_taken_when_it_is_real(subtitles):
    plan = {"segments": [], "subtitles": subtitles}
    spec = qg.spec_from_plan(plan)
    if subtitles == []:
        assert spec.subtitle_boxes == ()
    else:
        assert spec.subtitle_boxes is None, "没几何就判不了，不许猜一个默认框"


# ================================================================== C 业务必检
def test_business_check_is_unjudged_without_references(db_session):
    rep = qg.check_business(db_session)
    assert rep.items[qg.CHECK_ASSET_IDENTITY].status == qg.NOT_EVALUATED
    assert rep.items[qg.CHECK_FACT_VERSIONS].status == qg.NOT_EVALUATED
    assert rep.ok is True and rep.fully_evaluated is False


def test_business_identity_check_rejects_a_reference_asset(db_session, tmp_path, source):
    _, variant, _ = make_ready_product(db_session, source())
    a = _asset(db_session, rights="reference")
    _confirm(db_session, a, variant.id)
    db_session.commit()
    rep = qg.check_business(db_session, asset_ids=[a.id])
    item = rep.items[qg.CHECK_ASSET_IDENTITY]
    assert item.status == qg.FAILED
    assert rep.detail["asset_code"] == "REFERENCE_ASSET_IN_PRODUCTION"


def test_business_identity_check_passes_for_a_confirmed_self_shot(db_session, tmp_path, source):
    _, variant, _ = make_ready_product(db_session, source())
    a = _asset(db_session, rights="self_shot")
    _confirm(db_session, a, variant.id)
    db_session.commit()
    rep = qg.check_business(db_session, asset_ids=[a.id])
    assert rep.items[qg.CHECK_ASSET_IDENTITY].status == qg.OK
    assert rep.detail == {}


def test_business_fact_check_flags_a_superseded_version(db_session, tmp_path, source):
    _, variant, _ = make_ready_product(db_session, source())
    v1 = catalog.create_fact_version(
        db_session, variant=variant,
        facts={"length_cm": {"value": 45, "source": "OWNER_MEASURED", "evidence": ["m1"]}},
        approve=True, approved_by="店主张三")
    catalog.create_fact_version(
        db_session, variant=variant,
        facts={"length_cm": {"value": 50, "source": "OWNER_MEASURED", "evidence": ["m2"]}},
        approve=True, approved_by="店主张三")
    db_session.commit()
    rep = qg.check_business(db_session, fact_version_ids=[v1.id])
    item = rep.items[qg.CHECK_FACT_VERSIONS]
    assert item.status == qg.FAILED
    assert rep.detail["fact_code"] == qg.STALE_INPUT
    assert rep.detail["stale_fact_version_ids"] == [v1.id]


def test_business_fact_check_flags_a_version_that_does_not_exist(db_session):
    rep = qg.check_business(db_session, fact_version_ids=["nope"])
    assert rep.items[qg.CHECK_FACT_VERSIONS].status == qg.FAILED
    assert rep.detail["missing_fact_version_ids"] == ["nope"]


def test_business_fact_check_passes_for_the_latest_version(db_session, tmp_path, source):
    _, variant, _ = make_ready_product(db_session, source())
    v1 = catalog.create_fact_version(
        db_session, variant=variant,
        facts={"length_cm": {"value": 45, "source": "OWNER_MEASURED", "evidence": ["m1"]}},
        approve=True, approved_by="店主张三")
    db_session.commit()
    rep = qg.check_business(db_session, fact_version_ids=[v1.id])
    assert rep.items[qg.CHECK_FACT_VERSIONS].status == qg.OK
    # 这条用例只给了事实引用、没给素材引用 ⇒ 身份那项**未判**（不是"通过"）
    assert rep.items[qg.CHECK_ASSET_IDENTITY].status == qg.NOT_EVALUATED
    assert rep.fully_evaluated is False


# ================================================================== D 人工复核
_ALL_TRUE = {k: True for k in qg.REVIEW_ITEMS}


def test_review_rejects_approval_when_any_item_failed():
    checks = {**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False}
    with pytest.raises(qg.QualityGateError) as e:
        qg.build_review(checks=checks, decision="APPROVED", reviewer="张三")
    assert "颜色真实" in str(e.value)


def test_review_rejects_approval_when_some_items_were_not_ticked():
    checks = {k: True for k in qg.REVIEW_ITEMS[:3]}
    with pytest.raises(qg.QualityGateError) as e:
        qg.build_review(checks=checks, decision="APPROVED", reviewer="张三")
    assert "尚未复核" in str(e.value)


def test_review_requires_a_reason_when_returning():
    with pytest.raises(qg.QualityGateError) as e:
        qg.build_review(checks={**_ALL_TRUE, qg.REVIEW_DISPLAY_VISIBLE: False},
                        decision="NEEDS_FIX", reviewer="张三")
    assert "原因" in str(e.value)


def test_review_requires_a_reviewer():
    with pytest.raises(qg.QualityGateError) as e:
        qg.build_review(checks=_ALL_TRUE, decision="APPROVED", reviewer="  ")
    assert "复核人" in str(e.value)


def test_review_rejects_unknown_items_and_unknown_decisions():
    with pytest.raises(qg.QualityGateError):
        qg.build_review(checks={**_ALL_TRUE, "vibes_ok": True}, decision="APPROVED",
                        reviewer="张三")
    with pytest.raises(qg.QualityGateError):
        qg.build_review(checks=_ALL_TRUE, decision="LGTM", reviewer="张三")


def test_review_accepts_a_complete_approval_and_records_the_current_decision():
    rep = qg.build_review(checks=_ALL_TRUE, decision="approved", reviewer=" 张三 ")
    assert rep.decision == "APPROVED" and rep.approved is True
    assert rep.reviewer == "张三"
    assert rep.unreviewed == ()
    assert rep.as_dict()["labels"][qg.REVIEW_PRODUCT_MATCH] == "商品/规格正确"


def test_review_can_return_a_subset_when_not_approving():
    rep = qg.build_review(
        checks={qg.REVIEW_DISPLAY_VISIBLE: False},
        decision="NEEDS_FIX", reason="第 2 段佩戴看不见",
        rejections=[qg.ReviewRejection(item=qg.REVIEW_DISPLAY_VISIBLE, shot_id="shot-2",
                                       note="手腕被袖口挡住")],
        reviewer="张三")
    assert rep.approved is False
    assert rep.unreviewed, "没勾的项要如实列出来"
    assert rep.failed_items == (qg.REVIEW_DISPLAY_VISIBLE,)
    assert rep.rejected_items == (qg.REVIEW_DISPLAY_VISIBLE,)
    assert rep.as_dict()["rejections"][0]["shot_id"] == "shot-2"


# ---------------------------------------------- D2 T25：退回必须指向具体镜头/事实
def test_review_returning_requires_a_pointer_to_a_concrete_shot_or_fact():
    """★ T25 原文「关键项任何一项失败都退回具体镜头/事实」—— 只写自由文本不算。"""
    with pytest.raises(qg.QualityGateError) as e:
        qg.build_review(checks={**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False},
                        decision="NEEDS_FIX", reason="颜色不对", reviewer="张三")
    assert "具体镜头/事实" in str(e.value)
    assert "颜色真实" in str(e.value)


def test_review_approval_may_not_carry_rejections():
    with pytest.raises(qg.QualityGateError) as e:
        qg.build_review(checks=_ALL_TRUE, decision="APPROVED", reviewer="张三",
                        rejections=[qg.ReviewRejection(item=qg.REVIEW_COLOR_TRUE,
                                                       fact_version_id="fv-1")])
    assert "批准" in str(e.value)


def test_review_rejects_a_pointer_that_is_not_a_failed_item():
    with pytest.raises(qg.QualityGateError) as e:
        qg.build_review(checks={**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False},
                        decision="REJECTED", reason="颜色不真实",
                        rejections=[
                            qg.ReviewRejection(item=qg.REVIEW_COLOR_TRUE, shot_id="shot-1"),
                            qg.ReviewRejection(item=qg.REVIEW_SPEECH_NATURAL,
                                               shot_id="shot-2")],
                        reviewer="张三")
    assert "并未判为失败" in str(e.value)
    assert "口播自然可懂" in str(e.value)


def test_review_lists_every_failed_item_that_lacks_a_pointer():
    """两个失败项只指了一个 ⇒ 报出的必须是**没指的那个**（不能只说"有失败项"）。"""
    with pytest.raises(qg.QualityGateError) as e:
        qg.build_review(checks={**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False,
                                qg.REVIEW_SINGLE_SELLING_POINT: False},
                        decision="NEEDS_FIX", reason="两处都要改",
                        rejections=[qg.ReviewRejection(item=qg.REVIEW_COLOR_TRUE,
                                                       shot_id="shot-1")],
                        reviewer="张三")
    assert "主要卖点单一" in str(e.value)
    assert "颜色真实" not in str(e.value)


def test_review_rejection_must_name_a_shot_asset_or_fact():
    with pytest.raises(qg.QualityGateError) as e:
        qg.build_review(checks={**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False},
                        decision="NEEDS_FIX", reason="颜色不真实",
                        rejections=[qg.ReviewRejection(item=qg.REVIEW_COLOR_TRUE)],
                        reviewer="张三")
    assert "具体镜头/素材/事实" in str(e.value)


def test_review_rejection_must_name_a_known_item():
    with pytest.raises(qg.QualityGateError) as e:
        qg.build_review(checks={**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False},
                        decision="NEEDS_FIX", reason="颜色不真实",
                        rejections=[qg.ReviewRejection(item="vibes_off", shot_id="shot-1")],
                        reviewer="张三")
    assert "未知复核项" in str(e.value)


def test_review_rejection_can_point_at_a_fact_version_not_only_a_shot():
    """指向可以是**镜头**，也可以是**事实版本** —— 串货/虚假承诺退的是事实，不是画面。"""
    rep = qg.build_review(
        checks={**_ALL_TRUE, qg.REVIEW_HOOK_CONSISTENT: False},
        decision="REJECTED", reason="开头承诺了不存在的防水等级",
        rejections=[qg.ReviewRejection(item=qg.REVIEW_HOOK_CONSISTENT,
                                       fact_version_id="fv-waterproof-1",
                                       note="口播称 IPX8，事实版本里没有这一条")],
        reviewer="张三")
    view = rep.as_dict()["rejections"][0]
    assert view["fact_version_id"] == "fv-waterproof-1"
    assert view["targets"] == ["fact:fv-waterproof-1"]
    assert view["label"] == "开头与后文承诺一致"


def test_review_rejection_accepts_a_plain_mapping_from_the_api_layer():
    rep = qg.build_review(checks={**_ALL_TRUE, qg.REVIEW_DISPLAY_VISIBLE: False},
                          decision="NEEDS_FIX", reason="第 1 段看不清",
                          rejections=[{"item": qg.REVIEW_DISPLAY_VISIBLE,
                                       "asset_id": 42, "note": "翻包镜头抖"}],
                          reviewer="张三")
    assert rep.rejections[0].asset_id == 42
    assert rep.rejections[0].targets == ("asset:42",)


def test_review_return_can_point_at_several_items_at_once():
    rep = qg.build_review(
        checks={**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False,
                qg.REVIEW_SINGLE_SELLING_POINT: False},
        decision="NEEDS_FIX", reason="既偏色又三个卖点并列",
        rejections=[qg.ReviewRejection(item=qg.REVIEW_COLOR_TRUE, fact_version_id="fv-1"),
                    qg.ReviewRejection(item=qg.REVIEW_SINGLE_SELLING_POINT,
                                       shot_id="shot-3",
                                       note="第 3 段并列讲了三档容量")],
        reviewer="张三")
    assert rep.failed_items == (qg.REVIEW_COLOR_TRUE, qg.REVIEW_SINGLE_SELLING_POINT)
    assert rep.rejected_items == (qg.REVIEW_COLOR_TRUE, qg.REVIEW_SINGLE_SELLING_POINT)
    assert len(rep.rejections) == 2


def test_review_checklist_is_c03_verbatim_plus_the_t25_extras():
    """★ 复核清单的**组成**：C-03 八项逐字保留在前，T25 与 C-03 不等价的四项补在后。

    两处原文（都逐字抄进断言，改措辞就变红）：
      * 主 PRD §10 C-03：「商品/规格正确、口播自然可懂、句子完整、字幕正确、
        展示看得清、音乐不盖人声、颜色真实、开头与后文承诺一致」
      * 验收矩阵 T25 预期：「开头可理解、主要卖点单一、展示足以支撑口播、
        佩戴与细节可辨、无明显色偏、字幕不挡商品、声音可听清」
    """
    # ① C-03 八项：**顺序与措辞逐字**（既有 ``REVIEW_ITEMS[:3]`` 依赖这个顺序）
    assert list(qg.REVIEW_ITEMS[:8]) == [
        qg.REVIEW_PRODUCT_MATCH, qg.REVIEW_SPEECH_NATURAL, qg.REVIEW_SENTENCE_COMPLETE,
        qg.REVIEW_SUBTITLE_CORRECT, qg.REVIEW_DISPLAY_VISIBLE, qg.REVIEW_MUSIC_UNDER_VOICE,
        qg.REVIEW_COLOR_TRUE, qg.REVIEW_HOOK_CONSISTENT]
    assert [qg.REVIEW_LABELS[k] for k in qg.REVIEW_ITEMS[:8]] == [
        "商品/规格正确", "口播自然可懂", "句子完整", "字幕正确",
        "展示看得清", "音乐不盖人声", "颜色真实", "开头与后文承诺一致"]

    # ② T25 里与 C-03 **不等价**的四项（其余三项已由上面某项承载，不重复立）
    assert [qg.REVIEW_LABELS[k] for k in qg.REVIEW_ITEMS[8:]] == [
        "开头能看懂", "主要卖点单一", "展示足以支撑口播", "字幕不遮挡商品"]
    assert len(qg.REVIEW_ITEMS) == 12 and len(set(qg.REVIEW_ITEMS)) == 12

    # ③ 每项都说得出出处（界面要显示"这条从哪条规格来"）
    assert set(qg.REVIEW_SOURCES) == set(qg.REVIEW_ITEMS)
    assert set(qg.REVIEW_LABELS) == set(qg.REVIEW_ITEMS)
    assert qg.REVIEW_SOURCES[qg.REVIEW_HOOK_CONSISTENT] == "主PRD §10 C-03"
    assert qg.REVIEW_SOURCES[qg.REVIEW_SUBTITLE_CLEAR_OF_PRODUCT] == "验收矩阵 T25 预期"
    assert qg.REVIEW_SOURCES[qg.REVIEW_HOOK_UNDERSTANDABLE] == "验收矩阵 T25 预期"


# ================================================================== E 汇总判定
def test_verdict_is_not_publishable_while_checks_are_unjudged(monkeypatch):
    """⭐ 「没判过」≠「判过了没问题」。

    没有编辑计划 ⇒ 时长/字幕/必需段三项未判 ⇒ **即使没有一条失败**，也不许标可发布。
    """
    _stub(monkeypatch)
    verdict = qg.evaluate(qg.check_technical("x.mp4", qg.RenderSpec()))
    assert verdict.technical.ok is True
    assert verdict.code is None
    assert verdict.publishable is False


def test_verdict_is_not_publishable_without_human_review(monkeypatch, db_session, tmp_path, source):
    _stub(monkeypatch)
    _, variant, _ = make_ready_product(db_session, source())
    a = _asset(db_session)
    _confirm(db_session, a, variant.id)
    v1 = catalog.create_fact_version(
        db_session, variant=variant,
        facts={"length_cm": {"value": 45, "source": "OWNER_MEASURED", "evidence": ["m"]}},
        approve=True, approved_by="店主张三")
    db_session.commit()
    spec = _fully_planned_spec(asset_ids=(a.id,), fact_version_ids=(v1.id,))
    verdict = qg.gate_file("x.mp4", spec, db=db_session)
    assert verdict.code is None
    assert verdict.technical.fully_evaluated is True
    assert verdict.business.fully_evaluated is True
    assert verdict.publishable is False, "人工那层没做，就不许可发布"


def test_verdict_is_publishable_only_when_all_three_layers_agree(monkeypatch, db_session,
                                                                tmp_path, source):
    _stub(monkeypatch)
    _, variant, _ = make_ready_product(db_session, source())
    a = _asset(db_session)
    _confirm(db_session, a, variant.id)
    v1 = catalog.create_fact_version(
        db_session, variant=variant,
        facts={"length_cm": {"value": 45, "source": "OWNER_MEASURED", "evidence": ["m"]}},
        approve=True, approved_by="店主张三")
    db_session.commit()
    spec = _fully_planned_spec(asset_ids=(a.id,), fact_version_ids=(v1.id,))
    path = tmp_path / "reviewed.mp4"
    path.write_bytes(b"reviewed-file")
    review = qg.build_review(checks=_ALL_TRUE, decision="APPROVED", reviewer="张三",
                             file_hash=qg.file_hash_of(path))
    verdict = qg.gate_file(path, spec, db=db_session, review=review)
    assert verdict.code is None
    assert verdict.publishable is True


# ------------------------------- E2 T25 负例：文件有效（机械 PASS）但人工退回
def _three_layer_ready(db_session, source, monkeypatch):
    """三层都判得了的现场：机械（stub 成合规媒体）+ 业务（身份/事实齐备）+ 人工（未做）。"""
    _stub(monkeypatch)
    _, variant, _ = make_ready_product(db_session, source())
    a = _asset(db_session)
    _confirm(db_session, a, variant.id)
    v1 = catalog.create_fact_version(
        db_session, variant=variant,
        facts={"length_cm": {"value": 45, "source": "OWNER_MEASURED", "evidence": ["m"]}},
        approve=True, approved_by="店主张三")
    db_session.commit()
    return _fully_planned_spec(asset_ids=(a.id,), fact_version_ids=(v1.id,))


def test_t25_valid_file_but_wearability_invisible_is_returned_not_published(
        monkeypatch, db_session, tmp_path, source):
    """★ T25 负例原形：「**文件有效但佩戴不可见**」。

    机械必检**全判过**（文件本身没毛病）—— 但「展示看得清」判不通过并退回具体镜头
    ⇒ `publishable` 必须为假。这正是 T24 末句「机械通过**独立于**人工内容审核」的
    可观察形态：一处全绿、一处退回，两件事同时成立。
    """
    spec = _three_layer_ready(db_session, source, monkeypatch)
    review = qg.build_review(
        checks={**_ALL_TRUE, qg.REVIEW_DISPLAY_VISIBLE: False},
        decision="NEEDS_FIX", reason="第 2 段手腕被袖口挡住，佩戴看不见",
        rejections=[qg.ReviewRejection(item=qg.REVIEW_DISPLAY_VISIBLE,
                                       shot_id="shot-2", note="袖口遮挡")],
        reviewer="张三")
    verdict = qg.gate_file("x.mp4", spec, db=db_session, review=review)

    # 机械 / 业务那两层：干干净净（文件有效）
    assert verdict.technical.failed == () and verdict.technical.fully_evaluated is True
    assert verdict.business.failed == () and verdict.business.fully_evaluated is True
    assert verdict.code is None
    # 人工那层：退了，且退到**具体镜头**
    assert verdict.review.approved is False
    assert verdict.review.rejections[0].shot_id == "shot-2"
    assert verdict.publishable is False, "机械全过也要因人工退回而不可发布"

    out = qg.publishable_from_stored(verdict.as_dict(), review)
    assert out["publishable"] is False
    assert out["failed_items"] == [qg.REVIEW_DISPLAY_VISIBLE]
    assert out["rejections"][0]["targets"] == ["shot:shot-2"]
    assert "人工复核决定" in " ".join(out["blocking_reasons"])


@pytest.mark.parametrize("item,rejection_kw,reason", [
    (qg.REVIEW_COLOR_TRUE, {"shot_id": "shot-1"}, "饰品颜色失真：实拍偏黄"),
    (qg.REVIEW_HOOK_CONSISTENT, {"fact_version_id": "fv-waterproof"},
     "开头承诺了事实版本里没有的防水等级（无依据承诺）"),
    (qg.REVIEW_SINGLE_SELLING_POINT, {"shot_id": "shot-3"},
     "第 3 段并列讲了三档容量，主要卖点不单一"),
    (qg.REVIEW_SUBTITLE_CLEAR_OF_PRODUCT, {"shot_id": "shot-1"},
     "字幕压在项链主体上，挡住了细节"),
])
def test_t25_negative_variants_all_block_publishing(item, rejection_kw, reason,
                                                    monkeypatch, db_session, tmp_path, source):
    """颜色失真 / 无依据承诺 / 多卖点 / 字幕挡商品：机械全过，人工各退一项 ⇒ 一律不可发布。"""
    spec = _three_layer_ready(db_session, source, monkeypatch)
    review = qg.build_review(checks={**_ALL_TRUE, item: False}, decision="REJECTED",
                             reason=reason,
                             rejections=[qg.ReviewRejection(item=item, **rejection_kw)],
                             reviewer="张三")
    verdict = qg.gate_file("x.mp4", spec, db=db_session, review=review)
    assert verdict.technical.failed == (), "机械那层不该因为人工的判定而变红"
    assert verdict.code is None
    assert verdict.publishable is False
    out = qg.publishable_from_stored(verdict.as_dict(), review)
    assert out["publishable"] is False and out["failed_items"] == [item]
    # 退回指向带上中文名 —— 界面/报告靠它显示"退的是哪一条"
    assert out["rejections"][0]["label"] == qg.REVIEW_LABELS[item]
    assert out["review"]["decision"] == "REJECTED"


def test_t25_same_review_approving_all_items_becomes_publishable(monkeypatch, db_session,
                                                                tmp_path, source):
    """**反向对照**：同一现场，把那一项改判为通过并批准 ⇒ 立刻变成可发布。

    没有这一条，"不可发布"就可能是别的原因（业务没判、机械没判）造成的假象。
    """
    spec = _three_layer_ready(db_session, source, monkeypatch)
    path = tmp_path / "reviewed.mp4"
    path.write_bytes(b"reviewed-file")
    review = qg.build_review(checks=_ALL_TRUE, decision="APPROVED", reviewer="张三",
                             file_hash=qg.file_hash_of(path))
    verdict = qg.gate_file(path, spec, db=db_session, review=review)
    assert verdict.publishable is True
    assert qg.publishable_from_stored(verdict.as_dict(), review)["publishable"] is True


def test_verdict_code_is_quality_failed_when_mechanical_fails(monkeypatch):
    _stub(monkeypatch, media=_media(width=1, height=1))
    verdict = qg.evaluate(qg.check_technical("x.mp4", _fully_planned_spec()))
    assert verdict.code == qg.QUALITY_FAILED
    assert verdict.publishable is False


def test_verdict_keeps_the_specific_business_code_instead_of_a_generic_one(db_session):
    """契约 §12 有独立码 ⇒ 业务原因要如实上报，不塌成笼统的 QUALITY_FAILED。"""
    business = qg.check_business(db_session, fact_version_ids=["nope"])
    verdict = qg.evaluate(
        qg.TechnicalReport(items={k: qg.CheckItem(qg.OK) for k in qg.TECHNICAL_CHECKS}),
        business)
    assert verdict.code == qg.STALE_INPUT


def test_publishable_from_stored_uses_the_review_passed_in_not_the_stored_one():
    """⭐ 库里那份是**上一次**复核的结论；拿旧结论覆盖本次决定，等于复核白做。"""
    stored = qg.QualityVerdict(
        code=None,
        technical=qg.TechnicalReport(items={k: qg.CheckItem(qg.OK) for k in qg.TECHNICAL_CHECKS},
                                     file_hash="1" * 64),
        business=qg.BusinessReport(items={k: qg.CheckItem(qg.OK) for k in qg.BUSINESS_CHECKS}),
    ).as_dict()
    approved = qg.build_review(checks=_ALL_TRUE, decision="APPROVED", reviewer="张三",
                               file_hash="1" * 64)
    rejected = qg.build_review(checks={qg.REVIEW_COLOR_TRUE: False},
                               decision="NEEDS_FIX", reason="颜色偏",
                               rejections=[qg.ReviewRejection(
                                   item=qg.REVIEW_COLOR_TRUE, shot_id="shot-1")],
                               reviewer="李四")
    assert qg.publishable_from_stored(stored, approved)["publishable"] is True
    assert qg.publishable_from_stored(stored, rejected)["publishable"] is False


def test_publishable_from_stored_is_false_without_any_report():
    out = qg.publishable_from_stored(None, None)
    assert out["publishable"] is False
    assert out["status"] == qg.NOT_EVALUATED


# ================================================================== F HTTP
def _make_out(db, path, **kw):
    vo = VideoOut(file_path=str(path), status="待微调", **kw)
    db.add(vo)
    db.commit()
    db.refresh(vo)
    return vo


def test_get_quality_distinguishes_never_run_from_passed(db_session, client):
    vo = _make_out(db_session, "D:/media/out.mp4")
    resp = client.get(f"/api/v1/renders/{vo.id}/quality")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["quality_report"] is None, "没跑过必须是 null，不能是空对象"


def test_get_quality_carries_the_review_checklist_and_the_plan_scope(db_session, client):
    """★ 界面渲染勾选位与指向候选的**唯一来源**是后端 —— 前端不许自己写死一份清单。"""
    plan = _make_plan(db_session, plan_id="plan-ui", shot_id="shot-9", asset_id=7,
                      fact_version_ids=("fv-9",))
    vo = _make_out(db_session, "D:/media/out.mp4", plan_id=plan.id)
    data = client.get(f"/api/v1/renders/{vo.id}/quality").json()["data"]
    assert data["review_items"] == list(qg.REVIEW_ITEMS)
    assert data["review_labels"][qg.REVIEW_SINGLE_SELLING_POINT] == "主要卖点单一"
    assert data["review_sources"][qg.REVIEW_HOOK_UNDERSTANDABLE] == "验收矩阵 T25 预期"
    assert data["plan_id"] == "plan-ui"
    assert data["plan_scope"] == {"plan_id": "plan-ui", "shot_ids": ["shot-9"],
                                  "asset_ids": [7], "fact_version_ids": ["fv-9"]}


def test_get_quality_reports_a_missing_plan_scope_as_null(db_session, client):
    vo = _make_out(db_session, "D:/media/out.mp4")  # 无 plan_id
    data = client.get(f"/api/v1/renders/{vo.id}/quality").json()["data"]
    assert data["plan_scope"] is None, "没计划就是 null（界面要如实说明），不是空对象"


def test_quality_endpoints_404_on_an_unknown_render(client):
    assert client.get("/api/v1/renders/999999/quality").status_code == 404
    assert client.post("/api/v1/renders/999999/quality").status_code == 404


def test_post_quality_persists_the_report_and_does_not_touch_status(db_session, client, monkeypatch):
    """⭐ 主 PRD §10 C-03：「异常导致 QUALITY_FAILED，**不自动标记可发布**」。

    所以质检**不许**改 ``status`` —— 它只是产出证据。
    """
    monkeypatch.setattr(qg, "gate_file", lambda *a, **k: qg.evaluate(
        qg.TechnicalReport(items={k: qg.CheckItem(qg.FAILED) for k in qg.TECHNICAL_CHECKS})))
    vo = _make_out(db_session, "D:/media/out.mp4")
    resp = client.post(f"/api/v1/renders/{vo.id}/quality", json={})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["quality_report"]["status"] == qg.QUALITY_FAILED
    assert data["status"] == "待微调", "质检不许改 status"
    assert data["review_report"] is None


def test_post_quality_404_when_the_render_has_no_file(db_session, client):
    vo = _make_out(db_session, "")
    resp = client.post(f"/api/v1/renders/{vo.id}/quality", json={})
    assert resp.status_code == 404
    assert "MEDIA_MISSING" in resp.json()["detail"]


def test_post_quality_rejects_a_bad_safe_area(db_session, client):
    vo = _make_out(db_session, "D:/media/out.mp4")
    resp = client.post(f"/api/v1/renders/{vo.id}/quality",
                       json={"safe_area": [0.1, 0.2, 1.5]})
    assert resp.status_code == 400
    assert "INVALID_FILTER" in resp.json()["detail"]


def test_post_review_persists_and_returns_a_verdict(db_session, client, tmp_path):
    path = tmp_path / "out.mp4"
    path.write_bytes(b"reviewed-file")
    vo = _make_out(db_session, path)
    resp = client.post(f"/api/v1/renders/{vo.id}/review",
                       json={"checks": _ALL_TRUE, "decision": "APPROVED", "reviewer": "张三"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["review_report"]["decision"] == "APPROVED"
    assert data["verdict"]["publishable"] is False, "还没有机械报告，不许可发布"
    assert data["verdict"]["blocking_reasons"] == ["尚无机械必检报告"]
    assert data["review_items"] == list(qg.REVIEW_ITEMS)


def test_post_review_rejects_an_approval_with_a_failed_item(db_session, client):
    vo = _make_out(db_session, "D:/media/out.mp4")
    checks = {**_ALL_TRUE, qg.REVIEW_PRODUCT_MATCH: False}
    resp = client.post(f"/api/v1/renders/{vo.id}/review",
                       json={"checks": checks, "decision": "APPROVED", "reviewer": "张三"})
    assert resp.status_code == 400
    assert "INVALID_REVIEW" in resp.json()["detail"]
    assert vo.review_report is None, "被拒收的复核不许落库"


def test_post_review_404_on_an_unknown_render(client):
    resp = client.post("/api/v1/renders/999999/review",
                       json={"checks": _ALL_TRUE, "decision": "APPROVED", "reviewer": "张三"})
    assert resp.status_code == 404


# ------------------------------------------- F2 T25：退回指向 + 计划内校验
def _make_plan(db, *, plan_id="plan-1", shot_id="shot-1", asset_id=1,
               fact_version_ids=("fv-1",)) -> EditPlan:
    plan = EditPlan(
        id=plan_id, brief_id="brief-1", brief_version=1, version=1,
        input_hash="0" * 64, seed=0,
        segments=[{"section_id": "s1", "shot_id": shot_id, "asset_id": asset_id,
                   "source_in_ms": 0, "source_out_ms": 2000, "timeline_in_ms": 0,
                   "required": True}],
        source_refs={"template_version_id": "tv-1",
                     "fact_version_ids": list(fact_version_ids),
                     "objective": "只讲一个卖点"},
        status="NEEDS_REVIEW")
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def test_post_review_return_without_a_pointer_is_rejected(db_session, client):
    """API 层也要拦住"只写原因、没有指向"的退回（T25 原文）。"""
    vo = _make_out(db_session, "D:/media/out.mp4")
    resp = client.post(f"/api/v1/renders/{vo.id}/review",
                       json={"checks": {**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False},
                             "decision": "NEEDS_FIX", "reason": "颜色不对",
                             "reviewer": "张三"})
    assert resp.status_code == 400
    assert "INVALID_REVIEW" in resp.json()["detail"]
    assert "具体镜头/事实" in resp.json()["detail"]
    assert vo.review_report is None


def test_post_review_persists_rejections_and_says_no_plan_scope_check_was_done(
        db_session, client):
    """★ 三态：成片**没有关联计划**时，计划内指向校验**没做** —— 不许写成"校验通过"。"""
    vo = _make_out(db_session, "D:/media/out.mp4")  # plan_id 为空
    resp = client.post(
        f"/api/v1/renders/{vo.id}/review",
        json={"checks": {**_ALL_TRUE, qg.REVIEW_DISPLAY_VISIBLE: False},
              "decision": "NEEDS_FIX", "reason": "第 2 段佩戴看不见",
              "rejections": [{"item": qg.REVIEW_DISPLAY_VISIBLE, "shot_id": "whatever-1",
                              "note": "手腕被袖口挡住"}],
              "reviewer": "张三"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["review_report"]["decision"] == "NEEDS_FIX"
    assert data["rejection_scope"]["checked"] is False, "没计划就必须如实说没做校验"
    assert "plan_id" in data["rejection_scope"]["reason"] or "计划" in data["rejection_scope"]["reason"]
    # 结论里直接看得到退到了哪
    assert data["verdict"]["failed_items"] == [qg.REVIEW_DISPLAY_VISIBLE]
    assert data["verdict"]["rejections"][0]["shot_id"] == "whatever-1"
    assert data["verdict"]["rejections"][0]["label"] == "展示看得清"
    # 复核清单的组成与来源也一并透出（界面要显示"这条从哪条规格来"）
    assert data["review_items"] == list(qg.REVIEW_ITEMS)
    assert data["review_sources"][qg.REVIEW_SINGLE_SELLING_POINT] == "验收矩阵 T25 预期"


def test_post_review_accepts_a_rejection_inside_the_plan(db_session, client):
    plan = _make_plan(db_session, plan_id="plan-in", shot_id="shot-7", asset_id=42,
                      fact_version_ids=("fv-color",))
    vo = _make_out(db_session, "D:/media/out.mp4", plan_id=plan.id)
    resp = client.post(
        f"/api/v1/renders/{vo.id}/review",
        json={"checks": {**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False},
              "decision": "NEEDS_FIX", "reason": "第 1 段色偏",
              "rejections": [{"item": qg.REVIEW_COLOR_TRUE, "shot_id": "shot-7",
                              "fact_version_id": "fv-color", "note": "实拍偏黄"}],
              "reviewer": "张三"})
    assert resp.status_code == 200
    scope = resp.json()["data"]["rejection_scope"]
    assert scope["checked"] is True and scope["plan_id"] == "plan-in"
    assert scope["checked_against"]["shot_ids"] == ["shot-7"]
    assert scope["checked_against"]["asset_ids"] == [42]
    assert scope["checked_against"]["fact_version_ids"] == ["fv-color"]


def test_post_review_400_when_a_rejection_points_outside_the_plan(db_session, client):
    """★ 指向**不属于本计划**的镜头/事实 ⇒ 拒收（不许把退回挂到别的片上）。"""
    plan = _make_plan(db_session, plan_id="plan-x", shot_id="shot-1", asset_id=1,
                      fact_version_ids=("fv-1",))
    vo = _make_out(db_session, "D:/media/out.mp4", plan_id=plan.id)
    for bad in ({"item": qg.REVIEW_COLOR_TRUE, "shot_id": "shot-999"},
                {"item": qg.REVIEW_COLOR_TRUE, "asset_id": 999},
                {"item": qg.REVIEW_COLOR_TRUE, "fact_version_id": "fv-nope"}):
        resp = client.post(
            f"/api/v1/renders/{vo.id}/review",
            json={"checks": {**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False},
                  "decision": "NEEDS_FIX", "reason": "色偏",
                  "rejections": [bad], "reviewer": "张三"})
        assert resp.status_code == 400, bad
        assert "不属于该计划" in resp.json()["detail"], bad
    db_session.refresh(vo)
    assert vo.review_report is None, "被拒收的复核不许落库"


# ================================================================== G 真实媒体
_FFMPEG = config.FFMPEG_BIN


def _render(path: Path, *, size="1080x1920", movflags=True, dur=2) -> None:
    cmd = [_FFMPEG, "-v", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc=size={size}:rate=30:duration={dur}",
           "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
           "-map", "0:v:0", "-map", "1:a:0",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"]
    if movflags:
        cmd += ["-movflags", "+faststart"]
    cmd += [str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="ignore")
    if r.returncode != 0:
        pytest.skip(f"本机 ffmpeg 无法生成测试素材：{(r.stderr or '')[-200:]}")


@pytest.fixture(scope="module")
def real_files(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("qg-media")
    good = tmp / "good.mp4"
    nofast = tmp / "nofast.mp4"
    _render(good)
    _render(nofast, movflags=False)
    data = good.read_bytes()
    trunc = tmp / "trunc.mp4"
    trunc.write_bytes(data[: len(data) // 2])
    return {"good": good, "nofast": nofast, "trunc": trunc}


def test_real_good_file_passes_every_mechanical_check_that_is_judgeable(real_files):
    spec = _fully_planned_spec(duration_ms=2000)
    rep = qg.check_technical(real_files["good"], spec)
    bad = {k: v.as_dict() for k, v in rep.items.items() if v.status != qg.OK}
    assert bad == {}, f"合规产物不该有非 OK 项：{bad}"
    assert rep.fully_evaluated is True
    assert rep.media["video_codec"] == "h264"
    assert rep.media["pixel_format"] == "yuv420p"


def test_real_file_without_faststart_is_caught(real_files):
    """反向对照：同一段编码、只差 ``-movflags`` ⇒ 只有 faststart 一项变红。"""
    rep = qg.check_technical(real_files["nofast"], _fully_planned_spec(duration_ms=2000))
    assert rep.items[qg.CHECK_FASTSTART].status == qg.FAILED
    others = [k for k in qg.TECHNICAL_CHECKS
              if k not in (qg.CHECK_FASTSTART,) and rep.items[k].status != qg.OK]
    assert others == [], f"除 faststart 外不该有别的问题：{others}"
    assert qg.faststart_ready(real_files["good"]) is True
    assert qg.faststart_ready(real_files["nofast"]) is False
    assert qg.faststart_ready("D:/nope/none.mp4") is None


def test_real_truncated_file_fails_the_decode_check(real_files):
    """⭐ 证明 ``-xerror`` 是承重的。

    实测：同一截断文件，去掉 ``-xerror`` 时 ffmpeg **exit=0**（只打警告），
    加上它才 exit=183 —— 没有它，"可完整解码"这条判据是空真。
    """
    ok, err = qg.decode_ok(real_files["trunc"])
    assert ok is False and err
    rep = qg.check_technical(real_files["trunc"], _fully_planned_spec(duration_ms=2000))
    assert rep.items[qg.CHECK_DECODE].status == qg.FAILED
    # 反向对照：不带 -xerror 时同一文件返回 0
    relaxed = subprocess.run([_FFMPEG, "-v", "error", "-i", str(real_files["trunc"]),
                              "-f", "null", "-"], capture_output=True, text=True,
                             encoding="utf-8", errors="ignore")
    assert relaxed.returncode == 0, "若这里也非 0，则本条'反向对照'失去意义，需重写"


def test_real_probe_reads_the_contract_defaults(real_files):
    media = qg.probe_media(real_files["good"])
    assert media["ok"] is True
    assert (media["width"], media["height"]) == (1080, 1920)
    assert abs(media["fps"] - 30.0) < 0.01
    assert media["has_audio"] is True and media["audio_codec"] == "aac"
    assert media["duration_ms"] and abs(media["duration_ms"] - 2000) <= 100


def test_real_probe_on_a_missing_file_reports_instead_of_raising(tmp_path):
    media = qg.probe_media(tmp_path / "nope.mp4")
    assert media["ok"] is False
    assert "不存在" in media["error"]
    rep = qg.check_technical(tmp_path / "nope.mp4")
    assert rep.items[qg.CHECK_DECODE].status == qg.FAILED


# ================================================================== H 接线
def test_ensure_faststart_remuxes_only_when_needed(real_files):
    """⭐ 接线：``editing._ensure_faststart`` 的"已经是 faststart 就跳过"这一支。

    注入把那个 ``if`` 短路掉时，本条必须变红（"合规文件被无谓重封装"）。
    """
    from app.services import editing

    good = real_files["good"]
    assert editing._ensure_faststart(good) == good, "已是 faststart 不该重封装"

    nofast = real_files["nofast"]
    fixed = editing._ensure_faststart(nofast)
    assert fixed != nofast
    assert qg.faststart_ready(fixed) is True


def test_run_quality_gate_never_raises_and_records_a_failure_honestly(monkeypatch, real_files):
    """接线：质检自己炸了，不许把 compose 搞挂；但也不许静默 —— 要留下"没判过"。"""
    from app.services import editing

    monkeypatch.setattr(qg, "gate_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    out = editing._run_quality_gate(real_files["good"])
    assert out["status"] == qg.NOT_EVALUATED
    assert out["publishable"] is False
    assert "boom" in out["blocking_reasons"][0]


def test_run_quality_gate_returns_a_real_report(real_files):
    from app.services import editing

    out = editing._run_quality_gate(real_files["good"])
    assert out["technical"]["failed"] == []
    assert out["technical"]["media"]["video_codec"] == "h264"


def test_list_outs_exposes_both_reports_separately(db_session):
    from app.services import editing

    vo = _make_out(db_session, "D:/media/out.mp4",
                   quality_report={"status": "PASS"}, review_report=None)
    rows = {r["id"]: r for r in editing.list_outs(db_session)}
    assert rows[vo.id]["quality_report"] == {"status": "PASS"}
    assert rows[vo.id]["review_report"] is None
