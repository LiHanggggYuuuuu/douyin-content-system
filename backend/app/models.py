"""PRD 6.2 核心数据模型。五服务模块共用一套 ORM。"""
import json
from datetime import datetime

from sqlalchemy import (
    Boolean, DateTime, Float, ForeignKey, Integer, JSON, String, Text, func,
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
    publish_platform: Mapped[str | None] = mapped_column(String(64), nullable=True)
    publish_link: Mapped[str | None] = mapped_column(String(512), nullable=True)
    publish_title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    publish_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    degrade_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    segments: Mapped[list | None] = mapped_column(JSON, nullable=True)  # 成片段落 [{segment,asset_id,file,duration}]
    subtitles: Mapped[list | None] = mapped_column(JSON, nullable=True)  # 转写字幕 [{start,end,text}]（全局时间轴）
    copywriting: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # 发布文案 {title,topics,first_comment}
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


class Metrics(Base):
    __tablename__ = "metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    video_out_id: Mapped[int] = mapped_column(ForeignKey("video_outs.id"), index=True)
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
