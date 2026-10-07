"""T35 资源并发：单重任务运行、其余排队；最多 2 个 IO 任务。

⚠️ 本文件只测**计数**（纯内存、不碰 store、不起线程）。内存压力那一半在
``tests/test_memory_gate_e2e.py``；端到端"作业真的停在 QUEUED"在
``tests/test_resource_gate_e2e.py``。

⚠️ 这里一律 ``guard_memory=False``：计数这件事**不该**取决于跑测试那台机器
当时剩多少内存（否则会出现"本机内存紧张 ⇒ 计数用例随机红"）。
"""
import threading

import pytest

from app.services.resource_limiter import (
    MAX_HEAVY_TASKS,
    MAX_IO_TASKS,
    RUNNING,
    QUEUED,
    ResourceLimiter,
)


def test_limits_match_contract():
    assert MAX_HEAVY_TASKS == 1
    assert MAX_IO_TASKS == 2


def test_second_heavy_task_is_queued_not_rejected():
    lim = ResourceLimiter(guard_memory=False)
    assert lim.submit("heavy", "job-1") == RUNNING
    assert lim.submit("heavy", "job-2") == QUEUED
    assert lim.active("heavy") == 1
    assert lim.queued("heavy") == ["job-2"]


def test_release_promotes_next_queued_task():
    lim = ResourceLimiter(guard_memory=False)
    lim.submit("heavy", "job-1")
    lim.submit("heavy", "job-2")

    promoted = lim.release("heavy", "job-1")

    assert promoted == "job-2"
    assert lim.active("heavy") == 1
    assert lim.queued("heavy") == []


def test_release_returns_none_when_queue_empty():
    lim = ResourceLimiter(guard_memory=False)
    lim.submit("heavy", "job-1")
    assert lim.release("heavy", "job-1") is None


def test_at_most_two_io_tasks_run_concurrently():
    lim = ResourceLimiter(guard_memory=False)
    assert lim.submit("io", "a") == RUNNING
    assert lim.submit("io", "b") == RUNNING
    assert lim.submit("io", "c") == QUEUED
    assert lim.active("io") == 2


def test_heavy_and_io_budgets_are_independent():
    lim = ResourceLimiter(guard_memory=False)
    assert lim.submit("heavy", "h1") == RUNNING
    assert lim.submit("io", "i1") == RUNNING
    assert lim.submit("io", "i2") == RUNNING
    assert lim.snapshot() == {"heavy": {"running": 1, "queued": 0},
                              "io": {"running": 2, "queued": 0},
                              "paused": {}}


def test_release_unknown_task_is_noop():
    lim = ResourceLimiter(guard_memory=False)
    assert lim.release("heavy", "ghost") is None
    assert lim.active("heavy") == 0


def test_submit_same_task_twice_is_idempotent():
    lim = ResourceLimiter(guard_memory=False)
    lim.submit("heavy", "job-1")
    assert lim.submit("heavy", "job-1") == RUNNING
    assert lim.active("heavy") == 1
    assert lim.queued("heavy") == []


def test_unknown_kind_is_rejected():
    lim = ResourceLimiter(guard_memory=False)
    with pytest.raises(ValueError):
        lim.submit("gpu", "x")


def test_queue_order_is_fifo():
    lim = ResourceLimiter(guard_memory=False)
    lim.submit("heavy", "h1")
    for name in ("h2", "h3", "h4"):
        lim.submit("heavy", name)

    assert lim.queued("heavy") == ["h2", "h3", "h4"]
    assert lim.release("heavy", "h1") == "h2"
    assert lim.queued("heavy") == ["h3", "h4"]


def test_concurrent_submits_never_exceed_limit():
    """并发提交不得突破上限 —— 计数必须在锁内判定。"""
    lim = ResourceLimiter(guard_memory=False)
    results: list[str] = []
    barrier = threading.Barrier(8)

    def worker(index: int) -> None:
        barrier.wait()
        results.append(lim.submit("heavy", f"job-{index}"))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(RUNNING) == 1
    assert results.count(QUEUED) == 7
    assert lim.active("heavy") == 1


def test_cancelled_queued_task_can_be_removed():
    lim = ResourceLimiter(guard_memory=False)
    lim.submit("heavy", "h1")
    lim.submit("heavy", "h2")

    assert lim.remove("heavy", "h2") is True
    assert lim.queued("heavy") == []
    assert lim.release("heavy", "h1") is None
