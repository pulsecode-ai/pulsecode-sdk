"""T17/T18/T19 向量索引骨架、内存后端与 Chroma 降级的测试。"""

import importlib.util
from pathlib import Path

import pytest

from openhands.sdk.retrieval.vector import (
    ChromaUnavailable,
    InMemoryVectorIndex,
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
