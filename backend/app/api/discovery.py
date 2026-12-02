"""自动发现与候选池 API（实施手册 §7 P3.1/P3.2；验收 T10–T15）。

刻意的边界
----------
1. **发现异步执行**。POST /rounds 只提交持久作业并返回 job_id，真实浏览器采集
   由任务中心执行，状态、取消与人工介入沿用作业接口。
2. **"自动发现可用"不是配置开关**。它由 ``reporting.health_report`` 依
   「真实（非夹具）样本证据 + 能力实测」计算，夹具跑通一律不算（T10 关卡原文）。
   HTTP 200 只表示这次查询完成；是否可用看 ``auto_discovery_available`` 字段。
3. **未配置的来源照实显示**。只有名字、没有有效 ID/链接的账号会以
   ``NOT_CONFIGURED`` 出现在清单里（T12）—— 过滤掉它就等于把"我填了名字但
   根本没接通"这件事藏了起来。
4. **未知不补零**（契约 §5）。指标缺失返回 ``null``；候选的归一化分
   （``adaptation``）与证据覆盖率（``coverage``）分开呈现（T14）。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..database import SessionLocal
from ..services.discovery import reporting, store
from ..services.discovery.jobs import DISCOVERY_STAGE, DiscoveryRoundIn
from ..services.job_store import JobStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/discovery", tags=["discovery"])

#: ``store.StoreError.code`` → HTTP 状态码。默认 400（客户端给的东西不对），
#: 只有"对象不存在"是 404 —— 一律 400 会让界面分不清"我传错了"和"它没了"。
_STORE_STATUS = {
    "CANDIDATE_NOT_FOUND": 404,
    "ROUND_NOT_FOUND": 404,
    "CHANNEL_NOT_FOUND": 404,
    "UNKNOWN_STATUS": 400,
    "UNKNOWN_FEEDBACK_KIND": 400,
    "REASON_REQUIRED": 422,
    "PERSON_REQUIRED": 422,
}


def _store_http(exc: store.StoreError) -> HTTPException:
    return HTTPException(
        status_code=_STORE_STATUS.get(exc.code, 400),
        detail={"code": exc.code, "message": str(exc)},
    )


# ------------------------------------------------------------------ 健康 / 来源


@router.get("/health")
def discovery_health() -> dict[str, Any]:
    """来源能力矩阵 + 降级决策 + 候选池概览（T10 / T12）。
    """
    with SessionLocal() as db:
        return reporting.health_report(db)


@router.get("/channels")
def list_channels() -> dict[str, Any]:
    """人工维护的来源清单（含"只有名字、未配置"的记录）。

    ⚠️ 返回体与 ``/health`` 里的 ``channels`` **必须是同一个形状**
    （`registry.as_dict()`：``channels`` / ``runnable`` / ``not_configured`` /
    ``halted`` / ``decision``）。曾经这里另写成 ``items``，于是同一份来源清单
    在两条路径下字段名不同 —— 前端按其中一种写就必然读空（本轮实测：
    读空后整页白屏，因为渲染时访问了 ``undefined.length``）。
    这是 P2「同一语义的回报体各写各的，必有一处漏字段」的同类问题。
    形状一致性由 ``test_channels_endpoint_shape_matches_health_payload`` 钉住。
    """
    with SessionLocal() as db:
        return reporting.channel_registry(db).as_dict()


class ChannelUpsert(BaseModel):
    """登记 / 更新来源。

    ``account_id`` 与 ``url`` 都允许为空 —— 业主可能先只写下名字，之后再去
    补链接。此时该通道会被判定为 ``NOT_CONFIGURED``（不会被当作已接通来源），
    这比拒绝写入更接近事实：**没接通**和**没登记**是两件事。
    """

    kind: str = Field(default="AUTHOR", description="SEARCH / AUTHOR / MANUAL_IMPORT")
    provider: str = Field(default="douyin")
    channel_id: str | None = None
    display_name: str | None = None
    account_id: str | None = None
    url: str | None = None
    enabled: bool = True
    note: str | None = None


@router.post("/channels")
def upsert_channel(body: ChannelUpsert) -> dict[str, Any]:
    """登记或更新一个来源通道。"""
    with SessionLocal() as db:
        try:
            row = store.upsert_channel(
                db, kind=body.kind, provider=body.provider,
                channel_id=body.channel_id, display_name=body.display_name,
                account_id=body.account_id, url=body.url,
                enabled=body.enabled, note=body.note,
            )
        except store.StoreError as exc:
            raise _store_http(exc) from exc
        db.commit()
        registry = reporting.channel_registry(db)
        view = next(c.as_dict() for c in registry.channels if c.channel_id == row.id)
        return {
            "ok": True,
            "channel": view,
            "decision": registry.decide().as_dict(),
            "note": "未填有效 ID/链接时该来源判定为「未配置」，不计入可用来源",
        }


# ------------------------------------------------------------------ 候选池


@router.get("/pool")
def discovery_pool() -> dict[str, Any]:
    """候选池概览（总数 / 可标识 / 隔离 / 按状态 / 按档位）。"""
    with SessionLocal() as db:
        return reporting.pool_summary(db)


@router.get("/candidates")
def list_candidates(
    platform: str | None = None,
    status: str | None = None,
    tier: str | None = None,
    author_id: str | None = None,
    include_quarantined: bool = Query(
        False, description="默认不返回隔离行；显式打开可看到「来源给了但没法用」的条目"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """候选列表。**默认不含隔离行**，但可用开关取回。"""
    with SessionLocal() as db:
        rows = store.list_candidates(
            db, platform=platform, status=status, tier=tier, author_id=author_id,
            include_quarantined=include_quarantined, limit=limit, offset=offset,
        )
        return reporting.candidates_view(db, rows)


def _detail_view(db, row) -> dict[str, Any]:
    """候选详情的**唯一**构造器（详情页与「提交反馈」的回报体共用）。

    ⚠️ 为什么必须共用：前端拿到回报体是**整体替换**详情状态的。
    实测缺陷：GET 详情传了 `with_occurrences=True`，而 POST 反馈端点只传了
    `with_feedback=True` ⇒ 反馈回报体里**没有 `occurrences` 键** ⇒ 前端
    `(detail.occurrences ?? [])` 兜成空数组 ⇒ 界面把刚还在的 1 条命中记录
    显示成「没有命中记录。」（数据库里那条好好的）。
    症状是"提交反馈把历史抹了"，真因是两处各写各的开关。
    ⇒ 开关只有一处（这里），要改一起改。
    """
    return reporting.candidate_view(
        db, row, with_occurrences=True, with_feedback=True)


@router.get("/candidates/{candidate_id}")
def get_candidate(candidate_id: str) -> dict[str, Any]:
    """候选详情：含命中记录、反馈历史与「为什么推荐 / 缺哪些证据」。"""
    with SessionLocal() as db:
        row = store.get_candidate(db, candidate_id)
        if row is None:
            raise HTTPException(status_code=404, detail={
                "code": "CANDIDATE_NOT_FOUND", "message": f"候选不存在：{candidate_id}"})
        return _detail_view(db, row)


class FeedbackIn(BaseModel):
    """人工反馈。**理由必填** —— 没有理由的拒绝无法复盘（D-04）。"""

    kind: str = Field(description="KEEP / IRRELEVANT / NOT_FILMABLE / STRUCTURE_ONLY / SAME_PRODUCT_PENDING")
    person: str = Field(description="记录人（反馈必须可追责）")
    reason: str = Field(description="理由，不能为空")


@router.post("/candidates/{candidate_id}/feedback")
def add_feedback(candidate_id: str, body: FeedbackIn) -> dict[str, Any]:
    """追加一条人工反馈。

    反馈是**追加**的事件记录，不覆盖历史（D-04）："先收藏、后否掉"这个顺序
    本身就是判断依据，覆盖会让它消失。

    ``apply_status`` 只改**可审阅的**现状字段，不动评分权重 ——
    "不立即训练黑箱评分"（P3.2）。
    """
    apply_status = {
        "KEEP": "KEPT",
        "IRRELEVANT": "REJECTED",
        "NOT_FILMABLE": "REJECTED",
        "STRUCTURE_ONLY": "STRUCTURE_ONLY",
        "SAME_PRODUCT_PENDING": "SAME_PRODUCT_PENDING",
    }.get(body.kind)
    with SessionLocal() as db:
        try:
            fb = store.add_feedback(
                db, candidate_id=candidate_id, kind=body.kind,
                person=body.person, reason=body.reason,
            )
            row = store.get_candidate(db, candidate_id)
            if apply_status and row is not None:
                store.set_status(db, candidate_id=candidate_id, status=apply_status)
        except store.StoreError as exc:
            raise _store_http(exc) from exc
        db.commit()
        return {
            "ok": True,
            "feedback": fb.to_dict(),
            # 与 GET 详情**同一个构造器** —— 前端整体替换状态，
            # 两个端点各写各的开关必有一处漏字段（见 `_detail_view`）。
            "candidate": _detail_view(db, row) if row is not None else None,
            "status_applied": apply_status,
            "note": "反馈已追加；评分权重未被本次反馈改动",
        }


# ------------------------------------------------------------------ 轮次


@router.post("/rounds", status_code=202)
def start_round(body: DiscoveryRoundIn) -> dict[str, Any]:
    """提交一轮新发现；重复发现应留下独立轮次与命中记录。"""
    job_id = JobStore(SessionLocal).create(DISCOVERY_STAGE, body.model_dump())
    return {"ok": True, "job_id": job_id, "status": "QUEUED",
            "note": "发现已排队；如需登录或人机验证，请在浏览器完成后从任务中心重新提交"}


@router.get("/rounds")
def list_rounds(
    limit: int = Query(20, ge=1, le=200),
    is_fixture: bool | None = Query(
        None, description="按来源类型过滤；true=夹具轮次（不得用于宣布自动发现可用）"),
) -> dict[str, Any]:
    """历史轮次。**把 ``is_fixture`` 显式暴露出来** —— 夹具轮次不能当作
    自动发现的证据，界面必须能一眼分开。
    """
    with SessionLocal() as db:
        rows = store.list_rounds(db, limit=limit, is_fixture=is_fixture)
        return {
            "items": [r.to_dict() for r in rows],
            "count": len(rows),
            "evidence": reporting.real_sample_evidence(db),
        }


@router.get("/rounds/{round_id}")
def get_round(round_id: str) -> dict[str, Any]:
    """轮次详情。"""
    with SessionLocal() as db:
        row = store.get_round(db, round_id)
        if row is None:
            raise HTTPException(status_code=404, detail={
                "code": "ROUND_NOT_FOUND", "message": f"轮次不存在：{round_id}"})
        return row.to_dict()
