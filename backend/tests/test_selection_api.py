"""P2.1 API：来源状态、手动同步、快照与映射查询。

边界用例（契约 §2）：
- 来源路径**只能**来自管理员本机配置，请求体传入必须无效；
- ``POST /sync`` 返回 200 不代表同步成功，判定看 ``status``。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app

from selection_source import build_source, delete_product, set_status

TABLES = ("selection_items", "selection_snapshots", "selection_sync_runs",
          "selection_sync_state", "source_product_links")


@pytest.fixture(scope="session", autouse=True)
def _ensure_schema():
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
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """把 config 的来源指向一个临时离线源库。"""
    def _wire(**kwargs):
        src = build_source(tmp_path / "src", **kwargs)
        monkeypatch.setattr(config, "SELECTION_SOURCE_PATH", str(src.db_path),
                            raising=False)
        monkeypatch.setattr(config, "SELECTION_SOURCE_PATH_DISCOVERY", "test",
                            raising=False)
        return src

    return _wire


# --------------------------------------------------------------------- status

def test_status_reports_reachable_source_and_write_refused(client, wired):
    wired()
    body = client.get("/api/v1/selection/status").json()

    assert body["configured"] is True
    assert body["probe"]["reachable"] is True
    assert body["probe"]["write_refused"] is True
    assert body["probe"]["source_review_complete"] is True
    assert body["latest_success"] is None
    assert body["last_run"] is None
    assert body["counts"]["links"] == 0
    assert body["warnings"] == []


def test_status_ok_when_source_has_records(client, wired):
    """有数据的库：code 为空、has_records=True、行数如实报出。"""
    wired()
    body = client.get("/api/v1/selection/status").json()

    assert body["probe"]["code"] is None
    assert body["probe"]["has_records"] is True
    assert body["probe"]["row_counts"]["products"] == 2
    assert body["warnings"] == []


def test_status_flags_empty_source(client, wired):
    """空 schema 库：能读、列齐、拒写自证都通过，但同步会产出 0 条。

    只报 reachable=True 会让界面显示「可用（只读）」，把「指错了库」读成
    「源库没东西」。必须单独报 SOURCE_EMPTY。
    """
    wired(products=[], trends=[], categories=[])
    body = client.get("/api/v1/selection/status").json()

    assert body["probe"]["reachable"] is True, "能打开就是能打开，不篡改可达语义"
    assert body["probe"]["code"] == "SOURCE_EMPTY"
    assert body["probe"]["has_records"] is False
    assert body["probe"]["row_counts"] == {"products": 0, "trends": 0, "categories": 0}
    assert any("SOURCE_EMPTY" in w for w in body["warnings"])
    assert body["fix_hints"], "空库必须给出可执行的修复提示"


def test_status_does_not_report_empty_when_columns_missing(client, wired):
    """缺列时不报 SOURCE_EMPTY：那是另一种病，混报会让人以为是数据问题。"""
    wired(product_columns=("id",), products=[], trends=[], categories=[])
    body = client.get("/api/v1/selection/status").json()

    assert body["probe"]["code"] != "SOURCE_EMPTY"
    assert body["probe"]["missing_required_columns"], "缺列仍要如实报出"
    assert not any("SOURCE_EMPTY" in w for w in body["warnings"])


def test_status_when_source_not_configured(client, monkeypatch):
    monkeypatch.setattr(config, "SELECTION_SOURCE_PATH", "", raising=False)
    monkeypatch.setattr(config, "SELECTION_SOURCE_PATH_DISCOVERY", "unset", raising=False)
    body = client.get("/api/v1/selection/status").json()

    assert body["configured"] is False
    assert body["probe"]["reachable"] is False
    assert body["probe"]["code"] == "SOURCE_NOT_CONFIGURED"
    assert any("不可用" in w for w in body["warnings"])
    assert body["fix_hints"], "未配置时必须给出可执行的修复提示"


def test_status_flags_missing_review_columns(client, wired):
    cols = ("id", "batch_id", "product_name", "status", "price")
    wired(product_columns=cols)
    body = client.get("/api/v1/selection/status").json()

    assert body["probe"]["source_review_complete"] is False
    assert body["probe"]["missing_review_columns"]
    assert any("生产动作必须阻止" in w for w in body["warnings"])


def test_status_flags_schema_mismatch_before_attempting_sync(client, wired):
    wired(product_columns=("id", "batch_id"))
    body = client.get("/api/v1/selection/status").json()

    assert body["probe"]["missing_required_columns"]
    assert any("SCHEMA_MISMATCH" in w for w in body["warnings"])


# ----------------------------------------------------------------------- sync

def test_sync_endpoint_creates_snapshot_and_links(client, wired):
    wired()
    resp = client.post("/api/v1/selection/sync")
    body = resp.json()

    assert resp.status_code == 200
    assert body["status"] == "SUCCESS"
    assert body["ok"] is True
    assert body["records_read"] == 4
    assert body["pointer_advanced"] is True

    status = client.get("/api/v1/selection/status").json()
    assert status["latest_success"]["id"] == body["snapshot_id"]
    assert status["counts"]["links"] == 2
    assert status["counts"]["links_present"] == 2
    assert status["last_run"]["status"] == "SUCCESS"


def test_sync_returns_200_but_failed_status_on_bad_source(client, wired):
    """铁律：HTTP 200 不等于业务成功。失败必须从 status / error_code 读出。"""
    src = wired()
    set_status(src.db_path, "src-001", "SOMETHING_NEW")

    resp = client.post("/api/v1/selection/sync")
    body = resp.json()

    assert resp.status_code == 200
    assert body["status"] == "FAILED"
    assert body["ok"] is False
    assert body["error_code"] == "UNSUPPORTED_STATUS"
    assert body["snapshot_id"] is None

    status = client.get("/api/v1/selection/status").json()
    assert status["latest_success"] is None
    assert status["last_run"]["error_code"] == "UNSUPPORTED_STATUS"
    assert status["failed_runs"] == 1


def test_sync_refuses_when_not_configured(client, monkeypatch):
    monkeypatch.setattr(config, "SELECTION_SOURCE_PATH", "", raising=False)
    resp = client.post("/api/v1/selection/sync")

    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SOURCE_NOT_CONFIGURED"

    status = client.get("/api/v1/selection/status").json()
    assert status["counts"]["snapshots"] == 0, "配置缺失不该产生 run/snapshot"


def test_sync_never_accepts_source_path_from_request(client, wired, monkeypatch):
    """契约：来源路径不得由任意 HTTP 请求提供。"""
    src = wired()
    # 请求体里塞一个"看起来更正确"的路径，必须被忽略
    resp = client.post("/api/v1/selection/sync", json={
        "selection_source_path": str(src.db_path),
        "path": str(src.db_path),
    })
    assert resp.status_code == 200

    # 现在把配置改成一个不存在的路径，再带同样请求体 —— 必须失败，
    # 证明路径确实只来自本机配置。
    monkeypatch.setattr(config, "SELECTION_SOURCE_PATH",
                        str(src.root / "missing.db"), raising=False)
    resp2 = client.post("/api/v1/selection/sync", json={
        "selection_source_path": str(src.db_path),
    })
    body2 = resp2.json()
    assert body2["status"] == "FAILED"
    assert body2["error_code"] in {"SOURCE_UNAVAILABLE", "SOURCE_NOT_CONFIGURED"}


def test_sync_is_idempotent_across_calls(client, wired):
    wired()
    first = client.post("/api/v1/selection/sync").json()
    second = client.post("/api/v1/selection/sync").json()

    assert first["source_hash"] == second["source_hash"]
    status = client.get("/api/v1/selection/status").json()
    assert status["counts"]["links"] == 2, "重复同步产生了重复映射"
    assert status["counts"]["snapshots"] == 2


# ------------------------------------------------------------ 快照与映射查询

def test_snapshot_items_and_links_endpoints(client, wired):
    src = wired()
    snapshot_id = client.post("/api/v1/selection/sync").json()["snapshot_id"]

    items = client.get(f"/api/v1/selection/snapshots/{snapshot_id}/items").json()
    assert items["total"] == 4
    kinds = {i["source_kind"] for i in items["items"]}
    assert kinds == {"product", "trend", "category"}

    only_products = client.get(
        f"/api/v1/selection/snapshots/{snapshot_id}/items", params={"kind": "product"}
    ).json()
    assert only_products["total"] == 2

    # 让一条记录消失 → links 表现为 absent
    delete_product(src.db_path, "src-002")
    client.post("/api/v1/selection/sync")

    all_links = client.get("/api/v1/selection/links").json()["items"]
    assert len(all_links) == 2
    absent = client.get("/api/v1/selection/links", params={"present": False}).json()["items"]
    assert [l["source_record_id"] for l in absent] == ["src-002"]

    status = client.get("/api/v1/selection/status").json()
    assert status["counts"]["links_absent"] == 1
    assert status["latest_success"]["is_complete"] is True


def test_snapshot_items_404_for_unknown_snapshot(client):
    resp = client.get("/api/v1/selection/snapshots/does-not-exist/items")
    assert resp.status_code == 404


def test_snapshots_endpoint_lists_history_with_missing_fields(client, wired):
    cols = ("id", "product_name", "status", "batch_id")
    wired(product_columns=cols)
    client.post("/api/v1/selection/sync")

    history = client.get("/api/v1/selection/snapshots").json()["items"]
    assert len(history) == 1
    snap = history[0]
    assert snap["source_review_complete"] is False
    assert any(f["severity"] == "review_integrity" for f in snap["missing_fields"])
    assert any(f["severity"] == "optional" for f in snap["missing_fields"])


def test_status_surfaces_guard_refusal(client, wired):
    """被一致性守卫拦下的轮次必须在 /status 显著提示，而不是静默无事发生。

    这是"未标 absent"与"真的没有记录消失"之间唯一的可见差别 ——
    如果状态接口不显示，守卫就等于失效。
    """
    products = [
        {"id": f"src-{i:03d}", "batch_id": "B1", "product_name": f"商品{i}",
         "status": "PENDING", "missing_dims": "[]", "price": 10.0}
        for i in range(1, 13)
    ]
    src = wired(products=products)

    first = client.post("/api/v1/selection/sync").json()
    assert first["status"] == "SUCCESS"
    assert first["pointer_advanced"] is True

    for i in range(3, 13):
        delete_product(src.db_path, f"src-{i:03d}")

    second = client.post("/api/v1/selection/sync").json()
    assert second["status"] == "SUCCESS"          # HTTP 层与 run 层都成功
    assert second["is_complete"] is False         # 但结论不完整
    assert second["absent_marked"] == 0
    assert second["pointer_advanced"] is False
    assert second["incomplete_reason"] == "MASS_ABSENCE_SUSPECTED"

    status = client.get("/api/v1/selection/status").json()
    assert status["last_run_snapshot"]["is_complete"] is False
    assert any("一致性守卫" in w for w in status["warnings"]), status["warnings"]
    assert any("消失比例异常" in w for w in status["warnings"]), status["warnings"]
    # 映射一条都没变成 absent
    assert status["counts"]["links_absent"] == 0
    assert status["counts"]["links_present"] == 12
