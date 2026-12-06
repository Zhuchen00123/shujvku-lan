"""HybridSearchService：FTS 精确计数、向量降级、并发与能力探测。

    /srv/dsh/home/venv/bin/python tests/test_lan_service.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import test_regressions as T

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILS.append(name)


def make_service(root: Path):
    lib = T.make_library(root, 12)
    cfg = T.make_cfg(root, lib)
    T.patch_embedders("both")
    T.reset_fake()
    T.build_mod.build(cfg, allow_egress=True, verbose=False)
    return lib, cfg


def t_fts_exact() -> None:
    print("FTS 精确计数与分页")
    from vdb.service import HybridSearchService
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib, cfg = make_service(root)
        svc = HybridSearchService(Path("/srv/shujvku/current/scripts"),
                                  cfg.vectors_db, lib, dim=cfg.dim)
        try:
            res = svc.search("测试正文", mode="fts", limit=5, offset=2)
            check("FTS 总数精确", res["total_count"] == 12, str(res["total_count"]))
            check("FTS 分页条数", res["count"] == 5, str(res["count"]))
            check("FTS 非近似", not res["total_is_approximate"])
            check("FTS 未用向量", not res["vector_used"])
        finally:
            svc.close()


def t_hybrid_success() -> None:
    print("hybrid 成功与能力探测")
    from vdb.service import HybridSearchService
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib, cfg = make_service(root)
        svc = HybridSearchService(Path("/srv/shujvku/current/scripts"),
                                  cfg.vectors_db, lib, dim=cfg.dim)
        try:
            res = svc.search("测试正文", mode="hybrid", limit=5)
            check("hybrid 有结果", res["count"] == 5, str(res["count"]))
            check("hybrid 实际用了向量", res["vector_used"], str(res))
            check("hybrid 未降级", not res["degraded"], res["degraded_reason"])
            check("候选数近似", res["total_is_approximate"])
            cap = svc.capabilities()
            check("能力探测书数", cap["books"] == 1, str(cap))
            check("能力探测向量数", cap["vectors"] == 12, str(cap))
            check("索引就绪", cap["index_ready"], str(cap))
        finally:
            svc.close()


def t_hybrid_degrades() -> None:
    print("hybrid 失败转精确 FTS")
    from vdb.service import HybridSearchService
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib, cfg = make_service(root)
        svc = HybridSearchService(Path("/srv/shujvku/current/scripts"),
                                  cfg.vectors_db, lib, dim=cfg.dim)
        try:
            T.reset_fake(fail_on={1})
            res = svc.search("测试正文", mode="hybrid", limit=5, offset=1)
            check("保留请求模式", res["requested_mode"] == "hybrid")
            check("有效模式为 FTS", res["mode"] == "fts", str(res["mode"]))
            check("标记降级", res["degraded"])
            check("本次未用向量", not res["vector_used"])
            check("降级后总数精确", res["total_count"] == 12, str(res["total_count"]))
            check("降级后非近似", not res["total_is_approximate"])
        finally:
            svc.close()


def t_vec_unavailable() -> None:
    print("vec 失败返回专用异常")
    from vdb.service import HybridSearchService, VectorUnavailable
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib, cfg = make_service(root)
        svc = HybridSearchService(Path("/srv/shujvku/current/scripts"),
                                  cfg.vectors_db, lib, dim=cfg.dim)
        try:
            T.reset_fake(fail_on={1})
            try:
                svc.search("测试正文", mode="vec", limit=5)
                check("应抛 VectorUnavailable", False)
            except VectorUnavailable:
                check("应抛 VectorUnavailable", True)
        finally:
            svc.close()


def t_concurrent() -> None:
    print("并发检索")
    from vdb.service import HybridSearchService
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib, cfg = make_service(root)
        svc = HybridSearchService(Path("/srv/shujvku/current/scripts"),
                                  cfg.vectors_db, lib, dim=cfg.dim)
        errors: list[str] = []
        try:
            def worker() -> None:
                try:
                    r = svc.search("测试正文", mode="hybrid", limit=3)
                    if r["count"] != 3:
                        errors.append(f"count={r['count']}")
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{type(exc).__name__}: {exc}")

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for th in threads: th.start()
            for th in threads: th.join()
            check("8 并发无异常", not errors, str(errors[:3]))
        finally:
            svc.close()


def t_invalid_vectors_keep_fts() -> None:
    print("向量库损坏时保留 FTS")
    from vdb.service import HybridSearchService, VectorUnavailable
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = T.make_library(root, 4)
        cfg = T.make_cfg(root, lib)
        cfg.vectors_db.parent.mkdir(parents=True, exist_ok=True)
        cfg.vectors_db.write_bytes(b"not a sqlite database")
        svc = HybridSearchService(Path("/srv/shujvku/current/scripts"),
                                  cfg.vectors_db, lib, dim=cfg.dim)
        try:
            res = svc.search("测试正文", mode="fts", limit=2)
            check("损坏向量库仍可 FTS", res["count"] == 2, str(res))
            check("能力探测标记未就绪", not svc.capabilities()["index_ready"])
            try:
                svc.search("测试正文", mode="vec", limit=2)
                check("vec 应不可用", False)
            except VectorUnavailable:
                check("vec 应不可用", True)
        finally:
            svc.close()


def t_capabilities_survives_probe_error() -> None:
    print("能力探测异常仍返回书页计数")
    from vdb.service import HybridSearchService
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = T.make_library(root, 4)
        cfg = T.make_cfg(root, lib)
        T.patch_embedders("both")
        T.reset_fake()
        T.build_mod.build(cfg, allow_egress=True, verbose=False)
        svc = HybridSearchService(Path("/srv/shujvku/current/scripts"),
                                  cfg.vectors_db, lib, dim=cfg.dim)
        try:
            svc.engine.store.count = lambda space: (_ for _ in ()).throw(sqlite3.DatabaseError("boom"))
            cap = svc.capabilities()
            check("探测失败不抛异常", cap["books"] == 1 and cap["pages"] == 4, str(cap))
            check("探测失败标记未就绪", not cap["index_ready"] and cap["vectors"] == 0, str(cap))
        finally:
            svc.close()


def t_vector_file_replacement_reconnects() -> None:
    print("替换向量库文件后重连")
    from vdb.service import HybridSearchService
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = T.make_library(root, 4)
        cfg = T.make_cfg(root, lib)
        T.patch_embedders("both")
        T.reset_fake()
        T.build_mod.build(cfg, allow_egress=True, verbose=False)
        svc = HybridSearchService(Path("/srv/shujvku/current/scripts"),
                                  cfg.vectors_db, lib, dim=cfg.dim)
        try:
            old_store = svc.engine.store
            replacement = cfg.vectors_db.with_suffix(".replacement")
            shutil.copy2(cfg.vectors_db, replacement)
            os.replace(replacement, cfg.vectors_db)
            svc.capabilities()
            check("文件替换后重开 Store", svc.engine.store is not old_store)
        finally:
            svc.close()


def t_vectors_appear_later() -> None:
    print("运行中补建向量库可恢复")
    from vdb.service import HybridSearchService
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib = T.make_library(root, 4)
        cfg = T.make_cfg(root, lib)
        T.patch_embedders("both")
        svc = HybridSearchService(Path("/srv/shujvku/current/scripts"),
                                  cfg.vectors_db, lib, dim=cfg.dim)
        try:
            check("初始索引未就绪", not svc.capabilities()["index_ready"])
            T.reset_fake()
            T.build_mod.build(cfg, allow_egress=True, verbose=False)
            check("补建后能力探测恢复", svc.capabilities()["index_ready"], str(svc.capabilities()))
            res = svc.search("测试正文", mode="hybrid", limit=2)
            check("补建后 hybrid 可用", res["vector_used"], str(res))
        finally:
            svc.close()


def main() -> int:
    os.environ.setdefault("CF_ACCOUNT_ID", "test")
    os.environ.setdefault("CF_API_TOKEN", "test")
    t_fts_exact()
    t_hybrid_success()
    t_hybrid_degrades()
    t_vec_unavailable()
    t_concurrent()
    t_invalid_vectors_keep_fts()
    t_capabilities_survives_probe_error()
    t_vector_file_replacement_reconnects()
    t_vectors_appear_later()
    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：{FAILS}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
