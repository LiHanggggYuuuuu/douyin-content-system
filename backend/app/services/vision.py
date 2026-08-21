"""B 层人脸信号：opencv haar 抽帧检测。未安装 opencv 或失败时优雅降级为空结果。

注意：Windows 下 opencv VideoCapture/imread 无法打开含中文的路径，
因此抽帧走 ffmpeg（已实测支持中文路径），再用 np.fromfile + imdecode 解码。
"""
import tempfile
from pathlib import Path

from . import probe


def detect_face(path: str, thumb_path: str = "") -> dict | None:
    """返回 {"has_face": bool, "hits": int, "frames": int}；不可用时返回 None。"""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    try:
        local_cascade = Path(__file__).resolve().parents[3] / "tools" / "cascades" / "haarcascade_frontalface_default.xml"
        src = local_cascade if local_cascade.exists() else Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        # cv2 FileStorage 无法打开中文路径 → 复制到 ASCII 临时目录再加载
        cascade_file = Path(tempfile.gettempdir()) / "haarcascade_frontalface_default.xml"
        if not cascade_file.exists() or cascade_file.stat().st_size != src.stat().st_size:
            import shutil
            shutil.copyfile(src, cascade_file)
        cascade = cv2.CascadeClassifier(str(cascade_file))
        if cascade.empty():
            return None
    except Exception:
        return None

    frames: list = []
    try:
        cap = cv2.VideoCapture(path)
        if cap.isOpened():
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
            fps = cap.get(cv2.CAP_PROP_FPS) or 25
            dur = total / fps if fps else 0
            n = max(3, min(8, int(dur)))
            for i in range(n):
                cap.set(cv2.CAP_PROP_POS_FRAMES, int(i * dur * fps / max(n, 1)))
                ok, frame = cap.read()
                if ok and frame is not None:
                    frames.append(frame)
            cap.release()
    except Exception:
        pass

    # opencv 打不开（常见于中文路径）→ 用 ffmpeg 抽帧
    if not frames:
        with tempfile.TemporaryDirectory() as td:
            for i in range(4):
                out = Path(td) / f"f{i}.jpg"
                if probe.extract_frame(path, out, time_sec=i * 2.0):
                    try:
                        data = np.fromfile(str(out), dtype=np.uint8)
                        img = cv2.imdecode(data, cv2.IMREAD_COLOR)
                        if img is not None:
                            frames.append(img)
                    except Exception:
                        continue
            if not frames:
                return None

    hits = 0
    for frame in frames:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(48, 48))
        if len(faces) > 0:
            hits += 1
    if not frames:
        return None
    return {"has_face": hits >= 2, "hits": hits, "frames": len(frames)}
