"""向量库：schema、读写、矩阵加载。

四个身份字段，缺一不可：

  item_key   稳定身份   'text:<book_id>:<pdf_page>:<chunk>' / 'image:<relpath>'
  input_sha  嵌入输入指纹（实际送去嵌入的那段字节的 sha256）
  space_id   向量空间版本（模型+维度+前缀+分块规则）
  ref/book_id/pdf_page  来源关联，用于回指到页

一致性约束（Codex 二审）：
  * 删除必须带 space_id，不能只按 item_key（否则会删掉别的空间的行）
  * 读取必须带 space_id，不能只按键取当前行（否则旧向量配新行）
  * BLOB 长度必须等于 dim*4，否则拒绝加载（np.frombuffer 会静默广播）
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS vdb_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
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

CREATE INDEX IF NOT EXISTS items_kind  ON items(kind);
CREATE INDEX IF NOT EXISTS items_page  ON items(book_id, pdf_page);
CREATE INDEX IF NOT EXISTS items_space ON items(space_id);

CREATE TABLE IF NOT EXISTS build_log (
  id          INTEGER PRIMARY KEY,
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  scope       TEXT NOT NULL,
  added       INTEGER DEFAULT 0,
  updated     INTEGER DEFAULT 0,
  deleted     INTEGER DEFAULT 0,
  skipped     INTEGER DEFAULT 0,
  failed      INTEGER DEFAULT 0,
  requests    INTEGER DEFAULT 0,
  complete    INTEGER DEFAULT 0,
  note        TEXT
);
"""


class StoreError(RuntimeError):
    pass


def ro_uri(path) -> str:
    """只读 SQLite URI。路径含 # ? % 空格时也正确（as_uri 会百分号编码）。"""
    return Path(path).resolve().as_uri() + "?mode=ro"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path, read_only: bool = False):
        self.path = Path(path)
        self.read_only = read_only
        if read_only:
            # 只读指“不执行 SQL 写入”。WAL 数据库仍可能创建 -shm/-wal 伴随文件，
            # 因此 embeddings 目录必须对服务用户可写；需要零文件写入时应发布
            # 独立不可变快照，而不是把 mode=ro 当作 immutable。
            if str(self.path) == ":memory:":
                self.conn = sqlite3.connect(":memory:", check_same_thread=False)
            else:
                self.conn = sqlite3.connect(
                    ro_uri(self.path), uri=True, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA query_only=ON")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self._check_schema()
        else:
            self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self._check_schema()
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def _check_schema(self) -> None:
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='items'").fetchone()
        if row is None:
            return
        sql = (row[0] or "").lower().replace(" ", "")
        if "primarykey(space_id,item_key)" not in sql:
            raise StoreError(
                f"{self.path} 的 schema 是旧版（item_key 单列主键）。"
                "删除该文件重建，或用 tools/migrate_v1.py 迁移。")

    def close(self) -> None:
        self.conn.close()

    # ---------- meta ----------

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM vdb_meta WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return row["value"]
        except (IndexError, KeyError, TypeError):
            return row[0]

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO vdb_meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.conn.commit()

    def data_version(self) -> int:
        """本连接视角的库版本；别的连接一提交就变。用于廉价缓存失效。"""
        try:
            return int(self.conn.execute("PRAGMA data_version").fetchone()[0])
        except Exception:
            return -1

    def snapshot(self) -> tuple[str | None, str | None]:
        """(space_id, source_digest) —— 供检索侧低成本复核版本。"""
        try:
            rows = dict(self.conn.execute(
                "SELECT key, value FROM vdb_meta "
                "WHERE key IN ('space_id','source_digest')").fetchall())
        except sqlite3.Error:
            return None, None
        return rows.get("space_id"), rows.get("source_digest")

    # ---------- 读 ----------

    def existing(self, space_id: str) -> dict[str, str]:
        return dict(self.conn.execute(
            "SELECT item_key, input_sha FROM items WHERE space_id=?", (space_id,)))

    def count(self, space_id: str | None = None) -> int:
        if space_id:
            return self.conn.execute(
                "SELECT COUNT(*) FROM items WHERE space_id=?", (space_id,)).fetchone()[0]
        return self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]

    def kind_counts(self, space_id: str) -> dict[str, int]:
        return dict(self.conn.execute(
            "SELECT kind, COUNT(*) FROM items WHERE space_id=? GROUP BY kind",
            (space_id,)).fetchall())

    def rows_for_keys(self, keys: Iterable[str], space_id: str) -> dict[str, sqlite3.Row]:
        """只返回属于指定空间的行，避免旧空间向量配新行。"""
        out: dict[str, sqlite3.Row] = {}
        keys = list(keys)
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            q = ("SELECT * FROM items WHERE space_id=? AND item_key IN ("
                 + ",".join("?" * len(chunk)) + ")")
            for row in self.conn.execute(q, [space_id, *chunk]):
                out[row["item_key"]] = row
        return out

    def load_matrix(self, space_id: str, dim: int,
                    include_books: bool = False):
        """返回归一化矩阵、item_key、页关联掩码；可选附带 book_id 数组。"""
        rows = self.conn.execute(
            "SELECT item_key, vec, dim, book_id, pdf_page FROM items "
            "WHERE space_id=? ORDER BY item_key", (space_id,)).fetchall()
        if not rows:
            empty = (np.zeros((0, dim), dtype=np.float32), [],
                     np.zeros((0,), dtype=bool))
            return (*empty, np.empty((0,), dtype=object)) if include_books else empty

        bad = [r["item_key"] for r in rows if r["dim"] != dim]
        if bad:
            raise StoreError(
                f"{len(bad)} 条向量声明维度不是 {dim}（例：{bad[0]}），拒绝加载")
        wrong_type = [r["item_key"] for r in rows
                      if not isinstance(r["vec"], (bytes, bytearray, memoryview))]
        if wrong_type:
            raise StoreError(
                f"{len(wrong_type)} 条向量不是 BLOB（例：{wrong_type[0]}），拒绝加载")
        short = [r["item_key"] for r in rows
                 if len(r["vec"]) != dim * 4]
        if short:
            raise StoreError(
                f"{len(short)} 条向量字节数不等于 dim*4={dim * 4}"
                f"（例：{short[0]} 长度 {len(next(r for r in rows if r['item_key'] == short[0])['vec'])}），"
                "拒绝加载以免静默广播")

        mat = np.empty((len(rows), dim), dtype=np.float32)
        keys: list[str] = []
        has_page = np.zeros((len(rows),), dtype=bool)
        book_ids = np.empty((len(rows),), dtype=object)
        for i, r in enumerate(rows):
            mat[i] = np.frombuffer(r["vec"], dtype=np.float32, count=dim)
            keys.append(r["item_key"])
            has_page[i] = r["book_id"] is not None and r["pdf_page"] is not None
            book_ids[i] = r["book_id"]
        if not np.isfinite(mat).all():
            raise StoreError("向量含 NaN/Inf，拒绝加载")
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        result = (mat / norms, keys, has_page)
        return (*result, book_ids) if include_books else result

    # ---------- 写 ----------

    def upsert(self, rows: list[dict]) -> None:
        if not rows:
            return
        self.conn.executemany(
            "INSERT INTO items(item_key,kind,space_id,input_sha,book_id,pdf_page,"
            "ref,vec,dim,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(space_id,item_key) DO UPDATE SET "
            "kind=excluded.kind, space_id=excluded.space_id, "
            "input_sha=excluded.input_sha, book_id=excluded.book_id, "
            "pdf_page=excluded.pdf_page, ref=excluded.ref, vec=excluded.vec, "
            "dim=excluded.dim, updated_at=excluded.updated_at",
            [(r["item_key"], r["kind"], r["space_id"], r["input_sha"],
              r.get("book_id"), r.get("pdf_page"), r["ref"], r["vec"],
              r["dim"], now()) for r in rows])
        self.conn.commit()

    def delete(self, keys: Iterable[str], space_id: str) -> int:
        """必须带 space_id：只按 key 删会波及别的空间。"""
        keys = list(keys)
        n = 0
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            cur = self.conn.execute(
                "DELETE FROM items WHERE space_id=? AND item_key IN ("
                + ",".join("?" * len(chunk)) + ")", [space_id, *chunk])
            n += cur.rowcount
        self.conn.commit()
        return n

    def publish(self, keep: str, meta: dict, purge_others: bool = True) -> int:
        """原子发布：回收旧空间 + 写元数据在同一个 IMMEDIATE 事务里。"""
        purged = 0
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if purge_others:
                cur = self.conn.execute("DELETE FROM items WHERE space_id<>?", (keep,))
                purged = cur.rowcount
            for k, v in meta.items():
                self.conn.execute(
                    "INSERT INTO vdb_meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return purged

    def purge_other_spaces(self, keep: str) -> int:
        cur = self.conn.execute("DELETE FROM items WHERE space_id<>?", (keep,))
        self.conn.commit()
        return cur.rowcount

    def has_other_space_rows(self, keep: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM items WHERE space_id<>? LIMIT 1", (keep,)).fetchone() is not None

    # ---------- 日志 ----------

    def log_start(self, scope: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO build_log(started_at,scope) VALUES(?,?)", (now(), scope))
        self.conn.commit()
        return int(cur.lastrowid)

    def log_finish(self, log_id: int, **stats) -> None:
        cols = ", ".join(f"{k}=?" for k in stats)
        self.conn.execute(
            f"UPDATE build_log SET finished_at=?, {cols} WHERE id=?",
            (now(), *stats.values(), log_id))
        self.conn.commit()
