"""知识与策略生命周期（P8.2 / **T32**；主 PRD §12 L-03；契约 §3 / §11）。

本模块把 L-03 的每一句话变成**可执行、可判定**的东西，而不是一段说明文字：

| L-03 原文 | 本模块的落点 |
|---|---|
| 「``DRAFT→TRIAL→ACTIVE→RETIRED``」 | ``models.KNOWLEDGE_TRANSITIONS``（**唯一一份方向表**）+ ``transition_knowledge`` |
| 「**候选不会写入生效参数**」 | ``effective_parameters()`` **只**读唯一 ACTIVE 策略；DRAFT/TRIAL 结构上进不来 |
| 「人工确认开启试验时**限定**…作用域」 | ``transition_knowledge`` 要求 ``TRIAL``/``ACTIVE`` 必须有 scope；且**数据库 CHECK** 再兜一层 |
| 「**最多影响20%的新内容计划**」 | ``trial_quota`` = **floor(total×0.20)** + ``allocate_trial_plans``（配额与拒绝原因都留痕） |
| 「**不自动改变已批准脚本**」 | 整个模块**不写** ``content_briefs`` / ``edit_plans`` / ``render_versions`` |
| 「**新旧证据冲突时生成冲突待办**」 | ``detect_conflicts`` + ``lifecycle_transitions(kind='conflict_todo')`` |
| 「**不能仅凭一次反转自动淘汰已启用知识**」 | 冲突**只生成待办**，**一行都不改**已 ACTIVE 的知识版本 |
| 「到期标记待复核，**不因时间衰减就宣称事实变假**」 | ``find_due_reviews`` **只报不改**（没有 ``auto_expire``） |
| 「所有推荐**记录使用了哪一版策略**」 | ``effective_parameters()`` 回传 ``strategy_version_id`` + ``version`` |
| 「支持**一键退回上一版**」 | ``rollback_strategy`` |

⚠️ **与旧 ``services/knowledge.py`` 的关系**：那条 P0 路径原本有**三处**与 L-03 冲突
（候选即写 ``decision_params``；反超即自动"淘汰"；到期即自动"淘汰"）。业主 2026-10-22
决定按「只修违规点」处置，**旧路径已改**：``_expire_surpassed`` → ``_flag_surpassed``
（只标记待复核）、``auto_expire`` → ``find_expired``（只返回清单）、
``settle_knowledge`` 不再写 ``decision_params``（改由 ``apply_param`` 人工确认）。

⇒ 现在**两套都合规**，本模块仍然没有复制旧路径的落点（它写 ``strategy_versions``，
旧路径写 ``knowledges`` / ``decision_params``）。
"""
from __future__ import annotations

import math
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from sqlalchemy.orm import Session

from .. import models

#: 与 ``models`` 同源，供调用方/用例直接引用，避免各处再抄一遍字面量。
KNOWLEDGE_STATUSES = models.KNOWLEDGE_STATUSES
KNOWLEDGE_TRANSITIONS = models.KNOWLEDGE_TRANSITIONS
KNOWLEDGE_HUMAN_APPROVAL_REQUIRED = models.KNOWLEDGE_HUMAN_APPROVAL_REQUIRED
TRIAL_MAX_SHARE = models.TRIAL_MAX_SHARE
STRATEGY_STATUSES = models.STRATEGY_STATUSES

#: 规则版本：本模块的判定口径变了要能看出来（旧行不因规则升级被重新解释）。
STRATEGY_RULES_VERSION = "p8.2.knowledge-strategy.1"

#: 初始复查周期（L-03「初始复查周期 30 天」）。
DEFAULT_REVIEW_DAYS = 30

#: 冲突类型：同一 ``target`` 上出现**方向相反**的新证据。
CONFLICT_DIRECTION_REVERSAL = "DIRECTION_REVERSAL"

#: 配额分配里的拒绝原因码（**逐条给出**，不合成一句"有 N 条被拒"）。
REJECT_OVER_QUOTA = "OVER_QUOTA"
REJECT_MISSING_PLAN = "MISSING_PLAN"
REJECT_DUPLICATE_PLAN = "DUPLICATE_PLAN"

#: ``action.direction`` 的取值 —— 冲突判据靠它比方向。
DIRECTIONS = ("+", "-")

#: 策略参数**只允许**这几类 —— L-03「策略作用只限于同硬条件下的**排序、推荐模板或提示**」。
#: 白名单而不是黑名单：黑名单永远列不全（`skip_gate` / `no_audit` / `force_pass` …），
#: 而这里的业务面本来就窄，列举全部合法键是可行的。
ALLOWED_STRATEGY_PARAM_KEYS = ("ranking", "template_hints", "prompt_hints")

#: 即便键名在**任何位置**出现这些词，也一律拒绝 —— L-03「**不允许绕过商品审核、事实、
#: 素材身份和质检**」。这是白名单之外的第二道兜底：防止有人把审核绕过塞进
#: ``template_hints.bypass_quality_gate`` 这种"合法键里的非法内容"。
#:
#: ⚠️ 比对口径有讲究：键名先按 ``_``/``-``/``.`` 切成词元，再拿**整词**比对，
#: **不做子串匹配**。子串匹配看着更严，实际是假阳性机器 —— ``interaction_factors``
#: 里的 ``fact`` 会被误判成"绕过事实"。一旦有人因此去改那个无关的键名，
#: 这条检查就被人绕过去了（"报警太吵 ⇒ 拆掉报警器"）。
FORBIDDEN_PARAM_TOKENS = ("skip", "bypass", "override", "force", "ignore", "disable",
                          "quality", "audit", "review", "gate", "identity", "fact", "approve")

#: 中文没有词边界，所以中文这套按**子串**比对。
#: L-03 的原文是中文，真有人要夹带时很可能直接用中文键名。
FORBIDDEN_PARAM_CJK = ("跳过", "绕过", "忽略", "强制", "禁用", "审核", "质检",
                       "事实", "身份", "审批", "复核")

#: 键名切词用的分隔符（数字/字母/汉字之外的都算分隔）。
_KEY_SPLIT = re.compile(r"[^0-9a-zA-Z\u4e00-\u9fff]+")


class StrategyError(RuntimeError):
    """入参/状态错误。带 ``code`` 便于接口层映射（与 ``AnalysisError`` 同形）。"""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


def _assert_strategy_parameters(parameters: dict) -> None:
    """策略参数**白名单 + 禁区词**双检（L-03「策略作用只限于排序、推荐模板或提示…
    **不允许绕过商品审核、事实、素材身份和质检**」）。

    两道都要有：只有白名单，``{"template_hints": {"bypass_quality_gate": true}}`` 能过；
    只有禁区词，``{"anything": {...}}`` 也能过。

    ⚠️ **本检只查键名，不查值**。这不是疏漏，是刻意的：``prompt_hints`` 的值本来就是
    自然语言（"基于事实、口语化"），拿去查禁区词会**大面积误伤合规内容**。
    值层面能不能绕过，取决于**下游那个硬关卡**是否真的读了这个参数 ——
    而本检要保证的恰恰是"策略参数里根本没有表达绕过的**位置**"。
    """
    for key in (parameters or {}):
        if key not in ALLOWED_STRATEGY_PARAM_KEYS:
            raise StrategyError(
                "INVALID_FIELD", f"策略参数不允许出现键 {key!r}",
                f"只允许：{', '.join(ALLOWED_STRATEGY_PARAM_KEYS)}"
                "（L-03「策略作用只限于同硬条件下的排序、推荐模板或提示」）")
    tokens = _key_tokens(parameters)
    for token in FORBIDDEN_PARAM_TOKENS:
        if token in tokens:
            raise StrategyError(
                "POLICY_BYPASS",
                f"策略参数的键名里出现禁区词 {token!r} —— 策略不得绕过审核/事实/素材身份/质检",
                "L-03「不允许绕过商品审核、事实、素材身份和质检」")
    raw = " ".join(_flatten_keys(parameters))
    for word in FORBIDDEN_PARAM_CJK:
        if word in raw:
            raise StrategyError(
                "POLICY_BYPASS",
                f"策略参数的键名里出现禁区词 {word!r} —— 策略不得绕过审核/事实/素材身份/质检",
                "L-03「不允许绕过商品审核、事实、素材身份和质检」")


def _flatten_keys(node: Any) -> list[str]:
    """把嵌套 dict 的**所有键名**摊平成字符串列表（只取键，不取值）。"""
    out: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            out.append(str(k))
            out.extend(_flatten_keys(v))
    elif isinstance(node, (list, tuple)):
        for v in node:
            out.extend(_flatten_keys(v))
    return out


def _key_tokens(node: Any) -> list[str]:
    """把嵌套结构的**所有键名**切成小写词元（只取键，不取值）。

    与 ``_flatten_keys`` 的区别：本函数切开 ``snake_case``／``kebab-case``／
    ``dotted.path``，供**整词**比对用（见 ``FORBIDDEN_PARAM_TOKENS`` 的说明）。
    """
    out: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            out.extend(t for t in _KEY_SPLIT.split(str(k).lower()) if t)
            out.extend(_key_tokens(v))
    elif isinstance(node, (list, tuple)):
        for v in node:
            out.extend(_key_tokens(v))
    return out


def _now() -> datetime:
    """朴素 UTC（与模型默认值同口径，避免本地时区与 DB 时区相减偏差）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ================================================================ 配额（L-03 的 20%）
def trial_quota(total_plans: int) -> int:
    """TRIAL 最多可影响的新计划条数 = ``floor(total × 20%)``。

    ⚠️ **是 floor，不是 round、更不是 ceil**。L-03 说的是「**最多**影响 20%」——
    "最多"意味着**不许因为样本小就放宽**：

    ========  ================  ================  ================
    总计划数    floor（本实现）    round 会怎样      ceil 会怎样
    ========  ================  ================  ================
    1          **0**             0                 1（=100%，爆配额）
    2          0                 0                 1（=50%，爆配额）
    4          **0**             1（=25%，爆配額）  1（=25%，爆配额）
    5          1                 1                 1
    9          1                 2（=22%，爆配额）  1
    ========  ================  ================  ================

    T32 原文「少量计划时**不向上取整突破配额**」说的就是最后那一列。
    """
    if total_plans <= 0:
        return 0
    return int(math.floor(total_plans * TRIAL_MAX_SHARE))


# ================================================================ 冲突判定
def _scope_values(scope: dict, key: str) -> set[str]:
    v = (scope or {}).get(key)
    if v is None:
        return set()
    if isinstance(v, (list, tuple, set)):
        return {str(x) for x in v}
    return {str(v)}


def scopes_provably_disjoint(a: dict, b: dict) -> bool:
    """两个作用域**是否可证互斥**：存在同名键、且两边取值交集为空。

    ⚠️ 判据取**保守**方向：**不能证明互斥**就当"可能重叠"（= 生成待办）。
    多出一条待办只是让人多看一眼；漏掉一次冲突会让人在错误的规则上继续扩大使用。
    因此"两边根本没有同名键"也算**不能证明互斥**。
    """
    a = a or {}
    b = b or {}
    for key in set(a) & set(b):
        if not (_scope_values(a, key) & _scope_values(b, key)):
            return True
    return False


def detect_conflicts(db: Session, candidate: models.KnowledgeVersion) -> list[dict]:
    """候选 vs **已 ACTIVE** 的知识：同 ``target`` + **方向相反** + 作用域不能证明互斥。

    ⚠️ **本函数只读冲突、不处置冲突**。L-03 明写「不能仅凭一次反转**自动**淘汰已启用知识」，
    所以处置只能由人来做：这里返回冲突清单，调用方把它写成**待办**。
    """
    target = (candidate.action or {}).get("target")
    direction = (candidate.action or {}).get("direction")
    if not target or direction not in DIRECTIONS:
        return []
    opposite = "-" if direction == "+" else "+"
    out: list[dict] = []
    rows = (db.query(models.KnowledgeVersion)
            .filter(models.KnowledgeVersion.status == "ACTIVE",
                    models.KnowledgeVersion.id != candidate.id)
            .order_by(models.KnowledgeVersion.created_at.desc()).all())
    for row in rows:
        act = row.action or {}
        if act.get("target") != target or act.get("direction") != opposite:
            continue
        if scopes_provably_disjoint(candidate.scope or {}, row.scope or {}):
            continue
        out.append({
            "with_knowledge_version_id": row.id,
            "with_family_id": row.family_id,
            "kind": CONFLICT_DIRECTION_REVERSAL,
            "target": target,
            "candidate_direction": direction,
            "active_direction": act.get("direction"),
            "active_scope": dict(row.scope or {}),
            "detected_at": _now().isoformat(timespec="seconds"),
            "resolution": "HUMAN_REVIEW_REQUIRED",
            "note": "冲突只生成待办；**不动**已 ACTIVE 的那一版，也不自动淘汰它",
        })
    return out


# ================================================================ 审计流水
def _audit(db: Session, *, entity_type: str, entity_id: str, kind: str,
           from_status: str | None, to_status: str | None, actor: str | None,
           reason: str, scope: dict | None = None, expected_version: int | None = None,
           payload: dict | None = None) -> models.LifecycleTransition:
    row = models.LifecycleTransition(
        entity_type=entity_type, entity_id=entity_id, kind=kind,
        from_status=from_status, to_status=to_status,
        expected_version=expected_version, scope=dict(scope or {}),
        reason=reason or "", actor=actor, payload=dict(payload or {}),
        created_at=_now())
    db.add(row)
    return row


def list_transitions(db: Session, *, entity_id: str | None = None,
                     entity_type: str | None = None, kind: str | None = None,
                     limit: int = 100) -> list[dict]:
    q = db.query(models.LifecycleTransition)
    if entity_id:
        q = q.filter(models.LifecycleTransition.entity_id == entity_id)
    if entity_type:
        q = q.filter(models.LifecycleTransition.entity_type == entity_type)
    if kind:
        q = q.filter(models.LifecycleTransition.kind == kind)
    rows = q.order_by(models.LifecycleTransition.created_at.desc(),
                      models.LifecycleTransition.id.desc()).limit(limit).all()
    return [r.to_dict() for r in rows]


# ================================================================ 知识：创建 / 迁移
def _family_next_version(db: Session, family_id: str) -> int:
    last = (db.query(models.KnowledgeVersion)
            .filter(models.KnowledgeVersion.family_id == family_id)
            .order_by(models.KnowledgeVersion.version.desc()).first())
    return (last.version + 1) if last else 1


def create_knowledge(db: Session, *, conclusion: str, recommendation: str = "",
                     target: str = "", direction: str = "", scope: dict | None = None,
                     analysis_run_ids: Sequence[str] = (), n: int | None = None,
                     limitations: str = "", success_criteria: str = "",
                     failure_criteria: str = "", next_action: str = "",
                     family_id: str | None = None, created_by: str | None = None,
                     review_days: int = DEFAULT_REVIEW_DAYS,
                     evidence: dict | None = None) -> dict:
    """立一条**候选**（``DRAFT``）知识版本，并**顺手检查冲突**。

    ⚠️ 候选对生产参数**零影响**：``DRAFT`` 不可能出现在 ``effective_parameters()`` 里，
    所以"候选不会写入生效参数"不是靠调用方自觉，是靠**读取面**结构上只认 ACTIVE 策略。
    """
    if direction and direction not in DIRECTIONS:
        raise StrategyError("INVALID_FIELD", f"direction 只能是 {DIRECTIONS} 之一",
                            f"收到：{direction!r}")
    family_id = family_id or str(uuid.uuid4())
    sc = dict(scope or {})
    ev = {"conclusion": conclusion or "", "limitations": limitations or ""}
    if analysis_run_ids:
        ev["analysis_run_ids"] = list(analysis_run_ids)
    if n is not None:
        ev["n"] = int(n)
    ev.update(evidence or {})

    row = models.KnowledgeVersion(
        id=str(uuid.uuid4()), family_id=family_id,
        version=_family_next_version(db, family_id), status="DRAFT",
        scope=sc, scope_keys=len(sc), evidence=ev,
        action={"recommendation": recommendation or "", "target": target or "",
                "direction": direction or "", "success_criteria": success_criteria or "",
                "failure_criteria": failure_criteria or "",
                "next_action": next_action or ""},
        review_at=_now() + timedelta(days=max(1, int(review_days))),
        created_by=created_by, created_at=_now())
    db.add(row)
    db.flush()          # 冲突判定要能看到刚落库的候选（并拿它的 id）

    conflicts = detect_conflicts(db, row)
    todo_ids: list[int] = []
    if conflicts:
        # 冲突写进候选自己的 evidence（候选本来就能改：它是 DRAFT）。
        row.evidence = {**(row.evidence or {}), "conflicts": conflicts}
        for c in conflicts:
            t = _audit(db, entity_type="knowledge", entity_id=row.id,
                       kind="conflict_todo", from_status=None, to_status=None,
                       actor=created_by, reason="新旧证据方向相反，需人工复核",
                       scope=sc, payload={
                           "candidate_id": row.id,
                           "conflict": c,
                           # 「停止扩大使用」是**给人的信号**，不是自动去改已生效那一版。
                           "hold_expansion_on": c["with_knowledge_version_id"],
                           "hold_expansion": True,
                       })
            db.flush()
            todo_ids.append(t.id)

    db.commit()
    db.refresh(row)
    return {"knowledge": row.to_dict(), "conflicts": conflicts, "todo_ids": todo_ids}


def transition_knowledge(db: Session, *, knowledge_version_id: str, to_status: str,
                         scope: dict | None = None, reason: str = "",
                         actor: str | None = None) -> dict:
    """状态迁移。**方向表只有一份**（``models.KNOWLEDGE_TRANSITIONS``）。

    三条硬约束（都能被判据直接验到）：

    1. ``to_status`` 必须在 ``KNOWLEDGE_TRANSITIONS[当前状态]`` 里 ⇒ 不会出现"凭空跳到 ACTIVE"；
    2. ``TRIAL`` / ``ACTIVE`` 必须带 ``actor`` ⇒ 人工批准**可追溯**（谁批的）；
    3. ``TRIAL`` / ``ACTIVE`` 必须**有作用域** ⇒ L-03「限定商品/品类/账号/模板版本、
       适用流量与窗口」；服务层先拦，数据库 CHECK 再拦一层。

    ⚠️ ``scope`` 可以在批准时补全（契约 §11 的入参就有 ``scope``）；但
    **结论/证据/动作三项不接受本端点修改** —— 那三项要改必须**新建版本**。
    所以"版本不可变"在这条路径上不会破。
    """
    row = db.get(models.KnowledgeVersion, knowledge_version_id)
    if row is None:
        raise StrategyError("NOT_FOUND", f"知识版本不存在：{knowledge_version_id}")
    if row.locked:
        raise StrategyError("LOCKED", "该知识已被人工锁定，自动流程不得改它",
                            "先解锁（locked=false）再迁移")

    allowed = KNOWLEDGE_TRANSITIONS.get(row.status, ())
    if to_status not in allowed:
        raise StrategyError(
            "ILLEGAL_TRANSITION",
            f"不允许的状态迁移：{row.status} → {to_status}",
            f"{row.status} 只能去：{', '.join(allowed) or '（终点，没有下一个状态）'}")

    effective_scope = dict(row.scope or {}) if scope is None else dict(scope)
    if to_status in KNOWLEDGE_HUMAN_APPROVAL_REQUIRED:
        if not actor:
            raise StrategyError("APPROVAL_REQUIRED",
                                f"{row.status} → {to_status} 需要人工批准（必须给 actor）",
                                "L-03「人工确认开启试验」")
        if not effective_scope:
            raise StrategyError("SCOPE_REQUIRED",
                                f"{row.status} → {to_status} 必须限定作用域（scope 不能为空）",
                                "L-03「限定商品/品类/账号/模板版本、适用流量与窗口」")

    from_status = row.status
    row.status = to_status
    row.scope = effective_scope
    row.scope_keys = len(effective_scope)
    tr = _audit(db, entity_type="knowledge", entity_id=row.id, kind="transition",
                from_status=from_status, to_status=to_status, actor=actor,
                reason=reason, scope=effective_scope,
                expected_version=row.version,
                payload={"family_id": row.family_id, "version": row.version})
    db.commit()
    db.refresh(row)
    db.refresh(tr)
    return {"knowledge": row.to_dict(), "transition_id": tr.id}


def set_knowledge_lock(db: Session, *, knowledge_version_id: str, locked: bool,
                       actor: str | None = None, reason: str = "") -> dict:
    """人工锁定/解锁（L-03「人工锁定」）。锁定后 ``transition_knowledge`` 会拒改。"""
    row = db.get(models.KnowledgeVersion, knowledge_version_id)
    if row is None:
        raise StrategyError("NOT_FOUND", f"知识版本不存在：{knowledge_version_id}")
    row.locked = bool(locked)
    _audit(db, entity_type="knowledge", entity_id=row.id, kind="transition",
           from_status=row.status, to_status=row.status, actor=actor,
           reason=reason or ("人工锁定" if locked else "解除锁定"),
           scope=dict(row.scope or {}), expected_version=row.version,
           payload={"locked": bool(locked)})
    db.commit()
    db.refresh(row)
    return row.to_dict()


def find_due_reviews(db: Session, *, now: datetime | None = None) -> list[dict]:
    """**到期标记待复核**（L-03「初始复查周期 30 天；到期标记待复核，**不因时间衰减就宣称
    事实变假**」）。

    ⚠️ 本函数**只报不改**：它返回"该复核了"的清单，**不动 `status`**。
    旧 P0 路径里的 ``auto_expire`` 曾经把到期知识直接改成"淘汰"（那正是 L-03 禁止的
    "因时间衰减宣称事实变假"）。**2026-10-22 起它已换成 ``find_expired``，同样只报不改** ——
    两边口径现在一致。本模块**刻意没有**会自动改状态的函数。
    """
    now = now or _now()
    rows = (db.query(models.KnowledgeVersion)
            .filter(models.KnowledgeVersion.review_at.isnot(None),
                    models.KnowledgeVersion.review_at <= now,
                    models.KnowledgeVersion.status != "RETIRED")
            .order_by(models.KnowledgeVersion.review_at.asc()).all())
    return [{"knowledge_version_id": r.id, "family_id": r.family_id,
             "version": r.version, "status": r.status,
             "review_at": r.review_at.isoformat(timespec="seconds") if r.review_at else None,
             "days_overdue": int((now - r.review_at).total_seconds() // 86400),
             "note": "到期待复核 —— **只是标记**，不改状态、不宣称结论变假"}
            for r in rows]


def list_knowledge_versions(db: Session, *, status: str | None = None,
                            family_id: str | None = None,
                            limit: int = 100) -> list[dict]:
    q = db.query(models.KnowledgeVersion)
    if status:
        q = q.filter(models.KnowledgeVersion.status == status)
    if family_id:
        q = q.filter(models.KnowledgeVersion.family_id == family_id)
    rows = q.order_by(models.KnowledgeVersion.created_at.desc(),
                      models.KnowledgeVersion.version.desc()).limit(limit).all()
    return [r.to_dict() for r in rows]


def get_knowledge_version(db: Session, knowledge_version_id: str) -> dict:
    row = db.get(models.KnowledgeVersion, knowledge_version_id)
    if row is None:
        raise StrategyError("NOT_FOUND", f"知识版本不存在：{knowledge_version_id}")
    return row.to_dict()


# ================================================================ 试用配额分配
def allocate_trial_plans(db: Session, *, knowledge_version_id: str,
                         plan_ids: Sequence[str], actor: str | None = None,
                         reason: str = "") -> dict:
    """把一批新计划分配给某条 **TRIAL** 知识，**受 20% 配额约束**。

    配额口径（**每一步都留痕**，被拒的计划逐条给出原因）：

    * 分母 = 本次提交中**真实存在**的计划条数（去重后；幽灵 id 不计入）；
    * ``quota = floor(分母 × 20%)``；
    * 计划必须**真的存在**于 ``edit_plans``（否则 ``MISSING_PLAN``）——
      不给"不存在的计划"发配额，否则配额会被空转消耗掉；
    * 取前 ``quota`` 条（按 plan_id 排序，**确定性**），其余 ``OVER_QUOTA``。

    ⚠️ 不存在的计划**不会被静默丢弃**：它们在 ``rejected`` 里逐条报出来。
    ⚠️ 幽灵 id **也不进分母**：否则"多写几个假 id"就能把 20% 灌到 33%（见下面的注释）。
    """
    kv = db.get(models.KnowledgeVersion, knowledge_version_id)
    if kv is None:
        raise StrategyError("NOT_FOUND", f"知识版本不存在：{knowledge_version_id}")
    if kv.status != "TRIAL":
        raise StrategyError("NOT_IN_TRIAL",
                            f"只有 TRIAL 的知识才能分配计划试用（当前 {kv.status}）",
                            "L-03「人工确认开启试验时…」")

    unique: list[str] = []
    duplicates: list[str] = []
    for pid in plan_ids:
        if not isinstance(pid, str) or not pid:
            raise StrategyError("INVALID_FIELD", "plan_ids 里有空值/非字符串")
        if pid in unique:
            duplicates.append(pid)
        else:
            unique.append(pid)

    known = {r[0] for r in db.query(models.EditPlan.id)
             .filter(models.EditPlan.id.in_(unique)).all()} if unique else set()
    eligible = sorted([p for p in unique if p in known])
    missing = sorted([p for p in unique if p not in known])

    total = len(unique)                 # 提交了多少条去重后的 id（含不存在的，供对账）
    # ⚠️ 分母必须是**真实计划数**（eligible），**不是**提交条数。
    # 若拿提交条数当分母，调用方就能靠**塞不存在的 id 把配额灌大**：
    # 12 条真计划 + 8 个幽灵 id ⇒ floor(20×0.20) = 4，而 4/12 ≈ 33% > 20%。
    # 幽灵 id 不是"新内容计划"，它不该进入分母。
    quota = trial_quota(len(eligible))
    accepted = eligible[:quota]
    over = eligible[quota:]

    rejected = [{"plan_id": p, "reason": REJECT_OVER_QUOTA} for p in over]
    rejected += [{"plan_id": p, "reason": REJECT_MISSING_PLAN} for p in missing]

    audit = _audit(
        db, entity_type="knowledge", entity_id=kv.id, kind="trial_allocation",
        from_status=kv.status, to_status=kv.status, actor=actor,
        reason=reason or "TRIAL 计划分配（受 20% 配额）", scope=dict(kv.scope or {}),
        expected_version=kv.version,
        payload={"rules_version": STRATEGY_RULES_VERSION,
                 "total_submitted": total, "eligible": len(eligible),
                 "quota": quota, "share": TRIAL_MAX_SHARE,
                 "accepted": accepted, "rejected": rejected,
                 "duplicates": duplicates})
    db.commit()
    db.refresh(audit)

    return {"knowledge_version_id": kv.id, "status": kv.status,
            "rules_version": STRATEGY_RULES_VERSION,
            "share": TRIAL_MAX_SHARE, "total_submitted": total,
            "eligible": len(eligible), "quota": quota,
            "accepted": accepted, "rejected": rejected,
            "duplicates": duplicates, "audit_id": audit.id}


# ================================================================ 策略：创建 / 启用 / 回滚
def _active_strategy(db: Session) -> models.StrategyVersion | None:
    """当前生效的策略版本。**至多一行**（数据库部分唯一索引兜住）——
    所以这里用 ``one_or_none``：真出现两行要**当场炸**，不能悄悄取第一条。"""
    return (db.query(models.StrategyVersion)
            .filter(models.StrategyVersion.status == "ACTIVE")
            .order_by(models.StrategyVersion.version.desc()).one_or_none())


def effective_parameters(db: Session) -> dict | None:
    """**生效参数** —— L-03「候选不会写入生效参数」的落点。

    返回值**只**可能来自唯一的 ``ACTIVE`` 策略版本。DRAFT/TRIAL 的知识、
    INACTIVE/RETIRED 的策略，**在结构上**进不来（不是靠调用方过滤）。

    回传 ``strategy_version_id`` + ``version``：L-03「所有推荐**记录使用了哪一版策略**」。
    """
    row = _active_strategy(db)
    if row is None:
        return None
    refs = list(row.knowledge_version_ids or [])
    return {"strategy_version_id": row.id, "version": row.version,
            "parameters": dict(row.parameters or {}),
            "knowledge_version_ids": refs,
            "activated_by": row.activated_by,
            "activated_at": row.activated_at.isoformat(timespec="seconds")
            if row.activated_at else None,
            "rules_version": STRATEGY_RULES_VERSION}


def create_strategy(db: Session, *, parameters: dict, knowledge_version_ids: Sequence[str] = (),
                    created_by: str | None = None) -> dict:
    """立一版**未启用**策略（``INACTIVE``）。

    允许引用尚未 ACTIVE 的知识 —— 但**启用时**会被拒（见 ``activate_strategy``）。
    这样"候选不写生效策略"是**两道关**：未启用时不生效，启用时又要求依据都已 ACTIVE。
    """
    # L-03「策略作用只限于排序、推荐模板或提示…不允许绕过商品审核、事实、素材身份和质检」。
    # 这一关必须**在写库之前**：参数一旦落库，"它能不能绕过质检"就只是注释里的一句话了。
    _assert_strategy_parameters(parameters)

    refs = [str(x) for x in knowledge_version_ids]
    for kid in refs:
        if db.get(models.KnowledgeVersion, kid) is None:
            raise StrategyError("NOT_FOUND", f"依据的知识版本不存在：{kid}")

    last = (db.query(models.StrategyVersion)
            .order_by(models.StrategyVersion.version.desc()).first())
    active = _active_strategy(db)
    row = models.StrategyVersion(
        id=str(uuid.uuid4()),
        parent_id=(active.id if active else (last.id if last else None)),
        version=((last.version + 1) if last else 1), status="INACTIVE",
        knowledge_version_ids=refs, parameters=dict(parameters or {}),
        created_by=created_by, created_at=_now())
    db.add(row)
    db.commit()
    db.refresh(row)
    return row.to_dict()


def _switch_active(db: Session, target: models.StrategyVersion, *, actor: str,
                   reason: str, expected_current_id: str | None,
                   kind_payload: dict) -> dict:
    """把 ``target`` 切成唯一生效版本。**一次事务内**完成：旧的下、新的上。"""
    if not actor:
        raise StrategyError("APPROVAL_REQUIRED", "启用策略需要人工批准（必须给 actor）")
    current = _active_strategy(db)
    current_id = current.id if current else None
    if current_id != expected_current_id:
        raise StrategyError(
            "CONFLICT_STATE",
            f"当前生效版本已不是你以为的那一版（期望 {expected_current_id!r}，实际 {current_id!r}）",
            "重新读一次 GET /api/v1/strategies/active 再提交")
    if target.status == "RETIRED":
        raise StrategyError("RETIRED_TARGET", "已停用的策略版本不能再启用")

    # 依据必须都已 ACTIVE —— 「候选不会写入生效参数」的第二道关。
    not_active = []
    for kid in list(target.knowledge_version_ids or []):
        kv = db.get(models.KnowledgeVersion, kid)
        if kv is None or kv.status != "ACTIVE":
            not_active.append({"knowledge_version_id": kid,
                               "status": (kv.status if kv else None)})
    if not_active:
        raise StrategyError(
            "UNACTIVATED_KNOWLEDGE",
            "策略依据里含有尚未生效（或不存在）的知识版本，拒绝启用",
            f"共 {len(not_active)} 条：{not_active[:3]}")

    from_status = current.status if current else None
    if current is not None:
        # ⚠️ 只改 status；activated_by/activated_at 是**历史事实**，不清空。
        current.status = "INACTIVE"
        db.flush()
    target.status = "ACTIVE"
    # ⚠️ 两边的语义**不一样**，别混：
    #   * 被切走的旧版：只改 status，``activated_by``/``activated_at`` **保留**
    #     （"这一版当年是谁批准的"，清掉就等于没人批过）；
    #   * 切上去的新版：``activated_by``/``activated_at`` 写成**这一次**的批准人与时间
    #     （"**当前生效的这一版**是谁批准的"）。
    # 所以"回滚到 v1"会让 v1 的 activated_by 变成回滚人 —— 那是对的：
    # 现在生效的 v1 确实是这个人刚批回来的。而**首次**由谁启用并没有丢，
    # 它在那条 kind='transition' 的流水里（每次启用都追加一条，append-only）。
    target.activated_by = actor
    target.activated_at = _now()

    tr = _audit(db, entity_type="strategy", entity_id=target.id, kind="transition",
                from_status=from_status, to_status="ACTIVE", actor=actor,
                reason=reason, scope={}, expected_version=target.version,
                payload={"previous_strategy_version_id": current_id,
                         "activated_strategy_version_id": target.id,
                         "activated_version": target.version,
                         "knowledge_version_ids": list(target.knowledge_version_ids or []),
                         **kind_payload})
    db.commit()
    db.refresh(target)
    db.refresh(tr)
    return {"strategy": target.to_dict(),
            "previous_strategy_version_id": current_id, "transition_id": tr.id}


def activate_strategy(db: Session, *, strategy_version_id: str,
                      expected_current_id: str | None, actor: str,
                      reason: str = "") -> dict:
    """切换生效策略（契约 §11「``expected_current_id`` → **原子切版本**」）。

    ``expected_current_id`` 是**乐观锁**：调用方必须说出"我以为现在是哪一版"。
    与实际不符就 409 拒绝 —— 否则两个并发启用会变成"后写入者获胜"，
    而 L-03 的原则是**冲突要停下来给人看**。
    """
    target = db.get(models.StrategyVersion, strategy_version_id)
    if target is None:
        raise StrategyError("NOT_FOUND", f"策略版本不存在：{strategy_version_id}")
    if target.status == "ACTIVE":
        raise StrategyError("ALREADY_ACTIVE", "该策略版本已经是当前生效版本")
    return _switch_active(db, target, actor=actor, reason=reason,
                          expected_current_id=expected_current_id,
                          kind_payload={"action": "activate"})


def rollback_strategy(db: Session, *, target_version: int, reason: str, actor: str) -> dict:
    """一键退回上一版（契约 §11「``target_version,reason`` → **不改旧历史**」）。

    「不改旧历史」有两层意思，本实现两层都守：

    1. **不删、不改审计流水**：回滚只是**追加**一条 transition；
    2. **不改被回滚那一版的内容**：旧版本行仍在，``activated_by``/``activated_at`` 保留，
       只把 ``status`` 从 ACTIVE 落回 INACTIVE。
    """
    target = (db.query(models.StrategyVersion)
              .filter(models.StrategyVersion.version == int(target_version)).one_or_none())
    if target is None:
        raise StrategyError("NOT_FOUND", f"策略版本号不存在：{target_version}")
    current = _active_strategy(db)
    current_id = current.id if current else None
    if current is not None and current.version == int(target_version):
        raise StrategyError("ALREADY_ACTIVE", f"v{target_version} 已经是当前生效版本")
    if not reason:
        raise StrategyError("REASON_REQUIRED", "回滚必须写明理由（事后要能回答为什么退）")
    return _switch_active(db, target, actor=actor, reason=reason,
                          expected_current_id=current_id,
                          kind_payload={"action": "rollback",
                                        "rollback_target_version": int(target_version)})


def list_strategy_versions(db: Session, *, limit: int = 100) -> list[dict]:
    rows = (db.query(models.StrategyVersion)
            .order_by(models.StrategyVersion.version.desc()).limit(limit).all())
    return [r.to_dict() for r in rows]


def get_strategy(db: Session, strategy_version_id: str) -> dict:
    row = db.get(models.StrategyVersion, strategy_version_id)
    if row is None:
        raise StrategyError("NOT_FOUND", f"策略版本不存在：{strategy_version_id}")
    return row.to_dict()


def list_conflict_todos(db: Session, *, limit: int = 100) -> list[dict]:
    """未处置的冲突待办（``kind='conflict_todo'``）。"""
    return list_transitions(db, kind="conflict_todo", limit=limit)


__all__ = [
    "CONFLICT_DIRECTION_REVERSAL", "DEFAULT_REVIEW_DAYS", "DIRECTIONS",
    "KNOWLEDGE_HUMAN_APPROVAL_REQUIRED", "KNOWLEDGE_STATUSES", "KNOWLEDGE_TRANSITIONS",
    "REJECT_DUPLICATE_PLAN", "REJECT_MISSING_PLAN", "REJECT_OVER_QUOTA",
    "STRATEGY_RULES_VERSION", "STRATEGY_STATUSES", "StrategyError", "TRIAL_MAX_SHARE",
    "activate_strategy", "allocate_trial_plans", "create_knowledge", "create_strategy",
    "detect_conflicts", "effective_parameters", "find_due_reviews",
    "get_knowledge_version", "get_strategy", "list_conflict_todos",
    "list_knowledge_versions", "list_strategy_versions", "list_transitions",
    "rollback_strategy", "scopes_provably_disjoint", "set_knowledge_lock",
    "transition_knowledge", "trial_quota",
]
