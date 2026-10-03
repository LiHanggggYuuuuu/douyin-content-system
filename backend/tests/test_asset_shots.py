"""P5 批次 3：镜头层（契约 §3 ``asset_shots`` / §11 ``PATCH /shots/{id}``；主 PRD §9；
实施手册 P5.2；验收 T21）。

T21 的预期逐条对应本文件的哪一组：

| T21 原文 | 本文件 |
|---|---|
| 原片不修改 | ``test_replace_shots_does_not_touch_original_file`` |
| 相同 hash 不重复占用 | （批次 2 已覆盖）＋ ``test_reimport_completes_missing_index`` |
| reference 永不作为生产素材 | （批次 2 ``check_assets_for_production`` 覆盖） |
| 未知商品需人工确认 | （批次 2 覆盖） |
| 多商品有显式标签 | ``test_multi_variant_shot_gets_explicit_tag`` |
| **片段时间合法** | ``test_planned_shots_are_time_valid`` / ``test_db_rejects_out_of_range_shot`` / ``test_db_rejects_inverted_span`` / ``test_patch_revalidates_duration`` |
| **口播边界可查看** | ``test_transcript_boundaries_map_to_shots`` / ``test_shots_endpoint_exposes_transcript_refs`` |
| 低质片保留但**不可静默当合格** | ``test_low_quality_shot_is_kept_but_not_ready`` / ``test_assert_ready_rejects_needs_review`` |

两层，两层缺一不可：

- **服务层**（多数）：直接调 ``asset_index``，用**本机 ffmpeg 造的真实短片**（``make_*_clip``）。
  不打桩 —— 切分/质量/口播归属必须真的过 ffmpeg。
- **HTTP 层**：走 ``POST /api/assets/upload`` 与 ``PATCH /api/v1/shots/{id}``。

⚠️ **刻意不依赖 Whisper 模型**：造出来的短片**不带音轨**（ASR 那一步整个被跳过），
口播归属改用 ``plan_shots(transcript=…)`` 的**显式注入缝**验证。
理由：一个需要"本机有模型缓存"才能跑的用例，在别的机器上会以**无关原因**变红，
于是"口播边界对不对"这件事就永远没被真正验过（P4 的教训：断言要在对的地方红）。
真实语音片上的验证放在执行区的证据脚本里跑（见报告批次 3 §3.5）。
"""
from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app import config
from app.main import app
from app.models import Asset, AssetShot

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

_P5_TABLES = ("asset_shots", "asset_products", "assets")


# ------------------------------------------------------------------ 夹具
@pytest.fixture(autouse=True)
def clean_shot_tables():
    """每个用例前后清空素材/绑定/镜头，并清掉临时媒体目录里的文件。"""
    from app.database import engine

    config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    config.THUMB_DIR.mkdir(parents=True, exist_ok=True)

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _P5_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')
        for directory in (config.MEDIA_DIR, config.THUMB_DIR):
            for item in directory.glob("*"):
                if item.is_file():
                    item.unlink(missing_ok=True)

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def clips(tmp_path_factory):
    """本机 ffmpeg 造的**真实**短片。全部**不带音轨**（见模块 docstring）。

    session 级、**一次性造好**并返回 ``Path``（不是构造函数）—— 造片子要起
    ffmpeg 子进程，按需构造会让每个用例都付一次。
    """
    base = tmp_path_factory.mktemp("p5shots-media")

    def _run(name: str, args: list[str], extra: list[str] | None = None) -> Path:
        dest = base / name
        cmd = [config.FFMPEG_BIN, "-y", "-loglevel", "error", *args,
               "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
        if extra:
            cmd += extra
        cmd += ["-an", str(dest)]
        proc = subprocess.run(cmd, capture_output=True)
        assert proc.returncode == 0, (
            f"造测试短片失败（{name}）：{proc.stderr.decode('utf-8', 'replace')[-800:]}")
        return dest

    # **会动的**清晰画面：不黑、不冻、不糊 ⇒ 期望 READY
    clean = _run("clean.mp4", ["-f", "lavfi", "-i", "testsrc2=s=360x640:d=1:r=25"])
    black = _run("black.mp4", ["-f", "lavfi", "-i", "color=c=black:s=360x640:d=1:r=25"])
    blurred = _run("blur.mp4", ["-f", "lavfi", "-i", "testsrc2=s=360x640:d=1:r=25"],
                   extra=["-vf", "gblur=sigma=12"])
    # 三段不同画面拼一起 ⇒ scdet 应切出 2 个内部切点
    multi_scene = _run(
        "scene.mp4",
        ["-f", "lavfi", "-i", "testsrc2=s=360x640:d=1:r=25",
         "-f", "lavfi", "-i", "smptebars=s=360x640:d=1:r=25",
         "-f", "lavfi", "-i", "testsrc2=s=360x640:d=1:r=25",
         "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
         "-map", "[v]"])
    long_clip = _run("long.mp4", ["-f", "lavfi", "-i",
                                  "testsrc2=s=360x640:d=3:r=25"])
    return {"clean": clean, "black": black, "blurred": blurred,
            "multi_scene": multi_scene, "long": long_clip}


def _make_asset(db, *, filename: str = "a.mp4", path: str | None = None,
                rights_scope: str = "self_shot") -> Asset:
    asset = Asset(filename=filename, file_path=path or f"D:/not/here/{filename}",
                  status="ready", rights_scope=rights_scope)
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return asset


def _make_variant(db, *, name: str = "银色项链", key: str = "链长=45cm"):
    from app.services import product_catalog as catalog

    product, _ = catalog.create_product(db, name=name)
    variant = catalog.create_variant(db, product=product, variant_key=key)
    db.commit()
    return product, variant


class _FakeSegment:
    """只带 ``plan_shots`` 需要的三个字段的转写段（模拟 asr.TranscriptSegment）。"""

    def __init__(self, start_ms: int, end_ms: int, text: str) -> None:
        self.start_ms, self.end_ms, self.text = start_ms, end_ms, text


class _FakeTranscript:
    """模拟 ``asr.TranscriptResult``（只实现 ``plan_shots`` 读到的接口）。"""

    def __init__(self, segments, *, status: str = "OK",
                 silence_corroborated: bool = False) -> None:
        self.status = status
        self.segments = tuple(segments)
        self.succeeded = status in ("OK", "NO_SPEECH", "NO_AUDIO_TRACK")
        self.silence_corroborated = silence_corroborated
        self.audio_level = {"mean_volume_db": -20.0}


# ================================================================== 纯函数
def test_transcript_boundaries_map_to_shots():
    """口播句边界按**中点**归属：每句恰好落在一段里（T21「口播边界可查看」）。"""
    from app.services.asset_index import map_transcripts_to_shots

    spans = [(0, 1000), (1000, 2000), (2000, 3000)]
    segs = [{"start_ms": 100, "end_ms": 900, "text": "第一句"},
            {"start_ms": 1100, "end_ms": 1900, "text": "第二句"},
            {"start_ms": 2100, "end_ms": 2900, "text": "第三句"}]
    refs = map_transcripts_to_shots(spans, segs)

    assert [len(r) for r in refs] == [1, 1, 1]
    assert [r[0]["text"] for r in refs] == ["第一句", "第二句", "第三句"]
    assert all(r[0]["clipped"] is False for r in refs)


def test_transcript_spanning_a_boundary_lands_in_exactly_one_shot_and_is_flagged():
    """横跨边界的一句：**只**出现一次，并被标 ``clipped``。

    如果放宽成"有交集就算"，这一句会同时出现在两段里，
    于是"这一段说了什么"变成两处都能答、且答案不同。
    """
    from app.services.asset_index import map_transcripts_to_shots

    spans = [(0, 1000), (1000, 2000)]
    segs = [{"start_ms": 900, "end_ms": 1500, "text": "跨过转场的一句话"}]
    refs = map_transcripts_to_shots(spans, segs)

    total = sum(len(r) for r in refs)
    assert total == 1, f"同一句话出现在 {total} 段里"
    holder = next(r for r in refs if r)
    assert holder[0]["clipped"] is True
    assert holder[0]["text"] == "跨过转场的一句话"


def test_transcript_mapping_accepts_objects_not_only_dicts():
    """``asr.TranscriptSegment`` 是冻结 dataclass，不是 dict —— 两种都要吃得下。"""
    from app.services.asset_index import map_transcripts_to_shots

    refs = map_transcripts_to_shots([(0, 2000)], [_FakeSegment(10, 500, "对象形式")])
    assert refs[0][0]["text"] == "对象形式"


def test_parse_black_intervals_reads_ffmpeg_format():
    """``blackdetect`` 的实际输出行（实测）：``black_start:0 black_end:1 ...``。"""
    from app.services.asset_index import _BLACK_RE, _parse_intervals

    blob = ("[Parsed_blackdetect_0 @ 0000] black_start:0 black_end:1 black_duration:1\n"
            "[Parsed_blackdetect_0 @ 0000] black_start:3 black_end:3.96 black_duration:0.96\n")
    assert _parse_intervals(blob, _BLACK_RE) == [(0, 1000), (3000, 3960)]


def test_parse_freeze_pairs_start_and_end_lines():
    """``freezedetect`` 的起止是**两条独立日志行**，必须按顺序配对。"""
    from app.services.asset_index import _parse_freeze

    blob = ("[x] lavfi.freezedetect.freeze_start: 0\n"
            "[x] lavfi.freezedetect.freeze_end: 2\n"
            "[x] lavfi.freezedetect.freeze_start: 5\n")
    # 第三条只有 start、没有配对的 end ⇒ 终点记 -1（调用方补成片尾）
    assert _parse_freeze(blob) == [(0, 2000), (5000, -1)]


def test_worst_severity_is_the_max_not_the_last():
    from app.services.asset_index import QualitySignal, _worst_severity

    worst = _worst_severity([
        QualitySignal("BLUR", "WARNING", 0, 1, {}, "x"),
        QualitySignal("BLUR_UNAVAILABLE", "INFO", 0, 1, {}, "x"),
    ])
    assert worst == "WARNING"


# ================================================================== plan_shots
def test_planned_shots_are_time_valid_contiguous_and_cover_the_whole_file(clips):
    """T21「**片段时间合法**」：0 ≤ start < end ≤ 原片时长，且首尾相接。"""
    from app.services import asset_index as ai

    plan = ai.plan_shots(clips["multi_scene"])
    assert plan.probe_status in ("OK", "PARTIAL"), plan.notes
    assert plan.duration_ms > 0
    assert plan.spans, "切分没产出任何区间"

    prev_end = 0
    for d in plan.drafts:
        assert 0 <= d.start_ms < d.end_ms <= plan.duration_ms, d.to_dict()
        assert d.start_ms == prev_end, "相邻镜头必须首尾相接（不许有缝或重叠）"
        prev_end = d.end_ms
    assert prev_end == plan.duration_ms, "最后一段必须落到片尾"


def test_multi_scene_clip_is_cut_into_more_than_one_shot(clips):
    """三段不同画面 ⇒ 必须有内部切点（否则"切镜头"根本没发生）。"""
    from app.services import asset_index as ai

    plan = ai.plan_shots(clips["multi_scene"])
    assert len(plan.spans) >= 2, plan.scene_meta
    assert plan.scene_meta["cut_count"] >= 1, plan.scene_meta
    assert plan.drafts[0].boundary_producer.startswith("ffmpeg:scdet@")


def test_clean_clip_is_ready_and_touches_no_speech_model(clips):
    """无音轨的清晰片：READY，且 ``transcript_status is None``（ASR 整个没跑）。

    这条同时守住"用例不许偷偷依赖 Whisper 模型"这件事。
    """
    from app.services import asset_index as ai

    plan = ai.plan_shots(clips["clean"])
    assert plan.probe_status == "OK", plan.notes
    assert plan.transcript_status is None
    assert plan.drafts and plan.drafts[0].status == ai.SHOT_READY
    assert "no_audio" in plan.drafts[0].tags
    kinds = [s["kind"] for s in (plan.drafts[0].quality or {}).get("signals", [])]
    assert "BLUR" not in kinds and "BLACK_FRAME" not in kinds, kinds


def test_low_quality_shot_is_kept_but_not_ready(clips):
    """T21「**低质片保留但不可静默当合格**」。

    黑屏片仍然被切出镜头（保留），但状态**不是** READY，而且信号里明确写着
    ``BLACK_FRAME`` —— 界面据此提示，不会让它悄悄进生产。
    """
    from app.services import asset_index as ai

    plan = ai.plan_shots(clips["black"])
    assert plan.drafts, "低质片也必须被保留（不许丢弃）"
    shot = plan.drafts[0]
    assert shot.status == ai.SHOT_NEEDS_REVIEW, shot.to_dict()
    kinds = [s["kind"] for s in (shot.quality or {}).get("signals", [])]
    assert "BLACK_FRAME" in kinds, kinds
    assert (shot.quality or {})["summary"]["worst_severity"] == "WARNING"


def test_blurred_clip_reports_a_blur_signal(clips):
    """「严重模糊」必须真的能被检出（标定见 ``BLUR_LAPLACIAN_VAR_WARN``）。"""
    from app.services import asset_index as ai

    plan = ai.plan_shots(clips["blurred"])
    kinds = [s["kind"] for s in
             (plan.drafts[0].quality or {}).get("signals", [])]
    assert "BLUR" in kinds, kinds
    var = (plan.drafts[0].quality or {})["summary"]["blur_laplacian_var"]
    assert var is not None and var < ai.BLUR_LAPLACIAN_VAR_WARN


def test_quality_is_signals_with_producer_not_a_single_score(clips):
    """主 PRD §9：「自动检测产生**信号和证据**，不把单一阈值当最终观感评分」。"""
    from app.services import asset_index as ai

    plan = ai.plan_shots(clips["black"])
    q = plan.drafts[0].quality or {}
    assert "signals" in q and "summary" in q
    for sig in q["signals"]:
        assert sig["kind"] in ai.QUALITY_KINDS, sig
        assert sig["producer"], sig           # 每条都要说清"谁算的"
        assert isinstance(sig["detail"], dict)
    assert "score" not in q and "score" not in q["summary"]


def test_injected_transcript_lands_in_shot_transcript_refs(clips):
    """口播归属走**显式注入缝**（不依赖模型）。"""
    from app.services import asset_index as ai

    plan = ai.plan_shots(clips["long"], duration_ms=None)  # 3s 片
    spans = plan.spans
    assert spans
    a, b = spans[0]
    seg = _FakeSegment(a + 50, min(b - 50, a + 600), "這是一句口播")
    plan2 = ai.plan_shots(clips["long"], transcript=_FakeTranscript([seg]))
    refs = plan2.drafts[0].transcript_refs
    assert len(refs) == 1, plan2.drafts[0].quality
    assert refs[0]["text"] == "這是一句口播"
    assert refs[0]["start_ms"] == a + 50 and refs[0]["clipped"] is False
    assert plan2.transcript_status == "OK"
    assert "has_speech" in plan2.drafts[0].tags


def test_failed_transcript_is_not_reported_as_silence(clips):
    """P4/T16 口径：**"转写器炸了"与"没人说话"必须长得不一样**。"""
    from app.services import asset_index as ai

    plan = ai.plan_shots(clips["clean"],
                         transcript=_FakeTranscript([], status="FAILED"))
    assert plan.transcript_status == "FAILED"
    assert "transcribe" in " ".join(plan.notes)
    assert plan.probe_status == "PARTIAL"


def test_unreadable_media_raises_instead_of_producing_empty_shots():
    from app.services import asset_index as ai

    with pytest.raises(ai.AssetIndexError) as ei:
        ai.plan_shots("D:/definitely/not/here.mp4")
    assert ei.value.code == "MEDIA_UNREADABLE"


# ================================================================== 落库与约束
def test_replace_shots_persists_and_lists_in_time_order(db_session, clips):
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, filename="clip.mp4", path=str(clips["multi_scene"]))
    plan = ai.plan_shots(asset.file_path)
    rows = ai.replace_shots_for_asset(db, asset=asset, plan=plan)
    db.commit()

    assert len(rows) == len(plan.drafts)
    back = ai.list_shots(db, asset.id)
    assert [r.start_ms for r in back] == sorted(r.start_ms for r in back)
    assert all(r.source_duration_ms == plan.duration_ms for r in back)


def test_replace_shots_is_idempotent_not_additive(db_session, clips):
    """重跑切分**替换**而不是累加（否则每跑一次镜头数翻倍）。"""
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, path=str(clips["multi_scene"]))
    plan = ai.plan_shots(asset.file_path)
    ai.replace_shots_for_asset(db, asset=asset, plan=plan)
    db.commit()
    n1 = len(ai.list_shots(db, asset.id))
    ai.replace_shots_for_asset(db, asset=asset, plan=plan)
    db.commit()
    assert len(ai.list_shots(db, asset.id)) == n1


def test_replace_shots_preserves_human_edited_boundaries(db_session, clips):
    """主 PRD §8：「分镜自动检测**并非真值**，用户可调整边界」⇒ 重跑不许冲掉人工边界。"""
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, path=str(clips["multi_scene"]))
    plan = ai.plan_shots(asset.file_path)
    ai.replace_shots_for_asset(db, asset=asset, plan=plan)
    db.commit()

    human = AssetShot(id=str(uuid.uuid4()), asset_id=asset.id,
                      start_ms=0, end_ms=plan.duration_ms,
                      source_duration_ms=plan.duration_ms, variant_ids=[],
                      tags=[], quality=None, transcript_refs=[], status="READY",
                      boundary_producer=f"{ai.HUMAN_BOUNDARY_PREFIX}店主", version=3)
    db.add(human)
    db.commit()

    ai.replace_shots_for_asset(db, asset=asset, plan=plan)
    db.commit()

    rows = ai.list_shots(db, asset.id)
    kept = [r for r in rows if (r.boundary_producer or "").startswith(ai.HUMAN_BOUNDARY_PREFIX)]
    assert len(kept) == 1, [(r.start_ms, r.boundary_producer) for r in rows]
    assert kept[0].version == 3, "人工镜头不许被重跑改版本"


def test_replace_shots_can_drop_human_boundaries_when_asked(db_session, clips):
    """反向对照：``preserve_human=False`` 时人工镜头**应当**被替换掉。"""
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, path=str(clips["multi_scene"]))
    plan = ai.plan_shots(asset.file_path)
    db.add(AssetShot(id=str(uuid.uuid4()), asset_id=asset.id,
                     start_ms=0, end_ms=plan.duration_ms,
                     source_duration_ms=plan.duration_ms, variant_ids=[], tags=[],
                     quality=None, transcript_refs=[], status="READY",
                     boundary_producer=f"{ai.HUMAN_BOUNDARY_PREFIX}店主", version=3))
    db.commit()
    ai.replace_shots_for_asset(db, asset=asset, plan=plan, preserve_human=False)
    db.commit()
    rows = ai.list_shots(db, asset.id)
    assert not any((r.boundary_producer or "").startswith(ai.HUMAN_BOUNDARY_PREFIX)
                   for r in rows), [(r.start_ms, r.boundary_producer) for r in rows]


def test_db_rejects_out_of_range_shot(db_session):
    """「时间包含于原文件」是**数据库级**约束，不是服务层的口头承诺。"""
    db = db_session
    asset = _make_asset(db)
    db.add(AssetShot(id=str(uuid.uuid4()), asset_id=asset.id,
                     start_ms=0, end_ms=5000, source_duration_ms=4000,
                     variant_ids=[], tags=[], quality=None, transcript_refs=[],
                     status="READY", boundary_producer="ffmpeg:scdet@10", version=1))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_db_rejects_inverted_span(db_session):
    db = db_session
    asset = _make_asset(db)
    db.add(AssetShot(id=str(uuid.uuid4()), asset_id=asset.id,
                     start_ms=900, end_ms=900, source_duration_ms=4000,
                     variant_ids=[], tags=[], quality=None, transcript_refs=[],
                     status="READY", boundary_producer="ffmpeg:scdet@10", version=1))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_db_rejects_non_positive_source_duration(db_session):
    db = db_session
    asset = _make_asset(db)
    db.add(AssetShot(id=str(uuid.uuid4()), asset_id=asset.id,
                     start_ms=0, end_ms=10, source_duration_ms=0,
                     variant_ids=[], tags=[], quality=None, transcript_refs=[],
                     status="READY", boundary_producer="x", version=1))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# ================================================================== update_shot
def _seed_shot(db, asset, *, start=0, end=1000, dur=4000, status="READY"):
    shot = AssetShot(id=str(uuid.uuid4()), asset_id=asset.id,
                     start_ms=start, end_ms=end, source_duration_ms=dur,
                     variant_ids=[], tags=[], quality=None, transcript_refs=[],
                     status=status, boundary_producer="ffmpeg:scdet@10", version=1)
    db.add(shot)
    db.commit()
    db.refresh(shot)
    return shot


def test_patch_revalidates_duration_against_the_file_on_disk(db_session, clips):
    """契约 §11「**重新验证时长**」：区间超出**原片真实时长** ⇒ 拒绝。

    ⚠️ 原片是 1 秒的片子，而库里那条镜头的 ``source_duration_ms`` 写的是 4000。
    如果实现信了库里的旧值，这个越界区间就会被放过 —— 所以本用例正是冲这一点来的。
    """
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, path=str(clips["clean"]))
    shot = _seed_shot(db, asset, start=0, end=500, dur=4000)
    with pytest.raises(ai.AssetIndexError) as ei:
        ai.update_shot(db, shot=shot, expected_version=1, end_ms=3500)
    assert ei.value.code == "SHOT_TIME_OUT_OF_RANGE"
    db.rollback()


def test_patch_accepts_in_range_interval_and_bumps_version(db_session, clips):
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, path=str(clips["long"]))       # 3 秒片
    shot = _seed_shot(db, asset, start=0, end=1000, dur=3000)
    updated = ai.update_shot(db, shot=shot, expected_version=1,
                             start_ms=200, end_ms=2000, actor="店主")
    db.commit()
    assert (updated.start_ms, updated.end_ms) == (200, 2000)
    assert updated.version == 2
    assert updated.boundary_producer == f"{ai.HUMAN_BOUNDARY_PREFIX}店主"
    assert updated.source_duration_ms == 3000, "新时长要写回去"


def test_patch_rejects_stale_expected_version(db_session, clips):
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, path=str(clips["long"]))
    shot = _seed_shot(db, asset, dur=3000)
    ai.update_shot(db, shot=shot, expected_version=1, status="EXCLUDED")
    db.commit()
    with pytest.raises(ai.AssetIndexError) as ei:
        ai.update_shot(db, shot=shot, expected_version=1, status="READY")
    assert ei.value.code == "SHOT_VERSION_CONFLICT"
    db.rollback()


def test_patch_revalidates_variant_identity(db_session, clips):
    """契约 §11「重新验证…**身份**」：不存在的规格必须被拒，不静默丢弃。"""
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, path=str(clips["long"]))
    shot = _seed_shot(db, asset, dur=3000)
    with pytest.raises(ai.AssetIndexError) as ei:
        ai.update_shot(db, shot=shot, expected_version=1, variant_ids=["不存在"])
    assert ei.value.code == "UNKNOWN_VARIANT"
    db.rollback()


def test_patch_rejects_unknown_status(db_session, clips):
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, path=str(clips["long"]))
    shot = _seed_shot(db, asset, dur=3000)
    with pytest.raises(ai.AssetIndexError) as ei:
        ai.update_shot(db, shot=shot, expected_version=1, status="WHATEVER")
    assert ei.value.code == "UNKNOWN_SHOT_STATUS"
    db.rollback()


def test_patch_recomputes_transcript_refs_when_interval_changes(db_session, clips):
    """区间一改，落在里面的口播归属必须重算（否则"口播边界"还指着旧区间）。"""
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, path=str(clips["long"]))
    shot = _seed_shot(db, asset, start=0, end=1000, dur=3000, status="READY")
    shot.transcript_refs = [{"start_ms": 100, "end_ms": 300, "text": "第一句"},
                            {"start_ms": 1500, "end_ms": 1800, "text": "第二句"}]
    db.commit()

    updated = ai.update_shot(db, shot=shot, expected_version=1,
                             start_ms=1200, end_ms=2600, actor="店主")
    db.commit()
    texts = [r["text"] for r in updated.transcript_refs]
    assert texts == ["第二句"], updated.transcript_refs


def test_multi_variant_shot_gets_explicit_tag(db_session, clips):
    """T21「**多商品有显式标签**」：``variant_ids`` 多于一个 ⇒ 自动带 ``multi_product``。"""
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db, path=str(clips["long"]))
    _, v1 = _make_variant(db, name="项链", key="链长=45cm")
    _, v2 = _make_variant(db, name="吊坠", key="款=星形")
    shot = _seed_shot(db, asset, dur=3000)

    updated = ai.update_shot(db, shot=shot, expected_version=1,
                             variant_ids=[v1.id, v2.id], actor="店主")
    db.commit()
    assert set(updated.variant_ids) == {v1.id, v2.id}
    assert "multi_product" in updated.tags

    # 反向：收回成一个规格，标签必须跟着消失（不许留一个骗人的标签）
    updated = ai.update_shot(db, shot=updated, expected_version=2,
                             variant_ids=[v1.id], actor="店主")
    db.commit()
    assert "multi_product" not in updated.tags


# ================================================================== 生产闸门
def test_assert_ready_accepts_ready_and_rejects_excluded(db_session):
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db)
    ready = _seed_shot(db, asset, status="READY")
    ai.assert_shot_ready_for_production(ready)          # 不抛即通过

    excluded = _seed_shot(db, asset, start=1000, end=2000, status="EXCLUDED")
    with pytest.raises(ai.AssetIndexError) as ei:
        ai.assert_shot_ready_for_production(excluded)
    assert ei.value.code == "SHOT_EXCLUDED"


def test_assert_ready_rejects_needs_review_with_the_offending_signals(db_session):
    """T21「低质片…**不可静默当合格**」的执行点：报错里要能看出是哪条信号。"""
    from app.services import asset_index as ai

    db = db_session
    asset = _make_asset(db)
    shot = _seed_shot(db, asset, status="NEEDS_REVIEW")
    shot.quality = {"signals": [{"kind": "BLACK_FRAME", "severity": "WARNING",
                                 "start_ms": 0, "end_ms": 1000, "detail": {},
                                 "producer": "ffmpeg:blackdetect"}],
                    "summary": {"signal_count": 1, "worst_severity": "WARNING"}}
    db.commit()
    with pytest.raises(ai.AssetIndexError) as ei:
        ai.assert_shot_ready_for_production(shot)
    assert ei.value.code == "SHOT_NOT_READY"
    assert "BLACK_FRAME" in ei.value.message


# ================================================================== HTTP 层
def test_upload_indexes_shots_and_endpoint_exposes_transcript_refs(client, clips):
    """T21「片段时间合法且**口播边界可查看**」—— 走真实上传链路。"""
    with open(clips["multi_scene"], "rb") as fh:
        resp = client.post("/api/assets/upload",
                           files={"file": ("scene.mp4", fh, "video/mp4")},
                           data={"rights_scope": "self_shot"})
    assert resp.status_code == 200, resp.text
    body = resp.json()["data"]
    shots_info = body["shots"]
    assert shots_info["ok"] is True, shots_info
    assert shots_info["shot_count"] >= 2, shots_info
    assert shots_info["probe_status"] in ("OK", "PARTIAL"), shots_info

    asset_id = body["asset"]["id"]
    got = client.get(f"/api/v1/assets/{asset_id}/shots")
    assert got.status_code == 200, got.text
    payload = got.json()["data"]
    assert payload["shot_count"] == shots_info["shot_count"]

    duration = body["asset"]["duration"] * 1000
    for shot in payload["shots"]:
        assert 0 <= shot["start_ms"] < shot["end_ms"] <= duration + 1, shot
        assert "transcript_refs" in shot
        assert "quality" in shot and "status" in shot
        assert shot["boundary_producer"]
        assert shot["version"] == 1


def test_reimport_completes_missing_index(client, clips):
    """T21「重复导入同一文件」：上一次没切成功 ⇒ 这一次补上。"""
    from app.database import SessionLocal
    from app.services import asset_index as ai

    with open(clips["clean"], "rb") as fh:
        first = client.post("/api/assets/upload",
                            files={"file": ("c.mp4", fh, "video/mp4")},
                            data={"rights_scope": "self_shot"})
    assert first.status_code == 200, first.text
    asset_id = first.json()["data"]["asset"]["id"]

    # 模拟"上次没切成功"：把镜头删掉
    db = SessionLocal()
    try:
        for row in ai.list_shots(db, asset_id):
            db.delete(row)
        db.commit()
        assert ai.list_shots(db, asset_id) == []
    finally:
        db.close()

    with open(clips["clean"], "rb") as fh:
        second = client.post("/api/assets/upload",
                             files={"file": ("c.mp4", fh, "video/mp4")},
                             data={"rights_scope": "self_shot"})
    assert second.status_code == 200, second.text
    data = second.json()["data"]
    assert data["deduplicated"] is True
    assert data["shots"]["ok"] is True and data["shots"]["shot_count"] >= 1, data["shots"]


def test_patch_endpoint_updates_interval_and_reports_conflict(client, clips):
    with open(clips["multi_scene"], "rb") as fh:
        resp = client.post("/api/assets/upload",
                           files={"file": ("s.mp4", fh, "video/mp4")},
                           data={"rights_scope": "self_shot"})
    asset_id = resp.json()["data"]["asset"]["id"]
    shots = client.get(f"/api/v1/assets/{asset_id}/shots").json()["data"]["shots"]
    shot = shots[0]

    ok = client.patch(f"/api/v1/shots/{shot['id']}",
                      json={"expected_version": shot["version"],
                            "end_ms": shot["end_ms"], "status": "EXCLUDED",
                            "actor": "店主"})
    assert ok.status_code == 200, ok.text
    after = ok.json()["data"]
    assert after["status"] == "EXCLUDED"
    assert after["version"] == shot["version"] + 1

    stale = client.patch(f"/api/v1/shots/{shot['id']}",
                         json={"expected_version": shot["version"], "status": "READY"})
    assert stale.status_code == 409, stale.text
    assert "SHOT_VERSION_CONFLICT" in stale.text


def test_patch_endpoint_rejects_out_of_range_interval(client, clips):
    with open(clips["clean"], "rb") as fh:
        resp = client.post("/api/assets/upload",
                           files={"file": ("c.mp4", fh, "video/mp4")},
                           data={"rights_scope": "self_shot"})
    asset_id = resp.json()["data"]["asset"]["id"]
    shot = client.get(f"/api/v1/assets/{asset_id}/shots").json()["data"]["shots"][0]

    bad = client.patch(f"/api/v1/shots/{shot['id']}",
                       json={"expected_version": shot["version"], "end_ms": 999999})
    assert bad.status_code == 400, bad.text
    assert "SHOT_TIME_OUT_OF_RANGE" in bad.text


def test_shot_endpoints_404_for_missing_rows(client):
    assert client.get("/api/v1/assets/424242/shots").status_code == 404
    assert client.patch("/api/v1/shots/no-such-shot",
                        json={"expected_version": 1}).status_code == 404


def test_replace_shots_does_not_touch_original_file(db_session, clips):
    """T21「原片不修改」：切镜头是**只读**动作。"""
    import hashlib

    from app.services import asset_index as ai

    db = db_session
    src = clips["multi_scene"]
    before = hashlib.sha256(src.read_bytes()).hexdigest()
    asset = _make_asset(db, path=str(src))
    ai.replace_shots_for_asset(db, asset=asset, plan=ai.plan_shots(str(src)))
    db.commit()
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before
