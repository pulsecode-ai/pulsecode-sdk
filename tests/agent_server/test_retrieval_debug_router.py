"""检索遥测调试端点测试：直接用 TestClient 打 /api/retrieval/debug。"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.retrieval_debug_router import retrieval_debug_router
from openhands.sdk.retrieval.telemetry import CSV_HEADER, get_telemetry


class FakeConversationService:
    """只为标题回查提供一个稳定的会话对象。"""

    def __init__(self) -> None:
        self.requested: list[UUID] = []

    async def get_conversation(self, conversation_id: UUID) -> SimpleNamespace:
        self.requested.append(conversation_id)
        return SimpleNamespace(title="检索调试会话")


@pytest.fixture
def client() -> Iterator[TestClient]:
    get_telemetry().reset()
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(retrieval_debug_router, prefix="/api")
    app.dependency_overrides[get_conversation_service] = FakeConversationService
    with TestClient(app) as test_client:
        yield test_client
    get_telemetry().reset()


def _parse_csv(text: str) -> list[list[str]]:
    assert text.startswith("\ufeff")
    return list(csv.reader(io.StringIO(text[1:])))


def test_start_status_stop_roundtrip(client: TestClient) -> None:
    started = client.post("/api/retrieval/debug/start")
    assert started.status_code == 200
    body = started.json()
    assert body["state"] == "recording"
    assert body["session_id"]

    status = client.get("/api/retrieval/debug/status")
    assert status.status_code == 200
    assert status.json()["state"] == "recording"
    assert status.json()["remaining_s"] >= 0

    get_telemetry().record_search(
        category="agent_tool", workspaces="/w", query="boost", hits=1
    )

    stopped = client.post("/api/retrieval/debug/stop")
    assert stopped.status_code == 200
    result = stopped.json()
    assert result["state"] == "stopped"
    assert result["record_count"] == 1
    assert result["csv_filename"].endswith("-log.csv")
    rows = _parse_csv(result["csv"])
    assert rows[0] == CSV_HEADER
    assert rows[1][11] == "boost"

    # 停止后回到空闲，状态端点如实返回。
    assert client.get("/api/retrieval/debug/status").json()["state"] == "idle"


def test_start_twice_conflicts(client: TestClient) -> None:
    assert client.post("/api/retrieval/debug/start").status_code == 200
    assert client.post("/api/retrieval/debug/start").status_code == 409


def test_start_accepts_timezone_body(client: TestClient) -> None:
    started = client.post(
        "/api/retrieval/debug/start",
        json={"timezone": "Asia/Shanghai", "utc_offset_minutes": -480},
    )
    assert started.status_code == 200
    body = started.json()
    assert body["started_at"].endswith("+08:00")
    assert body["deadline_at"].endswith("+08:00")


def test_stop_backfills_title_and_labels_index_maintenance(
    client: TestClient,
) -> None:
    conversation_id = "11111111-1111-1111-1111-111111111111"
    client.post("/api/retrieval/debug/start")
    get_telemetry().record_search(
        category="agent_tool",
        workspaces="/w",
        conversation_id=conversation_id,
        conversation_title="旧标题",
    )
    get_telemetry().record_index_maintenance(project_root="/w", took_ms=3)

    stopped = client.post("/api/retrieval/debug/stop")
    assert stopped.status_code == 200
    rows = _parse_csv(stopped.json()["csv"])
    assert rows[1][1] == f"/w | 检索调试会话 | {conversation_id}"
    assert rows[2][1] == "/w | workspace-level | -"
    assert len(rows[0]) == len(CSV_HEADER)


def test_stop_when_idle_conflicts(client: TestClient) -> None:
    assert client.post("/api/retrieval/debug/stop").status_code == 409
