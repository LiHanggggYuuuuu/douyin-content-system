"""T07 同步事务：幂等、失败隔离、absent 门控；T09 的源资格读取基础。

遵循 T07 举证要求：
- 用**离线源副本前后哈希**证明内容侧未写源库；
- 只有**完整成功**快照才允许标记源记录消失。
"""
from __future__ import annotations

import hashlib

import pytest

from app.services.selection_reader import SOURCE_SYSTEM, SelectionReader
from app.services.selection_sync import (
    STATUS_FAILED,
    STATUS_SUCCESS,
    latest_success_snapshot,
    sync_source,
)

from selection_source import (
    REVIEW_COLUMNS,
    build_source,
    delete_product,
    empty_products,
    set_status,
)

TABLES = ("selection_items", "selection_snapshots", "selection_sync_runs",
          "selection_sync_state", "source_product_links")


def _sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@pytest.fixture(scope="session", autouse=True)
def _ensure_schema():
    """本模块直接用 SessionLocal，需先跑受控迁移把 P2 表建好。"""
    from app import bootstrap
    from app.database import SessionLocal

    bootstrap.bootstrap_database(session_factory=SessionLocal)


@pytest.fixture(autouse=True)
def clean_selection_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def db_session():
    from app.database import SessionLocal

    with SessionLocal() as session:
        yield session


@pytest.fixture
def reader(tmp_path):
    def _make(**kwargs):
        src = build_source(tmp_path / "src", **kwargs)
        return src, SelectionReader(src.db_path, config_path=src.config_path)

    return _make


# ------------------------------------------------------------------ 正常路径

def test_sync_writes_snapshot_items_links_and_advances_pointer(db_session, reader):
    src, rdr = reader()
    outcome = sync_source(db_session, rdr)

    assert outcome.status == STATUS_SUCCESS
    assert outcome.records_read == 4          # 2 products + 1 trend + 1 category
    assert outcome.records_written == 4
    assert outcome.is_complete is True
    assert outcome.pointer_advanced is True

    from app.models import SelectionItem, SelectionSnapshot, SourceProductLink

    assert db_session.query(SelectionSnapshot).count() == 1
    assert db_session.query(SelectionItem).count() == 4
    assert db_session.query(SourceProductLink).count() == 2
    links = db_session.query(SourceProductLink).all()
    assert all(link.present for link in links)
    assert {link.source_record_id for link in links} == {"src-001", "src-002"}

    snap = latest_success_snapshot(db_session, SOURCE_SYSTEM)
    assert snap is not None and snap.id == outcome.snapshot_id


def test_sync_does_not_modify_source_db(db_session, reader):
    src, rdr = reader()
    before = _sha256(src.db_path)
    sync_source(db_session, rdr)
    sync_source(db_session, rdr)
    assert _sha256(src.db_path) == before, "同步改动了源库文件"


def test_repeated_sync_is_idempotent(db_session, reader):
    """T07：同步幂等——重复同步不产生重复映射，也不丢记录。"""
    src, rdr = reader()
    first = sync_source(db_session, rdr)
    second = sync_source(db_session, rdr)

    from app.models import SelectionItem, SelectionSnapshot, SourceProductLink

    assert first.source_hash == second.source_hash
    assert db_session.query(SourceProductLink).count() == 2, "出现重复源映射"
    assert db_session.query(SelectionSnapshot).count() == 2, "每次尝试应独立留痕"
    # 每个快照各自持有 4 条 item，而不是累加到同一快照上
    per_snapshot = {}
    for item in db_session.query(SelectionItem).all():
        per_snapshot[item.snapshot_id] = per_snapshot.get(item.snapshot_id, 0) + 1
    assert sorted(per_snapshot.values()) == [4, 4]
    assert second.pointer_advanced is True


def test_complete_snapshot_marks_missing_product_absent(db_session, reader):
    """T07：完整新快照少一条记录 → 该记录被标为消失。"""
    src, rdr = reader()
    sync_source(db_session, rdr)

    delete_product(src.db_path, "src-002")
    outcome = sync_source(db_session, rdr)

    from app.models import SourceProductLink

    assert outcome.is_complete is True
    assert outcome.absent_marked == 1
    links = {link.source_record_id: link for link in db_session.query(SourceProductLink).all()}
    assert links["src-001"].present is True
    assert links["src-002"].present is False
    assert links["src-002"].absent_since is not None


def test_reappearing_product_is_marked_present_again(db_session, reader):
    src, rdr = reader()
    sync_source(db_session, rdr)
    delete_product(src.db_path, "src-002")
    sync_source(db_session, rdr)

    from app.models import SourceProductLink

    link = db_session.query(SourceProductLink).filter_by(source_record_id="src-002").one()
    assert link.present is False

    # 记录重新出现
    import sqlite3

    conn = sqlite3.connect(src.db_path)
    try:
        conn.execute("INSERT INTO products (id, batch_id, product_name, status, missing_dims) "
                     "VALUES ('src-002', 'B1', '方巾', 'PENDING', NULL)")
        conn.commit()
    finally:
        conn.close()

    sync_source(db_session, rdr)
    db_session.refresh(link)
    assert link.present is True
    assert link.absent_since is None


# --------------------------------------------------------------- 失败与部分

def test_failed_sync_keeps_pointer_and_links(db_session, reader):
    """失败轮不得推进指针，也不得改动映射的 present。"""
    src, rdr = reader()
    good = sync_source(db_session, rdr)

    set_status(src.db_path, "src-001", "UNKNOWN_NEW_STATE")
    bad = sync_source(db_session, rdr)

    from app.models import SelectionSnapshot, SelectionSyncRun, SourceProductLink

    assert bad.status == STATUS_FAILED
    assert bad.error_code == "UNSUPPORTED_STATUS"
    assert bad.pointer_advanced is False

    snap = latest_success_snapshot(db_session, SOURCE_SYSTEM)
    assert snap.id == good.snapshot_id, "失败轮推进了最新成功指针"
    assert db_session.query(SelectionSnapshot).count() == 1, "失败轮不应留下快照"
    assert db_session.query(SourceProductLink).count() == 2
    assert all(link.present for link in db_session.query(SourceProductLink).all())

    runs = db_session.query(SelectionSyncRun).order_by(SelectionSyncRun.started_at).all()
    assert [r.status for r in runs] == [STATUS_SUCCESS, STATUS_FAILED]
    assert runs[1].error_code == "UNSUPPORTED_STATUS"


def test_schema_mismatch_is_recorded_and_does_not_mark_absent(db_session, reader):
    src, rdr = reader()
    good = sync_source(db_session, rdr)

    # 换成一个缺必需列的源
    broken_root = src.root.parent / "broken"
    from selection_source import build_source

    broken = build_source(broken_root, product_columns=("id", "batch_id"))
    from app.services.selection_reader import SelectionReader as R

    bad = sync_source(db_session, R(broken.db_path, config_path=broken.config_path))

    assert bad.status == STATUS_FAILED
    assert bad.error_code == "SCHEMA_MISMATCH"
    assert bad.absent_marked == 0

    from app.models import SourceProductLink

    assert all(l.present for l in db_session.query(SourceProductLink).all())
    assert latest_success_snapshot(db_session, SOURCE_SYSTEM).id == good.snapshot_id


def test_empty_products_with_existing_links_warns_and_skips_absent(db_session, reader):
    """半成功保护：源突然为空时不得把全部商品判为消失。"""
    src, rdr = reader()
    sync_source(db_session, rdr)

    empty_products(src.db_path)
    outcome = sync_source(db_session, rdr)

    from app.models import SourceProductLink

    assert outcome.status == STATUS_SUCCESS
    assert outcome.is_complete is False
    assert outcome.empty_source_warning is True
    assert outcome.absent_marked == 0
    assert outcome.pointer_advanced is False
    assert all(l.present for l in db_session.query(SourceProductLink).all())

    from app.models import SelectionSnapshot

    snap = db_session.get(SelectionSnapshot, outcome.snapshot_id)
    assert "未标记任何记录消失" in (snap.note or "")


def test_empty_source_on_first_sync_succeeds_with_warning(db_session, reader):
    """首次同步就遇到空源：无历史映射可误伤，允许成功但必须带警告。"""
    src, rdr = reader(products=[])
    outcome = sync_source(db_session, rdr)
    assert outcome.status == STATUS_SUCCESS
    assert outcome.is_complete is True
    assert outcome.empty_source_warning is True
    assert outcome.absent_marked == 0


# ------------------------------------------------------------ 审核完整性透传

def test_source_review_incomplete_propagates_to_snapshot(db_session, reader):
    cols = tuple(c for c in (
        "id", "batch_id", "product_name", "status", "price",
        "total_score", "recommendation", "reasoning",
    ))
    src, rdr = reader(product_columns=cols)
    outcome = sync_source(db_session, rdr)

    assert outcome.status == STATUS_SUCCESS
    assert outcome.source_review_complete is False

    from app.models import SelectionSnapshot

    snap = db_session.get(SelectionSnapshot, outcome.snapshot_id)
    assert snap.source_review_complete is False
    fields = {(f["table"], f["column"]) for f in snap.missing_fields}
    assert ("products", "retracted_at") in fields


def test_snapshot_records_missing_optional_fields(db_session, reader):
    cols = tuple(c for c in REVIEW_COLUMNS) + ("id", "product_name", "status", "batch_id")
    src, rdr = reader(product_columns=cols)
    outcome = sync_source(db_session, rdr)

    from app.models import SelectionSnapshot

    snap = db_session.get(SelectionSnapshot, outcome.snapshot_id)
    assert snap.missing_fields, "缺可选列的清单必须落库，供 UI 显示缺哪些证据"


def test_retracted_at_is_carried_into_items(db_session, reader):
    src, rdr = reader()
    from selection_source import set_retracted

    set_retracted(src.db_path, "src-001", "2026-09-01 10:00:00")
    outcome = sync_source(db_session, rdr)

    from app.models import SelectionItem

    item = db_session.query(SelectionItem).filter_by(
        snapshot_id=outcome.snapshot_id, source_record_id="src-001").one()
    assert item.retracted_at is not None


# ------------------------------------------------- 活库守卫：消失比例异常（F-P2-01）
#
# 背景：源选品库是**活库**，由选品工程的定时任务每周一、四写入。
# "商品真的批量下架"与"源库被换成旧副本 / 被清空 / 挂载错库"在数据上不可区分，
# 因此消失比例突变时一律判本轮不完整，绝不自动标 absent。

def _many_products(n: int) -> list[dict]:
    return [
        {"id": f"src-{i:03d}", "batch_id": "B1", "product_name": f"商品{i:03d}",
         "status": "PENDING", "missing_dims": "[]", "price": 10.0 + i}
        for i in range(1, n + 1)
    ]


def test_mass_absence_is_refused_and_no_link_marked_absent(db_session, reader):
    """10/12 = 83% 历史记录消失 → 判不完整，一条都不得标 absent，指针不动。"""
    src, rdr = reader(products=_many_products(12))
    first = sync_source(db_session, rdr)
    assert first.pointer_advanced is True
    assert first.absent_marked == 0

    for i in range(3, 13):
        delete_product(src.db_path, f"src-{i:03d}")

    outcome = sync_source(db_session, rdr)

    from app.models import SelectionSnapshot, SourceProductLink

    assert outcome.status == STATUS_SUCCESS      # 这次尝试本身是完成的
    assert outcome.is_complete is False          # 但结论被判定为不完整
    assert outcome.absent_marked == 0            # 关键：一条都没标
    assert outcome.pointer_advanced is False     # 最新成功指针不推进
    assert outcome.incomplete_reason == "MASS_ABSENCE_SUSPECTED"
    assert all(l.present for l in db_session.query(SourceProductLink).all())

    snap = db_session.get(SelectionSnapshot, outcome.snapshot_id)
    assert "消失比例异常" in (snap.note or "")
    assert "未标记任何记录消失" in (snap.note or "")

    # 指针仍指向第一轮（回滚语义：失败轮不得污染最后一次成功）
    assert latest_success_snapshot(db_session, SOURCE_SYSTEM).id == first.snapshot_id


def test_single_retraction_is_still_marked_absent(db_session, reader):
    """正常撤回单条记录（1/12 = 8.3%）不得被守卫误伤，必须如实标 absent。"""
    src, rdr = reader(products=_many_products(12))
    sync_source(db_session, rdr)

    delete_product(src.db_path, "src-005")
    outcome = sync_source(db_session, rdr)

    from app.models import SourceProductLink

    assert outcome.is_complete is True
    assert outcome.absent_marked == 1
    assert outcome.incomplete_reason is None
    assert outcome.pointer_advanced is True

    gone = db_session.query(SourceProductLink).filter_by(
        source_record_id="src-005").one()
    assert gone.present is False
    assert gone.absent_since is not None


def test_mass_absence_guard_needs_min_tracked(db_session, reader):
    """样本不足 MIN_TRACKED 时比例没有统计意义，守卫不启用（避免小库误伤）。"""
    src, rdr = reader()                      # 默认只有 2 条商品
    sync_source(db_session, rdr)

    delete_product(src.db_path, "src-002")   # 1/2 = 50%，超过 30%，但样本 < 10

    outcome = sync_source(db_session, rdr)

    assert outcome.is_complete is True
    assert outcome.absent_marked == 1
    assert outcome.incomplete_reason is None


def test_mass_absence_guard_is_configurable(db_session, reader, monkeypatch):
    """阈值可调：调高到 0.95 后，同一场景不再被拦下（证明常量确实生效）。"""
    import app.services.selection_sync as sync_module

    monkeypatch.setattr(sync_module, "MASS_ABSENCE_RATIO", 0.95)

    src, rdr = reader(products=_many_products(12))
    sync_source(db_session, rdr)
    for i in range(3, 13):
        delete_product(src.db_path, f"src-{i:03d}")

    outcome = sync_source(db_session, rdr)

    assert outcome.is_complete is True
    assert outcome.absent_marked == 10


# ------------------------------------------- P2.4 快照保留策略的自动执行（后置）

def _backdate_snapshot(db, snapshot_id: str, days: int) -> None:
    """把某份快照的采集时间推到保留窗口之外。

    用 naive UTC，与 ``selection_snapshots.captured_at`` 的实际列类型一致
    （生产 PostgreSQL 上实测为 ``timestamp without time zone``）——
    若这里塞 aware 时间，就会造出"只在 PG 上炸"的假象。
    """
    from datetime import datetime, timedelta, timezone

    from app.models import SelectionSnapshot

    snap = db.get(SelectionSnapshot, snapshot_id)
    snap.captured_at = (
        datetime.now(timezone.utc) - timedelta(days=days)
    ).replace(tzinfo=None)
    db.commit()


def test_auto_prune_runs_after_successful_sync(db_session, reader):
    """自动清理默认开启：成功同步之后，窗口外的旧快照被真正删掉。

    这是"开关确实接通了"的实证——只断言 ``config`` 上的布尔值不够，
    那只证明常量是 True，不证明清理路径真的被执行。
    """
    from app.models import SelectionSnapshot

    src, rdr = reader()
    first = sync_source(db_session, rdr)
    assert first.status == STATUS_SUCCESS

    # 第一份快照推到 200 天前。它仍是「最新成功指针」指向的对象，
    # 所以本轮不该动它——顺便验证了指针保护在自动路径上同样生效。
    _backdate_snapshot(db_session, first.snapshot_id, 200)

    second = sync_source(db_session, rdr)

    assert second.status == STATUS_SUCCESS
    assert second.retention_error is None, second.retention_error
    assert second.retention_pruned == 1, "窗口外的旧快照应被自动清理"
    assert second.retention_kept == 1
    assert [s.id for s in db_session.query(SelectionSnapshot).all()] == [second.snapshot_id]


def test_auto_prune_keeps_the_pointer_snapshot(db_session, reader):
    """指针指向的快照即使在窗口外也必须活着（保护集优先于窗口）。"""
    from app.models import SelectionSnapshot

    src, rdr = reader()
    first = sync_source(db_session, rdr)
    _backdate_snapshot(db_session, first.snapshot_id, 400)

    # 不再同步：此时指针仍指向那份 400 天前的快照。
    from app.services.snapshot_retention import apply_retention

    outcome = apply_retention(db_session, retention_days=60, dry_run=False)

    assert outcome.snapshots_pruned == 0
    assert db_session.get(SelectionSnapshot, first.snapshot_id) is not None


def test_auto_prune_can_be_disabled(db_session, reader, monkeypatch):
    """开关可关（演练/排查用）：关掉后窗口外的旧快照一律保留。"""
    from app import config
    from app.models import SelectionSnapshot

    monkeypatch.setattr(config, "SELECTION_SNAPSHOT_AUTO_PRUNE", False)

    src, rdr = reader()
    first = sync_source(db_session, rdr)
    _backdate_snapshot(db_session, first.snapshot_id, 200)

    second = sync_source(db_session, rdr)

    assert second.status == STATUS_SUCCESS
    assert second.retention_pruned == 0
    assert second.retention_kept == 0
    assert db_session.query(SelectionSnapshot).count() == 2


def test_auto_prune_skipped_when_sync_incomplete(db_session, reader):
    """不完整快照不触发清理：宁可多留，也不在半可信的数据上做删除。"""
    from app.models import SelectionSnapshot

    src, rdr = reader()
    first = sync_source(db_session, rdr)
    _backdate_snapshot(db_session, first.snapshot_id, 200)

    empty_products(src.db_path)
    second = sync_source(db_session, rdr)

    assert second.is_complete is False
    assert second.retention_pruned == 0
    assert second.retention_kept == 0
    assert db_session.query(SelectionSnapshot).count() >= 2


def test_auto_prune_failure_does_not_change_sync_verdict(db_session, reader, monkeypatch):
    """清理是附加动作：它炸了也不能把一轮已提交的成功同步改判为失败。"""
    import app.services.snapshot_retention as retention_module

    def _boom(*args, **kwargs):
        raise RuntimeError("模拟清理失败")

    monkeypatch.setattr(retention_module, "apply_retention", _boom)

    src, rdr = reader()
    outcome = sync_source(db_session, rdr)

    assert outcome.status == STATUS_SUCCESS
    assert outcome.pointer_advanced is True
    assert outcome.retention_pruned == 0
    assert outcome.retention_error is not None
    assert "模拟清理失败" in outcome.retention_error

    from app.models import SelectionSnapshot

    assert db_session.query(SelectionSnapshot).count() == 1, "同步结果必须完好无损"
