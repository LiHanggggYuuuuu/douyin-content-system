"""健康检查（契约 §11）。

``GET /health`` 区分三种情况，且**不泄露连接串**：

* ``up``        —— 必需依赖全部可用；
* ``degraded``  —— 必需依赖可用，但可选的浏览器类依赖缺失（功能降级仍可服务）；
* ``down``      —— 必需依赖缺失（数据库/数据目录/FFmpeg），应视为不可用。

``/api/health`` 保留为旧调用方的兼容入口，返回简化结构。
"""
from __future__ import annotations

from fastapi import APIRouter

from ..services import job_runtime, runtime_env

router = APIRouter(tags=["health"])


def _worker_check() -> dict:
    """作业执行循环是不是真的在跑。

    ⚠️ 这一项不是"锦上添花的分项"。在补上接线之前，本工程的作业中心是
    **一个看起来健全、实际不动的组件**：`/api/v1/jobs` 永远空，
    而真正干活的是另一套**进程内** `task_queue`（进程重启后遗留的"执行中"
    行不会自己继续）。所以"循环在不在跑"必须能被外部**观测**，
    而不是只写在报告里 —— 报告会过期，这个字段不会。

    刻意标 `required=False`：循环没跑时接口仍可读可查（只是异步作业不推进），
    那属于**降级**而不是**不可用**。但 `ok` 如实为 False，且带修复提示，
    不会出现"绿着但活干不了"。
    """
    snap = job_runtime.snapshot()
    running = bool(snap["running"])
    if running:
        detail = f"运行中 | handlers={snap['types']} | since={snap['started_at']}"
        fix = ""
    elif not snap["registered"]:
        detail = "未注册（lifespan 未跑：例如进程刚起、或被以非应用方式导入）"
        fix = "用 python run.py 启动后端；若在测试中，这是预期的（conftest 默认关闭循环）"
    else:
        detail = (f"已注册但**未运行**（handlers={snap['types']}，"
                  f"DCC_JOB_WORKER 开关={snap['enabled_by_config']}）"
                  "⇒ 作业只会停在 QUEUED，不会被执行")
        fix = "设 DCC_JOB_WORKER=1（或不设，默认即开）后重启后端"
    return {"name": "job_worker", "ok": running, "required": False,
            "detail": detail, "fix_hint": fix}


def _checks() -> list[dict]:
    return [
        {
            "name": d.name,
            "ok": d.ok,
            "required": d.required,
            "detail": d.detail,
            "fix_hint": d.fix_hint,
        }
        for d in runtime_env.probe_runtime()
    ] + [_worker_check()]


def _resources() -> dict | None:
    """资源闸门的当前状态（T35：「资源不足暂停/失败**有说明**」）。

    ⚠️ 刻意**不放进 ``checks``**：它不是"依赖探不探得到"，而是"此刻能不能开工"。
    放进 ``checks`` 会让"内存一时紧张"把整体判成 ``degraded``，而
    ``degraded`` 的语义是"可选依赖缺失"，两者混起来会让运维看错牌子。
    ⇒ 单独一个顶层块，**如实说**：谁在跑、谁在排、谁被暂停、为什么；
    没挂闸门就返回 ``None``（不编一份假的）。
    """
    return job_runtime.limiter_snapshot()


def build_health() -> dict:
    checks = _checks()
    required_failed = [c for c in checks if c["required"] and not c["ok"]]
    optional_failed = [c for c in checks if not c["required"] and not c["ok"]]

    if required_failed:
        status = "down"
    elif optional_failed:
        status = "degraded"
    else:
        status = "up"

    return {
        "ok": not required_failed,
        "service": "dcc-backend",
        "status": status,
        "liveness": {"alive": True},
        "readiness": {"ready": not required_failed},
        "checks": checks,
        "resources": _resources(),
        "degraded": [c["name"] for c in optional_failed],
        "failed": [c["name"] for c in required_failed],
    }


@router.get("/health")
def health() -> dict:
    return build_health()


@router.get("/api/health")
def legacy_health() -> dict:
    """旧入口：保持既有调用方可用，结构简化但状态语义一致。"""
    full = build_health()
    return {"ok": full["ok"], "service": full["service"], "status": full["status"]}


__all__ = ["router", "build_health"]
