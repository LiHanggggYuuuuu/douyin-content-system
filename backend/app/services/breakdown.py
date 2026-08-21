"""爆款视频拆解服务（环节②核心）。

方法论：.workbuddy/skills/video-breakdown（五步：样本筛选→类型判断→视角拆解→
核心vs装饰分层→可复制结构总结）。执行器：Qwen3-VL-Flash 抽帧多图理解。
输出为动态 JSON（因视频而异，不套固定字段）。
"""
import json
from pathlib import Path

from ..models import ViralVideo
from . import ai, probe, skills

# 硬编码 prompt 仅作 fallback（skill 缺失/读取失败时降级，保证不回归）
_BREAKDOWN_PROMPT_FALLBACK = """你是资深抖音短视频拉片师（男士配饰赛道）。对下面这条爆款视频的抽帧做专业拆解。

【拆解原则】
- 先判断类型再决定看什么：口播/展示(产品)/剧情/测评/教程/情绪 六型；混合型按主导定主拆法
- 拆解不是填表：每类视频重点不同，时间轴只标关键节点，不要机械分秒
- 核心要素（必须复刻）与装饰要素（可替换）严格分离
- 全部基于画面证据，不确定的标注置信度

【输出 JSON（严格按此结构，无匹配项给空数组/空串，不要编造）】
{
  "video_type": "口播|展示|剧情|测评|教程|情绪",
  "type_reason": "判断依据（30字内）",
  "timeline": [{"start": "0-3s", "segment": "钩子|铺垫|产品展示|价格|转化", "content": "该段在做什么（30字内）"}],
  "hook": {"type": "提问式|利益点|反差|场景代入|其它", "text": "钩子话术或画面动作", "duration": "0-3s"},
  "emotion": {"peak": "情绪最高点在哪一段", "curve": "情绪曲线描述（30字内）"},
  "shots": [{"time": "0-2s", "shot": "特写|中景|全景|空镜", "subject": "产品|人物|人货同框", "note": "镜头作用"}],
  "audio_visual": {"bgm": "BGM风格", "subtitles": "字幕样式/有无", "pace": "节奏（快/中/慢）"},
  "editing": {
    "transitions": ["叠化|硬切|分割|吸入|上移|下移|擦除|放大|闪白 中实际观察到的"],
    "filter": "自然|清晰|暖调|冷调|无",
    "intro_animation": "放大进入|上滑|下滑|无",
    "subtitle_animation": "冲屏|上滑|擦除|无"
  },
  "conversion": {"call_to_action": "引导动作（关注/评论/小黄车）", "price_moment": "价格出现时机"},
  "core_elements": ["必须复刻的核心要素，3-5条"],
  "decorative_elements": ["可替换的装饰要素，2-4条"],
  "replicable_summary": "一句话：这条视频可复制的结构是…",
  "engagement": {"likes": null, "comments": null, "shares": null}
}"""

_TASK_INSTRUCTION = """请严格遵循上面的方法论，对下面这条爆款视频的抽帧做专业拆解。
输出 JSON（只含该方法论要求且实际观察到的字段，无匹配项给空数组/空串，不要编造）。
其中 engagement 字段：若画面中直接出现该视频的点赞/评论/分享数字（如数据截图、评论区画面），
如实提取为数字；无证据则保持 null，绝不猜测。"""


def _build_prompt() -> str:
    """组装拆解 prompt = video-breakdown skill 方法论 + 任务指令；skill 缺失时降级硬编码。"""
    method = skills.load_skill("video-breakdown", "")
    if method:
        return f"{method}\n\n---\n\n{_TASK_INSTRUCTION}"
    return _BREAKDOWN_PROMPT_FALLBACK


def run_breakdown(v: ViralVideo) -> dict:
    """拆解单条爆款视频，返回结构化 JSON。失败抛 RuntimeError。"""
    if not v.local_path or not Path(v.local_path).exists():
        raise RuntimeError("爆款视频本地文件缺失，无法拆解")
    frames = probe.extract_frames(v.local_path, 6)
    if not frames:
        raise RuntimeError("视频抽帧失败")
    out = ai.qwen_analyze_images(frames, _build_prompt(), temperature=0.2)
    # 兜底校验必填字段
    out.setdefault("video_type", "未知")
    out.setdefault("timeline", [])
    out.setdefault("core_elements", [])
    out.setdefault("decorative_elements", [])
    out.setdefault("replicable_summary", "")
    out.setdefault("engagement", {})
    # 元数据回填（G-7）：拆解结果中的互动数字 → 结构化字段（尽力而为，无证据不编造）
    eng = out.get("engagement") or {}
    meta = {}
    if isinstance(eng, dict):
        for src, dst in (("likes", "likes"), ("comments", "comments"), ("shares", "shares")):
            val = eng.get(src)
            if isinstance(val, (int, float)) and val > 0:
                meta[dst] = int(val)
    out["_engagement_meta"] = meta
    return out


def breakdown_prompt() -> str:
    """供前端展示/调试用。"""
    return _build_prompt()
