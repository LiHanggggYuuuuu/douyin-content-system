"""P8.1 分析运行：新建 ``analysis_runs``

Revision ID: p8a1a0n0a0l1
Revises: p7a1m0e0t0s1
Create Date: 2026-10-11

本条迁移对应 **契约 §3 / §13** 与验收 **T31**（同表亦承载 T32–T34 的分析侧）：

    契约 §3 实体原文：

        | analysis_runs | id,dataset_hash,snapshot_ids,window,cohort_rule,stats,exclusions,
          model_output | **冻结输入，重跑生成独立运行** |

    PRD §12 L-01 原文：

        「程序先形成**冻结分析数据集**、去重、窗口选择、指标计算和分组；模型**只引用
          已提供的结果解释，不重新心算或补缺失数据**。报告每条结论引用分析运行 ID、
          样本 ID 和指标，区分事实、解释假设、行动建议。」

    PRD §12 L-02 原文：

        「每组**不足 5 个独立 Publication 只输出观察**；达到 5 条也**只具备生成候选行动
          的资格，不代表显著**。」

契约 §3 字段 → 落点逐项映射
----------------------------

| 契约 §3 字段 | 本次落点 |
|---|---|
| ``id`` | 同名列（``String(36)``） |
| ``dataset_hash`` | 同名列（``String(64)``，带**非唯一**索引）—— 见下方安全决定 2 |
| ``snapshot_ids`` | 同名列（``JSON`` 数组，已排序） |
| ``window`` | 同名列（``JSON``：窗口名/目标偏移/容差/区间） |
| ``cohort_rule`` | 同名列（``JSON``：可比性维度） |
| ``stats`` | 同名列（``JSON``：**程序算的**中位数/范围/总量/有效样本数/总分子/总分母） |
| ``exclusions`` | 同名列（``JSON``：被剔除的样本与**原因**） |
| ``model_output`` | 同名列（``JSON`` 可空：事实/解释假设/行动建议 + 数值一致性审计） |
| —（实现新增） | ``dataset``：**冻结的有效值**（见安全决定 1） |
| —（实现新增） | ``verdict``：样本充分性判定（见安全决定 3） |
| —（实现新增） | ``model_status``：解释环节四态（``OK``/``FAILED``/``NOT_EVALUATED``/``SKIPPED``） |
| —（实现新增） | ``analysis_version`` / ``created_by`` / ``created_at``：规则版本与留痕 |

三条安全决定
------------

1. **"冻结输入"不能只存 id**：``snapshot_ids`` 是指针 —— 快照被修订（P7 §9「不同值保存
   revision」）之后，拿 id 重读会得到**与当时不同**的值。所以另存 ``dataset``（运行时
   逐条固定下来的有效值），``dataset_hash`` 对 ``dataset`` 取规范化哈希。
   ⇒ **同输入同 hash；输入被改则 hash 变**。
2. **``dataset_hash`` 上不建唯一约束**：契约要求「**重跑生成独立运行**」⇒ 同 hash 允许
   多行。加了唯一键就等于把"重跑"变成"复用旧行"，与契约直接冲突。
3. **``verdict`` 的取值集合里没有 ``SIGNIFICANT``**（写进 ``CHECK``）：L-02 明令"达到 5 条
   也不代表显著"。把"显著"这个结论**从取值域里删掉**，比在服务层加一句 `if` 更硬 ——
   绕过服务层直接 INSERT 也写不出"显著"。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p8a1a0n0a0l1"
down_revision: Union[str, None] = "p7a1m0e0t0s1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: 与 `app/models.py` 的 `ANALYSIS_VERDICTS` **同源**。⚠️ 这里刻意**再写一遍字面量**而不是
#: import 模型常量：迁移必须能独立于应用代码演进（模型日后再加取值时，本迁移仍应描述
#: 它当年建出的那个形状）。**但没有 SIGNIFICANT 这一条是语义底线，不是风格问题。**
_VERDICTS = ("NOT_EVALUATED", "OBSERVATION", "ACTION_CANDIDATE")
_MODEL_STATUSES = ("SKIPPED", "OK", "FAILED", "NOT_EVALUATED")


def _in_list(col: str, values: Sequence[str]) -> str:
    return f"{col} IN ('" + "','".join(values) + "')"


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("analysis_runs"):
        op.create_table(
            "analysis_runs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("dataset_hash", sa.String(64), nullable=False),
            sa.Column("snapshot_ids", sa.JSON(), nullable=False),
            sa.Column("dataset", sa.JSON(), nullable=False),
            sa.Column("window", sa.JSON(), nullable=False),
            sa.Column("cohort_rule", sa.JSON(), nullable=False),
            sa.Column("stats", sa.JSON(), nullable=False),
            sa.Column("exclusions", sa.JSON(), nullable=False),
            sa.Column("verdict", sa.String(24), nullable=False,
                      server_default="NOT_EVALUATED"),
            sa.Column("model_output", sa.JSON(), nullable=True),
            sa.Column("model_status", sa.String(16), nullable=False,
                      server_default="NOT_EVALUATED"),
            sa.Column("analysis_version", sa.String(32), nullable=False),
            sa.Column("created_by", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.CheckConstraint(_in_list("verdict", _VERDICTS),
                               name="ck_analysis_runs_verdict"),
            sa.CheckConstraint(_in_list("model_status", _MODEL_STATUSES),
                               name="ck_analysis_runs_model_status"),
            sa.CheckConstraint("length(dataset_hash) = 64",
                               name="ck_analysis_runs_dataset_hash_len"),
        )
        # ⚠️ **非唯一**索引（安全决定 2）：重跑生成独立运行。
        op.create_index("ix_analysis_runs_dataset_hash", "analysis_runs",
                        ["dataset_hash"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("analysis_runs"):
        op.drop_table("analysis_runs")
