"""环节④⑤ API：发布记录（手动录入，不自动发布）+ 数据回流（metrics 录入）。

合规：不自动发布；发布状态/平台/链接由人工录入。数据支持单条录入 + CSV 批量导入。
"""
import csv
import io
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Metrics, VideoOut

router = APIRouter(prefix="/api/publish", tags=["publish"])


def _metric_dict(m: Metrics) -> dict:
    return {
        "id": m.id, "video_out_id": m.video_out_id,
        "play": m.play, "like": m.like, "comment": m.comment, "share": m.share,
        "favorite": m.favorite, "follow_gain": m.follow_gain,
        "completion_rate": m.completion_rate, "source": m.source,
        "is_invested": m.is_invested,
        "fetch_time": str(m.fetch_time)[:19] if m.fetch_time else None,
    }


# ---------------------------------------------------------------- 发布记录
class PublishPayload(BaseModel):
    platform: str = "抖音"
    link: str = ""
    title: str = ""


@router.post("/{video_out_id}/mark-published")
def mark_published(video_out_id: int, payload: PublishPayload, db: Session = Depends(get_db)):
    """人工标记成片已发布（手动发布，系统不自动发布）。记录标题供 CSV 回流传匹配。"""
    v = db.get(VideoOut, video_out_id)
    if not v:
        raise HTTPException(404, "成片不存在")
    v.status = "已发布"
    v.publish_platform = payload.platform
    v.publish_link = payload.link
    v.publish_title = payload.title
    v.publish_time = datetime.now()
    db.commit()
    return {"ok": True, "data": {"id": v.id, "status": v.status,
                                 "platform": v.publish_platform, "link": v.publish_link,
                                 "title": v.publish_title}}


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


@router.post("/{video_out_id}/metrics")
def add_metrics(video_out_id: int, payload: MetricsPayload, db: Session = Depends(get_db)):
    v = db.get(VideoOut, video_out_id)
    if not v:
        raise HTTPException(404, "成片不存在")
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
            db.add(Metrics(
                video_out_id=v.id,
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
def list_metrics(video_out_id: int = 0, db: Session = Depends(get_db)):
    q = db.query(Metrics).order_by(Metrics.fetch_time.desc())
    if video_out_id:
        q = q.filter(Metrics.video_out_id == video_out_id)
    items = q.limit(200).all()
    return {"ok": True, "data": {"items": [_metric_dict(m) for m in items]}}
