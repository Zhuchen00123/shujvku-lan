"""LAN HTTPS API 端到端测试：TLS、鉴权、检索、页、Markdown、PDF Range。"""

from __future__ import annotations

import base64
import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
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


def make_cert(root: Path) -> tuple[Path, Path]:
    cert, key = root / "cert.pem", root / "key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(key), "-out", str(cert), "-days", "1",
        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return cert, key


def request(port: int, cert: Path, path: str, token: str | None = "test-token-1234567890",
            headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    ctx = ssl.create_default_context(cafile=str(cert))
    conn = http.client.HTTPSConnection("127.0.0.1", port, context=ctx, timeout=5)
    h = dict(headers or {})
    if token is not None:
        h["Authorization"] = "Bearer " + token
    conn.request("GET", path, headers=h)
    resp = conn.getresponse()
    data = resp.read()
    out = (resp.status, {k.lower(): v for k, v in resp.getheaders()}, data)
    conn.close()
    return out


def main() -> int:
    from lan_api import Handler, LanAPI
    import pymupdf
    from vdb.service import HybridSearchService

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = T.make_library(root, 12)
        scripts = root / "current/scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        shutil.copy2("/srv/shujvku/current/scripts/reference_library.py",
                     scripts / "reference_library.py")
        pdf = root / "current/source.pdf"
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((72, 72), "Shujvku scan fixture")
        doc.save(pdf)
        doc.close()
        cfg = T.make_cfg(root, lib)
        T.patch_embedders("both")
        T.reset_fake()
        T.build_mod.build(cfg, allow_egress=True, verbose=False)

        import sqlite3
        conn = sqlite3.connect(lib)
        conn.execute("UPDATE books SET pdf_path='source.pdf'")
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        (root / "current/pixel.png").write_bytes(png)
        conn.execute("UPDATE pages SET image_paths=? WHERE pdf_page=1",
                     (json.dumps(["pixel.png"]),))
        conn.commit(); conn.close()

        cert, key = make_cert(root)
        pdf_size = pdf.stat().st_size
        svc = HybridSearchService(scripts, cfg.vectors_db, lib, dim=cfg.dim, lock_timeout=0.2)
        api = LanAPI(svc, host="127.0.0.1", port=0,
                     token="test-token-1234567890", cert=cert, key=key)
        api.start()
        port = api.server.server_address[1]
        try:
            status, headers, data = request(port, cert, "/health", token=None)
            check("health 免 token", status == 200, str(status))
            check("health JSON", json.loads(data)["status"] == "ok", data[:80])

            # 未完成 TLS 握手的连接不能阻塞后续请求。
            raw = socket.create_connection(("127.0.0.1", port), timeout=1)
            try:
                status, _, _ = request(port, cert, "/health", token=None)
                check("TLS 握手不阻塞 accept", status == 200, str(status))
            finally:
                raw.close()

            # 请求头总时限：慢请求必须释放 worker。
            old_header_timeout = Handler.header_timeout
            Handler.header_timeout = 0.2
            ctx = ssl.create_default_context(cafile=str(cert))
            slow = ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=2),
                                   server_hostname="127.0.0.1")
            try:
                slow.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Slow: ")
                time.sleep(0.5)
                try:
                    closed = slow.recv(1) == b""
                except (OSError, ssl.SSLError):
                    closed = True
                check("请求头总时限释放连接", closed)
            finally:
                slow.close()
                Handler.header_timeout = old_header_timeout

            status, headers, _ = request(port, cert, "/v1/books", token=None)
            check("无 token 401", status == 401, str(status))
            check("401 带 WWW-Authenticate", "www-authenticate" in headers, str(headers))
            status, _, _ = request(port, cert, "/v1/books", token="wrong")
            check("错误 token 401", status == 401, str(status))
            status, _, _ = request(port, cert, "/v1/books", token="té")
            check("非 ASCII token 401 不 500", status == 401, str(status))

            status, _, data = request(port, cert, "/v1/capabilities")
            cap = json.loads(data)
            check("capabilities 200", status == 200, str(status))
            check("capabilities 计数", cap["books"] == 1 and cap["pages"] == 12
                  and cap["vectors"] == 12, str(cap))
            check("capabilities 索引就绪", cap["index_ready"], str(cap))

            status, _, data = request(port, cert, "/v1/books?limit=5&offset=0")
            books = json.loads(data)
            check("书目分页", status == 200 and books["count"] == 1
                  and books["offset"] == 0, str(books))
            status, _, data = request(port, cert, "/v1/books?limit=5&offset=2")
            books = json.loads(data)
            check("书目越界分页", status == 200 and books["count"] == 0
                  and books["total_count"] == 1, str(books))

            status, _, data = request(
                port, cert, "/v1/search?q=%E6%B5%8B%E8%AF%95%E6%AD%A3%E6%96%87&mode=fts&limit=5&offset=1")
            res = json.loads(data)
            check("FTS 精确计数", res["total_count"] == 12 and res["count"] == 5, str(res))
            check("FTS 非近似", not res["total_is_approximate"])
            check("FTS 未用向量", not res["vector_used"])

            status, _, data = request(
                port, cert, "/v1/search?q=%E6%B5%8B%E8%AF%95%E6%AD%A3%E6%96%87&mode=hybrid&limit=3")
            res = json.loads(data)
            check("hybrid 有结果", status == 200 and res["count"] == 3, str(res))
            check("hybrid 用了向量", res["vector_used"] and not res["degraded"], str(res))
            check("hybrid 链接为 v1", res["results"][0]["page_url"].startswith("/v1/"), str(res["results"][0]))

            status, _, data = request(port, cert, "/v1/books/a/pages/1")
            page = json.loads(data)
            check("页 JSON 200", status == 200, str(status))
            check("页 JSON 含 text/markdown", bool(page["text"]) and bool(page["markdown"]), str(page))
            check("页 JSON 含 v1 图版", page["urls"]["images"][0].startswith("/v1/"), str(page["urls"]))

            status, headers, data = request(
                port, cert, "/v1/books/a/markdown?from=2&to=3")
            md = data.decode("utf-8")
            check("Markdown content-type", headers.get("content-type", "").startswith("text/markdown"), str(headers))
            check("Markdown 闭区间", "PDF 第 2 页" in md and "PDF 第 3 页" in md
                  and "PDF 第 1 页" not in md, md[:120])

            status, headers, data = request(port, cert, "/v1/books/a/pdf")
            check("PDF 200", status == 200 and data.startswith(b"%PDF"), str(status))
            check("PDF Accept-Ranges", headers.get("accept-ranges") == "bytes", str(headers))
            status, headers, data = request(
                port, cert, "/v1/books/a/pdf", headers={"Range": "bytes=0-3"})
            check("PDF 头段 206", status == 206 and data == b"%PDF", str((status, data)))
            check("PDF Content-Range", headers.get("content-range") == f"bytes 0-3/{pdf_size}", str(headers))
            status, headers, data = request(
                port, cert, "/v1/books/a/pdf", headers={"Range": "bytes=-4"})
            check("PDF 后缀段", status == 206 and data == b"EOF\n", str((status, data)))
            status, headers, _ = request(
                port, cert, "/v1/books/a/pdf", headers={"Range": "bytes=999-"})
            check("PDF 越界 416", status == 416 and headers.get("content-range") == f"bytes */{pdf_size}", str((status, headers)))
            status, _, _ = request(
                port, cert, "/v1/books/a/pdf", headers={"Range": "bytes=0-1,4-5"})
            check("PDF 多段 416", status == 416, str(status))

            status, _, _ = request(port, cert, "/v1/books/nope/pages/1")
            check("未知书 404", status == 404, str(status))
            status, _, _ = request(port, cert, "/v1/books/a/pages/999")
            check("未知页 404", status == 404, str(status))
            for mode in ("fts", "vec", "hybrid"):
                status, _, _ = request(
                    port, cert, f"/v1/search?q=%E6%B5%8B%E8%AF%95&mode={mode}&book_id=nope")
                check(f"未知书 {mode} 404", status == 404, str(status))
            status, _, _ = request(port, cert, "/v1/books?limit=20&offset=999999999999999999999")
            check("超大 offset 400", status == 400, str(status))
            status, _, _ = request(port, cert, "/v1/books/a/pages/999999999999999999999")
            check("超大页码 400", status == 400, str(status))
            status, _, data = request(port, cert, "/v1/books/../pdf")
            check("路径穿越被拒绝", status == 404 and b"/srv/" not in data, str((status, data[:80])))

            status, headers, data = request(port, cert, "/v1/books/a/pages/1/images/0")
            check("页内图片 200", status == 200 and headers.get("content-type") == "image/png", str((status, headers)))
            status, headers, data = request(port, cert, "/v1/books/a/pages/1/scan.jpg")
            check("扫描页 200", status == 200 and headers.get("content-type") == "image/jpeg"
                  and data.startswith(b"\xff\xd8"), str((status, headers)))

            status, _, _ = request(
                port, cert, "/v1/search?q=%E6%B5%8B%E8%AF%95&mode=vec&limit=100&offset=101")
            check("候选窗口越界 400", status == 400, str(status))

            T.reset_fake(fail_on={1})
            status, _, data = request(
                port, cert, "/v1/search?q=%E6%B5%8B%E8%AF%95%E6%AD%A3%E6%96%87&mode=vec&limit=3")
            check("vec 不可用 503", status == 503, str(status))
            T.reset_fake(fail_on={1})
            status, _, data = request(
                port, cert, "/v1/search?q=%E6%B5%8B%E8%AF%95%E6%AD%A3%E6%96%87&mode=hybrid&limit=3")
            degraded = json.loads(data)
            check("hybrid 降级语义", status == 200 and degraded["requested_mode"] == "hybrid"
                  and degraded["mode"] == "fts" and degraded["degraded"]
                  and degraded["total_count"] == 12, str(degraded))
            T.reset_fake()

            svc._lock.acquire()
            try:
                status, headers, _ = request(
                    port, cert, "/v1/search?q=%E6%B5%8B%E8%AF%95%E6%AD%A3%E6%96%87&mode=hybrid&limit=3")
                check("锁超时 429", status == 429 and "retry-after" in headers, str((status, headers)))
            finally:
                svc._lock.release()

            # 默认系统 CA 不应信任这次自签名证书。
            try:
                conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/health")
                conn.getresponse()
                check("错误 CA 被拒绝", False)
            except ssl.SSLCertVerificationError:
                check("错误 CA 被拒绝", True)
            finally:
                conn.close()
        finally:
            api.close()
            svc.close()

    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
