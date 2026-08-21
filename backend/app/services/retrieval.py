"""素材检索：关键词 + 标签过滤 + 时间/时长/画幅筛选（PRD A4）。

M0 用 SQL 基础过滤 + 内存标签过滤（素材量级千条内 < 1s）；
P1 换 pgvector 语义检索时保留本模块接口签名。
"""
from sqlalchemy.orm import Session

from ..models import Asset


def search_assets(
    db: Session,
    *,
    keyword: str = "",
    tags: list[str] | None = None,
    layer: str | None = None,          # 限定标签匹配层
    status: str | None = None,
    min_duration: float | None = None,
    max_duration: float | None = None,
    aspect: str | None = None,
    starred: bool | None = None,
    folder_id: int | None = None,
    min_upload_time: str | None = None,   # YYYY-MM-DD（含当天起）
    max_upload_time: str | None = None,   # YYYY-MM-DD（含当天止）
    page: int = 1,
    page_size: int = 24,
) -> dict:
    q = db.query(Asset)
    if status:
        q = q.filter(Asset.status == status)
    if min_duration is not None:
        q = q.filter(Asset.duration >= min_duration)
    if max_duration is not None:
        q = q.filter(Asset.duration <= max_duration)
    if aspect:
        q = q.filter(Asset.aspect_ratio == aspect)
    if starred is not None:
        q = q.filter(Asset.starred == starred)
    if folder_id is not None:
        q = q.filter(Asset.folder_id == folder_id)
    # G-9：上传时间范围筛选（PRD A4「时间」维度）
    if min_upload_time:
        q = q.filter(Asset.upload_time >= f"{min_upload_time} 00:00:00")
    if max_upload_time:
        q = q.filter(Asset.upload_time <= f"{max_upload_time} 23:59:59")
    if keyword:
        like = f"%{keyword}%"
        q = q.filter(Asset.filename.like(like))

    assets = q.order_by(Asset.upload_time.desc()).all()

    # 内存标签过滤（M0 量级足够）
    tag_set = set(tags or [])
    if tag_set:
        assets = [a for a in assets if tag_set <= set(a.tag_list(layer))]

    total = len(assets)
    start = (page - 1) * page_size
    items = assets[start:start + page_size]
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [a.to_dict(with_paths=True) for a in items],
    }
