"""pgvector 就绪后：为所有已有素材批量生成语义向量。

用法: python scripts/backfill_embeddings.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text

from app.database import SessionLocal
from app.services import embedding

db = SessionLocal()
try:
    # 检查 embedding 列是否存在
    db.execute(text("SELECT embedding FROM assets LIMIT 1")).fetchall()
except Exception as e:
    print(f"pgvector 未就绪: {e}")
    sys.exit(1)

rows = db.execute(text(
    "SELECT id, filename, tags FROM assets WHERE embedding IS NULL"
)).mappings().all()
print(f"待回填 {len(rows)} 条")

n = 0
for r in rows:
    tags = r["tags"] or {}
    text_rep = embedding.asset_to_text(tags, r["filename"])
    vec = embedding.embed_text(text_rep)
    if vec is None:
        print("  ollama 不可用，中止")
        break
    db.execute(text("UPDATE assets SET embedding = CAST(:vec AS vector) WHERE id = :id"),
               {"vec": vec, "id": r["id"]})
    n += 1
    if n % 10 == 0:
        db.commit()
        print(f"  ... {n}")
db.commit()
print(f"完成，共回填 {n} 条")
