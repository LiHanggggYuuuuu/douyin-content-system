"""一次性迁移：SQLite(dcc.db) → PostgreSQL(dcc)。

用法: python scripts/migrate_sqlite_to_pg.py
PG 连接串从 backend/.env 的 DATABASE_URL 读取（密码不硬编码在脚本里）。
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

# 加载 backend/.env（DATABASE_URL 含密码，gitignored）
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

SQLITE_URL = "sqlite:///C:/Users/Administrator/WorkBuddy/抖音视频内容产出/data/dcc.db"
PG_URL = os.getenv("DATABASE_URL") or "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/dcc"

TABLES = [
    "tags", "assets", "viral_videos", "templates",
    "video_outs", "metrics", "analyses", "knowledges", "decision_params",
]

src = create_engine(SQLITE_URL)
dst = create_engine(PG_URL)

with dst.begin() as conn:
    for t in TABLES:
        conn.execute(text(f'TRUNCATE TABLE "{t}" RESTART IDENTITY CASCADE'))

total = 0
with src.connect() as s, dst.begin() as d:
    for t in TABLES:
        rows = s.execute(text(f'SELECT * FROM "{t}"')).mappings().all()
        if not rows:
            continue
        cols = list(rows[0].keys())
        qcols = [f'"{c}"' for c in cols]
        placeholders = ", ".join([f":{c}" for c in cols])
        sql = f'INSERT INTO "{t}" ({", ".join(qcols)}) VALUES ({placeholders})'
        # SQLite bool 存 0/1 int，PG 需转 bool
        def conv(row):
            return {k: (bool(v) if isinstance(v, int) and v in (0, 1) and k in
                        ("enabled", "has_audio", "starred", "locked_by_user", "is_invested") else v)
                    for k, v in row.items()}
        d.execute(text(sql), [conv(r) for r in rows])
        total += len(rows)
        print(f"  {t}: {len(rows)} rows")

print(f"done, total {total} rows")
