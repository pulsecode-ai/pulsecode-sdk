"""检索遥测调试端点测试：直接用 TestClient 打 /api/retrieval/debug。"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.retrieval_debug_router import retrieval_debug_router
from openhands.sdk.retrieval.telemetry import get_telemetry


@pytest.fixture
def client() -> Iterator[TestClient]:
    get_telemetry().reset()
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(retrieval_debug_router, prefix="/api")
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
    assert rows[0][0] == "seq"
    assert rows[1][5] == "boost"

    # 停止后回到空闲，状态端点如实返回。
    assert client.get("/api/retrieval/debug/status").json()["state"] == "idle"


def test_start_twice_conflicts(client: TestClient) -> None:
    assert client.post("/api/retrieval/debug/start").status_code == 200
    assert client.post("/api/retrieval/debug/start").status_code == 409


def test_stop_when_idle_conflicts(client: TestClient) -> None:
    assert client.post("/api/retrieval/debug/stop").status_code == 409
