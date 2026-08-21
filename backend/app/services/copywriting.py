"""发布文案辅助（P1-5）：成片 → DeepSeek 生成标题/话题/首评建议。

合规：仅产出建议文案，不代发；用户手动发布时选用。
"""
from . import ai


def generate_copywriting(template_name: str, material_tags: list[str],
                         segment_labels: list[str] | None = None) -> dict:
    """生成发布文案 {title, topics, first_comment}。失败返回空建议。"""
    tags_str = "、".join(material_tags) if material_tags else "（无标签）"
    seg_str = "、".join(segment_labels) if segment_labels else "（无段落信息）"
    prompt = (
        "你是抖音男士配饰账号的运营助手。为下面这条成片生成发布文案：\n"
        f"模板：{template_name}\n"
        f"素材标签：{tags_str}\n"
        f"段落结构：{seg_str}\n"
        "请生成（遵守抖音规范，不夸大功效、不用极限词、不承诺效果）：\n"
        "1. 标题：3-5 个候选，每个 15 字内，突出卖点/场景/反差\n"
        "2. 话题：3-5 个，带 # 号\n"
        "3. 首评：1 条引导互动的评论（提问式/悬念式）\n"
        '输出 JSON：{"titles": ["..."], "topics": ["#..."], "first_comment": "..."}'
    )
    try:
        out = ai.deepseek_chat([{"role": "user", "content": prompt}], json_mode=True, temperature=0.5)
    except Exception:
        return {"titles": [], "topics": [], "first_comment": ""}
    out.setdefault("titles", [])
    out.setdefault("topics", [])
    out.setdefault("first_comment", "")
    return out
