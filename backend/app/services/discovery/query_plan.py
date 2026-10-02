"""查询计划生成（主 PRD §6 D-02；验收 T13 的"最多 10 查询"）。

规则原文
--------
- 查询种子来自：快照中的**商品名称**、**品类同义词**、**店主风格**，
  以及**拍摄可表达的问题**。
- **去除店铺名、流水号和不相关营销词**；**保留来源与生成原因**。
- **价格只在用户明确使用时**作可选筛选。
- **黑名单品类不能自动加入计划**。
- 默认每轮**最多 10 个查询**、每查询 30 个候选。
- 任务优先级：已明确的生产商品 > 用户点选的验证商品 > 品类探索。
- 同一轮"综合排序"与"近期结果"各分配一部分预算，**默认各 50%**，
  记录实际可用能力；**来源不支持排序时标明不可用，不伪造排序**。

一条容易被忽略的要求
--------------------
"保留来源与生成原因"意味着**每个查询都要能回答"你为什么搜这个"**。
所以本模块产出的不是字符串列表，而是带 ``origin`` 与 ``reason`` 的 ``Query``；
被丢弃的种子同样留痕（``dropped``），否则无从解释"某商品为什么没进计划"。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

from .quota import MAX_QUERIES, PER_QUERY_LIMIT, SourcePriority


class SeedOrigin(str, Enum):
    """种子来源（D-02 列举的四类）。"""

    PRODUCT_NAME = "PRODUCT_NAME"
    CATEGORY_SYNONYM = "CATEGORY_SYNONYM"
    OWNER_STYLE = "OWNER_STYLE"
    SHOOTABLE_PROBLEM = "SHOOTABLE_PROBLEM"


class DropReason(str, Enum):
    """种子被丢弃的原因。丢弃要可见，不能悄悄少搜。"""

    SHOP_NAME = "SHOP_NAME"  # 店铺名
    SERIAL_NUMBER = "SERIAL_NUMBER"  # 流水号 / 货号
    MARKETING_TERM = "MARKETING_TERM"  # 不相关营销词
    BLACKLISTED_CATEGORY = "BLACKLISTED_CATEGORY"  # 黑名单品类
    EMPTY_AFTER_CLEAN = "EMPTY_AFTER_CLEAN"  # 清洗后为空
    DUPLICATE_QUERY = "DUPLICATE_QUERY"  # 与已有查询重复
    OVER_BUDGET = "OVER_BUDGET"  # 超出 10 查询预算


#: 默认营销词表。店主可覆盖（不是硬编码真理，是可维护的默认值）。
DEFAULT_MARKETING_TERMS: tuple[str, ...] = (
    "包邮", "秒杀", "限时", "爆款", "正品", "旗舰店", "官方旗舰", "特价",
    "清仓", "新款", "热卖", "一件代发", "批发", "厂家直销", "拍一发三",
    "买一送一", "清仓处理", "亏本冲量", "工厂直供",
)

#: 流水号 / 货号形态
_SERIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b[A-Z]{1,4}\d{4,}\b"),  # A1234 / SKU12345
    re.compile(r"\b\d{6,}\b"),  # 纯长数字
    re.compile(r"[（(]\s*(?:货号|型号|编码|SKU)\s*[:：]?\s*[A-Za-z0-9-]+\s*[)）]"),
)

#: 同一轮"综合排序"与"近期结果"的预算比例（D-02 默认各 50%）
SORT_BUDGET_SPLIT: float = 0.5


@dataclass
class Query:
    text: str
    origin: SeedOrigin
    reason: str
    priority: SourcePriority = SourcePriority.CATEGORY_EXPLORE
    #: 价格筛选默认关闭，只有店主明确要求时才开（D-02）
    use_price_filter: bool = False
    price_range: tuple[float, float] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "origin": self.origin.value,
            "reason": self.reason,
            "priority": int(self.priority),
            "use_price_filter": self.use_price_filter,
            "price_range": list(self.price_range) if self.price_range else None,
        }


@dataclass
class Dropped:
    raw: str
    reason: DropReason
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"raw": self.raw, "reason": self.reason.value, "detail": self.detail}


@dataclass
class Budget:
    """本轮的资源预算（D-02）。上限是预算，不是必须凑足。"""

    max_queries: int = MAX_QUERIES
    per_query_limit: int = PER_QUERY_LIMIT
    deep_dive_limit: int = 10
    #: 排序能力是否可用；不可用时**标不可用**，不伪造排序
    sort_available: bool = True
    sort_budget_split: float = SORT_BUDGET_SPLIT

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_queries": self.max_queries,
            "per_query_limit": self.per_query_limit,
            "deep_dive_limit": self.deep_dive_limit,
            "sort_available": self.sort_available,
            "sort_budget_split": self.sort_budget_split,
            "sort_note": None
            if self.sort_available
            else "来源不支持排序，本轮不做「综合排序」分配（不伪造排序）",
        }


@dataclass
class QueryPlan:
    queries: list[Query] = field(default_factory=list)
    dropped: list[Dropped] = field(default_factory=list)
    budget: Budget = field(default_factory=Budget)
    notes: list[str] = field(default_factory=list)

    @property
    def total_candidate_budget(self) -> int:
        return len(self.queries) * self.budget.per_query_limit

    def as_dict(self) -> dict[str, Any]:
        return {
            "queries": [q.as_dict() for q in self.queries],
            "dropped": [d.as_dict() for d in self.dropped],
            "budget": self.budget.as_dict(),
            "total_candidate_budget": self.total_candidate_budget,
            "notes": list(self.notes),
        }


def clean_seed(text: str, *, shop_names: Sequence[str] = ()) -> tuple[str, DropReason | None]:
    """清洗单个种子，返回 ``(清洗后文本, 丢弃原因)``。

    只做**去除**（店铺名 / 流水号 / 营销词），不做同义词替换 ——
    同义词扩展是 ``expand_synonyms`` 的职责，两者混在一起就说不清
    "这条查询到底是原文还是扩写"。
    """
    if not text or not text.strip():
        return "", DropReason.EMPTY_AFTER_CLEAN
    cleaned = text.strip()

    for shop in shop_names:
        if shop and shop in cleaned:
            return "", DropReason.SHOP_NAME

    for pattern in _SERIAL_PATTERNS:
        if pattern.search(cleaned):
            return "", DropReason.SERIAL_NUMBER

    hit = [t for t in DEFAULT_MARKETING_TERMS if t in cleaned]
    if hit:
        return "", DropReason.MARKETING_TERM

    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return "", DropReason.EMPTY_AFTER_CLEAN
    return cleaned, None


def build_plan(
    *,
    product_names: Iterable[str] = (),
    category_synonyms: Iterable[str] = (),
    owner_styles: Iterable[str] = (),
    shootable_problems: Iterable[str] = (),
    shop_names: Sequence[str] = (),
    blacklisted_categories: Sequence[str] = (),
    product_category_of: Mapping[str, str] | None = None,
    owner_picked: Iterable[str] = (),
    budget: Budget | None = None,
) -> QueryPlan:
    """按优先级组装查询计划。

    上限是**预算**：候选不够就少生成，不去填空查询。
    """
    b = budget or Budget()
    plan = QueryPlan(budget=b)
    product_category_of = dict(product_category_of or {})
    secrets_seen: set[str] = set()

    def add(raw: str, origin: SeedOrigin, priority: SourcePriority, why: str,
            category: str | None = None) -> None:
        cleaned, drop = clean_seed(raw, shop_names=shop_names)
        if drop is not None:
            plan.dropped.append(Dropped(raw=raw, reason=drop))
            return
        if category and category in set(blacklisted_categories):
            plan.dropped.append(
                Dropped(raw=raw, reason=DropReason.BLACKLISTED_CATEGORY,
                        detail=f"品类 {category} 在黑名单内，不自动加入计划")
            )
            return
        key = cleaned.lower()
        if key in secrets_seen:
            plan.dropped.append(
                Dropped(raw=raw, reason=DropReason.DUPLICATE_QUERY, detail=f"重复：{cleaned}")
            )
            return
        if len(plan.queries) >= b.max_queries:
            plan.dropped.append(
                Dropped(raw=raw, reason=DropReason.OVER_BUDGET,
                        detail=f"已达每轮 {b.max_queries} 查询上限")
            )
            return
        secrets_seen.add(key)
        plan.queries.append(
            Query(text=cleaned, origin=origin, reason=why, priority=priority)
        )

    picked = set(owner_picked)
    # ① 已明确的生产商品（最高优先级）
    for name in product_names:
        pri = SourcePriority.OWNER_PICKED if name in picked else SourcePriority.PRODUCTION_PRODUCT
        why = "已明确的生产商品" if pri is SourcePriority.PRODUCTION_PRODUCT else "店主点选的验证商品"
        add(name, SeedOrigin.PRODUCT_NAME, pri, why,
            category=product_category_of.get(name))
    # ② 品类同义词
    for syn in category_synonyms:
        add(syn, SeedOrigin.CATEGORY_SYNONYM, SourcePriority.CATEGORY_EXPLORE, "品类同义词扩展")
    # ③ 店主风格
    for style in owner_styles:
        add(style, SeedOrigin.OWNER_STYLE, SourcePriority.CATEGORY_EXPLORE, "店主风格")
    # ④ 拍摄可表达的问题
    for prob in shootable_problems:
        add(prob, SeedOrigin.SHOOTABLE_PROBLEM, SourcePriority.CATEGORY_EXPLORE,
            "拍摄可表达的问题")

    if not b.sort_available:
        plan.notes.append("来源不支持排序：本轮不分配「综合排序」预算，且不伪造排序结果")
    plan.notes.append(
        f"预算：{b.max_queries} 查询 × {b.per_query_limit} 候选 = 最多 "
        f"{plan.total_candidate_budget} 条候选；深拆上限 {b.deep_dive_limit} 条"
    )
    plan.notes.append(
        "搜索结果的采样偏差须持续保留在分析报告中（不因单轮结果下市场结论）"
    )
    return plan


def expand_synonyms(category: str, synonyms: Mapping[str, Sequence[str]]) -> list[str]:
    """品类同义词展开。未知品类返回空列表（**不猜测**）。"""
    return list(synonyms.get(category, ()))


__all__ = [
    "Budget",
    "DEFAULT_MARKETING_TERMS",
    "DropReason",
    "Dropped",
    "Query",
    "QueryPlan",
    "SORT_BUDGET_SPLIT",
    "SeedOrigin",
    "build_plan",
    "clean_seed",
    "expand_synonyms",
]
