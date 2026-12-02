"""成片质量门控（主 PRD §10 C-03 / 契约 §3 ``render_versions``、§7、§11、§12）。

把一个**已经渲染出来的文件**变成一条可审阅、可追责的质量结论。分三层，三层的
结论**各自独立记录**，不允许互相顶替：

1. ``TechnicalReport`` —— **机械必检**（不需要人，只看文件本身）：
   可完整解码、存在目标音视频流、尺寸/帧率/编码/像素格式/流式头（faststart）、
   实际时长与计划差 ≤ ``max(100ms, 2 帧)``、字幕不越界、无必需段丢失。
2. ``BusinessReport`` —— **业务必检**（**复用**既有判据，不另写一份口径）：
   商品身份无冲突（``asset_index.check_assets_for_production``）、
   所有事实版本仍有效（``product_catalog.latest_fact_version``）。
3. ``ReviewReport`` —— **人工复核**（主 PRD §10 C-03 八项 + 验收矩阵 T25 补充四项勾选
   + 决定 + 原因 + 复核人 + **退回指向**）。

三条不许违反的纪律
------------------

**一、判据是三态，不是二态。** 判不了的项记 ``NOT_EVALUATED`` 并写明原因。
典型场景：没有编辑计划就没有"计划时长"；没有渲染实际的段落清单就无从判"必需段
有没有丢"。这时**不许**替它挑一个"通过"。所以 ``QualityVerdict.publishable``
把"没判过"与"判过了没问题"分开 —— 否则"没有计划"会被读成"计划没问题"。

**二、机械通过 ≠ 内容可用。** 主 PRD §10 C-03 原文：「机械通过独立于人工内容
审核」。``TechnicalReport.ok`` 与 ``ReviewReport.decision`` 各自成立，才谈得上
发布就绪；任何一项没做，就不许标"可发布"（"不自动标记可发布"）。

**三、判据必须独立取源。** 不允许拿计划自己证明计划：
``RenderSpec.output_sections`` 缺省是 ``None``（⇒ 该判据 ``NOT_EVALUATED``），
而不是"默认等于计划里的段落" —— 那种默认会让"计划说有几段"变成"渲染出来
就有几段"，判据就永远成立了。

职责边界：身份/权利/就绪的口径在 ``asset_index``，事实版本的口径在
``product_catalog``/``content_brief``，字幕安全区来自主 PRD §10 C-02 的内部预设。
本模块只**调用**它们，绝不复制一份 if。
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from .. import config

# ------------------------------------------------------------------ 判据取值
OK = "OK"
FAILED = "FAILED"
NOT_EVALUATED = "NOT_EVALUATED"

#: 主 PRD §10 C-03「异常导致 QUALITY_FAILED」
QUALITY_FAILED = "QUALITY_FAILED"
#: 契约 §12 的两条业务原因 —— 不是所有失败都该塌成一个 QUALITY_FAILED
ASSET_IDENTITY_UNKNOWN = "ASSET_IDENTITY_UNKNOWN"
STALE_INPUT = "STALE_INPUT"
#: 契约 §12「缺必拍镜头」/ 主 PRD §10 C-03「无必需段丢失」
MISSING_REQUIRED_SHOT = "MISSING_REQUIRED_SHOT"

# ------------------------------------------------------------------ 机械必检项
CHECK_DECODE = "decode_ok"
CHECK_VIDEO_STREAM = "video_stream_present"
CHECK_AUDIO_STREAM = "audio_stream_present"
CHECK_RESOLUTION = "resolution_matches"
CHECK_FPS = "fps_matches"
CHECK_CODEC = "codec_matches"
CHECK_PIXEL_FORMAT = "pixel_format_matches"
CHECK_FASTSTART = "faststart"
CHECK_DURATION = "duration_matches_plan"
CHECK_SUBTITLE_BOUNDS = "subtitles_within_safe_area"
CHECK_REQUIRED_SECTIONS = "required_sections_present"

TECHNICAL_CHECKS: tuple[str, ...] = (
    CHECK_DECODE,
    CHECK_VIDEO_STREAM,
    CHECK_AUDIO_STREAM,
    CHECK_RESOLUTION,
    CHECK_FPS,
    CHECK_CODEC,
    CHECK_PIXEL_FORMAT,
    CHECK_FASTSTART,
    CHECK_DURATION,
    CHECK_SUBTITLE_BOUNDS,
    CHECK_REQUIRED_SECTIONS,
)

CHECK_LABELS = {
    CHECK_DECODE: "文件无法完整解码",
    CHECK_VIDEO_STREAM: "没有目标视频流",
    CHECK_AUDIO_STREAM: "缺少计划的音轨",
    CHECK_RESOLUTION: "分辨率与计划不一致",
    CHECK_FPS: "帧率与计划不一致",
    CHECK_CODEC: "视频编码与计划不一致",
    CHECK_PIXEL_FORMAT: "像素格式与计划不一致",
    CHECK_FASTSTART: "流式头不在文件前部（moov 在 mdat 之后）",
    CHECK_DURATION: "实际时长与计划超出容差",
    CHECK_SUBTITLE_BOUNDS: "字幕越出安全区",
    CHECK_REQUIRED_SECTIONS: "渲染后缺少必需段",
}

# ------------------------------------------------------------------ 业务必检项
CHECK_ASSET_IDENTITY = "asset_identity_no_conflict"
CHECK_FACT_VERSIONS = "fact_versions_current"

BUSINESS_CHECKS: tuple[str, ...] = (CHECK_ASSET_IDENTITY, CHECK_FACT_VERSIONS)

BUSINESS_LABELS = {
    CHECK_ASSET_IDENTITY: "素材身份/用途不满足生产条件",
    CHECK_FACT_VERSIONS: "引用的商品事实版本已失效",
}

# ------------------------------------------------------------------ 人工复核项
#: 主 PRD §10 C-03「人工复核」逐条。**八项全部是必检项** ——
#: 原文：「关键项任何一项失败都退回具体镜头/事实；不能平均打分掩盖串货或虚假承诺」。
# ---- 来源：主 PRD §10 C-03「人工复核」（逐字核对，勿改措辞）----
REVIEW_PRODUCT_MATCH = "product_matches_spec"
REVIEW_SPEECH_NATURAL = "speech_natural_and_clear"
REVIEW_SENTENCE_COMPLETE = "sentences_complete"
REVIEW_SUBTITLE_CORRECT = "subtitles_correct"
REVIEW_DISPLAY_VISIBLE = "display_visible"
REVIEW_MUSIC_UNDER_VOICE = "music_not_covering_voice"
REVIEW_COLOR_TRUE = "color_true"
REVIEW_HOOK_CONSISTENT = "hook_consistent_with_body"

# ---- 来源：04-验收用例与追踪矩阵.md §6 T25「人工内容审核」预期 ----
#: T25 预期原文：「检查**开头可理解**、**主要卖点单一**、**展示足以支撑口播**、佩戴与
#: 细节可辨、**无明显色偏**、**字幕不挡商品**、**声音可听清**。」
#:
#: 逐项与上面 C-03 八项比对，**只有下面四项不等价**，故补；其余三项**已有更严格或
#: 同义的承载项**，不另立（避免同一件事两个勾，勾了 A 没勾 B 反而说不清）：
#:   * 「佩戴与细节可辨」⇔ ``REVIEW_DISPLAY_VISIBLE``（可辨=看得清）
#:   * 「无明显色偏」  ⇔ ``REVIEW_COLOR_TRUE``（色偏真值）
#:   * 「声音可听清」  ⇔ ``REVIEW_SPEECH_NATURAL`` + ``REVIEW_MUSIC_UNDER_VOICE``
#:
#: ⚠️ **为什么「开头可理解」不能由 ``REVIEW_HOOK_CONSISTENT`` 顶替**：C-03 管的是
#: 开头与后文**承诺一致**（说了卖点 A 后面必须还是 A），T25 管的是开头**本身能不能
#: 看懂**（3 秒内观众是否知道在讲什么）。一段"承诺一致"的开头照样可以让人看不懂。
REVIEW_HOOK_UNDERSTANDABLE = "hook_understandable"
#: 「主要卖点单一」—— C-03 八项里没有任何一项管"卖点数量"。多卖点并列会把
#: 视频变成参数播报，是 T25 明列的退回理由，必须单独可勾。
REVIEW_SINGLE_SELLING_POINT = "single_selling_point"
#: 「展示足以支撑口播」—— 与 ``REVIEW_DISPLAY_VISIBLE``（画得清不清楚）不同：
#: 这条问的是**画面证据够不够支撑口播里的主张**（口播说"防水 50 米"，画面得有水下镜头）。
REVIEW_EVIDENCE_SUPPORTS_VOICE = "evidence_supports_voiceover"
#: 「字幕不挡商品」—— ``REVIEW_SUBTITLE_CORRECT`` 只管**字幕文字对不对**，
#: 管不了**字幕盖住了商品主体**。二者失败形态不同（错别字 vs 遮挡），必须分开。
REVIEW_SUBTITLE_CLEAR_OF_PRODUCT = "subtitle_clear_of_product"

#: 复核清单 = C-03 八项（前八，顺序与原文一致） + T25 补充四项（后四）。
#: ⚠️ **新增项一律追加在末尾** —— 既有用例用 ``REVIEW_ITEMS[:3]`` 指代 C-03 前三项，
#: 插在中间会静默改变它们的语义。
REVIEW_ITEMS: tuple[str, ...] = (
    REVIEW_PRODUCT_MATCH,
    REVIEW_SPEECH_NATURAL,
    REVIEW_SENTENCE_COMPLETE,
    REVIEW_SUBTITLE_CORRECT,
    REVIEW_DISPLAY_VISIBLE,
    REVIEW_MUSIC_UNDER_VOICE,
    REVIEW_COLOR_TRUE,
    REVIEW_HOOK_CONSISTENT,
    REVIEW_HOOK_UNDERSTANDABLE,
    REVIEW_SINGLE_SELLING_POINT,
    REVIEW_EVIDENCE_SUPPORTS_VOICE,
    REVIEW_SUBTITLE_CLEAR_OF_PRODUCT,
)

REVIEW_LABELS = {
    REVIEW_PRODUCT_MATCH: "商品/规格正确",
    REVIEW_SPEECH_NATURAL: "口播自然可懂",
    REVIEW_SENTENCE_COMPLETE: "句子完整",
    REVIEW_SUBTITLE_CORRECT: "字幕正确",
    REVIEW_DISPLAY_VISIBLE: "展示看得清",
    REVIEW_MUSIC_UNDER_VOICE: "音乐不盖人声",
    REVIEW_COLOR_TRUE: "颜色真实",
    REVIEW_HOOK_CONSISTENT: "开头与后文承诺一致",
    REVIEW_HOOK_UNDERSTANDABLE: "开头能看懂",
    REVIEW_SINGLE_SELLING_POINT: "主要卖点单一",
    REVIEW_EVIDENCE_SUPPORTS_VOICE: "展示足以支撑口播",
    REVIEW_SUBTITLE_CLEAR_OF_PRODUCT: "字幕不遮挡商品",
}

#: 每项的中文来源标注（供界面/报告说明"这条是从哪条规格来的"）。
REVIEW_SOURCES = {
    **{k: "主PRD §10 C-03" for k in (
        REVIEW_PRODUCT_MATCH, REVIEW_SPEECH_NATURAL, REVIEW_SENTENCE_COMPLETE,
        REVIEW_SUBTITLE_CORRECT, REVIEW_DISPLAY_VISIBLE, REVIEW_MUSIC_UNDER_VOICE,
        REVIEW_COLOR_TRUE, REVIEW_HOOK_CONSISTENT)},
    **{k: "验收矩阵 T25 预期" for k in (
        REVIEW_HOOK_UNDERSTANDABLE, REVIEW_SINGLE_SELLING_POINT,
        REVIEW_EVIDENCE_SUPPORTS_VOICE, REVIEW_SUBTITLE_CLEAR_OF_PRODUCT)},
}

DECISION_APPROVED = "APPROVED"
DECISION_NEEDS_FIX = "NEEDS_FIX"
DECISION_REJECTED = "REJECTED"
REVIEW_DECISIONS: tuple[str, ...] = (DECISION_APPROVED, DECISION_NEEDS_FIX, DECISION_REJECTED)

# ------------------------------------------------------------------ 契约默认参数
#: 契约 §10 C-02 / T24 的成片默认参数。**不是本模块自造**：原文
#: 「最终默认1080×1920、30fps、H.264、yuv420p、AAC、faststart」。
DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30.0
DEFAULT_CODEC = "h264"
DEFAULT_PIXEL_FORMAT = "yuv420p"

#: 主 PRD §10 C-02：「9:16首版建议区域x=8%–85%、y=55%–78%，**这是内部预设**，
#: 不是平台保证。用户可用实际发布预览调整安全区。」—— 归一化 (x0, y0, x1, y1)。
#:
#: ⚠️ **单一来源**：取值来自 ``config.SUBTITLE_SAFE_AREA``（可被
#: ``DCC_SUBTITLE_SAFE_AREA`` 覆盖）。渲染端（``render_plan``）与判据端
#: （本模块）**必须读同一个值** —— 否则"按 A 排版、按 B 判越界"会让这条判据
#: 在两边各自成立却对不上。这里只是把那个值**再导出**一次，不改写。
DEFAULT_SAFE_AREA: tuple[float, float, float, float] = tuple(config.SUBTITLE_SAFE_AREA)  # type: ignore[assignment]

_PROBE_TIMEOUT_S = 60
_DECODE_TIMEOUT_S = 600


# ------------------------------------------------------------------ 判据结果
@dataclass(frozen=True)
class CheckItem:
    """单项判据。``status`` 三态；``measured``/``expected`` 留证据。"""

    status: str
    detail: str = ""
    measured: Any = None
    expected: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "detail": self.detail,
                "measured": self.measured, "expected": self.expected}


@dataclass(frozen=True)
class _ReportBase:
    items: dict[str, CheckItem] = field(default_factory=dict)

    @property
    def failed(self) -> tuple[str, ...]:
        return tuple(k for k in self.items if self.items[k].status == FAILED)

    @property
    def not_evaluated(self) -> tuple[str, ...]:
        return tuple(k for k in self.items if self.items[k].status == NOT_EVALUATED)

    @property
    def ok(self) -> bool:
        """**没有任何 FAILED**。注意：``ok`` 为真**不代表**判全了。"""
        return not self.failed

    @property
    def fully_evaluated(self) -> bool:
        return not self.not_evaluated

    def as_dict(self) -> dict[str, Any]:
        return {
            "items": {k: v.as_dict() for k, v in self.items.items()},
            "failed": list(self.failed),
            "not_evaluated": list(self.not_evaluated),
            "ok": self.ok,
            "fully_evaluated": self.fully_evaluated,
        }


@dataclass(frozen=True)
class TechnicalReport(_ReportBase):
    """机械必检（契约 §3 ``render_versions.technical_report`` 的承载物）。"""

    media: dict[str, Any] = field(default_factory=dict)
    file_hash: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {**super().as_dict(), "media": self.media, "file_hash": self.file_hash}


@dataclass(frozen=True)
class BusinessReport(_ReportBase):
    """业务必检（身份/权利/就绪 + 事实版本）。"""

    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {**super().as_dict(), "detail": self.detail}


@dataclass(frozen=True)
class ReviewRejection:
    """一条"退回具体镜头/事实"的**结构化**指向。

    主 PRD §10 C-03 与 T25 预期都写着「关键项任何一项失败都**退回具体镜头/事实**」。
    自由的 ``reason`` 文本说不清"退的是哪一段"，所以把指向结构化 —— 一条失败项
    至少对应一条指向，且指向必须落在 **镜头 / 素材 / 事实版本** 三者之一上。

    ⚠️ 这里**只校验形状**（有没有指、指到哪类对象）。"这个 shot 是否真的属于这份
    计划"要连库才能判，那一步在 API 层（``api/renders.py``）做 —— 本模块不做 I/O。
    """

    #: 指向哪一个复核项（取值必须是 ``REVIEW_ITEMS`` 之一）。
    item: str
    #: ``asset_shots.id``。
    shot_id: str | None = None
    #: ``assets.id``。
    asset_id: int | None = None
    #: ``fact_versions.id``。
    fact_version_id: str | None = None
    #: 人对这条指向的说明（"第 3 段手腕被袖口挡住"）。
    note: str = ""

    @property
    def targets(self) -> tuple[str, ...]:
        """"具体镜头/事实"的落点 —— 至少一个，否则这条指向是空的。"""
        out: list[str] = []
        if self.shot_id not in (None, ""):
            out.append(f"shot:{self.shot_id}")
        if self.asset_id not in (None, ""):
            out.append(f"asset:{self.asset_id}")
        if self.fact_version_id not in (None, ""):
            out.append(f"fact:{self.fact_version_id}")
        return tuple(out)

    def as_dict(self) -> dict[str, Any]:
        return {"item": self.item, "shot_id": self.shot_id, "asset_id": self.asset_id,
                "fact_version_id": self.fact_version_id, "note": self.note,
                "label": REVIEW_LABELS.get(self.item, self.item),
                "targets": list(self.targets)}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ReviewRejection":
        """从库里克回来的那一条重建（只读**决定类**字段，不读 ``label``/``targets``）。"""
        return cls(
            item=payload.get("item", "") or "",
            shot_id=payload.get("shot_id"),
            asset_id=payload.get("asset_id"),
            fact_version_id=payload.get("fact_version_id"),
            note=payload.get("note", "") or "",
        )


@dataclass(frozen=True)
class ReviewReport:
    """人工复核（契约 §3 ``render_versions.review_report`` / §11 ``/renders/{id}/review``）。"""

    decision: str
    checks: dict[str, bool]
    reason: str
    reviewer: str
    unreviewed: tuple[str, ...] = ()
    rejections: tuple[ReviewRejection, ...] = ()
    file_hash: str | None = None

    @property
    def approved(self) -> bool:
        return self.decision == DECISION_APPROVED

    @property
    def failed_items(self) -> tuple[str, ...]:
        """判为 ``False`` 的复核项（按清单顺序）。"""
        return tuple(k for k in REVIEW_ITEMS if self.checks.get(k) is False)

    @property
    def rejected_items(self) -> tuple[str, ...]:
        """被**指向**退回的复核项（去重、按清单顺序）。"""
        pointed = {r.item for r in self.rejections}
        return tuple(k for k in REVIEW_ITEMS if k in pointed)

    def as_dict(self) -> dict[str, Any]:
        return {"decision": self.decision, "checks": dict(self.checks),
                "reason": self.reason, "reviewer": self.reviewer,
                "file_hash": self.file_hash,
                "unreviewed": list(self.unreviewed),
                "approved": self.approved,
                "failed_items": list(self.failed_items),
                "rejections": [r.as_dict() for r in self.rejections],
                "labels": {k: REVIEW_LABELS.get(k, k) for k in self.checks},
                "sources": {k: REVIEW_SOURCES.get(k, "") for k in self.checks}}

    @classmethod
    def from_stored(cls, payload: dict[str, Any] | None) -> "ReviewReport | None":
        """从库里存回来的 ``video_outs.review_report`` 重建；``None`` / 空 ⇒ ``None``。

        ⚠️ 只读**决定类**字段（``decision`` / ``checks`` / ``reason`` / ``reviewer`` /
        ``rejections`` / ``file_hash``）。``as_dict`` 里那几个（``approved`` / ``failed_items`` /
        ``labels`` / ``sources`` / 每条 ``rejection`` 的 ``label``、``targets``）
        是**算出来的**，重建时不读 —— 读了就等于拿旧结论顶替本次判定，
        正是 ``publishable_from_stored`` 注释里说的"复核白做"。
        """
        if not payload:
            return None
        return cls(
            decision=payload.get("decision", "") or "",
            checks=dict(payload.get("checks") or {}),
            reason=payload.get("reason", "") or "",
            reviewer=payload.get("reviewer", "") or "",
            unreviewed=tuple(payload.get("unreviewed") or ()),
            rejections=tuple(ReviewRejection.from_dict(r)
                             for r in (payload.get("rejections") or ())),
            file_hash=payload.get("file_hash"),
        )


@dataclass(frozen=True)
class QualityVerdict:
    """三层结论的汇总。**不做加权平均** —— 任何一层没通过就不是通过。"""

    code: str | None
    technical: TechnicalReport
    business: BusinessReport | None = None
    review: ReviewReport | None = None
    blocking_reasons: tuple[str, ...] = ()

    @property
    def status(self) -> str:
        return QUALITY_FAILED if self.code else "PASS"

    @property
    def ok(self) -> bool:
        """机械 + 业务都**没有 FAILED**（人工还没做也算 ok）。"""
        if not self.technical.ok:
            return False
        return self.business is None or self.business.ok

    @property
    def publishable(self) -> bool:
        """能否标"可发布"。

        四个条件**全**要满足：
        1. 机械必检没有 FAILED；
        2. 机械必检**全判过**（没有 ``NOT_EVALUATED``）—— "没判过"不算"没问题"；
        3. 业务必检不为 FAILED，且同样全判过；
        4. 人工复核已做，决定为 ``APPROVED``，且绑定同一文件 hash。
        """
        if self.code is not None:
            return False
        if not (self.technical.ok and self.technical.fully_evaluated):
            return False
        business = self.business
        if business is not None and not (business.ok and business.fully_evaluated):
            return False
        if business is None:
            return False
        review = self.review
        if review is None or not review.approved:
            return False
        return bool(review.file_hash) and review.file_hash == self.technical.file_hash

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "code": self.code,
            "ok": self.ok,
            "publishable": self.publishable,
            "blocking_reasons": list(self.blocking_reasons),
            "technical": self.technical.as_dict(),
            "business": None if self.business is None else self.business.as_dict(),
            "review": None if self.review is None else self.review.as_dict(),
        }


class QualityGateError(ValueError):
    """入参本身不合法（不是"文件质检没通过"）。"""


# ------------------------------------------------------------------ 渲染规格
@dataclass(frozen=True)
class RenderSpec:
    """判据的期望值。

    ⚠️ ``plan_present=False`` 时，所有**依赖编辑计划**的判据一律
    ``NOT_EVALUATED`` —— 没有计划就判不了，不假装判过。
    """

    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    fps: float = DEFAULT_FPS
    codec: str = DEFAULT_CODEC
    pixel_format: str = DEFAULT_PIXEL_FORMAT
    require_audio: bool = True

    plan_present: bool = False
    duration_ms: int | None = None
    #: 计划字幕的几何（归一化 x0,y0,x1,y1）。``None`` ⇒ 无从判越界。
    subtitle_boxes: tuple[tuple[float, float, float, float], ...] | None = None
    #: 渲染**实际**包含的段落 id。``None`` ⇒ 不可判定（不许用计划自证）。
    output_sections: tuple[str, ...] | None = None
    required_sections: tuple[str, ...] = ()
    asset_ids: tuple[int, ...] = ()
    fact_version_ids: tuple[str, ...] = ()
    safe_area: tuple[float, float, float, float] = DEFAULT_SAFE_AREA

    def as_dict(self) -> dict[str, Any]:
        return {
            "width": self.width, "height": self.height, "fps": self.fps,
            "codec": self.codec, "pixel_format": self.pixel_format,
            "require_audio": self.require_audio, "plan_present": self.plan_present,
            "duration_ms": self.duration_ms,
            "subtitle_boxes": None if self.subtitle_boxes is None else [list(b) for b in self.subtitle_boxes],
            "output_sections": None if self.output_sections is None else list(self.output_sections),
            "required_sections": list(self.required_sections),
            "safe_area": list(self.safe_area),
        }

    def duration_tolerance_ms(self) -> float:
        """契约/主 PRD：「实际时长与计划差 ≤ max(100ms, 2帧)」。"""
        return max(100.0, 2 * 1000.0 / self.fps if self.fps else 100.0)


def plan_duration_ms(plan: dict) -> int | None:
    """从编辑计划推"计划总时长"。

    取**时间轴末端**（``timeline_in_ms + 片段时长``的最大值），而不是各段简单相加：
    契约 §7 原文「时间线按确定后的真实片段时长累加，**转场重叠必须扣除**」——
    末端值天然扣掉了重叠，相加则会把重叠算两次。

    没有任何可用片段信息时返回 ``None``（未知记 null，不记 0）。
    """
    segments = (plan or {}).get("segments") or []
    ends: list[int] = []
    total = 0
    all_positioned = True
    for seg in segments:
        try:
            dur = int(seg.get("source_out_ms")) - int(seg.get("source_in_ms"))
        except (TypeError, ValueError):
            continue
        if dur <= 0:
            continue
        total += dur
        tin = seg.get("timeline_in_ms")
        if tin is None:
            all_positioned = False
        else:
            ends.append(int(tin) + dur)
    # 只有**每一段**都给了时间轴位置时，末端值才等于真实时间线长度；
    # 缺位置就退回"各段相加"（这时它是最不坏的估计，且重叠无从扣起）。
    if ends and all_positioned:
        return max(ends)
    return total or None


def spec_from_plan(plan: dict, *, output_sections: Iterable[str] | None = None,
                   safe_area: tuple[float, float, float, float] = DEFAULT_SAFE_AREA) -> RenderSpec:
    """按契约 §7 的 EditPlan 形状构造判据期望值。

    ⚠️ ``output_sections`` **必须由调用方提供**（渲染实际包含的段落）；
    这里**不给**"缺省等于计划段落"的默认 —— 那是拿计划自证计划。
    """
    plan = plan or {}
    render = plan.get("render") or {}
    segments = plan.get("segments") or []
    required = tuple(
        str(s.get("section_id")) for s in segments
        if s.get("required") and s.get("section_id") not in (None, "")
    )
    return RenderSpec(
        width=int(render.get("width") or DEFAULT_WIDTH),
        height=int(render.get("height") or DEFAULT_HEIGHT),
        fps=float(render.get("fps") or DEFAULT_FPS),
        codec=str(render.get("codec") or DEFAULT_CODEC),
        pixel_format=str(render.get("pixel_format") or DEFAULT_PIXEL_FORMAT),
        require_audio=True,
        plan_present=True,
        duration_ms=plan_duration_ms(plan),
        subtitle_boxes=_subtitle_boxes(plan),
        output_sections=None if output_sections is None else tuple(str(s) for s in output_sections),
        required_sections=required,
        asset_ids=tuple(
            int(s["asset_id"]) for s in segments
            if isinstance(s.get("asset_id"), (int, str)) and str(s["asset_id"]).isdigit()
        ),
        fact_version_ids=tuple(
            str(f) for f in (plan.get("fact_version_ids") or []) if f not in (None, "")
        ),
        safe_area=safe_area,
    )


def _subtitle_boxes(plan: dict) -> tuple[tuple[float, float, float, float], ...] | None:
    """计划字幕是否带**几何**。不带几何就无从判越界 ⇒ ``None``。

    契约 §7 的 ``"subtitles":[]`` 只给了字段名，没有给每条的几何结构；
    所以这里只在"每一条都带 x0/y0/x1/y1 且落在 0–1"时才认账，
    否则如实报"判不了"，不猜一个默认框出来。
    """
    subs = (plan or {}).get("subtitles")
    if subs is None:
        return None
    if not isinstance(subs, list) or not subs:
        return ()
    boxes: list[tuple[float, float, float, float]] = []
    for s in subs:
        if not isinstance(s, dict):
            return None
        try:
            box = (float(s["x0"]), float(s["y0"]), float(s["x1"]), float(s["y1"]))
        except (KeyError, TypeError, ValueError):
            return None
        if any(not (0.0 <= v <= 1.0) for v in box):
            return None
        boxes.append(box)
    return tuple(boxes)


# ------------------------------------------------------------------ 媒体探测
def probe_media(path: str | Path, *, timeout: int = _PROBE_TIMEOUT_S) -> dict[str, Any]:
    """**容错**的 ffprobe。

    与 ``probe.probe_metadata`` 的差别（所以没有复用）：那个在"没有视频流"时
    抛 ``RuntimeError`` —— 而"没有视频流"恰恰是本门控**要报出来的一条判据**，
    抛异常就只能变成一条笼统的失败，看不出"音频还在、视频没了"。
    另外这里还要 ``codec_name``/``pix_fmt``/流式头位置，那个函数都不返回。
    探测失败**不抛**，返回 ``{"ok": False, "error": ...}``，由判据去表达。
    """
    path = str(path)
    result: dict[str, Any] = {
        "ok": False, "error": None, "has_video": False, "has_audio": False,
        "width": None, "height": None, "fps": None, "duration_ms": None,
        "video_codec": None, "pixel_format": None, "audio_codec": None,
        "file_size": None, "faststart": None,
    }
    if not Path(path).is_file():
        result["error"] = "文件不存在或不是普通文件"
        return result
    try:
        result["faststart"] = _faststart(path)
        result["file_size"] = Path(path).stat().st_size
    except OSError as exc:  # 读不动文件：如实记，继续尝试 ffprobe
        result["error"] = f"读取文件失败：{exc}"

    cmd = [config.FFPROBE_BIN, "-v", "quiet", "-print_format", "json",
           "-show_format", "-show_streams", path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="ignore", timeout=timeout)
    except subprocess.TimeoutExpired:
        result["error"] = "ffprobe 超时"
        return result
    except OSError as exc:
        result["error"] = f"ffprobe 无法启动：{exc}"
        return result
    if proc.returncode != 0:
        result["error"] = (proc.stderr or "").strip()[:300] or "ffprobe 返回非零"
        return result
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        result["error"] = "ffprobe 输出不是合法 JSON"
        return result

    streams = data.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = data.get("format") or {}

    result["ok"] = True
    result["has_video"] = vstream is not None
    result["has_audio"] = astream is not None
    result["audio_codec"] = (astream or {}).get("codec_name")
    if vstream:
        result["width"] = _int_or_none(vstream.get("width"))
        result["height"] = _int_or_none(vstream.get("height"))
        result["fps"] = _parse_fps(vstream.get("r_frame_rate")) or _parse_fps(vstream.get("avg_frame_rate"))
        result["video_codec"] = vstream.get("codec_name")
        result["pixel_format"] = vstream.get("pix_fmt")
    dur_s = _float_or_none(fmt.get("duration"))
    if dur_s is None and vstream:
        dur_s = _float_or_none(vstream.get("duration"))
    result["duration_ms"] = None if dur_s is None else int(round(dur_s * 1000))
    return result


def faststart_ready(path: str | Path) -> bool | None:
    """公开的流式头判定（``-movflags +faststart`` 的效果：``moov`` 在 ``mdat`` 前）。

    判定不出来返回 ``None`` —— 调用方**不许**把 ``None`` 当 ``False``
    （"不知道"与"不是"是两回事）。
    """
    return _faststart(str(path))


def decode_ok(path: str | Path, *, timeout: int = _DECODE_TIMEOUT_S) -> tuple[bool, str]:
    """**完整解码**一遍（``-xerror`` 让解码错误真的变成非零退出）。

    只跑一次 ``-f null -`` 不落盘。返回 ``(ok, 错误摘要)``。
    """
    cmd = [config.FFMPEG_BIN, "-v", "error", "-xerror", "-i", str(path),
           "-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="ignore", timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"解码超时（>{timeout}s）"
    except OSError as exc:
        return False, f"ffmpeg 无法启动：{exc}"
    if proc.returncode == 0:
        return True, ""
    return False, (proc.stderr or "").strip()[-300:] or f"ffmpeg 退出码 {proc.returncode}"


def _faststart(path: str) -> bool | None:
    """``moov`` 是否在 ``mdat`` **之前**（契约 §10 C-02 的 faststart）。

    自己读文件头，不调 ffmpeg：``-movflags +faststart`` 的效果就是原子顺序，
    直接看顺序比"用工具问工具"更硬。判定不出来返回 ``None``。
    """
    order: list[str] = []
    try:
        with open(path, "rb") as fh:
            pos = 0
            while len(order) < 64:
                fh.seek(pos)
                head = fh.read(8)
                if len(head) < 8:
                    break
                size = int.from_bytes(head[:4], "big")
                typ = head[4:8].decode("latin-1", "ignore")
                order.append(typ)
                header = 8
                if size == 1:
                    ext = fh.read(8)
                    if len(ext) < 8:
                        break
                    size = int.from_bytes(ext, "big")
                    header = 16
                if size == 0:      # 最后一个原子，延伸到文件尾
                    break
                if size < header:
                    break
                pos += size
    except OSError:
        return None
    if "moov" not in order or "mdat" not in order:
        return None
    return order.index("moov") < order.index("mdat")


# ------------------------------------------------------------------ 机械必检
def check_technical(path: str | Path, spec: RenderSpec | None = None, *,
                    timeout: int = _DECODE_TIMEOUT_S,
                    media: dict[str, Any] | None = None) -> TechnicalReport:
    """机械必检（契约 §10 C-03 的自动项）。

    ``media`` 可传入已探测结果，供同一文件重复判（例如接口重跑）时省一次 ffprobe。
    """
    spec = spec or RenderSpec()
    media = media if media is not None else probe_media(path)
    items: dict[str, CheckItem] = {}

    # 1) 可完整解码
    if not media.get("ok"):
        items[CHECK_DECODE] = CheckItem(FAILED, str(media.get("error") or "探测失败"))
    else:
        ok, err = decode_ok(path, timeout=timeout)
        items[CHECK_DECODE] = CheckItem(OK if ok else FAILED, err)

    # 2) 目标音视频流
    items[CHECK_VIDEO_STREAM] = CheckItem(
        OK if media.get("has_video") else FAILED,
        "" if media.get("has_video") else "文件里没有视频流",
        measured=media.get("video_codec"),
    )
    if spec.require_audio:
        items[CHECK_AUDIO_STREAM] = CheckItem(
            OK if media.get("has_audio") else FAILED,
            "" if media.get("has_audio") else "计划要求音轨，但文件里没有音频流",
            measured=media.get("audio_codec"),
        )
    else:
        items[CHECK_AUDIO_STREAM] = CheckItem(NOT_EVALUATED, "计划未要求音轨")

    # 3) 分辨率 / 帧率 / 编码 / 像素格式
    items[CHECK_RESOLUTION] = _compare(
        media.get("width"), media.get("height"), (spec.width, spec.height),
        "分辨率", fail_detail="分辨率与计划不一致",
    )
    items[CHECK_FPS] = _compare(
        media.get("fps"), None, spec.fps, "帧率", tol=0.05,
        fail_detail="帧率与计划不一致",
    )
    items[CHECK_CODEC] = _compare(
        media.get("video_codec"), None, spec.codec, "视频编码",
        fail_detail="视频编码与计划不一致",
    )
    items[CHECK_PIXEL_FORMAT] = _compare(
        media.get("pixel_format"), None, spec.pixel_format, "像素格式",
        fail_detail="像素格式与计划不一致",
    )

    # 4) 流式头
    if not media.get("ok") or media.get("faststart") is None:
        items[CHECK_FASTSTART] = CheckItem(NOT_EVALUATED, "无法判定 moov/mdat 顺序")
    else:
        items[CHECK_FASTSTART] = CheckItem(
            OK if media["faststart"] else FAILED,
            "" if media["faststart"] else "moov 在 mdat 之后（未做 faststart）",
            measured=bool(media["faststart"]), expected=True,
        )

    # 5) 实际时长 vs 计划时长
    actual = media.get("duration_ms")
    if not spec.plan_present or spec.duration_ms is None:
        items[CHECK_DURATION] = CheckItem(
            NOT_EVALUATED, "没有可比的计划时长（无编辑计划或计划未给时长）",
            measured=actual,
        )
    elif actual is None:
        items[CHECK_DURATION] = CheckItem(
            NOT_EVALUATED, "文件时长不可得，无法比对", expected=spec.duration_ms)
    else:
        tol = spec.duration_tolerance_ms()
        delta = abs(int(actual) - int(spec.duration_ms))
        items[CHECK_DURATION] = CheckItem(
            OK if delta <= tol else FAILED,
            "" if delta <= tol else f"与计划相差 {delta}ms，超出容差 {tol:.0f}ms",
            measured={"actual_ms": actual, "planned_ms": spec.duration_ms, "delta_ms": delta},
            expected={"tolerance_ms": round(tol, 3)},
        )

    # 6) 字幕越界
    items[CHECK_SUBTITLE_BOUNDS] = _check_subtitle_bounds(spec)
    # 7) 必需段丢失
    items[CHECK_REQUIRED_SECTIONS] = _check_required_sections(spec)

    ordered = {k: items[k] for k in TECHNICAL_CHECKS}
    return TechnicalReport(items=ordered, media=_media_digest(media),
                           file_hash=_sha256(path))


def _check_subtitle_bounds(spec: RenderSpec) -> CheckItem:
    if spec.subtitle_boxes is None:
        reason = "计划未提供字幕几何" if spec.plan_present else "没有编辑计划，无从判字幕越界"
        return CheckItem(NOT_EVALUATED, reason)
    if not spec.subtitle_boxes:
        return CheckItem(OK, "计划没有字幕，无越界可言", measured={"boxes": 0})
    x0, y0, x1, y1 = spec.safe_area
    outside: list[list[float]] = []
    for box in spec.subtitle_boxes:
        bx0, by0, bx1, by1 = box
        if bx0 < x0 - 1e-9 or by0 < y0 - 1e-9 or bx1 > x1 + 1e-9 or by1 > y1 + 1e-9:
            outside.append(list(box))
    return CheckItem(
        OK if not outside else FAILED,
        "" if not outside else f"{len(outside)} 条字幕超出安全区",
        measured={"boxes": len(spec.subtitle_boxes), "outside": outside},
        expected={"safe_area": list(spec.safe_area)},
    )


def _check_required_sections(spec: RenderSpec) -> CheckItem:
    if not spec.plan_present:
        return CheckItem(NOT_EVALUATED, "没有编辑计划，无从判必需段")
    if spec.output_sections is None:
        # 独立取源：不许把"计划里的段落"当成"渲染出来的段落"
        return CheckItem(NOT_EVALUATED, "未提供渲染实际包含的段落清单（不允许用计划自证）")
    present = {str(s) for s in spec.output_sections}
    missing = [s for s in spec.required_sections if str(s) not in present]
    return CheckItem(
        OK if not missing else FAILED,
        "" if not missing else f"渲染后缺少必需段：{'、'.join(missing)}",
        measured={"required": list(spec.required_sections), "present": sorted(present)},
        expected={"missing": missing},
    )


def _compare(measured: Any, measured2: Any, expected: Any, label: str,
             tol: float = 0.0, fail_detail: str = "") -> CheckItem:
    """单值（字符串/数值）或双值（分辨率）比对。读不到实测值 ⇒ ``NOT_EVALUATED``。"""
    if measured is None:
        return CheckItem(NOT_EVALUATED, f"{label}读不出来",
                         expected=list(expected) if isinstance(expected, tuple) else expected)

    if isinstance(expected, str):
        # 编码/像素格式：字符串恒等，不做数值化（'h264' 不是数）
        ok = str(measured) == expected
        return CheckItem(OK if ok else FAILED, "" if ok else (fail_detail or f"{label}不一致"),
                         measured=str(measured), expected=expected)

    if measured2 is not None:
        ok = (int(measured), int(measured2)) == (int(expected[0]), int(expected[1]))
        return CheckItem(OK if ok else FAILED,
                         "" if ok else (fail_detail or f"{label}不一致"),
                         measured=[int(measured), int(measured2)],
                         expected=[int(expected[0]), int(expected[1])])

    a = float(measured)
    b = float(expected)
    ok = abs(a - b) <= tol
    return CheckItem(OK if ok else FAILED, "" if ok else (fail_detail or f"{label}不一致"),
                     measured=a, expected=b)


# ------------------------------------------------------------------ 业务必检
def check_business(db, *, asset_ids: Iterable[int | str] = (),
                   fact_version_ids: Iterable[str] = ()) -> BusinessReport:
    """业务必检：商品身份无冲突 + 所有事实版本仍有效（主 PRD §10 C-03）。

    两条判据都**调用**已有实现，不另写：
    - 身份/权利/就绪 → ``asset_index.check_assets_for_production``；
    - 事实版本是否仍是最新 → ``product_catalog.latest_fact_version``。

    入参为空时记 ``NOT_EVALUATED``（"没引用"与"引用过且有效"是两回事）。
    """
    items: dict[str, CheckItem] = {}
    detail: dict[str, Any] = {}

    aids = [int(a) for a in asset_ids if a not in (None, "") and str(a).lstrip("-").isdigit()]
    if not aids:
        items[CHECK_ASSET_IDENTITY] = CheckItem(NOT_EVALUATED, "未提供素材引用")
    else:
        from .asset_index import check_assets_for_production

        decision = check_assets_for_production(db, aids)
        items[CHECK_ASSET_IDENTITY] = CheckItem(
            OK if decision.ok else FAILED,
            "" if decision.ok else decision.message,
            measured=decision.detail,
            expected={"code": decision.code, "offending": list(decision.offending)},
        )
        if decision.code:
            detail["asset_code"] = decision.code
            detail["offending_asset_ids"] = list(decision.offending)

    fids = [str(f) for f in fact_version_ids if f not in (None, "")]
    if not fids:
        items[CHECK_FACT_VERSIONS] = CheckItem(NOT_EVALUATED, "未提供事实版本引用")
    else:
        stale, missing = _stale_fact_versions(db, fids)
        if missing:
            items[CHECK_FACT_VERSIONS] = CheckItem(
                FAILED, f"引用了不存在的事实版本：{'、'.join(missing)}",
                measured={"missing": missing}, expected={"code": STALE_INPUT})
        elif stale:
            items[CHECK_FACT_VERSIONS] = CheckItem(
                FAILED, f"事实版本已被更新：{'、'.join(stale)}",
                measured={"stale": stale}, expected={"code": STALE_INPUT})
        else:
            items[CHECK_FACT_VERSIONS] = CheckItem(OK, "", measured={"checked": len(fids)})
        if missing or stale:
            detail["fact_code"] = STALE_INPUT
            detail["stale_fact_version_ids"] = stale
            detail["missing_fact_version_ids"] = missing

    ordered = {k: items[k] for k in BUSINESS_CHECKS}
    return BusinessReport(items=ordered, detail=detail)


def _stale_fact_versions(db, fact_version_ids: list[str]) -> tuple[list[str], list[str]]:
    from ..models import ProductFactVersion, ProductVariant
    from .product_catalog import latest_fact_version

    stale: list[str] = []
    missing: list[str] = []
    for fid in fact_version_ids:
        row = db.get(ProductFactVersion, fid)
        if row is None:
            missing.append(fid)
            continue
        variant = db.get(ProductVariant, row.variant_id)
        if variant is None:
            missing.append(fid)
            continue
        latest = latest_fact_version(db, variant)
        if latest is None or latest.id != row.id:
            stale.append(fid)
    return stale, missing


# ------------------------------------------------------------------ 人工复核
def _coerce_rejection(raw: Any) -> ReviewRejection:
    """把 ``ReviewRejection`` 或等价映射统一成 ``ReviewRejection``。"""
    if isinstance(raw, ReviewRejection):
        return raw
    if isinstance(raw, dict):
        asset_id = raw.get("asset_id")
        return ReviewRejection(
            item=str(raw.get("item") or ""),
            shot_id=(raw.get("shot_id") or None),
            asset_id=(None if asset_id in (None, "") else int(asset_id)),
            fact_version_id=(raw.get("fact_version_id") or None),
            note=str(raw.get("note") or ""),
        )
    raise QualityGateError(f"退回指向必须是 ReviewRejection 或映射，收到 {type(raw).__name__}")


def build_review(*, checks: dict[str, bool], decision: str, reason: str = "",
                 reviewer: str = "",
                 file_hash: str | None = None,
                 rejections: Sequence[ReviewRejection | dict] = ()) -> ReviewReport:
    """构造人工复核记录。**不合格的"批准"在这里就被拒收。**

    主 PRD §10 C-03：「关键项任何一项失败都退回具体镜头/事实；不能平均打分掩盖
    串货或虚假承诺」⇒ 两条硬约束：

    * 任一项为假却标 ``APPROVED`` 是非法输入，直接抛错；
    * 非批准决定下，**每个判为 False 的复核项都必须带至少一条指向具体
      镜头/素材/事实的 ``ReviewRejection``** —— 只写一句自由文本原因不算
      "退回具体镜头/事实"（T25 原文要求）。反向地，指向了没判失败的项也拒收。
    """
    decision = (decision or "").strip().upper()
    if decision not in REVIEW_DECISIONS:
        raise QualityGateError(f"未知复核决定：{decision!r}；合法值={list(REVIEW_DECISIONS)}")

    unknown = sorted(set(checks) - set(REVIEW_ITEMS))
    if unknown:
        raise QualityGateError(f"未知复核项：{unknown}；合法项={list(REVIEW_ITEMS)}")

    normalized = {k: bool(v) for k, v in checks.items()}
    unreviewed = tuple(k for k in REVIEW_ITEMS if k not in normalized)
    failed_items = [k for k in REVIEW_ITEMS if normalized.get(k) is False]

    rejects = tuple(_coerce_rejection(r) for r in rejections)

    # 指向的合法性先判：项名不认识 / 指向空 —— 这两条与决定无关，先拦掉
    bad_item = sorted({r.item for r in rejects} - set(REVIEW_ITEMS))
    if bad_item:
        raise QualityGateError(
            f"退回指向了未知复核项：{bad_item}；合法项={list(REVIEW_ITEMS)}")
    empty_pointers = sorted({r.item for r in rejects if not r.targets})
    if empty_pointers:
        labels = "、".join(REVIEW_LABELS.get(k, k) for k in empty_pointers)
        raise QualityGateError(
            f"退回必须写明具体镜头/素材/事实，以下指向没有落点：{labels}")

    if decision == DECISION_APPROVED:
        if unreviewed:
            labels = "、".join(REVIEW_LABELS[k] for k in unreviewed)
            raise QualityGateError(f"批准前必须逐项复核，尚未复核：{labels}")
        if failed_items:
            labels = "、".join(REVIEW_LABELS[k] for k in failed_items)
            raise QualityGateError(f"存在未通过项，不能批准：{labels}")
        if rejects:
            raise QualityGateError("批准不得附带退回指向（原文：退回具体镜头/事实）")
    else:
        if not (reason or "").strip():
            raise QualityGateError("退回/拒绝必须写明原因（原文：退回具体镜头/事实）")
        pointed = {r.item for r in rejects}
        missing = [k for k in failed_items if k not in pointed]
        if missing:
            labels = "、".join(REVIEW_LABELS[k] for k in missing)
            raise QualityGateError(
                f"退回必须逐项指向具体镜头/事实，以下失败项没有指向：{labels}")
        stray = sorted({r.item for r in rejects if r.item not in failed_items})
        if stray:
            labels = "、".join(REVIEW_LABELS.get(k, k) for k in stray)
            raise QualityGateError(f"退回指向的项并未判为失败：{labels}")

    if not (reviewer or "").strip():
        raise QualityGateError("复核人必填（无记名复核无法追问）")

    return ReviewReport(decision=decision, checks=normalized,
                        reason=(reason or "").strip(), reviewer=reviewer.strip(),
                        unreviewed=unreviewed, rejections=rejects, file_hash=file_hash)


# ------------------------------------------------------------------ 汇总
def evaluate(technical: TechnicalReport, business: BusinessReport | None = None,
             review: ReviewReport | None = None) -> QualityVerdict:
    """把三层结论合成一条判定。**不做加权平均**，也不互相顶替。"""
    reasons: list[str] = []
    code: str | None = None

    if technical.failed:
        code = QUALITY_FAILED
        reasons.extend(f"机械必检未通过：{CHECK_LABELS.get(k, k)}" for k in technical.failed)
    if business is not None and business.failed:
        # 业务原因如实上报，不塌成 QUALITY_FAILED（契约 §12 有独立码）
        biz_code = business.detail.get("asset_code") or business.detail.get("fact_code")
        if code is None:
            code = biz_code or QUALITY_FAILED
        reasons.extend(f"业务必检未通过：{BUSINESS_LABELS.get(k, k)}" for k in business.failed)
    if technical.not_evaluated:
        reasons.extend(f"未判：{CHECK_LABELS.get(k, k)}" for k in technical.not_evaluated)
    if business is not None and business.not_evaluated:
        reasons.extend(f"未判：{BUSINESS_LABELS.get(k, k)}" for k in business.not_evaluated)
    if review is None:
        reasons.append("尚未人工复核")
    elif not review.approved:
        reasons.append(f"人工复核决定：{review.decision}")

    return QualityVerdict(code=code, technical=technical, business=business,
                          review=review, blocking_reasons=tuple(reasons))


def gate_file(path: str | Path, spec: RenderSpec | None = None, *, db=None,
              review: ReviewReport | None = None, timeout: int = _DECODE_TIMEOUT_S,
              media: dict[str, Any] | None = None) -> QualityVerdict:
    """一步做完：探测 → 机械必检 → 业务必检 → 汇总。"""
    spec = spec or RenderSpec()
    media = media if media is not None else probe_media(path)
    technical = check_technical(path, spec, timeout=timeout, media=media)
    business = check_business(db, asset_ids=spec.asset_ids,
                              fact_version_ids=spec.fact_version_ids) if db is not None else None
    return evaluate(technical, business, review)


def report_to_json(verdict: QualityVerdict) -> str:
    return json.dumps(verdict.as_dict(), ensure_ascii=False)


def publishable_from_stored(stored: dict | None, review: ReviewReport | None) -> dict[str, Any]:
    """从**已落盘**的机械/业务报告 + 本次人工复核，重算"能否标可发布"。

    刻意不重建对象、也不接受"内存里那份" —— 落盘的 JSON 才是证据。
    库里一份、内存一份就会有两处真相，日后对不上时无法判断谁旧谁新。

    ⚠️ 人工那一层**以本次传入的 ``review`` 为准**，因为 ``stored`` 里那份是
    上一次复核的结论；拿旧结论去覆盖本次决定，等于复核白做。
    """
    if not stored:
        return {"status": NOT_EVALUATED, "code": None, "publishable": False,
                "blocking_reasons": ["尚无机械必检报告"], "review": _review_view(review),
                "failed_items": list(review.failed_items) if review is not None else [],
                "rejections": ([r.as_dict() for r in review.rejections]
                               if review is not None else [])}

    tech = stored.get("technical") or {}
    biz = stored.get("business")
    tech_failed = list(tech.get("failed") or [])
    tech_unjudged = list(tech.get("not_evaluated") or [])
    biz_failed = list((biz or {}).get("failed") or [])
    biz_unjudged = list((biz or {}).get("not_evaluated") or [])
    tech_ok = not tech_failed
    biz_ok = bool(biz) and not biz_failed
    fully = not tech_unjudged and bool(biz) and not biz_unjudged
    approved = (review is not None and review.approved
                and bool(review.file_hash) and review.file_hash == tech.get("file_hash"))

    reasons: list[str] = []
    reasons += [f"机械必检未通过：{CHECK_LABELS.get(k, k)}" for k in tech_failed]
    reasons += [f"业务必检未通过：{BUSINESS_LABELS.get(k, k)}" for k in biz_failed]
    reasons += [f"未判：{CHECK_LABELS.get(k, k)}" for k in tech_unjudged]
    reasons += [f"未判：{BUSINESS_LABELS.get(k, k)}" for k in biz_unjudged]
    if review is None:
        reasons.append("尚未人工复核")
    elif not review.approved:
        reasons.append(f"人工复核决定：{review.decision}")
    elif not approved:
        reasons.append("人工复核未绑定本次质检文件，请重新复核")

    code = None
    if tech_failed:
        code = QUALITY_FAILED
    elif biz_failed:
        code = (biz.get("detail") or {}).get("asset_code") or \
               (biz.get("detail") or {}).get("fact_code") or QUALITY_FAILED

    return {
        "status": QUALITY_FAILED if code else "PASS",
        "code": code,
        "publishable": (code is None) and tech_ok and biz_ok and fully and approved,
        "blocking_reasons": reasons,
        "review": _review_view(review),
        # 人工那层的"退到了哪" —— 结论里要能直接看到，不必再去翻 review 子对象
        "failed_items": list(review.failed_items) if review is not None else [],
        "rejections": [r.as_dict() for r in review.rejections] if review is not None else [],
    }


def _review_view(review: ReviewReport | None) -> dict[str, Any] | None:
    return None if review is None else review.as_dict()


# ------------------------------------------------------------------ 小工具
def _media_digest(media: dict[str, Any]) -> dict[str, Any]:
    keys = ("has_video", "has_audio", "width", "height", "fps", "duration_ms",
            "video_codec", "pixel_format", "audio_codec", "file_size", "faststart")
    digest = {k: media.get(k) for k in keys}
    if media.get("error"):
        digest["probe_error"] = media["error"]
    return digest


def _sha256(path: str | Path) -> str | None:
    """成片哈希（契约 §3 ``render_versions.file_hash``）。

    ⚠️ 与 ``assets.content_hash`` 不同：那个是**原片去重**键，这个是
    **发布绑定**键（主 PRD §10 C-03「发布记录指向最终文件hash」）。
    """
    import hashlib

    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def file_hash_of(path: str | Path) -> str | None:
    """成片文件的 sha256 —— **发布绑定**键（读取失败返回 ``None``）。

    与 ``_sha256`` 同一实现；这里只是给一个公开名，让 ``services/publication.py``
    不必去够下划线函数 —— 发布绑定键全工程**只有一处实现**，两处迟早对不上。
    """
    return _sha256(path)


def _parse_fps(rate: str | None) -> float:
    if not rate or rate in ("0/0", "N/A"):
        return 0.0
    num, _, den = str(rate).partition("/")
    try:
        d = float(den) if den else 1.0
        return float(num) / d if d else 0.0
    except ValueError:
        return 0.0


def _int_or_none(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _float_or_none(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f <= 0 else f


__all__ = [
    "OK", "FAILED", "NOT_EVALUATED",
    "QUALITY_FAILED", "ASSET_IDENTITY_UNKNOWN", "STALE_INPUT", "MISSING_REQUIRED_SHOT",
    "TECHNICAL_CHECKS", "BUSINESS_CHECKS", "REVIEW_ITEMS", "REVIEW_DECISIONS",
    "CHECK_LABELS", "BUSINESS_LABELS", "REVIEW_LABELS", "REVIEW_SOURCES",
    "REVIEW_HOOK_UNDERSTANDABLE", "REVIEW_SINGLE_SELLING_POINT",
    "REVIEW_EVIDENCE_SUPPORTS_VOICE", "REVIEW_SUBTITLE_CLEAR_OF_PRODUCT",
    "DECISION_APPROVED", "DECISION_NEEDS_FIX", "DECISION_REJECTED",
    "DEFAULT_WIDTH", "DEFAULT_HEIGHT", "DEFAULT_FPS", "DEFAULT_CODEC",
    "DEFAULT_PIXEL_FORMAT", "DEFAULT_SAFE_AREA",
    "CheckItem", "TechnicalReport", "BusinessReport", "ReviewRejection",
    "ReviewReport", "QualityVerdict",
    "RenderSpec", "QualityGateError",
    "plan_duration_ms", "spec_from_plan",
    "probe_media", "decode_ok", "faststart_ready",
    "check_technical", "check_business", "build_review", "evaluate", "gate_file",
    "report_to_json", "publishable_from_stored", "file_hash_of",
]
