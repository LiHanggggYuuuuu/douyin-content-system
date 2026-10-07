"""P6 批次 8（T35）：**资源闸门的端到端证明** —— 单重任务 / 最多 2 个 IO。

T35 规格原文（第二句）：

    预期：……**单重任务运行、其余排队，最多 2 个 IO 任务**；……

闸门（``services/resource_limiter.py``）与接线（``main.py`` 造 ``ResourceLimiter()``
传给 ``JobWorker(..., limiter=…)``）在批次之前就存在，但**从没被端到端证过**：
``test_resource_limiter.py`` 测的是"计数对不对"（纯内存、不碰 store、不起线程），
而"作业**真的**停在 ``QUEUED``、**真的**没被执行"是另一回事。

⚠️ **这里的"并发"从哪来（不写清楚会被当成假需求）**
``JobWorker.run_pending`` 是**同步**的：一条循环里逐个 ``execute``，单线程本身就串行。
闸门要拦的是**两处以上同时在派活**的情形 —— 循环线程 + 某个接口触发的
``run_pending``、或不同 ``job_type`` 被不同的调用方同时推进。本文件用**两个线程**
显式造出这个情形，而**不是**指望它自己出现。

⚠️ 每一组"拦住了"都配一组"把闸门摘掉就该放开"的**反向对照**（铁律 68）：
否则"第二条没跑"可能只是"我根本没能让它跑起来"。
"""
from __future__ import annotations

import threading
import time

import pytest

from app.database import SessionLocal, engine
from app.main import app
from app.services.job_store import JobStatus, JobStore
from app.services.resource_limiter import (MAX_HEAVY_TASKS, MAX_IO_TASKS,
                                           ResourceLimiter)
from app.services.job_worker import DEFAULT_RESOURCE_KIND, JobWorker

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

_TABLES = ("job_artifacts", "job_stages", "jobs")

#: 等"handler 真的开跑"的上界。真到点只能说明调度没把它派下去。
START_DEADLINE = 10.0


# ------------------------------------------------------------------ 夹具
@pytest.fixture
def db(db_session):
    return db_session


@pytest.fixture(autouse=True)
def clean_job_tables():
    def wipe() -> None:
        with engine.begin() as conn:
            for t in _TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client_app():
    """起一次 lifespan（不跑执行循环），好让 ``app.state.job_worker`` 真的被装上。

    ⚠️ conftest 默认把 ``DCC_JOB_WORKER`` 关掉 ⇒ worker **被造出来但不启动**，
    正好是"接线看得见、循环不捣乱"的状态。
    """
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        yield c


class Probe:
    """一个"跑起来就卡住"的 handler 探针：记录**同时在跑的峰值**。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started: dict[str, threading.Event] = {}
        self._release: dict[str, threading.Event] = {}
        self.running: set[str] = set()
        self.max_concurrent = 0
        self.finished: list[str] = []

    def event(self, name: str, kind: str) -> threading.Event:
        d = self._started if kind == "started" else self._release
        return d.setdefault(name, threading.Event())

    def handler(self, name: str):
        def _run(ctx) -> None:
            with self._lock:
                self.running.add(name)
                self.max_concurrent = max(self.max_concurrent, len(self.running))
            self.event(name, "started").set()
            assert self.event(name, "release").wait(START_DEADLINE * 3), \
                f"{name} 没被放行（用例自己忘了 release？）"
            with self._lock:
                self.running.discard(name)
                self.finished.append(ctx.job_id)
        return _run


def _store() -> JobStore:
    return JobStore(SessionLocal, lease_seconds=60, scan_seconds=1)


def _wait(ev: threading.Event, *, timeout: float = START_DEADLINE) -> None:
    assert ev.wait(timeout), "handler 在预期时间内没有开跑"


def _dispatch_in_thread(worker: JobWorker, job_type: str) -> threading.Thread:
    """在**另一个线程**里派活并返回线程句柄。

    ⚠️ 必须这样，不能直接调 ``worker.run_pending``：它是**同步**的 ——
    认领之后就在**当前线程**里把 handler 跑完才返回。我们的 handler 是"跑起来就卡住"
    的探针 ⇒ 直接调用会把用例自己卡死（症状是探针超时后作业被记成 FAILED，
    看起来像"闸门 bug"，其实是用例写法错）。
    """
    t = threading.Thread(target=worker.run_pending, args=(job_type,), daemon=True)
    t.start()
    return t


def _release_and_join(probe: "Probe", name: str, thread: threading.Thread) -> None:
    _wait(probe.event(name, "started"))
    probe.event(name, "release").set()
    thread.join(timeout=START_DEADLINE)
    assert not thread.is_alive()


# ============================================================ A. 接线与映射
def test_main_wires_a_limiter_into_the_worker(db, client_app):
    """**接线类**断言（铁律 17）：``main`` 真的把闸门装到了 worker 上，且额度是 1/2。

    "实现了 ResourceLimiter" ≠ "worker 用上了它"。这条读的是**运行时那个 worker**
    身上的实际对象，不是源码里的字面。
    """
    worker = app.state.job_worker
    assert worker is not None
    assert isinstance(worker.limiter, ResourceLimiter)
    assert worker.limiter._limits == {"heavy": 1, "io": 2}
    assert (MAX_HEAVY_TASKS, MAX_IO_TASKS) == (1, 2)


def test_job_types_are_mapped_to_resource_kinds():
    """T35 的口径：编码/渲染类是 ``heavy``，下载/探测类是 ``io``（**不是**每类一个额度）。"""
    assert {t for t, k in DEFAULT_RESOURCE_KIND.items() if k == "heavy"} == {
        "compose", "renders", "breakdown", "breakdown-all"}
    assert {t for t, k in DEFAULT_RESOURCE_KIND.items() if k == "io"} == {
        "probe", "sync", "metrics_import"}


# ============================================================ B. 单重任务
def test_only_one_heavy_task_runs_while_another_thread_dispatches(db):
    """**单重任务**：一条重任务在跑时，另一条重任务**排队**，且状态确实是 ``QUEUED``。

    判据不是"闸门的计数变了"，而是**作业表里那一行还躺在 QUEUED**
    —— 那才是"其余排队"对用户可见的样子。
    """
    store, probe = _store(), Probe()
    limiter = ResourceLimiter(guard_memory=False)
    worker = JobWorker(store, {"compose": probe.handler("a"),
                               "renders": probe.handler("b")}, limiter=limiter)

    a_id = store.create("compose", {"n": 1})
    b_id = store.create("renders", {"n": 2})

    t = _dispatch_in_thread(worker, "compose")
    _wait(probe.event("a", "started"))
    try:
        assert limiter.active("heavy") == 1
        # 此时派第二条重任务：闸门已满 ⇒ 不认领、不进 execute（返回空、立刻返回）
        assert worker.run_pending("renders", max_jobs=1) == []
        assert store.get(b_id).status == JobStatus.QUEUED, "第二条重任务必须还在排队"
        assert not probe.event("b", "started").is_set(), "第二条重任务**不许**被执行"
        assert probe.max_concurrent == 1
    finally:
        probe.event("a", "release").set()
        t.join(timeout=START_DEADLINE)
    assert store.get(a_id).status == JobStatus.SUCCEEDED

    # 让开之后，它才跑
    _release_and_join(probe, "b", _dispatch_in_thread(worker, "renders"))
    time.sleep(0.2)
    assert store.get(b_id).status == JobStatus.SUCCEEDED


def test_without_the_gate_two_heavy_tasks_run_concurrently(db):
    """**反向对照**：摘掉闸门（``limiter=None``）⇒ 两条重任务**同时**在跑。

    这条证明上面那条拦住它的**就是闸门本身** —— 不是"作业类型不同所以不会同时跑"，
    也不是"线程没起来"。
    """
    store, probe = _store(), Probe()
    worker = JobWorker(store, {"compose": probe.handler("a"),
                               "renders": probe.handler("b")}, limiter=None)

    store.create("compose", {"n": 1})
    store.create("renders", {"n": 2})

    t1 = threading.Thread(target=worker.run_pending, args=("compose",), daemon=True)
    t2 = threading.Thread(target=worker.run_pending, args=("renders",), daemon=True)
    t1.start(); t2.start()
    try:
        _wait(probe.event("a", "started"))
        _wait(probe.event("b", "started"))
        assert probe.max_concurrent == 2, "没有闸门时两条重任务应当同时在跑"
    finally:
        probe.event("a", "release").set()
        probe.event("b", "release").set()
        t1.join(timeout=START_DEADLINE); t2.join(timeout=START_DEADLINE)


# ============================================================ C. 最多 2 个 IO
def test_at_most_two_io_tasks_run(db):
    """**最多 2 个 IO**：第三条 IO 类作业排队，前两条同时在跑。"""
    store, probe = _store(), Probe()
    limiter = ResourceLimiter(guard_memory=False)
    names = ("probe", "sync", "metrics_import")
    worker = JobWorker(store, {n: probe.handler(n) for n in names}, limiter=limiter)

    ids = {n: store.create(n, {"n": n}) for n in names}

    t1 = _dispatch_in_thread(worker, "probe")
    t2 = _dispatch_in_thread(worker, "sync")
    try:
        _wait(probe.event("probe", "started"))
        _wait(probe.event("sync", "started"))
        assert limiter.active("io") == 2
        assert probe.max_concurrent == 2

        # 第三条：额度已满 ⇒ 排队（立刻返回空，不进 execute）
        assert worker.run_pending("metrics_import", max_jobs=1) == []
        assert store.get(ids["metrics_import"]).status == JobStatus.QUEUED
        assert not probe.event("metrics_import", "started").is_set()
        assert probe.max_concurrent == 2
    finally:
        probe.event("probe", "release").set()
        probe.event("sync", "release").set()
        t1.join(timeout=START_DEADLINE); t2.join(timeout=START_DEADLINE)

    # 腾出一格之后第三条才跑
    _release_and_join(probe, "metrics_import",
                      _dispatch_in_thread(worker, "metrics_import"))
    time.sleep(0.2)
    assert store.get(ids["metrics_import"]).status == JobStatus.SUCCEEDED


def test_without_the_gate_three_io_tasks_run_concurrently(db):
    """**反向对照**：摘掉闸门 ⇒ 三条 IO 同时在跑（额度 2 是真的在起作用）。"""
    store, probe = _store(), Probe()
    names = ("probe", "sync", "metrics_import")
    worker = JobWorker(store, {n: probe.handler(n) for n in names}, limiter=None)
    for n in names:
        store.create(n, {"n": n})

    ts = [threading.Thread(target=worker.run_pending, args=(n,), daemon=True)
          for n in names]
    for t in ts:
        t.start()
    try:
        for n in names:
            _wait(probe.event(n, "started"))
        assert probe.max_concurrent == 3
    finally:
        for n in names:
            probe.event(n, "release").set()
        for t in ts:
            t.join(timeout=START_DEADLINE)


# ============================================================ D. 排队不吃掉作业
def test_a_gated_job_is_not_claimed_or_marked_failed(db):
    """排队**不等于**失败：被闸门挡下的作业不认领、不记错、不改状态，一次都不动。

    这条挡的是"用失败来节流"那种实现 —— 它会让作业带着错误码进重试/交人工，
    而实际上什么都没发生。
    """
    store, probe = _store(), Probe()
    limiter = ResourceLimiter(guard_memory=False)
    worker = JobWorker(store, {"compose": probe.handler("a"),
                               "renders": probe.handler("b")}, limiter=limiter)
    store.create("compose", {"n": 1})
    b_id = store.create("renders", {"n": 2})

    t = threading.Thread(target=worker.run_pending, args=("compose",), daemon=True)
    t.start()
    _wait(probe.event("a", "started"))
    try:
        worker.run_pending("renders", max_jobs=1)
        row = store.get(b_id)
        assert row.status == JobStatus.QUEUED
        assert row.owner_token is None
        assert row.error_code is None and row.error_message is None
        assert row.attempt == 0
    finally:
        probe.event("a", "release").set()
        t.join(timeout=START_DEADLINE)


def test_limiter_snapshot_reports_the_gate_state(db):
    """闸门状态可被外部**观测**（正在跑几条 / 排了几条）—— 不是只写在报告里。"""
    limiter = ResourceLimiter(guard_memory=False)
    assert limiter.snapshot() == {"heavy": {"running": 0, "queued": 0},
                                  "io": {"running": 0, "queued": 0}, "paused": {}}
    assert limiter.submit("heavy", "j1") == "RUNNING"
    assert limiter.submit("heavy", "j2") == "QUEUED"
    assert limiter.snapshot()["heavy"] == {"running": 1, "queued": 1}
    # 释放 ⇒ 队首被提升
    assert limiter.release("heavy", "j1") == "j2"
    assert limiter.snapshot()["heavy"] == {"running": 1, "queued": 0}

    with pytest.raises(ValueError):
        limiter.submit("unknown-kind", "j9")
