"""P4 拆解契约：类型与**纯函数**（无 IO，可单测）。

契约 §6 / 实施手册 §8 / 追踪矩阵 T16·T17。

为什么把纯函数单独拎出来
------------------------
T17 验的是**分母算术**（支持率 / 覆盖率 / 作者多样性）与**门槛分界**，
T16 验的是**证据链完整性**。这两件事都是纯计算 + 结构约束，
和"怎么调 ffmpeg、怎么调模型"无关。把它们放在这里，可以：
① 用单测把分界钉死；② 让编排层只负责搬数据，不算数。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

# --------------------------------------------------------------------- 常量

#: 证据种类（契约 §6：画面、口播、屏幕文字、商品出现、转场及结构）
EVIDENCE_KINDS: tuple[str, ...] = (
    "SPOKEN",          # 口播
    "ONSCREEN_TEXT",   # 屏幕文字（字幕/贴纸/标题）
    "VISUAL",          # 画面描写
    "PRODUCT",         # 商品出现
    "TRANSITION",      # 转场
    "SCENE",           # 镜头/场景边界
    "METADATA",        # ffprobe 元数据
)

#: 结构角色（Hook / 铺垫 / 展示 / 佩戴 / 细节 / 材质 / 转化 / 结尾）
SEGMENT_ROLES: tuple[str, ...] = (
    "HOOK", "LEAD_IN", "PRODUCT_DISPLAY", "WEAR", "DETAIL",
    "MATERIAL", "CTA", "CLOSING", "UNKNOWN",
)

#: 单个特征的判定档位
FEATURE_STRONG = "STRONG"
FEATURE_WEAK = "WEAK"
FEATURE_INSUFFICIENT = "INSUFFICIENT"   # 可观察条数为 0 ⇒ **不作判断**（不是"弱"）

#: ⚠️ **这两个阈值是从 T17 的三个例子反推出来的，手册没有给数。**
#:
#: T17 原文："甲可列强特征（70% 支持、100% 覆盖）；乙虽支持率 100%，覆盖仅 50%，
#: 不能列强特征；丙为弱特征。"  ⇒ 强特征必须**同时**满足支持率与覆盖率两条，
#: 且阈值必须落在 (0.6, 0.7] × (0.5, 1.0] 区间内。取 0.70 / 0.70 可复现三个例子。
#: 换这两个数必须重跑 T17 —— 它验的就是这个分界。
#: 2026-10-02 业主确认按 0.70 / 0.70 执行（手册未给数，取值口径已报备）。
FEATURE_STRONG_MIN_SUPPORT_RATE = 0.70
FEATURE_STRONG_MIN_COVERAGE = 0.70

#: 视觉观测这一步的状态（与 `TRANSCRIPT_STATUSES` 同构）。
#: ⚠️ **`UNAVAILABLE`（取不到观测）绝不能与"画面里没有东西"混为一谈** ——
#: 那正是 P3 那条"未完成证据与已完成证据必须分开"的同一类错误。
VISION_STATUSES: tuple[str, ...] = (
    "OK",          # 每一段都拿到了观测
    "PARTIAL",     # 拿到了部分；没拿到的段必须逐条进 unresolved
    "UNAVAILABLE", # 观测器不可用（未配置 / 未启用）—— 不是失败，是没做
    "FAILED",      # 观测器报错 —— 这才是失败
    "SKIPPED",     # 未尝试（如媒体未取到）
)

#: `unresolved[]` 的条目种类（机器可判，避免只靠中文长句断言）。
UNRESOLVED_KINDS: tuple[str, ...] = (
    "OCCLUDED",                     # 细节区被大面积遮挡 ⇒ 该处不作事实判断
    "VISION_UNAVAILABLE",           # 这一段没取得画面观测
    "VISION_SCHEMA",                # 观测返回结构不合法（被拒，不算观测）
    "MATERIAL_CONFLICT",            # 口播主张与画面观测不一致 ⇒ 材质不作判断
    "TRANSITION_TYPE_UNCONFIRMED",  # 只检出"画面突变"，转场类型未经确认
    "CLAIMS_ARE_REFERENCE_ONLY",    # 卖点是参考视频的主张，非本店商品事实（T18）
    "NO_SPEECH",                    # 该片无人声（**成功**，不是失败）
    "NO_AUDIO_TRACK",               # 压根没有音轨（**成功**，是事实）
    "TRANSCRIPT_FAILED",            # 转写器报错 —— 这才是失败
)

#: 材质词 → 材质族。用于**只做一致性比对**，绝不用来"判定材质"：
#: 本项目的色彩度量试验（`p4/evidence/p4_chain_color_experiment.json`）已证明
#: 银/金在像素统计上**不可分离**，所以材质只能来自"口播主张"或"模型描述"，
#: 两者不一致时**不作事实判断**（T16 原文："无法观察的材质等不做事实判断"）。
MATERIAL_FAMILIES: dict[str, str] = {
    "925": "SILVER", "纯银": "SILVER", "銀": "SILVER", "银": "SILVER",
    "不锈钢": "SILVER", "钛": "SILVER", "白金": "SILVER",
    "黄金": "GOLD", "镀金": "GOLD", "金色": "GOLD", "金": "GOLD",
    "黑色": "BLACK", "黑": "BLACK",
    "玫瑰金": "ROSE_GOLD",
}

#: 卖点词表（**参考视频的主张**，T18：不得并入本店商品事实）。
#: ⚠️ 简繁两形都要收：本机 faster-whisper 的输出常为繁体
#: （实测 A1 得到"鏈身是925純銀,帶久了也不會過敏"），只收简体会让卖点凭空少一半。
BENEFIT_LEXICON: tuple[tuple[str, str], ...] = (
    ("925", "925纯银"), ("纯银", "925纯银"), ("純銀", "925纯银"),
    ("不过敏", "不致敏"), ("不會過敏", "不致敏"),
    ("过敏", "不致敏"), ("過敏", "不致敏"),
    ("百搭", "百搭"), ("好搭配", "百搭"),
    ("不抢衣服", "不抢衣服"), ("不搶衣服", "不抢衣服"),
    ("锁骨", "显锁骨"), ("鎖骨", "显锁骨"), ("显瘦", "显瘦"),
    ("不掉色", "不掉色"), ("不褪色", "不掉色"),
    ("便宜", "价格实惠"), ("闭眼入", "价格实惠"), ("閉眼入", "价格实惠"),
    ("很细", "链身细"), ("很細", "链身细"), ("链身很细", "链身细"),
)

#: 转化引导词表（用于 `CTA` 角色判定）。
CTA_KEYWORDS: tuple[str, ...] = (
    "评论区", "链接", "点开", "点这里", "关注", "购买", "小黄车", "同款", "下单",
)

#: 商品词表（用于"商品出现"的文字侧旁证）。
PRODUCT_TERMS: tuple[str, ...] = (
    "项链", "鏈", "链", "吊坠", "戒指", "手链", "耳环", "手镯", "饰品",
)

#: 遮挡判定阈值：细节区（纵向 25%–98%）"近黑"像素占比超过它就判为**大面积遮挡**。
#: 实测标定（2026-10-02，270×480 灰度、近黑 = 亮度 < 24）：
#: `字幕遮挡.mp4` = 0.80–0.89 / 其余三条夹具 = 0.0003–0.04 ⇒ 阈值取 0.50 落在空档中间。
OCCLUSION_DARK_RATIO = 0.50


# --------------------------------------------------------------------- 结构

@dataclass(frozen=True)
class Segment:
    """一个结构条目（契约 §6 的 segment 形状）。

    契约 §6：**任何角色判断、钩子归类或卖点陈述都能回到 ``evidence_ids``；
    空证据只能作为 hypothesis，不计共性。** ⇒ ``has_evidence`` 为假时，
    这一条只能进 hypothesis，聚合时**不得计共性**。
    """

    segment_id: str
    start_ms: int
    end_ms: int
    spoken_text: str = ""
    onscreen_text: str = ""
    visual_description: str = ""
    role: str = "UNKNOWN"
    #: 卖点陈述（如"925 纯银""不会过敏"）—— 注意：这是**参考视频里的主张**，
    #: 不是本店商品事实（T18 的铁律）。
    claimed_benefits: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    #: 看不了 / 没看清的部分（如遮挡片的链扣）。契约 §6：这类只能作 hypothesis。
    uncertainties: tuple[str, ...] = ()
    #: 机器可判的未决事项（**不序列化进 segment**，由编排层收进 breakdown 的
    #: `unresolved[]`）。契约 §6 的 segment 形状保持不变。
    issues: tuple[Issue, ...] = ()

    @property
    def has_evidence(self) -> bool:
        return bool(self.evidence_ids)

    @property
    def duration_ms(self) -> int:
        return max(0, int(self.end_ms) - int(self.start_ms))

    def to_dict(self) -> dict:
        return {
            "segment_id": self.segment_id,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "spoken_text": self.spoken_text,
            "onscreen_text": self.onscreen_text,
            "visual_description": self.visual_description,
            "role": self.role,
            "claimed_benefits": list(self.claimed_benefits),
            "evidence_ids": list(self.evidence_ids),
            "uncertainties": list(self.uncertainties),
        }


@dataclass(frozen=True)
class Evidence:
    """一条证据（落 `evidence_items` 前的内存形状）。"""

    kind: str
    start_ms: int
    end_ms: int
    artifact_id: str
    text: str | None = None
    producer_version: str | None = None
    #: 稳定 id（由编排层生成）。同一条参考视频重复拆解时**复用同一个 id**，
    #: 于是 `store.save_evidence` 天然幂等，人工修订过的行也不会被覆盖回去。
    evidence_id: str = ""
    note: str | None = None

    def __post_init__(self) -> None:
        # 契约 §3：**必须引用存在媒体/文本产物** —— 空 artifact_id 直接拒
        if not (self.artifact_id or "").strip():
            raise ValueError("evidence 必须引用存在产物（artifact_id 不能为空）")
        if self.kind not in EVIDENCE_KINDS:
            raise ValueError(f"未知证据种类 {self.kind!r}，合法值 {EVIDENCE_KINDS}")
        if self.end_ms < self.start_ms:
            raise ValueError(f"证据区间倒置：{self.start_ms} → {self.end_ms}")


# --------------------------------------------------------------------- 纯函数

def compute_input_hash(*, media_sha256: str, input_version: int,
                       model_version: str | None, prompt_version: str | None) -> str:
    """拆解输入指纹（契约 §3 `unique(reference_id, input_hash)`）。

    ⚠️ ``input_version`` **必须**参与：人工修订一处口播识别时媒体文件没变，
    若指纹里不含它，"同输入只有一份拆解"就会把修订挡在门外，
    而契约 §6 又要求"修订不被覆盖、重新生成新版本"。两者只能靠它共存。
    """
    payload = json.dumps({
        "media_sha256": media_sha256 or "",
        "input_version": int(input_version),
        "model_version": model_version or "",
        "prompt_version": prompt_version or "",
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def transcript_succeeded(status: str) -> bool:
    """转写这一步是否**成功**。

    契约 §6：**音轨存在不等于有人声。**
    因此 ``NO_SPEECH``（音轨在、但没人说话）是**成功**，不是失败；
    只有 ``FAILED``（转写器报错）才是失败。把两者压成一个值，
    无声片的正常结果会被误报成故障 —— 这正是 T16 要防的。
    """
    return status in ("OK", "NO_SPEECH", "NO_AUDIO_TRACK")


@dataclass(frozen=True)
class FeatureStats:
    """一个特征的分母（T17：观察分母 / 支持率 / 覆盖率）。"""

    feature: str
    total: int               # 参与统计的独立视频条数（分母）
    observable: int          # 其中"能看到"这条特征的有几条
    support: int             # 其中"确实这么做"的有几条

    @property
    def support_rate(self) -> float:
        """支持率 = 支持 / **可观察**（看不清的不该算进分母）。"""
        return (self.support / self.observable) if self.observable else 0.0

    @property
    def coverage(self) -> float:
        """覆盖率 = **可观察** / 总数（这条特征在样本里到底能不能看清）。"""
        return (self.observable / self.total) if self.total else 0.0

    @property
    def level(self) -> str:
        """档位。**可观察 0 条 ⇒ INSUFFICIENT（不作判断），不是 WEAK。**"""
        if self.observable <= 0:
            return FEATURE_INSUFFICIENT
        if (self.support_rate >= FEATURE_STRONG_MIN_SUPPORT_RATE
                and self.coverage >= FEATURE_STRONG_MIN_COVERAGE):
            return FEATURE_STRONG
        return FEATURE_WEAK

    def to_dict(self) -> dict:
        return {
            "feature": self.feature, "total": self.total,
            "observable": self.observable, "support": self.support,
            "support_rate": round(self.support_rate, 4),
            "coverage": round(self.coverage, 4), "level": self.level,
        }


def feature_stats(feature: str,
                  observations: Iterable[tuple[bool, bool]]) -> FeatureStats:
    """由 `(observable, supported)` 序列算分母。

    ⚠️ ``supported`` 只有在 ``observable`` 为真时才有意义 —— 看不见就不可能"支持"。
    传 ``(False, True)`` 属于调用方搞错了，这里按不可观察处理（不计支持），
    而不是默默把它算成一个支持（那会虚高支持率）。
    """
    obs = list(observations)
    observable = sum(1 for o, _s in obs if o)
    support = sum(1 for o, s in obs if o and s)
    return FeatureStats(feature=feature, total=len(obs),
                        observable=observable, support=support)


@dataclass(frozen=True)
class TemplateGate:
    """模板门槛判定（手册 §8 P4.2）。**调用方不得自选 status。**"""

    status: str
    reasons: tuple[str, ...] = ()
    evidence_summary: Mapping[str, object] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.status == "CANDIDATE"

    def to_dict(self) -> dict:
        return {"status": self.status, "reasons": list(self.reasons),
                "evidence_summary": dict(self.evidence_summary)}


def template_gate(*, unique_videos: int, authors: int, max_author_share: float,
                  min_unique_videos: int = 10, min_authors: int = 3,
                  max_share: float = 0.40) -> TemplateGate:
    """按手册 §8 的三条门槛判定模板档位。

    手册原文："未达到 10 条独立视频、3 作者、单作者不超过 40% 时只生成观察/人工试用版。"

    - 三条全过 ⇒ ``CANDIDATE``；
    - 任何一条不过 ⇒ ``OBSERVATION``（观察版），并**逐条给出没过哪一条**。
      ``TRIAL`` 是人工过渡态，不由此函数自动写 —— 自动化不得替人做"我要用这个"的决定。
    """
    reasons: list[str] = []
    if unique_videos < min_unique_videos:
        reasons.append(f"独立视频 {unique_videos} < {min_unique_videos}")
    if authors < min_authors:
        reasons.append(f"作者 {authors} < {min_authors}")
    # 浮点比较留一点容差：4/10 与 0.40 应判为相等（否则"刚好 40%"会被误判为超标）
    if max_author_share > max_share + 1e-9:
        reasons.append(
            f"单作者占比 {max_author_share:.4f} > {max_share:.2f}")
    summary = {
        "unique_videos": unique_videos, "authors": authors,
        "max_author_share": round(float(max_author_share), 4),
        "min_unique_videos": min_unique_videos, "min_authors": min_authors,
        "max_author_share_limit": max_share,
    }
    if reasons:
        return TemplateGate(status="OBSERVATION", reasons=tuple(reasons),
                            evidence_summary=summary)
    return TemplateGate(status="CANDIDATE", reasons=(), evidence_summary=summary)


def author_share(author_ids: Sequence[str]) -> float:
    """单作者最大占比。无样本时返回 0.0（不返回 1.0 —— 那会把空样本判成超标）。"""
    ids = [a for a in author_ids if a]
    if not ids:
        return 0.0
    counts: dict[str, int] = {}
    for a in ids:
        counts[a] = counts.get(a, 0) + 1
    return max(counts.values()) / len(ids)


def sample_hash(sample_keys: Iterable[str]) -> str:
    """样本指纹（契约 §3：`template_versions` 同组同输入 hash 幂等）。

    对 **排序去重后** 的样本键取哈希：样本集合相同但顺序不同，应视为同一份输入。
    """
    keys = sorted({str(k) for k in sample_keys})
    payload = json.dumps(keys, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def hypotheses(segments: Sequence[Segment]) -> list[Segment]:
    """筛出"空证据"的条目（契约 §6：只能作 hypothesis，**不计共性**）。"""
    return [s for s in segments if not s.has_evidence]


# --------------------------------------------------------------------- 2b 新增

@dataclass(frozen=True)
class Issue:
    """一个"未决事项"（机器可判的 kind + 人可读的 detail）。

    契约 §6 的 `unresolved[]` 是"看不了 / 没看清"的地方。给它一个 `kind`
    是为了让验收能**按种类断言**，而不是去 match 中文长句 ——
    后者会在改一次文案时静默失效。
    """

    kind: str
    detail: str
    segment_id: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in UNRESOLVED_KINDS:
            raise ValueError(f"未知未决种类 {self.kind!r}，合法值 {UNRESOLVED_KINDS}")

    def to_dict(self) -> dict:
        return {"kind": self.kind, "segment_id": self.segment_id,
                "detail": self.detail}


def vision_usable(status: str) -> bool:
    """这一步是否"拿到了观测"。

    ``PARTIAL`` 也算可用（有观测，只是不全），但**不全的段必须逐条进 unresolved**；
    ``UNAVAILABLE`` / ``FAILED`` 都不是"可用"——它们的语义是"没看到"，
    不是"画面里没有"。把这两者折叠起来，就是 T16 点名的"吞掉后宣布完整成功"。
    """
    return status in ("OK", "PARTIAL")


def material_families(text: str | None) -> tuple[str, ...]:
    """文本里出现的材质族（去重、保序）。**只用于一致性比对，不用于判定材质。**"""
    if not text:
        return ()
    hits: list[str] = []
    for word, family in MATERIAL_FAMILIES.items():
        if word in text and family not in hits:
            hits.append(family)
    return tuple(hits)


def material_conflict(spoken_text: str | None,
                      visual_material: str | None) -> dict | None:
    """口播主张与画面观测的**材质族**是否互相排斥。

    ⚠️ ``visual_material`` 应当传"**这件商品的**画面材质判断"
    （``product_material_guess``），**不是**整段自由描述：
    自由描述里常出现背景的暖色物体（木地板、靠垫、发色），
    拿它比对会把"口播说银、画面也是银"的片子判成冲突 —— 假阳性会让真冲突也失去意义。

    两边都读到材质、且**没有交集**时返回冲突描述（如口播 SILVER / 画面 GOLD）；
    只要有一边读不到材质，就返回 ``None`` —— **读不到不是"不冲突"，但也不是"冲突"**，
    不能替它编一个结论出来。
    """
    spoke = set(material_families(spoken_text))
    seen = set(material_families(visual_material))
    if not spoke or not seen or (spoke & seen):
        return None
    return {
        "spoken_families": sorted(spoke),
        "visual_families": sorted(seen),
        "detail": (f"口播主张 {sorted(spoke)} / 画面观测 {sorted(seen)} —— "
                   "材质不作事实判断，需人工复核（本条只作 hypothesis）"),
    }


def claimed_benefits(*texts: str | None) -> tuple[str, ...]:
    """从（口播 / 屏上）文本里提**参考视频的主张**（T18：不是本店商品事实）。"""
    blob = "".join(t for t in texts if t)
    if not blob:
        return ()
    out: list[str] = []
    for word, canon in BENEFIT_LEXICON:
        if word in blob and canon not in out:
            out.append(canon)
    return tuple(out)


def has_cta(text: str | None) -> bool:
    """文本里是否有转化引导（`CTA` 角色判据）。"""
    return bool(text) and any(k in text for k in CTA_KEYWORDS)


def mentions_product(text: str | None) -> bool:
    """文本里是否提到商品（"商品出现"的文字侧旁证）。"""
    return bool(text) and any(k in text for k in PRODUCT_TERMS)


#: 平台/模型**水印**词。它们会被视觉模型读进 `onscreen_text`，
#: 但它们**不是**创作者对"屏上文字"的使用 —— 计入就会让"使用屏上文字"这个特征
#: 在所有样本上恒真（本批 4 条合成夹具 4/4 恒真，因为每帧都烧着"视频由AI生成"）。
#: 凡"恒真"的特征都不具备区分能力，把它算进共性等于给模板加一条永远成立的空条款。
PLATFORM_WATERMARK_TERMS: tuple[str, ...] = (
    "视频由AI生成", "视频由 AI 生成", "由AI生成", "AI生成", "抖音", "水印",
)

#: 屏上文字的分隔符（观测提示词要求"多条用 / 分隔"）。
_ONSCREEN_SEP = "/"


def split_onscreen(text: str | None) -> tuple[str, ...]:
    """把一段 `onscreen_text` 拆成条目（去掉空白项）。"""
    if not text:
        return ()
    parts = [p.strip() for p in text.replace("／", _ONSCREEN_SEP).split(_ONSCREEN_SEP)]
    return tuple(p for p in parts if p)


def author_onscreen_texts(text: str | None,
                          terms: Sequence[str] = PLATFORM_WATERMARK_TERMS) -> tuple[str, ...]:
    """剔掉水印后剩下的屏上文字（**创作者真正放上去的那些**）。

    水印被整条丢弃的条件是"该条目**只由**水印构成"（如 `视频由AI生成`）；
    条目里混了正文（如 `同款链接在评论区 / 视频由AI生成` 已拆条）不受影响。
    """
    out: list[str] = []
    for part in split_onscreen(text):
        if any(t in part for t in terms) and len(part) <= 12:
            continue
        out.append(part)
    return tuple(out)


def is_hypothesis(segment: Segment) -> bool:
    """空证据的条目 ⇒ **只能作 hypothesis，不计共性**（契约 §6 原文）。"""
    return not segment.has_evidence


def is_occluded(dark_ratio: float,
                threshold: float = OCCLUSION_DARK_RATIO) -> bool:
    """细节区近黑占比是否达到"大面积遮挡"。"""
    return float(dark_ratio) >= float(threshold)


def merge_boundaries(*, duration_ms: int, cuts_ms: Sequence[int] = (),
                     speech_spans: Sequence[tuple[int, int]] = (),
                     min_segment_ms: int = 1200) -> list[tuple[int, int]]:
    """把「场景切点」与「语音边界」合成一条结构时间线的边界序列。

    **切点是硬边界，语音边界是软边界** —— 这是本函数唯一需要记住的规则：

    - 切点来自画面（一手结构证据），**一个都不许丢**：丢了，那一段就会横跨
      一次转场，于是"这一段画面是什么"这个问题在证据上变得无法回答。
      哪怕切出一个 400ms 的短镜头，那也是真实存在的 400ms 短镜头。
    - 语音边界只是补充（防止一句话被切点劈成两半）。但 TTS 起止与切点常常
      只差几十到几百毫秒，**不去重就会切出一堆 50ms 的碎片** ——
      碎片除了让"结构段数"虚高，什么也说明不了。所以只保留离已有边界
      ≥ ``min_segment_ms`` 的那些语音边界。
    """
    dur = max(0, int(duration_ms))
    if dur <= 0:
        return []

    def _clamp(v: int) -> int:
        return max(0, min(dur, int(v)))

    # set()：越界被夹到 0/dur 的切点会与端点重合，不去重就会长出零长段
    kept: list[int] = sorted({0, dur} | {_clamp(c) for c in cuts_ms})
    for s, e in speech_spans:
        for b in (_clamp(s), _clamp(e)):
            if b in (0, dur):
                continue
            if all(abs(b - k) >= min_segment_ms for k in kept):
                kept.append(b)
    kept = sorted(set(kept))
    return [(a, b) for a, b in zip(kept, kept[1:]) if b > a]


def assign_role(*, index: int, total: int, spoken_text: str | None,
                onscreen_text: str | None, product_seen: bool,
                has_evidence: bool) -> str:
    """结构角色（**规则推导**，不是观测）。

    ⚠️ 角色是"这条视频想干什么"的判断，属于推断。本项目一律按**保守规则**给：
    命中转化词 ⇒ CTA；首段有文本 ⇒ HOOK；出现商品 ⇒ PRODUCT_DISPLAY；
    末段 ⇒ CLOSING；其余一律 ``UNKNOWN``（不给"看起来很吸引人所以是钩子"这种自由心证）。
    编排层会把「角色由规则推导」写进 `producer_versions.role_basis`，
    让人能一眼分出观察与推断（T16 关卡原文）。
    """
    if not has_evidence:
        return "UNKNOWN"
    if has_cta(spoken_text) or has_cta(onscreen_text):
        return "CTA"
    if index == 0 and ((spoken_text or "") or (onscreen_text or "")):
        return "HOOK"
    if product_seen or mentions_product(spoken_text) or mentions_product(onscreen_text):
        return "PRODUCT_DISPLAY"
    if index == total - 1:
        return "CLOSING"
    return "UNKNOWN"
