"""打标工作台提示机制（PRD A3：三来源）。

P0: ①信号启发式 ②标签联动   P2: ③知识库驱动（预留扩展点）
返回结构: [{layer, tag, reason, strength}]  strength: 强/中/弱
"""
from ..models import Knowledge


# ---------------------------------------------------------------- 标签联动规则
_LINK_RULES = [
    # (触发标签, [建议标签], [reason])
    ("上身上手效果",        ["人货同框"], "勾选上身上手 → 是否同时人货同框（配饰最强转化结构）"),
    ("口播讲解",            ["上身上手效果", "皮质/材质质感"], "口播场景建议补展示动作与卖点"),
    ("细节特写(针脚logo表盘)", ["工艺做工", "皮质/材质质感"], "特写镜头通常对应工艺/材质卖点"),
    ("开箱",                ["价格价值展示"], "开箱后通常跟价格价值展示"),
    ("搭配展示",            ["搭配百搭度"], "搭配展示对应百搭度卖点"),
    ("通勤场景演绎",        ["生活场景(办公室/通勤/家)"], "场景演绎建议补生活场景标签"),
    ("材质对比",            ["皮质/材质质感"], "材质对比强化材质卖点"),
]


def hints_for_asset(asset, db) -> list[dict]:
    """生成打标提示。asset 需带已打标签（含草稿态）。"""
    hints: list[dict] = []
    current: dict = asset.tags or {}

    # ---------------- 来源1：信号启发式 ----------------
    b = set(current.get("B", []))
    if "有人脸" in b and "有人声" in b:
        hints.append({"layer": "D", "tag": "上身上手效果",
                      "reason": "人脸+人声：优先补标'上身上手效果'（配饰核心展示）", "strength": "强"})
    if "有人声" in b:
        hints.append({"layer": "D", "tag": "口播讲解",
                      "reason": "检测到人声：是否口播讲解类素材", "strength": "中"})
    if "无人脸" in b and asset.duration and asset.duration <= 10:
        hints.append({"layer": "D", "tag": "细节特写(针脚logo表盘)",
                      "reason": "短素材无人脸：大概率细节特写", "strength": "中"})
    if "无人脸" in b and asset.duration and asset.duration > 30:
        hints.append({"layer": "D", "tag": "通勤场景演绎",
                      "reason": "长素材无人脸：可能是场景演绎", "strength": "弱"})

    # ---------------- 来源2：标签联动 ----------------
    all_cur = set()
    for v in current.values():
        all_cur.update(v)
    for trigger, targets, reason in _LINK_RULES:
        if trigger in all_cur:
            for t in targets:
                hints.append({"layer": "C" if t in ("人货同框",) else "D",
                              "tag": t, "reason": reason, "strength": "中"})

    # ---------------- 来源3：知识库驱动（P2，预留） ----------------
    for k in db.query(Knowledge).filter(Knowledge.status.in_(["实验", "定型"]),
                                        Knowledge.kind == "素材偏好").limit(3):
        scope = k.scope or {}
        if scope.get("dimension") == "material_tags" and scope.get("good"):
            hints.append({"layer": "D", "tag": scope["good"],
                          "reason": f"历史表现好：{k.finding[:40]}", "strength": "中"})

    # 去重（已打上的标签不再提示）
    out, seen = [], set()
    for h in hints:
        key = (h["layer"], h["tag"])
        if key in seen or h["tag"] in all_cur:
            continue
        seen.add(key)
        out.append(h)
    return out
