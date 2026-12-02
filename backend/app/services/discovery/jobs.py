"""持久发现作业：复用真实浏览器桥接、来源清单与 round 编排。"""
from __future__ import annotations

import threading
from contextlib import contextmanager, nullcontext
from typing import Annotated
from urllib.parse import unquote, urlparse

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from ...database import SessionLocal
from ..job_worker import JobContext, JobFailure
from . import reporting, store
from .bridge import AgentBrowserBridge
from .browser_lock import SessionBusy
from .channels import ChannelKind
from .contracts import CapabilityHealth, DiscoveryStatus, utcnow
from .douyin import EXPECTED_FIELDS, DouyinProvider
from .query_plan import Budget, build_plan
from .round import run_round

DISCOVERY_STAGE = "discovery"
_SEEDS = ("product_names", "category_synonyms", "owner_styles", "shootable_problems")
Seed = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class DiscoveryRoundIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_names: list[Seed] = Field(default_factory=list, max_length=50)
    category_synonyms: list[Seed] = Field(default_factory=list, max_length=50)
    owner_styles: list[Seed] = Field(default_factory=list, max_length=50)
    shootable_problems: list[Seed] = Field(default_factory=list, max_length=50)
    max_queries: int = Field(default=10, ge=1, le=10, strict=True)
    per_query_limit: int = Field(default=30, ge=1, le=30, strict=True)

    @model_validator(mode="after")
    def require_query(self):
        seeds = {key: getattr(self, key) for key in _SEEDS}
        if not build_plan(**seeds).queries:
            raise ValueError("请提供至少一个有效商品名称、品类、风格或拍摄问题")
        return self


class _Cancelled(Exception):
    """在安全批次边界把取消交还 worker 落终态，不关闭人工验证窗口。"""


def _checkpoint(ctx: JobContext) -> None:
    if ctx.cancelled():
        raise _Cancelled()
    if not ctx.heartbeat():
        raise RuntimeError("发现作业租约已失去，停止推进")


@contextmanager
def _browser_lease(ctx: JobContext):
    """浏览器 batch 可能长于租约；网络等待期间独立续租。"""
    stopped = threading.Event()
    errors: list[Exception] = []

    def heartbeat():
        try:
            while not stopped.wait(min(10.0, ctx.store.lease_seconds / 3)):
                _checkpoint(ctx)
        except Exception as exc:
            # 线程是边界：异常保留并在主执行线程重新抛出，不能静默丢失。
            errors.append(exc)

    _checkpoint(ctx)
    thread = threading.Thread(target=heartbeat, name=f"discovery-lease-{ctx.job_id[:8]}", daemon=True)
    thread.start()
    try:
        yield
        if errors:
            raise errors[0]
        _checkpoint(ctx)
    finally:
        stopped.set()
        thread.join()


def _author_id(channel) -> str:
    if channel.account_id and channel.account_id.strip():
        return channel.account_id.strip()
    parsed = urlparse(channel.url)
    parts = parsed.path.strip("/").split("/")
    if parsed.hostname in {"www.douyin.com", "douyin.com"} and len(parts) == 2 and parts[0] == "user" and parts[1]:
        return unquote(parts[1])
    raise JobFailure("SOURCE_UNAVAILABLE", f"来源「{channel.display_name or channel.channel_id}」需要有效账号 ID 或抖音 /user/ 链接")


def handle_discovery(ctx: JobContext) -> None:
    try:
        body = DiscoveryRoundIn.model_validate(ctx.input_payload)
    except ValidationError as exc:
        raise JobFailure("SCHEMA_MISMATCH", f"发现参数无效：{exc}") from exc

    try:
        _checkpoint(ctx)
        with SessionLocal() as db:
            registry = reporting.channel_registry(db)
        runnable = [c for c in registry.runnable() if c.provider == "douyin"]
        if not runnable:
            raise JobFailure("SOURCE_UNAVAILABLE", "没有可运行的抖音来源，请启用搜索或配置对标账号后重新提交；也可人工导入参考片")
        can_search = any(c.kind is ChannelKind.SEARCH for c in runnable)
        seeds = {key: getattr(body, key) if can_search else [] for key in _SEEDS}
        budget = Budget(max_queries=body.max_queries, per_query_limit=body.per_query_limit)
        plan = build_plan(**seeds, budget=budget)
        # 搜索与账号共用每轮请求上限；名单过长时本轮只取预算内的来源。
        authors = list(dict.fromkeys(_author_id(c) for c in runnable if c.kind is ChannelKind.AUTHOR))
        authors = authors[:body.max_queries - len(plan.queries)]
        if not plan.queries and not authors:
            raise JobFailure("SOURCE_UNAVAILABLE", "当前来源没有可执行查询，请配置搜索或有效对标账号")
        try:
            bridge = AgentBrowserBridge.discover(keep_open=True)
        except RuntimeError as exc:
            raise JobFailure("SOURCE_UNAVAILABLE", str(exc)) from exc
        provider = DouyinProvider(bridge)
        if not ctx.begin(DISCOVERY_STAGE, ctx.input_hash):
            return

        # run_round 会先写轮次，SQLite 写锁会挡住独立心跳。因此先在无写事务时
        # 取数，再让同一 provider 的缓存供 run_round 落库、评分与配额使用。
        specs = provider.plan_specs(queries=[q.text for q in plan.queries], author_ids=authors,
                                    include_health=False, limit=body.per_query_limit)
        lock = bridge.browser_lock(job_id=ctx.job_id) if isinstance(bridge, AgentBrowserBridge) else nullcontext()
        try:
            with _browser_lease(ctx), lock:
                provider.prefetch(specs)
        except SessionBusy as exc:
            raise JobFailure("SOURCE_BUSY", str(exc)) from exc

        _checkpoint(ctx)
        with SessionLocal() as db:
            outcome = run_round(db, provider, registry=registry, **seeds,
                                author_ids=authors, budget=budget, job_id=ctx.job_id)
            pages = [(q.text, provider.search(q.text, limit=body.per_query_limit)) for q in plan.queries]
            pages += [(a, provider.list_author(a)) for a in authors]
            healthy = {DiscoveryStatus.OK, DiscoveryStatus.OK_EMPTY, DiscoveryStatus.PARTIAL}
            failures = [(query, page) for query, page in pages if page.status not in healthy]
            store.record_capability_health(db, [CapabilityHealth(
                capability=page.capability, status=page.status, provider=provider.name,
                provider_version=provider.version, last_verified_at=utcnow(),
                verify_query=query, returned_fields=[field for field in EXPECTED_FIELDS
                    if field not in page.coverage.missing_fields],
                failure_reason=str(page.error) if page.error else None,
                is_fixture=provider.is_fixture(),
            ) for query, page in pages], round_id=outcome.round_id)
            if failures:
                store.get_round(db, outcome.round_id).status = store.ROUND_FAILED
                outcome.status = store.ROUND_FAILED
            db.commit()

        _checkpoint(ctx)
        ctx.store.record_summary(ctx.job_id, ctx.owner_token, {
            "result": outcome.as_dict(), "input": body.model_dump(),
            "note": "轮次和候选已落库；夹具结果不能作为自动发现可用的证据",
        })
        if failures:
            query, page = failures[0]
            code = {DiscoveryStatus.NETWORK_ERROR: "NETWORK_TIMEOUT",
                    DiscoveryStatus.UNSUPPORTED: "SOURCE_UNAVAILABLE"}.get(page.status, page.status.value)
            raise JobFailure(code, f"发现「{query}」返回 {page.status.value}；请在浏览器完成登录/验证或检查来源。轮次 {outcome.round_id}")
        ctx.commit(DISCOVERY_STAGE, ctx.input_hash, [])
    except _Cancelled:
        return


__all__ = ["DISCOVERY_STAGE", "DiscoveryRoundIn", "handle_discovery"]
