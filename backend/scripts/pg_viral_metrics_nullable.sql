-- PG 幂等迁移：viral_videos 互动字段改为可空（nit8 None 语义，R6-1 修复）
-- 说明：models.py 已将 likes/comments/shares 改为 nullable=True, default=None；
--       create_all 不会 ALTER 旧表，存量 PG 表仍为 NOT NULL，需执行本脚本，
--       否则任何新建爆款记录都会因插入 NULL 触发 NotNullViolation（500）。
ALTER TABLE viral_videos ALTER COLUMN likes DROP NOT NULL;
ALTER TABLE viral_videos ALTER COLUMN comments DROP NOT NULL;
ALTER TABLE viral_videos ALTER COLUMN shares DROP NOT NULL;
