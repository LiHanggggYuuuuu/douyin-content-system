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

#: 本功能专用（且唯一）的 agent-browser 会话名。
#:
#: ⚠️ **必须显式传 `--session`**：不带时命令会落在 agent-browser 的**默认会话**上，
#: 于是"关掉哪个浏览器"不由这段代码决定，而由"此刻还有谁在用默认会话"决定。
#: 2026-10-01 业主实测后果：手动打开的抖音窗口被无 `--session` 的 `close` 关掉
#: （守护进程拥有它启动的 Chrome 进程树，退出即终止该树：官方文档 core:428/1456）。
#: 换名字要连 `docs/implementation-reports/P3.md` 的记录一起改。
_VIRAL_SESSION = "dcc-viral"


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


def _download_via_tool(url: str, timeout_s: int = 180) -> tuple[str | None, str]:
    """douyin-downloader fallback（jiji262/douyin-downloader REST 模式，端口 8001）。

    用户主动粘贴链接 → 工具内部解析短链/调抖音接口/浏览器兜底拿无水印源 → 下载到
    VIRAL_DL_DIR。返回 (文件路径, 说明)；失败返回 (None, 原因)。
    """
    import json as _json
    import time
    from urllib import request, error as url_error

    base = config.DOUYIN_DL_URL
    try:
        # health 探活（快速失败）
        with request.urlopen(f"{base}/api/v1/health", timeout=3) as r:
            if r.status != 200:
                return None, "下载工具服务异常（health 非 200）"
    except Exception as e:
        return None, f"下载工具服务未启动（{base}）: {str(e)[:80]}"

    # 提交下载任务
    try:
        req = request.Request(f"{base}/api/v1/download",
                              data=_json.dumps({"url": url}).encode(),
                              headers={"Content-Type": "application/json"},
                              method="POST")
        with request.urlopen(req, timeout=15) as r:
            job = _json.loads(r.read().decode())
        job_id = job.get("job_id")
        if not job_id:
            return None, f"提交下载任务失败: {str(job)[:120]}"
    except Exception as e:
        return None, f"提交下载任务失败: {str(e)[:120]}"

    # 轮询任务结果（等待下载完成；browser_fallback 可能弹窗需人工过验证码）
    deadline = time.time() + timeout_s
    note = ""
    while time.time() < deadline:
        time.sleep(2.5)
        try:
            with request.urlopen(f"{base}/api/v1/jobs/{job_id}", timeout=10) as r:
                st = _json.loads(r.read().decode())
        except Exception as e:
            note = f"查询任务失败: {str(e)[:80]}"
            continue
        status = st.get("status")
        if status in ("success", "failed"):
            # success 且 (有下载成功 或 文件已存在被跳过) 都视为拿到文件（工具幂等去重）
            if status == "failed" or (st.get("success", 0) == 0 and st.get("skipped", 0) == 0):
                err = (st.get("error") or "")[:150]
                # 友好化常见错误（短链指向主页/合集/直播/图集等非单作品类型）
                if "Unsupported URL" in err:
                    err = "短链不支持：这条链接可能不是单条作品（v.douyin.com 短链需指向具体某条视频，工具暂不支持个人主页/合集/直播/纯分享文本）"
                return None, f"下载失败: {err or '成功率 0'}"
            break
        note = "任务执行中（若浏览器兜底已弹出窗口，请手动通过验证码）"
    else:
        return None, f"下载超时（{timeout_s}s）。{note}"

    # 扫描下载目录找最新 mp4（10 分钟内、>10KB；工具可能跳过已存在文件）
    dldir = config.VIRAL_DL_DIR
    if not dldir.exists():
        return None, "下载目录不存在"
    cutoff = time.time() - 600
    cands = []
    for f in dldir.rglob("*"):
        if f.is_file() and f.suffix.lower() in (".mp4", ".mov", ".webm") \
                and f.stat().st_mtime >= cutoff and f.stat().st_size > 10_000:
            cands.append(f)
    if not cands:
        return None, "下载完成但未在目录找到新视频文件"
    newest = max(cands, key=lambda f: f.stat().st_mtime)
    return str(newest), "ok"


@router.post("/import-url")
def import_url(payload: UrlImport, db: Session = Depends(get_db)):
    """粘贴抖音分享链接 → 下载视频（工具优先，agent-browser 后备；尽力而为）。

    实测结论（2026-08-31）：douyin-downloader（带 cookie + 浏览器兜底 + 幂等去重）
    是主路径，成功率最高；agent-browser 拿到的 video src 多为需签名/cookie 的链接，
    无 cookie curl 下载常失败且耗时更长，降为后备。

    容错：用户常粘贴"标题文案 #话题 https://v.douyin.com/... 复制此链接..."这种
    整段抖音分享文本，自动从中提取纯 URL 再传给工具。
    """
    import re
    raw = payload.url.strip()
    if not raw:
        raise HTTPException(400, "链接为空")
    # 从粘贴内容中抽取第一个抖音/iesdouyin 链接
    m = re.search(r'https?://(?:v\.douyin\.com/[A-Za-z0-9]+|www\.(?:ies)?douyin\.com/[^\s]+)', raw)
    url = m.group(0) if m else raw
    if not url.startswith("http"):
        raise HTTPException(400, "粘贴内容中未找到抖音链接，请只粘贴链接本身或完整分享文本")

    # ---------- 主路径：douyin-downloader 工具（带 cookie，最可靠） ----------
    tool_path, tool_note = _download_via_tool(url)
    if tool_path:
        return _register_viral(url, tool_path, db, title=None)

    # ---------- 后备：agent-browser 解析直链（无 cookie 弱路径） ----------
    node = config.NODE_BIN
    abjs = config.AGENT_BROWSER_JS
    env = _browser_env()  # 剔除无效代理，避免 ERR_NO_SUPPORTED_PROXIES
    page_title = ""
    if not node or not abjs:
        # ENV-01：依赖缺失时必须给出可执行的修复路径，而不是让空路径去 spawn 出一个
        # 看不懂的 502。实测本机 agent-browser 未安装（npm 全局目录中不存在）。
        raise HTTPException(
            503,
            "浏览器后备通道不可用：未找到 node 或 agent-browser 入口"
            f"（node={node or '未找到'}，agent_browser={abjs or '未找到'}）。"
            f"下载工具也未成功：{tool_note}。"
            "修复方式：运行 `bash start.sh check` 查看缺失项并按其提示安装，"
            "或设置环境变量 NODE_BIN / AGENT_BROWSER_JS 指向实际路径；"
            "也可手动下载视频文件后用【本地导入】上传。",
        )
    try:
        # ⚠️ 每条命令都带**本功能专属的会话名**（2026-10-01 修）。
        #
        # 原来这里所有命令都不带 `--session`，包括最后那句裸 `close` —— 那意味着
        # 关的是 agent-browser 的**默认会话**：范围不由这段代码决定，而是由
        # "环境里此刻还有谁在用默认会话"决定。业主实际踩到的后果是"我手动打开的
        # 抖音窗口被脚本关掉了"（agent-browser 的守护进程拥有它启动的 Chrome
        # 进程树，守护进程退出会连窗口一起终止：官方文档 core:428 / 1456）。
        # 给本功能独立的会话名之后，这里的 open/close 只在**自己的**窗口上生效。
        session_args = ["--session", _VIRAL_SESSION]
        cmds = [
            [node, abjs, *session_args, "open", url],
            [node, abjs, *session_args, "wait", "3500"],
            [node, abjs, *session_args, "eval",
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
        # 关闭浏览器：**只关自己这个会话**（原来是没有 `--session` 的裸 close）
        subprocess.run([node, abjs, *session_args, "close"],
                       capture_output=True, timeout=30, env=env)
    except Exception as e:
        raise HTTPException(502, f"浏览器解析失败: {str(e)[:150]}")

    if not src:
        hint = ""
        if "验证码" in page_title or "验证" in page_title:
            hint = "（抖音弹出验证码/风控页，自动化浏览器无法通过）"
        raise HTTPException(422, f"未解析到视频地址{hint}；下载工具也未成功：{tool_note}。"
                                  "请手动下载视频文件后用【本地导入】上传")

    # 直链下载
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
        raise HTTPException(502, f"视频下载失败（签名可能过期）: {str(e)[:120]}；"
                                 f"下载工具也未成功：{tool_note}。请手动下载后用本地导入")

    return _register_viral(url, dest, db, title=f"爆款{uid}")


def _register_viral(source_url: str, file_path, db, title: str | None) -> dict:
    """把下载好的视频登记为 ViralVideo（移动到正式爆款目录 + 元数据探测）。"""
    try:
        meta = probe.probe_metadata(file_path)
    except Exception as e:
        raise HTTPException(502, f"下载文件非有效视频（ffprobe 解析失败）: {str(e)[:120]}")
    if Path(file_path).parent != config.VIRAL_DIR:
        # 下载工具产物在 viral_dl/ 子目录 → 移到 viral/ 统一管理
        uid = uuid.uuid4().hex[:10]
        ext = Path(file_path).suffix or ".mp4"
        dest = config.VIRAL_DIR / f"{uid}{ext}"
        shutil.move(str(file_path), str(dest))
        file_path = dest
    v = ViralVideo(
        source_url=source_url, local_path=str(file_path),
        title=title or f"爆款{Path(file_path).stem[:20]}",
        duration=meta["duration"], parse_status="待拆解",
    )
    db.add(v)
    db.commit()
    db.refresh(v)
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
