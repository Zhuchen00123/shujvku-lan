"""LAN 检索层回归：只读 Store、跨线程、书过滤先于 top-k。

    /srv/dsh/home/venv/bin/python tests/test_lan_search.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import numpy as np

import test_regressions as T
from vdb.config import QUERY_PREFIX
from vdb.store import Store

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILS.append(name)


def add_book_b(root: Path, lib: Path, n_pages: int = 5) -> None:
    conn = sqlite3.connect(lib)
    conn.execute(
        "INSERT INTO books VALUES ('b','书B','作者B','p','o','sha',1,?,"
        "'pub','2020','isbn',1)", (n_pages,))
    start = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM pages").fetchone()[0]
    for i in range(1, n_pages + 1):
        text = f"第{i}页 这是一段足够长的测试正文，用于满足最少字符门槛。"
        pid = start + i - 1
        conn.execute("INSERT INTO pages VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (pid, "b", "书B", "作者B", i, text, text, text, "[]", "s.pdf"))
        conn.execute("INSERT INTO pages_fts VALUES (?,?)", (str(pid), text))
    conn.commit()
    conn.close()


def fixture(root: Path, n_a: int = 100):
    lib = T.make_library(root, n_a)
    add_book_b(root, lib, 5)
    cfg = T.make_cfg(root, lib)
    T.patch_embedders("both")
    T.reset_fake()
    T.build_mod.build(cfg, allow_egress=True, verbose=False)

    # 让书 A 的向量与查询同向，书 B 略低：全库 top-k 会被 A 占满。
    qv = np.asarray(T.FakeEmbedder(cfg)._vec(QUERY_PREFIX + "测试正文"), dtype=np.float32)
    qv /= np.linalg.norm(qv)
    st = Store(cfg.vectors_db)
    for bid, scale in (("a", 1.0), ("b", 0.99)):
        rows = st.conn.execute(
            "SELECT item_key,vec,dim FROM items WHERE space_id=? AND book_id=?",
            (cfg.space_id, bid)).fetchall()
        for r in rows:
            st.conn.execute(
                "UPDATE items SET vec=? WHERE space_id=? AND item_key=?",
                ((qv * scale).astype(np.float32).tobytes(), cfg.space_id, r["item_key"]))
    st.conn.commit()
    st.close()
    return lib, cfg


def t_store_read_only() -> None:
    print("Store 只读模式")
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "v.sqlite3"
        st = Store(db)
        st.upsert([{"item_key": "text:a:1", "kind": "text", "space_id": "S",
                    "input_sha": "h", "book_id": "a", "pdf_page": 1, "ref": "t",
                    "vec": np.ones(4, dtype=np.float32).tobytes(), "dim": 4}])
        st.close()

        ro = Store(db, read_only=True)
        try:
            check("只读可计数", ro.count("S") == 1, str(ro.count("S")))
            check("query_only 已开启",
                  ro.conn.execute("PRAGMA query_only").fetchone()[0] == 1)
            try:
                ro.set_meta("x", "y")
                check("只读拒绝写入", False)
            except sqlite3.OperationalError:
                check("只读拒绝写入", True)
        finally:
            ro.close()


def t_cross_thread() -> None:
    print("SearchEngine 跨线程")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib, cfg = fixture(root, 20)
        eng = T.search_mod.SearchEngine(cfg)
        try:
            result: dict[str, object] = {}

            def worker() -> None:
                try:
                    result["rows"] = eng.fts_rank("测试正文", 3)
                except Exception as exc:  # noqa: BLE001
                    result["error"] = f"{type(exc).__name__}: {exc}"

            th = threading.Thread(target=worker)
            th.start(); th.join()
            check("工作线程可检索", "error" not in result, str(result.get("error")))
            check("工作线程有结果", bool(result.get("rows")), str(result.get("rows")))
        finally:
            eng.close()


def t_book_filter_before_topk() -> None:
    print("书过滤先于 top-k")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib, cfg = fixture(root, 100)
        eng = T.search_mod.SearchEngine(cfg)
        try:
            global_hits = eng.search("测试正文", mode="vec", limit=10)["hits"]
            check("全库 top10 被书A占满",
                  bool(global_hits) and all(h["book_id"] == "a" for h in global_hits),
                  str([(h["book_id"], h["pdf_page"]) for h in global_hits[:3]]))

            filtered = eng.search("测试正文", mode="vec", book_id="b", limit=5)
            hits = filtered["hits"]
            check("按书B检索有结果", len(hits) == 5, str(len(hits)))
            check("按书B检索只返回书B", all(h["book_id"] == "b" for h in hits),
                  str([(h["book_id"], h["pdf_page"]) for h in hits]))
        finally:
            eng.close()


def main() -> int:
    os.environ.setdefault("CF_ACCOUNT_ID", "test")
    os.environ.setdefault("CF_API_TOKEN", "test")
    t_store_read_only()
    t_cross_thread()
    t_book_filter_before_topk()
    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
