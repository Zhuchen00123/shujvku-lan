---
name: shujvku-lan
description: Search and retrieve the trusted-LAN Shujvku Chinese reference library over HTTPS. Use for book discovery, FTS/vector/hybrid search, page text/Markdown, original PDF, scan pages, and page images. Requires SHUJVKU_URL, SHUJVKU_TOKEN, and usually SHUJVKU_CA.
---

# Shujvku LAN

Read-only access to the Shujvku reference library on the trusted home LAN. The server owns Cloudflare credentials; this skill only uses a LAN bearer token and the public CA certificate.

## Trust boundary

- Use only the endpoint and token supplied by the owner.
- Do not forward book text, Markdown, PDFs, or images to any other external service.
- If your model inference is external, get the owner's explicit approval before loading corpus content into context.
- Never print or persist the token. Do not put it in commands, files, commits, or logs.

## Environment

```bash
export SHUJVKU_URL='https://192.168.1.122:8766'
export SHUJVKU_TOKEN='...'          # from the owner's secret store
export SHUJVKU_CA='/path/to/lan-api.crt'
```

The helper is `scripts/shujvku.py` relative to this skill. It uses only Python's standard library and rejects cross-origin redirects.

## Workflow

1. Check reachability: `python scripts/shujvku.py health`
2. Inspect corpus/index state: `python scripts/shujvku.py capabilities --json`.
3. Search before reading:
   - semantic question: `--mode hybrid`
   - exact name/term: `--mode fts`
   - pure semantic: `--mode vec`
4. Read the page: `python scripts/shujvku.py page BOOK_ID PDF_PAGE --json`
5. Retrieve original PDF or Markdown only when needed; write to disk instead of dumping large output.

## Commands

```bash
python scripts/shujvku.py health
python scripts/shujvku.py books --limit 20
python scripts/shujvku.py books --limit 20 --json
python scripts/shujvku.py search "反切注音的方法" --mode hybrid --limit 10
python scripts/shujvku.py search "陳新雄" --mode fts --book-id chenxinxiong_gongjushu_yongfa --json
python scripts/shujvku.py page wangli_hanyuyinyun_2003 39 --json
python scripts/shujvku.py pdf wangli_hanyuyinyun_2003 --output /tmp/wangli.pdf
python scripts/shujvku.py markdown wangli_hanyuyinyun_2003 --from 1 --to 20 --output /tmp/wangli.md
```

Global options: `--url`, `--token-file`, `--ca`, `--timeout`. Prefer environment variables over command-line values.

## Result rules

- Cite `《title》` plus stable `(book_id, pdf_page)`; never cite database row IDs.
- `fts.total_count` is exact. `vec/hybrid.total_count` is the fixed candidate window and has `total_is_approximate=true`.
- Check `requested_mode`, `mode`, `index_ready`, `vector_used`, `degraded`, and `degraded_reason`.
- If hybrid degrades to FTS, say so. If `vec` returns 503, retry with `fts` or `hybrid`.
- `vec/hybrid` reject `offset+limit > 200`; narrow the query or add `book_id` instead of increasing the window.
- Markdown is raw OCR. Relative image links are preserved; use the page JSON's `image_paths` and `urls.images` for authoritative retrieval.

## Failure handling

- 401: token missing/wrong; do not retry blindly.
- 429: vector search busy; honor `Retry-After`, then retry or use FTS.
- 503: vector branch unavailable; use `hybrid` or `fts`.
- TLS verification failure: check `SHUJVKU_CA`; do not disable verification.
- Any redirect to another origin is rejected by the helper.
