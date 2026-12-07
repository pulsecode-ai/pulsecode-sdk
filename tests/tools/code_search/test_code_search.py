"""Unit tests for the code_search tool (P5-B)."""

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.llm import LLM
from openhands.sdk.retrieval.manager import IndexStatus, SearchHit, SearchResponse
from openhands.sdk.tool.registry import list_registered_tools
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.code_search import CodeSearchAction, CodeSearchExecutor
from openhands.tools.code_search.definition import CodeSearchTool


def _make_status(**overrides: Any) -> IndexStatus:
    values: dict[str, Any] = {
        "workspace": "/ws",
        "project_root": "/ws",
        "mode": "git",
        "state": "ready",
        "files_total": 5,
        "files_indexed": 3,
        "files_pending": 1,
        "files_skipped": 2,
        "size_bytes": 2048,
        "schema_version": 1,
        "algo_version": 1,
        "embedding_model": None,
        "channels": {"lexical": "ready", "vector": "absent", "graph": "ready"},
        "gitignore": "ok",
        "updated_at": "2026-12-01T00:00:00Z",
        "last_error": None,
        "head_changed": False,
    }
    values.update(overrides)
    return IndexStatus(**values)


def _make_hit(
    *,
    path: str = "src/app.py",
    start_line: int = 10,
    end_line: int = 20,
    snippet: str = "def run():\n    pass",
    sources: list[str] | None = None,
    score: float = 0.5,
) -> SearchHit:
    return SearchHit(
        chunk_id=f"{path}:{start_line}",
        path=path,
        start_line=start_line,
        end_line=end_line,
        snippet=snippet,
        truncated=False,
        sources=list(sources or ["lexical"]),
        ranks={"lexical": 1},
        score=score,
        symbol="run",
        language="python",
    )


class _FakeManager:
    """Minimal stand-in for ``IndexManager`` with call tracking."""

    def __init__(
        self,
        *,
        hits: list[SearchHit] | None = None,
        status: IndexStatus | None = None,
        degraded: str | None = None,
    ) -> None:
        self.results = list(hits or [])
        self._status = status or _make_status()
        self.degraded = degraded
        self.search_calls: list[dict[str, Any]] = []
        self.status_calls = 0
        self.rebuild_calls = 0

    def search(
        self,
        query: str,
        *,
        mode: str = "hybrid",
        top_k: int = 10,
        path_filter: str | None = None,
        expand: int = 0,
    ) -> SearchResponse:
        self.search_calls.append(
            {
                "query": query,
                "mode": mode,
                "top_k": top_k,
                "path_filter": path_filter,
            }
        )
        return SearchResponse(
            query=query,
            mode=mode,
            took_ms=7,
            results=self.results[:top_k],
            degraded=self.degraded,
        )

    def status(self) -> IndexStatus:
        self.status_calls += 1
        return self._status

    def rebuild(self) -> IndexStatus:
        self.rebuild_calls += 1
        return self._status


def _unexpected_factory(working_dir: str) -> _FakeManager:
    raise AssertionError(f"manager 不应被构造：{working_dir}")


def test_action_validation_and_missing_query(tmp_path: Path) -> None:
    for top_k in (0, 51):
        with pytest.raises(ValueError):
            CodeSearchAction(action="search", query="x", top_k=top_k)

    executor = CodeSearchExecutor(tmp_path, manager_factory=_unexpected_factory)
    observation = executor(CodeSearchAction(action="search"))

    assert observation.is_error
    assert "query" in observation.text


def test_search_renders_hits(tmp_path: Path) -> None:
    manager = _FakeManager(
        hits=[
            _make_hit(
                sources=["lexical", "vector"],
                score=0.5,
                snippet="def run():\n    pass",
            )
        ]
    )
    opened: list[str] = []

    def factory(working_dir: str) -> _FakeManager:
        opened.append(working_dir)
        return manager

    executor = CodeSearchExecutor(tmp_path, manager_factory=factory)
    action = CodeSearchAction(action="search", query="run", mode="lexical", top_k=5)

    observation = executor(action)

    assert not observation.is_error
    assert observation.results_count == 1
    assert "src/app.py:10-20" in observation.text
    assert "score=0.5000" in observation.text
    assert "sources=lexical,vector" in observation.text
    assert "def run():" in observation.text
    assert manager.search_calls == [
        {"query": "run", "mode": "hybrid", "top_k": 5, "path_filter": None}
    ]

    # The manager is opened once and cached across calls.
    executor(action)
    assert len(opened) == 1
    assert opened[0] == str(tmp_path.resolve())


def test_search_without_hits_suggests_rebuild(tmp_path: Path) -> None:
    manager = _FakeManager(hits=[])
    executor = CodeSearchExecutor(tmp_path, manager_factory=lambda _: manager)

    observation = executor(CodeSearchAction(action="search", query="nothing_here"))

    assert not observation.is_error
    assert observation.results_count == 0
    assert "未命中" in observation.text
    assert "rebuild" in observation.text
    assert [call["mode"] for call in manager.search_calls] == ["graph", "hybrid"]


def test_status_renders_coverage_and_channels(tmp_path: Path) -> None:
    manager = _FakeManager(
        status=_make_status(
            files_indexed=3,
            channels={"lexical": "ready", "vector": "absent"},
            last_error="boom",
        )
    )
    executor = CodeSearchExecutor(tmp_path, manager_factory=lambda _: manager)

    observation = executor(CodeSearchAction(action="status"))

    assert not observation.is_error
    assert "files_indexed=3" in observation.text
    assert "files_pending=1" in observation.text
    assert "channels=lexical:ready, vector:absent" in observation.text
    assert "updated_at=2026-12-01T00:00:00Z" in observation.text
    assert "last_error=boom" in observation.text
    assert manager.status_calls == 1


def test_rebuild_invokes_manager_once(tmp_path: Path) -> None:
    manager = _FakeManager()
    executor = CodeSearchExecutor(tmp_path, manager_factory=lambda _: manager)

    observation = executor(CodeSearchAction(action="rebuild"))

    assert not observation.is_error
    assert manager.rebuild_calls == 1
    assert manager.status_calls == 0
    assert "重建完成" in observation.text
    assert "files_indexed=3" in observation.text


def test_missing_or_invalid_workspace_returns_error(tmp_path: Path) -> None:
    missing = CodeSearchExecutor(None, manager_factory=_unexpected_factory)
    observation = missing(CodeSearchAction(action="status"))

    assert observation.is_error
    assert "工作目录" in observation.text

    gone = CodeSearchExecutor(
        tmp_path / "does-not-exist", manager_factory=_unexpected_factory
    )
    observation = gone(CodeSearchAction(action="search", query="x"))

    assert observation.is_error
    assert "不存在" in observation.text


def test_create_registers_tool_with_working_dir(tmp_path: Path) -> None:
    llm = LLM(model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="test-llm")
    conv_state = ConversationState.create(
        id=uuid4(),
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
        agent=Agent(llm=llm, tools=[]),
    )

    tools = CodeSearchTool.create(conv_state)

    assert len(tools) == 1
    assert tools[0].name == "code_search"
    assert tools[0].executor is not None
    assert str(tmp_path) in tools[0].description
    assert "code_search" in list_registered_tools()


def test_resolve_mode_auto_routes_when_mode_not_explicit() -> None:
    action = CodeSearchAction(action="search", query="review_pr")

    assert "mode" not in action.model_fields_set
    assert CodeSearchExecutor._resolve_mode(action) == "graph"


def test_resolve_mode_ignores_explicit_mode() -> None:
    lexical = CodeSearchAction(action="search", query="review_pr", mode="lexical")
    hybrid = CodeSearchAction(action="search", query="这个项目怎么启动", mode="hybrid")
    vector = CodeSearchAction(action="search", query="review_pr", mode="vector")
    natural_with_lexical = CodeSearchAction(
        action="search", query="这个项目怎么启动", mode="lexical"
    )

    # 显式 mode 不再采信：一律按查询类型自动路由。
    assert CodeSearchExecutor._resolve_mode(lexical) == "graph"
    assert CodeSearchExecutor._resolve_mode(hybrid) == "hybrid"
    assert CodeSearchExecutor._resolve_mode(vector) == "graph"
    assert CodeSearchExecutor._resolve_mode(natural_with_lexical) == "hybrid"


def test_search_uses_resolved_mode_for_auto_and_explicit_queries(
    tmp_path: Path,
) -> None:
    manager = _FakeManager(hits=[])
    executor = CodeSearchExecutor(tmp_path, manager_factory=lambda _: manager)

    executor(CodeSearchAction(action="search", query="review_pr"))
    executor(CodeSearchAction(action="search", query="这个项目怎么启动"))
    executor(CodeSearchAction(action="search", query="review_pr", mode="lexical"))

    assert [call["mode"] for call in manager.search_calls] == [
        "graph",
        "hybrid",
        "hybrid",
        "graph",
        "hybrid",
    ]


def test_graph_zero_hits_falls_back_to_hybrid(tmp_path: Path) -> None:
    manager = _FakeManager(hits=[])
    executor = CodeSearchExecutor(tmp_path, manager_factory=lambda _: manager)

    observation = executor(CodeSearchAction(action="search", query="review_pr"))

    assert observation.results_count == 0
    assert [call["mode"] for call in manager.search_calls] == ["graph", "hybrid"]


def test_graph_with_hits_does_not_fall_back(tmp_path: Path) -> None:
    manager = _FakeManager(
        hits=[_make_hit(sources=["lexical"], score=0.5, snippet="def run(): pass")]
    )
    executor = CodeSearchExecutor(tmp_path, manager_factory=lambda _: manager)

    observation = executor(CodeSearchAction(action="search", query="review_pr"))

    assert observation.results_count == 1
    assert [call["mode"] for call in manager.search_calls] == ["graph"]
