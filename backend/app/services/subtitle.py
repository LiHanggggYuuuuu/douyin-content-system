"""字幕服务：faster-whisper 转写（GPU 加速）+ ASS 字幕文件生成。

PRD：口播素材转写 → 字幕烧录到成片。失败时返回空段（成片不阻塞）。
"""
import os
import threading
from pathlib import Path

from .. import config

# ⚠️ **默认离线**：本项目的转写一律用**本机缓存**的模型。
#
# 2026-10-03 实测根因：不设 ``HF_HUB_OFFLINE`` 时，模型缓存缺失（或 hub 解析
# 走网络）的进程会去 huggingface 下载 —— 在受限网络里表现为**先长时间挂起、
# 再抛 ProxyError: 502 Bad Gateway**，而不是一条干脆的"模型不可用"。
# 那既拖垮上传接口（镜头索引要转写），又让"转写器不可用"这件事看起来像网络抖动。
#
# 用 ``setdefault``：显式设 ``HF_HUB_OFFLINE=0`` 仍可放开（首次准备缓存时用）。
# 必须在 ``huggingface_hub`` 被导入**之前**设置 —— 它在模块级读这两个变量，
# 而 ``faster_whisper`` 在本文件里是**懒加载**的，所以此处是安全的更早位置。
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

_WHISPER_MODEL = "small"  # 中文口播 small 足够（速度/准确率平衡）

_model = None
_device_used: str | None = None
_model_lock = threading.Lock()


def _warmup(model, device: str) -> None:
    """**真的跑一次 encode**，把"实例化成功但一用就炸"的库问题当场暴露。

    ⚠️ 2026-10-02 实测根因：``WhisperModel(…, device="cuda")`` 在缺 ``cublas64_12.dll``
    的机器上**能成功实例化**，直到第一次 ``encode`` 才抛
    ``RuntimeError: Library cublas64_12.dll is not found or cannot be loaded``。
    于是"降级到 CPU"的分支永远不会被走到，而报错发生在转写中途。

    更隐蔽的是：**VAD 过滤后没有语音段时根本不会 encode**（实测无声片转写仅 0.2s），
    所以"转写器坏了"在**无声片上会伪装成"没人声、转写成功"**。
    这里用一段 1 秒静音 + ``vad_filter=False`` 强制走一次 encode，
    让不可用的后端在**加载阶段**就露出来。
    """
    import numpy as np

    silence = np.zeros(16000, dtype="float32")   # 1s @ 16kHz
    segments, _info = model.transcribe(silence, language="zh", vad_filter=False)
    for _ in segments:                            # generator：必须消费才会真的 encode
        pass


def _get_model():
    """模块级单例：WhisperModel 只加载一次，**并验证它真的能用**。

    加载顺序仍然优先 CUDA，但每一档都必须通过 ``_warmup`` 才算可用；
    全部失败才抛 ``TranscribeUnavailable``（而不是返回一个"看着能跑"的坏模型）。
    """
    global _model, _device_used
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        from faster_whisper import WhisperModel

        errors: list[str] = []
        for device, compute in (("cuda", "float16"), ("cpu", "int8")):
            try:
                candidate = WhisperModel(_WHISPER_MODEL, device=device,
                                         compute_type=compute)
                _warmup(candidate, device)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{device}: {type(exc).__name__}: {exc}")
                continue
            _model, _device_used = candidate, device
            return _model
        raise RuntimeError("Whisper 模型不可用：" + " | ".join(errors))


def model_device() -> str | None:
    """当前实际使用的推理设备（``cuda`` / ``cpu``）；未加载时为 ``None``。

    存在的理由：证据里必须能看出"这次转写是靠哪个后端完成的"——
    否则"无声"与"转写器坏了"在报告里长得一样。
    """
    return _device_used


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


class TranscribeUnavailable(RuntimeError):
    """转写器不可用（模型加载失败 / 解码失败 / 依赖缺失）。

    ⚠️ **为什么需要它**：``transcribe()`` 为了方便成片链路"失败不阻塞"，
    把任何异常都吞成空列表。于是"转写器炸了"与"这段音频里没人说话"
    对外表现**一模一样**（都是空列表）。
    成片链路接受这个含糊，但 **P4 的 T16 明确要求两者分开**
    （追踪矩阵原文："ASR 错误不能吞掉变空数组后宣布完整成功"）——
    所以这里保留一个**不吞异常**的变体给 P4 用。
    """


def transcribe_strict(video_path: str, language: str = "zh") -> list[dict]:
    """同 ``transcribe``，但**不吞异常**：转写器不可用时抛 ``TranscribeUnavailable``。

    返回空列表**只**代表"这段音频里没有可用语音段"，而不是"出错了"。
    """
    try:
        model = _get_model()
    except Exception as exc:  # 模型加载失败：依赖缺失 / 缓存缺失 / 显存不足
        raise TranscribeUnavailable(f"转写模型不可用：{type(exc).__name__}: {exc}") from exc
    try:
        segments, _info = model.transcribe(
            video_path, language=language, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
        )
        out = []
        for seg in segments:
            text = (seg.text or "").strip()
            if text:
                out.append({"start": round(seg.start, 2), "end": round(seg.end, 2),
                            "text": text})
        return out
    except Exception as exc:  # 解码/推理失败：同样是"出错"，不是"没人声"
        raise TranscribeUnavailable(
            f"转写失败：{type(exc).__name__}: {exc}") from exc


def to_ass(segments: list[dict], out_path: str | Path, font_size: int = 58, *,
           safe_area: tuple[float, float, float, float] | None = None,
           play_res: tuple[int, int] = (1080, 1920)) -> str:
    """生成 ASS 字幕文件（底部居中，描边）。返回路径。

    ``safe_area``（归一化 ``x0,y0,x1,y1``）**可选**：
    - 不给 ⇒ 保持**旧行为**（Alignment=2、MarginL/R/V 全 60）—— 既有成片链路零改动；
    - 给了 ⇒ 按安全区算边距，让字幕块**落在框内**：底部对齐（Alignment=2），
      ``MarginV = (1-y1)·H``、``MarginL = x0·W``、``MarginR = (1-x1)·W``。
      这样字幕的**底边**贴 y1、左右贴 x0/x1，正落在内部预设区里。

    ⚠️ 安全区只是**排版约束**：它不改变字号，所以超长文本仍可能**横向上**溢出
    安全区（字号是另一回事）。真正的"不越界"由渲染后的几何判据
    （``quality_gate`` 的 ``subtitles_within_safe_area``）来判，这里只负责**按框排版**。
    """
    out_path = Path(out_path)
    width, height = int(play_res[0]), int(play_res[1])

    if safe_area is None:
        alignment, margin_l, margin_r, margin_v = 2, 60, 60, 60
    else:
        x0, y0, x1, y1 = safe_area
        alignment = 2                                  # 底部居中
        margin_l = int(round(x0 * width))
        margin_r = int(round((1.0 - x1) * width))
        margin_v = int(round((1.0 - y1) * height))
        # 归一化的合法性由调用方（config._parse_box）保证；这里只做一次防御性夹取，
        # 免得把负边距写进 ASS（负 MarginV 会把字幕推到画面外）。
        margin_l, margin_r = max(0, margin_l), max(0, margin_r)
        margin_v = max(0, margin_v)

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default, Microsoft YaHei, {font_size}, &H00FFFFFF, &H000000FF, &H00000000, &H80000000, 1, 0, 0, 0, 100, 100, 0, 0, 1, 3, 1, {alignment}, {margin_l}, {margin_r}, {margin_v}, 1",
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
