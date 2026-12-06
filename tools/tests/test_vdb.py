"""离线单元测试：不调 API、不碰真实库。

    /srv/shujvku/venv/bin/python tests/test_vdb.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np

from vdb.config import Config, MAX_CHUNK_CHARS, DOC_PREFIX
from vdb.eval import mrr, ndcg_at_k, recall_at_k
from vdb.search import rrf
from vdb.sources import split_text
from vdb.store import Store

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILS.append(name)


def test_split_text() -> None:
    print("split_text")
    check("短文本不切", split_text("短句", 100, 10) == ["短句"])
    check("空文本返回空", split_text("   ", 100, 10) == [])

    long_no_nl = "字" * 1000
    chunks = split_text(long_no_nl, 100, 10)
    check("无换行长文本被硬切", len(chunks) >= 10, str(len(chunks)))
    check("每块不超上限", all(len(c) <= 100 for c in chunks),
          str([len(c) for c in chunks]))

    many_short = "\n".join("行" * 5 for _ in range(100))
    chunks = split_text(many_short, 100, 10)
    check("多短段合并后不超限", all(len(c) <= 100 for c in chunks))
    check("多短段内容不丢", sum(len(c) for c in chunks) >= len(many_short) - 20,
          f"{sum(len(c) for c in chunks)} vs {len(many_short)}")

    try:
        split_text("x" * 200, 100, 100)
        check("overlap>=max 应报错", False)
    except ValueError:
        check("overlap>=max 应报错", True)


def test_rrf() -> None:
    print("rrf")
    fused, tags = rrf([["a", "b", "c"], ["b", "c", "d"]], k=60)
    order = [k for k, _ in fused]
    check("两路都排前的项靠前", order[0] == "b", str(order))
    check("并集完整", set(order) == {"a", "b", "c", "d"})
    check("来源标签正确", tags["b"] == ["fts", "vec"], str(tags["b"]))
    check("单路标签正确", tags["a"] == ["fts"], str(tags["a"]))
    check("分数单调不增", all(fused[i][1] >= fused[i + 1][1]
                              for i in range(len(fused) - 1)))
    empty, _ = rrf([[], []])
    check("空输入返回空", empty == [])


def test_store() -> None:
    print("store")
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "v.sqlite3"
        st = Store(db)
        vec = np.arange(4, dtype=np.float32).tobytes()
        rows = [{"item_key": f"text:b:1:{i}", "kind": "text", "space_id": "s1",
                 "input_sha": f"h{i}", "book_id": "b", "pdf_page": 1,
                 "ref": "t", "vec": vec, "dim": 4} for i in range(3)]
        st.upsert(rows)
        check("写入 3 条", st.count("s1") == 3)
        check("existing 映射正确",
              st.existing("s1") == {f"text:b:1:{i}": f"h{i}" for i in range(3)})

        mat, keys, has_page = st.load_matrix("s1", 4)
        check("矩阵形状", mat.shape == (3, 4), str(mat.shape))
        check("页关联掩码", has_page.all())
        check("矩阵已归一化",
              np.allclose(np.linalg.norm(mat, axis=1), 1.0), str(np.linalg.norm(mat, axis=1)))

        # 覆盖写：同 key 改 sha
        rows[0]["input_sha"] = "changed"
        st.upsert([rows[0]])
        check("覆盖不增行", st.count("s1") == 3)
        check("sha 已更新", st.existing("s1")["text:b:1:0"] == "changed")

        # 复合主键 (space_id, item_key)：同一 key 可在两个空间并存
        rows2 = [dict(rows[1], space_id="s2", input_sha="h-in-s2")]
        st.upsert(rows2)
        check("两空间可并存",
              st.count("s1") == 3 and st.count("s2") == 1,
              f"s1={st.count('s1')} s2={st.count('s2')}")
        check("跨空间互不影响",
              st.existing("s1")["text:b:1:1"] == "h1",
              st.existing("s1")["text:b:1:1"])

        n = st.purge_other_spaces("s2")
        check("purge 清掉旧空间的行", n == 3 and st.count("s2") == 1,
              f"purged={n} s2={st.count('s2')}")

        st.upsert([dict(r, space_id="s1") for r in rows[:2]])
        check("回到 s1", st.count("s1") == 2 and st.count("s2") == 1,
              f"s1={st.count('s1')} s2={st.count('s2')}")
        deleted = st.delete(["text:b:1:0"], "s1")
        check("删除单条", deleted == 1 and st.count("s1") == 1)

        check("rows_for_keys 空输入", st.rows_for_keys([], "s1") == {})
        got = st.rows_for_keys(["text:b:1:1"], "s1")
        check("rows_for_keys 命中", len(got) == 1, str(len(got)))
        st.close()

        st2 = Store(db)
        check("重开后数据在", st2.count("s1") == 1)
        st2.close()


def test_metrics() -> None:
    print("metrics")
    ranked = [("b", 1), ("b", 2), ("b", 3)]
    check("recall 全中", recall_at_k(ranked, [("b", 1), ("b", 2)], 10) == 1.0)
    check("recall 半中", recall_at_k(ranked, [("b", 1), ("x", 9)], 10) == 0.5)
    check("recall 空标注", recall_at_k(ranked, [], 10) == 0.0)
    check("mrr 首位", mrr(ranked, [("b", 1)]) == 1.0)
    check("mrr 第三位", abs(mrr(ranked, [("b", 3)]) - 1 / 3) < 1e-9)
    check("mrr 未中", mrr(ranked, [("z", 9)]) == 0.0)
    check("ndcg 首位为 1", abs(ndcg_at_k(ranked, [("b", 1)], 10) - 1.0) < 1e-9)
    check("ndcg 空标注", ndcg_at_k(ranked, [], 10) == 0.0)


def test_space_id() -> None:
    print("space_id")
    import os
    os.environ.setdefault("CF_ACCOUNT_ID", "x")
    os.environ.setdefault("CF_API_TOKEN", "y")
    a = Config.load()
    b = Config.load(dim=256)
    c = Config.load(max_chunk_chars=3000)
    check("同配置同 space", a.space_id == Config.load().space_id)
    check("换维度换 space", a.space_id != b.space_id)
    check("换分块换 space", a.space_id != c.space_id)
    check("doc_text 带前缀",
          a.doc_text("书", "正文") == DOC_PREFIX.format(title="书") + "正文")
    check("前缀长度计入预算", len(a.doc_text("书", "x" * 10)) > 10)


def main() -> int:
    test_split_text()
    test_rrf()
    test_store()
    test_metrics()
    test_space_id()
    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
