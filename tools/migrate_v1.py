"""把旧版向量库（item_key 单列主键）迁移到新版（space_id + item_key 复合主键）。

    python tools/migrate_v1.py /srv/shujvku/data/derived/embeddings/vectors.sqlite3

迁移是原地重建 items 表，保留全部行；build_log 补 complete 列。
不迁移也可以——直接删库重建，代价是重新调一次 API。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

NEW_ITEMS = """
CREATE TABLE items_new (
  item_key   TEXT    NOT NULL,
  kind       TEXT    NOT NULL,
  space_id   TEXT    NOT NULL,
  input_sha  TEXT    NOT NULL,
  book_id    TEXT,
  pdf_page   INTEGER,
  ref        TEXT    NOT NULL,
  vec        BLOB    NOT NULL,
  dim        INTEGER NOT NULL,
  updated_at TEXT    NOT NULL,
  PRIMARY KEY (space_id, item_key)
);
"""


def is_old(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='items'").fetchone()
    if row is None:
        return False
    sql = (row[0] or "").lower().replace(" ", "")
    return "primarykey(space_id,item_key)" not in sql


def migrate(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        if not is_old(conn):
            print("已经是新 schema，无需迁移")
            return
        cols = [r[1] for r in conn.execute("PRAGMA table_info(items)")]
        need = ["item_key", "kind", "space_id", "input_sha", "book_id",
                "pdf_page", "ref", "vec", "dim", "updated_at"]
        missing = [c for c in need if c not in cols]
        if missing:
            raise SystemExit(f"items 表缺列 {missing}，无法自动迁移；请删库重建")

        n = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE IF EXISTS items_new")   # 上次失败可能留下残表
        conn.execute(NEW_ITEMS)
        conn.execute(
            "INSERT INTO items_new(item_key,kind,space_id,input_sha,book_id,"
            "pdf_page,ref,vec,dim,updated_at) "
            "SELECT item_key,kind,space_id,input_sha,book_id,pdf_page,ref,vec,"
            "dim,updated_at FROM items")
        conn.execute("DROP TABLE items")
        conn.execute("ALTER TABLE items_new RENAME TO items")
        conn.execute("CREATE INDEX IF NOT EXISTS items_kind  ON items(kind)")
        conn.execute("CREATE INDEX IF NOT EXISTS items_page  ON items(book_id, pdf_page)")
        conn.execute("CREATE INDEX IF NOT EXISTS items_space ON items(space_id)")

        log_cols = [r[1] for r in conn.execute("PRAGMA table_info(build_log)")]
        if log_cols and "complete" not in log_cols:
            conn.execute("ALTER TABLE build_log ADD COLUMN complete INTEGER DEFAULT 0")
        conn.commit()
        print(f"迁移完成：{n} 行")
    finally:
        conn.close()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    migrate(Path(argv[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
