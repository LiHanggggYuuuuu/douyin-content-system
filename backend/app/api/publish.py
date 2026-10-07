"""环节④⑤ API：发布记录（手动录入，不自动发布）+ 数据回流（metrics 录入）。

合规：不自动发布；发布状态/平台/链接由人工录入。数据支持单条录入 + CSV 批量导入。

⚠️ **P6.4（T26）起，发布走 ``services/publication.py``**：发布记录指向**最终文件 hash**，
同一输出发到两个账号 = 两条独立 ``publication_id``，指标可挂到具体发布上。
本模块只做参数校验 + 状态码映射（实施手册 §3：「不把业务计算写在路由里」）。
"""
import csv
import io
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Metrics, VideoOut
from ..services import publication as pub_svc

router = APIRouter(prefix="/api/publish", tags=["publish"])


def _pub_error(exc: pub_svc.PublicationError) -> HTTPException:
    """发布类错误 → 状态码。409 = "现在的状态不允许这个动作"（可改），400 = 入参本身错。"""
    code = 400 if exc.code in (pub_svc.INVALID_FIELD,) else 409
    return HTTPException(code, f"{exc.code}: {exc.message}")


def _metric_dict(m: Metrics) -> dict:
    return {
        "id": m.id, "video_out_id": m.video_out_id,
        "publication_id": m.publication_id,
        "play": m.play, "like": m.like, "comment": m.comment, "share": m.share,
        "favorite": m.favorite, "follow_gain": m.follow_gain,
        "completion_rate": m.completion_rate, "source": m.source,
        "is_invested": m.is_invested,
        "fetch_time": str(m.fetch_time)[:19] if m.fetch_time else None,
    }


# ---------------------------------------------------------------- 发布记录
class PublishPayload(BaseModel):
    """契约 §11 ``POST /publications`` 的入参（``final_render_id`` 走路径参数）。"""

    platform: str = "抖音"
    #: 平台账号标识。同一输出发到两个账号就是两条发布 —— 账号是发布身份的一部分。
    account_id: str = "default"
    #: 平台视频ID。**必填**：没有它就无法与平台回流数据对上，也无法满足
    #: 契约 §3 的 ``unique(platform, account_id, platform_video_id)``。
    platform_video_id: str = ""
    link: str = ""
    title: str = ""
    published_at: datetime | None = None
    traffic_type: str = "organic"
    product_mapping: dict | None = None
    price_context: dict | None = None
    created_by: str | None = None


@router.post("/{video_out_id}/mark-published")
def mark_published(video_out_id: int, payload: PublishPayload, db: Session = Depends(get_db)):
    """人工标记成片已发布（手动发布，系统不自动发布）**并登记发布记录**。

    ⚠️ P6.4（T26）起这里**不是**"随便标一下"：它复核发布前置条件 ——
    ① 成片已通过审核（机械必检 + 业务必检 + 人工复核）；
    ② **当前文件 == 被质检/复核的那个文件**（主 PRD §10 C-03「不能用精修前的时间轴
       假装实际发布版本」）⇒ 否则 409 ``STALE_RENDER``。
    做不到这两条却还能"标记已发布"，等于给"沿用旧 QA 和哈希发布"留了后门。
    """
    v = db.get(VideoOut, video_out_id)
    if not v:
        raise HTTPException(404, "成片不存在")
    try:
        out = pub_svc.create_publication(
            db, v, platform=payload.platform, account_id=payload.account_id,
            platform_video_id=payload.platform_video_id, url=payload.link,
            title=payload.title, published_at=payload.published_at,
            traffic_type=payload.traffic_type, product_mapping=payload.product_mapping,
            price_context=payload.price_context, created_by=payload.created_by)
    except pub_svc.PublicationError as exc:
        raise _pub_error(exc) from exc

    if not out["reused"]:
        # 状态位仍由**人工入口**改（原文「不自动标记可发布」；同理不自动标记"已发布"）。
        v.status = "已发布"
        db.commit()
    pub = out["publication"]
    return {"ok": True, "data": {"id": v.id, "status": v.status,
                                 "publication_id": pub.id,
                                 "file_hash": pub.file_hash,
                                 "platform": pub.platform, "account_id": pub.account_id,
                                 "platform_video_id": pub.platform_video_id,
                                 "link": pub.url, "title": pub.title,
                                 "reused": out["reused"], "note": out["note"]}}


class ReingestPayload(BaseModel):
    """精修后重新导入（主 PRD §10 C-03「重新导入为新版本并重新质检」）。"""

    new_path: str
    created_by: str | None = None


@router.post("/{video_out_id}/reingest")
def reingest_final_render(video_out_id: int, payload: ReingestPayload,
                          db: Session = Depends(get_db)):
    """把精修后的最终文件**重新入库为新版本**（新版本的两份报告留空 ⇒ 必须重审）。"""
    v = db.get(VideoOut, video_out_id)
    if not v:
        raise HTTPException(404, "成片不存在")
    try:
        out = pub_svc.ingest_final_render(db, v, new_path=payload.new_path,
                                          created_by=payload.created_by)
    except pub_svc.PublicationError as exc:
        raise _pub_error(exc) from exc
    new = out["video_out"]
    return {"ok": True, "data": {
        "video_out_id": new.id, "created": out["created"],
        "previous_hash": out["previous_hash"], "file_hash": out["file_hash"],
        # 「这次比的是什么」如实透出：旧版报告里的记录 / 旧版文件当前内容 /
        # 无从比对（旧版没留报告且新旧同一个文件）。避免读的人以为"比过了"。
        "previous_hash_source": out.get("previous_hash_source"),
        "status": new.status,
        "quality_report": new.quality_report, "review_report": new.review_report,
        "note": out["note"]}}


class PublicationCreate(PublishPayload):
    final_render_id: int


@router.post("/publications")
def create_publication(payload: PublicationCreate, db: Session = Depends(get_db)):
    """契约 §11 ``POST /publications``：``final_render_id`` + 平台ID/链接、挂品、时间。

    预期「检查最终审核，幂等」⇒ 未过审 409 ``PUBLISH_UNAPPROVED``；文件换过
    409 ``STALE_RENDER``；同一 (平台,账号,视频ID) 重复提交返回原记录。
    """
    v = db.get(VideoOut, payload.final_render_id)
    if not v:
        raise HTTPException(404, "成片不存在")
    try:
        out = pub_svc.create_publication(
            db, v, platform=payload.platform, account_id=payload.account_id,
            platform_video_id=payload.platform_video_id, url=payload.link,
            title=payload.title, published_at=payload.published_at,
            traffic_type=payload.traffic_type, product_mapping=payload.product_mapping,
            price_context=payload.price_context, created_by=payload.created_by)
    except pub_svc.PublicationError as exc:
        raise _pub_error(exc) from exc
    data = pub_svc.publication_dict(out["publication"])
    data["reused"] = out["reused"]
    data["note"] = out["note"]
    data["metrics_count"] = pub_svc.metrics_count_of(db, out["publication"].id)
    return {"ok": True, "data": data}


@router.get("/publications")
def list_publications(video_out_id: int = 0, db: Session = Depends(get_db)):
    """读回发布记录（只读，无副作用）。同一成片的多次发布各自一条。"""
    items = pub_svc.list_publications(db, video_out_id or None)
    return {"ok": True, "data": {"items": [pub_svc.publication_dict(p) for p in items]}}



# ---------------------------------------------------------------- 数据回流
class MetricsPayload(BaseModel):
    play: int = 0
    like: int = 0
    comment: int = 0
    share: int = 0
    favorite: int = 0
    follow_gain: int = 0
    completion_rate: float | None = None
    is_invested: bool = False
    source: str = "手动录入"
    #: P6.4（T26）：把指标挂到**具体哪一次发布**上（T26 预期「指标不混在作品 ID 上」）。
    #: 可空：不填就只按作品归属（历史口径），填了就必须是这条作品自己的发布。
    publication_id: str | None = None


@router.post("/{video_out_id}/metrics")
def add_metrics(video_out_id: int, payload: MetricsPayload, db: Session = Depends(get_db)):
    v = db.get(VideoOut, video_out_id)
    if not v:
        raise HTTPException(404, "成片不存在")
    try:
        pub_svc.assert_publication_belongs(db, payload.publication_id, video_out_id)
    except pub_svc.PublicationError as exc:
        raise _pub_error(exc) from exc
    m = Metrics(video_out_id=video_out_id, **payload.model_dump())
    db.add(m)
    db.commit()
    db.refresh(m)
    return {"ok": True, "data": _metric_dict(m)}


def parse_rate(v) -> float | None:
    """完播率解析：小数(0.35)或百分号(35%)。空返回 None。"""
    if v is None:
        return None
    s = str(v).strip()
    if s == "":
        return None
    if "%" in s:
        return float(s.replace("%", "").strip()) / 100.0
    return float(s)


def parse_bool(v) -> bool:
    """投流标记解析：1/true/yes/是 为真。"""
    return str(v or "").strip().lower() in ("1", "true", "yes", "是")


@router.post("/metrics/import-csv")
def import_metrics(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """CSV 批量导入。

    列：video_out_id（精确匹配）或 title/标题（按发布标题模糊匹配）；
    play/like/comment/share/favorite/follow_gain/completion_rate/is_invested。
    completion_rate 支持小数(0.35)或百分号(35%)；is_invested 支持 1/true/是。
    """
    def _resolve_video_out(row) -> VideoOut | None:
        """优先 video_out_id 精确匹配；否则按标题模糊匹配发布标题。"""
        vid_str = (row.get("video_out_id") or "").strip()
        if vid_str:
            try:
                return db.get(VideoOut, int(vid_str))
            except ValueError:
                pass
        title = (row.get("title") or row.get("标题") or row.get("视频标题") or "").strip()
        if title:
            for v in db.query(VideoOut).filter(VideoOut.publish_title.isnot(None)).all():
                if v.publish_title and (title in v.publish_title or v.publish_title in title):
                    return v
        return None

    content = file.file.read().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(content))
    imported, errors = 0, []
    for i, row in enumerate(reader, start=2):
        try:
            v = _resolve_video_out(row)
            if v is None:
                raise ValueError("无法匹配成片（缺 video_out_id 或标题不匹配）")
            # 契约 §8 导入模板带 publication_id ⇒ 指标可落到**具体哪一次发布**上
            pid = (row.get("publication_id") or "").strip() or None
            if pid:
                pub_svc.assert_publication_belongs(db, pid, v.id)
            db.add(Metrics(
                video_out_id=v.id,
                publication_id=pid,
                play=int(float(row.get("play") or 0)),
                like=int(float(row.get("like") or 0)),
                comment=int(float(row.get("comment") or 0)),
                share=int(float(row.get("share") or 0)),
                favorite=int(float(row.get("favorite") or 0)),
                follow_gain=int(float(row.get("follow_gain") or 0)),
                completion_rate=parse_rate(row.get("completion_rate")),
                is_invested=parse_bool(row.get("is_invested")),
                source="CSV导入",
            ))
            imported += 1
        except Exception as e:
            errors.append(f"第{i}行: {str(e)[:80]}")
    db.commit()
    return {"ok": True, "data": {"imported": imported, "errors": errors[:10]}}


@router.get("/metrics")
def list_metrics(video_out_id: int = 0, publication_id: str = "",
                 db: Session = Depends(get_db)):
    q = db.query(Metrics).order_by(Metrics.fetch_time.desc())
    if video_out_id:
        q = q.filter(Metrics.video_out_id == video_out_id)
    if publication_id:
        q = q.filter(Metrics.publication_id == publication_id)
    items = q.limit(200).all()
    return {"ok": True, "data": {"items": [_metric_dict(m) for m in items]}}
