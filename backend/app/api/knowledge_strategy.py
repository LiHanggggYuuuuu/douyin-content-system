# -*- coding: utf-8 -*-
"""知识与策略接口（P8.2 / T32；契约 §11；主 PRD §12 L-03）。

契约 §11 列到的三个端点**落成同名路径**：

    | POST /knowledge/{id}/transition | 状态、scope、reason | 候选无生效参数 |
    | POST /strategies/{id}/activate | expected_current_id | 原子切版本 |
    | POST /strategies/rollback | target_version,reason | 不改旧历史 |

⚠️ **契约外新增的端点**（契约 §11 表尾只允许"普通详情/列表 GET 按同规范补充，
不得新增隐式业务动作"）—— 这里新增的都是**显式**动作，且**对生产参数零影响**，
逐条登记如下，不含糊：

| 新增端点 | 为什么非有不可 | 对生产参数的影响 |
|---|---|---|
| ``POST /knowledge`` | §11 只给了 ``transition``；候选总得有个**产生**的地方 | **无**：建出来就是 ``DRAFT``，而 ``effective_parameters()`` 只认 ACTIVE 策略 |
| ``POST /strategies`` | §11 只给了 ``activate``/``rollback``，两者都要求版本已存在 | **无**：建出来就是 ``INACTIVE`` |
| ``POST /knowledge/{id}/lock`` | L-03 明写"人工锁定"，锁是**输入**不是状态迁移 | **无** |
| ``POST /knowledge/{id}/trial-allocations`` | L-03「最多影响20%的新内容计划」需要一个**发配额**的动作 | **无**：只发配额、只留痕，不改任何策略参数 |

`GET`` 类端点（列表/详情/到期复核/冲突待办/生效参数）按契约 §11 表尾注"可按同规范补充"。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..database import SessionLocal
from ..services import knowledge_strategy as KS

router = APIRouter(prefix="/api/v1", tags=["knowledge-strategy"])

#: ``StrategyError.code`` → HTTP 状态。
#: ⚠️ 显式列出来而不是"一律 400"：**422 = 这次请求本身不合法（改请求再试）**，
#: **409 = 请求合法但当前状态不允许（要先去改状态）**。两者给前端的下一步动作完全不同。
_STATUS_BY_CODE: dict[str, int] = {
    "INVALID_FIELD": 422,
    "POLICY_BYPASS": 422,
    "SCOPE_REQUIRED": 422,
    "APPROVAL_REQUIRED": 422,
    "REASON_REQUIRED": 422,
    "NOT_FOUND": 404,
    "ILLEGAL_TRANSITION": 409,
    "CONFLICT_STATE": 409,
    "ALREADY_ACTIVE": 409,
    "LOCKED": 409,
    "NOT_IN_TRIAL": 409,
    "UNACTIVATED_KNOWLEDGE": 409,
    "RETIRED_TARGET": 409,
}


def _fail(exc: KS.StrategyError) -> HTTPException:
    return HTTPException(status_code=_STATUS_BY_CODE.get(exc.code, 400),
                         detail={"code": exc.code, "message": exc.message,
                                 "hint": exc.hint})


# ================================================================ 知识
class KnowledgeCreate(BaseModel):
    conclusion: str = Field(..., min_length=1, description="结论")
    recommendation: str = ""
    #: 冲突判据的两项：同一 ``target`` 上``direction`` 相反 ⇒ 生成冲突待办。
    target: str = ""
    direction: str = Field("", description="'+' 或 '-'；参与冲突判定")
    scope: dict | None = Field(None, description="适用边界（TRIAL/ACTIVE 时必填）")
    analysis_run_ids: list[str] = []
    n: int | None = None
    limitations: str = ""
    success_criteria: str = ""
    failure_criteria: str = ""
    next_action: str = ""
    family_id: str | None = Field(None, description="不传则新建一个版本族")
    created_by: str | None = None
    review_days: int = 30


class KnowledgeTransition(BaseModel):
    to_status: str
    scope: dict | None = None
    reason: str = ""
    actor: str | None = Field(None, description="TRIAL/ACTIVE 必填：人工批准者")


class KnowledgeLock(BaseModel):
    locked: bool
    actor: str | None = None
    reason: str = ""


class TrialAllocation(BaseModel):
    plan_ids: list[str] = Field(..., min_length=1)
    actor: str | None = None
    reason: str = ""


@router.post("/knowledge", status_code=201)
def create_knowledge(body: KnowledgeCreate):
    """立一条**候选**（``DRAFT``）。顺手检查与已 ACTIVE 知识的方向冲突。"""
    with SessionLocal() as db:
        try:
            return {"ok": True, "data": KS.create_knowledge(
                db, conclusion=body.conclusion, recommendation=body.recommendation,
                target=body.target, direction=body.direction, scope=body.scope,
                analysis_run_ids=body.analysis_run_ids, n=body.n,
                limitations=body.limitations, success_criteria=body.success_criteria,
                failure_criteria=body.failure_criteria, next_action=body.next_action,
                family_id=body.family_id, created_by=body.created_by,
                review_days=body.review_days)}
        except KS.StrategyError as exc:
            raise _fail(exc) from exc


@router.post("/knowledge/{knowledge_version_id}/transition")
def transition_knowledge(knowledge_version_id: str, body: KnowledgeTransition):
    with SessionLocal() as db:
        try:
            return {"ok": True, "data": KS.transition_knowledge(
                db, knowledge_version_id=knowledge_version_id,
                to_status=body.to_status, scope=body.scope, reason=body.reason,
                actor=body.actor)}
        except KS.StrategyError as exc:
            raise _fail(exc) from exc


@router.post("/knowledge/{knowledge_version_id}/lock")
def lock_knowledge(knowledge_version_id: str, body: KnowledgeLock):
    with SessionLocal() as db:
        try:
            return {"ok": True, "data": {"knowledge": KS.set_knowledge_lock(
                db, knowledge_version_id=knowledge_version_id, locked=body.locked,
                actor=body.actor, reason=body.reason)}}
        except KS.StrategyError as exc:
            raise _fail(exc) from exc


@router.post("/knowledge/{knowledge_version_id}/trial-allocations")
def allocate_trial(knowledge_version_id: str, body: TrialAllocation):
    """把一批计划分配给某条 TRIAL 知识，**受 20% 配额约束**（floor，不向上取整）。"""
    with SessionLocal() as db:
        try:
            return {"ok": True, "data": KS.allocate_trial_plans(
                db, knowledge_version_id=knowledge_version_id,
                plan_ids=body.plan_ids, actor=body.actor, reason=body.reason)}
        except KS.StrategyError as exc:
            raise _fail(exc) from exc


@router.get("/knowledge")
def list_knowledge(status: str | None = None, family_id: str | None = None,
                   limit: int = 100):
    with SessionLocal() as db:
        return {"ok": True, "items": KS.list_knowledge_versions(
            db, status=status, family_id=family_id, limit=max(1, min(limit, 200)))}


@router.get("/knowledge/due-reviews")
def due_reviews():
    """到期待复核清单。**只报不改**（不因时间衰减宣称结论变假）。"""
    with SessionLocal() as db:
        return {"ok": True, "items": KS.find_due_reviews(db)}


@router.get("/knowledge/{knowledge_version_id}")
def get_knowledge(knowledge_version_id: str):
    with SessionLocal() as db:
        try:
            return {"ok": True, "knowledge": KS.get_knowledge_version(
                db, knowledge_version_id),
                "transitions": KS.list_transitions(
                    db, entity_id=knowledge_version_id, limit=100)}
        except KS.StrategyError as exc:
            raise _fail(exc) from exc


# ================================================================ 策略
class StrategyCreate(BaseModel):
    parameters: dict = Field(default_factory=dict)
    knowledge_version_ids: list[str] = []
    created_by: str | None = None


class StrategyActivate(BaseModel):
    #: 乐观锁：调用方必须说出"我以为现在是哪一版"（没有生效版本时传 null）。
    expected_current_id: str | None = None
    actor: str
    reason: str = ""


class StrategyRollback(BaseModel):
    target_version: int = Field(..., ge=1)
    reason: str = Field(..., min_length=1)
    actor: str


@router.post("/strategies", status_code=201)
def create_strategy(body: StrategyCreate):
    """立一版**未启用**策略（``INACTIVE``）。对生效参数零影响。"""
    with SessionLocal() as db:
        try:
            return {"ok": True, "strategy": KS.create_strategy(
                db, parameters=body.parameters,
                knowledge_version_ids=body.knowledge_version_ids,
                created_by=body.created_by)}
        except KS.StrategyError as exc:
            raise _fail(exc) from exc


@router.post("/strategies/{strategy_version_id}/activate")
def activate_strategy(strategy_version_id: str, body: StrategyActivate):
    """原子切版本。``expected_current_id`` 不符就 409（不是"后写入者获胜"）。"""
    with SessionLocal() as db:
        try:
            return {"ok": True, "data": KS.activate_strategy(
                db, strategy_version_id=strategy_version_id,
                expected_current_id=body.expected_current_id, actor=body.actor,
                reason=body.reason)}
        except KS.StrategyError as exc:
            raise _fail(exc) from exc


@router.post("/strategies/rollback")
def rollback_strategy(body: StrategyRollback):
    """一键退回指定版本号；必须给理由；不改旧历史。"""
    with SessionLocal() as db:
        try:
            return {"ok": True, "data": KS.rollback_strategy(
                db, target_version=body.target_version, reason=body.reason,
                actor=body.actor)}
        except KS.StrategyError as exc:
            raise _fail(exc) from exc


@router.get("/strategies")
def list_strategies(limit: int = 100):
    with SessionLocal() as db:
        return {"ok": True,
                "items": KS.list_strategy_versions(db, limit=max(1, min(limit, 200)))}


@router.get("/strategies/active")
def active_strategy():
    """当前生效策略（可能为 ``null``：**没有生效策略也是一种合法状态**）。"""
    with SessionLocal() as db:
        return {"ok": True, "effective": KS.effective_parameters(db)}


@router.get("/strategies/effective-parameters")
def effective_parameters():
    """生效参数。**只**来自唯一 ACTIVE 策略版本 —— DRAFT/TRIAL 结构上进不来。"""
    with SessionLocal() as db:
        return {"ok": True, "effective": KS.effective_parameters(db)}


@router.get("/strategies/{strategy_version_id}")
def get_strategy(strategy_version_id: str):
    with SessionLocal() as db:
        try:
            return {"ok": True, "strategy": KS.get_strategy(db, strategy_version_id),
                    "transitions": KS.list_transitions(
                        db, entity_id=strategy_version_id, limit=100)}
        except KS.StrategyError as exc:
            raise _fail(exc) from exc


# ================================================================ 冲突待办 / 流水
@router.get("/conflicts")
def list_conflicts(limit: int = 100):
    with SessionLocal() as db:
        return {"ok": True,
                "items": KS.list_conflict_todos(db, limit=max(1, min(limit, 200)))}


@router.get("/lifecycle-transitions")
def list_lifecycle_transitions(entity_type: str | None = None, kind: str | None = None,
                               limit: int = 100):
    with SessionLocal() as db:
        return {"ok": True, "items": KS.list_transitions(
            db, entity_type=entity_type, kind=kind, limit=max(1, min(limit, 200)))}
