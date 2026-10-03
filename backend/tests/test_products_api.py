"""P2.2 API：商品、规格、事实、四处核验、研究任务。

刻意验证的两条边界：
- 核验接口返回 200 **不代表**放行，判定必须看 ``allowed``；
- 源路径只能来自管理员本机配置，请求体不能指定。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app

from p22_fixtures import (  # noqa: F401  pytest 夹具需在本模块命名空间
    _ensure_schema,
    clean_p22_tables,
    db_session,
    source,
)

from selection_source import build_source, set_retracted
from app.services.selection_reader import SOURCE_SYSTEM

from p22_fixtures import TWO_SAME_NAME_PRODUCTS, P22_TABLES, SELECTION_TABLES


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """把 config 里的来源路径指向离线源副本，并返回建源入口。"""
    def _make(**kwargs):
        src = build_source(tmp_path / "src", **kwargs)
        monkeypatch.setattr(config, "SELECTION_SOURCE_PATH", str(src.db_path),
                            raising=False)
        monkeypatch.setattr(config, "SELECTION_SOURCE_SYSTEM", SOURCE_SYSTEM,
                            raising=False)
        return src

    return _make


def _prepare(client, wired, *, name="银色项链", record_id="src-001", arrived=True):
    """同步 → 建商品 → 关联 → 建规格 →（到货）→ 返回各处 id。"""
    wired(products=TWO_SAME_NAME_PRODUCTS)
    sync_resp = client.post("/api/v1/selection/sync")
    assert sync_resp.json()["status"] == "SUCCESS"

    created = client.post("/api/v1/products", json={"name": name}).json()
    product_id = created["product"]["id"]
    linked = client.post(f"/api/v1/products/{product_id}/link-source",
                         json={"source_record_id": record_id})
    assert linked.status_code == 200, linked.text

    variant = client.post(
        f"/api/v1/products/{product_id}/variants",
        json={"variant_key": "链长=45cm", "merchant_sku_id": "007"}).json()
    variant_id = variant["variant"]["id"]
    if arrived:
        client.post(f"/api/v1/variants/{variant_id}/arrival",
                    json={"arrival_state": "ARRIVED", "confirmed_by": "店主张三"})
    return product_id, variant_id


# ------------------------------------------------------------ 商品

def test_create_product_reports_same_name_without_merging(client):
    first = client.post("/api/v1/products", json={"name": "银色项链"}).json()
    assert first["same_name_products"] == []

    second = client.post("/api/v1/products", json={"name": "银色项链"}).json()
    assert second["product"]["id"] != first["product"]["id"]
    assert [p["id"] for p in second["same_name_products"]] == [first["product"]["id"]]
    assert second["merge_note"], "应当明确提示不会自动合并"


def test_list_products_can_filter_by_name(client):
    client.post("/api/v1/products", json={"name": "银色项链"})
    client.post("/api/v1/products", json={"name": "方巾"})
    items = client.get("/api/v1/products", params={"query": "项链"}).json()["items"]
    assert [p["name"] for p in items] == ["银色项链"]


def test_link_source_rejects_records_that_were_never_synced(client):
    product_id = client.post("/api/v1/products", json={"name": "银色项链"}).json()[
        "product"]["id"]
    resp = client.post(f"/api/v1/products/{product_id}/link-source",
                       json={"source_record_id": "nope-999"})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SOURCE_RECORD_NOT_SYNCED"


def test_link_candidates_lists_only_unlinked_records(client, wired):
    product_id, _ = _prepare(client, wired)
    items = client.get(
        f"/api/v1/products/{product_id}/link-candidates").json()["items"]
    ids = {x["source_record_id"] for x in items}
    assert "src-001" not in ids, "已关联的记录不应再出现在候选里"
    assert {"src-002", "src-003"} <= ids


def test_variant_requires_explicit_key(client, wired):
    product_id, _ = _prepare(client, wired)
    resp = client.post(f"/api/v1/products/{product_id}/variants",
                       json={"variant_key": "   "})
    assert resp.status_code == 422 or resp.json()["detail"]["code"] == "VARIANT_KEY_REQUIRED"


def test_duplicate_variant_returns_409(client, wired):
    product_id, _ = _prepare(client, wired)
    resp = client.post(f"/api/v1/products/{product_id}/variants",
                       json={"variant_key": "链长=45cm"})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "VARIANT_KEY_EXISTS"


def test_sku_leading_zeros_survive_the_api(client, wired):
    product_id, variant_id = _prepare(client, wired)
    variants = client.get(f"/api/v1/products/{product_id}/variants").json()["items"]
    assert variants[0]["merchant_sku_id"] == "007"


def test_ready_state_without_arrival_returns_409(client, wired):
    product_id, _ = _prepare(client, wired, arrived=False)
    resp = client.post(f"/api/v1/products/{product_id}/state",
                       json={"state": "READY"})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "VARIANT_NOT_ARRIVED"


# ------------------------------------------------------------ 事实

def test_reference_script_facts_are_rejected_by_the_api(client, wired):
    product_id, variant_id = _prepare(client, wired)
    resp = client.post(f"/api/v1/variants/{variant_id}/facts", json={
        "facts": {"material": {"value": "纯银", "source": "REFERENCE_SCRIPT"}}})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "FACT_SOURCE_FORBIDDEN"


def test_fact_versions_are_listed_newest_first(client, wired):
    product_id, variant_id = _prepare(client, wired)
    for weight in (4.0, 4.2):
        client.post(f"/api/v1/variants/{variant_id}/facts", json={
            "facts": {"weight_g": {"value": weight, "source": "OWNER_MEASURED",
                                   "evidence": ["SCALE-1"]}}})
    items = client.get(f"/api/v1/variants/{variant_id}/facts").json()["items"]
    assert [x["version"] for x in items] == [2, 1]


# ------------------------------------------------------------ 四处核验

def test_eligibility_returns_200_but_allowed_decides(client, wired):
    product_id, variant_id = _prepare(client, wired)
    resp = client.post("/api/v1/eligibility/check", json={
        "product_id": product_id, "variant_id": variant_id, "checkpoint": "PUBLISH"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["allowed"] is True and body["ok"] is True
    assert "allowed" in body["note"] or "allowed" in resp.json()["note"]


def test_eligibility_unknown_checkpoint_is_rejected(client, wired):
    product_id, variant_id = _prepare(client, wired)
    resp = client.post("/api/v1/eligibility/check", json={
        "product_id": product_id, "checkpoint": "SHIP_IT"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "UNKNOWN_CHECKPOINT"


def test_eligibility_blocks_all_four_after_source_retraction(client, wired):
    src = wired(products=TWO_SAME_NAME_PRODUCTS)
    sync_resp = client.post("/api/v1/selection/sync")
    assert sync_resp.json()["status"] == "SUCCESS"

    product_id = client.post("/api/v1/products",
                             json={"name": "银色项链"}).json()["product"]["id"]
    client.post(f"/api/v1/products/{product_id}/link-source",
                json={"source_record_id": "src-001"})
    variant_id = client.post(
        f"/api/v1/products/{product_id}/variants",
        json={"variant_key": "链长=45cm"}).json()["variant"]["id"]
    client.post(f"/api/v1/variants/{variant_id}/arrival",
                json={"arrival_state": "ARRIVED", "confirmed_by": "店主"})

    for checkpoint in ("SUBMIT", "START", "FINAL_CONFIRM", "PUBLISH"):
        body = client.post("/api/v1/eligibility/check", json={
            "product_id": product_id, "variant_id": variant_id,
            "checkpoint": checkpoint}).json()
        assert body["allowed"] is True, (checkpoint, body)
        assert body["live"]["retracted_at"] is None

    # 源侧撤回，status 不变
    set_retracted(src.db_path, "src-001", "2026-09-17 12:00:00")

    for checkpoint in ("SUBMIT", "START", "FINAL_CONFIRM", "PUBLISH"):
        body = client.post("/api/v1/eligibility/check", json={
            "product_id": product_id, "variant_id": variant_id,
            "checkpoint": checkpoint}).json()
        assert body["allowed"] is False, checkpoint
        assert body["reason_code"] == "SOURCE_RETRACTED"
        assert body["live"]["selection_status"] == "FULLY_APPROVED"
        assert body["detail"]["retract_overrides_status"] is True


def test_eligibility_endpoint_enforces_material_variant_scope(client, wired):
    """T08 接线（HTTP 层）：带了**同商品兄弟规格**的素材 ⇒ 端点必须拒绝。"""
    product_id, variant_id = _prepare(client, wired)

    sibling_id = client.post(
        f"/api/v1/products/{product_id}/variants",
        json={"variant_key": "链长=50cm", "merchant_sku_id": "008"}).json()["variant"]["id"]
    client.post(f"/api/v1/variants/{sibling_id}/arrival",
                json={"arrival_state": "ARRIVED", "confirmed_by": "店主张三"})

    bad = client.post("/api/v1/eligibility/check", json={
        "product_id": product_id, "variant_id": variant_id,
        "checkpoint": "START", "used_variant_ids": [sibling_id]}).json()
    assert bad["allowed"] is False
    assert bad["reason_code"] == "VARIANT_SCOPE_VIOLATION"
    assert bad["detail"]["offending_variant_ids"] == [sibling_id]

    good = client.post("/api/v1/eligibility/check", json={
        "product_id": product_id, "variant_id": variant_id,
        "checkpoint": "START", "used_variant_ids": [variant_id]}).json()
    assert good["allowed"] is True, (good["reason_code"], good["message"])


def _make_asset(client=None, *, rights_scope, identity_confirmed, db=None):
    """建一条素材（P5 批次 2 的字段就在 assets 上），返回 asset_id。"""
    from app.database import SessionLocal
    from app.models import Asset
    from app.services import asset_index

    with SessionLocal() as session:
        asset = Asset(filename="x.mp4", file_path="D:/not/here/x.mp4",
                      status="ready", rights_scope=rights_scope)
        session.add(asset)
        session.commit()
        session.refresh(asset)
        if identity_confirmed:
            asset_index.confirm_binding(session, asset=asset,
                                        variant_id=identity_confirmed,
                                        confirmed_by="店主张三")
            session.commit()
        return asset.id


def test_eligibility_endpoint_enforces_asset_source_rights(client, wired):
    """T21 接线（HTTP 层）：``used_asset_ids`` 指到 reference 素材 ⇒ 端点必须拒绝。

    主 PRD §9「reference绝不进入生产候选」；§10 C-01 硬过滤第一条就是"非参考素材"。
    """
    product_id, variant_id = _prepare(client, wired)
    reference_asset = _make_asset(rights_scope="reference", identity_confirmed=variant_id)

    bad = client.post("/api/v1/eligibility/check", json={
        "product_id": product_id, "variant_id": variant_id,
        "checkpoint": "START", "used_asset_ids": [str(reference_asset)]}).json()
    assert bad["allowed"] is False
    assert bad["reason_code"] == "REFERENCE_ASSET_IN_PRODUCTION"
    assert bad["detail"]["offending_asset_ids"] == [str(reference_asset)]

    good_asset = _make_asset(rights_scope="self_shot", identity_confirmed=variant_id)
    good = client.post("/api/v1/eligibility/check", json={
        "product_id": product_id, "variant_id": variant_id,
        "checkpoint": "START", "used_asset_ids": [str(good_asset)]}).json()
    assert good["allowed"] is True, (good["reason_code"], good["message"])
    assert good["detail"]["checked_asset_ids"] == [str(good_asset)]


def test_eligibility_endpoint_rejects_unconfirmed_asset_identity(client, wired):
    """T21「未知商品需人工确认」：只有候选、没有确认的素材不得进生产候选。"""
    product_id, variant_id = _prepare(client, wired)
    candidate_only = _make_asset(rights_scope="self_shot", identity_confirmed=None)

    from app.database import SessionLocal
    from app.models import Asset
    from app.services import asset_index

    with SessionLocal() as session:
        asset_index.declare_candidates(session, asset=session.get(Asset, candidate_only),
                                       variant_ids=[variant_id])
        session.commit()

    resp = client.post("/api/v1/eligibility/check", json={
        "product_id": product_id, "variant_id": variant_id,
        "checkpoint": "START", "used_asset_ids": [str(candidate_only)]}).json()
    assert resp["allowed"] is False
    assert resp["reason_code"] == "ASSET_IDENTITY_UNCONFIRMED"


def test_omitting_used_asset_ids_keeps_previous_behaviour(client, wired):
    """向后兼容：不传 ``used_asset_ids`` ⇒ 行为与接线前**完全一致**（放行）。"""
    product_id, variant_id = _prepare(client, wired)
    resp = client.post("/api/v1/eligibility/check", json={
        "product_id": product_id, "variant_id": variant_id,
        "checkpoint": "START"}).json()
    assert resp["allowed"] is True, (resp["reason_code"], resp["message"])
    assert "checked_asset_ids" not in resp["detail"]


def test_gate_checks_endpoint_exposes_history(client, wired):
    product_id, variant_id = _prepare(client, wired)
    client.post("/api/v1/eligibility/check", json={
        "product_id": product_id, "variant_id": variant_id, "checkpoint": "PUBLISH"})

    items = client.get("/api/v1/production-gate-checks",
                       params={"target_id": variant_id}).json()["items"]
    assert len(items) == 1
    assert items[0]["checkpoint"] == "PUBLISH"
    assert items[0]["allowed"] is True


def test_variant_of_another_product_is_rejected(client, wired):
    product_id, variant_id = _prepare(client, wired)
    other = client.post("/api/v1/products", json={"name": "方巾"}).json()["product"]["id"]
    resp = client.post("/api/v1/eligibility/check", json={
        "product_id": other, "variant_id": variant_id, "checkpoint": "SUBMIT"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "VARIANT_PRODUCT_MISMATCH"


# ------------------------------------------------------------ 研究任务

def test_research_task_allows_not_arrived_product(client, wired):
    product_id, variant_id = _prepare(client, wired, arrived=False)
    resp = client.post("/api/v1/research-tasks", json={
        "purpose": "SHOOT_PREP", "product_ids": [product_id]})
    assert resp.status_code == 200, resp.text
    task = resp.json()["task"]
    assert task["purpose"] == "SHOOT_PREP"
    assert task["selection_snapshot_id"], "任务必须冻结输入快照"
    assert task["preferences_version"], "任务必须冻结偏好版本"


def test_research_task_rejects_unknown_purpose(client, wired):
    product_id, _ = _prepare(client, wired)
    resp = client.post("/api/v1/research-tasks", json={
        "purpose": "GO_VIRAL", "product_ids": [product_id]})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "UNKNOWN_PURPOSE"


def test_research_task_rejects_missing_product(client):
    resp = client.post("/api/v1/research-tasks", json={
        "purpose": "RESEARCH", "product_ids": ["does-not-exist"]})
    assert resp.status_code == 404
