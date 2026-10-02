"""业务适配分与证据覆盖率（主 PRD §6 D-03；验收 T14）。

计分规则（原文照录）
--------------------
业务适配分 0–100，五个维度各有**上限**与**档位**：

| 维度 | 上限 | 档位 |
|---|---|---|
| 品类关系 `category_relation` | 30 | 0 / 15 / 30（无关 / 相邻 / 同类）|
| 受众与风格 `audience_style` | 20 | 0 / 10 / 20 |
| 内容形式 `content_form` | 20 | 0 / 10 / 20 |
| 问题可迁移 `problem_transferable` | 20 | 0 / 10 / 20 |
| 资源可复现 `resource_reproducible` | 10 | 0 / 5 / 10 |

两条不可妥协的规则
------------------
1. **未知项为 ``null``，不填 0**（"不填 0 混淆未知与差"）。缺字段不补零。
2. **页面必须同时显示分数与覆盖率**（T14）。只有归一化分没有覆盖率，
   就会把一个"只看到一项且恰好满分"的样本误当成高置信候选。

因此本模块输出的是**一对数**：

- ``normalized``：按**已知维度**满分归一化后的适配分（0–100）。只要已知维度
  全满，无论已知几项都是 100 —— 它回答"在看到的范围内有多匹配"。
- ``coverage``：已知维度上限之和 ÷ 100（0–100）。它回答"这个判断有多少证据支撑"。

T14 的两个样例正是用来说明这一点：样本甲归一化 100 / 覆盖 70%；
样本乙归一化也是 100，但覆盖只有 30% —— **覆盖不足就不能进优先池**。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping

#: 五个维度的满分（合计 100）
DIMENSION_MAX: dict[str, int] = {
    "category_relation": 30,
    "audience_style": 20,
    "content_form": 20,
    "problem_transferable": 20,
    "resource_reproducible": 10,
}

#: 合计上限，用于算覆盖率
TOTAL_MAX: int = sum(DIMENSION_MAX.values())
assert TOTAL_MAX == 100, "维度上限合计必须为 100，否则覆盖率口径会错"

#: 每个维度被允许的档位（防止实现里悄悄引入中间值）
DIMENSION_LEVELS: dict[str, tuple[int, ...]] = {
    "category_relation": (0, 15, 30),
    "audience_style": (0, 10, 20),
    "content_form": (0, 10, 20),
    "problem_transferable": (0, 10, 20),
    "resource_reproducible": (0, 5, 10),
}

#: 品类关系的档位语义（D-03：无关 / 相邻 / 同类）
CATEGORY_RELATIONS: tuple[str, ...] = ("UNRELATED", "ADJACENT", "SAME")

#: 自动深拆的准入线（D-03：已知覆盖率 ≥ 60%）
MIN_AUTO_DEEP_COVERAGE: float = 60.0
#: 适配优先线（D-03：归一化 ≥ 70 优先）
PRIORITY_THRESHOLD: float = 70.0
#: 探索区间下界（D-03：60–69 作为探索）
EXPLORE_THRESHOLD: float = 60.0

#: 内容形式是否与已有形式冲突（D-03 硬条件之一：形式不冲突）
FORM_CONFLICT = "CONFLICT"


class Tier(str, Enum):
    """适配分层。用于 D-03 的"进不进自动深拆"。"""

    PRIORITY = "PRIORITY"  # ≥70 且覆盖达标 —— 优先深拆
    EXPLORE = "EXPLORE"  # 60–69 且覆盖达标 —— 作为探索
    LOW = "LOW"  # 覆盖达标但 <60 —— 不自动深拆
    INSUFFICIENT_COVERAGE = "INSUFFICIENT_COVERAGE"  # 覆盖不足 —— 不能自动深拆


class ScoreStage(str, Enum):
    """D-03："粗筛只据元数据作暂定分，深拆后复评"。"""

    COARSE = "COARSE"  # 仅据元数据的暂定分
    REEVALUATED = "REEVALUATED"  # 深拆后的复评


@dataclass
class DimensionScore:
    """单个维度的得分。``score is None`` 表示**未知**（不是 0）。"""

    score: int | None = None
    reason: str | None = None
    evidence: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.score is not None and self.score < 0:
            raise ValueError(f"维度得分不能为负：{self.score}")


@dataclass
class AdaptationScore:
    """一次适配评估的完整结果。"""

    dimensions: dict[str, DimensionScore] = field(default_factory=dict)
    stage: ScoreStage = ScoreStage.COARSE
    #: 服务端算出的两个数，不允许调用方自行覆盖（避免口径漂移）
    normalized: float | None = None
    coverage: float = 0.0
    known_max: int = 0
    unknown_dimensions: list[str] = field(default_factory=list)
    tier: Tier = Tier.INSUFFICIENT_COVERAGE

    def as_dict(self) -> dict[str, Any]:
        return {
            "dimensions": {
                k: {
                    "score": v.score,
                    "max": DIMENSION_MAX.get(k),
                    "reason": v.reason,
                    "evidence": list(v.evidence),
                }
                for k, v in self.dimensions.items()
            },
            "normalized": self.normalized,
            "coverage": self.coverage,
            "known_max": self.known_max,
            "unknown_dimensions": list(self.unknown_dimensions),
            "tier": self.tier.value,
            "stage": self.stage.value,
        }


def _validate(dimension: str, score: int) -> None:
    levels = DIMENSION_LEVELS.get(dimension)
    if levels is None:
        raise KeyError(f"未知适配维度：{dimension!r}")
    if score not in levels:
        raise ValueError(
            f"维度 {dimension} 的取值 {score} 不在允许档位 {levels} 内"
        )


def compute_adaptation(
    scores: Mapping[str, int | None | DimensionScore],
    *,
    stage: ScoreStage = ScoreStage.COARSE,
) -> AdaptationScore:
    """按已知维度归一化，并算出证据覆盖率。

    ``scores`` 里值为 ``None`` 的维度视为**未知**，既不进分子也不进分母。
    全未知时 ``normalized`` 为 ``None``、``coverage`` 为 0。
    """
    dims: dict[str, DimensionScore] = {}
    known_sum = 0
    known_max = 0
    unknown: list[str] = []

    for name in DIMENSION_MAX:
        raw = scores.get(name)
        if isinstance(raw, DimensionScore):
            ds = raw
        else:
            ds = DimensionScore(score=raw)  # type: ignore[arg-type]

        dims[name] = ds
        if ds.score is None:
            unknown.append(name)
            continue
        _validate(name, ds.score)
        known_sum += ds.score
        known_max += DIMENSION_MAX[name]

    normalized: float | None = None
    if known_max > 0:
        normalized = round(known_sum / known_max * 100, 2)
    coverage = round(known_max / TOTAL_MAX * 100, 2)

    return AdaptationScore(
        dimensions=dims,
        stage=stage,
        normalized=normalized,
        coverage=coverage,
        known_max=known_max,
        unknown_dimensions=unknown,
        tier=classify_tier(normalized, coverage),
    )


def classify_tier(normalized: float | None, coverage: float) -> Tier:
    """D-03 的准入判定。

    顺序很重要：**先看覆盖率，再看分数**。覆盖率不足时，哪怕归一化是 100
    也不能进优先池（T14 的样本乙就是这一情形）。
    """
    if normalized is None or coverage < MIN_AUTO_DEEP_COVERAGE:
        return Tier.INSUFFICIENT_COVERAGE
    if normalized >= PRIORITY_THRESHOLD:
        return Tier.PRIORITY
    if normalized >= EXPLORE_THRESHOLD:
        return Tier.EXPLORE
    return Tier.LOW


def hard_conditions(
    *,
    has_valid_identity: bool,
    in_business_scope: bool,
    is_duplicate: bool,
    content_form: str | None,
) -> tuple[bool, list[str]]:
    """D-03 的四个硬条件。返回 ``(是否通过, 未通过原因列表)``。

    硬条件先于打分：不通过就不必算分，避免"分很高但根本不该进池"。
    注意"非明确不适合的内容形式"——形式**未知**时不因此拒绝（未知≠不适合）。
    """
    reasons: list[str] = []
    if not has_valid_identity:
        reasons.append("NO_VALID_IDENTITY")
    if not in_business_scope:
        reasons.append("OUT_OF_SCOPE")
    if is_duplicate:
        reasons.append("DUPLICATE")
    if content_form == FORM_CONFLICT:
        reasons.append("FORM_CONFLICT")
    return (not reasons), reasons


def covers_enough_to_auto_deepen(score: AdaptationScore) -> bool:
    """能否自动进入深拆（D-03：已知覆盖率 ≥60%）。"""
    return score.coverage >= MIN_AUTO_DEEP_COVERAGE


def explain(score: AdaptationScore) -> list[str]:
    """给界面用的"为什么推荐 / 缺哪些证据"（D-03、实施手册 P3.2）。

    输出**分开**陈述：已知维度的理由，与尚缺的维度。不合并成单一"爆款概率"。
    """
    lines: list[str] = []
    for name, ds in score.dimensions.items():
        if ds.score is None:
            continue
        reason = ds.reason or "未填写理由"
        lines.append(f"{name}={ds.score}/{DIMENSION_MAX[name]}：{reason}")
    for name in score.unknown_dimensions:
        lines.append(f"{name}=未知（缺证据，未按 0 计）")
    if score.unknown_dimensions:
        lines.append(f"证据覆盖率 {score.coverage}%，缺 {len(score.unknown_dimensions)} 个维度")
    return lines


def summarize_dimensions(dims: Iterable[str]) -> list[str]:
    """把维度名整理成稳定顺序的列表（便于测试与界面一致）。"""
    return [d for d in DIMENSION_MAX if d in set(dims)]
