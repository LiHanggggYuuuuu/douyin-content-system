"""素材库定期快照备份（PRD 7 可靠性）。

- 数据库全表导出为 JSON（通用序列化：datetime/bytes/Decimal）
- 素材/成片/爆款文件清单（路径 + 大小 + 修改时间，供增量拷贝参考）
- 输出到 backend/backups/dcc_<时间戳>/

用法：
    python scripts/backup.py            # 备份一次
    python scripts/backup.py --path X   # 指定输出目录
"""
import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import inspect, text  # noqa: E402

from app import config  # noqa: E402
from app.database import SessionLocal  # noqa: E402


def _serialize(obj):
    """JSON 通用序列化（datetime → iso；bytes → base64 简述）。"""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, bytes):
        return f"<bytes {len(obj)}B>"
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    return str(obj)


def dump_tables(out_dir: Path) -> list[str]:
    db = SessionLocal()
    try:
        insp = inspect(db.connection())
        tables = [t for t in insp.get_table_names()
                  if not t.startswith("sqlite_") and t != "alembic_version"]
        dumped = []
        for tname in tables:
            rows = db.execute(text(f'SELECT * FROM "{tname}"')).mappings().all()
            data = [dict(r) for r in rows]
            payload = {
                "table": tname, "rows": len(data), "exported_at": datetime.now().isoformat(),
                "data": data,
            }
            out_file = out_dir / f"{tname}.json"
            out_file.write_text(json.dumps(payload, ensure_ascii=False,
                                           default=_serialize, indent=1), encoding="utf-8")
            dumped.append(f"{tname}: {len(data)} 行")
        return dumped
    finally:
        db.close()


def dump_file_manifest(out_dir: Path) -> None:
    """素材/成片/爆款文件清单（路径+大小+mtime），供备份媒介同步参考。"""
    lines = ["path\tsize_bytes\tmtime"]
    for sub in ("media", "thumbs", "viral", "outs"):
        d = config.DATA_DIR / sub
        if not d.exists():
            continue
        for f in sorted(d.rglob("*")):
            if f.is_file():
                lines.append(f"{f.as_posix()}\t{f.stat().st_size}\t"
                             f"{datetime.fromtimestamp(f.stat().st_mtime).isoformat()}")
    (out_dir / "files_manifest.tsv").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="素材库快照备份")
    ap.add_argument("--path", default="", help="输出目录（默认 backend/backups/ 下按时间戳新建）")
    args = ap.parse_args()

    backups = config.BASE_DIR / "backups"
    out_dir = Path(args.path) if args.path else backups / datetime.now().strftime("dcc_%Y%m%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        dumped = dump_tables(out_dir)
        dump_file_manifest(out_dir)
    except Exception as e:
        print(f"[备份失败] {e}")
        return 1

    print(f"✅ 备份完成 → {out_dir}")
    print("表数据：")
    for line in dumped:
        print(f"  - {line}")
    manifest = out_dir / "files_manifest.tsv"
    if manifest.exists():
        n = sum(1 for _ in manifest.open(encoding="utf-8")) - 1
        print(f"文件清单：{manifest}（{n} 个文件）")
    else:
        print("文件清单缺失")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
