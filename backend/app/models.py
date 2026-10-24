"""PRD 6.2 核心数据模型。五服务模块共用一套 ORM。"""
import json
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, JSON,
    String, Text, UniqueConstraint, func, text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def _json_dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


# ---------------------------------------------------------------- 素材 / 标签
class Asset(Base):
    """素材。tags 结构: {"A": [...], "B": [...], "C": [...], "D": [...], "E": [...]}"""
    __tablename__ = "assets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filename: Mapped[str] = mapped_column(String(255))
    file_path: Mapped[str] = mapped_column(String(1024))
    proxy_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    thumb_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    duration: Mapped[float] = mapped_column(Float, default=0)          # 秒
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    fps: Mapped[float] = mapped_column(Float, default=0)
    bitrate_kbps: Mapped[int] = mapped_column(Integer, default=0)
    file_size: Mapped[int] = mapped_column(Integer, default=0)         # 字节
    aspect_ratio: Mapped[str] = mapped_column(String(16), default="")  # 9:16 / 16:9 / 1:1 / 其它
    has_audio: Mapped[bool] = mapped_column(Boolean, default=False)

    # ---- P5：素材身份与来源（主 PRD §9 / 契约 §3 / 实施手册 P5.2）----
    # 内容 sha256：同内容**精确去重**（T21「相同 hash 不重复占用」）。
    # ⚠️ 旧行一律留 NULL —— 它们是 P5 之前入库的，**当时没有哈希事实**；
    #    绝不拿"现在算出来的值"回填（那就是为旧数据编造当时不存在的观测）。
    content_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, unique=True, index=True)
    # 来源权利类型：self_shot / licensed / reference（主 PRD §9 原文）。
    # ⚠️ NULL = **用途未确认**，不是"默认可生产"。门控把 NULL 直接判为未确认。
    rights_scope: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    # 拍摄时间（P5.2「记录…拍摄时间」）。未知记 null，**不用上传时间顶替**。
    shot_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 授权信息（P5.2「…和授权信息」）。自由文本备注，不做结构化解析。
    license_note: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # 状态机: uploading → auto_tagged(待人工) → ready（门控：仅 ready 可被剪辑选中）
    status: Mapped[str] = mapped_column(String(32), default="uploading",
                                        index=True)
    tags: Mapped[dict] = mapped_column(JSON, default=dict)             # {layer: [name,...]}

    starred: Mapped[bool] = mapped_column(Boolean, default=False)
    folder_id: Mapped[int | None] = mapped_column(ForeignKey("folders.id",
                                                             ondelete="SET NULL"),
                                                  nullable=True)  # nit6：DB 层引用完整性
    upload_time: Mapped[datetime] = mapped_column(DateTime, default=func.now(), index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), onupdate=func.now())

    def tag_list(self, layer: str | None = None) -> list[str]:
        tags = self.tags or {}
        if layer:
            return tags.get(layer, [])
        return [t for layer_tags in tags.values() for t in layer_tags]

    def to_dict(self, with_paths: bool = False) -> dict:
        d = {
            "id": self.id, "filename": self.filename, "duration": round(self.duration, 2),
            "width": self.width, "height": self.height, "fps": round(self.fps, 2),
            "bitrate_kbps": self.bitrate_kbps, "file_size": self.file_size,
            "aspect_ratio": self.aspect_ratio, "has_audio": self.has_audio,
            "status": self.status, "tags": self.tags or {},
            "starred": self.starred, "folder_id": self.folder_id,
            "upload_time": self.upload_time.isoformat() if self.upload_time else None,
            # P5：身份与来源事实（读回口径与写入口径一致，未知一律 null）
            "content_hash": self.content_hash,
            "rights_scope": self.rights_scope,
            "shot_at": self.shot_at.isoformat() if self.shot_at else None,
            "license_note": self.license_note,
        }
        if with_paths:
            from pathlib import Path
            from urllib.parse import quote
            d["file_url"] = f"/media/{quote(Path(self.file_path).name)}" if self.file_path else None
            d["thumb_url"] = f"/thumbs/{self.id}.jpg" if self.thumb_path else None
        return d


class Tag(Base):
    """标签字典。type: 硬/信号/镜头/语义/主观；source: 自动/AI建议/人工"""
    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    layer: Mapped[str] = mapped_column(String(4))       # A/B/C/D/E
    type: Mapped[str] = mapped_column(String(16))       # 硬/信号/镜头/语义/主观
    source: Mapped[str] = mapped_column(String(16), default="人工")  # 自动/AI建议/人工
    group: Mapped[str | None] = mapped_column(String(32), nullable=True)  # 如: 展示动作/卖点/场景/情绪氛围
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class Folder(Base):
    """素材文件夹（PRD 6.2 Asset.folder_id 落地，A1 按项目分目录的组织维度）。"""
    __tablename__ = "folders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


# ---------------------------------------------------------------- 爆款 / 模板
class ViralVideo(Base):
    __tablename__ = "viral_videos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_url: Mapped[str] = mapped_column(String(1024))
    local_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)  # 本地文件（爆款解析用，不进入素材库）
    title: Mapped[str] = mapped_column(String(512), default="")
    author: Mapped[str] = mapped_column(String(255), default="")
    duration: Mapped[float] = mapped_column(Float, default=0)
    likes: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)     # None=未采集
    comments: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    shares: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    parse_status: Mapped[str] = mapped_column(String(32), default="待拆解")  # 待拆解/已拆解/拆解失败
    breakdown: Mapped[dict | None] = mapped_column(JSON, nullable=True)      # video-breakdown 输出
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


class Template(Base):
    __tablename__ = "templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(64), default="")            # 赛道
    source_viral_ids: Mapped[list] = mapped_column(JSON, default=list)
    structure: Mapped[dict | None] = mapped_column(JSON, nullable=True)      # 段落数组
    target_duration: Mapped[float] = mapped_column(Float, default=0)
    aspect_ratio: Mapped[str] = mapped_column(String(16), default="9:16")
    subtitle_style: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="候选")  # 候选/实验/定型/淘汰
    confidence: Mapped[float] = mapped_column(Float, default=0)
    sample_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


# ---------------------------------------------------------------- 成片 / 指标
class VideoOut(Base):
    __tablename__ = "video_outs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"), nullable=True)
    asset_ids: Mapped[list] = mapped_column(JSON, default=list)
    draft_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    file_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="生成中")  # 生成中/待微调/已发布
    # P1：商品绑定状态（契约 §3）。旧库中无商品关系的成片迁移时标 LEGACY_UNBOUND：
    # 允许查看/下载，但不能冒充已通过新生产门控；新的正式生产入口必须走商品绑定。
    binding_state: Mapped[str] = mapped_column(
        String(32), default="UNBOUND", server_default="UNBOUND", index=True
    )  # UNBOUND / LEGACY_UNBOUND / BOUND
    publish_platform: Mapped[str | None] = mapped_column(String(64), nullable=True)
    publish_link: Mapped[str | None] = mapped_column(String(512), nullable=True)
    publish_title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    publish_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    degrade_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    segments: Mapped[list | None] = mapped_column(JSON, nullable=True)  # 成片段落 [{segment,asset_id,file,duration}]
    subtitles: Mapped[list | None] = mapped_column(JSON, nullable=True)  # 转写字幕 [{start,end,text}]（全局时间轴）
    copywriting: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # 发布文案 {title,topics,first_comment}
    # P6 质量门控（主 PRD §10 C-03）。机械必检与人工复核**分两列存** ——
    # 原文「机械通过独立于人工内容审核」，合成一列就没法在事后证明"人工那层做过没"。
    # ⚠️ 契约 §3 的目标落点是 ``render_versions.technical_report`` / ``review_report``；
    # 本列是**该概念的扩展列映射**（契约 §3 明写「新增表或扩展列映射上述概念，
    # 实施者需在迁移报告中逐项说明映射」），等成片中心改走 ``render_versions``
    # 时再把这两份报告迁过去。
    #   quality_report ← render_versions.technical_report（机械必检）
    #   review_report  ← render_versions.review_report（人工复核签署）
    quality_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    review_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # P6.1：这份成片由哪份 ``edit_plans`` 渲染而来（契约 §3 ``render_versions.plan_id``）。
    # ⚠️ **可空**：P6.1 之前的成片（含 ``LEGACY_UNBOUND``）与预览成片都没有计划
    #    ⇒ 留 NULL，**不回填、不编造"当时用的是哪份计划"**（与 ``content_hash`` 同理）。
    plan_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    # P6.3（T23）：本次渲染**实际用的 FFmpeg 步骤**（参数数组的逐条摘要 + 返回码 + plan_hash）。
    # 实施手册 §10 P6.2：「使用**参数数组**调用进程…**保存编码命令摘要**」。
    # ⚠️ 可空且**不回填**：老成片当时没有这个事实，留 NULL，不拿"现在跑一遍的命令"顶替。
    # ⚠️ 契约 §3 的目标落点是 ``render_versions``；本列是**该概念的扩展列映射**
    #    （见 ``alembic/versions/p6a1r0e0n0d1_render_command.py`` 的逐项映射表）。
    render_command: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


class Metrics(Base):
    __tablename__ = "metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    video_out_id: Mapped[int] = mapped_column(ForeignKey("video_outs.id"), index=True)
    #: P6.4（T26）：这条指标属于**哪一次发布**。主 PRD §10 C-03 原文「同文件多次发布是
    #: 不同 Publication」+ T26 预期「指标**不混在作品 ID 上**」⇒ 指标必须能落到发布上。
    #: ⚠️ **可空、不回填**：P6.4 之前录入的指标当时只有作品 id 这个归属，留 NULL 是历史事实；
    #:    拿"现在这条作品发过哪几次"去反推旧指标的发布，等于替历史编观测。
    #: ⚠️ 不加外键：SQLite 的 ``ALTER TABLE ADD COLUMN`` 不支持带外键，加了在隔离库上会静默丢。
    #:    与 ``video_outs.plan_id`` 同一约定。
    publication_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    play: Mapped[int] = mapped_column(Integer, default=0)
    like: Mapped[int] = mapped_column(Integer, default=0)
    comment: Mapped[int] = mapped_column(Integer, default=0)
    share: Mapped[int] = mapped_column(Integer, default=0)
    favorite: Mapped[int] = mapped_column(Integer, default=0)
    follow_gain: Mapped[int] = mapped_column(Integer, default=0)
    completion_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="CSV导入")
    fetch_time: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    is_invested: Mapped[bool] = mapped_column(Boolean, default=False)


# ---------------------------------------------------------------- 发布记录（Publication）
class Publication(Base):
    """发布记录（Publication）—— 契约 §3 ``publications``；主 PRD §10 C-03；验收 T26。

    主 PRD §10 C-03 原文：

        「剪映精修后须把最终文件**重新导入为新版本并重新质检**，**发布记录指向最终
          文件 hash**；**不能用精修前的时间轴假装实际发布版本**。平台视频ID/链接、
          账号、发布时间、挂载商品和实际售价形成 **Publication**；
          **同文件多次发布是不同 Publication**。」

    两条由原文直接推出的设计：

    1. **`file_hash` 是发布绑定的锚**。`render_id` 指向的成片在精修后会被换掉文件；
       所以"发布记录指向的是哪一版文件"必须由这一列**固化**下来，不能靠"现在去读
       `video_outs.file_path` 再算" —— 那算出来的是**今天**的哈希，不是发布当时的。
    2. **唯一键不是 (文件, 账号)**，而是契约 §3 明写的
       ``unique(platform, account_id, platform_video_id)``。因为原文说"**同文件**多次
       发布是**不同** Publication" —— 按文件去重恰好会把"同一文件发到两个账号"
       折成一条，而那两个账号的指标本来就不能合并。
    """
    __tablename__ = "publications"

    #: ``publication_id``。契约 §3 的 ``id``。
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: 契约 §3 ``render_id``。⚠️ ``render_versions`` 尚未建（见 P5 批 7 / P6.1 迁移头
    #: 的映射说明），当前渲染实体是 ``video_outs`` ⇒ 这里指向 ``video_outs.id``。
    #: 建外键：发布记录与成片**同属核心域**，指向不存在的成片应被数据库拒绝。
    render_id: Mapped[int] = mapped_column(ForeignKey("video_outs.id"), index=True)
    #: 发布**绑定**的最终文件 sha256（契约 §3 ``render_versions.file_hash`` 的发布绑定键）。
    file_hash: Mapped[str] = mapped_column(String(64), index=True)
    platform: Mapped[str] = mapped_column(String(64))
    #: 平台账号标识（本次新引入的实体概念；账号表尚不存在 ⇒ 只存字符串，不建外键）。
    account_id: Mapped[str] = mapped_column(String(64), index=True)
    platform_video_id: Mapped[str] = mapped_column(String(128))
    url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 契约 §3 ``product_mapping`` / ``price_context``：挂载商品与实际售价（T26 只存，
    #: 不参与本批判定；数据分析属 P7+）。
    product_mapping: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    price_context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 契约 §2 流量口径四值。默认 ``organic`` 是**保守**取值：没声明投放就先当自然流量，
    #: 但下游按 traffic_type 分组时能看见它是"未声明"还是"已声明为自然"。
    traffic_type: Mapped[str] = mapped_column(
        String(16), default="organic", server_default="organic")
    status: Mapped[str] = mapped_column(
        String(16), default="PUBLISHED", server_default="PUBLISHED")
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    __table_args__ = (
        UniqueConstraint("platform", "account_id", "platform_video_id",
                         name="uq_publications_platform_account_video"),
        CheckConstraint("status IN ('PUBLISHED','REMOVED')",
                        name="ck_publications_status"),
        CheckConstraint("traffic_type IN ('organic','paid','mixed','unknown')",
                        name="ck_publications_traffic_type"),
        CheckConstraint("length(file_hash) = 64", name="ck_publications_file_hash_len"),
        Index("ix_publications_render_file", "render_id", "file_hash"),
    )


# ---------------------------------------------------------------- 指标快照 / 导入批
#: 快照的计数类指标列（非负整数，可空 ⇒ NULL=未知）
SNAPSHOT_COUNT_COLUMNS = (
    "plays", "likes", "comments", "shares", "favorites",
    "product_impressions", "product_clicks", "paid_orders",
)
#: 快照的金额类指标列（分，非负整数，可空）
SNAPSHOT_MONEY_COLUMNS = ("paid_revenue_fen", "refund_revenue_fen", "ad_spend_fen")
#: 快照的比率类指标列（可空浮点，∈[0,1]）
SNAPSHOT_RATE_COLUMNS = ("completion_rate",)
#: 「至少一个有效指标」的判定列（契约 §9 第 2 段）
SNAPSHOT_METRIC_COLUMNS = (
    SNAPSHOT_COUNT_COLUMNS + SNAPSHOT_MONEY_COLUMNS + SNAPSHOT_RATE_COLUMNS
)
#: 契约 §8 口径常量
SNAPSHOT_AGGREGATIONS = ("cumulative", "interval")
SNAPSHOT_TRAFFIC_TYPES = ("organic", "paid", "mixed", "unknown")
SNAPSHOT_SCOPES = ("publication", "product", "account", "store")


class MetricSnapshot(Base):
    """指标快照（契约 §3 ``metric_snapshots``；§8 口径与窗口；§9 CSV 合同）。

    与旧 ``Metrics`` 的关系：**并存，不合并**。旧表的"一行"是"一次录入的累计值"，
    没有窗口、没有截止时间、没有修订链；本表是**带口径的快照**。二者口径不同是
    **已声明**的并存状态（见 DC-03 §2 第 8 行 / §8 第 1 条），不是遗漏。

    ⚠️ **`source_cutoff_at` 是窗口计算的唯一基准**（§8「窗口计算以 source_cutoff_at
       为准；缺截止时间的数据不得进入标准窗口比较」）。``observed_at`` 只是录入时间，
       **不参与**分窗（T28「导入时间无影响」）。
    ⚠️ **指标列全部可空，NULL = 未知**（§1 铁律「未知记 null 不记 0」；T29「0 与 null
       分开」）。这与旧 ``Metrics`` 的 ``default=0`` **恰好相反**，是本表存在的理由之一。
    """
    __tablename__ = "metric_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: 快照归属的发布。契约 §8 ``scope=publication`` 时必填；product/account/store 范围无发布。
    publication_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    #: 与既有 ``metrics.video_out_id`` 对齐，便于按作品查快照（可空）。
    video_out_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    scope: Mapped[str] = mapped_column(
        String(16), default="publication", server_default="publication")
    #: 来源标识（契约 §8「多 source 相同时按用户已配置的权威来源优先级」）。
    source: Mapped[str] = mapped_column(String(64))
    #: 平台原始行键（契约 §3 ``source_record_key``）—— 供原始证据回溯。
    source_record_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime)
    #: 窗口计算基准（§8）。非空。
    source_cutoff_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    period_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    period_end: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 契约 §8 口径三元组之一。``cumulative``（累计）/``interval``（区间）。
    aggregation: Mapped[str] = mapped_column(String(16))
    traffic_type: Mapped[str] = mapped_column(String(16))
    definition_version: Mapped[str] = mapped_column(String(64))
    #: 修订号；同业务键不同值 ⇒ 新修订并存，旧行经 ``superseded_by`` 指向它。
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    superseded_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # ---- 指标（全部可空，NULL=未知）----
    plays: Mapped[int | None] = mapped_column(Integer, nullable=True)
    likes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    comments: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shares: Mapped[int | None] = mapped_column(Integer, nullable=True)
    favorites: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    product_impressions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    product_clicks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    paid_orders: Mapped[int | None] = mapped_column(Integer, nullable=True)
    paid_revenue_fen: Mapped[int | None] = mapped_column(Integer, nullable=True)
    refund_revenue_fen: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ad_spend_fen: Mapped[int | None] = mapped_column(Integer, nullable=True)
    import_batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    #: 原始行证据（契约 §9「不同值保存 revision 和**原始证据**」）。JSON 只做证据。
    raw: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    __table_args__ = (
        UniqueConstraint("publication_id", "source", "source_cutoff_at", "aggregation",
                         "definition_version", "revision",
                         name="uq_metric_snapshots_bizkey_rev"),
        CheckConstraint("aggregation IN ('cumulative','interval')",
                        name="ck_metric_snapshots_aggregation"),
        CheckConstraint("traffic_type IN ('organic','paid','mixed','unknown')",
                        name="ck_metric_snapshots_traffic_type"),
        CheckConstraint("scope IN ('publication','product','account','store')",
                        name="ck_metric_snapshots_scope"),
        CheckConstraint("revision >= 1", name="ck_metric_snapshots_revision"),
        CheckConstraint(
            "completion_rate IS NULL OR (completion_rate >= 0 AND completion_rate <= 1)",
            name="ck_metric_snapshots_completion_rate"),
        CheckConstraint(
            " OR ".join(f"{c} IS NOT NULL" for c in SNAPSHOT_METRIC_COLUMNS),
            name="ck_metric_snapshots_has_metric"),
        *[CheckConstraint(f"{c} IS NULL OR {c} >= 0",
                          name=f"ck_metric_snapshots_{c}_nonneg")
          for c in SNAPSHOT_COUNT_COLUMNS + SNAPSHOT_MONEY_COLUMNS],
        Index("ix_metric_snapshots_pub_cutoff", "publication_id", "source_cutoff_at"),
    )


class MetricImportBatch(Base):
    """指标导入批（契约 §3 ``metric_import_batches``；§9 CSV 合同；§11 导入端点）。

    批级幂等键 = ``unique(file_hash, mapping_version)`` —— §9「相同文件 hash＋
    mapping_version 重复提交**返回原 import_batch**」。
    """
    __tablename__ = "metric_import_batches"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    file_hash: Mapped[str] = mapped_column(String(64))
    mapping_version: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str | None] = mapped_column(String(512), nullable=True)
    #: PREVIEW（仅预览）/COMMITTED（全量提交）/PARTIAL（部分提交）/REJECTED。
    status: Mapped[str] = mapped_column(
        String(16), default="PREVIEW", server_default="PREVIEW")
    total_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    importable_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    committed_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: 逐行问题（T30「预览逐行指出问题」）。
    row_errors: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: 已归一化的**可导入行**：预览时算好、提交时凭此写入（契约 §11 commit **不收文件**
    #: ⇒ 行必须随批一起留存）。
    staged_rows: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: PARTIAL 的**范围记录**（§9「用户确认部分导入后记录 PARTIAL」）。
    partial_note: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    revision_policy: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("file_hash", "mapping_version",
                         name="uq_metric_import_batches_file_mapping"),
        CheckConstraint("status IN ('PREVIEW','COMMITTED','PARTIAL','REJECTED')",
                        name="ck_metric_import_batches_status"),
    )


# ---------------------------------------------------------------- 归因 / 知识 / 参数
class Analysis(Base):
    __tablename__ = "analyses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope: Mapped[dict] = mapped_column(JSON, default=dict)              # {维度, 变量A, 变量B}
    samples: Mapped[dict] = mapped_column(JSON, default=dict)            # {N_A, N_B, excluded}
    metric_values: Mapped[dict] = mapped_column(JSON, default=dict)      # {赞播比, ...}
    conclusion: Mapped[str] = mapped_column(Text, default="")
    caveats: Mapped[list] = mapped_column(JSON, default=list)
    confidence: Mapped[str] = mapped_column(String(16), default="中")    # 高/中/低
    source: Mapped[str] = mapped_column(String(32), default="data-analysis")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


class Knowledge(Base):
    __tablename__ = "knowledges"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default="素材偏好")     # 素材偏好/模板偏好/全局策略
    scope: Mapped[dict] = mapped_column(JSON, default=dict)              # {dimension, good, bad}
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)           # {analysis_id, n, confidence}
    finding: Mapped[str] = mapped_column(Text, default="")
    action_advice: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="候选")      # 候选/实验/定型/淘汰
    half_life_days: Mapped[int] = mapped_column(Integer, default=30)
    locked_by_user: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


class DecisionParam(Base):
    __tablename__ = "decision_params"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    param_type: Mapped[str] = mapped_column(String(16), default="素材分")  # 素材分/模板分/全局
    scope: Mapped[dict] = mapped_column(JSON, default=dict)
    value: Mapped[float] = mapped_column(Float, default=0)
    sample_count: Mapped[int] = mapped_column(Integer, default=0)
    confidence: Mapped[str] = mapped_column(String(16), default="中")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), onupdate=func.now())
    decay_half_life: Mapped[int] = mapped_column(Integer, default=30)
    last_evidence_ids: Mapped[list] = mapped_column(JSON, default=list)
    locked_by_user: Mapped[bool] = mapped_column(Boolean, default=False)
    #: **最近一次人工确认是谁**（L-03 落地口 = ``knowledge.apply_param``）。
    #:
    #: 为什么在 ``last_evidence_ids`` 之外再加两列：那个 JSON 列表是**完整历史**
    #: （每次确认追加一条），审计要解 JSON 才能回答"最近一次是谁" —— P9 收尾
    #: 把这条如实记成未销。这两列只存**最近一次**，给查询与界面直读用。
    #: 两者不冲突：JSON 保历史，列保当前。
    #:
    #: ⚠️ **可空且不设默认值**：库里存量参数全是旧路径（归因自动写）的产物，
    #:    它们**从来没有人确认过**。给一个默认值等于替历史补签字。
    confirmed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# ---------------------------------------------------------------- 待确认参数建议（P9 收尾之三）
#: 建议值的状态封闭集合。
#:
#: ⚠️ **故意没有 ``expired``**：过期是**派生的**（``expires_at < now``），不是状态。
#:    写成状态就需要一个定时任务去扫，漏扫一次就永远停在 pending —— 那正是
#:    「时间到了却没人处理」变成「时间到了但系统说还没到」的经典错误。
PROPOSAL_STATUSES: tuple[str, ...] = ("pending", "confirmed", "superseded")

#: 建议值有效期（天）。到期只能重算，不能确认。
#: 依据：归因窗口本身就是"最近一批成片"，两周前的建议值对应的业务状态已经不是现在。
PROPOSAL_TTL_DAYS: int = 7

#: 参数合法值域。**只拦明显非法**（负数、分数超过 1），不做业务合理性判断 ——
#: 业务区间会变，写死会把将来合法的值误拦。
PARAM_VALUE_RANGES: dict[str, tuple[float, float]] = {
    "模板分": (0.0, 1.0),
    "素材分": (0.0, 1.0),
    "全局": (0.0, 1.0),
}


class ParamProposal(Base):
    """归因算出的**待确认建议值**（落库，跨会话可找回）。

    为什么要有这张表（P9 收尾之二 §4.4.6 未销第 1 条）：``settle_knowledge`` 算出
    的建议值原来只活在 ``POST /api/attribution/run`` 的**响应**里，刷新即失 ——
    店主只能在"刚算完那一屏"确认，关掉页面、换台机器就找不回来。

    这张表回答「**系统建议过什么、建议的依据是什么、后来采没采纳**」，回答不了
    「现在生效值是多少」—— 那是 ``decision_params`` 的事。两者的关系是单向的：
    **确认一条建议**会写 ``decision_params``，但写 ``decision_params`` 不一定来自建议。

    ⚠️ 三条不可让：
    1. **``pending`` 不是生效值。** 这张表里任何一行都不代表参数已经变了。要变必须
       走 ``POST /api/attribution/params/apply``（人工确认）。
    2. **不删旧建议。** 同键新建议进来时，旧 ``pending`` 标 ``superseded`` 并指回
       新行 —— 保留"当时建议过多少、为什么没采纳"的审计轨迹。物理删除会让
       "这条建议去哪了"变成无法回答的问题。
    3. **过期不可确认。** ``expires_at`` 过了就只能重算。允许确认过期建议，等于
       允许用两周前的业务数据替今天签字。
    """

    __tablename__ = "param_proposals"
    __table_args__ = (
        CheckConstraint("status IN ('" + "','".join(PROPOSAL_STATUSES) + "')",
                        name="ck_param_proposals_status"),
        CheckConstraint("proposed_value >= 0 AND proposed_value <= 1",
                        name="ck_param_proposals_value_range"),
        CheckConstraint("ttl_days >= 1", name="ck_param_proposals_ttl"),
        CheckConstraint("length(trim(param_type)) > 0",
                        name="ck_param_proposals_type_present"),
        # 同一 (参数类型, 模板) 下**最多一条 pending**：靠部分唯一索引保证。
        # 少了它，"同键只保留最新一条待确认"就只是服务层的一句承诺。
        Index("uq_param_proposals_one_pending", "param_type", "template_id",
              unique=True, sqlite_where=text("status = 'pending'"),
              postgresql_where=text("status = 'pending'")),
        Index("ix_param_proposals_created", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: ``模板分`` / ``素材分`` / ``全局``。
    param_type: Mapped[str] = mapped_column(String(16))
    #: 模板 id（``param_type=模板分`` 时必填；其它类型存 0）。用整数列而不是塞进
    #: JSON，是为了让上面那条部分唯一索引成立 —— 索引不能建在 JSON 的键上。
    template_id: Mapped[int] = mapped_column(Integer, default=0)
    #: **建议当时**的生效值（``None`` = 那时还没有这一行参数）。
    #: 存快照而不是每读一次去 join，是因为"建议的合理性"取决于当时的现状。
    current_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    proposed_value: Mapped[float] = mapped_column(Float)
    sample_count: Mapped[int] = mapped_column(Integer, default=0)
    #: 建议时该参数是否被店主锁定（锁定参数的建议仅供参考，不挡人）。
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    #: 依据的归因运行（``analyses.id``）。**不建外键**：分析记录是可清理的过程
    #: 数据，建议是决策审计 —— 审计不该因为过程数据被清而级联消失。
    source_analysis_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    #: 有效期天数（落库而不是读常量：将来改常量不该让历史建议的有效期跟着变）。
    ttl_days: Mapped[int] = mapped_column(Integer, default=PROPOSAL_TTL_DAYS)
    #: 到期时刻。**过期只由它派生**，不写 status（见上面「不可让」第 3 条）。
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 被哪条新建议取代（同键新建议进来时回填）。软关系、不建外键 —— 同上，
    #: 审计链不该因删除而断。
    superseded_by_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    #: 采纳后回填：谁确认的、何时、写成了哪一行 ``decision_params``。
    #: ``confirmed_param_id`` 同样不建外键（决策参数可能被人工删除重建）。
    confirmed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    confirmed_param_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    def to_dict(self, *, now: datetime | None = None) -> dict:
        """``is_expired`` 是**派生**的，不入库（见类文档「不可让」第 3 条）。"""
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        expired = bool(self.expires_at and self.expires_at < now)
        return {
            "id": self.id, "param_type": self.param_type,
            "template_id": self.template_id,
            "current_value": self.current_value,
            "proposed_value": self.proposed_value,
            "sample_count": self.sample_count, "locked": bool(self.locked),
            "source_analysis_id": self.source_analysis_id,
            "status": self.status,
            # 只有 pending 才谈得上过期；已确认/已取代的过期与否没有意义。
            "is_expired": expired and self.status == "pending",
            "expires_at": self.expires_at.isoformat(timespec="seconds") if self.expires_at else None,
            "note": self.note,
            "superseded_by_id": self.superseded_by_id,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at.isoformat(timespec="seconds") if self.confirmed_at else None,
            "confirmed_param_id": self.confirmed_param_id,
            "created_at": self.created_at.isoformat(timespec="seconds") if self.created_at else None,
        }


# ---------------------------------------------------------------- 任务队列（P3-4）
class Task(Base):
    """后台任务：长任务（批量拆解/成片合成）异步执行，前端轮询状态。"""
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_type: Mapped[str] = mapped_column(String(32), default="")        # breakdown-all / compose / ...
    status: Mapped[str] = mapped_column(String(16), default="排队")       # 排队/执行中/成功/失败
    progress: Mapped[int] = mapped_column(Integer, default=0)             # 0-100
    message: Mapped[str] = mapped_column(String(256), default="")         # 进度描述
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)      # 成功结果
    error: Mapped[str] = mapped_column(String(512), default="")           # 失败原因
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), onupdate=func.now())


# ---------------------------------------------------------------- 持久作业（P1，契约 §10）
def _utcnow() -> datetime:
    """朴素 UTC（存储统一 UTC；接口层负责按 RFC3339 带 Z 返回）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    """时间序列化助手。

    统一走一个函数而不是各处手写 ``.isoformat()``：漏掉 None 判断会在
    空值上报 ``AttributeError``，而这类错误往往只在"刚建好的记录"上出现，
    正好是最需要看页面的时候。
    """
    return value.isoformat() if value else None


class Job(Base):
    """持久作业。状态、租约与重试为跨进程可恢复的权威记录。

    状态机（契约 §10）：
        QUEUED -> RUNNING -> SUCCEEDED | PARTIAL | FAILED | WAITING_INPUT | RETRY_WAIT
        RETRY_WAIT -> QUEUED（到期且重试预算未耗尽）
        WAITING_INPUT -> QUEUED（用户处理或依赖恢复后，重新验证输入）
        RUNNING -> CANCEL_REQUESTED -> CANCELLED
        QUEUED -> CANCELLED
        RUNNING 且租约过期 -> INTERRUPTED -> QUEUED | WAITING_INPUT
    """
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)          # UUID 字符串
    type: Mapped[str] = mapped_column(String(64), index=True)
    input_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    input_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    retry_of: Mapped[str | None] = mapped_column(String(36), nullable=True)  # 显式重试指向原作业

    status: Mapped[str] = mapped_column(String(24), default="QUEUED", index=True)
    active_stage: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=0)              # 首次之外的重试次数
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)

    owner_token: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    payload_summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint("type", "idempotency_key", name="uq_jobs_type_idempotency_key"),
    )


class JobStage(Base):
    """作业阶段。unique(job_id, stage_name, input_hash) 保证阶段提交幂等。"""
    __tablename__ = "job_stages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    stage_name: Mapped[str] = mapped_column(String(64))
    input_hash: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(24), default="PENDING")   # PENDING/RUNNING/DONE/FAILED
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    artifact_manifest: Mapped[list | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)

    __table_args__ = (
        UniqueConstraint("job_id", "stage_name", "input_hash",
                         name="uq_job_stages_job_stage_input"),
    )


class JobArtifact(Base):
    """阶段产物。临时文件存在不算成功：只有 commit_state=COMMITTED 才是有效产物。"""
    __tablename__ = "job_artifacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    stage_name: Mapped[str] = mapped_column(String(64))
    temp_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    path_relative_to_data_root: Mapped[str] = mapped_column(String(1024))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    size: Mapped[int] = mapped_column(Integer, default=0)
    media_type: Mapped[str] = mapped_column(String(64), default="")
    producer_version: Mapped[str] = mapped_column(String(64), default="")
    commit_state: Mapped[str] = mapped_column(String(24), default="PENDING", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    committed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_job_artifacts_job_stage", "job_id", "stage_name"),
    )


class SchemaMigrationLog(Base):
    """迁移审计：每次受控迁移尝试一条记录（含实际应用的版本与备份路径）。"""
    __tablename__ = "schema_migrations_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String(16))                        # FRESH/CURRENT/ADOPTED/UPGRADED
    from_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    to_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    applied_revisions: Mapped[list] = mapped_column(JSON, default=list)
    backup_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    skipped_backup_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    adopted: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    success: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)


# --------------------------------------------------------------------------
# P2 只读选品桥（契约 §2 所有权与同步）
# 这里只存"源侧的只读镜像"与"映射关系"，**不存**源库业务状态的权威副本：
# 任何生产门控都必须回读最新成功快照，不能拿内容侧缓存冒充最新确认（T09）。
# --------------------------------------------------------------------------


class SelectionSyncRun(Base):
    """每次同步尝试一条记录。失败 run 必须独立留痕，不能污染最后一次成功。"""

    __tablename__ = "selection_sync_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source_system: Mapped[str] = mapped_column(String(64))
    trigger: Mapped[str] = mapped_column(String(16), default="MANUAL")   # MANUAL/SCHEDULED
    status: Mapped[str] = mapped_column(String(16), default="RUNNING")   # RUNNING/SUCCESS/FAILED
    started_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    records_read: Mapped[int] = mapped_column(Integer, default=0)
    records_written: Mapped[int] = mapped_column(Integer, default=0)
    absent_marked: Mapped[int] = mapped_column(Integer, default=0)
    empty_source_warning: Mapped[bool] = mapped_column(Boolean, default=False)


class SelectionSnapshot(Base):
    """不可变快照。``is_complete`` 为假时**禁止**标记源记录消失。"""

    __tablename__ = "selection_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36))
    schema_version: Mapped[str] = mapped_column(String(16), default="1.0")
    source_system: Mapped[str] = mapped_column(String(64))
    source_db_identity: Mapped[str] = mapped_column(String(128), default="")
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    source_hash: Mapped[str] = mapped_column(String(64))
    preferences_hash: Mapped[str] = mapped_column(String(64), default="")
    is_complete: Mapped[bool] = mapped_column(Boolean, default=True)
    # 审核完整性：缺 retracted_at 一类列时为 False → 生产门控必须阻断
    source_review_complete: Mapped[bool] = mapped_column(Boolean, default=True)
    missing_fields: Mapped[list | None] = mapped_column(JSON, nullable=True)
    note: Mapped[str | None] = mapped_column(String(512), nullable=True)


class SelectionItem(Base):
    """快照内单条源记录。不可变。"""

    __tablename__ = "selection_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(String(36))
    source_record_id: Mapped[str] = mapped_column(String(64))
    source_kind: Mapped[str] = mapped_column(String(24))                 # product/trend/category
    batch_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    product_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    selection_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    retracted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 旧 missing_dims=NULL 必须转成 True，不能理解成"无缺失"
    unknown_dimensions: Mapped[bool] = mapped_column(Boolean, default=False)
    record_hash: Mapped[str] = mapped_column(String(64))
    source_payload: Mapped[dict] = mapped_column(JSON, default=dict)


class SourceProductLink(Base):
    """来源键 → 内容商品的映射。``present`` 只在完整成功快照后才允许变化。"""

    __tablename__ = "source_product_links"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source_system: Mapped[str] = mapped_column(String(64))
    source_record_id: Mapped[str] = mapped_column(String(64))
    content_product_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    batch_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    present: Mapped[bool] = mapped_column(Boolean, default=True)
    absent_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class SelectionSyncState(Base):
    """"最新成功指针"单行表。只有整轮成功才允许切换。"""

    __tablename__ = "selection_sync_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_system: Mapped[str] = mapped_column(String(64))
    latest_success_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    latest_success_snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    latest_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# ------------------------------------------------------- P2.2 内容商品 / 变体 / 事实
class ContentProduct(Base):
    """内容侧商品。**同名不自动合并** —— 故意没有 name 唯一约束。

    ``production_state`` 只表达"内容侧做到哪一步"，**不复制源审核状态**；
    源资格永远实时核验（见 ``services/source_eligibility.py``）。
    """

    __tablename__ = "content_products"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(512))
    category: Mapped[str | None] = mapped_column(String(128), nullable=True)
    production_state: Mapped[str] = mapped_column(String(32), default="DRAFT")
    primary_source_link_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class ProductVariant(Base):
    """商品规格。身份靠**人工给出的 variant_key**，JSON 属性不能替代显式 id。"""

    __tablename__ = "product_variants"
    __table_args__ = (
        UniqueConstraint("product_id", "variant_key", name="uq_product_variants_product_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(36))
    variant_key: Mapped[str] = mapped_column(String(128))
    attributes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    merchant_product_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 字符串列：前导零不丢失（T08 明确要求）
    merchant_sku_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    physical_batch: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 到货状态只由店主输入写入，不能按日期自行认定
    arrival_state: Mapped[str] = mapped_column(String(32), default="UNKNOWN")
    arrival_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True)
    arrival_confirmed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class ProductFactVersion(Base):
    """事实版本。**不可变** —— 修订产生新版本，不 UPDATE 旧行。"""

    __tablename__ = "product_fact_versions"
    __table_args__ = (
        UniqueConstraint("variant_id", "version",
                         name="uq_product_fact_versions_variant_version"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    variant_id: Mapped[str] = mapped_column(String(36))
    version: Mapped[int] = mapped_column(Integer)
    facts: Mapped[dict] = mapped_column(JSON, default=dict)
    unknowns: Mapped[list] = mapped_column(JSON, default=list)
    facts_hash: Mapped[str] = mapped_column(String(64))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class ProductionGateCheck(Base):
    """提交/开始/最终确认/发布四处核验的留痕。"""

    __tablename__ = "production_gate_checks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    checkpoint: Mapped[str] = mapped_column(String(24))
    target_kind: Mapped[str] = mapped_column(String(24))
    target_id: Mapped[str] = mapped_column(String(36))
    allowed: Mapped[bool] = mapped_column(Boolean, default=False)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    source_reachable: Mapped[bool] = mapped_column(Boolean, default=True)
    snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# ------------------------------------------------- P5 素材身份（契约 §3）
class AssetProduct(Base):
    """素材 ↔ 商品的**多对多**身份绑定（契约 §3：``多对多，单镜头允许明确多商品``）。

    为什么不是 ``assets`` 上的一个 ``variant_id`` 列
    -------------------------------------------------
    契约把这条约束写成了**多对多**，因为一条素材可以同时展示主商品与辅助商品
    （主 PRD §9「成套搭配」、P5.2「同镜头多商品显式标注」、T21「多商品有显式标签」）。
    单值列一旦落地，"多商品"就只能靠往字符串里塞分隔符，事后无法查询也无法约束。

    ``identity_status`` 的取值口径
    -----------------------------
    - ``CANDIDATE`` —— **上传时由人显式选择**了该规格（契约 §11 的"身份候选"）。
      这是"有人指认"，**不等于**"已确认"。
    - ``CONFIRMED`` —— 人工确认（P5.2「人工确认商品身份」），必须记 ``confirmed_by``。

    ⚠️ 主 PRD §9 的 ``UNASSIGNED`` 是**素材级**的派生值：一条素材上没有任何绑定行
    就是 ``UNASSIGNED``（见 ``services/asset_index.py::identity_state``）。
    这里刻意不建 ``variant_id=NULL`` 的行 —— 唯一约束 ``(asset_id, variant_id)``
    在 NULL 上不生效，那会给出"同一素材有多行 UNASSIGNED"这种无法约束的脏数据。

    ⚠️ **绝不**按视觉相似度写 ``CONFIRMED``（主 PRD §9「不靠视觉自动确认身份」）。
    """
    __tablename__ = "asset_products"
    __table_args__ = (
        UniqueConstraint("asset_id", "variant_id", name="uq_asset_products_asset_variant"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # assets.id 是自增整数（沿用既有表），与 template_transitions 一样建 DB 级外键 + 级联
    asset_id: Mapped[int] = mapped_column(
        ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    # ⚠️ 刻意**不建**到 product_variants 的外键：与既有
    #    ``product_variants.product_id`` / ``product_fact_versions.variant_id`` 一致，
    #    商品侧的身份一律用字符串 id 表达，避免删除商品时产生级联歧义。
    variant_id: Mapped[str] = mapped_column(String(36), index=True)
    identity_status: Mapped[str] = mapped_column(String(24), default="CANDIDATE")
    # 身份依据：谁、凭什么认定这条素材属于该规格（人工填写，可为空）
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    confirmed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow,
                                                 onupdate=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "asset_id": self.asset_id, "variant_id": self.variant_id,
            "identity_status": self.identity_status, "evidence": self.evidence,
            "confirmed_by": self.confirmed_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class AssetShot(Base):
    """镜头层（契约 §3 ``asset_shots``；主 PRD §9「素材分为文件、镜头、可用语句三个层次」）。

    契约 §3 给的核心字段是
    ``id,asset_id,start_ms,end_ms,variant_ids,tags,quality,transcript_refs,status``，
    唯一性/关联约束是「**时间包含于原文件**」。逐项落法：

    - ``start_ms`` / ``end_ms`` —— 镜头在原文件里的起止（毫秒，统一时间基）。
    - ``variant_ids`` —— 该镜头里**出现**的规格集合。契约把这条写成"多商品有显式标签"
      （T21）。⚠️ 它**不是**身份确认：身份确认在 ``asset_products``（素材级）；
      这里只是"这个镜头的画面里有哪些商品"，与"这条素材属于谁"是两件事。
    - ``tags`` —— 镜头标签（自动 + 人工）。``quality`` 之外的结构性标注放这里。
    - ``quality`` —— **质量信号集合**，不是单一评分。主 PRD §9 原文：
      「自动检测产生信号和证据，**不把单一阈值当最终观感评分**」⇒ 这里存
      ``{"signals": [...], "summary": {...}}``，每个信号自带 ``kind/severity/
      producer/detail``，界面照原样展示，由人确认可用区间或排除区间。
    - ``transcript_refs`` —— 落在本镜头区间内的口播**句边界**
      （``[{"start_ms","end_ms","text"}]``）。T21「片段时间合法且**口播边界可查看**」；
      主 PRD §9「语句保存转写、词时间戳或句边界、人工修正」。
    - ``status`` —— ``READY`` / ``NEEDS_REVIEW`` / ``EXCLUDED``（见 ``asset_index``）。

    ---- 契约之外新增的三列（迁移报告里逐项说明理由）----
    - ``source_duration_ms`` —— 切分时**据以校验**的原片时长。存在的唯一理由是
      让「时间包含于原文件」成为**数据库级**约束而不是服务层的口头承诺：
      没有它就没法写 ``CHECK(end_ms <= source_duration_ms)``。
      它同时留证"这次校验用的是哪个时长"（ffprobe 与 ``assets.duration`` 是两个来源）。
    - ``boundary_producer`` —— 边界是谁给的（``ffmpeg:scdet@10`` / ``human:<name>``）。
      主 PRD §8 原文：「**分镜自动检测并非真值**，用户可调整边界」⇒ 必须能一眼看出
      这条边界是机器切的还是人改的。改动边界即改写这一列。
    - ``version`` —— 契约 §11 ``PATCH /shots/{id}`` 的入参含 ``expected_version``，
      所以行本身必须有一个可"期待"的版本号。每次人工改动 +1（乐观并发控制）。

    ⚠️ **不建**到 ``assets`` 之外的任何外键：``variant_ids`` 里的 id 与
    ``asset_products`` 一样用字符串表达，避免删除商品时产生级联歧义。
    """
    __tablename__ = "asset_shots"
    __table_args__ = (
        # 「时间包含于原文件」的**结构化表达**：起止必须落在 [0, source_duration]
        # 内且不倒置。上游若传来越界区间，DB 直接拒绝，而不是留一条"看起来合法"的行。
        CheckConstraint("start_ms >= 0", name="ck_asset_shots_start_nonneg"),
        CheckConstraint("end_ms > start_ms", name="ck_asset_shots_end_after_start"),
        CheckConstraint("end_ms <= source_duration_ms",
                        name="ck_asset_shots_within_source"),
        CheckConstraint("source_duration_ms > 0", name="ck_asset_shots_source_positive"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    asset_id: Mapped[int] = mapped_column(
        ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    start_ms: Mapped[int] = mapped_column(Integer)
    end_ms: Mapped[int] = mapped_column(Integer)
    #: 切分时校验所用的原片时长（毫秒）—— 见类 docstring
    source_duration_ms: Mapped[int] = mapped_column(Integer)
    variant_ids: Mapped[list] = mapped_column(JSON, default=list)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    quality: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    transcript_refs: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="NEEDS_REVIEW", index=True)
    boundary_producer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow,
                                                 onupdate=_utcnow)

    @property
    def duration_ms(self) -> int:
        return max(0, int(self.end_ms) - int(self.start_ms))

    def to_dict(self) -> dict:
        return {
            "id": self.id, "asset_id": self.asset_id,
            "start_ms": self.start_ms, "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "source_duration_ms": self.source_duration_ms,
            "variant_ids": list(self.variant_ids or []),
            "tags": list(self.tags or []),
            "quality": self.quality, "transcript_refs": list(self.transcript_refs or []),
            "status": self.status, "boundary_producer": self.boundary_producer,
            "version": self.version,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class ContentBrief(Base):
    """内容任务书（契约 §3 ``content_briefs``；主 PRD §8 B-01/B-02；实施手册 P5.1；验收 T20）。

    契约那一行的原文是：

        | content_briefs | id,product_ids,variant_ids,fact_version_ids,template_version_id,
          objective,status,version | 版本改变使未渲染计划待复核 |

    契约给的八列**全部落成同名列**。实施者新增的列（契约要求"在迁移报告中逐项说明映射"）：

    - ``body`` / ``body_hash``：任务书正文与**输入指纹**。契约列里没有"正文"这一层，
      但 B-01 的输出（目标观众 / 主卖点 / 开头候选 / 完整口播 / 逐段镜头要求 /
      事实来源 / 未知项 / 拍摄清单 / 备选方案）必须有个落点 —— 与
      ``template_versions.body`` 同法用 JSON。
    - ``unknown_facts`` / ``fact_gaps``：**缺什么**要单独成列，不埋在 body 里。
      B-01 写"事实来源、未知项"，T18 要求"缺失事实明确待确认"，而契约 §11 的
      ``POST /briefs/{version}/approve`` 要能**不解析 body 就拒绝**。
    - ``brief_key``：业务键指纹（商品集合 + 规格集合 + 目的 + 模板版本）。
      ``(brief_key, version)`` 唯一 ⇒「版本改变使未渲染计划待复核」这条约束可查、可幂等。
    - ``producer``：这份任务书**谁产出的**（``deterministic`` / ``model:<name>``）。
      与 P4 模板同理 —— 不记来源，事后分不清人写的与模型写的。
    - ``approved_at`` / ``approved_by``：B-01 的"已批准版本"要有落点，
      否则"批准过"只是响应里回显一下就消失。

    ⚠️ **不建外键**：上面四个 id 类字段都用字符串/JSON 表达，与
    ``asset_products`` / ``asset_shots`` 一致 —— 这是一次性输入快照，
    不该因为上游删了商品就把历史任务书级联删掉。
    """

    __tablename__ = "content_briefs"
    __table_args__ = (
        UniqueConstraint("brief_key", "version", name="uq_content_briefs_key_version"),
        CheckConstraint("version > 0", name="ck_content_briefs_version_positive"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: 本次任务书覆盖的商品（主商品 + 辅助商品，B-02 要求显式列出）
    product_ids: Mapped[list] = mapped_column(JSON, default=list)
    variant_ids: Mapped[list] = mapped_column(JSON, default=list)
    #: **固定本次输入**的事实版本 id（不是"取最新"）—— 事实变了要显式生成新版本
    fact_version_ids: Mapped[list] = mapped_column(JSON, default=list)
    template_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    objective: Mapped[str | None] = mapped_column(String(512), nullable=True)
    #: DRAFT / PREP（未到货准备版）/ READY（事实齐、可拍）/ APPROVED / SUPERSEDED
    status: Mapped[str] = mapped_column(String(24), default="DRAFT", index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    brief_key: Mapped[str] = mapped_column(String(64), index=True)
    body: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    body_hash: Mapped[str] = mapped_column(String(64))
    #: 待确认事实（B-01「未知项」；approve 时的拒绝依据）
    unknown_facts: Mapped[list] = mapped_column(JSON, default=list)
    #: 缺证据、需要补录的事实键（P5.1 第 2 条「缺证据要求补录」）
    fact_gaps: Mapped[list] = mapped_column(JSON, default=list)
    producer: Mapped[str] = mapped_column(String(64), default="deterministic")
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow,
                                                 onupdate=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "product_ids": list(self.product_ids or []),
            "variant_ids": list(self.variant_ids or []),
            "fact_version_ids": list(self.fact_version_ids or []),
            "template_version_id": self.template_version_id,
            "objective": self.objective, "status": self.status,
            "version": self.version, "brief_key": self.brief_key,
            "body": self.body, "body_hash": self.body_hash,
            "unknown_facts": list(self.unknown_facts or []),
            "fact_gaps": list(self.fact_gaps or []),
            "producer": self.producer, "created_by": self.created_by,
            "approved_at": self.approved_at.isoformat() if self.approved_at else None,
            "approved_by": self.approved_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class ContentBriefShotState(Base):
    """任务书里**某一个镜头条目**的拍摄进度（实施手册 §9 P5.1 第 4 条 / P5.2 第 4 条）。

    ⚠️ **与 ``asset_shots`` 是两件事，不能合并**：

    - ``asset_shots`` = **已上传素材**切出来的镜头（画面已经存在，有 start/end_ms）。
    - 本表 = 任务书 ``shot_list`` 里**计划要拍**的条目（画面还不存在），
      记录店主对它"拍到哪一步了"。

    P5.1 第 4 条原文：「拆分必拍与可替换镜头；**店主可勾选到货、已拍、待补拍**。」
    P5.2 第 4 条原文：「UI 提供**补拍原因**和**一键回到对应任务书条目**。」

    三件事的落点分别是：

    - **到货** → **不在本表**。到货是**商品/规格**的属性（主 PRD 六状态之一），
      已有 ``POST /variants/{id}/arrival``（``product_catalog.confirm_arrival``）
      这条既有链路。本表只**读取**它做展示，**不复制**，避免两处真相。
    - **已拍 / 待补拍** → 本表 ``shoot_state``（``SHOT`` / ``NEEDS_RESHOOT``；
      ``NOT_STARTED`` 表示"还没拍"）。
    - **补拍原因** → 本表 ``reshoot_reason``（P5.2 第 4 条）。

    ⚠️ **为什么不写进 ``content_briefs.body``**：``body`` 是**不可变正文**，
    它的指纹 ``body_hash`` 参与幂等判定（同输入 ⇒ 同 hash ⇒ 复用）。
    进度是可变的、追加的**运维状态**；塞进 body 会让"重新勾选一次"
    变成"生成了一份新任务书"。所以进度**外挂在本表**，body 保持不动。

    ``version`` 用于乐观并发（与 ``asset_shots.version``、``content_briefs.version``
    同法）：两个窗口同时改同一条进度时，后到的那个拿旧版本提交会被拒，不是静默覆盖。
    """

    __tablename__ = "content_brief_shot_states"
    __table_args__ = (
        UniqueConstraint("brief_id", "seq", name="uq_brief_shot_states_brief_seq"),
        CheckConstraint("seq > 0", name="ck_brief_shot_states_seq_positive"),
        CheckConstraint("version > 0", name="ck_brief_shot_states_version_positive"),
        # 状态枚举落在 **DB 级**：服务层换了、迁移漏了，非法值也进不来
        CheckConstraint(
            "shoot_state IN ('NOT_STARTED','SHOT','NEEDS_RESHOOT')",
            name="ck_brief_shot_states_state_known"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: ⚠️ 这里**建外键**（与 ``content_briefs`` 上那几个 id 类字段不同）：
    #: 进度是任务书的**从属**状态，任务书没了它就没有意义；
    #: 而 ``content_briefs`` 上的 id 是"输入快照"，不该级联删。
    brief_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("content_briefs.id", ondelete="CASCADE"), index=True)
    #: 对应 ``body["shot_list"][i]["seq"]``（从 1 起）
    seq: Mapped[int] = mapped_column(Integer)
    shoot_state: Mapped[str] = mapped_column(String(16), default="NOT_STARTED")
    #: P5.2 第 4 条：补拍原因。**可空** —— 规格只说"UI 提供"，没说必填
    reshoot_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    #: 谁勾的（无记名勾选 = 事后无法追问"当时是谁说拍好了"）
    updated_by: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow,
                                                 onupdate=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "brief_id": self.brief_id, "seq": self.seq,
            "shoot_state": self.shoot_state,
            "reshoot_reason": self.reshoot_reason,
            "updated_by": self.updated_by, "version": self.version,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class EditPlan(Base):
    """统一剪辑计划（契约 §3 ``edit_plans``、§7 ``EditPlan契约``；主 PRD §10；T22/T23）。

    契约 §3 那一行的原文是：

        | edit_plans | id,brief_id,version,input_hash,seed,segments,quality_constraints,status
          | **严格引用asset_shot及区间** |

    契约给的八列**全部落成同名列**。实施者新增的列（契约要求"在迁移报告中逐项说明映射"）：

    - ``brief_version`` —— 这本计划是**照着任务书的哪一版**排的。契约只给 ``brief_id``，
      但 §7 的文档里要 ``brief_version_id``，且「**版本改变使未渲染计划待复核**」这条
      约束必须能查得到 ⇒ 单独成列，参与幂等键。
    - ``source_refs`` —— 排计划时**钉住**的上游输入（``template_version_id`` /
      ``fact_version_ids``）。与 ``brief.body`` 里的同名字段同源，但**冻结在计划里**：
      上游改了事实/模板之后，读这份计划仍能看到"当时用的是哪一版"
      （T35 的 ``STALE_INPUT`` 判定要靠它，本批只负责把它冻住）。
    - ``created_by`` —— 谁触发的这次排计划（``api:<actor>`` / ``seed:<n>``）。

    ⚠️ **不建外键**：``brief_id`` 用字符串，与 ``content_briefs`` / ``asset_shots``
    一致 —— 计划是**一次性输入的快照**，不该因为上游删了任务书就级联消失。

    ⚠️ ``status`` 取值：``NEEDS_INPUT``（缺必需段，**不渲染**）/ ``NEEDS_REVIEW``
    （可渲染，等店主预览）/ ``SUPERSEDED``（同一任务书出了更新的一版）。**没有**
    "已渲染" —— 渲染是 ``render_versions`` 的事，本表不接状态机。
    """

    __tablename__ = "edit_plans"
    __table_args__ = (
        # 幂等键：同一任务书版本 + 同一输入指纹 + 同一 seed ⇒ 同一份计划
        UniqueConstraint("brief_id", "brief_version", "input_hash", "seed",
                         name="uq_edit_plans_input"),
        CheckConstraint("version > 0", name="ck_edit_plans_version_positive"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    brief_id: Mapped[str] = mapped_column(String(36), index=True)
    brief_version: Mapped[int] = mapped_column(Integer, default=1)
    #: 同一任务书的第几版计划（改候选/换 seed 会 +1；旧版转 SUPERSEDED）
    version: Mapped[int] = mapped_column(Integer, default=1)
    #: 镜头池状态的指纹（``planning.compute_input_version``）—— 任一条镜头改了区间/状态即变
    input_hash: Mapped[str] = mapped_column(String(64), index=True)
    seed: Mapped[int] = mapped_column(Integer, default=0)
    #: 契约 §7 的 ``segments``：每项**严格引用 asset_shot 及区间**
    #: （``shot_id`` / ``asset_id`` / ``source_in_ms`` / ``source_out_ms`` / ``timeline_in_ms``）
    segments: Mapped[list] = mapped_column(JSON, default=list)
    #: 质检/渲染约束与缺口：``{required_sections, missing_sections, render, bgm}``
    quality_constraints: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="NEEDS_REVIEW", index=True)
    #: 钉住的上游输入：``{template_version_id, fact_version_ids, objective}``
    source_refs: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow,
                                                 onupdate=_utcnow)

    @property
    def brief_version_id(self) -> str:
        """契约 §7 的 ``brief_version_id`` —— 用 ``brief_id`` + 版本号合成（无新表）。"""
        return f"{self.brief_id}-v{self.brief_version}"

    @property
    def total_duration_ms(self) -> int:
        if not self.segments:
            return 0
        return max(int(s.get("timeline_in_ms", 0)) + int(s.get("source_out_ms", 0))
                   - int(s.get("source_in_ms", 0)) for s in self.segments)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "brief_id": self.brief_id,
            "brief_version": self.brief_version, "version": self.version,
            "input_hash": self.input_hash, "seed": self.seed,
            "segments": list(self.segments or []),
            "quality_constraints": self.quality_constraints,
            "status": self.status, "source_refs": self.source_refs,
            "created_by": self.created_by,
            "total_duration_ms": self.total_duration_ms,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }

    def to_document(self) -> dict:
        """渲染成**契约 §7 的 EditPlan 形状**（FFmpeg 直出与剪映草稿的共同输入）。"""
        segs = []
        for s in self.segments or []:
            segs.append({
                "section_id": s.get("section_id"), "label": s.get("label"),
                "shot_id": s.get("shot_id"), "asset_id": s.get("asset_id"),
                "source_in_ms": s.get("source_in_ms"),
                "source_out_ms": s.get("source_out_ms"),
                "timeline_in_ms": s.get("timeline_in_ms"),
                "variant_ids": list(s.get("variant_ids") or []),
                "audio_mode": s.get("audio_mode"), "claim_ids": list(s.get("claim_ids") or []),
                "match_reasons": list(s.get("match_reasons") or []),
                "required": bool(s.get("required")),
            })
        qc = self.quality_constraints or {}
        return {
            "brief_version_id": self.brief_version_id,
            "template_version_id": (self.source_refs or {}).get("template_version_id"),
            "fact_version_ids": list((self.source_refs or {}).get("fact_version_ids") or []),
            "seed": self.seed,
            "segments": segs,
            "bgm": qc.get("bgm") or {"asset_id": None, "beat_ids": [], "ducking": True},
            "subtitles": [],
            "render": qc.get("render") or {"width": 1080, "height": 1920, "fps": 30,
                                           "codec": "h264", "pixel_format": "yuv420p"},
            "status": self.status,
            "missing_sections": list(qc.get("missing_sections") or []),
        }


class ResearchTask(Base):
    """研究任务。固定本次输入的快照 id 与偏好版本。"""

    __tablename__ = "research_tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    purpose: Mapped[str] = mapped_column(String(64))
    target_ids: Mapped[list] = mapped_column(JSON, default=list)
    selection_snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    preferences_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    budget: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="DRAFT")
    job_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# ================================================================ P3 候选发现
#
# 契约 §3 / §5，主 PRD §6 D-01～D-04，实施手册 §7。
# 五条决定表结构的关键规则（写在这里，避免后来者"顺手优化"掉）：
#
# 1. **平台内去重、跨平台不合并**：候选的身份唯一约束是
#    ``(platform, platform_video_id)``。只用视频 ID 字符串会把两个平台的
#    视频错误合并（T13 专门构造了这个场景）。
# 2. **重复发现增加来源记录与指标快照，不增加独立样本数**（D-04）：
#    因此"命中"独立成 ``discovery_occurrences`` 表，候选行上只保留
#    ``occurrence_count``；样本数统计一律用候选**行数**，不用命中行数。
# 3. **未知不是 0**（契约 §5）：所有指标列可空，且**不给 0 默认值**。
#    给默认值等于把"没取到"写成"确实是 0"，会污染表现分档。
# 4. **无法标识的候选不丢弃**（契约 §5）：``quarantined`` 标记 + 原因，
#    保留可见、人工可处理。丢弃会让"来源给了东西但没法用"从报告里消失。
# 5. **反馈必须记录人和理由**（D-04）：``reason`` 非空，且反馈是**追加**的
#    事件记录，不覆盖历史。


class DiscoveryChannel(Base):
    """来源通道的人工维护列表（P3.1）。

    ``display_name`` 只给人看，**判定一律走 ``account_id`` / ``url``** ——
    同名账号完全可能是两个不同的人。只有名称、没有有效 ID/链接的记录
    仍然入表（人工维护需要看到它），但 ``configured`` 判定为假。
    """

    __tablename__ = "discovery_channels"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(24))          # SEARCH / AUTHOR / MANUAL_IMPORT
    provider: Mapped[str] = mapped_column(String(32))      # douyin / local ...
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    account_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    #: 最近一次诊断结果（登录失效 / 限流 / 结构变化都要留痕）
    last_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    @property
    def has_identity(self) -> bool:
        return bool((self.account_id or "").strip()) or bool((self.url or "").strip())

    def to_dict(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "provider": self.provider,
            "display_name": self.display_name, "account_id": self.account_id,
            "url": self.url, "enabled": self.enabled, "note": self.note,
            "has_identity": self.has_identity,
            "configured": self.enabled and (self.kind != "AUTHOR" or self.has_identity),
            "last_status": self.last_status, "failure_reason": self.failure_reason,
            "last_checked_at": _iso(self.last_checked_at),
        }


class DiscoveryCapabilityHealth(Base):
    """采集能力健康快照（D-01：状态、最近验证时间、验证查询、返回字段、失败原因）。

    保留**历史**而不是只存当前值：一次 "OK" 与一次 "AUTH_REQUIRED" 交替出现
    本身就是重要信息（说明登录在失效），只存最新值会把这条线索抹掉。

    ``is_fixture`` 必须落库：判定"自动发现可用"时要能排除夹具样本，
    而排除依据不能只存在于内存里。
    """

    __tablename__ = "discovery_capability_health"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    provider_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    capability: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32))
    configured: Mapped[bool] = mapped_column(Boolean, default=True)
    usable: Mapped[bool] = mapped_column(Boolean, default=False)
    verify_query: Mapped[str | None] = mapped_column(String(256), nullable=True)
    returned_fields: Mapped[list] = mapped_column(JSON, default=list)
    failure_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    blocked_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_fixture: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    round_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    verified_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "provider": self.provider,
            "provider_version": self.provider_version,
            "capability": self.capability, "status": self.status,
            "configured": self.configured, "usable": self.usable,
            "verify_query": self.verify_query,
            "returned_fields": self.returned_fields or [],
            "failure_reason": self.failure_reason, "blocked_by": self.blocked_by,
            "is_fixture": self.is_fixture,
            "verified_at": _iso(self.verified_at),
        }


class DiscoveryRound(Base):
    """一轮候选发现（P3.1 的"每轮最多 10 查询、每查询 30 样本"落在这里）。"""

    __tablename__ = "discovery_rounds"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: FULL（有自动来源可用）/ MANUAL_ONLY（人工导入兜底）
    mode: Mapped[str] = mapped_column(String(16), default="FULL")
    status: Mapped[str] = mapped_column(String(24), default="RUNNING", index=True)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    provider_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: 本轮是否由夹具数据产生。**夹具轮次不得用于宣布"自动发现可用"。**
    is_fixture: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    queries: Mapped[list] = mapped_column(JSON, default=list)
    budget: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 降级决策（模式、原因、下一步、是否阻塞自动发现验收）
    degrade: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    discovered_count: Mapped[int] = mapped_column(Integer, default=0)
    #: 独立样本数 = 候选**行数**（重复发现不增加这个数）
    independent_sample_count: Mapped[int] = mapped_column(Integer, default=0)
    occurrence_count: Mapped[int] = mapped_column(Integer, default=0)
    quarantined_count: Mapped[int] = mapped_column(Integer, default=0)
    #: 不可用来源单独退场时的说明（人话，供 UI 直接展示）
    degrade_reason: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    #: 人工导入兜底时保留的待研究任务（D-01：源不可用时保留任务）
    research_task_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    job_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    note: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "mode": self.mode, "status": self.status,
            "provider": self.provider, "provider_version": self.provider_version,
            "is_fixture": self.is_fixture, "queries": self.queries or [],
            "budget": self.budget, "degrade": self.degrade,
            "stop_reason": self.stop_reason,
            "discovered_count": self.discovered_count,
            "independent_sample_count": self.independent_sample_count,
            "occurrence_count": self.occurrence_count,
            "quarantined_count": self.quarantined_count,
            "degrade_reason": self.degrade_reason,
            "research_task_id": self.research_task_id, "job_id": self.job_id,
            "note": self.note,
            "started_at": _iso(self.started_at), "finished_at": _iso(self.finished_at),
        }


class DiscoveryCandidate(Base):
    """候选池中的一个**独立样本**（平台内按视频 ID 去重后的唯一一行）。"""

    __tablename__ = "discovery_candidates"
    __table_args__ = (
        # 平台内按视频 ID 去重；跨平台**不合并**（T13）
        UniqueConstraint("platform", "platform_video_id",
                         name="uq_discovery_candidate_identity"),
        # 无法标识时的兜底唯一性：NULL 不参与唯一性判定，所以可标识的行
        # （fingerprint 恒为 NULL）不受影响。没有它，同一条"取不到 ID 的
        # 残缺条目"会**每轮各插一行**，候选池会被同一堆垃圾撑大。
        UniqueConstraint("platform", "local_fingerprint",
                         name="uq_discovery_candidate_local_fingerprint"),
        Index("ix_discovery_candidate_round", "first_round_id"),
        Index("ix_discovery_candidate_tier", "tier"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    platform: Mapped[str] = mapped_column(String(16))
    #: 无法标识时为 NULL（此时 quarantined=True，仍保留可见）
    platform_video_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 平台 ID 取不到时的本地指纹（``platform|author_id|title`` 的 sha1 前 16 位）。
    #: **不是**平台 ID，所以不放进 ``platform_video_id`` —— 把它塞进那一列会让
    #: "这行的身份是平台给的还是我们自己编的"变成一个需要猜的问题。
    local_fingerprint: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True)
    source_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    author_id: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)
    author_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    title: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # 指标：None = 未知，**不是 0**（契约 §5）
    like_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    comment_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    collect_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    share_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    play_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: 累积的命中原因（D-04：保留所有命中原因，不因去重而丢）
    matched_by: Mapped[list] = mapped_column(JSON, default=list)
    #: 字段覆盖情况 {requested, received, missing_fields}
    coverage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 适配分与覆盖率（D-03：归一化分 + 覆盖率必须分开呈现）
    adaptation: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 表现分档（D-03：可比较样本不足时写"待验证"，不强行给档）
    performance: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 可解释性：为什么推荐 / 缺哪些证据 / 是高互动候选还是人工试验
    explainability: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 分层结果（PRIORITY / EXPLORE / LOW / INSUFFICIENT_COVERAGE / None）
    tier: Mapped[str | None] = mapped_column(String(32), nullable=True)

    #: 现状：NEW / DEEP_DIVE / KEPT / REJECTED / STRUCTURE_ONLY / SAME_PRODUCT_PENDING
    status: Mapped[str] = mapped_column(String(32), default="NEW", index=True)
    #: 样本计数恒为 1（每行就是一个独立样本）—— 保留此列是为了让"样本数 =
    #: 满足条件的行数"这条口径在表结构上可见，避免有人拿命中数当样本数。
    independent_sample: Mapped[bool] = mapped_column(Boolean, default=True)
    occurrence_count: Mapped[int] = mapped_column(Integer, default=0)
    manual_added: Mapped[bool] = mapped_column(Boolean, default=False)
    manual_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    #: 无法标识的候选：保留可见、人工可处理（契约 §5）
    quarantined: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    quarantine_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 是否被选入本轮深拆（配额 6/2/2：priority / control / explore）
    deep_dive_bucket: Mapped[str | None] = mapped_column(String(16), nullable=True)

    first_round_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "platform": self.platform,
            "platform_video_id": self.platform_video_id,
            "local_fingerprint": self.local_fingerprint,
            "source_url": self.source_url,
            "author_id": self.author_id, "author_name": self.author_name,
            "title": self.title, "published_at": _iso(self.published_at),
            "metrics": {
                "like_count": self.like_count, "comment_count": self.comment_count,
                "collect_count": self.collect_count, "share_count": self.share_count,
                "play_count": self.play_count, "duration_ms": self.duration_ms,
            },
            "matched_by": self.matched_by or [],
            "coverage": self.coverage, "adaptation": self.adaptation,
            "performance": self.performance, "explainability": self.explainability,
            "tier": self.tier, "status": self.status,
            "independent_sample": self.independent_sample,
            "occurrence_count": self.occurrence_count,
            "manual_added": self.manual_added, "manual_reason": self.manual_reason,
            "quarantined": self.quarantined,
            "quarantine_reason": self.quarantine_reason,
            "deep_dive_bucket": self.deep_dive_bucket,
            "first_seen_at": _iso(self.first_seen_at),
            "last_seen_at": _iso(self.last_seen_at),
        }


class DiscoveryOccurrence(Base):
    """一次"发现到该候选"的记录（含当时的指标快照）。

    D-04 原文：*重复发现增加来源记录和指标快照，不增加独立样本数*。
    所以这张表是**追加**的：同一条视频被两个通道命中就有两行，
    各自的通道、查询、命中原因、指标快照都要留下。
    """

    __tablename__ = "discovery_occurrences"
    __table_args__ = (Index("ix_discovery_occurrence_candidate", "candidate_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    candidate_id: Mapped[str] = mapped_column(
        ForeignKey("discovery_candidates.id", ondelete="CASCADE"), index=True)
    round_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    #: SEARCH / AUTHOR / MANUAL_IMPORT
    channel: Mapped[str] = mapped_column(String(24))
    query_text: Mapped[str | None] = mapped_column(String(255), nullable=True)
    author_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    matched_by: Mapped[list] = mapped_column(JSON, default=list)
    #: 本次观测到的指标（可能为 None：未知不补 0）
    metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 原始响应在本机产物库的引用（正文不落业务表）
    raw_artifact_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_fixture: Mapped[bool] = mapped_column(Boolean, default=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "candidate_id": self.candidate_id,
            "round_id": self.round_id, "channel": self.channel,
            "query_text": self.query_text, "author_ref": self.author_ref,
            "matched_by": self.matched_by or [], "metrics": self.metrics,
            "raw_artifact_id": self.raw_artifact_id,
            "is_fixture": self.is_fixture,
            "captured_at": _iso(self.captured_at),
        }


class DiscoveryFeedback(Base):
    """候选反馈（D-04 的五类）。**追加**记录，不覆盖历史；理由必填。"""

    __tablename__ = "discovery_feedback"
    __table_args__ = (Index("ix_discovery_feedback_candidate", "candidate_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    candidate_id: Mapped[str] = mapped_column(
        ForeignKey("discovery_candidates.id", ondelete="CASCADE"), index=True)
    #: KEEP / IRRELEVANT / NOT_FILMABLE / STRUCTURE_ONLY / SAME_PRODUCT_PENDING
    kind: Mapped[str] = mapped_column(String(32))
    person: Mapped[str] = mapped_column(String(64))
    #: 理由必填（D-04："记录人和理由"）—— 没有理由的拒绝无法复盘
    reason: Mapped[str] = mapped_column(String(1024))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "candidate_id": self.candidate_id,
            "kind": self.kind, "person": self.person, "reason": self.reason,
            "created_at": _iso(self.created_at),
        }


class DiscoveryPreferenceProposal(Base):
    """**可审阅**的偏好候选（P3.2）。

    PRD 原文：*仅调整可审阅的偏好候选，不立即训练黑箱评分*。
    因此这里存的是"建议怎么改偏好"，带证据与人工审阅结果，
    **不是**可被算法直接读取的权重 —— 权重只有人工接受后才由既有偏好链路写入。
    """

    __tablename__ = "discovery_preference_proposals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: KEYWORD / BLACKLIST / WEIGHT / SEED_SOURCE
    kind: Mapped[str] = mapped_column(String(24))
    proposal: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 支撑证据（哪些反馈、多少条）
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="PENDING", index=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    review_reason: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "proposal": self.proposal or {},
            "evidence": self.evidence, "status": self.status,
            "reviewed_by": self.reviewed_by, "review_reason": self.review_reason,
            "created_at": _iso(self.created_at), "reviewed_at": _iso(self.reviewed_at),
        }


# ================================================================ P4 多模态拆解
#
# 契约 §3 / §6，主 PRD §6 E-01～E-02，实施手册 §8。
# 七条决定表结构的关键规则（写在这里，避免后来者"顺手优化"掉）：
#
# 1. **拆解版本不可变**（契约 §6）：`breakdown_versions` 只**追加**，不做 UPDATE。
#    人工改一处口播识别后，"当时看到的是什么"必须还能翻出来 ——
#    覆盖旧行等于把追溯链剪断。
# 2. **同输入幂等**：`unique(reference_id, input_hash)`。输入 = 媒体文件哈希 +
#    `input_version` + 模型版本 + 提示词版本。**人工修订必须抬 `input_version`**，
#    否则"同一份输入只能有一份拆解"与"修订产生新版本"这两条会互相打架。
# 3. **每个判断都能回到证据**（契约 §6）：segment 的 `evidence_ids` 指向
#    `evidence_items`；**空证据的条目只能进 `uncertainties`，不计共性**。
# 4. **音轨存在不等于有人声**（契约 §6）：`transcript_status` 必须把
#    「无人声（这是**成功**）」与「ASR 报错（这是**失败**）」分开。
#    压成一个"失败"，无声片的正常结果就会被误报成故障。
# 5. **模板名不是唯一键**（契约 §3）：`template_families.name` 可改，
#    内容唯一性由 `(category, mechanism, presentation)` 承担。
# 6. **门槛未满只能出观察/试用**（手册 §8 P4.2）：`template_versions.status`
#    由门槛判定写入。**不足 10 条独立视频 / 3 作者 / 单作者占比 >40% 时，
#    不得写 `CANDIDATE`** —— 这条是防自催眠，不是"以后再收紧"。
# 7. **旧的 `templates` 表保留不迁**（契约 §3）：P4 的模板是"分组 + 版本 + 门槛"
#    的新口径，与旧表不是同一个概念；旧模板继续可用，但不冒充新口径的样本。

#: `transcript_status` 的取值。**`NO_SPEECH` 是成功，不是失败。**
TRANSCRIPT_STATUSES: tuple[str, ...] = (
    "OK",             # 有人声且转写成功
    "NO_SPEECH",      # 音轨存在但没有可用人声（契约 §6 原文那句话）
    "NO_AUDIO_TRACK", # 压根没有音轨
    "FAILED",         # 转写器报错 —— 只有它算失败
    "SKIPPED",        # 未尝试（如视频未取到）
)

#: `template_versions.status` 的取值（由门槛判定写入，不由调用方自选）。
TEMPLATE_STATUSES: tuple[str, ...] = (
    "OBSERVATION",  # 样本不足，只能"观察"
    "TRIAL",        # 够门槛但人工试用中
    "CANDIDATE",    # 达门槛（10 条 / 3 作者 / 单作者 ≤40%）
    "ACTIVE",
    "RETIRED",
)

#: 门槛（手册 §8 P4.2 原文）。改这三个数要同时改 `template_gate()`，
#: 并且必须重跑 T17 —— 它验的就是这三个数的分界。
TEMPLATE_MIN_UNIQUE_VIDEOS = 10
TEMPLATE_MIN_AUTHORS = 3
TEMPLATE_MAX_AUTHOR_SHARE = 0.40


class ReferenceVideo(Base):
    """可访问的参考视频（P4 输入）。

    ``rights_scope`` 恒为 ``reference``：契约 §3/§11 明确
    **参考视频即使手工打成 ready，也仍被 rights_scope 硬门控排除在生产素材池之外**。
    这不是"默认值"，是"唯一合法值"——写别的值需要先改契约。

    ⚠️ `platform_video_id` 用 `SYN-` 前缀的合成夹具**照样入表**，
    但 `is_synthetic=True` 必须落库：判定"这条拆解能不能进共性统计"时要能筛。
    """

    __tablename__ = "reference_videos"
    __table_args__ = (
        # 契约 §3：unique(platform, platform_video_id) —— 平台内唯一，跨平台不合并
        UniqueConstraint("platform", "platform_video_id",
                         name="uq_reference_videos_platform_video"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), index=True)
    platform_video_id: Mapped[str] = mapped_column(String(128))
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    author_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 媒体产物 id（指向 assets / job_artifacts）。取不到媒体时可以只有元数据。
    media_artifact_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    #: 本机媒体文件路径 —— 只由服务端写入，API 不接受任意路径（契约 §11）
    media_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    #: 媒体文件 SHA-256，拆解 input_hash 的组成部分
    media_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    #: ffprobe 原始元数据（时长/编码/分辨率/音轨是否存在）
    probe: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rights_scope: Mapped[str] = mapped_column(String(24), default="reference")
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    #: 人工备注（如"这个窗口是给 T17 的 4/3/3 分布用的"）
    note: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "platform": self.platform,
            "platform_video_id": self.platform_video_id, "title": self.title,
            "author_id": self.author_id, "published_at": _iso(self.published_at),
            "media_artifact_id": self.media_artifact_id,
            "media_path": self.media_path, "media_sha256": self.media_sha256,
            "duration_ms": self.duration_ms, "probe": self.probe,
            "rights_scope": self.rights_scope, "is_synthetic": self.is_synthetic,
            "note": self.note, "created_at": _iso(self.created_at),
        }


class EvidenceItem(Base):
    """证据最小单位（契约 §3 `evidence_items`）。

    **每一段口播、每一屏文字、每一次商品出现、每一次转场，都是一条独立证据**，
    带自己的 `[start_ms, end_ms]`。segment 里的判断只能通过 `evidence_ids`
    指向它们 —— 这样"人能点开每个关键判断，看到对应视频与时间片"才落得下地。

    ``review_state`` 承接 T16 的"人工修正一处口播识别"：
    人工改过的证据标 `HUMAN_CORRECTED` 并留 `corrected_from`，
    **不删原值** —— 修正过程本身就是证据。
    """

    __tablename__ = "evidence_items"
    __table_args__ = (
        Index("ix_evidence_items_ref_kind", "reference_id", "kind"),
        Index("ix_evidence_items_ref_start", "reference_id", "start_ms"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    reference_id: Mapped[str] = mapped_column(String(36), index=True)
    #: SPOKEN / ONSCREEN_TEXT / VISUAL / PRODUCT / TRANSITION / SCENE / METADATA
    kind: Mapped[str] = mapped_column(String(24))
    start_ms: Mapped[int] = mapped_column(Integer)
    end_ms: Mapped[int] = mapped_column(Integer)
    #: 契约 §3："必须引用存在媒体/文本产物"。空字符串等同未引用，写库前校验。
    artifact_id: Mapped[str] = mapped_column(String(256))
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 产出者版本（模型/规则），如 "faster-whisper:small"
    producer_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: AUTO / HUMAN_CONFIRMED / HUMAN_CORRECTED / REJECTED
    review_state: Mapped[str] = mapped_column(String(24), default="AUTO", index=True)
    #: 人工修正前的原值（只增不删）
    corrected_from: Mapped[str | None] = mapped_column(Text, nullable=True)
    corrected_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    corrected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "reference_id": self.reference_id, "kind": self.kind,
            "start_ms": self.start_ms, "end_ms": self.end_ms,
            "artifact_id": self.artifact_id, "text": self.text,
            "producer_version": self.producer_version,
            "review_state": self.review_state,
            "corrected_from": self.corrected_from,
            "corrected_by": self.corrected_by,
            "corrected_at": _iso(self.corrected_at),
            "note": self.note, "created_at": _iso(self.created_at),
        }


class BreakdownVersion(Base):
    """一条参考视频的一份拆解（**不可变**；契约 §3/§6）。

    契约 §6 的字段全部落在这里：`duration_ms` / `status` / `transcript_status` /
    `vision_status` / `segments` / `unresolved` / `input_hash` / `producer_versions`。

    ``segments`` 每项形状（契约 §6 原文定义）::

        {segment_id, start_ms, end_ms, spoken_text, onscreen_text,
         visual_description, role, claimed_benefits,
         evidence_ids, uncertainties}

    ``unresolved`` 记"看不了/没看清"的部分（如遮挡片的链扣）。
    契约 §6：**空证据只能作 hypothesis** —— 所以这类条目的 `evidence_ids` 为空、
    内容进 `uncertainties`，聚合时**不计共性**。
    """

    __tablename__ = "breakdown_versions"
    __table_args__ = (
        # 契约 §3：unique(reference_id, input_hash)
        UniqueConstraint("reference_id", "input_hash",
                         name="uq_breakdown_versions_ref_input"),
        Index("ix_breakdown_versions_ref_version", "reference_id", "version"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    reference_id: Mapped[str] = mapped_column(String(36), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    #: 输入版本号。**人工修订必须 +1**，否则唯一约束会把修订挡在门外（见模块头规则 2）
    input_version: Mapped[int] = mapped_column(Integer, default=1)
    input_hash: Mapped[str] = mapped_column(String(64))
    model_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: 只增不改：RUNNING / DONE / FAILED / PARTIAL
    status: Mapped[str] = mapped_column(String(24), default="DONE", index=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: 见 TRANSCRIPT_STATUSES：**NO_SPEECH 是成功，FAILED 才是失败**
    transcript_status: Mapped[str] = mapped_column(String(24), default="SKIPPED")
    transcript_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    vision_status: Mapped[str] = mapped_column(String(24), default="SKIPPED")
    vision_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    segments: Mapped[list] = mapped_column(JSON, default=list)
    unresolved: Mapped[list] = mapped_column(JSON, default=list)
    evidence_ids: Mapped[list] = mapped_column(JSON, default=list)
    producer_versions: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 人工修订链：指向被修订的那一版（旧版**不删**）
    revision_of: Mapped[str | None] = mapped_column(String(36), nullable=True)
    revision_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "reference_id": self.reference_id,
            "version": self.version, "input_version": self.input_version,
            "input_hash": self.input_hash,
            "model_version": self.model_version,
            "prompt_version": self.prompt_version, "status": self.status,
            "duration_ms": self.duration_ms,
            "transcript_status": self.transcript_status,
            "transcript_error": self.transcript_error,
            "vision_status": self.vision_status, "vision_error": self.vision_error,
            "segments": self.segments or [], "unresolved": self.unresolved or [],
            "evidence_ids": self.evidence_ids or [],
            "producer_versions": self.producer_versions,
            "revision_of": self.revision_of,
            "revision_reason": self.revision_reason,
            "created_at": _iso(self.created_at),
        }


class TemplateFamily(Base):
    """模板族（契约 §3）: **名称可改，不能作唯一内容键**。

    内容唯一键是 `(category, mechanism, presentation)` 三元组 ——
    同一个"内容表达问题/结构"只能有一个族，改名字不该产生第二个族。
    """

    __tablename__ = "template_families"
    __table_args__ = (
        UniqueConstraint("category", "mechanism", "presentation",
                         name="uq_template_families_group"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(256))
    category: Mapped[str] = mapped_column(String(128))
    mechanism: Mapped[str] = mapped_column(String(128))
    presentation: Mapped[str] = mapped_column(String(128))
    note: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name,
            "category": self.category, "mechanism": self.mechanism,
            "presentation": self.presentation, "note": self.note,
            "created_at": _iso(self.created_at), "updated_at": _iso(self.updated_at),
        }


class TemplateVersion(Base):
    """模板版本（契约 §3 §6）: **同组同输入 hash 幂等；版本不可变**。

    ``status`` 由门槛判定写入（见 TEMPLATE_STATUSES / TEMPLATE_MIN_*）：
    样本不足时只能 `OBSERVATION`，够门槛但人工在试用时 `TRIAL`，
    只有同时满足"10 条独立视频 + 3 作者 + 单作者 ≤40%"才允许 `CANDIDATE`。
    **调用方不得自选 status** —— 那是 P4 防自催眠的核心。

    `sample_ids` / `breakdown_ids` / `limitations` / `feature_support` 都要落库：
    关卡要求"人能点开模板里的每个关键判断，看到对应视频与时间片"，
    所以样本与拆解必须能从这一行直接追回去。
    """

    __tablename__ = "template_versions"
    __table_args__ = (
        UniqueConstraint("family_id", "version", name="uq_template_versions_family_version"),
        # 同组同输入 hash 幂等
        UniqueConstraint("family_id", "sample_hash", name="uq_template_versions_sample_hash"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    family_id: Mapped[str] = mapped_column(String(36), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    group_key: Mapped[dict] = mapped_column(JSON, default=dict)
    sample_ids: Mapped[list] = mapped_column(JSON, default=list)
    breakdown_ids: Mapped[list] = mapped_column(JSON, default=list)
    sample_hash: Mapped[str] = mapped_column(String(64))
    rule_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 门槛证据（unique_videos / authors / max_author_share / 判定理由）
    evidence_summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 每个特征的分母：{"feature":…, "support":…, "observable":…, "total":…}
    feature_support: Mapped[list] = mapped_column(JSON, default=list)
    limitations: Mapped[list] = mapped_column(JSON, default=list)
    body: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 由门槛判定写入，调用方不得自选（见类 docstring）
    status: Mapped[str] = mapped_column(String(24), default="OBSERVATION", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "family_id": self.family_id, "version": self.version,
            "group_key": self.group_key or {}, "sample_ids": self.sample_ids or [],
            "breakdown_ids": self.breakdown_ids or [],
            "sample_hash": self.sample_hash,
            "rule_version": self.rule_version,
            "evidence_summary": self.evidence_summary,
            "feature_support": self.feature_support or [],
            "limitations": self.limitations or [], "body": self.body,
            "status": self.status, "created_at": _iso(self.created_at),
        }


class TemplateTransition(Base):
    """模板版本的状态迁移记录（契约 §11 `POST /template-versions/{id}/transition`）。

    **append-only**。契约规定这个端点要收 `target_state` / `reason` /
    `expected_version` —— 其中 `reason` 若没有落点，就等于"要了但不用"：
    业主填的理由在响应里回显一下随即消失，事后无法回答
    "这个观察版是谁、凭什么、什么时候被改成试用版的"。

    而"哪些是观察、哪些是推断"这条关卡要求，问的本来就是**判断的依据**；
    状态从 `OBSERVATION` 走到 `TRIAL`/`ACTIVE`，正是判断链上最需要留痕的一跳。

    ``expected_version`` 记的是**当时看到的版本号**（乐观锁），
    不是"迁移后的版本" —— 这样并发改过才能事后看出来。
    """

    __tablename__ = "template_transitions"
    __table_args__ = (
        Index("ix_template_transitions_version", "version_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    version_id: Mapped[str] = mapped_column(String(36), index=True)
    from_status: Mapped[str] = mapped_column(String(24))
    to_status: Mapped[str] = mapped_column(String(24))
    #: 发起人。**人工动作必须留名**（"人做的决定"才需要人负责）
    person: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 理由，必填（没有理由的迁移无法复盘）
    reason: Mapped[str] = mapped_column(String(512))
    #: 发起时看到的版本号（乐观锁依据）
    expected_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "version_id": self.version_id,
            "from_status": self.from_status, "to_status": self.to_status,
            "person": self.person, "reason": self.reason,
            "expected_version": self.expected_version,
            "created_at": _iso(self.created_at),
        }


# ---------------------------------------------------------------- 分析运行（P8 / PRD §12 L-01、L-02）
#: 一次分析运行的**样本充分性判定**（L-02 原文：「每组不足 5 个独立 Publication 只输出观察；
#: 达到 5 条也只具备生成候选行动的资格，**不代表显著**」）。
#:
#: ⚠️ **枚举里刻意没有 ``SIGNIFICANT``** —— 这样"统计显著"这个结论**在代码层面就写不出来**，
#: 而不是靠服务层一句 `if` 拦。铁律：能拦在类型/约束层的，不要只拦在 `if` 里。
ANALYSIS_VERDICTS: tuple[str, ...] = ("NOT_EVALUATED", "OBSERVATION", "ACTION_CANDIDATE")

#: 模型解释环节的四态（铁律 18：``OK``/``FAILED``/``NOT_EVALUATED``，外加"没要求解释"的 ``SKIPPED``）。
#: 关键：**模型不可用 ≠ 分析失败** —— 数值是程序算的，分析照常产出，只是解释这一半记 ``NOT_EVALUATED``。
MODEL_STATUSES: tuple[str, ...] = ("SKIPPED", "OK", "FAILED", "NOT_EVALUATED")


class AnalysisRun(Base):
    """**冻结分析数据集**的一次运行（契约 §3 ``analysis_runs``；PRD §12 L-01）。

    契约原话（§3 表尾注）：**「冻结输入，重跑生成独立运行」**。这两句各有一个落点：

    1. **冻结输入** ⇒ 本表不只存 ``snapshot_ids``（id 只是指针，快照被修订后就漂了），
       还存 ``dataset`` —— 运行时**逐条固定下来的有效值**。``dataset_hash`` 是对
       ``dataset`` 的规范化哈希 ⇒ **同输入同 hash、输入被改则 hash 变**。
    2. **重跑生成独立运行** ⇒ ``dataset_hash`` 上**没有唯一约束**：同输入再跑一次，
       得到**新的一行**（同一 hash），而不是覆盖旧行。历史运行**只增不改**。

    ⚠️ **解释与数值分离**：``stats`` 是**程序**算的（确定性、可复算）；``model_output``
       是模型**引用** ``stats`` 写的解释。模型不重算、不补缺失数据 —— 若模型文本里
       出现了 ``stats`` 里没有的数值，``model_output["numeric_audit"]`` 会把它标出来，
       运行状态退到 ``FAILED``（而不是假装没问题）。
    """

    __tablename__ = "analysis_runs"
    __table_args__ = (
        Index("ix_analysis_runs_dataset_hash", "dataset_hash"),
        CheckConstraint(
            "verdict IN ('" + "','".join(ANALYSIS_VERDICTS) + "')",
            name="ck_analysis_runs_verdict"),
        CheckConstraint(
            "model_status IN ('" + "','".join(MODEL_STATUSES) + "')",
            name="ck_analysis_runs_model_status"),
        CheckConstraint("length(dataset_hash) = 64",
                        name="ck_analysis_runs_dataset_hash_len"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: 冻结数据集哈希（sha256 hex）。同输入同值；**不唯一** —— 重跑生成独立运行。
    dataset_hash: Mapped[str] = mapped_column(String(64))
    #: 参与本次运行的快照 id（已排序），供回溯与「重跑生成独立运行」的对账。
    snapshot_ids: Mapped[list] = mapped_column(JSON, default=list)
    #: **冻结的有效值**（真正让"冻结输入"成立的那一份），逐条含业务键与指标。
    dataset: Mapped[list] = mapped_column(JSON, default=list)
    #: 窗口定义（名称/目标偏移/容差/区间）。
    window: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 可比性规则（哪些维度必须相同），L-02「同商品/规格、同账号、同观察窗口…」。
    cohort_rule: Mapped[dict] = mapped_column(JSON, default=dict)
    #: **程序算出的**分组统计（中位数/范围/总量/有效样本数/总分子/总分母）。
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 被剔除的样本与**原因**（L-02「剔除原因可见」）。
    exclusions: Mapped[list] = mapped_column(JSON, default=list)
    #: 样本充分性判定。见 ``ANALYSIS_VERDICTS``（没有 SIGNIFICANT）。
    verdict: Mapped[str] = mapped_column(String(24), default="NOT_EVALUATED")
    #: 模型解释（事实 / 解释假设 / 行动建议）+ 数值一致性审计。**不含任何重算结果**。
    model_output: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    model_status: Mapped[str] = mapped_column(String(16), default="NOT_EVALUATED")
    #: 规则版本：规则改了要能看出来（旧运行不因规则升级而被重新解释）。
    analysis_version: Mapped[str] = mapped_column(String(32))
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "dataset_hash": self.dataset_hash,
            "snapshot_ids": list(self.snapshot_ids or []),
            "dataset": list(self.dataset or []),
            "window": dict(self.window or {}),
            "cohort_rule": dict(self.cohort_rule or {}),
            "stats": dict(self.stats or {}),
            "exclusions": list(self.exclusions or []),
            "verdict": self.verdict,
            "model_output": self.model_output,
            "model_status": self.model_status,
            "analysis_version": self.analysis_version,
            "created_by": self.created_by,
            "created_at": _iso(self.created_at),
        }


# ---------------------------------------------------------------- 知识与策略（P8.2 / T32，主 PRD §12 L-03）
#: 知识状态机（**L-03 原文**）：``DRAFT（候选）→TRIAL（试验）→ACTIVE（启用）→RETIRED（停用）``。
KNOWLEDGE_STATUSES: tuple[str, ...] = ("DRAFT", "TRIAL", "ACTIVE", "RETIRED")

#: **允许的迁移方向只在这一处定义**，别处不得再判一次（两份判断迟早会分叉）。
#: ⚠️ 刻意**没有反向边**（``TRIAL→DRAFT`` / ``ACTIVE→TRIAL``）：L-03 只给了单向链，
#: 多写一条就等于替业主发明规则。要"回到上一版"请**新建版本**，或先 ``RETIRED``。
KNOWLEDGE_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "DRAFT": ("TRIAL", "RETIRED"),
    "TRIAL": ("ACTIVE", "RETIRED"),
    "ACTIVE": ("RETIRED",),
    "RETIRED": (),
}

#: 需要**人工批准**的目标状态 —— L-03「**人工确认**开启试验时限定…」。
#: DRAFT→* 是"提出来"，TRIAL/ACTIVE 是"被批准"，所以必须有 actor 落痕。
KNOWLEDGE_HUMAN_APPROVAL_REQUIRED: tuple[str, ...] = ("TRIAL", "ACTIVE")

#: TRIAL 最多影响的新内容计划比例（L-03「**最多影响20%的新内容计划**」）。
#: ⚠️ 配额一律 **floor**（见 ``strategy.trial_quota``）：少量计划时向上取整会**直接突破配额**
#: ——1 个计划取整成 1 就是 100%。
TRIAL_MAX_SHARE: float = 0.20

#: ``strategy_versions.status`` 取值。**同一时刻最多一行 ACTIVE**（由部分唯一索引兜住）。
STRATEGY_STATUSES: tuple[str, ...] = ("INACTIVE", "ACTIVE", "RETIRED")

#: 审计流水（``lifecycle_transitions``）的条目类型。
LIFECYCLE_KINDS: tuple[str, ...] = ("transition", "trial_allocation", "conflict_todo")


class KnowledgeVersion(Base):
    """知识版本（契约 §3 ``knowledge_versions``；主 PRD §12 L-03；验收 **T32**）。

    契约原文行：

        | knowledge_versions | id,family_id,version,status,scope,evidence,action,review_at,locked
          | **候选不写生效策略** |

    契约给的八列**全部落成同名列**；实施者新增的列见迁移报告（逐项说明映射）。

    三条不变量由**数据库**兜住，而不是只在服务层写 ``if``：

    1. ``UNIQUE(family_id, version)`` —— 版本**不可变**：同一族同一版号只能有一行。
       改结论必须**新建版本**（"旧的仍可解析"）。
    2. ``ck_knowledge_versions_trial_scope`` —— ``status='TRIAL'`` 时 ``scope_keys > 0``。
       L-03「人工确认开启试验时**限定**商品/品类/账号/模板版本、适用流量与窗口」：
       没有 scope 的试用等于"没有边界地生效"，必须在**写库那一刻**就拒绝。
       （可移植性：PG 的 ``json`` 类型没有 ``=``／``<>`` 运算符，所以**不能**写
       ``scope <> '{}'``。改用一个显式计数的整数列 ``scope_keys``，两边都能判。）
    3. ``ck_knowledge_versions_status`` —— 取值域。
    """

    __tablename__ = "knowledge_versions"
    __table_args__ = (
        UniqueConstraint("family_id", "version",
                         name="uq_knowledge_versions_family_version"),
        Index("ix_knowledge_versions_family", "family_id", "version"),
        CheckConstraint("status IN ('" + "','".join(KNOWLEDGE_STATUSES) + "')",
                        name="ck_knowledge_versions_status"),
        CheckConstraint("version > 0", name="ck_knowledge_versions_version_positive"),
        CheckConstraint("scope_keys >= 0", name="ck_knowledge_versions_scope_keys"),
        CheckConstraint("status <> 'TRIAL' OR scope_keys > 0",
                        name="ck_knowledge_versions_trial_scope"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: 同一条知识的**版本族**。版本号在族内递增；族名本身**不作内容键**
    #: （与 §3 ``template_families`` 那条"名称可改，不能作唯一内容键"同一纪律）。
    family_id: Mapped[str] = mapped_column(String(36), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    #: 状态机当前状态。见 ``KNOWLEDGE_STATUSES`` / ``KNOWLEDGE_TRANSITIONS``。
    status: Mapped[str] = mapped_column(String(16), default="DRAFT", index=True)
    #: 适用边界：``{products|category|account_ids|template_version_ids|traffic_types|window}``。
    #: TRIAL/ACTIVE 必须有（见上面的 CHECK）。
    scope: Mapped[dict] = mapped_column(JSON, default=dict)
    #: ``scope`` 的键个数（**写库时由服务算好**）。存在的唯一理由是让上面那条 CHECK 可移植。
    scope_keys: Mapped[int] = mapped_column(Integer, default=0)
    #: 结论与证据：``{conclusion, metric, n, analysis_run_ids, limitations, conflicts}``。
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 下一步动作与成败判据：``{recommendation, target, direction, success_criteria,
    #: failure_criteria, next_action}``。``target`` + ``direction`` 是**冲突判据**的两项。
    action: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 复查时间（L-03「初始复查周期30天」「到期标记待复核」）。
    review_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 人工锁定：锁上之后**自动流程不得改它**（L-03「人工锁定」）。
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "family_id": self.family_id, "version": self.version,
            "status": self.status, "scope": dict(self.scope or {}),
            "scope_keys": self.scope_keys,
            "evidence": dict(self.evidence or {}),
            "action": dict(self.action or {}),
            "review_at": _iso(self.review_at), "locked": bool(self.locked),
            "created_by": self.created_by, "created_at": _iso(self.created_at),
        }


class StrategyVersion(Base):
    """策略版本（契约 §3 ``strategy_versions``；主 PRD §12 L-03；验收 **T32**）。

    契约原文行：

        | strategy_versions | id,parent_id,knowledge_version_ids,parameters,activated_by,activated_at
          | **启用/回滚留审计** |

    ``status`` / ``created_by`` 是实施者新增列（契约要求"逐项说明映射"）：契约只给
    "启用/回滚留审计"，而"**当前生效的是哪一版**"必须能查到 —— 否则 ``expected_current_id``
    这个乐观锁无从校验。

    ⚠️ **同一时刻最多一行 ``ACTIVE``**：用**部分唯一索引**（``WHERE status='ACTIVE'``）
    在**数据库**层兜住。"原子切版本"如果只靠服务层先关旧再开新的两句话，中间失败就会留下
    **两个 ACTIVE**，而那时任何读参数的地方都会拿到不确定的结果。

    ⚠️ ``activated_by`` / ``activated_at`` 是**历史事实**：一旦启用过就永久保留，
    停用/被切走时**不清空**（清了就等于"没人启用过"，审计链断掉）。所以下面那条 CHECK
    只要求单向蕴含 ``ACTIVE ⇒ 有启用人``。
    """

    __tablename__ = "strategy_versions"
    __table_args__ = (
        UniqueConstraint("version", name="uq_strategy_versions_version"),
        #: 至多一行 ACTIVE —— 部分唯一索引（SQLite 3.8+ / PG 都支持）。
        Index("uq_strategy_versions_single_active", "status", unique=True,
              sqlite_where=text("status = 'ACTIVE'"),
              postgresql_where=text("status = 'ACTIVE'")),
        CheckConstraint("status IN ('" + "','".join(STRATEGY_STATUSES) + "')",
                        name="ck_strategy_versions_status"),
        CheckConstraint("version > 0", name="ck_strategy_versions_version_positive"),
        CheckConstraint("status <> 'ACTIVE' OR activated_by IS NOT NULL",
                        name="ck_strategy_versions_active_actor"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: 演进链上的上一版（首版为 NULL）。回滚**不删也不改**这条链。
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    #: 单调递增的版本号（回滚端点按它指定目标；乐观锁 ``expected_version`` 也用它）。
    version: Mapped[int] = mapped_column(Integer, default=1)
    #: 本策略**依据的知识版本**（只允许引用 ACTIVE 的，见 ``strategy.activate``）。
    knowledge_version_ids: Mapped[list] = mapped_column(JSON, default=list)
    #: 策略参数：排序 / 推荐模板 / 提示。**生效参数的唯一来源就是它**。
    parameters: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="INACTIVE", index=True)
    activated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "parent_id": self.parent_id, "version": self.version,
            "knowledge_version_ids": list(self.knowledge_version_ids or []),
            "parameters": dict(self.parameters or {}),
            "status": self.status,
            "activated_by": self.activated_by,
            "activated_at": _iso(self.activated_at),
            "created_by": self.created_by, "created_at": _iso(self.created_at),
        }


class LifecycleTransition(Base):
    """知识/策略的**追加式**审计流水（契约 §3 未单列；映射说明见迁移报告）。

    为什么需要它：契约 §3 对这两张表的表尾注分别是「**候选不写生效策略**」与
    「**启用/回滚留审计**」，而 T32 要求「批准、版本、作用域、操作者和回滚**均可追溯**」。
    追溯需要一个 **append-only** 的落点 —— 既有 ``template_transitions`` 就是同一先例。

    本表**只留痕、不做业务判断**：谁、什么时候、把哪一版、从什么状态、改成什么状态、
    为什么、当时看到的版本号是多少。``payload`` 放结构化补充（配额计算、回滚目标、
    冲突指向），这样"为什么被拒"也能事后回答。
    """

    __tablename__ = "lifecycle_transitions"
    __table_args__ = (
        Index("ix_lifecycle_transitions_entity", "entity_type", "entity_id", "created_at"),
        CheckConstraint("entity_type IN ('knowledge','strategy')",
                        name="ck_lifecycle_transitions_entity"),
        CheckConstraint("kind IN ('" + "','".join(LIFECYCLE_KINDS) + "')",
                        name="ck_lifecycle_transitions_kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(16))
    entity_id: Mapped[str] = mapped_column(String(36), index=True)
    kind: Mapped[str] = mapped_column(String(24), default="transition")
    from_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: 乐观锁：**当时看到的版本号**（不是"迁移后"的版本号）——
    #: 这样并发改过才能事后看出来。
    expected_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    scope: Mapped[dict] = mapped_column(JSON, default=dict)
    reason: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "entity_type": self.entity_type, "entity_id": self.entity_id,
            "kind": self.kind, "from_status": self.from_status,
            "to_status": self.to_status, "expected_version": self.expected_version,
            "scope": dict(self.scope or {}), "reason": self.reason,
            "actor": self.actor, "payload": dict(self.payload or {}),
            "created_at": _iso(self.created_at),
        }


# ------------------------------------------------- P8.3 选品反馈包与回执（T33）
#: 反馈包的状态。**只有两态**，不把"店主怎么处理的"塞进状态 ——
#: 那是 ``receipt.applied_actions`` 的内容。两态的含义是"内容侧知道了什么"：
#:
#: * ``EXPORTED``：包已导出，内容侧**还不知道**选品侧怎么处理；
#: * ``RECEIPT_IMPORTED``：回执已显式导入（不论店主改没改分）。
FEEDBACK_STATUSES: tuple[str, ...] = ("EXPORTED", "RECEIPT_IMPORTED")

#: 建议动作的类型白名单。**每一个都对应选品侧一个既有业务函数**（契约 §13
#: 「通过现有业务函数写入修正和review_log」）：
#:
#: ====================  ==========================================
#: ``FIX_DIMENSION``     ``dao.fix_product_dimension(product_id, dim, new_score, reason)``
#: ``SET_STATUS``        ``dao.update_product_status(product_id, status, user_comment)``
#: ``RETRACT``           ``dao.retract_product(product_id, reason)``
#: ``RECOVER``           ``dao.recover_product(product_id, reason)``
#: ``NO_CHANGE``         **不调用任何函数** —— 只记录"决定不改"及原因
#: ====================  ==========================================
#:
#: ⚠️ 白名单的意义不只是"防写错"：它让**反馈包里不可能出现**"执行某段 SQL"这种动作。
#: 契约 §13「所有字段为建议证据，**不携带直接SQL或执行命令**」在**类型层**就成了真。
FEEDBACK_ACTION_TYPES: tuple[str, ...] = (
    "FIX_DIMENSION", "SET_STATUS", "RETRACT", "RECOVER", "NO_CHANGE")

#: 源记录在内容侧的映射状态（**「未知商品映射不自动应用」的判据**）。
#:
#: * ``MAPPED``：``source_product_links.content_product_id`` 非空；
#: * ``UNMAPPED``：为空 ⇒ **只进 findings / limitations，不得产生任何 action**。
MAPPING_STATUSES: tuple[str, ...] = ("MAPPED", "UNMAPPED")

#: 反馈包格式版本（契约 §13 第一项 ``schema_version``）。
FEEDBACK_SCHEMA_VERSION: str = "selection-feedback/1"


class SelectionFeedback(Base):
    """选品反馈包 + 回执（契约 §3 ``selection_feedback``；§13 协议；验收 **T33**）。

    契约 §3 原文行：

        | selection_feedback | id,source_links,product_ids,analysis_ids,findings,
          limitations,status,receipt | **feedback_id幂等应用** |

    契约 §13 全文的两段，逐句对应到本表的列：

    1. 「反馈包含 schema_version、feedback_id、created_at、source_record_ids、
       content_product_ids、analysis_run_ids、metric_windows、evidence_refs、findings、
       limitations、proposed_actions。」
       ⇒ ``schema_version`` / ``id``（= feedback_id）/ ``created_at`` / ``source_links``
       （内含 source_record_ids 与各自的映射状态）/ ``product_ids`` / ``analysis_ids`` /
       ``metric_windows`` / ``evidence_refs`` / ``findings`` / ``limitations`` /
       ``proposed_actions``。
    2. 「选品侧读取包后显示：哪个商品、哪些视频/窗口、做了几次尝试、可拍性与成本、
       点击/成交证据是否可归属、建议改什么。」
       ⇒ ``preview``（**给选品侧看的摘要**，逐项对应该句的六个问句）。
    3. 「店主确认后通过现有业务函数写入修正和review_log；生成receipt含feedback_id、
       applied_actions、actor、time。」
       ⇒ ``receipt``（四个键）+ ``receipt_actor`` / ``receipt_at``（可查询，不必只埋在 JSON）。
    4. 「重复包只显示既有回执，不能重复加分。」
       ⇒ ``package_hash`` 唯一（同输入重复导出返回**原包**）+ ``receipt_hash`` 唯一
       （同一份回执重复导入返回**原回执**，不重复应用）。
    5. 「内容侧通过显式导入回执同步显示状态，**不主动改选品库**。」
       ⇒ 本表在**内容库**里；内容侧对 ``selection.db`` 只有 ``SelectionReader``（只读）。

    ⚠️ **为什么 ``package_hash`` 不含 ``id`` / ``created_at``**：幂等导出的键必须是
    "**这份输入**"，不是"**这次请求**"。把 id/时间算进去，每次导出都是新 hash ⇒
    "重复包只显示既有回执"永远不成立。所以 hash 只对**实质内容**取（见
    ``services/selection_feedback.compute_package_hash``）。
    """

    __tablename__ = "selection_feedback"
    __table_args__ = (
        # 幂等导出的键：同输入第二次导出直接返回原包（不新建行）。
        UniqueConstraint("package_hash", name="uq_selection_feedback_package_hash"),
        # 幂等导入的键：同一份回执第二次导入直接返回原回执（不重复应用）。
        UniqueConstraint("receipt_hash", name="uq_selection_feedback_receipt_hash"),
        Index("ix_selection_feedback_status", "status", "created_at"),
        CheckConstraint("status IN ('" + "','".join(FEEDBACK_STATUSES) + "')",
                        name="ck_selection_feedback_status"),
        CheckConstraint("length(package_hash) = 64",
                        name="ck_selection_feedback_package_hash_len"),
        CheckConstraint("receipt_hash IS NULL OR length(receipt_hash) = 64",
                        name="ck_selection_feedback_receipt_hash_len"),
        # 单向蕴含：**收到回执就必须能说出是谁、什么时候确认的**。
        # 反过来不成立（EXPORTED 时 receipt 必须为空，但那由服务层保证，不写成双向 ——
        # 双向蕴含会让"撤回一个错导入的回执"变成不可表达的运维动作）。
        CheckConstraint(
            "status <> 'RECEIPT_IMPORTED' OR (receipt IS NOT NULL "
            "AND receipt_actor IS NOT NULL AND receipt_at IS NOT NULL)",
            name="ck_selection_feedback_receipt_present"),
    )

    #: ``feedback_id``。契约 §3 的 ``id``。
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: 契约 §13 第一项。格式变了就要新版适配器，不能默默按新格式读旧包。
    schema_version: Mapped[str] = mapped_column(
        String(32), default=FEEDBACK_SCHEMA_VERSION)
    #: **语义指纹**（sha256 hex，不含 id/created_at）。唯一 ⇒ 幂等导出。
    package_hash: Mapped[str] = mapped_column(String(64))
    #: 来源记录引用：``[{source_system, source_record_id, content_product_id,
    #: mapping_status, batch_id}]``。``mapping_status=UNMAPPED`` 的条目**不会**出现在
    #: ``proposed_actions`` 里（结构上不可能对未知映射发起动作）。
    source_links: Mapped[list] = mapped_column(JSON, default=list)
    #: 内容侧商品 id（去重、排序）。
    product_ids: Mapped[list] = mapped_column(JSON, default=list)
    #: 参与本包的 ``analysis_runs.id``（**不是** dataset_hash —— 重跑是独立运行）。
    analysis_ids: Mapped[list] = mapped_column(JSON, default=list)
    #: 指标窗口证据：``[{publication_id, window, source_cutoff_at, plays, likes,
    #: metric_snapshot_ids, ...}]``。没有它，"反馈可追溯到具体发布与指标窗口"
    #: （实施手册 §12 关卡原文）就只是句口号。
    metric_windows: Mapped[list] = mapped_column(JSON, default=list)
    #: 证据引用：``{analysis_runs: [...], metric_snapshots: [...], publications: [...]}``。
    evidence_refs: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 结论（逐条带 ``analysis_run_id`` 与 ``verdict``，便于对账到具体运行）。
    findings: Mapped[list] = mapped_column(JSON, default=list)
    #: 限制（**分开列**，不混进 findings —— 混在一起读的人会把它当结论）。
    limitations: Mapped[list] = mapped_column(JSON, default=list)
    #: 建议动作（``action_type`` 必须在白名单内；**不含 SQL**）。
    proposed_actions: Mapped[list] = mapped_column(JSON, default=list)
    #: 给选品侧看的摘要（契约 §13 第二段的六个问句，逐项一个键）。
    preview: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 本机包文件清单：``[{format: "json"|"markdown", path, sha256, bytes}]``。
    export_files: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="EXPORTED")
    #: 回执：``{feedback_id, applied_actions, actor, time, skipped, failed}``。
    receipt: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 回执指纹（sha256 hex）。唯一 ⇒ 同一份回执重复导入**不重复应用**。
    receipt_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    receipt_actor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    receipt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "schema_version": self.schema_version,
            "package_hash": self.package_hash,
            "source_links": list(self.source_links or []),
            "product_ids": list(self.product_ids or []),
            "analysis_ids": list(self.analysis_ids or []),
            "metric_windows": list(self.metric_windows or []),
            "evidence_refs": dict(self.evidence_refs or {}),
            "findings": list(self.findings or []),
            "limitations": list(self.limitations or []),
            "proposed_actions": list(self.proposed_actions or []),
            "preview": dict(self.preview or {}),
            "export_files": list(self.export_files or []),
            "status": self.status,
            "receipt": dict(self.receipt) if self.receipt else None,
            "receipt_actor": self.receipt_actor,
            "receipt_at": _iso(self.receipt_at),
            "created_by": self.created_by, "created_at": _iso(self.created_at),
        }

# ------------------------------------------------- 本店内容证据（T34 并列区）
#: 证据状态。与 ``selection_feedback.status`` 是两回事：那条是"包发出去/回执收回来"，
#: 这条是"这份本店证据录进来/店主确认过"。
EVIDENCE_STATUSES: tuple[str, ...] = ("DRAFT", "CONFIRMED")
#: 可拍性建议的取值域。**没有** "SCORE" —— 可拍性只出建议，不出分。
SHOOTABILITY_VERDICTS: tuple[str, ...] = (
    "SHOOTABLE", "NEEDS_RESHOOT", "NOT_SHOOTABLE", "UNKNOWN")
#: 本店证据**并列于**哪两个原口径字段（T34：「两种证据均不覆盖原'同款视频数量'口径」）。
#: 这个元组是**只读声明**：它说明"我们并列在哪两个字段旁边"，
#: 而不是"我们可以写这两个字段"。
PARALLEL_FIELDS: tuple[str, ...] = ("video_count", "content_score")
EVIDENCE_SCHEMA_VERSION: str = "content-evidence/1"


class ContentEvidence(Base):
    """本店内容证据（T34；主 PRD §12 L-04「引入并列'本店内容证据'字段」）。

    L-04 原文：

        不得把"采到30条视频"转换为全平台video_count，不把内容分和同一份反馈
        重复加权，也不因单条低播放自动拒绝商品。首版保留原评分，引入并列
        "本店内容证据"字段；积累真实数据后再由设计者制定评分改版。

    T34 原文：

        发现搜索命中 300 条，但无法确认同款视频数；同时有 2 条自有发布观察。
        两种证据均不覆盖原"同款视频数量"口径；建议可拍性和内容表现另列，
        任何评分修订都需明确依据及店主确认。

    ⚠️ **本表刻意没有 `video_count` / `same_video_count` / `content_score` 任何一列。**
    这不是省事，是**结构性保证**：内容侧**没有地方**可以写"同款视频数量"或"内容分"，
    所以"不覆盖原口径"不依赖任何人记得别写。三条用例钉住它（模型层 / 库层 / 服务层）。

    ⚠️ **搜索命中只作参照**：`search_hit_count` 与 `own_publication_count` 是
    **两个不同的事实**，分别落在两列。前者永远带 `search_hits.reference_only=true`
    与 `same_video_confirmed=false` —— 因为搜索命中**不是**同款视频数（T34 的前提
    就是"命中 300 条也无法确认同款视频数"）。
    """

    __tablename__ = "content_evidence"
    __table_args__ = (
        # 同一份输入只留一行（重算得到同一行，不刷一堆副本）。
        UniqueConstraint("evidence_hash", name="uq_content_evidence_hash"),
        Index("ix_content_evidence_product", "product_id", "created_at"),
        CheckConstraint("own_publication_count >= 0",
                        name="ck_content_evidence_pub_count_non_negative"),
        CheckConstraint("search_hit_count IS NULL OR search_hit_count >= 0",
                        name="ck_content_evidence_hit_count_non_negative"),
        CheckConstraint("status IN ('" + "','".join(EVIDENCE_STATUSES) + "')",
                        name="ck_content_evidence_status"),
        # 「并列」是硬要求：少于两条就不叫并列，而是"替换"。
        CheckConstraint("parallel_field_count >= 2",
                        name="ck_content_evidence_parallel_count"),
        CheckConstraint("length(evidence_hash) = 64",
                        name="ck_content_evidence_hash_len"),
        # 与 selection_feedback 同一条方向：确认状态必须说得出谁、什么时候。
        CheckConstraint(
            "status <> 'CONFIRMED' OR (confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL)",
            name="ck_content_evidence_confirmed_present"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    schema_version: Mapped[str] = mapped_column(
        String(32), default=EVIDENCE_SCHEMA_VERSION)
    #: 内容侧商品 id（契约 §3 ``content_products.id``）。
    product_id: Mapped[str] = mapped_column(String(36))
    #: 规格；None 表示"商品级证据"（没有分规格自有的发布）。
    variant_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    #: **语义指纹**（不含 id/时间/状态）。唯一 ⇒ 重算不产生副本。
    evidence_hash: Mapped[str] = mapped_column(String(64))

    #: **自有发布观察条数**（T34 里的"2 条"）。只数归到本商品的发布。
    own_publication_count: Mapped[int] = mapped_column(Integer, default=0)
    publication_ids: Mapped[list] = mapped_column(JSON, default=list)
    #: 取数窗口 ``{start, end, scope, source_cutoff_at}``。
    window: Mapped[dict] = mapped_column(JSON, default=dict)
    #: **内容表现**（另列）：Σ 分子/Σ 分母 + 每条发布的可用性；缺就写 null，不写 0。
    performance: Mapped[dict] = mapped_column(JSON, default=dict)
    #: **可拍性建议**（另列）：``{verdict, reasons[], missing_shots[]}``。
    shootability: Mapped[dict] = mapped_column(JSON, default=dict)
    #: **搜索命中**（只作参照）：``{count, channel, captured_at,
    #: same_video_confirmed: false, reference_only: true, note}``。
    search_hits: Mapped[dict] = mapped_column(JSON, default=dict)
    search_hit_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: 并列声明（``PARALLEL_FIELDS`` 的内容），配 ``parallel_field_count`` 供库层校验。
    parallel_to: Mapped[list] = mapped_column(JSON, default=list)
    parallel_field_count: Mapped[int] = mapped_column(Integer, default=0)
    #: 证据引用 ``[{kind, id}]``：这条证据是**从哪来的**。
    basis: Mapped[list] = mapped_column(JSON, default=list)
    #: 建议修订（**只是建议**）：``{dim, new_score, basis[], status, proposed_by,
    #: proposed_at}``。真正改分要走 ``selection_feedback`` 的 ``FIX_DIMENSION``
    #: 动作 + 店主回执（见 ``services/selection_feedback.py``）。
    revision: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    status: Mapped[str] = mapped_column(String(16), default="DRAFT")
    confirmed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "schema_version": self.schema_version,
            "evidence_hash": self.evidence_hash,
            "product_id": self.product_id, "variant_id": self.variant_id,
            "own_publication_count": self.own_publication_count,
            "publication_ids": list(self.publication_ids or []),
            "window": dict(self.window or {}),
            "performance": dict(self.performance or {}),
            "shootability": dict(self.shootability or {}),
            "search_hits": dict(self.search_hits or {}),
            "parallel_to": list(self.parallel_to or []),
            "basis": list(self.basis or []),
            "revision": dict(self.revision) if self.revision else None,
            "status": self.status,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": _iso(self.confirmed_at),
            "created_by": self.created_by, "created_at": _iso(self.created_at),
        }



# ------------------------------------------------- 内容侧行动回执（T36 第三段）
#: 店主能做的「适当行动」。**封闭集合**，原文：
#:
#:     T36 第三段：「至少一个经店主确认的适当行动形成回执，并被下一轮研究/拍摄
#:     任务引用；**可以是补拍或继续观察**，不要求激活策略或改评分。」
#:
#: ⚠️ 这里**刻意没有** ``ACTIVATE_STRATEGY`` / ``RESCORE`` / ``ADJUST_SCORE``。
#: 「不要求激活策略或改评分」最可靠的实现方式是**表达不出来** —— 与
#: ``content_evidence`` 不带 ``video_count`` 是同一条思路：不是靠人记得别写，
#: 而是没有落点可写。策略激活走 P8.3 的 ``POST /strategies/{id}/activate``，
#: 评分修订走 ``content_evidence.revision`` + 店主回执，两条都各有归口。
ACTION_KINDS: tuple[str, ...] = ("RESHOOT", "KEEP_OBSERVING")
#: 每种行动"做完什么算做完"。回执本身**不带**完成状态列 —— 完成与否由
#: 「有没有被下一轮任务书引用」派生（见 ``ContentBriefReceiptRef``），
#: 存两处就会有两处真相。
ACTION_DONE_WHEN: dict[str, str] = {
    "RESHOOT": "补拍的镜头在下一轮任务书里出现，且能指回这条回执",
    "KEEP_OBSERVING": "下一轮任务书里写明「继续观察」并指回这条回执",
}
ACTION_SCHEMA_VERSION: str = "content-action/1"
#: ⚠️ **不许**当 ``decided_by`` 的名字。这些是"系统自己批自己"的常见占位，
#: 一旦允许，T36 的「经店主确认」就退化成一句注释。
#: DB 层同一条 CHECK（``ck_content_action_receipts_decided_by_human``）兜底，
#: 防止绕过服务层的写入 —— 但**判据只有一份**：服务层给可读错误，DB 只是护栏。
RESERVED_ACTORS: tuple[str, ...] = (
    "system", "auto", "bot", "scheduler", "api", "platform", "anonymous", "unknown")


class ContentActionReceipt(Base):
    """内容侧**行动回执**（T36 第三段；手册 §13 第 7 条）。

    手册 §13 第 7 条原文：

        「店主对反馈包作出确认；生成一份可追溯的回执，**并在下一轮研究/拍摄
        任务中引用**；不为闭环强行改分。」

    T36 第三段原文见 ``ACTION_KINDS``。

    这张表回答的是「**店主确认了什么行动**」，回答不了的三件事各有归口：

    | 问题 | 归口 |
    |---|---|
    | 选品侧改了什么分 | ``selection_feedback.receipt``（P8.3，T33） |
    | 策略哪个版本生效了 | ``strategy_activations``（P8.3） |
    | 这条行动有没有被执行 | **本表不答** —— 由「被下一轮任务书引用」派生 |

    ⚠️ **本表刻意没有** ``score_delta`` / ``strategy_version_id`` / ``applied``
    / ``status`` 任何一列。前两个是「不要求激活策略或改评分」的结构保证；
    后两个是"把派生状态存成事实"的典型错误 —— 引用表已经能算出它。

    ⚠️ **本表只追加**：一条回执登记后不原地改。要改主意就再登记一条新的，
    两条都留着，谁先谁后看 ``decided_at``。**改主意时新回执用 ``supersedes_id``
    指回被改的那条**（P9 收尾之三补上）—— 没有它，多轮之后"两条并存、谁生效"
    只能靠 ``decided_at`` 猜，越往后越难读。

    ⚠️ ``supersedes_id`` **不进** ``receipt_hash``：幂等键是"**这份决定**"，
    不是"这个决定与历史的关系"。同一份决定换个取代目标仍是同一份决定 ——
    让它进哈希，「重复提交返回原回执」会在这条路径上失效。
    """

    __tablename__ = "content_action_receipts"
    __table_args__ = (
        # 幂等：同一份决定重复提交返回原回执，不刷两行（与 selection_feedback 同法）。
        UniqueConstraint("receipt_hash", name="uq_content_action_receipts_hash"),
        Index("ix_content_action_receipts_product", "product_id", "decided_at"),
        CheckConstraint("action IN ('" + "','".join(ACTION_KINDS) + "')",
                        name="ck_content_action_receipts_action"),
        CheckConstraint("length(receipt_hash) = 64",
                        name="ck_content_action_receipts_hash_len"),
        # 「经店主确认」的结构保证：说得出是谁。空串与空白都不算。
        CheckConstraint("length(trim(decided_by)) > 0",
                        name="ck_content_action_receipts_decided_by_present"),
        CheckConstraint(
            "lower(trim(decided_by)) NOT IN ('" + "','".join(RESERVED_ACTORS) + "')",
            name="ck_content_action_receipts_decided_by_human"),
        # ⚠️ 用**整数列**表达"依据非空"，不用 ``CHECK (basis <> '[]')``：
        #    PostgreSQL 的 ``json`` 类型没有 ``=``/``<>`` 运算符，那个 CHECK 在
        #    生产库上根本建不出来（P8.2 已踩，见 ``parallel_field_count``）。
        CheckConstraint("basis_count >= 1",
                        name="ck_content_action_receipts_basis_present"),
        # 「取代谁」不能指向自己 —— 自指会让"最新一条"这个判断永远算错。
        CheckConstraint("supersedes_id IS NULL OR supersedes_id <> id",
                        name="ck_content_action_receipts_no_self_supersede"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    schema_version: Mapped[str] = mapped_column(
        String(32), default=ACTION_SCHEMA_VERSION)
    #: 内容侧商品 id（``content_products.id``）。
    #: ⚠️ 不单独 ``index=True``：``__table_args__`` 里的复合索引
    #: ``(product_id, decided_at)`` 已经覆盖前缀查询，再加一条是冗余。
    product_id: Mapped[str] = mapped_column(String(36))
    #: ``RESHOOT`` / ``KEEP_OBSERVING``。
    action: Mapped[str] = mapped_column(String(24))
    #: **店主本人**。不是角色名、不是系统账号（见 ``RESERVED_ACTORS``）。
    decided_by: Mapped[str] = mapped_column(String(64))
    decided_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    #: 店主的原话/理由。可为空 —— 但空着时"凭什么这么定"就只能靠 ``basis``。
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 这条决定的依据：``analysis_ids`` / ``metric_snapshot_ids`` /
    #: ``publication_ids`` / ``feedback_ids`` 的引用列表。**至少一项**。
    basis: Mapped[list] = mapped_column(JSON, default=list)
    #: ``basis`` 的项数（见上面的 CHECK 理由）。
    basis_count: Mapped[int] = mapped_column(Integer, default=0)
    #: 这条回执是**在哪一轮内容之后**做出的（可空：首次行动可能没有前序任务书）。
    #: 只用于「必须是下一轮」的判定，不建外键 —— 与 ``content_briefs`` 上
    #: 那几个 id 类字段同理：任务书是输入快照，不该因为它的删除而级联。
    from_brief_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    #: **改主意**时指向被取代的那条回执。``NULL`` = 这是该商品在该议题上的首条。
    #: ``ondelete="SET NULL"``：被取代的行若被清理，取代关系断掉但本行仍成立
    #: （回执是审计，不该因为一条旧记录被删就跟着消失）。
    supersedes_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("content_action_receipts.id", ondelete="SET NULL"),
        nullable=True)
    receipt_hash: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "schema_version": self.schema_version,
            "product_id": self.product_id, "action": self.action,
            "decided_by": self.decided_by, "decided_at": _iso(self.decided_at),
            "reason": self.reason, "basis": list(self.basis or []),
            "basis_count": self.basis_count,
            "from_brief_id": self.from_brief_id,
            "supersedes_id": self.supersedes_id,
            "receipt_hash": self.receipt_hash,
            "created_by": self.created_by, "created_at": _iso(self.created_at),
            "done_when": ACTION_DONE_WHEN.get(self.action),
        }


class ContentBriefReceiptRef(Base):
    """**下一轮任务书引用某条回执**（T36 第三段「被下一轮研究/拍摄任务引用」）。

    ⚠️ **为什么不写进 ``content_briefs.body``**（与 ``content_brief_shot_states``
    完全同一条理由，那边踩过）：``body`` 是不可变正文，它的指纹 ``body_hash``
    参与幂等判定（同输入 ⇒ 同 hash ⇒ 复用任务书）。引用关系是**可追加的运维
    事实**，塞进 body 会让「补录一条引用」变成「生成了一份新任务书」，
    于是 body_hash 变了、幂等失效、旧计划全部待复核 —— 一个补录动作炸掉一条链。

    ⚠️ **两个外键都建**（与 ``content_briefs`` 上那些 id 字段不同）：
    引用关系是任务书的**从属**状态，任务书删了它没有意义；
    而 ``content_briefs`` 上的 id 是"输入快照"，不该级联删。
    """

    __tablename__ = "content_brief_receipt_refs"
    __table_args__ = (
        # 同一轮引用同一条回执只留一行（重复挂返回原行，不刷副本）。
        UniqueConstraint("brief_id", "receipt_id", name="uq_brief_receipt_refs_pair"),
        Index("ix_brief_receipt_refs_receipt", "receipt_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: ⚠️ 不单独 ``index=True``：``(brief_id, receipt_id)`` 的唯一约束已经
    #: 覆盖 ``brief_id`` 前缀；反方向的 ``receipt_id`` 才需要单独索引。
    brief_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("content_briefs.id", ondelete="CASCADE"))
    receipt_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("content_action_receipts.id", ondelete="CASCADE"))
    #: 这一轮**怎么用**了这条回执（例：第 3 镜补拍，依据：上轮 24h 完播偏低）。
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "brief_id": self.brief_id,
            "receipt_id": self.receipt_id, "note": self.note,
            "created_by": self.created_by, "created_at": _iso(self.created_at),
        }
