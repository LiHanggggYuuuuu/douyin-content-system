"""作业 handler 注册表 —— 补上 P1.3 一直缺的「接线」。

先说清楚这里补的是什么，否则后来人会以为这只是个字典。

P1.3 把作业中心的**底座**做完了，而且做得不差：`JobStore` 有租约/心跳/退避重试/
崩溃收割/启动恢复，`JobWorker` 有认领/执行/循环/恢复，`test_job_worker.py` 22 条
用例钉着它们。但**三处接线**一直缺着：

1. `main.py` 里 `JobWorker(store, handlers={})` —— **一个 handler 都没注册**；
2. `JobWorker.start()` **从未被调用** —— 执行循环根本不存在；
3. **没有任何地方调用过 `JobStore.create()`** —— 作业中心没有生产者。

三者叠加的后果不是"少个功能"，而是一个**看起来健全、实际不动的作业中心**：
`/api/v1/jobs` 永远空、作业中心页面永远"暂无任务"，
而真正干活的是另一套 `task_queue`（**进程内** `ThreadPoolExecutor` + `tasks` 表）。
那套东西没有租约、没有心跳、没有阶段产物，于是：

> **后端进程重启后，遗留在"执行中"的任务行不会自己继续。**

本模块补第 1 项；第 2 项在 `main.py` 的 lifespan，第 3 项在 `api/multimodal.py`
的 `start_breakdown`。**三者必须一起动** —— 只补任何一项都是"看起来有循环"：
只注册 handler 不起循环 = 没人执行；只起循环不注册 handler = 每个作业都被判
`SCHEMA_MISMATCH` 进 `WAITING_INPUT`；起了循环也有 handler 但没有生产者 = 空转。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from .job_worker import Handler, JobContext, JobFailure
from .multimodal import pipeline, source
from .discovery.jobs import DISCOVERY_STAGE, handle_discovery

logger = logging.getLogger(__name__)

#: 拆解作业的阶段名。**不在 `SIDE_EFFECT_STAGES` 里** —— 拆解只读媒体、
#: 只写本库，是幂等的，崩溃后可以放心重跑（这正是它能自动恢复的前提）。
BREAKDOWN_STAGE = "breakdown"

#: 分析作业的阶段名（P8.1 / T31）。与拆解同理：只读快照、只写本库的 ``analysis_runs``，
#: 幂等可重跑 —— 契约 §3「重跑生成独立运行」说的就是"重跑是允许的、且会留下新的一行"。
ANALYSIS_STAGE = "analysis"


class WorkerLost(Exception):
    """租约已被别人接管，handler 必须立刻停止推进。

    从进度回调里抛出，一路穿到 `JobWorker.execute` 的兜底 `except`。
    **不会污染状态**：`JobStore.record_failure` 先校验所有权，
    失去所有权时它直接返回且不改任何东西（见 `_owns`）。
    所以这里不需要（也不该）自定义一个错误码 —— 状态是监督者定的，不是失败者定的。
    """


def handle_breakdown(ctx: JobContext) -> None:
    """参考视频拆解（T16/P4.1）。

    两条刻意的设计：

    1. **媒体路径与 sha256 一律从库里现取，不信 payload。**
       payload 里只放"要做什么"（`reference_id` + 输入版本 + 人工修正 + 要不要观测），
       不放"东西在哪"。理由与 `api/tasks.py` 的重试分支同一条：
       快照里存的是路径字符串，而文件可能已经被移走或替换 ——
       拿旧路径去跑只会得到一句"文件不存在"，把真正的原因（媒体没就位）盖掉。
       **顺带的好处**：payload 不含路径，所以"重新 acquire 之后再提交"的指纹不变，
       幂等键仍然有意义。

    2. **进度回调只做心跳，不写百分比。**
       作业中心对外声明进度为 `unknown`（`api/jobs.py` 的 `progress.kind`），
       此处若偷偷写 10/85，就等于在界面上编了一个没有依据的进度。
    """
    payload = ctx.input_payload or {}
    reference_id = payload.get("reference_id")
    if not reference_id:
        # 作业不知道要拆谁 —— 这是**调用方**的问题，不是可重试的运行时故障。
        raise JobFailure("SCHEMA_MISMATCH", "作业参数缺少 reference_id，无法确定要拆哪条参考视频")

    input_version = int(payload.get("input_version") or 1)
    with_vision = bool(payload.get("with_vision", True))
    raw_overrides = payload.get("spoken_overrides") or {}
    spoken_overrides = {int(k): str(v) for k, v in raw_overrides.items()}

    # ---- 就位检查（这里失败 = 交人工，不是重试）
    from .. import models
    from ..database import SessionLocal

    with SessionLocal() as db:
        ref = db.get(models.ReferenceVideo, reference_id)
        if ref is None:
            raise JobFailure("SCHEMA_MISMATCH", f"参考视频不存在：{reference_id}")
        path = Path(ref.media_path) if ref.media_path else None
        media_path = str(path) if path is not None else None
        media_sha256 = ref.media_sha256
    if path is None or not path.is_file():
        # `MEDIA_MISSING` 在 job_errors 里**不可自动重试**（ui_action：重新定位文件）。
        # 这条错误只有在"文件曾经在、后来被移走"时才出现，重试一百次也不会变好。
        raise JobFailure(
            "MEDIA_MISSING",
            "媒体已不在原处：先重新 acquire（把文件放回受管导入目录）再提交拆解")
    if not media_sha256:
        media_sha256 = source.sha256_of(path)

    def _progress(percent: int, message: str) -> None:
        # 拆解一次约 45s，而租约 120s —— 心跳只是留出余量，
        # 真正要靠它的是"租约被监督者收走后立刻停手"这件事。
        if not ctx.heartbeat():
            raise WorkerLost(f"租约已被接管（{percent}% 处 {message}）")
        logger.debug("拆解进度 | job=%s %s%% %s", ctx.job_id, percent, message)

    # 登记阶段开始：崩溃后 `recover_on_startup` 靠 `active_stage` 判断
    # "中断在哪个阶段、能不能自动重跑"（`breakdown` 可，副作用阶段不可）。
    ctx.begin(BREAKDOWN_STAGE, ctx.input_hash)

    result: dict[str, Any] = pipeline.run_breakdown(
        reference_id=reference_id,
        media_path=str(path),
        media_sha256=media_sha256,
        input_version=input_version,
        spoken_overrides=spoken_overrides,
        with_vision=with_vision,
        on_progress=_progress,
    )

    # 阶段产物就是数据库行（breakdown_versions / evidence_items），**没有文件**。
    # 这里刻意不为了"有个产物"而凭空写一个文件出去：`artifacts=[]` 表达的是
    # "这个阶段完成了，但它不产出文件"，比塞一个没人读的占位文件诚实。
    if not ctx.commit(BREAKDOWN_STAGE, ctx.input_hash, []):
        # 失去所有权：**不要**再往下写任何东西（自述也不许写）。
        logger.warning("拆解完成但阶段提交被拒（已失去所有权）| job=%s", ctx.job_id)
        return

    ctx.store.record_summary(ctx.job_id, ctx.owner_token, {
        "result": result,
        "input": {"reference_id": reference_id, "input_version": input_version,
                  "with_vision": with_vision,
                  "spoken_override_count": len(spoken_overrides)},
        "note": "产物是数据库行（breakdown_versions/evidence_items），不是文件；"
                "用 breakdown_id 去 GET /api/v1/breakdowns/{id} 看时间轴",
    })


def handle_analysis(ctx: JobContext) -> None:
    """分析运行（P8.1 / T31，PRD §12 L-01/L-02）。

    与拆解**同一条纪律**：payload 里只放"要做什么"（哪些发布、哪个窗口、可比性规则），
    **不放任何算好的数字**。数字一律由 ``analysis_run.run_analysis`` 从快照现读现算 ——
    否则"冻结输入"就成了一句空话（payload 里的数字可以来自任何地方）。

    ⚠️ 模型解释**失败不算作业失败**：数值是程序算的，解释缺席只让
    ``model_status`` 落 ``NOT_EVALUATED``，运行与判定照常产出（铁律 18 的精神：
    ``NOT_EVALUATED`` 是结论，不是错误）。
    """
    payload = ctx.input_payload or {}
    publication_ids = list(payload.get("publication_ids") or [])
    window = payload.get("window")
    if not publication_ids or not window:
        raise JobFailure("SCHEMA_MISMATCH",
                         "作业参数缺少 publication_ids 或 window，无法确定分析对象")

    cohort_rule = payload.get("cohort_rule") or {}
    created_by = payload.get("created_by")
    with_explanation = bool(payload.get("with_explanation", True))

    if not ctx.heartbeat():
        raise WorkerLost("租约已被接管（分析开始前）")

    ctx.begin(ANALYSIS_STAGE, ctx.input_hash)

    from ..database import SessionLocal
    from . import analysis_run as AR

    with SessionLocal() as db:
        try:
            run = AR.run_analysis(
                db, publication_ids=publication_ids, window=window,
                cohort_rule=cohort_rule, created_by=created_by,
                with_explanation=with_explanation)
        except AR.AnalysisError as exc:
            # 入参问题 ⇒ 交人工，不重试（重试一百次也不会变好）。
            raise JobFailure("SCHEMA_MISMATCH", f"{exc.code}: {exc.message}") from exc
        summary = {
            "run_id": run.id,
            "verdict": run.verdict,
            "model_status": run.model_status,
            "dataset_hash": run.dataset_hash,
            "primary_n": (run.stats or {}).get("primary_n"),
            "group_count": len((run.stats or {}).get("groups") or []),
            "exclusion_count": len(run.exclusions or []),
        }

    if not ctx.commit(ANALYSIS_STAGE, ctx.input_hash, []):
        logger.warning("分析完成但阶段提交被拒（已失去所有权）| job=%s", ctx.job_id)
        return

    ctx.store.record_summary(ctx.job_id, ctx.owner_token, {
        "result": summary,
        "input": {"publication_ids": publication_ids, "window": window,
                  "cohort_rule": cohort_rule,
                  "with_explanation": with_explanation},
        "note": "产物是数据库行（analysis_runs），不是文件；"
                "用 run_id 去 GET /api/v1/analyses/{id} 看分组统计与剔除原因",
    })


def build_handlers() -> dict[str, Handler]:
    """作业类型 → handler。**新增作业类型必须在这里登记**，否则会被判
    `SCHEMA_MISMATCH` 进 `WAITING_INPUT`（这是刻意的：宁可要一次人工确认，
    也不要一个"没人会执行"的类型在队列里排队到天荒地老）。"""
    return {BREAKDOWN_STAGE: handle_breakdown, ANALYSIS_STAGE: handle_analysis,
            DISCOVERY_STAGE: handle_discovery}


def registered_types() -> list[str]:
    return sorted(build_handlers())


__all__ = [
    "ANALYSIS_STAGE",
    "BREAKDOWN_STAGE",
    "DISCOVERY_STAGE",
    "WorkerLost",
    "build_handlers",
    "handle_analysis",
    "handle_breakdown",
    "handle_discovery",
    "registered_types",
]
