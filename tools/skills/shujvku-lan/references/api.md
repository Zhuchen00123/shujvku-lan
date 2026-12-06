# Shujvku LAN API v1

Base URL: `https://<wlan0-ip>:8766`. All `/v1/*` routes require `Authorization: Bearer $SHUJVKU_TOKEN`. `/health` is public. TLS uses the owner-supplied CA (`SHUJVKU_CA`).

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | `status`, `api_version`, UTC `time` |
| GET | `/v1/capabilities` | release, books, pages, vectors, index/credential state, modes, candidate window |
| GET | `/v1/books?limit=&offset=` | paginated book metadata |
| GET | `/v1/books/{book_id}` | one book |
| GET | `/v1/search?q=&mode=&book_id=&limit=&offset=` | `fts`, `vec`, or `hybrid` |
| GET | `/v1/books/{book_id}/pages/{pdf_page}` | page JSON with `text`, `markdown`, `image_paths`, `urls` |
| GET | `/v1/books/{book_id}/markdown?from=&to=` | raw OCR Markdown, inclusive page range |
| GET | `/v1/books/{book_id}/pdf` | original PDF; single HTTP Range supported |
| GET | `/v1/books/{book_id}/pages/{pdf_page}/scan.jpg` | rendered original scan page |
| GET | `/v1/books/{book_id}/pages/{pdf_page}/images/{index}` | page image |
| GET | `/v1/openapi.json` | minimal machine-readable route list |

## Search response

```json
{
  "query": "反切注音",
  "requested_mode": "hybrid",
  "mode": "hybrid",
  "index_ready": true,
  "vector_used": true,
  "degraded": false,
  "degraded_reason": "",
  "total_is_approximate": true,
  "count": 10,
  "total_count": 200,
  "offset": 0,
  "limit": 10,
  "results": [{
    "book_id": "wangli_hanyuyinyun_2003",
    "pdf_page": 39,
    "title": "汉语音韵",
    "author": "王力",
    "snippet": "...",
    "score": 0.016,
    "sources": ["fts", "vec"],
    "page_url": "/v1/books/wangli_hanyuyinyun_2003/pages/39",
    "pdf_url": "/v1/books/wangli_hanyuyinyun_2003/pdf#page=39",
    "markdown_url": "/v1/books/wangli_hanyuyinyun_2003/markdown?from=39&to=39",
    "scan_url": "/v1/books/wangli_hanyuyinyun_2003/pages/39/scan.jpg"
  }]
}
```

- `fts`: exact `total_count`, normal pagination.
- `vec/hybrid`: fixed 200-candidate window after book filtering; `offset+limit` must be ≤200; `total_is_approximate=true`.
- `hybrid` vector failure: `requested_mode=hybrid`, `mode=fts`, `vector_used=false`, `degraded=true`, exact FTS count.
- `vec` vector failure: HTTP 503.

## Page JSON

```json
{
  "book_id": "wangli_hanyuyinyun_2003",
  "pdf_page": 39,
  "title": "汉语音韵",
  "author": "王力",
  "text": "...",
  "markdown": "...",
  "image_paths": ["..."],
  "urls": {
    "page": "/v1/books/wangli_hanyuyinyun_2003/pages/39",
    "pdf": "/v1/books/wangli_hanyuyinyun_2003/pdf#page=39",
    "markdown": "/v1/books/wangli_hanyuyinyun_2003/markdown?from=39&to=39",
    "scan": "/v1/books/wangli_hanyuyinyun_2003/pages/39/scan.jpg",
    "images": ["/v1/books/wangli_hanyuyinyun_2003/pages/39/images/0"]
  }
}
```

Markdown is raw OCR; relative image links are preserved. Use `image_paths`/`urls.images` as the authoritative image references.

## PDF Range

- `Range: bytes=0-3` → 206, `Content-Range: bytes 0-3/<size>`.
- `Range: bytes=100-` → 206 through EOF.
- `Range: bytes=-4` → 206 last four bytes.
- Invalid, multi-range, or unsatisfiable → 416 with `Content-Range: bytes */<size>`.

## Errors

```json
{"error":{"code":"invalid_argument","message":"..."}}
```

Status codes: 400 invalid argument, 401 missing/invalid token, 403 client outside the trusted subnet, 404 unknown resource, 429 vector search busy, 503 vector unavailable, 500 internal read failure. Error messages do not include server absolute paths.
