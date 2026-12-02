"""成片草稿生成引擎（基于 pyJianYingDraft 库）。

生成「轨道对齐的完整剪映草稿」，达到成品 90%：
- 视频轨：段落素材 + 段间转场 + 素材入场动画 + 首尾淡入淡出
- 滤镜轨：全局调色（可选，模板声明）
- 字幕轨：自动转写 + 白字黑边样式 + 入场动画（钩子段用强调动画）
- 音频轨：BGM（data/bgm/ 按情绪词匹配，音量压低不盖人声）
- 特效轨：转化段强调特效（可选）

人工只在剪映里微调，不自动导出。风格参数全部由模板 params.form 声明，
后续由 AI 从爆款拆解统计产出（PRD：模板参数=统计共性，非主观经验）。
"""
import json
import os
import uuid
from datetime import datetime
from pathlib import Path

from .. import config
from .jianying_draft import (
    ScriptFile, DraftFolder, VideoSegment, TextSegment, AudioSegment,
    VideoMaterial, AudioMaterial, TrackType, Timerange, TextStyle, TextBorder,
    TransitionType, FilterType, IntroType, TextIntro,
    VideoSceneEffectType, VideoCharacterEffectType, SEC,
)

# 默认剪辑配方（男士配饰口播：克制、有节奏、突出产品）
DEFAULT_RECIPE = {
    "transition": "叠化",          # 段间转场
    "video_intro": "动感放大",      # 素材入场动画（产品展示有节奏感）
    "subtitle_intro": "向上滑动",   # 字幕入场动画（轻量）
    "hook_subtitle_intro": "冲屏位移",  # 钩子段字幕强调动画
    "fade": True,                  # 首段淡入 + 末段淡出
    "filter": "",                  # 全局滤镜（无则不加，等 AI 统计）
    "video_effect": "",            # 转化段强调特效（无则不加）
    "bgm_volume": 0.3,             # BGM 音量
}


def _draft_root() -> Path | None:
    """草稿根目录。**显式配置优先**，否则探测本机剪映默认位置。

    ⚠️ 为什么要有配置覆盖（``DCC_JIANYING_DRAFT_ROOT``）：
    - 本机实测**两个默认探测根都不存在**（未装剪映）⇒ 没有覆盖就永远写不出草稿；
    - 测试/演练必须把草稿写到**临时目录**，否则会污染真实剪映工程
      （那是"对生产环境的外部副作用"，不是测试该有的行为）。

    配置了但目录不存在 ⇒ **主动创建**（剪映自己也会建该根）。创建失败才返回 ``None``，
    由 ``build_draft`` 如实回一条 ``ok=False``，而不是静默换个位置写。
    """
    override = (getattr(config, "JIANYING_DRAFT_ROOT", "") or "").strip()
    if override:
        p = Path(override)
        if not p.exists():
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError:
                return None
        return p
    cands = [
        Path.home() / "AppData/Local/JianyingPro/User Data/Projects/com.lveditor.draft",
        Path.home() / "AppData/Local/JianyingPro/Projects/com.lveditor.draft",
    ]
    for c in cands:
        if c.exists():
            return c
    return None


def _resolve(enum_cls, name: str, default=None):
    """按名称解析枚举（忽略大小写/空格/下划线），找不到返回 default。"""
    if not name:
        return default
    try:
        return enum_cls.from_name(name)
    except Exception:
        return default


def _meta_name(enum_member) -> str:
    """取枚举成员的显示名（转场/滤镜用 name，动画用 title）。"""
    if enum_member is None:
        return ""
    meta = enum_member.value
    return getattr(meta, "name", None) or getattr(meta, "title", None) or enum_member.name


def _sync_root_meta(root: Path, draft_id: str, draft_dir: Path, draft_name: str) -> None:
    """同步根索引 root_meta_info.json 的显示名。

    ⚠️ 剪映运行中会扫描新草稿并重写索引（draft_name 改回文件夹名）。
    因此生成草稿前需退出剪映，生成后再打开，显示名才正确。
    """
    idx_path = root / "root_meta_info.json"
    if not idx_path.exists():
        return
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8"))
    except Exception:
        return
    store = data.get("all_draft_store", [])
    fold = str(draft_dir)
    for item in store:
        if item.get("draft_fold_path") == fold or item.get("draft_id") == draft_id:
            item["draft_name"] = draft_name
            break
    else:
        store.append({
            "draft_id": draft_id,
            "draft_name": draft_name,
            "draft_fold_path": fold,
            "draft_json_file": str(draft_dir / "draft_content.json"),
            "draft_root_path": str(root),
        })
    data["all_draft_store"] = store
    data["root_path"] = str(root)
    idx_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def build_draft(segments: list[dict], draft_name: str,
                subtitles: list[dict] | None = None,
                recipe: dict | None = None,
                bgm_path: str | None = None) -> dict:
    """成片段落 → 轨道对齐的完整剪映草稿（成品 90%）。

    Args:
        segments: [{file, duration(秒), segment?, content?}]
        draft_name: 草稿显示名（写入 root_meta_info.json，剪映列表显示）
        subtitles: [{start(秒), end(秒), text}]（全局时间轴）
        recipe: 剪辑配方 dict，键见 DEFAULT_RECIPE（模板 params.form）
        bgm_path: BGM 音频文件路径（已按模板情绪词匹配好，可选）

    Returns:
        {ok, draft_dir, draft_id, error?}
    """
    root = _draft_root()
    if root is None:
        return {"ok": False, "error": "剪映未安装或草稿目录不存在"}

    rp = dict(DEFAULT_RECIPE)
    if recipe:
        rp.update({k: v for k, v in recipe.items() if v not in (None, "")})

    folder_name = datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:8]

    try:
        folder = DraftFolder(str(root))
        script = folder.create_draft(folder_name, 1080, 1920, 30,
                                     maintrack_adsorb=True)

        # ---- 解析风格 ----
        transition = _resolve(TransitionType, rp["transition"])
        filt = _resolve(FilterType, rp["filter"])
        video_intro = _resolve(IntroType, rp["video_intro"])
        subtitle_intro = _resolve(TextIntro, rp["subtitle_intro"])
        hook_intro = _resolve(TextIntro, rp["hook_subtitle_intro"]) or subtitle_intro
        video_effect = _resolve(VideoSceneEffectType, rp["video_effect"]) or \
                       _resolve(VideoCharacterEffectType, rp["video_effect"])

        # ---- 1) 视频轨：段落 + 转场 + 入场动画 + 淡入淡出 ----
        script.add_track(TrackType.video)
        cursor = 0
        n_seg = len(segments)
        for i, seg in enumerate(segments):
            file = seg.get("file")
            if not file or not os.path.exists(file):
                continue
            dur_us = int(round(float(seg["duration"]) * SEC))
            material = VideoMaterial(file)
            script.add_material(material)
            volume = 0.0 if seg.get("audio_mode") == "mute" else 1.0
            # 精华段裁剪（R4-1）：跳过开头黑屏/静音段，与 mp4 预览一致
            start_ts = float(seg.get("start_ts", 0) or 0)
            if start_ts > 0:
                start_us = int(round(start_ts * SEC))
                src_dur = min(dur_us, max(0, material.duration - start_us))
                vseg = (VideoSegment(material, Timerange(cursor, dur_us),
                                     source_timerange=Timerange(start_us, src_dur), volume=volume)
                        if src_dur > 0 else VideoSegment(material, Timerange(cursor, dur_us), volume=volume))
            else:
                vseg = VideoSegment(material, Timerange(cursor, dur_us), volume=volume)
            # 段间转场（除最后一段）
            if i < n_seg - 1 and transition is not None:
                vseg.add_transition(transition)
            # 素材入场动画（每段，制造节奏感）
            if video_intro is not None:
                vseg.add_animation(video_intro)
            # 首段淡入 + 末段淡出
            if rp.get("fade"):
                if i == 0:
                    vseg.add_fade("0.4s", "0s")
                elif i == n_seg - 1:
                    vseg.add_fade("0s", "0.4s")
            script.add_segment(vseg)
            cursor += dur_us
        total_dur = cursor
        hook_end = _micros_of(segments[0].get("duration", 3)) if segments else 3 * SEC

        # ---- 2) 全局滤镜（调色，可选） ----
        if filt is not None:
            script.add_track(TrackType.filter)
            script.add_filter(filt, Timerange(0, total_dur), intensity=80.0)

        # ---- 3) 字幕轨：白字黑边 + 入场动画（钩子段强调） ----
        if subtitles:
            script.add_track(TrackType.text)
            style = TextStyle(size=8.0, bold=True, color=(1.0, 1.0, 1.0),
                              alpha=1.0, align=2, auto_wrapping=True)
            border = TextBorder(color=(0.0, 0.0, 0.0))
            for sub in subtitles:
                text = (sub.get("text") or "").strip()
                if not text:
                    continue
                start_us = int(round(float(sub["start"]) * SEC))
                end_us = int(round(float(sub["end"]) * SEC))
                dur_us = max(end_us - start_us, int(0.5 * SEC))
                tseg = TextSegment(text, Timerange(start_us, dur_us),
                                   style=style, border=border)
                # 钩子段字幕用强调动画，其余用轻量入场
                anim = hook_intro if start_us < hook_end else subtitle_intro
                if anim is not None:
                    tseg.add_animation(anim)
                script.add_segment(tseg)

        # ---- 4) BGM 轨（音量压低，不盖人声） ----
        if bgm_path and os.path.exists(bgm_path):
            script.add_track(TrackType.audio)
            amat = AudioMaterial(bgm_path)
            script.add_material(amat)
            bgm_dur = min(total_dur, amat.duration)
            aseg = AudioSegment(amat, Timerange(0, bgm_dur),
                                volume=float(rp.get("bgm_volume", 0.3)))
            script.add_segment(aseg)

        # ---- 5) 转化段强调特效（可选） ----
        if video_effect is not None and n_seg >= 1:
            # 特效加在最后一段（转化段）的起始位置，时长 1.5s
            last_start = cursor - int(round(float(segments[-1]["duration"]) * SEC))
            script.add_track(TrackType.effect)
            script.add_effect(video_effect,
                              Timerange(last_start, int(1.5 * SEC)))

        # ---- 6) 保存（draft_content.json + draft_info.json 双文件） ----
        script.save()

        draft_dir = root / folder_name
        draft_uuid = str(uuid.uuid4()).upper()

        # 修正 meta：draft_id 重新生成 + draft_name 填显示名
        meta_path = draft_dir / "draft_meta_info.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["draft_id"] = draft_uuid
            meta["draft_name"] = draft_name
            meta["draft_fold_path"] = str(draft_dir)
            meta["draft_root_path"] = str(root)
            meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

        _sync_root_meta(root, draft_uuid, draft_dir, draft_name)

        return {"ok": True, "draft_dir": str(draft_dir),
                "draft_id": draft_uuid,
                "segments": n_seg, "subtitles": len(subtitles or []),
                "transition": _meta_name(transition),
                "filter": _meta_name(filt),
                "video_intro": _meta_name(video_intro),
                "video_effect": _meta_name(video_effect),
                "bgm": bool(bgm_path),
                "duration": round(total_dur / SEC, 2)}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


def _micros_of(sec) -> int:
    return int(round(float(sec) * SEC))
