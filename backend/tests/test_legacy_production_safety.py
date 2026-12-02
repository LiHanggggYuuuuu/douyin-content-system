"""Legacy writes obey current production eligibility; interrupted tasks fail visibly."""
import subprocess
import shutil
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import editing as editing_api, tasks as tasks_api
from app.database import Base, get_db
from app.models import Asset, AssetProduct, AssetShot, Task, Template, VideoOut
from app.services import asset_index, editing, task_queue
from app import config


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(editing_api, "SessionLocal", factory)
    monkeypatch.setattr(task_queue, "SessionLocal", factory)
    held = []

    class HeldExecutor:
        def submit(self, fn, *args):
            held.append((fn, args))

    monkeypatch.setattr(task_queue, "_executor", HeldExecutor())
    app = FastAPI()
    app.include_router(editing_api.router)
    app.include_router(tasks_api.router)

    def get_test_db():
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = get_test_db
    with factory() as db, TestClient(app) as client:
        template = Template(name="legal template", status="定型", target_duration=1.5,
                            structure=[{"start": "0-1.5s", "segment": "主体"}])
        db.add(template)
        db.commit()
        yield db, client, template, held, factory
    engine.dispose()


def asset(db, tmp_path, *, rights="self_shot", identity="CONFIRMED", shot_status="READY"):
    media = tmp_path / f"{uuid4().hex}.mp4"
    media.write_bytes(b"fixture")
    row = Asset(filename=media.name, file_path=str(media), status="ready",
                rights_scope=rights, duration=4, tags={})
    db.add(row)
    db.flush()
    if identity:
        db.add(AssetProduct(id=str(uuid4()), asset_id=row.id, variant_id="known-product",
                            identity_status=identity, confirmed_by="operator"))
    db.add(AssetShot(id=str(uuid4()), asset_id=row.id, start_ms=0, end_ms=4000,
                     source_duration_ms=4000, status=shot_status, variant_ids=["known-product"]))
    db.commit()
    return row


@pytest.mark.parametrize("kwargs,reason", [
    ({"rights": "reference"}, "reference"),
    ({"rights": None}, "用途"),
    ({"identity": "CANDIDATE"}, "身份"),
    ({"identity": None}, "身份"),
    ({"shot_status": "EXCLUDED"}, "区间"),
    ({"shot_status": "NEEDS_REVIEW"}, "质量"),
])
def test_http_compose_rejects_ready_assets_without_production_eligibility(env, tmp_path, kwargs, reason):
    db, client, template, held, _ = env
    asset(db, tmp_path, **kwargs)
    response = client.post("/api/editing/compose", json={"template_id": template.id})
    assert response.status_code == 400
    assert reason in response.json()["detail"]
    assert db.query(Task).count() == 0


def test_queued_compose_rechecks_rights_before_rendering(env, tmp_path):
    db, client, template, held, _ = env
    source = asset(db, tmp_path)
    response = client.post("/api/editing/compose", json={"template_id": template.id})
    assert response.status_code == 200
    source.rights_scope = "reference"
    db.commit()
    task_id = response.json()["data"]["task_id"]
    fn, args = held.pop()
    fn(*args)
    task = client.get(f"/api/tasks/{task_id}").json()["data"]
    assert task["status"] == "失败"
    assert "reference" in task["error"]
    assert task["result"]["retry"]["template_id"] == template.id
    assert db.query(VideoOut).count() == 0


@pytest.mark.parametrize("change,reason", [("rights", "reference"), ("template", "模板"),
                                            ("count", "上限"), ("shot", "区间")])
def test_retry_revalidates_all_first_submission_gates(env, tmp_path, change, reason):
    db, client, template, held, _ = env
    source = asset(db, tmp_path)
    task = Task(task_type="compose", status="失败", result={"retry": {"template_id": template.id}})
    db.add(task)
    if change == "rights":
        source.rights_scope = "reference"
    elif change == "template":
        template.status = "淘汰"
    elif change == "shot":
        db.query(AssetShot).filter_by(asset_id=source.id).one().status = "EXCLUDED"
    else:
        db.add_all([VideoOut(template_id=template.id, status="待微调") for _ in range(20)])
    db.commit()
    response = client.post(f"/api/tasks/{task.id}/retry")
    assert response.status_code == 400
    assert reason in response.json()["detail"]
    assert db.query(Task).count() == 1


def test_direct_compose_cannot_bypass_asset_gate(env, tmp_path):
    db, _, template, _, _ = env
    source = asset(db, tmp_path, rights="reference")
    with pytest.raises(asset_index.AssetIndexError, match="reference"):
        editing.compose(template, [source], db=db, add_subtitle=False, beat_sync=False)
    assert db.query(VideoOut).count() == 0


def test_compose_render_failure_reaches_task_boundary_and_cleans_workdir(env, tmp_path, monkeypatch):
    db, _, template, _, _ = env
    source = asset(db, tmp_path)
    out_dir = tmp_path / "outs"
    out_dir.mkdir()
    monkeypatch.setattr(editing, "_OUT_DIR", out_dir)
    # Eligibility is real; the deliberately unreadable input makes FFmpeg fail.
    with pytest.raises(RuntimeError, match="转码失败"):
        editing.compose(template, [source], db=db, add_subtitle=False, beat_sync=False)
    assert list(out_dir.iterdir()) == []
    assert db.query(VideoOut).count() == 0


@pytest.mark.parametrize("start_ms,end_ms,want_start,want_duration", [
    (2000, 4000, 2, 1.5), (2001, 2667, 2.001, 0.666),
])
def test_compose_uses_ready_shot_bounds_from_mixed_pool(env, tmp_path, monkeypatch,
                                                       start_ms, end_ms, want_start, want_duration):
    db, _, template, _, _ = env
    illegal = asset(db, tmp_path, rights="reference")
    source = asset(db, tmp_path)
    excluded = db.query(AssetShot).filter_by(asset_id=source.id).one()
    excluded.end_ms = start_ms
    excluded.status = "EXCLUDED"
    ready_id = str(uuid4())
    db.add(AssetShot(id=ready_id, asset_id=source.id, start_ms=start_ms, end_ms=end_ms,
                     source_duration_ms=4000, status="READY"))
    db.commit()
    subprocess.run([config.FFMPEG_BIN, "-y", "-f", "lavfi", "-i",
                    "testsrc2=s=180x320:r=30:d=4", "-c:v", "libx264", source.file_path],
                   check=True, capture_output=True)
    shutil.copyfile(source.file_path, illegal.file_path)
    out_dir = tmp_path / "outs"
    out_dir.mkdir()
    monkeypatch.setattr(editing, "_OUT_DIR", out_dir)
    result = editing.compose(template, [illegal, source], db=db, add_subtitle=False, beat_sync=False)
    assert result["ok"] is True
    assert result["segments"][0]["asset_id"] == source.id
    assert result["segments"][0]["start_ts"] == want_start
    assert result["segments"][0]["duration"] == want_duration
    assert result["segments"][0]["shot_id"] == ready_id
    stored = db.get(VideoOut, result["video_out_id"])
    assert stored.segments[0]["shot_id"] == ready_id
    assert stored.asset_ids == [source.id]


def output(db, template, source, **segment_changes):
    segment = {"segment": "主体", "asset_id": source.id, "file": source.file_path,
               "start_ts": 0, "duration": 1.5}
    segment.update(segment_changes)
    row = VideoOut(template_id=template.id, asset_ids=[source.id], status="待微调",
                   segments=[segment])
    db.add(row)
    db.commit()
    return row


@pytest.mark.parametrize("change,reason", [("rights", "reference"), ("identity", "身份"),
                                           ("excluded", "排除"), ("file", "文件"),
                                           ("range", "区间"), ("missing_asset", "素材")])
def test_legacy_draft_validates_current_segment_sources(env, tmp_path, monkeypatch, change, reason):
    db, client, template, _, _ = env
    source = asset(db, tmp_path)
    changes = {"file": str(tmp_path / "other.mp4")} if change == "file" else {}
    if change == "range":
        changes = {"start_ts": 3.5, "duration": 2}
    if change == "missing_asset":
        changes = {"asset_id": None}
    video = output(db, template, source, **changes)
    if change == "rights":
        source.rights_scope = "reference"
    elif change == "identity":
        db.query(AssetProduct).filter_by(asset_id=source.id).one().identity_status = "CANDIDATE"
    elif change == "excluded":
        db.query(AssetShot).filter_by(asset_id=source.id).one().status = "EXCLUDED"
    db.commit()
    # The library writes files; isolate that boundary while exercising the actual HTTP gate.
    monkeypatch.setattr(editing_api.draft_builder, "build_draft",
                        lambda *args, **kwargs: {"ok": True, "draft_dir": str(tmp_path / "draft")})
    response = client.post(f"/api/editing/{video.id}/draft")
    assert response.status_code == 400
    assert reason in response.json()["detail"]
    db.refresh(video)
    assert video.draft_path is None
    assert client.get("/api/editing/outs").status_code == 200


def test_legacy_draft_rechecks_rights_after_library_write(env, tmp_path, monkeypatch):
    db, client, template, _, factory = env
    source = asset(db, tmp_path)
    video = output(db, template, source)

    def write_draft(*args, **kwargs):
        with factory() as other:
            other.get(Asset, source.id).rights_scope = "reference"
            other.commit()
        return {"ok": True, "draft_dir": str(tmp_path / "draft")}

    monkeypatch.setattr(editing_api.draft_builder, "build_draft", write_draft)
    response = client.post(f"/api/editing/{video.id}/draft")
    assert response.status_code == 400
    assert "reference" in response.json()["detail"]
    db.refresh(video)
    assert video.draft_path is None


def test_history_exposes_original_plan_and_draft_path(env):
    db, client, template, _, _ = env
    video = VideoOut(template_id=template.id, status="待微调", plan_id="original-plan",
                     draft_path="saved-draft")
    db.add(video)
    db.commit()
    item = client.get("/api/editing/outs").json()["data"]["items"][0]
    assert item["plan_id"] == "original-plan"
    assert item["draft_path"] == "saved-draft"


def test_recovery_fails_only_interrupted_tasks_and_preserves_retry(env):
    db, client, template, held, factory = env
    retry = {"template_id": template.id, "add_subtitle": False, "beat_sync": False}
    rows = [Task(task_type="compose", status=status, progress=37,
                 result={"retry": retry, "partial": "keep"})
            for status in ("排队", "执行中", "成功", "失败")]
    db.add_all(rows)
    db.commit()
    assert task_queue.recover_interrupted() == 2
    assert task_queue.recover_interrupted() == 0
    db.expire_all()
    for row in rows[:2]:
        task = client.get(f"/api/tasks/{row.id}").json()["data"]
        assert task["status"] == "失败"
        assert "中断" in task["error"]
        assert task["result"] == {"retry": retry, "partial": "keep"}
    assert rows[2].status == "成功"
    assert rows[3].status == "失败"
    assert held == []


def test_recovered_task_is_explicitly_retryable(env, tmp_path):
    db, client, template, held, _ = env
    asset(db, tmp_path)
    old = Task(task_type="compose", status="执行中", result={"retry": {"template_id": template.id}})
    db.add(old)
    db.commit()
    task_queue.recover_interrupted()
    response = client.post(f"/api/tasks/{old.id}/retry")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["retried_from"] == old.id
    assert data["task_id"] != old.id
    assert client.get(f"/api/tasks/{old.id}").json()["data"]["status"] == "失败"
    assert len(held) == 1
