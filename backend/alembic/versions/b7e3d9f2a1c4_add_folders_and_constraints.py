"""folders 表 + 素材外键 + 爆款互动字段可空（R6 手动迁移固化）

- 新增 folders 表（G-12，此前为 create_all 手动建，未纳入版本控制）
- assets.folder_id 外键 ON DELETE SET NULL（Nit6）
- viral_videos.likes/comments/shares 改可空（nit8，R6-1 曾因未迁移导致导入 500）

全部幂等：已在存量库手动执行过的语句重复执行无副作用。
SQLite 兜底场景：新库由 Base.metadata.create_all 建（已含这些结构），此处 no-op。
"""
from alembic import op

revision = "b7e3d9f2a1c4"
down_revision = "0a99c8d8ff52"
branch_labels = None
depends_on = None


def _is_pg():
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_pg():
        # SQLite 兜底：新库由 create_all 建，无需迁移
        return
    op.execute(
        "CREATE TABLE IF NOT EXISTS folders ("
        "id SERIAL PRIMARY KEY, "
        "name VARCHAR(64) UNIQUE NOT NULL, "
        "created_at TIMESTAMP DEFAULT now())"
    )
    op.execute("ALTER TABLE assets DROP CONSTRAINT IF EXISTS fk_assets_folder")
    op.execute(
        "ALTER TABLE assets ADD CONSTRAINT fk_assets_folder "
        "FOREIGN KEY (folder_id) REFERENCES folders(id) ON DELETE SET NULL"
    )
    for col in ("likes", "comments", "shares"):
        op.execute(f"ALTER TABLE viral_videos ALTER COLUMN {col} DROP NOT NULL")


def downgrade() -> None:
    if not _is_pg():
        return
    op.execute("ALTER TABLE assets DROP CONSTRAINT IF EXISTS fk_assets_folder")
    for col in ("likes", "comments", "shares"):
        op.execute(f"ALTER TABLE viral_videos ALTER COLUMN {col} SET NOT NULL")
    op.execute("DROP TABLE IF EXISTS folders")
