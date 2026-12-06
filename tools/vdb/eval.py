"""检索评测：Recall@k / MRR / nDCG@10。

评测集格式（JSONL，一行一条）：

    {"q": "反切注音的原理", "relevant": [["chenxinxiong_shengyunxue_2005", 312], ...]}

relevant 用 (book_id, pdf_page)，与系统永久引用一致。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterable

from .config import Config
from .search import SearchEngine


def load_queries(path: Path) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            obj = json.loads(line)
            obj["relevant"] = [(b, int(p)) for b, p in obj["relevant"]]
            out.append(obj)
    return out


def recall_at_k(ranked: list[tuple[str, int]], relevant: Iterable[tuple[str, int]], k: int) -> float:
    rel = set(relevant)
    if not rel:
        return 0.0
    top = set(ranked[:k])
    return len(top & rel) / len(rel)


def mrr(ranked: list[tuple[str, int]], relevant: Iterable[tuple[str, int]]) -> float:
    rel = set(relevant)
    for i, key in enumerate(ranked, 1):
        if key in rel:
            return 1.0 / i
    return 0.0


def ndcg_at_k(ranked: list[tuple[str, int]], relevant: Iterable[tuple[str, int]], k: int) -> float:
    rel = set(relevant)
    dcg = sum(1.0 / math.log2(i + 1)
              for i, key in enumerate(ranked[:k], 1) if key in rel)
    ideal = sum(1.0 / math.log2(i + 1) for i in range(1, min(len(rel), k) + 1))
    return dcg / ideal if ideal else 0.0


def evaluate(cfg: Config, queries_path: Path, k: int = 10,
             modes: tuple[str, ...] = ("fts", "vec", "hybrid"),
             limit: int = 50) -> dict[str, Any]:
    queries = load_queries(queries_path)
    engine = SearchEngine(cfg)
    try:
        report: dict[str, Any] = {
            "queries": len(queries), "k": k,
            "vector_available": engine.vector_ok,
            "vector_reason": engine.vector_reason,
            "modes": {},
        }
        for mode in modes:
            rows = []
            for q in queries:
                try:
                    res = engine.search(q["q"], mode=mode, limit=limit)
                except RuntimeError as exc:
                    rows.append({"q": q["q"], "error": str(exc)})
                    continue
                ranked = [(h["book_id"], h["pdf_page"]) for h in res["hits"]]
                rows.append({
                    "q": q["q"],
                    "recall": recall_at_k(ranked, q["relevant"], k),
                    "mrr": mrr(ranked, q["relevant"]),
                    "ndcg": ndcg_at_k(ranked, q["relevant"], k),
                })
            ok = [r for r in rows if "error" not in r]
            report["modes"][mode] = {
                "n": len(ok),
                "recall@k": round(sum(r["recall"] for r in ok) / len(ok), 4) if ok else None,
                "mrr": round(sum(r["mrr"] for r in ok) / len(ok), 4) if ok else None,
                "ndcg@k": round(sum(r["ndcg"] for r in ok) / len(ok), 4) if ok else None,
                "detail": rows,
            }
        return report
    finally:
        engine.close()
