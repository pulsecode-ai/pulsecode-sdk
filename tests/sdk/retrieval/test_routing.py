"""按查询类型自动选择检索模式的分类器测试。"""

from __future__ import annotations

import pytest

from openhands.sdk.retrieval.routing import classify_query


@pytest.mark.parametrize(
    "query",
    [
        "review_pr",
        "def explain_issue",
        "src/app/main.py",
        "SH-S001",
        "`fetch_diff`",
        "class PullRequestReviewRequest",
        "review_pr 的实现位置",
        "@app.get @app.post",
        "@app.get",
        "APIRouter",
        "PullRequestReviewRequest",
        "App::run",
    ],
)
def test_exact_symbols_route_to_graph(query: str) -> None:
    assert classify_query(query) == "graph"


@pytest.mark.parametrize(
    "query",
    [
        "谁调用了 review_pr",
        "what depends on fetch_diff",
        "impact of changing reviewer",
        "imports of app.mcp_server",
        "who calls the handler",
        "call sites for parse",
        "谁引用了 run",
    ],
)
def test_structural_relations_route_to_graph(query: str) -> None:
    assert classify_query(query) == "graph"


@pytest.mark.parametrize(
    "query",
    [
        "这个项目怎么启动",
        "how does the review pipeline work",
        "能不能接入 GitHub CI",
        "GitHub CI",
        "为什么向量检索没有结果",
        "review pull request implementation",
    ],
)
def test_natural_language_routes_to_hybrid(query: str) -> None:
    assert classify_query(query) == "hybrid"


@pytest.mark.parametrize(
    "query",
    [
        "boost query ranking",
        "abc",
        "tune search weights",
        "ranking strategy",
        "hello world",
    ],
)
def test_ambiguous_queries_fall_back_to_hybrid(query: str) -> None:
    assert classify_query(query) == "hybrid"


@pytest.mark.parametrize("query", ["", "   ", "\t\n"])
def test_blank_queries_route_to_hybrid(query: str) -> None:
    assert classify_query(query) == "hybrid"


def test_quoted_single_token_is_exact_symbol() -> None:
    assert classify_query("`run`") == "graph"


def test_path_like_single_token_is_exact_symbol() -> None:
    assert classify_query("openhands.sdk.retrieval.manager") == "graph"
