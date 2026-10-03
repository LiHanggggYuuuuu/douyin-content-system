"""素材检索：关键词 + 标签过滤 + 时间/时长/画幅筛选（PRD A4）。

M0 用 SQL 基础过滤 + 内存标签过滤（素材量级千条内 < 1s）；
P1 换 pgvector 语义检索时保留本模块接口签名。

P5 批次 6 新增「**就绪**」这一维（主 PRD §9「素材就绪门槛」）
------------------------------------------------------------
素材库**浏览**与**生产候选**是两件事：

- 浏览要能看到**全部** —— 包括 ``reference`` 与尚未确认身份的，否则人无法去
  "确认可用区间 / 排除区间"（主 PRD §9），也看不到"为什么它没进候选"；
- 生产候选**只能出就绪的** —— §10 硬过滤第一条「非参考素材」，§9「reference
  绝不进入生产候选」。

⇒ ``production_ready`` 默认 ``None``（**不过滤**，返回全部，向后兼容）；
传 ``True`` 才只出就绪素材。**每条素材都带 ``readiness`` 明细**，界面据此
逐项解释（缺哪一项），而不是给一个折算分数。
"""
from sqlalchemy.orm import Session

from ..models import Asset
from . import asset_index

#: 身份状态的合法取值（与 ``asset_index`` 一致，这里用常量表达避免拼错）
IDENTITY_VALUES = (
    asset_index.IDENTITY_UNASSIGNED,
    asset_index.IDENTITY_CANDIDATE,
    asset_index.IDENTITY_CONFIRMED,
)


def _decorate(asset: Asset, readiness: asset_index.AssetReadiness) -> dict:
    data = asset.to_dict(with_paths=True)
    data["readiness"] = readiness.as_dict()
    data["production_ready"] = readiness.ready
    # ⚠️ `identity_state` 是**派生值**（来自 asset_products 的绑定），`to_dict` 里没有。
    #    检索**早就能按它筛**（`identity_state=` 这个参数），但载荷里一直没给 ⇒
    #    界面只能永远显示"身份未指派"。UI 真实点击探针实测踩到：
    #    素材明明已确认身份，卡片上还是"身份未指派"。
    #    能筛的字段就该看得见 —— 从已经算好的 readiness.detail 里取，不重复查库。
    data["identity_state"] = readiness.detail.get("identity_state")
    return data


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
    rights_scope: str | None = None,      # self_shot / licensed / reference
    identity_state: str | None = None,    # UNASSIGNED / CANDIDATE / CONFIRMED
    production_ready: bool | None = None, # None = 不过滤；True = 只出就绪
    check_file: bool = True,              # "文件可读"这一条是否真探文件系统
    page: int = 1,
    page_size: int = 24,
) -> dict:
    if identity_state is not None and identity_state not in IDENTITY_VALUES:
        raise ValueError(
            f"未知身份状态 {identity_state!r}，允许值：{list(IDENTITY_VALUES)}")
    if rights_scope is not None and rights_scope not in asset_index.RIGHTS_SCOPES:
        raise ValueError(
            f"未知来源权利类型 {rights_scope!r}，允许值："
            f"{sorted(asset_index.RIGHTS_SCOPES)}")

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
    if rights_scope:
        # 列上有索引；这一维能在 SQL 里做掉
        q = q.filter(Asset.rights_scope == rights_scope)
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

    # 就绪门槛（主 PRD §9）。**身份 / 就绪**这两维只能算出来（是派生值，不是列），
    # 所以要么对全量算（要过滤时），要么只对当页算（只展示时）—— 别为翻第 1 页
    # 去算全库。
    ready_filter = production_ready is not None
    identity_filter = identity_state is not None
    if ready_filter or identity_filter:
        readiness = asset_index.assess_assets_readiness(db, assets, check_file=check_file)
        if identity_filter:
            assets = [a for a in assets
                      if readiness[a.id].detail["identity_state"] == identity_state]
        if ready_filter:
            assets = [a for a in assets if readiness[a.id].ready == production_ready]
        total = len(assets)
        start = (page - 1) * page_size
        items = assets[start:start + page_size]
    else:
        total = len(assets)
        start = (page - 1) * page_size
        items = assets[start:start + page_size]
        readiness = asset_index.assess_assets_readiness(db, items, check_file=check_file)

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [_decorate(a, readiness[a.id]) for a in items],
    }
