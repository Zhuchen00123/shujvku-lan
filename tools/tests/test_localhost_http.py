"""localhost 包装层的请求级回归：真实 HTTP，不只直接调用 Python 函数。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(TOOLS))

import test_regressions as T

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILS.append(name)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = T.make_library(root, 12)
        cfg = T.make_cfg(root, lib)
        T.patch_embedders("both")
        T.reset_fake()
        T.build_mod.build(cfg, allow_egress=True, verbose=False)

        port = free_port()
        env = dict(os.environ)
        # HTTP 层验证兼容与降级；向量成功路径由 test_lan_service.py 的假嵌入器覆盖。
        env.update({"CF_ACCOUNT_ID": "", "CF_API_TOKEN": "", "VDB_DIM": "4"})
        cmd = [sys.executable, str(TOOLS / "reference_library_hybrid.py"),
               "--embeddings", str(cfg.vectors_db), "--library-db", str(lib),
               "serve", "--port", str(port), "--db", str(lib)]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        base = f"http://127.0.0.1:{port}"
        try:
            for _ in range(50):
                try:
                    with urllib.request.urlopen(base + "/api/books", timeout=0.5) as resp:
                        if resp.status == 200:
                            break
                except Exception:  # noqa: BLE001
                    time.sleep(0.1)
            else:
                raise RuntimeError("服务未就绪")

            fts = get_json(base + "/api/search?q=%E6%B5%8B%E8%AF%95%E6%AD%A3%E6%96%87&mode=fts&limit=2&offset=1")
            check("FTS 总数精确", fts.get("total_count") == 12, str(fts.get("total_count")))
            check("FTS 分页", fts.get("count") == 2 and fts.get("offset") == 1, str(fts))
            required = {"id", "book_id", "title", "author", "pdf_page", "snippet",
                        "page_url", "pdf_url", "scan_url", "download_url", "image_paths"}
            check("旧响应字段完整",
                  bool(fts.get("results")) and required.issubset(fts["results"][0]),
                  str(sorted(fts["results"][0])) if fts.get("results") else "empty")

            hybrid = get_json(base + "/api/search?q=%E6%B5%8B%E8%AF%95%E6%AD%A3%E6%96%87&mode=hybrid&limit=3")
            check("hybrid 有结果", hybrid.get("count") == 3, str(hybrid.get("count")))
            check("hybrid 旧字段仍在", bool(hybrid.get("results")) and required.issubset(hybrid["results"][0]))

            book = get_json(base + "/api/search?q=%E6%B5%8B%E8%AF%95%E6%AD%A3%E6%96%87&mode=fts&book=a&limit=100")
            check("book 筛选", book.get("total_count") == 12 and
                  all(r["book_id"] == "a" for r in book["results"]), str(book.get("total_count")))

            with urllib.request.urlopen(base + "/?q=%E6%B5%8B%E8%AF%95", timeout=5) as resp:
                check("首页 200", resp.status == 200)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill(); proc.wait()

    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
