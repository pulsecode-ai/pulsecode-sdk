"""Tests for the terminal index-first guard (code-location command redirect).

The guard answers unambiguously code-locating terminal commands from the
workspace retrieval index when it is ready, and lets every other command run.
These tests pin both sides: the command classifier (so ordinary build/test/
config commands are never intercepted) and the performance-based branch (small
or unready workspaces always fall through to the original command).
"""

import pytest

from openhands.sdk.retrieval.manager import (
    IndexState,
    IndexStatus,
    SearchHit,
    SearchResponse,
)
from openhands.tools.terminal.definition import TerminalAction, TerminalObservation
from openhands.tools.terminal.impl import TerminalExecutor
from openhands.tools.terminal.index_guard import (
    GUARD_ENV_VAR,
    GuardDecision,
    IndexFirstGuard,
    locating_query,
)


def _status(*, state: str = IndexState.READY.value, files_total: int = 1200):
    return IndexStatus(
        workspace="/workspace",
        project_root="/workspace",
        mode="git",
        state=state,
        files_total=files_total,
        files_indexed=files_total,
        files_pending=0,
        files_skipped=0,
        size_bytes=1024,
        schema_version=1,
        algo_version=1,
        embedding_model=None,
        channels={"lexical": "ok", "vector": "ok", "graph": "ok"},
        gitignore=".gitignore",
        updated_at="2026-01-01T00:00:00+00:00",
        last_error=None,
        head_changed=False,
    )


def _hit(path: str = "src/app.py") -> SearchHit:
    return SearchHit(
        chunk_id="c1",
        path=path,
        start_line=10,
        end_line=20,
        snippet="def create_agent():\n    ...",
        truncated=False,
        sources=["lexical"],
        ranks={"lexical": 1},
        score=0.92,
        symbol="create_agent",
        language="python",
    )


def _response(query: str, mode: str, results: list[SearchHit] | None = None):
    hits = results if results is not None else []
    return SearchResponse(
        query=query, mode=mode, took_ms=3, results=hits, degraded=None
    )


class _FakeManager:
    """Records search calls and returns canned responses per mode."""

    def __init__(self, *, status: IndexStatus, responses: dict[str, SearchResponse]):
        self._status = status
        self._responses = responses
        self.calls: list[tuple[str, str]] = []

    def status(self) -> IndexStatus:
        return self._status

    def search(
        self,
        query: str,
        *,
        mode: str = "hybrid",
        top_k: int = 10,
        path_filter: str | None = None,
        expand: int = 0,
    ) -> SearchResponse:
        self.calls.append((query, mode))
        return self._responses.get(mode, _response(query, mode))


def _guard(manager: _FakeManager) -> IndexFirstGuard:
    return IndexFirstGuard("/workspace", manager_factory=lambda _wd: manager)


# ---------------------------------------------------------------------------
# Command classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('grep -rn "create_agent" src', "create_agent"),
        ("rg --glob '*.py' OpenHandsAgentSettings", "OpenHandsAgentSettings"),
        ("cd pulsecode-sdk && grep -rn block .", "block"),
        ("grep -e 'foo.*bar' -r .", "foo bar"),
        ("find src -name '*user*' -type f", "user"),
        ("cat src/main.py src/utils.py", "main utils"),
        ("cat src/*user*.py", "user"),
        ("Get-ChildItem -Recurse -Filter *agent*", "agent"),
        ("Select-String -Path *.py -Pattern 'class Foo'", "class Foo"),
        ('findstr /s /i "class Foo" *.cs', "class Foo"),
        ("grep -rn foo . | head -20", "foo"),
    ],
)
def test_locating_commands_yield_a_query(command: str, expected: str) -> None:
    assert locating_query(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        # Build / test / package-manager / VCS commands run normally.
        "pytest -q",
        "npm test | grep -i error",
        "npm run build 2>&1 | grep -i error",
        "git status",
        "git grep foo",
        "mvn -q test",
        "docker compose up -d",
        "python -m pytest",
        # Config reads are never redirected.
        "cat package.json",
        "cat .env",
        "cat pyproject.toml",
        "type config.yml",
        # Single source file read is a read, not a search; index search cannot
        # reproduce the full file content.
        "cat src/main.py",
        "type src\\main.py",
        "cat README.md",
        # Whole-tree listings without a meaningful filter have no query.
        "ls -R",
        "dir /s",
        "Get-ChildItem -Recurse",
        "find . -name '*.py'",
        "cat src/*.py",
        # Exact byte patterns the index cannot express.
        "grep -rn '^\\s*$' .",
        # Benign/empty commands.
        "",
        "   ",
        "cd /workspace",
    ],
)
def test_non_locating_commands_pass_through(command: str) -> None:
    assert locating_query(command) is None


# ---------------------------------------------------------------------------
# Performance-based branch
# ---------------------------------------------------------------------------


def test_ready_large_workspace_redirects_to_lexical_hits() -> None:
    manager = _FakeManager(
        status=_status(),
        responses={
            "lexical": _response("create_agent", "lexical", [_hit()]),
        },
    )

    decision = _guard(manager).check('grep -rn "create_agent" src')

    assert decision is not None
    assert decision.mode == "lexical"
    assert decision.results_count == 1
    assert "代码定位守卫" in decision.text
    assert "src/app.py:10-20" in decision.text
    assert "code_search" in decision.text
    assert manager.calls == [("create_agent", "lexical")]


def test_lexical_miss_falls_back_to_hybrid() -> None:
    manager = _FakeManager(
        status=_status(),
        responses={
            "lexical": _response("create_agent", "lexical", []),
            "hybrid": _response("create_agent", "hybrid", [_hit()]),
        },
    )

    decision = _guard(manager).check('grep -rn "create_agent" src')

    assert decision is not None
    assert decision.mode == "hybrid"
    assert manager.calls == [
        ("create_agent", "lexical"),
        ("create_agent", "hybrid"),
    ]


def test_empty_index_results_run_the_original_command() -> None:
    manager = _FakeManager(
        status=_status(),
        responses={},
    )

    assert _guard(manager).check("grep -rn foo .") is None
    assert manager.calls == [("foo", "lexical"), ("foo", "hybrid")]


def test_small_workspace_runs_the_original_command() -> None:
    manager = _FakeManager(
        status=_status(files_total=120),
        responses={"lexical": _response("foo", "lexical", [_hit()])},
    )

    assert _guard(manager).check("grep -rn foo .") is None
    assert manager.calls == []


@pytest.mark.parametrize("state", [IndexState.BUILDING.value, IndexState.ABSENT.value])
def test_unready_index_runs_the_original_command(state: str) -> None:
    manager = _FakeManager(
        status=_status(state=state),
        responses={"lexical": _response("foo", "lexical", [_hit()])},
    )

    assert _guard(manager).check("grep -rn foo .") is None
    assert manager.calls == []


def test_manager_failure_runs_the_original_command() -> None:
    def _boom(_wd: str):
        raise RuntimeError("index unavailable")

    guard = IndexFirstGuard("/workspace", manager_factory=_boom)
    assert guard.check("grep -rn foo .") is None


def test_search_failure_runs_the_original_command() -> None:
    class _BrokenSearch(_FakeManager):
        def search(self, query: str, **kwargs) -> SearchResponse:
            raise RuntimeError("chroma down")

    manager = _BrokenSearch(status=_status(), responses={})
    assert _guard(manager).check("grep -rn foo .") is None


def test_non_locating_command_never_touches_the_index() -> None:
    calls: list[str] = []

    def _factory(working_dir: str):
        calls.append(working_dir)
        raise AssertionError("the index must not be opened for non-locating commands")

    guard = IndexFirstGuard("/workspace", manager_factory=_factory)
    assert guard.check("npm test") is None
    assert calls == []


def test_env_switch_disables_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(GUARD_ENV_VAR, "0")
    manager = _FakeManager(
        status=_status(),
        responses={"lexical": _response("foo", "lexical", [_hit()])},
    )

    assert _guard(manager).check("grep -rn foo .") is None
    assert manager.calls == []


# ---------------------------------------------------------------------------
# Executor wiring
# ---------------------------------------------------------------------------


class _RecordingGuard(IndexFirstGuard):
    """Guard stub that records calls instead of touching an index."""

    def __init__(self, decision):
        super().__init__("/workspace")
        self.decision = decision
        self.calls: list[str] = []

    def check(self, command: str):
        self.calls.append(command)
        return self.decision


def _bare_executor(guard: IndexFirstGuard) -> TerminalExecutor:
    """Executor without a real shell session, for redirect-path assertions."""
    executor = TerminalExecutor.__new__(TerminalExecutor)
    executor._index_guard = guard
    executor._pool = None
    executor._session = None
    return executor


def _decision() -> GuardDecision:
    manager = _FakeManager(
        status=_status(),
        responses={"lexical": _response("foo", "lexical", [_hit()])},
    )
    decision = _guard(manager).check("grep -rn foo .")
    assert decision is not None
    return decision


def test_executor_returns_index_answer_instead_of_running_grep() -> None:
    guard = _RecordingGuard(_decision())
    executor = _bare_executor(guard)

    def _must_not_run(*_args, **_kwargs):
        raise AssertionError("the redirected command must not reach the shell")

    executor._execute_single_session = _must_not_run
    executor._execute_pooled = _must_not_run

    observation = executor(TerminalAction(command="grep -rn foo ."))

    assert isinstance(observation, TerminalObservation)
    assert "代码定位守卫" in observation.text
    assert observation.command == "grep -rn foo ."
    assert guard.calls == ["grep -rn foo ."]


def test_executor_runs_commands_the_guard_passes_through() -> None:
    guard = _RecordingGuard(None)
    executor = _bare_executor(guard)

    def _execute(action: TerminalAction, conversation=None):
        return TerminalObservation.from_text(
            "executed", command=action.command, exit_code=0
        )

    executor._execute_single_session = _execute

    observation = executor(TerminalAction(command="npm test"))

    assert observation.text == "executed"
    assert guard.calls == ["npm test"]


def test_executor_does_not_guard_follow_up_input() -> None:
    guard = _RecordingGuard(_decision())
    executor = _bare_executor(guard)

    def _execute(action: TerminalAction, conversation=None):
        return TerminalObservation.from_text(
            "sent", command=action.command, exit_code=0
        )

    executor._execute_single_session = _execute

    observation = executor(TerminalAction(command="C-c", is_input=True))

    assert observation.text == "sent"
    assert guard.calls == []
