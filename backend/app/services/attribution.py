"""环节⑥归因分析服务：已发布成片 + 指标 → DeepSeek 对比 → 结论（analyses 表）。

防自催眠（PRD 原则）：置信门控（每组样本 ≥5 才出结论）、描述性而非因果性、
人工可回滚（知识 status=候选 未人工确认不参与决策）。
方法论：运行时加载 data-analysis skill（归因判断）+ strategy skill（沉淀判断）。
"""
from ..models import Asset, Metrics, Template, VideoOut
from . import ai, skills

import logging

logger = logging.getLogger(__name__)

CONFIDENCE_GATE = 5  # 公共常量：每组样本 ≥5 才出归因结论（PRD E4 防自催眠）
TIME_GATE = 20  # 时间维度归因门槛更高（PRD D3：时间窗口 N≥20）


def collect_time_grouped(video_outs: list[VideoOut], metrics_map: dict[int, list[Metrics]]) -> list[dict]:
    """按发布时段分组统计赞播比（时间维度归因，PRD D3）。"""
    buckets: dict[str, dict] = {
        "早间(6-11)": {"n": 0, "rates": []},
        "午间(11-14)": {"n": 0, "rates": []},
        "下午(14-18)": {"n": 0, "rates": []},
        "晚间(18-24)": {"n": 0, "rates": []},
        "深夜(0-6)": {"n": 0, "rates": []},
    }

    def bucket_of(hour: int) -> str:
        if 6 <= hour < 11:
            return "早间(6-11)"
        if 11 <= hour < 14:
            return "午间(11-14)"
        if 14 <= hour < 18:
            return "下午(14-18)"
        if 18 <= hour < 24:
            return "晚间(18-24)"
        return "深夜(0-6)"

    for v in video_outs:
        if v.publish_time is None:
            continue
        bucket = buckets[bucket_of(v.publish_time.hour)]
        for m in metrics_map.get(v.id, []):
            if m.is_invested or not m.play or m.play <= 0:
                continue
            bucket["n"] += 1
            bucket["rates"].append(m.like / m.play)
    out = []
    for name, b in buckets.items():
        if b["rates"]:
            out.append({
                "bucket": name,
                "n": b["n"],
                "avg_like_play_ratio": round(sum(b["rates"]) / len(b["rates"]), 4),
            })
    return out


def collect_grouped(video_outs: list[VideoOut], metrics_map: dict[int, list[Metrics]]) -> list[dict]:
    """按模板分组统计指标（排除投流样本，PRD D2）。"""
    groups: dict[int, dict] = {}
    for v in video_outs:
        ms = metrics_map.get(v.id, [])
        if not ms:
            continue
        tpl = groups.setdefault(v.template_id or 0, {"template_id": v.template_id,
                                                      "n": 0, "excluded": 0,
                                                      "plays": [], "likes": [],
                                                      "comments": [], "shares": [], "rates": []})
        for m in ms:
            if m.is_invested:
                tpl["excluded"] += 1
                continue  # 投流样本排除，避免高播放污染赞播比（PRD 8 风险表）
            tpl["n"] += 1
            tpl["plays"].append(m.play)
            tpl["likes"].append(m.like)
            tpl["comments"].append(m.comment)
            tpl["shares"].append(m.share)
            if m.play and m.play > 0:
                tpl["rates"].append(m.like / m.play)
    groups_out = []
    for g in groups.values():
        if not g["plays"]:
            continue
        groups_out.append({
            "template_id": g["template_id"],
            "n": g["n"],
            "excluded": g["excluded"],
            "avg_play": round(sum(g["plays"]) / len(g["plays"]), 1),
            "avg_like": round(sum(g["likes"]) / len(g["likes"]), 1),
            "avg_comment": round(sum(g["comments"]) / len(g["comments"]), 1),
            "avg_share": round(sum(g["shares"]) / len(g["shares"]), 1),
            "like_play_ratio": round(sum(g["rates"]) / len(g["rates"]), 4) if g["rates"] else 0,
        })
    return groups_out


def collect_video_diagnostics(video_outs: list[VideoOut], metrics_map: dict[int, list[Metrics]],
                              template_avg: dict[int, float]) -> list[dict]:
    """单视频诊断（P2-1 第四维度）：每条成片的指标 + 与模板均值对比，标记异常。

    数据流：每条成片 → 指标聚合（排除投流）→ 赞播比/完播率 → 与所属模板均值对比。
    返回按赞播比倒序的列表，verdict 标记 高于/低于模板均值。
    """
    out = []
    for v in video_outs:
        ms = metrics_map.get(v.id, [])
        if not ms:
            continue
        valid = [m for m in ms if not m.is_invested]
        rates = [m.like / m.play for m in valid if m.play and m.play > 0]
        if not rates:
            continue
        avg_rate = sum(rates) / len(rates)
        avg_play = sum(m.play for m in valid) / len(valid) if valid else 0
        completions = [m.completion_rate for m in valid if m.completion_rate is not None]
        avg_completion = sum(completions) / len(completions) if completions else None
        tpl_avg = template_avg.get(v.template_id)
        verdict = "正常"
        if tpl_avg and tpl_avg > 0:
            ratio = avg_rate / tpl_avg
            if ratio < 0.5:
                verdict = "低于模板均值"
            elif ratio > 1.5:
                verdict = "高于模板均值"
        out.append({
            "video_out_id": v.id,
            "template_id": v.template_id,
            "n": len(valid),
            "avg_play": round(avg_play, 1),
            "like_play_ratio": round(avg_rate, 4),
            "template_avg_ratio": tpl_avg,
            "completion_rate": round(avg_completion, 4) if avg_completion is not None else None,
            "verdict": verdict,
        })
    out.sort(key=lambda x: -x["like_play_ratio"])
    return out


def collect_material_tags(video_outs: list[VideoOut], metrics_map: dict[int, list[Metrics]],
                          assets_map: dict[int, Asset]) -> dict[str, dict]:
    """按素材 D 层标签分组统计赞播比（P0-2：素材偏好知识的输入）。

    数据流：成片赞播比 → 该成片用到的素材 → 素材的 D 层标签 → 按标签聚合。
    排除投流样本。返回 {标签: {n, avg_like_play_ratio}}。
    """
    tag_stats: dict[str, dict] = {}
    for v in video_outs:
        ms = metrics_map.get(v.id, [])
        rates = [m.like / m.play for m in ms if m.play and m.play > 0 and not m.is_invested]
        if not rates:
            continue
        avg_rate = sum(rates) / len(rates)
        for aid in (v.asset_ids or []):
            a = assets_map.get(aid)
            if a is None:
                continue
            for tag in (a.tags or {}).get("D", []) + (a.tags or {}).get("C", []):
                s = tag_stats.setdefault(tag, {"n": 0, "rates": []})
                s["n"] += 1
                s["rates"].append(avg_rate)
    out = {}
    for tag, s in tag_stats.items():
        out[tag] = {"n": s["n"], "avg_like_play_ratio": round(sum(s["rates"]) / len(s["rates"]), 4)}
    return out


def run_attribution(groups: list[dict], template_names: dict[int, str]) -> dict:
    """DeepSeek 对比归因 → {conclusion, caveats, confidence}。样本不足返回观察。"""
    if not groups:
        return {"conclusion": "无有效数据", "caveats": ["没有任何带指标的成片"], "confidence": "低"}

    named = [{"template": template_names.get(g["template_id"], f"模板{g['template_id']}"), **g}
             for g in groups]
    min_n = min(g["n"] for g in groups)
    if min_n < CONFIDENCE_GATE:
        logger.warning("归因门控拦截 | 最少组样本 %d < 门槛 %d，仅归档不沉淀", min_n, CONFIDENCE_GATE)
        return {
            "conclusion": f"样本不足（最少组仅 {min_n} 条，门槛 {CONFIDENCE_GATE}），仅作参考不沉淀知识",
            "caveats": [f"置信门控：每组需 ≥{CONFIDENCE_GATE} 条，当前最少 {min_n} 条"],
            "confidence": "低",
        }

    task = (
        "以下为不同模板的成片发布数据对比：\n"
        + str(named) +
        "\n请回答：\n"
        "1. 哪个模板表现最好？依据是什么（赞播比/互动率）？\n"
        "2. 表现差异可能的结构原因（钩子/节奏/选材）？\n"
        "3. 给出一条可执行建议。\n"
        "输出 JSON：{\"conclusion\": \"150字内\", \"caveats\": [\"限制条件\"], \"confidence\": \"高|中|低\"}"
    )
    method = skills.load_skill("data-analysis", "")
    prompt = f"{method}\n\n---\n\n{task}" if method else task
    out = ai.deepseek_chat([{"role": "user", "content": prompt}], json_mode=True, temperature=0.2)
    return out


def template_metric_scores(groups: list[dict]) -> dict[int, float]:
    """模板表现分（赞播比归一化 0~1，用于决策参数/选材加权）。"""
    ratios = {g["template_id"]: g["like_play_ratio"] for g in groups}
    if not ratios:
        return {}
    mx = max(ratios.values()) or 1
    return {tid: round(r / mx, 3) for tid, r in ratios.items()}
