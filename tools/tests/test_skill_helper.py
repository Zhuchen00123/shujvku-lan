"""Agent Skill helper 的 CLI 与重定向安全测试。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
SKILL = TOOLS / "skills/shujvku-lan"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(TOOLS))

import test_regressions as T
from test_lan_api import make_cert

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILS.append(name)


def run_helper(env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SKILL / "scripts/shujvku.py"), *args],
        capture_output=True, text=True, env=env, timeout=15)


def main() -> int:
    from lan_api import LanAPI
    from vdb.service import HybridSearchService

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = T.make_library(root, 6)
        scripts = root / "current/scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        shutil.copy2("/srv/shujvku/current/scripts/reference_library.py",
                     scripts / "reference_library.py")
        pdf = root / "current/source.pdf"
        pdf.write_bytes(b"%PDF-1.4\n" + b"0" * 100 + b"\n%%EOF\n")
        cfg = T.make_cfg(root, lib)
        T.patch_embedders("both")
        T.reset_fake()
        T.build_mod.build(cfg, allow_egress=True, verbose=False)
        import sqlite3
        conn = sqlite3.connect(lib)
        conn.execute("UPDATE books SET pdf_path='source.pdf'")
        conn.commit(); conn.close()

        cert, key = make_cert(root)
        svc = HybridSearchService(scripts, cfg.vectors_db, lib, dim=cfg.dim)
        api = LanAPI(svc, "127.0.0.1", 0, "skill-token-1234567890", cert, key)
        api.start()
        port = api.port
        env = dict(os.environ)
        env.update({
            "SHUJVKU_URL": f"https://127.0.0.1:{port}",
            "SHUJVKU_TOKEN": "skill-token-1234567890",
            "SHUJVKU_CA": str(cert),
            "CF_ACCOUNT_ID": "test", "CF_API_TOKEN": "test", "VDB_DIM": "4",
        })
        try:
            r = run_helper(env, "health")
            check("health 命令", r.returncode == 0 and json.loads(r.stdout)["status"] == "ok", r.stderr)

            r = run_helper(env, "capabilities", "--json")
            check("capabilities 命令", r.returncode == 0 and json.loads(r.stdout)["vectors"] == 6, r.stderr)

            r = run_helper(env, "books", "--json")
            check("books 命令", r.returncode == 0 and json.loads(r.stdout)["total_count"] == 1, r.stderr)

            r = run_helper(env, "search", "测试正文", "--mode", "fts", "--json")
            check("search 命令", r.returncode == 0 and json.loads(r.stdout)["total_count"] == 6, r.stderr)

            r = run_helper(env, "page", "a", "1", "--json")
            check("page 命令", r.returncode == 0 and json.loads(r.stdout)["pdf_page"] == 1, r.stderr)

            out_pdf = root / "out.pdf"
            r = run_helper(env, "pdf", "a", "--output", str(out_pdf))
            check("pdf 命令", r.returncode == 0 and out_pdf.read_bytes().startswith(b"%PDF"), r.stderr)

            out_md = root / "out.md"
            r = run_helper(env, "markdown", "a", "--from", "2", "--to", "3", "--output", str(out_md))
            md = out_md.read_text(encoding="utf-8") if out_md.exists() else ""
            check("markdown 命令", r.returncode == 0 and "PDF 第 2 页" in md and "PDF 第 3 页" in md, r.stderr)

            env_no_token = dict(env)
            env_no_token.pop("SHUJVKU_TOKEN", None)
            r = run_helper(env_no_token, "books")
            check("缺 token 失败", r.returncode != 0, r.stdout)
            check("错误不泄露 token", "skill-token-1234567890" not in (r.stdout + r.stderr), r.stderr)

            env_http = dict(env)
            env_http["SHUJVKU_URL"] = "http://example.test"
            r = run_helper(env_http, "--timeout", "1", "books")
            check("拒绝明文 HTTP token", r.returncode != 0 and "HTTPS" in r.stderr, r.stderr)
        finally:
            api.close()
            svc.close()

    # 重定向处理器：同源放行，跨源拒绝。
    sys.path.insert(0, str(SKILL / "scripts"))
    import shujvku as helper
    req = urllib.request.Request("https://example.test/v1/books", headers={"Authorization": "Bearer secret"})
    try:
        helper.SafeRedirectHandler().redirect_request(
            req, None, 302, "Found", {}, "https://evil.test/steal")
        check("跨源重定向被拒绝", False)
    except helper.UnsafeRedirect:
        check("跨源重定向被拒绝", True)
    same = helper.SafeRedirectHandler().redirect_request(
        req, None, 302, "Found", {}, "https://example.test/v1/books?page=2")
    check("同源重定向允许", same is not None)
    proxy_handlers = [h for h in helper.opener(None).handlers
                      if isinstance(h, urllib.request.ProxyHandler)]
    check("禁用环境代理", len(proxy_handlers) == 0)

    class ShortResponse:
        headers = {"Content-Length": "10"}
        def __init__(self): self.sent = False
        def read(self, n=-1):
            if self.sent: return b""
            self.sent = True
            return b"abc"

    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "short.bin"
        try:
            helper.save_response(ShortResponse(), out)
            check("截断下载被拒绝", False)
        except helper.DownloadError:
            check("截断下载被拒绝", True)
        check("截断下载不留目标文件", not out.exists())

    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
