"""字幕服务：faster-whisper 转写（GPU 加速）+ ASS 字幕文件生成。

PRD：口播素材转写 → 字幕烧录到成片。失败时返回空段（成片不阻塞）。
"""
import threading
from pathlib import Path

from .. import config

_WHISPER_MODEL = "small"  # 中文口播 small 足够（速度/准确率平衡）

_model = None
_model_lock = threading.Lock()


def _get_model():
    """模块级单例：WhisperModel 只加载一次（含 CUDA→CPU 降级），避免每次转写重复初始化。"""
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        from faster_whisper import WhisperModel
        try:
            _model = WhisperModel(_WHISPER_MODEL, device="cuda", compute_type="float16")
        except Exception:
            _model = WhisperModel(_WHISPER_MODEL, device="cpu", compute_type="int8")
        return _model


def transcribe(video_path: str, language: str = "zh") -> list[dict]:
    """转写视频/音频 → [{start, end, text}]。失败返回空列表（成片不阻塞）。"""
    try:
        model = _get_model()
        segments, _info = model.transcribe(
            video_path, language=language, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
        )
        out = []
        for seg in segments:
            text = (seg.text or "").strip()
            if text:
                out.append({"start": round(seg.start, 2), "end": round(seg.end, 2), "text": text})
        return out
    except Exception:
        return []


def to_ass(segments: list[dict], out_path: str | Path, font_size: int = 58) -> str:
    """生成 ASS 字幕文件（底部居中，描边）。返回路径。"""
    out_path = Path(out_path)
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default, Microsoft YaHei, {font_size}, &H00FFFFFF, &H000000FF, &H00000000, &H80000000, 1, 0, 0, 0, 100, 100, 0, 0, 1, 3, 1, 2, 60, 60, 60, 1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for s in segments:
        start = _ass_time(s["start"])
        end = _ass_time(s["end"])
        text = (s["text"] or "").replace("\n", " ").replace("{", "（").replace("}", "）")
        text = text.replace(",", "，")  # 英文逗号是 ASS 字段分隔符，转中文逗号防破坏结构
        lines.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{text}")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return str(out_path)


def _ass_time(t: float) -> str:
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = int(t % 60)
    cs = int(round(t % 1 * 100))
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"
