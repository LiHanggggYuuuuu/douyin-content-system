"""数据修复：素材/成片路径从旧盘前缀迁移到当前项目路径（环境迁移遗留）。

把 DB 中 C:\\Users\\Administrator\\WorkBuddy\\抖音视频内容产出 前缀批量替换为当前项目根，
并校验文件存在性。仅 UPDATE 路径字段，不删任何数据。幂等可重复执行。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from app import config  # noqa: E402
from app.database import SessionLocal  # noqa: E402

OLD_PREFIX = r"C:\Users\Administrator\WorkBuddy\抖音视频内容产出"
NEW_PREFIX = str(config.PROJECT_DIR)

db = SessionLocal()
try:
    total_changed = 0
    per_table = {
        "assets": ["file_path", "proxy_path", "thumb_path"],
        "video_outs": ["file_path", "draft_path"],
        "viral_videos": ["local_path"],  # nit5：爆款本地文件路径同样可能留在旧盘
    }
    for tname, fields in per_table.items():
        # 逐行读取并判断（避免方言差异）
        cols = ", ".join(f'"{f}"' for f in fields)
        rows = db.execute(text(f'SELECT id, {cols} FROM "{tname}"')).mappings().all()
        for row in rows:
            changed = False
            updates = {}
            for f in fields:
                val = row.get(f)
                if val and OLD_PREFIX in str(val):
                    updates[f] = str(val).replace(OLD_PREFIX, NEW_PREFIX)
                    changed = True
            if changed:
                sets = ", ".join(f'"{k}" = :{k}' for k in updates)
                db.execute(text(f'UPDATE "{tname}" SET {sets} WHERE id = :id'),
                           {**updates, "id": row["id"]})
                total_changed += 1
    db.commit()
    print(f"已修复 {total_changed} 条路径记录（{OLD_PREFIX} → {NEW_PREFIX}）")

    # 校验素材文件存在性
    miss = db.execute(text(
        "SELECT id, filename, file_path FROM assets")).mappings().all()
    broken = [r for r in miss if r["file_path"] and not Path(r["file_path"]).exists()]
    print(f"素材文件缺失: {len(broken)} 条")
    for r in broken[:10]:
        print(f"  asset#{r['id']} {r['filename']}: {r['file_path']}")
finally:
    db.close()
