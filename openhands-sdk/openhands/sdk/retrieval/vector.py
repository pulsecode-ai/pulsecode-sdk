"""向量索引与嵌入器骨架（检索向量通道）。

本模块定义检索索引的向量通道抽象：

- ``Embedder``：把文本批量转换为向量的协议；``NullEmbedder`` 是空实现，
  用于未配置嵌入模型时的降级；``LLMEmbedder`` 是 OpenAI 兼容 ``/embeddings``
  接口的真实客户端（默认 bge-m3）。
- ``VectorIndex``：按 ``id`` 增删查的向量后端协议。
  - ``InMemoryVectorIndex``：纯 Python 的余弦相似度实现，供测试与无依赖降级。
  - ``ChromaVectorIndex``：基于 ``chromadb.PersistentClient`` 的持久化实现，
    采用延迟导入，仅在真正使用时才要求安装 ``chromadb``。

除 ``LLMEmbedder`` 依赖 ``httpx`` 外，本模块只依赖标准库。所有 IO 异常向上
抛出，由调用方决定是否降级；唯一例外是 ``build_vector_index(backend="auto")``
在 Chroma 不可用时回退到内存实现。
"""

import importlib
import logging
import math
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx


DEFAULT_COLLECTION = "code_chunks_v1"
DEFAULT_DIMENSION = 1024
DEFAULT_UPSERT_BATCH_SIZE = 200

DEFAULT_EMBEDDING_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"
DEFAULT_EMBEDDING_DIM = 1024
DEFAULT_EMBED_BATCH = 32
DEFAULT_EMBED_TIMEOUT = 10.0
DEFAULT_EMBED_RETRIES = 5

EMBEDDING_API_KEY_ENV = "SILICONFLOW_API_KEY"

logger = logging.getLogger(__name__)


class Embedder(Protocol):
    """文本嵌入器协议。"""

    model_id: str
    dimension: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """把一批文本转换为向量，顺序与 ``texts`` 一致。"""
        ...


class NullEmbedder:
    """空嵌入器：未配置嵌入模型时的降级实现，不产生任何向量。"""

    model_id: str = "null"
    dimension: int = 0

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        # 降级时不产生向量；保留入参以匹配 Embedder 协议。
        _ = texts
        return []


@dataclass(frozen=True, slots=True)
class VectorHit:
    """一次向量查询命中的结果。"""

    id: str
    score: float
    metadata: dict[str, object]


class VectorIndex(Protocol):
    """按 ``id`` 增删查的向量索引协议。

    约定：

    - ``upsert`` 覆盖同 ``id`` 的旧记录；
    - ``delete`` 忽略不存在的 ``id``；
    - ``query`` 按相似度降序返回最多 ``top_k`` 条；
    - ``close`` 幂等。
    """

    def upsert(
        self,
        ids: Sequence[str],
        texts: Sequence[str],
        metadatas: Sequence[Mapping[str, object]],
        embeddings: Sequence[Sequence[float]],
    ) -> None:
        """写入或覆盖一批记录。"""
        ...

    def delete(self, ids: Sequence[str]) -> None:
        """删除一批记录，忽略不存在的 ``id``。"""
        ...

    def query(self, embedding: Sequence[float], *, top_k: int = 20) -> list[VectorHit]:
        """返回与 ``embedding`` 最相似的至多 ``top_k`` 条记录。"""
        ...

    def count(self) -> int:
        """返回索引中的记录数。"""
        ...

    def close(self) -> None:
        """释放底层资源（幂等）。"""
        ...


def _validate_upsert_batch(
    ids: Sequence[str],
    texts: Sequence[str],
    metadatas: Sequence[Mapping[str, object]],
    embeddings: Sequence[Sequence[float]],
    expected_dimension: int | None,
) -> int | None:
    """校验一批写入数据，返回推断出的向量维度。

    维度在首批非空写入时确定；此后所有向量都必须与之相同。校验在任何写入
    发生前完成，避免出现部分写入。
    """
    if not (len(ids) == len(texts) == len(metadatas) == len(embeddings)):
        raise ValueError(
            "upsert batch length mismatch: "
            f"ids={len(ids)}, texts={len(texts)}, "
            f"metadatas={len(metadatas)}, embeddings={len(embeddings)}"
        )

    resolved = expected_dimension
    for chunk_id, embedding in zip(ids, embeddings, strict=True):
        dimension = len(embedding)
        if resolved is None:
            resolved = dimension
        elif dimension != resolved:
            raise ValueError(
                f"embedding dimension mismatch for id={chunk_id!r}: "
                f"expected {resolved}, got {dimension}"
            )
    return resolved


def _cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    """纯 Python 余弦相似度；任一零向量返回 ``0.0``。"""
    dot = 0.0
    left_square = 0.0
    right_square = 0.0
    for left_value, right_value in zip(left, right, strict=True):
        dot += left_value * right_value
        left_square += left_value * left_value
        right_square += right_value * right_value
    if left_square == 0.0 or right_square == 0.0:
        return 0.0
    return dot / (math.sqrt(left_square) * math.sqrt(right_square))


@dataclass(frozen=True, slots=True)
class _MemoryEntry:
    embedding: tuple[float, ...]
    metadata: dict[str, object]


class InMemoryVectorIndex:
    """纯 Python 内存向量索引，使用余弦相似度排序。"""

    def __init__(self) -> None:
        self._entries: dict[str, _MemoryEntry] = {}
        self._dimension: int | None = None

    def upsert(
        self,
        ids: Sequence[str],
        texts: Sequence[str],
        metadatas: Sequence[Mapping[str, object]],
        embeddings: Sequence[Sequence[float]],
    ) -> None:
        resolved = _validate_upsert_batch(
            ids, texts, metadatas, embeddings, self._dimension
        )
        for chunk_id, metadata, embedding in zip(
            ids, metadatas, embeddings, strict=True
        ):
            self._entries[chunk_id] = _MemoryEntry(
                embedding=tuple(float(value) for value in embedding),
                metadata=dict(metadata),
            )
        self._dimension = resolved

    def delete(self, ids: Sequence[str]) -> None:
        for chunk_id in ids:
            self._entries.pop(chunk_id, None)

    def query(self, embedding: Sequence[float], *, top_k: int = 20) -> list[VectorHit]:
        if top_k <= 0 or not self._entries:
            return []

        expected_dimension = self._dimension
        if expected_dimension is not None and len(embedding) != expected_dimension:
            raise ValueError(
                "query embedding dimension mismatch: "
                f"expected {expected_dimension}, got {len(embedding)}"
            )

        query_vector = [float(value) for value in embedding]
        hits = [
            VectorHit(
                id=chunk_id,
                score=_cosine_similarity(query_vector, entry.embedding),
                metadata=dict(entry.metadata),
            )
            for chunk_id, entry in self._entries.items()
        ]
        # 相似度降序；同分时按 id 升序，保证结果稳定。
        hits.sort(key=lambda hit: (-hit.score, hit.id))
        return hits[:top_k]

    def count(self) -> int:
        return len(self._entries)

    def close(self) -> None:
        self._entries.clear()
        self._dimension = None


class ChromaUnavailable(RuntimeError):
    """Chroma 后端不可用（未安装或无法初始化）。"""


def _normalize_metadata(
    metadata: Mapping[str, object],
) -> dict[str, bool | int | float | str]:
    """把任意元数据值收敛到 Chroma 支持的基础类型，并丢弃 ``None``。"""
    normalized: dict[str, bool | int | float | str] = {}
    for key, value in metadata.items():
        if value is None:
            continue
        if isinstance(value, bool | int | float | str):
            normalized[key] = value
        else:
            normalized[key] = str(value)
    return normalized


class ChromaVectorIndex:
    """基于 ``chromadb.PersistentClient`` 的持久化向量索引。

    ``chromadb`` 采用延迟导入：直到 ``open`` 被调用时才依赖它。任何导入失败都
    转换为 ``ChromaUnavailable``，由调用方决定是否降级。本适配器只允许使用
    ``PersistentClient``（禁止 ``HttpClient`` / ``CloudClient``）。
    """

    def __init__(
        self,
        client: Any,
        collection: Any,
        *,
        path: Path,
        collection_name: str,
        dimension: int,
    ) -> None:
        self._client = client
        self._collection = collection
        self._path = path
        self._collection_name = collection_name
        self._dimension = dimension
        self._closed = False

    @classmethod
    def open(
        cls,
        path: Path | None,
        *,
        collection: str = DEFAULT_COLLECTION,
        dimension: int = DEFAULT_DIMENSION,
    ) -> "ChromaVectorIndex":
        """打开（或创建）位于 ``path`` 的持久化索引。"""
        if path is None or not str(path).strip():
            raise ValueError("ChromaVectorIndex.open requires a non-empty path")

        try:
            chromadb: Any = importlib.import_module("chromadb")
        except ImportError as exc:
            raise ChromaUnavailable(
                "chromadb is not installed; install it to use the chroma backend"
            ) from exc

        client = chromadb.PersistentClient(path=str(path))
        collection_obj = client.get_or_create_collection(
            name=collection,
            embedding_function=None,
            metadata={"hnsw:space": "cosine"},
        )
        return cls(
            client,
            collection_obj,
            path=path,
            collection_name=collection,
            dimension=dimension,
        )

    def _ensure_open(self) -> None:
        if self._closed:
            raise ChromaUnavailable("ChromaVectorIndex is already closed")

    def upsert(
        self,
        ids: Sequence[str],
        texts: Sequence[str],
        metadatas: Sequence[Mapping[str, object]],
        embeddings: Sequence[Sequence[float]],
    ) -> None:
        self._ensure_open()
        resolved = _validate_upsert_batch(
            ids, texts, metadatas, embeddings, self._dimension
        )
        if resolved is not None:
            self._dimension = resolved

        for start in range(0, len(ids), DEFAULT_UPSERT_BATCH_SIZE):
            end = start + DEFAULT_UPSERT_BATCH_SIZE
            self._collection.upsert(
                ids=list(ids[start:end]),
                documents=list(texts[start:end]),
                metadatas=[
                    _normalize_metadata(metadata) for metadata in metadatas[start:end]
                ],
                embeddings=[list(embedding) for embedding in embeddings[start:end]],
            )

    def delete(self, ids: Sequence[str]) -> None:
        self._ensure_open()
        if not ids:
            return
        self._collection.delete(ids=list(ids))

    def query(self, embedding: Sequence[float], *, top_k: int = 20) -> list[VectorHit]:
        self._ensure_open()
        if top_k <= 0:
            return []
        total = self.count()
        if total == 0:
            return []
        if len(embedding) != self._dimension:
            raise ValueError(
                "query embedding dimension mismatch: "
                f"expected {self._dimension}, got {len(embedding)}"
            )

        # 集合以 hnsw:space=cosine 创建，Chroma 返回余弦距离（越小越相似），
        # 这里换算成 [0, 1] 区间内越大越相似的 score。
        result = self._collection.query(
            query_embeddings=[list(embedding)],
            n_results=min(top_k, total),
            include=["metadatas", "distances"],
        )
        raw_ids = (result.get("ids") or [[]])[0]
        raw_distances = (result.get("distances") or [[]])[0]
        raw_metadatas = (result.get("metadatas") or [[]])[0]

        hits: list[VectorHit] = []
        for chunk_id, distance, metadata in zip(
            raw_ids, raw_distances, raw_metadatas, strict=False
        ):
            hits.append(
                VectorHit(
                    id=str(chunk_id),
                    score=1.0 - float(distance),
                    metadata=dict(metadata) if metadata else {},
                )
            )
        hits.sort(key=lambda hit: (-hit.score, hit.id))
        return hits[:top_k]

    def count(self) -> int:
        self._ensure_open()
        return int(self._collection.count())

    def close(self) -> None:
        # PersistentClient 没有显式 close；丢弃引用即可，重复调用安全。
        self._closed = True


def build_vector_index(
    path: Path | None,
    *,
    backend: Literal["auto", "memory", "chroma"] = "auto",
    collection: str = DEFAULT_COLLECTION,
    dimension: int = DEFAULT_DIMENSION,
) -> VectorIndex:
    """按后端类型构建向量索引。

    - ``backend="memory"``：始终返回纯内存实现，忽略 ``path``；
    - ``backend="chroma"``：强制使用 Chroma，不可用时抛 ``ChromaUnavailable``；
    - ``backend="auto"``：优先尝试 Chroma，仅在其不可用时回退内存实现。其他
      异常（如持久化 IO 失败）不会被吞掉。
    """
    if backend == "memory":
        return InMemoryVectorIndex()

    if backend == "chroma":
        if path is None:
            raise ChromaUnavailable("chroma backend requires an index path")
        return ChromaVectorIndex.open(path, collection=collection, dimension=dimension)

    if backend == "auto":
        if path is not None:
            try:
                return ChromaVectorIndex.open(
                    path, collection=collection, dimension=dimension
                )
            except ChromaUnavailable:
                return InMemoryVectorIndex()
        return InMemoryVectorIndex()

    raise ValueError(f"unknown vector backend: {backend!r}")


class EmbeddingError(RuntimeError):
    """嵌入请求失败：密钥缺失、传输异常、响应非法或维度不符。"""


class LLMEmbedder:
    """OpenAI 兼容 ``/embeddings`` 接口的文本嵌入客户端。

    默认指向 SiliconFlow 的 bge-m3（1024 维），按 ``batch_size`` 分批请求；
    超时、429 与 5xx 采用指数退避重试，其余 4xx 直接失败。密钥优先取显式
    ``api_key``，其次读环境变量 ``SILICONFLOW_API_KEY``；错误消息和日志都
    不得包含密钥或原文。
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_EMBEDDING_MODEL,
        base_url: str = DEFAULT_EMBEDDING_BASE_URL,
        api_key: str | None = None,
        dimension: int = DEFAULT_EMBEDDING_DIM,
        batch_size: int = DEFAULT_EMBED_BATCH,
        timeout: float = DEFAULT_EMBED_TIMEOUT,
        max_retries: int = DEFAULT_EMBED_RETRIES,
        client: httpx.Client | None = None,
    ) -> None:
        if dimension <= 0:
            raise ValueError(f"dimension must be positive: {dimension}")
        if batch_size <= 0:
            raise ValueError(f"batch_size must be positive: {batch_size}")
        if timeout <= 0:
            raise ValueError(f"timeout must be positive: {timeout}")
        if max_retries < 0:
            raise ValueError(f"max_retries must be non-negative: {max_retries}")

        resolved_key = api_key or os.environ.get(EMBEDDING_API_KEY_ENV)
        if not resolved_key:
            raise EmbeddingError(
                "embedding API key is missing: pass api_key or set "
                f"{EMBEDDING_API_KEY_ENV}"
            )

        self._model = model
        self._base_url = base_url.rstrip("/")
        self._api_key = resolved_key
        self._dimension = dimension
        self._batch_size = batch_size
        self._timeout = timeout
        self._max_retries = max_retries
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client(timeout=timeout)

    @property
    def model_id(self) -> str:
        return self._model

    @property
    def dimension(self) -> int:
        return self._dimension

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        items = list(texts)
        vectors: list[list[float]] = []
        for start in range(0, len(items), self._batch_size):
            batch = items[start : start + self._batch_size]
            vectors.extend(self._embed_batch(batch))
        return vectors

    def close(self) -> None:
        """释放内部创建的 HTTP 客户端；注入的客户端由调用方负责关闭。"""
        if self._owns_client and not self._client.is_closed:
            self._client.close()

    def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        url = f"{self._base_url}/embeddings"
        payload: dict[str, object] = {"model": self._model, "input": batch}
        headers = {"Authorization": f"Bearer {self._api_key}"}
        last_status: int | None = None

        for attempt in range(self._max_retries + 1):
            started = time.monotonic()
            try:
                response = self._client.post(
                    url, json=payload, headers=headers, timeout=self._timeout
                )
            except httpx.TimeoutException as exc:
                logger.warning(
                    "embedding request timed out: batch=%d attempt=%d elapsed=%.3fs",
                    len(batch),
                    attempt + 1,
                    time.monotonic() - started,
                )
                if attempt < self._max_retries:
                    self._sleep_backoff(attempt)
                    continue
                raise EmbeddingError(
                    f"embedding request timed out after {attempt + 1} attempts"
                ) from exc
            except httpx.HTTPError as exc:
                raise EmbeddingError(
                    f"embedding transport error: {type(exc).__name__}"
                ) from exc

            status = response.status_code
            elapsed = time.monotonic() - started
            if status == 429 or status >= 500:
                last_status = status
                logger.warning(
                    "embedding request retryable failure: batch=%d status=%d "
                    "attempt=%d elapsed=%.3fs",
                    len(batch),
                    status,
                    attempt + 1,
                    elapsed,
                )
                if attempt < self._max_retries:
                    self._sleep_backoff(attempt)
                    continue
                break

            if status >= 400:
                # 上游对合法输入会偶发返回 400（code=20015），本地同输入可复现成功；
                # 对 400 做有限重试，避免一次抖动让整轮构建作废。
                if status == 400 and attempt < min(self._max_retries, 2):
                    logger.warning(
                        "embedding request rejected, retrying: batch=%d status=%d "
                        "attempt=%d elapsed=%.3fs",
                        len(batch),
                        status,
                        attempt + 1,
                        elapsed,
                    )
                    self._sleep_backoff(attempt)
                    continue
                raise EmbeddingError(
                    f"embedding request rejected: status={status} "
                    f"reason={response.reason_phrase[:200]} "
                    f"body={response.text[:500]}"
                )

            return self._parse_response(
                response, expected=len(batch), status=status, elapsed=elapsed
            )

        raise EmbeddingError(
            "embedding request failed with status "
            f"{last_status} after {self._max_retries + 1} attempts"
        )

    def _parse_response(
        self,
        response: httpx.Response,
        *,
        expected: int,
        status: int,
        elapsed: float,
    ) -> list[list[float]]:
        try:
            body = response.json()
        except ValueError as exc:
            raise EmbeddingError(
                f"embedding response is not valid JSON: status={status}"
            ) from exc

        if not isinstance(body, dict):
            raise EmbeddingError("embedding response is not a JSON object")
        data = body.get("data")
        if not isinstance(data, list):
            raise EmbeddingError("embedding response is missing 'data' list")
        if len(data) != expected:
            raise EmbeddingError(
                f"embedding count mismatch: expected {expected}, got {len(data)}"
            )

        vectors: list[list[float]] = []
        for item in data:
            embedding = item.get("embedding") if isinstance(item, dict) else None
            if not isinstance(embedding, list):
                raise EmbeddingError(
                    "embedding response item is missing 'embedding' list"
                )
            if len(embedding) != self._dimension:
                raise EmbeddingError(
                    "embedding dimension mismatch: "
                    f"expected {self._dimension}, got {len(embedding)}"
                )
            vectors.append([float(value) for value in embedding])

        logger.info(
            "embedding batch succeeded: batch=%d status=%d elapsed=%.3fs",
            expected,
            status,
            elapsed,
        )
        return vectors

    @staticmethod
    def _sleep_backoff(attempt: int) -> None:
        # 指数退避：起点 1s 逐次翻倍，上限 8s，避免重试阻塞过久。
        time.sleep(min(1.0 * 2**attempt, 8.0))
