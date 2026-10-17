"""P8.3 选品反馈包与幂等回执：新建 ``selection_feedback``

Revision ID: p8c3f0e0d0b1
Revises: p8b2k0n0o0w1
Create Date: 2026-10-17

本条迁移对应 **契约 §3 / §13 / §11** 与验收 **T33**：

    T33 原文:

        「**操作：** 导出包含商品/来源记录/分析/窗口证据的反馈包，选品侧预览，
          店主确认一次，再重复导入。
          **预期：** 通过原业务函数应用并写 review_log；内容侧**无 SQL 写源库**；
          第二次返回**原 receipt**，不重复加分。未知商品映射**不自动应用**；
          内容侧**显式导入回执**后更新显示。」

    契约 §3 实体原文:

        | selection_feedback | id,source_links,product_ids,analysis_ids,findings,
          limitations,status,receipt | **feedback_id幂等应用** |

    契约 §13 协议原文:

        「反馈包含 schema_version、feedback_id、created_at、source_record_ids、
          content_product_ids、analysis_run_ids、metric_windows、evidence_refs、
          findings、limitations、proposed_actions。**所有字段为建议证据，不携带直接
          SQL 或执行命令**。」
        「选品侧读取包后显示：哪个商品、哪些视频/窗口、做了几次尝试、可拍性与成本、
          点击/成交证据是否可归属、建议改什么。店主确认后**通过现有业务函数**写入修正
          和 review_log；生成 receipt 含 feedback_id、applied_actions、actor、time。
          **重复包只显示既有回执，不能重复加分**。内容侧通过**显式导入回执**同步显示
          状态，**不主动改选品库**。」

    契约 §11 端点（本批落第一条；第二条是契约外显式补充）:

        | POST /selection-feedback/export | analysis_ids,product_ids | JSON＋Markdown本机包 |

契约 §3 字段 → 落点逐项映射
----------------------------

| 契约 §3 字段 | 本次落点 |
|---|---|
| ``id`` | 同名列（``String(36)``，即 ``feedback_id``） |
| ``source_links`` | 同名列（``JSON`` 数组：``source_system``/``source_record_id``/``content_product_id``/``mapping_status``） |
| ``product_ids`` | 同名列（``JSON`` 数组） |
| ``analysis_ids`` | 同名列（``JSON`` 数组，元素是 ``analysis_runs.id``） |
| ``findings`` | 同名列（``JSON`` 数组，每条带 ``analysis_run_id`` 与 ``verdict``） |
| ``limitations`` | 同名列（``JSON`` 数组，**与 findings 分开**） |
| ``status`` | 同名列（``String(24)``，``CHECK`` 两态） |
| ``receipt`` | 同名列（``JSON`` 可空：``feedback_id``/``applied_actions``/``actor``/``time``） |
| —（实现新增） | ``schema_version`` —— 契约 §13 第一项，必须有列；不然"格式变了"无从判断 |
| —（实现新增） | ``created_at`` —— 契约 §13 第三项 |
| —（实现新增） | ``metric_windows`` / ``evidence_refs`` / ``proposed_actions`` —— 契约 §13 余下三项 |
| —（实现新增） | ``preview`` —— 契约 §13 第二段"选品侧读取包后显示…"的**摘要段** |
| —（实现新增） | ``package_hash``（UNIQUE）—— **幂等导出**的键（见安全决定 1） |
| —（实现新增） | ``receipt_hash``（UNIQUE，可空）—— **幂等导入**的键（见安全决定 1） |
| —（实现新增） | ``receipt_actor`` / ``receipt_at`` —— 让"谁在什么时候确认的"可查询，不必只埋在 JSON 里 |
| —（实现新增） | ``export_files`` —— 本机包（JSON/Markdown）的路径与 sha256 |
| —（实现新增） | ``created_by`` —— 导出人 |

三条安全决定（都不是风格问题，是"换一种写法就会出现静默错误"）
----------------------------------------------------------------

**1. 幂等靠两个唯一约束，不靠"先查有没有再插入"。**

``package_hash`` 唯一 ⇒ 同输入第二次导出**返回原包**（契约 §13「重复包只显示既有
回执」）；``receipt_hash`` 唯一 ⇒ 同一份回执第二次导入**不重复应用**（T33「第二次
返回原 receipt，不重复加分」）。

"先查再插"在并发下会双写（两个请求同时查不到、同时插入）；唯一约束让数据库当场拒绝，
调用方转成"返回既有那一行"。**这是唯一能保证"不重复加分"的层次** —— 应用侧的幂等
检查（查 ``review_logs``）是第二道，不是第一道。

**2. ``RECEIPT_IMPORTED`` 必须有回执、回执人、回执时间 —— 写成单向蕴含的 CHECK。**

只写 ``status IN (...)`` 的话，可以有一行 ``RECEIPT_IMPORTED`` 但 ``receipt`` 是 NULL；
那时"内容侧显式导入回执后更新显示"就变成"显示一个没有回执的已回执状态"。单向蕴含
（``status <> 'RECEIPT_IMPORTED' OR ...``）在 SQLite 与 PG 上都能表达，也不需要触发器。

**3. 不给 ``status`` 加"已拒绝/部分应用"等取值 —— 那是 ``receipt`` 的内容。**

``status`` 只表达"内容侧知道了什么"（收到回执没有）。店主是全部应用、部分应用还是
决定不改，属于 ``receipt.applied_actions`` / ``skipped`` / ``failed``。
把两者混在一个枚举里，读的人就无法区分"店主拒绝了"和"我们没收到回执"。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "p8c3f0e0d0b1"
down_revision = "p8b2k0n0o0w1"
branch_labels = None
depends_on = None

#: **刻意再写一遍字面量**，不从 ``app.models`` 导入。
#:
#: 理由：迁移是**历史**，模型是**当下**。若迁移 import 模型常量，将来模型改了取值，
#: 这条迁移在全新库上建出的 CHECK 就会跟着变 —— 同一个 revision 在不同时间建出不同的
#: schema。字面量让"这一版到底建了什么"永久可查（跨层漂移由用例检测，不靠 import）。
_FEEDBACK_STATUSES = ("EXPORTED", "RECEIPT_IMPORTED")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ('" + "','".join(values) + "')"


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("selection_feedback"):
        return

    op.create_table(
        "selection_feedback",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("schema_version", sa.String(32), nullable=False,
                  server_default="selection-feedback/1"),
        sa.Column("package_hash", sa.String(64), nullable=False),
        sa.Column("source_links", sa.JSON(), nullable=False),
        sa.Column("product_ids", sa.JSON(), nullable=False),
        sa.Column("analysis_ids", sa.JSON(), nullable=False),
        sa.Column("metric_windows", sa.JSON(), nullable=False),
        sa.Column("evidence_refs", sa.JSON(), nullable=False),
        sa.Column("findings", sa.JSON(), nullable=False),
        sa.Column("limitations", sa.JSON(), nullable=False),
        sa.Column("proposed_actions", sa.JSON(), nullable=False),
        sa.Column("preview", sa.JSON(), nullable=False),
        sa.Column("export_files", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="EXPORTED"),
        sa.Column("receipt", sa.JSON(), nullable=True),
        sa.Column("receipt_hash", sa.String(64), nullable=True),
        sa.Column("receipt_actor", sa.String(64), nullable=True),
        sa.Column("receipt_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("package_hash", name="uq_selection_feedback_package_hash"),
        sa.UniqueConstraint("receipt_hash", name="uq_selection_feedback_receipt_hash"),
        sa.CheckConstraint(_in_list("status", _FEEDBACK_STATUSES),
                           name="ck_selection_feedback_status"),
        sa.CheckConstraint("length(package_hash) = 64",
                           name="ck_selection_feedback_package_hash_len"),
        sa.CheckConstraint("receipt_hash IS NULL OR length(receipt_hash) = 64",
                           name="ck_selection_feedback_receipt_hash_len"),
        sa.CheckConstraint(
            "status <> 'RECEIPT_IMPORTED' OR (receipt IS NOT NULL "
            "AND receipt_actor IS NOT NULL AND receipt_at IS NOT NULL)",
            name="ck_selection_feedback_receipt_present"),
    )
    op.create_index("ix_selection_feedback_status", "selection_feedback",
                    ["status", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("selection_feedback"):
        return
    op.drop_index("ix_selection_feedback_status", table_name="selection_feedback")
    op.drop_table("selection_feedback")
