"""发布记录（Publication）与"精修后重新入库" —— 主 PRD §10 C-03 / 契约 §3 §11 / 验收 **T26**。

T26 原文：

    **操作：** 在剪映修改已批准成片并重新导出；尝试沿用旧 QA 和哈希发布；将同一输出发布到两个账号。
    **预期：** 新文件重新入库与审核；发布绑定最终 hash。两次发布拥有独立 publication_id，
    指标不混在作品 ID 上。

主 PRD §10 C-03 原文：

    「剪映精修后须把最终文件**重新导入为新版本并重新质检**，**发布记录指向最终文件 hash**；
      **不能用精修前的时间轴假装实际发布版本**。……**同文件多次发布是不同 Publication**。」

本模块把上面四句话落成四个可判定的动作
--------------------------------------

1. ``ingest_final_render`` —— 「重新导入为**新版本**并重新质检」：新文件 hash 与旧版的不同，
   就**新建一条成片**（新版本），且**不带**旧版的两份报告（⇒ 必须重跑，不能沿用）。
   同 hash 则视为同一版本，不新增（幂等）。
   ⚠️ 「旧版 hash」取**旧版落盘报告的记录**而非现读旧文件 —— 剪映重导会**覆盖同一路径**，
   那时旧文件已被新内容顶掉，拿它当基准等于把文件和自己比（见 ``previous_hash_of``）。
2. ``assert_fresh_render`` —— 「**不能用精修前的时间轴假装实际发布版本**」：发布前必须证明
   **此刻磁盘上这个文件**就是被质检/复核的那个文件。判据是 hash 比对，不是"路径没变"
   （剪映重导通常**覆盖同一个路径**，路径相同而内容不同恰恰是本案的常态）。
3. ``assert_publishable`` —— 发布前重算「能否发布」，**人工那层取自库里落盘的复核报告**。
4. ``create_publication`` —— 「发布记录指向最终文件 hash」：把**发布当时**的 hash **固化**进
   发布行；两次发布各自一条（``publication_id`` 独立）；同一 (平台,账号,视频ID) 重复提交
   幂等命中同一行。

⚠️ 三条"不做"（本批边界）
------------------------

* **不自动发布**：本模块只登记人工给的发布结果，从不调用任何平台接口。
* **不改 ``video_outs.status``**：主 PRD §10 C-03「**不自动标记可发布**」的精神同样适用于
  "不自动标记已发布"；状态位留给既有的人工入口（``mark_published``）。
* **不动生产门控 / 不跑分析**：本批只证 T26。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from ..models import Metrics, Publication, VideoOut
from . import quality_gate as qg

#: 未通过审核（机械必检/业务必检/人工复核任一层没过）⇒ 拒绝发布。
PUBLISH_UNAPPROVED = "PUBLISH_UNAPPROVED"
#: 当前文件与"被质检/复核的那个文件"不是同一个 ⇒ 拒绝沿用旧 QA 和哈希发布。
STALE_RENDER = "STALE_RENDER"
#: 文件读不到（路径为空或不可读）⇒ 无从计算绑定 hash。
FILE_MISSING = "FILE_MISSING"
#: 同一 (平台,账号,视频ID) 已绑定到**另一条成片**。
PLATFORM_VIDEO_TAKEN = "PLATFORM_VIDEO_TAKEN"
#: 入参缺失/非法。
INVALID_FIELD = "INVALID_FIELD"


class PublicationError(RuntimeError):
    """发布/重入库被拒。``code`` 供 API 层映射状态码，``message`` 直接给人看。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ------------------------------------------------------------------ 判据
def reviewed_hash(vo: VideoOut) -> str | None:
    """**被质检的那个文件**的 sha256（取自落盘的机械必检报告）。

    ⚠️ 只认报告里那一格，**不**现算 ``file_path`` 的 hash —— 现算出来的是"今天"的哈希，
    正是 T26 要防的那种"拿现在顶替当时"。
    """
    stored = vo.quality_report or {}
    tech = stored.get("technical") or {}
    value = tech.get("file_hash")
    return value or None


def publish_verdict(vo: VideoOut) -> dict:
    """用**落盘**的两份报告重算"能否发布"（人工那层从库里的复核报告重建）。"""
    review = qg.ReviewReport.from_stored(vo.review_report)
    return qg.publishable_from_stored(vo.quality_report, review)


def assert_publishable(vo: VideoOut) -> dict:
    verdict = publish_verdict(vo)
    if not verdict.get("publishable"):
        reasons = verdict.get("blocking_reasons") or ["（报告未给出具体原因）"]
        raise PublicationError(PUBLISH_UNAPPROVED,
                               "成片未通过审核，不得发布：" + "；".join(reasons))
    return verdict


def assert_fresh_render(vo: VideoOut) -> str:
    """证明"现在磁盘上这个文件 == 被质检/复核的那个文件"，返回绑定的 hash。

    主 PRD §10 C-03：「**不能用精修前的时间轴假装实际发布版本**」。
    """
    bound = reviewed_hash(vo)
    if not bound:
        raise PublicationError(
            STALE_RENDER,
            "该成片没有质检报告里的文件 hash，无从证明要发布的就是被审核的那一版")
    review = qg.ReviewReport.from_stored(vo.review_report)
    if review is None or review.file_hash != bound:
        raise PublicationError(STALE_RENDER, "人工复核未绑定本次质检文件，请重新复核")
    if not vo.file_path:
        raise PublicationError(FILE_MISSING, "成片没有文件路径，无从计算发布绑定 hash")
    current = qg.file_hash_of(vo.file_path)
    if current is None:
        raise PublicationError(FILE_MISSING, f"成片文件读不到：{vo.file_path}")
    if current != bound:
        raise PublicationError(
            STALE_RENDER,
            "当前文件与被质检/复核的文件不是同一个 ⇒ 拒绝沿用旧 QA 和哈希发布"
            f"（被审核 {bound[:12]}…／当前 {current[:12]}…）")
    return bound


# ------------------------------------------------------------------ 入库（新版本）
def previous_hash_of(source: VideoOut, new_path: str) -> tuple[str | None, str]:
    """旧版**内容 hash** 与它的**来源** —— "这次比的是什么"必须能说出来。

    主 PRD §10 C-03 的场景是「剪映重导**覆盖同一路径**」。那时"旧版路径上此刻的字节"
    已经变成新内容，拿它当旧 hash 等于**把文件和自己比**，结论永远是"没变" ——
    操作员的这次精修就永远登记不进来。

    所以优先取**落盘报告的记录**（``reviewed_hash``：被质检/被审核的那一份）。只有
    旧版根本没有报告可依时，才退回现读旧文件；而若新文件与旧文件**就是同一个文件**，
    则**承认无从比对**（返回 ``None``），而不是编一个"内容相同"的结论。

    返回 ``(hash | None, 依据)``，依据取值：
    ``recorded_report`` / ``old_file`` / ``same_path_without_record`` / ``no_previous_file``。
    """
    recorded = reviewed_hash(source)
    if recorded:
        return recorded, "recorded_report"
    if not source.file_path:
        return None, "no_previous_file"
    try:
        same_file = Path(source.file_path).resolve() == Path(new_path).resolve()
    except OSError:                       # 路径不可解析（超长/非法）⇒ 不武断
        same_file = False
    if same_file:
        return None, "same_path_without_record"
    return qg.file_hash_of(source.file_path), "old_file"


_BASIS_LABEL = {
    "recorded_report": "旧版落盘报告里记录的文件 hash",
    "old_file": "旧版文件当前内容",
    "same_path_without_record": "（旧版没留报告，且新旧就是同一个文件）",
    "no_previous_file": "（旧版没有文件路径）",
}


def ingest_final_render(db: Session, source: VideoOut, *, new_path: str,
                        created_by: str | None = None) -> dict:
    """把**精修后的最终文件**重新导入为**新版本**（主 PRD §10 C-03 原句）。

    - 新文件 hash 与旧版**不同** ⇒ 新建一条 ``video_outs``（新版本），
      两份报告**留空**（``quality_report`` / ``review_report`` = ``None``）⇒ 必须重跑重审；
    - 新文件 hash 与旧版**相同** ⇒ 还是同一版，**不新增**（幂等），如实上报 ``created=False``；
    - 无从比对（旧版没留报告 + 新旧同一个文件 / 旧版没有文件路径）⇒ 照新建，
      并如实记录 ``previous_hash=None`` 与 ``previous_hash_source``。

    ⚠️ 「旧版内容 hash」**优先取旧版落盘报告的记录**，不是现读旧文件：剪映重导会
    覆盖同一路径，那时候旧文件已经不存在了（见 ``previous_hash_of``）。

    ⚠️ 刻意**不**复制 ``render_command``：精修文件不是本工程 FFmpeg 渲出来的，
    复制过去等于伪造"这份成片是用那几条命令渲的"。留 ``None`` 是事实。
    """
    new_hash = qg.file_hash_of(new_path)
    if new_hash is None:
        raise PublicationError(FILE_MISSING, f"新文件读不到：{new_path}")
    old_hash, basis = previous_hash_of(source, new_path)
    if old_hash is not None and new_hash == old_hash:
        return {"video_out": source, "created": False, "previous_hash": old_hash,
                "file_hash": new_hash, "previous_hash_source": basis,
                "note": "新文件与旧版内容相同（hash 一致；比对依据："
                        f"{_BASIS_LABEL[basis]}）⇒ 不是新版本，未新增记录"}

    new = VideoOut(
        template_id=source.template_id,
        asset_ids=list(source.asset_ids or []),
        draft_path=source.draft_path,
        file_path=new_path,
        status="生成中",
        binding_state=source.binding_state,
        segments=source.segments,
        subtitles=source.subtitles,
        copywriting=source.copywriting,
        # 计划是"照着哪份计划排的"这一事实，精修不改变它；带上它，退回指向的范围才还在。
        plan_id=source.plan_id,
        # ⚠️ 两份报告**必须为空**：精修换了文件，旧 QA/复核对**新文件**不成立。
        quality_report=None,
        review_report=None,
        render_command=None,
    )
    db.add(new)
    db.commit()
    db.refresh(new)
    return {"video_out": new, "created": True, "previous_hash": old_hash,
            "file_hash": new_hash, "previous_hash_source": basis,
            "created_by": created_by,
            "note": "已重新入库为新版本；两份报告留空 ⇒ 需重新质检与复核后才可发布"}


# ------------------------------------------------------------------ 发布
def find_publication(db: Session, *, platform: str, account_id: str,
                     platform_video_id: str) -> Publication | None:
    return (db.query(Publication)
            .filter(Publication.platform == platform,
                    Publication.account_id == account_id,
                    Publication.platform_video_id == platform_video_id)
            .one_or_none())


def create_publication(db: Session, vo: VideoOut, *, platform: str, account_id: str,
                       platform_video_id: str, url: str | None = None,
                       title: str | None = None, published_at: datetime | None = None,
                       traffic_type: str = "organic",
                       product_mapping: dict | None = None,
                       price_context: dict | None = None,
                       created_by: str | None = None) -> dict:
    """登记一次发布（契约 §11 ``POST /publications``：``final_render_id``、查最终审核、幂等）。

    顺序是有讲究的：
    1. **入参非空**（平台/账号/视频ID 三者缺一，就无法与平台数据对上，登记了也没用）；
    2. **幂等命中**（同一三元组已存在）⇒ 直接返回那一条，**不再**跑审核/新鲜度守卫。
       理由：那次发布**已经发生**，重复提交同一个平台视频ID 是在"回看历史"，
       不是"再发一次"；此时文件后来变没变与那次发布无关；
    3. 首次登记才跑 ``assert_publishable`` + ``assert_fresh_render``；
    4. 把**发布当时**的 hash 固化进 ``file_hash``。
    """
    for name, value in (("platform", platform), ("account_id", account_id),
                        ("platform_video_id", platform_video_id)):
        if not str(value or "").strip():
            raise PublicationError(INVALID_FIELD, f"{name} 不能为空（否则无法与平台数据对上）")

    existing = find_publication(db, platform=platform, account_id=account_id,
                                platform_video_id=platform_video_id)
    if existing is not None:
        if existing.render_id != vo.id:
            raise PublicationError(
                PLATFORM_VIDEO_TAKEN,
                f"平台视频 {platform}/{account_id}/{platform_video_id} 已绑定成片 "
                f"#{existing.render_id}，不能改挂到 #{vo.id}")
        return {"publication": existing, "reused": True, "verdict": None,
                "note": "同 (平台,账号,视频ID) 已登记过 ⇒ 幂等命中，未新增"}

    verdict = assert_publishable(vo)
    bound = assert_fresh_render(vo)

    pub = Publication(
        id=str(uuid.uuid4()),
        render_id=vo.id,
        file_hash=bound,
        platform=platform,
        account_id=account_id,
        platform_video_id=platform_video_id,
        url=url,
        title=title,
        published_at=published_at or datetime.now(),
        product_mapping=product_mapping,
        price_context=price_context,
        traffic_type=traffic_type,
        status="PUBLISHED",
        created_by=created_by,
    )
    db.add(pub)
    db.commit()
    db.refresh(pub)
    return {"publication": pub, "reused": False, "verdict": verdict,
            "note": "发布记录已绑定最终文件 hash"}


# ------------------------------------------------------------------ 指标归属
def assert_publication_belongs(db: Session, publication_id: str | None,
                               video_out_id: int) -> Publication | None:
    """复核"H2：指标挂到的发布，必须是这条作品的发布"。

    T26 预期「指标**不混在作品 ID 上**」。反过来也要守住：不许把 A 作品的指标
    挂到 B 作品的那次发布上 —— 那等于用一次错配污染两条数据。
    """
    if not publication_id:
        return None
    pub = db.get(Publication, publication_id)
    if pub is None:
        raise PublicationError(INVALID_FIELD, f"发布记录不存在：{publication_id}")
    if pub.render_id != video_out_id:
        raise PublicationError(
            INVALID_FIELD,
            f"发布 {publication_id} 属于成片 #{pub.render_id}，不能挂到 #{video_out_id} 的指标上")
    return pub


def list_publications(db: Session, video_out_id: int | None = None) -> list[Publication]:
    q = db.query(Publication).order_by(Publication.published_at.desc(), Publication.id)
    if video_out_id:
        q = q.filter(Publication.render_id == video_out_id)
    return q.limit(500).all()


def publication_dict(pub: Publication) -> dict:
    return {
        "publication_id": pub.id,
        "render_id": pub.render_id,
        "file_hash": pub.file_hash,
        "platform": pub.platform,
        "account_id": pub.account_id,
        "platform_video_id": pub.platform_video_id,
        "url": pub.url,
        "title": pub.title,
        "published_at": str(pub.published_at)[:19] if pub.published_at else None,
        "product_mapping": pub.product_mapping,
        "price_context": pub.price_context,
        "traffic_type": pub.traffic_type,
        "status": pub.status,
        "created_by": pub.created_by,
    }


def metrics_count_of(db: Session, publication_id: str) -> int:
    return (db.query(Metrics)
            .filter(Metrics.publication_id == publication_id).count())


__all__ = [
    "PUBLISH_UNAPPROVED", "STALE_RENDER", "FILE_MISSING", "PLATFORM_VIDEO_TAKEN",
    "INVALID_FIELD", "PublicationError",
    "reviewed_hash", "publish_verdict", "assert_publishable", "assert_fresh_render",
    "ingest_final_render", "previous_hash_of", "find_publication", "create_publication",
    "assert_publication_belongs", "list_publications", "publication_dict",
    "metrics_count_of",
]
