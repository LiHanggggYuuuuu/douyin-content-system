"""P6 批次 3（T23）：**用同一份 EditPlan 驱动 FFmpeg 直出与剪映草稿**。

T23 规格原文（``04-验收用例与追踪矩阵.md``，逐字）：

    操作：指定与首段素材节拍不同的 BGM；使用含完整句子的口播；
          输出 FFmpeg 成片和剪映草稿。
    预期：二者读取同一 EditPlan；节拍基于实际 BGM；不为卡点切断口播句子；
          字幕不得越界，声画对齐。字幕安全区作为可配置内部默认，不写成平台官方规范。

本文件按 T23 的四个"预期"分节，每条断言都对着其中一条：

- **A 同一份计划**：``plan_hash`` 稳定且对内容敏感；FFmpeg 归一命令的 ``-i/-ss/-t``
  与草稿段落的 ``file/start_ts/duration`` **逐项同源**。
- **B 节拍基于实际 BGM**：beats 来自 ``beat.analyze_beat(BGM 真实音频)``。
  用一个 **120 BPM 的 BGM + 60 BPM 的素材**（两者节拍**故意不同**）证明
  卡点用的是 BGM 的 0.5s 网格，**不是**素材的 1.0s 网格。
- **C 不为卡点切断口播**：``snap_to_beats`` 只裁不延；落进口播句区间就整条拒绝并留因。
- **D 字幕不越界、声画对齐**：字幕时间 == 所转写口播的时间；几何按安全区算，越界要报红。
- **E 参数数组与特殊路径**：命令是 ``list[str]``、路径**原样**入参、filter 里的路径正确转义。
- **F 编排**：``NEEDS_INPUT`` 拒绝渲染；``dry_run`` 零副作用；两条通道各自落一行 ``video_outs``。
- **H T24 机械必检接线**（见文末）：渲染出的成片**自动**进 ``quality_gate``，结论落
  ``video_outs.quality_report``；三处判据**独立取源**；判不了/质检器炸了都**如实记**
  （``NOT_EVALUATED`` + 原因），绝不静默变成"没问题"。

⚠️ **节拍夹具的来源**：``_click_wav`` 生成的是**合成 click 轨**，用 ``beat.analyze_beat``
**真分析**它（不是把"我以为的节拍点"写进断言）。实测检测误差 ≤ 40ms，本文件容差取
80ms（留一倍余量）。这是**合成夹具** ⇒ 只证"机制"，不证"真实创作者素材的共性"。
"""
from __future__ import annotations

import math
import struct
import uuid
import wave
from pathlib import Path

import pytest

from app import config
from app.models import Asset, AssetProduct, AssetShot, EditPlan, VideoOut
from app.services import quality_gate, render_plan

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

#: 合成 click 轨的检测容差（实测 ≤40ms，取一倍余量）
BEAT_TOL_MS = 80
#: BPM 检测容差（实测 120→117.2、60→60.5）
BPM_TOL = 6.0
#: 单测里把渲染尺寸压小只为跑得快（1080×1920 的完整尺寸由证据脚本跑）
FAST_RENDER = {"width": 360, "height": 640, "fps": 30, "codec": "h264",
               "pixel_format": "yuv420p"}

_SR = 16000


# ============================================================ 夹具
@pytest.fixture
def db(db_session):
    return db_session


@pytest.fixture(autouse=True)
def clean_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for t in ("video_outs", "edit_plans", "content_brief_shot_states", "content_briefs",
                      "template_versions", "template_families", "asset_shots", "asset_products", "assets",
                      "product_fact_versions", "product_variants", "content_products"):
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

    wipe()
    yield
    wipe()


def _click_wav(path: Path, *, interval_s: float, n: int, dur_s: float) -> list[float]:
    """造一段只有 click 的 16k 单声道 wav；返回每个 click 的起始秒。"""
    total = int(dur_s * _SR)
    buf = [0] * total
    times: list[float] = []
    t = interval_s
    for _ in range(n):
        if t >= dur_s:
            break
        s0 = int(t * _SR)
        for i in range(int(0.025 * _SR)):
            if 0 <= s0 + i < total:
                buf[s0 + i] = int(24000 * math.exp(-i / (_SR * 0.004))
                                  * math.sin(2 * math.pi * 900 * i / _SR))
        times.append(round(t, 3))
        t += interval_s
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(_SR)
        w.writeframes(struct.pack("<%dh" % total, *buf))
    return times


def _make_video(path: Path, *, seconds: float, has_audio: bool = True) -> None:
    """用 ffmpeg 造一段真 mp4（测试夹具，非生产素材）。"""
    import subprocess

    cmd = [config.FFMPEG_BIN, "-y", "-f", "lavfi", "-i",
           f"testsrc=size=180x320:rate=30:duration={seconds}"]
    if has_audio:
        cmd += ["-f", "lavfi", "-i",
                f"sine=frequency=440:sample_rate=44100:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if has_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd += [str(path)]
    r = subprocess.run(cmd, capture_output=True, timeout=180,
                       encoding="utf-8", errors="ignore")
    assert r.returncode == 0, (r.stderr or "")[-500:]
    assert path.exists()


def _asset(db, path: Path, *, duration_s: float, has_audio: bool = True,
           rights: str = "self_shot") -> Asset:
    a = Asset(filename=path.name, file_path=str(path), status="ready",
              rights_scope=rights, has_audio=has_audio, duration=duration_s)
    db.add(a)
    db.commit()
    return a


def _shot(db, asset, *, start=0, end=3000, transcripts=()) -> AssetShot:
    variants = [row.variant_id for row in db.query(AssetProduct).filter_by(asset_id=asset.id).all()]
    s = AssetShot(id=str(uuid.uuid4()), asset_id=asset.id, start_ms=start, end_ms=end,
                  source_duration_ms=max(end, 3000), variant_ids=variants, tags=[],
                  quality=None, transcript_refs=list(transcripts),
                  status="READY", version=1)
    db.add(s)
    db.commit()
    return s


def _seg(section_id, *, shot, asset, in_ms, out_ms, tin, audio="original",
         role="HOOK", required=True) -> dict:
    return {"section_id": section_id, "label": section_id, "role": role,
            "shot_id": shot.id, "asset_id": asset.id,
            "source_in_ms": in_ms, "source_out_ms": out_ms, "timeline_in_ms": tin,
            "variant_ids": list(shot.variant_ids), "audio_mode": audio, "claim_ids": [],
            "match_reasons": [], "required": required}


def _plan(db, *, segments, bgm_asset_id=None, render=None, status="NEEDS_REVIEW") -> EditPlan:
    import hashlib
    import json
    from app.models import ContentBrief
    from app.services.content_brief import approve_brief

    brief_id = uuid.uuid4().hex[:12]
    variants = list(dict.fromkeys(v for s in segments for v in s["variant_ids"]))
    body = {"shot_list": [{"seq": i + 1, "variant_id": s["variant_ids"][0] if s["variant_ids"] else None,
                            "required": s["required"], "role": s.get("role"), "audio": "原声",
                            "duration_range_ms": [s["source_out_ms"] - s["source_in_ms"]] * 2}
                           for i, s in enumerate(segments)]}
    brief = ContentBrief(id=brief_id, brief_key=brief_id, version=1, status="READY",
                         variant_ids=variants, body=body,
                         body_hash=hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest())
    db.add(brief)
    db.flush()
    approve_brief(db, brief=brief, approved_by="render-test-reviewer")
    p = EditPlan(
        id=uuid.uuid4().hex[:12], brief_id=brief_id, brief_version=1, version=1,
        input_hash=uuid.uuid4().hex[:16], seed=0, segments=segments,
        quality_constraints={
            "bgm": {"asset_id": bgm_asset_id, "beat_ids": [], "ducking": True},
            "render": dict(render or FAST_RENDER),
            "required_sections": [s["section_id"] for s in segments if s.get("required")],
            "missing_sections": [],
        },
        status=status, source_refs={"template_version_id": None, "fact_version_ids": []})
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def _make_plan(db, tmp_path, *, speech1=((200, 1200),), speech2=((300, 1500),),
               dur1=2600, dur2=2600, bgm=None, render=None, audio1="original",
               audio2="original"):
    """两段计划：素材 3s、每段截 2.6s（末端 2600 **不在** 0.5s 网格上 ⇒ 有卡点空间）。"""
    v1 = tmp_path / "开场 镜头_A-01#.mp4"          # 中文 + 空格 + 特殊字符
    v2 = tmp_path / "detail.mp4"
    _make_video(v1, seconds=3.0, has_audio=True)
    _make_video(v2, seconds=3.0, has_audio=True)
    a1 = _asset(db, v1, duration_s=3.0)
    a2 = _asset(db, v2, duration_s=3.0)
    _confirm(db, a1, a2)
    s1 = _shot(db, a1, transcripts=[{"text": "这条项链是925银的",
                                     "start_ms": a, "end_ms": b} for a, b in speech1])
    s2 = _shot(db, a2, transcripts=[{"text": "戴上去很显气质",
                                     "start_ms": a, "end_ms": b} for a, b in speech2])
    segs = [_seg("seg-1", shot=s1, asset=a1, in_ms=0, out_ms=dur1, tin=0,
                 audio=audio1, role="HOOK"),
            _seg("seg-2", shot=s2, asset=a2, in_ms=0, out_ms=dur2, tin=dur1,
                 audio=audio2, role="DETAIL")]
    plan = _plan(db, segments=segs, bgm_asset_id=bgm, render=render)
    return plan, (a1, a2), (s1, s2), (v1, v2)


# ============================================================ A. 同一份计划
def test_plan_hash_is_stable_and_sensitive(db, tmp_path):
    """同一份文档 ⇒ 同一指纹；**改一个段落** ⇒ 指纹必变。"""
    plan, *_ = _make_plan(db, tmp_path)
    doc = plan.to_document()
    assert render_plan.plan_hash(doc) == render_plan.plan_hash(dict(doc))

    other = dict(doc)
    other["segments"] = [dict(s) for s in doc["segments"]]
    other["segments"][0]["source_out_ms"] += 1
    assert render_plan.plan_hash(other) != render_plan.plan_hash(doc)


def test_both_channels_read_the_same_resolved_segments(db, tmp_path):
    """**T23 第一条预期**：FFmpeg 与草稿读的是同一份计划。

    比法（不靠"我觉得一样"）：从 FFmpeg 归一命令里把 ``-i`` / ``-ss`` / ``-t``
    抠出来，与草稿段落的 ``file`` / ``start_ts`` / ``duration`` **逐项比**。
    """
    plan, *_ = _make_plan(db, tmp_path)
    res = render_plan.render(db, plan, mode="ffmpeg", dry_run=True)["resolved"]

    norms = [s for s in res["ffmpeg_steps"] if s["step"].startswith("normalize_")]
    drafts = res["draft_segments"]
    assert len(norms) == len(drafts) == 2

    for st, dseg in zip(norms, drafts):
        argv = st["argv"]
        i = argv.index("-i")
        assert argv[i + 1] == dseg["file"]                       # 同一个文件
        if "-ss" in argv:
            assert abs(float(argv[argv.index("-ss") + 1]) - dseg["start_ts"]) < 1e-6
        else:
            assert dseg["start_ts"] == 0.0
        assert abs(float(argv[argv.index("-t") + 1]) - dseg["duration"]) < 1e-6

    # 且两条通道的段落清单**就是**解析结果的那一份（同一次解析，不是各算各的）
    assert [d["file"] for d in drafts] == [s["file"] for s in res["segments"]]


def test_ffmpeg_path_with_chinese_space_and_special_char_survives(db, tmp_path):
    """**实施手册 §10 P6.2**「验证中文、空格及特殊字符路径」。

    归一命令里的 ``-i`` 必须是**原样的路径**（参数数组不经 shell ⇒ 不转义、不加引号）；
    只有塞进 filter 的那一处（``ass=``）才需要转义。
    """
    plan, _assets, _shots, (v1, _v2) = _make_plan(db, tmp_path)
    assert "开场 镜头_A-01#" in v1.name
    res = render_plan.render(db, plan, mode="ffmpeg", dry_run=True)["resolved"]
    n0 = next(s for s in res["ffmpeg_steps"] if s["step"] == "normalize_0")
    argv = n0["argv"]
    assert argv[argv.index("-i") + 1] == str(v1)          # 原样，无引号无转义
    assert isinstance(argv, list) and all(isinstance(x, str) for x in argv)
    # 摘要有把带空格的路径标出来（人能核对）
    assert f"'{v1}'" in n0["summary"]


# ============================================================ B. 节拍基于实际 BGM
def test_beats_come_from_the_actual_bgm_audio(db, tmp_path):
    """**T23 第二条预期**：beats 来自 BGM 的**真实音频分析**。

    BGM 是 120 BPM 的合成 click 轨（0.5s 一击），用 ``beat.analyze_beat`` 真分析。
    断言检测到的节拍**落在 click 上**（容差 80ms），而不是"等于我写死的数字"。
    """
    bgm_wav = tmp_path / "bgm_120bpm.wav"
    clicks_s = _click_wav(bgm_wav, interval_s=0.5, n=10, dur_s=5.4)
    bgm_asset = _asset(db, bgm_wav, duration_s=5.4, rights="licensed")

    plan, *_ = _make_plan(db, tmp_path, bgm=bgm_asset.id)
    info = render_plan.resolve_bgm(db, plan.to_document())

    assert info["ok"] is True, info["reason"]
    assert abs(info["bpm"] - 120.0) <= BPM_TOL
    beats_ms = info["beats_ms"]
    assert len(beats_ms) >= len(clicks_s) - 1
    for b in beats_ms:
        assert min(abs(b - c * 1000.0) for c in clicks_s) <= BEAT_TOL_MS, (
            f"节拍 {b}ms 不落在任何 click 上：{clicks_s}")


def test_snapping_uses_bgm_beats_not_the_material_rhythm(db, tmp_path):
    """**T23 操作原文**「指定与首段素材节拍**不同**的 BGM」。

    素材自带音轨是 60 BPM（1.0s 一击），BGM 是 120 BPM（0.5s 一击）。
    卡点结果必须落在 **BGM 的 0.5s 网格**上 —— 若落回 1.0s 网格，
    说明用错了节拍源（拿素材 BPM 顶替了实际 BGM）。
    """
    from app.services import beat as beat_svc

    mat_wav = tmp_path / "material_60bpm.wav"
    _click_wav(mat_wav, interval_s=1.0, n=3, dur_s=3.4)
    mat_beats = beat_svc.analyze_beat(str(mat_wav))
    assert mat_beats["ok"] and abs(mat_beats["bpm"] - 60.0) <= BPM_TOL

    bgm_wav = tmp_path / "bgm_120bpm.wav"
    _click_wav(bgm_wav, interval_s=0.5, n=10, dur_s=5.4)
    bgm_asset = _asset(db, bgm_wav, duration_s=5.4, rights="licensed")

    plan, *_ = _make_plan(db, tmp_path, bgm=bgm_asset.id)
    res = render_plan.render(db, plan, mode="ffmpeg", dry_run=True)["resolved"]

    snaps = [r for r in res["snap_records"] if r.get("snapped")]
    assert snaps, f"一个边界都没卡上：{res['snap_records']}"
    for r in snaps:
        # 落在 500ms 网格（±80ms）——**不是** 1000ms 网格
        off500 = abs(r["boundary_ms"] - round(r["boundary_ms"] / 500.0) * 500)
        assert off500 <= BEAT_TOL_MS, f"{r['boundary_ms']}ms 不在 BGM 的 0.5s 网格上"
    # 反证（这条才是**区分得开两个节拍源**的关键）：至少有一个边界落在
    # 500 的奇数倍附近（即**不**在 1000 网格上）。若卡点其实用的是素材的 60 BPM，
    # 这条必红 —— 用 1.0s 网格的源不可能产生"只贴 0.5 不贴 1.0"的边界。
    odd_multiple_500 = [r for r in snaps
                        if abs(r["boundary_ms"] - round(r["boundary_ms"] / 1000.0) * 1000) > 100]
    assert odd_multiple_500, (
        f"所有卡点边界都同时落在 1.0s 网格上 ⇒ 无法区分节拍源：{snaps}")


def test_resolve_bgm_reports_reason_when_absent(db, tmp_path):
    """BGM 拿不到就**如实报因**，绝不回退到"素材 BPM"（那会让 T23 的判据静默失效）。"""
    plan, *_ = _make_plan(db, tmp_path, bgm=None)
    info = render_plan.resolve_bgm(db, plan.to_document())
    assert info["ok"] is False and info["beats_ms"] == [] and info["reason"]

    # 计划带了 asset_id 但那一行不存在 ⇒ 同样是"拿不到"，不是"没有 BGM"
    plan2, *_ = _make_plan(db, tmp_path, bgm=999999)
    info2 = render_plan.resolve_bgm(db, plan2.to_document())
    assert info2["ok"] is False and "不存在" in info2["reason"]


# ============================================================ C. 不为卡点切断口播
def _segs_with_speech(speech_abs):
    return [{"section_id": "s0", "speech": speech_abs}]


def test_snap_trims_to_the_latest_beat_in_tolerance():
    """容差内**最晚**的、且不晚于边界的那个节拍 —— 只裁不延。"""
    segs = [{"section_id": "s0", "duration_ms": 2600, "speech": []},
            {"section_id": "s1", "duration_ms": 2600, "speech": []}]
    durs, recs = render_plan.snap_to_beats(
        segs, beats_ms=[500, 1000, 1500, 2000, 2500, 3000],
        speech_abs=[], base_durations_ms=[2600, 2600])
    assert durs[0] == 2500 and recs[0]["snapped"] is True and recs[0]["trim_ms"] == 100


def test_snap_is_blocked_by_speech_and_says_why():
    """**T23 第三条预期**：卡点落在口播句内部 ⇒ 整条拒绝 + 记录拒因。

    这是一个**双向对照**：同一组节拍，把口播区间挪开就卡得上、盖住就卡不上。
    """
    segs = [{"section_id": "s0", "duration_ms": 2600, "speech": []},
            {"section_id": "s1", "duration_ms": 2600, "speech": []}]
    beats = [500, 1000, 1500, 2000, 2500, 3000]

    # (1) 2500ms 处**有**一句口播 ⇒ 拒绝
    blocked, recs1 = render_plan.snap_to_beats(
        segs, beats_ms=beats, base_durations_ms=[2600, 2600],
        speech_abs=[{"start_ms": 2200, "end_ms": 2900, "text": "一条完整的句子"}])
    assert blocked[0] == 2600 and recs1[0]["snapped"] is False
    assert "口播" in recs1[0]["reason"]
    assert recs1[0]["blocked_by_speech"]["text"] == "一条完整的句子"

    # (2) 把同一句挪到不挡 2500 的位置 ⇒ 卡上
    free, recs2 = render_plan.snap_to_beats(
        segs, beats_ms=beats, base_durations_ms=[2600, 2600],
        speech_abs=[{"start_ms": 200, "end_ms": 1200, "text": "一条完整的句子"}])
    assert free[0] == 2500 and recs2[0]["snapped"] is True


def test_snap_never_extends_a_segment():
    """边界之后（更晚）的节拍**不许**用 —— 延长会吃进计划没圈定的素材。"""
    segs = [{"section_id": "s0", "duration_ms": 2600, "speech": []},
            {"section_id": "s1", "duration_ms": 2600, "speech": []}]
    durs, recs = render_plan.snap_to_beats(
        segs, beats_ms=[2500, 2900], speech_abs=[], base_durations_ms=[2600, 2600])
    assert durs[0] == 2500, "应取边界之前最晚的 2500，而不是更晚的 2900"
    assert recs[0]["boundary_ms"] <= 2600


def test_snap_respects_min_segment():
    """裁剪后不能短于 ``min_segment_ms``。"""
    segs = [{"section_id": "s0", "duration_ms": 2600, "speech": []},
            {"section_id": "s1", "duration_ms": 2600, "speech": []}]
    # 容差放大到够得着，但边界前只有一个 300ms 的节拍 ⇒ 裁了会短于 500ms ⇒ 拒绝
    durs, recs = render_plan.snap_to_beats(
        segs, beats_ms=[100, 300], speech_abs=[], base_durations_ms=[2600, 2600],
        tolerance_ms=2600, min_segment_ms=500)
    assert durs[0] == 2600 and recs[0]["snapped"] is False
    assert "短于" in recs[0]["reason"]


def test_boundary_already_on_a_beat_is_not_counted_as_snapped():
    """边界本来就踩在节拍上 ⇒ 记"无需裁剪"，**不记成**卡上了（免得虚增卡点统计）。"""
    segs = [{"section_id": "s0", "duration_ms": 2600, "speech": []},
            {"section_id": "s1", "duration_ms": 2600, "speech": []}]
    durs, recs = render_plan.snap_to_beats(
        segs, beats_ms=[2600], speech_abs=[], base_durations_ms=[2600, 2600])
    assert durs[0] == 2600 and recs[0]["snapped"] is False
    assert "已在节拍上" in recs[0]["reason"]


def test_snap_keeps_durations_positive_and_monotonic():
    """无论怎么裁，时长必须为正、时间轴单调（不能裁出 0 长度或负长度段）。"""
    segs = [{"section_id": f"s{i}", "duration_ms": 800, "speech": []} for i in range(4)]
    durs, recs = render_plan.snap_to_beats(
        segs, beats_ms=[i * 200 for i in range(20)], speech_abs=[],
        base_durations_ms=[800] * 4)
    assert all(d > 0 for d in durs), durs
    assert len(recs) == len(segs) - 1, "每条内部边界都要有一条判定记录（含未卡点的）"
    # 末段不参与卡点 ⇒ 时长不变
    assert durs[-1] == 800


# ============================================================ D. 字幕不越界 / 声画对齐
def test_subtitle_time_equals_the_speech_it_transcribes(db, tmp_path):
    """**声画对齐**的可证形态：字幕区间 == 它所转写的口播区间（时间轴上）。"""
    plan, *_ = _make_plan(db, tmp_path, speech1=((200, 1200),), speech2=((300, 1500),),
                          bgm=None)
    res = render_plan.render(db, plan, mode="ffmpeg", dry_run=True)["resolved"]
    subs = [(s["start_ms"], s["end_ms"], s["text"]) for s in res["subtitles"]["items"]]
    assert subs == [(200, 1200, "这条项链是925银的"), (2600 + 300, 2600 + 1500, "戴上去很显气质")]


def test_layout_keeps_normal_text_inside_the_safe_area(db, tmp_path):
    """正常长度的字幕：几何框落在安全区内，且**底边贴 y1**（与 ASS 底部对齐一致）。"""
    safe = (0.08, 0.55, 0.85, 0.78)
    out = render_plan.layout_subtitles(
        [{"start_ms": 0, "end_ms": 1000, "text": "这条项链是925银的"}],
        safe_area=safe, play_res=(1080, 1920))
    assert out["all_within"] is True and out["out_of_bounds"] == []
    box = out["items"][0]
    assert box["x0"] >= safe[0] and box["y0"] >= safe[1]
    assert box["x1"] <= safe[2] and abs(box["y1"] - safe[3]) < 1e-6
    assert box["fits"] is True


def test_layout_flags_overflow_instead_of_pretending(db, tmp_path):
    """超长文本必须**如实报越界**（不许默默通过 —— 那就把缺陷写进规格了）。"""
    safe = (0.08, 0.55, 0.85, 0.78)
    short = render_plan.layout_subtitles(
        [{"start_ms": 0, "end_ms": 1000, "text": "短"}], safe_area=safe)
    long = render_plan.layout_subtitles(
        [{"start_ms": 0, "end_ms": 1000, "text": "字幕" * 400}], safe_area=safe)
    assert short["all_within"] is True
    assert long["all_within"] is False and long["out_of_bounds"]
    assert long["out_of_bounds"][0]["overflow_h_px"] > 0


def test_ass_style_uses_the_safe_area_margins(db, tmp_path):
    """安全区真的落到 ASS 样式上（不是只算了个数给人看）。"""
    from app.services import subtitle as subtitle_svc

    out = tmp_path / "s.ass"
    subtitle_svc.to_ass([{"start": 0.0, "end": 1.0, "text": "你好"}], out,
                        safe_area=(0.08, 0.55, 0.85, 0.78), play_res=(1080, 1920))
    style = [ln for ln in out.read_text(encoding="utf-8").splitlines()
             if ln.startswith("Style:")][0]
    # Alignment=2, MarginL=86(0.08*1080), MarginR=162((1-0.85)*1080), MarginV=422((1-0.78)*1920)
    assert style.endswith(", 2, 86, 162, 422, 1")

    # **不给 safe_area ⇒ 保持旧行为**（既有成片链路零改动）
    subtitle_svc.to_ass([{"start": 0.0, "end": 1.0, "text": "你好"}], out)
    legacy = [ln for ln in out.read_text(encoding="utf-8").splitlines()
              if ln.startswith("Style:")][0]
    assert legacy.endswith(", 2, 60, 60, 60, 1")


def test_safe_area_config_parser_rejects_bad_values():
    """一个写错的安全区**不能被静默接受** —— 否则"字幕不越界"会在错误的框上恒真。"""
    assert config._parse_box("0.1,0.2,0.9,0.8", (0, 0, 1, 1)) == (0.1, 0.2, 0.9, 0.8)
    for bad in ("", None, "0.1,0.2,0.9", "0.9,0.2,0.1,0.8", "0,0,1,2", "a,b,c,d"):
        assert config._parse_box(bad, (0, 0, 1, 1)) == (0, 0, 1, 1), bad
    # 出厂默认 = 主 PRD §10 C-02 的内部预设
    assert config.SUBTITLE_SAFE_AREA == (0.08, 0.55, 0.85, 0.78)


def test_source_in_is_carried_into_both_channels(db, tmp_path):
    """**段内起点（``source_in_ms``）必须同时进两条通道**。

    ⚠️ 这条补的是一个真实盲区：其它用例的段落都从 0 起（``source_in_ms=0``），
    于是"起点"映射错了也照样全绿（``-ss`` 缺省、"``start_ts`` 恒 0"都看不出来）。
    这里让第二段从原片 400ms 起，两条通道都必须体现出来。
    """
    plan, _a, _s, _v = _make_plan(db, tmp_path, dur1=2600, dur2=2600)
    plan.segments = [dict(plan.segments[0]),
                     dict(plan.segments[1], source_in_ms=400, source_out_ms=2400)]
    db.commit()
    db.refresh(plan)

    res = render_plan.render(db, plan, mode="ffmpeg", dry_run=True)["resolved"]
    n1 = next(s for s in res["ffmpeg_steps"] if s["step"] == "normalize_1")
    argv = n1["argv"]
    assert "-ss" in argv
    assert abs(float(argv[argv.index("-ss") + 1]) - 0.400) < 1e-6
    assert abs(float(argv[argv.index("-t") + 1]) - 2.000) < 1e-6

    d1 = res["draft_segments"][1]
    assert abs(d1["start_ts"] - 0.400) < 1e-6
    assert abs(d1["duration"] - 2.000) < 1e-6

    # 第三项独立来源：解析结果自己也要有这两个值
    seg1 = [s for s in res["segments"] if s["section_id"] == "seg-2"][0]
    assert seg1["source_in_ms"] == 400 and seg1["duration_ms"] == 2000


# ============================================================ E. 参数数组与转义
def test_filter_path_escaping_for_windows_drive_colon():
    """filter 里的路径必须**带单引号 + 转义盘符冒号**。

    2026-10-04 实测：不加引号时 ffmpeg 把路径当滤镜的 ``original_size`` 解析，
    报 ``Unable to parse "original_size" option value ... as image size`` ——
    **报错完全没提引号**，很容易被误判成"文件不存在"。这条用例把正确形式钉住。
    """
    assert render_plan._escape_filter_path(r"D:\a b\c.ass") == "'D\\:/a b/c.ass'"
    assert render_plan._escape_filter_path(r"D:\a b\c.ass").startswith("'")
    # 逗号/方括号也要转义（都是 filtergraph 的分隔符）
    assert "\\," in render_plan._escape_filter_path("D:/x,y.ass")
    assert "\\[" in render_plan._escape_filter_path("D:/x[1].ass")


def test_muted_segment_gets_a_silent_audio_track(db, tmp_path):
    """``audio_mode='mute'`` 的段：补 ``anullsrc`` 静音轨（保证 concat 不丢音频）。"""
    plan, *_ = _make_plan(db, tmp_path, audio2="mute")
    res = render_plan.render(db, plan, mode="ffmpeg", dry_run=True)["resolved"]
    n1 = next(s for s in res["ffmpeg_steps"] if s["step"] == "normalize_1")
    argv = n1["argv"]
    assert "anullsrc=channel_layout=stereo:sample_rate=44100" in argv
    assert "1:a:0" in argv and argv[argv.index("1:a:0") - 1] == "-map"
    # 第一段是 original ⇒ 用原声
    n0 = next(s for s in res["ffmpeg_steps"] if s["step"] == "normalize_0")
    assert "anullsrc=channel_layout=stereo:sample_rate=44100" not in n0["argv"]
    assert "0:a:0" in n0["argv"]


def test_subtitle_step_escapes_the_ass_path(db, tmp_path):
    """烧字幕那一步的 ``ass=`` 必须是转义后的形式（含单引号）。"""
    plan, _a, _s, _v = _make_plan(db, tmp_path)
    res = render_plan.render(db, plan, mode="ffmpeg", dry_run=True)["resolved"]
    step = next(s for s in res["ffmpeg_steps"] if s["step"] == "subtitles")
    vf = step["argv"][step["argv"].index("-vf") + 1]
    assert vf.startswith("ass='") and vf.endswith("'")
    assert "\\:" in vf


def test_render_provides_bgm_and_faststart_steps_when_bgm_present(db, tmp_path):
    """有 BGM ⇒ 有 bgm 步（人声避让）与收口的 faststart 步。"""
    bgm_wav = tmp_path / "bgm.wav"
    _click_wav(bgm_wav, interval_s=0.5, n=10, dur_s=5.4)
    bgm_asset = _asset(db, bgm_wav, duration_s=5.4, rights="licensed")
    plan, *_ = _make_plan(db, tmp_path, bgm=bgm_asset.id)
    res = render_plan.render(db, plan, mode="ffmpeg", dry_run=True)["resolved"]
    names = [s["step"] for s in res["ffmpeg_steps"]]
    assert names[-1] == "finalize_faststart"
    assert "bgm" in names
    bgm_step = next(s for s in res["ffmpeg_steps"] if s["step"] == "bgm")
    fc = bgm_step["argv"][bgm_step["argv"].index("-filter_complex") + 1]
    assert "sidechaincompress" in fc          # BGM 人声避让（主 PRD §10 C-02）


# ============================================================ F. 编排
def test_needs_input_plan_is_refused(db, tmp_path):
    """契约 §11「缺必需段…**不渲染**」—— 拒绝，且不落任何 ``video_outs``。"""
    plan, *_ = _make_plan(db, tmp_path)
    plan.status = "NEEDS_INPUT"
    db.commit()
    before = db.query(VideoOut).count()
    with pytest.raises(render_plan.RenderError) as ei:
        render_plan.render(db, plan, mode="ffmpeg")
    assert ei.value.code == "PLAN_NEEDS_INPUT"
    assert db.query(VideoOut).count() == before


def test_bad_mode_is_refused(db, tmp_path):
    plan, *_ = _make_plan(db, tmp_path)
    with pytest.raises(render_plan.RenderError) as ei:
        render_plan.render(db, plan, mode="magic")
    assert ei.value.code == "BAD_MODE"


def test_dry_run_has_no_side_effects(db, tmp_path, monkeypatch):
    """``dry_run`` **零副作用**：不落 ``video_outs``、不建草稿目录、不写临时文件。

    判据取三个**独立来源**（不是问函数"你有没有副作用"）：
    ① ``video_outs`` 行数；② 草稿根目录的现状；③ 输出目录的文件清单。
    """
    bgm_wav = tmp_path / "bgm.wav"
    _click_wav(bgm_wav, interval_s=0.5, n=10, dur_s=5.4)
    bgm_asset = _asset(db, bgm_wav, duration_s=5.4, rights="licensed")
    plan, *_ = _make_plan(db, tmp_path, bgm=bgm_asset.id)

    draft_root = tmp_path / "draft_root"
    monkeypatch.setattr(config, "JIANYING_DRAFT_ROOT", str(draft_root))
    out_dir = tmp_path / "outs"

    before_rows = db.query(VideoOut).count()
    for mode in ("ffmpeg", "draft"):
        r = render_plan.render(db, plan, mode=mode, dry_run=True, out_dir=out_dir)
        assert r["ok"] is True and r["dry_run"] is True and r["video_out_id"] is None

    assert db.query(VideoOut).count() == before_rows          # ①
    assert not draft_root.exists()                            # ②
    assert not out_dir.exists() or list(out_dir.iterdir()) == []   # ③


def test_render_ffmpeg_writes_video_out_with_plan_and_command(db, tmp_path):
    """真跑 FFmpeg：成片落盘、``video_outs.plan_id`` 回填、``render_command`` 落库。"""
    bgm_wav = tmp_path / "bgm.wav"
    _click_wav(bgm_wav, interval_s=0.5, n=10, dur_s=5.4)
    bgm_asset = _asset(db, bgm_wav, duration_s=5.4, rights="licensed")
    plan, *_ = _make_plan(db, tmp_path, bgm=bgm_asset.id)

    out_dir = tmp_path / "outs"
    r = render_plan.render(db, plan, mode="ffmpeg", out_dir=out_dir)
    assert r["ok"] is True and r["path"] and Path(r["path"]).exists()
    assert Path(r["path"]).stat().st_size > 0

    vo = db.get(VideoOut, r["video_out_id"])
    assert vo is not None and vo.plan_id == plan.id            # 计划回填
    assert vo.file_path == r["path"]
    assert vo.render_command["plan_hash"] == render_plan.plan_hash(plan.to_document())
    assert [s["step"] for s in vo.render_command["steps"]][-1] == "finalize_faststart"
    assert all(rc["returncode"] == 0 for rc in vo.render_command["returncodes"])


def test_render_draft_uses_temp_root_and_records_draft_path(db, tmp_path, monkeypatch):
    """真跑剪映草稿：写到**临时草稿根**（不污染真实剪映工程），并落 ``draft_path``。"""
    draft_root = tmp_path / "draft_root"
    monkeypatch.setattr(config, "JIANYING_DRAFT_ROOT", str(draft_root))
    plan, *_ = _make_plan(db, tmp_path)

    r = render_plan.render(db, plan, mode="draft", draft_name="P6C 单测草稿")
    assert r["ok"] is True, r.get("draft")
    assert r["draft"]["segments"] == 2 and r["draft"]["subtitles"] == 2
    draft_dir = Path(r["draft"]["draft_dir"])
    assert draft_root in draft_dir.parents and draft_dir.exists()

    vo = db.get(VideoOut, r["video_out_id"])
    assert vo is not None and vo.plan_id == plan.id
    assert vo.draft_path == str(draft_dir)


def test_draft_preserves_muted_and_original_segment_audio(db, tmp_path, monkeypatch):
    """A muted source with real audio must also be silent in the saved draft."""
    import json

    monkeypatch.setattr(config, "JIANYING_DRAFT_ROOT", str(tmp_path / "draft_root"))
    plan, *_ = _make_plan(db, tmp_path, audio2="mute")
    result = render_plan.render(db, plan, mode="draft", beat_sync=False)
    assert result["ok"] is True, result.get("draft")
    content = json.loads((Path(result["draft"]["draft_dir"]) / "draft_content.json")
                         .read_text(encoding="utf-8"))
    track = next(t for t in content["tracks"] if t["type"] == "video")
    assert [s["volume"] for s in track["segments"]] == [1.0, 0.0]


def test_source_range_beyond_asset_is_refused_consistently(db, tmp_path):
    """计划区间超出素材时长 ⇒ **两条通道一致地拒绝**。

    实测根因：ffmpeg 的 ``-t`` 只是"截到这么长"，超了静默截短；而剪映草稿会直接报错。
    同一条计划一条通道悄悄少一截、另一条报错 —— "读同一份计划"事实层面就不成立了。
    """
    plan, _a, _s, _v = _make_plan(db, tmp_path, dur1=2600, dur2=2600)   # 素材 3s
    plan.segments = [dict(plan.segments[0], source_out_ms=99999),
                     dict(plan.segments[1])]
    db.commit()
    db.refresh(plan)
    for mode in ("ffmpeg", "draft"):
        with pytest.raises(render_plan.RenderError) as ei:
            render_plan.render(db, plan, mode=mode)
        assert ei.value.code == "SOURCE_RANGE_EXCEEDS_ASSET"


def test_cleanup_failure_does_not_fail_a_successful_render(db, tmp_path, monkeypatch):
    """**清理失败 ≠ 渲染失败**。清理是尽力而为，不许改写渲染结论。

    实测根因（一条"随机红"追出来的）：沙箱对批量删除 fail-closed，``shutil.rmtree``
    会被拦成 ``SystemExit(1)``，而 ``ignore_errors=True`` **只吃 OSError** ⇒
    一个**已经渲染成功**的调用会在收尾时把整个进程打掉（pytest 里表现为"真渲染那条
    偶尔红、重跑又绿"；生产里表现为"成片已生成但接口 500"）。
    """
    import app.services.render_plan as rp

    plan, *_ = _make_plan(db, tmp_path)
    out_dir = tmp_path / "outs"

    real_rmtree = rp.shutil.rmtree

    def boom(path, *a, **kw):
        # 只对本次渲染的临时目录炸；其它路径照常（免得影响 pytest 自己的清理）
        if str(path).startswith(str(out_dir)):
            raise SystemExit(1)
        return real_rmtree(path, *a, **kw)

    monkeypatch.setattr(rp.shutil, "rmtree", boom)
    r = rp.render(db, plan, mode="ffmpeg", out_dir=out_dir)

    assert r["ok"] is True, "清理失败把一次成功的渲染判成了失败"
    assert r["path"] and Path(r["path"]).exists()
    assert db.get(VideoOut, r["video_out_id"]) is not None


# ============================================================ G. 端点（契约 §11）
@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as c:
        yield c


def test_api_render_endpoint_is_registered():
    """契约 §11 的 ``POST /edit-plans/{id}/render`` 必须真的挂在应用上。

    ⚠️ 用 ``app.openapi()['paths']`` 而不是 ``app.routes``：本机 FastAPI 把
    ``include_router`` 装成**懒展开**的 ``_IncludedRouter``，``app.routes`` 里
    看不到业务路由（检查会恒假）。
    """
    from app.main import app

    paths = app.openapi()["paths"]
    assert "/api/v1/edit-plans/{plan_id}/render" in paths
    assert "post" in paths["/api/v1/edit-plans/{plan_id}/render"]


def test_api_render_dry_run_returns_the_plan_it_would_use(db, tmp_path, client):
    """端点 dry_run：回"将会怎么做"（同一份计划的解析结果 + 命令摘要），且零副作用。"""
    plan, *_ = _make_plan(db, tmp_path)
    before = db.query(VideoOut).count()
    r = client.post(f"/api/v1/edit-plans/{plan.id}/render",
                    json={"mode": "ffmpeg", "dry_run": True})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["dry_run"] is True and data["mode"] == "ffmpeg"
    assert data["video_out_id"] is None
    res = data["resolved"]
    assert res["plan_hash"] == render_plan.plan_hash(plan.to_document())
    assert len(res["segments"]) == 2 and res["ffmpeg_steps"]
    assert db.query(VideoOut).count() == before


def test_api_render_needs_input_is_409(db, tmp_path, client):
    """缺必需段的计划 => **409**（状态冲突），不是 200、也不是 400。"""
    plan, *_ = _make_plan(db, tmp_path)
    plan.status = "NEEDS_INPUT"
    db.commit()
    r = client.post(f"/api/v1/edit-plans/{plan.id}/render", json={"dry_run": True})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "PLAN_NEEDS_INPUT"


def test_api_render_unknown_plan_is_404(db, tmp_path, client):
    r = client.post("/api/v1/edit-plans/nope/render", json={"dry_run": True})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "PLAN_NOT_FOUND"


def test_api_render_rejects_unknown_mode(db, tmp_path, client):
    """``mode`` 的取值由请求模型约束（422），不会掉进服务层才报错。"""
    plan, *_ = _make_plan(db, tmp_path)
    r = client.post(f"/api/v1/edit-plans/{plan.id}/render",
                    json={"mode": "magic", "dry_run": True})
    assert r.status_code == 422


# ============================================================ H. T24 机械必检（接线）
# T24 规格原文（``04-验收用例与追踪矩阵.md``，逐字）：
#
#     操作：对正常文件和损坏/无声异常/尾部缺失文件执行 QA。
#     预期：正常为 1080×1920、30fps、H.264、yuv420p、AAC、faststart，可完整解码；
#           计划与实际时长差不超过 max(100ms,2帧)。音轨缺失若不符合计划则失败。
#           机械通过独立于人工内容审核。
#
# ⚠️ 本节的**被测对象是"接线"**（铁律 17：函数写对 ≠ 这条路接上）。
# ``quality_gate`` 本体（11 条机械判据）早在 P5 批 7 就由 ``test_quality_gate.py``
# 的 62 条用例覆盖；这里只证"渲染完之后，成片真的被送进了那道门，且结论真的落库"。
# 所以每条断言都取 **两个独立来源**：``render()`` 的返回体 + 库里那一行。

def _confirm(db, *assets, variant_id=None):
    """把夹具素材造成**生产就绪**：``rights_scope`` 合规 + 身份 ``CONFIRMED``。

    使用真实规格与人工绑定服务；重复确认同一组素材不会新增另一份身份。
    BGM-only 素材不调用本辅助函数。
    """
    from app.services import asset_index, product_catalog

    if variant_id is None:
        existing = db.query(AssetProduct).filter_by(asset_id=assets[0].id,
                                                     identity_status="CONFIRMED").first()
        if existing is not None:
            variant_id = existing.variant_id
        else:
            product, _ = product_catalog.create_product(db, name="Render plan test product")
            variant = product_catalog.create_variant(db, product=product, variant_key="fixture")
            variant_id = variant.id
    for a in assets:
        asset_index.confirm_binding(db, asset=a, variant_id=variant_id,
                                    confirmed_by="p6d-wiring-test")
    db.commit()


def _resolved_for_qa(db, plan) -> dict:
    """拿"渲染会产出的段落清单"（走 dry_run，零副作用）。"""
    return render_plan.render(db, plan, mode="ffmpeg", dry_run=True)["resolved"]


def test_render_ffmpeg_attaches_mechanical_qa_and_persists_it(db, tmp_path):
    """**T24 主路径**：渲染完 ⇒ 自动机械必检 ⇒ 结论落 ``video_outs.quality_report``。"""
    plan, assets, _shots, _vids = _make_plan(db, tmp_path)
    _confirm(db, *assets)
    out_dir = tmp_path / "outs"

    r = render_plan.render(db, plan, mode="ffmpeg", out_dir=out_dir)
    assert r["ok"] is True and r["path"] and Path(r["path"]).exists()

    qa = r["qa"]
    assert qa["status"] == "PASS", qa
    assert qa["ok"] is True
    # T24 原文：「机械通过独立于人工内容审核」⇒ 人工还没做，不能算"可发布"。
    assert qa["publishable"] is False, "没做人工复核却标了可发布"
    assert qa["technical"]["failed"] == []
    assert qa["technical"]["not_evaluated"] == [], qa["technical"]["items"]

    items = qa["technical"]["items"]
    # T24 原文逐项（尺寸/编码由计划里的 render 配置表达，单测压到 360×640 跑得快）
    for check in ("decode_ok", "video_stream_present", "audio_stream_present",
                  "resolution_matches", "fps_matches", "codec_matches",
                  "pixel_format_matches", "faststart", "duration_matches_plan",
                  "subtitles_within_safe_area", "required_sections_present"):
        assert items[check]["status"] == quality_gate.OK, (check, items[check])

    # 三处**独立取源**必须被标出来（"这份结论是从哪儿算的"要能被人核对）
    assert qa["sources"]["duration_basis"] == render_plan.DURATION_BASIS_AFTER_BEAT_SNAP
    assert qa["sources"]["output_sections"] == "render_resolved_segments"
    assert qa["sources"]["subtitle_geometry"] == "render_layout_model"
    assert qa["sources"]["duration_measured_by"] == "ffprobe"

    # 第二来源：库里那一行（不是只信返回体）
    vo = db.get(VideoOut, r["video_out_id"])
    assert vo is not None
    assert vo.quality_report == qa
    assert vo.quality_report["technical"]["file_hash"], "机械报告里没有文件指纹"
    # 报告的"实测文件"必须就是渲染出来的那个文件
    assert vo.file_path == r["path"]


def test_t24_planned_duration_uses_the_after_beat_snap_timeline(db, tmp_path):
    """**T24 时长判据的口径**：计划时长取**卡点后**的时间线，不是计划 base 长度。

    卡点**只裁不延** ⇒ 用 base 长度会把"正常卡点"误判成"时长不符"。
    这条必须先证"本输入确实发生了卡点裁剪"（否则两种口径不可区分，用例就是空跑）。
    """
    bgm_wav = tmp_path / "bgm_120bpm.wav"
    _click_wav(bgm_wav, interval_s=0.5, n=10, dur_s=5.4)
    bgm_asset = _asset(db, bgm_wav, duration_s=5.4, rights="licensed")

    plan, assets, _shots, _vids = _make_plan(db, tmp_path, bgm=bgm_asset.id)
    _confirm(db, *assets)

    res = _resolved_for_qa(db, plan)
    after = int(sum(res["durations_ms"]))
    base = int(sum(res["base_durations_ms"]))
    assert any(rec.get("snapped") for rec in res["snap_records"]), res["snap_records"]
    assert after != base, "本输入没有发生卡点裁剪 ⇒ 两种口径不可区分，用例失去意义"

    r = render_plan.render(db, plan, mode="ffmpeg", out_dir=tmp_path / "outs")
    item = r["qa"]["technical"]["items"][quality_gate.CHECK_DURATION]
    assert item["status"] == quality_gate.OK, item
    assert item["measured"]["planned_ms"] == after
    assert item["measured"]["planned_ms"] != base
    # 容差口径 = max(100ms, 2 帧)（T24 原文）
    assert item["expected"]["tolerance_ms"] == max(100.0, 2 * 1000.0 / 30)


def test_t24_output_sections_come_from_the_render_not_the_plan(db, tmp_path):
    """**独立取源**：``output_sections`` 取自**本次渲染解析出的段落**。

    反向对照式证明：同一份计划、同一个成片，只把"渲染实际写入的段落 id"改掉，
    ``required_sections_present`` 就从 ``OK`` 变成 ``FAILED``。
    若实现是"抄计划里的 segments"，两个方向都会是 ``OK``（拿计划自证计划）。
    """
    plan, assets, _shots, _vids = _make_plan(db, tmp_path)
    _confirm(db, *assets)
    res = _resolved_for_qa(db, plan)
    good = res["segments"]
    assert [s["section_id"] for s in good] == ["seg-1", "seg-2"]

    out = tmp_path / "out.mp4"
    _make_video(out, seconds=2.0, has_audio=True)
    kw = dict(doc=plan.to_document(), layout={"items": []}, out_path=out,
              durations_ms=res["durations_ms"])

    ok_qa = render_plan.run_qa(db, resolved=good, **kw)
    assert ok_qa["technical"]["items"][quality_gate.CHECK_REQUIRED_SECTIONS]["status"] \
        == quality_gate.OK, ok_qa["technical"]["items"][quality_gate.CHECK_REQUIRED_SECTIONS]

    swapped = [dict(s, section_id="not-" + str(s["section_id"])) for s in good]
    bad_qa = render_plan.run_qa(db, resolved=swapped, **kw)
    item = bad_qa["technical"]["items"][quality_gate.CHECK_REQUIRED_SECTIONS]
    assert item["status"] == quality_gate.FAILED, item
    assert item["expected"]["missing"] == ["seg-1", "seg-2"]
    assert "seg-1" in item["detail"] and "seg-2" in item["detail"]


def test_t24_subtitle_geometry_comes_from_the_actual_layout(db, tmp_path):
    """**独立取源**：字幕越界判据吃的是**本次真实排版**的几何框。

    契约 §7 的 ``EditPlan.subtitles`` **恒为空数组**（只给了字段名、没给每条几何），
    拿它判"越界"等于没判。这里做**双向对照**：同一份计划、同一个成片，
    只换 ``layout`` 的框 ⇒ 越界判据红/绿翻转；若接线没接上（拿计划的空几何），
    两个方向都会是 ``OK``（"计划没有字幕，无越界可言"）。
    """
    plan, assets, _shots, _vids = _make_plan(db, tmp_path)
    _confirm(db, *assets)
    res = _resolved_for_qa(db, plan)
    out = tmp_path / "out.mp4"
    _make_video(out, seconds=2.0, has_audio=True)
    kw = dict(doc=plan.to_document(), resolved=res["segments"], out_path=out,
              durations_ms=res["durations_ms"])

    inside = {"items": [{"x0": 0.10, "y0": 0.60, "x1": 0.80, "y1": 0.76}]}
    item_ok = render_plan.run_qa(db, layout=inside, **kw)[
        "technical"]["items"][quality_gate.CHECK_SUBTITLE_BOUNDS]
    assert item_ok["status"] == quality_gate.OK, item_ok

    outside = {"items": [{"x0": 0.01, "y0": 0.60, "x1": 0.99, "y1": 0.99}]}
    item_bad = render_plan.run_qa(db, layout=outside, **kw)[
        "technical"]["items"][quality_gate.CHECK_SUBTITLE_BOUNDS]
    assert item_bad["status"] == quality_gate.FAILED, item_bad
    assert item_bad["measured"]["outside"], item_bad
    assert item_bad["expected"]["safe_area"] == list(config.SUBTITLE_SAFE_AREA)


def test_t24_flags_a_missing_audio_track_as_technical_failure(db, tmp_path):
    """**T24 原文**「无声异常…音轨缺失若不符合计划则失败」。

    渲染链路本身**不会**产出无声成片（``audio_mode='mute'`` 也会补 ``anullsrc``
    静音轨）⇒ 这里直接把"一份无声文件"交给同一道接线，证它会**如实报红**。
    """
    plan, assets, _shots, _vids = _make_plan(db, tmp_path)
    _confirm(db, *assets)
    res = _resolved_for_qa(db, plan)

    silent = tmp_path / "silent.mp4"
    _make_video(silent, seconds=2.0, has_audio=False)
    qa = render_plan.run_qa(db, doc=plan.to_document(), resolved=res["segments"],
                            layout={"items": []}, out_path=silent,
                            durations_ms=res["durations_ms"])

    assert qa["status"] == "QUALITY_FAILED" and qa["ok"] is False, qa
    assert quality_gate.CHECK_AUDIO_STREAM in qa["technical"]["failed"]
    assert qa["technical"]["items"][quality_gate.CHECK_AUDIO_STREAM]["status"] \
        == quality_gate.FAILED
    assert quality_gate.CHECK_VIDEO_STREAM not in qa["technical"]["failed"], \
        "无声文件不该把视频流也带红（否则判据分不清'丢音频'和'丢画面'）"
    assert qa["publishable"] is False


def test_t24_reports_a_corrupt_file_honestly(db, tmp_path):
    """**T24 原文**「损坏文件」：判据取**实测**，坏文件必须是 FAILED，不是 NOT_EVALUATED。

    ⚠️ "不知道"（``NOT_EVALUATED``）与"不合格"（``FAILED``）是两回事：
    坏文件能被 ffprobe 明确拒绝 ⇒ 属于**能判**且**判不过**。
    """
    plan, assets, _shots, _vids = _make_plan(db, tmp_path)
    _confirm(db, *assets)
    res = _resolved_for_qa(db, plan)

    bad = tmp_path / "corrupt.mp4"
    bad.write_bytes(b"\x00\x01\x02\x03 this is definitely not an mp4 " * 64)
    qa = render_plan.run_qa(db, doc=plan.to_document(), resolved=res["segments"],
                            layout={"items": []}, out_path=bad,
                            durations_ms=res["durations_ms"])

    assert qa["status"] == "QUALITY_FAILED" and qa["ok"] is False
    assert quality_gate.CHECK_DECODE in qa["technical"]["failed"]
    assert qa["technical"]["items"][quality_gate.CHECK_DECODE]["detail"], \
        "报红却不给原因 —— 排障时无法追问"


def test_t24_reports_a_tail_truncated_file_honestly(db, tmp_path):
    """**T24 原文**「尾部缺失文件」：掐掉文件尾 ⇒ 结论**不得**是 PASS。

    尾部被截断会破坏容器（``moov`` 常落在尾部）⇒ 要么探测失败(FAILED)、
    要么时长/解码判据红。这里只钉一条不会误判的底线：**绝不通过**。
    """
    plan, assets, _shots, _vids = _make_plan(db, tmp_path)
    _confirm(db, *assets)
    res = _resolved_for_qa(db, plan)

    whole = tmp_path / "whole.mp4"
    _make_video(whole, seconds=2.0, has_audio=True)
    data = whole.read_bytes()
    cut = tmp_path / "tail_cut.mp4"
    cut.write_bytes(data[: max(64, len(data) - 4000)])       # 掐掉尾部 4KB
    assert cut.stat().st_size < whole.stat().st_size

    qa = render_plan.run_qa(db, doc=plan.to_document(), resolved=res["segments"],
                            layout={"items": []}, out_path=cut,
                            durations_ms=res["durations_ms"])

    assert qa["status"] != "PASS", qa
    assert qa["ok"] is False
    assert qa["publishable"] is False
    # 三态：至少有一条判据给出了明确结论（FAILED），而不是整份塌成"没判"
    assert qa["technical"]["failed"] or qa["technical"]["not_evaluated"]


def test_t24_qa_crash_is_recorded_not_swallowed(db, tmp_path, monkeypatch):
    """**质检本身炸了也必须如实记**，且**不许**把一次成功的渲染判成失败。

    若这里静默返回 ``None`` 或 ``{}``，下游会读成"没有质检"= "没问题" ——
    那正是"未知记 0"的同族错误。
    """
    plan, assets, _shots, _vids = _make_plan(db, tmp_path)
    _confirm(db, *assets)

    def boom(*_a, **_kw):
        raise RuntimeError("质检器炸了（注入）")

    monkeypatch.setattr(render_plan.quality_gate, "gate_file", boom)
    r = render_plan.render(db, plan, mode="ffmpeg", out_dir=tmp_path / "outs")

    assert r["ok"] is True, "质检失败不该把成功的渲染判成失败"
    qa = r["qa"]
    assert qa["status"] == quality_gate.NOT_EVALUATED
    assert qa["code"] is None and qa["ok"] is False and qa["publishable"] is False
    assert qa["technical"] is None
    assert "质检器炸了（注入）" in qa["qa_error"]
    assert qa["blocking_reasons"], "有阻塞却没有说明"

    vo = db.get(VideoOut, r["video_out_id"])
    assert vo.quality_report == qa
    assert vo.quality_report["qa_error"], "质检异常没落库 ⇒ 事后无法追问"


def test_t24_draft_mode_records_not_evaluated_not_null(db, tmp_path, monkeypatch):
    """草稿模式**没有成片文件** ⇒ 如实记 ``NOT_EVALUATED``，**不记 ``null``**。

    ``null`` 在契约语义里是"这条路**还没跑过**"；这里是"这条路**不走**文件质检"。
    两者混起来会让"没跑过"被读成"跑了没问题"。
    """
    monkeypatch.setattr(config, "JIANYING_DRAFT_ROOT", str(tmp_path / "draft_root"))
    plan, assets, _shots, _vids = _make_plan(db, tmp_path)
    _confirm(db, *assets)

    r = render_plan.render(db, plan, mode="draft", draft_name="P6D T24 草稿")
    assert r["ok"] is True, r.get("draft")

    vo = db.get(VideoOut, r["video_out_id"])
    qr = vo.quality_report
    assert qr is not None, "草稿模式把 quality_report 记成了 null"
    assert qr["status"] == quality_gate.NOT_EVALUATED
    assert qr["not_applicable"] == "draft_mode_has_no_media_file"
    assert qr["publishable"] is False and qr["technical"] is None
    # FFmpeg 通道未受影响：同一计划跑 ffmpeg 时仍然出成片 + 真质检
    r2 = render_plan.render(db, plan, mode="ffmpeg", out_dir=tmp_path / "outs")
    assert r2["qa"]["status"] in ("PASS", "QUALITY_FAILED")
    assert r2["qa"].get("not_applicable") is None
