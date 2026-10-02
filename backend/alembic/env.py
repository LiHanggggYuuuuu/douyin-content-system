"""Alembic 迁移环境：复用 app.config.DATABASE_URL 与 app.models.Base.metadata。

用法（backend/ 目录下）：
  alembic revision --autogenerate -m "描述"   # 生成迁移
  alembic upgrade head                         # 应用
  alembic downgrade -1                         # 回退一步
"""
from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context

# 复用应用的配置（DATABASE_URL 来自 backend/.env，SQLite 兜底 / PG 切换）
from app import config as app_config
from app.database import Base
import app.models  # noqa: F401  确保所有模型注册进 Base.metadata

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _include_object(obj, name, type_, reflected, compare_to):
    """过滤掉手工 SQL 管理的对象（pgvector embedding 列 + HNSW 索引），
    避免 autogenerate 误判为「多余列/索引」而生成 drop。"""
    if type_ == "column" and name == "embedding":
        return False
    if type_ == "index" and name == "idx_assets_embedding_hnsw":
        return False
    return True


def _database_url() -> str:
    """优先使用调用方注入的 URL（程序化迁移/测试必须能指向临时库），
    其次回落到应用配置。禁止在迁移中依赖隐式的生产路径。"""
    injected = config.get_main_option("sqlalchemy.url")
    if injected:
        return injected
    return app_config.DATABASE_URL


def _common_opts() -> dict:
    return {
        "target_metadata": target_metadata,
        "include_object": _include_object,
        # SQLite 的 ALTER 能力有限：批处理模式让后续加列/改约束可生成可执行脚本
        "render_as_batch": _database_url().startswith("sqlite"),
    }


def run_migrations_offline() -> None:
    """离线模式：仅生成 SQL，不连库。"""
    context.configure(
        url=_database_url(),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **_common_opts(),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """在线模式：连接数据库执行迁移。"""
    connectable = engine_from_config(
        {"sqlalchemy.url": _database_url()},
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, **_common_opts())
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
