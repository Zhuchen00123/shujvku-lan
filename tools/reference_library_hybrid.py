"""在 reference_library.py 外加一层共享混合检索，不改发布包文件。

用法（与原脚本参数兼容，多两个）：

    python3 tools/reference_library_hybrid.py serve --port 8765 \
        --embeddings /srv/shujvku/data/derived/embeddings/vectors.sqlite3
    python3 tools/reference_library_hybrid.py search "反切注音" --mode hybrid
    python3 tools/reference_library_hybrid.py search "陳新雄" --mode fts

设计：
  * 原脚本一行不改，运行时替换 search_pages_with_count
  * 默认 hybrid；向量不可用（库缺失/快照不符/网络断）时自动退回 FTS
  * localhost 旧响应结构和分页行为保持不变
  * 与 LAN API 共用 vdb.service.HybridSearchService

凭据：CF_ACCOUNT_ID / CF_API_TOKEN 环境变量，或
      /srv/shujvku/data/derived/embeddings/cf.env（每行 KEY=VALUE，权限建议 600）
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

DEFAULT_EMBEDDINGS = Path("/srv/shujvku/data/derived/embeddings/vectors.sqlite3")
DEFAULT_SCRIPTS = Path("/srv/shujvku/current/scripts")

_ctx = threading.local()


def _mode() -> str:
    return getattr(_ctx, "mode", "hybrid") or "hybrid"


def load_credentials(embeddings_db: Path) -> None:
    if os.environ.get("CF_API_TOKEN") and os.environ.get("CF_ACCOUNT_ID"):
        return
    env_file = embeddings_db.parent / "cf.env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"\''))


def install(scripts_dir: Path, embeddings_db: Path,
            library_db: Path | None = None) -> dict[str, Any]:
    """导入原模块、建立共享服务并打补丁。"""
    sys.path.insert(0, str(scripts_dir))
    import reference_library as rl  # noqa: PLC0415

    from vdb.service import HybridSearchService  # noqa: PLC0415

    if library_db is None:
        library_db = Path(rl.DEFAULT_DB)
    original = getattr(rl, "_shujvku_original_search", None)
    if original is None:
        original = rl.search_pages_with_count
        rl._shujvku_original_search = original
    old_state = getattr(rl, "_shujvku_state", None)
    if old_state is not None:
        old_state["service"].close()
    service = HybridSearchService(
        scripts_dir, embeddings_db, library_db, reference_module=rl,
        fts_function=original)
    state: dict[str, Any] = {"service": service, "reason": "", "rl": rl}
    rl._shujvku_state = state

    def fetch_rows(conn: sqlite3.Connection,
                   keys: list[tuple[str, int]]) -> list[dict]:
        if not keys:
            return []
        sql = ("SELECT p.*, b.pdf_path,b.publisher,b.publication_date,b.isbn_printed,"
               "b.copyright_pdf_page FROM pages p JOIN books b ON b.book_id=p.book_id "
               "WHERE (p.book_id, p.pdf_page) IN ("
               + ",".join(["(?,?)"] * len(keys)) + ")")
        args: list[Any] = [v for pair in keys for v in pair]
        found = {(r["book_id"], r["pdf_page"]): dict(r)
                 for r in conn.execute(sql, args)}
        out = []
        for key in keys:
            row = found.get(key)
            if row is None:
                continue
            row["image_paths"] = json.loads(row["image_paths"] or "[]")
            rl.add_source_urls(row)
            row["page_url"] = f"/page/{row['id']}"
            out.append(row)
        return out

    def hybrid_search(conn, query, book_id=None, limit=20, offset=0):
        mode = _mode()
        if mode == "fts" or not query.strip():
            return original(conn, query, book_id, limit, offset)
        try:
            # localhost 保留旧行为：offset 较大时扩大候选池，而不是拒绝分页。
            window = max(200, limit + offset)
            res = service.search(
                query, mode=mode, book_id=book_id, limit=limit, offset=offset,
                candidate_window=window, enforce_limit=False)
        except Exception as exc:  # noqa: BLE001
            state["reason"] = f"检索失败，已退回 FTS：{type(exc).__name__}: {exc}"
            return original(conn, query, book_id, limit, offset)

        # 共享服务在 hybrid 失败时会转精确 FTS；localhost 继续用原函数整形，
        # 保证旧响应字段和 has_more 语义不变。
        if res.get("degraded") or res.get("mode") == "fts":
            return original(conn, query, book_id, limit, offset)

        hit_map = {(h["book_id"], h["pdf_page"]): h for h in res["results"]}
        keys = list(hit_map)
        rows = fetch_rows(conn, keys)
        by_key = {(r["book_id"], r["pdf_page"]): r for r in rows}
        ordered = []
        for key in keys:
            row = by_key.get(key)
            if row is None:
                continue
            hit = hit_map[key]
            row["snippet"] = rl.make_snippet(
                row.get("search_text") or "", rl.terms_for_query(query))
            row["score"] = hit.get("score", 0.0)
            row["match_sources"] = hit.get("sources", [])
            ordered.append(row)
        return ordered, res["total_count"]

    rl.search_pages_with_count = hybrid_search

    # 原 Handler 自己实现 do_GET/send_json，子类盖不住；parse_request 未覆写。
    base = rl.BaseHTTPRequestHandler

    class ModeAwareHandler(base):
        def parse_request(self) -> bool:
            ok = super().parse_request()
            try:
                params = urllib.parse.parse_qs(
                    urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
                _ctx.mode = (params.get("mode", ["hybrid"])[0] or "hybrid").lower()
            except Exception:  # noqa: BLE001
                _ctx.mode = "hybrid"
            return ok

    rl.BaseHTTPRequestHandler = ModeAwareHandler
    state["close"] = service.close
    return state


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--embeddings", default=os.environ.get(
        "VDB_VECTORS_DB", str(DEFAULT_EMBEDDINGS)))
    ap.add_argument("--scripts-dir", default=str(DEFAULT_SCRIPTS))
    ap.add_argument("--library-db", default=os.environ.get("VDB_LIBRARY_DB"))
    known, rest = ap.parse_known_args(argv)

    embeddings_db = Path(known.embeddings)
    scripts_dir = Path(known.scripts_dir)
    if not (scripts_dir / "reference_library.py").exists():
        print(f"找不到 reference_library.py：{scripts_dir}", file=sys.stderr)
        return 2

    library_db = Path(known.library_db) if known.library_db else None
    if library_db is None:
        for i, token in enumerate(rest):
            if token == "--db" and i + 1 < len(rest):
                library_db = Path(rest[i + 1])
            elif token.startswith("--db="):
                library_db = Path(token.split("=", 1)[1])
    if library_db is not None and not library_db.is_absolute():
        library_db = Path("/srv/shujvku/current") / library_db

    load_credentials(embeddings_db)
    state = install(scripts_dir, embeddings_db, library_db)
    rl = state["rl"]

    if rest and rest[0] == "search":
        mode = "hybrid"
        cleaned = []
        it = iter(rest)
        for token in it:
            if token == "--mode":
                mode = next(it, "hybrid")
            elif token.startswith("--mode="):
                mode = token.split("=", 1)[1]
            else:
                cleaned.append(token)
        _ctx.mode = mode.lower()
        rest = cleaned

    try:
        return rl.main(rest)
    finally:
        state["close"]()


if __name__ == "__main__":
    raise SystemExit(main())
