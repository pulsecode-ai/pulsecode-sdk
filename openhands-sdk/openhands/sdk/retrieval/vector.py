"""向量索引与嵌入器骨架（检索向量通道）。

本模块定义检索索引的向量通道抽象：

- ``Embedder``：把文本批量转换为向量的协议；``NullEmbedder`` 是空实现，
  用于未配置嵌入模型时的降级。
- ``VectorIndex``：按 ``id`` 增删查的向量后端协议。
  - ``InMemoryVectorIndex``：纯 Python 的余弦相似度实现，供测试与无依赖降级。
  - ``ChromaVectorIndex``：基于 ``chromadb.PersistentClient`` 的持久化实现，
    采用延迟导入，仅在真正使用时才要求安装 ``chromadb``。

本模块只依赖标准库。所有 IO 异常向上抛出，由调用方决定是否降级；唯一例外是
``build_vector_index(backend="auto")`` 在 Chroma 不可用时回退到内存实现。
"""

import importlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol


DEFAULT_COLLECTION = "code_chunks_v1"
DEFAULT_DIMENSION = 1024
DEFAULT_UPSERT_BATCH_SIZE = 200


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
