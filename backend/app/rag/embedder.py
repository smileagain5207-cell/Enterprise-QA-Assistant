"""Embedding 提供者：云端 OpenAI 兼容接口 / 本地 ONNX(fastembed)。"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod

import httpx

from ..config import settings

log = logging.getLogger(__name__)


class EmbeddingError(RuntimeError):
    pass


class BaseEmbedder(ABC):
    dim: int

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_one(self, text: str) -> list[float]:
        vectors = await self.embed([text])
        return vectors[0]


class OpenAIEmbedder(BaseEmbedder):
    """任意 OpenAI 兼容 /embeddings 接口（硅基流动、阿里、智谱、OpenAI …）。"""

    def __init__(self) -> None:
        self.dim = settings.embedding_dim
        self.base_url = settings.embedding_base_url.rstrip("/")
        self.api_key = settings.embedding_api_key
        self.model = settings.embedding_model
        self.batch_size = max(1, settings.embedding_batch_size)
        self._sem = asyncio.Semaphore(max(1, settings.embedding_concurrency))
        self._client: httpx.AsyncClient | None = None

        if not self.base_url or not self.api_key:
            raise EmbeddingError("未配置 EMBEDDING_BASE_URL / EMBEDDING_API_KEY")

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=httpx.Timeout(120.0),
            )
        return self._client

    async def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        client = self._get_client()
        payload: dict = {"model": self.model, "input": batch}
        # OpenAI text-embedding-3-* 支持缩短维度
        if self.model.startswith("text-embedding-3"):
            payload["dimensions"] = self.dim

        async with self._sem:
            for attempt in range(3):
                try:
                    resp = await client.post("/embeddings", json=payload)
                    if resp.status_code >= 400:
                        raise EmbeddingError(
                            f"Embedding 接口返回 {resp.status_code}: {resp.text[:300]}"
                        )
                    data = resp.json()["data"]
                    vectors = [item["embedding"] for item in sorted(data, key=lambda d: d["index"])]
                    for vec in vectors:
                        if len(vec) != self.dim:
                            raise EmbeddingError(
                                f"向量维度不符：模型返回 {len(vec)}，配置 EMBEDDING_DIM={self.dim}"
                            )
                    return vectors
                except (httpx.HTTPError, KeyError, ValueError) as exc:
                    if attempt == 2:
                        raise EmbeddingError(f"Embedding 调用失败：{exc}") from exc
                    await asyncio.sleep(1.5 * (attempt + 1))
        raise EmbeddingError("Embedding 调用失败")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        batches = [texts[i : i + self.batch_size] for i in range(0, len(texts), self.batch_size)]
        results = await asyncio.gather(*(self._embed_batch(b) for b in batches))
        return [vec for batch in results for vec in batch]


class LocalEmbedder(BaseEmbedder):
    """本地 ONNX 模型，无需 GPU，用于断网/降级场景。"""

    def __init__(self) -> None:
        self.dim = settings.embedding_dim
        self.model_name = settings.local_embedding_model
        self._model = None
        self._lock = asyncio.Lock()

    def _load(self):
        if self._model is None:
            try:
                from fastembed import TextEmbedding
            except ImportError as exc:  # pragma: no cover
                raise EmbeddingError(
                    "未安装本地向量依赖，请执行：uv sync --extra local（或 pip install fastembed）"
                ) from exc
            log.info("加载本地向量模型 %s（首次会下载权重）", self.model_name)
            self._model = TextEmbedding(model_name=self.model_name)
        return self._model

    def _embed_sync(self, texts: list[str]) -> list[list[float]]:
        model = self._load()
        vectors = [[float(x) for x in vec] for vec in model.embed(texts)]
        for vec in vectors:
            if len(vec) != self.dim:
                raise EmbeddingError(
                    f"本地模型 {self.model_name} 输出 {len(vec)} 维，配置 EMBEDDING_DIM={self.dim}。"
                    "请把 EMBEDDING_DIM 改成对应维度并重建索引。"
                )
        return vectors

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        async with self._lock:
            return await asyncio.to_thread(self._embed_sync, texts)


_embedder: BaseEmbedder | None = None


def get_embedder() -> BaseEmbedder:
    global _embedder
    if _embedder is None:
        if settings.embedding_provider == "local":
            _embedder = LocalEmbedder()
        else:
            _embedder = OpenAIEmbedder()
    return _embedder


async def warmup() -> None:
    """启动时预热，尽早暴露配置错误。"""
    try:
        vec = await get_embedder().embed_one("预热")
        log.info("Embedding 就绪：provider=%s dim=%d", settings.embedding_provider, len(vec))
    except Exception as exc:  # noqa: BLE001
        log.error("Embedding 预热失败（上传后会重试）：%s", exc)


async def aclose() -> None:
    """关闭进程内共享的 httpx 客户端（lifespan / worker shutdown 调用）。"""
    global _embedder
    client = getattr(_embedder, "_client", None)
    if client is not None:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            log.debug("关闭 embedding 客户端失败", exc_info=True)
        _embedder._client = None
