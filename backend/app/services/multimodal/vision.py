"""P4 视觉观测层：分段画面 / 屏幕文字 / 商品出现 / 转场。

手册 §8 P4.1：**"接入 ffprobe、场景切分与实际音轨转写，避免只看前 5 帧。"**
媒体层（``media``）给了流信息与场景切点，转写层（``asr``）给了口播；
本模块补齐**画面侧观测**，并把"观测不到"与"画面里没有"**分成两个状态**。

两层设计（这是本模块的核心，不是实现细节）
--------------------------------------------
1. **局部确定性层**（不依赖任何模型）：每段抽帧 → 亮度 / 细节区近黑占比 /
   底部条带高频结构 / 帧间变化量。用来回答"这一段能不能看"：
   细节区被大面积压黑 ⇒ **看不清 ⇒ 该处不作事实判断**。
2. **模型观测层**（Qwen3-VL，可注入、可失败）：描述画面、读屏上文字、判商品是否出现。

⚠️ 为什么必须有第 1 层：2026-10-02 实测发现，"细节区被黑色遮挡带压住"的那条夹具，
视觉模型**照样给出了商品材质描述**（把遮挡带读成了"深色衣物"，并断言"黑色细链"）。
如果只看模型输出，这个编出来的观测会**长得和真观测一模一样**。
局部层的近黑占比是**独立证据**：它明确指出"这一段看不见"，于是模型那条描述
只能作为待核实的描述，不能升级成材质判断。

⚠️ 为什么"观测失败"必须与"没看到东西"分开：这正是 T16 原文
"ASR 错误不能吞掉变空数组后宣布完整成功"在视觉侧的同一道题。
``UNAVAILABLE`` / ``FAILED`` 都会让每一段逐条进 ``unresolved``，
绝不会让一份"什么都没有"的拆解看起来像是"画面里什么都没有"。
"""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from ... import config
from . import contracts

#: 观测提示词版本。**改提示词必须同时抬这个号**（契约 §3 `prompt_version`），
#: 否则"同一份输入同一份拆解"这句话就把两次不同的问法混成一次。
PROMPT_VERSION = "p4-vision-v1"

#: 每段取样帧数（取段内 25% / 75% 两处，**不是**视频开头几帧）。
FRAMES_PER_SEGMENT = 2

#: 单次模型调用上限（毫秒，`DCC_VISION_TIMEOUT_MS` 可覆盖）。
#: 无界等待是 P3 踩过的坑（整根链路被一次挂住的请求拖到"跑了半小时没结果"），
#: 所以这里从第一天就设界。
VISION_TIMEOUT_MS = int(os.getenv("DCC_VISION_TIMEOUT_MS", "60000") or 60000)
VISION_TIMEOUT_S = VISION_TIMEOUT_MS / 1000.0

#: 局部度量用的降采样尺寸（越小越快，够用即可）。
_MEASURE_WH = (270, 480)

#: 近黑阈值（灰度）与"高亮"阈值 —— 与 `contracts.OCCLUSION_DARK_RATIO` 一起标定。
_DARK_LUMA = 24
_BRIGHT_LUMA = 150
_EDGE_STEP = 40

_VLM_PROMPT = """你要对一段中文短视频里的**若干帧画面**做客观记录。严格输出 JSON，不要解释、不要代码围栏：

{"visual_description": "这几帧里实际看得到的东西（30-80字，只写看到的）",
 "onscreen_text": "画面上可读出的屏幕文字/字幕/贴纸原文，多条用 / 分隔；确实没有则填空字符串",
 "onscreen_text_legible": true 或 false,
 "product_present": true 或 false,
 "product_material_guess": "画面里商品的颜色/材质，若能判断就写（如 银色金属 / 金色金属）；判断不了填 unknown",
 "uncertainty": "这几帧里你看不清或看不到的部分；没有则填空字符串"}

规则：
1. 只写这几帧里真实可见的内容；看不清就写进 uncertainty，**不要猜**。
2. 不要脑补看不见的细节（被遮挡、过暗、过小的区域一律算看不清）。
3. 不要复述常识，不要评价好不好看。"""


class VisionError(RuntimeError):
    """视觉层可预期的失败。"""


class VisionSchemaError(VisionError):
    """模型返回的结构不合法 —— **拒收，不算观测**。"""


@dataclass(frozen=True)
class FrameMeasure:
    """单帧的局部度量（确定性，可复算）。"""

    t_ms: int
    path: str
    luma: float
    dark_ratio: float        # 细节区（纵向 25%–98%）近黑像素占比
    bright_ratio: float
    bottom_edge: float       # 底部条带高频结构（屏上文字/水印的旁证）

    def to_dict(self) -> dict:
        return {"t_ms": self.t_ms, "path": self.path, "luma": self.luma,
                "dark_ratio": self.dark_ratio, "bright_ratio": self.bright_ratio,
                "bottom_edge": self.bottom_edge}


@dataclass(frozen=True)
class SegmentObservation:
    """一段画面的观测结果。``observed=False`` ⇒ **模型侧什么都没拿到**。"""

    index: int
    start_ms: int
    end_ms: int
    measures: tuple[FrameMeasure, ...] = ()
    #: ``None`` = 遮挡判定不可用（拿了不到度量）—— 不是"没遮挡"
    occluded: bool | None = None
    dark_ratio: float | None = None
    visual_description: str | None = None
    onscreen_text: str | None = None
    onscreen_text_legible: bool | None = None
    product_present: bool | None = None
    material_guess: str | None = None
    uncertainty: str | None = None
    observed: bool = False
    error: str | None = None

    @property
    def frame_paths(self) -> tuple[str, ...]:
        return tuple(m.path for m in self.measures)

    def to_dict(self) -> dict:
        return {
            "index": self.index, "start_ms": self.start_ms, "end_ms": self.end_ms,
            "occluded": self.occluded, "dark_ratio": self.dark_ratio,
            "visual_description": self.visual_description,
            "onscreen_text": self.onscreen_text,
            "onscreen_text_legible": self.onscreen_text_legible,
            "product_present": self.product_present,
            "material_guess": self.material_guess,
            "uncertainty": self.uncertainty, "observed": self.observed,
            "error": self.error,
            "frames": [m.to_dict() for m in self.measures],
        }


@dataclass(frozen=True)
class VisionResult:
    """一次视觉观测的完整结果。**status 只取 `contracts.VISION_STATUSES` 之一。**"""

    status: str
    observations: tuple[SegmentObservation, ...] = ()
    error: str | None = None
    producer_version: str | None = None
    prompt_version: str = PROMPT_VERSION
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def usable(self) -> bool:
        return contracts.vision_usable(self.status)

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "producer_version": self.producer_version,
            "prompt_version": self.prompt_version,
            "error": self.error,
            "notes": list(self.notes),
            "observations": [o.to_dict() for o in self.observations],
        }


# ------------------------------------------------------------------ 局部度量层

def grab_frame(media_path: str | Path, t_ms: int, out_path: str | Path,
               width: int = 720) -> bool:
    """抽一帧存成 png（含中文路径安全；``-ss`` 放 ``-i`` 前做快速定位）。"""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [config.FFMPEG_BIN, "-v", "error", "-y", "-ss", f"{max(0, t_ms) / 1000.0:.3f}",
           "-i", str(media_path), "-frames:v", "1", "-vf", f"scale={width}:-2", str(out)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                           encoding="utf-8", errors="ignore")
    except subprocess.TimeoutExpired:
        return False
    return r.returncode == 0 and out.exists() and out.stat().st_size > 0


def measure_image(path: str | Path) -> FrameMeasure:
    """单帧局部度量。cv2 缺失时抛 ``VisionError``（**不静默返回 0**）。"""
    try:
        import cv2
        import numpy as np
    except ImportError as exc:  # pragma: no cover - 本机已装
        raise VisionError(f"无法度量画面（缺 opencv/numpy）：{exc}") from exc

    data = np.fromfile(str(path), dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise VisionError(f"画面解码失败：{path}")
    w, h = _MEASURE_WH
    img = cv2.resize(img, (w, h))
    a = img.astype("float32")

    band = a[int(h * 0.25):int(h * 0.98), :]
    bottom = a[int(h * 0.90):, :]
    edge = float((np.abs(np.diff(bottom, axis=1)) > _EDGE_STEP).mean()) if bottom.size else 0.0
    return FrameMeasure(
        t_ms=-1, path=str(path), luma=round(float(a.mean()), 2),
        dark_ratio=round(float((band < _DARK_LUMA).mean()), 4),
        bright_ratio=round(float((a > _BRIGHT_LUMA).mean()), 4),
        bottom_edge=round(edge, 4),
    )


def detect_occlusion(measures: tuple[FrameMeasure, ...]) -> tuple[bool | None, float | None]:
    """细节区是否被大面积遮挡（**独立于模型的判据**）。

    返回 ``(occluded, dark_ratio)``；无度量时返回 ``(None, None)`` ——
    ``None`` 表示"判不了"，调用方必须把它写成 uncertainty，**不能当成"没遮挡"**。

    ⚠️ 这个函数是**故障注入点**：把它退回旧行为（永远 ``False``），
    遮挡片那条"材质不作判断"的断言必须变红。判别力靠的就是这个。
    """
    if not measures:
        return None, None
    ratio = max(m.dark_ratio for m in measures)
    return contracts.is_occluded(ratio), ratio


def _pick_times(start_ms: int, end_ms: int, n: int = FRAMES_PER_SEGMENT) -> list[int]:
    """段内取样时刻（避开首尾 10%，n=2 时取 25% / 75%）。"""
    span = max(0, end_ms - start_ms)
    if span <= 0:
        return [start_ms]
    lo, hi = start_ms + span * 0.10, end_ms - span * 0.10
    if n <= 1:
        return [int((lo + hi) / 2)]
    return [int(lo + (hi - lo) * i / (n - 1)) for i in range(n)]


# ------------------------------------------------------------------ 模型观测层

def _b64_image(path: str | Path, max_side: int = 1024) -> str:
    """读图 → 缩放 → JPEG → base64（数据最小化：只传帧，不传整条视频）。"""
    import base64
    import cv2
    import numpy as np

    img = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise VisionError(f"图片解码失败：{path}")
    h, w = img.shape[:2]
    scale = min(1.0, max_side / max(h, w))
    if scale < 1.0:
        img = cv2.resize(img, (int(w * scale), int(h * scale)))
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise VisionError("图片压缩失败")
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _default_vlm(frame_paths: list[str], prompt: str, timeout: float = VISION_TIMEOUT_S) -> dict:
    """默认观测后端：Qwen3-VL（走 ``backend/.env`` 的 key）。

    ⚠️ 自己建客户端而不是复用 ``ai.qwen_analyze_images``，只为**一个理由**：
    那个客户端的超时是默认值。这里必须**有界** —— 无界等待会把一次
    观测失败拖成"脚本跑了半小时没结果"（P3 已付过这个学费）。
    """
    from openai import OpenAI

    if not config.QWEN_API_KEY:
        raise VisionError("QWEN_API_KEY 未配置，视觉观测不可用")
    client = OpenAI(api_key=config.QWEN_API_KEY, base_url=config.QWEN_BASE_URL,
                    timeout=timeout, max_retries=1)
    content: list = [{"type": "text", "text": prompt}]
    for p in frame_paths[:4]:
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{_b64_image(p)}"}})
    resp = client.chat.completions.create(
        model=config.QWEN_VIDEO_MODEL,
        messages=[{"role": "user", "content": content}], temperature=0.0)
    text = (resp.choices[0].message.content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        s, e = text.find("{"), text.rfind("}")
        if s != -1 and e > s:
            try:
                return json.loads(text[s:e + 1])
            except json.JSONDecodeError as exc:
                raise VisionSchemaError(f"模型输出不是合法 JSON：{text[:120]}") from exc
        raise VisionSchemaError(f"模型输出不是合法 JSON：{text[:120]}")


def validate_observation(raw: object) -> dict:
    """结构校验。**不合法就抛** —— 绝不把"没答对"当成"答了空"。

    契约 §6 要求"模型结构校验"；这里把它做成硬门：缺键 / 类型不对 ⇒
    ``VisionSchemaError`` ⇒ 这一段 ``observed=False`` 并进 `unresolved`。
    """
    if not isinstance(raw, dict):
        raise VisionSchemaError(f"观测结果不是对象：{type(raw).__name__}")
    required = {"visual_description": str, "onscreen_text": str,
                "product_present": bool}
    for key, typ in required.items():
        if key not in raw:
            raise VisionSchemaError(f"缺字段 {key}")
        if not isinstance(raw[key], typ):
            raise VisionSchemaError(f"字段 {key} 类型应为 {typ.__name__}，实为 {type(raw[key]).__name__}")
    leg = raw.get("onscreen_text_legible")
    if leg is not None and not isinstance(leg, bool):
        raise VisionSchemaError("onscreen_text_legible 应为布尔")
    material = raw.get("product_material_guess")
    if material is not None and not isinstance(material, str):
        raise VisionSchemaError("product_material_guess 应为字符串")
    unc = raw.get("uncertainty")
    if unc is not None and not isinstance(unc, str):
        raise VisionSchemaError("uncertainty 应为字符串")
    return {
        "visual_description": raw["visual_description"].strip(),
        "onscreen_text": raw["onscreen_text"].strip(),
        "onscreen_text_legible": leg,
        "product_present": raw["product_present"],
        "material_guess": (material or "").strip() or None,
        "uncertainty": (unc or "").strip() or None,
    }


def observe_segments(media_path: str | Path, spans: list[tuple[int, int]], *,
                     frames_dir: str | Path, vlm_fn=None,
                     use_vlm: bool = True,
                     frame_width: int = 720) -> VisionResult:
    """对每个 ``(start_ms, end_ms)`` 段做"局部度量 + 模型观测"。

    **局部层永远跑**（除非 ffmpeg 抽帧失败）；模型层可关、可注入、可失败。
    ``vlm_fn(frame_paths, prompt) -> dict`` 是注入点。
    """
    frames_dir = Path(frames_dir)
    obs: list[SegmentObservation] = []
    vlm = vlm_fn or _default_vlm
    model_version = config.QWEN_VIDEO_MODEL if use_vlm else None

    if use_vlm and not config.QWEN_API_KEY:
        return VisionResult(status="UNAVAILABLE", error="QWEN_API_KEY 未配置",
                            producer_version=None,
                            notes=("视觉观测未执行（不可用）—— 不等于'画面里没有东西'",))

    failed = 0
    for i, (start, end) in enumerate(spans):
        measures: list[FrameMeasure] = []
        for t in _pick_times(start, end):
            out = frames_dir / f"seg{i:02d}_{t}ms.png"
            if grab_frame(media_path, t, out, width=frame_width):
                try:
                    m = measure_image(out)
                    measures.append(FrameMeasure(
                        t_ms=t, path=str(out), luma=m.luma, dark_ratio=m.dark_ratio,
                        bright_ratio=m.bright_ratio, bottom_edge=m.bottom_edge))
                except VisionError:
                    pass
        mt = tuple(measures)
        occluded, dark_ratio = detect_occlusion(mt)

        if not use_vlm:
            obs.append(SegmentObservation(index=i, start_ms=start, end_ms=end,
                                          measures=mt, occluded=occluded,
                                          dark_ratio=dark_ratio, observed=False,
                                          error="视觉观测未启用"))
            continue

        try:
            raw = vlm([m.path for m in mt], _VLM_PROMPT)
            fields = validate_observation(raw)
            obs.append(SegmentObservation(
                index=i, start_ms=start, end_ms=end, measures=mt, occluded=occluded,
                dark_ratio=dark_ratio, observed=True, **fields))
        except Exception as exc:  # noqa: BLE001 —— 单段失败不拖垮整条时间线
            failed += 1
            obs.append(SegmentObservation(
                index=i, start_ms=start, end_ms=end, measures=mt, occluded=occluded,
                dark_ratio=dark_ratio, observed=False,
                error=f"{type(exc).__name__}: {str(exc)[:200]}"))

    n = len(obs)
    if not use_vlm:
        status = "UNAVAILABLE"
    elif failed == 0 and n:
        status = "OK"
    elif failed < n:
        status = "PARTIAL"
    else:
        status = "FAILED"
    notes = []
    if not use_vlm:
        notes.append("视觉观测未启用（本地度量仍已产出）—— 不等于'画面里没有东西'")
    elif failed:
        notes.append(f"{failed}/{n} 段未取得观测（已逐条记入 unresolved，**不计入任何共性判断**）")
    if status == "FAILED":
        notes.append("视觉观测器整体失败 —— 这份拆解的画面侧是空的，不得当作'画面里没有东西'")
    first_err = next((o.error for o in obs if o.error), None)
    return VisionResult(status=status, observations=tuple(obs),
                        error=(first_err if status == "FAILED" else None),
                        producer_version=model_version, notes=tuple(notes))
