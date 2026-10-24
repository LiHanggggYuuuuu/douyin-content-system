"""遗留库夹具构造器（供迁移测试使用）。

生产库 ``data/dcc.db`` 实测状态（2026-09-16，见 P0 报告）：

- 9 张业务表：analyses / assets / decision_params / knowledges / metrics /
  tags / templates / video_outs / viral_videos
- **缺** tasks、folders（以及 P1 新增的作业表）
- **无** ``alembic_version``（从未被 Alembic 管辖）
- ``video_outs`` 缺若干后加列（P1 的发布字段/segments/subtitles/copywriting/
  binding_state，P6 的 quality_report/review_report）——
  逐列清单以 ``LEGACY_MISSING_COLUMNS`` 为准，此处**不写死条数**
  （写死的数字迟早与夹具漂移，且漂移了没有信号）
- ``viral_videos`` 缺 local_path

为避免夹具与模型定义漂移，这里不手写 DDL，而是"先按当前模型建全量，
再删除 P1 新增部分"，从而得到与生产库同形的遗留 schema。
"""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import create_engine, text

from app.database import Base
import app.models  # noqa: F401  注册全部模型

# 遗留库之后新增的表（按依赖倒序删除：子表在前）
NON_LEGACY_TABLES = (
    "tasks",
    "folders",
    "jobs",
    "job_stages",
    "job_artifacts",
    "schema_migrations_log",
    # P2 只读选品桥
    "selection_sync_state",
    "source_product_links",
    "selection_items",
    "selection_snapshots",
    "selection_sync_runs",
    # P2.2 商品与事实
    "research_tasks",
    "production_gate_checks",
    "product_fact_versions",
    "product_variants",
    "content_products",
    # P3 候选发现
    "discovery_channels",
    "discovery_capability_health",
    "discovery_rounds",
    "discovery_candidates",
    "discovery_occurrences",
    "discovery_feedback",
    "discovery_preference_proposals",
    # P4 多模态拆解（reference_videos 是输入侧，同样不在遗留库里）
    "reference_videos",
    "evidence_items",
    "breakdown_versions",
    "template_families",
    "template_versions",
    "template_transitions",
    # P5 素材身份（仅 asset_products 是新表；assets 上另有 4 个新列，
    # 见 LEGACY_MISSING_COLUMNS —— 那里才是"库里应该有、遗留库不该有"的落点）
    "asset_products",
    # P5 镜头层（纯新增表，无新列落在既有表上）
    "asset_shots",
    # P5 内容任务书（纯新增表，B 侧；同样无新列落在既有表上）
    # ⚠️ 子表在父表**之前**：content_brief_shot_states 有指向 content_briefs 的外键
    "content_brief_shot_states",
    "content_briefs",
    # P6.1 统一剪辑计划（纯新增表；无新列落在既有表上，
    # 唯一例外是 video_outs.plan_id —— 它记在 LEGACY_MISSING_COLUMNS 里）
    "edit_plans",
    # P6.4 发布记录（纯新增表，外键指向 video_outs；无新列落在既有表上，
    # 唯一例外是 metrics.publication_id —— 它记在 LEGACY_MISSING_COLUMNS 里）
    "publications",
    # P7.1 指标快照与导入批（契约 §3/§8/§9；纯新增两表，**互不建外键**，
    # 与 publications 之间也**不建外键** ⇒ 删除顺序无约束）。
    # ⚠️ 遗留库（生产库 2026-10-11 实测）里这两张表**不存在** ⇒ 必须在此登记，
    #    否则本模块的自校验会失败（那正是它存在的意义：静默造出形状错误的"遗留库"
    #    比红更难发现）。
    "metric_snapshots",
    "metric_import_batches",
    # P8.1 分析运行（契约 §3 analysis_runs；**纯新增表**，不建外键、不落新列在既有表上）。
    # ⚠️ 同一条教训：不登记就有静默造出错误形状"遗留库"的风险。
    "analysis_runs",
    # P8.2 知识与策略生命周期（契约 §3 knowledge_versions / strategy_versions；
    # `lifecycle_transitions` 是审计流水，契约未单列、映射见迁移报告）。
    # ⚠️ 同上：纯新增表，不登记就会被夹具静默造出错误形状的"遗留库"。
    "knowledge_versions",
    "strategy_versions",
    "lifecycle_transitions",
    # P8.3 选品反馈包与回执（契约 §3 selection_feedback；**纯新增表**，
    # 不建外键、不落新列在既有表上）。⚠️ 同上：不登记就会被夹具静默造出
    # 错误形状的"遗留库"，而所有"旧库能升级"的用例照样全绿。
    "selection_feedback",
    # P8.4 本店内容证据（T34 并列区；**纯新增表**）。同样必须登记 —— 漏登记时
    # 夹具会静默造出"错形状的遗留库"，而"旧库能升级"的用例全绿。
    "content_evidence",
    # P9.3 内容侧行动回执 + 任务书引用（T36 第三段；两张纯新增表）。
    # ⚠️ 子表在前：content_brief_receipt_refs 同时外键指向 content_briefs
    #    与 content_action_receipts。漏登记时本模块的自校验会**大声失败** ——
    #    P9.3 全量回归实测正是它先响的（9 条 migration/startup 用例一起红）。
    "content_brief_receipt_refs",
    "content_action_receipts",
    # P9 收尾之三 待确认参数建议（**纯新增表**，不建外键、不落新列在既有表上；
    # 同一支迁移还给 decision_params 加了 confirmed_by/confirmed_at、
    # 给 content_action_receipts 加了 supersedes_id —— 那三列属新列，
    # 遗留库不该有，与"纯新增表"是两件事，此处只登记表）。
    # ⚠️ 同上：漏登记时本模块的自校验会**大声失败**，而不是静默造出错误形状的库。
    "param_proposals",
)

# 兼容旧名（P1 时期的调用点）
P1_NEW_TABLES = NON_LEGACY_TABLES

# 遗留库中不存在的列
LEGACY_MISSING_COLUMNS = {
    # ⚠️ P5：这四个列必须真的从遗留库里删掉。否则"遗留库"其实已经带着新列，
    #    迁移里的 add_column 分支**永远不会被执行**，而用例照样全绿 ——
    #    断言在错处通过，比红更难发现。
    "assets": (
        "content_hash",
        "rights_scope",
        "shot_at",
        "license_note",
    ),
    "video_outs": (
        "publish_platform",
        "publish_link",
        "publish_title",
        "segments",
        "subtitles",
        "copywriting",
        "binding_state",
        # ⚠️ P6：与 assets 上那四列同理 —— 必须真的从遗留库删掉，
        #    否则迁移里 add_column 的那条分支永远跑不到而用例照样全绿。
        "quality_report",
        "review_report",
        # ⚠️ P6.1：``video_outs.plan_id`` 是同一种"掩盖分支"陷阱 ——
        #    遗留库本来就没有计划，留 NULL 才是历史事实。
        "plan_id",
        # ⚠️ P6.3：``video_outs.render_command`` 同理 —— 遗留成片当时**没有**
        #    渲染命令这个事实，NULL 才对。不真的从遗留库删掉，迁移里的
        #    add_column 分支就永远跑不到，而用例照样全绿。
        "render_command",
    ),
    "viral_videos": ("local_path",),
    # ⚠️ P6.4：``metrics.publication_id`` 同属"掩盖分支"陷阱 —— 遗留指标当时只有
    #    作品 id 这个归属，留 NULL 才是历史事实。不真的从遗留库删掉，
    #    迁移里的 add_column 分支就永远跑不到，而用例照样全绿。
    "metrics": ("publication_id",),
}

LEGACY_TABLES = (
    "analyses", "assets", "decision_params", "knowledges", "metrics",
    "tags", "templates", "video_outs", "viral_videos",
)


def build_legacy_db(db_path: Path, *, with_rows: bool = True) -> None:
    """在 ``db_path`` 建立遗留 schema（与生产库同形）。"""
    from sqlalchemy import inspect

    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)

    # 自校验：新增 revision 若带来新表而忘记加入 NON_LEGACY_TABLES，
    # 这里要**大声失败**，而不是安静地造出一个形状错误的"遗留库"。
    created = set(inspect(engine).get_table_names())
    uncovered = created - set(LEGACY_TABLES) - set(NON_LEGACY_TABLES)
    assert not uncovered, (
        f"以下表既不在 LEGACY_TABLES 也不在 NON_LEGACY_TABLES：{sorted(uncovered)}；"
        "请更新夹具，否则遗留库形状与生产不符"
    )

    with engine.begin() as conn:
        for t in NON_LEGACY_TABLES:
            conn.exec_driver_sql(f'DROP TABLE IF EXISTS "{t}"')
        # 索引必须先于列删除，否则 SQLite 拒绝 DROP COLUMN
        for idx in ("ix_video_outs_binding_state",
                    "ix_assets_content_hash", "ix_assets_rights_scope",
                    "ix_asset_shots_asset_id", "ix_asset_shots_status",
                    "ix_content_briefs_brief_key", "ix_content_briefs_status",
                    "ix_content_brief_shot_states_brief_id",
                    # P6.1：索引指向 plan_id，必须先于 DROP COLUMN
                    "ix_video_outs_plan_id",
                    # P6.4：同理，索引指向 metrics.publication_id
                    "ix_metrics_publication_id"):
            conn.exec_driver_sql(f'DROP INDEX IF EXISTS "{idx}"')
        for table, cols in LEGACY_MISSING_COLUMNS.items():
            for col in cols:
                conn.exec_driver_sql(f'ALTER TABLE "{table}" DROP COLUMN "{col}"')

        if with_rows:
            # 一条旧素材、一条旧成片：旧成片无商品绑定，迁移后必须标 legacy_unbound
            conn.execute(
                text(
                    "INSERT INTO assets (id, filename, file_path, duration, width, height,"
                    " fps, bitrate_kbps, file_size, aspect_ratio, has_audio, status, tags,"
                    " starred, upload_time, updated_at)"
                    " VALUES (:id, :fn, :fp, 12.0, 1080, 1920, 30.0, 3000, 12345,"
                    " '9:16', 1, 'ready', :tags, 0, '2026-08-01 10:00:00', '2026-08-01 10:00:00')"
                ),
                {"id": 1, "fn": "legacy.mp4", "fp": "D:/legacy/legacy.mp4",
                 "tags": json.dumps({"A": ["展示"]}, ensure_ascii=False)},
            )
            conn.execute(
                text(
                    "INSERT INTO video_outs (id, template_id, asset_ids, file_path, status,"
                    " created_at)"
                    " VALUES (1, NULL, :ids, 'D:/legacy/out1.mp4', '已发布', '2026-08-02 09:00:00')"
                ),
                {"ids": json.dumps([1])},
            )
            conn.execute(
                text(
                    "INSERT INTO video_outs (id, template_id, asset_ids, file_path, status,"
                    " created_at)"
                    " VALUES (2, NULL, :ids, 'D:/legacy/out2.mp4', '待微调', '2026-08-03 09:00:00')"
                ),
                {"ids": json.dumps([1])},
            )
    engine.dispose()


def table_names(db_path: Path) -> set[str]:
    return set(_connect(db_path))


def column_names(db_path: Path, table: str) -> set[str]:
    return set(_connect(db_path, table))


def row_count(db_path: Path, table: str) -> int:
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            return conn.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar_one()
    finally:
        engine.dispose()


def query_rows(db_path: Path, sql: str, **params) -> list[tuple]:
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            return list(conn.execute(text(sql), params).all())
    finally:
        engine.dispose()


def _connect(db_path: Path, table: str | None = None) -> set[str]:
    from sqlalchemy import inspect

    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        insp = inspect(engine)
        if table is None:
            return set(insp.get_table_names())
        return {c["name"] for c in insp.get_columns(table)}
    finally:
        engine.dispose()
