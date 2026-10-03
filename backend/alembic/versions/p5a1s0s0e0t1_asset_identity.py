"""P5 素材身份：``assets`` 扩展列 + ``asset_products`` 多对多绑定

Revision ID: p5a1s0s0e0t1
Revises: p4a1b0r0e0a2
Create Date: 2026-10-03

契约 §3 的原文要求是「**新增表或扩展列映射上述概念**，实施者需在迁移报告中
逐项说明映射」。本次迁移正是这一句的落地：

| 契约 §3 概念 | 本次落点 |
|---|---|
| ``asset_products(asset_id,variant_id,identity_status,evidence,confirmed_by)`` | **新增表** ``asset_products``（多对多，唯一约束 ``(asset_id, variant_id)``） |
| 主 PRD §9「内容hash做精确去重」 | ``assets.content_hash``（sha256，唯一索引） |
| 主 PRD §9「资料来源标为 self_shot/licensed/reference」 | ``assets.rights_scope`` |
| P5.2「记录…拍摄时间」 | ``assets.shot_at`` |
| P5.2「…和授权信息」 | ``assets.license_note`` |

四条安全决定
------------
1. **四个新列全部 nullable** —— ``assets`` 上已有 8 行真实数据，加非空列必须给默认值，
   而任何默认值都是在替旧行**编造**一个当时不存在的观测（尤其 ``rights_scope``：
   默认 ``self_shot`` 等于替业主声明了权利）。旧行一律留 NULL。
2. **不给旧行回填 ``content_hash``** —— 旧行入库时没有算过哈希。现在补算会得到一个
   "看起来是当时的事实、其实是今天的事实"的值。去重只对新上传生效。
3. ``content_hash`` 加**唯一索引**：主 PRD 说的是"精确去重"，唯一索引是它的硬保证；
   PostgreSQL 与 SQLite 的唯一索引都允许多个 NULL，所以旧行不受影响。
4. ``asset_products`` 是**多对多**而不是 ``assets`` 上加列 —— 见模型层的长注释；
   单镜头多商品（T21）用单值列表达不了。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p5a1s0s0e0t1"
down_revision: Union[str, None] = "p4a1b0r0e0a2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: 本次给 assets 追加的列（名称 → 列定义）。新增列一律可空，理由见文件头。
_NEW_ASSET_COLUMNS: tuple[tuple[str, sa.Column], ...] = (
    ("content_hash", sa.Column("content_hash", sa.String(64), nullable=True)),
    ("rights_scope", sa.Column("rights_scope", sa.String(16), nullable=True)),
    ("shot_at", sa.Column("shot_at", sa.DateTime(), nullable=True)),
    ("license_note", sa.Column("license_note", sa.String(512), nullable=True)),
)


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def _columns_of(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def _index_names(bind, table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()

    # ---- 1) assets 扩展列（逐列判存在，可重复执行） ----
    existing = _columns_of(bind, "assets")
    for name, column in _NEW_ASSET_COLUMNS:
        if name not in existing:
            op.add_column("assets", column)

    # ---- 2) assets 上的两个索引（唯一 / 普通） ----
    indexes = _index_names(bind, "assets")
    if "ix_assets_content_hash" not in indexes:
        op.create_index("ix_assets_content_hash", "assets", ["content_hash"],
                        unique=True)
    if "ix_assets_rights_scope" not in indexes:
        op.create_index("ix_assets_rights_scope", "assets", ["rights_scope"])

    # ---- 3) asset_products（纯新增表） ----
    if _has_table(bind, "asset_products"):
        return
    op.create_table(
        "asset_products",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("asset_id", sa.Integer(), nullable=False),
        sa.Column("variant_id", sa.String(36), nullable=False),
        sa.Column("identity_status", sa.String(24), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=True),
        sa.Column("confirmed_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="CASCADE"),
        # 同一素材对同一规格只有一行 —— 重复"指认"是幂等更新，不是新增行
        sa.UniqueConstraint("asset_id", "variant_id",
                            name="uq_asset_products_asset_variant"),
    )
    op.create_index("ix_asset_products_asset_id", "asset_products", ["asset_id"])
    op.create_index("ix_asset_products_variant_id", "asset_products", ["variant_id"])


def downgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind, "asset_products"):
        op.drop_table("asset_products")

    indexes = _index_names(bind, "assets")
    for name in ("ix_assets_rights_scope", "ix_assets_content_hash"):
        if name in indexes:
            op.drop_index(name, table_name="assets")

    columns = _columns_of(bind, "assets")
    for name, _ in reversed(_NEW_ASSET_COLUMNS):
        if name in columns:
            op.drop_column("assets", name)
