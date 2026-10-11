"""P7.1 指标快照与导入批：新建 ``metric_snapshots`` + ``metric_import_batches``

Revision ID: p7a1m0e0t0s1
Revises: p6a1p0u0b0l1
Create Date: 2026-10-11

本条迁移对应 **契约 §3 / §8 / §9 / §11** 与验收 **T27**、**T28**（同表亦承载 T29/T30）：

    契约 §3 两条实体原文：

        | metric_import_batches | id,file_hash,mapping_version,status,row_errors,confirmed_at
          | 同文件同映射重复幂等 |
        | metric_snapshots | id,publication_id,source,source_record_key,observed_at,period,
          scope,values,definitions,revision | 业务键唯一；修订保留旧版本 |

    契约 §8 原文（窗口）：

        「每个快照包含 observed_at、source_cutoff_at、period_start/end、aggregation、
          scope、traffic_type、definition_version……窗口计算以 source_cutoff_at 为准；
          缺截止时间的数据不得进入标准窗口比较。」
        「目标 T=published_at+24h/72h/7d；选 source_cutoff_at ∈ [T, T+tolerance]
          最早有效快照。」

    T27 原文：

        **预期：** n=2，播放=1500、赞=70，点赞率=70/1500≈4.6667%；不是 n=3，也不是取
        两条点赞率的简单平均。重复导入不改变结果。

    T28 原文：

        **预期：** 24h 窗口选择 25h，23h 不在目标后，31h 超过 6h 容差；仅有 23h/31h
        时缺窗口，不插值。72h 容差 12h，7d 容差 24h，同样选目标后最早快照；导入时间无影响。

设计决定见 ``docs/implementation-reports/design-changes/DC-03-metric-snapshots.md``。

契约 §3 字段 → 落点逐项映射
----------------------------

**``metric_snapshots``**（§3 抽象字段 → 结构化落点）：

| 契约 §3 字段 | 本次落点 |
|---|---|
| ``id`` | 同名列（``String(36)``，即 snapshot_id） |
| ``publication_id`` | 同名列（``String(36)``，可空、带索引）—— §8 ``scope=publication`` 时必填 |
| ``source`` | 同名列（``String(64)``，非空）—— §8 权威来源优先级需要"来源"可辨 |
| ``source_record_key`` | 同名列（``String(128)``，可空）—— 平台原始行键，供原始证据回溯 |
| ``observed_at`` | 同名列（``DateTime``，非空）—— 录入/采集时间 |
| ``period`` | 拆为 ``period_start`` / ``period_end`` **＋** ``source_cutoff_at``（均 ``DateTime``）。 |
| ``scope`` | 同名列（``String(16)``，非空）—— publication/product/account/store |
| ``values`` | 拆为**可空数值列**：plays/likes/comments/shares/favorites/completion_rate/ |
| | product_impressions/product_clicks/paid_orders/paid_revenue_fen/ |
| | refund_revenue_fen/ad_spend_fen。**NULL=未知**（T29「0 与 null 分开」） |
| ``definitions`` | 拆为 ``definition_version``＋``aggregation``＋``traffic_type``（§8 口径三元组）； |
| | 另留 ``raw`` JSON 存**原始行**（T30「原始证据」） |
| ``revision`` | 同名列（``Integer``，非空，默认 1） |
| —（实现新增） | ``superseded_by``：被哪条修订取代（"修订保留旧版本"，不删旧行） |
| —（实现新增） | ``import_batch_id``（可空、带索引）：回溯来源批 |
| —（实现新增） | ``video_out_id``（可空）：与既有 ``metrics.video_out_id`` 对齐 |

⚠️ **``values`` 用可空数值列而非单个 JSON**：契约 §3 表尾明写「索引键和关联键须结构化，
   不能把所有对象塞入一个任意 JSON 表」；且 T27 要 SQL 层 Σ、T29 要 0/null 可分、
   §9 要"负数/>1 拒绝"—— JSON 里这些都只能拉到 Python 算，且极易把"未知"又写成 0。

**``metric_import_batches``**：``id``/``file_hash``/``mapping_version``/``status``/
``row_errors``/``confirmed_at`` 逐字落点；另加 ``filename``/``total_rows``/
``importable_rows``/``committed_rows``/``error_rows``/``partial_note``/
``revision_policy``/``created_at``/``created_by`` 用于留痕与 PARTIAL 范围记录。

三条安全决定
------------

1. **纯新增**：只新建两张表；**不改 ``metrics``、不回填、不动既有列**。旧 ``metrics``
   与归因链路（``services/attribution.py``）**零改动** —— 二者口径不同是**已声明**的
   并存（DC-03 §2 第 8 行 / §8 第 1 条），不是遗漏。
2. **两级幂等键，粒度不同，不可混**：
   - 批级 ``unique(file_hash, mapping_version)``（§9 第 3 段 / §3）→ 重复提交**返回原批**；
   - 行级 ``unique(publication_id, source, source_cutoff_at, aggregation,
     definition_version, revision)``（§9 业务键 + §3「修订保留旧版本」）。
3. **取值约束写进数据库**（§9「负数计数和 >1 比率拒绝」「至少有一个有效指标」）：
   4 个取值集合 ``CHECK`` + 每列非负 + 比率 ∈ [0,1] + **至少一列指标非空**。
   写进库而不是只写服务层 ``if``，是为了让"绕过服务层直接 INSERT"也拦得住。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p7a1m0e0t0s1"
down_revision: Union[str, None] = "p6a1p0u0b0l1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_AGGREGATIONS = ("cumulative", "interval")
_TRAFFIC_TYPES = ("organic", "paid", "mixed", "unknown")
_SCOPES = ("publication", "product", "account", "store")
_BATCH_STATUSES = ("PREVIEW", "COMMITTED", "PARTIAL", "REJECTED")

#: 计数类指标列（非负整数，可空 ⇒ NULL=未知）
_COUNT_COLUMNS = (
    "plays", "likes", "comments", "shares", "favorites",
    "product_impressions", "product_clicks", "paid_orders",
)
#: 金额类指标列（分，非负整数，可空）
_MONEY_COLUMNS = ("paid_revenue_fen", "refund_revenue_fen", "ad_spend_fen")
#: 比率类指标列（可空浮点，∈[0,1]）
_RATE_COLUMNS = ("completion_rate",)
#: 「至少一个有效指标」的判定列（契约 §9 第 2 段）
_METRIC_COLUMNS = _COUNT_COLUMNS + _MONEY_COLUMNS + _RATE_COLUMNS


def _in_list(col: str, values: Sequence[str]) -> str:
    return f"{col} IN ('" + "','".join(values) + "')"


def _metric_columns() -> list[sa.Column]:
    cols: list[sa.Column] = [
        sa.Column("plays", sa.Integer(), nullable=True),
        sa.Column("likes", sa.Integer(), nullable=True),
        sa.Column("comments", sa.Integer(), nullable=True),
        sa.Column("shares", sa.Integer(), nullable=True),
        sa.Column("favorites", sa.Integer(), nullable=True),
        sa.Column("completion_rate", sa.Float(), nullable=True),
        sa.Column("product_impressions", sa.Integer(), nullable=True),
        sa.Column("product_clicks", sa.Integer(), nullable=True),
        sa.Column("paid_orders", sa.Integer(), nullable=True),
        sa.Column("paid_revenue_fen", sa.Integer(), nullable=True),
        sa.Column("refund_revenue_fen", sa.Integer(), nullable=True),
        sa.Column("ad_spend_fen", sa.Integer(), nullable=True),
    ]
    return cols


def _snapshot_constraints() -> list:
    cons: list = [
        sa.CheckConstraint(_in_list("aggregation", _AGGREGATIONS),
                           name="ck_metric_snapshots_aggregation"),
        sa.CheckConstraint(_in_list("traffic_type", _TRAFFIC_TYPES),
                           name="ck_metric_snapshots_traffic_type"),
        sa.CheckConstraint(_in_list("scope", _SCOPES),
                           name="ck_metric_snapshots_scope"),
        sa.CheckConstraint("revision >= 1", name="ck_metric_snapshots_revision"),
        sa.CheckConstraint(
            "completion_rate IS NULL OR (completion_rate >= 0 AND completion_rate <= 1)",
            name="ck_metric_snapshots_completion_rate"),
        # 至少一个有效指标（契约 §9 第 2 段「至少有一个有效指标」）
        sa.CheckConstraint(
            " OR ".join(f"{c} IS NOT NULL" for c in _METRIC_COLUMNS),
            name="ck_metric_snapshots_has_metric"),
    ]
    for c in _COUNT_COLUMNS + _MONEY_COLUMNS:
        cons.append(sa.CheckConstraint(f"{c} IS NULL OR {c} >= 0",
                                       name=f"ck_metric_snapshots_{c}_nonneg"))
    return cons


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("metric_snapshots"):
        op.create_table(
            "metric_snapshots",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("publication_id", sa.String(36), nullable=True),
            sa.Column("video_out_id", sa.Integer(), nullable=True),
            sa.Column("scope", sa.String(16), nullable=False,
                      server_default="publication"),
            sa.Column("source", sa.String(64), nullable=False),
            sa.Column("source_record_key", sa.String(128), nullable=True),
            sa.Column("observed_at", sa.DateTime(), nullable=False),
            sa.Column("source_cutoff_at", sa.DateTime(), nullable=False),
            sa.Column("period_start", sa.DateTime(), nullable=True),
            sa.Column("period_end", sa.DateTime(), nullable=True),
            sa.Column("aggregation", sa.String(16), nullable=False),
            sa.Column("traffic_type", sa.String(16), nullable=False),
            sa.Column("definition_version", sa.String(64), nullable=False),
            sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("superseded_by", sa.String(36), nullable=True),
            *_metric_columns(),
            sa.Column("import_batch_id", sa.String(36), nullable=True),
            sa.Column("raw", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint(
                "publication_id", "source", "source_cutoff_at", "aggregation",
                "definition_version", "revision",
                name="uq_metric_snapshots_bizkey_rev"),
            *_snapshot_constraints(),
        )
        op.create_index("ix_metric_snapshots_publication_id", "metric_snapshots",
                        ["publication_id"])
        op.create_index("ix_metric_snapshots_video_out_id", "metric_snapshots",
                        ["video_out_id"])
        op.create_index("ix_metric_snapshots_import_batch_id", "metric_snapshots",
                        ["import_batch_id"])
        #: 窗口选择的主查询面：按 publication + 截止时间取候选
        op.create_index("ix_metric_snapshots_pub_cutoff", "metric_snapshots",
                        ["publication_id", "source_cutoff_at"])

    if not insp.has_table("metric_import_batches"):
        op.create_table(
            "metric_import_batches",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("file_hash", sa.String(64), nullable=False),
            sa.Column("mapping_version", sa.String(64), nullable=False),
            sa.Column("filename", sa.String(512), nullable=True),
            sa.Column("status", sa.String(16), nullable=False,
                      server_default="PREVIEW"),
            sa.Column("total_rows", sa.Integer(), nullable=True),
            sa.Column("importable_rows", sa.Integer(), nullable=True),
            sa.Column("committed_rows", sa.Integer(), nullable=True),
            sa.Column("error_rows", sa.Integer(), nullable=True),
            sa.Column("row_errors", sa.JSON(), nullable=True),
            #: 已归一化的**可导入行**（提交时凭此写入，不必重传文件）。
            sa.Column("staged_rows", sa.JSON(), nullable=True),
            sa.Column("partial_note", sa.String(1024), nullable=True),
            sa.Column("revision_policy", sa.String(64), nullable=True),
            sa.Column("created_by", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("confirmed_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("file_hash", "mapping_version",
                                name="uq_metric_import_batches_file_mapping"),
            sa.CheckConstraint(_in_list("status", _BATCH_STATUSES),
                               name="ck_metric_import_batches_status"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("metric_snapshots"):
        op.drop_table("metric_snapshots")
    if insp.has_table("metric_import_batches"):
        op.drop_table("metric_import_batches")
