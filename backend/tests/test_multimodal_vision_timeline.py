"""P4 批次 2b 单测：视觉观测分档 + 时间线编排的证据链（T16 前半）。

组织原则与 P3/P4 其他测试一致：**每条用例对应验收原文里的一句约束**，
断言落在"能被证伪的事实"上，而不是"代码里有个常量"。

本文件里最要紧的四类用例：

1. **"没取得观测"不能长得像"画面里没有东西"**（T16："ASR 错误不能吞掉变空数组"）
2. **模型答错结构必须被拒收**，不能当成"答了空"
3. **遮挡下不作材质判断**（T16："无法观察的材质等不做事实判断"）
4. **卖点必须挂在口播证据上**（契约 §6："任何卖点陈述都能回到 evidence_ids"）
"""
from __future__ import annotations

import pytest

from app.services.multimodal import asr, contracts as C, media, timeline, vision

# 复用 P2.2 的建表夹具（bootstrap 建全量表）
from p22_fixtures import _ensure_schema, db_session  # noqa: F401

P4_TABLES = ("reference_videos", "evidence_items", "breakdown_versions")


@pytest.fixture(autouse=True)
def clean_p4_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for t in P4_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

    wipe()
    yield
    wipe()


# ==================================================================== 1. 边界合并

def test_boundaries_use_scene_cuts_as_backbone():
    """切点是**硬边界**，语音边界是**软边界**。

    这里的语音起止（600 / 3200ms）离切点太近 ⇒ 被抑制；
    但它们仍然落在 (0,4000) 这一段里，不会被丢掉。
    """
    spans = C.merge_boundaries(duration_ms=10000, cuts_ms=[4000, 8000],
                               speech_spans=[(600, 3200)])
    assert spans == [(0, 4000), (4000, 8000), (8000, 10000)]


def test_boundaries_keep_a_short_shot_cut():
    """切点一个都不丢 —— 哪怕它只切出一个 400ms 的短镜头（那是真实存在的）。"""
    assert C.merge_boundaries(duration_ms=10000, cuts_ms=[9600]) == [(0, 9600), (9600, 10000)]


def test_boundaries_suppress_speech_fragments():
    """TTS 起止离切点只差 300ms ⇒ 不许切出 300ms 的碎片段。"""
    spans = C.merge_boundaries(duration_ms=10000, cuts_ms=[8000],
                               speech_spans=[(7700, 9500)])
    assert (7700, 8000) not in spans and (8000, 9500) not in spans


def test_boundaries_clamp_out_of_range_cuts():
    """越界切点被夹到端点，**不得**产生零长段。"""
    spans = C.merge_boundaries(duration_ms=10000, cuts_ms=[-100, 99999])
    assert spans == [(0, 10000)]


def test_boundaries_empty_duration_yields_no_span():
    assert C.merge_boundaries(duration_ms=0) == []


def test_boundaries_cover_the_whole_video_without_gap():
    """时间线必须**无缝全覆盖**：中间漏一段，中后段证据就没了。"""
    spans = C.merge_boundaries(duration_ms=64000,
                               cuts_ms=[8000, 16000, 24000, 32000, 40000, 48000, 56000],
                               speech_spans=[(600, 4200)])
    assert spans[0][0] == 0 and spans[-1][1] == 64000
    for (a1, b1), (a2, _b2) in zip(spans, spans[1:]):
        assert b1 == a2, "时间线出现断口或重叠"
        assert b1 > a1


# ==================================================================== 2. 角色与卖点

def test_role_is_rule_based_and_unknown_when_unsupported():
    """没有证据 ⇒ UNKNOWN（不给自由心证的角色）。"""
    assert C.assign_role(index=3, total=5, spoken_text="随便一句话",
                         onscreen_text="", product_seen=False,
                         has_evidence=False) == "UNKNOWN"


def test_role_cta_beats_hook():
    assert C.assign_role(index=0, total=5, spoken_text="链接我放在评论区",
                         onscreen_text="", product_seen=False,
                         has_evidence=True) == "CTA"


def test_role_first_segment_with_text_is_hook():
    assert C.assign_role(index=0, total=5, spoken_text="这条链子我戴了两个星期",
                         onscreen_text="", product_seen=False,
                         has_evidence=True) == "HOOK"


def test_role_product_display_when_product_seen():
    assert C.assign_role(index=2, total=5, spoken_text="",
                         onscreen_text="", product_seen=True,
                         has_evidence=True) == "PRODUCT_DISPLAY"


def test_claimed_benefits_are_extracted_from_reference_text_only():
    """卖点来自**参考视频的文本**（T18：不是本店商品事实）。"""
    b = C.claimed_benefits("链身是 925 纯银，戴久了也不会过敏，敏感肌可以放心。", "")
    assert b == ("925纯银", "不致敏")


def test_no_text_means_no_benefit_claim():
    """没口播、没屏上文字 ⇒ 一个卖点都提不出来（不许凭画面编卖点）。"""
    assert C.claimed_benefits("", None) == ()


# ==================================================================== 3. 材质一致性

def test_material_conflict_detected_between_silver_claim_and_gold_observation():
    """T16/P4.1 的关键现场：口播说银、画面是金 ⇒ 不替它下结论。"""
    c = C.material_conflict("链身是 925 纯银", "双手捏着一条金色项链展示")
    assert c is not None
    assert c["spoken_families"] == ["SILVER"] and c["visual_families"] == ["GOLD"]


def test_same_material_family_is_not_a_conflict():
    assert C.material_conflict("链身是 925 纯银", "银色金属链条特写") is None


def test_missing_material_on_either_side_is_not_a_conflict_but_not_silence():
    """一边读不到材质 ⇒ 不判冲突（也**不能**判"一致"）。"""
    assert C.material_conflict("这条链子很好看", "一条金属项链") is None
    assert C.material_conflict("", "金色项链") is None


def test_occlusion_threshold_separates_fixtures():
    """阈值必须落在本批夹具的空档里（遮挡片 0.80–0.89 / 其余 0.0003–0.04）。"""
    assert C.is_occluded(0.86) is True
    assert C.is_occluded(0.04) is False
    assert C.is_occluded(0.0) is False


# ==================================================================== 4. 观测结构校验

def _good_raw(**over):
    raw = {"visual_description": "一条金属链特写", "onscreen_text": "视频由AI生成",
           "onscreen_text_legible": True, "product_present": True,
           "product_material_guess": "银色金属", "uncertainty": ""}
    raw.update(over)
    return raw


def test_validate_accepts_well_formed_observation():
    f = vision.validate_observation(_good_raw())
    assert f["product_present"] is True and f["material_guess"] == "银色金属"


def test_validate_rejects_missing_field():
    raw = _good_raw()
    del raw["product_present"]
    with pytest.raises(vision.VisionSchemaError):
        vision.validate_observation(raw)


def test_validate_rejects_wrong_type():
    with pytest.raises(vision.VisionSchemaError):
        vision.validate_observation(_good_raw(product_present="yes"))


def test_validate_rejects_non_object():
    with pytest.raises(vision.VisionSchemaError):
        vision.validate_observation(["不是对象"])


def test_vision_status_semantics():
    """`UNAVAILABLE`（没做）与 `FAILED`（做砸了）都**不是**"可用"。"""
    assert C.vision_usable("OK") and C.vision_usable("PARTIAL")
    assert not C.vision_usable("UNAVAILABLE")
    assert not C.vision_usable("FAILED")
    assert C.vision_usable("SKIPPED") is False


# ==================================================================== 5. 取样时刻

def test_pick_times_never_samples_the_very_start():
    """手册 §8 P4.1 要防的就是"只看前 5 帧" ⇒ 段内取样必须避开首尾。"""
    times = vision._pick_times(0, 8000)
    assert len(times) == 2
    assert times[0] > 0 and times[-1] < 8000
    assert times[0] < times[-1]


def test_pick_times_handles_zero_length_segment():
    assert vision._pick_times(500, 500) == [500]


def test_pick_times_of_a_late_segment_are_late():
    """中后段的取样点必须落在中后段（不是"把开头那几帧再看一遍"）。"""
    times = vision._pick_times(48000, 56000)
    assert all(48000 < t < 56000 for t in times)


# ==================================================================== 6. 视觉观测分档

@pytest.fixture
def fake_frames(monkeypatch, tmp_path):
    """把抽帧与度量换成确定性假件（本组用例不碰真实媒体）。"""
    from app import config
    monkeypatch.setattr(config, "QWEN_API_KEY", "injected-model-test-only")
    def _grab(media_path, t_ms, out_path, width=720):
        from pathlib import Path
        Path(out_path).write_bytes(b"fake")
        return True

    def _measure(path):
        return vision.FrameMeasure(t_ms=-1, path=str(path), luma=120.0,
                                   dark_ratio=0.01, bright_ratio=0.4, bottom_edge=0.0)

    monkeypatch.setattr(vision, "grab_frame", _grab)
    monkeypatch.setattr(vision, "measure_image", _measure)
    return tmp_path


def test_all_vlm_calls_succeed_gives_ok(fake_frames):
    r = vision.observe_segments("x.mp4", [(0, 4000), (4000, 8000)],
                                frames_dir=fake_frames, vlm_fn=lambda f, p: _good_raw())
    assert r.status == "OK" and r.usable
    assert [o.observed for o in r.observations] == [True, True]


def test_partial_failure_marks_only_the_failed_segment(fake_frames):
    calls = {"n": 0}

    def flaky(frames, prompt):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("注入：这一段模型调用失败")
        return _good_raw()

    r = vision.observe_segments("x.mp4", [(0, 4000), (4000, 8000)],
                                frames_dir=fake_frames, vlm_fn=flaky)
    assert r.status == "PARTIAL"
    assert r.observations[0].observed is True
    assert r.observations[1].observed is False
    assert r.observations[1].visual_description is None, "失败段不得留下画面描述"


def test_bad_schema_is_rejected_not_treated_as_empty_answer(fake_frames):
    """模型答错结构 ⇒ 那一段算**没取得观测**，不是"答了空"。"""
    r = vision.observe_segments("x.mp4", [(0, 4000)],
                                frames_dir=fake_frames, vlm_fn=lambda f, p: {"foo": 1})
    assert r.status == "FAILED"
    assert r.observations[0].observed is False
    assert "VisionSchemaError" in (r.observations[0].error or "")


def test_total_failure_is_failed_not_silently_empty(fake_frames):
    def boom(frames, prompt):
        raise TimeoutError("注入：观测超时")

    r = vision.observe_segments("x.mp4", [(0, 4000), (4000, 8000)],
                                frames_dir=fake_frames, vlm_fn=boom)
    assert r.status == "FAILED" and not r.usable
    assert r.error and "TimeoutError" in r.error


def test_disabled_vision_is_unavailable_and_keeps_local_measures(fake_frames):
    """没启用观测 ⇒ `UNAVAILABLE`（不是 OK），但**本地度量照样有**。"""
    r = vision.observe_segments("x.mp4", [(0, 4000)], frames_dir=fake_frames,
                                use_vlm=False)
    assert r.status == "UNAVAILABLE" and not r.usable
    assert r.observations[0].measures, "本地确定性度量与模型是否启用无关"
    assert r.observations[0].occluded is False


def test_occlusion_comes_from_local_measure_not_from_model(fake_frames, monkeypatch):
    """遮挡判定必须来自**本地度量**：模型说"看到了"也不能推翻它。"""
    monkeypatch.setattr(vision, "measure_image", lambda path: vision.FrameMeasure(
        t_ms=-1, path=str(path), luma=48.0, dark_ratio=0.87, bright_ratio=0.05,
        bottom_edge=0.0))
    r = vision.observe_segments(
        "x.mp4", [(0, 4000)], frames_dir=fake_frames,
        vlm_fn=lambda f, p: _good_raw(product_material_guess="黑色细链"))
    o = r.observations[0]
    assert o.occluded is True and o.dark_ratio == pytest.approx(0.87)
    assert o.observed is True, "模型确实跑了；但遮挡让它的描述不能升级成判断"


# ==================================================================== 7. 编排

def _fake_media(monkeypatch, *, duration=64000, cuts=(8000, 16000, 24000, 32000, 40000, 48000, 56000)):
    monkeypatch.setattr(media, "probe_streams", lambda p: {
        "duration_ms": duration, "width": 1080, "height": 1920, "fps": 24.0,
        "video_codec": "h264", "has_audio": True, "audio_codec": "aac"})
    monkeypatch.setattr(media, "detect_scenes", lambda p, threshold=None, **kw: {
        "threshold": 10.0, "ok": True, "error": None,
        "cuts": [{"at_ms": c, "score": 18.7} for c in cuts]})


def _fake_asr(monkeypatch, *, status="OK", segments=((600, 4200, "这条链子是 925 纯银，戴久了也不会过敏。"),),
              producer="faster-whisper:small/cpu"):
    segs = tuple(asr.TranscriptSegment(start_ms=a, end_ms=b, text=t) for a, b, t in segments)
    monkeypatch.setattr(asr, "transcribe", lambda p, **kw: asr.TranscriptResult(
        status=status, segments=segs, producer_version=producer,
        audio_level={"mean_volume_db": -25.1}))


def _fake_vision(monkeypatch, *, status="OK", dark=0.01, material="银色金属",
                 onscreen="视频由AI生成", product=True, visual="一条金属链特写",
                 uncertainty=""):
    """造一份"每段都一样"的观测结果（段数由编排层传进来，故此处按需生成）。

    ``status="FAILED"`` 时**连描述都不给** —— 与真实实现的行为一致：
    拿不到观测就是拿不到，不能留一条"看起来像观测"的空描述。
    """
    usable = status != "FAILED"

    def _obs(path, spans, *, frames_dir, vlm_fn=None, use_vlm=True, frame_width=720):
        out = []
        for i, (a, b) in enumerate(spans):
            m = vision.FrameMeasure(t_ms=a + 100, path=str(frames_dir) + f"/f{i}.png",
                                    luma=120.0, dark_ratio=dark, bright_ratio=0.4,
                                    bottom_edge=0.0)
            out.append(vision.SegmentObservation(
                index=i, start_ms=a, end_ms=b, measures=(m,),
                occluded=C.is_occluded(dark), dark_ratio=dark,
                visual_description=(visual if usable else None),
                onscreen_text=(onscreen if usable else None),
                onscreen_text_legible=True,
                product_present=(product if usable else None),
                material_guess=(material if usable else None),
                uncertainty=uncertainty, observed=usable,
                error=(None if usable else "注入：视觉观测整体失败")))
        return vision.VisionResult(status=status, observations=tuple(out),
                                   producer_version="qwen3-vl-flash",
                                   error=(None if usable else "注入：视觉观测整体失败"),
                                   notes=())
    monkeypatch.setattr(vision, "observe_segments", _obs)


def test_every_segment_evidence_id_resolves(monkeypatch, tmp_path):
    _fake_media(monkeypatch)
    _fake_asr(monkeypatch)
    _fake_vision(monkeypatch)
    b = timeline.build_breakdown(reference_id="ref-test", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    known = {e.evidence_id for e in b.evidence}
    assert b.segments and all(s.evidence_ids for s in b.segments)
    for s in b.segments:
        assert set(s.evidence_ids) <= known
    # 时间线无缝覆盖
    assert b.segments[0].start_ms == 0 and b.segments[-1].end_ms == 64000


def test_claimed_benefits_always_backed_by_text_evidence(monkeypatch, tmp_path):
    """契约 §6：任何卖点陈述都能回到 `evidence_ids` —— 且必须是**文本**那条。

    卖点只能来自口播或屏上文字（字幕/贴纸），**不允许从画面推断**：
    本项目的色彩度量试验已证明银/金在像素统计上不可分离。
    """
    _fake_media(monkeypatch)
    _fake_asr(monkeypatch)
    _fake_vision(monkeypatch)
    b = timeline.build_breakdown(reference_id="ref-test", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    by_id = {e.evidence_id: e for e in b.evidence}
    claimed = [s for s in b.segments if s.claimed_benefits]
    assert claimed, "口播里明确说了 925 纯银 / 不会过敏，必须提出卖点"
    for s in claimed:
        kinds = {by_id[eid].kind for eid in s.evidence_ids}
        assert kinds & {"SPOKEN", "ONSCREEN_TEXT"}, "卖点必须挂在文本证据上"


def test_visual_description_always_backed_by_visual_evidence(monkeypatch, tmp_path):
    _fake_media(monkeypatch)
    _fake_asr(monkeypatch)
    _fake_vision(monkeypatch)
    b = timeline.build_breakdown(reference_id="ref-test", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    by_id = {e.evidence_id: e for e in b.evidence}
    for s in b.segments:
        if s.visual_description:
            kinds = {by_id[eid].kind for eid in s.evidence_ids}
            assert "VISUAL" in kinds


def test_occluded_segment_refuses_material_conclusion(monkeypatch, tmp_path):
    """遮挡段：材质必须被明确标成"不作判断"，且进 unresolved（机器可判）。"""
    _fake_media(monkeypatch, duration=40000, cuts=(8000, 16000, 24000, 32000))
    _fake_asr(monkeypatch, segments=((600, 3200, "这条项链我日常一直戴"),))
    _fake_vision(monkeypatch, dark=0.87, material="黑色细链", product=True)
    b = timeline.build_breakdown(reference_id="ref-occ", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    kinds = [u.kind for u in b.unresolved]
    assert "OCCLUDED" in kinds
    occ = [s for s in b.segments if (s.issues and s.issues[0].kind == "OCCLUDED")]
    assert occ, "遮挡必须逐段记下来"
    assert any("不作事实判断" in u for u in occ[0].uncertainties)
    assert any("不可作为判断依据" in u for u in occ[0].uncertainties)


def test_material_conflict_blocks_conclusion(monkeypatch, tmp_path):
    """口播说银、画面商品是金 ⇒ 冲突进 unresolved，且段里保留不确定性。"""
    _fake_media(monkeypatch, duration=40000, cuts=(8000, 16000, 24000, 32000))
    _fake_asr(monkeypatch, segments=((600, 3200, "链身是 925 纯银"),))
    _fake_vision(monkeypatch, visual="双手捏着一条金色项链展示", material="金色金属")
    b = timeline.build_breakdown(reference_id="ref-cf", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    assert "MATERIAL_CONFLICT" in [u.kind for u in b.unresolved]
    hit = [s for s in b.segments if any("材质不作事实判断" in u for u in s.uncertainties)]
    assert hit


def test_conflict_does_not_fire_on_background_colours_in_free_text(monkeypatch, tmp_path):
    """⚠️ 回归：材质比对只看"这件商品的材质判断"，**不看整段自由描述**。

    本批第一轮实测的假阳性：A1 口播"925 纯银"、画面也是银链，
    却因为描述里出现"木地板 / 橙色靠垫"被判成"口播与画面冲突"。
    假阳性会让冲突标记本身变成噪音，于是真冲突也没人信。
    """
    _fake_media(monkeypatch, duration=40000, cuts=(8000, 16000, 24000, 32000))
    _fake_asr(monkeypatch, segments=((600, 3200, "链身是 925 纯银"),))
    _fake_vision(monkeypatch, material="银色金属",
                 visual="米色裤子的女性坐在木地板上，旁边有橙色靠垫，颈间一条银链")
    b = timeline.build_breakdown(reference_id="ref-nofp", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    assert "MATERIAL_CONFLICT" not in [u.kind for u in b.unresolved]


def test_occluded_segment_is_not_compared_for_material(monkeypatch, tmp_path):
    """看不清就不判冲突：遮挡段的材质判断本来就不作数，不能拿它去比。"""
    _fake_media(monkeypatch, duration=40000, cuts=(8000, 16000, 24000, 32000))
    _fake_asr(monkeypatch, segments=((600, 3200, "链身是 925 纯银"),))
    _fake_vision(monkeypatch, dark=0.88, material="金色金属")
    b = timeline.build_breakdown(reference_id="ref-occ-cf", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    assert "MATERIAL_CONFLICT" not in [u.kind for u in b.unresolved]
    assert "OCCLUDED" in [u.kind for u in b.unresolved]


def test_vision_failure_never_looks_like_empty_scene(monkeypatch, tmp_path):
    """视觉观测整体失败 ⇒ 每一段都要有 VISION_UNAVAILABLE，且**没有**画面描述。"""
    _fake_media(monkeypatch, duration=40000, cuts=(8000, 16000, 24000, 32000))
    _fake_asr(monkeypatch, segments=((600, 3200, "这条项链我日常一直戴"),))
    _fake_vision(monkeypatch, status="FAILED")
    b = timeline.build_breakdown(reference_id="ref-vf", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    assert b.vision_status == "FAILED"
    assert b.status == "PARTIAL", "口播还在，所以是部分可用 —— 不是 DONE"
    assert all(not s.visual_description for s in b.segments)
    assert sum(1 for u in b.unresolved if u.kind == "VISION_UNAVAILABLE") >= len(b.segments)
    assert all(any("未取得画面观测" in u for u in s.uncertainties) for s in b.segments)


def test_no_speech_is_success_and_recorded_as_such(monkeypatch, tmp_path):
    """无声片：转写状态 NO_SPEECH（**成功**），且没有任何卖点被编出来。"""
    _fake_media(monkeypatch, duration=40000, cuts=(8000, 16000, 24000, 32000))
    _fake_asr(monkeypatch, status="NO_SPEECH", segments=())
    _fake_vision(monkeypatch)
    b = timeline.build_breakdown(reference_id="ref-silent", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    assert b.transcript_status == "NO_SPEECH"
    assert b.status == "DONE", "没有人声是正常结果，不该拖累整体状态"
    assert "NO_SPEECH" in [u.kind for u in b.unresolved]
    assert all(not s.claimed_benefits for s in b.segments)
    assert all(not s.spoken_text for s in b.segments)


def test_transcript_failure_is_a_failure_not_silence(monkeypatch, tmp_path):
    _fake_media(monkeypatch, duration=40000, cuts=(8000,))
    _fake_asr(monkeypatch, status="FAILED", segments=())
    _fake_vision(monkeypatch)
    b = timeline.build_breakdown(reference_id="ref-tf", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    assert b.transcript_status == "FAILED"
    assert "TRANSCRIPT_FAILED" in [u.kind for u in b.unresolved]


def test_role_basis_is_declared_as_rule(monkeypatch, tmp_path):
    """T16 关卡："知道哪些是观察、哪些是推断" ⇒ 角色必须自报是规则推的。"""
    _fake_media(monkeypatch, duration=40000, cuts=(8000,))
    _fake_asr(monkeypatch, segments=())
    _fake_vision(monkeypatch)
    b = timeline.build_breakdown(reference_id="ref-role", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    assert b.producer_versions["role_basis"] == "rule"
    assert b.producer_versions["prompt_version"] == vision.PROMPT_VERSION


def test_input_version_changes_input_hash(monkeypatch, tmp_path):
    """人工修订靠抬 `input_version` 才能产生新版本（契约 §3 唯一约束）。"""
    _fake_media(monkeypatch, duration=40000, cuts=(8000,))
    _fake_asr(monkeypatch, segments=())
    _fake_vision(monkeypatch)
    common = dict(reference_id="ref-hash", media_path="x.mp4",
                  media_sha256="deadbeef", frames_dir=tmp_path)
    b1 = timeline.build_breakdown(input_version=1, **common)
    b2 = timeline.build_breakdown(input_version=2, **common)
    assert b1.input_hash != b2.input_hash


def test_claims_are_labelled_reference_only(monkeypatch, tmp_path):
    _fake_media(monkeypatch, duration=40000, cuts=(8000,))
    _fake_asr(monkeypatch, segments=((600, 3000, "925 纯银 不会过敏"),))
    _fake_vision(monkeypatch)
    b = timeline.build_breakdown(reference_id="ref-t18", media_path="x.mp4",
                                 media_sha256="deadbeef", frames_dir=tmp_path)
    assert "CLAIMS_ARE_REFERENCE_ONLY" in [u.kind for u in b.unresolved]
