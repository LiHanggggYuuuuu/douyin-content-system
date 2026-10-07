"""P6.4 发布记录（Publication）：新建 ``publications`` + ``metrics`` 扩展 ``publication_id``

Revision ID: p6a1p0u0b0l1
Revises: p6a1r0e0n0d1
Create Date: 2026-10-07

本条迁移对应 **主 PRD §10 C-03（成片质检与发布）** 与 **契约 §3 / §11**、验收用例 **T26**：

    主 PRD §10 C-03 原文：

        「剪映精修后须把最终文件**重新导入为新版本并重新质检**，**发布记录指向最终
          文件 hash**；**不能用精修前的时间轴假装实际发布版本**。平台视频ID/链接、
          账号、发布时间、挂载商品和实际售价形成 **Publication**；
          **同文件多次发布是不同 Publication**。」

    T26 原文：

        **操作：** 在剪映修改已批准成片并重新导出；尝试沿用旧 QA 和哈希发布；
        将同一输出发布到两个账号。
        **预期：** 新文件重新入库与审核；发布绑定最终 hash。两次发布拥有独立
        publication_id，指标不混在作品 ID 上。

逐项映射（契约 §3 要求的"说明映射"）
------------------------------------

| 契约 ``publications`` 字段 | 本次落点 |
|---|---|
| ``id`` | 同名列（``String(36)``，即 ``publication_id``） |
| ``render_id`` | 同名列（``Integer``，**外键指向 ``video_outs.id``**）|
| ``account_id`` / ``platform_video_id`` / ``url`` / ``published_at`` | 同名列 |
| ``product_mapping`` / ``price_context`` / ``traffic_type`` | 同名列（JSON / 枚举字符串） |
| —（实现新增）| ``file_hash``：**发布绑定的最终文件 sha256**（C-03 原文"发布记录指向最终文件 hash"）|
| —（实现新增）| ``platform`` / ``title`` / ``status`` / ``created_by`` / ``created_at``：审计与平台维度 |

| 契约 ``metric_snapshots`` 字段 | 本次落点 |
|---|---|
| ``publication_id`` | **``metrics.publication_id``**（可空、带索引）—— T26 原文「指标**不混在作品 ID 上**」 |

⚠️ **``render_versions`` 仍未建**（P5 批 7 与 P6.1 的迁移头都已论证过过渡理由），
故 ``render_id`` 指向当前承载渲染实体的 ``video_outs.id``。这与 ``video_outs.plan_id``
是同一套"扩展列映射"约定（契约 §3 表尾明写「新增表或**扩展列**映射上述概念」）。

三条安全决定
------------

1. **纯新增**：新建一张表 + 给 ``metrics`` 加**一个可空列**；**无回填、无改既有列**。
   ``metrics.publication_id`` 留 NULL 是**正确的历史事实**（P6.4 之前的指标当时只有
   作品 id 这个归属），不拿"这条作品发过哪几次"反推旧指标的发布。
2. **唯一键按契约原文**：``unique(platform, account_id, platform_video_id)``。
   ⚠️ 它**不是** ``(render_id, file_hash, account_id)`` —— 原文「**同文件多次发布是
   不同 Publication**」，按文件去重会把"同一文件发到两个账号"折成一条，
   而那两个账号的指标本来就不能合并。
3. **三个 ``CHECK``**：``status`` 取值、``traffic_type`` 四值（契约 §2 流量口径
   ``organic/paid/mixed/unknown``）、``length(file_hash) = 64``（防止把 `None`/空串
   当成"绑定了哈希"存进来）。取值集合写进数据库，不只写在服务层 ``if`` 里。

⚠️ **``metrics.publication_id`` 不建外键**：SQLite 的 ``ALTER TABLE ADD COLUMN``
不支持带外键约束，加了在隔离库上会被静默丢弃 ⇒ 模型与库不一致却没有任何信号。
与 ``video_outs.plan_id`` 同一处理。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p6a1p0u0b0l1"
down_revision: Union[str, None] = "p6a1r0e0n0d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PUBLICATION_STATUSES = ("PUBLISHED", "REMOVED")
_TRAFFIC_TYPES = ("organic", "paid", "mixed", "unknown")


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("publications"):
        op.create_table(
            "publications",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("render_id", sa.Integer(),
                      sa.ForeignKey("video_outs.id"), nullable=False),
            sa.Column("file_hash", sa.String(64), nullable=False),
            sa.Column("platform", sa.String(64), nullable=False),
            sa.Column("account_id", sa.String(64), nullable=False),
            sa.Column("platform_video_id", sa.String(128), nullable=False),
            sa.Column("url", sa.String(512), nullable=True),
            sa.Column("title", sa.String(512), nullable=True),
            sa.Column("published_at", sa.DateTime(), nullable=True),
            sa.Column("product_mapping", sa.JSON(), nullable=True),
            sa.Column("price_context", sa.JSON(), nullable=True),
            sa.Column("traffic_type", sa.String(16), nullable=False,
                      server_default="organic"),
            sa.Column("status", sa.String(16), nullable=False,
                      server_default="PUBLISHED"),
            sa.Column("created_by", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("platform", "account_id", "platform_video_id",
                                name="uq_publications_platform_account_video"),
            sa.CheckConstraint(
                "status IN ('" + "','".join(_PUBLICATION_STATUSES) + "')",
                name="ck_publications_status"),
            sa.CheckConstraint(
                "traffic_type IN ('" + "','".join(_TRAFFIC_TYPES) + "')",
                name="ck_publications_traffic_type"),
            sa.CheckConstraint("length(file_hash) = 64",
                               name="ck_publications_file_hash_len"),
        )
        op.create_index("ix_publications_render_id", "publications", ["render_id"])
        op.create_index("ix_publications_file_hash", "publications", ["file_hash"])
        op.create_index("ix_publications_account_id", "publications", ["account_id"])
        op.create_index("ix_publications_render_file", "publications",
                        ["render_id", "file_hash"])

    if insp.has_table("metrics"):
        cols = {c["name"] for c in insp.get_columns("metrics")}
        if "publication_id" not in cols:
            op.add_column("metrics", sa.Column("publication_id", sa.String(36),
                                               nullable=True))
        idx = {i["name"] for i in sa.inspect(bind).get_indexes("metrics")}
        if "ix_metrics_publication_id" not in idx:
            op.create_index("ix_metrics_publication_id", "metrics", ["publication_id"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("metrics"):
        cols = {c["name"] for c in insp.get_columns("metrics")}
        if "publication_id" in cols:
            try:
                op.drop_index("ix_metrics_publication_id", table_name="metrics")
            except Exception:  # noqa: BLE001 —— 索引不存在时也允许回退
                pass
            op.drop_column("metrics", "publication_id")
    if insp.has_table("publications"):
        op.drop_table("publications")
