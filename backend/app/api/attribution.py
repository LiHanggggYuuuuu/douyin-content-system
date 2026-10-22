"""环节⑥归因/知识 API：触发归因分析 → analyses 落库 → 知识沉淀 → 决策参数。"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Analysis, Asset, Metrics, Template, VideoOut
from ..services import attribution, knowledge

router = APIRouter(prefix="/api/attribution", tags=["attribution"])


@router.post("/run")
def run_attribution(db: Session = Depends(get_db)):
    """对已发布成片的指标做归因分析，沉淀知识 + 更新决策参数。"""
    # 到期知识：**只报不改**（L-03「到期标记待复核，不因时间衰减就宣称事实变假」）。
    # 改造前这里调 `auto_expire()`，直接把到期知识改成「淘汰」—— 等于因为过了 30 天
    # 就宣布结论变假。现在只把清单带进响应，由店主决定复核还是淘汰。
    due_reviews = knowledge.find_expired(db)

    outs = db.query(VideoOut).filter(VideoOut.status == "已发布").all()
    if not outs:
        raise HTTPException(400, "没有已发布的成片，先在数据回流中标记发布")
    out_ids = [v.id for v in outs]
    metrics_map: dict[int, list[Metrics]] = {}
    for m in db.query(Metrics).filter(Metrics.video_out_id.in_(out_ids)).all():
        metrics_map.setdefault(m.video_out_id, []).append(m)

    groups = attribution.collect_grouped(outs, metrics_map)
    if not groups:
        raise HTTPException(400, "已发布成片没有任何指标数据，先录入数据")

    template_names = {t.id: t.name for t in db.query(Template).all()}
    result = attribution.run_attribution(groups, template_names)

    # 素材维度分组（P0-2：按成片用到的素材 D 层标签统计赞播比）
    assets_map: dict[int, Asset] = {}
    for a in db.query(Asset).all():
        assets_map[a.id] = a
    material_tags = attribution.collect_material_tags(outs, metrics_map, assets_map)

    # 时间维度分组（P2-1：按发布时段统计赞播比，N≥20 门控）
    time_stats = attribution.collect_time_grouped(outs, metrics_map)

    # 单视频诊断（P2-1 第四维度：每条成片 vs 模板均值）
    template_avg = {g["template_id"]: g["like_play_ratio"] for g in groups}
    diagnostics = attribution.collect_video_diagnostics(outs, metrics_map, template_avg)

    # analyses 落库（无论样本是否足够都归档）
    min_n = min(g["n"] for g in groups) if groups else 0
    total_n = sum(g["n"] for g in groups)
    total_excluded = sum(g.get("excluded", 0) for g in groups)
    an = Analysis(
        scope={"维度": "模板表现对比", "变量A": "模板结构", "变量B": "互动指标"},
        samples={"N_total": total_n,
                 "N_by_template": {g["template_id"]: g["n"] for g in groups},
                 "excluded": total_excluded},
        metric_values={"赞播比": {g["template_id"]: g["like_play_ratio"] for g in groups}},
        conclusion=result.get("conclusion", ""),
        caveats=result.get("caveats", []),
        confidence=result.get("confidence", "低"),
        source="data-analysis",
    )
    db.add(an)
    db.commit()
    db.refresh(an)

    # 知识沉淀 + 决策参数（置信门控：每组样本 ≥5 才沉淀，PRD E4 防自催眠）
    created: list = []
    surpassed: list = []
    scores: dict = {}
    proposals: list = []
    if min_n >= attribution.CONFIDENCE_GATE:
        best = max(groups, key=lambda g: g["like_play_ratio"]) if groups else None
        scores = attribution.template_metric_scores(groups)
        settled = knowledge.settle_knowledge(
            db, result.get("conclusion", ""), result.get("caveats", []),
            result.get("confidence", "低"),
            best["template_id"] if best else None, template_names, scores,
            analysis_id=an.id, n=total_n,
            material_tags=material_tags, gate=attribution.CONFIDENCE_GATE,
            time_stats=time_stats, time_gate=attribution.TIME_GATE,
        )
        created = settled["created"]
        surpassed = settled["surpassed_ids"]
        # 建议值：**不自动生效**。店主在 /params/apply 显式确认后才写 decision_params。
        proposals = settled["param_proposals"]

    return {"ok": True, "data": {
        "analysis_id": an.id, "confidence": an.confidence,
        "groups": groups, "conclusion": an.conclusion,
        "caveats": an.caveats, "knowledge_created": [k.id for k in created],
        # 语义已变：这些知识是**被标记待复核**，不再是"已被淘汰"。旧键名保留以兼容前端，
        # 新增 knowledge_flagged_for_review 让调用方不必猜。
        "knowledge_surpassed": surpassed,
        "knowledge_flagged_for_review": surpassed,
        # 建议值，**未生效**：店主在 POST /api/attribution/params/apply 确认后才落库。
        "param_proposals": proposals,
        # 到期知识清单，**只报不改**（L-03）。
        "due_reviews": due_reviews,
        "template_scores": scores, "material_tags": material_tags,
        "time_stats": time_stats, "diagnostics": diagnostics,
        "template_names": template_names,  # nit2：四维看板展示模板名
        "gated": min_n < attribution.CONFIDENCE_GATE,
        "gate_note": f"样本不足（最少组 {min_n} 条 < 门槛 {attribution.CONFIDENCE_GATE}），仅归档不沉淀"
                     if min_n < attribution.CONFIDENCE_GATE else "",
    }}


@router.get("/analyses")
def list_analyses(db: Session = Depends(get_db)):
    items = db.query(Analysis).order_by(Analysis.created_at.desc()).limit(50).all()
    return {"ok": True, "data": {"items": [{
        "id": a.id, "scope": a.scope, "samples": a.samples,
        "metric_values": a.metric_values, "conclusion": a.conclusion,
        "caveats": a.caveats, "confidence": a.confidence,
        "created_at": str(a.created_at)[:19] if a.created_at else None,
    } for a in items]}}


@router.get("/knowledge")
def list_knowledge(kind: str = "", db: Session = Depends(get_db)):
    return {"ok": True, "data": {"items": knowledge.list_knowledge(db, kind)}}


class KnowledgeStatus(BaseModel):
    status: str = "候选"
    locked: bool | None = None


@router.post("/knowledge/{knowledge_id}/status")
def set_knowledge_status(knowledge_id: int, payload: KnowledgeStatus, db: Session = Depends(get_db)):
    try:
        k = knowledge.set_knowledge_status(db, knowledge_id, payload.status, payload.locked)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"ok": True, "data": {"id": k.id, "status": k.status, "locked": k.locked_by_user}}


@router.get("/params")
def list_params(db: Session = Depends(get_db)):
    return {"ok": True, "data": {"items": knowledge.list_params(db)}}


class ParamApply(BaseModel):
    """人工确认一条生效参数。`operator` 必填且不能是系统占位名。"""
    param_type: str = "模板分"
    template_id: int
    value: float
    operator: str
    analysis_id: int | None = None


@router.post("/params/apply")
def apply_param(payload: ParamApply, db: Session = Depends(get_db)):
    """**人工确认**后写生效参数（L-03「候选不会写入生效参数」的落地口）。

    为什么需要这个端点：归因计算（`POST /run`）现在只产出 `param_proposals`
    建议值、不再自动改 `decision_params`。若没有这个入口，参数就永远不更新 ——
    那是把"不能自动改"做成了"根本改不了"。合规的做法是：**计算只建议，人来确认**。

    ⚠️ 这是显式动作，没有"自动确认"路径；`operator` 写系统占位名会被 422 拒绝。
    被拒时返回 `{code,message,hint}`（与 P9 其它接口同形），界面才能显示该怎么办，
    而不是只丢一句中文。
    """
    try:
        data = knowledge.apply_param(
            db,
            param_type=payload.param_type,
            template_id=payload.template_id,
            value=payload.value,
            operator=payload.operator,
            analysis_id=payload.analysis_id,
        )
    except knowledge.ParamError as e:
        raise HTTPException(422, detail={"code": e.code, "message": str(e), "hint": e.hint})
    except ValueError as e:
        # 兜底：不让一个未分类的 ValueError 退化成"HTTP_422 + 空原因"
        raise HTTPException(422, detail={"code": "PARAM_APPLY_REJECTED",
                                         "message": str(e), "hint": None})
    return {"ok": True, "data": data}


# ---------------------------------------------------------------- 北极星辅助指标（PRD 2.2）
@router.get("/overview")
def stats_overview(db: Session = Depends(get_db)):
    """北极星辅助指标：素材复用率 / 模板使用率 / 模板 vs 非模板播放量中位数对比。

    PRD 2.2 辅助指标：
    - 素材复用率 = 被 ≥2 条成片使用的素材数 / 至少被用过一次的素材数
    - 模板使用率 = 使用模板生产的成片占比
    - 模板 vs 非模板成片播放量中位数对比
    """
    import statistics

    assets = db.query(Asset).all()
    outs = db.query(VideoOut).all()

    # 素材使用计数（asset_id -> 使用次数）
    usage: dict[int, int] = {}
    used_assets = set()
    for o in outs:
        for aid in (o.asset_ids or []):
            used_assets.add(aid)
            usage[aid] = usage.get(aid, 0) + 1
    reused = [a for a in used_assets if usage.get(a, 0) >= 2]

    # 模板使用率
    n_template_outs = sum(1 for o in outs if o.template_id)
    template_usage = (n_template_outs / len(outs)) if outs else 0.0

    # 播放量中位数对比（按成片聚合播放，排除投流）
    plays: dict[int, list[int]] = {}
    for m in db.query(Metrics).all():
        if m.is_invested:
            continue
        plays.setdefault(m.video_out_id, []).append(m.play)
    tpl_plays, non_tpl_plays = [], []
    for o in outs:
        ms = plays.get(o.id, [])
        if not ms:
            continue
        med = statistics.median(ms)
        if o.template_id:
            tpl_plays.append(med)
        else:
            non_tpl_plays.append(med)
    med_tpl = round(statistics.median(tpl_plays), 1) if tpl_plays else None
    med_non = round(statistics.median(non_tpl_plays), 1) if non_tpl_plays else None

    return {"ok": True, "data": {
        "material_reuse_rate": round(len(reused) / len(used_assets), 4) if used_assets else None,
        "reused_materials": len(reused),
        "used_materials": len(used_assets),
        "total_materials": len(assets),
        "template_usage_rate": round(template_usage, 4),
        "template_outs": n_template_outs,
        "total_outs": len(outs),
        "median_play_template": med_tpl,
        "median_play_non_template": med_non,
        "note": "播放量中位数为各成片多次取数的中位数；素材复用率分母=至少用过一次的素材",
    }}
