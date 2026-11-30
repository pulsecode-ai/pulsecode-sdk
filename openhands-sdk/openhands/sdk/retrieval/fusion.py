"""多路检索结果的倒数排名融合（Reciprocal Rank Fusion, RRF）。

RRF 只依赖各通道的排名而非原始分数，因此适合融合量纲不同的词法（BM25）、
向量（余弦相似度）与图（邻接扩展）三路召回。公式为:

    score(key) = Σ_i weight_i / (k + rank_i(key))

其中 ``rank_i`` 从 1 开始；某通道未命中该 key 时该路不贡献分数。融合结果按
分数降序、同分按 ``key`` 升序排列，保证同一输入得到稳定输出。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass


DEFAULT_RRF_K = 60
DEFAULT_WEIGHTS: dict[str, float] = {"lexical": 1.0, "vector": 1.0, "graph": 0.5}


@dataclass(frozen=True)
class FusionHit:
    """融合后的一条结果。

    Attributes:
        key: 结果标识（检索场景下为 ``chunk_id``）。
        score: 融合分数。
        ranks: 该 key 在各实际命中通道中的排名（从 1 开始）。
    """

    key: str
    score: float
    ranks: dict[str, int]


def reciprocal_rank_fusion(
    rankings: Mapping[str, Sequence[str]],
    *,
    k: int = DEFAULT_RRF_K,
    weights: Mapping[str, float] | None = None,
) -> list[FusionHit]:
    """按加权 RRF 融合多路排名。

    Args:
        rankings: ``通道名 -> 按相关性降序排列的 key 列表``。同一通道内的重复
            key 只取首次出现（最小排名）。
        k: RRF 平滑常数，必须为正整数；越大越削弱头部排名的优势。
        weights: 通道权重；缺省或未指定的通道取 ``1.0``。

    Returns:
        按 ``(-score, key)`` 排序的融合结果。

    Raises:
        ValueError: ``k`` 不是正整数。
    """
    if k < 1:
        raise ValueError(f"k 必须为正整数：{k}")

    effective = weights if weights is not None else DEFAULT_WEIGHTS
    scores: dict[str, float] = {}
    ranks: dict[str, dict[str, int]] = {}

    # 按通道名排序遍历，使 ranks 内的通道顺序与输入插入顺序无关。
    for channel in sorted(rankings):
        weight = effective.get(channel, 1.0)
        seen: set[str] = set()
        for position, key in enumerate(rankings[channel], start=1):
            if key in seen:
                continue
            seen.add(key)
            scores[key] = scores.get(key, 0.0) + weight / (k + position)
            ranks.setdefault(key, {})[channel] = position

    hits = [
        FusionHit(key=key, score=score, ranks=ranks[key])
        for key, score in scores.items()
    ]
    hits.sort(key=lambda hit: (-hit.score, hit.key))
    return hits


def merge_sources(rankings: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """汇总每个 key 被哪些通道命中。

    Returns:
        ``key -> 通道名列表``，列表按通道名字典序；同一通道内的重复 key 只计一次。
    """
    merged: dict[str, list[str]] = {}
    for channel in sorted(rankings):
        seen: set[str] = set()
        for key in rankings[channel]:
            if key in seen:
                continue
            seen.add(key)
            sources = merged.setdefault(key, [])
            if not sources or sources[-1] != channel:
                sources.append(channel)
    return merged
