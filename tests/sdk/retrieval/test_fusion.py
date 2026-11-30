"""T20 RRF 融合与来源合并的测试。"""

import pytest

from openhands.sdk.retrieval.fusion import (
    DEFAULT_RRF_K,
    FusionHit,
    merge_sources,
    reciprocal_rank_fusion,
)


def test_three_channel_fusion_scores_and_order() -> None:
    """三路融合按 Σ w/(k+rank) 计分，结果降序且 ranks 只含命中通道。"""
    rankings = {
        "lexical": ["a", "b", "c"],
        "vector": ["b", "a"],
        "graph": ["c", "a"],
    }

    hits = reciprocal_rank_fusion(rankings, k=DEFAULT_RRF_K)

    assert all(isinstance(hit, FusionHit) for hit in hits)
    assert [hit.key for hit in hits] == ["a", "b", "c"]
    by_key = {hit.key: hit for hit in hits}
    assert by_key["a"].score == pytest.approx(1 / 61 + 1 / 62 + 0.5 / 62)
    assert by_key["b"].score == pytest.approx(1 / 62 + 1 / 61)
    assert by_key["c"].score == pytest.approx(1 / 63 + 0.5 / 61)
    assert by_key["a"].ranks == {"graph": 2, "lexical": 1, "vector": 2}
    assert by_key["b"].ranks == {"lexical": 2, "vector": 1}
    assert by_key["c"].ranks == {"graph": 1, "lexical": 3}


def test_equal_scores_sorted_by_key_ascending() -> None:
    """不同通道各命中一个 key 且排名相同，同分按 key 升序排列。"""
    hits = reciprocal_rank_fusion({"lexical": ["b"], "vector": ["a"]})

    assert [hit.key for hit in hits] == ["a", "b"]
    assert hits[0].score == hits[1].score


def test_graph_weight_half_of_lexical() -> None:
    """graph 权重 0.5 生效：同排名下分数为 lexical 的一半。"""
    hits = reciprocal_rank_fusion({"lexical": ["k"], "graph": ["k"]})

    assert len(hits) == 1
    assert hits[0].score == pytest.approx(1 / 61 + 0.5 / 61)
    assert hits[0].ranks == {"graph": 1, "lexical": 1}


def test_merge_sources_deduplicates_and_sorts_channels() -> None:
    """同一通道内的重复 key 只计一次，通道名按字典序排列。"""
    merged = merge_sources(
        {
            "vector": ["a", "b"],
            "lexical": ["a", "a", "c"],
            "graph": [],
        }
    )

    assert merged == {
        "a": ["lexical", "vector"],
        "b": ["vector"],
        "c": ["lexical"],
    }
