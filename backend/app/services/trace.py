# -*- coding: utf-8 -*-
"""P9 批次 1：全链路追溯（**只读重建**）。

判据只从正本取，不从实现反推：

- 主 PRD §17「全链路完成定义」末句：**"能沿任一结果追溯全部输入版本。"**
- 矩阵 T36 预期第一句：「**每一步均有同一内容商品及版本追踪**；店主能找出
  某条口播依据、某镜头原片和某结论指标。」
- 矩阵 T36 预期第二句：「自动来源不可用、未发布或窗口未成熟时**列出明确未完成项**，
  不颁发端到端通过。」
- 实施手册 §13 关卡：「未到货、未发布或窗口未成熟时，状态是"**等待真实业务验收**"，
  不是软件失败，也不是端到端已通过。」

四条结构性决定（每条都有用例 + 注入钉着）：

1. **只读。** 本模块**没有** INSERT / UPDATE / DELETE —— 追溯一旦能写，它就不再是证据。
   用例用**源码扫描 + 反向注入**双向钉住（只扫不注入，等于不知道扫描器在不在看）。
2. **每一跳都写出"凭什么连上"**（``via`` 给**列名**）。没有外键的跳
   （``content_briefs.variant_ids`` 与 ``asset_shots.variant_ids``）标
   ``via_kind="shared_list"`` —— 说明它是**集合相交**，不是精确指向。
   不让读者以为精度比实际高。
3. **断链不补。** 缺一跳就进 ``broken``；**不拿"最近的一条"顶上**。
   典型：``video_outs.plan_id`` 由**渲染那一步**回填，为空就是真断链，
   不是"默认取第一条计划"。这类"补一下就好"的诱惑正是最会静静说错话的地方。
4. **"等待"不是失败。** ``completeness.stage`` 是**有序阶段**，``waiting_reason``
   用手册 §13 的措辞（``WAITING_ARRIVAL`` / ``WAITING_PUBLISH`` / ``WAITING_WINDOW`` …）。
   本模块**永远不会**产出"端到端已通过"—— 端到端是真人那半（见批次 4 的移交清单）。

⚠️ **本模块不判断"经营效果"**。它只回答"这条结果的每一个输入版本在哪里"。
效果有没有变好，需要真实成熟窗口 + 人，不是追溯能给出的。
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from .. import models
from . import content_actions as CA

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "trace/2"

#: 锚点白名单（**封闭集合**）。不接受任意表名 —— 那等于把整个库都变成追溯入口。
ANCHOR_KINDS: tuple[str, ...] = (
    "product", "brief", "plan", "render", "publication",
    "analysis", "feedback", "evidence",
)

#: 链路阶段，**顺序即上游 → 下游**。``completeness.stage`` 只会落在这上面。
STAGES: tuple[str, ...] = (
    "product", "variant", "fact_version", "brief", "shot_state", "shot",
    "plan", "render", "publication", "snapshot", "analysis", "feedback",
    "action_receipt", "content_evidence",
)

#: 手册 §13 的措辞：这些是"等待真实业务验收"，**不是失败**。
WAITING: dict[str, str] = {
    "WAITING_ARRIVAL": "变体未标记到货 ⇒ 等待实物到货（手册 §13）",
    "WAITING_FACT": "变体没有事实版本 ⇒ 等待事实核准",
    "WAITING_BRIEF": "商品还没有内容任务书 ⇒ 等待生成",
    "WAITING_SHOOT": "拍摄清单未全部拍完 ⇒ 等待实拍",
    "WAITING_PLAN": "任务书还没有剪辑计划 ⇒ 等待排计划",
    "WAITING_RENDER": "剪辑计划还没有成片 ⇒ 等待渲染",
    "WAITING_PUBLISH": "成片还没有发布记录 ⇒ 等待人工发布",
    "WAITING_WINDOW": "发布还没有指标窗口回流 ⇒ 等待成熟窗口",
    "WAITING_ANALYSIS": "有指标窗口但还没有分析 ⇒ 等待分析运行",
    "WAITING_FEEDBACK": "有分析但还没有反馈包 ⇒ 等待导出",
    "WAITING_RECEIPT": "反馈包还没有回执 ⇒ 等待店主确认",
    # ---- T36 第三段（店主确认的行动，以及它被下一轮引用）----
    "WAITING_ACTION_RECEIPT": ("还没有店主确认的行动回执 ⇒ 等待店主决定「补拍」或「继续观察」"
                               "（T36 第三段）"),
    "WAITING_NEXT_ROUND_REF": ("已有行动回执，但还没有任何一轮任务书引用它 ⇒ "
                               "等待下一轮研究/拍摄任务引用（T36 第三段）"),
}


class TraceError(Exception):
    """追溯无法开始时的错（**不是**"链路不完整"，那是正常返回里的 ``broken``）。"""

    def __init__(self, code: str, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


# ================================================================ 小工具
def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _ref(kind: str, ident: str) -> str:
    return f"{kind}:{ident}"


def _node(kind: str, ident: str, *, version: Any = None,
          status: Any = None, label: Any = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ref": _ref(kind, ident), "kind": kind, "id": ident,
        "version": version, "status": status, "label": label,
    }
    out.update(extra)
    return out


def _link(src: str, dst: str, via: str, *, via_kind: str = "foreign_key") -> dict[str, Any]:
    """一条边。``via`` 必须是**真实列名**，``via_kind`` 说明这条边的精度。"""
    return {"from": src, "to": dst, "via": via, "via_kind": via_kind}


def _uniq(values: Iterable[Any]) -> list[Any]:
    return list(dict.fromkeys(v for v in values if v is not None))


# ⚠️ 这里**没有**"把 URL 里的字符串 id 转成整数主键"那层转换，是实测结论不是省事：
#    ``video_outs.id`` / ``assets.id`` 是 INTEGER，而 ``db.get(Model, "5")`` 在两个方言上
#    都能命中 —— SQLite 会对 INTEGER 亲和性的列做隐式转换，PG 也会把未知类型的
#    字面量按列类型解析。注入 ``render_anchor_skips_pk_coercion``（把转换去掉）
#    **没让任何用例变红**，说明那层转换是"看起来很严谨、其实没在起作用"的代码。
#    与其留一段无法证伪的保险，不如留这条注释。


# ================================================================ 锚点 → 主干
def _briefs_of_product(db: Session, product_id: str) -> list[models.ContentBrief]:
    """一个商品的全部内容任务书（**每个版本一行**）。

    ⚠️ ``content_briefs.product_ids`` 是 JSON 列表，SQLite / PG 的"数组成员"
    语法不通用；本机单店量级下用 Python 过滤更稳，也更不容易写错方言。
    代价写在这里：任务书条数上万时需要改成按 ``brief_key`` 建索引查询。
    """
    rows = [b for b in db.query(models.ContentBrief).all()
            if product_id in (b.product_ids or [])]
    rows.sort(key=lambda b: (b.created_at or datetime.min, b.version or 0, b.id))
    return rows


def _chain_depth(db: Session, brief_id: str) -> int:
    """这条任务书往下已经走到第几步（**只数行，不做推断**）。

    用途：商品锚点要选"最接近结果"的那条内容。若一律取最新版任务书，
    而最新版刚被编辑过、计划还在旧版那行上，就会输出"等待排计划"——
    可这个商品其实已经有一条发布出去了。那是会**静静说错话**的那类错。
    """
    plan_ids = [p.id for p in db.query(models.EditPlan).filter(
        models.EditPlan.brief_id == brief_id).all()]
    if not plan_ids:
        return 0
    depth = 1                                        # 有计划
    render_ids = [r.id for r in db.query(models.VideoOut).filter(
        models.VideoOut.plan_id.in_(plan_ids)).all()]
    if not render_ids:
        return depth
    depth += 1                                       # 有成片
    pub_ids = [p.id for p in db.query(models.Publication).filter(
        models.Publication.render_id.in_(render_ids)).all()]
    if not pub_ids:
        return depth
    depth += 1                                       # 有发布
    snap_ids = [s.id for s in db.query(models.MetricSnapshot).filter(
        models.MetricSnapshot.publication_id.in_(pub_ids)).all()]
    if not snap_ids:
        return depth
    depth += 1                                       # 有指标窗口
    runs = [r for r in db.query(models.AnalysisRun).all()
            if set(snap_ids) & {str(x) for x in (r.snapshot_ids or [])}]
    if not runs:
        return depth
    depth += 1                                       # 有分析
    run_ids = {r.id for r in runs}
    if any(run_ids & {str(a) for a in (f.analysis_ids or [])}
           for f in db.query(models.SelectionFeedback).all()):
        depth += 1                                   # 有反馈包
    return depth


def _pick_brief(db: Session, briefs: Sequence[models.ContentBrief]) -> models.ContentBrief:
    """在同一个商品的多条内容里挑**最接近结果**的一条（并列时取较新的）。"""
    scored = []
    for b in briefs:
        scored.append((_chain_depth(db, b.id),
                       b.created_at or datetime.min, b.version or 0, b.id, b))
    scored.sort()
    return scored[-1][-1]


def _primary_product_of(brief: models.ContentBrief) -> str | None:
    """任务书的主商品。

    优先取 ``body.products[].role == "primary"``（辅助商品是合法存在的，
    任务书本来就可以同时挂多个商品）；没有 body 时退回 ``product_ids[0]``。
    """
    body = brief.body or {}
    for item in body.get("products") or []:
        if item.get("role") == "primary" and item.get("product_id"):
            return str(item["product_id"])
    ids = brief.product_ids or []
    return str(ids[0]) if ids else None


def _brief_of_plan(db: Session, plan: models.EditPlan) -> models.ContentBrief:
    brief = db.get(models.ContentBrief, plan.brief_id) if plan.brief_id else None
    if brief is None:
        raise TraceError(
            "BRIEF_NOT_FOUND",
            f"剪辑计划 {plan.id} 指向的任务书不存在（brief_id={plan.brief_id!r}）",
            "计划一经生成不应失去任务书；请检查是否被直接改库删除。")
    return brief


def _spine_from_brief(db: Session, brief: models.ContentBrief) -> dict[str, Any]:
    pid = _primary_product_of(brief)
    if not pid:
        raise TraceError(
            "BRIEF_WITHOUT_PRODUCT",
            f"任务书 {brief.id} 没有记录任何商品",
            "content_briefs.product_ids 为空 ⇒ 这条内容没有归属商品，无法追溯。")
    return {"product_id": pid, "brief_id": brief.id}


def resolve_anchor(db: Session, anchor_kind: str, anchor_id: str) -> dict[str, Any]:
    """把任意锚点归一到 ``(product_id, brief_id)`` 主干，并记下**是怎么走过来的**。

    ``path`` 里每一步都带 ``via``，与 ``links`` 同一口径 —— 让"从哪个结果追到哪条内容"
    这件事本身也是可复核的。
    """
    path: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []

    if anchor_kind == "product":
        product = db.get(models.ContentProduct, anchor_id)
        if product is None:
            raise TraceError("ANCHOR_NOT_FOUND", f"商品 {anchor_id} 不存在")
        briefs = _briefs_of_product(db, product.id)
        if not briefs:
            # 商品存在但还没有任务书：这是**正常的早期阶段**，不是错。
            return {"product_id": product.id, "brief_id": None, "path": path,
                    "others": [], "anchor_label": product.name, "no_brief": True}
        # ⚠️ **不取"最新一版"**：新版任务书刚编辑出来时，计划还在旧版那行上。
        # 取最新会输出"等待排计划"，而实际已有发布 —— 那是静静说错话。
        chosen = _pick_brief(db, briefs)
        others = [{"brief_id": b.id, "version": b.version, "status": b.status,
                   "depth": _chain_depth(db, b.id)}
                  for b in briefs if b.id != chosen.id]
        path.append({"kind": "brief", "id": chosen.id, "via": "content_briefs.product_ids"})
        return {"product_id": product.id, "brief_id": chosen.id, "path": path,
                "others": others, "anchor_label": product.name, "no_brief": False}

    if anchor_kind == "brief":
        brief = db.get(models.ContentBrief, anchor_id)
        if brief is None:
            raise TraceError("ANCHOR_NOT_FOUND", f"内容任务书 {anchor_id} 不存在")
        spine = _spine_from_brief(db, brief)
        return {**spine, "path": path, "others": [], "anchor_label": brief.objective,
                "no_brief": False}

    if anchor_kind == "plan":
        plan = db.get(models.EditPlan, anchor_id)
        if plan is None:
            raise TraceError("ANCHOR_NOT_FOUND", f"剪辑计划 {anchor_id} 不存在")
        brief = _brief_of_plan(db, plan)
        spine = _spine_from_brief(db, brief)
        path.append({"kind": "brief", "id": brief.id, "via": "edit_plans.brief_id"})
        return {**spine, "path": path, "others": [], "anchor_label": plan.status,
                "no_brief": False}

    if anchor_kind == "render":
        render = db.get(models.VideoOut, anchor_id)
        if render is None:
            raise TraceError("ANCHOR_NOT_FOUND", f"成片 {anchor_id} 不存在")
        if not render.plan_id:
            raise TraceError(
                "RENDER_WITHOUT_PLAN",
                f"成片 {render.id} 没有 plan_id（渲染未回填）⇒ 无法从它向上追溯",
                "`video_outs.plan_id` 由渲染那一步回填；为空就是真断链，"
                "不拿「最近的一条计划」顶上。请在渲染侧补回填后再追溯。")
        plan = db.get(models.EditPlan, render.plan_id)
        if plan is None:
            raise TraceError("PLAN_NOT_FOUND",
                             f"成片 {render.id} 指向的剪辑计划 {render.plan_id} 不存在")
        brief = _brief_of_plan(db, plan)
        spine = _spine_from_brief(db, brief)
        path.append({"kind": "plan", "id": plan.id, "via": "video_outs.plan_id"})
        path.append({"kind": "brief", "id": brief.id, "via": "edit_plans.brief_id"})
        return {**spine, "path": path, "others": [], "anchor_label": render.status,
                "no_brief": False}

    if anchor_kind in ("publication", "analysis", "feedback"):
        briefs = _briefs_behind(db, anchor_kind, anchor_id, path)
        if len(briefs) > 1:
            raise TraceError(
                "AMBIGUOUS_ANCHOR",
                f"{anchor_kind} {anchor_id} 背后有 {len(briefs)} 条内容任务书",
                "本模块**不替你挑一条**（挑错就是「沿错误链追溯」）。"
                "请改用更靠近上游的锚点（plan / render 或 brief）分别追溯。"
                f"候选：{[b.id for b in briefs]}")
        brief = briefs[0]
        spine = _spine_from_brief(db, brief)
        path.append({"kind": "brief", "id": brief.id, "via": "publications->renders->plans"})
        return {**spine, "path": path, "others": [], "anchor_label": None,
                "no_brief": False}

    if anchor_kind == "evidence":
        row = db.get(models.ContentEvidence, anchor_id)
        if row is None:
            raise TraceError("ANCHOR_NOT_FOUND", f"内容证据 {anchor_id} 不存在")
        briefs = _briefs_of_product(db, row.product_id)
        chosen = _pick_brief(db, briefs) if briefs else None
        if chosen is not None:
            path.append({"kind": "brief", "id": chosen.id, "via": "content_briefs.product_ids"})
        others = [{"brief_id": b.id, "version": b.version, "status": b.status,
                   "depth": _chain_depth(db, b.id)}
                  for b in briefs if chosen is None or b.id != chosen.id]
        return {"product_id": row.product_id, "brief_id": chosen.id if chosen else None,
                "path": path, "others": others, "anchor_label": row.status,
                "no_brief": chosen is None}

    raise TraceError("ANCHOR_KIND_UNKNOWN", f"未知锚点类型：{anchor_kind}",
                     f"可用：{', '.join(ANCHOR_KINDS)}")


def _briefs_behind(db: Session, kind: str, anchor_id: str,
                   path: list[dict[str, Any]]) -> list[models.ContentBrief]:
    """``publication`` / ``analysis`` / ``feedback`` → 各自背后的任务书（可多条）。"""
    if kind == "publication":
        pub = db.get(models.Publication, anchor_id)
        if pub is None:
            raise TraceError("ANCHOR_NOT_FOUND", f"发布 {anchor_id} 不存在")
        # ⚠️ 这里**没有** "render_id 为空" 的分支：``publications.render_id`` 是
        #    NOT NULL（迁移层就拦住了）⇒ 那种数据在库里根本造不出来。
        #    写一条永远打不到的分支，等于给报告添一条假证据。
        return _briefs_of_renders(db, [pub.render_id], path)

    if kind == "analysis":
        run = db.get(models.AnalysisRun, anchor_id)
        if run is None:
            raise TraceError("ANCHOR_NOT_FOUND", f"分析 {anchor_id} 不存在")
        ids = [str(s) for s in (run.snapshot_ids or []) if s]
        if not ids:
            raise TraceError("ANALYSIS_WITHOUT_SNAPSHOT",
                             f"分析 {run.id} 没有 snapshot_ids ⇒ 无法向上追溯")
        snaps = db.query(models.MetricSnapshot).filter(
            models.MetricSnapshot.id.in_(ids)).all()
        pubs = _uniq([s.publication_id for s in snaps])
        if not pubs:
            raise TraceError("ANALYSIS_WITHOUT_PUBLICATION",
                             f"分析 {run.id} 的快照都没有 publication_id ⇒ 无法向上追溯")
        path.append({"kind": "snapshot", "ids": ids, "via": "analysis_runs.snapshot_ids"})
        renders = _uniq([p.render_id for p in db.query(models.Publication).filter(
            models.Publication.id.in_(pubs)).all()])
        return _briefs_of_renders(db, renders, path)

    if kind == "feedback":
        row = db.get(models.SelectionFeedback, anchor_id)
        if row is None:
            raise TraceError("ANCHOR_NOT_FOUND", f"反馈包 {anchor_id} 不存在")
        ids = [str(a) for a in (row.analysis_ids or []) if a]
        if not ids:
            raise TraceError("FEEDBACK_WITHOUT_ANALYSIS",
                             f"反馈包 {row.id} 没有 analysis_ids ⇒ 无法向上追溯")
        runs = db.query(models.AnalysisRun).filter(
            models.AnalysisRun.id.in_(ids)).all()
        snaps = _uniq([s for r in runs for s in (r.snapshot_ids or [])])
        if not snaps:
            raise TraceError("FEEDBACK_WITHOUT_SNAPSHOT",
                             f"反馈包 {row.id} 背后没有可解析的快照")
        path.append({"kind": "analysis", "ids": ids, "via": "selection_feedback.analysis_ids"})
        snaps_rows = db.query(models.MetricSnapshot).filter(
            models.MetricSnapshot.id.in_(snaps)).all()
        pubs = _uniq([s.publication_id for s in snaps_rows])
        renders = _uniq([p.render_id for p in db.query(models.Publication).filter(
            models.Publication.id.in_(pubs)).all()])
        return _briefs_of_renders(db, renders, path)

    raise TraceError("ANCHOR_KIND_UNKNOWN", f"未知锚点类型：{kind}")


def _briefs_of_renders(db: Session, render_ids: Sequence[str],
                       path: list[dict[str, Any]]) -> list[models.ContentBrief]:
    out: list[models.ContentBrief] = []
    missing: list[str] = []
    for rid in ([r for r in render_ids if r] if render_ids else []):
        vo = db.get(models.VideoOut, rid)
        if vo is None or not vo.plan_id:
            missing.append(str(rid))
            continue
        plan = db.get(models.EditPlan, vo.plan_id)
        if plan is None:
            missing.append(str(rid))
            continue
        brief = db.get(models.ContentBrief, plan.brief_id) if plan.brief_id else None
        if brief is None:
            missing.append(str(rid))
            continue
        out.append(brief)
    if not out:
        raise TraceError(
            "CHAIN_BROKEN_AT_RENDER",
            f"成片 {missing} 都没有可用的 plan_id ⇒ 链路在渲染这一跳断开",
            "`video_outs.plan_id` 为空的成片无法向上追溯；这是真断链，"
            "不用「最近的一条计划」顶替。")
    # 同一份 brief 可能被多版计划引用 ⇒ 去重但保留顺序
    seen: set[str] = set()
    uniq: list[models.ContentBrief] = []
    for b in out:
        if b.id not in seen:
            seen.add(b.id)
            uniq.append(b)
    return uniq


# ================================================================ 主干 → 全链
def _gather(db: Session, *, product_id: str, brief_id: str | None) -> dict[str, Any]:
    """沿**真实列**把这条内容的全部输入版本收上来（不推断、不补）。"""
    product = db.get(models.ContentProduct, product_id)
    brief = db.get(models.ContentBrief, brief_id) if brief_id else None

    variants = db.query(models.ProductVariant).filter(
        models.ProductVariant.product_id == product_id).all()
    variant_ids = [v.id for v in variants]

    facts = db.query(models.ProductFactVersion).filter(
        models.ProductFactVersion.variant_id.in_(variant_ids)).all() if variant_ids else []

    shot_states = db.query(models.ContentBriefShotState).filter(
        models.ContentBriefShotState.brief_id == brief.id).all() if brief else []

    shots = db.query(models.AssetShot).filter(
        models.AssetShot.variant_ids.isnot(None)).all() if variant_ids else []
    shots = [s for s in shots if set(s.variant_ids or []) & set(variant_ids)]

    plans = db.query(models.EditPlan).filter(
        models.EditPlan.brief_id == brief.id).all() if brief else []
    plans.sort(key=lambda p: (p.version or 0, p.created_at or datetime.min))

    renders = db.query(models.VideoOut).filter(
        models.VideoOut.plan_id.in_([p.id for p in plans])).all() if plans else []

    pubs = db.query(models.Publication).filter(
        models.Publication.render_id.in_([r.id for r in renders])).all() if renders else []
    pubs.sort(key=lambda p: (p.published_at or datetime.min, p.id))

    snaps = db.query(models.MetricSnapshot).filter(
        models.MetricSnapshot.publication_id.in_([p.id for p in pubs])).all() if pubs else []
    snaps.sort(key=lambda s: (s.publication_id, s.period_start or datetime.min, s.id))

    snap_ids = {s.id for s in snaps}
    # JSON 列表包含关系在 SQLite / PG 上没有通用写法 ⇒ Python 过滤（本机单店量级）。
    analyses = [r for r in db.query(models.AnalysisRun).all()
                if snap_ids & {str(s) for s in (r.snapshot_ids or [])}]
    analyses.sort(key=lambda r: (r.created_at or datetime.min, r.id))

    analysis_ids = {r.id for r in analyses}
    feedbacks = [f for f in db.query(models.SelectionFeedback).all()
                 if analysis_ids & {str(a) for a in (f.analysis_ids or [])}]
    feedbacks.sort(key=lambda f: (f.created_at or datetime.min, f.id))

    evidences = db.query(models.ContentEvidence).filter(
        models.ContentEvidence.product_id == product_id).all()

    # ---- T36 第三段：店主确认的行动回执 + 哪些轮引用了它们 ----
    # ⚠️ 两个口径**不同**，不能混成一个列表：
    #    - ``action_receipts`` 按**商品**收 —— 一条回执可能被好几轮引用。
    #    - ``receipt_refs`` 按**本轮**收 —— 这一轮引用了哪些回执。
    #    - ``receipt_citations`` 是商品级反向索引 —— 判「至少一条被引用」用它，
    #      用本轮引用去判会把「别的轮已经引用了」误报成「还没被引用」。
    receipts = CA.receipts_of_product(db, product_id)
    receipt_refs = CA.refs_of_brief(db, brief.id) if brief is not None else []
    receipt_citations = CA.refs_map_of_product(
        db, product_id, receipt_ids=[r.id for r in receipts])

    return {
        "product": product, "brief": brief,
        "variants": variants, "facts": facts,
        "shot_states": shot_states, "shots": shots,
        "plans": plans, "renders": renders, "pubs": pubs,
        "snaps": snaps, "analyses": analyses, "feedbacks": feedbacks,
        "evidences": evidences,
        "action_receipts": receipts,
        "receipt_refs": receipt_refs,
        "receipt_citations": receipt_citations,
    }


def _build_nodes(g: dict[str, Any]) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    p = g["product"]
    if p is not None:
        nodes.append(_node("product", p.id, version=p.version,
                           status=p.production_state, label=p.name))
    for v in g["variants"]:
        nodes.append(_node("variant", v.id, status=v.arrival_state,
                           label=v.variant_key, arrival_confirmed_by=v.arrival_confirmed_by))
    for f in g["facts"]:
        nodes.append(_node("fact_version", f.id, version=f.version,
                           status=("APPROVED" if f.approved_at else "DRAFT"),
                           label=f.facts_hash[:12] if f.facts_hash else None,
                           approved_by=f.approved_by, approved_at=_iso(f.approved_at)))
    b = g["brief"]
    if b is not None:
        nodes.append(_node("brief", b.id, version=b.version, status=b.status,
                           label=b.objective, body_hash=(b.body_hash or "")[:12] or None))
    for s in g["shot_states"]:
        nodes.append(_node("shot_state", s.id, version=s.version, status=s.shoot_state,
                           label=f"seq={s.seq}",
                           reshoot_reason=s.reshoot_reason, updated_by=s.updated_by))
    for s in g["shots"]:
        nodes.append(_node("shot", s.id, version=s.version, status=s.status,
                           label=f"{s.start_ms}-{s.end_ms}ms",
                           asset_id=s.asset_id, variant_ids=list(s.variant_ids or [])))
    for p_ in g["plans"]:
        nodes.append(_node("plan", p_.id, version=p_.version, status=p_.status,
                           label=f"brief_v{p_.brief_version}",
                           brief_version=p_.brief_version,
                           input_hash=(p_.input_hash or "")[:12] or None))
    for r in g["renders"]:
        nodes.append(_node("render", r.id, status=r.status, label=r.binding_state,
                           plan_id=r.plan_id, file_path=r.file_path))
    for pub in g["pubs"]:
        nodes.append(_node("publication", pub.id, status=pub.status,
                           label=pub.platform_video_id,
                           platform=pub.platform, published_at=_iso(pub.published_at),
                           render_id=pub.render_id))
    for s in g["snaps"]:
        nodes.append(_node("snapshot", s.id, version=s.revision, status=s.scope,
                           label=f"{_iso(s.period_start)}~{_iso(s.period_end)}",
                           publication_id=s.publication_id,
                           source_cutoff_at=_iso(s.source_cutoff_at)))
    for a in g["analyses"]:
        nodes.append(_node("analysis", a.id, version=a.analysis_version,
                           status=a.verdict, label=a.window,
                           snapshot_ids=list(a.snapshot_ids or [])))
    for f in g["feedbacks"]:
        nodes.append(_node("feedback", f.id, version=f.schema_version, status=f.status,
                           label=(f.package_hash or "")[:12] or None,
                           receipt_at=_iso(f.receipt_at), receipt_actor=f.receipt_actor))
    for e in g["evidences"]:
        # ⚠️ 与前面**并列**的一门事实（P8.4）：它不覆盖原评分口径，别把它读成链上一环。
        nodes.append(_node("content_evidence", e.id, version=e.schema_version,
                           status=e.status, label=(e.evidence_hash or "")[:12] or None,
                           parallel_to=list(e.parallel_to or [])))
    for r in g["action_receipts"]:
        # 「店主确认了什么行动」——``status`` 放 action 本身，因为回执没有别的状态：
        # 它一登记就是已确认的（DRAFT 态是没有意义的，谁会在草稿上下决定）。
        nodes.append(_node("receipt", r.id, version=r.schema_version,
                           status=r.action, label=r.decided_by,
                           decided_at=_iso(r.decided_at),
                           basis=list(r.basis or [])))
    return nodes


def _build_links(g: dict[str, Any],
                 nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    links: list[dict[str, Any]] = []
    b = g["brief"]
    for v in g["variants"]:
        links.append(_link(_ref("product", g["product"].id), _ref("variant", v.id),
                           "product_variants.product_id"))
        for f in g["facts"]:
            if f.variant_id == v.id:
                links.append(_link(_ref("variant", v.id), _ref("fact_version", f.id),
                                   "product_fact_versions.variant_id"))
    if b is not None:
        for vid in (b.variant_ids or []):
            links.append(_link(_ref("variant", str(vid)), _ref("brief", b.id),
                               "content_briefs.variant_ids", via_kind="shared_list"))
        for fid in (b.fact_version_ids or []):
            links.append(_link(_ref("fact_version", str(fid)), _ref("brief", b.id),
                               "content_briefs.fact_version_ids", via_kind="shared_list"))
        for s in g["shot_states"]:
            links.append(_link(_ref("brief", b.id), _ref("shot_state", s.id),
                               "content_brief_shot_states.brief_id"))
        for s in g["shots"]:
            links.append(_link(_ref("brief", b.id), _ref("shot", s.id),
                               "asset_shots.variant_ids ∩ content_briefs.variant_ids",
                               via_kind="shared_list"))
        for p_ in g["plans"]:
            links.append(_link(_ref("brief", b.id), _ref("plan", p_.id),
                               "edit_plans.brief_id"))
    for r in g["renders"]:
        if r.plan_id:
            links.append(_link(_ref("plan", r.plan_id), _ref("render", r.id),
                               "video_outs.plan_id"))
    for pub in g["pubs"]:
        if pub.render_id:
            links.append(_link(_ref("render", pub.render_id), _ref("publication", pub.id),
                               "publications.render_id"))
    for s in g["snaps"]:
        if s.publication_id:
            links.append(_link(_ref("publication", s.publication_id),
                               _ref("snapshot", s.id), "metric_snapshots.publication_id"))
    for a in g["analyses"]:
        for sid in (a.snapshot_ids or []):
            links.append(_link(_ref("snapshot", str(sid)), _ref("analysis", a.id),
                               "analysis_runs.snapshot_ids", via_kind="shared_list"))
    for f in g["feedbacks"]:
        for aid in (f.analysis_ids or []):
            links.append(_link(_ref("analysis", str(aid)), _ref("feedback", f.id),
                               "selection_feedback.analysis_ids", via_kind="shared_list"))
    if g["product"] is not None:
        for e in g["evidences"]:
            links.append(_link(_ref("product", g["product"].id),
                               _ref("content_evidence", e.id),
                               "content_evidence.product_id"))
            for pid in (e.publication_ids or []):
                links.append(_link(_ref("publication", str(pid)),
                                   _ref("content_evidence", e.id),
                                   "content_evidence.publication_ids",
                                   via_kind="shared_list"))

    # ---- T36 第三段：回执被下一轮引用；回执的依据指向链上的事实 ----
    # ⚠️ 集合用 ``n["ref"]``（``kind:id``），**不是** ``n["id"]``（裸 id）。
    #    这里用错会静默失效：``_ref()`` 造的是带前缀的串，与裸 id 永远不相等，
    #    于是下面每条 basis 边都被跳过，而图看起来"只是少了几条边"。
    #    本批实测撞过：``actions.basis_outside_this_chain`` 把所有依据都报成链外。
    known = {n["ref"] for n in nodes}
    for ref in g["receipt_refs"]:
        links.append(_link(_ref("receipt", str(ref.receipt_id)),
                           _ref("brief", str(ref.brief_id)),
                           "content_brief_receipt_refs.brief_id"))
    for r in g["action_receipts"]:
        for token in (r.basis or []):
            kind, _, ident = str(token).partition(":")
            # ⚠️ 只连**本链上真的有**的依据节点。依据可能指向另一轮的分析 ——
            #    那种情况在 ``actions.external_basis`` 里**点名**，这里不硬连。
            #    硬连会造出一条指向不存在节点的边，图就自相矛盾（比缺一条边更坏）。
            src = _ref(kind, ident)
            if src in known:
                links.append(_link(src, _ref("receipt", str(r.id)),
                                   "content_action_receipts.basis",
                                   via_kind="shared_list"))
    return links


def _consistency(db: Session, g: dict[str, Any], expected_pid: str) -> dict[str, Any]:
    """「每一步均有**同一内容商品**」—— 这里真的去核对，不是只看列表非空。"""
    mismatches: list[dict[str, Any]] = []
    uncheckable: list[dict[str, Any]] = []

    links = {link.content_product_id: link.source_record_id
             for link in db.query(models.SourceProductLink)
             .filter(models.SourceProductLink.content_product_id == expected_pid).all()}
    allowed = set(links.values())
    srid_to_pid: dict[str, str] = {}
    for link in db.query(models.SourceProductLink).all():
        if link.source_record_id:
            srid_to_pid.setdefault(link.source_record_id, link.content_product_id)

    for pub in g["pubs"]:
        pm = pub.product_mapping or {}
        srid = pm.get("source_record_id") if isinstance(pm, dict) else None
        if not srid:
            # 不是不一致，是**没法核对** —— 两者必须分开记，否则会变成"默认通过"。
            uncheckable.append({"kind": "publication", "id": pub.id,
                                "reason": "product_mapping 里没有 source_record_id"})
            continue
        if srid in allowed:
            continue
        owner = srid_to_pid.get(str(srid))
        mismatches.append({
            "kind": "publication", "id": pub.id,
            "expected_product_id": expected_pid, "found_product_id": owner,
            "via": "publications.product_mapping.source_record_id",
            "detail": (f"这条发布映射到源记录 {srid}，它不属于商品 {expected_pid}"
                       if owner else
                       f"这条发布映射到源记录 {srid}，该源记录没有映射到任何商品"),
        })

    b = g["brief"]
    brief_variants = {str(v) for v in (b.variant_ids or [])} if b else set()
    for s in g["shots"]:
        outside = {str(v) for v in (s.variant_ids or [])} - brief_variants
        if outside and brief_variants:
            uncheckable.append({
                "kind": "shot", "id": s.id,
                "reason": f"镜头带了任务书之外的规格 {sorted(outside)}",
                "detail": "集合相交仍成立，但这条镜头的归属不唯一 ⇒ 不当作一致证据",
            })

    return {
        "expected_product_id": expected_pid,
        "checked_publications": len(g["pubs"]),
        "consistent": not mismatches,
        "mismatches": mismatches,
        "uncheckable": uncheckable,
    }


#: 版本号是**整数自增**的阶段。其余阶段的"版本"是字符串标签，单列（见 ``_versions_of``）。
INT_VERSION_KINDS: tuple[str, ...] = ("brief", "plan", "fact_version",
                                      "shot_state", "shot", "snapshot")


def _versions_of(nodes: Sequence[dict[str, Any]]) -> dict[str, list[Any]]:
    """各阶段的**版本集合**（去重排序，不做任何推断）。

    ⚠️ ``analysis_runs.analysis_version`` 是 ``VARCHAR(32)``（字符串标签），
    不是自增号。把它硬当 int 收集会在 ``isinstance`` 那里被**静默丢掉** ——
    输出里少一个键，看起来却像"本来就没有"。所以按类型分开收：
    整数自增的进 ``INT_VERSION_KINDS``，字符串标签进 ``analysis_version`` / ``schema_version``。
    """
    out: dict[str, list[Any]] = {
        kind: sorted({int(n["version"]) for n in nodes
                      if n["kind"] == kind and isinstance(n["version"], int)
                      and not isinstance(n["version"], bool)})
        for kind in INT_VERSION_KINDS
    }
    out["analysis_version"] = sorted({str(n["version"]) for n in nodes
                                      if n["kind"] == "analysis"
                                      and n["version"] is not None})
    out["schema_version"] = sorted({str(n["version"]) for n in nodes
                                    if n["kind"] in ("feedback", "content_evidence",
                                                     "receipt")
                                    and n["version"] is not None})
    return out


def _untraceable_publications(db: Session, g: dict[str, Any],
                              expected_pid: str) -> list[dict[str, Any]]:
    """**归属于本商品、却追溯不到计划**的发布。

    为什么要单独查：从商品往下走时，只找得到"计划 → 成片 → 发布"这条正常路。
    ``plan_id`` 为空的成片**根本不会出现在链上** —— 于是"有一条发布追不到脚本"
    会表现成"这个商品没有发布"，看起来一切正常。这类沉默必须被点名。

    排除"属于本商品但属于**另一条内容**"的发布：那不是断链，是另一条分支，
    已经在 ``notes`` 的 ``PRODUCT_HAS_OTHER_CONTENT`` 里说明。
    """
    srids = {link.source_record_id for link in db.query(models.SourceProductLink)
             .filter(models.SourceProductLink.content_product_id == expected_pid).all()}
    if not srids:
        return []
    on_chain = {p.id for p in g["pubs"]}
    out: list[dict[str, Any]] = []
    for pub in db.query(models.Publication).all():
        pm = pub.product_mapping or {}
        srid = pm.get("source_record_id") if isinstance(pm, dict) else None
        if srid not in srids or pub.id in on_chain:
            continue
        render = (db.get(models.VideoOut, pub.render_id)
                  if pub.render_id else None)
        if render is None:
            out.append({"publication_id": pub.id, "render_id": pub.render_id,
                        "reason": "这条发布的成片记录不存在"})
        elif not render.plan_id:
            out.append({"publication_id": pub.id, "render_id": pub.render_id,
                        "reason": "成片没有 plan_id（渲染未回填）⇒ 追不到它照哪份脚本拍的"})
    return out


def _broken_and_waiting(db: Session, g: dict[str, Any], expected_pid: str
                        ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """真的断链（``broken``）与"还没发生"（``waiting``）**分开**。

    ⚠️ 混在一起的后果：未发布被读成"链路坏了"，或反过来真断链被读成"再等等"。
    """
    broken: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []

    if g["product"] is None:
        broken.append({"code": "PRODUCT_NOT_FOUND", "stage": "product",
                       "detail": "锚点指向的商品已不存在"})
        return broken, waiting

    if g["brief"] is None:
        waiting.append({"code": "WAITING_BRIEF", "stage": "brief",
                        "detail": WAITING["WAITING_BRIEF"]})
        return broken, waiting

    if not g["facts"]:
        waiting.append({"code": "WAITING_FACT", "stage": "fact_version",
                        "detail": WAITING["WAITING_FACT"]})
    elif not any(f.approved_at for f in g["facts"]):
        waiting.append({"code": "WAITING_FACT", "stage": "fact_version",
                        "detail": "事实版本都没有 approved_at ⇒ 等待核准"})

    # ⚠️ 这个检查必须放在**任何"没有下一段就 return"之前**：
    #    ``plan_id`` 为空的成片根本不会进 ``g["renders"]``，等走到渲染那一段时
    #    函数早就 return 了 —— 于是"有一条发布追不到脚本"会静默消失。
    for orphan in _untraceable_publications(db, g, expected_pid):
        broken.append({"code": "PUBLICATION_WITHOUT_TRACEABLE_PLAN",
                       "stage": "publication", **orphan})

    not_arrived = [v for v in g["variants"] if v.arrival_state != "ARRIVED"]
    if not_arrived:
        waiting.append({"code": "WAITING_ARRIVAL", "stage": "variant",
                        "detail": WAITING["WAITING_ARRIVAL"],
                        "variants": [v.id for v in not_arrived]})

    pending_shots = [s for s in g["shot_states"] if s.shoot_state != "SHOT"]
    if pending_shots:
        waiting.append({"code": "WAITING_SHOOT", "stage": "shot",
                        "detail": WAITING["WAITING_SHOOT"],
                        "pending": [{"seq": s.seq, "state": s.shoot_state}
                                    for s in pending_shots]})

    if not g["plans"]:
        waiting.append({"code": "WAITING_PLAN", "stage": "plan",
                        "detail": WAITING["WAITING_PLAN"]})
        return broken, waiting

    if not g["renders"]:
        waiting.append({"code": "WAITING_RENDER", "stage": "render",
                        "detail": WAITING["WAITING_RENDER"]})
        return broken, waiting

    for r in g["renders"]:
        if not r.plan_id:
            broken.append({"code": "RENDER_WITHOUT_PLAN", "stage": "render",
                           "detail": f"成片 {r.id} 的 plan_id 为空（渲染未回填）",
                           "hint": "真断链，不用「最近的一条计划」顶替"})

    if not g["pubs"]:
        waiting.append({"code": "WAITING_PUBLISH", "stage": "publication",
                        "detail": WAITING["WAITING_PUBLISH"]})
        return broken, waiting

    if not g["snaps"]:
        waiting.append({"code": "WAITING_WINDOW", "stage": "snapshot",
                        "detail": WAITING["WAITING_WINDOW"]})
        return broken, waiting

    if not g["analyses"]:
        waiting.append({"code": "WAITING_ANALYSIS", "stage": "analysis",
                        "detail": WAITING["WAITING_ANALYSIS"]})
        return broken, waiting

    if not g["feedbacks"]:
        waiting.append({"code": "WAITING_FEEDBACK", "stage": "feedback",
                        "detail": WAITING["WAITING_FEEDBACK"]})
        return broken, waiting

    imported = [f for f in g["feedbacks"] if f.status == "RECEIPT_IMPORTED"]
    if not imported:
        waiting.append({"code": "WAITING_RECEIPT", "stage": "feedback",
                        "detail": WAITING["WAITING_RECEIPT"],
                        "feedbacks": [f.id for f in g["feedbacks"]]})
        # ⚠️ 这里**不**继续判行动回执：反馈包还没被店主确认，就谈「他确认了
        #    什么行动」等于跳过了前一步。T36 的语序是「…反馈包」→「至少一个…回执」。
        return broken, waiting

    # ---- T36 第三段：店主确认的行动回执 → 被下一轮研究/拍摄任务引用 ----
    # ⚠️ 位置是判据的一部分：必须在**所有**「没有下一段就 return」之后。
    #    放在前面会被那些 return 挡掉，变成一条**永远打不到**的死判据 ——
    #    批 1 在 ``PUBLICATION_WITHOUT_TRACEABLE_PLAN`` 上踩过同一个坑。
    receipts = g["action_receipts"]
    if not receipts:
        waiting.append({"code": "WAITING_ACTION_RECEIPT",
                        "stage": "action_receipt",
                        "detail": WAITING["WAITING_ACTION_RECEIPT"]})
    elif not any(g["receipt_citations"].get(str(r.id)) for r in receipts):
        # ⚠️ 用**商品级**反向索引判「至少一条被引用」，不用本轮的 ``receipt_refs``：
        #    回执被**别的**轮引用过时，用本轮去判会误报成「还没被引用」。
        waiting.append({"code": "WAITING_NEXT_ROUND_REF",
                        "stage": "action_receipt",
                        "detail": WAITING["WAITING_NEXT_ROUND_REF"],
                        "receipts": [r.id for r in receipts]})

    return broken, waiting


def _actions_section(g: dict[str, Any],
                     nodes: list[dict[str, Any]]) -> dict[str, Any]:
    """T36 第三段的三问，逐个给答案（**不问就不编**）。

    1. 店主确认了什么行动？（``receipts``）
    2. 这条回执被**哪几轮**任务书引用了？（``cited_by``，可多轮）
    3. 我这一轮引用了谁？（``cited_by_this_brief``）
    """
    known = {n["ref"] for n in nodes}
    citations = g["receipt_citations"]
    cited_here = {str(r.receipt_id) for r in g["receipt_refs"]}
    rows: list[dict[str, Any]] = []
    external: list[dict[str, Any]] = []
    for r in g["action_receipts"]:
        cites = citations.get(str(r.id), [])
        outside: list[str] = []
        for token in (r.basis or []):
            kind, _, ident = str(token).partition(":")
            if _ref(kind, ident) not in known:
                outside.append(str(token))
                external.append({
                    "receipt_id": r.id, "basis": str(token),
                    "why": "该依据不在本链上（可能属于同商品的另一轮内容）",
                })
        rows.append({
            "receipt_id": r.id, "action": r.action,
            "decided_by": r.decided_by, "decided_at": _iso(r.decided_at),
            "reason": r.reason, "basis": list(r.basis or []),
            "done_when": CA.ACTIONS_DONE_WHEN.get(r.action),
            "cited_by": [
                {"brief_id": c.brief_id, "note": c.note,
                 "via": "content_brief_receipt_refs.brief_id"} for c in cites],
            "cited_count": len(cites),
            "cited_by_this_brief": str(r.id) in cited_here,
            "basis_outside_this_chain": outside,
        })
    return {
        "receipts": rows,
        "counts": {
            "receipts": len(rows),
            "cited": sum(1 for r in rows if r["cited_count"]),
            "cited_by_this_brief": len(cited_here),
        },
        "external_basis": external,
        "note": ("「被引用」只说明下一轮任务书**指回了**这条回执，"
                 "不说明这一轮做得更好 —— 效果要比下一轮的真实指标。"
                 "本段没有任何评分或策略字段（T36：不要求激活策略或改评分）。"),
    }


def _stage_of(g: dict[str, Any], broken: list[dict[str, Any]],
              waiting: list[dict[str, Any]]) -> tuple[str, bool]:
    """当前停在哪一阶段 + 是否已"回执闭环"。

    ⚠️ ``closed=True`` 只表示**记录层面**闭环（回执已导入），
    **不表示**经营效果已验证，也不表示端到端通过。
    """
    if broken:
        return broken[0]["stage"], False
    if g["brief"] is None:
        return "product", False
    if any(w["code"] in ("WAITING_FACT", "WAITING_ARRIVAL") for w in waiting):
        return "variant", False
    if any(w["code"] == "WAITING_SHOOT" for w in waiting):
        return "shot", False
    if not g["plans"]:
        return "brief", False
    if not g["renders"]:
        return "plan", False
    if not g["pubs"]:
        return "render", False
    if not g["snaps"]:
        return "publication", False
    if not g["analyses"]:
        return "snapshot", False
    if not g["feedbacks"]:
        return "analysis", False
    if not any(f.status == "RECEIPT_IMPORTED" for f in g["feedbacks"]):
        return "feedback", False
    # ⚠️ 这里**不**加"行动回执"分支，是一个刻意的判断：
    #    ``closed`` 说的是「**这一条内容链**的记录层面是否闭合」，而"回执被下一轮
    #    引用"是**跨轮**的关系 —— 它不属于单条链的顺序阶段。把它并进 ``closed``，
    #    会让「这条链闭环了没有」这个问题有两个答案。
    #    行动层的缺口由 ``waiting``（WAITING_ACTION_RECEIPT / WAITING_NEXT_ROUND_REF）
    #    与 ``actions`` 段表达，两者不重叠、不互相覆盖。
    return "feedback", True


# ================================================================ T36 三段可查
def _fact_entry(facts: dict[str, Any], field: str) -> tuple[Any, Any]:
    """事实字段形如 ``{"value": …, "source": …}``（与 ``content_brief._fact_value`` 同口径）。"""
    entry = (facts or {}).get(field)
    if isinstance(entry, dict):
        return entry.get("value"), entry.get("source")
    return entry, None


def _resolve_refs(fact_refs: Sequence[str], *, variant_id: str | None,
                  sources: dict[str, dict[str, Any]],
                  known: dict[str, models.ProductFactVersion]) -> tuple[list, list]:
    """把 ``fact_refs``（字段名）落成**具体取值 + 事实版本**。解不出就进 ``unresolved``。"""
    src = sources.get(str(variant_id)) if variant_id else None
    fv = known.get(str(src.get("fact_version_id"))) if src else None
    resolved, unresolved = [], []
    for field in fact_refs or []:
        if fv is None:
            unresolved.append(str(field))
            continue
        value, source = _fact_entry(fv.facts or {}, str(field))
        if value in (None, "", []):
            unresolved.append(str(field))
            continue
        resolved.append({
            "field": str(field), "value": value, "source": source,
            "fact_version_id": fv.id, "fact_version": fv.version,
            "approved": fv.approved_at is not None,
        })
    return resolved, unresolved


def claim_basis(brief: models.ContentBrief,
                fact_versions: Sequence[models.ProductFactVersion]) -> dict[str, Any]:
    """「**某条口播依据**」：每句口播 → 用到的事实字段 → 具体取值与来源。

    依据不是"看着像"：句子上本来就带 ``fact_refs``（字段名），事实版本上带着
    ``{"value","source"}``。两处都有名字，才叫可追溯。
    """
    body = brief.body or {}
    sources = {str(s.get("variant_id")): s for s in (body.get("fact_sources") or [])}
    known = {f.id: f for f in fact_versions}

    def _entry(text: str, refs: Sequence[str], variant_id: str | None, **extra: Any):
        resolved, unresolved = _resolve_refs(refs, variant_id=variant_id,
                                             sources=sources, known=known)
        out = {"text": text, "fact_refs": list(refs or []),
               "basis": resolved, "unresolved": unresolved}
        out.update(extra)
        return out

    mc = body.get("main_claim") or {}
    main = _entry(mc.get("text") or "", mc.get("fact_refs") or [],
                  mc.get("variant_id"), id=mc.get("id", "main_claim"))

    openings = [_entry(o.get("text") or "", mc.get("fact_refs") or [],
                       mc.get("variant_id"), id=o.get("id"),
                       claim_ref=o.get("claim_ref"))
                for o in (body.get("openings") or [])]

    lines = [_entry(ln.get("text") or "", ln.get("fact_refs") or [], ln.get("variant_id"),
                    segment=ln.get("segment"), role=ln.get("role"),
                    kind=ln.get("kind"),
                    pending_confirmation=bool(ln.get("pending_confirmation")))
             for ln in (body.get("spoken_lines") or [])]

    total_unresolved = (len(main["unresolved"])
                        + sum(len(o["unresolved"]) for o in openings)
                        + sum(len(x["unresolved"]) for x in lines))
    return {
        "main_claim": main, "openings": openings, "spoken_lines": lines,
        "unresolved_total": total_unresolved,
        # CTA 类口播**本来就不报事实**（行动引导），所以 unresolved 不为 0 时
        # 要能看出是不是这一类，否则会被读成"事实缺失"。
        "note": "CTA 段的口播按设计不带 fact_refs；unresolved 只统计非 CTA 段缺字段的情况。",
    }


def shot_origins(plan: models.EditPlan, shots: Sequence[models.AssetShot],
                 assets: dict[str, models.Asset], *, check_files: bool = True) -> dict[str, Any]:
    """「**某镜头原片**」：计划里的每个片段 → 镜头 → 原片文件与时间范围。"""
    by_id = {s.id: s for s in shots}
    segs: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for seg in (plan.segments or []):
        shot_id = seg.get("shot_id")
        shot = by_id.get(str(shot_id)) if shot_id else None
        if shot is None:
            missing.append({"section_id": seg.get("section_id"), "shot_id": shot_id,
                            "reason": "计划引用的镜头在 asset_shots 里找不到"})
            continue
        asset = assets.get(str(shot.asset_id)) if shot.asset_id else None
        path = asset.file_path if asset is not None else None
        available = None
        if check_files and path:
            try:
                available = Path(path).exists()
            except OSError:                      # 权限/非法字符：按"查不了"记，不按"不存在"
                available = None
        if asset is None:
            missing.append({"section_id": seg.get("section_id"), "shot_id": shot.id,
                            "reason": "镜头引用的素材在 assets 里找不到"})
        segs.append({
            "section_id": seg.get("section_id"), "label": seg.get("label"),
            "shot_id": shot.id, "asset_id": shot.asset_id,
            "file_path": path,
            "source_in_ms": seg.get("source_in_ms"),
            "source_out_ms": seg.get("source_out_ms"),
            "shot_status": shot.status, "shot_quality": shot.quality,
            "variant_ids": list(seg.get("variant_ids") or []),
            "claim_ids": list(seg.get("claim_ids") or []),
            # 文件没了不等于链路断了 —— 分开记，别互相污染。
            "file_available": available,
        })
    return {"plan_id": plan.id, "plan_version": plan.version,
            "brief_version": plan.brief_version, "segments": segs,
            "unresolved": missing}


def conclusion_metrics(run: models.AnalysisRun,
                       snaps: Sequence[models.MetricSnapshot]) -> dict[str, Any]:
    """「**某结论指标**」：结论用到哪些快照、每个快照的原始数值与比率。"""
    rows: list[dict[str, Any]] = []
    for s in snaps:
        rate, reason = None, None
        if s.plays is None:
            reason = "plays 缺失（不是 0）"
        elif s.plays <= 0:
            reason = "plays 明确为 0 ⇒ 比率不可算（不是缺失）"
        elif s.likes is None:
            reason = "likes 缺失（不是 0）"
        else:
            rate = round(s.likes / s.plays, 6)
        rows.append({
            "snapshot_id": s.id, "publication_id": s.publication_id,
            "video_out_id": s.video_out_id,
            "period_start": _iso(s.period_start), "period_end": _iso(s.period_end),
            "source_cutoff_at": _iso(s.source_cutoff_at),
            "plays": s.plays, "likes": s.likes,
            "comments": s.comments, "shares": s.shares,
            "rate": rate, "rate_unavailable_reason": reason,
        })
    return {"analysis_id": run.id, "verdict": run.verdict, "window": run.window,
            "analysis_version": run.analysis_version,
            "dataset_hash": run.dataset_hash,
            "snapshots": rows,
            # 「少样本保持观察」是判据，不是建议 ⇒ 原样带出，不在追溯层改写。
            "verdict_note": ("样本不足 5 条时程序只会给 OBSERVATION（不称显著）；"
                             "本字段原样来自 analysis_runs，追溯层不改写结论。")}


# ================================================================ 主入口
def trace_chain(db: Session, *, anchor_kind: str, anchor_id: str,
                check_files: bool = True) -> dict[str, Any]:
    """从任意**结果**出发，重建它的全部输入版本。

    ``anchor_kind`` 见 ``ANCHOR_KINDS``（封闭集合）。
    ``check_files=False`` 时不 stat 原片（批量场景用，避免网络盘拖慢）。
    """
    if not anchor_id or not str(anchor_id).strip():
        raise TraceError("INVALID_FIELD", "锚点 id 不能为空")

    # ⚠️ 锚点白名单**只在** ``resolve_anchor`` 的兜底分支里判一处。
    #    这里不再重复判一次 —— 两处判同一件事，注入只能打中一处，
    #    断言就变成不可证伪的"双保险"（铁律 68 的反面）。

    resolved = resolve_anchor(db, anchor_kind, str(anchor_id))
    product_id = resolved["product_id"]
    brief_id = resolved["brief_id"]

    g = _gather(db, product_id=product_id, brief_id=brief_id)
    nodes = _build_nodes(g)
    links = _build_links(g, nodes)
    broken, waiting = _broken_and_waiting(db, g, product_id)
    stage, closed = _stage_of(g, broken, waiting)
    consistency = _consistency(db, g, product_id)

    notes: list[dict[str, Any]] = []
    b = g["brief"]
    plans = g["plans"]
    if b is not None and plans:
        latest = plans[-1]
        if latest.brief_version != b.version:
            notes.append({
                "code": "PLAN_BUILT_ON_OLDER_BRIEF",
                "detail": (f"最新计划照的是任务书 v{latest.brief_version}，"
                           f"而当前任务书是 v{b.version} ⇒ 计划不是照最新版排的"),
                "plan_id": latest.id, "plan_brief_version": latest.brief_version,
                "brief_version": b.version,
                "impact": "这是**需要说明**的事，不是断链（旧版任务书仍是一份真实输入）。",
            })
    if resolved.get("others"):
        notes.append({
            "code": "PRODUCT_HAS_OTHER_CONTENT",
            "detail": (f"该商品还有 {len(resolved['others'])} 条更早的内容任务书；"
                       "本链只沿最新一条展开 —— 不要把它读成「这个商品只有一条内容」"),
            "others": resolved["others"],
        })

    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "anchor": {"kind": anchor_kind, "id": str(anchor_id)},
        "spine": {
            "product_id": product_id, "brief_id": brief_id,
            "brief_version": (b.version if b is not None else None),
            "path": resolved["path"],
        },
        "nodes": nodes,
        "links": links,
        "versions": _versions_of(nodes),
        "product_consistency": consistency,
        # T36 第三段：店主确认的行动 + 被下一轮引用。**只读重建**，本模块不写它。
        "actions": _actions_section(g, nodes),
        "broken": broken,
        "waiting": waiting,
        "completeness": {
            "stage": stage,
            "closed": closed,
            "waiting_reason": (waiting[-1]["code"] if waiting else None),
            "waiting_detail": (waiting[-1]["detail"] if waiting else None),
            "note": ("closed=True 只表示**记录层面**回执已导入；"
                     "不表示经营效果已验证，也不表示端到端通过。"),
        },
        "notes": notes,
    }

    # ---- T36 第二句的三段可查（有哪段给哪段，缺就明说缺） ----
    assets: dict[str, models.Asset] = {}
    if g["shots"]:
        ids = _uniq([s.asset_id for s in g["shots"]])
        # ⚠️ ``assets.id`` 是 INTEGER，键统一转字符串 —— 否则 ``get(str(...))``
        # 永远取不到，而"取不到"会被写成"原片找不到"，看起来像素材真的丢了。
        assets = {str(a.id): a for a in db.query(models.Asset).filter(
            models.Asset.id.in_(ids)).all()}
    lookups: dict[str, Any] = {
        "claim_basis": claim_basis(b, g["facts"]) if b is not None else None,
        "shot_origins": None,
        "conclusion_metrics": None,
    }
    if plans:
        lookups["shot_origins"] = shot_origins(plans[-1], g["shots"], assets,
                                               check_files=check_files)
    if g["analyses"]:
        chosen = g["analyses"][-1]
        if anchor_kind == "analysis":
            chosen = next((r for r in g["analyses"] if r.id == str(anchor_id)), chosen)
        ids = {str(s) for s in (chosen.snapshot_ids or [])}
        lookups["conclusion_metrics"] = conclusion_metrics(
            chosen, [s for s in g["snaps"] if s.id in ids])
    lookups["missing"] = [k for k, v in lookups.items()
                          if v is None and k != "missing"]
    out["lookups"] = lookups
    out["no_brief"] = bool(resolved.get("no_brief"))
    return out


def trace_product_summary(db: Session, product_id: str) -> dict[str, Any]:
    """一个商品的全部内容各自的阶段（**不合并成一句"已完成"**）。"""
    product = db.get(models.ContentProduct, product_id)
    if product is None:
        raise TraceError("ANCHOR_NOT_FOUND", f"商品 {product_id} 不存在")
    briefs = _briefs_of_product(db, product_id)
    rows = []
    for b in briefs:
        g = _gather(db, product_id=product_id, brief_id=b.id)
        broken, waiting = _broken_and_waiting(db, g, product_id)
        stage, closed = _stage_of(g, broken, waiting)
        rows.append({
            "brief_id": b.id, "brief_version": b.version, "status": b.status,
            "stage": stage, "closed": closed,
            "waiting_reason": (waiting[-1]["code"] if waiting else None),
            "broken": [x["code"] for x in broken],
        })
    return {"product_id": product_id, "name": product.name,
            "content_count": len(rows), "contents": rows,
            # T36 第三段的全景：该商品所有行动回执 + 各自被哪几轮引用。
            # ⚠️ 按**商品**给，不按某一条内容给 —— 一条回执常被好几轮引用。
            "actions": CA.describe(db, product_id)}
