"""P2.2 测试夹具：一个已同步的选品源 + 内容商品。

把「建离线源 → 同步 → 建商品 → 显式关联」这条固定链路收在一处，
免得每个用例重复。所有夹具都走**真实实现**，不打桩。
"""
from __future__ import annotations

from typing import Any

import pytest

from selection_source import build_source
from app.services.selection_reader import SOURCE_SYSTEM, SelectionReader
from app.services.selection_sync import sync_source

# 两条同名、不同批次、不同源 ID 的记录 —— T08 的准备条件
TWO_SAME_NAME_PRODUCTS: list[dict[str, Any]] = [
    {"id": "src-001", "batch_id": "B1", "product_name": "银色项链",
     "status": "FULLY_APPROVED", "missing_dims": "[]", "price": 29.9},
    {"id": "src-002", "batch_id": "B2", "product_name": "银色项链",
     "status": "FULLY_APPROVED", "missing_dims": "[]", "price": 31.0},
    {"id": "src-003", "batch_id": "B1", "product_name": "方巾",
     "status": "PENDING", "missing_dims": None, "price": 19.9},
]

P22_TABLES = (
    "production_gate_checks", "research_tasks", "product_fact_versions",
    "product_variants", "content_products",
)
SELECTION_TABLES = (
    "selection_items", "selection_snapshots", "selection_sync_runs",
    "selection_sync_state", "source_product_links",
)


@pytest.fixture(scope="session", autouse=True)
def _ensure_schema():
    from app import bootstrap
    from app.database import SessionLocal

    bootstrap.bootstrap_database(session_factory=SessionLocal)


@pytest.fixture(autouse=True)
def clean_p22_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in P22_TABLES + SELECTION_TABLES:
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
def source(tmp_path):
    """离线源副本 + 读取器。可传 products/trends/categories/config_text 覆盖。"""
    def _make(**kwargs):
        return build_source(tmp_path / "src", **kwargs)

    return _make


def sync(db, src) -> SelectionReader:
    reader = SelectionReader(src.db_path, config_path=src.config_path)
    outcome = sync_source(db, reader)
    assert outcome.status == "SUCCESS", outcome
    return reader


def make_product(db, name: str, **kwargs):
    from app.services import product_catalog as catalog

    product, same = catalog.create_product(db, name=name, **kwargs)
    return product, same


def link(db, product, record_id: str, *, reassign: bool = False):
    from app.services import product_catalog as catalog

    return catalog.link_source_record(
        db, product=product, source_system=SOURCE_SYSTEM,
        source_record_id=record_id, reassign=reassign)


def make_variant(db, product, variant_key: str, **kwargs):
    from app.services import product_catalog as catalog

    return catalog.create_variant(db, product=product, variant_key=variant_key, **kwargs)


def make_ready_product(db, src, record_id: str = "src-001", *,
                       name: str = "银色项链", arrive: bool = True):
    """建一个"该有的都有"的商品：已同步、已关联、有规格、（可选）已到货。

    这是四个检查点全通过的最小前置状态。
    """
    from app.services import product_catalog as catalog

    reader = sync(db, src)
    product, _ = make_product(db, name)
    link(db, product, record_id)
    variant = make_variant(db, product, "链长=45cm",
                           merchant_sku_id="007",
                           attributes={"chain_length_cm": 45})
    if arrive:
        catalog.confirm_arrival(db, variant, arrival_state="ARRIVED",
                                confirmed_by="店主张三")
    else:
        # T18 场景：店主已明确说过"还没到货"，而不是"没记录"
        catalog.confirm_arrival(db, variant, arrival_state="NOT_ARRIVED",
                                confirmed_by="店主张三")
    db.commit()
    return product, variant, reader


__all__ = [
    "P22_TABLES",
    "SELECTION_TABLES",
    "TWO_SAME_NAME_PRODUCTS",
    "link",
    "make_product",
    "make_ready_product",
    "make_variant",
    "sync",
]
