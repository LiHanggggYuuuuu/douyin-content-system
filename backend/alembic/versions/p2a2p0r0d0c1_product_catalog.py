"""P2.2 商品与事实：content_products / product_variants / product_fact_versions
/ production_gate_checks / research_tasks

Revision ID: p2a2p0r0d0c1
Revises: p2a1s0y0n0c1
Create Date: 2026-09-17

契约 §3 核心数据实体 + §4 商品门控 + 实施手册 §6 P2.2。纯新增表，不触及既有数据。

设计要点
--------
1. **同名不自动合并**：``content_products`` 上**故意不加** name 唯一约束。
   两条不同批次、同名"银色项链"的源记录必须各自成商品，只能由人工显式关联。
2. **JSON 属性不能替代显式 id**：``product_variants`` 的身份键是人工给出的
   ``variant_key``（唯一约束 ``(product_id, variant_key)``），``attributes`` 只是描述。
3. **SKU 按字符串保存**：``merchant_sku_id`` 是 ``String``，不用任何数值类型，
   保证 ``007`` 一类前导零不丢失。
4. **事实版本不可变**：``product_fact_versions`` 只 INSERT，
   唯一约束 ``(variant_id, version)``；修订产生新版本，不 UPDATE 旧行。
5. **到货状态是店主输入**：``arrival_state`` 由接口显式写入并记录
   ``arrival_confirmed_by/at``，不存在"按日期自动认定到货"的路径。
6. **四处核验留痕**：``production_gate_checks`` 记录提交/开始/最终确认/发布
   四个检查点各自的判定与依据，使"审批失效阻止新的生产动作"可审计。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p2a2p0r0d0c1"
down_revision: Union[str, None] = "p2a1s0y0n0c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    bind = op.get_bind()

    if not _has_table(bind, "content_products"):
        op.create_table(
            "content_products",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("name", sa.String(512), nullable=False),
            sa.Column("category", sa.String(128), nullable=True),
            # 生产资格状态：只表达"内容侧做到哪一步"，不复制源审核状态
            sa.Column("production_state", sa.String(32), nullable=False,
                      server_default="DRAFT"),
            sa.Column("primary_source_link_id", sa.String(36), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("note", sa.String(512), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            # 注意：**没有** name 唯一约束 —— 契约要求源同名不自动合并
        )
        op.create_index("ix_content_products_name", "content_products", ["name"])
        op.create_index("ix_content_products_production_state",
                        "content_products", ["production_state"])

    if not _has_table(bind, "product_variants"):
        op.create_table(
            "product_variants",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("product_id", sa.String(36), nullable=False),
            # 人工确认的显式规格键（如 "链长=45cm"），是唯一性依据
            sa.Column("variant_key", sa.String(128), nullable=False),
            # 描述性属性，可查询但**不作为身份**
            sa.Column("attributes", sa.JSON(), nullable=True),
            sa.Column("merchant_product_id", sa.String(128), nullable=True),
            # 字符串保存，前导零不丢失
            sa.Column("merchant_sku_id", sa.String(128), nullable=True),
            sa.Column("physical_batch", sa.String(64), nullable=True),
            sa.Column("arrival_state", sa.String(32), nullable=False,
                      server_default="UNKNOWN"),
            sa.Column("arrival_confirmed_at", sa.DateTime(), nullable=True),
            sa.Column("arrival_confirmed_by", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("product_id", "variant_key",
                                name="uq_product_variants_product_key"),
        )
        op.create_index("ix_product_variants_product_id",
                        "product_variants", ["product_id"])
        op.create_index("ix_product_variants_sku",
                        "product_variants", ["merchant_sku_id"])

    if not _has_table(bind, "product_fact_versions"):
        op.create_table(
            "product_fact_versions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("variant_id", sa.String(36), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("facts", sa.JSON(), nullable=False),
            sa.Column("unknowns", sa.JSON(), nullable=False),
            sa.Column("facts_hash", sa.String(64), nullable=False),
            sa.Column("approved_at", sa.DateTime(), nullable=True),
            sa.Column("approved_by", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("variant_id", "version",
                                name="uq_product_fact_versions_variant_version"),
        )
        op.create_index("ix_product_fact_versions_variant_id",
                        "product_fact_versions", ["variant_id"])

    if not _has_table(bind, "production_gate_checks"):
        op.create_table(
            "production_gate_checks",
            sa.Column("id", sa.String(36), primary_key=True),
            # SUBMIT / START / FINAL_CONFIRM / PUBLISH
            sa.Column("checkpoint", sa.String(24), nullable=False),
            # PRODUCT / VARIANT / RESEARCH_TASK
            sa.Column("target_kind", sa.String(24), nullable=False),
            sa.Column("target_id", sa.String(36), nullable=False),
            sa.Column("allowed", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("reason_code", sa.String(64), nullable=True),
            sa.Column("detail", sa.JSON(), nullable=True),
            sa.Column("source_reachable", sa.Boolean(), nullable=False,
                      server_default=sa.true()),
            sa.Column("snapshot_id", sa.String(36), nullable=True),
            sa.Column("checked_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_production_gate_checks_target",
                        "production_gate_checks",
                        ["target_kind", "target_id", "checked_at"])
        op.create_index("ix_production_gate_checks_checkpoint",
                        "production_gate_checks", ["checkpoint"])

    if not _has_table(bind, "research_tasks"):
        op.create_table(
            "research_tasks",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("purpose", sa.String(64), nullable=False),
            sa.Column("target_ids", sa.JSON(), nullable=False),
            # 冻结本次输入版本：快照 id + 偏好版本
            sa.Column("selection_snapshot_id", sa.String(36), nullable=True),
            sa.Column("preferences_version", sa.String(64), nullable=True),
            sa.Column("budget", sa.JSON(), nullable=True),
            sa.Column("status", sa.String(24), nullable=False, server_default="DRAFT"),
            sa.Column("job_id", sa.String(36), nullable=True),
            sa.Column("note", sa.String(512), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_research_tasks_status", "research_tasks", ["status"])


def downgrade() -> None:
    """按依赖倒序删除。仅删本 revision 新建的表。"""
    bind = op.get_bind()
    for name in ("research_tasks", "production_gate_checks",
                 "product_fact_versions", "product_variants", "content_products"):
        if _has_table(bind, name):
            op.drop_table(name)
