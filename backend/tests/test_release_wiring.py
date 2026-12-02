"""Release wiring exercises the application's actual startup and handler registry."""
from fastapi.testclient import TestClient

from app.main import app
from app.database import SessionLocal
from app.models import Task
from app.services.discovery.bridge import AgentBrowserBridge, FixtureBridge, DOUYIN_ENDPOINTS
from app.services.job_store import JobStatus, JobStore
from p22_fixtures import _ensure_schema  # noqa: F401


def test_startup_exposes_interrupted_legacy_task_as_retryable():
    with SessionLocal() as db:
        task = Task(task_type="compose", status="执行中", progress=10,
                    result={"retry": {"template_id": -1}})
        db.add(task)
        db.commit()
        task_id = task.id
    try:
        with TestClient(app) as client:
            body = client.get(f"/api/tasks/{task_id}").json()["data"]
            assert body["status"] == "失败"
            assert body["result"]["retry"] == {"template_id": -1}
            assert "重启" in body["error"]
    finally:
        with SessionLocal() as db:
            db.query(Task).filter(Task.id == task_id).delete()
            db.commit()


def test_production_registry_executes_submitted_discovery_job(monkeypatch):
    bridge = FixtureBridge(responses={DOUYIN_ENDPOINTS["search"]: {"status_code": 0, "data": [
        {"aweme_info": {"aweme_id": "release-wiring-video", "desc": "接线测试", "author": {"sec_uid": "author"},
                        "statistics": {"digg_count": 12}, "video": {"duration": 12000}}}
    ]}})
    monkeypatch.setattr(AgentBrowserBridge, "discover", lambda **kwargs: bridge)
    with TestClient(app) as client:
        response = client.post("/api/v1/discovery/rounds", json={"product_names": ["独立接线测试"], "max_queries": 1})
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        app.state.job_worker.run_pending("discovery")
        job = JobStore(SessionLocal).get(job_id)
        assert job.status == JobStatus.SUCCEEDED, job.error_message
        assert job.payload_summary["result"]["round_id"]
