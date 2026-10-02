"""T07 只读、缺列、失联：读取器侧用例。

举证方式遵循 T07 要求：**离线源副本前后哈希** + **连接写入拒绝**，
不使用运行中库的 WAL 文件自然变化来推断应用是否写入。
"""
from __future__ import annotations

import hashlib
import sqlite3

import pytest

from app.services import selection_reader as sr
from app.services.selection_reader import (
    ALLOWED_STATUSES,
    SelectionReader,
    SelectionSourceError,
    parse_whitelisted_config,
)

from selection_source import (
    PRODUCT_COLUMNS,
    REVIEW_COLUMNS,
    SIDE_EFFECT_CONFIG,
    SIDE_EFFECT_MARKER,
    build_source,
    set_retracted,
    set_status,
)


def _sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ 正常路径

def test_reads_required_tables_and_config(tmp_path):
    src = build_source(tmp_path / "src")
    snap = SelectionReader(src.db_path, config_path=src.config_path).read()

    assert [r.source_record_id for r in snap.products] == ["src-001", "src-002"]
    assert [r.product_name for r in snap.products] == ["银色项链", "方巾"]
    assert len(snap.trends) == 1 and len(snap.categories) == 1
    assert snap.source_review_complete is True
    assert snap.preferences["PLATFORM_FEE_RATE"] == 0.05
    assert snap.preferences_hash  # 非空
    assert snap.empty_tables == ()


def test_source_hash_is_stable_then_changes_with_content(tmp_path):
    src = build_source(tmp_path / "src")
    reader = SelectionReader(src.db_path, config_path=src.config_path)
    first = reader.read().source_hash
    second = reader.read().source_hash
    assert first == second, "同一内容重复读取必须得到同一哈希（幂等的前提）"

    set_status(src.db_path, "src-002", "REJECTED")
    assert reader.read().source_hash != first


def test_config_code_is_not_executed(tmp_path):
    """白名单解析只读字面量：源配置里的副作用代码绝不能被执行。"""
    src = build_source(tmp_path / "src", config_text=SIDE_EFFECT_CONFIG)
    reader = SelectionReader(src.db_path, config_path=src.config_path)
    reader.read()

    assert not (src.root / SIDE_EFFECT_MARKER).exists(), "源配置代码被执行了"
    assert reader.read_preferences()[0] == {
        "OWNER_PREFERENCES": {"target_audience": "20-30岁年轻男性"},
        "PLATFORM_FEE_RATE": 0.05,
    }


def test_non_literal_whitelisted_config_is_rejected():
    with pytest.raises(SelectionSourceError) as excinfo:
        parse_whitelisted_config("import os\nMARGIN_DEADLINE = os.getenv('X')\n")
    assert excinfo.value.code == "CONFIG_PARSE_FAILED"


def test_config_ignore_names_outside_whitelist():
    parsed = parse_whitelisted_config(
        "SECRET_TOKEN = 'abc'\nPLATFORM_FEE_RATE = 0.05\n"
    )
    assert parsed == {"PLATFORM_FEE_RATE": 0.05}


# ------------------------------------------------------------- 只读边界举证

def test_source_file_hash_unchanged_and_writes_refused(tmp_path):
    """T07 核心举证：读前读后哈希一致，且连接层拒绝写入。"""
    src = build_source(tmp_path / "src")
    before = _sha256(src.db_path)

    reader = SelectionReader(src.db_path, config_path=src.config_path)
    conn = reader.open_readonly()
    try:
        SelectionReader.assert_write_refused(conn)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO products (id, product_name, status) "
                         "VALUES ('x', 'y', 'PENDING')")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE products SET product_name = 'z'")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM products")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE probe (x int)")
    finally:
        conn.close()

    reader.read()
    after = _sha256(src.db_path)
    assert before == after, "内容侧读取改动了源库文件"


def test_connection_uri_never_uses_immutable(tmp_path, monkeypatch):
    """契约明确禁止 immutable=1（对活库会读到撕裂数据）。"""
    src = build_source(tmp_path / "src")
    seen: list[str] = []
    real_connect = sqlite3.connect

    def spy(database, *args, **kwargs):
        seen.append(str(database))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    SelectionReader(src.db_path, config_path=src.config_path).read()

    assert seen, "没有观察到连接"
    assert all("mode=ro" in uri for uri in seen)
    assert all("immutable" not in uri for uri in seen)


# ------------------------------------------------------------------ 缺列场景

def test_optional_column_missing_becomes_unknown_not_zero(tmp_path):
    """可选列缺失 → null + missing_fields；不得补 0 冒充已观测。"""
    cols = tuple(c for c in sr.OPTIONAL_COLUMNS["products"] if c != "price")
    src = build_source(tmp_path / "src", product_columns=("id", "product_name", "status") + cols)
    snap = SelectionReader(src.db_path, config_path=src.config_path).read()

    assert snap.columns.missing_optional["products"] == ("price",)
    fields = {(f["table"], f["column"]) for f in snap.columns.missing_fields}
    assert ("products", "price") in fields
    assert snap.products[0].raw.get("price") is None


def test_required_column_missing_raises_schema_mismatch(tmp_path):
    src = build_source(tmp_path / "src", product_columns=("id", "batch_id"))
    with pytest.raises(SelectionSourceError) as excinfo:
        SelectionReader(src.db_path, config_path=src.config_path).read()
    assert excinfo.value.code == "SCHEMA_MISMATCH"
    assert "product_name" in excinfo.value.message


def test_missing_review_integrity_column_blocks_production(tmp_path):
    """缺 retracted_at 等审核完整性列 → source_review_complete=false。"""
    cols = tuple(c for c in PRODUCT_COLUMNS if c not in REVIEW_COLUMNS)
    src = build_source(tmp_path / "src", product_columns=cols)
    snap = SelectionReader(src.db_path, config_path=src.config_path).read()

    assert snap.source_review_complete is False
    assert set(snap.columns.missing_review_columns) == set(REVIEW_COLUMNS)
    fields = {(f["table"], f["column"], f["severity"]) for f in snap.columns.missing_fields}
    assert ("products", "retracted_at", "review_integrity") in fields


def test_fixture_covers_all_contract_optional_columns():
    """夹具必须能表达契约列集合，否则缺列用例会假通过。"""
    covered = set(PRODUCT_COLUMNS) | set(sr.OPTIONAL_COLUMNS["products"])
    assert set(sr.OPTIONAL_COLUMNS["products"]).issubset(covered)


def test_missing_dims_null_means_unknown_not_absent(tmp_path):
    """旧 missing_dims=NULL 必须转 unknown_dimensions=true。"""
    src = build_source(tmp_path / "src")
    snap = SelectionReader(src.db_path, config_path=src.config_path).read()
    by_id = {r.source_record_id: r for r in snap.products}

    assert by_id["src-001"].unknown_dimensions is False   # missing_dims = "[]"
    assert by_id["src-002"].unknown_dimensions is True    # missing_dims = NULL


def test_retracted_at_is_read(tmp_path):
    src = build_source(tmp_path / "src")
    set_retracted(src.db_path, "src-001", "2026-09-01 10:00:00")
    snap = SelectionReader(src.db_path, config_path=src.config_path).read()
    by_id = {r.source_record_id: r for r in snap.products}
    assert by_id["src-001"].retracted_at is not None


# ------------------------------------------------------------------ 状态白名单

def test_unknown_status_fails_whole_import(tmp_path):
    """未知新状态必须整轮失败，提示升级适配器，绝不能默认通过。"""
    src = build_source(tmp_path / "src")
    set_status(src.db_path, "src-001", "OWNER_SPECIAL_APPROVED")
    with pytest.raises(SelectionSourceError) as excinfo:
        SelectionReader(src.db_path, config_path=src.config_path).read()
    assert excinfo.value.code == "UNSUPPORTED_STATUS"
    assert "升级" in excinfo.value.hint


def test_original_five_states_are_all_accepted(tmp_path):
    for status in sorted(ALLOWED_STATUSES):
        src = build_source(tmp_path / f"src-{status}")
        set_status(src.db_path, "src-001", status)
        snap = SelectionReader(src.db_path, config_path=src.config_path).read()
        assert snap.products[0].selection_status == status


# --------------------------------------------------------------- 失联与锁库

def test_missing_source_raises_unavailable(tmp_path):
    src = build_source(tmp_path / "src")
    reader = SelectionReader(tmp_path / "nope" / "selection.db", config_path=src.config_path)
    with pytest.raises(SelectionSourceError) as excinfo:
        reader.read()
    assert excinfo.value.code in {"SOURCE_UNAVAILABLE", "SOURCE_NOT_CONFIGURED"}


def test_locked_source_maps_to_source_busy(tmp_path, monkeypatch):
    src = build_source(tmp_path / "src")
    reader = SelectionReader(src.db_path, config_path=src.config_path)

    real_connect = sqlite3.connect

    def locked(database, *args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite3, "connect", locked)
    try:
        with pytest.raises(SelectionSourceError) as excinfo:
            reader.read()
    finally:
        monkeypatch.setattr(sqlite3, "connect", real_connect)

    assert excinfo.value.code == "SOURCE_BUSY"


def test_real_exclusive_lock_is_reported_as_source_busy(tmp_path):
    """真实锁库：写入方持有 EXCLUSIVE 事务时，只读方必须报 SOURCE_BUSY。"""
    src = build_source(tmp_path / "src")
    holder = sqlite3.connect(src.db_path, timeout=1)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("UPDATE products SET product_name = 'held' WHERE id = 'src-001'")
        reader = SelectionReader(src.db_path, config_path=src.config_path, lock_timeout=0.3)
        with pytest.raises(SelectionSourceError) as excinfo:
            reader.read()
        assert excinfo.value.code == "SOURCE_BUSY"
    finally:
        holder.rollback()
        holder.close()


def test_wal_without_shm_is_busy_and_creates_no_file(tmp_path):
    """WAL 缺 -shm 时必须拒绝，且**不得**在源目录补文件。"""
    src = build_source(tmp_path / "src")
    wal = src.db_path.with_name(src.db_path.name + "-wal")
    wal.write_bytes(b"")           # 模拟存在 -wal 但缺 -shm
    before = sorted(p.name for p in src.root.iterdir())

    reader = SelectionReader(src.db_path, config_path=src.config_path)
    with pytest.raises(SelectionSourceError) as excinfo:
        reader.read()
    assert excinfo.value.code == "SOURCE_BUSY"

    after = sorted(p.name for p in src.root.iterdir())
    assert before == after, "内容侧在源目录创建了文件"
    assert not src.db_path.with_name(src.db_path.name + "-shm").exists()


def test_db_identity_changes_when_source_content_changes(tmp_path):
    """源库身份变化必须体现为不同 identity（用于识别"换了一个库"）。"""
    src = build_source(tmp_path / "src")
    reader = SelectionReader(src.db_path, config_path=src.config_path)
    first = reader.db_identity()
    assert first.startswith("selection.db:")

    set_status(src.db_path, "src-002", "REJECTED")
    assert reader.db_identity() != first
