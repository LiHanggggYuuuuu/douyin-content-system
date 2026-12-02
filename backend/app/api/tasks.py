"""任务队列 API（P3-4）：查询后台任务状态，前端轮询 + 失败重试（G-4）。"""
from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Task
from ..services import task_queue
from fastapi import Depends

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@router.get("")
def list_tasks(task_type: str = "", limit: int = 20):
    return {"ok": True, "data": {"items": task_queue.list_tasks(task_type, limit)}}


@router.get("/{task_id}")
def get_task(task_id: int):
    t = task_queue.get_task(task_id)
    if t is None:
        raise HTTPException(404, "任务不存在")
    return {"ok": True, "data": t}


@router.post("/{task_id}/retry")
def retry_task(task_id: int, db: Session = Depends(get_db)):
    """失败任务一键重试（G-4，PRD 7 可靠性）。

    仅支持带 retry 参数快照的任务类型（compose / breakdown-all / breakdown）。
    成功提交返回新 task_id；不支持的 task_type 返回 422。
    """
    t = db.get(Task, task_id)
    if t is None:
        raise HTTPException(404, "任务不存在")
    if t.status != "失败":
        raise HTTPException(400, f"仅「失败」任务可重试（当前: {t.status}）")

    # 延迟导入避免循环依赖（editing/viral 内部引用 task_queue）
    if t.task_type == "compose":
        from ..api.editing import _do_compose, validate_compose_input
        args = (t.result or {}).get("retry") or {}
        template_id = args.get("template_id")
        if not template_id:  # S2/nit7：参数快照缺失时拒绝，避免 db.get(Template, None)
            raise HTTPException(422, "该任务的参数快照缺失，无法重试，请重新发起")
        validate_compose_input(db, int(template_id))
        new_id = task_queue.submit(
            "compose", _do_compose,
            int(template_id), args.get("add_subtitle", True), args.get("beat_sync", True),
            retry_args=args,
        )
        return {"ok": True, "data": {"retried_from": task_id, "task_id": new_id}}
    if t.task_type == "breakdown-all":
        from ..api.viral import _do_breakdown_all, reset_failed_breakdowns
        # S2：重试覆盖上次失败项——先把「拆解失败」重置为「待拆解」再跑
        n_reset = reset_failed_breakdowns(db)
        new_id = task_queue.submit("breakdown-all", _do_breakdown_all)
        return {"ok": True, "data": {"retried_from": task_id, "task_id": new_id,
                                     "reset_failed": n_reset}}
    if t.task_type == "breakdown":
        # P4 批次 5：拆解已迁到**持久作业中心**（`/api/v1/jobs`）。
        #
        # 这里刻意**不**保留一条"顺手也提交给作业中心"的兼容路径：
        # 两套写入口 = 两套语义（幂等键、重试、取消、阶段产物都不同），
        # 而症状会是"同一个动作有时走这条有时走那条"，排查时最费时的那类。
        # 明确拒绝 + 指路，比"猜你想干什么"诚实。
        raise HTTPException(
            422,
            "拆解已迁到持久作业中心：请到「作业中心」用 /api/v1/jobs/{id}/retry 重试，"
            "或重新提交 POST /api/v1/references/{id}/breakdown。"
            "旧的 /api/tasks 拆解任务不再被执行（无租约/无心跳/无重启恢复）",
        )
    raise HTTPException(422, f"任务类型 {t.task_type} 不支持自动重试，请重新发起")
