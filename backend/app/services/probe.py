"""A 层元数据提取：FFprobe JSON 解析 + 音频/冻结帧信号检测。

B 层信号策略（诚实分级）：
- 无人声（无音频流）→ 置信≈98%，直入库
- 有人声（有音频流 + 能量启发式）→ 置信≈75%，标记"AI建议"待人工确认
- 人脸 → opencv haar 抽帧检测，≥2 帧命中才直入库，否则标"AI建议"
- 稳定度 → freezedetect 事件数分级
"""
import json
import re
import subprocess
from pathlib import Path

from .. import config

_FFPROBE = config.FFPROBE_BIN
_FFMPEG = config.FFMPEG_BIN


def probe_metadata(path: str | Path) -> dict:
    """返回 PRD A 层全部元数据字段。失败抛 RuntimeError。"""
    path = str(path)
    cmd = [_FFPROBE, "-v", "quiet", "-print_format", "json",
           "-show_format", "-show_streams", path]
    # encoding='utf-8'+errors='ignore'：路径含中文时 ffmpeg 回显路径到 stderr，
    # 系统 GBK 解码会 UnicodeDecodeError（2026-08-31 拆解失败根因）
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                         encoding="utf-8", errors="ignore")
    if out.returncode != 0:
        raise RuntimeError(f"FFprobe 失败: {out.stderr.strip()[:300]}")
    data = json.loads(out.stdout or "{}")

    fmt = data.get("format", {})
    vstream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    astream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)

    if not vstream:
        raise RuntimeError("未找到视频流")

    duration = _to_float(fmt.get("duration")) or _to_float(vstream.get("duration")) or 0
    width = int(vstream.get("width") or 0)
    height = int(vstream.get("height") or 0)
    fps = _parse_fps(vstream.get("r_frame_rate")) or _parse_fps(vstream.get("avg_frame_rate")) or 0
    bitrate_kbps = int((_to_float(fmt.get("bit_rate")) or 0) / 1000)
    file_size = int(fmt.get("size") or 0)

    return {
        "duration": duration,
        "width": width,
        "height": height,
        "fps": fps,
        "bitrate_kbps": bitrate_kbps,
        "file_size": file_size,
        "has_audio": astream is not None,
        "aspect_ratio": _aspect(width, height),
    }


def audio_signal(path: str | Path, probe_seconds: int = 15) -> dict:
    """volumedetect 分析前 N 秒音频能量。"""
    path = str(path)
    cmd = [_FFMPEG, "-i", path, "-t", str(probe_seconds), "-af", "volumedetect",
           "-f", "null", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                             encoding="utf-8", errors="ignore")
    except subprocess.TimeoutExpired:
        return {"mean_volume_db": None, "max_volume_db": None, "ok": False}
    m = re.search(r"mean_volume:\s*([-\d.]+) dB", out.stderr)
    mx = re.search(r"max_volume:\s*([-\d.]+) dB", out.stderr)
    return {
        "mean_volume_db": float(m.group(1)) if m else None,
        "max_volume_db": float(mx.group(1)) if mx else None,
        "ok": bool(m),
    }


def freeze_signal(path: str | Path, probe_seconds: int = 15) -> dict:
    """freezedetect 统计冻结帧事件（画面静止段）。"""
    path = str(path)
    cmd = [_FFMPEG, "-i", path, "-t", str(probe_seconds),
           "-vf", "freezedetect=n=-50dB:d=1", "-an", "-f", "null", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                             encoding="utf-8", errors="ignore")
    except subprocess.TimeoutExpired:
        return {"freeze_count": 0, "ok": False}
    return {"freeze_count": out.stderr.count("lavfi.freezedetect.freeze_start"), "ok": True}


def extract_frame(path: str | Path, out_path: str | Path, time_sec: float = 0.0) -> bool:
    """抽一帧存为 jpg，供封面/人脸检测。"""
    path, out_path = str(path), str(out_path)
    cmd = [_FFMPEG, "-y", "-ss", str(max(time_sec, 0)), "-i", path,
           "-frames:v", "1", "-q:v", "2", out_path]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                           encoding="utf-8", errors="ignore")
        return r.returncode == 0 and Path(out_path).exists()
    except subprocess.TimeoutExpired:
        return False


def extract_frames(path: str | Path, n_frames: int = 3,
                   out_dir: str | Path | None = None) -> list[str]:
    """等间隔抽 n 帧（首帧+均分点），返回 jpg 路径列表；供 AI 视觉理解/人脸检测。"""
    import tempfile
    path = str(path)
    if out_dir is None:
        out_dir = tempfile.mkdtemp(prefix="dcc_frames_")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    meta = probe_metadata(path)
    dur = meta["duration"]
    if dur <= 0:
        return []
    n = max(1, min(n_frames, 8))
    times = [0.0] + [dur * i / n for i in range(1, n)]
    paths = []
    for idx, t in enumerate(set(round(x, 2) for x in times)):
        p = out_dir / f"frame_{idx}.jpg"
        if extract_frame(path, p, t):
            paths.append(str(p))
    return paths


def _parse_fps(rate: str | None) -> float:
    if not rate or rate in ("0/0", "N/A"):
        return 0
    try:
        num, _, den = rate.partition("/")
        den = float(den) if den else 1.0
        return float(num) / den if den else 0
    except ValueError:
        return 0


def _to_float(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _aspect(w: int, h: int) -> str:
    if w <= 0 or h <= 0:
        return ""
    r = w / h
    if abs(r - 9 / 16) < 0.08:
        return "9:16"
    if abs(r - 16 / 9) < 0.08:
        return "16:9"
    if abs(r - 1) < 0.08:
        return "1:1"
    return "其它"
