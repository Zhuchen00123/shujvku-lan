"""针对 Codex 二审 11 条 MUST 的回归测试。

全部离线：用临时 SQLite 源库 + 假嵌入器，不碰真实馆藏、不调 API。

    /srv/shujvku/venv/bin/python tests/test_regressions.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np

import vdb.build as build_mod
import vdb.search as search_mod
from vdb.config import Config
from vdb.store import Store, StoreError

os.environ.setdefault("CF_ACCOUNT_ID", "test-acc")
os.environ.setdefault("CF_API_TOKEN", "test-token")

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILS.append(name)


# ---------------- 假嵌入器 ----------------

class FakeEmbedder:
    """确定性向量；可按调用序号制造失败。"""

    fail_on: set[int] = set()
    calls = 0

    def __init__(self, cfg):
        self.cfg = cfg
        self.usage = type("U", (), {"requests": 0})()

    def _vec(self, text: str) -> list[float]:
        import hashlib
        d = hashlib.sha256(text.encode("utf-8")).digest()
        v = np.frombuffer(d[:4], dtype=np.uint8).astype(np.float32) + 1.0
        return (v / np.linalg.norm(v)).tolist()

    def embed_texts(self, texts):
        FakeEmbedder.calls += 1
        if FakeEmbedder.calls in FakeEmbedder.fail_on:
            from vdb.cf import EmbedError
            raise EmbedError("simulated failure")
        self.usage.requests += 1
        return [self._vec(t) for t in texts]

    def embed_media(self, paths, kind):
        FakeEmbedder.calls += 1
        if FakeEmbedder.calls in FakeEmbedder.fail_on:
            from vdb.cf import EmbedError
            raise EmbedError("simulated failure")
        self.usage.requests += 1
        return [self._vec(str(p)) for p in paths]


# ---------------- 夹具 ----------------

def make_library(root: Path, n_pages: int = 6, name: str = "library.sqlite3") -> Path:
    lib_dir = root / "current/data/derived/reference_library"
    lib_dir.mkdir(parents=True, exist_ok=True)
    db = lib_dir / name
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE books (book_id TEXT PRIMARY KEY, title TEXT NOT NULL,
          author TEXT NOT NULL, pdf_path TEXT NOT NULL, original_path TEXT NOT NULL,
          sha256 TEXT NOT NULL, bytes INTEGER, pdf_pages INTEGER,
          publisher TEXT NOT NULL, publication_date TEXT NOT NULL,
          isbn_printed TEXT NOT NULL, copyright_pdf_page INTEGER);
        CREATE TABLE pages (id INTEGER PRIMARY KEY, book_id TEXT NOT NULL,
          title TEXT NOT NULL, author TEXT NOT NULL, pdf_page INTEGER NOT NULL,
          text TEXT NOT NULL, markdown TEXT NOT NULL, search_text TEXT NOT NULL,
          image_paths TEXT NOT NULL, source_pdf TEXT NOT NULL,
          UNIQUE(book_id, pdf_page));
        CREATE VIRTUAL TABLE pages_fts USING fts5(page_id UNINDEXED,
          search_text, tokenize='trigram');
    """)
    conn.execute("INSERT INTO books VALUES ('a','书A','作者','p','o','sha',1,?,"
                 "'pub','2020','isbn',1)", (n_pages,))
    for i in range(1, n_pages + 1):
        text = f"第{i}页 这是一段足够长的测试正文，用于满足最少字符门槛。"
        conn.execute("INSERT INTO pages VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (i, "a", "书A", "作者", i, text, text, text, "[]", "s.pdf"))
        conn.execute("INSERT INTO pages_fts VALUES (?,?)", (str(i), text))
    conn.commit()
    conn.close()
    return db


def make_cfg(root: Path, lib: Path, **over) -> Config:
    cfg = Config.load()
    cfg.root = root
    cfg.library_db = lib
    cfg.vectors_db = root / "vec/vectors.sqlite3"
    cfg.dim = 4
    cfg.batch_text = 2
    cfg.batch_media = 2
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


def patch_embedders(monkey_target="both"):
    if monkey_target in ("both", "build"):
        build_mod.CloudflareEmbedder = FakeEmbedder
    if monkey_target in ("both", "search"):
        search_mod.CloudflareEmbedder = FakeEmbedder


def reset_fake(fail_on=()):
    FakeEmbedder.calls = 0
    FakeEmbedder.fail_on = set(fail_on)


# ---------------- 用例 ----------------

def t_path_with_hash() -> None:
    """MUST 1：源库路径含 # 不能截断只读 URI。"""
    print("MUST1 路径含 #")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 3, name="catalog#final.sqlite3")
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)
        eng = search_mod.SearchEngine(cfg)
        try:
            check("能打开含 # 的源库", eng.vector_ok, eng.vector_reason)
            res = eng.search("测试正文", mode="hybrid", limit=3)
            check("检索有结果", len(res["hits"]) > 0)
        finally:
            eng.close()


def t_purge_after_checks() -> None:
    """MUST 2：dry-run 与拒绝外发都不能清旧空间。"""
    print("MUST2 换空间不清库")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)

        # 换空间后 dry-run
        cfg2 = make_cfg(root, lib, dim=8)
        reset_fake()
        build_mod.build(cfg2, allow_egress=True, dry_run=True, verbose=False)
        st = Store(cfg.vectors_db)
        try:
            check("dry-run 后旧向量还在", st.count(cfg.space_id) > 0,
                  str(st.count(cfg.space_id)))
            check("dry-run 未改 meta", st.get_meta("space_id") == cfg.space_id,
                  str(st.get_meta("space_id")))
        finally:
            st.close()

        # 换空间后拒绝外发
        try:
            build_mod.build(cfg2, allow_egress=False, verbose=False)
            check("无授权应拒绝", False)
        except SystemExit:
            check("无授权应拒绝", True)
        st = Store(cfg.vectors_db)
        try:
            check("拒绝后旧向量还在", st.count(cfg.space_id) > 0)
        finally:
            st.close()


def t_prune_kind_scope() -> None:
    """MUST 3：prune 不能删本次未枚举的 kind。"""
    print("MUST3 prune 不越 kind")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)

        # 手工塞一条 image 行（本次枚举不含 image）
        st = Store(cfg.vectors_db)
        st.upsert([{"item_key": "image:x.png", "kind": "image",
                    "space_id": cfg.space_id, "input_sha": "h", "book_id": "a",
                    "pdf_page": 1, "ref": "x.png",
                    "vec": np.ones(4, dtype=np.float32).tobytes(), "dim": 4}])
        before = st.count(cfg.space_id)
        st.close()

        reset_fake()
        build_mod.build(cfg, allow_egress=True, kinds={"text"}, prune=True, verbose=False)
        st = Store(cfg.vectors_db)
        try:
            got = st.count(cfg.space_id)
            check("image 行未被误删", got == before, f"{before} -> {got}")
        finally:
            st.close()


def t_delete_space_scoped() -> None:
    """MUST 4：删除必须带 space_id。"""
    print("MUST4 删除按空间隔离")
    with tempfile.TemporaryDirectory() as td:
        st = Store(Path(td) / "v.sqlite3")
        try:
            vec = np.ones(4, dtype=np.float32).tobytes()
            st.upsert([{"item_key": "k", "kind": "text", "space_id": "A",
                        "input_sha": "h", "book_id": "a", "pdf_page": 1,
                        "ref": "r", "vec": vec, "dim": 4}])
            n = st.delete(["k"], "B")   # 空间不符，不应删
            check("跨空间删除无效", n == 0 and st.count("A") == 1)
            n = st.delete(["k"], "A")
            check("同空间删除有效", n == 1 and st.count("A") == 0)
        finally:
            st.close()


def t_partial_no_digest() -> None:
    """MUST 5：局部构建不发布 source_digest。"""
    print("MUST5 局部构建不发布指纹")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 6)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)
        st = Store(cfg.vectors_db)
        full_digest = st.get_meta("source_digest")
        st.close()
        check("全量构建写入指纹", bool(full_digest))

        # 改源库 → 局部构建
        conn = sqlite3.connect(lib)
        conn.execute("UPDATE pages SET text='改过 内容 汉字 测试' WHERE pdf_page=1")
        conn.execute("UPDATE pages_fts SET search_text='改过 内容 汉字 测试' WHERE page_id='1'")
        conn.commit()
        conn.close()

        reset_fake()
        build_mod.build(cfg, allow_egress=True, limit=2, verbose=False)
        st = Store(cfg.vectors_db)
        try:
            check("局部构建不改指纹", st.get_meta("source_digest") == full_digest,
                  str(st.get_meta("source_digest")))
        finally:
            st.close()

        eng = search_mod.SearchEngine(cfg)
        try:
            check("检索侧因此关闭向量", not eng.vector_ok, eng.vector_reason)
        finally:
            eng.close()


def t_cached_engine_refresh() -> None:
    """MUST 6：已初始化的实例要能察觉版本变化。"""
    print("MUST6 缓存实例复核版本")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)

        eng = search_mod.SearchEngine(cfg)
        try:
            check("初始可用", eng.vector_ok, eng.vector_reason)
            eng.search("内容", mode="hybrid", limit=2)
            # 篡改 meta 模拟另一进程换版本
            st = Store(cfg.vectors_db)
            st.set_meta("source_digest", "deadbeef")
            st.close()
            eng.search("内容", mode="hybrid", limit=2)
            check("察觉 digest 变化", not eng.vector_ok, eng.vector_reason)
        finally:
            eng.close()


def t_failed_not_counted() -> None:
    """MUST 7：失败批次不能算成已完成。"""
    print("MUST7 失败不计入完成")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 6)
        cfg = make_cfg(root, lib, batch_text=2)
        patch_embedders("both")
        reset_fake(fail_on={2})     # 第 2 批失败
        stats = build_mod.build(cfg, allow_egress=True, verbose=False)
        check("failed 记录了 2 条", stats.failed == 2, str(stats.failed))
        check("added 只算提交成功的", stats.added + stats.updated == 4,
              f"added={stats.added} updated={stats.updated}")
        st = Store(cfg.vectors_db)
        try:
            check("库里确实只有 4 条", st.count(cfg.space_id) == 4,
                  str(st.count(cfg.space_id)))
        finally:
            st.close()


def t_candidate_filter_first() -> None:
    """MUST 8：无页关联的向量不能挤掉有效候选。"""
    print("MUST8 候选先过滤再截断")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 2)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)

        st = Store(cfg.vectors_db)
        # 塞 60 条无页关联、且与查询向量完全同向的项（相似度 1.0，必然排最前）
        qv = np.array(FakeEmbedder(cfg)._vec("测试正文"), dtype=np.float32)
        rows = []
        for i in range(60):
            rows.append({"item_key": f"image:noise{i:03d}", "kind": "image",
                         "space_id": cfg.space_id, "input_sha": f"n{i}",
                         "book_id": None, "pdf_page": None, "ref": f"n{i}",
                         "vec": qv.tobytes(), "dim": 4})
        st.upsert(rows)
        st.close()

        eng = search_mod.SearchEngine(cfg)
        try:
            got = eng.vec_rank("内容", limit=2)
            check("仍能召回有页关联的项", len(got) > 0, str(got))
        finally:
            eng.close()


def t_rrf_dedupe() -> None:
    """MUST 9：同一路重复项只计一次。"""
    print("MUST9 RRF 去重")
    a, b = ("a", 1), ("b", 1)
    fused, tags = search_mod.rrf([[a, a, b], [b]], k=60)
    scores = dict(fused)
    check("重复项只加一次分", abs(scores[a] - 1 / 61) < 1e-12, str(scores[a]))
    check("标签不重复", tags[a] == ["fts"], str(tags[a]))
    check("B 因双路高于 A", scores[b] > scores[a], f"{scores[b]} vs {scores[a]}")


def t_matrix_validation() -> None:
    """MUST 10：BLOB 长度/维度异常要报错，不能静默广播。"""
    print("MUST10 向量校验")
    with tempfile.TemporaryDirectory() as td:
        st = Store(Path(td) / "v.sqlite3")
        try:
            st.upsert([{"item_key": "short", "kind": "text", "space_id": "S",
                        "input_sha": "h", "book_id": "a", "pdf_page": 1,
                        "ref": "r",
                        "vec": np.array([1.0], dtype=np.float32).tobytes(), "dim": 4}])
            try:
                st.load_matrix("S", 4)
                check("短 BLOB 应报错", False)
            except StoreError:
                check("短 BLOB 应报错", True)

            st2 = Store(Path(td) / "w.sqlite3")
            st2.upsert([{"item_key": "d", "kind": "text", "space_id": "S",
                         "input_sha": "h", "book_id": "a", "pdf_page": 1,
                         "ref": "r", "vec": np.ones(4, dtype=np.float32).tobytes(),
                         "dim": 4}])
            try:
                st2.load_matrix("S", 8)
                check("维度不符应报错", False)
            except StoreError:
                check("维度不符应报错", True)
            st2.close()
        finally:
            st.close()


def t_limit_zero_prune() -> None:
    """MUST 11：limit=0 也要触发互斥。"""
    print("MUST11 limit=0 互斥")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        try:
            build_mod.build(cfg, allow_egress=True, prune=True, limit=0, verbose=False)
            check("limit=0 应拒绝", False)
        except SystemExit:
            check("limit=0 应拒绝", True)


def t_hybrid_survives_bad_vectors() -> None:
    """补充：向量数据坏了，hybrid 仍应返回 FTS 结果。"""
    print("补充 hybrid 降级")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 3)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)

        st = Store(cfg.vectors_db)
        st.upsert([{"item_key": "text:a:1", "kind": "text", "space_id": cfg.space_id,
                    "input_sha": "x", "book_id": "a", "pdf_page": 1, "ref": "r",
                    "vec": np.array([1.0], dtype=np.float32).tobytes(), "dim": 4}])
        st.close()

        eng = search_mod.SearchEngine(cfg)
        try:
            res = eng.search("测试正文", mode="hybrid", limit=3)
            check("hybrid 未抛异常", True)
            check("退回 FTS 有结果", len(res["hits"]) > 0, str(len(res["hits"])))
            check("标出降级原因", bool(res["degraded"]) or not res["vector_available"],
                  str(res["degraded"]))
        finally:
            eng.close()



def t_space_publish_atomic() -> None:
    """三审 A：换空间 + --limit 0 / 失败构建，不能清掉在用向量。"""
    print("A 换空间原子发布")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 4)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)
        old_space = cfg.space_id

        cfg2 = make_cfg(root, lib, dim=8)      # 换维度 = 换空间
        reset_fake()
        build_mod.build(cfg2, allow_egress=True, limit=0, verbose=False)
        st = Store(cfg.vectors_db)
        try:
            check("limit=0 不清旧空间", st.count(old_space) > 0, str(st.count(old_space)))
            check("meta 未改", st.get_meta("space_id") == old_space)
        finally:
            st.close()

        # 全部失败
        reset_fake(fail_on=set(range(1, 20)))
        build_mod.build(cfg2, allow_egress=True, verbose=False)
        st = Store(cfg.vectors_db)
        try:
            check("全失败不清旧空间", st.count(old_space) > 0, str(st.count(old_space)))
            check("全失败不改 meta", st.get_meta("space_id") == old_space)
        finally:
            st.close()

        # 成功后才切换
        reset_fake()
        build_mod.build(cfg2, allow_egress=True, verbose=False)
        st = Store(cfg.vectors_db)
        try:
            check("成功后切到新空间", st.get_meta("space_id") == cfg2.space_id)
            check("旧空间已回收", st.count(old_space) == 0, str(st.count(old_space)))
        finally:
            st.close()


def t_kind_no_publish() -> None:
    """三审 B：--kind 过滤的构建不发布新指纹。"""
    print("B 按类型构建不发布")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 4)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)
        st = Store(cfg.vectors_db)
        d1 = st.get_meta("source_digest")
        st.close()

        conn = sqlite3.connect(lib)
        conn.execute("UPDATE pages SET text='改过之后的正文，长度仍然足够通过门槛。' WHERE pdf_page=1")
        conn.commit()
        conn.close()

        reset_fake()
        stats = build_mod.build(cfg, allow_egress=True, kinds={"image"}, verbose=False)
        check("标记为不完整", not stats.complete)
        st = Store(cfg.vectors_db)
        try:
            check("指纹未变", st.get_meta("source_digest") == d1)
        finally:
            st.close()


def t_prune_empty_scan() -> None:
    """三审 C：全量扫描但产出 0 条时，prune 仍应删掉过期行。"""
    print("C 空扫描也能 prune")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 4)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)
        st = Store(cfg.vectors_db)
        n0 = st.count(cfg.space_id)
        st.close()
        check("初始有向量", n0 == 4, str(n0))

        # 把正文全降到门槛以下
        conn = sqlite3.connect(lib)
        conn.execute("UPDATE pages SET text='短'")
        conn.commit()
        conn.close()

        reset_fake()
        stats = build_mod.build(cfg, allow_egress=True, prune=True, verbose=False)
        check("删除了过期行", stats.deleted == 4, str(stats.deleted))
        st = Store(cfg.vectors_db)
        try:
            check("库内已清空", st.count(cfg.space_id) == 0, str(st.count(cfg.space_id)))
        finally:
            st.close()


def t_refresh_detects_row_insert() -> None:
    """三审 D：向量库新增行也要让缓存实例失效。"""
    print("D 向量库变更可察觉")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 2)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)

        eng = search_mod.SearchEngine(cfg)
        try:
            eng._load()
            before = len(eng._keys)
            st = Store(cfg.vectors_db)
            st.upsert([{"item_key": "image:new", "kind": "image",
                        "space_id": cfg.space_id, "input_sha": "new",
                        "book_id": "a", "pdf_page": 1, "ref": "new.png",
                        "vec": np.ones(4, dtype=np.float32).tobytes(), "dim": 4}])
            st.close()
            eng._refresh()
            eng._load()
            check("矩阵已重载", len(eng._keys) == before + 1,
                  f"{before} -> {len(eng._keys)}")
        finally:
            eng.close()


def t_refresh_error_closes() -> None:
    """三审 E：校验读失败时关闭向量分支，不能沿用旧状态。"""
    print("E 校验失败即关闭")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 2)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)

        eng = search_mod.SearchEngine(cfg)
        try:
            check("初始可用", eng.vector_ok)
            eng.lib.close()          # 让后续读取抛 sqlite3 错误
            eng._cache_key = None
            eng._refresh()
            check("读失败后关闭", not eng.vector_ok, eng.vector_reason)
        finally:
            try:
                eng.store.close()
            except Exception:
                pass


def t_non_blob_vector() -> None:
    """三审 F：TEXT 向量要报 StoreError，不能漏出 TypeError。"""
    print("F 非 BLOB 向量")
    with tempfile.TemporaryDirectory() as td:
        st = Store(Path(td) / "v.sqlite3")
        try:
            st.conn.execute(
                "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("text:a:1", "text", "S", "h", "a", 1, "r", "x" * 16, 4, "now"))
            st.conn.commit()
            try:
                st.load_matrix("S", 4)
                check("应报 StoreError", False)
            except StoreError:
                check("应报 StoreError", True)
            except Exception as exc:  # noqa: BLE001
                check("应报 StoreError", False, type(exc).__name__)
        finally:
            st.close()



def t_media_prune_multi_root() -> None:
    """三审追加：多媒体根 prune 不能误删另一个根下的向量。"""
    print("G 多媒体根 prune")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = make_library(root, 2)
        cfg = make_cfg(root, lib)
        patch_embedders("both")
        reset_fake()
        build_mod.build(cfg, allow_egress=True, verbose=False)

        r1, r2 = root / "m1", root / "m2"
        r1.mkdir(); r2.mkdir()
        (r1 / "one.wav").write_bytes(b"RIFF" + b"\0" * 64)
        (r2 / "two.mp4").write_bytes(b"\0" * 64)

        reset_fake(); build_mod.build(cfg, allow_egress=True, include_media=r1, verbose=False)
        reset_fake(); build_mod.build(cfg, allow_egress=True, include_media=r2, verbose=False)
        st = Store(cfg.vectors_db)
        n_media = st.conn.execute(
            "SELECT COUNT(*) FROM items WHERE kind IN ('audio','video')").fetchone()[0]
        st.close()
        check("两个根都有向量", n_media == 2, str(n_media))

        reset_fake()
        stats = build_mod.build(cfg, allow_egress=True, include_media=r2,
                                prune=True, verbose=False)
        check("未误删另一个根", stats.deleted == 0, str(stats.deleted))
        st = Store(cfg.vectors_db)
        try:
            n2 = st.conn.execute(
                "SELECT COUNT(*) FROM items WHERE kind IN ('audio','video')").fetchone()[0]
            check("媒体向量仍在", n2 == 2, str(n2))
        finally:
            st.close()

        # 兄弟目录前缀陷阱：media-old 不是 media 的子路径
        sib = root / "media-old"
        sib.mkdir()
        (sib / "same.wav").write_bytes(b"RIFF" + b"\0" * 64)
        reset_fake()
        build_mod.build(cfg, allow_egress=True, include_media=sib, verbose=False)
        reset_fake()
        st2 = build_mod.build(cfg, allow_egress=True, include_media=root / "media-x",
                              prune=True, verbose=False)
        check("兄弟目录不被误删", st2.deleted == 0, str(st2.deleted))

        # 文件删掉后再 prune，才应该删
        (r2 / "two.mp4").unlink()
        reset_fake()
        stats = build_mod.build(cfg, allow_egress=True, include_media=r2,
                                prune=True, verbose=False)
        check("源消失后删除", stats.deleted == 1, str(stats.deleted))


def main() -> int:
    t_path_with_hash()
    t_purge_after_checks()
    t_prune_kind_scope()
    t_delete_space_scoped()
    t_partial_no_digest()
    t_cached_engine_refresh()
    t_failed_not_counted()
    t_candidate_filter_first()
    t_rrf_dedupe()
    t_matrix_validation()
    t_limit_zero_prune()
    t_hybrid_survives_bad_vectors()
    t_space_publish_atomic()
    t_kind_no_publish()
    t_prune_empty_scan()
    t_refresh_detects_row_insert()
    t_refresh_error_closes()
    t_non_blob_vector()
    t_media_prune_multi_root()
    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
