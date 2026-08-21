"""A/B 层自动打标 + 素材状态机推进。

状态机: uploading → auto_tagged → (人工打标后) → ready
A 层直入库（零误差）；B 层高置信直入库，低置信写入 C 层"AI建议"待确认。
C 层建议：配置 QWEN_API_KEY 时走 Qwen3-VL 视觉理解（PRD P0），否则降级信号启发式。
"""
from ..models import Asset
from . import ai, probe, vision


def ai_suggest_c_layer(asset: Asset) -> list[dict]:
    """Qwen3-VL-Flash 视觉理解生成 C 层镜头建议（景别/画面主体）。"""
    try:
        frames = probe.extract_frames(asset.file_path, 3)
        if not frames:
            return []
        prompt = (
            "你是男士配饰短视频素材的打标助手。分析这组抽帧，判断：\n"
            "1. 景别：特写/中景/全景/空镜（选 1-2 个）\n"
            "2. 画面主体：产品主导/人物主导/人货同框（选 1 个）\n"
            "输出 JSON：{\"shot\": [\"...\"], \"subject\": \"...\", \"confidence\": {\"shot\": 0~1, \"subject\": 0~1}}"
        )
        out = ai.qwen_analyze_images(frames, prompt)
        suggests = []
        seen = set()
        for s in out.get("shot", []):
            if s and s not in seen:
                seen.add(s)
                suggests.append({"layer": "C", "name": s, "confidence": out.get("confidence", {}).get("shot", 0.5),
                                 "source": "AI建议", "reason": "Qwen3-VL 视觉理解"})
        subj = out.get("subject")
        if subj:
            suggests.append({"layer": "C", "name": subj, "confidence": out.get("confidence", {}).get("subject", 0.5),
                             "source": "AI建议", "reason": "Qwen3-VL 视觉理解"})
        return suggests
    except Exception:
        return []


def run_auto_tag(asset: Asset) -> dict:
    """对已落盘的素材执行自动打标，推进状态，返回打标明细。"""
    meta = probe.probe_metadata(asset.file_path)
    asset.duration = meta["duration"]
    asset.width = meta["width"]
    asset.height = meta["height"]
    asset.fps = meta["fps"]
    asset.bitrate_kbps = meta["bitrate_kbps"]
    asset.file_size = meta["file_size"]
    asset.has_audio = meta["has_audio"]
    asset.aspect_ratio = meta["aspect_ratio"]

    tags: dict[str, list[str]] = {"A": [], "B": [], "C": [], "D": [], "E": []}

    # ---- A 层（零误差直入库）----
    d = meta["duration"]
    if d <= 10:
        tags["A"].append("时长≤10s")
    elif d <= 30:
        tags["A"].append("时长10-30s")
    elif d <= 60:
        tags["A"].append("时长30-60s")
    else:
        tags["A"].append("时长>60s")
    if meta["aspect_ratio"] == "9:16":
        tags["A"].append("竖屏9:16")
    elif meta["aspect_ratio"] == "16:9":
        tags["A"].append("横屏16:9")
    elif meta["aspect_ratio"] == "1:1":
        tags["A"].append("方形1:1")
    tags["A"].append("高清1080p+" if max(meta["width"], meta["height"]) >= 1080 else "标清<1080p")
    if meta["bitrate_kbps"] >= 4000:
        tags["A"].append("高码率")
    elif meta["bitrate_kbps"] >= 1500:
        tags["A"].append("中码率")
    else:
        tags["A"].append("低码率")
    tags["A"].append("标准帧率30fps" if meta["fps"] and meta["fps"] < 50 else "高帧率60fps")

    # ---- B 层信号（置信分级）----
    ai_suggest: list[dict] = []   # 低置信信号，进 C 层 AI 建议区

    if not meta["has_audio"]:
        tags["B"].append("无人声")          # 高置信直入库
    else:
        aud = probe.audio_signal(asset.file_path)
        mean = aud.get("mean_volume_db")
        if mean is not None and mean < -45:
            tags["B"].append("无人声")      # 近乎静音
        else:
            ai_suggest.append({"layer": "B", "name": "有人声", "confidence": 0.75,
                               "source": "自动", "reason": "检测到音频能量，无法排除纯BGM"})

    face = vision.detect_face(asset.file_path, "")
    if face is None:
        ai_suggest.append({"layer": "B", "name": "有人脸", "confidence": 0.5,
                           "source": "自动", "reason": "本地人脸模型未配置，请人工确认"})
    elif face["has_face"]:
        tags["B"].append("有人脸")          # ≥2 帧命中，直入库
    else:
        tags["B"].append("无人脸")
        ai_suggest.append({"layer": "B", "name": "有人脸", "confidence": 0.5,
                           "source": "自动", "reason": "多帧未检出人脸，可能漏检"})

    freeze = probe.freeze_signal(asset.file_path)
    fc = freeze.get("freeze_count", 0)
    if fc == 0:
        tags["B"].append("画面稳定")
    elif fc <= 2:
        tags["B"].append("画面一般")
    else:
        tags["B"].append("画面抖动")

    # ---- 信号启发式 → C 层镜头建议（供人工确认）----
    has_face = "有人脸" in tags["B"] or any(s["name"] == "有人脸" for s in ai_suggest)
    has_voice = "有人声" in tags["B"] or any(s["name"] == "有人声" for s in ai_suggest)

    if ai.qwen_available():
        # P0：Qwen3-VL 视觉理解建议优先；失败自动降级启发式
        ai_c = ai_suggest_c_layer(asset)
        ai_suggest.extend(ai_c)
        if ai_c:
            ai_suggest.append({"layer": "B", "name": "有人脸", "confidence": 0.5,
                               "source": "自动", "reason": "视觉模型建议已生成，人脸请人工确认"})

    # 启发式仅兜底：AI 无 C 层建议时使用（避免与视觉结论冲突）
    if not any(s["layer"] == "C" for s in ai_suggest):
        if has_face and has_voice:
            ai_suggest.append({"layer": "C", "name": "人货同框", "confidence": 0.7,
                               "source": "启发式", "reason": "人脸+人声：口播场景，大概率人货同框"})
            ai_suggest.append({"layer": "C", "name": "中景", "confidence": 0.6,
                               "source": "启发式", "reason": "口播场景常见中景"})
        elif has_face:
            ai_suggest.append({"layer": "C", "name": "人物主导", "confidence": 0.7,
                               "source": "启发式", "reason": "有人脸无口播：人物主导的展示"})
        else:
            ai_suggest.append({"layer": "C", "name": "产品主导", "confidence": 0.8,
                               "source": "启发式", "reason": "无人脸：纯产品展示"})
            if d <= 10:
                ai_suggest.append({"layer": "C", "name": "特写", "confidence": 0.65,
                                   "source": "启发式", "reason": "短素材无人脸：大概率特写镜头"})
            elif d > 30:
                ai_suggest.append({"layer": "C", "name": "全景", "confidence": 0.5,
                                   "source": "启发式", "reason": "长素材无人脸：可能是场景演绎"})

    asset.tags = tags
    # AI 建议存 C 层占位（人工未确认前不参与就绪检索）
    c_names = [t["name"] for t in ai_suggest if t["layer"] == "C"]
    asset.tags["C"] = [n for n in c_names if n not in asset.tags["C"]]

    asset.status = "auto_tagged"   # 自动打标完成，等待人工

    return {
        "meta": meta,
        "a_tags": tags["A"],
        "b_tags": tags["B"],
        "ai_suggest": ai_suggest,
    }
