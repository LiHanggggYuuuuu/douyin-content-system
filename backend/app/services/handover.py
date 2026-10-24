# -*- coding: utf-8 -*-
"""未完成项移交件（P9.2）；T36 预期「**列出明确未完成项，不颁发端到端通过**」。

## 这份东西解决什么问题

``trace_chain()`` 已经会输出 ``waiting[]``，但它只说「**等什么**」。
手册 §13 的八条清单里有几类事实**链上根本没有状态可查**（真实自动发现可用性、
耗时/改稿/补拍基线、备份恢复手册、回执被下一轮引用）。
所以「把 waiting[] 打印成一张纸」会**漏掉一半**，而漏掉的那一半恰好是 T36
第四段明确要记的。

本模块因此做三件事，**不重新遍历一遍链**：

1. 逐条内容取 ``trace_chain()`` 的 ``waiting[]`` / ``broken[]`` ⇒ ``items``；
2. 把每个码映射成一条**可执行条目**：归谁、等他做哪件事、做完哪条会消失、出处原文；
3. 另出 ``checklist_extras``：链上无状态的那几条，**单独一栏**，不混进 ``items``。

## 为什么 extras 必须单独一栏（这条是设计上的关键）

如果把它们混进 ``items``，那么**任何**商品都会永远非空 ⇒
``READY_FOR_ACCEPTANCE`` 变成**永远走不到的死分支**（P9.1 已经栽过一次：
`publications.render_id` NOT NULL 让某个分支永远不可达）。
分开之后三态都可构造、都可注入，判据才可证伪。

## 三条不许破的边界

- **只读**：只调 ``trace_chain`` / ``trace_product_summary``，自己不碰业务表；
- **不颁发通过**：``VERDICTS`` 里**没有** ``PASS``/``DONE``。清单空了也只到
  ``READY_FOR_ACCEPTANCE``（"可以交给业主逐项验收"），不等于通过；
- **不出经营建议**：``ACTION`` 只能写手册 §13 允许的动作（到货、实拍、发布、确认、
  核对规格、补拍、继续观察）。不得出现投流、调价、改分等改变经营参数的建议 ——
  由用例的禁词扫描钉住（T36 第三段「不为闭环强行改分」）。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import models
from . import trace as TR

SCHEMA_VERSION = "handover/1"

#: 全店视图的版本号。**故意与单品版分开** —— 两者字段形状不同，
#: 共用一个版本号会让"我读的是哪一版"这个问题没法回答。
STORE_SCHEMA_VERSION = "handover-store/1"

#: 责任的三种归属。**不能合成一句"待办"** —— 合成之后业主不知道哪些在等他。
#: - ``software``：只能由我们改代码/补文档解决
#: - ``owner``：只有店主/业主能做
#: - ``external``：等外部（平台窗口、第三方来源可用性）
OWNERS: tuple[str, ...] = ("software", "owner", "external")

#: 做这件事的"力气"。移交件要能一眼看出"点一下就行"还是"要真干活"。
KINDS: tuple[str, ...] = ("click", "work", "wait")

#: 条目的来源。``chain_broken`` 是唯一能让 ``verdict`` 变成 SOFTWARE_BLOCKED 的一类。
ORIGINS: tuple[str, ...] = ("chain_broken", "chain_waiting", "checklist")

#: ``verdict`` 的封闭集合。⚠️ **刻意没有** PASS / DONE / COMPLETED。
VERDICTS: tuple[str, ...] = ("SOFTWARE_BLOCKED", "WAITING_BUSINESS", "READY_FOR_ACCEPTANCE")

#: 每个等待码 → 一条可执行条目。
#: ``source`` 一律引手册 §13 的原句，保证"这件事凭什么要做"不是我们编的。
ACTIONS: dict[str, dict[str, Any]] = {
    "WAITING_ARRIVAL": {
        "owner": "owner", "kind": "work",
        "action": "把已到货的具体变体标成 ARRIVED，并附到货凭证",
        "done_when": "该变体 arrival_state == ARRIVED",
        "source": "手册 §13-1「选一个已正式批准且到货商品，核对具体变体与事实证据」",
    },
    "WAITING_FACT": {
        "owner": "owner", "kind": "work",
        "action": "核准这条变体的事实（材质/长度/颜色等），给出事实版本并批准",
        "done_when": "该变体有 approved_at 非空的事实版本",
        "source": "手册 §13-1「核对具体变体与事实证据」",
    },
    "WAITING_BRIEF": {
        "owner": "owner", "kind": "click",
        "action": "为这个商品生成一份内容任务书（脚本/开头候选/拍摄清单）",
        "done_when": "该商品存在 content_briefs 行",
        "source": "手册 §13-3「样本不足可使用标明人工试用的结构完成拍摄」",
    },
    "WAITING_SHOOT": {
        "owner": "owner", "kind": "work",
        "action": "按拍摄清单实拍，把每条镜头的 shoot_state 标成 SHOT",
        "done_when": "该任务书的镜头全部 shoot_state == SHOT",
        "source": "手册 §13-4「完成店主实拍…」",
    },
    "WAITING_PLAN": {
        "owner": "owner", "kind": "click",
        "action": "照任务书排剪辑计划（选定版本、开头、字幕）",
        "done_when": "该任务书存在 edit_plans 行",
        "source": "手册 §13-4「…计划、渲染及人工审核」",
    },
    "WAITING_RENDER": {
        "owner": "owner", "kind": "click",
        "action": "跑渲染，产出成片并回填 plan_id",
        "done_when": "该计划有 video_outs 行且 plan_id 非空",
        "source": "手册 §13-4「…渲染及人工审核」",
    },
    "WAITING_PUBLISH": {
        "owner": "owner", "kind": "work",
        "action": "真实发布至少一条，登记最终视频与商品归属（publication）",
        "done_when": "该成片有 publications 行",
        "source": "手册 §13-5「店主真实发布至少一条，登记最终视频与商品归属」",
    },
    "WAITING_WINDOW": {
        "owner": "external", "kind": "wait",
        "action": "等平台回流至少一个成熟指标窗口（固定窗口，不是发布后立刻取）",
        "done_when": "该发布有 metric_snapshots 行，且窗口已过成熟线",
        "source": "手册 §13-6「等待至少一个真实成熟窗口回流」",
    },
    "WAITING_ANALYSIS": {
        "owner": "owner", "kind": "click",
        "action": "对已回流的窗口跑一次分析（小样本按观察口径出结论）",
        "done_when": "该快照被某次 analysis_runs 引用",
        "source": "手册 §13-6「生成小样本观察和选品反馈包」",
    },
    "WAITING_FEEDBACK": {
        "owner": "owner", "kind": "click",
        "action": "从这次分析导出选品反馈包（只出证据，不带 SQL）",
        "done_when": "该分析有 selection_feedback 行",
        "source": "手册 §13-6「…选品反馈包；少样本保持策略 DRAFT」",
    },
    "WAITING_RECEIPT": {
        "owner": "owner", "kind": "work",
        "action": "确认一个适当行动（补拍 / 继续观察 / 核对规格），并导入反馈包回执",
        "done_when": "该反馈包 status == RECEIPT_IMPORTED",
        "source": "手册 §13-7「店主确认一个适当行动…生成回执」",
    },
    # ---- T36 第三段：行动回执本身，以及它被下一轮引用 ----
    # ⚠️ 与上一条 ``WAITING_RECEIPT`` **不是同一件事**，别合并：
    #    ``WAITING_RECEIPT`` 说的是「反馈包回执」（T33，选品侧那条链的确认）；
    #    下面两条说的是「店主确认的**行动**」以及「这个行动被下一轮引用」（T36）。
    #    合并会让"确认了反馈包"被读成"已经做了决定"。
    "WAITING_ACTION_RECEIPT": {
        "owner": "owner", "kind": "work",
        "action": ("看完这次分析的结论后做一个明确决定：补拍（写清哪个镜头）还是继续观察，"
                   "并登记成一条行动回执（必须写清是哪位店主确认的）"),
        "done_when": "该商品有 content_action_receipts 行，且 decided_by 是店主本人",
        "source": ("T36 第三段「至少一个经店主确认的适当行动形成回执…"
                   "可以是补拍或继续观察，不要求激活策略或改评分」"),
    },
    "WAITING_NEXT_ROUND_REF": {
        "owner": "owner", "kind": "work",
        "action": "在回执**之后**生成的那一轮任务书上挂上这条回执的引用（记清这一轮怎么用它）",
        "done_when": "该回执出现在某份更晚任务书的 content_brief_receipt_refs 里",
        "source": "T36 第三段「…并被下一轮研究/拍摄任务引用」",
    },
}

#: 链上**没有状态可查**的条目。`in_chain=False` 全部为真 —— 这是它们单独成栏的理由。
#: ⚠️ 漏掉它们，移交件会看起来比实际更完整。
EXTRAS: tuple[dict[str, Any], ...] = (
    {
        "code": "S13_AUTO_SOURCE",
        "owner": "external", "kind": "wait",
        "action": ("如实记录一次真实自动发现的结果（可用 / 不可用）以及店主的对标来源；"
                   "不可用时**不得用样例冒充**"),
        "done_when": "有一次真实采集记录，且明确写了可用性结论",
        "source": "手册 §13-2「真实自动发现并筛选参考；同时验证店主对标来源。采集阻塞不得用样例冒充」",
        "in_chain": False,
        "why_not_in_chain": "链上记的是「这条内容做到哪一步」，不记「采集源今天能不能用」。",
    },
    {
        "code": "S13_MANUAL_REVIEW",
        "owner": "owner", "kind": "work",
        "action": "看成片并签署人工复核（不是只看机械质检那份报告）",
        "done_when": "对应 video_outs.review_report 非空",
        "source": "手册 §13-4「…及人工审核」",
        "in_chain": False,
        "why_not_in_chain": ("库里**有** video_outs.review_report 这一列，但 waiting[] 只判"
                            "「有没有成片」，不判「成片有没有人签字」—— 这是链的一处已知盲区。"),
    },
    # ⚠️ 这里**原本**有一条 ``S13_NEXT_ROUND_REF``（「让这条回执被下一轮引用」），
    #    ``in_chain=False``，理由写的是「被引用是两轮之间的关系，单条内容的链
    #    看不到下一轮」。P9.3 建了 ``content_action_receipts`` +
    #    ``content_brief_receipt_refs`` 之后，这个盲区**不再存在** ——
    #    所以它从本栏移到了 ``ACTIONS``（``WAITING_ACTION_RECEIPT`` /
    #    ``WAITING_NEXT_ROUND_REF``）。
    #    留着它会让同一件事出现两次：一次说"链上看不到"，一次说"链上正等着"。
    {
        "code": "S13_TIMING_BASELINE",
        "owner": "owner", "kind": "work",
        "action": ("记录两个版本的制作耗时、人工改稿次数、补拍原因、失败恢复耗时、"
                   "真实指标可得性"),
        "done_when": "有一份真实基线记录（不是估算）",
        "source": "手册 §13-8 ＋ T36 第四段「作为下一轮改进基线」",
        "in_chain": False,
        "why_not_in_chain": "库里没有任何一列记「人花了多久」，只有系统时间戳。",
    },
    {
        "code": "S13_RECOVERY_DOC",
        "owner": "software", "kind": "work",
        "action": "补齐备份恢复、重启续接、失败排查手册",
        "done_when": "手册可照着做，且做过一次真的恢复演练",
        "source": "手册 §13-8「完成备份恢复、重启续接和失败排查手册」",
        "in_chain": False,
        "why_not_in_chain": "这是文档，不是数据行。",
    },
)


def _item(code: str, origin: str, *, affects: list[str] | None = None,
          detail: str | None = None) -> dict[str, Any]:
    row = ACTIONS[code]
    out: dict[str, Any] = {
        "code": code,
        "owner": row["owner"],
        "kind": row["kind"],
        "origin": origin,
        "action": row["action"],
        "done_when": row["done_when"],
        "source": row["source"],
        # blocking = "必须先修，修完才能继续" —— 只有真断链算。
        "blocking": origin == "chain_broken",
    }
    if detail:
        out["detail"] = detail
    if affects:
        out["affects"] = affects
    return out


def _broken_item(code: str, *, affects: list[str] | None = None,
                 detail: str | None = None) -> dict[str, Any]:
    """真断链：不在 ACTIONS 里（要修代码/补数据，不是"等谁做"）。"""
    out: dict[str, Any] = {
        "code": code, "owner": "software", "kind": "work",
        "origin": "chain_broken",
        "action": "修断链：这条数据指向了不存在的上游，需先补齐或修正指向",
        "done_when": f"重新追溯时不再出现 {code}",
        "source": "T36 预期「每一步均有同一内容商品及版本追踪」",
        "blocking": True,
    }
    if detail:
        out["detail"] = detail
    if affects:
        out["affects"] = affects
    return out


def _verdict(items: list[dict[str, Any]]) -> tuple[str, str]:
    """只看**链上**未完成项。三态之外的第四种可能不存在 —— **没有 PASS**。"""
    if any(i["origin"] == "chain_broken" for i in items):
        return "SOFTWARE_BLOCKED", (
            "有真断链在**我们**这边（origin=chain_broken）⇒ 先修断链，再重跑这份清单；"
            "在此之前不必等业务事件。")
    if items:
        n_owner = sum(1 for i in items if i["owner"] == "owner")
        n_ext = sum(1 for i in items if i["owner"] == "external")
        return "WAITING_BUSINESS", (
            f"链上还有 {len(items)} 条未完成：{n_owner} 条在等店主，{n_ext} 条在等外部。"
            "按手册 §13 关卡，此时状态是「**等待真实业务验收**」，不是软件失败，"
            "也不是端到端已通过。")
    return "READY_FOR_ACCEPTANCE", (
        "链上已无未完成项 —— 可以交给业主**逐项**验收（注意清单外还有 "
        "§13 的若干事项要一并看）。**这不是「通过」**：本服务只列未完成项，"
        "从不颁发端到端通过。")


def build(db: Session, product_id: str) -> dict[str, Any]:
    """一个商品的未完成项清单（按**所有**内容汇总，不只沿一条分支）。"""
    # ⚠️ 「商品不存在」**只判一处**（在 ``trace_product_summary`` 里）。这里不再重复判 ——
    #    两处判同一件事，注入只能打中一处，断言就成了不可证伪的"双保险"。
    summary = TR.trace_product_summary(db, product_id)
    contents = summary["contents"]

    # 没有任务书时要靠 product 锚点才拿得到 WAITING_BRIEF
    if contents:
        chains = [TR.trace_chain(db, anchor_kind="brief", anchor_id=row["brief_id"],
                                 check_files=False) for row in contents]
    else:
        chains = [TR.trace_chain(db, anchor_kind="product", anchor_id=product_id,
                                 check_files=False)]

    # code -> 出现在哪几条内容上（同一码在多内容上只出一条，靠 affects 可见）
    waiting_seen: dict[str, list[str]] = {}
    broken_seen: dict[str, list[str]] = {}
    details: dict[str, str] = {}
    for ch in chains:
        bid = ch["spine"]["brief_id"]
        for w in ch["waiting"]:
            bucket = waiting_seen.setdefault(w["code"], [])
            if bid and bid not in bucket:
                bucket.append(bid)
            # ⚠️ 用 ``.get``：``broken`` 里有的是 ``**orphan`` 展开的，**没有 detail 键**
            #    （P9.2 实测撞过 KeyError）。缺就缺，不当成空串。
            details.setdefault(w["code"], w.get("detail"))
        for b in ch["broken"]:
            bucket = broken_seen.setdefault(b["code"], [])
            if bid and bid not in bucket:
                bucket.append(bid)
            details.setdefault(b["code"], b.get("detail"))

    items: list[dict[str, Any]] = []
    for code, briefs in broken_seen.items():
        items.append(_broken_item(code, affects=briefs, detail=details.get(code)))
    for code, briefs in waiting_seen.items():
        if code in ACTIONS:
            items.append(_item(code, "chain_waiting", affects=briefs,
                               detail=details.get(code)))
        else:
            # 未知的 WAITING_* 码：不能静默吞掉（那会让清单"看起来完整"）
            items.append(_broken_item(code, affects=briefs, detail=details.get(code)))

    # 顺序：断链 → 店主 → 外部；同类按 ACTIONS 声明顺序
    order = {c: i for i, c in enumerate(ACTIONS)}
    items.sort(key=lambda i: (i["origin"] != "chain_broken",
                              OWNERS.index(i["owner"]),
                              order.get(i["code"], 99)))

    checklist = [dict(e) for e in EXTRAS]
    verdict, note = _verdict(items)
    counts = {o: sum(1 for i in items if i["owner"] == o) for o in OWNERS}

    return {
        "schema_version": SCHEMA_VERSION,
        "product_id": product_id,
        "name": summary["name"],
        "content_count": summary["content_count"],
        "contents": contents,
        "verdict": verdict,
        "verdict_note": note,
        "counts": {**counts, "chain_items": len(items),
                   "checklist_items": len(checklist),
                   "total": len(items) + len(checklist)},
        "items": items,
        "checklist_extras": checklist,
        "coverage": {
            # 这三项是"清单完不完整"的自证：11 个等待码必须全部有映射。
            "waiting_codes_defined": len(TR.WAITING),
            "waiting_codes_mapped": len([c for c in ACTIONS if c in TR.WAITING]),
            "waiting_codes_unmapped": [c for c in TR.WAITING if c not in ACTIONS],
            "extras_from_outside_the_chain": sum(1 for e in EXTRAS if not e["in_chain"]),
        },
        "not_evaluated": [
            # 铁律 18 的第三态：这些事**没判**，不是"通过了"。
            "自动来源当前可用性：未跑真实采集，无法判定（不得用样例代替）",
            "真实成熟指标窗口：未取得，无法判定",
            "真实耗时与改稿次数：无记录，无法判定",
        ],
        # ⚠️ 这两处 note 会被界面**逐字显示**（StoreTodos 直接渲染 data.note）
        #    ⇒ 不写 markdown 强调号。第一版写了 `**空表不等于通过**`，
        #    截图里就是两个星号原样躺在句子里 —— 界面上看起来像 bug。
        #    接口文本要么是纯文本，要么界面得先渲染；这里选前者。
        "note": ("verdict 的封闭集合是 SOFTWARE_BLOCKED / WAITING_BUSINESS / "
                 "READY_FOR_ACCEPTANCE，没有 PASS。本清单只回答「还差什么、谁来做」，"
                 "不回答「做得怎么样」。"),
    }


def _flatten(pid: str, name: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给一份单品清单的条目补上"它属于哪个商品"。

    ⚠️ **同一 code 跨商品不能合并**：「给 A 补拍」和「给 B 补拍」是两件事，
    合并之后业主点进哪一条都找不到具体商品。
    """
    out = []
    for it in items:
        row = dict(it)
        row["product_id"] = pid
        row["product_name"] = name
        out.append(row)
    return out


def _sort_key(item: dict[str, Any]) -> tuple:
    """断链 → 店主 → 外部 → 我们；同类按 ``ACTIONS`` 声明顺序；再按商品稳住位置。

    稳定排序不是洁癖：全店视图每次刷新顺序都变，业主就无法用"第 3 条"指代任何事。
    """
    order = {c: i for i, c in enumerate(ACTIONS)}
    return (
        item["origin"] != "chain_broken",
        OWNERS.index(item["owner"]),
        order.get(item["code"], 99),
        item.get("product_name") or "",
        item["product_id"],
    )


def build_store(db: Session, *, limit_products: int = 200) -> dict[str, Any]:
    """**全店**待办：把每个商品的移交单按归属摊平（T36「列出明确未完成项」的店铺级视图）。

    ## 为什么不复制一遍遍历逻辑

    直接调 :func:`build` —— 单品版的判定、映射、断链处理只有那一份。
    这里做两件事：加 ``product_id``、按三类归属摊平。**任何"再算一次"都会走偏。**

    ## 三层结构，**不许合并**

    - ``by_owner``：链上看得到的未完成项，按 ``software`` / ``owner`` / ``external``
      三分。合成一栏，业主就不知道哪些卡在他身上。
    - ``checklist_extras``：手册 §13 里链上无状态可查的事项。它们是**店铺级**的
      （``EXTRAS`` 是模块常量，每个商品都长一样），所以**只出现一次**，
      不乘商品数、不进 ``by_owner``、不进 ``counts.chain_items``。
      混进去的后果很具体：``READY_FOR_ACCEPTANCE`` 会永远走不到（P9.2 已论证）。
    - ``products``：每个商品**只给判定与计数，不给 items**。单品明细留在
      ``/api/v1/handover/{product_id}`` —— 两处都放 items，迟早会有一处先更新、
      另一处还在说旧话。

    ## 为什么**没有**店铺级 verdict

    ``store_verdict`` 恒为 ``None``，理由写在 ``why_no_store_verdict`` 里。
    把 24 个商品的判定合成一个，只有两种写法，两种都是撒谎：

    - 「全 READY 才 READY」⇒ 一个商品没做完，整店显示"还在等"，业主看不到
      另外 23 个已经可以逐项验收了；
    - 「任一 READY 即 READY」⇒ 拿一个商品的进度冒充全店进度。

    所以只出**分布**（``verdict_counts``），不出结论。这与单品版"没有 PASS"是同一条纪律。

    ## 截断必须说出来

    ``limit_products`` 到了上限就置 ``truncated=True`` 并给出 ``products_total``。
    静默截断会让"待办清空了"变成假象 —— 而这张表存在的唯一意义就是"还差什么"。
    """
    q = db.query(models.ContentProduct).order_by(
        models.ContentProduct.created_at, models.ContentProduct.id)
    # 多取一条用来判断有没有被截断（少取的话永远看不出满员/page 满 = 截断）
    rows = q.limit(limit_products + 1).all()
    truncated = len(rows) > limit_products
    rows = rows[:limit_products]

    by_owner: dict[str, list[dict[str, Any]]] = {o: [] for o in OWNERS}
    products: list[dict[str, Any]] = []
    verdict_counts: dict[str, int] = {}
    without_content: list[dict[str, Any]] = []

    for p in rows:
        sheet = build(db, p.id)
        flat = _flatten(p.id, sheet["name"], sheet["items"])
        for it in flat:
            by_owner[it["owner"]].append(it)
        verdict_counts[sheet["verdict"]] = verdict_counts.get(sheet["verdict"], 0) + 1
        products.append({
            "product_id": p.id,
            "name": sheet["name"],
            "content_count": sheet["content_count"],
            "verdict": sheet["verdict"],
            "counts": sheet["counts"],
            # 只给"这个商品有哪几类还没做完"，不给条目本体（见 docstring）
            "open_codes": [it["code"] for it in flat],
            "blocking_codes": [it["code"] for it in flat if it["blocking"]],
        })
        if sheet["content_count"] == 0:
            # 没有内容 ≠ 这一行可以藏起来。它是「该商品还没有任务书」这条待办的来源，
            # 单独计数，免得业主以为"没内容的商品不用管"。
            without_content.append({"product_id": p.id, "name": sheet["name"]})

    for owner in by_owner:
        by_owner[owner].sort(key=_sort_key)

    chain_items = sum(len(v) for v in by_owner.values())
    blocking = [it for it in by_owner["software"] if it["blocking"]]
    checklist = [dict(e, scope="store") for e in EXTRAS]
    # 总商品数现算（不是 len(rows)+1 猜出来的）—— 截断时业主得知道漏了多少
    products_total = db.query(func.count()).select_from(models.ContentProduct).scalar() or 0

    return {
        "schema_version": STORE_SCHEMA_VERSION,
        "products_total": products_total,
        "products_scanned": len(rows),
        "truncated": truncated,
        "limit_products": limit_products,
        "store_verdict": None,
        "why_no_store_verdict": (
            "不把多个商品的 verdict 合成一个：合成只有两种写法，"
            "「全 READY 才 READY」会藏掉已经可以验收的商品，"
            "「任一 READY 即 READY」等于用一个商品冒充全店。所以这里只出分布，"
            "单个商品的判定去 /api/v1/handover/{product_id} 看。"),
        "verdict_counts": verdict_counts,
        "counts": {
            **{o: len(by_owner[o]) for o in OWNERS},
            "chain_items": chain_items,
            "blocking_items": len(blocking),
            "checklist_items": len(checklist),
            # total = 链上项 + 店铺级清单外项（extras **只算一次**）
            "total": chain_items + len(checklist),
            "products": len(products),
            "products_without_content": len(without_content),
        },
        "by_owner": by_owner,
        "checklist_extras": checklist,
        "products": products,
        "products_without_content": without_content,
        "coverage": {
            # 这张表的自证：三个归属桶的合计必须等于链上项总数，
            # 否则说明有条目在摊平时掉了（比"看起来完整"严重得多）。
            "owners_defined": len(OWNERS),
            "owner_buckets_sum": chain_items,
            "extras_from_outside_the_chain": sum(1 for e in EXTRAS if not e["in_chain"]),
            "extras_counted_once": True,
            "verdicts_defined": len(VERDICTS),
        },
        "not_evaluated": [
            # 与单品版同源：这些事**没判**，不是"通过了"。
            "自动来源当前可用性：未跑真实采集，无法判定（不得用样例代替）",
            "真实成熟指标窗口：未取得，无法判定",
            "真实耗时与改稿次数：无记录，无法判定",
            "店铺整体是否通过验收：本端点不给结论（见 why_no_store_verdict）",
        ],
        "note": ("这是店铺级待办：链上项按归属三分，手册 §13 的清单外事项单独一栏、"
                 "只计一次。它只回答「还差什么、谁来做」。"
                 "空表不等于通过：没有商品、或商品都没内容时，这张表同样是空的。"),
    }
