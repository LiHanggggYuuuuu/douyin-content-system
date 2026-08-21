"""环节③智能成片 API：模板 → 选材 → FFmpeg 合成 → 成片列表。"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import config
from ..database import get_db, SessionLocal
from ..models import Asset, Template, VideoOut
from ..services import beat, bgm, copywriting, draft_builder, editing, subtitle, task_queue

router = APIRouter(prefix="/api/editing", tags=["editing"])

# 合规（PRD 8 风险表）：单模板成片数上限，防止批量产出同质内容触发平台重复判定
MAX_VIDEOS_PER_TEMPLATE = 20


class ComposePayload(BaseModel):
    template_id: int
    add_subtitle: bool = True
    beat_sync: bool = True


def _do_compose(progress_cb, template_id: int, add_subtitle: bool, beat_sync: bool) -> dict:
    """后台线程执行成片合成（独立 DB session）。"""
    db = SessionLocal()
    try:
        t = db.get(Template, template_id)
        ready = db.query(Asset).filter(Asset.status == "ready").all()
        progress_cb(10, "选材中")
        result = editing.compose(t, ready, db=db, add_subtitle=add_subtitle,
                                 beat_sync=beat_sync)
        if not result.get("ok"):
            raise RuntimeError(result.get("error", "成片失败"))
        return result
    finally:
        db.close()


@router.post("/compose")
def compose(payload: ComposePayload, db: Session = Depends(get_db)):
    """按模板合成成片（异步）：提交后台任务，前端轮询 /api/tasks/{id}。

    状态门控：定型/实验可成片（PRD E5：实验=低置信参与）；候选/淘汰不可。
    合规：单模板成片数超过上限（MAX_VIDEOS_PER_TEMPLATE）时拒绝（PRD 8 防批量同质）。
    """
    # S5：写接口内触发模板时间衰减淘汰（候选 >30 天 → 淘汰），保证高频路径也会运行
    try:
        from ..api.viral import _expire_stale_templates
        _expire_stale_templates(db)
    except Exception:
        pass  # 淘汰逻辑失败不阻塞成片
    t = db.get(Template, payload.template_id)
    if not t:
        raise HTTPException(404, "模板不存在")
    if t.status not in ("定型", "实验"):
        raise HTTPException(400, "仅「定型/实验」模板可成片（当前: %s，候选/淘汰需先人工确认）" % t.status)
    # PRD 8 合规红线：单模板重复率设上限
    made = db.query(VideoOut).filter(VideoOut.template_id == t.id,
                                     VideoOut.status.in_(["待微调", "已发布"])).count()
    if made >= MAX_VIDEOS_PER_TEMPLATE:
        raise HTTPException(400, f"该模板已成片 {made} 条，超过单模板上限 {MAX_VIDEOS_PER_TEMPLATE}，"
                                 f"请换模板或人工确认（防批量同质）")
    ready = db.query(Asset).filter(Asset.status == "ready").all()
    if not ready:
        raise HTTPException(400, "没有就绪素材，先在素材库打标并确认为就绪")
    task_id = task_queue.submit("compose", _do_compose,
                                payload.template_id, payload.add_subtitle, payload.beat_sync,
                                retry_args={"template_id": payload.template_id,
                                            "add_subtitle": payload.add_subtitle,
                                            "beat_sync": payload.beat_sync})
    return {"ok": True, "data": {"task_id": task_id}}


@router.get("/outs")
def list_outs(db: Session = Depends(get_db)):
    return {"ok": True, "data": {"items": editing.list_outs(db)}}


@router.post("/analyze-beat")
def analyze_beat(asset_id: int, db: Session = Depends(get_db)):
    """素材音频节拍分析（BGM 卡点用）。"""
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    return {"ok": True, "data": beat.analyze_beat(a.file_path)}


@router.post("/transcribe")
def transcribe(asset_id: int, db: Session = Depends(get_db)):
    """素材口播转写（字幕预览）。"""
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    segs = subtitle.transcribe(a.file_path)
    return {"ok": True, "data": {"asset_id": asset_id, "segments": segs,
                                 "count": len(segs)}}


# 成片/素材静态访问
@router.post("/{video_out_id}/copywriting")
def gen_copywriting(video_out_id: int, db: Session = Depends(get_db)):
    """成片 → 发布文案建议（标题/话题/首评，仅建议不代发）。"""
    v = db.get(VideoOut, video_out_id)
    if not v:
        raise HTTPException(404, "成片不存在")
    tpl = db.get(Template, v.template_id) if v.template_id else None
    tpl_name = tpl.name if tpl else "未指定模板"
    material_tags: list[str] = []
    for aid in (v.asset_ids or []):
        a = db.get(Asset, aid)
        if a:
            for tag in (a.tags or {}).get("D", []) + (a.tags or {}).get("C", []):
                if tag not in material_tags:
                    material_tags.append(tag)
    seg_labels = [s.get("segment", "") for s in (v.segments or [])]
    cw = copywriting.generate_copywriting(tpl_name, material_tags, seg_labels)
    v.copywriting = cw
    db.commit()
    return {"ok": True, "data": cw}


@router.post("/{video_out_id}/draft")
def gen_draft(video_out_id: int, db: Session = Depends(get_db)):
    """成片 → 轨道对齐的完整剪映草稿（视频轨+转场、字幕轨、BGM 轨）。

    基于 pyJianYingDraft 库生成，转场/滤镜/BGM 风格由模板 params.form 声明。
    不自动导出 mp4，人工在剪映里微调后自行导出。
    """
    v = db.get(VideoOut, video_out_id)
    if not v:
        raise HTTPException(404, "成片不存在")
    if not v.segments:
        raise HTTPException(400, "成片缺少段落信息（需重新生成）")
    segs = [s for s in v.segments if s.get("file")]
    subs = v.subtitles or []

    # 模板声明的剪辑配方（转场/滤镜/入场动画/字幕动画/特效），bgm 单独匹配
    tpl = db.get(Template, v.template_id) if v.template_id else None
    form = ((tpl.params or {}).get("form") or {}) if tpl else {}
    recipe = {k: v for k, v in form.items() if k != "bgm"}
    bgm_mood = form.get("bgm", "")
    bgm_path = bgm.match_bgm(bgm_mood) if bgm_mood else None

    r = draft_builder.build_draft(
        segs, f"DCC成片{v.id}", subtitles=subs,
        recipe=recipe, bgm_path=bgm_path,
    )
    if not r.get("ok"):
        raise HTTPException(422, r.get("error", "草稿生成失败"))
    v.draft_path = r["draft_dir"]
    db.commit()
    return {"ok": True, "data": r}


@router.get("/file")
def serve_out_file(path: str):
    """预览成片（仅本机）。path 为相对文件名，防目录穿越。"""
    from fastapi.responses import FileResponse
    import urllib.parse
    name = urllib.parse.unquote(path)
    if "/" in name or ".." in name or "\\" in name:
        raise HTTPException(400, "非法路径")
    f = config.DATA_DIR / "outs" / name
    if not f.exists():
        raise HTTPException(404, "成片不存在")
    return FileResponse(f, media_type="video/mp4")
