"""发现 HTTP 入口经持久 worker、真实 provider/round 落库的回归。外部传输用夹具。"""
from __future__ import annotations

import threading
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from p22_fixtures import _ensure_schema  # noqa: F401
from app.main import app
from app.database import SessionLocal, engine
from app.services.discovery import store as discovery_store
from app.services.discovery.bridge import AgentBrowserBridge, FixtureBridge, DOUYIN_ENDPOINTS
from app.services.job_store import JobStatus, JobStore
from app.services.job_worker import JobWorker
from app.services.clock import ManualClock

TABLES = (
    "job_artifacts", "job_stages", "jobs", "discovery_occurrences", "discovery_feedback",
    "discovery_candidates", "discovery_rounds", "discovery_capability_health",
    "discovery_channels", "discovery_preference_proposals",
)
PAYLOAD = {"product_names": ["项链"], "max_queries": 2, "per_query_limit": 3}
SEARCH_BODY = {"status_code": 0, "data": [{"aweme_info": {
    "aweme_id": "800001", "desc": "项链佩戴", "author": {"sec_uid": "SEC_A", "nickname": "作者"},
    "create_time": 1796000000, "statistics": {"digg_count": 123}, "video": {"duration": 12000},
}}]}


@pytest.fixture(autouse=True)
def clean_tables():
    def wipe():
        with engine.begin() as conn:
            for table in TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')
    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _submit(client, payload=PAYLOAD):
    response = client.post("/api/v1/discovery/rounds", json=payload)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert JobStore(SessionLocal).get(job_id).status == JobStatus.QUEUED
    return job_id


def _run():
    from app.services.discovery.jobs import DISCOVERY_STAGE, handle_discovery
    jobs = JobStore(SessionLocal)
    JobWorker(jobs, {DISCOVERY_STAGE: handle_discovery}).run_pending(DISCOVERY_STAGE)
    return jobs


def _bridge(monkeypatch, bridge):
    monkeypatch.setattr(AgentBrowserBridge, "discover", lambda **kwargs: bridge)


def test_submit_runs_real_provider_and_round_in_persistent_worker(client, monkeypatch):
    _bridge(monkeypatch, FixtureBridge(responses={DOUYIN_ENDPOINTS["search"]: SEARCH_BODY}))
    job_id = _submit(client)
    job = _run().get(job_id)
    assert job.status == JobStatus.SUCCEEDED, job.error_message
    detail = client.get(f"/api/v1/jobs/{job_id}").json()["data"]
    assert detail["stages"][0]["status"] == "DONE"
    round_id = detail["summary"]["result"]["round_id"]
    round_body = client.get(f"/api/v1/discovery/rounds/{round_id}").json()
    assert round_body["job_id"] == job_id
    assert round_body["status"] == "DONE"
    assert round_body["is_fixture"] is True
    candidates = client.get("/api/v1/discovery/candidates").json()["items"]
    assert [c["platform_video_id"] for c in candidates] == ["800001"]
    assert candidates[0]["metrics"]["like_count"] == 123
    assert client.get("/api/v1/discovery/health").json()["auto_discovery_available"] is False


@pytest.mark.parametrize("payload", [
    {}, {"product_names": ["   "]}, {"product_names": ["项链"], "max_queries": 11},
    {"product_names": ["项链"], "per_query_limit": 0}, {"product_names": "项链"},
    {"product_names": ["项链"], "max_queries": True},
])
def test_invalid_input_does_not_enqueue(client, payload):
    response = client.post("/api/v1/discovery/rounds", json=payload)
    assert response.status_code == 422, response.text
    assert JobStore(SessionLocal).list_jobs() == []


def test_unconfigured_browser_is_waiting_input(client, monkeypatch):
    def unavailable(**kwargs):
        raise RuntimeError("未找到 node 或 agent-browser")
    monkeypatch.setattr(AgentBrowserBridge, "discover", unavailable)
    job_id = _submit(client)
    job = _run().get(job_id)
    assert job.status == JobStatus.WAITING_INPUT
    assert job.error_code == "SOURCE_UNAVAILABLE"
    assert "agent-browser" in job.error_message


def test_login_failure_is_visible_and_not_reported_success(client, monkeypatch):
    _bridge(monkeypatch, FixtureBridge(default={"http_status": 200, "body": {"status_code": 8}}))
    job_id = _submit(client)
    job = _run().get(job_id)
    assert job.status == JobStatus.WAITING_INPUT
    assert job.error_code == "AUTH_REQUIRED"
    rounds = client.get("/api/v1/discovery/rounds").json()["items"]
    assert len(rounds) == 1
    assert rounds[0]["status"] == "FAILED"
    assert rounds[0]["job_id"] == job_id
    assert job.payload_summary["result"]["round_id"] == rounds[0]["id"]


def test_cancel_during_transport_stops_before_persisting_candidates(client, monkeypatch):
    job_id = _submit(client)
    class CancelBridge(FixtureBridge):
        def run_probes(self, specs):
            JobStore(SessionLocal).request_cancel(job_id)
            return super().run_probes(specs)
    _bridge(monkeypatch, CancelBridge(default=SEARCH_BODY))
    job = _run().get(job_id)
    assert job.status == JobStatus.CANCELLED
    assert client.get("/api/v1/discovery/candidates").json()["items"] == []


def test_disabled_search_and_url_author_use_only_registered_author(client, monkeypatch):
    with SessionLocal() as db:
        discovery_store.upsert_channel(db, kind="SEARCH", provider="douyin", channel_id="disabled-search", enabled=False)
        discovery_store.upsert_channel(db, kind="AUTHOR", provider="douyin", channel_id="author-a", url="https://www.douyin.com/user/SEC_A")
        db.commit()
    class AuthorOnlyBridge(FixtureBridge):
        def run_probes(self, specs):
            assert [s.path for s in specs] == [DOUYIN_ENDPOINTS["list_author"]]
            assert specs[0].params["sec_user_id"] == "SEC_A"
            return super().run_probes(specs)
    _bridge(monkeypatch, AuthorOnlyBridge(default={"status_code": 0, "aweme_list": SEARCH_BODY["data"]}))
    job_id = _submit(client)
    job = _run().get(job_id)
    assert job.status == JobStatus.SUCCEEDED, job.error_message
    assert client.get("/api/v1/discovery/candidates").json()["count"] == 1


def test_all_sources_disabled_returns_actionable_waiting_state(client, monkeypatch):
    with SessionLocal() as db:
        discovery_store.upsert_channel(db, kind="SEARCH", provider="douyin", channel_id="disabled-search", enabled=False)
        db.commit()
    def no_browser(**kwargs):
        pytest.fail("来源全部停用时不得打开浏览器")
    monkeypatch.setattr(AgentBrowserBridge, "discover", no_browser)
    job_id = _submit(client)
    job = _run().get(job_id)
    assert job.status == JobStatus.WAITING_INPUT
    assert job.error_code == "SOURCE_UNAVAILABLE"
    assert "来源" in job.error_message


def test_slow_browser_batch_renews_lease_without_holding_database_write_lock(client, monkeypatch):
    from app.services.discovery.jobs import handle_discovery
    clock = ManualClock(datetime(2026, 12, 2, 12, 0))
    jobs = JobStore(SessionLocal, clock=clock, lease_seconds=1)
    renewed = threading.Event()
    real_heartbeat = jobs.heartbeat
    def observe_renewal(job_id, owner):
        accepted = real_heartbeat(job_id, owner)
        if accepted and clock.now().microsecond == 750000:
            renewed.set()
        return accepted
    monkeypatch.setattr(jobs, "heartbeat", observe_renewal)
    class SlowBridge(FixtureBridge):
        def run_probes(self, specs):
            clock.advance(0.75)
            assert renewed.wait(2), "浏览器等待期间心跳未续租，或被轮次写事务阻塞"
            clock.advance(0.75)
            return super().run_probes(specs)
    _bridge(monkeypatch, SlowBridge(default=SEARCH_BODY))
    job_id = _submit(client)
    JobWorker(jobs, {"discovery": handle_discovery}).run_pending("discovery")
    job = jobs.get(job_id)
    assert job.status == JobStatus.SUCCEEDED, job.error_message
    assert job.heartbeat_at == datetime(2026, 12, 2, 12, 0, 1, 500000)


def test_lost_lease_stops_before_persisting_results(client, monkeypatch):
    from app.services.discovery.jobs import handle_discovery
    clock = ManualClock(datetime(2026, 12, 2, 12, 0))
    jobs = JobStore(SessionLocal, clock=clock, lease_seconds=1)
    class LostLeaseBridge(FixtureBridge):
        def run_probes(self, specs):
            clock.advance(2)
            return super().run_probes(specs)
    _bridge(monkeypatch, LostLeaseBridge(default=SEARCH_BODY))
    job_id = _submit(client)
    assert jobs.claim(job_id, "old-worker")
    JobWorker(jobs, {"discovery": handle_discovery}).execute(job_id, "old-worker")
    assert jobs.get(job_id).status != JobStatus.SUCCEEDED
    assert client.get("/api/v1/discovery/candidates").json()["items"] == []
    assert client.get("/api/v1/discovery/rounds").json()["items"] == []


def test_interrupted_discovery_resumes_through_real_handler(client, monkeypatch):
    from app.services.discovery.jobs import handle_discovery
    clock = ManualClock(datetime(2026, 12, 2, 12, 0))
    jobs = JobStore(SessionLocal, clock=clock, lease_seconds=1)
    _bridge(monkeypatch, FixtureBridge(default=SEARCH_BODY))
    job_id = _submit(client)
    assert jobs.claim(job_id, "dead-worker")
    assert jobs.begin_stage(job_id, "dead-worker", "discovery", jobs.get(job_id).input_hash)
    clock.advance(2)
    worker = JobWorker(jobs, {"discovery": handle_discovery})
    worker.recover_on_startup()
    worker.run_pending("discovery")
    assert jobs.get(job_id).status == JobStatus.SUCCEEDED
    assert client.get("/api/v1/discovery/candidates").json()["count"] == 1
