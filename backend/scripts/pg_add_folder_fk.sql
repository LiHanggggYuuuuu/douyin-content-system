-- PG 幂等迁移：为 assets.folder_id 补外键约束（第五轮 Nit6）
-- 说明：SQLAlchemy models 已声明 ForeignKey；新库由 create_all 自动建。
--       已存在的 PG 库需手动执行本脚本（SQLite 不支持 ADD CONSTRAINT，忽略即可）。
ALTER TABLE assets DROP CONSTRAINT IF EXISTS fk_assets_folder;
ALTER TABLE assets
    ADD CONSTRAINT fk_assets_folder
    FOREIGN KEY (folder_id) REFERENCES folders(id) ON DELETE SET NULL;
