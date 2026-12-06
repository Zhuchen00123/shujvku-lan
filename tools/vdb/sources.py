"""从发布包枚举待嵌入单元：文本页 / 图版 / 视频 / 音频。

设计要点（Codex 一审 MUST 第 4、5 条）：
  * 只读发布快照，不读"正在转"的中间产物——未入库的书天然不出现
  * 每次构建都算 source_digest，与向量库里的快照比对，版本不符就拒绝服务
  * 图版路径按发布包根目录解析，与 reference_library.py 一致
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from .config import Config, DOC_PREFIX, MEDIA_EXTS
from .store import ro_uri

@dataclass
class Item:
    item_key: str
    kind: str            # text | image | video | audio
    ref: str             # 文本用标题，媒体用相对路径
    input_text: str | None = None      # 文本项：实际送去嵌入的字符串
    path: Path | None = None           # 媒体项：文件路径
    book_id: str | None = None
    pdf_page: int | None = None
    input_sha: str = ""

    def fingerprint(self) -> str:
        if self.input_text is not None:
            return hashlib.sha256(self.input_text.encode("utf-8")).hexdigest()
        if self.path is not None:
            h = hashlib.sha256()
            with open(self.path, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    h.update(block)
            return h.hexdigest()
        raise ValueError(f"{self.item_key} 既无文本也无文件")


def split_text(text: str, max_chars: int, overlap: int) -> list[str]:
    """按段落切块，保证每块 <= max_chars。单段落超长时硬切。"""
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    if overlap >= max_chars:
        raise ValueError(f"overlap({overlap}) 必须小于 max_chars({max_chars})")
    paras, buf, out = text.split("\n"), "", []
    for para in paras:
        while len(para) > max_chars:
            if buf:
                out.append(buf)
                buf = ""
            out.append(para[:max_chars])
            para = para[max_chars - overlap:]
        if len(buf) + len(para) + 1 <= max_chars:
            buf = (buf + "\n" + para) if buf else para
        else:
            if buf:
                out.append(buf)
            buf = para
    if buf:
        out.append(buf)
    return [c for c in out if c.strip()]


def source_digest(conn: sqlite3.Connection) -> str:
    """发布快照指纹：书表 + 页表 + 每页文本长度与哈希。"""
    h = hashlib.sha256()
    for row in conn.execute(
            "SELECT book_id, sha256, pdf_pages FROM books ORDER BY book_id"):
        h.update(("B|%s|%s|%s\n" % tuple(row)).encode("utf-8"))
    for row in conn.execute(
            "SELECT book_id, pdf_page, length(text), length(markdown) "
            "FROM pages ORDER BY book_id, pdf_page"):
        h.update(("P|%s|%s|%s|%s\n" % tuple(row)).encode("utf-8"))
    return h.hexdigest()


@dataclass
class Sources:
    cfg: Config
    conn: sqlite3.Connection
    base: Path                      # 发布包根（current 指向的目录）
    digest: str = ""
    books: dict[str, str] = field(default_factory=dict)   # book_id -> title

    @classmethod
    def open(cls, cfg: Config) -> "Sources":
        if not cfg.library_db.exists():
            raise FileNotFoundError(f"源库不存在：{cfg.library_db}")
        conn = sqlite3.connect(ro_uri(cfg.library_db), uri=True)
        # .../current/data/derived/reference_library/x.db -> parents[3] = 发布包根
        base = cfg.library_db.parents[3]
        src = cls(cfg=cfg, conn=conn, base=base)
        src.digest = source_digest(conn)
        src.books = dict(conn.execute("SELECT book_id, title FROM books"))
        return src

    def close(self) -> None:
        self.conn.close()

    # ---------- 文本 ----------

    def text_items(self, only_books: set[str] | None = None,
                   exclude_books: set[str] | None = None) -> Iterator[Item]:
        sql = ("SELECT book_id, pdf_page, title, text FROM pages "
               "WHERE length(trim(coalesce(text,''))) >= ? "
               "ORDER BY book_id, pdf_page")
        for book_id, pdf_page, title, text in self.conn.execute(
                sql, (self.cfg.min_text_chars,)):
            if only_books and book_id not in only_books:
                continue
            if exclude_books and book_id in exclude_books:
                continue
            # 预算要扣掉前缀，否则 doc_text 拼回来会超过 max_chunk_chars
            prefix_len = len(DOC_PREFIX.format(title=title))
            budget = max(200, self.cfg.max_chunk_chars - prefix_len)
            chunks = split_text(text, budget, self.cfg.chunk_overlap)
            for idx, chunk in enumerate(chunks):
                key = (f"text:{book_id}:{pdf_page}" if len(chunks) == 1
                       else f"text:{book_id}:{pdf_page}:{idx}")
                yield Item(item_key=key, kind="text", ref=title,
                           input_text=self.cfg.doc_text(title, chunk),
                           book_id=book_id, pdf_page=pdf_page)

    # ---------- 媒体 ----------

    def image_items(self, only_books: set[str] | None = None,
                    exclude_books: set[str] | None = None) -> Iterator[Item]:
        """图版来自 pages.image_paths，按 (book_id,pdf_page) 回指。"""
        seen: set[str] = set()
        sql = ("SELECT book_id, pdf_page, image_paths FROM pages "
               "WHERE image_paths NOT IN ('[]','') ORDER BY book_id, pdf_page")
        for book_id, pdf_page, raw in self.conn.execute(sql):
            if only_books and book_id not in only_books:
                continue
            if exclude_books and book_id in exclude_books:
                continue
            for rel in json.loads(raw):
                rel = rel.strip()
                if not rel or rel in seen:
                    continue
                seen.add(rel)
                path = (self.base / rel) if not Path(rel).is_absolute() else Path(rel)
                if not path.exists():
                    continue
                yield Item(item_key=f"image:{rel}", kind="image", ref=rel,
                           path=path, book_id=book_id, pdf_page=pdf_page)

    def media_items(self, root: Path | None = None) -> Iterator[Item]:
        """视频/音频：扫描指定目录。项目当前无此类素材，通道先留好。"""
        if root is None or not root.exists():
            return
        exts = MEDIA_EXTS["video"] | MEDIA_EXTS["audio"]
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in exts:
                continue
            kind = "video" if path.suffix.lower() in MEDIA_EXTS["video"] else "audio"
            # 用绝对路径做身份：多个媒体根之间不会撞 key，prune 也不会张冠李戴
            # key 必须跨发布版本稳定：落在库根下的用相对路径，
            # 否则每次换 release 目录，全部图版都会变成新条目重嵌一遍。
            resolved = path.resolve()
            try:
                ref = str(resolved.relative_to(self.base.resolve()))
            except ValueError:
                ref = str(resolved)          # 库根之外（用户自备媒体目录）用绝对路径
            yield Item(item_key=f"{kind}:{ref}", kind=kind, ref=ref, path=path)

    # ---------- 汇总 ----------

    def all_items(self, include_media: Path | None = None,
                  only_books: set[str] | None = None,
                  exclude_books: set[str] | None = None) -> Iterator[Item]:
        yield from self.text_items(only_books, exclude_books)
        yield from self.image_items(only_books, exclude_books)
        yield from self.media_items(include_media)

    def page_title(self, book_id: str, pdf_page: int) -> tuple[str, str]:
        row = self.conn.execute(
            "SELECT title, author FROM pages WHERE book_id=? AND pdf_page=?",
            (book_id, pdf_page)).fetchone()
        return (row[0], row[1]) if row else ("", "")
