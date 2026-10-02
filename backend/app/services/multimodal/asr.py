"""P4 转写层：把"有没有人声"与"转写器炸没炸"**分成两个状态**。

手册 §8 P4.1：**"无声成功与 ASR 失败分开。"**
契约 §6：**"音轨存在不等于有人声。"**

判定链（每一步都有独立证据，不靠单点结论）：

1. ffprobe：**有音轨吗？** 没有 ⇒ ``NO_AUDIO_TRACK``（不是失败，是事实）
2. volumedetect：音轨电平有多低？（**独立于 ASR 的佐证**，实测有声/无声差 ~29 dB）
3. ASR：转写器**抛异常** ⇒ ``FAILED``（这是失败）；**成功但无语音段** ⇒ ``NO_SPEECH``（这是成功）

⚠️ 本模块存在的唯一理由：旧 ``subtitle.transcribe()`` 把上面第 3 步的两种情况
都压成"空列表"，于是"转写器炸了"与"没人说话"在证据里长得一模一样。
T16 点名要防的就是这个（"ASR 错误不能吞掉变空数组后宣布完整成功"）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .. import subtitle
from . import media

#: 电平佐证阈值：低于它就认为"音轨里基本没声音"（dB）。
#: 实测本批夹具：有声片 mean ≈ −24 dB / 无声片 mean ≈ −53 dB，阈值取 −40 落在中间。
SILENCE_MEAN_DB = -40.0


@dataclass(frozen=True)
class TranscriptSegment:
    start_ms: int
    end_ms: int
    text: str

    def to_dict(self) -> dict:
        return {"start_ms": self.start_ms, "end_ms": self.end_ms, "text": self.text}


@dataclass(frozen=True)
class TranscriptResult:
    """一次转写的完整结果。**status 只取契约里的四种之一。**"""

    status: str                     # OK / NO_SPEECH / NO_AUDIO_TRACK / FAILED
    segments: tuple[TranscriptSegment, ...] = ()
    error: str | None = None
    producer_version: str | None = None
    audio_level: dict | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def succeeded(self) -> bool:
        """这一步是否**成功**（无声也算成功 —— 契约 §6）。"""
        return self.status in ("OK", "NO_SPEECH", "NO_AUDIO_TRACK")

    @property
    def silence_corroborated(self) -> bool:
        """无声结论是否被电平**独立佐证**（避免把"转写器没听出来"当"没人声"）。"""
        lvl = self.audio_level or {}
        mean = lvl.get("mean_volume_db")
        return isinstance(mean, (int, float)) and mean <= SILENCE_MEAN_DB

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "segments": [s.to_dict() for s in self.segments],
            "error": self.error,
            "producer_version": self.producer_version,
            "audio_level": self.audio_level,
            "silence_corroborated": self.silence_corroborated,
            "notes": list(self.notes),
        }


def transcribe(path: str | Path, *, language: str = "zh",
               level_probe_seconds: int = 15,
               probe_levels: bool = True) -> TranscriptResult:
    """执行"音轨 → 电平 → 转写"三步，返回**如实**的状态。

    绝不把异常变成 ``NO_SPEECH``；也绝不把 ``NO_SPEECH`` 记成 ``FAILED``。

    ⚠️ ``NO_SPEECH`` 的成立有一条不显眼但关键的前提：**转写器必须先被证明可用**。
    2026-10-02 实测过一个反例 —— 缺 ``cublas64_12.dll`` 的机器上，
    CUDA 后端**实例化成功、一 encode 就炸**；而 VAD 过滤后没有语音段时
    **根本不会 encode**，于是"转写器坏了"在无声片上会被读成"没人声、转写成功"。
    现在 ``subtitle._get_model`` 会先做一次真实 warmup，
    所以"返回空段"这句话背后一定站着一个**跑得起来**的转写器。
    """
    p = Path(path)
    info = media.probe_streams(p)

    # ---- 第 1 步：有没有音轨
    if not info.get("has_audio"):
        return TranscriptResult(
            status="NO_AUDIO_TRACK", producer_version="faster-whisper:small",
            notes=("ffprobe 未发现音频流",))

    # ---- 第 2 步：电平佐证（失败不影响主判定，只是少一条佐证）
    level = None
    if probe_levels:
        try:
            level = media.audio_level(p, seconds=level_probe_seconds)
        except media.MediaError as exc:
            level = {"ok": False, "error": str(exc)[:200],
                     "mean_volume_db": None, "max_volume_db": None}

    # ---- 第 3 步：转写（严格版，异常向上抛 ⇒ 记 FAILED）
    try:
        raw = subtitle.transcribe_strict(str(p), language=language)
    except subtitle.TranscribeUnavailable as exc:
        return TranscriptResult(
            status="FAILED", error=str(exc)[:500],
            producer_version="faster-whisper:small",
            audio_level=level,
            notes=("转写器报错 —— 这是**失败**，不是'没人声'",))

    device = subtitle.model_device() or "unknown"
    producer = f"faster-whisper:small/{device}"

    segments = tuple(
        TranscriptSegment(start_ms=int(round(s["start"] * 1000)),
                          end_ms=int(round(s["end"] * 1000)),
                          text=str(s["text"]))
        for s in raw
    )
    if not segments:
        notes = ["转写器正常返回，但整段音频没有可用语音段"]
        mean = (level or {}).get("mean_volume_db")
        if isinstance(mean, (int, float)) and mean <= SILENCE_MEAN_DB:
            notes.append(f"电平佐证：mean={mean} dB ≤ {SILENCE_MEAN_DB} dB")
        else:
            # 音轨有能量、ASR 却没给出语音段 —— 可能是纯 BGM，也可能是漏识别
            notes.append(
                f"⚠️ 电平不支持静音结论（mean={mean} dB > {SILENCE_MEAN_DB} dB）："
                "可能是纯音乐无人声，也可能是转写漏识别，建议人工复核")
        return TranscriptResult(status="NO_SPEECH", producer_version=producer,
                                audio_level=level, notes=tuple(notes))

    return TranscriptResult(status="OK", segments=segments,
                            producer_version=producer, audio_level=level)
