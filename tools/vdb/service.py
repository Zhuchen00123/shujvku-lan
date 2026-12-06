"""共享检索服务：FTS 精确计数 + 向量/混合检索 + 明确降级语义。

供 localhost 包装层与 LAN HTTPS API 共用。向量引擎跨线程共享，由服务级锁
串行保护；FTS 使用每请求独立只读连接，不占向量锁。
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
import threading
from contextlib import closing
from pathlib import Path
from typing import Any

from .config import Config
from .search import SearchEngine


class VectorUnavailable(RuntimeError):
    """纯向量检索不可用；LAN API 映射为 503。"""


class SearchBusy(RuntimeError):
    """向量检索排队超时；LAN API 映射为 429。"""


class HybridSearchService:
    def __init__(self, scripts_dir: Path, embeddings_db: Path, library_db: Path,
                 query_timeout: int = 15, query_max_retries: int = 2,
                 lock_timeout: float = 10.0, candidate_window: int = 200,
                 dim: int | None = None, reference_module: Any = None,
                 fts_function: Any = None):
        self.scripts_dir = Path(scripts_dir)
        self.embeddings_db = Path(embeddings_db)
        self.library_db = Path(library_db)
        self.candidate_window = candidate_window
        self.lock_timeout = lock_timeout
        self._lock = threading.Lock()
        self._closed = False

        if reference_module is not None:
            self.rl = reference_module
        else:
            script = self.scripts_dir / "reference_library.py"
            if not script.is_file():
                raise FileNotFoundError(f"找不到 reference_library.py：{script}")
            spec = importlib.util.spec_from_file_location("_shujvku_reference_library", script)
            if spec is None or spec.loader is None:
                raise ImportError(f"无法加载 {script}")
            self.rl = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = self.rl
            spec.loader.exec_module(self.rl)

        self.cfg = Config.load(vectors_db=self.embeddings_db, library_db=self.library_db)
        if dim is not None:
            self.cfg.dim = dim
        self.cfg.timeout = query_timeout
        self.cfg.max_retries = query_max_retries
        self.fts_function = fts_function
        self.engine: SearchEngine | None = None
        self.engine_error = ""
        self._ensure_engine_locked()

    def _ensure_engine_locked(self) -> None:
        if self.engine is not None:
            return
        try:
            self.engine = SearchEngine(self.cfg)
            self.engine_error = ""
        except Exception as exc:  # noqa: BLE001
            self.engine_error = f"向量索引初始化失败：{type(exc).__name__}"

    # ---------- 内部 ----------

    def _acquire(self) -> None:
        if self._closed:
            raise RuntimeError("检索服务已关闭")
        if not self._lock.acquire(timeout=self.lock_timeout):
            raise SearchBusy("向量检索繁忙，请稍后重试")

    def _fts(self, query: str, book_id: str | None, limit: int, offset: int,
             requested_mode: str = "fts", degraded_reason: str = "") -> dict[str, Any]:
        with closing(self.rl.open_database(self.library_db)) as conn:
            fts = self.fts_function or self.rl.search_pages_with_count
            rows, total = fts(conn, query, book_id, limit, offset)
        results = [{
            "book_id": r["book_id"],
            "pdf_page": r["pdf_page"],
            "title": r["title"],
            "author": r["author"],
            "snippet": r.get("snippet", ""),
            "score": 0.0,
            "sources": ["fts"],
            "image_paths": r.get("image_paths", []),
        } for r in rows]
        return {
            "query": query,
            "requested_mode": requested_mode,
            "mode": "fts",
            "index_ready": bool(self.engine and self.engine.vector_ok),
            "vector_used": False,
            "degraded": requested_mode != "fts",
            "degraded_reason": degraded_reason,
            "total_is_approximate": False,
            "count": len(results),
            "total_count": total,
            "offset": offset,
            "limit": limit,
            "results": results,
        }

    def _vector(self, query: str, mode: str, book_id: str | None,
                limit: int, offset: int, window: int) -> dict[str, Any]:
        self._acquire()
        try:
            if self._closed:
                raise RuntimeError("检索服务已关闭")
            self._ensure_engine_locked()
            if self.engine is None:
                raise VectorUnavailable(self.engine_error or "向量索引不可用")
            res = self.engine.search(
                query, mode=mode, limit=window, book_id=book_id)
            index_ready = bool(self.engine.vector_ok)
            vector_reason = self.engine.vector_reason
        finally:
            self._lock.release()

        degraded_reason = res.get("degraded") or ""
        effective = res.get("mode", mode)
        vector_used = (effective == mode and not degraded_reason
                       and bool(res.get("vector_available")))

        if mode == "vec" and (not vector_used or not index_ready):
            reason = degraded_reason or vector_reason or "向量检索不可用"
            raise VectorUnavailable(reason)
        if mode == "hybrid" and not vector_used:
            reason = degraded_reason or vector_reason or "向量检索不可用"
            return self._fts(query, book_id, limit, offset,
                             requested_mode="hybrid", degraded_reason=reason)

        hits = res.get("hits", [])
        total = len(hits)
        page = hits[offset:offset + limit]
        return {
            "query": query,
            "requested_mode": mode,
            "mode": mode,
            "index_ready": index_ready,
            "vector_used": vector_used,
            "degraded": False,
            "degraded_reason": "",
            "total_is_approximate": True,
            "count": len(page),
            "total_count": total,
            "offset": offset,
            "limit": limit,
            "results": page,
        }

    # ---------- 公开 ----------

    def search(self, query: str, mode: str = "hybrid", book_id: str | None = None,
               limit: int = 20, offset: int = 0, *,
               candidate_window: int | None = None,
               enforce_limit: bool = True) -> dict[str, Any]:
        if mode not in ("fts", "vec", "hybrid"):
            raise ValueError(f"未知 mode：{mode}")
        if enforce_limit and not 1 <= limit <= 100:
            raise ValueError("limit 必须是 1 到 100 之间的整数")
        if offset < 0:
            raise ValueError("offset 必须是非负整数")
        if book_id is not None:
            with closing(self.rl.open_database(self.library_db)) as conn:
                if not conn.execute("SELECT 1 FROM books WHERE book_id=?", (book_id,)).fetchone():
                    raise ValueError(f"未知书目 ID：{book_id}")
        window = candidate_window or self.candidate_window
        if enforce_limit and mode != "fts" and offset + limit > window:
            raise ValueError(
                f"{mode} 模式 offset+limit 不能超过候选窗口 {window}")
        if mode == "fts":
            return self._fts(query, book_id, limit, offset)
        try:
            return self._vector(query, mode, book_id, limit, offset, window)
        except VectorUnavailable as exc:
            if mode == "vec":
                raise
            return self._fts(query, book_id, limit, offset,
                             requested_mode="hybrid", degraded_reason=str(exc))
        except SearchBusy:
            raise
        except Exception as exc:  # noqa: BLE001
            reason = f"向量检索失败：{type(exc).__name__}"
            if mode == "vec":
                raise VectorUnavailable(reason) from exc
            return self._fts(query, book_id, limit, offset,
                             requested_mode="hybrid", degraded_reason=reason)

    def capabilities(self) -> dict[str, Any]:
        self._acquire()
        try:
            self._ensure_engine_locked()
            try:
                if self.engine is not None:
                    self.engine._refresh()
                index_ready = bool(self.engine and self.engine.vector_ok)
                vector_reason = (self.engine.vector_reason if self.engine is not None
                                 else self.engine_error)
                vectors = (self.engine.store.count(self.engine.space)
                           if self.engine is not None and self.engine.store is not None else 0)
                space_id = self.engine.space if self.engine is not None else ""
                source_digest = (self.engine.store.get_meta("source_digest")
                                 if self.engine is not None and self.engine.store is not None else None)
            except Exception as exc:  # noqa: BLE001
                index_ready = False
                vector_reason = f"向量索引探测失败：{type(exc).__name__}"
                vectors = 0
                space_id = self.engine.space if self.engine is not None else ""
                source_digest = None
        finally:
            self._lock.release()
        with closing(self.rl.open_database(self.library_db)) as conn:
            books = conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            pages = conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
        return {
            "release": self.rl.ROOT.name,
            "books": books,
            "pages": pages,
            "vectors": vectors,
            "space_id": space_id,
            "source_digest": source_digest,
            "index_ready": index_ready,
            "vector_reason": vector_reason,
            "credentials_configured": bool(self.cfg.account_id and self.cfg.api_token),
            "modes": ["fts", "vec", "hybrid"],
            "candidate_window": self.candidate_window,
        }

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self.engine is not None:
                self.engine.close()
