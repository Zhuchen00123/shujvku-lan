"""增量构建向量库。

状态机：

  新增    item_key 不在库中
  更新    在库中但 input_sha 或 space_id 变了
  跳过    在库中且 input_sha + space_id 都相同
  删除    只在 --prune 且本次枚举覆盖该类型时，删除"筛选范围内但源已消失"的项

安全约束（Codex 二审）：
  * 真馆藏外发需要显式 --allow-corpus-egress
  * --prune 与 --limit 互斥（按"是否提供"判断，0 也算提供）
  * --prune 只对本次真正枚举过的 kind 生效；未枚举的媒体不会被误删
  * 换空间时先通过全部检查再清旧向量，dry-run / 拒绝外发都不动库
  * 只有"全量且零失败"的构建才写 source_digest；局部构建不发布新指纹
  * 统计按"提交成功"计数，失败单独记
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .cf import CloudflareEmbedder, EmbedError, TransientError
from .config import Config
from .sources import Item, Sources
from .store import Store


@dataclass
class Stats:
    attempted: int = 0
    added: int = 0
    updated: int = 0
    skipped: int = 0
    deleted: int = 0
    failed: int = 0
    requests: int = 0
    complete: bool = False
    errors: list[str] = field(default_factory=list)


def _chunks(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _vec_bytes(vec: list[float]) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def build(cfg: Config, *,
          allow_egress: bool = False,
          only_books: set[str] | None = None,
          exclude_books: set[str] | None = None,
          include_media: Path | None = None,
          kinds: set[str] | None = None,
          prune: bool = False,
          dry_run: bool = False,
          limit: int | None = None,
          verbose: bool = True) -> Stats:
    only_books = only_books or None
    exclude_books = exclude_books or None
    kinds = kinds or None

    if prune and limit is not None:
        raise SystemExit("--prune 不能与 --limit 同用：截断的枚举不是完整范围，会误删")

    if not dry_run:
        cfg.ensure_dirs()
    if dry_run and not cfg.vectors_db.exists():
        store = Store(Path(":memory:"))     # 试跑不落盘
    else:
        store = Store(cfg.vectors_db)
    src = Sources.open(cfg)
    stats = Stats()
    space = cfg.space_id

    def say(msg: str) -> None:
        if verbose:
            print(msg, file=sys.stderr, flush=True)

    try:
        # ---- 枚举（先枚举，再决定要不要动库）----
        say(f"[scan] 源库 {cfg.library_db}")
        items = list(src.all_items(include_media, only_books, exclude_books))
        if kinds:
            items = [it for it in items if it.kind in kinds]
        # 扫描范围（即使产出 0 条也算扫过）：决定 prune 有没有资格删这一类
        scanned_kinds = {"text", "image"}
        if include_media is not None:
            scanned_kinds |= {"video", "audio"}
        if kinds:
            scanned_kinds &= kinds
        if limit is not None:
            items = items[:limit]
        say(f"[scan] 候选 {len(items)} 条，计算指纹…")
        for it in items:
            it.input_sha = it.fingerprint()

        existing = store.existing(space)
        todo: list[Item] = []
        for it in items:
            old = existing.get(it.item_key)
            if old is None or old != it.input_sha:
                todo.append(it)
            else:
                stats.skipped += 1
        will_add = sum(1 for it in todo if it.item_key not in existing)
        will_update = len(todo) - will_add
        stats.attempted = len(todo)
        say(f"[diff] 新增 {will_add} / 更新 {will_update} / 跳过 {stats.skipped}")

        # ---- 外发门槛（在动库之前）----
        if todo and not allow_egress:
            raise SystemExit(
                f"拒绝执行：{len(todo)} 条内容将被发送到 Cloudflare。\n"
                "AGENTS.md 规定馆藏『仅本地私有，不得外发』。\n"
                "确认可以外发后加 --allow-corpus-egress；\n"
                "只想验证链路，用 --limit 20 --allow-corpus-egress 或本地推理后端。")

        if dry_run:
            say("[dry-run] 不写库、不清旧空间、不调用 API")
            return stats

        prev_space = store.get_meta("space_id")

        # ---- 嵌入 ----
        embedder = CloudflareEmbedder(cfg)
        log_id = store.log_start(scope=f"books={sorted(only_books) if only_books else 'all'}"
                                      f" kinds={sorted(kinds) if kinds else 'all'}"
                                      f" limit={limit}")
        total = len(todo)
        done = 0
        committed_add, committed_upd = 0, 0

        def commit(batch_items: list[Item], vecs: list[list[float]]) -> None:
            nonlocal committed_add, committed_upd
            store.upsert([{
                "item_key": it.item_key, "kind": it.kind, "space_id": space,
                "input_sha": it.input_sha, "book_id": it.book_id,
                "pdf_page": it.pdf_page, "ref": it.ref,
                "vec": _vec_bytes(v), "dim": cfg.dim,
            } for it, v in zip(batch_items, vecs)])
            for it in batch_items:
                if it.item_key in existing:
                    committed_upd += 1
                else:
                    committed_add += 1

        text_items = [it for it in todo if it.kind == "text"]
        media_items = [it for it in todo if it.kind in ("image", "video", "audio")]

        for batch in _chunks(text_items, cfg.batch_text):
            try:
                vecs = embedder.embed_texts([it.input_text for it in batch])
            except (EmbedError, TransientError) as exc:
                stats.failed += len(batch)
                stats.errors.append(f"text batch @{done}: {exc}")
                say(f"[fail] 文本批失败（{len(batch)} 条）：{exc}")
                done += len(batch)
                continue
            commit(batch, vecs)
            done += len(batch)
            say(f"[text] {done}/{total} 已提交 {committed_add + committed_upd}")

        for kind in ("image", "video", "audio"):
            group = [it for it in media_items if it.kind == kind]
            for batch in _chunks(group, cfg.batch_media):
                try:
                    vecs = embedder.embed_media([it.path for it in batch], kind)
                    commit(batch, vecs)
                except (EmbedError, TransientError) as exc:
                    for it in batch:
                        try:
                            v = embedder.embed_media([it.path], kind)[0]
                        except (EmbedError, TransientError) as sub:
                            stats.failed += 1
                            stats.errors.append(f"{it.item_key}: {sub}")
                            say(f"[fail] {it.item_key}: {sub}")
                            continue
                        commit([it], [v])
                done += len(batch)
                say(f"[{kind}] {done}/{total} 已提交 {committed_add + committed_upd}")

        stats.added, stats.updated = committed_add, committed_upd

        # ---- 删除：只删本次真正枚举过的 kind，且必须在筛选范围内 ----
        if prune:
            current = {it.item_key for it in items}
            stale: list[str] = []
            for row in store.conn.execute(
                    "SELECT item_key, kind, book_id, ref FROM items WHERE space_id=?",
                    (space,)):
                key, kind, book_id = row["item_key"], row["kind"], row["book_id"]
                if key in current:
                    continue
                if kind not in scanned_kinds:
                    continue          # 本次没扫过这类，不许删
                if kind in ("video", "audio"):
                    if include_media is None:
                        continue
                    root_path = include_media.resolve()
                    ref = row["ref"] or ""
                    try:
                        # 用路径判断，不用字符串前缀：media-old 不是 media 的子路径
                        inside = Path(ref).resolve().is_relative_to(root_path)
                    except (ValueError, OSError):
                        inside = False
                    if not inside:
                        continue      # 不属于本次扫描的媒体根，不许删
                    if Path(ref).exists():
                        continue      # 文件还在，只是没进本次枚举，不许删
                if only_books and book_id not in only_books:
                    continue
                if exclude_books and book_id in exclude_books:
                    continue
                stale.append(key)
            if stale:
                stats.deleted = store.delete(stale, space)
                say(f"[prune] 删除 {stats.deleted} 条")

        # ---- 元数据 ----
        # 发布新指纹的条件：
        #   * 零失败
        #   * 没有用 --limit 截断枚举
        #   * 源库没变（指纹相同），或本次没有按书筛选（全量扫过所有书）
        # 图版/音视频带自己的 input_sha，滞后只会少召回，不会指向错内容，
        # 所以 --kind 过滤不阻止发布。
        # 只有"全量扫描 + 零失败"才算完整：任何筛选都可能留下未更新的向量
        stats.complete = (stats.failed == 0 and limit is None
                          and kinds is None and only_books is None
                          and exclude_books is None)
        if stats.complete:
            meta = {"space_id": space, "model": cfg.model, "dim": str(cfg.dim),
                    "source_digest": src.digest, "source_db": str(cfg.library_db),
                    "count": str(store.count(space))}
            n = store.publish(space, meta,
                              purge_others=bool(prev_space and prev_space != space))
            if n:
                say(f"[space] {prev_space} -> {space}，作废旧向量 {n} 条")
        else:
            # 局部构建不发布新指纹：检索侧会因 digest 不符而关闭向量分支，
            # 宁可退回 FTS，也不让"半套向量"冒充全量。
            say("[warn] 本次未发布 source_digest（源库已变且本次按书筛选，"
                "或有 --limit / 有失败）；检索将退回 FTS，"
                "直到跑一次不带 --only-book / --limit 且零失败的构建")
        store.log_finish(log_id, added=stats.added, updated=stats.updated,
                         deleted=stats.deleted, skipped=stats.skipped,
                         failed=stats.failed, requests=embedder.usage.requests,
                         complete=1 if stats.complete else 0)
        stats.requests = embedder.usage.requests
        say(f"[done] 库内 {store.count(space)} 条；API 请求 {stats.requests}；"
            f"提交 {stats.added + stats.updated}；失败 {stats.failed}")
        return stats
    finally:
        src.close()
        store.close()
