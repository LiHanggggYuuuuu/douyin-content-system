"""素材/打标 API 路由。"""
import copy
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import config
from ..database import get_db
from ..models import Asset, Folder
from ..services import auto_tag, embedding, hints as hints_svc, probe, retrieval, vision

router = APIRouter(prefix="/api", tags=["assets"])

ALLOWED_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".ts"}


# ---------------------------------------------------------------- 上传
@router.post("/assets/upload")
def upload_asset(file: UploadFile = File(...), db: Session = Depends(get_db)):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(400, f"不支持的文件类型 {ext}，支持: {sorted(ALLOWED_EXT)}")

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

    asset = Asset(filename=file.filename or safe_name,
                  file_path=str(dest), status="uploading")
    db.add(asset)
    db.commit()
    db.refresh(asset)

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
    return {"ok": True, "data": {"asset": asset.to_dict(with_paths=True),
                                 "auto_tag": result}}


# ---------------------------------------------------------------- 检索
@router.get("/assets")
def list_assets(
    keyword: str = "", tags: str = "", layer: str = "",
    status: str = "", min_duration: float | None = None,
    max_duration: float | None = None, aspect: str = "",
    starred: bool | None = None, folder_id: int | None = None,
    min_upload_time: str = "", max_upload_time: str = "",
    page: int = 1, page_size: int = 24,
    db: Session = Depends(get_db),
):
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    data = retrieval.search_assets(
        db, keyword=keyword, tags=tag_list, layer=layer or None,
        status=status or None, min_duration=min_duration, max_duration=max_duration,
        aspect=aspect or None, starred=starred, folder_id=folder_id,
        min_upload_time=min_upload_time or None, max_upload_time=max_upload_time or None,
        page=page, page_size=page_size,
    )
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
