"""P4 批次 5：执行循环的端到端验证 —— 真的起线程、真的走 lifespan。

本文件回答一个**别处回答不了**的问题：**作业中心到底会不会自己动？**

* `test_job_handlers.py` 验的是"handler 对不对"；
* `test_job_worker.py` 验的是"worker 机制对不对"；
* 两者都能在"**循环从未被启动**"的前提下全绿 —— 这正是 P1.3 到 P4 之间的真实状态：
  底座 22 条用例全绿、作业表永远空的、而界面显示"暂无任务"。

所以这里**显式打开循环**，并且**每一组都配一个对照组**。
对照组不是保险，是判据本身：把循环关掉作业就该停在 `QUEUED`。
没有对照组，"作业变成 SUCCEEDED"可能来自任何一条我没注意到的路径
（某个 fixture 顺手调了 `run_pending`、某个接口同步把活干了……），
那时这条测试证明的是"我没看错代码"，而不是"循环在工作"。

⚠️ 打桩点只到 `pipeline.run_breakdown`。真跑一次 A1 要 45s + FFmpeg/Whisper/VLM，
那是 `p4/scripts/p4_6_job_loop.py` 的活（进程级、不隔离模型）；
这里要测的是**调度**，不是链路的正确性 —— 混在一起会让
"循环没起来"和"模型今天不稳"变成同一个红。
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.database import SessionLocal, engine
from app.main import app
from app.services.multimodal import pipeline, source

from p22_fixtures import _ensure_schema, db_session  # noqa: F401

TABLES = ("job_artifacts", "job_stages", "jobs",
          "evidence_items", "breakdown_versions", "reference_videos")

# 一次"作业被循环捡起来并跑完"最多等多久。scan 间隔被 conftest 压到 1s，
# 所以 20s 是"远超需要"的余量：真到点只能说明循环没在跑。
DEADLINE = 20.0


@pytest.fixture(autouse=True)
def clean_tables():
    from app.services import job_runtime

    def wipe() -> None:
        with engine.begin() as conn:
            for t in TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

    wipe()
    import shutil

    for p in source.import_dir().glob("*"):
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    # 每个用例都从"全新的进程状态"开始：注册表是模块级的，
    # 上一个用例留下的 running=True 会让 `健康检查说在跑` 变成假绿。
    job_runtime.unregister()
    yield
    wipe()


@pytest.fixture
def fake_pipeline(monkeypatch):
    calls: list[dict] = []

    def fake(**kwargs):
        calls.append(kwargs)
        return {"breakdown_id": "bd-loop", "segments": 2, "evidence": 7,
                "status": "DONE"}

    monkeypatch.setattr(pipeline, "run_breakdown", fake)
    return calls


def _submit_breakdown(client, tmp_path) -> tuple[str, str]:
    """登记 → 投放媒体 → acquire → 提交拆解。返回 (reference_id, job_id)。"""
    vid = f"SYN-LOOP-{int(time.time() * 1000) % 10_000_000}"
    ref_id = client.post("/api/v1/references", json={
        "platform": "douyin", "platform_video_id": vid,
        "author_id": "auth-loop", "is_synthetic": True,
    }).json()["reference"]["id"]

    media = tmp_path / f"{vid}.mp4"
    media.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    source.place_media(vid, str(media))
    assert client.post(f"/api/v1/references/{ref_id}/acquire",
                       json={}).json()["state"] == "ACQUIRED"

    body = client.post(f"/api/v1/references/{ref_id}/breakdown",
                       json={"input_version": 1}).json()
    assert body["reused"] is False and body["job_id"], body
    return ref_id, body["job_id"]


def _wait_status(client, job_id: str, wanted: set[str], deadline: float = DEADLINE):
    """轮询作业状态，返回最后一个快照（已解开 API 的 `data` 信封）。"""
    last = None
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        body = client.get(f"/api/v1/jobs/{job_id}").json()
        assert body["ok"] is True, body
        last = body["data"]
        if last["status"] in wanted:
            return last
        time.sleep(0.2)
    return last


def _db_job(job_id: str) -> dict:
    """直接读库取状态（不信 API 的转述，用于交叉核对）。"""
    with engine.begin() as conn:
        row = conn.exec_driver_sql(
            "SELECT status, owner_token, payload_summary FROM jobs WHERE id = ?",
            (job_id,)).fetchone()
    return {"status": row[0], "owner_token": row[1], "payload_summary": row[2]}


# ================================================================== 对照组

def test_loop_off_leaves_job_queued(monkeypatch, tmp_path):
    """对照组：关掉循环，作业**必须**停在 QUEUED。

    这条同时是另外两条的判据：它证明"SUCCEEDED"不是我随手跑出来的。
    """
    monkeypatch.setenv("DCC_JOB_WORKER", "0")
    with TestClient(app) as client:
        ref_id, job_id = _submit_breakdown(client, tmp_path)

        time.sleep(3.0)   # 远超一个扫描周期（1s）：循环若在跑，早该被捡走
        assert _db_job(job_id)["status"] == "QUEUED"

        # 健康检查必须**如实**标红这一项，而不是"绿着但活干不了"
        health = client.get("/health").json()
        worker = next(c for c in health["checks"] if c["name"] == "job_worker")
        assert worker["ok"] is False
        assert worker["required"] is False, "循环没跑属于降级，不是不可用"
        assert "job_worker" in health["degraded"]
        assert "QUEUED" in worker["detail"]


# ================================================================== 正例

def test_loop_on_runs_submitted_job_to_success(monkeypatch, tmp_path, fake_pipeline):
    monkeypatch.setenv("DCC_JOB_WORKER", "1")
    with TestClient(app) as client:
        # 健康检查先如实说"在跑"，且带上真正注册的 handler 名单
        worker = next(c for c in client.get("/health").json()["checks"]
                      if c["name"] == "job_worker")
        assert worker["ok"] is True and "breakdown" in worker["detail"]

        ref_id, job_id = _submit_breakdown(client, tmp_path)
        job = _wait_status(client, job_id, {"SUCCEEDED", "FAILED",
                                            "WAITING_INPUT", "CANCELLED"})
        assert job["status"] == "SUCCEEDED", job
        assert fake_pipeline, "循环必须真的把链路跑了一次"

        # 自述从 API 出得来（前端就是靠它拿 breakdown_id 的，拿不到就只能反查最新一版）
        assert job["summary"]["result"]["breakdown_id"] == "bd-loop"
        assert job["summary"]["input"]["reference_id"] == ref_id
        # 落库的终态与 API 一致，且所有权已释放
        row = _db_job(job_id)
        assert row["status"] == "SUCCEEDED" and row["owner_token"] is None

        # 阶段产物为空是**有意**的：产物是数据库行，不是文件
        assert [s["stage_name"] for s in job["stages"]] == ["breakdown"]
        assert job["stages"][0]["status"] == "DONE"
        assert job["stages"][0]["artifacts"] == []
        # 进度必须**显式未知**，不许编一个百分比出来
        assert job["progress"]["kind"] == "unknown"


def test_loop_on_picks_up_job_created_before_loop_started(monkeypatch, tmp_path,
                                                          fake_pipeline):
    """先有作业、后起循环 ⇒ 循环也必须捡走（队列在库里，不在内存里）。"""
    monkeypatch.setenv("DCC_JOB_WORKER", "0")
    with TestClient(app) as client:
        _, job_id = _submit_breakdown(client, tmp_path)
        assert _db_job(job_id)["status"] == "QUEUED"

    # 换一个"进程"：同样的库，这回开着循环
    monkeypatch.setenv("DCC_JOB_WORKER", "1")
    with TestClient(app) as client:
        job = _wait_status(client, job_id, {"SUCCEEDED", "FAILED",
                                            "WAITING_INPUT", "CANCELLED"})
        assert job["status"] == "SUCCEEDED", job


# ================================================================== 崩在与恢复

def test_crash_then_restart_resumes_job(monkeypatch, tmp_path, fake_pipeline):
    """**这是补执行循环的唯一理由**，也是旧 `task_queue` 做不到的那件事。

    分三相，逐步把两件事分开：

    1. 提交后把作业改造成"上一个进程崩在拆解中途"（`RUNNING` + 租约过期）；
    2. **只恢复、不执行**（循环仍关着）⇒ 状态回到 `QUEUED` 但不动 ——
       "启动恢复"与"执行循环"是两件事，混在一起报就会把恢复说成闭环完成；
    3. 开着循环再起一次 ⇒ 接着跑完，且没有重复产出。
    """
    monkeypatch.setenv("DCC_JOB_WORKER", "0")
    with TestClient(app) as client:
        _, job_id = _submit_breakdown(client, tmp_path)

    # ---- 造一个"进程崩了"的现场：执行中 + 租约早过期 + 中断在拆解阶段
    past = datetime.now(timezone.utc) - timedelta(seconds=600)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE jobs SET status='RUNNING', owner_token='dead-process',"
            " active_stage='breakdown', heartbeat_at=?, lease_expires_at=?"
            " WHERE id=?", (past, past, job_id))
        conn.exec_driver_sql(
            "INSERT INTO job_stages (job_id, stage_name, input_hash, status,"
            " attempt, started_at) SELECT id, 'breakdown', input_hash, 'RUNNING',"
            " 1, ? FROM jobs WHERE id=?", (past, job_id))
    assert _db_job(job_id)["status"] == "RUNNING"

    # ---- 第二相：只恢复，不执行
    with TestClient(app) as client:
        time.sleep(1.5)
        # 恢复扫描是**无条件**跑的（不受开关影响）：这正是"崩了不会丢"的来源
        assert _db_job(job_id)["status"] == "QUEUED", "启动恢复必须把中断作业放回队列"
        assert _db_job(job_id)["owner_token"] is None
        time.sleep(2.0)
        assert _db_job(job_id)["status"] == "QUEUED", "循环关着 ⇒ 不许偷偷跑掉"
        assert fake_pipeline == [], "这一相不该执行链路：它测的是恢复，不是执行"

    # ---- 第三相：开着循环再起一次 ⇒ 接着跑完
    monkeypatch.setenv("DCC_JOB_WORKER", "1")
    with TestClient(app) as client:
        job = _wait_status(client, job_id, {"SUCCEEDED", "FAILED",
                                            "WAITING_INPUT", "CANCELLED"})
        assert job["status"] == "SUCCEEDED", job
        assert len(fake_pipeline) == 1, "恢复后只跑一次，不得重复执行"
        assert job["summary"]["result"]["breakdown_id"] == "bd-loop"
