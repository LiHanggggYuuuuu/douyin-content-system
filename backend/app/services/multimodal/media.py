"""P4 媒体层：ffprobe 元数据 + 场景切分 + 音轨电平佐证。

手册 §8 P4.1 第一条：**"接入 ffprobe、场景切分与实际音轨转写，避免只看前 5 帧。"**
本模块负责前三件事里的前两件（元数据、场景切分）与"音轨到底有没有声音"的
独立佐证。转写在 ``asr``，视觉观测在 ``vision``。

⚠️ 为什么不让"抽 6 帧"继续冒充拆解：固定抽 N 帧对 64 秒、8 镜的片子，
只能看到几个孤立时刻，**结构时间线（转场在哪、中后段发生了什么）根本无从谈起** ——
那正是 T16 第一句要防的"只看最初几帧"。
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from ... import config
from .. import probe

_FFPROBE = config.FFPROBE_BIN
_FFMPEG = config.FFMPEG_BIN

#: 场景切分阈值（0–100，越大越保守）。实测 A1（8 镜 / 64s）在 10 上正好给出 7 个内部切点。
DEFAULT_SCENE_THRESHOLD = 10.0

#: 阈值退化时的兜底序列（依次尝试，命中即止）。
#: 2026-10-02 实测发现的真实退化：``字幕遮挡.mp4`` 在阈值 10 下**一个切点都切不出来** ——
#: 大面积近黑遮挡带（覆盖纵向 25%–98%）把帧间差异的统计量压了下去。
#: 同一文件在阈值 8 给出 2 个、阈值 6 / 4 / 2 给出全部 4 个（8/16/24/32s）且**无假阳性**。
#: 所以兜底取 6 / 4：够用，且不至于低到把运动/闪烁当切点。
#: ⚠️ 兜底**必须如实上报**（`relaxed=True` + `attempts`）—— 静默放宽等于篡改结构证据。
FALLBACK_SCENE_THRESHOLDS: tuple[float, ...] = (6.0, 4.0)


class MediaError(RuntimeError):
    """媒体层可预期的失败（文件缺失 / ffprobe 解析不了）。"""


def probe_streams(path: str | Path) -> dict:
    """ffprobe 全量流信息，规整成 P4 用得上的形状。

    与 ``probe.probe_metadata`` 的区别：这里**保留音轨的存在证据与编码参数**，
    因为手册 §8 要求"无声成功与 ASR 失败分开" —— 而"有没有音轨"是这条链条的第一环。
    """
    p = Path(path)
    if not p.exists():
        raise MediaError(f"媒体文件不存在：{p}")
    cmd = [_FFPROBE, "-v", "quiet", "-print_format", "json",
           "-show_format", "-show_streams", str(p)]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                         encoding="utf-8", errors="ignore")
    if out.returncode != 0:
        raise MediaError(f"ffprobe 失败：{out.stderr.strip()[:300]}")
    data = json.loads(out.stdout or "{}")

    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None:
        raise MediaError("未找到视频流")

    duration = _num(fmt.get("duration")) or _num(v.get("duration")) or 0.0
    return {
        "duration_ms": int(round(duration * 1000)),
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "fps": _fps(v.get("r_frame_rate")) or _fps(v.get("avg_frame_rate")) or 0.0,
        "video_codec": v.get("codec_name"),
        "has_video": True,
        "has_audio": a is not None,
        "audio_codec": (a or {}).get("codec_name"),
        "audio_channels": (a or {}).get("channels"),
        "audio_sample_rate": (a or {}).get("sample_rate"),
        "bit_rate_kbps": int((_num(fmt.get("bit_rate")) or 0) / 1000),
        "size_bytes": int(fmt.get("size") or 0),
        # 原始流信息留着：以后要加"转场/字幕轨"之类的判据，不必再改签名
        "raw_streams": [
            {k: s.get(k) for k in ("index", "codec_type", "codec_name",
                                   "width", "height", "channels", "sample_rate")}
            for s in streams
        ],
    }


def detect_scenes(path: str | Path,
                  threshold: float = DEFAULT_SCENE_THRESHOLD,
                  timeout: int = 300,
                  fallbacks: tuple[float, ...] | None = None) -> dict:
    """用 ffmpeg ``scdet`` 做场景切分，返回切点（毫秒）。

    返回 ``{"threshold":…, "cuts": [{"at_ms":…, "score":…}], "ok": bool, "error":…,
    "attempts": [...], "relaxed": bool}``。

    ⚠️ ``scdet`` 的事件打在 **stderr**，且行形如::

        [Parsed_scdet_0 @ …] lavfi.scd.score: 18.743, lavfi.scd.time: 8

    ``lavfi.scd.time`` 是**秒**（不是微秒）。实测 ffmpeg 9.0 在 A1（8 镜 / 64s）上
    于阈值 10 处给出 7 个内部切点（8/16/24/32/40/48/56s），与"8 镜 × 8s"完全对得上。

    ``threshold`` 下切不出来时，按 ``fallbacks`` 依次放宽（见
    ``FALLBACK_SCENE_THRESHOLDS`` 的实测依据）。**放宽这件事必须能被看见**：
    ``relaxed=True`` 且 ``attempts`` 里留着每一次尝试的结果 ——
    静默换阈值，等于把"结构证据是推出来的还是看到的"这件事抹掉。
    """
    fb = FALLBACK_SCENE_THRESHOLDS if fallbacks is None else tuple(fallbacks)
    attempts: list[dict] = []

    first = _scdet_once(path, threshold, timeout)
    attempts.append({"threshold": threshold, "cuts": len(first["cuts"]), "ok": first["ok"]})
    if first["ok"] and first["cuts"]:
        return {**first, "attempts": attempts, "relaxed": False}

    for th in fb:
        if th >= threshold:
            continue
        res = _scdet_once(path, th, timeout)
        attempts.append({"threshold": th, "cuts": len(res["cuts"]), "ok": res["ok"]})
        if res["ok"] and res["cuts"]:
            return {**res, "attempts": attempts, "relaxed": True,
                    "relaxed_from": threshold, "error": None}

    # 放宽也没切出来 ⇒ 如实返回首次尝试的结果（含 error），不假装成功
    return {**first, "attempts": attempts, "relaxed": False}


def _scdet_once(path: str | Path, threshold: float, timeout: int) -> dict:
    """单次 scdet 尝试（``detect_scenes`` 的一次"调用"，不含兜底逻辑）。"""
    p = Path(path)
    if not p.exists():
        raise MediaError(f"媒体文件不存在：{p}")
    cmd = [_FFMPEG, "-hide_banner", "-i", str(p),
           "-vf", f"scdet=threshold={threshold}", "-an", "-f", "null", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                             encoding="utf-8", errors="ignore")
    except subprocess.TimeoutExpired:
        return {"threshold": threshold, "cuts": [], "ok": False,
                "error": f"场景切分超时（>{timeout}s）"}
    # 用 stderr + stdout 一起找（不同构建把 lavfi 日志打在哪个流上不完全一致）
    blob = (out.stderr or "") + "\n" + (out.stdout or "")
    cuts: list[dict] = []
    for m in re.finditer(r"lavfi\.scd\.score:\s*([\d.]+)\s*,\s*lavfi\.scd\.time:\s*([\d.]+)",
                         blob):
        score, t = float(m.group(1)), float(m.group(2))
        cuts.append({"at_ms": int(round(t * 1000)), "score": round(score, 3)})
    cuts.sort(key=lambda c: c["at_ms"])
    if not cuts and out.returncode != 0:
        return {"threshold": threshold, "cuts": [], "ok": False,
                "error": f"ffmpeg 退出码 {out.returncode}：{blob.strip()[-300:]}"}
    return {"threshold": threshold, "cuts": cuts, "ok": True, "error": None}


def audio_level(path: str | Path, seconds: int = 15) -> dict:
    """音轨电平（volumedetect）。用于给"有没有人声"提供**独立于 ASR 的佐证**。

    实测本批夹具：有声片 mean ≈ −24 dB、无声片 mean ≈ −53 dB，**差约 29 dB**。
    这个判据比"跑一遍 Whisper"更快，而且与 ASR 是**两条独立证据** ——
    两条都指向"没人声"时，``NO_SPEECH`` 才站得住。

    ⚠️ 注意：``-v error`` 会**吞掉** volumedetect 的输出（它打在 info 级），
    所以这里不加 ``-v error``。
    """
    p = Path(path)
    if not p.exists():
        raise MediaError(f"媒体文件不存在：{p}")
    cmd = [_FFMPEG, "-hide_banner", "-i", str(p), "-t", str(seconds),
           "-af", "volumedetect", "-f", "null", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120,
                             encoding="utf-8", errors="ignore")
    except subprocess.TimeoutExpired:
        return {"ok": False, "mean_volume_db": None, "max_volume_db": None,
                "error": "volumedetect 超时"}
    blob = (out.stderr or "") + "\n" + (out.stdout or "")
    mean = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", blob)
    mx = re.search(r"max_volume:\s*([-\d.]+)\s*dB", blob)
    if not (mean or mx):
        return {"ok": False, "mean_volume_db": None, "max_volume_db": None,
                "error": "未解析到 volumedetect 输出"}
    return {
        "ok": True,
        "mean_volume_db": float(mean.group(1)) if mean else None,
        "max_volume_db": float(mx.group(1)) if mx else None,
        "error": None,
    }


def sample_frames(path: str | Path, *, n: int = 6,
                  out_dir: str | Path | None = None) -> list[str]:
    """均匀抽帧（**仅用于视觉观测**，不得用来宣称"完整证据"）。

    结构时间线由 ``detect_scenes`` 提供，视觉观测由这些帧 + 分段裁剪负责。
    """
    return probe.extract_frames(str(path), n, str(out_dir) if out_dir else None)


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _fps(rate: str | None) -> float:
    if not rate:
        return 0.0
    if "/" in rate:
        a, _, b = rate.partition("/")
        try:
            b_f = float(b)
            return (float(a) / b_f) if b_f else 0.0
        except ValueError:
            return 0.0
    return _num(rate)
