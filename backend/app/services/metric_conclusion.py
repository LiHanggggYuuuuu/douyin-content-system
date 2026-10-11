"""T29 结论面 —— 零/缺失与流量口径（契约 §8 指标表；验收 **T29**）。

T29 原文：

    **准备：** 一条明确零点击、一条未知点击、一条店铺日订单、一条混合投放数据。
    **预期：** 0 与 null 分开；缺分母不计算比例；店铺订单不能分摊成视频订单；
    organic/paid/mixed/unknown 分组。平台已有比例但未知分母不可加权合并；
    不能通过减广告数据凭空构造自然结果。

本模块把 §8 的**指标表**（7 条）从"表"落成"可调用的结论"，并且把 T29 的每一条
预期都做成**结构化断言面**（而不是靠人读输出）：

| T29 预期 | 本模块的落点 |
|---|---|
| 0 与 null 分开 | ``state_of`` → ``KNOWN_ZERO`` / ``KNOWN_POSITIVE`` / ``UNKNOWN``；每个比率的 ``numerator``/``denominator`` 都带 ``state`` 与缺项计数 |
| 缺分母不计算比例 | ``NOT_COMPUTABLE`` + ``MISSING_DENOMINATOR``（**分母未知**）／``ZERO_DENOMINATOR``（**分母明确为 0**）—— 两种"算不出来"**分开报** |
| 店铺订单不能分摊成视频订单 | ``scope_summary``：非 ``publication`` 范围**单独成组**，且 ``allocation.allocated_to_video`` 恒 ``false`` |
| organic/paid/mixed/unknown 分组 | ``traffic_groups`` 四组各自 n/播放/赞/赞播比 |
| 平台已有比例但未知分母不可加权合并 | ``weighted_completion_rate`` 恒 ``NOT_COMPUTABLE/NO_RAW_NUMERATOR``，只回**原率**，不伪造 ``completed_views`` |
| 不能通过减广告数据凭空构造自然结果 | ``organic_derivation.allowed`` 恒 ``false``；organic 组只吃 ``traffic_type='organic'`` 的行 |

⚠️ 三条"不做"
-------------
* **不改旧 ``metrics`` 表、不改归因链路**（与 DC-03 §2 第 8 行同一约定）；
* **不插值、不猜**：算不出来就 ``null`` + 原因，**不**用相邻窗口/其它范围顶替；
* **不做减法**：没有"总量 − 广告 = 自然"这条路 —— 那是 T29 明令禁止的凭空构造。
"""
from __future__ import annotations

from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from ..models import SNAPSHOT_MONEY_COLUMNS, MetricSnapshot, Publication
from .metric_snapshot import (
    INVALID_FIELD, JUST_PUBLICATION, MetricError, WINDOW_SPECS,
    select_per_publication,
)

# ---------------------------------------------------------------- 状态枚举
#: 比率三态：算得出 / 算不出（并给原因）/ 只能给已知项（费用不全）。
COMPUTED = "COMPUTED"
NOT_COMPUTABLE = "NOT_COMPUTABLE"
INCOMPLETE = "INCOMPLETE"

#: 一个数值的"已知程度"（T29「0 与 null 分开」）。
KNOWN_ZERO = "KNOWN_ZERO"
KNOWN_POSITIVE = "KNOWN_POSITIVE"
UNKNOWN = "UNKNOWN"

#: 算不出来的原因（**分开报**，不糊成一个"无数据"）。
MISSING_NUMERATOR = "MISSING_NUMERATOR"
MISSING_DENOMINATOR = "MISSING_DENOMINATOR"
#: 分子分母**双双**未知 —— 与"只缺分母"分开报（否则解释会失真）。
MISSING_BOTH = "MISSING_BOTH"
ZERO_DENOMINATOR = "ZERO_DENOMINATOR"
NO_RAW_NUMERATOR = "NO_RAW_NUMERATOR"
MISSING_COST_FIELDS = "MISSING_COST_FIELDS"

#: §8 流量口径四值（顺序即输出顺序）。
TRAFFIC_TYPES: tuple[str, ...] = ("organic", "paid", "mixed", "unknown")

#: 非 ``publication`` 范围的三个 scope（T29 的"店铺日订单"属 ``store``）。
OTHER_SCOPES: tuple[str, ...] = ("product", "account", "store")

#: 契约 §8 指标表里"纯比率 + 加权比率"六条（贡献估算单独处理，它不是比值）。
SPECS: tuple[dict[str, Any], ...] = (
    {"name": "like_play_ratio", "formula": "likes/plays",
     "numerator": "likes", "denominator": "plays", "positive_denominator": True,
     "note": "§8：两值同范围同截止时刻，plays>0"},
    {"name": "product_ctr", "formula": "product_clicks/product_impressions",
     "numerator": "product_clicks", "denominator": "product_impressions",
     "positive_denominator": True,
     "note": "§8：两者平台定义匹配；**不能**用 plays 替代曝光后仍称商品 CTR"},
    {"name": "clicks_per_1k_plays", "formula": "1000*product_clicks/plays",
     "numerator": "product_clicks", "denominator": "plays",
     "positive_denominator": True, "scale": 1000.0,
     "note": "§8：同 publication 范围；**单独命名**，不混淆 CTR"},
    {"name": "click_to_paid_rate", "formula": "paid_orders/product_clicks",
     "numerator": "paid_orders", "denominator": "product_clicks",
     "positive_denominator": True,
     "note": "§8：平台口径允许这一漏斗解释；否则分别展示不计算"},
    {"name": "roas", "formula": "paid_revenue_fen/ad_spend_fen",
     "numerator": "paid_revenue_fen", "denominator": "ad_spend_fen",
     "positive_denominator": True,
     "note": "§8：明确付费归属与窗口，ad_spend>0；**不称净利润**"},
)

#: §8 加权完播率要的原始分子 —— **本表没有这一列**，所以它永远算不出来（这正是判据）。
RAW_COMPLETION_NUMERATOR = "completed_views"

#: §8 贡献估算要的费用项 —— 本表没有成本/平台费/履约费列。
CONTRIBUTION_COST_FIELDS: tuple[str, ...] = ("product_cost", "platform_fee",
                                             "fulfillment_fee")


def state_of(value: Any) -> str:
    """把一个数值格子判成三态（T29「0 与 null 分开」）。"""
    if value is None:
        return UNKNOWN
    return KNOWN_ZERO if value == 0 else KNOWN_POSITIVE


def _sum_known(rows: Iterable[MetricSnapshot], col: str) -> int | None:
    """求和，但**只求已知项**：全未知 ⇒ ``None``（不是 0）。"""
    vals = [getattr(r, col) for r in rows if getattr(r, col, None) is not None]
    return sum(vals) if vals else None


def _finite_state(rows: Sequence[MetricSnapshot], col: str) -> dict:
    """某一列在窗口行上的"已知程度"。

    ``value`` 只在**全都有值**时才给总数（否则只给已知项之和 + 缺项数），
    因为"部分未知"的总数冒充"全部"就是编数据。
    """
    known = [getattr(r, col) for r in rows if getattr(r, col, None) is not None]
    missing = len(rows) - len(known)
    if not rows:
        return {"column": col, "value": None, "state": UNKNOWN, "rows": 0, "missing_rows": 0}
    if missing:
        return {"column": col, "value": None, "state": UNKNOWN,
                "known_sum": sum(known) if known else None,
                "rows": len(rows), "missing_rows": missing}
    total = sum(known)
    return {"column": col, "value": total, "state": state_of(total),
            "rows": len(rows), "missing_rows": 0}


def _ratio(spec: dict, rows: Sequence[MetricSnapshot]) -> dict:
    """按 §8 表算一条比率，并把"为什么算不出来"分成两种（缺分母 / 分母为 0）。"""
    num_col, den_col = spec["numerator"], spec["denominator"]
    num_total = den_total = 0
    paired = 0
    num_missing = den_missing = den_zero = 0
    for r in rows:
        n = getattr(r, num_col, None)
        d = getattr(r, den_col, None)
        # ⚠️ 分子分母的缺失要**各自独立**计数：若"分子缺就 continue"，分母缺不缺失
        #    就永远看不到，MISSING_BOTH 会退化成 MISSING_NUMERATOR（解释失真）。
        if n is None:
            num_missing += 1
        if d is None:
            den_missing += 1
        if n is None or d is None:
            continue
        if spec.get("positive_denominator") and d <= 0:
            den_zero += 1
            continue
        num_total += n
        den_total += d
        paired += 1

    scale = float(spec.get("scale", 1.0))
    if paired:
        status, value, reason = COMPUTED, scale * num_total / den_total, None
    else:
        value, status = None, NOT_COMPUTABLE
        # ⚠️ 几种"算不出来"必须**分开报**：分母为 0（明确零）≠ 分母未知 ≠ 分子未知 ≠
        #    分子分母双双未知 —— 糊成一个"无数据"，人就没法判断该补哪一列。
        if den_zero and not num_missing and not den_missing:
            reason = ZERO_DENOMINATOR
        elif num_missing and den_missing:
            reason = MISSING_BOTH
        elif num_missing:
            reason = MISSING_NUMERATOR
        elif den_missing:
            reason = MISSING_DENOMINATOR
        else:
            reason = MISSING_DENOMINATOR if not rows else MISSING_NUMERATOR

    return {
        "metric": spec["name"],
        "formula": spec["formula"],
        "value": value,
        "status": status,
        "reason": reason,
        "note": spec["note"],
        "numerator": {"column": num_col, **_finite_state(rows, num_col)},
        "denominator": {"column": den_col, **_finite_state(rows, den_col)},
        # "这一行到底是 0 还是未知"的证据位（T29 的判据面）。
        "detail": {"paired_rows": paired, "numerator_missing": num_missing,
                   "denominator_missing": den_missing,
                   "denominator_zero": den_zero},
    }


def _weighted_completion(rows: Sequence[MetricSnapshot]) -> dict:
    """§8「加权完播率」—— 本表**没有** ``completed_views`` 原始分子 ⇒ 恒算不出来。

    T29 逐字「平台已有比例但未知分母不可加权合并」。所以这里：
      * ``value`` 恒 ``None``、``status`` 恒 ``NOT_COMPUTABLE``；
      * 只回**原率**（``original_rates``）供人看，**不**按 plays 反推完成数。
    """
    rates = [r.completion_rate for r in rows if r.completion_rate is not None]
    return {
        "metric": "weighted_completion_rate",
        "formula": "sum(completed_views)/sum(plays)",
        "value": None,
        "status": NOT_COMPUTABLE,
        "reason": NO_RAW_NUMERATOR,
        "missing_column": RAW_COMPLETION_NUMERATOR,
        "original_rates": rates,
        "excluded_from_merge": True,
        "note": "§8：同定义、有原始分子分母；**仅有百分比不得硬合并**。"
                "本表无 completed_views 原始列 ⇒ 保留原率，不伪造完成数。",
    }


def _contribution(rows: Sequence[MetricSnapshot]) -> dict:
    """§8「贡献估算」—— 费用项缺失 ⇒ 不算完整值，**只展示已知项**。"""
    known = {c: _sum_known(rows, c) for c in SNAPSHOT_MONEY_COLUMNS}
    return {
        "metric": "contribution",
        "formula": "支付金额−退款−已知商品成本−已知平台/履约费用−归属广告费用",
        "value": None,
        "status": INCOMPLETE,
        "complete": False,
        "known_items": known,
        "missing_cost_fields": list(CONTRIBUTION_COST_FIELDS),
        "note": "§8：费用缺失则不计算完整值，只展示已知项",
    }


def traffic_groups(rows: Sequence[MetricSnapshot]) -> dict:
    """按 §8 ``traffic_type`` 四值分组（T29「organic/paid/mixed/unknown 分组」）。

    ⚠️ ``organic`` 组**只**吃 ``traffic_type='organic'`` 的行。没有自然流量行时，
    它就是 ``n=0 / plays=None`` —— 而**不是**由 paid/mixed 反推出来的数
    （T29「不能通过减广告数据凭空构造自然结果」）。
    """
    out: dict[str, dict] = {}
    for tt in TRAFFIC_TYPES:
        g = [r for r in rows if r.traffic_type == tt]
        plays = sum(r.plays for r in g if r.plays is not None)
        likes = sum(r.likes for r in g if r.likes is not None)
        has = bool(g)
        out[tt] = {
            "n": len(g),
            "plays": plays if has else None,
            "likes": likes if has else None,
            "like_play_ratio": (likes / plays) if (has and plays) else None,
            "state": (KNOWN_POSITIVE if has else UNKNOWN),
        }
    return out


def scope_summary(rows: Sequence[MetricSnapshot]) -> dict:
    """非 ``publication`` 范围的行**单独成组**，并显式声明"没有摊到视频口径上"。

    T29「店铺订单不能分摊成视频订单」：本函数是这句话的**可断言落点** ——
    ``allocation.allocated_to_video`` 恒 ``false``，且每组只汇总自己范围的已知项。
    """
    groups: dict[str, dict] = {}
    for sc in OTHER_SCOPES:
        g = [r for r in rows if r.scope == sc]
        if not g:
            continue
        groups[sc] = {
            "n": len(g),
            "sources": sorted({r.source for r in g}),
            "paid_orders": _sum_known(g, "paid_orders"),
            "paid_revenue_fen": _sum_known(g, "paid_revenue_fen"),
            "ad_spend_fen": _sum_known(g, "ad_spend_fen"),
            "plays": _sum_known(g, "plays"),
        }
    return {
        "groups": groups,
        "allocation": {
            "allocated_to_video": False,
            "note": "§8/T29：店铺（及 product/account）范围的计数**不得**分摊到视频口径；"
                    "要摊必须先有平台级的归因依据，本系统**不**替它编。",
        },
    }


def _published_at(db: Session, publication_ids: Sequence[str] | None) -> dict[str, Any]:
    q = db.query(Publication)
    if publication_ids:
        q = q.filter(Publication.id.in_(list(publication_ids)))
    return {p.id: p.published_at for p in q.all() if p.published_at is not None}


def conclusions(
    db: Session, *, window: str = "24h", publication_ids: Sequence[str] | None = None,
    source_priority: Sequence[str] | None = None,
) -> dict:
    """T29 的结论面：一次返回**口径 + 分组 + 每条指标的可计算性**。

    样本（``cohort``）与 T27 的 ``aggregate_window`` **同源**（都走
    ``select_per_publication``）⇒ 两面的 n/播放/赞 必然一致，不会各算一套。
    指标表那一块用 ``include_nonpositive=True`` 的窗口行 —— 只有把"明确 0"的行留在手里，
    才分得清 ``ZERO_DENOMINATOR`` 与 ``MISSING_DENOMINATOR``（T29 的第一条预期）。
    """
    if window not in WINDOW_SPECS:
        raise MetricError(INVALID_FIELD, f"未知窗口：{window}",
                          f"可用窗口：{', '.join(WINDOW_SPECS)}")

    snaps = db.query(MetricSnapshot).all()
    if publication_ids:
        keep = set(publication_ids)
        snaps = [s for s in snaps if s.publication_id in keep
                 or s.scope != JUST_PUBLICATION]
        pub_at = _published_at(db, publication_ids)
    else:
        pub_at = _published_at(db, None)

    window_rows, excluded, other_scope_rows = select_per_publication(
        snaps, pub_at, window, source_priority=source_priority,
        include_nonpositive=True)

    # T27 口径的样本：分母必须 >0（§8「plays>0」）——与 aggregate_window 逐字同源。
    sample = [r for r in window_rows
              if r.plays is not None and r.likes is not None and r.plays > 0]
    plays = sum(r.plays for r in sample)
    likes = sum(r.likes for r in sample)

    metrics = [_ratio(spec, window_rows) for spec in SPECS]
    metrics.append(_weighted_completion(window_rows))
    metrics.append(_contribution(window_rows))

    return {
        "window": window,
        "cohort": {
            "n": len(sample),
            "plays": plays,
            "likes": likes,
            "like_play_ratio": (likes / plays) if plays else None,
            "selected_snapshot_ids": [r.id for r in sample],
            "note": "与 /api/v1/metrics/windows 同源（同一份去重与窗口选择）",
        },
        "traffic_groups": traffic_groups(window_rows),
        "metrics": metrics,
        "scope_isolation": {
            "publication_rows": len(window_rows),
            "other_scope_row_count": len(other_scope_rows),
            "excluded_non_publication": [
                {"snapshot_id": s.id, "scope": s.scope,
                 "reason": "SCOPE_NOT_PUBLICATION"} for s in other_scope_rows],
            **scope_summary(other_scope_rows),
        },
        "organic_derivation": {
            "allowed": False,
            "organic_rows": sum(1 for r in window_rows if r.traffic_type == "organic"),
            "note": "T29：不得由 paid/mixed（或总量减广告）反推 organic；"
                    "organic 只来自 traffic_type=organic 的行。",
        },
        "excluded": excluded,
        "legend": {
            "KNOWN_ZERO": "明确为 0（不是缺失）",
            "KNOWN_POSITIVE": "有值且非 0",
            "UNKNOWN": "未知（NULL）—— 不猜、不补 0",
            "ZERO_DENOMINATOR": "分母明确为 0 ⇒ 不计算",
            "MISSING_DENOMINATOR": "分母未知 ⇒ 不计算",
            "MISSING_NUMERATOR": "分子未知 ⇒ 不计算",
            "MISSING_BOTH": "分子分母双双未知 ⇒ 不计算",
            "NO_RAW_NUMERATOR": "只有百分比、没有原始分子 ⇒ 不合并（保留原率）",
        },
    }
