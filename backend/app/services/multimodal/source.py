"""参考视频的媒体来源（P4 批次 4）。

契约 §11 原文：

| Method/Path | 输入/结果 | 行为 |
|---|---|---|
| `POST /references/{id}/acquire` | **无任意本机路径** | **获取失败可保留元数据** |

这个模块的**全部**入口都只接受"一行参考视频"，**绝不接受路径字符串** ——
路径来自 `reference_videos.media_path`（服务端写）或**受管导入目录**
（`DATA_DIR/references/{platform_video_id}.*`，由管理员投放）。

为什么不用"传个路径进来"：拿一个任意路径入参，等于把整个磁盘变成可读接口，
而且"这条参考视频的媒体是哪个文件"这件事会从**数据**退化成**调用方的记忆** ——
重装、换机、改名之后没人知道它当初读的是哪个文件。

三态而非两态
------------
`acquire` 返回 `ALREADY_AVAILABLE` / `ACQUIRED` / `UNAVAILABLE`：

- `UNAVAILABLE`（导入目录里没有这个文件）**不是 FAILED**。它的含义是"这件事还没做"，
  而 FAILED 的含义是"做了但错了"。契约原文"**获取失败可保留元数据**"正是在说：
  拿不到媒体时，标题/作者/发布时间这些**已经知道的事实**必须留着 ——
  把它们一起丢掉，这条参考视频就从"待获取"变成了"不存在"。
  这与本项目 `NO_SPEECH`（成功）vs `FAILED`（失败）是同一条纪律。
"""
from __future__ import annotations

import hashlib
import logging
import shutil
from pathlib import Path

from ... import config
from ... import models

logger = logging.getLogger(__name__)

#: 受管导入目录名（位于 `DATA_DIR` 之下）。
IMPORT_DIR_NAME = "references"

#: 认得的容器后缀（按序查找，先到先得）。
MEDIA_SUFFIXES: tuple[str, ...] = (".mp4", ".mov", ".m4v", ".webm", ".mkv")

#: `acquire` 的三态。
STATE_ALREADY = "ALREADY_AVAILABLE"
STATE_ACQUIRED = "ACQUIRED"
STATE_UNAVAILABLE = "UNAVAILABLE"


def import_dir() -> Path:
    """受管导入目录（不存在则创建）。"""
    d = Path(config.DATA_DIR) / IMPORT_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def find_media(platform_video_id: str | None) -> Path | None:
    """按平台视频号在受管导入目录里找媒体文件。找不到返回 ``None``。

    ⚠️ 找不到就返回 `None`，**不猜、不取同目录里的"最像的那个"** ——
    张冠李戴地绑上一个别的视频，后果比"还没导入"严重得多
    （等于把 A 视频的证据挂到 B 视频上，而看起来一切正常）。
    """
    if not platform_video_id:
        return None
    base = import_dir()
    for suffix in MEDIA_SUFFIXES:
        cand = base / f"{platform_video_id}{suffix}"
        if cand.is_file():
            return cand
    return None


def place_media(platform_video_id: str, src: str | Path) -> Path:
    """把一个媒体文件放进受管导入目录（**给导入脚本/管理员用，不给 API 用**）。

    保留源文件后缀。同名覆盖 —— 重新投放同一个视频号就是"换成新的一份"。
    """
    srcp = Path(src)
    if not srcp.is_file():
        raise FileNotFoundError(f"待导入的媒体不存在：{srcp}")
    dst = import_dir() / f"{platform_video_id}{srcp.suffix.lower() or '.mp4'}"
    if srcp.resolve() != dst.resolve():
        shutil.copy2(srcp, dst)
    return dst


def sha256_of(path: str | Path, *, chunk: int = 1 << 20) -> str:
    """文件 SHA-256（流式，避免把大文件整个读进内存）。"""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _probe(path: Path) -> dict | None:
    """ffprobe 元数据。**探测失败返回 None，不写 0**（契约 §5：未知记 null）。"""
    try:
        from ..probe import probe_metadata
        return probe_metadata(path)
    except Exception as exc:  # noqa: BLE001 —— 探测失败不影响"媒体在不在"这个事实
        logger.warning("ffprobe 失败：%s | %s", path, exc)
        return None


def acquire(db, reference: "models.ReferenceVideo", *, force: bool = False) -> dict:
    """让一条参考视频的媒体在服务端就位（算指纹 + 探测 + 落库）。

    只读 `reference` 行，不接受任何路径。返回结构化结果（**不抛异常表示失败**——
    "没拿到"是一种正常结果，要能被调用方原样报告出去）。
    """
    existing = Path(reference.media_path) if reference.media_path else None
    if existing is not None and existing.is_file() and not force:
        return {
            "state": STATE_ALREADY,
            "media_path": str(existing),
            "media_sha256": reference.media_sha256,
            "duration_ms": reference.duration_ms,
            "note": "媒体已在位（未重新计算指纹）",
        }

    found = find_media(reference.platform_video_id)
    if found is None:
        # ⚠️ 只更新"我们确实知道的事"，**不把已有元数据清空**（契约 §11 原文）。
        return {
            "state": STATE_UNAVAILABLE,
            "media_path": None,
            "media_sha256": None,
            "duration_ms": reference.duration_ms,
            "note": (f"受管导入目录里没有 {reference.platform_video_id}.*："
                     f"把文件放进 {import_dir()} 后再试。"
                     "标题/作者/发布时间等元数据已保留"),
        }

    probe = _probe(found)
    digest = sha256_of(found)
    duration_ms = None
    if probe:
        # `probe_metadata` 的 `duration` 单位是**秒**（float）
        dur = probe.get("duration")
        if isinstance(dur, (int, float)) and dur > 0:
            duration_ms = int(round(float(dur) * 1000))

    reference.media_path = str(found)
    reference.media_sha256 = digest
    if probe is not None:
        reference.probe = probe
    if duration_ms is not None:
        reference.duration_ms = duration_ms

    return {
        "state": STATE_ACQUIRED,
        "media_path": str(found),
        "media_sha256": digest,
        "duration_ms": duration_ms,
        "probe_ok": probe is not None,
        "note": "媒体已就位并计算指纹" + ("" if probe is not None else "；ffprobe 未成功（元数据保持 null）"),
    }
