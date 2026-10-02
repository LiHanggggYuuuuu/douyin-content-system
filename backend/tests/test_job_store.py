"""T04 崩溃恢复与租约排他、T05 重试与未知外部结果、T06 取消与文件完成、T35 陈旧输入。

时钟通过 ManualClock 注入，因此 20s 心跳 / 120s 租约 / 15s 扫描的语义可以
被确定性地验证，不需要真的等待。
"""
from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.migrations import ensure_schema
from app.services.clock import ManualClock
from app.services.job_store import (
    HEARTBEAT_SECONDS,
    LEASE_SECONDS,
    SCAN_SECONDS,
    JobStatus,
    JobStore,
)

START = datetime(2026, 9, 16, 10, 0, 0)


@pytest.fixture
def env(tmp_path, backup_dir):
    url = f"sqlite:///{(tmp_path / 'jobs.db').as_posix()}"
    ensure_schema(database_url=url, backup_dir=backup_dir)
    engine = sa.create_engine(url)
    clock = ManualClock(START)
    store = JobStore(sessionmaker(bind=engine), clock=clock)
    return store, clock


# --------------------------------------------------------------- 契约常量
def test_timing_constants_match_contract():
    assert HEARTBEAT_SECONDS == 20
    assert LEASE_SECONDS == 120
    assert SCAN_SECONDS == 15


# --------------------------------------------------------------- 创建与认领
def test_create_starts_queued_with_zero_attempt(env):
    store, _ = env
    job_id = store.create("breakdown", {"ref_id": 1})

    job = store.get(job_id)
    assert job.status == JobStatus.QUEUED
    assert job.attempt == 0
    assert job.owner_token is None
    assert job.lease_expires_at is None


def test_create_is_idempotent_on_type_and_key(env):
    store, _ = env
    first = store.create("breakdown", {"ref_id": 1}, idempotency_key="k1")
    second = store.create("breakdown", {"ref_id": 1}, idempotency_key="k1")
    assert first == second

    other_type = store.create("compose", {"ref_id": 1}, idempotency_key="k1")
    assert other_type != first, "幂等键作用域是 (type, idempotency_key)"


def test_claim_sets_owner_and_lease(env):
    store, clock = env
    job_id = store.create("breakdown", {})

    assert store.claim(job_id, "worker-a") is True

    job = store.get(job_id)
    assert job.status == JobStatus.RUNNING
    assert job.owner_token == "worker-a"
    assert job.lease_expires_at == clock.now() + timedelta(seconds=LEASE_SECONDS)
    assert job.heartbeat_at == clock.now()


def test_claim_twice_fails_without_release(env):
    store, _ = env
    job_id = store.create("breakdown", {})
    assert store.claim(job_id, "worker-a") is True
    assert store.claim(job_id, "worker-b") is False, "RUNNING 且租约有效不得被抢占"


# --------------------------------------------------------------- 心跳与租约
def test_heartbeat_extends_lease_before_expiry(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")

    clock.advance(HEARTBEAT_SECONDS)

    assert store.heartbeat(job_id, "worker-a") is True
    job = store.get(job_id)
    assert job.lease_expires_at == clock.now() + timedelta(seconds=LEASE_SECONDS)
    assert job.heartbeat_at == clock.now()


def test_heartbeat_after_lease_expiry_is_rejected(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")

    clock.advance(LEASE_SECONDS + 1)

    assert store.heartbeat(job_id, "worker-a") is False


def test_heartbeat_with_wrong_token_is_rejected(env):
    store, _ = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")
    assert store.heartbeat(job_id, "worker-b") is False


# --------------------------------------------------------------- 过期收割
def test_reap_ignores_jobs_with_valid_lease(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")

    clock.advance(LEASE_SECONDS - 1)

    assert store.reap_expired() == []
    assert store.get(job_id).status == JobStatus.RUNNING


def test_reap_marks_expired_job_interrupted(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")

    clock.advance(LEASE_SECONDS + 1)

    assert store.reap_expired() == [job_id]
    job = store.get(job_id)
    assert job.status == JobStatus.INTERRUPTED
    assert job.owner_token is None, "中断后必须释放所有权"


def test_recover_interrupted_resumable_requeues(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")
    clock.advance(LEASE_SECONDS + 1)
    store.reap_expired()

    assert store.recover_interrupted(job_id, resumable=True) == JobStatus.QUEUED
    assert store.claim(job_id, "worker-b") is True
    assert store.get(job_id).owner_token == "worker-b"


def test_recover_interrupted_not_resumable_waits_for_human(env):
    """副作用不确定或旧渲染无检查点 → WAITING_INPUT，不得伪装成功。"""
    store, clock = env
    job_id = store.create("compose", {})
    store.claim(job_id, "worker-a")
    clock.advance(LEASE_SECONDS + 1)
    store.reap_expired()

    status = store.recover_interrupted(
        job_id, resumable=False, error_code="EXTERNAL_RESULT_UNKNOWN",
        error_message="收费渲染请求已发出但无回执",
    )
    assert status == JobStatus.WAITING_INPUT
    job = store.get(job_id)
    assert job.status == JobStatus.WAITING_INPUT
    assert job.error_code == "EXTERNAL_RESULT_UNKNOWN"
    assert store.claim(job_id, "worker-b") is False, "WAITING_INPUT 不得被直接认领"


# --------------------------------------------------------------- 旧 worker 回写被拒（T04 核心）
def test_old_token_cannot_commit_stage_after_reassignment(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")

    clock.advance(LEASE_SECONDS + 1)
    store.reap_expired()
    store.recover_interrupted(job_id, resumable=True)
    assert store.claim(job_id, "worker-b") is True

    stale = store.commit_stage(
        job_id, "worker-a", "asr", "hash-1",
        [{"path_relative_to_data_root": "tmp/a.json", "sha256": "a" * 64, "size": 10}],
    )
    assert stale.accepted is False
    assert stale.reason == "LOST_OWNERSHIP"

    fresh = store.commit_stage(
        job_id, "worker-b", "asr", "hash-1",
        [{"path_relative_to_data_root": "tmp/b.json", "sha256": "b" * 64, "size": 20}],
    )
    assert fresh.accepted is True

    artifacts = store.stage_artifacts(job_id, "asr", "hash-1")
    assert len(artifacts) == 1, "只应存在一个有效阶段产物"
    assert artifacts[0].sha256 == "b" * 64


# --------------------------------------------------------------- 阶段原子提交与幂等
def test_commit_stage_is_idempotent_for_same_input_hash(env):
    store, _ = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")
    spec = [{"path_relative_to_data_root": "tmp/x.json", "sha256": "c" * 64, "size": 5}]

    first = store.commit_stage(job_id, "worker-a", "asr", "hash-1", spec)
    second = store.commit_stage(job_id, "worker-a", "asr", "hash-1", spec)

    assert first.accepted and second.accepted
    assert second.reused is True, "相同 input_hash 的阶段提交应复用记录"
    assert len(store.stage_artifacts(job_id, "asr", "hash-1")) == 1


def test_commit_stage_new_input_hash_creates_new_stage_row(env):
    """输入变了就是新阶段记录，旧记录保留 → STALE_INPUT 的判定基础。"""
    store, _ = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")
    spec = [{"path_relative_to_data_root": "tmp/x.json", "sha256": "d" * 64, "size": 5}]

    store.commit_stage(job_id, "worker-a", "asr", "hash-1", spec)
    store.commit_stage(job_id, "worker-a", "asr", "hash-2", spec)

    stages = store.stages(job_id)
    assert {s.input_hash for s in stages} == {"hash-1", "hash-2"}
    assert store.stage_is_current(job_id, "asr", "hash-2") is True
    assert store.stage_is_current(job_id, "asr", "hash-1") is False


def test_commit_stage_rejected_when_lease_expired(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")
    clock.advance(LEASE_SECONDS + 1)

    result = store.commit_stage(
        job_id, "worker-a", "asr", "hash-1",
        [{"path_relative_to_data_root": "tmp/a.json", "sha256": "e" * 64, "size": 1}],
    )

    assert result.accepted is False
    assert result.reason == "LOST_OWNERSHIP"
    assert store.stage_artifacts(job_id, "asr", "hash-1") == []


def test_artifact_commit_state_is_committed_only_after_stage_commit(env):
    """临时文件存在不等于成功：只有提交过的产物 commit_state=COMMITTED。"""
    store, _ = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")
    store.commit_stage(
        job_id, "worker-a", "asr", "hash-1",
        [{"path_relative_to_data_root": "tmp/a.json", "sha256": "f" * 64, "size": 1}],
    )
    arts = store.stage_artifacts(job_id, "asr", "hash-1")
    assert [a.commit_state for a in arts] == ["COMMITTED"]
    assert arts[0].committed_at == store.clock.now()


# --------------------------------------------------------------- 取消（T06）
def test_cancel_queued_job_finalises_immediately(env):
    store, _ = env
    job_id = store.create("breakdown", {})

    assert store.request_cancel(job_id) == JobStatus.CANCELLED
    assert store.claim(job_id, "worker-a") is False


def test_cancel_running_job_awaits_process_exit(env):
    store, _ = env
    job_id = store.create("compose", {})
    store.claim(job_id, "worker-a")

    assert store.request_cancel(job_id) == JobStatus.CANCEL_REQUESTED

    assert store.finalise_cancel(job_id, "worker-a") is True
    assert store.get(job_id).status == JobStatus.CANCELLED


def test_cancelled_job_cannot_be_marked_succeeded(env):
    """取消与完成的竞争由一次原子转移裁定：确认取消后不得再写 SUCCEEDED。"""
    store, _ = env
    job_id = store.create("compose", {})
    store.claim(job_id, "worker-a")
    store.request_cancel(job_id)
    store.finalise_cancel(job_id, "worker-a")

    assert store.mark_succeeded(job_id, "worker-a") is False
    assert store.get(job_id).status == JobStatus.CANCELLED

    late = store.commit_stage(
        job_id, "worker-a", "render", "hash-1",
        [{"path_relative_to_data_root": "tmp/r.mp4", "sha256": "9" * 64, "size": 1}],
    )
    assert late.accepted is False


def test_cancel_requested_job_is_not_reaped_as_interrupted(env):
    """已请求取消的作业不应被当作崩溃中断，否则会出现伪成功路径。"""
    store, clock = env
    job_id = store.create("compose", {})
    store.claim(job_id, "worker-a")
    store.request_cancel(job_id)

    clock.advance(LEASE_SECONDS + 1)

    assert store.reap_expired() == []
    assert store.get(job_id).status == JobStatus.CANCEL_REQUESTED


# --------------------------------------------------------------- 失败与重试（T05）
def test_transient_failure_schedules_retry_with_backoff_2_5_15(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")

    delays = []
    for _ in range(4):
        decision = store.record_failure(job_id, "worker-a", "NETWORK_TIMEOUT", "socket reset")
        if decision.retry_at is None:
            delays.append(None)
            break
        delays.append(round((decision.retry_at - clock.now()).total_seconds()))
        clock.advance(delays[-1] + 1)
        if decision.next_status == JobStatus.RETRY_WAIT:
            store.promote_due_retries()
            store.claim(job_id, "worker-a")

    assert delays == [2, 5, 15, None], f"退避应为 2/5/15 秒后转失败，实际 {delays}"
    assert store.get(job_id).status == JobStatus.FAILED


def test_auth_failure_is_not_retried(env):
    """鉴权/访问受限不盲重试 —— 直接交还人工。"""
    store, _ = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")

    decision = store.record_failure(job_id, "worker-a", "AUTH_REQUIRED", "需要正常登录")

    assert decision.next_status == JobStatus.WAITING_INPUT
    assert decision.retry_at is None
    assert store.get(job_id).error_code == "AUTH_REQUIRED"


def test_retry_after_header_overrides_backoff(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")

    decision = store.record_failure(
        job_id, "worker-a", "SOURCE_BUSY", "限流", retry_after_seconds=45
    )

    assert round((decision.retry_at - clock.now()).total_seconds()) == 45


def test_retry_wait_job_is_not_claimable_before_due(env):
    store, clock = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")
    store.record_failure(job_id, "worker-a", "NETWORK_TIMEOUT", "timeout")

    assert store.claim(job_id, "worker-b") is False

    clock.advance(3)
    store.promote_due_retries()

    assert store.claim(job_id, "worker-b") is True
    assert store.get(job_id).attempt == 1


def test_record_failure_without_ownership_is_rejected(env):
    store, _ = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")

    decision = store.record_failure(job_id, "worker-b", "NETWORK_TIMEOUT", "x")

    assert decision.accepted is False
    assert store.get(job_id).status == JobStatus.RUNNING


# --------------------------------------------------------------- 陈旧输入（T35）
def test_input_change_marks_previous_stage_stale(env):
    store, _ = env
    job_id = store.create("breakdown", {})
    store.claim(job_id, "worker-a")
    spec = [{"path_relative_to_data_root": "tmp/x.json", "sha256": "1" * 64, "size": 5}]
    store.commit_stage(job_id, "worker-a", "asr", "hash-old", spec)

    stale = store.check_stale(job_id, "asr", "hash-new")
    assert stale is True, "输入版本变化必须报 STALE_INPUT，不得沿用旧批准"


def test_reopen_for_input_clears_owner_and_waits(env):
    store, _ = env
    job_id = store.create("compose", {})
    store.claim(job_id, "worker-a")

    assert store.mark_waiting_input(
        job_id, "worker-a", "STALE_INPUT", "模板版本已变更"
    ) is True

    job = store.get(job_id)
    assert job.status == JobStatus.WAITING_INPUT
    assert job.owner_token is None
    assert job.error_code == "STALE_INPUT"
