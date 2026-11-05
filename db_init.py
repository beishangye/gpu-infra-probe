#!/usr/bin/env python3
# db_init.py —— 建库：创建 db/probe.db 并执行 db/schema.sql
#
# 用法：
#   python3 db_init.py                    # 默认建在 db/probe.db
#   python3 db_init.py --db /var/lib/gpu/probe.db
#   python3 db_init.py --force            # 删掉旧库重建（会丢数据，需二次确认）
#
# 设计说明：
#   - schema.sql 里全是 CREATE ... IF NOT EXISTS，重复执行是安全的；
#   - 建表后立刻写入 user_version，方便以后做 schema 升级（见文件末尾）。

import argparse
import sqlite3
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
SCHEMA_FILE = BASE_DIR / "db" / "schema.sql"
DEFAULT_DB = BASE_DIR / "db" / "probe.db"

SCHEMA_VERSION = 1


def connect(db_path):
    """统一的连接入口：打开 WAL + 外键约束（外键默认是关的，必须每次开）"""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path=DEFAULT_DB, force=False):
    db_path = Path(db_path)

    if force and db_path.exists():
        db_path.unlink()
        # WAL 模式下还有 -wal / -shm 两个伴生文件，一并清掉，否则会残留旧数据
        for suffix in ("-wal", "-shm"):
            side = Path(str(db_path) + suffix)
            if side.exists():
                side.unlink()
        print(f"[INFO] 已删除旧库：{db_path}")

    if not SCHEMA_FILE.exists():
        print(f"[ERROR] 找不到 schema 文件：{SCHEMA_FILE}")
        return False

    conn = connect(db_path)
    try:
        with conn:
            conn.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        tables = [r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        views = [r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='view' ORDER BY name"
        )]
    finally:
        conn.close()

    print(f"[OK] 数据库就绪：{db_path}")
    print(f"     表：{', '.join(tables)}")
    print(f"     视图：{', '.join(views)}")
    print(f"     schema 版本：{SCHEMA_VERSION}")
    return True


def main():
    parser = argparse.ArgumentParser(description="初始化 gpu-infra-probe 数据库")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="数据库路径，默认 db/probe.db")
    parser.add_argument("--force", action="store_true", help="删库重建（会丢数据）")
    args = parser.parse_args()
    return 0 if init_db(args.db, force=args.force) else 1


if __name__ == "__main__":
    sys.exit(main())
