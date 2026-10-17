"""快照保留策略（默认 60 天）：保护集、悬空引用处理、dry-run 与执行。

本模块刻意**不**依赖真实同步链路，直接构造带指定时间戳的快照，从而可以
精确控制"窗口内外"，把保护规则逐条钉死。

关键不变量（任一被破坏都应让测试失败）
--------------------------------------
1. 最新成功指针指向的快照**永不被删**；
2. 被研究任务冻结引用的快照**永不被删**（功能性依赖）；
3. 仍在 RUNNING 的轮次产出的快照**永不被删**；
4. 任何情况下**至少保留一份**快照（防"把库清空"）；
5. ``dry_run=True`` **不产生任何写入**；
6. 执行后 ``source_product_links.last_snapshot_id`` **不留悬空**；
7. 预览端点与执行端点对「自动清理」开关的回报**必须一致**（见
   ``test_api_reports_auto_prune_state_on_both_endpoints``）。
"""
from __future__ import annotations

import pathlib
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import config
from app.database import SessionLocal, engine
from app.main import app
from app.models import (
    ProductionGateCheck,
    ResearchTask,
    SelectionItem,
    SelectionSnapshot,
    SelectionSyncRun,
    SelectionSyncState,
    SourceProductLink,
)
from app.services.snapshot_retention import (
    ACTION_KEEP,
    ACTION_PRUNE,
    DEFAULT_RETENTION_DAYS,
    KEEP_ACTIVE_RUN,
    KEEP_IN_WINDOW,
    KEEP_LATEST_POINTER,
    KEEP_NEWEST,
    KEEP_RESEARCH_TASK,
    RetentionError,
    apply_retention,
)

TABLES = (
    "selection_items", "selection_snapshots", "selection_sync_runs",
    "selection_sync_state", "source_product_links",
    "research_tasks", "production_gate_checks",
)

NOW = datetime(2026, 9, 17, 20, 0, 0)


def _real_now() -> datetime:
    """**真实时钟** —— 只给"打 API"的用例用（本文件里 ``# ---- API`` 那一段）。

    ⚠️ 为什么必须区分（2026-10-11 实测到的缺陷，记在这里免得再犯）：
    ``NOW`` 是**写死**的测试时钟，只适合 ``apply_retention(..., now=NOW)`` 这类
    **显式传时钟**的纯函数用例。而 ``GET/POST /maintenance/snapshot-retention``
    **读的是真实时钟**。API 用例若混用 ``NOW`` 造数据，就会随真实时间流逝**自己变红**：

    ``test_api_respects_explicit_retention_days`` 曾用 ``NOW - 40d``（= 2026-08-08）
    造"窗口内的旧快照"，断言 60 天窗口下 ``prune_count == 0``。但到 2026-10-11，
    这份快照按真实时钟已是 **63 天**前 ⇒ 超出 60 天窗口 ⇒ 被删 ⇒ ``prune_count == 1``。
    **该用例自 2026-10-07 起必然变红**，与任何功能改动无关。

    结论：**造数据用哪个时钟，取决于被测代码读哪个时钟**。
    """
    return datetime.now()


@pytest.fixture(scope="session", autouse=True)
def _ensure_schema():
    from app import bootstrap

    bootstrap.bootstrap_database(session_factory=SessionLocal)


@pytest.fixture(autouse=True)
def clean_tables():
    def wipe() -> None:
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


# --------------------------------------------------------------- 构造helpers

def _sid() -> str:
    return str(uuid.uuid4())


def make_snapshot(
    db,
    *,
    captured_at: datetime,
    items: int = 0,
    is_complete: bool = True,
    run_status: str = "SUCCESS",
    source_system: str = "selection-local",
) -> SelectionSnapshot:
    """造一份快照（可带条目），并配套一条 run 行。"""
    run = SelectionSyncRun(
        id=_sid(), source_system=source_system, status=run_status,
        started_at=captured_at, finished_at=captured_at,
    )
    db.add(run)
    snap = SelectionSnapshot(
        id=_sid(), run_id=run.id, source_system=source_system,
        captured_at=captured_at, source_hash=uuid.uuid4().hex,
        is_complete=is_complete,
    )
    db.add(snap)
    db.flush()
    run.snapshot_id = snap.id
    for i in range(items):
        db.add(SelectionItem(
            id=_sid(), snapshot_id=snap.id, source_record_id=f"src-{i:04d}",
            source_kind="product", record_hash=uuid.uuid4().hex,
        ))
    db.commit()
    return snap


def set_pointer(db, snapshot_id: str | None) -> None:
    state = db.query(SelectionSyncState).first()
    if state is None:
        state = SelectionSyncState(id=1, source_system="selection-local")
        db.add(state)
    state.latest_success_snapshot_id = snapshot_id
    db.commit()


def snapshots_now(db) -> int:
    return db.query(SelectionSnapshot).count()


def items_now(db) -> int:
    return db.query(SelectionItem).count()


def _by_id(outcome) -> dict:
    return {d.snapshot_id: d for d in outcome.decisions}


# ------------------------------------------------------------- 默认值与窗口

def test_default_retention_is_60_days():
    assert DEFAULT_RETENTION_DAYS == 60
    assert config.SELECTION_SNAPSHOT_RETENTION_DAYS == 60


def test_auto_prune_is_on_by_default():
    """业主 2026-09-17 决定：60 天窗口常态投产，自动清理随成功同步执行。

    "开着"之所以安全，靠的是保护集 + 「至少留一份」兜底 + 只在成功提交后执行，
    而不是靠"默认关闭"。这三点分别由本模块的其他用例与
    ``test_selection_sync.py`` 的自动清理用例钉住。
    """
    assert config.SELECTION_SNAPSHOT_AUTO_PRUNE is True


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "True", "yes", "on", " on "])
def test_env_flag_accepts_common_truthy_spellings(monkeypatch, raw):
    monkeypatch.setenv("DCC_FLAG_PROBE", raw)
    assert config.env_flag("DCC_FLAG_PROBE", False) is True


@pytest.mark.parametrize("raw", ["0", "false", "FALSE", "no", "off", "anything-else"])
def test_env_flag_rejects_non_truthy_values(monkeypatch, raw):
    monkeypatch.setenv("DCC_FLAG_PROBE", raw)
    assert config.env_flag("DCC_FLAG_PROBE", True) is False


def test_env_flag_falls_back_to_default_when_unset(monkeypatch):
    monkeypatch.delenv("DCC_FLAG_PROBE", raising=False)
    assert config.env_flag("DCC_FLAG_PROBE", True) is True
    assert config.env_flag("DCC_FLAG_PROBE", False) is False


def test_env_flag_empty_value_means_unset(monkeypatch):
    """``FOO=`` 在 .env 里很常见，语义应是「未设置」而不是「关闭」。"""
    monkeypatch.setenv("DCC_FLAG_PROBE", "")
    assert config.env_flag("DCC_FLAG_PROBE", True) is True
    monkeypatch.setenv("DCC_FLAG_PROBE", "   ")
    assert config.env_flag("DCC_FLAG_PROBE", True) is True


def test_empty_database_is_a_noop():
    with SessionLocal() as db:
        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=False)
    assert outcome.total_snapshots == 0
    assert outcome.prune_count == 0
    assert outcome.snapshots_pruned == 0


def test_snapshots_inside_window_are_all_kept():
    with SessionLocal() as db:
        a = make_snapshot(db, captured_at=NOW - timedelta(days=10))
        b = make_snapshot(db, captured_at=NOW - timedelta(days=59))
        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=True)
        reasons = {d.reason for d in outcome.decisions}
        assert outcome.prune_count == 0
        assert reasons == {KEEP_IN_WINDOW}
        assert {a.id, b.id} == {d.snapshot_id for d in outcome.decisions}


def test_old_snapshot_is_pruned_and_items_go_with_it():
    with SessionLocal() as db:
        old = make_snapshot(db, captured_at=NOW - timedelta(days=90), items=3)
        new = make_snapshot(db, captured_at=NOW - timedelta(days=1), items=2)
        set_pointer(db, new.id)

        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=False)

        assert outcome.prune_count == 1
        assert outcome.snapshots_pruned == 1
        assert outcome.items_pruned == 3
        assert db.get(SelectionSnapshot, old.id) is None
        assert db.get(SelectionSnapshot, new.id) is not None
        assert snapshots_now(db) == 1
        assert items_now(db) == 2
        assert _by_id(outcome)[old.id].action == ACTION_PRUNE


# ------------------------------------------------------------- 保护集逐条

def test_latest_pointer_is_never_pruned_even_when_ancient():
    with SessionLocal() as db:
        ancient = make_snapshot(db, captured_at=NOW - timedelta(days=400), items=1)
        set_pointer(db, ancient.id)

        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=False)

        assert outcome.prune_count == 0
        assert _by_id(outcome)[ancient.id].reason == KEEP_LATEST_POINTER
        assert db.get(SelectionSnapshot, ancient.id) is not None


def test_newest_snapshot_is_kept_even_without_pointer():
    """无指针时的安全网：最新一份无条件保留，防止把库清空。"""
    with SessionLocal() as db:
        make_snapshot(db, captured_at=NOW - timedelta(days=300), items=1)
        newest = make_snapshot(db, captured_at=NOW - timedelta(days=200), items=1)
        # 两个快照都在窗口外；指针为空
        assert db.query(SelectionSyncState).first() is None

        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=False)

        assert snapshots_now(db) == 1
        assert db.get(SelectionSnapshot, newest.id) is not None
        assert _by_id(outcome)[newest.id].reason == KEEP_NEWEST


def test_at_least_one_snapshot_always_survives():
    """最激进的口径（保留 0 天）下也必须留一份 —— 这是"不许把库清空"的硬不变量。"""
    with SessionLocal() as db:
        make_snapshot(db, captured_at=NOW - timedelta(days=300), items=1)
        make_snapshot(db, captured_at=NOW - timedelta(days=200), items=1)
        newest = make_snapshot(db, captured_at=NOW - timedelta(days=100), items=1)

        outcome = apply_retention(db, retention_days=0, now=NOW, dry_run=False)

        assert outcome.keep_count == 1
        assert outcome.prune_count == 2
        assert snapshots_now(db) == 1
        assert db.get(SelectionSnapshot, newest.id) is not None
        assert _by_id(outcome)[newest.id].reason == KEEP_NEWEST


def test_negative_days_rejected():
    with SessionLocal() as db:
        with pytest.raises(RetentionError):
            apply_retention(db, retention_days=-1, now=NOW, dry_run=True)


def test_snapshot_frozen_by_research_task_is_kept():
    with SessionLocal() as db:
        frozen = make_snapshot(db, captured_at=NOW - timedelta(days=120), items=4)
        newer = make_snapshot(db, captured_at=NOW - timedelta(days=2), items=1)
        set_pointer(db, newer.id)
        db.add(ResearchTask(
            id=_sid(), purpose="TEMPLATE_RESEARCH", target_ids=["p1"],
            selection_snapshot_id=frozen.id, status="DRAFT",
            created_at=NOW - timedelta(days=119),
        ))
        db.commit()

        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=False)

        assert _by_id(outcome)[frozen.id].reason == KEEP_RESEARCH_TASK
        assert db.get(SelectionSnapshot, frozen.id) is not None
        assert db.query(SelectionItem).filter(
            SelectionItem.snapshot_id == frozen.id).count() == 4


def test_snapshot_of_running_run_is_kept():
    with SessionLocal() as db:
        inflight = make_snapshot(db, captured_at=NOW - timedelta(days=100), items=1,
                                 run_status="RUNNING")
        newer = make_snapshot(db, captured_at=NOW - timedelta(days=1), items=1)
        set_pointer(db, newer.id)

        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=False)

        assert _by_id(outcome)[inflight.id].reason == KEEP_ACTIVE_RUN
        assert db.get(SelectionSnapshot, inflight.id) is not None


def test_incomplete_snapshot_is_prunable_but_run_row_survives():
    """不完整快照没有功能依赖，可随窗口清理；但它对应的 run 审计行保留。"""
    with SessionLocal() as db:
        bad = make_snapshot(db, captured_at=NOW - timedelta(days=90), items=2,
                            is_complete=False)
        good = make_snapshot(db, captured_at=NOW - timedelta(days=1), items=1)
        set_pointer(db, good.id)

        apply_retention(db, retention_days=60, now=NOW, dry_run=False)

        assert db.get(SelectionSnapshot, bad.id) is None
        assert db.query(SelectionSyncRun).filter(
            SelectionSyncRun.snapshot_id == bad.id).count() == 1


# ------------------------------------------------------------- dry-run 语义

def test_dry_run_reports_but_writes_nothing():
    with SessionLocal() as db:
        make_snapshot(db, captured_at=NOW - timedelta(days=200), items=5)
        new = make_snapshot(db, captured_at=NOW - timedelta(days=1), items=1)
        set_pointer(db, new.id)
        before_snaps, before_items = snapshots_now(db), items_now(db)

        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=True)

        assert outcome.prune_count == 1        # 计划里看得到
        assert outcome.items_pruned == 5       # 会被删多少条也报得出来
        assert outcome.snapshots_pruned == 0   # 但没真删
        assert snapshots_now(db) == before_snaps
        assert items_now(db) == before_items


def test_second_run_is_idempotent():
    with SessionLocal() as db:
        make_snapshot(db, captured_at=NOW - timedelta(days=200), items=2)
        new = make_snapshot(db, captured_at=NOW - timedelta(days=1), items=1)
        set_pointer(db, new.id)

        first = apply_retention(db, retention_days=60, now=NOW, dry_run=False)
        second = apply_retention(db, retention_days=60, now=NOW, dry_run=False)

        assert first.snapshots_pruned == 1
        assert second.snapshots_pruned == 0
        assert second.prune_count == 0


# ------------------------------------------------------- 悬空引用：处理与报告

def test_live_link_pointer_is_nulled_not_left_dangling():
    with SessionLocal() as db:
        old = make_snapshot(db, captured_at=NOW - timedelta(days=90), items=1)
        new = make_snapshot(db, captured_at=NOW - timedelta(days=1), items=1)
        set_pointer(db, new.id)
        db.add(SourceProductLink(
            id=_sid(), source_system="selection-local", source_record_id="src-0001",
            last_snapshot_id=old.id, present=True,
        ))
        db.commit()

        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=False)

        assert outcome.links_unpinned == 1
        link = db.query(SourceProductLink).one()
        assert link.last_snapshot_id is None
        assert link.present is True      # 业务语义不因清理而改变


def test_link_pointer_to_kept_snapshot_is_untouched():
    with SessionLocal() as db:
        old = make_snapshot(db, captured_at=NOW - timedelta(days=90), items=1)
        new = make_snapshot(db, captured_at=NOW - timedelta(days=1), items=1)
        set_pointer(db, new.id)
        db.add(SourceProductLink(
            id=_sid(), source_system="selection-local", source_record_id="src-0002",
            last_snapshot_id=new.id, present=True,
        ))
        db.commit()

        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=False)

        assert outcome.links_unpinned == 0
        assert db.query(SourceProductLink).one().last_snapshot_id == new.id
        assert db.get(SelectionSnapshot, old.id) is None


def test_audit_rows_are_reported_as_dangling_but_not_modified():
    """审计留痕的 snapshot_id 允许悬空，但**必须报数**且**不得改写审计行**。"""
    with SessionLocal() as db:
        old = make_snapshot(db, captured_at=NOW - timedelta(days=90), items=1)
        new = make_snapshot(db, captured_at=NOW - timedelta(days=1), items=1)
        set_pointer(db, new.id)
        db.add(ProductionGateCheck(
            id=_sid(), checkpoint="PUBLISH", target_kind="PRODUCT", target_id="p1",
            allowed=True, reason_code=None, snapshot_id=old.id, checked_at=NOW,
        ))
        db.commit()

        outcome = apply_retention(db, retention_days=60, now=NOW, dry_run=False)

        assert outcome.dangling_gate_check_refs == 1
        assert outcome.dangling_run_refs == 1     # old 的 run 行
        check = db.query(ProductionGateCheck).one()
        assert check.snapshot_id == old.id        # 审计行原样保留
        assert check.allowed is True
        assert check.checked_at == NOW


# --------------------------------------------------------------------- API

def test_api_preview_never_deletes(client):
    with SessionLocal() as db:
        make_snapshot(db, captured_at=_real_now() - timedelta(days=500), items=3)
        new = make_snapshot(db, captured_at=_real_now() - timedelta(days=1), items=1)
        set_pointer(db, new.id)

    resp = client.get("/api/v1/maintenance/snapshot-retention")
    assert resp.status_code == 200
    body = resp.json()
    assert body["retention_days"] == 60
    assert body["dry_run"] is True
    assert body["prune_count"] == 1
    # 开关值必须如实透出：前端卡片要靠它告诉业主"自动清理是开着的"。
    assert body["auto_prune_enabled"] is True

    with SessionLocal() as db:
        assert snapshots_now(db) == 2      # 预览没有删东西


def test_api_prune_defaults_to_dry_run(client):
    with SessionLocal() as db:
        make_snapshot(db, captured_at=_real_now() - timedelta(days=500), items=3)
        new = make_snapshot(db, captured_at=_real_now() - timedelta(days=1), items=1)
        set_pointer(db, new.id)

    resp = client.post("/api/v1/maintenance/snapshot-retention/prune")
    assert resp.status_code == 200
    body = resp.json()
    assert body["dry_run"] is True          # 默认不删
    assert body["snapshots_pruned"] == 0

    with SessionLocal() as db:
        assert snapshots_now(db) == 2


def test_api_prune_with_dry_run_false_actually_deletes(client):
    with SessionLocal() as db:
        make_snapshot(db, captured_at=_real_now() - timedelta(days=500), items=3)
        new = make_snapshot(db, captured_at=_real_now() - timedelta(days=1), items=1)
        set_pointer(db, new.id)

    resp = client.post("/api/v1/maintenance/snapshot-retention/prune?dry_run=false")
    assert resp.status_code == 200
    body = resp.json()
    assert body["dry_run"] is False
    assert body["snapshots_pruned"] == 1
    assert body["items_pruned"] == 3

    with SessionLocal() as db:
        assert snapshots_now(db) == 1
        assert items_now(db) == 1


def test_api_respects_explicit_retention_days(client):
    with SessionLocal() as db:
        make_snapshot(db, captured_at=_real_now() - timedelta(days=40), items=1)
        new = make_snapshot(db, captured_at=_real_now() - timedelta(days=1), items=1)
        set_pointer(db, new.id)

    # 40 天前在 60 天窗口内 → 保留
    assert client.get("/api/v1/maintenance/snapshot-retention").json()["prune_count"] == 0
    # 但把窗口收到 10 天 → 就该删
    body = client.get("/api/v1/maintenance/snapshot-retention?retention_days=10").json()
    assert body["retention_days"] == 10
    assert body["prune_count"] == 1


def test_api_rejects_negative_days(client):
    resp = client.get("/api/v1/maintenance/snapshot-retention?retention_days=-1")
    assert resp.status_code == 422          # Query 层 ge=0 先挡住


def test_api_prune_is_not_masked_by_http_200(client):
    """HTTP 200 不代表已删除 —— 判据是 dry_run 字段。这条与 /sync 的口径一致。"""
    with SessionLocal() as db:
        make_snapshot(db, captured_at=_real_now() - timedelta(days=500), items=1)
        new = make_snapshot(db, captured_at=_real_now() - timedelta(days=1), items=1)
        set_pointer(db, new.id)

    body = client.post("/api/v1/maintenance/snapshot-retention/prune").json()
    assert body["ok"] is True
    assert body["dry_run"] is True
    assert "dry_run" in body["note"]


def _doomed_setup():
    """造出「有一份可删、一份必须留」的最小场景，返回两次调用的共同前置。"""
    with SessionLocal() as db:
        make_snapshot(db, captured_at=_real_now() - timedelta(days=500), items=1)
        new = make_snapshot(db, captured_at=_real_now() - timedelta(days=1), items=1)
        set_pointer(db, new.id)


def test_api_reports_auto_prune_state_on_both_endpoints(client):
    """预览与执行必须回报**同一个**「自动清理」状态。

    起因是一个真实缺陷：执行端点原先不含 ``auto_prune_enabled``，而前端在执行
    之后用返回值**整体覆盖**卡片数据 ⇒ 「自动清理」一栏从「已开启」翻成
    「未开启（手动触发）」，配置其实一直没变。破坏性动作之后出现**误导性自报**
    比不显示更糟：业主会以为手动清理把自动清理关掉了。
    """
    _doomed_setup()

    preview = client.get("/api/v1/maintenance/snapshot-retention").json()
    pruned = client.post(
        "/api/v1/maintenance/snapshot-retention/prune?dry_run=false").json()

    assert preview["auto_prune_enabled"] is True
    assert "auto_prune_enabled" in pruned, (
        "执行端点漏报该字段 → 前端会把它显示成「未开启」")
    assert pruned["auto_prune_enabled"] == preview["auto_prune_enabled"]


def test_api_auto_prune_state_is_not_hardcoded(client, monkeypatch):
    """反向锚点：把开关真的关掉，两个端点都要如实报 False。

    若没有这一条，上面那条测试对"字段被写成字面量 True"同样会通过。
    """
    _doomed_setup()
    monkeypatch.setattr(config, "SELECTION_SNAPSHOT_AUTO_PRUNE", False,
                        raising=False)

    preview = client.get("/api/v1/maintenance/snapshot-retention").json()
    pruned = client.post(
        "/api/v1/maintenance/snapshot-retention/prune?dry_run=true").json()

    assert preview["auto_prune_enabled"] is False
    assert pruned["auto_prune_enabled"] is False


# ------------------------------------------------------------ 命名空间与边界

def test_retention_stays_out_of_selection_namespace():
    """设计决定：保留策略挂在 /maintenance 下，以保住 /selection 的那句自我声明。

    若有人把保留接口挪回 /selection，那条守卫（该命名空间只有一个写入口）
    会立刻变红；这条测试把"为什么不能挪"钉进代码，而不只是写在注释里。

    ⚠️ 命名空间**按路径段**判定，不是 ``startswith("/api/v1/selection")``：
    契约 §11 的 ``/selection-feedback/*`` 是另一行（选品**反馈**，不是选品**数据**桥）。
    按前缀匹配会把它误算进来，导致这条守卫为契约要求的端点变红
    （P8.3 实测，见 P8.md §3.8）。同一份边界也写在
    ``test_source_eligibility._in_selection_namespace`` —— **改一处要改另一处**。
    """
    from app.main import app as fastapi_app

    def in_selection(path: str) -> bool:
        return path == "/api/v1/selection" or path.startswith("/api/v1/selection/")

    spec = fastapi_app.openapi()
    write_methods = {"post", "put", "patch", "delete"}

    selection_writes = [
        path for path, ops in spec["paths"].items()
        if in_selection(path) and set(ops) & write_methods
    ]
    assert selection_writes == ["/api/v1/selection/sync"]
    # 正向对照：判定确实把 /selection/sync 算进来了
    assert in_selection("/api/v1/selection/sync")
    # 反向对照：反馈包不是这个命名空间
    assert not in_selection("/api/v1/selection-feedback/export")

    retention_writes = [
        path for path, ops in spec["paths"].items()
        if path.startswith("/api/v1/maintenance") and set(ops) & write_methods
    ]
    assert retention_writes == ["/api/v1/maintenance/snapshot-retention/prune"]


def test_maintenance_endpoints_accept_no_request_body(client):
    """参数只有 query（天数 / 是否真删），没有请求体 —— 也就没有可注入的自由文本。"""
    from app.main import app as fastapi_app

    spec = fastapi_app.openapi()
    for path, ops in spec["paths"].items():
        if not path.startswith("/api/v1/maintenance"):
            continue
        for method, operation in ops.items():
            assert "requestBody" not in operation, f"{method.upper()} {path} 不该接受请求体"


def test_retention_module_never_touches_the_source():
    """保留策略是**内容侧自家存储运维**：不得读源、不得碰源。

    静态守卫：模块里不得出现源访问依赖。这比"跑一遍没炸"更强 ——
    它保证将来加功能时也不会顺手把源路径引进来。
    """
    import app.services.snapshot_retention as module

    text = pathlib.Path(module.__file__).read_text(encoding="utf-8")
    forbidden = (
        "selection_reader", "SelectionReader", "SELECTION_SOURCE_PATH",
        "sqlite3", "subprocess", "ast.parse",
    )
    offenders = [token for token in forbidden if token in text]
    assert not offenders, f"保留策略模块出现了源访问相关依赖：{offenders}"


def test_retention_only_writes_the_link_pointer():
    """唯一被写入的字段是 last_snapshot_id；不得改写 present/absent 等业务状态。"""
    import app.services.snapshot_retention as module

    text = pathlib.Path(module.__file__).read_text(encoding="utf-8")
    assert text.count(".values(") == 1
    assert ".values(last_snapshot_id=None)" in text
    for field in ("present=", "absent_since=", "last_seen_at="):
        assert field not in text, f"保留策略不应改写 {field}"
