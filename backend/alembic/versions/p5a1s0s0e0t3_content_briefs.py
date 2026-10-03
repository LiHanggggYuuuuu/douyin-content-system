"""P5 内容任务书：``content_briefs``（契约 §3；主 PRD §8 B-01/B-02；实施手册 P5.1）

Revision ID: p5a1s0s0e0t3
Revises: p5a1s0s0e0t2
Create Date: 2026-10-03

契约 §3 原文要求「**新增表或扩展列映射上述概念**，实施者需在迁移报告中逐项说明
映射」。本迁移是 ``content_briefs`` 那一行的落地：

| 契约 §3 概念 | 本次落点 |
|---|---|
| ``content_briefs(id,product_ids,variant_ids,fact_version_ids,template_version_id,objective,status,version)`` | **新增表** ``content_briefs``，八个字段同名落列 |
| 约束「**版本改变使未渲染计划待复核**」 | ``brief_key``（业务键指纹）+ ``UniqueConstraint(brief_key, version)``；同业务键出新版本时旧版本置 ``SUPERSEDED``，P6 的 EditPlan 引用旧 ``brief_id`` 时能查出"已被取代" |
| 契约 §11 ``POST /briefs/{version}/approve``「未确认事实拒绝」 | ``unknown_facts`` 单独成列（不埋在 body 里），approve 不必解析正文 |
| 主 PRD §8 B-01「事实来源、未知项」「未确认事实不能进入最终可发布稿」 | ``unknown_facts`` / ``fact_gaps`` |
| 主 PRD §8 B-01「已批准版本」 | ``approved_at`` / ``approved_by`` |
| 主 PRD §8 B-01 输出（目标观众/主卖点/开头候选/完整口播/逐段镜头要求/拍摄清单/备选方案） | ``body``（JSON，与 ``template_versions.body`` 同法） |
| 实施手册 §9 P5「固定本次输入版本」 | ``fact_version_ids`` 存**指定版本 id**，不是"取最新" |

契约核心字段之外新增的列（``brief_key`` / ``body`` / ``body_hash`` /
``unknown_facts`` / ``fact_gaps`` / ``producer`` / ``created_by`` / ``approved_at`` /
``approved_by``）分别由「版本取代可查」「正文有落点」「同输入幂等」「缺什么要能单独拒绝」
「来源可辨」「批准要留痕」六条要求逼出来，均已在模型层 docstring 逐条说明；
它们**不改变**契约给的任何语义。

五条安全决定
------------
1. **纯新增表，不动任何既有表** —— 无回填、无 ``ALTER``、旧行零影响。
2. ⚠️ **不建外键**。``product_ids`` / ``variant_ids`` / ``fact_version_ids`` /
   ``template_version_id`` 都只是字符串或 JSON，不加 ``ForeignKey`` ——
   这是一次性**输入快照**：删掉一个商品不应把历史任务书一起级联删掉，
   否则"当时是照着什么拍的"这段证据会随上游清理而消失。与
   ``asset_products`` / ``asset_shots`` 的取舍一致。
3. ``body`` **可空**，但 ``body_hash`` **非空**：允许"先登记这一次输入、
   正文稍后生成"，但指纹必须当场就有 —— 幂等判断靠它，缺了就成了"永远新建"。
4. ``version`` 落 ``CHECK(version > 0)``：版本号从 1 起，
   0 或负数只会出现在"有人手工写库"的场景，那种行不该存在。
5. ``status`` / ``version`` 是契约给的列，**语义不在本迁移里发明** ——
   状态取值（``DRAFT`` / ``PREP`` / ``READY`` / ``APPROVED`` / ``SUPERSEDED``）
   由 ``services/content_brief.py`` 负责，迁移只保证它能存下。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p5a1s0s0e0t3"
down_revision: Union[str, None] = "p5a1s0s0e0t2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def _index_names(bind, table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind, "content_briefs"):
        return
    op.create_table(
        "content_briefs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("product_ids", sa.JSON(), nullable=False),
        sa.Column("variant_ids", sa.JSON(), nullable=False),
        sa.Column("fact_version_ids", sa.JSON(), nullable=False),
        sa.Column("template_version_id", sa.String(36), nullable=True),
        sa.Column("objective", sa.String(512), nullable=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("brief_key", sa.String(64), nullable=False),
        sa.Column("body", sa.JSON(), nullable=True),
        sa.Column("body_hash", sa.String(64), nullable=False),
        sa.Column("unknown_facts", sa.JSON(), nullable=False),
        sa.Column("fact_gaps", sa.JSON(), nullable=False),
        sa.Column("producer", sa.String(64), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=True),
        sa.Column("approved_at", sa.DateTime(), nullable=True),
        sa.Column("approved_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("brief_key", "version",
                            name="uq_content_briefs_key_version"),
        sa.CheckConstraint("version > 0", name="ck_content_briefs_version_positive"),
    )
    op.create_index("ix_content_briefs_brief_key", "content_briefs", ["brief_key"])
    op.create_index("ix_content_briefs_status", "content_briefs", ["status"])


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_table(bind, "content_briefs"):
        return
    indexes = _index_names(bind, "content_briefs")
    for name in ("ix_content_briefs_status", "ix_content_briefs_brief_key"):
        if name in indexes:
            op.drop_index(name, table_name="content_briefs")
    op.drop_table("content_briefs")
