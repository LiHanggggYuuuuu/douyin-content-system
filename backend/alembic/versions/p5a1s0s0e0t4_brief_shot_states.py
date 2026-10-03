"""P5 任务书镜头进度：``content_brief_shot_states``

Revision ID: p5a1s0s0e0t4
Revises: p5a1s0s0e0t3
Create Date: 2026-10-03

本条迁移对应的是**实施手册 §9 P5.1 第 4 条 / P5.2 第 4 条**，而**不是**契约 §3 里的一行：

    P5.1 第 4 条：「拆分必拍与可替换镜头；**店主可勾选到货、已拍、待补拍**。」
    P5.2 第 4 条：「UI 提供**补拍原因**和**一键回到对应任务书条目**。」

⚠️ **必须先说清与契约 §11 的张力**（本迁移的存在理由就写在这里，免得日后被当成"多加了表"）：

契约 §11 的 API 清单里**没有**"改镜头进度"这一行，表尾还写着
「未列表的普通详情/列表 GET 可按同规范补充，**不得新增隐式业务动作**」。
所以本表 / 对应端点属于"清单外的写动作"，必须逐条论证它**不是**"隐式业务动作"：

1. **它是规格明写的显式动作，不是隐式的** —— "店主可勾选……"是实施手册的验收条目；
   "隐式"指的是"没写进规格、却偷偷改了业务状态"。这里恰恰相反：动作是**规格要求**的，
   而且**只有店主本人显式输入**才产生（无任何自动推断路径）。
2. **它没有业务副作用** —— 不加作业、不动门控、不发布、不绕过任何检查、
   不改变 ``content_briefs.body`` 与 ``body_hash``。它就是"把店主的一个勾选存下来"。
   与已列出的 ``PATCH /products/{id}``（"仅内容侧字段"）同型：**对既有资源的字段编辑**。
3. **同类先例已在库中** —— "到货状态由店主录入"同样是 §11 未列的动作，
   已按 ``POST /variants/{id}/arrival`` 落地（``product_catalog.confirm_arrival``）。
   若"到货"可以落，"已拍/待补拍"用同一纪律落，标准是一致的。
4. **替代方案（派生）不成立** —— 有人会想把"已拍"做成"存在已确认镜头"的派生值。
   但"**待补拍**"（拍过但不行）与"未拍"在只有素材的情况下**区分不出来**，
   而 P5.2 第 4 条要的"补拍原因"更是无处存放。⇒ 必须有可写字段。

**到货不在本表**：到货是商品/规格属性（主 PRD 六状态），已有既有链路，
本表只读取不复制（避免两处真相）。

契约 §3 概念 → 落点映射
------------------------

| 概念 / 要求 | 本次落点 |
|---|---|
| P5.1 第 4 条「已拍 / 待补拍」 | ``shoot_state``（``NOT_STARTED`` / ``SHOT`` / ``NEEDS_RESHOOT``），**DB 级 CHECK** 约束取值 |
| P5.1 第 4 条「到货」 | **不在本表**；读商品/规格的 ``arrival_state`` 展示（既有 ``POST /variants/{id}/arrival``） |
| P5.2 第 4 条「补拍原因」 | ``reshoot_reason``（可空 —— 规格只说"UI 提供"） |
| P5.2 第 4 条「一键回到对应任务书条目」 | ``(brief_id, seq)`` 唯一 —— ``seq`` 就是 ``body["shot_list"][i]["seq"]``，可**直接定位**回那一条 |
| 「谁勾的」（无明文，但同纪律：无记名改状态后无法追问） | ``updated_by`` 非空 |
| 并发保护（同 ``asset_shots`` / ``content_briefs`` 的 ``version``） | ``version`` + ``CHECK(version > 0)`` |

⚠️ **唯一一处外键**：``brief_id → content_briefs.id ON DELETE CASCADE``。
与 ``content_briefs`` 上"四个 id 类字段一律不建外键"**不矛盾** ——
那四个是"输入快照"（删商品不该级联删历史任务书）；而进度是任务书的
**从属状态**，任务书没了它就没有意义，级联删才是对的。

三条安全决定
------------
1. **纯新增表，不动任何既有表** —— 无回填、无 ``ALTER``、旧行零影响。
2. ``shoot_state`` 的取值用 **DB 级 CHECK** 钉住，而不是只靠服务层 if ——
   服务层换了、或有人直接写库，非法状态进不来。
3. ``body`` / ``body_hash`` **完全不受本表影响**：进度外挂，任务书正文与它的
   幂等指纹保持不可变（这是"重新勾选"不会变成"生成新任务书"的前提）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "p5a1s0s0e0t4"
down_revision: Union[str, None] = "p5a1s0s0e0t3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SHOOT_STATES = ("NOT_STARTED", "SHOT", "NEEDS_RESHOOT")


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def _index_names(bind, table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind, "content_brief_shot_states"):
        return
    op.create_table(
        "content_brief_shot_states",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("brief_id", sa.String(36),
                  sa.ForeignKey("content_briefs.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("shoot_state", sa.String(16), nullable=False),
        sa.Column("reshoot_reason", sa.String(512), nullable=True),
        sa.Column("updated_by", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("brief_id", "seq",
                            name="uq_brief_shot_states_brief_seq"),
        sa.CheckConstraint("seq > 0", name="ck_brief_shot_states_seq_positive"),
        sa.CheckConstraint("version > 0",
                           name="ck_brief_shot_states_version_positive"),
        sa.CheckConstraint(
            "shoot_state IN (" + ",".join(f"'{s}'" for s in _SHOOT_STATES) + ")",
            name="ck_brief_shot_states_state_known"),
    )
    op.create_index("ix_content_brief_shot_states_brief_id",
                    "content_brief_shot_states", ["brief_id"])


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_table(bind, "content_brief_shot_states"):
        return
    if "ix_content_brief_shot_states_brief_id" in _index_names(
            bind, "content_brief_shot_states"):
        op.drop_index("ix_content_brief_shot_states_brief_id",
                      table_name="content_brief_shot_states")
    op.drop_table("content_brief_shot_states")
