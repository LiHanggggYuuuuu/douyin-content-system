"""成片引擎（环节③智能成片 MVP）：模板 structure + 就绪素材 → FFmpeg 合成 mp4。

流程：时间轴分配 → 素材选材（标签/语义匹配，人货同框优先）→ 统一转码 → 拼接
      → 口播字幕烧录 → 输出 mp4 + video_outs 落库。
务实降级：硬切转场（无特效），口播素材有语音段才烧字幕；失败不中断返回错误原因。
"""
import logging
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from .. import config
from ..models import Asset, Template, VideoOut
from . import beat, bgm, subtitle

logger = logging.getLogger(__name__)

_OUT_DIR = config.DATA_DIR / "outs"
_OUT_DIR.mkdir(parents=True, exist_ok=True)

# 段类型 → 素材偏好（标签，越靠前越优先）
_SEGMENT_PREF = {
    "钩子": ["人货同框", "上身上手效果", "口播讲解", "人物主导"],
    "产品展示": ["细节特写(针脚logo表盘)", "材质对比", "开箱", "产品主导"],
    "铺垫": ["通勤场景演绎", "搭配展示", "中景"],
    "价格": ["价格价值展示", "口播讲解"],
    "转化": ["价格价值展示", "口播讲解", "人货同框"],
}


def _parse_segment_range(start_str: str) -> float:
    """解析 '0-3s' → 3.0；'3-8s' → 5.0；解析失败给 3s 默认。"""
    m = re.search(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)", str(start_str or ""))
    if m:
        return max(0.5, float(m.group(2)) - float(m.group(1)))
    return 3.0


def allocate_timeline(structure: list[dict], target_duration: float) -> list[dict]:
    """按段落原始时长占比分配到 target_duration。"""
    if not structure:
        return [{"segment": "主体", "duration": max(5, target_duration), "content": ""}]
    raw = [_parse_segment_range(s.get("start", "")) for s in structure]
    total_raw = sum(raw) or 1
    timeline = []
    for s, r in zip(structure, raw):
        d = max(1.5, round(target_duration * r / total_raw, 2))
        timeline.append({"segment": s.get("segment", "主体"),
                         "content": s.get("content", ""), "duration": d})
    return timeline


def select_material(segment: str, ready_assets: list[Asset], limit: int = 3,
                    bonus_tags: list[str] | None = None) -> list[Asset]:
    """按段类型偏好 + 知识偏好标签 + E 层质量加权选材（就绪素材内）。

    bonus_tags: 来自素材偏好知识（knowledges）的 good 标签 → 命中 +2 分。
    E 层质量（PRD C2 ① 综合分含 0.5×质量）：S/A/B/C → +3/+2/+1/0。
    探索/利用：10% 概率返回次优候选（避免内容同质化，PRD 原则）。
    """
    import random
    prefs = _SEGMENT_PREF.get(segment, [])
    bonus_tags = bonus_tags or []
    quality_score = {"S级": 3, "A级": 2, "B级": 1, "C级": 0}
    # S1：先剔除 E 层「不可用」素材，保证兜底也不会把废素材选回来
    pool = [a for a in ready_assets
            if "不可用" not in (a.tags or {}).get("E", [])]
    scored = []
    for a in pool:
        tags = a.tags or {}
        all_tags = tags.get("C", []) + tags.get("D", [])
        score = sum(1 for p in prefs if p in all_tags)
        # 人货同框 / 口播讲解素材剪辑优先级最高（PRD）
        if "人货同框" in all_tags:
            score += 3
        if "口播讲解" in all_tags:
            score += 1
        # 知识偏好加权（数据回流的经验）
        score += 2 * sum(1 for b in bonus_tags if b in all_tags)
        # E 层质量加权（PRD C2 ①：质量分级 S>A>B>C，人货同框之外的次高权重）
        e_tags = tags.get("E", [])
        for t, w in quality_score.items():
            if t in e_tags:
                score += w
                break
        scored.append((score, a))
    scored.sort(key=lambda x: -x[0])
    ranked = [a for _, a in scored[:limit]]
    if not ranked:
        return pool[:limit]  # 可用池可能为空 → 返回空（compose 会报缺段）
    # 探索/利用：10% 概率从非最优可用素材里随机抽一个（探索，避免内容同质化）
    if random.random() < 0.1 and len(pool) > 1:
        explore_pool = [a for a in pool if a not in ranked]
        if explore_pool:
            ranked = [random.choice(explore_pool)]
    return ranked


def _knowledge_bonus_tags(db) -> list[str]:
    """素材偏好知识（定型）的 good 标签 → 选材加权。"""
    if db is None:
        return []
    from ..models import Knowledge
    try:
        ks = db.query(Knowledge).filter(
            Knowledge.kind == "素材偏好",
            Knowledge.status.in_(["实验", "定型"]),
        ).all()
    except Exception:
        return []
    tags = []
    for k in ks:
        good = (k.scope or {}).get("good")
        if isinstance(good, str):
            tags.append(good)
        elif isinstance(good, list):
            tags.extend(good)
    return tags


def _snap_timeline_to_beat(timeline: list[dict], bpm: float) -> list[dict]:
    """把各段时长量化到节拍周期倍数（卡点对齐，BGM 有节拍时生效）。"""
    if not bpm or bpm <= 0 or len(timeline) < 2:
        return timeline
    beat_sec = 60.0 / bpm
    out = []
    for t in timeline:
        n = max(1, round(t["duration"] / beat_sec))
        out.append({**t, "duration": round(n * beat_sec, 2)})
    return out


def _pick_beat_source(ready_assets: list[Asset]) -> float:
    """尝试从就绪素材提取 BPM（首个有音频素材）；失败返回 0（不卡点）。"""
    for a in ready_assets:
        if a.has_audio and a.file_path:
            r = beat.analyze_beat(a.file_path)
            if r.get("ok") and r.get("bpm", 0) > 0:
                return r["bpm"]
    return 0.0


def _detect_lead_start(file_path: str, has_audio: bool, duration: float) -> float:
    """检测素材开头低质量段（黑屏/静音），返回精华起点（秒）。默认 0，上限 30% 时长。"""
    lead = 0.0
    cap = max(0.0, duration * 0.3)
    # 黑屏检测
    try:
        r = subprocess.run(
            [config.FFMPEG_BIN, "-i", file_path, "-vf", "blackdetect=d=0.1:pic_th=0.98",
             "-an", "-f", "null", "-"],
            capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="ignore",
        )
        m = re.search(r"black_start:\s*0\D*?black_end:\s*([\d.]+)", r.stderr)
        if m:
            lead = max(lead, float(m.group(1)))
    except Exception:
        pass
    # 静音检测（有音频素材）
    if has_audio:
        try:
            r = subprocess.run(
                [config.FFMPEG_BIN, "-i", file_path, "-af",
                 "silencedetect=noise=-40dB:d=0.3", "-f", "null", "-"],
                capture_output=True, text=True, timeout=30,
                encoding="utf-8", errors="ignore",
            )
            m = re.search(r"silence_start:\s*0\D*?silence_end:\s*([\d.]+)", r.stderr)
            if m:
                lead = max(lead, float(m.group(1)))
        except Exception:
            pass
    return round(min(lead, cap), 2)


def _ensure_faststart(path: Path) -> Path:
    """确保最终产物是 faststart（契约 §10 C-02：``moov`` 在 ``mdat`` 之前）。

    实现方式是**重封装**（``-c copy``），不重编码：只挪原子顺序。
    已经是 faststart 就原样返回，不做无谓的一遍全文件读写。

    ⚠️ 这是门控上线后立刻抓到的第一处不符：此前转码/烧字幕/混 BGM 三路
    写出都没带 ``-movflags +faststart``，按 T24 的"正常文件"标准全部不合规。
    """
    from . import quality_gate as _qg

    if _qg.faststart_ready(str(path)) is True:
        return path
    out = path.with_name(f"{path.stem}_fs{path.suffix}")
    cmd = [config.FFMPEG_BIN, "-y", "-i", str(path), "-c", "copy",
           "-movflags", "+faststart", str(out)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=600,
                           encoding="utf-8", errors="ignore")
    except Exception as exc:  # noqa: BLE001 - 重封装失败不该把成片搞挂
        logger.warning("faststart 重封装异常 | %s", exc)
        return path
    if r.returncode != 0 or not out.exists():
        logger.warning("faststart 重封装失败，保留原产物 | %s",
                       (r.stderr or "")[-200:])
        return path
    # 只在重封装**成功**时替换；旧文件保留同名不同名，便于排查
    return out


def _run_quality_gate(path: Path) -> dict | None:
    """渲染后自检（主 PRD §10 C-03 自动必检）。

    ⚠️ **质检本身失败不许把 compose 搞挂**（成片已经产出了，扔掉它更糟）；
    但也不许**静默**：质检没跑成时返回一份 ``status=NOT_EVALUATED`` 的报告，
    把"没判过"写进证据 —— 否则会变成"没跑质检"看起来像"质检通过".
    """
    from . import quality_gate as _qg

    try:
        verdict = _qg.gate_file(path, _qg.RenderSpec())
        return verdict.as_dict()
    except Exception as exc:  # noqa: BLE001
        logger.warning("成片自检未完成 | %s", exc)
        return {
            "status": _qg.NOT_EVALUATED,
            "code": None,
            "ok": False,
            "publishable": False,
            "blocking_reasons": [f"质检未完成：{type(exc).__name__}: {exc}"],
            "technical": None,
            "business": None,
            "review": None,
        }


def compose(template: Template, ready_assets: list[Asset], db=None,
            add_subtitle: bool = True, beat_sync: bool = True) -> dict:
    """执行成片。返回 {ok, video_out_id?, path?, segments:[...], error?}"""
    workdir: Path | None = None
    try:
        bonus_tags = _knowledge_bonus_tags(db)
        timeline = allocate_timeline(template.structure or [], template.target_duration or 15)
        if beat_sync:
            bpm = _pick_beat_source(ready_assets)
            if bpm:
                timeline = _snap_timeline_to_beat(timeline, bpm)
        segments = []
        chosen: list[Asset] = []
        # 成片报告（PRD C3）：缺段 / 降级原因 / 补拍建议
        missing_segments: list[dict] = []
        degraded: list[dict] = []
        suggestions: list[str] = []
        for tl in timeline:
            picks = select_material(tl["segment"], ready_assets, limit=2, bonus_tags=bonus_tags)
            if not picks:
                missing_segments.append({
                    "segment": tl["segment"], "duration": tl["duration"],
                    "reason": "就绪素材池无该段类型匹配素材（按 C/D 层标签）",
                })
                suggestions.append(f"建议补拍「{tl['segment']}」段素材（缺该段，成片跳过了它）")
                continue
            a = picks[0]
            seg_dur = min(tl["duration"], a.duration - 0.5) if a.duration > 0.5 else tl["duration"]
            if seg_dur < tl["duration"] - 0.01:
                degraded.append({
                    "segment": tl["segment"],
                    "reason": f"素材可用时长不足：压缩至 {round(seg_dur, 1)}s（模板要求 {tl['duration']}s）",
                })
                suggestions.append(f"「{tl['segment']}」段素材时长不足，补拍更长素材可避免压缩")
            start_ts = _detect_lead_start(a.file_path, bool(a.has_audio), a.duration or 0)
            segments.append({"segment": tl["segment"], "asset_id": a.id,
                             "file": a.file_path, "duration": round(seg_dur, 2),
                             "has_audio": bool(a.has_audio), "start_ts": start_ts,
                             "content": tl["content"]})
            chosen.append(a)

        if not segments:
            return {"ok": False, "error": "无可用素材（需就绪素材）"}

        degrade_report = {
            "total_segments": len(timeline),
            "used_segments": len(segments),
            "missing_segments": missing_segments,
            "degraded": degraded,
            "suggestions": suggestions[:5],
        }

        logger.info("compose 开始 | 模板#%s 段落=%d 字幕=%s 卡点=%s",
                    template.id, len(segments), add_subtitle, beat_sync)

        out_id = uuid.uuid4().hex[:10]
        workdir = _OUT_DIR / out_id
        workdir.mkdir(parents=True, exist_ok=True)

        # 1) 各段统一转码到 1080x1920/30fps（硬切兼容），保留音频（无音频段补静音音轨，
        #    确保所有段都有 aac 音轨，concat -c copy 才不会丢时间戳/音频）
        concat_list = workdir / "concat.txt"
        with concat_list.open("w", encoding="utf-8") as f:
            for i, seg in enumerate(segments):
                norm = workdir / f"seg_{i}.mp4"
                has_audio = seg.get("has_audio", False)
                start_ts = seg.get("start_ts", 0) or 0
                cmd = [config.FFMPEG_BIN, "-y"]
                if start_ts > 0:
                    cmd += ["-ss", str(start_ts)]  # 跳过开头低质量段（黑屏/静音）
                cmd += ["-i", seg["file"]]
                if not has_audio:
                    cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
                cmd += [
                    "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,"
                           "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black",
                    "-r", "30", "-t", str(seg["duration"]),
                    "-map", "0:v:0",
                    "-map", "1:a:0" if not has_audio else "0:a:0",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                    "-shortest",
                    str(norm),
                ]
                r = subprocess.run(cmd, capture_output=True, timeout=600,
                                   encoding="utf-8", errors="ignore")
                if r.returncode != 0:
                    logger.error("转码失败 seg%d | %s", i, r.stderr[-200:] if r.stderr else "")
                    raise RuntimeError(f"转码失败 seg{i}: {r.stderr[-200:] if r.stderr else ''}")
                f.write(f"file '{norm.as_posix()}'\n")

        # 2) 拼接（硬切）
        joined = workdir / "joined.mp4"
        r = subprocess.run([
            config.FFMPEG_BIN, "-y", "-f", "concat", "-safe", "0",
            "-i", str(concat_list), "-c", "copy", str(joined),
        ], capture_output=True, timeout=600, encoding="utf-8", errors="ignore")
        if r.returncode != 0:
            raise RuntimeError(f"拼接失败: {(r.stderr or '')[-200:]}")

        # 3) 全段字幕烧录：逐段转写，每段字幕时间戳累加该段在时间轴的起始偏移
        all_subs: list[dict] = []
        if add_subtitle:
            cursor = 0.0
            for i, seg in enumerate(segments):
                asset = next((a for a in ready_assets if a.id == seg["asset_id"]), None)
                if asset and asset.has_audio:
                    subs = subtitle.transcribe(str(workdir / f"seg_{i}.mp4"))
                    for s in subs:
                        all_subs.append({"start": round(s["start"] + cursor, 2),
                                         "end": round(s["end"] + cursor, 2),
                                         "text": s["text"]})
                cursor += seg["duration"]

        final_path = _OUT_DIR / f"{out_id}.mp4"
        if all_subs:
            ass_path = workdir / "all_subtitles.ass"
            subtitle.to_ass(all_subs, ass_path)
            r = subprocess.run([
                config.FFMPEG_BIN, "-y", "-i", str(joined),
                "-vf", f"ass={ass_path}", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "23", "-c:a", "aac", str(final_path),
            ], capture_output=True, timeout=600, encoding="utf-8", errors="ignore")
        else:
            r = subprocess.run([
                config.FFMPEG_BIN, "-y", "-i", str(joined),
                "-c", "copy", str(final_path),
            ], capture_output=True, timeout=600, encoding="utf-8", errors="ignore")
        if r.returncode != 0:
            raise RuntimeError(f"输出失败: {(r.stderr or '')[-200:]}")

        # 4) BGM 混音（模板 form.bgm 匹配 BGM 库；BGM 音量 -20dB 不压人声）
        bgm_mood = ((template.params or {}).get("form") or {}).get("bgm", "")
        if bgm_mood:
            bgm_file = bgm.match_bgm(bgm_mood)
            if bgm_file:
                bgm_out = _OUT_DIR / f"{out_id}_bgm.mp4"
                if bgm.mix_bgm(str(final_path), bgm_file, str(bgm_out)):
                    final_path = bgm_out

        # ---- 契约 §10 C-02：最终导出的默认参数含 **faststart**。
        #      下面每一路写出（转码 / 字幕烧录 / BGM 混音）都没带 +faststart，
        #      所以在这里**统一收口一次**；已经是 faststart 就跳过，不做无谓重封装。
        final_path = _ensure_faststart(final_path)

        # ---- P6 质量门控（主 PRD §10 C-03 自动必检）：渲染完立刻自检并落盘。
        #      ⚠️ 自检**不改 status** —— 原文「异常导致 QUALITY_FAILED，
        #      **不自动标记可发布**」。这份报告是给人工复核与发布门控看的证据。
        quality_report = _run_quality_gate(final_path)

        vo = VideoOut(
            template_id=template.id,
            asset_ids=[s["asset_id"] for s in segments],
            file_path=str(final_path), status="待微调",
            segments=[{k: s[k] for k in ("segment", "asset_id", "file", "duration", "content", "start_ts")}
                      for s in segments],
            subtitles=all_subs,  # 转写字幕（全局时间轴），供剪映草稿生成字幕轨
            degrade_report=degrade_report,  # PRD C3 成片报告：缺段/降级/补拍建议
            quality_report=quality_report,  # P6：机械必检报告（不自动改 status）
        )
        if db is not None:
            db.add(vo)
            db.commit()
            db.refresh(vo)

        # 清理中转码临时目录（中间 seg_*.mp4 无保留价值，最终成片在 outs/{out_id}.mp4）
        if workdir is not None and workdir.exists():
            shutil.rmtree(workdir, ignore_errors=True)

        return {"ok": True, "video_out_id": vo.id if db is not None else None,
                "path": str(final_path), "duration": round(sum(s["duration"] for s in segments), 1),
                "segments": segments, "degrade_report": degrade_report}
    except Exception as e:
        logger.exception("compose 失败 | %s", str(e)[:200])
        if workdir is not None and workdir.exists():
            shutil.rmtree(workdir, ignore_errors=True)
        return {"ok": False, "error": str(e)[:300]}


def list_outs(db) -> list[dict]:
    return [{
        "id": v.id, "template_id": v.template_id, "asset_ids": v.asset_ids,
        "file_path": v.file_path, "status": v.status, "metrics": v.metrics,
        "degrade_report": v.degrade_report,
        "segments": v.segments,  # nit4：返回段落供前端展示真实段名
        # P6：两份质量报告**分开返回**（机械必检 / 人工复核），
        # 因为它们说的不是一件事（原文：机械通过独立于人工内容审核）
        "quality_report": v.quality_report,
        "review_report": v.review_report,
        "created_at": str(v.created_at)[:19] if v.created_at else None,
    } for v in db.query(VideoOut).order_by(VideoOut.created_at.desc()).all()]
