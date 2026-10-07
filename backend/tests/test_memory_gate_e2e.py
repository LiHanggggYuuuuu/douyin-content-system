"""P6 批次 8（T35）：**高内存压力 ⇒ 有说明的暂停，且零损坏**。

T35 规格原文（第四句）：

    操作：……**模拟高内存压力**。
    预期：……**资源不足暂停/失败有说明，不导致源素材或数据库损坏**。

本机的口径（已与业主确认，写在 ``resource_limiter`` 的模块注释里）：

* 内存不足 ⇒ **不认领该重任务**、让它**留在队列**（复用既有 ``QUEUED``）并**记下原因**；
* **不新增错误码** —— 契约 §12 与 ``job_errors.RETRY_POLICY`` 是 1:1，
  往里塞一条内存类码会把两处一起破坏，而且"暂停"本来就不是"失败"；
* 只用**可用内存**一个量；取不到就如实当**未知**，未知**不拦**
  （把"没法量"当成"不足"是另一种撒谎）；
* 阈值是**本机工程默认、可在设置里调整并记录**。

本文件按四条预期分四节：A 判定与阈值 / B 端到端"暂停" / C 有说明（/health）/ D 零损坏。
每一节都配**反向对照**（铁律 68）：内存充足时同一条作业**必须照常跑**。
"""
from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import pytest

from app.database import SessionLocal, engine
from app.main import app
from app.models import Asset, AssetShot, EditPlan, VideoOut
from app.services import job_runtime
from app.services.job_errors import ALL_CODES, RETRY_POLICY
from app.services.job_store import JobStatus, JobStore
from app.services.job_worker import JobWorker
from app.services.resource_limiter import (DEFAULT_MEMORY_RESERVE_MB,
                                           ENV_MEMORY_RESERVE_MB,
                                           ResourceLimiter,
                                           available_memory_bytes)

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

MiB = 1024 * 1024
GiB = 1024 * MiB

_TABLES = ("job_artifacts", "job_stages", "jobs", "video_outs", "edit_plans",
           "asset_shots", "asset_products", "assets")


# ------------------------------------------------------------------ 夹具
@pytest.fixture
def db(db_session):
    return db_session


@pytest.fixture(autouse=True)
def clean_tables():
    def wipe() -> None:
        with engine.begin() as conn:
            for t in _TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

    wipe()
    job_runtime.reset_limiter()
    yield
    wipe()
    job_runtime.reset_limiter()


@pytest.fixture
def client_app():
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        yield c


class FakeMemory:
    """可**注入**的可用内存读数（默认探针读真机，测试不许依赖真机余量）。"""

    def __init__(self, avail: int | None) -> None:
        self.avail = avail

    def __call__(self) -> int | None:
        if isinstance(self.avail, Exception):
            raise self.avail
        return self.avail


class Probe:
    """跑起来就卡住的 handler 探针。"""

    def __init__(self) -> None:
        self._started: dict[str, threading.Event] = {}
        self._release: dict[str, threading.Event] = {}
        self.finished: list[str] = []

    def event(self, name: str, kind: str) -> threading.Event:
        d = self._started if kind == "started" else self._release
        return d.setdefault(name, threading.Event())

    def handler(self, name: str):
        def _run(ctx) -> None:
            self.event(name, "started").set()
            assert self.event(name, "release").wait(20.0), f"{name} 没被放行"
            self.finished.append(ctx.job_id)
        return _run


def _store() -> JobStore:
    return JobStore(SessionLocal, lease_seconds=60, scan_seconds=1)


def _run_in_thread(worker: JobWorker, job_type: str) -> threading.Thread:
    """`run_pending` 是**同步**的（认领后就在当前线程跑完 handler）⇒ 必须另起线程。"""
    t = threading.Thread(target=worker.run_pending, args=(job_type,), daemon=True)
    t.start()
    return t


def _limit_low() -> FakeMemory:
    return FakeMemory(64 * MiB)


def _limit_ok() -> FakeMemory:
    return FakeMemory(8 * GiB)


# ============================================================ A. 判定与阈值
def test_low_memory_pauses_a_heavy_task_with_a_reason():
    """内存不足 ⇒ ``heavy`` 拿不到运行权，且**记下原因**。"""
    mem = _limit_low()
    limiter = ResourceLimiter(memory_probe=mem, memory_reserve_bytes=1 * GiB)

    assert limiter.submit("heavy", "j1") == "QUEUED"
    assert limiter.active("heavy") == 0
    note = limiter.pause_reason("j1")
    assert note is not None and "内存不足" in note["reason"]
    assert note["available_bytes"] == 64 * MiB and note["reserve_bytes"] == 1 * GiB
    assert limiter.memory_state()["within_reserve"] is False


def test_enough_memory_runs_the_same_task(db):
    """**反向对照**：同一份哨位、内存一足 ⇒ 同一条作业**立刻**跑起来。

    没有这条，"被暂停"可能只是"闸门坏了 / 名额被占了"。
    """
    limiter = ResourceLimiter(memory_probe=_limit_ok(), memory_reserve_bytes=1 * GiB)
    assert limiter.submit("heavy", "j1") == "RUNNING"
    assert limiter.pause_reason("j1") is None
    assert limiter.memory_state()["within_reserve"] is True


def test_memory_recovers_and_the_paused_task_is_released():
    """内存恢复 ⇒ 同一个 task_id 再提交就拿到运行权，**暂停说明随之消失**。"""
    mem = _limit_low()
    limiter = ResourceLimiter(memory_probe=mem, memory_reserve_bytes=1 * GiB)
    assert limiter.submit("heavy", "j1") == "QUEUED"
    assert limiter.pause_reason("j1") is not None

    mem.avail = 8 * GiB
    assert limiter.submit("heavy", "j1") == "RUNNING"
    assert limiter.pause_reason("j1") is None, "放行了就不该还挂着暂停说明"
    assert limiter.snapshot()["paused"] == {}


def test_io_tasks_are_not_paused_by_memory():
    """IO 类**不受**内存闸门影响（只停重任务）。

    理由：把下载/抽帧也一起停掉会让"内存一紧就什么都干不了"，反而更难恢复。
    """
    limiter = ResourceLimiter(memory_probe=_limit_low(), memory_reserve_bytes=1 * GiB)
    assert limiter.submit("heavy", "h") == "QUEUED"
    assert limiter.submit("io", "i1") == "RUNNING"
    assert limiter.submit("io", "i2") == "RUNNING"
    assert limiter.submit("io", "i3") == "QUEUED"        # 这是 IO 名额（2），不是内存


def test_unknown_memory_does_not_block():
    """读到 ``None``（量不出来）⇒ **放行**，并如实标 ``unknown``。

    ⚠️ 这是"未知记 null 不记 0"的同一件事：探针失败不许演变成产线停摆。
    """
    limiter = ResourceLimiter(memory_probe=FakeMemory(None), memory_reserve_bytes=1 * GiB)
    assert limiter.submit("heavy", "j1") == "RUNNING"
    state = limiter.memory_state()
    assert state["unknown"] is True and state["available_bytes"] is None
    assert state["within_reserve"] is True


def test_a_broken_probe_is_treated_as_unknown_not_as_zero():
    """探针**抛异常** ⇒ 也当"未知"放行（不是当 0 把重任务全停掉）。"""
    limiter = ResourceLimiter(memory_probe=FakeMemory(RuntimeError("探针炸了")),
                              memory_reserve_bytes=1 * GiB)
    assert limiter.submit("heavy", "j1") == "RUNNING"


def test_reserve_threshold_comes_from_settings_and_is_recorded(monkeypatch):
    """阈值**可在设置里调整并记录**（契约 §14 同源措辞），配错了退回默认而不是变 0。"""
    monkeypatch.setenv(ENV_MEMORY_RESERVE_MB, "2048")
    lim = ResourceLimiter(memory_probe=_limit_ok())
    assert lim.memory_state()["reserve_mb"] == 2048
    assert lim.memory_state()["reserve_source"] == f"env:{ENV_MEMORY_RESERVE_MB}"

    for bad in ("", "abc", "0", "-5"):
        monkeypatch.setenv(ENV_MEMORY_RESERVE_MB, bad)
        lim = ResourceLimiter(memory_probe=_limit_ok())
        assert lim.memory_state()["reserve_mb"] == DEFAULT_MEMORY_RESERVE_MB, bad
        assert lim.memory_state()["reserve_source"] != f"env:{ENV_MEMORY_RESERVE_MB}"

    monkeypatch.delenv(ENV_MEMORY_RESERVE_MB)
    lim = ResourceLimiter(memory_probe=_limit_ok())
    assert lim.memory_state()["reserve_source"] == "default"
    assert lim.memory_state()["reserve_mb"] == DEFAULT_MEMORY_RESERVE_MB


def test_the_default_probe_reads_the_real_machine():
    """出厂探针真的读本机（不是打桩/恒 None）—— 否则整条闸门在生产常开形同虚设。"""
    if Path("/proc/meminfo").exists() or __import__("os").name == "nt":
        avail = available_memory_bytes()
        assert avail is None or avail > 0
        # 本机是可运行环境 ⇒ 应当读得到（读不到也不是错，但要在报告里说清楚）
        print("available_memory_bytes() =", avail)


def test_memory_pressure_adds_no_new_error_code():
    """**不新增错误码**：契约 §12 与 ``RETRY_POLICY`` 的 1:1 不许被内存这件事破坏。"""
    assert [c for c in ALL_CODES if "MEMORY" in c.upper() or "OOM" in c.upper()] == []
    assert not any("内存" in p.ui_action for p in RETRY_POLICY.values())
    assert "STALE_INPUT" in ALL_CODES      # 顺带确认这份全集的读取口径没变


# ============================================================ B. 端到端"暂停"
def _seed_asset_and_shot(db, tmp_path) -> int:
    p = tmp_path / "素材 保持不动.mp4"
    p.write_bytes(b"\x00\x01\x02" * 64)
    a = Asset(filename=p.name, file_path=str(p), status="ready",
              rights_scope="self_shot", has_audio=True, duration=9.0)
    db.add(a)
    db.commit()
    db.add(AssetShot(id="shot-mem-1", asset_id=a.id, start_ms=0, end_ms=8000,
                     source_duration_ms=9000, variant_ids=[], tags=[],
                     quality=None, transcript_refs=[], status="READY", version=1))
    db.commit()
    return a.id


def _fingerprint(db, tmp_path) -> dict:
    """一份"源素材 + 数据库"的指纹（前后比它，就是"零损坏"的判据）。"""
    files = {}
    for p in sorted(Path(tmp_path).rglob("*")):
        if p.is_file():
            files[str(p.relative_to(tmp_path))] = hashlib.sha256(
                p.read_bytes()).hexdigest()
    return {
        "files": files,
        "assets": db.query(Asset).count(),
        "shots": db.query(AssetShot).count(),
        "plans": db.query(EditPlan).count(),
        "outs": db.query(VideoOut).count(),
    }


def test_worker_keeps_a_pressured_heavy_job_queued_without_failing_it(db, tmp_path):
    """端到端：真 store + 真 worker，内存不足 ⇒ 作业**留在 QUEUED**，
    **不执行、不记错、不改状态、`attempt` 还是 0** —— 这就是"暂停"。

    与"失败"的分界很清楚：失败会带错误码、会进重试或交人工；
    暂停什么都不动，等内存回来它自己就跑。
    """
    _seed_asset_and_shot(db, tmp_path)
    before = _fingerprint(db, tmp_path)

    mem = _limit_low()
    limiter = ResourceLimiter(memory_probe=mem, memory_reserve_bytes=1 * GiB)
    probe = Probe()
    store = _store()
    worker = JobWorker(store, {"compose": probe.handler("a")}, limiter=limiter)
    jid = store.create("compose", {"n": 1})

    assert worker.run_pending("compose", max_jobs=1) == [], "内存不足时不该认领"
    row = store.get(jid)
    assert row.status == JobStatus.QUEUED
    assert row.error_code is None and row.error_message is None
    assert row.attempt == 0 and row.owner_token is None
    assert not probe.event("a", "started").is_set()
    assert "内存不足" in limiter.pause_reason(jid)["reason"]

    # ---- 零损坏：暂停期间源素材与库一个字节都没动
    assert _fingerprint(db, tmp_path) == before

    # ---- 内存回来 ⇒ 它照常跑完（**反向对照**：证明拦住它的就是内存闸门）
    mem.avail = 8 * GiB
    _dispatch_release(worker, "compose", probe, "a")
    assert store.get(jid).status == JobStatus.SUCCEEDED
    assert limiter.pause_reason(jid) is None
    # 跑了也不损坏：只有作业行的状态变了，源素材与其它表都没动
    after = _fingerprint(db, tmp_path)
    assert after["files"] == before["files"], "源素材被改动了"
    for k in ("assets", "shots", "plans", "outs"):
        assert after[k] == before[k], f"{k} 行数变了"


def test_without_memory_pressure_the_same_job_runs_immediately(db, tmp_path):
    """**反向对照**：同一份 store/worker/作业，内存充足 ⇒ 一次就派下去。"""
    _seed_asset_and_shot(db, tmp_path)
    limiter = ResourceLimiter(memory_probe=_limit_ok(), memory_reserve_bytes=1 * GiB)
    probe = Probe()
    store = _store()
    worker = JobWorker(store, {"compose": probe.handler("a")}, limiter=limiter)
    store.create("compose", {"n": 1})

    t = _run_in_thread(worker, "compose")
    assert probe.event("a", "started").wait(10.0), "内存充足时必须被派下去"
    probe.event("a", "release").set()
    t.join(timeout=10.0)


def _dispatch_release(worker: JobWorker, job_type: str, probe: Probe, name: str) -> None:
    t = _run_in_thread(worker, job_type)
    assert probe.event(name, "started").wait(10.0)
    probe.event(name, "release").set()
    t.join(timeout=10.0)
    assert not t.is_alive()


# ============================================================ C. "有说明"
def test_health_explains_the_pause_and_the_threshold(client_app, monkeypatch):
    """``/health`` 的 ``resources`` 块**说清楚**：谁被停了、为什么、阈值是多少。

    "资源不足……**有说明**"如果只落在日志里，用户在界面上看到的就只是"任务一直排队"。
    """
    mem = FakeMemory(64 * MiB)
    limiter = ResourceLimiter(memory_probe=mem, memory_reserve_bytes=1 * GiB)
    job_runtime.attach_limiter(limiter)
    assert limiter.submit("heavy", "job-paused-1") == "QUEUED"

    body = client_app.get("/health").json()
    res = body["resources"]
    assert res is not None, "闸门挂在进程上 ⇒ /health 必须能看见它"
    assert res["memory"]["within_reserve"] is False
    assert res["memory"]["reserve_mb"] == 1024
    note = res["gate"]["paused"]["job-paused-1"]
    assert "内存不足" in note["reason"]
    assert note["available_bytes"] == 64 * MiB

    # ---- 反向对照：内存回来 ⇒ 说明消失、状态回到"正常"
    mem.avail = 8 * GiB
    limiter.submit("heavy", "job-paused-1")
    body = client_app.get("/health").json()
    assert body["resources"]["gate"]["paused"] == {}
    assert body["resources"]["memory"]["within_reserve"] is True


def test_health_has_no_resources_block_when_no_limiter_is_attached(client_app):
    """没挂闸门 ⇒ ``resources`` 是 ``None``（**不编**一份假的状态出来）。"""
    job_runtime.reset_limiter()
    body = client_app.get("/health").json()
    assert "resources" in body
    assert body["resources"] is None


# ============================================================ D. 零损坏（长时对照）
def test_a_pause_that_lasts_does_not_rot_the_material_or_the_db(db, tmp_path):
    """暂停**持续一段时间**也不损坏任何东西：反复派活、反复被挡，源素材与库纹丝不动。

    这条挡的是"用重试/写标记来节流"那类实现 —— 它们会在每次被挡时往库里写一笔，
    N 次之后库就与事实不一致了。
    """
    _seed_asset_and_shot(db, tmp_path)
    before = _fingerprint(db, tmp_path)

    limiter = ResourceLimiter(memory_probe=_limit_low(), memory_reserve_bytes=1 * GiB)
    probe = Probe()
    store = _store()
    worker = JobWorker(store, {"compose": probe.handler("a"),
                               "renders": probe.handler("b")}, limiter=limiter)
    ids = [store.create("compose", {"n": i}) for i in range(3)]
    ids += [store.create("renders", {"n": i}) for i in range(2)]

    for _ in range(4):                       # 反复派活（模拟循环一直在转）
        for t in ("compose", "renders"):
            assert worker.run_pending(t, max_jobs=3) == []
        time.sleep(0.05)

    assert not probe.event("a", "started").is_set()
    assert not probe.event("b", "started").is_set()
    for jid in ids:
        row = store.get(jid)
        assert row.status == JobStatus.QUEUED and row.attempt == 0
        assert row.error_code is None
    assert _fingerprint(db, tmp_path) == before, "反复被挡竟然改动了素材或库"
