"""P4 批次 5 单测：**真正的** breakdown handler（`app/services/job_handlers.py`）。

与 `test_job_worker.py` 的分工要说清楚，否则两个文件看着像重复：

* `test_job_worker.py` 用**假 handler**，证明的是"worker 机制对不对"；
* 本文件用**真 handler**，证明的是"我们真的把它接上去了，而且四种坏情况
  各走各的分支、成功路径真的留下了痕迹"。

两件事会红在不同地方。混在一起时，"handler 没接线"会被"worker 机制全绿"盖住 ——
这正是 P1.3 到 P4 之间实际发生过的情况（底座 22 条用例全绿，循环却从未启动）。

⚠️ 打桩点只到 `pipeline.run_breakdown`（真跑一次 A1 要 45s，且要 FFmpeg/Whisper/VLM）。
**不打桩** `JobWorker.execute` / `run_pending`：覆盖那两处会绕过认领、租约、
阶段提交、失败分类 —— 而它们正是本文件要验的东西，断言会变成空跑。
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.database import SessionLocal, engine
from app.services.clock import ManualClock
from app.services.job_handlers import (
    BREAKDOWN_STAGE,
    build_handlers,
    handle_analysis,
    handle_breakdown,
    registered_types,
)
from app.services.job_store import (
    LEASE_SECONDS,
    STAGE_DONE,
    JobStatus,
    JobStore,
)
from app.services.job_worker import SIDE_EFFECT_STAGES, JobWorker
from app.services.multimodal import pipeline, source
from app.services.multimodal import store as mm_store

from p22_fixtures import _ensure_schema, db_session  # noqa: F401

START = datetime(2026, 10, 2, 12, 0, 0)

# 打桩不动 schema；这里清的是"被 handler 碰过的表 + 作业三表"
TABLES = ("job_artifacts", "job_stages", "jobs",
          "evidence_items", "breakdown_versions", "reference_videos")


@pytest.fixture(autouse=True)
def clean_tables():
    def wipe() -> None:
        with engine.begin() as conn:
            for t in TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

    wipe()
    import shutil

    for p in source.import_dir().glob("*"):
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    yield
    wipe()


@pytest.fixture
def store() -> JobStore:
    """带手拨时钟的 store。

    用 `ManualClock` 而不是真实时间：租约过期是"崩溃"这件事的核心，
    靠 sleep 120s 等它过期既不现实也会让用例变成随机红。
    """
    return JobStore(SessionLocal, clock=ManualClock(START))


@pytest.fixture
def pipeline_calls(monkeypatch):
    """替换 pipeline.run_breakdown，记录每次调用参数。"""
    calls: list[dict] = []

    def fake(**kwargs):
        calls.append(kwargs)
        return {"breakdown_id": "bd-stub", "segments": 3, "evidence": 12,
                "status": "DONE"}

    monkeypatch.setattr(pipeline, "run_breakdown", fake)
    return calls


def _seed_reference(*, media_path=None, sha="a" * 64, vid="SYN-H1") -> str:
    with SessionLocal() as db:
        row = mm_store.ensure_reference(
            db, platform="douyin", platform_video_id=vid, title=f"夹具 {vid}",
            author_id="auth-A", media_path=media_path, media_sha256=sha,
            is_synthetic=True)
        db.commit()
        return row.id


def _run(store: JobStore, payload: dict):
    """建作业 → 用真 handler 跑一次 → 返回 (job_id, 作业视图)。"""
    job_id = store.create("breakdown", payload)
    JobWorker(store, build_handlers()).run_pending("breakdown")
    return job_id, store.get(job_id)


# ================================================================== 接线本身

def test_registry_pins_the_real_handler():
    """接线本身就是被测对象：改个名字、少注册一项，这里必须红。

    ⚠️ **新增作业类型时必须显式改这里**（P8.1 加了 ``analysis``）。这不是"用例太脆"，
    正是它该干的事：注册表是**契约面**，多一项/少一项都会改变哪些 payload 会被
    ``SCHEMA_MISMATCH`` 挡在 ``WAITING_INPUT``，属于接线变更，必须有人为它负责。
    """
    from app.services.discovery.jobs import handle_discovery
    assert build_handlers() == {"breakdown": handle_breakdown,
                                "analysis": handle_analysis,
                                "discovery": handle_discovery}
    assert registered_types() == ["analysis", "breakdown", "discovery"]


def test_breakdown_stage_is_resumable_not_side_effect():
    """拆解阶段**不得**落进副作用阶段。

    落了就变成"崩溃后必须人工核对"，而拆解只读媒体、只写本库，
    重跑是安全的 —— 这一条直接决定 T04"重启后作业能自己接着跑完"成不成立。
    """
    assert BREAKDOWN_STAGE not in SIDE_EFFECT_STAGES


# ================================================================== 四种坏情况

def test_missing_reference_id_is_schema_mismatch(store, pipeline_calls):
    """作业不知道要拆谁 ⇒ 调用方问题，不是可重试故障。

    ⚠️ 只断言错误码不够：worker 在"**没有注册 handler**"时用的也是
    `SCHEMA_MISMATCH`。两个原因共用一个码 ⇒ 判据必须下沉到消息，
    否则"handler 没接线"会让这条用例**绿着**（实测过：注入空 handler 时它确实绿）。
    """
    _, job = _run(store, {})
    assert pipeline_calls == [], "参数不全就不该开始跑链路"
    assert job.status == JobStatus.WAITING_INPUT
    assert job.error_code == "SCHEMA_MISMATCH"
    assert "未注册" not in job.error_message, "这条必须由 handler 判出，不是 worker 的兜底"
    assert "reference_id" in job.error_message


def test_unknown_reference_is_schema_mismatch(store, pipeline_calls):
    _, job = _run(store, {"reference_id": "no-such-ref"})
    assert pipeline_calls == []
    assert job.status == JobStatus.WAITING_INPUT
    assert job.error_code == "SCHEMA_MISMATCH"
    assert "未注册" not in job.error_message
    assert "参考视频不存在" in job.error_message


def test_media_moved_away_is_media_missing_and_not_retried(store, pipeline_calls, tmp_path):
    """文件曾经在、后来被移走 —— 重试一百次也不会变好，必须交人工。"""
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    ref_id = _seed_reference(media_path=str(f))
    f.unlink()

    _, job = _run(store, {"reference_id": ref_id})
    assert pipeline_calls == []
    assert job.error_code == "MEDIA_MISSING"
    assert job.status == JobStatus.WAITING_INPUT, "MEDIA_MISSING 不可自动重试"


def test_media_hash_is_recomputed_when_missing_in_db(store, pipeline_calls, tmp_path):
    """库里没有指纹时按文件现算，而不是把 None 带进链路（未知记 null ≠ 记 0）。"""
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"payload-for-hash")
    ref_id = _seed_reference(media_path=str(f), sha=None)

    _, job = _run(store, {"reference_id": ref_id})
    assert job.status == JobStatus.SUCCEEDED
    assert pipeline_calls[0]["media_sha256"] == source.sha256_of(f)


# ================================================================== 成功路径

def test_happy_path_commits_stage_and_records_summary(store, pipeline_calls, tmp_path):
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"x")
    ref_id = _seed_reference(media_path=str(f), sha="b" * 64)

    job_id, job = _run(store, {
        "reference_id": ref_id, "input_version": 2,
        "spoken_overrides": {"0": "改后的口播"}, "with_vision": False,
    })

    assert job.status == JobStatus.SUCCEEDED

    # 阶段登记了，但**没有产物文件**：`artifacts=[]` 表达"完成了、不产出文件"。
    # 它必须与"压根没跑"区分得开 —— 否则"没产出文件"会被读成"没执行"。
    stages = store.stages(job_id)
    assert [s.stage_name for s in stages] == [BREAKDOWN_STAGE]
    assert stages[0].status == STAGE_DONE
    assert store.stage_artifacts(job_id, BREAKDOWN_STAGE, job.input_hash) == []

    # 自述：作业真正的产物是数据库行，没有它界面只能靠"反查最新一版"猜是哪一版
    assert job.payload_summary["result"]["breakdown_id"] == "bd-stub"
    assert job.payload_summary["input"]["spoken_override_count"] == 1
    assert job.payload_summary["input"]["with_vision"] is False

    # 传给链路的参数：路径与指纹**从库里现取**，覆盖项的键必须还原成 int
    # （JSON 往返会把 int 键变成字符串；不还原就会静默丢掉全部人工修正）
    kw = pipeline_calls[0]
    assert kw["reference_id"] == ref_id
    assert kw["media_path"] == str(f)
    assert kw["media_sha256"] == "b" * 64
    assert kw["input_version"] == 2
    assert kw["with_vision"] is False
    assert kw["spoken_overrides"] == {0: "改后的口播"}
    assert callable(kw["on_progress"])


def test_input_version_defaults_to_one(store, pipeline_calls, tmp_path):
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"x")
    ref_id = _seed_reference(media_path=str(f))

    _, job = _run(store, {"reference_id": ref_id, "with_vision": True})
    assert job.status == JobStatus.SUCCEEDED
    assert pipeline_calls[0]["input_version"] == 1
    assert pipeline_calls[0]["spoken_overrides"] == {}


# ================================================================== 失去所有权

def test_lost_lease_is_not_marked_succeeded(store, monkeypatch, tmp_path):
    """租约被监督者收走后，handler 必须立刻停手，且**不得留下自述**。

    旧 worker 的部分结论会被新进程的完整结论覆盖 —— 那是最难查的一类脏数据：
    状态、阶段、自述指向三个不同的执行者。
    """
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"x")
    ref_id = _seed_reference(media_path=str(f), sha="c" * 64)

    def fake(**kwargs):
        store.clock.advance(LEASE_SECONDS + 1)   # 租约过期
        store.reap_expired()                     # 模拟监督者收割
        kwargs["on_progress"](50, "注入：跑到一半租约没了")  # → 抛出 WorkerLost
        raise AssertionError("on_progress 必须抛 WorkerLost 让 handler 停手")

    monkeypatch.setattr(pipeline, "run_breakdown", fake)
    job_id, job = _run(store, {"reference_id": ref_id})

    assert job.status != JobStatus.SUCCEEDED, "失去所有权还判成功 = 假成功"
    assert job.status == JobStatus.INTERRUPTED
    assert job.payload_summary is None, "失去所有权的旧 worker 不得写自述"
    assert store.stage_artifacts(job_id, BREAKDOWN_STAGE, job.input_hash) == []


def test_interrupted_breakdown_is_resumed(store, pipeline_calls, tmp_path):
    """中断 → 启动恢复 → 自动跑完。这是 handler 层对 T04 的证明。"""
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"x")
    ref_id = _seed_reference(media_path=str(f), sha="d" * 64)

    job_id = store.create("breakdown", {"reference_id": ref_id})
    store.claim(job_id, "dead-worker")
    store.begin_stage(job_id, "dead-worker", BREAKDOWN_STAGE,
                      store.get(job_id).input_hash)
    store.clock.advance(LEASE_SECONDS + 1)

    worker = JobWorker(store, build_handlers())
    outcome = worker.recover_on_startup()
    assert outcome["reaped"] == [job_id]
    assert outcome["requeued"] == [job_id], "拆解不是副作用阶段 ⇒ 必须自动重排"
    assert store.get(job_id).status == JobStatus.QUEUED

    worker.run_pending("breakdown")
    assert store.get(job_id).status == JobStatus.SUCCEEDED
    assert store.get(job_id).payload_summary["result"]["breakdown_id"] == "bd-stub"
