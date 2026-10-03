"""T04 重启恢复、T06 取消与磁盘、T05 失败重试在 worker 层的行为。

worker 是唯一真正推进作业的地方。测试用假 handler，不触碰 FFmpeg/模型。
"""
import threading
import time
from datetime import datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.migrations import ensure_schema
from app.services.clock import ManualClock
from app.services.disk_budget import DiskPlan
from app.services.job_store import (
    LEASE_SECONDS,
    JobStatus,
    JobStore,
)
from app.services.job_worker import (
    JobContext,
    JobFailure,
    JobWorker,
    SIDE_EFFECT_STAGES,
)

START = datetime(2026, 9, 16, 12, 0, 0)
ART = [{"path_relative_to_data_root": "tmp/out.json", "sha256": "a" * 64, "size": 12}]


@pytest.fixture
def env(tmp_path, backup_dir):
    url = f"sqlite:///{(tmp_path / 'worker.db').as_posix()}"
    ensure_schema(database_url=url, backup_dir=backup_dir)
    engine = sa.create_engine(url, connect_args={"check_same_thread": False})
    session_factory = sessionmaker(bind=engine)
    clock = ManualClock(START)
    store = JobStore(session_factory, clock=clock)
    return store, clock


def _worker(store, handlers, **kwargs) -> JobWorker:
    return JobWorker(store, handlers, **kwargs)


# --------------------------------------------------------------- 基本执行
def test_worker_executes_job_and_marks_succeeded(env):
    store, _ = env
    calls: list[str] = []

    def handler(ctx: JobContext) -> None:
        calls.append(ctx.job_id)
        ctx.commit("probe", ctx.input_hash, ART)

    job_id = store.create("breakdown", {"ref": 1})
    worker = _worker(store, {"breakdown": handler})

    assert worker.run_pending("breakdown") == [job_id]

    assert store.get(job_id).status == JobStatus.SUCCEEDED
    assert calls == [job_id]
    assert [a.sha256 for a in store.stage_artifacts(job_id, "probe", store.get(job_id).input_hash)] \
        == ["a" * 64]


def test_worker_releases_owner_on_success(env):
    store, _ = env
    job_id = store.create("breakdown", {})
    worker = _worker(store, {"breakdown": lambda ctx: None})

    worker.run_pending("breakdown")

    job = store.get(job_id)
    assert job.owner_token is None
    assert job.lease_expires_at is None


def test_worker_with_no_pending_job_is_a_noop(env):
    store, _ = env
    worker = _worker(store, {"breakdown": lambda ctx: None})
    assert worker.run_pending("breakdown") == []


def test_worker_ignores_jobs_of_other_types(env):
    store, _ = env
    job_id = store.create("compose", {})
    worker = _worker(store, {"breakdown": lambda ctx: None})

    assert worker.run_pending("breakdown") == []
    assert store.get(job_id).status == JobStatus.QUEUED


def test_worker_picks_up_job_created_before_restart(env):
    """T04：重启不丢任务 —— 队列内容在库里，新 worker 必须能捡起。"""
    store, _ = env
    job_id = store.create("breakdown", {"ref": 9})

    fresh_worker = _worker(store, {"breakdown": lambda ctx: ctx.commit("probe", ctx.input_hash, ART)})
    assert fresh_worker.run_pending("breakdown") == [job_id]
    assert store.get(job_id).status == JobStatus.SUCCEEDED


def test_worker_does_not_take_job_already_owned(env):
    store, _ = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "other-worker")

    worker = _worker(store, {"breakdown": lambda ctx: None})

    assert worker.run_pending("breakdown") == []
    assert store.get(job_id).owner_token == "other-worker"


# --------------------------------------------------------------- 心跳
def test_worker_heartbeats_between_stages(env):
    store, clock = env
    seen: list[datetime] = []

    def handler(ctx: JobContext) -> None:
        seen.append(store.get(ctx.job_id).heartbeat_at)
        # 模拟一个跨越多个心跳周期的阶段
        clock.advance(LEASE_SECONDS - 10)
        assert ctx.heartbeat() is True
        seen.append(store.get(ctx.job_id).heartbeat_at)
        ctx.commit("probe", ctx.input_hash, ART)

    job_id = store.create("breakdown", {})
    _worker(store, {"breakdown": handler}).run_pending("breakdown")

    assert seen[0] != seen[1], "心跳必须刷新 heartbeat_at，否则长阶段会被误判为崩溃"
    assert store.get(job_id).status == JobStatus.SUCCEEDED


def test_worker_stops_when_heartbeat_fails(env):
    """租约被别的 worker 抢走后，本 worker 必须立刻停止推进。"""
    store, clock = env
    job_id = store.create("breakdown", {})

    def handler(ctx: JobContext) -> None:
        clock.advance(LEASE_SECONDS + 1)
        store.reap_expired()          # 模拟监督者收割
        assert ctx.heartbeat() is False
        ctx.commit("probe", ctx.input_hash, ART)   # 必须被拒

    _worker(store, {"breakdown": handler}).run_pending("breakdown")

    assert store.stage_artifacts(job_id, "probe", store.get(job_id).input_hash) == []


# --------------------------------------------------------------- 取消
def test_worker_finalises_cancelled_job(env):
    store, _ = env
    job_id = store.create("compose", {})

    def handler(ctx: JobContext) -> None:
        store.request_cancel(ctx.job_id)
        assert ctx.cancelled() is True

    _worker(store, {"compose": handler}).run_pending("compose")

    assert store.get(job_id).status == JobStatus.CANCELLED


def test_cancelled_before_claim_is_not_executed(env):
    store, _ = env
    ran: list[str] = []
    job_id = store.create("compose", {})
    store.request_cancel(job_id)

    _worker(store, {"compose": lambda ctx: ran.append(ctx.job_id)}).run_pending("compose")

    assert ran == []
    assert store.get(job_id).status == JobStatus.CANCELLED


# --------------------------------------------------------------- 失败与重试
def test_worker_schedules_retry_on_transient_failure(env):
    store, clock = env
    job_id = store.create("breakdown", {})

    def handler(ctx: JobContext) -> None:
        raise JobFailure("NETWORK_TIMEOUT", "连接被重置")

    _worker(store, {"breakdown": handler}).run_pending("breakdown")

    job = store.get(job_id)
    assert job.status == JobStatus.RETRY_WAIT
    assert job.error_code == "NETWORK_TIMEOUT"
    assert job.attempt == 1

    clock.advance(120)
    _worker(store, {"breakdown": handler}).run_pending("breakdown")
    assert store.get(job_id).attempt == 2


def test_worker_waits_for_human_on_auth_failure(env):
    store, _ = env
    job_id = store.create("breakdown", {})
    worker = _worker(store, {
        "breakdown": lambda ctx: (_ for _ in ()).throw(JobFailure("AUTH_REQUIRED", "未登录")),
    })

    worker.run_pending("breakdown")

    job = store.get(job_id)
    assert job.status == JobStatus.WAITING_INPUT
    assert job.owner_token is None
    assert job.error_code == "AUTH_REQUIRED"


def test_unexpected_exception_goes_to_waiting_input_not_retry(env):
    """未登记异常不得被当成可重试 —— 否则有副作用的任务会被反复触发。"""
    store, _ = env
    job_id = store.create("compose", {})

    def handler(ctx: JobContext) -> None:
        raise ValueError("boom")

    _worker(store, {"compose": handler}).run_pending("compose")

    job = store.get(job_id)
    assert job.status == JobStatus.WAITING_INPUT
    assert "boom" in (job.error_message or "")


def test_worker_does_not_execute_job_before_retry_due(env):
    store, _ = env
    ran: list[str] = []
    job_id = store.create("breakdown", {})
    store.claim(job_id, "w")
    store.record_failure(job_id, "w", "NETWORK_TIMEOUT", "timeout")

    _worker(store, {"breakdown": lambda ctx: ran.append(ctx.job_id)}).run_pending("breakdown")

    assert ran == []
    assert store.get(job_id).status == JobStatus.RETRY_WAIT


# --------------------------------------------------------------- 磁盘（T06）
def test_worker_refuses_to_start_when_disk_insufficient(env):
    store, _ = env

    def handler(ctx: JobContext) -> None:
        plan = DiskPlan()
        plan.add("输出成片", 100 * 1024 ** 3)
        ctx.require_disk(free_bytes=1024, plan=plan, volume_capacity_bytes=1024 ** 4)
        raise AssertionError("不应执行到这里")

    job_id = store.create("compose", {})
    _worker(store, {"compose": handler}).run_pending("compose")

    job = store.get(job_id)
    assert job.status == JobStatus.WAITING_INPUT
    assert job.error_code == "DISK_LOW"


def test_worker_proceeds_when_disk_is_sufficient(env):
    store, _ = env
    done: list[str] = []

    def handler(ctx: JobContext) -> None:
        plan = DiskPlan()
        plan.add("输出成片", 1 * 1024 ** 3)
        decision = ctx.require_disk(free_bytes=100 * 1024 ** 3, plan=plan,
                                    volume_capacity_bytes=200 * 1024 ** 3)
        assert decision.ok is True
        done.append(ctx.job_id)

    job_id = store.create("compose", {})
    _worker(store, {"compose": handler}).run_pending("compose")

    assert done == [job_id]
    assert store.get(job_id).status == JobStatus.SUCCEEDED


# --------------------------------------------------------------- 启动恢复
def test_startup_recovery_requeues_resumable_job(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "dead-worker")
    store.begin_stage(job_id, "dead-worker", "probe", store.get(job_id).input_hash)

    clock.advance(LEASE_SECONDS + 1)

    outcome = _worker(store, {"breakdown": lambda ctx: None}).recover_on_startup()

    assert outcome["reaped"] == [job_id]
    assert outcome["requeued"] == [job_id]
    assert store.get(job_id).status == JobStatus.QUEUED


def test_startup_recovery_waits_human_for_side_effect_stage(env):
    """副作用阶段崩溃后不得自动重跑：外部请求可能已发出。"""
    store, clock = env
    stage = sorted(SIDE_EFFECT_STAGES)[0]
    job_id = store.create("compose", {})
    store.claim(job_id, "dead-worker")
    store.begin_stage(job_id, "dead-worker", stage, store.get(job_id).input_hash)

    clock.advance(LEASE_SECONDS + 1)

    outcome = _worker(store, {"compose": lambda ctx: None}).recover_on_startup()

    assert outcome["waiting_input"] == [job_id]
    assert store.get(job_id).status == JobStatus.WAITING_INPUT
    assert store.get(job_id).error_code == "EXTERNAL_RESULT_UNKNOWN"


def test_startup_recovery_ignores_jobs_with_live_lease(env):
    store, _ = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "alive-worker")

    outcome = _worker(store, {"breakdown": lambda ctx: None}).recover_on_startup()

    assert outcome["reaped"] == []
    assert store.get(job_id).status == JobStatus.RUNNING


def test_startup_recovery_promotes_due_retries(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "w")
    store.record_failure(job_id, "w", "NETWORK_TIMEOUT", "timeout")

    clock.advance(5)

    outcome = _worker(store, {"breakdown": lambda ctx: None}).recover_on_startup()

    assert job_id in outcome["promoted"]
    assert store.get(job_id).status == JobStatus.QUEUED


def test_recovery_then_execution_completes_job(env):
    """完整链路：崩溃 → 恢复 → 重跑 → 成功，且只留一份产物。"""
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "dead")
    store.begin_stage(job_id, "dead", "probe", store.get(job_id).input_hash)
    clock.advance(LEASE_SECONDS + 1)

    worker = _worker(store, {"breakdown": lambda ctx: ctx.commit("probe", ctx.input_hash, ART)})
    worker.recover_on_startup()
    worker.run_pending("breakdown")

    job = store.get(job_id)
    assert job.status == JobStatus.SUCCEEDED
    assert len(store.stage_artifacts(job_id, "probe", job.input_hash)) == 1


# --------------------------------------------------------------- 循环的启停（批次 5）
def _loop_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "job-worker"]


def test_stop_does_not_pretend_the_loop_has_died(env):
    """`stop()` 在 join 超时时**不得**清空 `_thread`。

    join 超时的含义是"线程还活着"（正在跑长作业，拆解一次约 45s 而只等 5s）。
    此时清空句柄有两个**静默**后果：
    ① `is_running` 报 False 而线程仍在跑 ⇒ 健康检查撒谎；
    ② 紧接着的 `start()` 会起出**第二条**循环线程 ⇒ 两个 worker 抢同一批作业。
    """
    store, _ = env
    entered = threading.Event()
    release = threading.Event()

    def handler(ctx):
        entered.set()
        release.wait(timeout=10)

    store.create("breakdown", {})
    worker = _worker(store, {"breakdown": handler})
    base = len(_loop_threads())          # 用增量，别断言全进程绝对值
    worker.start(["breakdown"])
    try:
        assert entered.wait(timeout=10) is True, "循环必须真的把作业捡起来"
        assert len(_loop_threads()) == base + 1

        worker.stop(timeout=0.2)          # 长作业还在跑 ⇒ join 必然超时
        assert worker.is_running is True, "线程还活着，不能报 False"

        worker.start(["breakdown"])       # 不得起第二条循环
        assert len(_loop_threads()) == base + 1, "同进程只允许一条作业循环"
    finally:
        release.set()
        worker.stop(timeout=10)

    assert worker.is_running is False
    assert len(_loop_threads()) == base


def test_loop_can_restart_after_the_previous_one_finished(env):
    """旧线程已自然结束之后，`start()` 必须能重起（不能被旧句柄卡住）。"""
    store, _ = env
    ran: list[str] = []
    worker = _worker(store, {"breakdown": lambda ctx: ran.append(ctx.job_id)})

    store.create("breakdown", {})
    worker.start(["breakdown"])
    worker.stop(timeout=5)

    store.create("breakdown", {})
    worker.start(["breakdown"])           # 重起
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not ran:
        time.sleep(0.05)
    worker.stop(timeout=5)

    assert ran, "重起之后循环必须继续干活（否则作业会静默停在队列里）"


# --------------------------------------------------------------- 中断复原（批次 9）
# 背景：`INTERRUPTED` 是**过渡态**，不是可长期停留的状态（`next_queued` 只认
# `QUEUED`，UI 对 `INTERRUPTED` 的 `available_actions` 也是空的 ⇒ 用户看不到出路）。
# 产生它的路径有三条，其中**运行期 reap** 与 **handler 自己发现丢租约** 两条
# 修复前没有任何复原入口 ⇒ 作业永久搁浅（2026-10-03 生产实测）。
def test_run_pending_recovers_job_reaped_at_runtime(env):
    """运行期被 reap 成 `INTERRUPTED` 的作业必须被复原回队列并跑完。

    复刻生产实测的时序：作业被上一个 worker 取走（`RUNNING`）后进程被杀，
    新 worker **启动时租约还没到期**（`reaped=[]`），等它到期时收割发生在
    **运行期** `run_pending` 里 —— 这正是修复前只 reap、不 recover 的那条路径。
    """
    store, clock = env
    ran: list[str] = []
    job_id = store.create("breakdown", {})
    store.claim(job_id, "dead-worker")            # 上一个 worker 取走后被杀

    worker = _worker(store, {"breakdown": lambda ctx: ran.append(ctx.job_id)})
    startup = worker.recover_on_startup()         # 租约未过期 ⇒ 什么都没收割到
    assert startup["reaped"] == []
    assert store.get(job_id).status == JobStatus.RUNNING

    clock.advance(LEASE_SECONDS + 1)              # 租约到期，此后由运行期收割
    done = worker.run_pending("breakdown")

    assert store.get(job_id).status == JobStatus.SUCCEEDED, \
        "运行期收割出来的 INTERRUPTED 必须被复原回队列并跑完（修复前停在 INTERRUPTED）"
    assert ran == [job_id]
    assert done == [job_id]


def test_run_pending_sends_side_effect_interrupt_to_human(env):
    """运行期收割若落在副作用阶段，必须交人工，**不得**自动重跑。"""
    store, clock = env
    stage = sorted(SIDE_EFFECT_STAGES)[0]
    ran: list[str] = []
    job_id = store.create("compose", {})
    store.claim(job_id, "dead-worker")
    store.begin_stage(job_id, "dead-worker", stage, store.get(job_id).input_hash)

    clock.advance(LEASE_SECONDS + 1)
    _worker(store, {"compose": lambda ctx: ran.append(ctx.job_id)}).run_pending("compose")

    job = store.get(job_id)
    assert job.status == JobStatus.WAITING_INPUT
    assert job.error_code == "EXTERNAL_RESULT_UNKNOWN"
    assert ran == [], "外部请求可能已发出，副作用阶段不得被自动重跑"


def test_startup_recovery_rescues_pre_existing_interrupted_job(env):
    """启动前就已躺在 `INTERRUPTED` 里的历史遗留作业也要被救回。

    修复前 `recover_on_startup` 只遍历**本次 `reaped` 的 id** ⇒ 对一个已经不是
    `RUNNING`（因而本轮 reap 不到）的 `INTERRUPTED` 作业无能为力 —— 无论重启多少次。
    """
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "dead-worker")
    clock.advance(LEASE_SECONDS + 1)
    assert store.reap_expired() == [job_id]       # 已被收割、正躺在 INTERRUPTED
    assert store.get(job_id).status == JobStatus.INTERRUPTED

    outcome = _worker(store, {"breakdown": lambda ctx: None}).recover_on_startup()

    assert outcome["reaped"] == []                # 本轮 reap 不到（它不再是 RUNNING）
    assert outcome["requeued"] == [job_id]
    assert store.get(job_id).status == JobStatus.QUEUED


def test_resolve_interrupted_is_idempotent(env):
    """反复调用不得把已在 `QUEUED` 的作业再动一次。

    `recover_interrupted()` 自带 `status == INTERRUPTED` 条件，第二次调用
    `list_interrupted()` 已经查不到它 ⇒ 空跑，不产生任何状态扰动。
    """
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "dead-worker")
    clock.advance(LEASE_SECONDS + 1)
    store.reap_expired()

    worker = _worker(store, {"breakdown": lambda ctx: None})
    first = worker.resolve_interrupted("breakdown")
    assert first == {"requeued": [job_id], "waiting_input": []}
    assert store.get(job_id).status == JobStatus.QUEUED

    second = worker.resolve_interrupted("breakdown")
    assert second == {"requeued": [], "waiting_input": []}
    assert store.get(job_id).status == JobStatus.QUEUED


def test_resolve_interrupted_does_not_resurrect_cancelled_jobs(env):
    """被取消的作业不得被复原成可重跑 —— 用户的取消意图优先于崩溃恢复。"""
    store, _ = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "dead-worker")
    store.request_cancel(job_id)                  # RUNNING ⇒ CANCEL_REQUESTED

    outcome = _worker(store, {"breakdown": lambda ctx: None}).resolve_interrupted("breakdown")

    assert outcome == {"requeued": [], "waiting_input": []}
    assert store.get(job_id).status == JobStatus.CANCEL_REQUESTED


def test_run_pending_leaves_running_job_with_live_lease_alone(env):
    """租约仍有效的 `RUNNING` 作业不得被收割，也不得被复原动到。"""
    store, _ = env
    ran: list[str] = []
    job_id = store.create("breakdown", {})
    store.claim(job_id, "alive-worker")

    _worker(store, {"breakdown": lambda ctx: ran.append(ctx.job_id)}).run_pending("breakdown")

    job = store.get(job_id)
    assert job.status == JobStatus.RUNNING
    assert job.owner_token == "alive-worker"
    assert ran == []
