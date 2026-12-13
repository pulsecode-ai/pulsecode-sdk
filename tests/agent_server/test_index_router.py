"""检索 REST 端点测试：注入 fake service，不打开真实索引。"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.dependencies import (
    get_conversation_service,
    get_settings_store,
    get_workspaces_store,
)
from openhands.agent_server.index_router import index_router
from openhands.agent_server.index_service import get_index_service
from openhands.sdk.errors import Conflict
from openhands.sdk.retrieval import IndexStatus, SearchHit, SearchResponse


BASE_STATUS = IndexStatus(
    workspace="/workspace",
    project_root="/workspace",
    mode="plain",
    state="ready",
    files_total=3,
    files_indexed=3,
    files_pending=0,
    files_skipped=0,
    size_bytes=128,
    schema_version=1,
    algo_version=1,
    embedding_model=None,
    channels={"lexical": "ready", "vector": "disabled", "graph": "ready"},
    gitignore="ok",
    updated_at="2026-01-01T00:00:00+00:00",
    last_error=None,
    head_changed=False,
)

BASE_HIT = SearchHit(
    chunk_id="src/app.py:1-5",
    path="src/app.py",
    start_line=1,
    end_line=5,
    snippet="def main():\n    pass",
    truncated=False,
    sources=["lexical"],
    ranks={"lexical": 1},
    score=0.5,
    symbol="main",
    language="python",
)

BASE_SEARCH = SearchResponse(
    query="main",
    mode="hybrid",
    took_ms=3,
    results=[BASE_HIT],
    degraded=None,
)


class FakeIndexService:
    """记录调用并按需返回预置结果的索引服务。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.rebuilding = False

    async def status(
        self, workspace: str, *, registered: list[str] | None = None
    ) -> IndexStatus:
        self.calls.append(("status", workspace))
        return replace(BASE_STATUS, workspace=workspace)

    async def ensure(
        self,
        workspace: str,
        *,
        force: bool = False,
        registered: list[str] | None = None,
    ) -> IndexStatus:
        self.calls.append(("ensure", {"workspace": workspace, "force": force}))
        return replace(BASE_STATUS, workspace=workspace)

    async def rebuild(
        self,
        workspace: str,
        *,
        cancel_if_running: bool = False,
        registered: list[str] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("rebuild", cancel_if_running))
        if self.rebuilding and not cancel_if_running:
            raise Conflict(
                {"code": "REBUILD_IN_PROGRESS", "message": "该工作区正在重建索引"},
                extra={"retryable": True, "hint": "retry_later"},
                retry_after="5",
            )
        self.rebuilding = True
        return {"accepted": True, "state": "building"}

    async def cancel_rebuild(
        self, workspace: str, *, registered: list[str] | None = None
    ) -> dict[str, bool]:
        self.calls.append(("cancel", workspace))
        self.rebuilding = False
        return {"cancelled": True}

    async def search(
        self,
        workspace: str,
        query: str,
        *,
        mode: str = "hybrid",
        top_k: int = 10,
        path_filter: str | None = None,
        expand: int = 0,
        registered: list[str] | None = None,
        source: str = "api_search",
        conversation_id: str | None = None,
        conversation_title: str | None = None,
    ) -> SearchResponse:
        self.calls.append(("search", {"workspace": workspace, "query": query}))
        return replace(BASE_SEARCH, query=query, mode=mode)

    async def impact(
        self, workspace: str, path: str, *, registered: list[str] | None = None
    ) -> dict[str, Any]:
        self.calls.append(("impact", path))
        return {"path": path, "upstream": [], "downstream": []}

    def ensure_background(
        self, workspace: str, *, registered: list[str] | None = None
    ) -> None:
        self.calls.append(("ensure_background", workspace))

    async def resolve(
        self,
        workspace: str,
        *,
        exists: bool,
        registered: list[str] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("resolve", {"workspace": workspace, "exists": exists}))
        return {
            "project_root": workspace,
            "mode": "plain",
            "registered": list(registered or []),
            "exists": exists,
            "is_git": False,
        }


class FakeWorkspacesStore:
    def load(self) -> None:
        return None


class FakeSettingsStore:
    """只暴露 gate 需要的 ``experimental_features`` 开关读取。"""

    def __init__(self, features: dict[str, bool] | None = None) -> None:
        self._features = dict(features or {})

    def experimental_features(self) -> dict[str, bool]:
        return dict(self._features)


class FakeConversationService:
    def __init__(self, working_dir: str | None) -> None:
        self.working_dir = working_dir

    async def get_conversation(self, conversation_id: UUID) -> Any:
        if self.working_dir is None:
            return None
        return SimpleNamespace(
            workspace=SimpleNamespace(working_dir=self.working_dir),
            title="fake-conversation",
        )


@pytest.fixture
def app() -> FastAPI:
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(index_router, prefix="/api")
    return app


@pytest.fixture
def service() -> FakeIndexService:
    return FakeIndexService()


@pytest.fixture
def client(app: FastAPI, service: FakeIndexService) -> Iterator[TestClient]:
    app.dependency_overrides[get_index_service] = lambda: service
    app.dependency_overrides[get_workspaces_store] = FakeWorkspacesStore
    # 默认开关为空字典：code_index 跟随定义默认（开启），既有用例不受影响。
    app.dependency_overrides[get_settings_store] = lambda: FakeSettingsStore()
    app.dependency_overrides[get_conversation_service] = lambda: (
        FakeConversationService(None)
    )
    with TestClient(app) as test_client:
        yield test_client


def test_index_status_returns_full_snapshot(
    client: TestClient, service: FakeIndexService, tmp_path: Any
) -> None:
    resolved = str(tmp_path.resolve())

    response = client.get(
        "/api/retrieval/index/status", params={"workspace": str(tmp_path)}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["workspace"] == resolved
    assert set(body) == {
        "workspace",
        "project_root",
        "mode",
        "state",
        "files_total",
        "files_indexed",
        "files_pending",
        "files_skipped",
        "size_bytes",
        "schema_version",
        "algo_version",
        "embedding_model",
        "channels",
        "gitignore",
        "updated_at",
        "last_error",
        "head_changed",
        "first_build",
        "building_since",
        "phase",
        "vector_failed_count",
        "vector_retry_attempts",
        "last_vector_error",
    }
    assert body["first_build"] is False
    assert body["building_since"] is None
    assert service.calls == [("status", resolved)]


def test_index_ensure_forwards_force(
    client: TestClient, service: FakeIndexService, tmp_path: Any
) -> None:
    resolved = str(tmp_path.resolve())

    response = client.post(
        "/api/retrieval/index/ensure", json={"workspace": str(tmp_path)}
    )
    assert response.status_code == 200
    assert service.calls[-1] == ("ensure", {"workspace": resolved, "force": False})

    forced = client.post(
        "/api/retrieval/index/ensure",
        json={"workspace": str(tmp_path), "force": True},
    )
    assert forced.status_code == 200
    assert service.calls[-1] == ("ensure", {"workspace": resolved, "force": True})


def test_index_ensure_background_returns_accepted_without_building(
    client: TestClient, service: FakeIndexService, tmp_path: Any
) -> None:
    resolved = str(tmp_path.resolve())

    response = client.post(
        "/api/retrieval/index/ensure",
        json={"workspace": str(tmp_path), "background": True},
    )

    assert response.status_code == 200
    assert response.json() == {"accepted": True, "state": "building"}
    # 后台分支只提交 ensure_background，不再同步调用 ensure。
    assert service.calls == [("ensure_background", resolved)]


def test_index_resolve_reports_existing_and_missing_paths(
    client: TestClient, service: FakeIndexService, tmp_path: Any
) -> None:
    resolved = str(tmp_path.resolve())

    existing = client.get(
        "/api/retrieval/index/resolve", params={"workspace": str(tmp_path)}
    )
    assert existing.status_code == 200
    assert existing.json() == {
        "project_root": resolved,
        "mode": "plain",
        "registered": [],
        "exists": True,
        "is_git": False,
    }

    missing_path = tmp_path / "missing"
    missing = client.get(
        "/api/retrieval/index/resolve", params={"workspace": str(missing_path)}
    )
    assert missing.status_code == 200
    assert missing.json()["exists"] is False

    invalid = client.get(
        "/api/retrieval/index/resolve", params={"workspace": "not-a-workspace"}
    )
    assert invalid.status_code == 400
    assert invalid.json()["detail"]["code"] == "INVALID_WORKSPACE"


def test_index_rebuild_accepted_then_conflict(
    client: TestClient, service: FakeIndexService, tmp_path: Any
) -> None:
    response = client.post(
        "/api/retrieval/index/rebuild", json={"workspace": str(tmp_path)}
    )
    assert response.status_code == 200
    assert response.json() == {"accepted": True, "state": "building"}

    conflict = client.post(
        "/api/retrieval/index/rebuild", json={"workspace": str(tmp_path)}
    )
    assert conflict.status_code == 409
    conflict_body = conflict.json()
    assert conflict_body["detail"]["code"] == "REBUILD_IN_PROGRESS"
    assert conflict_body["retryable"] is True
    assert conflict_body["hint"] == "retry_later"
    assert conflict.headers.get("retry-after") == "5"

    restarted = client.post(
        "/api/retrieval/index/rebuild",
        json={"workspace": str(tmp_path), "cancel_if_running": True},
    )
    assert restarted.status_code == 200
    assert service.calls[-1] == ("rebuild", True)


def test_index_rebuild_cancel(
    client: TestClient, service: FakeIndexService, tmp_path: Any
) -> None:
    response = client.post(
        "/api/retrieval/index/rebuild/cancel", json={"workspace": str(tmp_path)}
    )

    assert response.status_code == 200
    assert response.json() == {"cancelled": True}
    assert service.calls == [("cancel", str(tmp_path.resolve()))]


def test_search_returns_fused_results(
    client: TestClient, service: FakeIndexService, tmp_path: Any
) -> None:
    response = client.post(
        "/api/retrieval/search",
        json={"workspace": str(tmp_path), "query": "main", "top_k": 5},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["query"] == "main"
    assert body["mode"] == "hybrid"
    assert body["results"][0]["path"] == "src/app.py"
    assert body["results"][0]["ranks"] == {"lexical": 1}
    assert service.calls == [
        ("search", {"workspace": str(tmp_path.resolve()), "query": "main"})
    ]


def test_search_rejects_empty_query_and_invalid_workspace(
    client: TestClient, tmp_path: Any
) -> None:
    empty = client.post(
        "/api/retrieval/search",
        json={"workspace": str(tmp_path), "query": "   "},
    )
    assert empty.status_code == 400
    empty_body = empty.json()
    assert empty_body["detail"] == {
        "code": "EMPTY_QUERY",
        "message": "query 不能为空",
    }
    assert empty_body["code"] == "EMPTY_QUERY"
    assert empty_body["retryable"] is False
    assert empty_body["hint"] == "fix_input"

    invalid = client.post(
        "/api/retrieval/search",
        json={"workspace": "not-a-known-workspace", "query": "main"},
    )
    assert invalid.status_code == 400
    assert invalid.json()["detail"]["code"] == "INVALID_WORKSPACE"


def test_conversation_search_alias_uses_workspace_and_404(
    app: FastAPI,
    client: TestClient,
    service: FakeIndexService,
    tmp_path: Any,
) -> None:
    conversation_id = uuid4()
    app.dependency_overrides[get_conversation_service] = lambda: (
        FakeConversationService(str(tmp_path))
    )

    response = client.post(
        f"/api/conversations/{conversation_id}/retrieval/search",
        json={"query": "main"},
    )
    assert response.status_code == 200
    assert response.json()["query"] == "main"
    assert service.calls == [("search", {"workspace": str(tmp_path), "query": "main"})]

    app.dependency_overrides[get_conversation_service] = lambda: (
        FakeConversationService(None)
    )
    missing = client.post(
        f"/api/conversations/{conversation_id}/retrieval/search",
        json={"query": "main"},
    )
    assert missing.status_code == 404
    assert service.calls == [("search", {"workspace": str(tmp_path), "query": "main"})]


def test_index_endpoints_404_when_code_index_disabled_but_debug_ok(
    app: FastAPI,
    client: TestClient,
    service: FakeIndexService,
    tmp_path: Any,
) -> None:
    app.dependency_overrides[get_settings_store] = lambda: FakeSettingsStore(
        {"code_index": False}
    )

    status = client.get(
        "/api/retrieval/index/status", params={"workspace": str(tmp_path)}
    )
    assert status.status_code == 404
    assert status.json()["detail"]["code"] == "CODE_INDEX_DISABLED"

    search = client.post(
        "/api/retrieval/search",
        json={"workspace": str(tmp_path), "query": "main"},
    )
    assert search.status_code == 404

    # 门禁只覆盖索引/检索端点；调试端点仍可用以便导出 CSV。
    debug = client.get("/api/retrieval/debug/status")
    assert debug.status_code == 200

    # 关闭后不落到索引服务。
    assert service.calls == []
