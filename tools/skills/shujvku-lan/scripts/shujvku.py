#!/usr/bin/env python3
"""Shujvku LAN Skill helper（仅 Python 标准库）。

凭据只从环境变量或 600 权限的 token 文件读取，不接受命令行 token。
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import ssl
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


class UnsafeRedirect(urllib.error.HTTPError):
    pass


class DownloadError(RuntimeError):
    pass


def validate_base(base: str) -> str:
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("SHUJVKU_URL 必须是 HTTP(S) 地址")
    if parsed.scheme == "http":
        host = parsed.hostname or ""
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host == "localhost"
        if not loopback:
            raise ValueError("非 loopback 地址必须使用 HTTPS")
    return base


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        old_port = old.port or (443 if old.scheme == "https" else 80)
        new_port = new.port or (443 if new.scheme == "https" else 80)
        if (old.scheme, old.hostname, old_port) != (new.scheme, new.hostname, new_port):
            raise UnsafeRedirect(req.full_url, code, "跨源重定向已拒绝", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def context(ca: str | None) -> ssl.SSLContext:
    if ca:
        return ssl.create_default_context(cafile=ca)
    return ssl.create_default_context()


def opener(ca: str | None) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), SafeRedirectHandler(),
        urllib.request.HTTPSHandler(context=context(ca)))


def token_from(token_file: Path | None) -> str:
    token = os.environ.get("SHUJVKU_TOKEN", "").strip()
    if not token and token_file is not None:
        token = token_file.read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError("缺少 SHUJVKU_TOKEN（或 --token-file）")
    return token


def request(op: urllib.request.OpenerDirector, base: str, path: str,
            token: str | None, timeout: float = 30.0) -> urllib.response.addinfourl:
    req = urllib.request.Request(base + path)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    return op.open(req, timeout=timeout)


def read_json(resp) -> Any:
    return json.loads(resp.read().decode("utf-8"))


def print_search(data: dict[str, Any]) -> None:
    print(f"mode={data.get('mode')} vector_used={data.get('vector_used')} "
          f"degraded={data.get('degraded')} total={data.get('total_count')} "
          f"approximate={data.get('total_is_approximate')}")
    for i, hit in enumerate(data.get("results", []), 1):
        sources = "+".join(hit.get("sources", []))
        print(f"{i}. 《{hit.get('title','')}》 PDF 第 {hit.get('pdf_page')} 页 "
              f"[{sources}] {hit.get('book_id')}")
        snippet = (hit.get("snippet") or "").replace("\n", " ")
        print(f"   {snippet[:240]}")
        print(f"   {hit.get('page_url','')}")


def print_books(data: dict[str, Any]) -> None:
    print(f"共 {data.get('total_count')} 本；本页 {data.get('count')} 本")
    for book in data.get("results", []):
        print(f"- {book.get('title')} — {book.get('author')} "
              f"({book.get('pdf_pages')} 页) [{book.get('book_id')}]")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Shujvku LAN Skill helper")
    parser.add_argument("--url", default=os.environ.get("SHUJVKU_URL", ""))
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--ca", default=os.environ.get("SHUJVKU_CA"))
    parser.add_argument("--timeout", type=float, default=30.0)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("health")
    capabilities = sub.add_parser("capabilities")
    capabilities.add_argument("--json", action="store_true")

    books = sub.add_parser("books")
    books.add_argument("--limit", type=int, default=20)
    books.add_argument("--offset", type=int, default=0)
    books.add_argument("--json", action="store_true")

    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument("--mode", choices=["fts", "vec", "hybrid"], default="hybrid")
    search.add_argument("--book-id")
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--offset", type=int, default=0)
    search.add_argument("--json", action="store_true")

    page = sub.add_parser("page")
    page.add_argument("book_id")
    page.add_argument("pdf_page", type=int)
    page.add_argument("--json", action="store_true")

    pdf = sub.add_parser("pdf")
    pdf.add_argument("book_id")
    pdf.add_argument("--output", type=Path, required=True)

    md = sub.add_parser("markdown")
    md.add_argument("book_id")
    md.add_argument("--from", dest="from_page", type=int, default=1)
    md.add_argument("--to", dest="to_page", type=int)
    md.add_argument("--output", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base = args.url.strip().rstrip("/")
    if not base:
        print("缺少 SHUJVKU_URL（或 --url）", file=sys.stderr)
        return 2
    try:
        base = validate_base(base)
        token = None if args.command == "health" else token_from(args.token_file)
        op = opener(args.ca)
        if args.command == "health":
            data = read_json(request(op, base, "/health", None, args.timeout))
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.command == "capabilities":
            data = read_json(request(op, base, "/v1/capabilities", token, args.timeout))
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.command == "books":
            qs = urllib.parse.urlencode({"limit": args.limit, "offset": args.offset})
            data = read_json(request(op, base, "/v1/books?" + qs, token, args.timeout))
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                print_books(data)
            return 0
        if args.command == "search":
            params = {"q": args.query, "mode": args.mode,
                      "limit": args.limit, "offset": args.offset}
            if args.book_id:
                params["book_id"] = args.book_id
            qs = urllib.parse.urlencode(params)
            data = read_json(request(op, base, "/v1/search?" + qs, token, args.timeout))
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                print_search(data)
            return 0
        if args.command == "page":
            bid = urllib.parse.quote(args.book_id, safe="")
            data = read_json(request(op, base, f"/v1/books/{bid}/pages/{args.pdf_page}",
                                     token, args.timeout))
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                print(f"{data['title']} — PDF 第 {data['pdf_page']} 页 [{data['book_id']}]")
                print(data.get("markdown") or data.get("text") or "")
            return 0
        if args.command in ("pdf", "markdown"):
            bid = urllib.parse.quote(args.book_id, safe="")
            if args.command == "pdf":
                path = f"/v1/books/{bid}/pdf"
            else:
                params = {"from": args.from_page}
                if args.to_page is not None:
                    params["to"] = args.to_page
                path = f"/v1/books/{bid}/markdown?" + urllib.parse.urlencode(params)
            with request(op, base, path, token, args.timeout) as resp:
                save_response(resp, args.output)
            print(str(args.output))
            return 0
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            message = json.loads(raw).get("error", {}).get("message", raw)
        except Exception:  # noqa: BLE001
            message = raw[:300]
        print(f"HTTP {exc.code}: {message}", file=sys.stderr)
        return 2
    except UnsafeRedirect as exc:
        print(f"安全中止：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 2


def save_response(resp, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    expected = resp.headers.get("Content-Length")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{output.name}.", dir=str(output.parent))
    tmp = Path(tmp_name)
    count = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                block = resp.read(64 * 1024)
                if not block:
                    break
                out.write(block)
                count += len(block)
        if expected is not None and count != int(expected):
            raise DownloadError(f"响应截断：收到 {count} / {expected} 字节")
        os.replace(tmp, output)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
