"""节拍服务：librosa BPM 检测 + 节拍点提取（BGM 卡点用）。"""
import subprocess
from pathlib import Path

from .. import config


def extract_audio(video_path: str, out_wav: str | Path) -> str:
    """从视频提取单声道 16k wav（节拍分析输入）。"""
    out_wav = Path(out_wav)
    cmd = [config.FFMPEG_BIN, "-y", "-i", video_path, "-ac", "1", "-ar", "16000",
           "-vn", str(out_wav)]
    subprocess.run(cmd, capture_output=True, timeout=120,
                   encoding="utf-8", errors="ignore")
    return str(out_wav)


def analyze_beat(video_path: str, use_gpu: bool = False) -> dict:
    """分析视频音频 → {bpm, beats:[秒], ok}。静音/失败返回 ok=False。"""
    import tempfile
    import numpy as np

    tmp_wav = Path(tempfile.gettempdir()) / f"beat_{Path(video_path).stem}.wav"
    try:
        extract_audio(video_path, tmp_wav)
        if not tmp_wav.exists() or tmp_wav.stat().st_size < 1000:
            return {"bpm": 0, "beats": [], "ok": False, "reason": "无有效音频"}
        import librosa
        y, sr = librosa.load(str(tmp_wav), sr=16000)
        if len(y) < sr:  # <1s 音频
            return {"bpm": 0, "beats": [], "ok": False, "reason": "音频过短"}
        tempo, beats = librosa.beat.beat_track(y=y, sr=sr)
        beat_times = librosa.frames_to_time(beats, sr=sr).tolist()
        bpm = float(np.ravel(tempo)[0]) if np.ndim(tempo) else float(tempo)
        return {"bpm": round(bpm, 1), "beats": [round(t, 2) for t in beat_times],
                "ok": True, "n_beats": len(beat_times)}
    except Exception as e:
        return {"bpm": 0, "beats": [], "ok": False, "reason": str(e)[:100]}
    finally:
        tmp_wav.unlink(missing_ok=True)
