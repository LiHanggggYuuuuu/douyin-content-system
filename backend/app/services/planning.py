"""P6 批次 1：**计划驱动选材引擎** —— 硬过滤优先于相似分（主 PRD §10；T22）。

规格原文（主 PRD §10）：

    每段先做**硬过滤**：商品/规格集合正确、非参考素材、已就绪、时长足够、
    必需声音存在、文件可读、没有排除区间。**通过后排序**：表达/证据匹配 40%、
    动作构图 25%、质量 20%、上下文连续性 10%、新鲜度 5%。各项 0–1 且有依据，
    **未知项不伪造高分**。

    每段最多返回 3 个候选，默认取整体组合得分最高且**不重复使用同一时间区间**的
    方案。优先满足完整语义与证据，再考虑时长和卡点。**随机探索不能绕过硬过滤**；
    实验选择记录 seed 和输入版本，可重现。

为什么单开一个模块，而不是继续用 ``editing.select_material``
------------------------------------------------------------
``editing.select_material`` 是 P0 期的**标签启发式**（按段类型偏好逐标签加分）。
它**没有硬过滤**：不合格的素材照样进池子、只是分低；一旦偏好标签命中得多，
一条 reference 素材或一条已被排除的镜头也能排进前二。T22 要的恰恰相反 ——
**不合格的根本不进排序**，能把"分低"和"不合规"分开。

本模块把三件事分开落：

1. **硬过滤**（``hard_filter``）—— 复用 ``asset_index`` 已有的判定，**不另写一份口径**：
   素材级走 ``assess_asset_readiness``（五条就绪门槛）＋ ``identity_state``；
   镜头级走 ``check_shots_for_production`` 背后的 ``assert_shot_ready_for_production``。
2. **加权排序**（``score_candidate``）—— 五个维度各 0–1、**各带依据**；
   未知维度记 ``None``，**既不进分子也不进分母**（与 ``discovery.scoring``
   的业务适配分同一口径），并另算 ``coverage``。
3. **组合**（``select_candidates`` / ``select_plan``）—— 每段前三候选 +
   跨段**不重复区间** + 缺必拍段出**补拍清单**；随机探索**只在硬过滤通过池内**抽样，
   且记录 ``seed`` 与 ``input_version``。

⚠️ 与 T22 的一处硬边界：**"不合格"绝不折算成"分低"**。被硬过滤挡下的候选
仍会被逐条记录拒绝原因（``FilterRejection``），而不是静默消失 —— 否则界面上
"它为什么没进候选"和"它根本没被看到"长得一模一样。
"""
from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..models import Asset, AssetShot
from . import asset_index

# ============================================================ 排序权重（主 PRD §10 原文）
#: 原文「表达/证据匹配 40%、动作构图 25%、质量 20%、上下文连续性 10%、新鲜度 5%」。
#: ⚠️ 用 ``OrderedDict`` 语义的普通 dict 保序，**顺序即原文顺序**，便于逐字对账。
WEIGHTS: dict[str, float] = {
    "expression_evidence": 0.40,   # 表达/证据匹配
    "action_composition": 0.25,    # 动作构图
    "quality": 0.20,               # 质量
    "continuity": 0.10,            # 上下文连续性
    "freshness": 0.05,             # 新鲜度
}

DIMENSION_LABELS = {
    "expression_evidence": "表达/证据匹配",
    "action_composition": "动作构图",
    "quality": "质量",
    "continuity": "上下文连续性",
    "freshness": "新鲜度",
}

#: 每个维度的权重合计为 1.0 —— 用例会断言这一点；改权重时不会悄悄失衡。
assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9, "五个维度权重必须合计为 1.0"

#: **证据覆盖率门槛**（首版操作阈值，不是统计保证 —— 同 §10「这是操作门槛」的口径）。
#: 覆盖率不足时**不把重归一化后的高分当有效排序依据**：这类候选被排到
#: 证据充分的候选**之后**并标 ``insufficient_evidence``。
#: 存在的理由：五个维度里若只答得出最轻的「新鲜度」，重归一化会得到 1.0，
#: 那是**把"没看到"读成"很好"** —— 正是原文「未知项不伪造高分」要挡的。
MIN_SELECTION_COVERAGE = 0.60

#: 每段最多返回的候选数（原文「每段最多返回 3 个候选」）。
MAX_CANDIDATES_PER_SEGMENT = 3


# ============================================================ 硬过滤
def _r(code: str, message: str, ui_action: str) -> dict[str, str]:
    return {"code": code, "message": message, "ui_action": ui_action}


#: 每个拒绝码的处置建议（界面直接显示，**不暴露内部字段名**）。
#: 顺序即 ``hard_filter`` 的检查顺序；用例会断言"缺哪项报哪项"。
FILTER_ACTIONS = {
    "REFERENCE_ASSET": "改用店主实拍（self_shot）或已授权（licensed）素材；参考片永不进生产候选",
    "RIGHTS_UNCONFIRMED": "为素材标注来源权利类型（self_shot / licensed / reference）",
    "IDENTITY_UNCONFIRMED": "在素材详情里确认它属于哪个商品/规格",
    "FILE_UNREADABLE": "文件缺失或不可读；重新上传或修复路径",
    "SHOT_EXCLUDED": "该区间已被人工排除；换一个可用区间",
    "SHOT_NOT_READY": "该区间有未处理的质量信号；先在素材库里确认可用或排除",
    "SEGMENT_MISMATCH": "该镜头画面里没有目标规格；换一个含目标商品的镜头，**不要拿别的商品补位**",
    "DURATION_TOO_SHORT": "镜头可用时长不足；补拍更长的该段落素材",
    "REQUIRED_AUDIO_MISSING": "该段必需口播，但这条镜头没有说话；换一条有口播的镜头或补拍",
}


@dataclass(frozen=True)
class HardFilterResult:
    """一条（镜头，段落需求）组合能不能进排序。``failures`` **列全部**原因，不只第一条。

    为什么列全部：这是给**人**看的解释面。只报首类原因会让人"改完这一条、重跑、
    又冒出下一条"，而多数情况下这几条是同时成立的（例如一条 reference 素材
    通常也没确认身份）。
    """

    ok: bool
    shot_id: str
    asset_id: int | None
    failures: tuple[dict[str, str], ...] = ()

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(f["code"] for f in self.failures)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "shot_id": self.shot_id, "asset_id": self.asset_id,
                "failures": [dict(f) for f in self.failures],
                "codes": list(self.codes)}


def _speech_present(shot: AssetShot) -> bool:
    """这条镜头里有没有**观测到的**口播。

    只看 ``transcript_refs``（落在该镜头区间内的句边界），**不看**素材有没有音轨 ——
    「有音轨」是容器事实，「说了话」是观测事实，两者维度不同
    （``asset_index.plan_shots`` 里 ``has_speech`` 与 ``no_audio`` 并存正是这个理由）。
    """
    return bool([r for r in (shot.transcript_refs or []) if (r or {}).get("text")])


def hard_filter(
    db, *, shot: AssetShot, asset: Asset | None,
    required_variant_ids: Iterable[str] = (),
    required_duration_ms: int | None = None,
    requires_speech: bool = False,
    check_file: bool = True,
) -> HardFilterResult:
    """逐条硬过滤（主 PRD §10 七条）。返回**全部**未过原因。

    顺序（也是 ``FILTER_ACTIONS`` 的顺序）：
    非参考素材 → 允许用途 → 身份 → 文件可读 → 没有排除区间 → 已就绪 →
    商品/规格正确 → 时长足够 → 必需声音存在。
    """
    failures: list[dict[str, str]] = []
    if shot is None:
        return HardFilterResult(ok=False, shot_id="", asset_id=None,
                                failures=(_r("SHOT_NOT_FOUND", "镜头不存在",
                                            "刷新素材库后重选"),))
    if asset is None:
        return HardFilterResult(ok=False, shot_id=str(shot.id), asset_id=None,
                                failures=(_r("ASSET_NOT_FOUND", "镜头所属素材不存在",
                                            "刷新素材库后重选"),))

    # ---- 素材级：来源 / 身份 / 文件可读（复用 asset_index 的**唯一口径**）
    readiness = asset_index.assess_asset_readiness(db, asset, check_file=check_file)
    rights = getattr(asset, "rights_scope", None)
    if rights in asset_index.PRODUCTION_FORBIDDEN_RIGHTS:
        failures.append(_r("REFERENCE_ASSET", "素材来源为 reference，永不作为生产素材",
                           FILTER_ACTIONS["REFERENCE_ASSET"]))
    elif rights not in asset_index.ALLOWED_PRODUCTION_RIGHTS:
        failures.append(_r("RIGHTS_UNCONFIRMED",
                           "素材未标注来源权利类型（用途未确认）",
                           FILTER_ACTIONS["RIGHTS_UNCONFIRMED"]))
    if not readiness.items.get(asset_index.READINESS_IDENTITY):
        failures.append(_r("IDENTITY_UNCONFIRMED", "素材尚未人工确认商品身份",
                           FILTER_ACTIONS["IDENTITY_UNCONFIRMED"]))
    if not readiness.items.get(asset_index.READINESS_FILE):
        failures.append(_r("FILE_UNREADABLE", "素材文件不可读",
                           FILTER_ACTIONS["FILE_UNREADABLE"]))

    # ---- 镜头级：没有排除区间 / 已就绪（复用 assert_shot_ready_for_production）
    if shot.status == asset_index.SHOT_EXCLUDED:
        failures.append(_r("SHOT_EXCLUDED", "该镜头区间已被排除",
                           FILTER_ACTIONS["SHOT_EXCLUDED"]))
    elif shot.status != asset_index.SHOT_READY:
        failures.append(_r("SHOT_NOT_READY",
                           f"镜头状态为 {shot.status}（质量信号未处理或探测未跑成）",
                           FILTER_ACTIONS["SHOT_NOT_READY"]))

    # ---- 商品 / 规格集合正确
    required = {v for v in required_variant_ids if v}
    if required:
        present = {v for v in (shot.variant_ids or []) if v}
        if not (required & present):
            failures.append(_r(
                "SEGMENT_MISMATCH",
                "该镜头画面里没有目标规格：" + "、".join(sorted(required)),
                FILTER_ACTIONS["SEGMENT_MISMATCH"]))

    # ---- 时长足够
    if required_duration_ms is not None and int(required_duration_ms) > 0:
        if shot.duration_ms < int(required_duration_ms):
            failures.append(_r(
                "DURATION_TOO_SHORT",
                f"镜头可用 {shot.duration_ms}ms，本段要求 {int(required_duration_ms)}ms",
                FILTER_ACTIONS["DURATION_TOO_SHORT"]))

    # ---- 必需声音存在
    if requires_speech and not _speech_present(shot):
        failures.append(_r("REQUIRED_AUDIO_MISSING", "本段必需口播，但该镜头没有说话",
                           FILTER_ACTIONS["REQUIRED_AUDIO_MISSING"]))

    return HardFilterResult(ok=not failures, shot_id=str(shot.id),
                            asset_id=asset.id, failures=tuple(failures))


# ============================================================ 加权排序
@dataclass(frozen=True)
class DimensionScore:
    """单个维度的得分。``score=None`` 表示**未知**（不是 0）。"""

    score: float | None
    reason: str
    evidence: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"score": self.score, "reason": self.reason,
                "evidence": list(self.evidence)}


@dataclass(frozen=True)
class Candidate:
    """一条通过硬过滤的候选（带五维得分与依据）。"""

    shot_id: str
    asset_id: int
    start_ms: int
    end_ms: int
    variant_ids: tuple[str, ...]
    dimensions: dict[str, DimensionScore]
    total: float | None          # 已知维度加权平均（0–1）；全未知时 None
    known_weight: float          # 进了分母的权重合计
    coverage: float              # known_weight / 1.0
    insufficient_evidence: bool  # coverage < 门槛 ⇒ 不参与"最优"竞争
    #: 该镜头里有没有**观测到的**口播（``transcript_refs`` 有文本）。
    #: 用来定 §7 的 ``audio_mode``：必需口播 ⇒ 必须原声；否则没口播就静音。
    has_speech: bool = False

    @property
    def interval(self) -> tuple[int, int, int]:
        """(asset_id, start_ms, end_ms) —— 跨段去重用的**时间区间身份**。"""
        return (self.asset_id, int(self.start_ms), int(self.end_ms))

    @property
    def duration_ms(self) -> int:
        return int(self.end_ms) - int(self.start_ms)

    def as_dict(self) -> dict[str, Any]:
        return {
            "shot_id": self.shot_id, "asset_id": self.asset_id,
            "start_ms": self.start_ms, "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "variant_ids": list(self.variant_ids),
            "dimensions": {k: v.as_dict() for k, v in self.dimensions.items()},
            "total": self.total, "known_weight": round(self.known_weight, 4),
            "coverage": round(self.coverage, 4),
            "insufficient_evidence": self.insufficient_evidence,
            "has_speech": self.has_speech,
        }


def _asset_semantic_tags(asset: Asset) -> list[str]:
    """C/D 层标签（语义 + 镜头）。A/B 层是硬/信号，不参与表达匹配。"""
    tags = asset.tags or {}
    return list(tags.get("C", []) or []) + list(tags.get("D", []) or [])


def _asset_grade(asset: Asset) -> str | None:
    """E 层质量分级（S级/A级/B级/C级）；没有就返回 None（**不猜**）。"""
    for t in (asset.tags or {}).get("E", []) or []:
        if t in ("S级", "A级", "B级", "C级"):
            return t
    return None


_GRADE_SCORE = {"S级": 1.0, "A级": 0.8, "B级": 0.6, "C级": 0.4}
_SEVERITY_PENALTY = {None: 0.0, asset_index.SEV_INFO: 0.1,
                     asset_index.SEV_WARNING: 0.35, asset_index.SEV_BLOCKING: 0.7}


def _overlap_score(required: Sequence[str], present: Sequence[str]) -> tuple[float, list[str]]:
    """命中率 = |交集| / |要求|。返回 (分数, 命中标签)。"""
    req, pres = set(required), set(present)
    hit = sorted(req & pres)
    if not req:
        return 0.0, []
    return round(len(hit) / len(req), 4), hit


def score_candidate(
    db, *, shot: AssetShot, asset: Asset,
    expression_tags: Iterable[str] = (),
    composition_tags: Iterable[str] = (),
    previous_asset_id: int | None = None,
    previous_end_ms: int | None = None,
    now: datetime | None = None,
) -> Candidate:
    """五维打分（主 PRD §10）。**每个维度要么给出 0–1 与依据，要么记 None**。"""
    dims: dict[str, DimensionScore] = {}
    sem = _asset_semantic_tags(asset)

    # ---- 表达/证据匹配（0.40）—— 要求标签与素材语义标签的**命中率**。
    # 没有要求 或 素材一条语义标签都没有 ⇒ **无法判定**（None），不填 0/不填满分。
    expr_req = [t for t in expression_tags if t]
    if not expr_req:
        dims["expression_evidence"] = DimensionScore(
            None, "本段未指定表达/证据要求，无从比对", ())
    elif not sem:
        dims["expression_evidence"] = DimensionScore(
            None, "该素材没有任何语义层标签，无法判断是否匹配", ())
    else:
        s, hit = _overlap_score(expr_req, sem)
        dims["expression_evidence"] = DimensionScore(
            s, f"命中的表达标签 {hit or '无'}（要求 {expr_req}）",
            tuple(f"tag:{t}" for t in hit))

    # ---- 动作构图（0.25）—— 同为标签命中率，但落在"动作/构图"这一组要求上。
    comp_req = [t for t in composition_tags if t]
    if not comp_req:
        dims["action_composition"] = DimensionScore(
            None, "本段未指定动作/构图要求，无从比对", ())
    elif not sem:
        dims["action_composition"] = DimensionScore(
            None, "该素材没有任何语义层标签，无法判断构图是否匹配", ())
    else:
        s, hit = _overlap_score(comp_req, sem)
        dims["action_composition"] = DimensionScore(
            s, f"命中的构图标签 {hit or '无'}（要求 {comp_req}）",
            tuple(f"tag:{t}" for t in hit))

    # ---- 质量（0.20）—— 镜头质量信号（最差严重度）+ 素材 E 层分级，各占一半。
    # 两者都取不到 ⇒ None。只取到一个时用**该一个**（并如实写明另半个未知）。
    sig_summary = ((shot.quality or {}).get("summary") or {})
    worst = sig_summary.get("worst_severity")
    has_quality_fact = bool(shot.quality)
    grade = _asset_grade(asset)
    if not has_quality_fact and grade is None:
        dims["quality"] = DimensionScore(None, "既无镜头质量信号也无素材质量分级", ())
    else:
        parts: list[float] = []
        ev: list[str] = []
        if has_quality_fact:
            parts.append(max(0.0, 1.0 - _SEVERITY_PENALTY.get(worst, 0.0)))
            ev.append(f"signal:{worst or 'none'}({sig_summary.get('signal_count', 0)}条)")
        else:
            ev.append("镜头质量信号缺失（此半个维度未知）")
        if grade is not None:
            parts.append(_GRADE_SCORE[grade])
            ev.append(f"grade:{grade}")
        else:
            ev.append("素材质量分级缺失（此半个维度未知）")
        dims["quality"] = DimensionScore(round(sum(parts) / len(parts), 4),
                                         "质量由信号与分级合成", tuple(ev))

    # ---- 上下文连续性（0.10）—— 与上一段是否同素材、是否在原片里顺接。
    # 第一段没有上文 ⇒ None（没有"上一段"可比，不等于"不连续"）。
    if previous_asset_id is None:
        dims["continuity"] = DimensionScore(None, "本段是第一段，没有上文可比", ())
    elif int(asset.id) != int(previous_asset_id):
        dims["continuity"] = DimensionScore(
            0.0, f"与上一段不同素材（上段 asset {previous_asset_id}）",
            (f"asset:{asset.id}", f"prev_asset:{previous_asset_id}"))
    else:
        s = 1.0
        ev = [f"asset:{asset.id}", "与上一段同素材"]
        if previous_end_ms is not None:
            gap = abs(int(shot.start_ms) - int(previous_end_ms))
            if gap <= 100:
                ev.append(f"原片顺接（间隔 {gap}ms）")
            else:
                s = 0.5
                ev.append(f"同素材但不顺接（间隔 {gap}ms）")
        dims["continuity"] = DimensionScore(s, "上下文连续性", tuple(ev))

    # ---- 新鲜度（0.05）—— 距今越近越高；没有时间事实 ⇒ None。
    ref_time = getattr(asset, "shot_at", None) or getattr(asset, "upload_time", None)
    if ref_time is None:
        dims["freshness"] = DimensionScore(None, "素材没有拍摄/上传时间，无法判断新鲜度", ())
    else:
        base = now or datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            age_days = max(0.0, (base - ref_time).total_seconds() / 86400.0)
        except TypeError:            # 一个带时区一个不带 —— 如实记未知，别硬算
            age_days = None
        if age_days is None:
            dims["freshness"] = DimensionScore(None, "时间字段时区口径不可比，判不了", ())
        else:
            # 30 天内线性衰减到 0；再旧也不给负分。（首版操作口径，非统计结论）
            s = round(max(0.0, 1.0 - age_days / 30.0), 4)
            dims["freshness"] = DimensionScore(s, f"距今天数 {round(age_days, 2)}", ())

    known_weight = round(sum(WEIGHTS[k] for k, v in dims.items() if v.score is not None), 4)
    total: float | None = None
    if known_weight > 0:
        total = round(sum(WEIGHTS[k] * v.score for k, v in dims.items()
                          if v.score is not None) / known_weight, 4)
    coverage = round(known_weight / sum(WEIGHTS.values()), 4)

    return Candidate(
        shot_id=str(shot.id), asset_id=int(asset.id),
        start_ms=int(shot.start_ms), end_ms=int(shot.end_ms),
        variant_ids=tuple(shot.variant_ids or []), dimensions=dims,
        total=total, known_weight=known_weight, coverage=coverage,
        insufficient_evidence=coverage < MIN_SELECTION_COVERAGE,
        has_speech=_speech_present(shot),
    )


# ============================================================ 组合：前三候选 + 去重 + 补拍
@dataclass(frozen=True)
class SegmentSelection:
    """一个段落的选材结果。"""

    section_id: str
    required: bool
    candidates: tuple[Candidate, ...]      # ≤3，按"可用性"排好序
    chosen: Candidate | None
    rejected: tuple[HardFilterResult, ...]  # 被硬过滤挡下的（**带原因**）
    missing: dict[str, Any] | None          # 该段缺镜头时的**补拍清单**条目
    excluded_used: tuple[str, ...] = ()     # 因跨段去重被移出候选的镜头 id

    def as_dict(self) -> dict[str, Any]:
        return {
            "section_id": self.section_id, "required": self.required,
            "candidates": [c.as_dict() for c in self.candidates],
            "chosen": self.chosen.as_dict() if self.chosen else None,
            "rejected": [r.as_dict() for r in self.rejected],
            "rejected_count": len(self.rejected),
            "missing": self.missing,
            "excluded_used": list(self.excluded_used),
        }


@dataclass(frozen=True)
class PlanSelection:
    """整条计划的选材结果（跨段去重 + 缺口汇总）。"""

    segments: tuple[SegmentSelection, ...]
    missing_sections: tuple[dict[str, Any], ...]
    used_intervals: tuple[tuple[int, int, int], ...]
    seed: int | None
    input_version: str
    explored: tuple[str, ...] = ()          # 因随机探索而被改选的段落

    def as_dict(self) -> dict[str, Any]:
        return {
            "segments": [s.as_dict() for s in self.segments],
            "missing_sections": [dict(m) for m in self.missing_sections],
            "used_intervals": [list(u) for u in self.used_intervals],
            "seed": self.seed, "input_version": self.input_version,
            "explored": list(self.explored),
        }


def _sort_key(c: Candidate) -> tuple:
    """排序键：**证据充分者优先**，再比总分，最后用 shot_id 稳定兜底。

    ⚠️ 第一顺位是"证据够不够"而不是分数本身 —— 这就是「未知项不伪造高分」的落点：
    一个只答得出「新鲜度」的候选即便重归一到 1.0，也排不到证据充分的候选前面。
    """
    return (1 if c.insufficient_evidence else 0,
            -(c.total if c.total is not None else -1.0),
            -c.coverage,
            c.shot_id)


def compute_input_version(shots: Iterable[AssetShot], *, brief_version: str = "") -> str:
    """输入版本的指纹（原文「记录…输入版本，可重现」）。

    把参与选材的**每条镜头的时间与状态**与任务书版本一起哈希 —— 任何一条被改过
    （区间/状态/规格），版本就变，于是"同一 seed 为什么这次结果不同"可解释。
    """
    payload = {
        "brief_version": brief_version,
        "shots": sorted(
            [{"id": str(s.id), "a": int(s.start_ms), "e": int(s.end_ms),
              "st": s.status, "v": sorted(v for v in (s.variant_ids or []) if v)}
             for s in shots],
            key=lambda x: x["id"]),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def select_candidates(
    db, *, section_id: str, shots: Sequence[AssetShot],
    required_variant_ids: Iterable[str] = (),
    required_duration_ms: int | None = None,
    requires_speech: bool = False,
    expression_tags: Iterable[str] = (),
    composition_tags: Iterable[str] = (),
    required: bool = True,
    previous_asset_id: int | None = None,
    previous_end_ms: int | None = None,
    used_intervals: Iterable[tuple[int, int, int]] = (),
    limit: int = MAX_CANDIDATES_PER_SEGMENT,
    check_file: bool = True,
    now: datetime | None = None,
) -> SegmentSelection:
    """一段的**硬过滤 → 排序 → 前三候选 → 默认最优**。"""
    used = {tuple(u) for u in used_intervals}
    rejected: list[HardFilterResult] = []
    passed: list[Candidate] = []
    excluded_used: list[str] = []

    for shot in shots:
        asset = db.get(Asset, shot.asset_id)
        fr = hard_filter(db, shot=shot, asset=asset,
                         required_variant_ids=required_variant_ids,
                         required_duration_ms=required_duration_ms,
                         requires_speech=requires_speech, check_file=check_file)
        if not fr.ok:
            rejected.append(fr)
            continue
        assert asset is not None
        cand = score_candidate(db, shot=shot, asset=asset,
                               expression_tags=expression_tags,
                               composition_tags=composition_tags,
                               previous_asset_id=previous_asset_id,
                               previous_end_ms=previous_end_ms, now=now)
        if cand.interval in used:
            excluded_used.append(cand.shot_id)   # 跨段不重复同一时间区间
            continue
        passed.append(cand)

    passed.sort(key=_sort_key)
    candidates = tuple(passed[:limit])
    chosen = candidates[0] if candidates else None

    missing = None
    if chosen is None and required:
        # 补拍清单：**只针对必拍段**，且指明缺口（不拿错商品/参考视频补位）。
        missing = {
            "section_id": section_id,
            "reason": "该必拍段没有任何通过硬过滤的镜头",
            "required_variant_ids": [v for v in required_variant_ids if v],
            "required_duration_ms": required_duration_ms,
            "requires_speech": bool(requires_speech),
            "candidates_seen": len(shots),
            "rejected_by": sorted({c for r in rejected for c in r.codes}),
            "reshoot_hint": f"补拍「{section_id}」段素材" + (
                "（需含目标规格画面）" if any(required_variant_ids) else "")
            + ("（需有人声口播）" if requires_speech else ""),
        }

    return SegmentSelection(
        section_id=section_id, required=required, candidates=candidates,
        chosen=chosen, rejected=tuple(rejected), missing=missing,
        excluded_used=tuple(excluded_used))


def select_plan(
    db, *, sections: Sequence[dict[str, Any]], shots: Sequence[AssetShot],
    brief_version: str = "", seed: int | None = None,
    explore_probability: float = 0.0,
    check_file: bool = True, now: datetime | None = None,
) -> PlanSelection:
    """整条计划选材：按段落顺序，**跨段不重复同一时间区间**，缺必拍段出补拍清单。

    ``sections`` 每项支持这些键：``section_id``（必填）、``required``、
    ``required_variant_ids``、``required_duration_ms``、``requires_speech``、
    ``expression_tags``、``composition_tags``。

    ``explore_probability`` 默认 0（**默认确定性**）。>0 时用 ``random.Random(seed)``
    抽样，且**只在硬过滤通过池内**抽 —— 原文「随机探索不能绕过硬过滤」。
    同一 ``seed`` + 同一 ``input_version`` ⇒ 结果可重现。
    """
    if not 0.0 <= explore_probability <= 1.0:
        raise ValueError("explore_probability 必须在 [0, 1] 内")

    rng = random.Random(seed)
    used: list[tuple[int, int, int]] = []
    segs: list[SegmentSelection] = []
    missing: list[dict[str, Any]] = []
    explored: list[str] = []
    prev_asset_id: int | None = None
    prev_end: int | None = None

    for spec in sections:
        sid = str(spec.get("section_id") or spec.get("section") or "主体")
        sel = select_candidates(
            db, section_id=sid, shots=shots,
            required_variant_ids=spec.get("required_variant_ids") or (),
            required_duration_ms=spec.get("required_duration_ms"),
            requires_speech=bool(spec.get("requires_speech")),
            expression_tags=spec.get("expression_tags") or (),
            composition_tags=spec.get("composition_tags") or (),
            required=bool(spec.get("required", True)),
            previous_asset_id=prev_asset_id, previous_end_ms=prev_end,
            used_intervals=used, check_file=check_file, now=now)

        # ---- 探索（可选，默认关）：**只在通过池里**取一条非最优的替换之。
        chosen = sel.chosen
        cands = list(sel.candidates)
        if explore_probability > 0 and len(cands) > 1 and rng.random() < explore_probability:
            alt = rng.choice(cands)          # cands 已全部通过硬过滤
            if alt.shot_id != (chosen.shot_id if chosen else None):
                explored.append(sid)
                chosen = alt

        # 候选列表按"最终是否被选"重排，让界面第一张就是默认方案
        if chosen is not None and cands and cands[0].shot_id != chosen.shot_id:
            cands = [chosen] + [c for c in cands if c.shot_id != chosen.shot_id]

        sel = SegmentSelection(
            section_id=sid, required=sel.required, candidates=tuple(cands),
            chosen=chosen, rejected=sel.rejected, missing=sel.missing,
            excluded_used=sel.excluded_used)
        segs.append(sel)

        if chosen is not None:
            used.append(chosen.interval)
            prev_asset_id, prev_end = chosen.asset_id, chosen.end_ms
        if sel.missing:
            missing.append(sel.missing)

    return PlanSelection(
        segments=tuple(segs), missing_sections=tuple(missing),
        used_intervals=tuple(used), seed=seed,
        input_version=compute_input_version(shots, brief_version=brief_version),
        explored=tuple(explored))


def load_candidate_shots(db, *, variant_ids: Iterable[str] = ()) -> list[AssetShot]:
    """取参与选材的镜头池。

    ⚠️ **不在 SQL 里按权利/就绪预筛** —— 那会把"被挡下的原因"丢掉，
    于是界面无法回答"它为什么没进候选"。硬过滤由 ``hard_filter`` 逐条判定并留痕。
    """
    return (db.query(AssetShot)
            .order_by(AssetShot.asset_id.asc(), AssetShot.start_ms.asc(),
                      AssetShot.id.asc())
            .all())


__all__ = [
    "Candidate",
    "DIMENSION_LABELS",
    "DimensionScore",
    "FILTER_ACTIONS",
    "HardFilterResult",
    "MAX_CANDIDATES_PER_SEGMENT",
    "MIN_SELECTION_COVERAGE",
    "PlanSelection",
    "SegmentSelection",
    "WEIGHTS",
    "compute_input_version",
    "hard_filter",
    "load_candidate_shots",
    "score_candidate",
    "select_candidates",
    "select_plan",
]
