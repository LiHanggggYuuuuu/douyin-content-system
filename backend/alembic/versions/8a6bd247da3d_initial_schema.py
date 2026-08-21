"""initial schema（基线：当前 DB 已由 create_all + 手工 SQL 建成，此迁移为空操作）

Revision ID: 8a6bd247da3d
Revises:
Create Date: 2026-08-14

注：assets.embedding（pgvector）列与 idx_assets_embedding_hnsw 索引是手工 SQL 管理的，
不在 SQLAlchemy models 内，也不由 Alembic 管辖（env.py 已 include_object 过滤）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8a6bd247da3d'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """基线迁移：无操作（当前 schema 已是基线）。"""
    pass


def downgrade() -> None:
    pass
