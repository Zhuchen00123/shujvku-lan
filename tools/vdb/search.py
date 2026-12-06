"""混合检索：FTS5 + 向量 + RRF。

三种模式：
  fts     复刻现有行为（trigram MATCH / LIKE 兜底，ORDER BY book_id,pdf_page）
  vec     纯语义
  hybrid  RRF 融合（默认）

一致性（Codex 二审）：
  * 源库路径用 Path.as_uri() 编码，路径含 `#` 也不会截断只读 URI
  * 每次检索都复核 (space_id, source_digest)，变了就重载矩阵
  * 向量行按 space_id 取，绝不跨空间
  * 每路排名先按页去重，RRF 不会给同一页加两次分
  * 候选先过滤"无页关联"的项，再截断，避免高分图版挤掉全部有效页
  * 向量不可用时 hybrid 退回 FTS，而不是抛异常
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from .cf import CloudflareEmbedder
from .config import Config, QUERY_PREFIX, RRF_K
from .sources import source_digest
from .store import Store, StoreError, ro_uri





@dataclass
class Hit:
    book_id: str
    pdf_page: int
    title: str
    author: str
    snippet: str
    score: float
    sources: list[str] = field(default_factory=list)
    image_paths: list[str] = field(default_factory=list)


def dedupe(seq: list[tuple[str, int]]) -> list[tuple[str, int]]:
    seen: set[tuple[str, int]] = set()
    out = []
    for key in seq:
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def rrf(rank_lists: list[list], k: int = RRF_K,
        names: tuple[str, ...] = ("fts", "vec")
        ) -> tuple[list[tuple], dict]:
    """Reciprocal Rank Fusion。

    rank_lists: 每路一个有序 key 列表（key 只需可哈希）。
    每路内部先去重，保证同一页在同一路只贡献一次。
    返回 ([(key, score), ...] 降序, {key: [来源名]})。
    """
    score: dict = {}
    seen: dict = {}
    for idx, lst in enumerate(rank_lists):
        name = names[idx] if idx < len(names) else f"rank{idx}"
        for rank, key in enumerate(dict.fromkeys(lst), 1):
            score[key] = score.get(key, 0.0) + 1.0 / (k + rank)
            seen.setdefault(key, []).append(name)
    ordered = sorted(score, key=lambda x: -score[x])
    return [(key, score[key]) for key in ordered], seen


class SearchEngine:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lib = sqlite3.connect(
            ro_uri(cfg.library_db), uri=True, check_same_thread=False)
        self.lib.row_factory = sqlite3.Row
        self.store: Store | None = None
        self._store_identity: tuple[int, int, int, int] | None = None
        for _ in range(2):
            before = self._file_identity()
            if before is None:
                break
            candidate = Store(cfg.vectors_db, read_only=True)
            after = self._file_identity()
            if before == after:
                self.store = candidate
                self._store_identity = after
                break
            candidate.close()
        else:
            raise StoreError("向量库在打开期间发生变化，请重试")
        self.space = cfg.space_id
        self._mat: np.ndarray | None = None
        self._keys: list[str] = []
        self._has_page: np.ndarray | None = None
        self._book_ids: np.ndarray | None = None
        self._snapshot: tuple[str | None, str | None] = (None, None)
        self._cache_key: tuple | None = None
        self.vector_ok = False
        self.vector_reason = ""
        self._refresh()

    # ---------- 版本校验 ----------

    def _file_identity(self) -> tuple[int, int, int, int] | None:
        try:
            st = self.cfg.vectors_db.stat()
        except OSError:
            return None
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)

    def _refresh(self) -> None:
        """复核版本，代价 O(1)。

        8,118 页上重算 source_digest 要 180+ ms，不能每次查询都做。
        用 PRAGMA data_version 做廉价失效：只有别的连接提交过、或向量库
        元数据变了，才真正重算指纹。
        """
        identity = self._file_identity()
        if self.store is not None and identity != self._store_identity:
            self.store.close()
            self.store = None
            self._store_identity = None
            self._cache_key = None
            self._mat = None
            self._keys = []
            self._has_page = None
            self._book_ids = None
        if self.store is None:
            if identity is None:
                self.vector_ok = False
                self.vector_reason = "向量库不存在"
                return
            try:
                self.store = Store(self.cfg.vectors_db, read_only=True)
                self._store_identity = identity
                self._cache_key = None
            except Exception as exc:  # noqa: BLE001
                self.vector_ok = False
                self.vector_reason = f"向量库打开失败：{type(exc).__name__}"
                return
        snap = self.store.snapshot()
        cache_key = (snap, self._lib_version(), self.store.data_version())
        if cache_key == self._cache_key:
            return
        # 版本变了就丢矩阵：不只是 meta 变，向量库新增/删除行也算
        self._mat = None
        self._keys = []
        self._has_page = None
        self._book_ids = None
        try:
            self._validate(snap, cache_key)
        except sqlite3.Error as exc:
            # 读不到就别猜：本次关闭向量分支，且不记账（下次重试）
            self._cache_key = None
            self.vector_ok = False
            self.vector_reason = f"版本校验失败：{exc}"

    def _lib_version(self) -> int | None:
        try:
            return int(self.lib.execute("PRAGMA data_version").fetchone()[0])
        except sqlite3.Error:
            return None

    def _validate(self, snap: tuple, cache_key: tuple) -> None:
        self._snapshot = snap

        space_id, digest = self._snapshot
        if space_id != self.space:
            self.vector_ok = False
            self.vector_reason = f"向量空间不匹配：库 {space_id} / 当前 {self.space}"
            self._cache_key = cache_key
            return
        live = source_digest(self.lib)
        if digest != live:
            self.vector_ok = False
            self.vector_reason = "源库快照已变更，向量可能过期"
            self._cache_key = cache_key
            return
        self.vector_ok = True
        self.vector_reason = ""
        self._cache_key = cache_key      # 只有校验成功才记账

    # ---------- FTS ----------

    def _terms(self, q: str) -> list[str]:
        return [t for t in q.replace("\u3000", " ").split() if t]

    def fts_rank(self, q: str, limit: int = 50,
                 book_id: str | None = None) -> list[tuple[str, int]]:
        terms = self._terms(q)
        if not terms:
            return []
        where, args = [], []
        if book_id is not None:
            where.append("p.book_id=?")
            args.append(book_id)
        for t in terms:
            if len(t) >= 3:
                where.append("p.id IN (SELECT CAST(page_id AS INTEGER) FROM pages_fts "
                             "WHERE search_text MATCH ?)")
                args.append('"' + t.replace('"', '""') + '"')
            else:
                # 转义 LIKE 通配符，否则 % 或 _ 会匹配全表
                esc = (t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))
                where.append("p.search_text LIKE ? ESCAPE '\\'")
                args.append(f"%{esc}%")
        sql = ("SELECT p.book_id, p.pdf_page FROM pages p WHERE "
               + " AND ".join(where)
               + " ORDER BY p.book_id, p.pdf_page LIMIT ?")
        try:
            rows = self.lib.execute(sql, (*args, limit)).fetchall()
        except sqlite3.OperationalError:
            return []
        return dedupe([(r["book_id"], r["pdf_page"]) for r in rows])

    # ---------- 向量 ----------

    def _load(self) -> None:
        if self._mat is not None:
            return
        assert self.store is not None
        self._mat, self._keys, self._has_page, self._book_ids = self.store.load_matrix(
            self.space, self.cfg.dim, include_books=True)

    def vec_rank(self, q: str, limit: int = 50,
                 book_id: str | None = None) -> list[tuple[str, int]]:
        if not self.vector_ok:
            return []
        self._load()
        if self._mat is None or self._mat.size == 0 or self._has_page is None:
            return []
        if not self._has_page.any():             # 全是无页关联的项
            return []

        emb = CloudflareEmbedder(self.cfg)
        qv = np.asarray(emb.embed_texts([QUERY_PREFIX + q])[0], dtype=np.float32)
        qv /= (np.linalg.norm(qv) or 1.0)

        # 先在全矩阵上算分，再按“有页关联 + 可选书目”掩码筛选。
        # 书目过滤必须发生在 top-k 之前，否则其他书会占满候选窗口。
        eligible = self._has_page.copy()
        if book_id is not None:
            if self._book_ids is None:
                return []
            eligible &= self._book_ids == book_id
        if not eligible.any():
            return []
        sims = self._mat @ qv
        sims[~eligible] = -np.inf
        take = min(limit * 4, int(eligible.sum()))
        top = np.argpartition(-sims, take - 1)[:take]
        top = top[np.argsort(-sims[top])]

        assert self.store is not None
        keys = [self._keys[i] for i in top]
        rows = self.store.rows_for_keys(keys, self.space)
        out: list[tuple[str, int]] = []
        for key in keys:
            row = rows.get(key)
            if row is None or row["book_id"] is None:
                continue
            out.append((row["book_id"], row["pdf_page"]))
        return dedupe(out)[:limit]

    # ---------- 融合 ----------

    def search(self, q: str, mode: str = "hybrid", limit: int = 20,
               book_id: str | None = None, _retry: bool = True) -> dict[str, Any]:
        if mode not in ("fts", "vec", "hybrid"):
            raise ValueError(f"未知 mode：{mode}")
        self._refresh()
        key_before = self._cache_key

        pool = max(limit * 3, 50)
        fts = self.fts_rank(q, pool, book_id=book_id)

        vec: list[tuple[str, int]] = []
        degraded = ""
        if mode != "fts" and self.vector_ok:
            try:
                vec = self.vec_rank(q, pool, book_id=book_id)
            except (StoreError, RuntimeError, OSError) as exc:
                degraded = f"向量检索失败，已退回 FTS：{exc}"
                if mode == "vec":
                    raise RuntimeError(degraded) from exc

        if mode == "vec" and not self.vector_ok:
            raise RuntimeError(f"向量检索不可用：{self.vector_reason}")
        if mode in ("vec", "hybrid") and not self.vector_ok:
            mode = "fts"

        if mode == "fts":
            ranked = [(b, p, 0.0) for b, p in fts]
            tags = {k: ["fts"] for k in fts}
        elif mode == "vec":
            ranked = [(b, p, 0.0) for b, p in vec]
            tags = {k: ["vec"] for k in vec}
        else:
            fused, seen = rrf([fts, vec])
            ranked = [(k[0], k[1], sc) for k, sc in fused]
            tags = {k: sorted(set(v)) for k, v in seen.items()}

        hits: list[Hit] = []
        for book_id, pdf_page, score in ranked[:limit]:
            row = self.lib.execute(
                "SELECT title, author, search_text, image_paths FROM pages "
                "WHERE book_id=? AND pdf_page=?", (book_id, pdf_page)).fetchone()
            if row is None:
                continue
            hits.append(Hit(
                book_id=book_id, pdf_page=pdf_page, title=row["title"],
                author=row["author"],
                snippet=(row["search_text"] or "")[:200],
                score=round(float(score), 6),
                sources=tags.get((book_id, pdf_page), []),
                image_paths=json.loads(row["image_paths"] or "[]")[:3]))
        # 嵌入期间向量库/源库可能被别的进程改过；变了就重算一次
        if _retry:
            self._refresh()
            if self._cache_key != key_before:
                return self.search(q, mode=mode, limit=limit,
                                   book_id=book_id, _retry=False)
        return {
            "query": q, "mode": mode, "vector_available": self.vector_ok,
            "vector_reason": self.vector_reason, "degraded": degraded,
            "hits": [h.__dict__ for h in hits],
        }

    def close(self) -> None:
        self.lib.close()
        if self.store:
            self.store.close()
