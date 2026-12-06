"""局域网只读 HTTPS API。

固定发布快照，提供书目、FTS/向量/混合检索、页正文/Markdown、原版 PDF、
扫描页与页内图版。服务端独占 Cloudflare 凭据；LAN 客户端只持 bearer token。
"""

from __future__ import annotations

import argparse
import fcntl
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import ssl
import struct
import sys
import threading
import urllib.parse
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# 发布包把 PyMuPDF 解包在 pylib；venv 本身不安装它。
_PYLIB = Path("/srv/shujvku/pylib")
if _PYLIB.is_dir() and str(_PYLIB) not in sys.path:
    sys.path.insert(0, str(_PYLIB))

from vdb.service import HybridSearchService, SearchBusy, VectorUnavailable

API_VERSION = "v1"
DEFAULT_ROOT = Path("/srv/shujvku")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def interface_ipv4(name: str) -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        data = fcntl.ioctl(sock.fileno(), 0x8915, struct.pack("256s", name[:15].encode()))
    return socket.inet_ntoa(data[20:24])


def resolve_host(host: str | None, interface: str) -> str:
    if host in (None, "auto"):
        return interface_ipv4(interface)
    try:
        addr = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError as exc:
        raise ValueError("--host 必须是 IPv4 地址") from exc
    if addr.is_unspecified or addr.is_multicast:
        raise ValueError("--host 不允许通配或多播地址")
    if addr.is_loopback:
        return host
    if host != interface_ipv4(interface):
        raise ValueError(f"--host {host} 不在网卡 {interface} 上")
    return host


def load_token(token_env: str, token_file: Path | None) -> str:
    token = os.environ.get(token_env, "").strip()
    if not token and token_file is not None:
        token = token_file.read_text(encoding="utf-8").strip()
    if len(token) < 16 or not token.isascii():
        raise ValueError(f"{token_env} 必须是至少 16 位的 ASCII token")
    return token


def is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class BoundThreadingHTTPServer(ThreadingHTTPServer):
    def __init__(self, address, handler, device: str | None = None):
        self.device = device
        super().__init__(address, handler)

    def server_bind(self) -> None:
        if self.device:
            self.socket.setsockopt(
                socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.device.encode() + b"\0")
        super().server_bind()


class TLSThreadingHTTPServer(BoundThreadingHTTPServer):
    """TLS 握手在工作线程执行，避免慢连接阻塞 accept 循环。"""

    def __init__(self, address, handler, context: ssl.SSLContext,
                 max_connections: int = 32, device: str | None = None):
        self.ssl_context = context
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(address, handler, device=device)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        thread = threading.Thread(
            target=self._tls_worker, args=(request, client_address), daemon=True)
        thread.start()

    def _tls_worker(self, request, client_address) -> None:
        conn = request
        try:
            if not self.app.client_allowed(client_address[0]):  # type: ignore[attr-defined]
                return
            request.settimeout(10.0)
            conn = self.ssl_context.wrap_socket(request, server_side=True)
            conn.settimeout(15.0)
            self.finish_request(conn, client_address)
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                self.shutdown_request(conn)
            finally:
                self._slots.release()


class LanAPI:
    def __init__(self, service: HybridSearchService, host: str, port: int,
                 token: str, cert: Path | None = None, key: Path | None = None,
                 allowed_networks: list[ipaddress._BaseNetwork] | None = None,
                 device: str | None = None):
        self.service = service
        self.token = token
        self.host = host
        if allowed_networks is None:
            addr = ipaddress.ip_address(host)
            allowed_networks = ([ipaddress.ip_network("127.0.0.0/8")]
                                if addr.is_loopback else
                                [ipaddress.ip_network(f"{host}/24", strict=False)])
        self.allowed_networks = list(allowed_networks)
        if cert is not None:
            if key is None:
                raise ValueError("提供证书时必须同时提供私钥")
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(str(cert), str(key))
            self.server = TLSThreadingHTTPServer(
                (host, port), Handler, context, device=device)
        else:
            self.server = BoundThreadingHTTPServer((host, port), Handler, device=device)
        self.server.daemon_threads = True
        self.server.app = self
        self.thread: threading.Thread | None = None

    def client_allowed(self, client_ip: str) -> bool:
        try:
            addr = ipaddress.ip_address(client_ip)
        except ValueError:
            return False
        if addr.is_loopback:
            return True
        return any(addr in network for network in self.allowed_networks)

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    def start(self) -> None:
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        if self.thread is not None:
            self.server.shutdown()
            self.thread.join(timeout=5)
        self.server.server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = "ShujvkuLAN/1.0"
    header_timeout = 15.0

    def _header_deadline(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def parse_request(self) -> bool:
        timer = threading.Timer(self.header_timeout, self._header_deadline)
        timer.daemon = True
        timer.start()
        try:
            return super().parse_request()
        finally:
            timer.cancel()

    @property
    def app(self) -> LanAPI:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("[shujvku-lan] " + (fmt % args) + "\n")

    def send_bytes(self, status: int, data: bytes, content_type: str,
                   headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status: int, value: Any,
                  headers: dict[str, str] | None = None) -> None:
        self.send_bytes(status, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8", headers)

    def send_problem(self, status: int, code: str, message: str,
                     headers: dict[str, str] | None = None) -> None:
        self.send_json(status, {"error": {"code": code, "message": message}}, headers)

    def authorized(self) -> bool:
        raw = self.headers.get("Authorization", "")
        if not raw.startswith("Bearer "):
            return False
        supplied = raw[7:]
        if not supplied or not supplied.isascii():
            return False
        return hmac.compare_digest(supplied.encode("ascii"), self.app.token.encode("ascii"))

    def require_auth(self) -> bool:
        if self.authorized():
            return True
        self.send_problem(401, "unauthorized", "需要有效的 bearer token",
                          {"WWW-Authenticate": 'Bearer realm="shujvku"'})
        return False

    @staticmethod
    def parse_int(params: dict[str, list[str]], name: str, default: int) -> int:
        raw = params.get(name, [str(default)])[0]
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError(f"{name} 必须是整数") from exc
        if not -(2 ** 31) <= value <= 2 ** 31 - 1:
            raise ValueError(f"{name} 超出整数范围")
        return value

    def db(self):
        return self.app.service.rl.open_database(self.app.service.library_db)

    def book_row(self, conn: sqlite3.Connection, book_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM books WHERE book_id=?", (book_id,)).fetchone()
        if row is None:
            raise FileNotFoundError("未知书目")
        return row

    def page_row(self, conn: sqlite3.Connection, book_id: str,
                 pdf_page: int) -> sqlite3.Row:
        row = conn.execute(
            "SELECT p.*,b.pdf_path,b.publisher,b.publication_date,b.isbn_printed,"
            "b.copyright_pdf_page FROM pages p JOIN books b ON b.book_id=p.book_id "
            "WHERE p.book_id=? AND p.pdf_page=?", (book_id, pdf_page)).fetchone()
        if row is None:
            raise FileNotFoundError("未知书目或页码")
        return row

    @staticmethod
    def public_book(row: sqlite3.Row) -> dict[str, Any]:
        bid = row["book_id"]
        return {
            "book_id": bid,
            "title": row["title"],
            "author": row["author"],
            "pdf_pages": row["pdf_pages"],
            "publisher": row["publisher"],
            "publication_date": row["publication_date"],
            "isbn_printed": row["isbn_printed"],
            "copyright_pdf_page": row["copyright_pdf_page"],
            "pdf_url": f"/v1/books/{urllib.parse.quote(bid, safe='')}/pdf",
            "markdown_url": f"/v1/books/{urllib.parse.quote(bid, safe='')}/markdown",
        }

    def do_GET(self) -> None:
        self.connection.settimeout(60.0)
        if not self.app.client_allowed(self.client_address[0]):
            self.send_problem(403, "forbidden", "客户端不在可信网段")
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if path == "/health":
            self.send_json(200, {
                "status": "ok",
                "api_version": API_VERSION,
                "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
            return
        if not self.require_auth():
            return
        try:
            if path == "/v1/capabilities":
                cap = self.app.service.capabilities()
                cap["api_version"] = API_VERSION
                self.send_json(200, cap)
                return
            if path == "/v1/books":
                self.handle_books(params)
                return
            if path.startswith("/v1/books/"):
                self.handle_book_path(path, params)
                return
            if path == "/v1/search":
                self.handle_search(params)
                return
            if path == "/v1/openapi.json":
                self.send_json(200, {
                    "openapi": "3.0.3",
                    "info": {"title": "Shujvku LAN API", "version": API_VERSION},
                    "paths": {
                        "/health": {}, "/v1/capabilities": {}, "/v1/books": {},
                        "/v1/search": {},
                        "/v1/books/{book_id}/pages/{pdf_page}": {},
                        "/v1/books/{book_id}/markdown": {},
                        "/v1/books/{book_id}/pdf": {},
                    },
                })
                return
            self.send_problem(404, "not_found", "路径不存在")
        except VectorUnavailable as exc:
            self.send_problem(503, "vector_unavailable", str(exc))
        except SearchBusy as exc:
            self.send_problem(429, "busy", str(exc), {"Retry-After": "2"})
        except FileNotFoundError as exc:
            self.send_problem(404, "not_found", str(exc))
        except self.app.service.rl.LibraryError as exc:
            self.send_problem(400, "invalid_argument", str(exc))
        except ValueError as exc:
            self.send_problem(400, "invalid_argument", str(exc))
        except BrokenPipeError:
            return
        except (sqlite3.Error, OSError) as exc:
            self.log_message("read failure: %s", type(exc).__name__)
            self.send_problem(500, "internal_error", "资料库读取失败")

    def handle_books(self, params: dict[str, list[str]]) -> None:
        limit = self.parse_int(params, "limit", 20)
        offset = self.parse_int(params, "offset", 0)
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("limit 必须是 1–100，offset 必须非负")
        with closing(self.db()) as conn:
            total = conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM books ORDER BY title,book_id LIMIT ? OFFSET ?",
                (limit, offset)).fetchall()
        self.send_json(200, {
            "count": len(rows), "total_count": total,
            "offset": offset, "limit": limit,
            "results": [self.public_book(r) for r in rows],
        })

    def handle_search(self, params: dict[str, list[str]]) -> None:
        query = params.get("q", [""])[0]
        if not query.strip():
            raise ValueError("q 不能为空")
        if len(query) > 500:
            raise ValueError("q 不能超过 500 字")
        mode = (params.get("mode", ["hybrid"])[0] or "hybrid").lower()
        book_id = params.get("book_id", [None])[0]
        limit = self.parse_int(params, "limit", 20)
        offset = self.parse_int(params, "offset", 0)
        if book_id is not None:
            with closing(self.db()) as conn:
                if not conn.execute("SELECT 1 FROM books WHERE book_id=?", (book_id,)).fetchone():
                    raise FileNotFoundError("未知书目")
        res = self.app.service.search(query, mode=mode, book_id=book_id,
                                      limit=limit, offset=offset)
        results = []
        for hit in res["results"]:
            item = dict(hit)
            bid = urllib.parse.quote(item["book_id"], safe="")
            page = item["pdf_page"]
            item["page_url"] = f"/v1/books/{bid}/pages/{page}"
            item["pdf_url"] = f"/v1/books/{bid}/pdf#page={page}"
            item["markdown_url"] = f"/v1/books/{bid}/markdown?from={page}&to={page}"
            item["scan_url"] = f"/v1/books/{bid}/pages/{page}/scan.jpg"
            results.append(item)
        res["results"] = results
        res["api_version"] = API_VERSION
        self.send_json(200, res)

    def handle_book_path(self, path: str, params: dict[str, list[str]]) -> None:
        parts = path.strip("/").split("/")
        # /v1/books/{id}
        if len(parts) == 3:
            with closing(self.db()) as conn:
                row = self.book_row(conn, parts[2])
            self.send_json(200, self.public_book(row))
            return
        if len(parts) < 4:
            self.send_problem(404, "not_found", "路径不存在")
            return
        book_id = parts[2]
        resource = parts[3]
        if resource == "markdown" and len(parts) == 4:
            self.handle_markdown(book_id, params)
            return
        if resource == "pdf" and len(parts) == 4:
            self.handle_pdf(book_id)
            return
        if len(parts) < 5:
            self.send_problem(404, "not_found", "路径不存在")
            return
        if resource == "pages" and len(parts) >= 5:
            pdf_page = self.parse_int({"pdf_page": [parts[4]]}, "pdf_page", 1)
            if pdf_page < 1:
                raise ValueError("pdf_page 必须从 1 开始")
            if len(parts) == 5:
                self.handle_page(book_id, pdf_page)
                return
            if len(parts) == 6 and parts[5] == "scan.jpg":
                self.handle_scan(book_id, pdf_page)
                return
            if len(parts) == 7 and parts[5] == "images":
                self.handle_image(book_id, pdf_page, parts[6])
                return
        self.send_problem(404, "not_found", "路径不存在")

    def handle_page(self, book_id: str, pdf_page: int) -> None:
        with closing(self.db()) as conn:
            row = self.page_row(conn, book_id, pdf_page)
        bid = urllib.parse.quote(book_id, safe="")
        images = json.loads(row["image_paths"] or "[]")
        self.send_json(200, {
            "book_id": book_id,
            "pdf_page": pdf_page,
            "title": row["title"],
            "author": row["author"],
            "text": row["text"] or "",
            "markdown": row["markdown"] or "",
            "publisher": row["publisher"],
            "publication_date": row["publication_date"],
            "isbn_printed": row["isbn_printed"],
            "image_paths": images,
            "urls": {
                "page": f"/v1/books/{bid}/pages/{pdf_page}",
                "pdf": f"/v1/books/{bid}/pdf#page={pdf_page}",
                "markdown": f"/v1/books/{bid}/markdown?from={pdf_page}&to={pdf_page}",
                "scan": f"/v1/books/{bid}/pages/{pdf_page}/scan.jpg",
                "images": [f"/v1/books/{bid}/pages/{pdf_page}/images/{i}"
                           for i in range(len(images))],
            },
        })

    def handle_markdown(self, book_id: str, params: dict[str, list[str]]) -> None:
        with closing(self.db()) as conn:
            book = self.book_row(conn, book_id)
            last = int(book["pdf_pages"])
            start = self.parse_int(params, "from", 1)
            end = self.parse_int(params, "to", last)
            if not 1 <= start <= end <= last:
                raise ValueError("from/to 必须是 1 到总页数之间的闭区间")
            rows = conn.execute(
                "SELECT pdf_page,text,markdown FROM pages WHERE book_id=? "
                "AND pdf_page BETWEEN ? AND ? ORDER BY pdf_page",
                (book_id, start, end)).fetchall()
        chunks = [f"# {book['title']}\n\n> book_id: {book_id}\n"]
        for row in rows:
            body = row["markdown"] or row["text"] or ""
            chunks.append(f"\n## PDF 第 {row['pdf_page']} 页\n\n{body}\n")
        data = "".join(chunks).encode("utf-8")
        self.send_bytes(200, data, "text/markdown; charset=utf-8", {
            "X-Book-Id": book_id,
            "X-Page-Range": f"{start}-{end}",
            "X-Total-Pages": str(last),
        })

    def handle_pdf(self, book_id: str) -> None:
        with closing(self.db()) as conn:
            book = self.book_row(conn, book_id)
        _, pdf_path = self.app.service.rl.project_path(book["pdf_path"], "书目 PDF 路径")
        if not pdf_path.is_file():
            raise FileNotFoundError("PDF 不存在")
        self.send_pdf(pdf_path)

    def send_pdf(self, path: Path) -> None:
        stream = path.open("rb")  # 先打开再发成功响应，避免截断被当作成功
        headers_sent = False
        try:
            size = os.fstat(stream.fileno()).st_size
            range_header = self.headers.get("Range")
            start, end = 0, size - 1
            partial = False
            if range_header:
                match = RANGE_RE.match(range_header.strip())
                if not match or size <= 0:
                    self.send_problem(416, "range_not_satisfiable", "Range 无效",
                                      {"Content-Range": f"bytes */{size}"})
                    return
                left, right = match.groups()
                if not left and not right:
                    self.send_problem(416, "range_not_satisfiable", "Range 无效",
                                      {"Content-Range": f"bytes */{size}"})
                    return
                if not left:
                    suffix = int(right)
                    if suffix <= 0:
                        self.send_problem(416, "range_not_satisfiable", "Range 无效",
                                          {"Content-Range": f"bytes */{size}"})
                        return
                    start = max(0, size - suffix)
                    end = size - 1
                else:
                    start = int(left)
                    end = int(right) if right else size - 1
                if start >= size or end < start:
                    self.send_problem(416, "range_not_satisfiable", "Range 越界",
                                      {"Content-Range": f"bytes */{size}"})
                    return
                end = min(end, size - 1)
                partial = True
            length = end - start + 1
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            headers_sent = True
            stream.seek(start)
            remaining = length
            while remaining:
                block = stream.read(min(64 * 1024, remaining))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)
        except OSError:
            if headers_sent:
                self.close_connection = True
            else:
                raise
        finally:
            stream.close()

    def handle_scan(self, book_id: str, pdf_page: int) -> None:
        with closing(self.db()) as conn:
            book = self.book_row(conn, book_id)
            if not 1 <= pdf_page <= int(book["pdf_pages"]):
                raise FileNotFoundError("页码超出范围")
        _, pdf_path = self.app.service.rl.project_path(book["pdf_path"], "书目 PDF 路径")
        if not pdf_path.is_file():
            raise FileNotFoundError("PDF 不存在")
        data = self.app.service.rl.render_scan(
            str(pdf_path), pdf_page, pdf_path.stat().st_mtime_ns)
        self.send_bytes(200, data, "image/jpeg")

    def handle_image(self, book_id: str, pdf_page: int, raw_index: str) -> None:
        try:
            index = int(raw_index)
        except ValueError as exc:
            raise ValueError("图片索引必须是整数") from exc
        with closing(self.db()) as conn:
            row = self.page_row(conn, book_id, pdf_page)
        images = json.loads(row["image_paths"] or "[]")
        if index < 0 or index >= len(images):
            raise FileNotFoundError("图片索引越界")
        _, image_path = self.app.service.rl.project_path(images[index], "图片路径")
        mime = mimetypes.guess_type(image_path.name)[0]
        if mime not in {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"}:
            raise ValueError("不支持的图片类型")
        if not image_path.is_file():
            raise FileNotFoundError("图片不存在")
        self.send_bytes(200, image_path.read_bytes(), mime)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Shujvku 局域网只读 HTTPS API")
    parser.add_argument("--host", default=None, help="显式 IPv4；auto 取默认路由源地址")
    parser.add_argument("--interface", default="wlan0", help="未指定 host 时使用的网卡")
    parser.add_argument("--bind-device", help="用 SO_BINDTODEVICE 限制实际入站网卡")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--allow-subnet", action="append", default=[],
                        help="可信 IPv4 网段，可重复；默认由监听地址派生 /24")
    parser.add_argument("--token-env", default="SHUJVKU_TOKEN")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--cert", type=Path)
    parser.add_argument("--key", type=Path)
    parser.add_argument("--release-root", type=Path, default=DEFAULT_ROOT / "current")
    parser.add_argument("--scripts-dir", type=Path)
    parser.add_argument("--library-db", type=Path)
    parser.add_argument("--embeddings", type=Path,
                        default=DEFAULT_ROOT / "data/derived/embeddings/vectors.sqlite3")
    parser.add_argument("--query-timeout", type=int, default=15)
    parser.add_argument("--query-max-retries", type=int, default=2)
    parser.add_argument("--lock-timeout", type=float, default=10.0)
    parser.add_argument("--candidate-window", type=int, default=200)
    parser.add_argument("--dim", type=int, help="测试/特殊索引用，默认从配置读取")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        host = resolve_host(args.host, args.interface)
        token = load_token(args.token_env, args.token_file)
        if not is_loopback_host(host) and (args.cert is None or args.key is None):
            raise ValueError("非 loopback 监听必须提供 --cert 与 --key")
        release_root = args.release_root.resolve()
        scripts_dir = args.scripts_dir or release_root / "scripts"
        library_db = args.library_db or release_root / "data/derived/reference_library/library.sqlite3"
        service = HybridSearchService(
            scripts_dir, args.embeddings, library_db,
            query_timeout=args.query_timeout,
            query_max_retries=args.query_max_retries,
            lock_timeout=args.lock_timeout,
            candidate_window=args.candidate_window,
            dim=args.dim)
        networks = [ipaddress.ip_network(item, strict=False) for item in args.allow_subnet]
        api = LanAPI(service, host, args.port, token, args.cert, args.key,
                     allowed_networks=networks or None, device=args.bind_device)
    except Exception as exc:  # noqa: BLE001
        print(f"启动失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    scheme = "https" if args.cert else "http"
    print(f"Shujvku LAN API: {scheme}://{host}:{api.port}/ "
          f"release={service.rl.ROOT.name} "
          f"index_ready={bool(service.engine and service.engine.vector_ok)}",
          flush=True)
    try:
        api.server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        api.server.server_close()
        service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
