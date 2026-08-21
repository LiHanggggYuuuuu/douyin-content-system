"""云端 AI 客户端（PRD 6.2.1 双 API）。

- Qwen3-VL-Flash（DashScope，OpenAI 兼容）：视频/视觉理解 → 拆解、C 层打标辅助
- DeepSeek-V4-Flash：文本推理 → 聚合统计、文案生成

本地视频不直接外传：先抽关键帧压缩，再走多图理解（数据最小化）。
key 仅从本地环境变量读取，前端不可见。
"""
import base64
import json
import logging
import time
from pathlib import Path

from openai import OpenAI

from .. import config

logger = logging.getLogger(__name__)

# 视觉输入大小上限（图片 base64 合计）
_MAX_IMAGE_BYTES = 3 * 1024 * 1024


def _qwen() -> OpenAI:
    return OpenAI(api_key=config.QWEN_API_KEY, base_url=config.QWEN_BASE_URL)


def _deepseek() -> OpenAI:
    return OpenAI(api_key=config.DEEPSEEK_API_KEY, base_url=config.DEEPSEEK_BASE_URL)


def qwen_available() -> bool:
    return bool(config.QWEN_API_KEY)


def deepseek_available() -> bool:
    return bool(config.DEEPSEEK_API_KEY)


# ---------------------------------------------------------------- 视觉理解
def qwen_analyze_images(image_paths: list[str], prompt: str, temperature: float = 0.2) -> dict:
    """多图理解 → 期望返回 JSON 对象。图片自动压缩，且总 base64 不超上限。"""
    if not qwen_available():
        raise RuntimeError("QWEN_API_KEY 未配置")
    content: list = [{"type": "text", "text": prompt}]
    total_bytes = 0
    for p in image_paths[:5]:  # 最多 5 图
        data = _read_compressed_image(p)
        total_bytes += len(data)
        if total_bytes > _MAX_IMAGE_BYTES:
            break  # 超出视觉输入上限，截断后续帧（数据最小化）
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{data}"}})
    resp = _qwen().chat.completions.create(
        model=config.QWEN_VIDEO_MODEL,
        messages=[{"role": "user", "content": content}],
        temperature=temperature,
    )
    text = (resp.choices[0].message.content or "").strip()
    logger.info("qwen 视觉理解完成 | model=%s 图片数=%d 输出=%d字",
                config.QWEN_VIDEO_MODEL, len(content) - 1, len(text))
    return _parse_json(text)


def qwen_analyze_video_frames(video_path: str, n_frames: int = 3, prompt: str = "") -> dict:
    """视频抽帧 + 多图理解（本地视频不外传，仅传关键帧）。"""
    from .probe import extract_frames
    frames = extract_frames(video_path, n_frames)
    if not frames:
        raise RuntimeError("视频抽帧失败")
    return qwen_analyze_images(frames, prompt)


# ---------------------------------------------------------------- 文本推理
def deepseek_chat(messages: list[dict], json_mode: bool = False,
                  temperature: float = 0.3) -> str | dict:
    """DeepSeek 文本推理。json_mode=True 时返回解析后的 dict。"""
    if not deepseek_available():
        raise RuntimeError("DEEPSEEK_API_KEY 未配置")
    kwargs = {"temperature": temperature}
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    t0 = time.time()
    try:
        resp = _deepseek().chat.completions.create(
            model=config.DEEPSEEK_MODEL, messages=messages, **kwargs)
    except Exception:
        logger.exception("DeepSeek 调用失败 | model=%s 消息数=%d", config.DEEPSEEK_MODEL, len(messages))
        raise
    text = (resp.choices[0].message.content or "").strip()
    logger.info("deepseek 推理完成 | model=%s 耗时=%.1fs 输出=%d字",
                config.DEEPSEEK_MODEL, time.time() - t0, len(text))
    if json_mode:
        return _parse_json(text)
    return text


# ---------------------------------------------------------------- 工具函数
def _read_compressed_image(path: str) -> str:
    """读取图片并压缩（缩放到最长边 1280，质量 85），返回 base64。"""
    import cv2
    import numpy as np
    data = np.fromfile(path, dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError(f"图片解码失败: {path}")
    h, w = img.shape[:2]
    scale = min(1.0, 1280 / max(h, w))
    if scale < 1.0:
        img = cv2.resize(img, (int(w * scale), int(h * scale)))
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise RuntimeError(f"图片压缩失败: {path}")
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _parse_json(text: str) -> dict:
    """从模型输出提取 JSON（容忍 ```json 围栏）。"""
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.startswith("json"):
            t = t[4:]
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        start, end = t.find("{"), t.rfind("}")
        if start != -1 and end > start:
            return json.loads(t[start:end + 1])
        raise RuntimeError(f"模型未返回有效 JSON: {text[:200]}")
