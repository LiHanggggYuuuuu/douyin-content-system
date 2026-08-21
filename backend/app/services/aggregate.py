"""爆款聚合服务（环节②：批量拆解 → 统计共性 → 模板候选）。

PRD 门槛：≥10 条有效拆解才生成模板候选（带置信度）；<10 条只出"结构观察"。
置信度 = DeepSeek 结构判断 × 样本量校准（避免单条偶然性）。
方法论：运行时加载 video-breakdown skill（批量聚合统计部分）。

剪辑配方（PRD：模板参数=统计共性，非主观经验）：从 N 条拆解里统计
转场/滤镜/入场动画/字幕动画/特效/BGM 的共性，产出 params.form 配方，
名字严格约束为 capcut-mate 真实枚举名（免费精选候选），保证成片引擎可解析。
"""
from . import ai, skills

_MIN_SAMPLES = 10  # 模板候选生成门槛（PRD 定版）

# 配方候选（精选免费、适合男士配饰的，运行时校验枚举真实存在）
_RECIPE_CANDIDATES = {
    "transition": ["叠化", "分割", "吸入", "上移", "下移", "右移", "左移",
                   "向右擦除", "向左擦除", "叠加", "中心旋转", "模糊", "闪白", "放大"],
    "filter": ["自然", "清晰", "亮肤", "书意", "似锦", "亢奋", "低保真", "亮夏", "仲夏绿光"],
    "video_intro": ["动感放大", "动感缩小", "向上滑动", "向下滑动", "向右滑动",
                    "向左滑动", "Kira游动"],
    "subtitle_intro": ["冲屏位移", "向上滑动", "向上擦除", "右上弹入", "向下滑动",
                       "变色输入", "卡拉OK"],
    "video_effect": ["BOOM", "X", "主体冲破屏幕", "光环_I", "crash"],
}


def _validated_candidates() -> dict:
    """校验候选名在 capcut-mate 枚举里真实存在且免费，返回有效候选清单。"""
    from .jianying_draft import (
        TransitionType, FilterType, IntroType, TextIntro,
        VideoSceneEffectType, VideoCharacterEffectType,
    )
    mapping = {
        "transition": (TransitionType,),
        "filter": (FilterType,),
        "video_intro": (IntroType,),
        "subtitle_intro": (TextIntro,),
        "video_effect": (VideoSceneEffectType, VideoCharacterEffectType),
    }
    out = {}
    for key, names in _RECIPE_CANDIDATES.items():
        valid = []
        for n in names:
            for cls in mapping[key]:
                try:
                    m = cls.from_name(n)
                    if m is not None and not m.value.is_vip:
                        valid.append(n)
                        break
                except Exception:
                    continue
        out[key] = valid
    return out


def _confidence_calibrate(model_conf: float, n: int) -> float:
    """样本量校准：仅在 ≥10 条（模板候选）时调用，样本越多置信度小幅上浮，封顶 0.97。"""
    bonus = min(0.1, max(0, n - 10) * 0.01)
    return round(min(0.97, model_conf + bonus), 2)


def _methodology() -> str:
    """聚合的方法论：video-breakdown skill（批量聚合统计 + 模板候选依据）。"""
    return skills.load_skill("video-breakdown", "")


def aggregate_breakdowns(breakdowns: list[dict], sample_count: int) -> dict:
    """聚合 N 条拆解 → {mode, result}。mode: template(≥10) | observation(<10)。"""
    if not breakdowns:
        return {"mode": "observation", "result": {"note": "无有效拆解"}}

    method = _methodology()
    if sample_count < _MIN_SAMPLES:
        # 结构观察模式：只出共性观察，不生成模板
        prompt = _observation_prompt(sample_count, method)
        out = ai.deepseek_chat(
            [{"role": "user", "content": prompt + "\n\n拆解数据(JSON数组):\n" + _json_dumps(breakdowns)}],
            json_mode=True, temperature=0.2,
        )
        return {"mode": "observation", "result": out}

    prompt = _template_prompt(sample_count, method, _validated_candidates())
    out = ai.deepseek_chat(
        [{"role": "user", "content": prompt + "\n\n拆解数据(JSON数组):\n" + _json_dumps(breakdowns)}],
        json_mode=True, temperature=0.2,
    )
    # 置信度校准 + 样本数回填
    out["sample_count"] = sample_count
    out["confidence"] = _confidence_calibrate(float(out.get("confidence", 0.6)), sample_count)
    return {"mode": "template", "result": out}


def _observation_prompt(n: int, method: str = "") -> str:
    task = f"""你是抖音爆款结构分析师（男士配饰赛道）。以下有 {n} 条爆款视频的拆解结果。
样本量不足 10 条，**不要生成模板**，只输出结构化"共性观察"：
输出 JSON：
{{
  "type_distribution": {{"口播": 3, "展示": 2}},
  "common_hooks": ["出现频率最高的钩子类型，带出现次数"],
  "common_structure": ["常见段落顺序"],
  "note": "样本不足，需补充同类爆款",
  "next_step": "建议再补充几条同类爆款后再生成模板"
}}"""
    if method:
        return f"{method}\n\n---\n\n{task}"
    return task


def _template_prompt(n: int, method: str = "", candidates: dict | None = None) -> str:
    candidates = candidates or {}
    cand_text = ""
    if candidates:
        lines = []
        labels = {"transition": "段间转场", "filter": "滤镜", "video_intro": "素材入场动画",
                  "subtitle_intro": "字幕入场动画", "video_effect": "强调特效"}
        for key, names in candidates.items():
            if names:
                lines.append(f"  {labels.get(key, key)}候选（只能从中选，未观察到就填空串）: {', '.join(names)}")
        cand_text = "\n".join(lines)

    task = f"""你是抖音爆款模板提炼师（男士配饰赛道）。以下是 {n} 条爆款视频的拆解结果（JSON 数组）。
请统计共性，提炼 1 个可复制的"模板候选"（不要多，聚焦最显著的那条主路径）。

【剪辑配方统计规则】
- params.form 里的 transition/filter/video_intro/subtitle_intro/video_effect 必须基于拆解数据的共性统计（多数视频都用），不是你的主观偏好
- 候选名严格从下面清单选（这是剪映素材的真实名称，选错会导致成片无法应用）：
{cand_text}
- 如果拆解数据里没有足够的剪辑手法信息（如未拆解出转场），对应字段填空串 ""
- hook_subtitle_intro 是钩子段字幕的强调动画（比 subtitle_intro 更抢眼）

输出 JSON：
{{
  "name": "模板名（如：口播+细节特写双钩子）",
  "category": "男士配饰",
  "structure": [{{"start": "0-3s", "segment": "钩子", "content": "段落做什么"}}],
  "target_duration": 21.5,
  "aspect_ratio": "9:16",
  "subtitle_style": {{"position": "中下", "size": "大", "style": "描边加粗"}},
  "params": {{
    "form": {{
      "节奏": "快",
      "bgm": "动感",
      "transition": "叠化",
      "filter": "自然",
      "video_intro": "动感放大",
      "subtitle_intro": "向上滑动",
      "hook_subtitle_intro": "冲屏位移",
      "video_effect": "BOOM",
      "口播展示分流": "前口播后展示"
    }},
    "material_tags": ["细节特写(针脚logo表盘)", "上身上手效果"]
  }},
  "confidence": 0.8,
  "evidence": "共性依据：13/15条都有细节特写钩子、11/15条用叠化转场…"
}}"""
    if method:
        return f"{method}\n\n---\n\n{task}"
    return task


def _json_dumps(data) -> str:
    import json
    return json.dumps(data, ensure_ascii=False)
