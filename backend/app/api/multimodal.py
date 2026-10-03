"""P4 多模态拆解与模板 API（契约 §11）。

契约 §11 点名了五个端点，本模块把它们的路径按既有惯例挂在 ``/api/v1`` 下：

| 契约 | 本模块 | 说明 |
|---|---|---|
| `POST /references/{id}/acquire` | `POST /api/v1/references/{id}/acquire` | **无任意本机路径**；未就位返回 `UNAVAILABLE`（≠ FAILED），元数据保留 |
| `POST /references/{id}/breakdown` | `POST /api/v1/references/{id}/breakdown` | **异步**（走**持久作业中心**），**命中 input_hash 直接复用** |
| `GET /breakdowns/{id}` | `GET /api/v1/breakdowns/{id}` | 证据时间轴；**不可变版本** |
| `POST /template-groups/{id}/extract` | `POST /api/v1/template-groups/{id}/extract` | 校验门槛，返回模板或观察 |
| `POST /template-versions/{id}/transition` | `POST /api/v1/template-versions/{id}/transition` | 门槛与人工权限校验 |

另外补了只读辅助与两个登记入口（没有它们，界面上连"有哪些参考视频 / 有哪些模板族"都问不出来，
而且**全新库上出不了第一版模板** —— `extract` 要求族已存在，却没有建族的路）：
``GET /references``、``POST /references``、``POST /template-families``、
``PATCH /template-families/{id}``、``GET /template-families``、
``GET /template-versions/{id}``、``GET /breakdowns``。

三条刻意的设计
--------------

1. **媒体只按 id 出，路径不进 URL**。`GET /references/{id}/media` 与
   `GET /references/{id}/frames/{evidence_id}` 都不接受路径参数：
   文件由服务端按 `reference_videos.media_path` / `evidence_items.artifact_id`
   查库解析。帧端点还额外校验**该证据确实属于这条参考视频** ——
   否则改一个 id 就能读到别的视频的画面。
   （直接用静态目录挂载是另一条错路：参考视频天然带版权，
   "整目录可下载"与"能点开看这一段"是两件事。）

2. **异步但不装作有进度**。拆解走**持久作业中心**（`JobWorker` + `jobs`/`job_stages`/
   `job_artifacts` + `GET /api/v1/jobs/{id}` 轮询）。阶段名与状态如实回报，
   **不编造百分比** —— 这与 `jobs.py` 同一条纪律。
   ⚠️ 2026-10-02 之前这里走的是 `task_queue`（进程内线程池 + `tasks` 表），
   后果是"**进程重启后遗留的'执行中'行不会自己继续**"；
   改走作业中心之后由 `recover_on_startup()` 兜住（详见 `start_breakdown` 的 docstring）。

3. **"没拆过"与"拆失败"分开**。`breakdown` 端点提交作业后返回 `job_id`；
   失败由作业行承载（`error_code` + `ui_action`）。端点本身**不会**因为链路失败
   而返回 500 —— 500 的含义是"这个请求我处理不了"，而"拆解跑失败"是一个
   **可查询的结果**。
"""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import models
from ..database import SessionLocal
from ..services import job_runtime
from ..services.multimodal import sampling, source, store, template as T, timeline
from ..services.multimodal import transition as trans

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["multimodal"])


# ---------------------------------------------------------------- 工具

def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


#: `jobs.idempotency_key` 是 `String(128)`（`models.py` 的 Job 定义）。
JOB_KEY_MAX = 128


def _fit_job_key(key: str) -> str:
    """把幂等键压进 `jobs.idempotency_key` 的 128 字符列宽。

    ⚠️ 这不是"防御性编程"，是**生产实测**出来的：2026-10-03 在真 PG 上
    `force=true` 提交拆解直接 **500** ——

        f"{reference_id}:{expected}:force:{uuid4()}"
        = 36 + 1 + 64 + 7 + 36 = **144 > 128** ⇒ StringDataRightTruncation

    即"重新拆一次"这个按钮在**真库上 100% 不可用**。而隔离测试用 SQLite，
    **不校验 VARCHAR 长度** ⇒ 套件全绿、线上必炸。这正是本项目反复栽的
    "测试环境比生产宽松 ⇒ 断言在错误的地方通过"。

    超长就退化成整串的 sha256（`sha256:` + 64 hex = 71 字符）：
    键仍是"内容 + 随机数"的确定性函数，`force` 要的唯一性由那串随机数保证，
    收窄不改变语义；两种写法都只用 ASCII，长度上界可算。
    """
    if len(key) <= JOB_KEY_MAX:
        return key
    return "sha256:" + hashlib.sha256(key.encode("utf-8")).hexdigest()


def _reference_or_404(db, reference_id: str) -> models.ReferenceVideo:
    row = db.get(models.ReferenceVideo, reference_id)
    if row is None:
        raise _err(404, "REFERENCE_NOT_FOUND", f"参考视频不存在：{reference_id}")
    return row


# 取样帧目录与拆解执行体已移到 `services/multimodal/pipeline.py` ——
# 作业 handler（service 层）必须能调它，而 service 层不得反向 import api 层。


# ---------------------------------------------------------------- 参考视频

class ReferenceIn(BaseModel):
    """登记一条参考视频。**没有路径字段** —— 媒体由 `acquire` 按平台视频号找。"""

    platform: str = Field(default="douyin")
    platform_video_id: str
    title: str | None = None
    author_id: str | None = None
    published_at: str | None = None
    is_synthetic: bool = Field(
        default=False, description="合成夹具必须标 true；判定能否进共性统计时要筛")
    note: str | None = None


@router.post("/references")
def create_reference(body: ReferenceIn) -> dict[str, Any]:
    """登记（幂等）。同 `(platform, platform_video_id)` 再登一次返回同一行。"""
    with SessionLocal() as db:
        row = store.ensure_reference(
            db, platform=body.platform, platform_video_id=body.platform_video_id,
            title=body.title, author_id=body.author_id, published_at=body.published_at,
            is_synthetic=body.is_synthetic, note=body.note)
        db.commit()
        return {"ok": True, "reference": row.to_dict(),
                "note": "媒体尚未就位 —— 请调用 acquire（把文件放进受管导入目录后再调）"}


@router.get("/references")
def list_references(
    platform: str | None = None,
    author_id: str | None = None,
    is_synthetic: bool | None = Query(None, description="按来源类型过滤；true=合成夹具"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """参考视频列表（含"媒体还没就位"的那些 —— 滤掉它们等于把待办藏起来）。"""
    with SessionLocal() as db:
        stmt = select(models.ReferenceVideo)
        if platform:
            stmt = stmt.where(models.ReferenceVideo.platform == platform)
        if author_id:
            stmt = stmt.where(models.ReferenceVideo.author_id == author_id)
        if is_synthetic is not None:
            stmt = stmt.where(models.ReferenceVideo.is_synthetic == is_synthetic)
        stmt = stmt.order_by(models.ReferenceVideo.created_at).limit(limit).offset(offset)
        rows = db.execute(stmt).scalars().all()
        items = []
        for r in rows:
            d = r.to_dict()
            path = Path(r.media_path) if r.media_path else None
            d["media_available"] = bool(path and path.is_file())
            # 拆解版本数：让人一眼看出"这条查过没有"
            d["breakdown_versions"] = len(db.execute(
                select(models.BreakdownVersion.id).where(
                    models.BreakdownVersion.reference_id == r.id)).scalars().all())
            items.append(d)
        return {"items": items, "count": len(items)}


class AcquireIn(BaseModel):
    force: bool = Field(default=False, description="已在位时也重新计算指纹并重探元数据")


@router.post("/references/{reference_id}/acquire")
def acquire_reference(reference_id: str, body: AcquireIn | None = None) -> dict[str, Any]:
    """让参考视频的媒体在服务端就位（契约 §11：**无任意本机路径**）。

    三态：``ALREADY_AVAILABLE`` / ``ACQUIRED`` / ``UNAVAILABLE``。
    第三种**不是失败**：它表示"文件还没放进受管导入目录"，
    此时标题/作者/发布时间等已知道的元数据**原样保留**（契约原文"获取失败可保留元数据"）。
    """
    with SessionLocal() as db:
        row = _reference_or_404(db, reference_id)
        result = source.acquire(db, row, force=bool(body.force) if body else False)
        db.commit()
        return {"ok": True, **result,
                "import_dir": str(source.import_dir()),
                "reference": row.to_dict()}


class BreakdownIn(BaseModel):
    input_version: int = Field(default=1, ge=1, description="人工修订必须抬这个号，否则唯一约束会挡住新版本")
    force: bool = Field(default=False, description="即使命中缓存也重新拆一次")
    spoken_overrides: dict[int, str] | None = Field(
        default=None, description="人工修正：ASR 段序号 → 修正后的文本")
    with_vision: bool = True


@router.post("/references/{reference_id}/breakdown")
def start_breakdown(reference_id: str, body: BreakdownIn | None = None) -> dict[str, Any]:
    """**异步**拆解。命中 `input_hash` 时直接复用已有版本（契约 §11）。

    媒体没就位（或文件被移走）时返回 409 —— 这不是"参数错"，
    是"当前状态还不允许做这件事"，且要告诉调用方**下一步该做什么**。

    ⚠️ **执行体是持久作业中心，不是 `task_queue`**（2026-10-02 改，见 P4 报告批次 5）。
    改这一处的理由是一条实测事实，不是一个偏好：

    > `task_queue` 是**进程内** `ThreadPoolExecutor`。后端进程一重启，
    > 表里遗留的"执行中"任务行**不会自己继续**，且界面上看不出它已经死了。

    拆解一次约 45s（A1 实测），而用户提交之后进程重启是很正常的事
    （改配置、崩一次、机器休眠）。走作业中心之后这件事有了落点：
    `JobWorker.recover_on_startup()` 会把租约过期的 `RUNNING` 打回 `QUEUED`
    并接着跑完，中间过程（阶段、重试、人工介入）都在 `GET /api/v1/jobs/{id}` 上看得到。
    """
    body = body or BreakdownIn()
    with SessionLocal() as db:
        ref = _reference_or_404(db, reference_id)
        path = Path(ref.media_path) if ref.media_path else None
        if path is None or not path.is_file():
            raise _err(
                409, "MEDIA_NOT_AVAILABLE",
                "媒体尚未就位：先调用 POST /references/{id}/acquire"
                "（把文件放进受管导入目录后再试）")

        sha = ref.media_sha256 or source.sha256_of(path)
        if not ref.media_sha256:
            ref.media_sha256 = sha
        expected = timeline.input_hash_for(
            media_sha256=sha, input_version=body.input_version,
            with_vision=body.with_vision)
        existing = db.execute(select(models.BreakdownVersion).where(
            models.BreakdownVersion.reference_id == reference_id,
            models.BreakdownVersion.input_hash == expected)).scalar_one_or_none()
        if existing is not None and not body.force:
            db.commit()
            return {
                "ok": True, "reused": True, "job_id": None,
                "breakdown_id": existing.id, "version": existing.version,
                "input_hash": expected,
                "note": "命中已有拆解（同一份输入同一次人工修订版本）⇒ 直接复用，未重新跑链路",
            }
        db.commit()

    # payload 里**只放"做什么"，不放"东西在哪"**：路径与指纹由 handler 从库里现取。
    # 这样"移走文件再放回来"之后指纹不变，幂等键仍然有意义（同 api/tasks.py 的教训）。
    payload = {
        "reference_id": reference_id,
        "input_version": int(body.input_version),
        "spoken_overrides": {str(k): v for k, v in (body.spoken_overrides or {}).items()},
        "with_vision": bool(body.with_vision),
    }
    # 幂等键 = **这条参考视频的**输入指纹 ⇒ 同一份输入重复提交复用同一条作业（契约 §11）。
    #
    # ⚠️ **`reference_id` 必须进键**。只放 `expected`（= sha256 + input_version +
    # with_vision）会撞键：`jobs` 上有 `UNIQUE(type, idempotency_key)`，而**两条不同的
    # 参考视频可以拥有完全相同的 `media_sha256`**（同一条片子登记两次，或重新导入
    # 一份同样的文件）—— 实测就是这么撞上的：给 B 提交拆解，`create()` 撞键后返回了
    # **A 那条已成功的作业**，接口回 `reused: false` + 一个 job_id，调用方轮询后读到的
    # 是 **A 的 `breakdown_id`**。那等于把 A 的证据挂到 B 上，而界面上一切正常。
    # （`expected` 是"媒体 + 参数"的指纹，`reference_id` 是"拆谁"—— 后者不在指纹里，
    #   就必须显式进键，否则两件事被当成了同一件事。）
    #
    # `force` 必须换键，否则"强制重拆"会被幂等去重挡回去 ——
    # 那会让界面上的"重新拆一次"按钮变成一个静默的空操作。
    #
    # ⚠️ 拼完必须过 `_fit_job_key`：`{ref}:{sha}:force:{uuid4}` = 144 字符，
    # **超过列宽 128** ⇒ 真 PG 上 500（详见 `_fit_job_key` 的 docstring）。
    base_key = f"{reference_id}:{expected}"
    key = base_key if not body.force else f"{base_key}:force:{uuid4()}"
    key = _fit_job_key(key)

    store_ = job_runtime.get_store()
    job_reused = store_.find_by_key("breakdown", key) is not None
    job_id = store_.create("breakdown", payload, idempotency_key=key)
    job = store_.get(job_id)
    return {
        "ok": True, "reused": False, "job_id": job_id,
        "job_reused": job_reused,
        "job_status": job.status if job else None,
        "input_hash": expected,
        "poll": f"/api/v1/jobs/{job_id}",
        "note": "拆解已交给持久作业中心；轮询作业详情取状态与结果。"
                "进程重启后该作业会被启动恢复接着跑完（阶段、重试、人工介入都在作业上可见）",
    }


@router.get("/breakdowns")
def list_breakdowns(
    reference_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    """拆解列表（默认最新在前）。同一参考视频的多个版本都会列出 —— 旧版不隐藏。"""
    with SessionLocal() as db:
        stmt = select(models.BreakdownVersion)
        if reference_id:
            stmt = stmt.where(models.BreakdownVersion.reference_id == reference_id)
        stmt = stmt.order_by(models.BreakdownVersion.created_at.desc()).limit(limit)
        rows = db.execute(stmt).scalars().all()
        return {"items": [{
            "id": r.id, "reference_id": r.reference_id, "version": r.version,
            "input_version": r.input_version, "status": r.status,
            "segments": len(r.segments or []), "evidence": len(r.evidence_ids or []),
            "transcript_status": r.transcript_status, "vision_status": r.vision_status,
            "revision_of": r.revision_of,
            "created_at": r.created_at.isoformat(sep=" ", timespec="seconds")
            if r.created_at else None,
        } for r in rows], "count": len(rows)}


@router.get("/breakdowns/{breakdown_id}")
def get_breakdown(breakdown_id: str) -> dict[str, Any]:
    """证据时间轴（契约 §11）。**不可变版本** —— 返回的是当时那一版的内容。"""
    with SessionLocal() as db:
        row = db.get(models.BreakdownVersion, breakdown_id)
        if row is None:
            raise _err(404, "BREAKDOWN_NOT_FOUND", f"拆解版本不存在：{breakdown_id}")
        view = sampling.breakdown_view(db, row)
        revisions = db.execute(select(models.BreakdownVersion.id).where(
            models.BreakdownVersion.reference_id == row.reference_id)).scalars().all()
        view["sibling_versions"] = len(revisions)
        return view


# ---------------------------------------------------------------- 媒体（只按 id）

def _media_response(path: Path) -> FileResponse:
    suffix = path.suffix.lower()
    media_type = {".mp4": "video/mp4", ".mov": "video/quicktime",
                  ".webm": "video/webm", ".mkv": "video/x-matroska",
                  ".png": "image/png", ".jpg": "image/jpeg",
                  ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(
        suffix, "application/octet-stream")
    return FileResponse(path, media_type=media_type)


@router.get("/references/{reference_id}/media")
def get_reference_media(reference_id: str) -> FileResponse:
    """参考视频本体。**路径由服务端解析，URL 里只有 id**（契约 §11）。"""
    with SessionLocal() as db:
        ref = _reference_or_404(db, reference_id)
        path = Path(ref.media_path) if ref.media_path else None
    if path is None or not path.is_file():
        raise _err(404, "MEDIA_NOT_AVAILABLE", "媒体未就位（先调用 acquire）")
    return _media_response(path)


@router.get("/references/{reference_id}/frames/{evidence_id}")
def get_evidence_frame(reference_id: str, evidence_id: str) -> FileResponse:
    """取样帧图片（"人能点开每个关键判断，看到对应视频与时间片"）。

    两道校验缺一不可：①证据必须属于**这条**参考视频；
    ②产物必须是**图片**（不许借这个端点把媒体本体换个路由读出来）。
    """
    with SessionLocal() as db:
        row = db.get(models.EvidenceItem, evidence_id)
        if row is None or row.reference_id != reference_id:
            # 不区分"不存在"与"不属于这条" —— 后者不该给探测者任何提示
            raise _err(404, "EVIDENCE_NOT_FOUND", f"该参考视频下没有证据 {evidence_id}")
        artifact = row.artifact_id
    path = Path(artifact)
    if path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
        raise _err(400, "NOT_AN_IMAGE", "该证据的产物不是图片（帧端点只提供取样帧）")
    if not path.is_file():
        raise _err(404, "ARTIFACT_MISSING", f"产物文件不存在：{path.name}")
    return _media_response(path)


# ---------------------------------------------------------------- 模板

class FamilyIn(BaseModel):
    """取用/新建模板族（幂等键是**内容键**，不是名字）。

    为什么需要这个端点：`POST /template-groups/{id}/extract` 要求族已存在，
    但若没有"登记族"的路，全新库上就**永远出不了第一版模板** ——
    "人能点开模板里的每个关键判断"这句关卡话就无从达成。
    族由内容键定义（`category/mechanism/presentation`），名字只是标签。
    """

    category: str = Field(min_length=1)
    mechanism: str = Field(min_length=1)
    presentation: str = Field(min_length=1)
    name: str | None = Field(default=None, description="族名；留空则按内容键拼一个")
    note: str | None = None


@router.post("/template-families")
def create_template_family(body: FamilyIn) -> dict[str, Any]:
    """按内容键取/建模板族（幂等）。**同名不同键 = 两个族；同键改名 = 一族。**"""
    name = (body.name or f"{body.category}·{body.mechanism}·{body.presentation}").strip()
    with SessionLocal() as db:
        row, created = store.ensure_template_family(
            db, name=name, category=body.category, mechanism=body.mechanism,
            presentation=body.presentation, note=body.note)
        db.commit()
        return {"ok": True, "created": created, "family": row.to_dict(),
                "group_key": {"category": row.category, "mechanism": row.mechanism,
                              "presentation": row.presentation},
                "note": "族按内容键幂等：改名不产生新族（用 PATCH 改），不同键即使同名也是两个族"}


class FamilyPatchIn(BaseModel):
    name: str = Field(min_length=1)


@router.patch("/template-families/{family_id}")
def rename_template_family(family_id: str, body: FamilyPatchIn) -> dict[str, Any]:
    """给族改名。**不产生新族、不动已有版本**（T17："模板名不是唯一键"）。"""
    with SessionLocal() as db:
        try:
            row = store.rename_template_family(db, family_id, body.name)
        except store.StoreError as exc:
            raise _err(404, "FAMILY_NOT_FOUND", str(exc)) from exc
        db.commit()
        return {"ok": True, "family": row.to_dict(),
                "note": "只改了标签；内容键与已有版本都不受影响"}


@router.get("/template-families")
def list_template_families() -> dict[str, Any]:
    """模板族 + 每个族的最新版本摘要。

    ⚠️ 族是**按内容键**（`category/mechanism/presentation`）聚合的，名字只是标签：
    ``name`` 与 ``group_key`` 一起给出来，界面才不会把"改名"误读成"新模板"。
    """
    with SessionLocal() as db:
        fams = db.execute(select(models.TemplateFamily).order_by(
            models.TemplateFamily.created_at)).scalars().all()
        items = []
        for f in fams:
            versions = db.execute(select(models.TemplateVersion).where(
                models.TemplateVersion.family_id == f.id
            ).order_by(models.TemplateVersion.version.desc())).scalars().all()
            latest = versions[0] if versions else None
            items.append({
                **f.to_dict(),
                # 与版本视图**同一个形状**：前端两处都要展示内容键，
                # 各写各的必有一处漏字段（本项目已栽过一次）
                "group_key": {"category": f.category, "mechanism": f.mechanism,
                              "presentation": f.presentation},
                "version_count": len(versions),
                "versions": [{"id": v.id, "version": v.version, "status": v.status,
                              "samples": len(v.sample_ids or []),
                              "created_at": v.created_at.isoformat(sep=" ", timespec="seconds")
                              if v.created_at else None} for v in versions],
                "latest": {"id": latest.id, "version": latest.version,
                           "status": latest.status,
                           "unique_videos": (latest.evidence_summary or {}).get("unique_videos"),
                           "authors": (latest.evidence_summary or {}).get("authors"),
                           "max_author_share": (latest.evidence_summary or {}).get("max_author_share"),
                           "required": [r.get("feature") for r in
                                        ((latest.body or {}).get("required") or [])]}
                if latest else None,
            })
        return {"items": items, "count": len(items),
                "thresholds": {"min_unique_videos": models.TEMPLATE_MIN_UNIQUE_VIDEOS,
                               "min_authors": models.TEMPLATE_MIN_AUTHORS,
                               "max_author_share": models.TEMPLATE_MAX_AUTHOR_SHARE},
                "note": "族名可改、不是唯一键；同一内容结构的改名不产生新族"}


class ExtractIn(BaseModel):
    """从样本抽模板（契约 §11：`sample_ids`）。

    ⚠️ `sample_ids` 收的是**拆解版本 id**（`breakdown_versions.id`），
    每个样本 = "一条参考视频的一次拆解"。样本身份在服务端按 **reference** 去重：
    同一条视频的两个版本会被拒。

    **为什么必须拒（把机制说准，别照抄想当然的说法）**：
    草案里的特征矩阵是 ``{sample_id: 特征判定}``，而 `sample_id` 就是 `reference_id`。
    所以同一视频的两个版本进来时**不会**把分母撑大（`total` 仍是 1），
    也**不会**让 `unique_videos` 虚高（`len(set(...))` 还是 1）——
    真正的后果是**后一条静默覆盖前一条**：被顶掉的那一条可能是信息更全的那一版
    （例如带画面观测的版本被"跳过观测器"的重拆版顶掉），
    而版本里照样记着"2 条样本"。**报告看起来完全正常**，这才是不加守卫最坏的地方。
    两道守卫：`sampling.load_samples`（按 reference 去重）+
    `template._assert_unique_samples`（矩阵建键前再查一次）。
    """

    sample_ids: list[str] = Field(min_length=1)
    name: str | None = Field(default=None, description="族名；留空则用内容键拼一个")
    duration_range_ms: tuple[int, int] | None = None
    note: str | None = None


@router.post("/template-groups/{family_id}/extract")
def extract_template(family_id: str, body: ExtractIn) -> dict[str, Any]:
    """校验门槛并产出模板版本（或**观察版**）。

    门槛不过时**照样落库**，但状态是 `OBSERVATION`、`required` 为空 ——
    "样本不足"必须留下痕迹，而不是拒绝写入（拒绝会让人以为"这条模板不存在"）。
    """
    with SessionLocal() as db:
        fam = db.get(models.TemplateFamily, family_id)
        if fam is None:
            raise _err(404, "FAMILY_NOT_FOUND", f"模板族不存在：{family_id}")
        try:
            samples = sampling.load_samples(db, body.sample_ids)
        except sampling.SamplingError as exc:
            raise _err(422, "BAD_SAMPLES", str(exc)) from exc

        try:
            draft = T.build_draft(
                group=T.group_key(category=fam.category, mechanism=fam.mechanism,
                                  presentation=fam.presentation),
                samples=samples,
                duration_range_ms=body.duration_range_ms,
                min_unique_videos=models.TEMPLATE_MIN_UNIQUE_VIDEOS,
                min_authors=models.TEMPLATE_MIN_AUTHORS,
                max_share=models.TEMPLATE_MAX_AUTHOR_SHARE)
        except ValueError as exc:
            # `build_draft` 的第二道守卫（重复 sample_id ⇒ 静默覆盖）抛的是 ValueError。
            # 不当成 500：这是**调用方的样本集有问题**，属于 4xx，
            # 且必须把原因原样带出去，否则界面上只会看到"服务器错误"。
            raise _err(422, "BAD_SAMPLES", str(exc)) from exc
        row, created = store.save_template_version(db, draft, family_id=fam.id)
        db.commit()
        return {
            "ok": True, "created": created,
            "family": fam.to_dict(),
            "version": row.to_dict(),
            # draft 视图带上"特征达标但这一版不敢当硬要求"的差额（见 template.py）
            "draft": draft.to_dict(),
            "is_observation": row.status == "OBSERVATION",
            "note": ("样本门槛未过 ⇒ 只能出观察版（required 为空）"
                     if row.status == "OBSERVATION"
                     else "门槛已过 ⇒ 可出候选版"),
        }


@router.get("/template-versions/{version_id}")
def get_template_version(version_id: str) -> dict[str, Any]:
    """模板版本详情：分母表 + 门槛证据 + required/observable_only + 迁移历史。"""
    with SessionLocal() as db:
        row = db.get(models.TemplateVersion, version_id)
        if row is None:
            raise _err(404, "VERSION_NOT_FOUND", f"模板版本不存在：{version_id}")
        fam = db.get(models.TemplateFamily, row.family_id)
        return {
            "version": row.to_dict(),
            "family": fam.to_dict() if fam else None,
            "feature_support": row.feature_support or [],
            "required": (row.body or {}).get("required") or [],
            "observable_only": (row.body or {}).get("observable_only") or [],
            "limits": {
                "duration_range_ms": (row.body or {}).get("duration_range_ms"),
                "duration_policy": (row.body or {}).get("duration_policy"),
                "claims_policy": (row.body or {}).get("claims_policy"),
                "watermark_policy": (row.body or {}).get("watermark_policy"),
            },
            "thresholds": (row.body or {}).get("thresholds") or {},
            "transitions": [t.to_dict() for t in trans.transitions_of(db, row.id)],
            "allowed_targets": list(trans.allowed_targets(row.status)),
            "note": "版本不可变：改判据或换样本都会产生新版本，旧版本按 id 继续可解析",
        }


class TransitionIn(BaseModel):
    target_state: str = Field(description="OBSERVATION / TRIAL / CANDIDATE / ACTIVE / RETIRED")
    reason: str = Field(description="必须给出理由（落库，事后可复盘）")
    person: str | None = Field(default=None, description="发起人；TRIAL/ACTIVE/RETIRED 必填")
    expected_version: int | None = Field(
        default=None, description="界面看到的版本号（乐观锁）；与当前不一致返回 409")


@router.post("/template-versions/{version_id}/transition")
def transition_template(version_id: str, body: TransitionIn) -> dict[str, Any]:
    """状态迁移（契约 §11：**门槛与人工权限校验**）。

    ⚠️ 三条闸门（见 `services/multimodal/transition.py`）：
    ①目标为 `ACTIVE`/`CANDIDATE` 时门槛必须已过（**不能靠人工把观察版说成能用的**）；
    ②`TRIAL`/`ACTIVE`/`RETIRED` 必须记录发起人（自动化只产出 OBSERVATION/CANDIDATE）；
    ③`reason` 必填并落进 append-only 的 `template_transitions`。
    """
    with SessionLocal() as db:
        row = db.get(models.TemplateVersion, version_id)
        if row is None:
            raise _err(404, "VERSION_NOT_FOUND", f"模板版本不存在：{version_id}")
        try:
            result = trans.transition(
                db, row, target_state=body.target_state, reason=body.reason,
                person=body.person, expected_version=body.expected_version)
        except trans.TransitionError as exc:
            status = {"VERSION_CONFLICT": 409, "NOOP": 409}.get(exc.code, 422)
            raise _err(status, exc.code, str(exc)) from exc
        db.commit()
        return {**result, "version": row.to_dict()}
