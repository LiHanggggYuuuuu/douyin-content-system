"""环节②爆款解析 API：导入（本地/链接）→ 拆解 → 聚合 → 模板候选。

合规：不自动爬取竞品；链接导入仅解析用户主动提供的视频，下载内容仅内部解析用。
"""
import shutil
import subprocess
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import config
from ..database import get_db, SessionLocal
from ..models import Template, ViralVideo
from ..services import aggregate, breakdown, probe, task_queue

router = APIRouter(prefix="/api/viral", tags=["viral"])

ALLOWED_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".ts"}


def _to_dict(v: ViralVideo) -> dict:
    return {
        "id": v.id,
        "title": v.title,
        "author": v.author,
        "source_url": v.source_url,
        "duration": v.duration,
        "parse_status": v.parse_status,
        "breakdown": v.breakdown,
        "likes": v.likes, "comments": v.comments, "shares": v.shares,
        "created_at": str(v.created_at)[:19] if v.created_at else None,
    }


# ---------------------------------------------------------------- 导入
@router.post("/import")
def import_videos(files: list[UploadFile] = File(...), db: Session = Depends(get_db)):
    """批量导入本地爆款视频文件（合规：用户手动提供）。"""
    created = []
    for f in files:
        ext = Path(f.filename or "").suffix.lower()
        if ext not in ALLOWED_EXT:
            continue
        uid = uuid.uuid4().hex[:10]
        dest = config.VIRAL_DIR / f"{uid}{ext}"
        with dest.open("wb") as out:
            shutil.copyfileobj(f.file, out)
        meta = probe.probe_metadata(dest)
        v = ViralVideo(
            source_url=f"本地导入:{f.filename}",
            local_path=str(dest),
            title=Path(f.filename or "").stem,
            duration=meta["duration"],
            parse_status="待拆解",
        )
        db.add(v)
        created.append(v)
    db.commit()
    return {"ok": True, "data": {"created": [_to_dict(v) for v in created]}}


class UrlImport(BaseModel):
    url: str


def _browser_env() -> dict:
    """agent-browser / curl 子进程环境：剔除代理变量。

    根因修复（2026-08-31）：WorkBuddy 会话会把系统代理（如 http://127.0.0.1:7897）
    注入 HTTP_PROXY/HTTPS_PROXY 环境变量；若代理软件未运行，Chromium 走该代理
    直接报 ERR_NO_SUPPORTED_PROXIES 导致抖音页面加载失败。这里显式剔除并强制直连。
    """
    import os
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
    env["NO_PROXY"] = "*"
    return env


@router.post("/import-url")
def import_url(payload: UrlImport, db: Session = Depends(get_db)):
    """粘贴抖音分享链接 → 浏览器解析视频源 → 下载（尽力而为，失败提示手动下载）。"""
    url = payload.url.strip()
    if not url:
        raise HTTPException(400, "链接为空")

    # 用 agent-browser（真实浏览器）打开链接，提取 video 元素 src
    node = config.NODE_BIN
    abjs = config.AGENT_BROWSER_JS
    env = _browser_env()  # 剔除无效代理，避免 ERR_NO_SUPPORTED_PROXIES
    page_title = ""
    try:
        cmds = [
            [node, abjs, "open", url],
            [node, abjs, "wait", "3500"],
            [node, abjs, "eval",
             "(() => { const v=document.querySelector('video'); "
             "return JSON.stringify({src: (v && v.src && v.src.startsWith('http')) ? v.src : '', "
             "title: document.title}); })()"],
        ]
        src = ""
        for c in cmds:
            r = subprocess.run(c, capture_output=True, text=True, timeout=120, env=env)
            if c[2] == "eval":
                # eval 输出为 JSON 字符串（外层引号剥掉后再解析）
                import json as _json
                try:
                    raw = (r.stdout or "").strip().strip('"')
                    d = _json.loads(raw)
                    src = d.get("src") or ""
                    page_title = d.get("title") or ""
                except Exception:
                    src = (r.stdout or "").strip().strip('"')
        # 关闭浏览器
        subprocess.run([node, abjs, "close"], capture_output=True, timeout=30, env=env)
    except Exception as e:
        raise HTTPException(502, f"浏览器解析失败: {str(e)[:150]}")

    if not src:
        hint = ""
        if "验证码" in page_title or "验证" in page_title:
            hint = "（抖音弹出验证码/风控页，自动化浏览器无法通过，属平台反爬机制）"
        raise HTTPException(422, f"未解析到视频地址{hint}（签名可能已过期或需登录）。"
                                  "请手动下载视频文件后用【本地导入】上传")

    # 下载视频源
    uid = uuid.uuid4().hex[:10]
    ext = Path(url).suffix or ".mp4"
    dest = config.VIRAL_DIR / f"{uid}{ext}"
    try:
        r = subprocess.run(
            ["curl", "-L", "-o", str(dest), "--max-time", "60", "-A",
             "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", src],
            capture_output=True, timeout=90, env=env,
        )
        if r.returncode != 0 or not dest.exists() or dest.stat().st_size < 10_000:
            raise RuntimeError("下载失败或文件过小")
    except Exception as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(502, f"视频下载失败（签名可能过期）: {str(e)[:120]}. "
                                 "请手动下载后用本地导入")

    try:
        meta = probe.probe_metadata(dest)
    except Exception as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(502, f"下载文件非有效视频（ffprobe 解析失败）: {str(e)[:120]}")
    v = ViralVideo(
        source_url=url, local_path=str(dest),
        title=f"爆款{uid}", duration=meta["duration"], parse_status="待拆解",
    )
    db.add(v)
    db.commit()
    return {"ok": True, "data": _to_dict(v)}


# ---------------------------------------------------------------- 列表 / 拆解
@router.get("")
def list_viral(parse_status: str = "", db: Session = Depends(get_db)):
    q = db.query(ViralVideo).order_by(ViralVideo.created_at.desc())
    if parse_status:
        q = q.filter(ViralVideo.parse_status == parse_status)
    return {"ok": True, "data": {"items": [_to_dict(v) for v in q.all()], "total": q.count()}}


@router.post("/{viral_id}/breakdown")
def run_breakdown(viral_id: int, db: Session = Depends(get_db)):
    v = db.get(ViralVideo, viral_id)
    if not v:
        raise HTTPException(404, "爆款不存在")
    try:
        result = breakdown.run_breakdown(v)
    except Exception as e:
        v.parse_status = "拆解失败"
        db.commit()
        raise HTTPException(502, f"拆解失败: {str(e)[:200]}")
    # G-7：拆解提取的互动元数据回填（尽力而为，无证据不编造）
    meta = result.pop("_engagement_meta", {})
    if meta.get("likes"):
        v.likes = meta["likes"]
    if meta.get("comments"):
        v.comments = meta["comments"]
    if meta.get("shares"):
        v.shares = meta["shares"]
    v.breakdown = result
    v.parse_status = "已拆解"
    db.commit()
    return {"ok": True, "data": _to_dict(v)}


def _do_breakdown_all(progress_cb) -> dict:
    """后台线程执行批量拆解（独立 DB session）。"""
    db = SessionLocal()
    try:
        pending = db.query(ViralVideo).filter(ViralVideo.parse_status == "待拆解").all()
        total = len(pending)
        ok, failed = 0, []
        for i, v in enumerate(pending):
            try:
                result = breakdown.run_breakdown(v)
                # G-7：拆解提取的互动元数据回填（尽力而为）
                meta = result.pop("_engagement_meta", {})
                if meta.get("likes"):
                    v.likes = meta["likes"]
                if meta.get("comments"):
                    v.comments = meta["comments"]
                if meta.get("shares"):
                    v.shares = meta["shares"]
                v.breakdown = result
                v.parse_status = "已拆解"
                ok += 1
            except Exception as e:
                v.parse_status = "拆解失败"
                failed.append({"id": v.id, "error": str(e)[:120]})
            db.commit()
            if total:
                progress_cb(int((i + 1) / total * 100), f"拆解 {i + 1}/{total}")
        return {"success": ok, "failed": failed}
    finally:
        db.close()


@router.post("/breakdown-all")
def breakdown_all(db: Session = Depends(get_db)):
    """批量拆解（异步）：提交后台任务，前端轮询 /api/tasks/{id} 拿进度。"""
    pending = db.query(ViralVideo).filter(ViralVideo.parse_status == "待拆解").all()
    if not pending:
        raise HTTPException(400, "没有待拆解的爆款")
    task_id = task_queue.submit("breakdown-all", _do_breakdown_all)
    return {"ok": True, "data": {"task_id": task_id, "total": len(pending)}}


def reset_failed_breakdowns(db) -> int:
    """把「拆解失败」的爆款重置为「待拆解」（S2：批量重试覆盖失败项）。"""
    rows = db.query(ViralVideo).filter(ViralVideo.parse_status == "拆解失败").all()
    for v in rows:
        v.parse_status = "待拆解"
    db.commit()
    return len(rows)


# ---------------------------------------------------------------- 聚合 → 模板候选
@router.post("/aggregate")
def aggregate_all(db: Session = Depends(get_db)):
    done = db.query(ViralVideo).filter(ViralVideo.parse_status == "已拆解").all()
    if not done:
        raise HTTPException(400, "没有已拆解的爆款，先执行拆解")
    breakdowns = [v.breakdown for v in done if v.breakdown]
    if len(breakdowns) < 3:
        raise HTTPException(400, f"有效拆解仅 {len(breakdowns)} 条，至少需要 3 条")
    try:
        agg = aggregate.aggregate_breakdowns(breakdowns, len(breakdowns))
    except Exception as e:
        raise HTTPException(502, f"聚合失败: {str(e)[:200]}")
    # 模板候选落库（mode=template 且同名模板不存在时新建）
    if agg["mode"] == "template":
        r = agg["result"]
        name = r.get("name") or f"模板候选{len(breakdowns)}"
        exists = db.query(Template).filter(Template.name == name).first()
        if not exists:
            db.add(Template(
                name=name,
                category=r.get("category", ""),
                source_viral_ids=[v.id for v in done],
                structure=r.get("structure"),
                target_duration=r.get("target_duration", 0),
                aspect_ratio=r.get("aspect_ratio", "9:16"),
                subtitle_style=r.get("subtitle_style"),
                params=r.get("params"),
                status="候选",
                confidence=r.get("confidence", 0.5),
                sample_count=r.get("sample_count", len(breakdowns)),
            ))
            db.commit()
    return {"ok": True, "data": {"mode": agg["mode"], "sample_count": len(breakdowns),
                                 "result": agg["result"]}}


# ---------------------------------------------------------------- 模板候选管理
@router.get("/templates")
def list_templates(status: str = "", db: Session = Depends(get_db)):
    q = db.query(Template).order_by(Template.confidence.desc())
    if status:
        q = q.filter(Template.status == status)
    items = []
    for t in q.all():
        items.append({
            "id": t.id, "name": t.name, "category": t.category,
            "source_viral_ids": t.source_viral_ids, "structure": t.structure,
            "target_duration": t.target_duration, "aspect_ratio": t.aspect_ratio,
            "subtitle_style": t.subtitle_style, "params": t.params,
            "status": t.status, "confidence": t.confidence,
            "sample_count": t.sample_count, "created_at": str(t.created_at)[:19] if t.created_at else None,
        })
    return {"ok": True, "data": {"items": items, "total": len(items)}}


class TemplateStatus(BaseModel):
    status: str  # 候选/实验/定型/淘汰


class TemplateEdit(BaseModel):
    """模板人工校准（PRD B1：人工负责确认/修正/否决）——只更新提供的字段。"""
    name: str | None = None
    category: str | None = None
    structure: list | None = None
    target_duration: float | None = None
    aspect_ratio: str | None = None
    subtitle_style: dict | None = None
    params: dict | None = None


def _expire_stale_templates(db) -> int:
    """模板时间衰减淘汰（PRD B4 生命周期）：候选模板超过 30 天未人工确认 → 自动淘汰。"""
    from datetime import datetime, timedelta
    cutoff = datetime.now() - timedelta(days=30)
    changed = 0
    for t in db.query(Template).filter(Template.status == "候选").all():
        if t.created_at and t.created_at < cutoff:
            t.status = "淘汰"
            changed += 1
    if changed:
        db.commit()
    return changed


@router.post("/templates/{template_id}/status")
def set_template_status(template_id: int, payload: TemplateStatus, db: Session = Depends(get_db)):
    t = db.get(Template, template_id)
    if not t:
        raise HTTPException(404, "模板不存在")
    if payload.status not in ("候选", "实验", "定型", "淘汰"):
        raise HTTPException(400, "非法状态")
    _expire_stale_templates(db)  # G-11：先做时间衰减淘汰再返回列表
    t.status = payload.status
    db.commit()
    return {"ok": True, "data": {"id": t.id, "status": t.status}}


@router.patch("/templates/{template_id}")
def edit_template(template_id: int, payload: TemplateEdit, db: Session = Depends(get_db)):
    """模板人工编辑（G-6）：修正结构/参数/名称等，人工校准而非发明。

    S4：后端最小结构校验——structure 必须是 list 且每项含 segment(str)+start(str)；
    target_duration 必须 > 0；非法直接 400，防止坏结构在成片时才炸。
    """
    t = db.get(Template, template_id)
    if not t:
        raise HTTPException(404, "模板不存在")
    # --- 结构校验 ---
    if payload.structure is not None:
        if not isinstance(payload.structure, list):
            raise HTTPException(400, "structure 必须是段落数组")
        for i, seg in enumerate(payload.structure):
            if not isinstance(seg, dict) or not isinstance(seg.get("segment"), str) \
                    or not seg["segment"].strip() \
                    or not isinstance(seg.get("start"), str) or not seg["start"].strip():
                raise HTTPException(400, f"structure[{i}] 需含 segment 与 start（均为非空字符串）")
    if payload.target_duration is not None and payload.target_duration <= 0:
        raise HTTPException(400, "target_duration 必须大于 0")
    data = payload.model_dump(exclude_none=True)
    for k, v in data.items():
        if hasattr(t, k):
            setattr(t, k, v)
    db.commit()
    return {"ok": True, "data": {"id": t.id, "name": t.name, "status": t.status}}
