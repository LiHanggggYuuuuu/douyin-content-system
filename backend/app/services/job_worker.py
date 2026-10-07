"""作业 worker 与启动恢复扫描（P1.3）。

worker 是唯一真正推进作业的地方。三条纪律：

1. **认领即租约** —— 没有租约不能执行；执行中必须持续心跳，否则会被收割。
2. **失败按契约分类** —— 可重试的退避重试，鉴权/受限/未知一律交人工，
   绝不把有副作用的动作自动重跑。
3. **崩溃可恢复但分两类** —— 幂等阶段回队列重跑；副作用阶段（外部请求可能
   已发出）进 WAITING_INPUT，等人工核对后再决定，不伪装成功。

handler 约定：``handler(ctx) -> None``，自己调用 ``ctx.commit(...)`` 登记产物，
失败时抛 ``JobFailure(code, message)``。
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

from .clock import Clock, SystemClock
from .disk_budget import DiskDecision, DiskPlan, plan_check
from .job_store import JobStatus, JobStore

logger = logging.getLogger(__name__)

# 外部副作用阶段：崩溃后不能自动重跑，必须人工核对
SIDE_EFFECT_STAGES = frozenset({
    "paid_render",
    "external_transcode",
    "render_upload",
    "publish",
    "upload_publish",
})

# 作业类型 → 资源类别（T35：单重任务、最多 2 个 IO）
DEFAULT_RESOURCE_KIND = {
    "compose": "heavy",
    "renders": "heavy",
    "breakdown": "heavy",
    "breakdown-all": "heavy",
    "probe": "io",
    "sync": "io",
    "metrics_import": "io",
}


class JobFailure(RuntimeError):
    """handler 主动抛出的、带错误码的失败。错误码见契约 §12。"""

    def __init__(self, code: str, message: str = "",
                 retry_after_seconds: int | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.retry_after_seconds = retry_after_seconds


@dataclass
class JobContext:
    """handler 与作业之间的受控接口。"""

    job_id: str
    job_type: str
    input_payload: Any
    input_hash: str
    store: JobStore
    owner_token: str

    # ----------------------------------------------------------- 阶段
    def commit(self, stage_name: str, input_hash: str,
               artifacts: Sequence[dict[str, Any]]) -> bool:
        """提交阶段产物。返回 False 表示已失去所有权（调用方应停止推进）。"""
        result = self.store.commit_stage(
            self.job_id, self.owner_token, stage_name, input_hash, artifacts,
        )
        if not result.accepted:
            logger.warning("阶段提交被拒 | job=%s stage=%s reason=%s",
                           self.job_id, stage_name, result.reason)
        return result.accepted

    def begin(self, stage_name: str, input_hash: str) -> bool:
        return self.store.begin_stage(self.job_id, self.owner_token, stage_name, input_hash)

    def fail_stage(self, stage_name: str, input_hash: str, error: str) -> None:
        self.store.fail_stage(self.job_id, stage_name, input_hash, error)

    # ----------------------------------------------------------- 状态
    def heartbeat(self) -> bool:
        return self.store.heartbeat(self.job_id, self.owner_token)

    def cancelled(self) -> bool:
        return self.store.is_cancel_requested(self.job_id)

    # ----------------------------------------------------------- 资源
    def require_disk(self, *, free_bytes: int, plan: DiskPlan,
                     volume_capacity_bytes: int) -> DiskDecision:
        """磁盘预检；不足或无法估算时抛 ``DISK_LOW``，不开始写入。"""
        decision = plan_check(free_bytes, plan, volume_capacity_bytes)
        if not decision.ok:
            if decision.requires_manual_confirmation:
                raise JobFailure(
                    "DISK_LOW",
                    "存在无法估算空间预算的步骤，需人工确认后再开始",
                )
            raise JobFailure(
                "DISK_LOW",
                f"空间不足：需要 {decision.required_bytes + decision.reserve_bytes} 字节，"
                f"缺口 {decision.shortfall_bytes} 字节",
            )
        return decision


Handler = Callable[[JobContext], None]


class JobWorker:
    """进程内 worker：认领 → 执行 → 提交/失败。"""

    def __init__(
        self,
        store: JobStore,
        handlers: Mapping[str, Handler],
        *,
        limiter: Any = None,
        clock: Clock | None = None,
        side_effect_stages: Iterable[str] = SIDE_EFFECT_STAGES,
        resource_kind: Mapping[str, str] | None = None,
    ) -> None:
        self._store = store
        self._handlers = dict(handlers)
        self._limiter = limiter
        self.clock = clock or store.clock
        self._side_effect_stages = frozenset(side_effect_stages)
        self._resource_kind = dict(resource_kind or DEFAULT_RESOURCE_KIND)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ----------------------------------------------------------- 可观测量
    @property
    def limiter(self) -> Any:
        """资源闸门（可能为 ``None``：没有配置闸门的 worker）。

        暴露成公开属性是为了让**接线**可被外部检查 ——
        "实现了 ResourceLimiter" ≠ "worker 用上了它"。
        """
        return self._limiter

    # ----------------------------------------------------------- 单步
    def execute(self, job_id: str, owner_token: str) -> str:
        """执行一个已认领的作业，返回终态。"""
        handler = self._handlers.get(self._store.get(job_id).type)
        if handler is None:
            self._store.record_failure(
                job_id, owner_token, "SCHEMA_MISMATCH",
                f"未注册的作业类型: {self._store.get(job_id).type}",
            )
            return JobStatus.WAITING_INPUT

        job = self._store.get(job_id)
        ctx = JobContext(
            job_id=job_id, job_type=job.type, input_payload=job.input_payload,
            input_hash=job.input_hash, store=self._store, owner_token=owner_token,
        )

        try:
            handler(ctx)
        except JobFailure as exc:
            decision = self._store.record_failure(
                job_id, owner_token, exc.code, exc.message,
                retry_after_seconds=exc.retry_after_seconds,
            )
            return decision.next_status
        except Exception as exc:  # noqa: BLE001 - 兜底：未登记异常一律交人工
            logger.exception("作业执行抛出未登记异常 | job=%s", job_id)
            decision = self._store.record_failure(
                job_id, owner_token, "UNEXPECTED_ERROR", f"{type(exc).__name__}: {exc}",
            )
            return decision.next_status

        # 正常返回：先裁定取消，再判成功
        if ctx.cancelled():
            self._store.finalise_cancel(job_id, owner_token)
            return JobStatus.CANCELLED

        if self._store.mark_succeeded(job_id, owner_token):
            return JobStatus.SUCCEEDED

        current = self._store.get(job_id)
        return current.status if current else JobStatus.FAILED

    # ----------------------------------------------------------- 批量
    def run_pending(self, job_type: str, *, max_jobs: int = 5) -> list[str]:
        """推进该类型的待办作业；先做一次到期提升、过期收割与中断复原。"""
        self._store.promote_due_retries()
        self._store.reap_expired()
        # ⚠️ 收割之后**必须紧跟复原**。只 reap 不 recover 会造出永久搁浅的 `INTERRUPTED`
        # （2026-10-03 生产实测，详见 `resolve_interrupted` 的 docstring）。
        self.resolve_interrupted(job_type)

        done: list[str] = []
        for _ in range(max_jobs):
            job_id = self._store.next_queued(job_type)
            if job_id is None:
                break

            kind = self._resource_kind.get(job_type, "heavy")
            if self._limiter is not None and self._limiter.submit(kind, job_id) != "RUNNING":
                # 资源已被占用：保持排队，换个类型或等下一轮
                self._limiter.remove(kind, job_id)
                break

            token = f"worker-{job_id[:8]}"
            if not self._store.claim(job_id, token):
                if self._limiter is not None:
                    self._limiter.release(kind, job_id)
                continue
            try:
                self.execute(job_id, token)
            finally:
                if self._limiter is not None:
                    promoted = self._limiter.release(kind, job_id)
                    if promoted:
                        logger.debug("资源释放后提升排队作业 | job=%s", promoted)
            done.append(job_id)
        return done

    # ----------------------------------------------------------- 中断复原
    def resolve_interrupted(self, job_type: str | None = None) -> dict[str, list[str]]:
        """把库里所有 ``INTERRUPTED`` 作业"复原"掉：可幂等重跑 ⇒ 回队列；否则交人工。

        ⚠️ **为什么以"扫库里全部 `INTERRUPTED`"为准，而不是"只处理本次 reap 返回的 id"**

        产生 `INTERRUPTED` 的路径有**三条**，只跟其中一条，另外两条就会永久搁浅：

        | 路径 | 谁造成的 | 修复前的行为 |
        |---|---|---|
        | ① 启动恢复时的过期租约收割 | `recover_on_startup` → `reap_expired` | ✅ 有跟复原 |
        | ② **运行期**的过期租约收割 | `run_pending` → `reap_expired` | ❌ 只 reap、不 recover |
        | ③ handler 自己发现丢了租约而后停手 | `execute` → `mark_succeeded` 被拒 | ❌ 没人管 |

        2026-10-03 生产实测命中的是 ②：作业在上一个 worker 被杀前被取走（`RUNNING`），
        新 worker 启动时**租约还没到期**（`reaped=[]`），等它到期时收割发生在**运行期**
        ⇒ 状态停在 `INTERRUPTED`；而 `next_queued()` 只取 `QUEUED`、UI 的
        `available_actions` 又是空 ⇒ **队列里再也捞不回来**，重启也救不回
        （它已经不是 `RUNNING`，`reap_expired` 不会再返回它）。

        按"扫全部"来做还顺手解决两件事：**历史遗留的搁浅作业能被救回**（③ 也覆盖了），
        且天然**幂等** —— `recover_interrupted()` 自带 `status == INTERRUPTED` 条件，
        重复调用只会让 rowcount 变 0，不会把已在 `QUEUED` 的作业再动一次。
        """
        requeued: list[str] = []
        waiting: list[str] = []
        for job_id in self._store.list_interrupted(job_type):
            job = self._store.get(job_id)
            stage = (job.active_stage if job else None) or ""
            resumable = stage not in self._side_effect_stages
            status = self._store.recover_interrupted(
                job_id,
                resumable=resumable,
                error_code=None if resumable else "EXTERNAL_RESULT_UNKNOWN",
                error_message=("中断于副作用阶段，外部请求可能已发出，需人工核对"
                               if not resumable else None),
            )
            if status == JobStatus.QUEUED:
                requeued.append(job_id)
            elif status == JobStatus.WAITING_INPUT:
                waiting.append(job_id)
        if requeued or waiting:
            logger.info("中断作业复原 | type=%s requeued=%s waiting=%s",
                        job_type or "*", requeued, waiting)
        return {"requeued": requeued, "waiting_input": waiting}

    # ----------------------------------------------------------- 启动恢复
    def recover_on_startup(self) -> dict[str, list[str]]:
        """启动时的一次性恢复扫描。

        顺序重要：先把到期的重试放回队列，再收割过期租约 —— 否则一个刚过期的
        作业可能同时被两条路径处理。
        """
        promoted = self._store.promote_due_retries()
        reaped = self._store.reap_expired()

        # 复原走**同一个入口**（`job_type=None` ⇒ 覆盖全部类型）：
        # ① 本次 reap 出来的会被立刻复原；② 启动前就已 `INTERRUPTED` 的历史遗留作业也被一起救回
        # （旧写法只遍历 `reaped`，对"已经躺在 `INTERRUPTED` 里"的作业无能为力）。
        resolved = self.resolve_interrupted(None)
        requeued = resolved["requeued"]
        waiting = resolved["waiting_input"]

        if reaped or promoted or requeued or waiting:
            logger.info("启动恢复 | promoted=%s reaped=%s requeued=%s waiting=%s",
                        promoted, reaped, requeued, waiting)
        return {"promoted": promoted, "reaped": reaped,
                "requeued": requeued, "waiting_input": waiting}

    # ----------------------------------------------------------- 长时间运行
    @property
    def is_running(self) -> bool:
        """执行循环是否真的在跑。

        健康检查读它。**必须看线程的 `is_alive()`，不能只看 `_thread is not None`**：
        线程建了又退出（异常、被测代码 stop 过）时后者仍为真，
        那正是"报告里说循环在跑、实际不动"的成因（同"断言别把故障写进规格"）。
        """
        return self._thread is not None and self._thread.is_alive()

    def start(self, job_types: Sequence[str] | None = None) -> None:
        """在后台线程里循环推进（进程内 worker；重启后由扫描恢复）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        # 旧线程已退出（或从未起过）：允许重起。只看 `_thread is not None` 会
        # 在"上一次 stop 时长作业还没跑完、线程随后才自然结束"之后**永远起不来**。
        self._thread = None
        types = list(job_types or self._handlers.keys())
        self._stop.clear()

        def loop() -> None:
            self.recover_on_startup()
            while not self._stop.is_set():
                for job_type in types:
                    if self._stop.is_set():
                        break
                    try:
                        self.run_pending(job_type)
                    except Exception:  # noqa: BLE001 - 循环不得因单次异常退出
                        logger.exception("worker 循环异常 | type=%s", job_type)
                self._stop.wait(self._store.scan_seconds)

        self._thread = threading.Thread(target=loop, name="job-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """请求循环退出并等它结束。

        ⚠️ **join 超时时不得清空 `_thread`**。join 超时的含义是"线程还活着"
        （正在跑一个长作业，拆解一次约 45s 而这里只等 5s），此时清空句柄会
        造成两个**静默**后果：

        1. `is_running` 会说"循环没在跑"，而线程明明还在跑 —— 这正是批次 5
           要修的那类"报告与事实相反"；
        2. 紧接着的一次 `start()` 会看到 `_thread is None` 而起出**第二条**
           循环线程 ⇒ 两个 worker 抢同一批作业（同一个作业被两条循环同时认领
           的概率不为零，且症状是"阶段重复执行"，极难定位）。

        所以超时就保留句柄、记一条 warning：循环会在当前作业跑完后自然退出
        （`_stop` 已置位），之后 `start()` 才能重起。
        """
        self._stop.set()
        if self._thread is None:
            return
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            logger.warning("worker 循环在 %.1fs 内未退出（正在执行长作业？）："
                           "保留线程句柄并等它自然结束", timeout)
            return
        self._thread = None


__all__ = [
    "DEFAULT_RESOURCE_KIND",
    "SIDE_EFFECT_STAGES",
    "Handler",
    "JobContext",
    "JobFailure",
    "JobWorker",
]
