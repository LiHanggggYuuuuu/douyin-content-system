"""素材/打标 API 路由。"""
import copy
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config
from ..database import get_db
from ..models import Asset, Folder
from ..services import auto_tag, embedding, hints as hints_svc, probe, retrieval, vision

router = APIRouter(prefix="/api", tags=["assets"])

ALLOWED_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".ts"}


# ---------------------------------------------------------------- 上传
def _parse_shot_at(raw: str | None):
    """拍摄时间：接受 ISO 日期或日期时间。**解析不了就报错**，不静默丢掉。"""
    if raw is None or not str(raw).strip():
        return None
    from datetime import datetime

    text = str(raw).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        raise HTTPException(
            400, f"拍摄时间 {text!r} 无法解析，请用 ISO 格式（如 2026-10-03 或 2026-10-03T14:30:00）")


def _segment_shots(db: Session, asset: Asset, *, force: bool = False) -> dict:
    """入库时切镜头 + 探质量 + 归口播边界（契约 §3 ``asset_shots``；P5.2）。

    ``force=False``（默认）时，已切过镜头的素材**不重切** —— 重切会冲掉人工调过的
    边界（``replace_shots_for_asset`` 只保留 ``human:`` 前缀的那些，但没必要的
    重跑仍是浪费）。重复导入同一份文件时，如果上一次没切成功（比如转写器当时
    不可用），这一次会补上 —— 这正是 T21「重复导入同一文件」该有的行为。

    ⚠️ **失败不吞、也不让整个上传失败**：切镜头是入库的**附加**动作，
    素材本身已经合法落库。失败如实记进返回值，界面照它提示"重新导入以补齐索引"。
    """
    from ..services import asset_index

    if not force and asset_index.list_shots(db, asset.id):
        return {"ok": True, "skipped": "already_indexed",
                "shot_count": len(asset_index.list_shots(db, asset.id))}
    declared = [b["variant_id"] for b in asset_index.list_bindings(db, asset.id)]
    try:
        plan = asset_index.plan_shots(asset.file_path, variant_ids=declared)
        shots = asset_index.replace_shots_for_asset(db, asset=asset, plan=plan)
        return {
            "ok": True, "probe_status": plan.probe_status,
            "shot_count": len(shots),
            "transcript_status": plan.transcript_status,
            "scene_meta": plan.scene_meta,
            "notes": list(plan.notes),
        }
    except asset_index.AssetIndexError as exc:
        return {"ok": False, "code": exc.code, "message": exc.message}
    except Exception as exc:                                    # noqa: BLE001
        return {"ok": False, "code": "SHOT_INDEX_FAILED",
                "message": f"{type(exc).__name__}: {exc}"}


@router.post("/assets/upload")
def upload_asset(
    file: UploadFile = File(...),
    rights_scope: str | None = Form(None),
    shot_at: str | None = Form(None),
    license_note: str | None = Form(None),
    variant_ids: list[str] | None = Form(None),
    db: Session = Depends(get_db),
):
    """素材入库（契约 §11：``multipart ＋ 身份候选``，**入库不自动 ready**）。

    P5 批次 2 起，入库这一步就记录身份与来源事实（此前这些字段在**任何地方**
    都不存在，所以"素材归属哪个规格"只能靠事后猜）：

    - ``content_hash``：内容 sha256，同内容**精确去重**（T21「相同 hash 不重复占用」）；
    - ``rights_scope`` / ``shot_at`` / ``license_note``（主 PRD §9、实施手册 P5.2）；
    - ``variant_ids``（可重复表单字段）：**身份候选**。只登记，**不确认** ——
      主 PRD §9「不靠视觉自动确认身份」，同理也不靠"上传"这个动作自动确认。
      确认走 ``PATCH /api/v1/assets/{id}/identity``。

    ⚠️ ``rights_scope`` 留空即 NULL（**用途未确认**），**不默认** ``self_shot``：
    替业主声明权利不是实现者能做的事。
    """
    from ..services import asset_index

    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(400, f"不支持的文件类型 {ext}，支持: {sorted(ALLOWED_EXT)}")

    # ⚠️ **先校验、后写盘**：任何参数错误都必须在落盘之前抛出。
    #    否则接口报 400、素材却已经留在库里和磁盘上，成为一条"报错了但存在"的脏数据。
    try:
        rights = asset_index.validate_rights_scope(rights_scope)
        candidates = asset_index.assert_variants_exist(db, variant_ids or [])
    except asset_index.AssetIndexError as exc:
        raise HTTPException(400, f"{exc.code}: {exc.message}")
    confirm_shot_at = _parse_shot_at(shot_at)

    import uuid
    uid = uuid.uuid4().hex[:12]
    safe_name = f"{uid}{ext}"
    dest = config.MEDIA_DIR / safe_name

    size = 0
    with open(dest, "wb") as f:
        while chunk := file.file.read(1024 * 1024):
            f.write(chunk)
            size += len(chunk)
            if size > config.MAX_UPLOAD_MB * 1024 * 1024:
                f.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(413, f"超过上传上限 {config.MAX_UPLOAD_MB}MB")

    # ---- 内容去重：先算哈希，再决定是"新入库"还是"复用原片" ----
    content_hash = asset_index.compute_content_hash(dest)
    existing = asset_index.find_by_content_hash(db, content_hash)
    if existing is not None:
        # 原片已在库：**不覆盖、不新增文件**，只登记这次新的业务引用。
        # 磁盘上刚写下的这份是同一份字节，删掉就是"相同 hash 不重复占用"。
        dest.unlink(missing_ok=True)
        bindings = asset_index.declare_candidates(
            db, asset=existing, variant_ids=candidates,
            evidence={"source": "upload_candidate", "original_filename": file.filename})
        db.commit()
        db.refresh(existing)
        # 上一次可能没切成功（例如转写器当时不可用）⇒ 这次补齐索引（已有则不重切）
        shots_info = _segment_shots(db, existing)
        db.commit()
        return {"ok": True, "data": {
            "asset": existing.to_dict(with_paths=True),
            "deduplicated": True,
            "deduplicated_against_hash": content_hash,
            "auto_tag": None,
            "bindings": asset_index.list_bindings(db, existing.id),
            "identity_state": asset_index.identity_state(db, existing.id),
            "shots": shots_info,
        }}

    asset = Asset(filename=file.filename or safe_name,
                  file_path=str(dest), status="uploading",
                  content_hash=content_hash, rights_scope=rights,
                  shot_at=confirm_shot_at, license_note=license_note)
    db.add(asset)
    try:
        db.commit()
    except IntegrityError:
        # 并发上传同一份内容：唯一索引挡住了第二条。这不是错误，是去重生效。
        db.rollback()
        dest.unlink(missing_ok=True)
        existing = asset_index.find_by_content_hash(db, content_hash)
        if existing is None:            # 不是去重能解释的冲突 ⇒ 如实抛出去
            raise
        asset_index.declare_candidates(db, asset=existing, variant_ids=candidates,
                                       evidence={"source": "upload_candidate"})
        db.commit()
        db.refresh(existing)
        shots_info = _segment_shots(db, existing)
        db.commit()
        return {"ok": True, "data": {
            "asset": existing.to_dict(with_paths=True),
            "deduplicated": True,
            "deduplicated_against_hash": content_hash,
            "auto_tag": None,
            "bindings": asset_index.list_bindings(db, existing.id),
            "identity_state": asset_index.identity_state(db, existing.id),
            "shots": shots_info,
        }}
    db.refresh(asset)

    # 身份候选（只登记，不确认）
    asset_index.declare_candidates(
        db, asset=asset, variant_ids=candidates,
        evidence={"source": "upload_candidate", "original_filename": file.filename})

    # 抽封面
    thumb = config.THUMB_DIR / f"{asset.id}.jpg"
    probe.extract_frame(dest, thumb, time_sec=0.5)
    if thumb.exists():
        asset.thumb_path = str(thumb)

    # 自动打标（A/B + 启发式 C 建议）
    try:
        result = auto_tag.run_auto_tag(asset)
    except RuntimeError as e:
        db.delete(asset)
        db.commit()
        dest.unlink(missing_ok=True)
        raise HTTPException(400, f"视频解析失败: {e}")

    db.commit()
    db.refresh(asset)

    # P5：入库即建镜头索引（切分 + 质量信号 + 口播句边界）。
    # 这是本接口**最重**的一步（整片解码 + 转写），耗时随片长增长，已如实写进报告。
    shots_info = _segment_shots(db, asset)
    db.commit()
    db.refresh(asset)
    return {"ok": True, "data": {
        "asset": asset.to_dict(with_paths=True),
        "deduplicated": False,
        "auto_tag": result,
        "bindings": asset_index.list_bindings(db, asset.id),
        "identity_state": asset_index.identity_state(db, asset.id),
        "shots": shots_info,
    }}


# ---------------------------------------------------------------- 检索
@router.get("/assets")
def list_assets(
    keyword: str = "", tags: str = "", layer: str = "",
    status: str = "", min_duration: float | None = None,
    max_duration: float | None = None, aspect: str = "",
    starred: bool | None = None, folder_id: int | None = None,
    min_upload_time: str = "", max_upload_time: str = "",
    rights_scope: str = "", identity_state: str = "",
    production_ready: bool | None = None,
    page: int = 1, page_size: int = 24,
    db: Session = Depends(get_db),
):
    """素材库列表。

    P5 批次 6：新增 ``rights_scope`` / ``identity_state`` / ``production_ready``
    三个筛选维（主 PRD §9 就绪门槛）。**``production_ready`` 默认不过滤** ——
    浏览要能看到全部，传 ``production_ready=true`` 才只出**生产候选**。
    每条素材都带 ``readiness`` 明细（缺哪一项写哪一项）。
    """
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    try:
        data = retrieval.search_assets(
            db, keyword=keyword, tags=tag_list, layer=layer or None,
            status=status or None, min_duration=min_duration, max_duration=max_duration,
            aspect=aspect or None, starred=starred, folder_id=folder_id,
            min_upload_time=min_upload_time or None, max_upload_time=max_upload_time or None,
            rights_scope=rights_scope or None, identity_state=identity_state or None,
            production_ready=production_ready,
            page=page, page_size=page_size,
        )
    except ValueError as exc:
        raise HTTPException(400, detail={
            "code": "INVALID_FILTER", "message": str(exc)})
    return {"ok": True, "data": data}


# ---------------------------------------------------------------- 语义检索（pgvector + BGE-M3）
@router.get("/assets/semantic-search")
def semantic_search(q: str, k: int = 12, status: str = "",
                    db: Session = Depends(get_db)):
    """语义检索：查询文本 → BGE-M3 嵌入 → pgvector 余弦距离 TOP-K。

    PG 未启用 pgvector 时返回 501 提示。
    """
    from sqlalchemy import text
    vec = embedding.embed_text(q)
    if vec is None:
        raise HTTPException(503, "ollama BGE-M3 不可用，请检查 ollama 服务与模型")
    sql = text("""
        SELECT id, filename, duration, width, height, fps, aspect_ratio, status, tags, starred, thumb_path,
               1 - (embedding <=> CAST(:vec AS vector)) AS score
        FROM assets
        WHERE embedding IS NOT NULL
          AND (:status = '' OR status = :status)
        ORDER BY embedding <=> CAST(:vec AS vector)
        LIMIT :k
    """)
    try:
        rows = db.execute(sql, {"vec": vec, "k": k, "status": status}).mappings().all()
    except Exception as e:
        raise HTTPException(501, f"pgvector 未启用或未建向量索引: {str(e)[:120]}")
    items = [dict(r) for r in rows]
    for it in items:
        it["score"] = round(it["score"], 4)
        it["thumb_url"] = f"/thumbs/{it['id']}.jpg" if it.get("thumb_path") else None
        it.pop("thumb_path", None)
    return {"ok": True, "data": {"items": items, "query": q}}


@router.post("/assets/{asset_id}/reembed")
def reembed_asset(asset_id: int, db: Session = Depends(get_db)):
    """为素材生成/更新语义向量（打标变化后手动触发）。"""
    from sqlalchemy import text
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    vec = embedding.embed_text(embedding.asset_to_text(a.tags or {}, a.filename))
    if vec is None:
        raise HTTPException(503, "ollama BGE-M3 不可用")
    try:
        db.execute(text("UPDATE assets SET embedding = CAST(:vec AS vector) WHERE id = :id"),
                   {"vec": vec, "id": asset_id})
        db.commit()
    except Exception as e:
        raise HTTPException(501, f"pgvector 未启用: {str(e)[:120]}")
    return {"ok": True, "data": {"id": asset_id, "dim": len(vec)}}


@router.get("/assets/{asset_id}")
def get_asset(asset_id: int, db: Session = Depends(get_db)):
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    return {"ok": True, "data": a.to_dict(with_paths=True)}


# ---------------------------------------------------------------- 打标
class TagPayload(BaseModel):
    layer: str = Field(pattern="^[ABCDE]$")
    tags: list[str] = []
    replace: bool = False          # True: 整层替换；False: 追加


@router.patch("/assets/{asset_id}/tags")
def patch_tags(asset_id: int, payload: TagPayload, db: Session = Depends(get_db)):
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    # 必须先拷贝再修改：JSON 列原地修改后赋值，SQLAlchemy 因新旧值相等会跳过 UPDATE
    cur = copy.deepcopy(a.tags or {})
    cur.setdefault(payload.layer, [])
    names = [t for t in payload.tags if t]
    if payload.replace:
        cur[payload.layer] = names
    else:
        for t in names:
            if t not in cur[payload.layer]:
                cur[payload.layer].append(t)
    a.tags = cur
    db.commit()
    return {"ok": True, "data": a.to_dict(with_paths=True)}


class SuggestionApply(BaseModel):
    include: list[str] = []     # 采纳的建议 tag 名（含层前缀可选）
    exclude: list[str] = []     # 驳回的建议 tag 名


@router.post("/assets/{asset_id}/apply-suggestion")
def apply_suggestion(asset_id: int, payload: SuggestionApply, db: Session = Depends(get_db)):
    """一键采纳/驳回 AI 建议（C 层置信建议区）。"""
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    cur = copy.deepcopy(a.tags or {})
    cur.setdefault("C", [])
    for name in payload.include:
        if name and name not in cur["C"]:
            cur["C"].append(name)
    if payload.exclude:
        cur["C"] = [t for t in cur["C"] if t not in set(payload.exclude)]
    a.tags = cur
    db.commit()
    return {"ok": True, "data": a.to_dict(with_paths=True)}


class ConfirmPayload(BaseModel):
    tags: dict[str, list[str]] | None = None     # 提交前最后一轮补标（可空）


@router.post("/assets/{asset_id}/confirm")
def confirm_asset(asset_id: int, payload: ConfirmPayload, db: Session = Depends(get_db)):
    """人工确认打标完成 → 置为 ready（就绪门控：剪辑引擎只选 ready）。"""
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    if payload.tags:
        cur = copy.deepcopy(a.tags or {})
        for layer, names in payload.tags.items():
            cur[layer] = list(names)
        a.tags = cur

    cur = a.tags or {}
    e_tags = cur.get("E", [])
    # 就绪门控最小校验：E 层质量分级必填，且非"不可用"
    if not any(t.endswith("级") for t in e_tags):
        raise HTTPException(400, "就绪前必须完成 E 层质量分级（S/A/B/C）")
    if "不可用" in e_tags:
        raise HTTPException(400, "标记为'不可用'的素材不能就绪，请修正或删除")

    a.status = "ready"
    db.commit()
    return {"ok": True, "data": a.to_dict(with_paths=True)}


# ---------------------------------------------------------------- 打标工作台
@router.get("/workspace/{asset_id}/hints")
def get_hints(asset_id: int, db: Session = Depends(get_db)):
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    return {"ok": True, "data": hints_svc.hints_for_asset(a, db)}


class BatchTagPayload(BaseModel):
    asset_ids: list[int]
    layer: str = Field(pattern="^[ABCDE]$")
    tags: list[str] = []
    replace: bool = False


@router.post("/workspace/batch-tag")
def batch_tag(payload: BatchTagPayload, db: Session = Depends(get_db)):
    """批量打标（PRD A3 P0）：同批次素材 D 层批量套用。"""
    if not payload.asset_ids:
        raise HTTPException(400, "请选择素材")
    updated = []
    for aid in payload.asset_ids:
        a = db.get(Asset, aid)
        if not a:
            continue
        cur = copy.deepcopy(a.tags or {})
        cur.setdefault(payload.layer, [])
        if payload.replace:
            cur[payload.layer] = list(payload.tags)
        else:
            for t in payload.tags:
                if t not in cur[payload.layer]:
                    cur[payload.layer].append(t)
        a.tags = cur
        updated.append(aid)
    db.commit()
    return {"ok": True, "data": {"updated": len(updated), "asset_ids": updated}}


# ---------------------------------------------------------------- 删除 / 星标
@router.delete("/assets/{asset_id}")
def delete_asset(asset_id: int, db: Session = Depends(get_db)):
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    fp = Path(a.file_path)
    if fp.exists():
        fp.unlink()
    db.delete(a)
    db.commit()
    return {"ok": True, "data": {"id": asset_id}}


@router.post("/assets/{asset_id}/star")
def star_asset(asset_id: int, starred: bool = True, db: Session = Depends(get_db)):
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    a.starred = starred
    db.commit()
    return {"ok": True, "data": a.to_dict(with_paths=True)}


# ---------------------------------------------------------------- 文件夹（G-12，PRD A1）
class FolderPayload(BaseModel):
    name: str


@router.get("/folders")
def list_folders(db: Session = Depends(get_db)):
    """文件夹列表（含每个文件夹的素材数）。"""
    folders = db.query(Folder).order_by(Folder.created_at.asc()).all()
    counts: dict[int, int] = {}
    for row in db.query(Asset.folder_id).all():
        if row.folder_id:
            counts[row.folder_id] = counts.get(row.folder_id, 0) + 1
    return {"ok": True, "data": {"items": [{
        "id": f.id, "name": f.name, "asset_count": counts.get(f.id, 0),
        "created_at": str(f.created_at)[:19] if f.created_at else None,
    } for f in folders]}}


@router.post("/folders")
def create_folder(payload: FolderPayload, db: Session = Depends(get_db)):
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "文件夹名不能为空")
    if db.query(Folder).filter(Folder.name == name).first():
        raise HTTPException(400, "文件夹已存在")
    f = Folder(name=name)
    db.add(f)
    db.commit()
    db.refresh(f)
    return {"ok": True, "data": {"id": f.id, "name": f.name}}


@router.delete("/folders/{folder_id}")
def delete_folder(folder_id: int, db: Session = Depends(get_db)):
    f = db.get(Folder, folder_id)
    if not f:
        raise HTTPException(404, "文件夹不存在")
    # 素材移出该文件夹（folder_id 置空），不删素材
    for a in db.query(Asset).filter(Asset.folder_id == folder_id).all():
        a.folder_id = None
    db.delete(f)
    db.commit()
    return {"ok": True, "data": {"id": folder_id}}


class AssetFolderPayload(BaseModel):
    folder_id: int | None = None


@router.patch("/assets/{asset_id}/folder")
def set_asset_folder(asset_id: int, payload: AssetFolderPayload, db: Session = Depends(get_db)):
    """素材归属文件夹（folder_id=null 表示移出）。"""
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(404, "素材不存在")
    if payload.folder_id is not None and not db.get(Folder, payload.folder_id):
        raise HTTPException(404, "文件夹不存在")
    a.folder_id = payload.folder_id
    db.commit()
    return {"ok": True, "data": {"id": asset_id, "folder_id": a.folder_id}}
