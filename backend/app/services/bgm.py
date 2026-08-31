"""BGM 混音服务（P1-4）：本地 BGM 库匹配 + FFmpeg amix 混音。

BGM 库目录：data/bgm/，按情绪/节奏命名（如「动感」「舒缓」「轻快」等，文件名含关键词即可）。
混音：BGM 音量压低（默认 -20dB）避免压过人声，循环覆盖视频时长。
"""
import subprocess
from pathlib import Path

from .. import config

BGM_DIR = config.DATA_DIR / "bgm"
BGM_DIR.mkdir(parents=True, exist_ok=True)

_ALLOWED_EXT = {".mp3", ".m4a", ".wav", ".aac", ".ogg"}


def list_bgm() -> list[dict]:
    """扫描 BGM 库，返回 [{name, file}]。"""
    out = []
    for f in sorted(BGM_DIR.rglob("*")):
        if f.suffix.lower() in _ALLOWED_EXT:
            out.append({"name": f.stem, "file": str(f)})
    return out


def match_bgm(mood: str) -> str | None:
    """按模板 form.bgm 关键词匹配 BGM 文件（文件名含关键词即命中）。"""
    if not mood:
        return None
    mood_lower = mood.lower()
    for b in list_bgm():
        if mood_lower in b["name"].lower() or any(k in b["name"].lower() for k in mood_lower.split()):
            return b["file"]
    # 无精确匹配：任意一首兜底（若有库）
    bgms = list_bgm()
    return bgms[0]["file"] if bgms else None


def mix_bgm(video_path: str, bgm_path: str, out_path: str,
            volume_db: float = -20.0) -> bool:
    """FFmpeg 混音：BGM 循环到视频长度，音量压低 volume_db。成功返回 True。"""
    cmd = [
        config.FFMPEG_BIN, "-y",
        "-i", video_path,
        "-stream_loop", "-1", "-i", bgm_path,
        "-filter_complex",
        f"[1:a]volume={volume_db}dB[bgm];[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=2[aout]",
        "-map", "0:v:0", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
        "-shortest", out_path,
    ]
    r = subprocess.run(cmd, capture_output=True, timeout=600,
                       encoding="utf-8", errors="ignore")
    return r.returncode == 0
