"""后台任务队列（P3-4 轻量方案）：ThreadPoolExecutor + Task 表 + 前端轮询。

长任务（批量拆解/成片合成）从 HTTP 请求线程抽离到后台线程执行，
前端提交后轮询 GET /api/tasks/{id} 拿进度与结果。

fn 签名约定：fn(progress_cb, *args, **kwargs)，progress_cb(progress:int, message:str)。
"""
import logging
from concurrent.futures import ThreadPoolExecutor

from ..database import SessionLocal
from ..models import Task

logger = logging.getLogger(__name__)

# 有限并发（自用单机：2 线程避免 FFmpeg/GPU/API 资源竞争）
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="task")

STATUS_QUEUED = "排队"
STATUS_RUNNING = "执行中"
STATUS_DONE = "成功"
STATUS_FAILED = "失败"


def recover_interrupted() -> int:
    """启动时明确终结上个进程遗留任务；保留 retry 快照供人工重试。"""
    with SessionLocal() as db:
        count = (db.query(Task).filter(Task.status.in_([STATUS_QUEUED, STATUS_RUNNING]))
                 .update({Task.status: STATUS_FAILED,
                          Task.message: "执行中断，可手动重试",
                          Task.error: "服务重启导致旧任务中断；未自动重跑，请确认后手动重试"},
                         synchronize_session=False))
        db.commit()
    if count:
        logger.warning("旧任务中断恢复 | 已标记失败=%s", count)
    return count


def submit(task_type: str, fn, *args, retry_args: dict | None = None, **kwargs) -> int:
    """提交任务到后台线程，立即返回 task_id。

    Args:
        task_type: 任务类型标识（breakdown-all / compose / ...）
        fn: 任务函数，签名 fn(progress_cb, *args, **kwargs)
        retry_args: 可 JSON 序列化的任务参数快照，写入 Task.result["retry"]，
                    供失败后 POST /api/tasks/{id}/retry 重建任务（G-4 失败可重试）。
    """
    db = SessionLocal()
    try:
        task = Task(task_type=task_type, status=STATUS_QUEUED,
                    progress=0, message="排队中",
                    result={"retry": retry_args} if retry_args else None)
        db.add(task)
        db.commit()
        db.refresh(task)
        task_id = task.id
    finally:
        db.close()
    _executor.submit(_run, task_id, fn, args, kwargs)
    logger.info("任务提交 | id=%s type=%s", task_id, task_type)
    return task_id


def _run(task_id: int, fn, args, kwargs) -> None:
    """后台线程执行：状态流转 排队→执行中→成功/失败。独立 DB session。"""
    db = SessionLocal()
    try:
        task = db.get(Task, task_id)
        task.status = STATUS_RUNNING
        task.message = "执行中"
        db.commit()

        def progress_cb(progress: int, message: str = ""):
            _update_progress(task_id, progress, message)

        result = fn(progress_cb, *args, **kwargs)

        task = db.get(Task, task_id)
        task.status = STATUS_DONE
        task.progress = 100
        task.message = "完成"
        if isinstance(result, dict):
            task.result = result
        else:
            task.result = {"data": str(result)}
        db.commit()
        logger.info("任务完成 | id=%s", task_id)
    except Exception as e:
        logger.exception("任务失败 | id=%s", task_id)
        try:
            task = db.get(Task, task_id)
            task.status = STATUS_FAILED
            task.error = str(e)[:500]
            task.message = "失败"
            db.commit()
        except Exception:
            pass
    finally:
        db.close()


def _update_progress(task_id: int, progress: int, message: str) -> None:
    """进度回调（后台线程内，用独立短 session 写入）。

    S3：写失败必须吞掉——进度更新失败不应中断任务本身（compose 转码等长任务
    内部调用 progress_cb，若这里抛异常会把整个任务搞失败）。
    """
    try:
        db = SessionLocal()
        try:
            task = db.get(Task, task_id)
            task.progress = min(100, max(0, int(progress)))
            if message:
                task.message = message[:250]
            db.commit()
        finally:
            db.close()
    except Exception:
        logger.warning("进度回调写库失败（忽略）| task_id=%s", task_id, exc_info=True)


def get_task(task_id: int) -> dict | None:
    db = SessionLocal()
    try:
        t = db.get(Task, task_id)
        if t is None:
            return None
        return {
            "id": t.id, "task_type": t.task_type, "status": t.status,
            "progress": t.progress, "message": t.message,
            "result": t.result, "error": t.error,
            "created_at": str(t.created_at)[:19] if t.created_at else None,
            "updated_at": str(t.updated_at)[:19] if t.updated_at else None,
        }
    finally:
        db.close()


def list_tasks(task_type: str = "", limit: int = 20) -> list[dict]:
    db = SessionLocal()
    try:
        q = db.query(Task)
        if task_type:
            q = q.filter(Task.task_type == task_type)
        q = q.order_by(Task.created_at.desc()).limit(limit)
        return [{
            "id": t.id, "task_type": t.task_type, "status": t.status,
            "progress": t.progress, "message": t.message,
            "created_at": str(t.created_at)[:19] if t.created_at else None,
        } for t in q.all()]
    finally:
        db.close()
