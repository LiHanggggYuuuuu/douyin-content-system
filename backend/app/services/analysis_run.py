# -*- coding: utf-8 -*-
"""P8.1 分析运行 —— **程序算数，模型只解释**（PRD §12 L-01/L-02；契约 §3；验收 T31）。

这个模块存在的理由，是把一句话变成可执行的约束：

    L-01 原文：「程序先形成**冻结分析数据集**、去重、窗口选择、指标计算和分组；
    模型**只引用已提供的结果解释，不重新心算或补缺失数据**。」

所以本模块被**刻意切成两半**，两半之间的接口只有一个方向：

    freeze_dataset()  →  compute_stats()   ←（确定性，可复算，全部在这里）
                              ↓  stats（只读）
                      explain_run()        ←（模型在这里，只能引用，不能算）

模型那一半拿到的只有 ``stats`` 的 JSON，**拿不到数据库会话、拿不到快照表**。
这样"模型自己算一遍"在结构上就不可能发生 —— 不是靠提示词求它别算。

三条与本次验收直接对应的落地
------------------------------
1. **n < 5 只有观察、n ≥ 5 也只是候选**（L-02）：判定值的枚举里**没有** ``SIGNIFICANT``
   （见 ``models.ANALYSIS_VERDICTS``），连"显著"这个词都写不进去。
2. **不可比样本不混算**（T31）：按 ``cohort_rule`` 的维度**分组**，非主要组的样本
   进 ``exclusions`` 并写明 ``NOT_COMPARABLE`` 与它实际属于哪一组 ——
   **原因可见**，而且数据没被丢掉（它自己的那组统计仍在 ``stats.groups`` 里）。
3. **缺原始分子分母则不汇总成加权率**（L-02）：任何一条样本缺分子或分母，
   该率指标就**不出加权值**，只报"有效样本数 + 缺什么"。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Sequence

from sqlalchemy.orm import Session

from .. import models
from . import metric_snapshot as MS

#: 规则版本。规则改了要能看出来 —— 旧运行**不因规则升级被重新解释**。
ANALYSIS_VERSION = "p8.1.analysis.1"

# ================================================================ 剔除原因码
#: 发布没有 ``published_at`` ⇒ 窗口无从计算（不猜）。
EX_NO_PUBLISHED_AT = "NO_PUBLISHED_AT"
#: 目标窗口内没有快照（§8「不插值」）。
EX_MISSING_WINDOW = "MISSING_WINDOW"
#: 同刻多来源且未配置优先级、数值冲突 ⇒ 待核对，**不自动覆盖**（§8）。
EX_AMBIGUOUS_WINDOW = "AMBIGUOUS_WINDOW"
#: ``scope=publication`` 却没有 ``publication_id``。
EX_NO_PUBLICATION = "NO_PUBLICATION"
#: 非 publication 范围的行（店铺/账号/商品级）⇒ 不进视频口径汇总。
EX_SCOPE_NOT_PUBLICATION = "SCOPE_NOT_PUBLICATION"
#: 与主要分组在必需维度上不一致 ⇒ **不混算**（T31）。
EX_NOT_COMPARABLE = "NOT_COMPARABLE"

#: 把 ``metric_snapshot.select_window_snapshot`` 的状态映射成本模块的原因码。
#: ⚠️ 只做映射，不改写选择逻辑 —— 窗口选择必须与 T27/T29 **同一份代码**，否则数字分叉。
_STATUS_TO_REASON = {
    MS.MISSING: EX_MISSING_WINDOW,
    MS.AMBIGUOUS: EX_AMBIGUOUS_WINDOW,
    "SOURCE_CONFLICT": EX_AMBIGUOUS_WINDOW,
}

# ================================================================ 可比性维度
#: 可作为"必须相同"的维度 → 取值的函数（值必须可规范化，用于分组与哈希）。
#: ⚠️ ``product_mapping`` 按**整份映射归一化后比较**：契约没规定它内部的键名，
#: 假设 ``product_id`` 之类会引入一个并不存在的约定。代价是"同一商品但映射多了一个键"
#: 会被判成不同组 —— 这是**保守方向**（宁可降为观察，也不混算）。
DIM_SOURCES: dict[str, Callable[[dict], Any]] = {
    "account_id": lambda r: r.get("account_id"),
    "traffic_type": lambda r: r.get("traffic_type"),
    "product_mapping": lambda r: r.get("product_mapping"),
    "definition_version": lambda r: r.get("definition_version"),
    "aggregation": lambda r: r.get("aggregation"),
    "source": lambda r: r.get("source"),
    "price_context": lambda r: r.get("price_context"),
}

#: 默认"必须相同"的维度：L-02 首版比较条件里的同商品/同账号/同流量类型，
#: 外加**同口径**（T31「同口径成熟发布」；口径不同不是"不可比"，是"不该在同一张表里比"）。
DEFAULT_REQUIRE_SAME: tuple[str, ...] = (
    "product_mapping", "account_id", "traffic_type",
    "definition_version", "aggregation",
)
#: 默认"只展示差异、不据此剔除"的维度（L-02「价格、优惠、库存和主要卖点版本要展示差异」）。
DEFAULT_DISPLAY_DIFFERENCES: tuple[str, ...] = ("price_context",)

#: 样本充分性闸门（L-02 逐字：5）。
MIN_ACTION_CANDIDATE_N = 5
#: §14：n 不足 20 不用于"高互动候选"标签。
MIN_PERCENTILE_LABEL_N = 20
#: §14：percentile ≥ 80 可贴"高互动候选"。
PERCENTILE_LABEL_THRESHOLD = 80.0

#: 计数/金额类指标（报中位数、范围、总量、有效样本数）。
COUNT_METRICS: tuple[str, ...] = tuple(models.SNAPSHOT_COUNT_COLUMNS) + \
    tuple(models.SNAPSHOT_MONEY_COLUMNS)
#: 率指标：名字 → (分子列, 分母列)。L-02「率指标同时显示总分子/总分母」。
RATE_METRICS: dict[str, tuple[str, str]] = {
    "like_play_ratio": ("likes", "plays"),
    "product_click_rate": ("product_clicks", "product_impressions"),
    "order_conversion": ("paid_orders", "product_clicks"),
}
#: 值型比率列（已是 0–1 的值，**没有原始分子分母**）⇒ 只报中位数/范围，
#: **不合成加权率**（L-02「缺原始分子分母则不汇总成加权率」）。
VALUE_ONLY_RATE_METRICS: tuple[str, ...] = tuple(models.SNAPSHOT_RATE_COLUMNS)

#: T31「不从点赞推断销量或因果」的**词法护栏**。⚠️ 这是护栏不是证明：
#: 它抓不住所有写法（换句话就绕过了），但能抓住最常见的越权表述，
#: 并**如实记进 model_output.audit**，让人看得见。真正的边界靠提示词 + 人工复核。
FORBIDDEN_CLAIM_PATTERNS: tuple[tuple[str, str], ...] = (
    ("统计显著", "不得称统计显著（L-02）"),
    ("显著", "不得称统计显著（L-02）"),
    ("显著提升", "不得称统计显著（L-02）"),
    ("证明了因果", "不得下因果结论（T31）"),
    ("导致", "不得从观测推断因果（T31）"),
    ("归因于", "不得从观测推断因果（T31）"),
    ("推断销量", "不得从点赞推断销量（T31）"),
    ("爆款", "不得称成交爆款（§14）"),
)


class AnalysisError(RuntimeError):
    """入参/状态错误。带 ``code`` 便于接口层映射（与 ``MetricError`` 同形）。"""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


# ================================================================ 规范化与哈希
def canonical_json(obj: Any) -> str:
    """规范化 JSON：键排序、紧凑分隔、**不转义非 ASCII** —— 哈希要稳定且可读。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=str)


def _norm_dim(value: Any) -> Any:
    """维度取值规范化：dict/list 转成规范 JSON 串，便于放进分组元组与哈希。"""
    if isinstance(value, (dict, list)):
        return canonical_json(value)
    return value


def dataset_hash(dataset: Sequence[dict]) -> str:
    """冻结数据集的 sha256。**输入变了哈希就变**（这正是"冻结输入"的判据）。"""
    return hashlib.sha256(canonical_json(list(dataset)).encode("utf-8")).hexdigest()


# ================================================================ 冻结数据集
def freeze_dataset(
    db: Session,
    *,
    publication_ids: Sequence[str],
    window: str,
    source_priority: Sequence[str] | None = None,
) -> dict:
    """形成**冻结分析数据集**（L-01 第一个动作）。

    ⚠️ 窗口选择**复用** ``metric_snapshot.select_per_publication``（``include_nonpositive=True``）：
    与 T27 的聚合面、T29 的结论面**同一份代码**。不这么做就会出现"同一个窗口，
    分析面说 4 条、结论面说 5 条"这种没法解释的分叉。

    ``include_nonpositive=True`` 的理由（T29「0 与 null 分开」）：分析要先拿到窗口内的行，
    再**逐指标**判断"分子/分母有没有"，而不是在这里就把"0 播放"和"缺值"一起丢掉。
    """
    if window not in MS.WINDOW_SPECS:
        raise AnalysisError("INVALID_FIELD", f"未知窗口：{window}",
                            f"可用窗口：{', '.join(MS.WINDOW_SPECS)}")
    pids = [p for p in dict.fromkeys(publication_ids) if p]
    if not pids:
        raise AnalysisError("INVALID_FIELD", "publication_ids 为空，无法形成数据集")

    pubs = {p.id: p for p in db.query(models.Publication)
            .filter(models.Publication.id.in_(pids)).all()}
    missing = [p for p in pids if p not in pubs]
    if missing:
        raise AnalysisError("NOT_FOUND", f"发布不存在：{', '.join(missing[:5])}",
                            "先确认 publication_id（GET /api/v1/publications）")

    published_at = {pid: pubs[pid].published_at for pid in pids}
    snapshots = (db.query(models.MetricSnapshot)
                 .filter(models.MetricSnapshot.publication_id.in_(pids)).all())

    selected, excluded, other_rows = MS.select_per_publication(
        snapshots, published_at, window, source_priority=source_priority,
        include_nonpositive=True)

    reasons = [{"publication_id": e.get("publication_id"),
                "snapshot_id": e.get("snapshot_id"),
                "reason": _STATUS_TO_REASON.get(e.get("reason"), e.get("reason"))}
               for e in excluded]
    reasons += [{"snapshot_id": s.id, "scope": s.scope,
                 "reason": EX_SCOPE_NOT_PUBLICATION} for s in other_rows]

    dataset: list[dict] = []
    for s in selected:
        pub = pubs[s.publication_id]
        row = {
            "snapshot_id": s.id,
            "publication_id": s.publication_id,
            "source": s.source,
            "source_cutoff_at": s.source_cutoff_at.isoformat() if s.source_cutoff_at else None,
            "revision": s.revision,
            "scope": s.scope,
            "aggregation": s.aggregation,
            "traffic_type": s.traffic_type,
            "definition_version": s.definition_version,
            "account_id": pub.account_id,
            "product_mapping": pub.product_mapping,
            "price_context": pub.price_context,
            "platform_video_id": pub.platform_video_id,
            "published_at": pub.published_at.isoformat() if pub.published_at else None,
        }
        for col in models.SNAPSHOT_METRIC_COLUMNS:
            row[col] = getattr(s, col)
        dataset.append(row)

    dataset.sort(key=lambda r: (r["publication_id"], r["snapshot_id"]))
    return {"window": window, "dataset": dataset, "exclusions": reasons,
            "snapshot_ids": sorted(r["snapshot_id"] for r in dataset)}


# ================================================================ 统计（确定性）
def percentile_table(values: Sequence[float]) -> list[dict]:
    """§14 分位数：**排名从 1 开始，并列取平均排名**；``percentile = 100×(rank−1)/(n−1)``。

    ``n < 2`` 时 ``percentile`` 为 ``None``（分母为 0，§14 未定义 ⇒ **不编**）。
    """
    n = len(values)
    order = sorted(range(n), key=lambda i: values[i])
    ranks: list[float | None] = [None] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg_rank = (i + 1 + j + 1) / 2.0          # 1-based 平均排名
        for k in range(i, j + 1):
            ranks[order[k]] = avg_rank
        i = j + 1
    out: list[dict] = []
    for idx, v in enumerate(values):
        pct = None if n < 2 or ranks[idx] is None else 100.0 * (ranks[idx] - 1) / (n - 1)
        out.append({"value": v, "rank": ranks[idx], "percentile": pct})
    return out


def _count_stats(values: Sequence[float | None]) -> dict:
    """计数/金额类：中位数、范围、总量、**有效样本数**（L-02 逐字要求的四项）。"""
    present = [v for v in values if v is not None]
    n_all, n_valid = len(values), len(present)
    if not present:
        return {"n": n_all, "valid_n": 0, "missing_n": n_all,
                "median": None, "min": None, "max": None, "total": None}
    s = sorted(present)
    mid = len(s) // 2
    median = s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0
    return {"n": n_all, "valid_n": n_valid, "missing_n": n_all - n_valid,
            "median": median, "min": s[0], "max": s[-1], "total": sum(present)}


def _rate_stats(rows: Sequence[dict], num_col: str, den_col: str) -> dict:
    """率指标：**总分子/总分母**（L-02「率指标同时显示总分子/总分母」）。

    ⚠️ 任一样本缺分子或分母 ⇒ ``status != OK`` 且 ``value=None``：
    L-02 原文「**缺原始分子分母则不汇总成加权率**」。这里**不做"用有效子集近似"** ——
    那正是它禁止的事。
    """
    num = [r.get(num_col) for r in rows]
    den = [r.get(den_col) for r in rows]
    n_missing_num = sum(1 for v in num if v is None)
    n_missing_den = sum(1 for v in den if v is None)
    if n_missing_num and n_missing_den:
        status = "MISSING_BOTH"
    elif n_missing_num:
        status = "MISSING_NUMERATOR"
    elif n_missing_den:
        status = "MISSING_DENOMINATOR"
    else:
        status = "OK"
    total_num = None if n_missing_num else sum(num)
    total_den = None if n_missing_den else sum(den)
    value = None
    if status == "OK" and total_den:
        value = total_num / total_den
    # 分母为 0：**明确 0**，与"未知"分开说（T29）。
    zero_denominator = status == "OK" and total_den == 0
    return {"status": status, "n": len(rows), "valid_n": len(rows) - max(
                n_missing_num, n_missing_den),
            "numerator_total": total_num, "denominator_total": total_den,
            "value": value, "zero_denominator": zero_denominator,
            "missing_numerator_n": n_missing_num,
            "missing_denominator_n": n_missing_den}


def verdict_for(n: int) -> str:
    """样本充分性判定（L-02）。**没有** ``SIGNIFICANT`` 这个出口。"""
    if n >= MIN_ACTION_CANDIDATE_N:
        return "ACTION_CANDIDATE"
    if n > 0:
        return "OBSERVATION"
    return "NOT_EVALUATED"


def compute_stats(dataset: Sequence[dict], require_same: Sequence[str]) -> dict:
    """按 ``require_same`` 维度分组，逐组算统计。**确定性**：同样输入同样输出。"""
    for dim in require_same:
        if dim not in DIM_SOURCES:
            raise AnalysisError("INVALID_FIELD", f"未知可比性维度：{dim}",
                                f"可用维度：{', '.join(sorted(DIM_SOURCES))}")

    grouped: dict[tuple, list[dict]] = defaultdict(list)
    for row in dataset:
        grouped[tuple(_norm_dim(DIM_SOURCES[d](row)) for d in require_same)].append(row)

    groups: list[dict] = []
    for key in sorted(grouped, key=lambda k: (-len(grouped[k]), [str(x) for x in k])):
        rows = sorted(grouped[key], key=lambda r: r["publication_id"])
        n = len({r["publication_id"] for r in rows})
        metrics: dict[str, Any] = {}
        for col in COUNT_METRICS:
            metrics[col] = _count_stats([r.get(col) for r in rows])
        for name, (num_col, den_col) in RATE_METRICS.items():
            metrics[name] = _rate_stats(rows, num_col, den_col)
        for col in VALUE_ONLY_RATE_METRICS:
            stats = _count_stats([r.get(col) for r in rows])
            stats["aggregation"] = "median_only"      # 无原始分子分母 ⇒ 不合成加权率
            metrics[col] = stats

        # 展示差异（L-02「价格、优惠、库存和主要卖点版本要展示差异」）——只展示，不剔除。
        differences = {d: sorted({_norm_dim(DIM_SOURCES[d](r)) for r in rows},
                                 key=lambda v: str(v))
                       for d in DEFAULT_DISPLAY_DIFFERENCES if d in DIM_SOURCES}

        groups.append({
            "key": {d: _norm_dim(DIM_SOURCES[d](rows[0])) for d in require_same},
            "require_same": list(require_same),
            "n": n,
            "verdict": verdict_for(n),
            "sample_snapshot_ids": [r["snapshot_id"] for r in rows],
            "publication_ids": sorted({r["publication_id"] for r in rows}),
            "metrics": metrics,
            "differences": differences,
            # §14 的"高互动候选"标签只对足够大的组开放，且**永不**升级成"成交爆款"。
            "high_engagement_label": _high_engagement_label(rows),
        })

    primary = groups[0] if groups else None
    return {"groups": groups,
            "primary_group_index": 0 if primary else None,
            "primary_n": primary["n"] if primary else 0}


def _high_engagement_label(rows: Sequence[dict]) -> str:
    """§14：``n < 20`` 不贴标签；``percentile ≥ 80`` 才可贴"高互动候选"（**不是成交爆款**）。"""
    values = [r.get("likes") for r in rows]
    if any(v is None for v in values) or len(values) < MIN_PERCENTILE_LABEL_N:
        return ""
    table = percentile_table(values)
    if any(t["percentile"] is not None and t["percentile"] >= PERCENTILE_LABEL_THRESHOLD
           for t in table):
        return "高互动候选"
    return ""


def build_exclusions(stats: dict, dataset: Sequence[dict],
                     base_exclusions: Sequence[dict]) -> list[dict]:
    """把"非主要分组"的样本也写成**原因可见**的剔除项（T31「不可比样本不混算，剔除原因可见」）。

    ⚠️ 它们**不是丢了**：各自分组的统计仍在 ``stats.groups`` 里；这里只是明说
    "它们**没被并进主要分组**"以及"它们属于哪一组"。
    """
    out = list(base_exclusions)
    groups = stats.get("groups") or []
    if len(groups) <= 1:
        return out
    primary = groups[stats.get("primary_group_index") or 0]
    primary_pubs = set(primary["publication_ids"])
    for g in groups:
        if g is primary:
            continue
        for pid in g["publication_ids"]:
            if pid in primary_pubs:
                continue
            out.append({"publication_id": pid, "reason": EX_NOT_COMPARABLE,
                        "group_key": g["key"],
                        "note": "与主要分组在必需维度上不一致 ⇒ 未并入其统计；本组统计见 stats.groups"})
    return out


# ================================================================ 模型输出审计
_NUM_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(%?)")


def _allowed_number_strings(stats: dict) -> set[str]:
    """从程序算出的 ``stats`` 里收集"允许出现的数字"（各种书写形态）。"""
    allowed: set[str] = set()

    def add(v: Any) -> None:
        if v is None or isinstance(v, bool):
            return
        if isinstance(v, int):
            allowed.add(str(v))
            allowed.add(f"{float(v):.1f}")
            allowed.add(f"{float(v):.2f}")
            return
        if isinstance(v, float):
            allowed.add(repr(v))
            for p in (0, 1, 2, 3, 4, 6):
                allowed.add(f"{v:.{p}f}")
            # 率值常常以百分比写出来
            allowed.add(f"{v * 100:.{p}f}")
            return

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("percentile", "rank"):
                    walk(v)
                else:
                    walk(v)
        elif isinstance(node, (list, tuple)):
            for v in node:
                walk(v)
        else:
            add(node)

    walk(stats)
    # ``n`` / 样本条数这类也要允许
    for g in stats.get("groups") or []:
        add(g.get("n"))
        add(len(g.get("sample_snapshot_ids") or []))
    add(stats.get("primary_n"))
    return {a for a in allowed if a}


def _numbers_in_text(text: str) -> set[str]:
    """文本里出现过的数字 —— **包括嵌在字面量里的**。

    为什么需要它：提示词喂给模型的键值里，数字常常**包在字符串里**，例如
    组键 ``account_id="acc-1"`` / ``product_mapping='{"product_id":"P-1"}'``、
    窗口 ``"24h"``、``differences`` 里的 ``'{"price_fen":9900}'``。
    只按结构遍历 ``stats`` 是取不到 ``1`` / ``24`` / ``9900`` 的，
    于是模型**复述被给过的数字**反倒会被判成"编数"（真链路实测：合规输出被打成
    ``model_status=FAILED``，越界数字恰是 `['1','1','24','9900','9900','9900']`）。
    """
    out: set[str] = set()
    for m in _NUM_RE.finditer(text or ""):
        raw = m.group(1)
        out.add(raw)
        try:
            f = float(raw)
        except ValueError:
            continue
        out.add(f"{f:.0f}")
        if raw.endswith(".0"):
            out.add(raw[:-2])
    return {x for x in out if x}


def audit_numbers(text: str, stats: dict, *, prompt_text: str | None = None) -> dict:
    """**数值一致性审计**（L-01「模型…不重新心算」）。

    模型文本里出现的每个数字，都必须能在**程序给它的东西**里找到来源；
    找不到的就是"模型自己算/编"的 —— 如实列出，**不静默放过**。

    ``prompt_text`` 是**实际发给模型的那段数据**（用户消息）。判据是
    「模型只能引用它被给过的数字」，所以允许集合必须**恰好**是"程序给它的数字"：
    只取 ``stats`` 会漏掉包在字符串里的键值 ⇒ 合规复述被误判；
    反过来，把没有给过它的数字放进来就等于把审计作废。两者都会让这条判据名存实亡。

    ⚠️ 这是**下界**保证：它能证明"没有凭空多出来的数"，不能证明"引用没错位"。
    """
    allowed = _allowed_number_strings(stats)
    if prompt_text:
        allowed |= _numbers_in_text(prompt_text)
    unknown: list[str] = []
    for m in _NUM_RE.finditer(text or ""):
        raw, pct_sign = m.group(1), m.group(2)
        candidates = {raw}
        try:
            f = float(raw)
            candidates.add(f"{f:.0f}")
            if pct_sign == "%":
                candidates.add(f"{f / 100.0!r}")
                candidates.add(f"{f / 100.0:.4f}")
            if raw.endswith(".0"):
                candidates.add(raw[:-2])
        except ValueError:
            pass
        if not (candidates & allowed):
            unknown.append(m.group(0))
    return {"checked": True, "unknown_numbers": unknown,
            "ok": not unknown, "allowed_count": len(allowed)}


def audit_claims(text: str) -> dict:
    """**越权表述词法护栏**（T31「不称统计显著」「不从点赞推断销量或因果」）。

    ⚠️ 护栏不是证明：换一种说法就能绕过。它只把最常见的越权表述抓出来、记在案，
    让人看得见。**报告里必须把它标成"护栏"而不是"保证"。**
    """
    hits: list[dict] = []
    for pattern, why in FORBIDDEN_CLAIM_PATTERNS:
        if pattern in (text or ""):
            hits.append({"pattern": pattern, "why": why})
    return {"checked": True, "hits": hits, "ok": not hits}


# ================================================================ 模型解释
def build_explain_messages(stats: dict, exclusions: Sequence[dict], window: str) -> list[dict]:
    """构造解释用提示词。**只喂 stats**，不喂数据库、不喂原始行。"""
    facts = {
        "window": window,
        "groups": [{"key": g["key"], "n": g["n"], "verdict": g["verdict"],
                    "metrics": g["metrics"], "differences": g["differences"]}
                   for g in stats.get("groups") or []],
        "primary_group_index": stats.get("primary_group_index"),
        "exclusions_digest": _digest_exclusions(exclusions),
    }
    system = (
        "你是数据分析的解释者，不是计算者。下面 JSON 里的每个数字都**已经算好了**。\n"
        "硬约束：\n"
        "1) 只引用给定数字，**不得自己计算**、不得推算新数字、不得补缺失值；\n"
        "2) 缺失就是缺失，写“数据不足”而不是给一个估计；\n"
        "3) **不得**使用“统计显著”“显著提升”“证明了因果”“导致”“归因于”“爆款”等表述；\n"
        "4) 不得从点赞推断销量；\n"
        "5) n<5 只能给“观察”，n>=5 也只能给“候选行动”，都不能称为显著。\n"
        "输出 JSON：{\"facts\": [...], \"hypotheses\": [...], \"actions\": [...], "
        "\"limitations\": [...]}\n"
        "facts=给定数字的复述；hypotheses=可检验的解释假设；actions=候选行动；"
        "limitations=这批数据不能回答什么。"
    )
    return [{"role": "system", "content": system},
            {"role": "user", "content": canonical_json(facts)}]


def _digest_exclusions(exclusions: Sequence[dict]) -> dict:
    c = Counter(e.get("reason") for e in exclusions)
    return {str(k): int(v) for k, v in sorted(c.items(), key=lambda kv: str(kv[0]))}


def explain_run(stats: dict, exclusions: Sequence[dict], window: str, *,
                explainer: Callable[[list[dict]], Any] | None = None) -> tuple[dict | None, str]:
    """跑模型解释并审计。返回 ``(model_output, model_status)``。

    ⚠️ **模型不可用 ≠ 分析失败**：数值是程序算的，解释缺席只让 ``model_status`` 落
    ``NOT_EVALUATED``（铁律 18 四态），运行本身照常产出、``verdict`` 不受影响。
    """
    caller = explainer or _default_explainer
    messages = build_explain_messages(stats, exclusions, window)
    try:
        raw = caller(messages)
    except Exception as exc:  # noqa: BLE001
        return ({"error": f"{type(exc).__name__}: {exc}"[:400],
                 "numeric_audit": {"checked": False},
                 "claim_audit": {"checked": False}}, "NOT_EVALUATED")

    if raw is None:
        return None, "SKIPPED"
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return ({"error": "MODEL_OUTPUT_INVALID: 输出不是合法 JSON",
                     "raw": raw[:2000],
                     "numeric_audit": {"checked": False},
                     "claim_audit": {"checked": False}}, "FAILED")
    if not isinstance(raw, dict):
        return ({"error": f"MODEL_OUTPUT_INVALID: 顶层不是对象（{type(raw).__name__}）",
                 "numeric_audit": {"checked": False},
                 "claim_audit": {"checked": False}}, "FAILED")

    texts = []
    for key in ("facts", "hypotheses", "actions", "limitations"):
        v = raw.get(key)
        if isinstance(v, list):
            texts.extend(str(x) for x in v)
        elif v is not None:
            texts.append(str(v))
    joined = "\n".join(texts)

    # 允许集合的第二个来源：**实际发给模型的那段数据**（用户消息）。
    # 不含 system 提示词 —— 那里的 "1) 2)" "n<5" 是**指令**不是数据，
    # 模型不该把它们当事实复述。
    prompt_text = ""
    if messages and messages[-1].get("role") == "user":
        prompt_text = str(messages[-1].get("content") or "")
    numeric = audit_numbers(joined, stats, prompt_text=prompt_text)
    claims = audit_claims(joined)
    output = {
        "facts": raw.get("facts") or [],
        "hypotheses": raw.get("hypotheses") or [],
        "actions": raw.get("actions") or [],
        "limitations": raw.get("limitations") or [],
        "numeric_audit": numeric,
        "claim_audit": claims,
        "evidence_refs": _evidence_refs(stats),
        "prompt_version": ANALYSIS_VERSION,
    }
    if not numeric["ok"] or not claims["ok"]:
        return output, "FAILED"
    return output, "OK"


def _evidence_refs(stats: dict) -> dict:
    """**证据引用由程序给**，不靠模型自报（L-01「报告每条结论引用分析运行 ID、样本 ID 和指标」）。

    运行 ID 在落库后才知道，因此这里给的是样本级引用；``analysis_run_id`` 由
    ``run_analysis`` 落库后补齐（见 ``_attach_run_id``）。
    """
    groups = stats.get("groups") or []
    idx = stats.get("primary_group_index") or 0
    primary = groups[idx] if groups else {}
    return {"sample_snapshot_ids": primary.get("sample_snapshot_ids", []),
            "publication_ids": primary.get("publication_ids", []),
            "metric_names": sorted((primary.get("metrics") or {}).keys()),
            "analysis_run_id": None}


def _attach_run_id(model_output: dict | None, run_id: str) -> None:
    if isinstance(model_output, dict):
        refs = model_output.setdefault("evidence_refs", {})
        if isinstance(refs, dict):
            refs["analysis_run_id"] = run_id


def _default_explainer(messages: list[dict]) -> Any:
    from . import ai
    return ai.deepseek_chat(messages, json_mode=True)


# ================================================================ 入口
def run_analysis(db: Session, *, publication_ids: Sequence[str], window: str,
                 cohort_rule: dict | None = None, created_by: str | None = None,
                 source_priority: Sequence[str] | None = None,
                 with_explanation: bool = True,
                 explainer: Callable[[list[dict]], Any] | None = None) -> models.AnalysisRun:
    """跑一次分析并**落一行** ``analysis_runs``。

    ⚠️ **不覆盖旧运行**：``dataset_hash`` 上没有唯一约束，重跑就是新的一行
    （契约 §3「重跑生成独立运行」）。
    """
    rule = dict(cohort_rule or {})
    require_same = tuple(rule.get("require_same") or DEFAULT_REQUIRE_SAME)
    frozen = freeze_dataset(db, publication_ids=publication_ids, window=window,
                            source_priority=source_priority)
    stats = compute_stats(frozen["dataset"], require_same)
    exclusions = build_exclusions(stats, frozen["dataset"], frozen["exclusions"])

    primary_idx = stats.get("primary_group_index")
    groups = stats.get("groups") or []
    verdict = groups[primary_idx]["verdict"] if groups and primary_idx is not None \
        else "NOT_EVALUATED"

    model_output = None
    model_status = "SKIPPED"
    if with_explanation:
        model_output, model_status = explain_run(stats, exclusions, window,
                                                explainer=explainer)

    run = models.AnalysisRun(
        id=str(uuid.uuid4()),
        dataset_hash=dataset_hash(frozen["dataset"]),
        snapshot_ids=list(frozen["snapshot_ids"]),
        dataset=list(frozen["dataset"]),
        window={"name": window,
                "target_offset_seconds": int(MS.WINDOW_SPECS[window][0].total_seconds()),
                "tolerance_seconds": int(MS.WINDOW_SPECS[window][1].total_seconds())},
        cohort_rule={"require_same": list(require_same),
                     "display_differences": list(DEFAULT_DISPLAY_DIFFERENCES)},
        stats=stats,
        exclusions=exclusions,
        verdict=verdict,
        model_output=model_output,
        model_status=model_status,
        analysis_version=ANALYSIS_VERSION,
        created_by=created_by,
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    _attach_run_id(run.model_output, run.id)
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def list_runs(db: Session, *, limit: int = 50) -> list[dict]:
    rows = (db.query(models.AnalysisRun)
            .order_by(models.AnalysisRun.created_at.desc()).limit(limit).all())
    return [r.to_dict() for r in rows]


def get_run(db: Session, run_id: str) -> dict:
    run = db.get(models.AnalysisRun, run_id)
    if run is None:
        raise AnalysisError("NOT_FOUND", f"分析运行不存在：{run_id}")
    return run.to_dict()
