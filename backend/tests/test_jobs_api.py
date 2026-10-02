"""P1.3 作业 API 与健康分项（契约 §11）。

用 TestClient 触发真实 lifespan：受控迁移 + 启动恢复都会实际跑一遍。
数据库与数据目录由 conftest 强制指向临时路径。
"""
from datetime import datetime

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.main import app
from app.services import runtime_env
from app.services.clock import ManualClock
from app.services.disk_budget import GIB
from app.services.job_store import JobStatus

# 固定在过去的时间：系统时钟（真实 UTC）必然视为已过期，
# 避免"手动时钟 14:00 vs 真实 UTC 12:18"这类跨时钟比较造成的假阴性。
PAST = datetime(2020, 1, 1, 0, 0, 0)


@pytest.fixture(scope="session", autouse=True)
def _ensure_schema():
    """本模块直接使用 SessionLocal，先保证受控迁移已把表建好。"""
    from app import bootstrap
    from app.database import SessionLocal
    bootstrap.bootstrap_database(session_factory=SessionLocal)


@pytest.fixture(autouse=True)
def clean_job_tables():
    """作业表在同一会话库里共享，必须逐用例清理，否则断言会被前序用例污染。"""
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in ("job_artifacts", "job_stages", "jobs"):
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def jobs_store():
    from app.database import SessionLocal
    from app.services.job_store import JobStore
    return JobStore(SessionLocal, clock=ManualClock(PAST))


# --------------------------------------------------------------- 健康
def test_health_reports_dependency_breakdown(client):
    body = client.get("/health").json()

    names = {c["name"] for c in body["checks"]}
    assert {"python", "node", "ffmpeg", "ffprobe", "database", "data_dir"} <= names
    assert body["liveness"]["alive"] is True
    assert body["readiness"]["ready"] is True
    assert body["status"] in {"up", "degraded"}


def test_health_does_not_leak_connection_string(client):
    body = client.get("/health").json()
    detail = next(c["detail"] for c in body["checks"] if c["name"] == "database")

    assert detail.startswith(("sqlite", "postgresql", "unknown"))
    assert "://" not in detail


def test_health_marks_degraded_when_optional_dependency_missing(client, monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBUDDY_NODE_ROOT", str(tmp_path / "empty"))
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    monkeypatch.delenv("NODE_BIN", raising=False)
    runtime_env.reset_cache()

    body = client.get("/health").json()

    assert body["status"] == "degraded", "可选依赖缺失应降级而非判死"
    assert body["readiness"]["ready"] is True
    assert "node" in body["degraded"]


def test_health_missing_optional_dependency_has_fix_hint(client, monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBUDDY_NODE_ROOT", str(tmp_path / "empty"))
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    monkeypatch.delenv("NODE_BIN", raising=False)
    runtime_env.reset_cache()

    node = next(c for c in client.get("/health").json()["checks"] if c["name"] == "node")

    assert node["ok"] is False
    assert node["fix_hint"], "缺失依赖必须带修复路径"


def test_legacy_api_health_still_works(client):
    body = client.get("/api/health").json()
    assert body["service"] == "dcc-backend"
    assert "status" in body


# --------------------------------------------------------------- 列表与详情
def test_jobs_list_is_initially_empty(client):
    body = client.get("/api/v1/jobs").json()

    assert body["ok"] is True
    assert body["data"]["items"] == []


def test_created_job_appears_in_list(client, jobs_store):
    job_id = jobs_store.create("breakdown", {"ref": 1})

    items = client.get("/api/v1/jobs").json()["data"]["items"]

    assert [i["id"] for i in items] == [job_id]
    assert items[0]["status"] == JobStatus.QUEUED


def test_list_filters_by_status(client, jobs_store):
    jobs_store.create("breakdown", {"ref": 1})

    assert client.get("/api/v1/jobs", params={"status": "RUNNING"}).json()["data"]["items"] == []
    assert len(client.get("/api/v1/jobs", params={"status": "QUEUED"}).json()["data"]["items"]) == 1


def test_job_detail_includes_stages_and_actions(client, jobs_store):
    job_id = jobs_store.create("breakdown", {"ref": 1})

    data = client.get(f"/api/v1/jobs/{job_id}").json()["data"]

    assert data["id"] == job_id
    assert data["stages"] == []
    assert "cancel" in data["available_actions"]
    assert "retry" not in data["available_actions"]


def test_job_detail_marks_progress_unknown_not_fake(client, jobs_store):
    """阶段粒度不足以给出可信百分比，必须显式标未知。"""
    job_id = jobs_store.create("breakdown", {})

    progress = client.get(f"/api/v1/jobs/{job_id}").json()["data"]["progress"]

    assert progress["kind"] == "unknown"
    assert "percent" not in progress


def test_job_detail_exposes_real_failure_reason_and_action(client, jobs_store):
    job_id = jobs_store.create("breakdown", {})
    jobs_store.claim(job_id, "w")
    jobs_store.record_failure(job_id, "w", "AUTH_REQUIRED", "需要正常登录")

    data = client.get(f"/api/v1/jobs/{job_id}").json()["data"]

    assert data["error_code"] == "AUTH_REQUIRED"
    assert "登录" in data["ui_action"]
    assert "reopen" in data["available_actions"]
    assert "retry" not in data["available_actions"], "鉴权失败不应提示重试"


def test_unknown_job_returns_404(client):
    assert client.get("/api/v1/jobs/does-not-exist").status_code == 404


# --------------------------------------------------------------- 取消
def test_cancel_queued_job(client, jobs_store):
    job_id = jobs_store.create("compose", {})

    body = client.post(f"/api/v1/jobs/{job_id}/cancel").json()

    assert body["data"]["status"] == JobStatus.CANCELLED
    assert jobs_store.get(job_id).status == JobStatus.CANCELLED


def test_cancel_running_job_marks_requested(client, jobs_store):
    job_id = jobs_store.create("compose", {})
    jobs_store.claim(job_id, "w")

    body = client.post(f"/api/v1/jobs/{job_id}/cancel").json()

    assert body["data"]["status"] == JobStatus.CANCEL_REQUESTED


def test_cancel_finished_job_is_rejected(client, jobs_store):
    job_id = jobs_store.create("compose", {})
    jobs_store.claim(job_id, "w")
    jobs_store.mark_succeeded(job_id, "w")

    assert client.post(f"/api/v1/jobs/{job_id}/cancel").status_code == 409


# --------------------------------------------------------------- 重试与放回
def test_retry_failed_job_requeues_with_new_idempotency_key(client, jobs_store):
    job_id = jobs_store.create("breakdown", {}, idempotency_key="k1")
    jobs_store.claim(job_id, "w")
    for _ in range(4):
        decision = jobs_store.record_failure(job_id, "w", "NETWORK_TIMEOUT", "timeout")
        if decision.next_status != JobStatus.RETRY_WAIT:
            break
        jobs_store.clock.advance(20)      # 退避到期
        jobs_store.promote_due_retries()
        assert jobs_store.claim(job_id, "w") is True
    assert jobs_store.get(job_id).status == JobStatus.FAILED

    body = client.post(f"/api/v1/jobs/{job_id}/retry").json()

    assert body["data"]["status"] == JobStatus.QUEUED
    after = jobs_store.get(job_id)
    assert after.attempt == 0
    assert after.idempotency_key != "k1", "重试必须换幂等键，否则会被去重挡回"


def test_retry_non_failed_job_is_rejected(client, jobs_store):
    job_id = jobs_store.create("breakdown", {})
    assert client.post(f"/api/v1/jobs/{job_id}/retry").status_code == 409


def test_reopen_waiting_input_job(client, jobs_store):
    job_id = jobs_store.create("breakdown", {})
    jobs_store.claim(job_id, "w")
    jobs_store.mark_waiting_input(job_id, "w", "AUTH_REQUIRED", "需要登录")

    body = client.post(f"/api/v1/jobs/{job_id}/reopen").json()

    assert body["data"]["status"] == JobStatus.QUEUED
    assert jobs_store.get(job_id).error_code is None


def test_reopen_on_queued_job_is_rejected(client, jobs_store):
    job_id = jobs_store.create("breakdown", {})
    assert client.post(f"/api/v1/jobs/{job_id}/reopen").status_code == 409


# --------------------------------------------------------------- 启动恢复
def test_lifespan_recovers_interrupted_job_on_restart(jobs_store):
    """T04：进程重启后，遗留的中断作业必须被扫描出来并恢复。"""
    from app.services.job_store import LEASE_SECONDS

    job_id = jobs_store.create("breakdown", {})
    jobs_store.claim(job_id, "dead-worker")
    jobs_store.begin_stage(job_id, "dead-worker", "probe", jobs_store.get(job_id).input_hash)
    jobs_store.clock.advance(LEASE_SECONDS + 1)

    with TestClient(app):
        pass   # lifespan 里的启动恢复会实际执行

    assert jobs_store.get(job_id).status == JobStatus.QUEUED
