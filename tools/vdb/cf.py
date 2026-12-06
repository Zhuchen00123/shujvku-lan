"""Cloudflare Workers AI 嵌入客户端。

实测契约（2026-12-02，全部实跑确认）：

  文本  POST /ai/run/@cf/google/embeddinggemma-2
        {"input": ["a","b"]}  ->  {"result":{"data":[{"index":0,"embedding":[...]}]}}
        * /ai/v1/embeddings 对该模型返回 400，只有 /ai/run/ 可用

  图片  {"messages": [[{"role":"user","content":[{"type":"image_url",
                     "image_url":{"url":"data:image/png;base64,..."}}]}], [...]]}
        嵌套一层 = 每个内层列表是一条独立会话 -> 每条一个向量
        平铺（不嵌套）= 整段对话一个向量（错误用法）

  音频  {"type":"input_audio","input_audio":{"data":<b64>,"format":"wav"}}
  视频  {"type":"video_url","video_url":{"url":"data:video/mp4;base64,..."}}

  换错模态的 key 会 400：音频用 image_url -> "expected image/* MIME type"
  超过 8192 token -> 400 code 8007
"""

from __future__ import annotations

import base64
import json
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from .config import Config, MIME, MAX_MEDIA_BYTES

AUDIO_FORMAT = {
    ".mp3": "mp3", ".wav": "wav", ".m4a": "m4a", ".flac": "flac", ".ogg": "ogg",
}


class EmbedError(RuntimeError):
    """永久性失败：输入非法、超长、模型不存在。不要重试。"""


class TransientError(RuntimeError):
    """暂时性失败：429 / 5xx / 网络抖动。可重试。"""


@dataclass
class Usage:
    requests: int = 0
    inputs: int = 0
    chars: int = 0
    retries: int = 0

    def add(self, other: "Usage") -> None:
        self.requests += other.requests
        self.inputs += other.inputs
        self.chars += other.chars
        self.retries += other.retries

    def as_dict(self) -> dict:
        return {"requests": self.requests, "inputs": self.inputs,
                "chars": self.chars, "retries": self.retries}


class CloudflareEmbedder:
    def __init__(self, cfg: Config):
        cfg.require_credentials()
        self.cfg = cfg
        self.usage = Usage()

    # ---------- 传输 ----------

    def _post(self, payload: dict) -> dict:
        body = json.dumps(payload).encode("utf-8")
        last: Exception | None = None
        for attempt in range(self.cfg.max_retries):
            req = urllib.request.Request(
                self.cfg.endpoint, data=body,
                headers={"Authorization": f"Bearer {self.cfg.api_token}",
                         "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.cfg.timeout) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", "replace")
                if exc.code in (429, 500, 502, 503, 504):
                    last = TransientError(f"HTTP {exc.code}: {raw[:200]}")
                elif exc.code == 400 and '"code":8007' in raw.replace(" ", ""):
                    # 超上下文：永久失败，交给上层分块
                    raise EmbedError(f"超出上下文上限：{raw[:200]}") from exc
                else:
                    raise EmbedError(f"HTTP {exc.code}: {raw[:400]}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = TransientError(f"{type(exc).__name__}: {exc}")
            time.sleep(min(30.0, 2 ** attempt + random.random()))
            self.usage.retries += 1
        raise TransientError(f"重试 {self.cfg.max_retries} 次仍失败：{last}")

    @staticmethod
    def _vectors(body: dict, expect: int) -> list[list[float]]:
        result = body.get("result")
        if not isinstance(result, dict):
            raise EmbedError(f"响应缺少 result：{str(body.get('errors') or body)[:300]}")
        data = result.get("data")
        if not isinstance(data, list) or len(data) != expect:
            got = len(data) if isinstance(data, list) else "非列表"
            raise EmbedError(f"返回条数 {got}，期望 {expect}")
        out: list[list[float] | None] = [None] * expect
        for item in data:
            if not isinstance(item, dict) or "embedding" not in item:
                raise EmbedError(f"data 项非法：{str(item)[:200]}")
            idx = item.get("index", 0)
            if not isinstance(idx, int) or not 0 <= idx < expect or out[idx] is not None:
                raise EmbedError(f"index 非法或重复：{idx}")
            out[idx] = item["embedding"]
        if any(v is None for v in out):
            raise EmbedError("index 不连续")
        return out  # type: ignore[return-value]

    def _check_dim(self, vecs: list[list[float]]) -> None:
        for v in vecs:
            if len(v) != self.cfg.dim:
                raise EmbedError(f"维度不符：期望 {self.cfg.dim}，得到 {len(v)}")

    # ---------- 文本 ----------

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        if len(texts) > 64:
            raise EmbedError("单请求最多 64 条文本")
        for t in texts:
            if len(t) > self.cfg.max_chunk_chars:
                raise EmbedError(
                    f"单条 {len(t)} 字符超过 max_chunk_chars="
                    f"{self.cfg.max_chunk_chars}，应先分块")
        payload: dict = {"input": list(texts)}
        if self.cfg.dim != 768:
            payload["dimensions"] = self.cfg.dim
        vecs = self._vectors(self._post(payload), len(texts))
        self._check_dim(vecs)
        self.usage.requests += 1
        self.usage.inputs += len(texts)
        self.usage.chars += sum(len(t) for t in texts)
        return vecs

    # ---------- 媒体 ----------

    @staticmethod
    def _media_message(path: Path, kind: str) -> dict:
        size = path.stat().st_size
        if size > MAX_MEDIA_BYTES:
            raise EmbedError(f"文件过大 {size} > {MAX_MEDIA_BYTES}: {path.name}")
        mime = MIME.get(path.suffix.lower())
        if mime is None:
            raise EmbedError(f"不认识的扩展名：{path.suffix}")
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        if kind == "image":
            part = {"type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"}}
        elif kind == "video":
            part = {"type": "video_url",
                    "video_url": {"url": f"data:{mime};base64,{b64}"}}
        elif kind == "audio":
            fmt = AUDIO_FORMAT.get(path.suffix.lower())
            if fmt is None:
                raise EmbedError(f"音频格式不支持：{path.suffix}")
            part = {"type": "input_audio",
                    "input_audio": {"data": b64, "format": fmt}}
        else:
            raise EmbedError(f"未知媒体类型：{kind}")
        return {"role": "user", "content": [part]}

    def embed_media(self, paths: Sequence[Path], kind: str) -> list[list[float]]:
        """嵌套 messages：每个内层列表 = 一条独立会话 = 一个向量。"""
        if not paths:
            return []
        if kind not in ("image", "video", "audio"):
            raise EmbedError(f"未知媒体类型：{kind}")
        sessions = [[self._media_message(p, kind)] for p in paths]
        vecs = self._vectors(self._post({"messages": sessions}), len(paths))
        self._check_dim(vecs)
        self.usage.requests += 1
        self.usage.inputs += len(paths)
        return vecs


def sha256_text(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


ProgressFn = Callable[[str, int, int], None]
