"""构造离线选品源库夹具，用于 T07 各类缺列/失联/幂等场景。

刻意做成"离线副本"：测试全部在 tmp_path 里造库，绝不触碰
``电商自动化应用开发/data/selection.db``。T07 要求用**离线源副本前后哈希**
来举证内容侧没写源库，而不是拿运行中库的 WAL 文件自然变化来说事。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

# 完整列定义（products）
PRODUCT_COLUMNS: dict[str, str] = {
    "id": "TEXT PRIMARY KEY",
    "batch_id": "TEXT",
    "product_name": "TEXT NOT NULL",
    "category_id": "TEXT",
    "source_platform": "TEXT",
    "status": "TEXT DEFAULT 'PENDING'",
    "price": "REAL",
    "sales_volume": "INTEGER",
    "total_score": "REAL",
    "recommendation": "TEXT",
    "reasoning": "TEXT",
    "confidence_level": "TEXT",
    "uncertainty": "REAL",
    "douyin_verified": "INTEGER DEFAULT 0",
    "style_tag": "TEXT",
    "created_at": "TIMESTAMP",
    # 审核完整性三列
    "missing_dims": "TEXT",
    "retracted_at": "TIMESTAMP",
    "retraction_reason": "TEXT",
    # 以下为契约 OPTIONAL 列中当前夹具未显式展示取值者
    "image_url": "TEXT",
    "product_url": "TEXT",
    "sourcing_cost": "REAL",
    "cross_platform_reviewed_at": "TIMESTAMP",
    "douyin_reviewed_at": "TIMESTAMP",
}

REVIEW_COLUMNS = ("missing_dims", "retracted_at", "retraction_reason")

TREND_COLUMNS: dict[str, str] = {
    "id": "TEXT PRIMARY KEY",
    "keyword": "TEXT NOT NULL",
    "heat_score": "INTEGER",
    "trend_direction": "TEXT",
    "batch_id": "TEXT",
    "captured_at": "TIMESTAMP",
}

CATEGORY_COLUMNS: dict[str, str] = {
    "id": "TEXT PRIMARY KEY",
    "category_name": "TEXT NOT NULL",
    "opportunity_score": "REAL",
    "batch_id": "TEXT",
    "analyzed_at": "TIMESTAMP",
}

DEFAULT_CONFIG = """\
\"\"\"源工程配置（夹具）\"\"\"
import os

OWNER_PREFERENCES = {
    "target_audience": "20-30岁年轻男性",
    "blocked_categories": ["香水"],
}
PLATFORM_FEE_RATE = 0.05
SHIPPING_COST = 3.0
MARGIN_DEADLINE = 0.10
CATEGORY_POOL_PATH = os.path.join(os.path.dirname(__file__), "data", "category_pool.json")
"""

# 带副作用的"配置代码"：若内容侧真的执行了它，会留下这个文件名。
SIDE_EFFECT_MARKER = "_config_was_executed.marker"
SIDE_EFFECT_CONFIG = f"""\
import pathlib
pathlib.Path(__file__).with_name("{SIDE_EFFECT_MARKER}").write_text("executed")

OWNER_PREFERENCES = {{"target_audience": "20-30岁年轻男性"}}
PLATFORM_FEE_RATE = 0.05
"""


@dataclass(frozen=True)
class SourcePaths:
    db_path: Path
    config_path: Path
    root: Path


def build_source(
    root: Path,
    *,
    product_columns: tuple[str, ...] | None = None,
    products: list[dict] | None = None,
    trends: list[dict] | None = None,
    categories: list[dict] | None = None,
    config_text: str | None = DEFAULT_CONFIG,
    db_name: str = "selection.db",
) -> SourcePaths:
    """建一个离线源库副本。

    ``product_columns`` 为 None 时使用全部列；传入显式元组可模拟缺列场景。
    """
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / db_name
    cols = list(product_columns) if product_columns is not None else list(PRODUCT_COLUMNS)

    conn = sqlite3.connect(db_path)
    try:
        defs = ", ".join(f'"{c}" {PRODUCT_COLUMNS.get(c, "TEXT")}' for c in cols)
        conn.execute(f"CREATE TABLE products ({defs})")
        conn.execute(
            "CREATE TABLE trends ("
            + ", ".join(f'"{c}" {t}' for c, t in TREND_COLUMNS.items())
            + ")"
        )
        conn.execute(
            "CREATE TABLE categories ("
            + ", ".join(f'"{c}" {t}' for c, t in CATEGORY_COLUMNS.items())
            + ")"
        )

        rows = products if products is not None else [
            {"id": "src-001", "batch_id": "B1", "product_name": "银色项链",
             "status": "FULLY_APPROVED", "missing_dims": "[]", "price": 29.9},
            {"id": "src-002", "batch_id": "B1", "product_name": "方巾",
             "status": "PENDING", "missing_dims": None, "price": 19.9},
        ]
        for row in rows:
            use = {k: v for k, v in row.items() if k in cols}
            keys = ", ".join(f'"{k}"' for k in use)
            ph = ", ".join("?" for _ in use)
            conn.execute(f"INSERT INTO products ({keys}) VALUES ({ph})", list(use.values()))

        for row in (trends if trends is not None else
                    [{"id": "t-001", "keyword": "男士穿搭", "heat_score": 80}]):
            keys = ", ".join(f'"{k}"' for k in row)
            ph = ", ".join("?" for _ in row)
            conn.execute(f"INSERT INTO trends ({keys}) VALUES ({ph})", list(row.values()))

        for row in (categories if categories is not None else
                    [{"id": "c-001", "category_name": "项链", "opportunity_score": 72.0}]):
            keys = ", ".join(f'"{k}"' for k in row)
            ph = ", ".join("?" for _ in row)
            conn.execute(f"INSERT INTO categories ({keys}) VALUES ({ph})", list(row.values()))

        conn.commit()
    finally:
        conn.close()

    config_path = root / "config.py"
    if config_text is not None:
        config_path.write_text(config_text, encoding="utf-8")
    return SourcePaths(db_path=db_path, config_path=config_path, root=root)


def set_status(db_path: Path, record_id: str, status: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE products SET status = ? WHERE id = ?", (status, record_id))
        conn.commit()
    finally:
        conn.close()


def set_retracted(db_path: Path, record_id: str, value: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE products SET retracted_at = ? WHERE id = ?", (value, record_id))
        conn.commit()
    finally:
        conn.close()


def delete_product(db_path: Path, record_id: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM products WHERE id = ?", (record_id,))
        conn.commit()
    finally:
        conn.close()


def empty_products(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM products")
        conn.commit()
    finally:
        conn.close()
