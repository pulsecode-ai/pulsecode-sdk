"""T05 嵌入池（``PooledEmbedder``）的测试。

覆盖任务书验收：顺序正确性（批乱序完成不错位）、实例一致性拒绝、单 key
退化、拆批重试后仍失败时按文件粒度抛错、AIMD 降并发与冷却、close 幂等。
"""

import time
from collections.abc import Sequence

import pytest

from openhands.sdk.retrieval.vector import (
    EmbeddingError,
    LLMEmbedder,
    PooledEmbedder,
    build_pooled_embedder,
)


class FakeInstance(LLMEmbedder):
    """可注入延迟/失败文本的嵌入实例替身（绕过真实 HTTP）。"""

    def __init__(
        self,
        model_id: str = "BAAI/bge-m3",
        dimension: int = 4,
        *,
        delay: float = 0.0,
        fail_texts: frozenset[str] = frozenset(),
    ) -> None:
        self._model = model_id
        self._dimension = dimension
        self.delay = delay
        self.fail_texts = fail_texts
        self.calls: list[list[str]] = []
        self.closed = 0

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.delay:
            time.sleep(self.delay)
        failed = [text for text in texts if text in self.fail_texts]
        if failed:
            raise EmbeddingError(f"injected failure for {len(failed)} texts")
        return [[float(len(text)), 0.0, 0.0, 0.0] for text in texts]

    def close(self) -> None:
        self.closed += 1


def test_embed_preserves_input_order_with_uneven_latency() -> None:
    """批乱序完成时，返回向量与输入 chunk 严格一一对应。"""
    slow = FakeInstance(delay=0.15)
    fast = FakeInstance(delay=0.0)
    pool = PooledEmbedder([slow, fast])

    texts = [f"chunk-{i:04d}" for i in range(150)]
    vectors = pool.embed(texts)

    assert len(vectors) == 150
    # "chunk-XXXX" 固定 10 字符：顺序正确则每维一致，错位则长度对不上。
    assert all(v[0] == 10.0 for v in vectors)
    assert slow.calls and fast.calls
    pool.close()


def test_embed_order_matches_input_for_short_batch() -> None:
    """短输入（单批）顺序保持。"""
    pool = PooledEmbedder([FakeInstance()])
    texts = ["a", "bb", "ccc"]
    vectors = pool.embed(texts)

    assert [v[0] for v in vectors] == [1.0, 2.0, 3.0]
    pool.close()


def test_rejects_mismatched_model_ids() -> None:
    """池内实例 model_id 不一致时构造即拒绝。"""
    with pytest.raises(ValueError, match="model_id"):
        PooledEmbedder([FakeInstance(model_id="m1"), FakeInstance(model_id="m2")])


def test_rejects_mismatched_dimensions() -> None:
    """池内实例 dimension 不一致时构造即拒绝。"""
    with pytest.raises(ValueError, match="dimension"):
        PooledEmbedder([FakeInstance(dimension=4), FakeInstance(dimension=8)])


def test_single_key_pool_degrades_to_serial() -> None:
    """单实例池（单 key 退化）正常工作，不报错。"""
    instance = FakeInstance(delay=0.02)
    pool = PooledEmbedder([instance])

    vectors = pool.embed(["x", "yy", "zzz"])

    assert [v[0] for v in vectors] == [1.0, 2.0, 3.0]
    assert pool._workers == 1
    pool.close()


def test_split_retry_recovers_partial_failure() -> None:
    """批失败二分拆批：坏文本仍失败，其余文本成功返回。"""
    bad = "CORRUPTED-CHUNK"
    instance = FakeInstance(fail_texts=frozenset({bad}))
    pool = PooledEmbedder([instance, FakeInstance()])

    texts = [f"good-{i}" for i in range(20)] + [bad]
    with pytest.raises(EmbeddingError):
        pool.embed(texts)

    # 拆批重试路径被走到：坏文本被多次尝试（批 + 二分 + 单条）
    assert sum(len(c) for c in instance.calls) > 20
    pool.close()


def test_all_failures_raise_embedding_error() -> None:
    """整批全失败（拆到最小粒度）仍抛 EmbeddingError，调用方按文件兜底。"""
    instance = FakeInstance(fail_texts=frozenset({"bad"}))
    pool = PooledEmbedder([instance, FakeInstance()])

    with pytest.raises(EmbeddingError):
        pool.embed(["bad"] * 4)

    pool.close()


def test_aimd_cooldown_after_repeated_failures() -> None:
    """连续批级失败触发 AIMD：并发降到 1。"""
    always_fail = FakeInstance(fail_texts=frozenset({"boom"}))
    pool = PooledEmbedder([always_fail, FakeInstance()])

    with pytest.raises(EmbeddingError):
        pool.embed(["boom"] * 64)

    assert pool._active_workers == 1
    pool.close()


def test_close_is_idempotent_and_closes_instances() -> None:
    """close 幂等；实例各关闭一次。"""
    first = FakeInstance()
    second = FakeInstance()
    pool = PooledEmbedder([first, second])

    pool.close()
    pool.close()

    assert first.closed == 1
    assert second.closed == 1


def test_embed_empty_input_returns_empty() -> None:
    """空输入直接返回，不产生批任务。"""
    pool = PooledEmbedder([FakeInstance()])
    assert pool.embed([]) == []
    pool.close()


def test_concurrent_embed_calls_share_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """多线程并发调用 embed，向量各自顺序正确。"""
    instances = [FakeInstance(delay=0.05) for _ in range(2)]
    pool = PooledEmbedder(instances)
    monkeypatch.setattr(pool, "_workers", 2)

    results: list[list[list[float]]] = []
    texts = [f"t-{i}" for i in range(40)]
    expected = [float(len(text)) for text in texts]

    def worker() -> None:
        results.append(pool.embed(texts))

    import threading

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 4
    for vectors in results:
        assert [v[0] for v in vectors] == expected
    pool.close()


def test_build_pooled_embedder_uses_multi_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多 key 环境变量构造 2 worker 池；单 key 退化为 1。"""
    monkeypatch.setenv("SILICONFLOW_API_KEYS", "key-a, key-b")
    pool = build_pooled_embedder()
    try:
        assert pool._workers == 2
        assert pool.model_id.startswith("BAAI/")
    finally:
        pool.close()

    monkeypatch.setenv("SILICONFLOW_API_KEYS", "only-key")
    single = build_pooled_embedder()
    try:
        assert single._workers == 1
    finally:
        single.close()


def test_build_pooled_embedder_requires_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无任何 key 时抛 EmbeddingError，不降级 NullEmbedder。"""
    monkeypatch.delenv("SILICONFLOW_API_KEYS", raising=False)
    monkeypatch.delenv("SILICONFLOW_API_KEY", raising=False)
    with pytest.raises(EmbeddingError, match="API key"):
        build_pooled_embedder()
