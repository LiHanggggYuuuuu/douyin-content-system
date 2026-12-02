"""P6 批次 3（T23）：**用同一份 EditPlan 驱动 FFmpeg 直出与剪映草稿** —— 时间轴、字幕、节拍。

T23 原文（``04-验收用例与追踪矩阵.md``）：

    操作：指定与首段素材节拍不同的 BGM；使用含完整句子的口播；输出 FFmpeg 成片和剪映草稿。
    预期：二者读取同一 EditPlan；节拍基于实际 BGM；不为卡点切断口播句子；
          字幕不得越界，声画对齐。字幕安全区作为可配置内部默认，不写成平台官方规范。

契约 §7 那一行原文：

    使用统一 EditPlan 作为 FFmpeg 直出与剪映草稿的共同输入，时间、字幕、裁剪、BGM 来源一致。

本模块把 EditPlan **解析成一份渲染事实**，再分别喂给两条输出通道。四条硬保证写在代码里，
每一条都有对应断言（``tests/test_render_plan.py``）：

1. **同一份计划**：``resolve_segments`` 是一次解析，FFmpeg 命令与草稿段落**都**从它派生。
   ``plan_hash`` 是计划自身的指纹；``segments_echo`` 是"两条通道各自读到的段落"，
   逐项可比（``asset_id`` / ``file`` / ``source_in_ms`` / ``duration_ms``）。
2. **节拍基于实际 BGM**：beats 来自 ``beat.analyze_beat(BGM文件)["beats"]``（真实音频分析），
   **不是**任一素材的 BPM 周期。``resolve_bgm`` 里没有"从素材取 BPM"的分支。
3. **不为卡点切断口播**：``snap_to_beats`` 只**裁剪**（从不延长，保证不越出计划圈定的镜头区间），
   且只有当目标节拍**落在静音空隙里**时才接受 —— 落进任何一句口播的区间就整条拒绝并留因。
4. **字幕不越界**：``layout_subtitles`` 按 ``config.SUBTITLE_SAFE_AREA``（**可配置内部默认**，
   不是平台规范）算几何；越界如实报 ``overflow``，不美化。

⚠️ **两条边界（不许越界宣布）**：
- 合成的"字幕框"是**排版模型的推算**（字号 + 字符宽高比），不是渲染像素实测。
  真实像素级越界由**渲染后**的机械必检（``quality_gate`` 的 ``subtitles_within_safe_area``）判定。
  本模块把 ``estimated=true`` 标出来，免得别人把推算当实测。
- ASS 的 ``Alignment=2`` + ``MarginL/R`` 保证字幕**横向**落在框内（libass 会按边距换行），
  **纵向**超长文本仍可能向上溢出 ⇒ 纵向这件事只有几何判据能兜住。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

from .. import config
from ..models import Asset, AssetShot, ContentBrief, EditPlan, TemplateVersion, VideoOut
from . import beat as beat_svc
from . import asset_index, draft_builder, edit_plan, plan_freshness, planning, quality_gate, subtitle

#: 卡点容差：距边界多少毫秒内的节拍才值得为它裁剪。
DEFAULT_BEAT_TOLERANCE_MS = 300
#: 裁剪后一段不得短于这个值（否则会裁出一帧都不到的碎段）。
MIN_SEGMENT_MS = 200
#: BGM 默认压低音量（与 ``bgm.mix_bgm`` 一致：-20dB 不压人声）。
BGM_VOLUME_DB = -20.0
#: 开启人声避让时 BGM 的基准音量（更高，靠 sidechain 压下去；静态 -20dB 听不见才对）。
BGM_DUCK_VOLUME_DB = -12.0

#: 字幕排版模型：汉字按全宽、ASCII 按半宽估宽。**是推算，不是实测**。
CJK_FONT_SIZE = 58
LINE_HEIGHT_RATIO = 1.20
CJK_WIDTH_RATIO = 1.00
ASCII_WIDTH_RATIO = 0.55

DEFAULT_OUT_DIRNAME = "outs"

#: T24 的**"计划时长"口径**：本次渲染**打算产出**的时间线长度（卡点之后）。
#:
#: 为什么不用计划的 base 长度：卡点**只裁不延**（T23 的正常行为），base 与实际
#: 天然差 Σ(裁剪量)。用 base 就会把"正常卡点"判成"时长不符"。真正的判据是
#: **"文件时长 == 我们让 ffmpeg 产出的时长"** —— 两侧独立取源（意图 vs ffprobe 实测），
#: 错的是编码/封装丢帧这一类，而不是卡点。
DURATION_BASIS_AFTER_BEAT_SNAP = "plan_timeline_after_beat_snap"


def _cleanup_dir(path) -> None:
    """尽力清理临时目录。**清理失败绝不允许改写渲染结论**。

    ⚠️ 2026-10-04 实测根因（一次"随机红"追出来的）：本机沙箱对**批量删除**是
    fail-closed 的 —— ``shutil.rmtree`` 会被守卫拦成 ``SystemExit(1)``
    （``[safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED]``）。而
    ``ignore_errors=True`` **只吃 ``OSError``，吃不掉 ``SystemExit``** ⇒
    一个**已经渲染成功**的调用会在收尾时把整个进程打掉：在 pytest 里表现为
    "真渲染那条用例偶尔红、重跑又绿"，在生产里表现为"成片已生成但接口 500"。

    所以这里把清理当作**纯粹尽力而为**：它的任何失败都只意味着"临时目录留下了"，
    不该被读成"这次渲染失败了"。残留由外层兜底（测试用临时目录、生产在 ``outs/``）。
    """
    try:
        shutil.rmtree(path, ignore_errors=True)
    except (SystemExit, Exception):   # noqa: BLE001 —— 见 docstring：清理失败不改写结论
        pass


class RenderError(RuntimeError):
    """渲染失败 / 拒绝渲染。``code`` 供 API 映射 HTTP 状态码（与 edit_plan 同约定）。"""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


# ------------------------------------------------------------------ 计划指纹
def plan_digest(doc: dict) -> dict:
    """把计划压成一份**可比**的摘要（供界面/证据回答"渲染用的到底是哪一版计划"）。"""
    segs = doc.get("segments") or []
    bgm = doc.get("bgm") or {}
    total = 0
    ends: list[int] = []
    all_positioned = True
    for s in segs:
        try:
            dur = int(s["source_out_ms"]) - int(s["source_in_ms"])
        except (KeyError, TypeError, ValueError):
            continue
        if dur <= 0:
            continue
        total += dur
        tin = s.get("timeline_in_ms")
        if tin is None:
            all_positioned = False
        else:
            ends.append(int(tin) + dur)
    return {
        "brief_version_id": doc.get("brief_version_id"),
        "template_version_id": doc.get("template_version_id"),
        "fact_version_ids": list(doc.get("fact_version_ids") or []),
        "seed": doc.get("seed"),
        "status": doc.get("status"),
        "segment_count": len(segs),
        "segments": [
            {
                "section_id": s.get("section_id"), "shot_id": s.get("shot_id"),
                "asset_id": s.get("asset_id"), "source_in_ms": s.get("source_in_ms"),
                "source_out_ms": s.get("source_out_ms"),
                "timeline_in_ms": s.get("timeline_in_ms"),
                "audio_mode": s.get("audio_mode"), "required": bool(s.get("required")),
            }
            for s in segs
        ],
        "bgm": {"asset_id": bgm.get("asset_id"), "ducking": bool(bgm.get("ducking", True))},
        "render": dict(doc.get("render") or {}),
        # 末端值（扣掉转场重叠），与 quality_gate.plan_duration_ms 同口径
        "total_duration_ms": max(ends) if (ends and all_positioned) else (total or 0),
    }


def plan_hash(doc: dict) -> str:
    """计划摘要的 sha256 —— 两条通道"读的是同一份计划"这件事的可比对凭据。"""
    payload = json.dumps(plan_digest(doc), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ 段落解析
def _production_gate(db, plan: EditPlan, doc: dict) -> dict:
    """Recheck current inputs, including plans created before input freezing existed."""
    brief = db.get(ContentBrief, plan.brief_id)
    input_failures = []
    if brief is None:
        input_failures.append({"code": "BRIEF_NOT_FOUND", "message": "计划对应的任务书不存在"})
    elif brief.status != "APPROVED":
        input_failures.append({"code": "BRIEF_NOT_APPROVED", "message": "计划对应的任务书尚未批准或已被取代"})
    elif brief.version != plan.brief_version:
        input_failures.append({"code": "BRIEF_VERSION_MISMATCH", "message": "计划引用的任务书版本不一致"})
    if brief is not None:
        template_id = brief.template_version_id
        if doc.get("template_version_id") != template_id:
            input_failures.append({"code": "TEMPLATE_VERSION_MISMATCH", "message": "计划模板与已批准任务书所选模板不一致"})
        if template_id is not None:
            template = db.get(TemplateVersion, template_id)
            if template is None or template.status not in ("ACTIVE", "TRIAL"):
                input_failures.append({"code": "TEMPLATE_NOT_USABLE", "message": "任务书所选模板不存在或未处于启用/试用状态"})
    bgm_id = (doc.get("bgm") or {}).get("asset_id")
    if bgm_id is not None:
        bgm = db.get(Asset, bgm_id)
        if bgm is None:
            input_failures.append({"code": "BGM_NOT_FOUND", "message": "所选 BGM 素材不存在"})
        elif bgm.rights_scope not in asset_index.ALLOWED_PRODUCTION_RIGHTS:
            input_failures.append({"code": "BGM_RIGHTS_UNCONFIRMED", "message": "BGM 必须为实拍或已授权素材，不能使用参考或用途未确认素材"})
        elif not bgm.file_path or not Path(bgm.file_path).is_file():
            input_failures.append({"code": "BGM_FILE_MISSING", "message": "BGM 文件不可读"})
        elif not bgm.has_audio:
            input_failures.append({"code": "BGM_NO_AUDIO", "message": "BGM 素材没有音轨"})
    requirements = ({s["section_id"]: s for s in edit_plan.sections_from_brief(brief)}
                    if brief is not None else {})
    rows = []
    for segment in doc.get("segments") or []:
        asset = db.get(Asset, segment["asset_id"])
        shot = db.get(AssetShot, segment["shot_id"]) if segment.get("shot_id") else None
        spec = requirements.get(segment.get("section_id"), {})
        result = planning.hard_filter(
            db, shot=shot, asset=asset,
            required_variant_ids=spec.get("required_variant_ids", segment.get("variant_ids") or []),
            required_duration_ms=int(segment["source_out_ms"]) - int(segment["source_in_ms"]),
            requires_speech=bool(spec.get("requires_speech")))
        failures = result.as_dict()["failures"]
        if shot is not None:
            if shot.asset_id != segment["asset_id"]:
                failures.append({"code": "SHOT_ASSET_MISMATCH", "message": "镜头不属于计划引用的素材",
                                 "ui_action": "重新排计划，使用同一素材的镜头和文件"})
            if not (shot.start_ms <= int(segment["source_in_ms"])
                    < int(segment["source_out_ms"]) <= shot.end_ms):
                failures.append({"code": "SOURCE_RANGE_EXCEEDS_SHOT", "message": "计划区间超出当前镜头可用区间",
                                 "ui_action": "重新排计划或修正镜头区间"})
        rows.append({"section_id": segment.get("section_id"), "asset_id": segment["asset_id"],
                     "shot_id": segment.get("shot_id"), "failures": failures})
    return {"ok": not input_failures and all(not row["failures"] for row in rows),
            "failures": input_failures, "segments": rows}


def resolve_segments(db, doc: dict, *, require_files: bool = True) -> list[dict[str, Any]]:
    """把契约 §7 的 ``segments`` 解析成**渲染事实**（两条输出通道的唯一来源）。

    每一项新增（相对契约字段）：

    - ``file`` —— ``assets.file_path``（**必须存在**，否则这条计划渲染不出来）；
    - ``has_audio`` —— 素材自带音轨**且** ``audio_mode != 'mute'``（决定转码时映射原声还是补静音）；
    - ``duration_ms`` —— ``source_out_ms - source_in_ms``，即这一段在时间轴上的长度；
    - ``speech`` —— 落在本段内的口播句边界（**段内相对 ms**），来源是
      ``asset_shots.transcript_refs``（真实转写的句边界），带 ``truncated`` 标记：
      计划圈定的区间**自己**把句子切了一半时如实标出来（不是卡点造成的）。
    """
    out: list[dict[str, Any]] = []
    for s in (doc.get("segments") or []):
        asset_id = s.get("asset_id")
        asset = db.get(Asset, int(asset_id)) if asset_id is not None else None
        src_in = int(s.get("source_in_ms") or 0)
        src_out = int(s.get("source_out_ms") or 0)
        dur = max(0, src_out - src_in)

        file_path = getattr(asset, "file_path", None)
        exists = bool(file_path) and Path(str(file_path)).exists()
        if require_files and not exists:
            raise RenderError(
                "ASSET_FILE_MISSING",
                f"段落 {s.get('section_id')} 的素材文件不存在：{file_path!r}",
                "计划引用的素材可能已移动/清理；重新上传素材或重排计划")

        # ⚠️ 计划区间超出素材实际时长 ⇒ **两条通道必须一致地拒绝**。
        #    实测根因：ffmpeg 的 ``-t`` 只是"截到这么长"，超了就静默截短；而剪映草稿
        #    （``jianying_draft``）会直接报"截取范围超出素材时长"。同一条计划，
        #    一条通道悄悄少一截、另一条报错 —— 这就是"两条通道读同一份计划"在
        #    事实层面已经不成立了。所以在这里（共同上游）挡住。
        #    容差 200ms：``assets.duration`` 是入库时探测的，与真文件可能差几帧。
        asset_dur_ms = int(round(float(getattr(asset, "duration", 0) or 0) * 1000))
        if require_files and asset_dur_ms > 0 and src_out > asset_dur_ms + 200:
            raise RenderError(
                "SOURCE_RANGE_EXCEEDS_ASSET",
                f"段落 {s.get('section_id')} 的区间 [{src_in},{src_out}]ms 超出素材实际时长 "
                f"{asset_dur_ms}ms（asset #{asset_id}）",
                "计划引用的区间与素材不符；重排计划或修正素材时长")

        audio_mode = str(s.get("audio_mode") or "mute")
        has_audio = bool(getattr(asset, "has_audio", False)) and audio_mode != "mute"

        shot = db.get(AssetShot, str(s.get("shot_id"))) if s.get("shot_id") else None
        speech = _speech_in_window(shot, src_in, src_out)

        out.append({
            "section_id": s.get("section_id"),
            "label": s.get("label"),
            "role": s.get("role"),
            "shot_id": s.get("shot_id"),
            "asset_id": None if asset_id is None else int(asset_id),
            "file": file_path,
            "file_exists": exists,
            "source_in_ms": src_in,
            "source_out_ms": src_out,
            "duration_ms": dur,
            "timeline_in_ms": int(s.get("timeline_in_ms") or 0),
            "audio_mode": audio_mode,
            "has_audio": has_audio,
            "required": bool(s.get("required")),
            "speech": speech,
        })
    return out


def _speech_in_window(shot: AssetShot | None, src_in: int, src_out: int) -> list[dict]:
    """把镜头里的口播句边界裁到 ``[src_in, src_out]``，转成**段内相对 ms**。"""
    if shot is None:
        return []
    refs = shot.transcript_refs or []
    out: list[dict] = []
    for r in refs:
        try:
            r_in = int(r.get("start_ms") or r.get("start") or 0)
            r_out = int(r.get("end_ms") or r.get("end") or 0)
        except (TypeError, ValueError):
            continue
        if r_out <= r_in:
            continue
        if r_out <= src_in or r_in >= src_out:       # 与窗口无交集
            continue
        lo, hi = max(r_in, src_in), min(r_out, src_out)
        out.append({
            "in_ms": lo - src_in,
            "out_ms": hi - src_in,
            "text": (r.get("text") or "").strip(),
            "truncated": bool(r_in < src_in or r_out > src_out),
        })
    out.sort(key=lambda x: x["in_ms"])
    return out


def absolute_speech(segments: Sequence[dict], durs_ms: Sequence[int]) -> list[dict]:
    """把段内相对的口播区间换算到**全局时间轴**（按给定的各段时长累加）。"""
    cursor = 0
    out: list[dict] = []
    for i, seg in enumerate(segments):
        for sp in seg.get("speech") or []:
            out.append({
                "section_id": seg.get("section_id"), "segment_index": i,
                "start_ms": cursor + int(sp["in_ms"]),
                "end_ms": cursor + int(sp["out_ms"]),
                "text": sp.get("text") or "",
                "truncated_by_plan": bool(sp.get("truncated")),
            })
        cursor += int(durs_ms[i])
    out.sort(key=lambda x: x["start_ms"])
    return out


# ------------------------------------------------------------------ BGM 与节拍
def resolve_bgm(db, doc: dict) -> dict[str, Any]:
    """解析计划里的 BGM，并**从它的真实音频**取节拍点。

    ⚠️ T23 原文明写「节拍基于**实际 BGM**」⇒ 这里 beats 的**唯一来源**是
    ``beat.analyze_beat(实际文件)``。没有任何"退而取素材 BPM"的分支 ——
    那种回退会让"节拍基于实际 BGM"这条在 BGM 不可用时**静默变成**"基于素材"。
    BGM 拿不到就如实 ``ok=False``，由调用方决定降级（且降级依据要落进证据）。
    """
    bgm = doc.get("bgm") or {}
    asset_id = bgm.get("asset_id")
    result: dict[str, Any] = {
        "asset_id": asset_id, "path": None, "ok": False,
        "bpm": None, "beats": [], "beats_ms": [],
        "ducking": bool(bgm.get("ducking", True)),
        "beat_ids_declared": list(bgm.get("beat_ids") or []),
        "reason": "",
    }
    if asset_id is None:
        result["reason"] = "计划未指定 BGM（bgm.asset_id 为 null）"
        return result
    asset = db.get(Asset, int(asset_id)) if str(asset_id).isdigit() else None
    path = getattr(asset, "file_path", None)
    if not path or not Path(str(path)).exists():
        result["reason"] = f"BGM 文件不存在：{path!r}"
        return result
    result["path"] = str(path)
    analysis = beat_svc.analyze_beat(str(path))
    if not analysis.get("ok"):
        result["reason"] = f"节拍分析失败：{analysis.get('reason') or 'ok=False'}"
        return result
    result["ok"] = True
    result["bpm"] = analysis.get("bpm")
    # ⚠️ ``beat.analyze_beat`` 的 ``beats`` 单位是**秒**；本模块的时间基是**毫秒**。
    #    两个都留：``beats``（原始，秒，与上游一致）、``beats_ms``（本模块用）。
    #    首版只留了秒版，结果卡点拿"0.51 秒"去比"2600 毫秒"，永远找不到边界前的节拍
    #    —— 而且**静默**（记录里只写"容差内无节拍"），看起来像"这首 BGM 没节拍"。
    result["beats"] = [float(b) for b in (analysis.get("beats") or [])]
    result["beats_ms"] = [int(round(f * 1000.0)) for f in result["beats"]]
    result["n_beats"] = len(result["beats_ms"])
    return result


# ------------------------------------------------------------------ 卡点（不切断口播）
def snap_to_beats(
    segments: Sequence[dict], *, beats_ms: Sequence[float],
    speech_abs: Sequence[dict], base_durations_ms: Sequence[int] | None = None,
    tolerance_ms: int = DEFAULT_BEAT_TOLERANCE_MS, min_segment_ms: int = MIN_SEGMENT_MS,
) -> tuple[list[int], list[dict]]:
    """**只裁剪**的时间轴卡点。返回 ``(各段新时长, 逐边界判定记录)``。

    规则（三条，缺一不可）：

    1. 候选节拍必须是**不晚于当前边界**的、容差内**最晚**的那个 ——
       **只裁不延**。延长会让这一段用上计划**没有圈定**的素材（可能没校验过），
       而裁剪永远只用计划已圈定的区间，安全。
    2. 裁剪后该段不得短于 ``min_segment_ms``。
    3. 目标时刻**不得落在任何一句口播的区间内**（严格内部）——
       这就是「不为卡点切断口播句子」。落进去 ⇒ 整条拒绝并**记下拒因**。

    三条任一不满足就**保持原边界**，并把原因写进记录（不是静默跳过）。
    """
    durs = list(base_durations_ms) if base_durations_ms is not None else [
        int(s.get("duration_ms") or 0) for s in segments]
    if not segments:
        return durs, []

    beats = sorted(float(b) for b in (beats_ms or []))
    speech = list(speech_abs or [])
    n = len(segments)
    records: list[dict] = []
    cursor = 0
    for i in range(n):
        end = cursor + int(durs[i])
        if i >= n - 1:                               # 最后一段的末端是片尾，不参与卡点
            cursor = end
            continue
        rec: dict[str, Any] = {
            "segment_index": i, "section_id": segments[i].get("section_id"),
            "boundary_base_ms": end, "snapped": False, "boundary_ms": end,
        }
        cand = _latest_beat_at_or_below(beats, end, tolerance_ms)
        if cand is None:
            rec["reason"] = f"容差 {tolerance_ms}ms 内边界之前无节拍"
        elif cand == end:
            # 边界**本来就踩在节拍上** ⇒ 不是"卡上了"，是"无需卡"。分开记，
            # 否则"snapped=True 但 trim=0"会让统计看起来卡点很多。
            rec["reason"] = "边界已在节拍上，无需裁剪"
        elif cand < cursor + min_segment_ms:
            rec["reason"] = f"该节拍会使本段短于 {min_segment_ms}ms"
        else:
            hit = _speech_hit(speech, cand)
            if hit is not None:
                rec["reason"] = (f"节拍 {cand}ms 落在口播句 "
                                 f"[{hit['start_ms']},{hit['end_ms']}] 内 ⇒ 拒绝裁剪（不切断语句）")
                rec["blocked_by_speech"] = {"start_ms": hit["start_ms"],
                                            "end_ms": hit["end_ms"], "text": hit["text"]}
            else:
                new_dur = int(round(cand)) - cursor
                rec.update({"snapped": True, "boundary_ms": int(round(cand)),
                            "trim_ms": int(durs[i]) - new_dur})
                durs[i] = new_dur
                end = int(round(cand))
        records.append(rec)
        cursor = end

    # 时长必须为正整数（裁过头一律回到最小值，别产生 0 长度段）
    durs = [max(0, int(d)) for d in durs]
    return durs, records


def _latest_beat_at_or_below(beats: Sequence[float], t_ms: float,
                             tolerance_ms: int) -> int | None:
    lo = t_ms - tolerance_ms
    cands = [b for b in beats if lo <= b <= t_ms]
    return int(round(max(cands))) if cands else None


def _speech_hit(speech: Sequence[dict], t_ms: float) -> dict | None:
    for sp in speech:
        if int(sp["start_ms"]) < t_ms < int(sp["end_ms"]):
            return sp
    return None


# ------------------------------------------------------------------ 字幕
def build_subtitles(segments: Sequence[dict], durs_ms: Sequence[int]) -> list[dict]:
    """字幕来自**实拍转写的句边界**（``asset_shots.transcript_refs``），并按时间轴对齐。

    声画对齐的可证形态就是：每条字幕的时间区间 == 它所转写的那句口播的时间区间。
    """
    out: list[dict] = []
    for sp in absolute_speech(segments, durs_ms):
        text = (sp.get("text") or "").strip()
        if not text:
            continue
        out.append({"start_ms": int(sp["start_ms"]), "end_ms": int(sp["end_ms"]),
                    "text": text, "section_id": sp.get("section_id"),
                    "truncated_by_plan": bool(sp.get("truncated_by_plan"))})
    return out


def _text_width_px(text: str, font_size: int) -> float:
    w = 0.0
    for ch in text:
        w += font_size * (CJK_WIDTH_RATIO if ord(ch) > 0x2E7F else ASCII_WIDTH_RATIO)
    return w


def layout_subtitles(subs: Sequence[dict], *, safe_area: tuple[float, float, float, float],
                     play_res: tuple[int, int] = (1080, 1920),
                     font_size: int = CJK_FONT_SIZE) -> dict[str, Any]:
    """按安全区算每条字幕的几何框（归一化 ``x0,y0,x1,y1``）并判越界。

    ⚠️ **这是排版模型的推算**（``estimated=true``），不是渲染像素实测：
    按"汉字全宽、ASCII 半宽"估文本宽度，按 ``LINE_HEIGHT_RATIO`` 估行高。
    它的用处是**在烧录前**就发现"这条字幕注定横向/纵向放不下"，从而不把缺陷
    烧进成片；真实像素级越界仍由渲染后的机械必检兜底。
    """
    W, H = int(play_res[0]), int(play_res[1])
    x0n, y0n, x1n, y1n = safe_area
    bx0, bx1 = x0n * W, x1n * W
    by0, by1 = y0n * H, y1n * H
    avail_w = max(1.0, bx1 - bx0)
    avail_h = max(1.0, by1 - by0)
    line_h = font_size * LINE_HEIGHT_RATIO

    items: list[dict] = []
    overflow: list[dict] = []
    for s in subs:
        text = s.get("text") or ""
        tw = _text_width_px(text, font_size)
        lines = max(1, int(-(-tw // avail_w)))        # ceil
        block_h = lines * line_h
        draw_w = min(tw, avail_w)
        # 底部对齐（与 ASS Alignment=2 + MarginV 一致）：底边贴 y1，向上长
        top = by1 - block_h
        box = (bx0 / W, min(by1, max(by0, top)) / H, (bx0 + draw_w) / W, by1 / H)
        fits_h = block_h <= avail_h
        fits_w = tw <= avail_w + 1e-6
        item = {
            "start_ms": int(s["start_ms"]), "end_ms": int(s["end_ms"]), "text": text,
            "section_id": s.get("section_id"),
            "lines": lines, "text_width_px": round(tw, 1), "block_height_px": round(block_h, 1),
            "x0": round(box[0], 4), "y0": round(box[1], 4),
            "x1": round(box[2], 4), "y1": round(box[3], 4),
            "fits": bool(fits_h and fits_w),
            "overflow_h": None if fits_h else round(block_h - avail_h, 1),
            "overflow_w": None if fits_w else round(tw - avail_w, 1),
        }
        items.append(item)
        if not item["fits"]:
            overflow.append({"start_ms": item["start_ms"], "text": text,
                             "overflow_h_px": item["overflow_h"],
                             "overflow_w_px": item["overflow_w"]})

    return {
        "safe_area": list(safe_area), "play_res": [W, H], "font_size": font_size,
        "estimated": True,
        "note": "几何为排版模型推算（汉字全宽/ASCII 半宽 + 行高比），非渲染像素实测",
        "count": len(items), "items": items,
        "out_of_bounds": overflow,
        "all_within": not overflow,
    }


# ------------------------------------------------------------------ FFmpeg 命令（参数数组）
def _escape_filter_path(p: str) -> str:
    """路径 → 可安全塞进 ffmpeg **filter 参数**的写法。返回**带单引号**的形式。

    ⚠️ **必须连单引号一起给**（2026-10-04 实测，三种写法只有一种过）：

    | 写法 | 结果 |
    |---|---|
    | ``ass=D:/tmp/x.ass`` | ❌ ``Unable to parse "original_size" option value "/tmp/x.ass"`` |
    | ``ass=D\\:/tmp/x.ass`` | ❌ 同上（``D:`` 被当参数分隔，剩余被当 image size） |
    | ``ass='D\\:/tmp/x.ass'`` | ✅ |

    不加引号时，ffmpeg 把路径按位置参数分派给滤镜的第一个可选参数
    ``original_size``，于是报"把路径当图像尺寸解析失败"—— **报错完全没提引号**，
    很容易被误判成"文件不存在"或"滤镜坏了"。中文 + 空格 + ``#`` 的路径实测同样过。

    反斜杠先归一成 ``/``，再把 filter 里的特殊字符逐个转义；路径内的单引号用
    ``'\\''``（收引号 + 转义引号 + 重开引号）表达 —— 这是 libavfilter 引号语法的
    标准写法，直接写 ``\\'`` 会被当成"引号未闭合"。
    """
    s = str(p).replace("\\", "/")
    for ch in ("'", "[", "]", ":", ","):
        s = s.replace(ch, "\\" + ch)
    s = s.replace("\\'", "'\\''")            # 引号闭合/重开，避免引号未闭合
    return f"'{s}'"


def command_summary(argv: Sequence[str]) -> str:
    """把参数数组压成一行**可读的编码命令摘要**（实施手册 §10 P6.2 要求保存）。

    含空格/中文/特殊字符的参数用单引号包起来 —— 摘要只求**人能核对**，
    真正的执行永远用参数数组（不经 shell）。
    """
    parts = []
    for a in argv:
        a = str(a)
        parts.append(f"'{a}'" if ((" " in a) or ("'" in a) or (a == "")) else a)
    return " ".join(parts)


def build_ffmpeg_steps(
    segments: Sequence[dict], durs_ms: Sequence[int], *, workdir: Path, out_path: Path,
    render: dict, subtitles_ass: str | None = None, bgm_path: str | None = None,
    ducking: bool = True,
) -> list[dict[str, Any]]:
    """构造 FFmpeg 执行步骤（**全部用参数数组**）。返回 ``[{step, argv, summary, files?}]``。

    与既有 ``editing.compose`` 同构（逐段归一 → concat → 字幕 → BGM → faststart），
    区别只有一处但很关键：**每一步的输入都来自 EditPlan 解析出的段落**，
    没有"按标签再挑一次素材"的空间 —— 那会让成片与草稿选的不是同一批镜头。

    ⚠️ **本函数不写任何文件**（纯构造）。``concat`` 步骤需要一份列表文件，
    它的内容挂在 ``files`` 上，由**执行方**（``render``）在跑该步之前落盘。
    这么分是为了让 ``dry_run`` 真的零副作用 —— 一个"只算不写"的函数
    不可能在 dry_run 里偷偷留下临时文件。
    """
    W = int(render.get("width") or 1080)
    H = int(render.get("height") or 1920)
    fps = float(render.get("fps") or 30)
    steps: list[dict[str, Any]] = []

    concat_list = workdir / "concat.txt"
    lines: list[str] = []
    for i, seg in enumerate(segments):
        dur_s = int(durs_ms[i]) / 1000.0
        src_in_s = int(seg["source_in_ms"]) / 1000.0
        norm = workdir / f"seg_{i}.mp4"
        argv = [config.FFMPEG_BIN, "-y"]
        if src_in_s > 0:
            argv += ["-ss", f"{src_in_s:.3f}"]
        argv += ["-i", str(seg["file"])]
        if not seg.get("has_audio"):
            argv += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
        argv += [
            "-vf", (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
                    f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1"),
            "-r", f"{fps:g}", "-t", f"{dur_s:.3f}",
            "-map", "0:v:0",
            "-map", "1:a:0" if not seg.get("has_audio") else "0:a:0",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
            "-shortest", str(norm),
        ]
        steps.append({"step": f"normalize_{i}", "argv": argv,
                      "summary": command_summary(argv)})
        lines.append(f"file '{norm.as_posix()}'")

    joined = workdir / "joined.mp4"
    argv = [config.FFMPEG_BIN, "-y", "-f", "concat", "-safe", "0",
            "-i", str(concat_list), "-c", "copy", str(joined)]
    steps.append({"step": "concat", "argv": argv, "summary": command_summary(argv),
                  "files": {str(concat_list): "\n".join(lines) + "\n"}})

    current = joined
    if subtitles_ass:
        sub_out = workdir / "subbed.mp4"
        argv = [config.FFMPEG_BIN, "-y", "-i", str(current),
                "-vf", f"ass={_escape_filter_path(subtitles_ass)}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                str(sub_out)]
        steps.append({"step": "subtitles", "argv": argv, "summary": command_summary(argv)})
        current = sub_out

    if bgm_path and Path(bgm_path).exists():
        bgm_out = workdir / "bgm.mp4"
        if ducking:
            # 人声避让：以原声为 sidechain 压缩 BGM（主 PRD §10 C-02「BGM 人声避让」）
            fc = (f"[1:a]volume={BGM_DUCK_VOLUME_DB}dB[bgm];"
                  f"[bgm][0:a]sidechaincompress=threshold=0.030:ratio=8:attack=20:release=400[bgmc];"
                  f"[0:a][bgmc]amix=inputs=2:duration=first:normalize=0[aout]")
        else:
            fc = (f"[1:a]volume={BGM_VOLUME_DB}dB[bgm];"
                  f"[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=2[aout]")
        argv = [config.FFMPEG_BIN, "-y", "-i", str(current),
                "-stream_loop", "-1", "-i", str(bgm_path),
                "-filter_complex", fc,
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                "-shortest", str(bgm_out)]
        steps.append({"step": "bgm", "argv": argv, "summary": command_summary(argv)})
        current = bgm_out

    # 收口：统一加 faststart（主 PRD §10 C-02 默认参数含 faststart）
    argv = [config.FFMPEG_BIN, "-y", "-i", str(current), "-c", "copy",
            "-movflags", "+faststart", str(out_path)]
    steps.append({"step": "finalize_faststart", "argv": argv, "summary": command_summary(argv)})
    return steps


# ------------------------------------------------------------------ 剪映草稿输入（同一份计划）
def build_draft_input(
    segments: Sequence[dict], durs_ms: Sequence[int], *, subtitles: Sequence[dict] | None = None,
    bgm_path: str | None = None, recipe: dict | None = None,
) -> dict[str, Any]:
    """同一份计划 → 剪映草稿的入参（``draft_builder.build_draft`` 的形参）。

    ``segments[i]`` 与 ``build_ffmpeg_steps`` 的第 i 步**逐项同源**：
    同一个 ``file``、同一个 ``source_in_ms``（→ ``start_ts`` 秒）、同一个 ``duration_ms``。
    这是"二者读取同一 EditPlan"的可比对落点。
    """
    draft_segments = []
    for i, seg in enumerate(segments):
        draft_segments.append({
            "file": seg["file"],
            "duration": int(durs_ms[i]) / 1000.0,
            "start_ts": int(seg["source_in_ms"]) / 1000.0,
            "segment": seg.get("section_id"),
            "audio_mode": seg["audio_mode"],
        })
    draft_subtitles = [
        {"start": int(s["start_ms"]) / 1000.0, "end": int(s["end_ms"]) / 1000.0,
         "text": s.get("text") or ""}
        for s in (subtitles or [])
    ]
    return {"segments": draft_segments, "subtitles": draft_subtitles,
            "bgm_path": bgm_path, "recipe": dict(recipe or {})}


def segments_echo(segments: Sequence[dict], durs_ms: Sequence[int]) -> list[dict]:
    """两条通道各自"读到"的段落（证据里逐项比对用）。"""
    return [{
        "section_id": s.get("section_id"), "asset_id": s.get("asset_id"),
        "file": s.get("file"), "source_in_ms": int(s["source_in_ms"]),
        "duration_ms": int(durs_ms[i]), "timeline_in_ms": None,
    } for i, s in enumerate(segments)]


# ------------------------------------------------------------------ T24 机械必检（接线）
def build_qa_spec(
    doc: dict, resolved: Sequence[dict], layout: dict,
    *, durations_ms: Sequence[int] | None = None,
    safe_area: tuple[float, float, float, float] | None = None,
) -> quality_gate.RenderSpec:
    """构造 T24 机械必检的**期望值**。三处**独立取源**，缺一条判据就会恒成立：

    1. ``output_sections`` = 本次渲染**实际写入**的段落 id（来自 ``resolved``，即渲染
       过程自己的产物），**不是**抄计划里的 ``segments`` —— 抄了就成"拿计划自证计划"，
       "必需段有没有丢"这条判据就永远成立。
    2. ``subtitle_boxes`` = 本次**真实排版**的几何框（来自 ``layout``）。契约 §7 的
       ``subtitles`` 是空数组，拿它判等于没判。
    3. ``duration_ms`` = 本次渲染**打算产出**的时间线长度（卡点后），而实测时长由
       ffprobe 读**文件**得到 —— 意图与实测两侧独立取源。
    """
    spec = quality_gate.spec_from_plan(
        doc,
        output_sections=[str(s["section_id"]) for s in resolved if s.get("section_id")],
        safe_area=(tuple(safe_area) if safe_area is not None
                   else tuple(config.SUBTITLE_SAFE_AREA)),
    )
    boxes = tuple(
        (float(i["x0"]), float(i["y0"]), float(i["x1"]), float(i["y1"]))
        for i in (layout.get("items") or []) if {"x0", "y0", "x1", "y1"} <= set(i)
    )
    spec = replace(spec, subtitle_boxes=boxes)
    if durations_ms is not None:
        planned = int(sum(int(d) for d in durations_ms))
        if planned > 0:
            spec = replace(spec, duration_ms=planned)
    return spec


def run_qa(
    db, *, doc: dict, resolved: Sequence[dict], layout: dict,
    out_path: Path | str, durations_ms: Sequence[int],
) -> dict:
    """T24：把**本次渲染出来的成片**接进机械必检（接线，不是另写一份判据）。

    ⚠️ **质检本身失败也必须如实记**：异常一律落成 ``NOT_EVALUATED`` + 原因，
    绝不静默变成"没有质检" —— 那会被下游读成"没问题"。返回的 dict 直接进
    ``video_outs.quality_report``。
    """
    try:
        spec = build_qa_spec(doc, resolved, layout, durations_ms=durations_ms)
        verdict = quality_gate.gate_file(str(out_path), spec, db=db)
        report = verdict.as_dict()
    except Exception as exc:  # noqa: BLE001 —— 如实记，不吞
        return {
            "status": quality_gate.NOT_EVALUATED, "code": None, "ok": False,
            "publishable": False,
            "blocking_reasons": [f"机械必检未能执行：{type(exc).__name__}: {exc}"],
            "technical": None, "business": None, "review": None,
            "qa_error": f"{type(exc).__name__}: {exc}",
        }
    report["sources"] = {
        "duration_basis": DURATION_BASIS_AFTER_BEAT_SNAP,
        "output_sections": "render_resolved_segments",
        "subtitle_geometry": "render_layout_model",
        "duration_measured_by": "ffprobe",
    }
    return report


def draft_quality_report() -> dict:
    """草稿模式**没有成片文件** ⇒ 机械必检无从谈起，如实记 ``NOT_EVALUATED``。

    不记 ``null`` —— ``null`` 在契约语义里是"这条路**还没跑过**"，
    而这里是"这条路**不走**文件质检"（草稿是工程文件，不是成片）。
    两者不同，混起来会让"没跑过"被读成"跑了没问题"。
    """
    return {
        "status": quality_gate.NOT_EVALUATED, "code": None, "ok": False,
        "publishable": False,
        "blocking_reasons": ["草稿模式未产出成片文件，无文件可机械必检"],
        "technical": None, "business": None, "review": None,
        "not_applicable": "draft_mode_has_no_media_file",
    }


# ------------------------------------------------------------------ 编排
def render(
    db, plan: EditPlan, *, mode: str = "ffmpeg", dry_run: bool = False,
    add_subtitle: bool = True, beat_sync: bool = True,
    out_dir: Path | str | None = None, workdir: Path | str | None = None,
    draft_name: str | None = None, recipe: dict | None = None,
    keep_workdir: bool = False, actor: str | None = None,
) -> dict[str, Any]:
    """渲染一份计划。``mode='ffmpeg'`` 直出 mp4；``mode='draft'`` 生成剪映草稿。

    ⚠️ **``dry_run=True`` 必须无副作用**：不落 ``video_outs``、不建草稿目录、
    不写临时文件 —— 只返回"将会怎么做"（解析结果、时长、字幕几何、命令摘要）。
    这条得靠"跑前跑后对比"来证，不能靠函数自称。

    ⚠️ **T35 ``STALE_INPUT``**：计划批准后上游输入（事实/模板/素材文件/任务书/镜头池）
    任一变 ⇒ ``RenderError("STALE_INPUT")``，**不沿用旧批准**（``err.changes`` 列明变了哪几项）。
    唯一的例外是 ``dry_run=True`` —— 它**只报不拦**：把 ``freshness`` 报告放进返回值。
    没有冻结快照的老计划 ``evaluated=False``（**没判**，不当作"通过"，也不拦）。
    """
    if mode not in ("ffmpeg", "draft"):
        raise RenderError("BAD_MODE", f"未知渲染模式：{mode}",
                          "mode 只能是 ffmpeg 或 draft")
    if plan.status == "NEEDS_INPUT":
        raise RenderError(
            "PLAN_NEEDS_INPUT",
            "该计划缺必需段（NEEDS_INPUT），按契约 §11 **不渲染**",
            "补齐缺失段落、重排计划后再渲染")

    # ---- T35：计划批准后上游输入（事实/模板/素材文件/任务书/镜头池）是否已变 ----
    # 「输入版本/hash 改变返回 STALE_INPUT，**不沿用旧批准**」—— 陈旧就在这里把住。
    # ⚠️ ``dry_run`` **只报不拦**：dry_run 的全部意义是"先看看会怎么做"，
    #    把"输入已变"作为**结论**交回去，比直接拒绝更有用（调用方据此决定要不要重排）。
    #    ``check_plan_freshness`` 是纯读（读库列 + 读盘算 sha256），**不落盘、不改行**
    #    ⇒ 不破坏上面那条"dry_run 零副作用"的硬保证。
    freshness = plan_freshness.check_plan_freshness(db, plan, verify_files=True)
    if freshness["stale"] and not dry_run:
        err = RenderError("STALE_INPUT",
                          plan_freshness.describe_changes(freshness["changes"]),
                          plan_freshness.REMEDY)
        # 把"变了哪几项"结构化带上（API 直接透出给界面，不用去解析那句话）
        err.changes = freshness["changes"]
        raise err

    doc = plan.to_document()
    render_cfg = dict(doc.get("render") or {})
    plan_d = plan_digest(doc)
    p_hash = plan_hash(doc)

    resolved = resolve_segments(db, doc, require_files=not dry_run)
    production_gate = _production_gate(db, plan, doc)
    if not production_gate["ok"] and not dry_run:
        reasons = [failure["message"] for failure in production_gate["failures"]]
        reasons += [f"{row['section_id']}：{failure['message']}"
                    for row in production_gate["segments"] for failure in row["failures"]]
        raise RenderError("PLAN_PRODUCTION_BLOCKED", "；".join(reasons),
                          "确认任务书已批准、模板可用及素材来源、身份和镜头状态后重新排计划")
    base_durs = [int(s["duration_ms"]) for s in resolved]

    bgm_info = resolve_bgm(db, doc)
    snap_records: list[dict] = []
    durs = list(base_durs)
    if beat_sync:
        speech_abs = absolute_speech(resolved, base_durs)
        if bgm_info["ok"] and bgm_info["beats_ms"]:
            durs, snap_records = snap_to_beats(
                resolved, beats_ms=bgm_info["beats_ms"], speech_abs=speech_abs,
                base_durations_ms=base_durs)
        else:
            snap_records = [{
                "skipped": True,
                "reason": f"节拍不可用（{bgm_info.get('reason') or 'BGM 无节拍'}）⇒ 不做卡点",
            }]

    subs = build_subtitles(resolved, durs) if add_subtitle else []
    play_res = (int(render_cfg.get("width") or 1080), int(render_cfg.get("height") or 1920))
    layout = layout_subtitles(subs, safe_area=config.SUBTITLE_SAFE_AREA, play_res=play_res)

    resolved_doc = {
        "plan_hash": p_hash, "plan_digest": plan_d,
        "segments": segments_echo(resolved, durs),
        "durations_ms": durs, "base_durations_ms": base_durs,
        "beat_sync": beat_sync, "snap_records": snap_records,
        "bgm": {"asset_id": bgm_info["asset_id"], "path": bgm_info["path"],
                "ok": bgm_info["ok"], "reason": bgm_info["reason"],
                "bpm": bgm_info["bpm"], "n_beats": len(bgm_info["beats_ms"]),
                "beats_ms": list(bgm_info["beats_ms"])[:128],
                "beats_used_ms": list(bgm_info["beats_ms"])[:128],
                "ducking": bgm_info["ducking"]},
        "subtitles": layout,
        "render": render_cfg,
        "total_duration_ms": sum(durs),
    }

    draft_input = build_draft_input(resolved, durs, subtitles=subs,
                                    bgm_path=bgm_info["path"], recipe=recipe)
    resolved_doc["draft_segments"] = draft_input["segments"]

    if dry_run:
        if mode == "ffmpeg":
            tmp_wd = Path(workdir) if workdir else (config.DATA_DIR / DEFAULT_OUT_DIRNAME / "_dryrun")
            steps = build_ffmpeg_steps(
                resolved, durs, workdir=tmp_wd, out_path=tmp_wd / "dryrun.mp4",
                render=render_cfg,
                subtitles_ass=(str(tmp_wd / "subs.ass") if subs else None),
                bgm_path=bgm_info["path"], ducking=bgm_info["ducking"])
            # 上面 build_ffmpeg_steps 是**纯构造**，不落盘；这里只在"我们自己造的
            # 临时目录"上做一次兜底清理（调用方指定了 workdir 就绝不删它）。
            if workdir is None and not keep_workdir:
                _cleanup_dir(tmp_wd)
            # 把 **参数数组** 一并回出去：这才是"将会怎么做"的完整答案，
            # 也是"两条通道读同一份计划"可逐项比对的落点（草稿段落 vs 归一命令的 -i/-ss/-t）。
            resolved_doc["ffmpeg_steps"] = [
                {"step": s["step"], "argv": list(s["argv"]), "summary": s["summary"]}
                for s in steps]
        return {"ok": True, "dry_run": True, "mode": mode, "video_out_id": None,
                "plan_id": plan.id, "freshness": freshness, "production_gate": production_gate,
                "resolved": resolved_doc}

    out_dir = Path(out_dir) if out_dir else (config.DATA_DIR / DEFAULT_OUT_DIRNAME)
    out_dir.mkdir(parents=True, exist_ok=True)

    if mode == "draft":
        result = draft_builder.build_draft(
            draft_input["segments"], draft_name or f"plan-{plan.id}",
            subtitles=draft_input["subtitles"] or None,
            recipe=draft_input["recipe"] or None,
            bgm_path=draft_input["bgm_path"])
        vo = None
        if result.get("ok"):
            vo = VideoOut(
                template_id=None, asset_ids=[s["asset_id"] for s in resolved if s["asset_id"]],
                draft_path=result.get("draft_dir"), file_path=None, status="待微调",
                segments=[{"section_id": s.get("section_id"), "asset_id": s.get("asset_id"),
                           "file": s.get("file"), "duration": durs[i] / 1000.0}
                          for i, s in enumerate(resolved)],
                subtitles=[{"start": s["start_ms"] / 1000.0, "end": s["end_ms"] / 1000.0,
                            "text": s["text"]} for s in subs],
                plan_id=plan.id,
                # T24：草稿没有成片文件 ⇒ 如实记 NOT_EVALUATED（不记 null）
                quality_report=draft_quality_report())
            db.add(vo)
            db.commit()
            db.refresh(vo)
        return {"ok": bool(result.get("ok")), "dry_run": False, "mode": "draft",
                "video_out_id": vo.id if vo else None, "plan_id": plan.id,
                "draft": result, "freshness": freshness, "resolved": resolved_doc}

    # ---- mode == ffmpeg ----
    out_id = uuid.uuid4().hex[:10]
    if workdir is not None:
        work_wd = Path(workdir)
    else:
        work_wd = out_dir / out_id
    work_wd.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{out_id}.mp4"

    ass_path = None
    if subs:
        ass_path = str(work_wd / "subtitles.ass")
        subtitle.to_ass([{"start": s["start_ms"] / 1000.0, "end": s["end_ms"] / 1000.0,
                          "text": s["text"]} for s in subs],
                        ass_path, safe_area=config.SUBTITLE_SAFE_AREA, play_res=play_res)

    steps = build_ffmpeg_steps(
        resolved, durs, workdir=work_wd, out_path=out_path, render=render_cfg,
        subtitles_ass=ass_path, bgm_path=bgm_info["path"], ducking=bgm_info["ducking"])

    ran: list[dict] = []
    try:
        for st in steps:
            # 步骤自带的数据文件（如 concat 列表）在**跑这一步之前**落盘。
            for fpath, ftext in (st.get("files") or {}).items():
                Path(fpath).parent.mkdir(parents=True, exist_ok=True)
                Path(fpath).write_text(ftext, encoding="utf-8")
            r = subprocess.run(st["argv"], capture_output=True, timeout=900,
                               encoding="utf-8", errors="ignore")
            ran.append({"step": st["step"], "returncode": r.returncode})
            if r.returncode != 0:
                raise RenderError("FFMPEG_FAILED",
                                  f"步骤 {st['step']} 失败：{(r.stderr or '')[-300:]}",
                                  "检查素材文件与 ffmpeg 可用性")
        if not out_path.exists():
            raise RenderError("OUTPUT_MISSING", f"渲染结束但未见输出：{out_path}")
    finally:
        if not keep_workdir:
            _cleanup_dir(work_wd)

    render_command = {
        "plan_hash": p_hash,
        "mode": "ffmpeg",
        "steps": [{"step": s["step"], "summary": s["summary"]} for s in steps],
        "returncodes": ran,
        "ffmpeg": str(config.FFMPEG_BIN),
    }

    # ---- T24：渲染后**机械必检**，结论落 video_outs.quality_report ----
    qa = run_qa(db, doc=doc, resolved=resolved, layout=layout,
                out_path=out_path, durations_ms=durs)

    vo = VideoOut(
        template_id=None,
        asset_ids=[s["asset_id"] for s in resolved if s["asset_id"]],
        file_path=str(out_path), status="待微调",
        segments=[{"section_id": s.get("section_id"), "asset_id": s.get("asset_id"),
                   "file": s.get("file"), "duration": durs[i] / 1000.0}
                  for i, s in enumerate(resolved)],
        subtitles=[{"start": s["start_ms"] / 1000.0, "end": s["end_ms"] / 1000.0,
                    "text": s["text"]} for s in subs],
        plan_id=plan.id,
        render_command=render_command,
        quality_report=qa,
    )
    db.add(vo)
    db.commit()
    db.refresh(vo)

    return {"ok": True, "dry_run": False, "mode": "ffmpeg",
            "video_out_id": vo.id, "plan_id": plan.id, "path": str(out_path),
            "duration": round(sum(durs) / 1000.0, 3),
            "render_command": render_command, "qa": qa, "freshness": freshness,
            "resolved": resolved_doc}


__all__ = [
    "BGM_DUCK_VOLUME_DB",
    "BGM_VOLUME_DB",
    "DEFAULT_BEAT_TOLERANCE_MS",
    "DURATION_BASIS_AFTER_BEAT_SNAP",
    "MIN_SEGMENT_MS",
    "RenderError",
    "absolute_speech",
    "build_draft_input",
    "build_ffmpeg_steps",
    "build_qa_spec",
    "build_subtitles",
    "command_summary",
    "draft_quality_report",
    "layout_subtitles",
    "plan_digest",
    "plan_hash",
    "render",
    "resolve_bgm",
    "resolve_segments",
    "run_qa",
    "segments_echo",
    "snap_to_beats",
]
