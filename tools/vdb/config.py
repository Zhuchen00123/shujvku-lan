"""配置与常量。

凭据只走环境变量，不落盘：
    CF_ACCOUNT_ID / CF_API_TOKEN
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MODEL = "@cf/google/embeddinggemma-2"
DEFAULT_DIM = 768

# 嵌入门槛：text 不足 20 字符的 442 页图表页跳过（实测：md 兜底只能救回 1-3 页）
MIN_TEXT_CHARS = 20

# 单条嵌入输入上限。实测 12,000 字符中文会触发 8192 token 上限返回 400(8007)，
# 6,000 字符留足余量（约 4,100 token）。
MAX_CHUNK_CHARS = 6000
CHUNK_OVERLAP = 400

# 实测区分度最好的前缀（见 docs/vector_db_plan.md §4.2）
QUERY_PREFIX = "task: search result | query: "
DOC_PREFIX = "title: {title} | text: "

# 向量空间版本：模型/维度/前缀/分块规则任一变化都必须重算全库
SPACE_VERSION = "v1"

RRF_K = 60
MAX_MEDIA_BYTES = 8 * 1024 * 1024

MEDIA_EXTS = {
    "image": {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"},
    "video": {".mp4", ".mov", ".mkv", ".webm", ".avi"},
    "audio": {".mp3", ".wav", ".m4a", ".flac", ".ogg"},
}

MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
    ".webm": "video/webm", ".avi": "video/x-msvideo",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".flac": "audio/flac", ".ogg": "audio/ogg",
}


class ConfigError(RuntimeError):
    pass


@dataclass
class Config:
    account_id: str
    api_token: str
    model: str = DEFAULT_MODEL
    dim: int = DEFAULT_DIM

    root: Path = Path("/srv/shujvku")
    library_db: Path = None  # type: ignore[assignment]
    vectors_db: Path = None  # type: ignore[assignment]

    min_text_chars: int = MIN_TEXT_CHARS
    max_chunk_chars: int = MAX_CHUNK_CHARS
    chunk_overlap: int = CHUNK_OVERLAP
    batch_text: int = 32          # 实测 64 条中文约 3.2s，32 条重试代价更低
    batch_media: int = 4          # 嵌套 messages 批量，实测 [[m],[m]] -> 2 条
    timeout: int = 90
    max_retries: int = 5

    @classmethod
    def load(cls, **overrides) -> "Config":
        acc = os.environ.get("CF_ACCOUNT_ID", "").strip()
        tok = os.environ.get("CF_API_TOKEN", "").strip()
        # 只读命令（stats/verify/fts 检索）不需要凭据；真正调用时再校验
        cfg = cls(
            account_id=acc,
            api_token=tok,
            model=os.environ.get("CF_MODEL", DEFAULT_MODEL),
            dim=int(os.environ.get("VDB_DIM", DEFAULT_DIM)),
        )
        root = Path(os.environ.get("VDB_ROOT", cfg.root))
        cfg.root = root
        cfg.library_db = Path(os.environ.get(
            "VDB_LIBRARY_DB",
            str(root / "current/data/derived/reference_library/library.sqlite3")))
        cfg.vectors_db = Path(os.environ.get(
            "VDB_VECTORS_DB", str(root / "data/derived/embeddings/vectors.sqlite3")))
        for k, v in overrides.items():
            if v is not None:
                setattr(cfg, k, v)
        return cfg

    def require_credentials(self) -> None:
        if not self.account_id or not self.api_token:
            raise ConfigError(
                "缺少 CF_ACCOUNT_ID / CF_API_TOKEN 环境变量（仅嵌入与向量检索需要）")

    def ensure_dirs(self) -> None:
        self.vectors_db.parent.mkdir(parents=True, exist_ok=True)

    @property
    def endpoint(self) -> str:
        return (f"https://api.cloudflare.com/client/v4/accounts/"
                f"{self.account_id}/ai/run/{self.model}")

    @property
    def space_id(self) -> str:
        """向量空间身份：任一要素变化，旧向量必须全部作废。"""
        ident = {
            "model": self.model,
            "dim": self.dim,
            "query_prefix": QUERY_PREFIX,
            "doc_prefix": DOC_PREFIX,
            "max_chunk_chars": self.max_chunk_chars,
            "chunk_overlap": self.chunk_overlap,
            "space_version": SPACE_VERSION,
        }
        blob = json.dumps(ident, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def doc_text(self, title: str, text: str) -> str:
        return DOC_PREFIX.format(title=title) + text
