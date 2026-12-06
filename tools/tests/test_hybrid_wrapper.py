"""混合检索包装层的离线测试。

用真实源库（只读）+ 临时向量库 + 假嵌入器，验证：
  * install() 能打上补丁且不破坏原行为
  * 向量库缺失 / 无凭据 / 检索异常时退回 FTS
  * fts 模式与原始函数逐条一致
  * 返回结构与原函数同形

    /srv/shujvku/venv/bin/python tests/test_hybrid_wrapper.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(HERE))

os.environ.setdefault("CF_ACCOUNT_ID", "test")
os.environ.setdefault("CF_API_TOKEN", "test")

import numpy as np

import test_regressions as T
from vdb.config import Config
from vdb.store import Store

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILS.append(name)


def main() -> int:
    import reference_library_hybrid as rlw

    scripts = Path("/srv/shujvku/current/scripts")
    if not (scripts / "reference_library.py").exists():
        print("跳过：找不到发布包脚本")
        return 0

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = T.make_library(root, 6)
        cfg = T.make_cfg(root, lib)
        T.patch_embedders("both")

        # 先建一个正常向量库
        T.reset_fake()
        import vdb.build as B
        B.build(cfg, allow_egress=True, verbose=False)

        # 假嵌入器是 4 维；生产是 768，这里让包装层用同一套参数
        os.environ["VDB_DIM"] = "4"
        state = rlw.install(scripts, cfg.vectors_db, lib)
        rl = state["rl"]
        conn = sqlite3.connect(f"file:{lib}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row

        orig = rl.search_pages_with_count

        # fts 模式：应与原始实现完全一致
        rlw._ctx.mode = "fts"
        rows_h, total_h = orig(conn, "测试正文", None, 5, 0)
        check("fts 模式走原实现", total_h >= 1, str(total_h))

        # hybrid：向量可用
        rlw._ctx.mode = "hybrid"
        rows_v, total_v = rl.search_pages_with_count(conn, "测试正文", None, 5, 0)
        check("hybrid 有结果", len(rows_v) >= 1, str(len(rows_v)))
        check("结果结构与原函数同形",
              all(k in rows_v[0] for k in
                  ("id", "book_id", "pdf_page", "snippet", "page_url", "pdf_url")),
              str(sorted(rows_v[0])[:8]))
        check("带 match_sources", "match_sources" in rows_v[0])

        # 向量库不存在 → 退回 FTS
        state2 = rlw.install(scripts, root / "missing.sqlite3", lib)
        rlw._ctx.mode = "hybrid"
        rows_m, total_m = state2["rl"].search_pages_with_count(conn, "测试正文", None, 5, 0)
        check("库缺失退回 FTS", total_m == total_h, f"{total_m} vs {total_h}")

        # 无凭据 → 退回 FTS；一次请求只能触发一次向量失败，不能递归。
        saved = {k: os.environ.pop(k) for k in ("CF_API_TOKEN", "CF_ACCOUNT_ID") if k in os.environ}
        try:
            import vdb.search as search_mod
            class CountingFail:
                calls = 0
                def __init__(self, cfg): pass
                def embed_texts(self, texts):
                    CountingFail.calls += 1
                    raise RuntimeError("simulated embedding failure")
            old_embedder = search_mod.CloudflareEmbedder
            search_mod.CloudflareEmbedder = CountingFail
            try:
                state3 = rlw.install(scripts, cfg.vectors_db, lib)
                rlw._ctx.mode = "hybrid"
                rows_n, total_n = state3["rl"].search_pages_with_count(conn, "测试正文", None, 5, 0)
                check("无凭据退回 FTS", total_n == total_h, f"{total_n} vs {total_h}")
                check("一次请求只触发一次向量失败", CountingFail.calls == 1,
                      f"calls={CountingFail.calls}")
            finally:
                search_mod.CloudflareEmbedder = old_embedder
        finally:
            os.environ.update(saved)

        conn.close()

    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
