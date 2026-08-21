-- pgvector setup for dcc db (idempotent). Run as: psql -U postgres -d dcc -f pgvector_setup.sql
CREATE EXTENSION IF NOT EXISTS vector;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name='assets' AND column_name='embedding') THEN
        ALTER TABLE assets ADD COLUMN embedding vector(1024);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_assets_embedding_hnsw
    ON assets USING hnsw (embedding vector_cosine_ops);
