"""T17/T18/T19 向量索引骨架、内存后端、Chroma 降级与 LLMEmbedder 的测试。"""

import importlib.util
import json
from pathlib import Path

import httpx
import pytest

import openhands.sdk.retrieval.vector as vector_module
from openhands.sdk.retrieval.vector import (
    DEFAULT_EMBED_RETRIES,
    DEFAULT_EMBED_TIMEOUT,
    ChromaUnavailable,
    EmbeddingError,
    InMemoryVectorIndex,
    LLMEmbedder,
    VectorHit,
    build_vector_index,
)


def test_inmemory_upsert_and_query_sorted_by_similarity() -> None:
    """写入 3 条后 count 正确，query 按余弦相似度降序且 id 正确。"""
    index = InMemoryVectorIndex()
    index.upsert(
        ["a", "b", "c"],
        ["alpha", "beta", "gamma"],
        [{"rank": 1}, {"rank": 2}, {"rank": 3}],
        [[1.0, 0.0], [0.9, 0.1], [0.0, 1.0]],
    )

    assert index.count() == 3
    hits = index.query([1.0, 0.0], top_k=3)

    assert [hit.id for hit in hits] == ["a", "b", "c"]
    assert all(isinstance(hit, VectorHit) for hit in hits)
    assert hits[0].score == pytest.approx(1.0)
    assert hits[0].metadata == {"rank": 1}
    assert hits[0].score > hits[1].score > hits[2].score


def test_inmemory_upsert_same_id_overwrites_without_growing() -> None:
    """同 id 再次 upsert 覆盖旧记录，count 不变。"""
    index = InMemoryVectorIndex()
    index.upsert(["a"], ["first"], [{"v": 1}], [[1.0, 0.0]])
    index.upsert(["a"], ["second"], [{"v": 2}], [[0.0, 1.0]])

    assert index.count() == 1
    hit = index.query([1.0, 0.0], top_k=1)[0]
    assert hit.id == "a"
    assert hit.score == pytest.approx(0.0)
    assert hit.metadata == {"v": 2}


def test_inmemory_delete_removes_and_ignores_missing() -> None:
    """delete 后不再返回；删除不存在的 id 不抛异常。"""
    index = InMemoryVectorIndex()
    index.upsert(
        ["a", "b"],
        ["alpha", "beta"],
        [{}, {}],
        [[1.0, 0.0], [0.0, 1.0]],
    )

    index.delete(["a", "missing"])

    assert index.count() == 1
    assert [hit.id for hit in index.query([1.0, 0.0], top_k=10)] == ["b"]


def test_inmemory_dimension_mismatch_raises_value_error() -> None:
    """维度不一致时 upsert 抛 ValueError，且不产生部分写入。"""
    index = InMemoryVectorIndex()
    index.upsert(["a"], ["alpha"], [{}], [[1.0, 2.0]])

    with pytest.raises(ValueError, match=r"expected 2, got 3"):
        index.upsert(["b"], ["beta"], [{}], [[1.0, 2.0, 3.0]])

    assert index.count() == 1


def test_inmemory_top_k_truncation_and_tie_break_by_id() -> None:
    """top_k 截断正确；同分时按 id 升序稳定排序。"""
    index = InMemoryVectorIndex()
    index.upsert(
        ["b", "a", "c"],
        ["beta", "alpha", "gamma"],
        [{}, {}, {}],
        [[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]],
    )

    hits = index.query([1.0, 0.0], top_k=2)

    assert [hit.id for hit in hits] == ["a", "b"]
    assert hits[0].score == pytest.approx(hits[1].score)
    assert hits[0].score == pytest.approx(1.0)
    assert [hit.id for hit in index.query([1.0, 0.0], top_k=1)] == ["a"]


def test_build_vector_index_explicit_backends(tmp_path: Path) -> None:
    """memory 返回内存实现；未安装 chromadb 时 chroma 抛 ChromaUnavailable。"""
    memory_index = build_vector_index(None, backend="memory")
    assert isinstance(memory_index, InMemoryVectorIndex)

    if importlib.util.find_spec("chromadb") is not None:
        pytest.skip("chromadb 已安装，无法验证未安装时的降级行为")

    with pytest.raises(ChromaUnavailable):
        build_vector_index(tmp_path / "chroma", backend="chroma")


def test_build_vector_index_auto_falls_back_without_chromadb(
    tmp_path: Path,
) -> None:
    """未安装 chromadb 时 auto 回退到内存实现，不抛异常。"""
    if importlib.util.find_spec("chromadb") is not None:
        pytest.skip("chromadb 已安装，无法验证未安装时的回退行为")

    index = build_vector_index(tmp_path / "chroma", backend="auto")

    assert isinstance(index, InMemoryVectorIndex)
    assert index.count() == 0


def test_llm_embedder_embeds_two_texts() -> None:
    """正常返回 2 条 1024 维向量，顺序与入参一致。"""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-key"
        assert json.loads(request.content) == {
            "model": "BAAI/bge-m3",
            "input": ["a", "b"],
        }
        return httpx.Response(
            200,
            json={
                "data": [
                    {"embedding": [0.1] * 1024},
                    {"embedding": [0.2] * 1024},
                ]
            },
        )

    embedder = LLMEmbedder(
        api_key="test-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    vectors = embedder.embed(["a", "b"])

    assert len(vectors) == 2
    assert all(len(vector) == 1024 for vector in vectors)
    assert vectors[0][0] == pytest.approx(0.1)
    assert vectors[1][0] == pytest.approx(0.2)
    assert embedder.model_id == "BAAI/bge-m3"
    assert embedder.dimension == 1024


def test_llm_embedder_splits_into_batches() -> None:
    """batch_size=2 时 5 条文本拆成 3 次请求（2/2/1）。"""
    batches: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        inputs = json.loads(request.content)["input"]
        batches.append(inputs)
        return httpx.Response(
            200,
            json={"data": [{"embedding": [0.0] * 1024} for _ in inputs]},
        )

    embedder = LLMEmbedder(
        api_key="test-key",
        batch_size=2,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    vectors = embedder.embed(["a", "b", "c", "d", "e"])

    assert len(vectors) == 5
    assert len(batches) == 3
    assert [len(batch) for batch in batches] == [2, 2, 1]


def test_llm_embedder_dimension_mismatch_raises() -> None:
    """返回 512 维而非 1024 维时抛 EmbeddingError 并含期望/实际维度。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"embedding": [0.0] * 512}]})

    embedder = LLMEmbedder(
        api_key="test-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(EmbeddingError, match=r"expected 1024, got 512"):
        embedder.embed(["a"])


def test_llm_embedder_retries_server_errors_then_succeeds() -> None:
    """前两次 500 触发退避重试，第三次 200 后成功。"""
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json={"data": [{"embedding": [0.0] * 1024}]})

    embedder = LLMEmbedder(
        api_key="test-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    vectors = embedder.embed(["a"])

    assert attempts["count"] == 3
    assert len(vectors) == 1
    assert len(vectors[0]) == 1024


def test_llm_embedder_missing_api_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """清空 env 且不传 api_key 时构造抛 EmbeddingError，消息不含密钥片段。"""
    monkeypatch.delenv("SILICONFLOW_API_KEY", raising=False)

    with pytest.raises(EmbeddingError) as exc_info:
        LLMEmbedder(api_key=None)

    message = str(exc_info.value)
    assert "Bearer" not in message
    assert "sk-" not in message


def test_llm_embedder_default_timeout_and_retries() -> None:
    """默认单次请求超时 10s、最大重试 5 次（首试 + 5 次重试 = 6 次）。"""
    assert DEFAULT_EMBED_TIMEOUT == 10.0
    assert DEFAULT_EMBED_RETRIES == 5


def test_llm_embedder_exhausts_retries_then_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """持续 5xx 时按默认次数重试，耗尽后抛 EmbeddingError。"""
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(500, json={"error": "boom"})

    monkeypatch.setattr(vector_module.time, "sleep", lambda _seconds: None)
    embedder = LLMEmbedder(
        api_key="test-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(EmbeddingError):
        embedder.embed(["a"])

    assert attempts["count"] == 6


def test_llm_embedder_backoff_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    """指数退避 1s/2s/4s（超出档数钳制到 4s，共 5 次重试）。"""
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    monkeypatch.setattr(vector_module.time, "sleep", delays.append)
    embedder = LLMEmbedder(
        api_key="test-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(EmbeddingError):
        embedder.embed(["a"])

    expected = [1.0, 2.0, 4.0, 4.0, 4.0]
    assert len(delays) == len(expected)
    for delay, target in zip(delays, expected, strict=True):
        # jitter 为 0–30%，允许相应浮动。
        assert target * 0.99 <= delay <= target * 1.31


def test_llm_embedder_reject_includes_response_body() -> None:
    """4xx 拒绝时错误消息包含响应 body（如 SiliconFlow code=20015），便于定位。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "code": 20015,
                "message": "The parameter is invalid. Please check again.",
            },
        )

    embedder = LLMEmbedder(
        api_key="test-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(EmbeddingError, match=r"20015"):
        embedder.embed(["x" * 40000])


def test_llm_embedder_retries_400_then_succeeds() -> None:
    """400 属上游偶发拒绝，应有限重试后成功，而不是直接让构建作废。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(400, json={"code": 20015})
        return httpx.Response(200, json={"data": [{"embedding": [1.0, 2.0]}]})

    embedder = LLMEmbedder(
        api_key="test-key",
        dimension=2,
        max_retries=2,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    vectors = embedder.embed(["hello"])
    assert calls["n"] == 2
    assert vectors == [[1.0, 2.0]]


def test_llm_embedder_400_exhausts_retries() -> None:
    """持续 400 时最终抛错，重试次数有上限、不会无限重试。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"code": 20015})

    embedder = LLMEmbedder(
        api_key="test-key",
        dimension=2,
        max_retries=2,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(EmbeddingError):
        embedder.embed(["hello"])
    assert calls["n"] == 3


def test_build_pooled_embedder_explicit_key_overrides_multi_key_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式 api_key 优先于环境变量：env 给多 key（2 worker），显式单 key 池退化为 1。"""
    monkeypatch.setenv("SILICONFLOW_API_KEYS", "env-key-1,env-key-2")

    pool = vector_module.build_pooled_embedder(api_key="explicit-key")
    assert len(pool._instances) == 1


def test_build_pooled_embedder_blank_explicit_key_falls_back_to_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式 api_key 为空白时不遮蔽 env：回退环境变量构造成功。"""
    monkeypatch.setenv("SILICONFLOW_API_KEY", "env-key-1")

    pool = vector_module.build_pooled_embedder(api_key="   ")
    assert len(pool._instances) == 1
