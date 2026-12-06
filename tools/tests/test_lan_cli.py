"""真实 LAN CLI 入口：损坏向量库仍能启动并提供 FTS。"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(TOOLS))

import test_regressions as T
from test_lan_api import make_cert, request

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILS.append(name)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = T.make_library(root, 4)
        scripts = root / "current/scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        shutil.copy2("/srv/shujvku/current/scripts/reference_library.py",
                     scripts / "reference_library.py")
        vectors = root / "vectors.sqlite3"
        vectors.write_bytes(b"not a sqlite database")
        cert, key = make_cert(root)
        env = dict(os.environ)
        env["SHUJVKU_TOKEN"] = "cli-token-1234567890"
        env.pop("CF_ACCOUNT_ID", None)
        env.pop("CF_API_TOKEN", None)
        proc = subprocess.Popen([
            sys.executable, str(TOOLS / "lan_api.py"),
            "--host", "127.0.0.1", "--port", "0",
            "--cert", str(cert), "--key", str(key),
            "--scripts-dir", str(scripts), "--library-db", str(lib),
            "--embeddings", str(vectors), "--dim", "4",
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            line = proc.stdout.readline()
            match = re.search(r"https://127\.0\.0\.1:(\d+)/", line)
            check("CLI 启动未因空引擎崩溃", match is not None, line)
            if match is None:
                return 1
            port = int(match.group(1))
            status, _, data = request(port, cert, "/v1/capabilities", token="cli-token-1234567890")
            cap = json.loads(data)
            check("损坏向量库仍可探测能力", status == 200 and cap["books"] == 1
                  and cap["pages"] == 4 and not cap["index_ready"], str(cap))
            status, _, data = request(
                port, cert, "/v1/search?q=%E6%B5%8B%E8%AF%95%E6%AD%A3%E6%96%87&mode=fts&limit=2",
                token="cli-token-1234567890")
            check("损坏向量库仍可 FTS", status == 200 and json.loads(data)["count"] == 2, data[:120])
            status, _, _ = request(
                port, cert, "/v1/search?q=%E6%B5%8B%E8%AF%95&mode=vec&limit=2",
                token="cli-token-1234567890")
            check("损坏向量库 vec 503", status == 503, str(status))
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
