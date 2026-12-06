"""命令行入口。

    python -m vdb build  [--limit N] [--only-book ID] [--prune] [--dry-run]
                         [--allow-corpus-egress] [--media-root DIR]
    python -m vdb search "反切注音" [--mode hybrid|fts|vec] [--limit 10] [--json]
    python -m vdb eval   queries.jsonl [--k 10]
    python -m vdb stats
    python -m vdb verify
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

from .build import build
from .config import Config
from .eval import evaluate
from .search import SearchEngine
from .sources import Sources
from .store import Store


def _cfg(args) -> Config:
    return Config.load(
        model=getattr(args, "model", None),
        dim=getattr(args, "dim", None),
        vectors_db=getattr(args, "vectors_db", None),
        library_db=getattr(args, "library_db", None),
    )


def cmd_build(args) -> int:
    cfg = _cfg(args)
    stats = build(
        cfg,
        allow_egress=args.allow_corpus_egress,
        only_books=set(args.only_book) if args.only_book else None,
        exclude_books=set(args.exclude_book) if args.exclude_book else None,
        include_media=Path(args.media_root) if args.media_root else None,
        kinds=set(args.kind) if args.kind else None,
        prune=args.prune, dry_run=args.dry_run, limit=args.limit)
    print(json.dumps({
        "added": stats.added, "updated": stats.updated,
        "skipped": stats.skipped, "deleted": stats.deleted,
        "failed": stats.failed, "requests": stats.requests,
        "errors": stats.errors[:20],
    }, ensure_ascii=False, indent=2))
    return 0 if stats.failed == 0 else 1


def cmd_search(args) -> int:
    cfg = _cfg(args)
    engine = SearchEngine(cfg)
    try:
        res = engine.search(args.query, mode=args.mode, limit=args.limit)
    finally:
        engine.close()
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if not res["vector_available"] and args.mode != "fts":
        print(f"!! 向量分支已关闭：{res['vector_reason']}", file=sys.stderr)
    for i, h in enumerate(res["hits"], 1):
        tag = "+".join(h["sources"]) or "-"
        print(f"{i:2d}. [{tag:9s}] {h['title']} p{h['pdf_page']} "
              f"({h['book_id']}) score={h['score']}")
        print(f"    {h['snippet'][:80]}")
    return 0


def cmd_eval(args) -> int:
    cfg = _cfg(args)
    modes = tuple(args.mode) if args.mode else ("fts", "vec", "hybrid")
    report = evaluate(cfg, Path(args.queries), k=args.k, modes=modes)
    slim = {m: {kk: vv for kk, vv in v.items() if kk != "detail"}
            for m, v in report["modes"].items()}
    print(json.dumps({**report, "modes": slim}, ensure_ascii=False, indent=2))
    if args.detail:
        for m, v in report["modes"].items():
            print(f"\n== {m} ==")
            for r in v["detail"]:
                print("  ", r)
    return 0


def cmd_stats(args) -> int:
    cfg = _cfg(args)
    if not cfg.vectors_db.exists():
        print(f"向量库不存在：{cfg.vectors_db}")
        return 1
    store = Store(cfg.vectors_db)
    try:
        space = cfg.space_id
        meta = {k: store.get_meta(k) for k in
                ("space_id", "model", "dim", "source_digest", "source_db", "count")}
        print(json.dumps({
            "vectors_db": str(cfg.vectors_db),
            "current_space": space,
            "space_matches": meta["space_id"] == space,
            "meta": meta,
            "total_rows": store.count(),
            "rows_in_space": store.count(space),
            "by_kind": store.kind_counts(space),
        }, ensure_ascii=False, indent=2))
    finally:
        store.close()
    return 0


def cmd_verify(args) -> int:
    cfg = _cfg(args)
    problems: list[str] = []
    store = Store(cfg.vectors_db)
    src = Sources.open(cfg)
    try:
        space = cfg.space_id
        if store.get_meta("space_id") != space:
            problems.append(f"space_id 不匹配：{store.get_meta('space_id')} != {space}")
        if store.get_meta("source_digest") != src.digest:
            problems.append("source_digest 不匹配：向量库对应的是另一版源库")
        mat, keys, has_page = store.load_matrix(space, cfg.dim)
        if mat.size:
            dims = {mat.shape[1]}
            if dims != {cfg.dim}:
                problems.append(f"维度异常：{dims} != {cfg.dim}")
            norms = np.linalg.norm(mat, axis=1)
            bad = int((np.abs(norms - 1.0) > 1e-3).sum())
            if bad:
                problems.append(f"{bad} 条向量未归一化（|‖v‖-1|>1e-3）")
            if np.isnan(mat).any() or np.isinf(mat).any():
                problems.append("向量含 NaN/Inf")
        n_src = src.conn.execute(
            "SELECT COUNT(*) FROM pages WHERE length(trim(coalesce(text,'')))>=?",
            (cfg.min_text_chars,)).fetchone()[0]
        print(json.dumps({
            "vectors": len(keys),
            "with_page": int(has_page.sum()),
            "source_pages_eligible": n_src,
            "problems": problems or "none",
        }, ensure_ascii=False, indent=2))
    finally:
        store.close()
        src.close()
    return 0 if not problems else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="vdb", description="文科语料向量检索工具链")
    p.add_argument("--model")
    p.add_argument("--dim", type=int)
    p.add_argument("--vectors-db")
    p.add_argument("--library-db")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="增量构建")
    b.add_argument("--limit", type=int)
    b.add_argument("--only-book", action="append")
    b.add_argument("--exclude-book", action="append")
    b.add_argument("--media-root")
    b.add_argument("--kind", action="append",
                   choices=["text", "image", "video", "audio"])
    b.add_argument("--prune", action="store_true")
    b.add_argument("--dry-run", action="store_true")
    b.add_argument("--allow-corpus-egress", action="store_true",
                   help="确认馆藏文本可外发到 Cloudflare（AGENTS.md 默认禁止）")
    b.set_defaults(func=cmd_build)

    s = sub.add_parser("search", help="检索")
    s.add_argument("query")
    s.add_argument("--mode", default="hybrid", choices=["hybrid", "fts", "vec"])
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)

    e = sub.add_parser("eval", help="评测")
    e.add_argument("queries")
    e.add_argument("--k", type=int, default=10)
    e.add_argument("--mode", action="append")
    e.add_argument("--detail", action="store_true")
    e.set_defaults(func=cmd_eval)

    st = sub.add_parser("stats", help="库状态")
    st.set_defaults(func=cmd_stats)

    v = sub.add_parser("verify", help="一致性校验")
    v.set_defaults(func=cmd_verify)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
