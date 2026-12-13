"""T10: X-Request-ID 贯穿成功/失败响应、日志与错误响应体。

所有 HTTP 接口统一用请求 id 串起「前端操作 -> 路由 -> 日志」：
- 任意路由（成功、404、500）响应头都带 ``X-Request-ID``；
- 未捕获异常的 ``error_id`` 复用请求 id，与响应头一致；
- 请求上下文内的日志输出自动追加 ``[req=<id>]``，上下文外不打噪音；
- CORS 预检与 expose_headers 放行该头，前端 JS 可读；
- 外部传入的 id 原样回显（幂等）。
WebSocket 不受影响（连接由连接 id 单独跟踪）。
"""

import logging
import re

import pytest
from fastapi.testclient import TestClient

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.logging_config import attach_request_id_filter
from openhands.agent_server.middleware import (
    RequestIDLogFilter,
    RequestIDMiddleware,
)
from openhands.sdk.logger import get_logger


class _CaptureHandler(logging.Handler):
    """Root handler collecting records for assertions."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _client(tmp_path) -> TestClient:
    app = create_app(Config(session_api_keys=[]))

    # Representative routes from the conversation / retrieval / index
    # families plus failure paths.
    @app.get("/api/conversations/demo")
    async def conversation_demo():
        return {"family": "conversation"}

    @app.get("/api/retrieval/demo")
    async def retrieval_demo():
        return {"family": "retrieval"}

    @app.get("/api/index/demo")
    async def index_demo():
        return {"family": "index"}

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaboom")

    return TestClient(app, raise_server_exceptions=False)


def test_success_and_failure_responses_carry_request_id(tmp_path):
    client = _client(tmp_path)

    for path in [
        "/server_info",
        "/api/conversations/demo",
        "/api/retrieval/demo",
        "/api/index/demo",
        "/no-such-route",  # 404
        "/boom",  # 500
    ]:
        response = client.get(path)
        request_id = response.headers.get("x-request-id")
        assert request_id, f"{path} ({response.status_code}) missing X-Request-ID"


def test_generated_request_id_is_16_hex_chars(tmp_path):
    response = _client(tmp_path).get("/server_info")
    request_id = response.headers["x-request-id"]
    assert re.fullmatch(r"[0-9a-f]{16}", request_id)


def test_500_error_id_matches_request_header(tmp_path):
    client = _client(tmp_path)
    response = client.get("/boom", headers={"X-Request-ID": "req-500-correlated"})

    assert response.status_code == 500
    assert response.json()["error_id"] == "req-500-correlated"
    assert response.headers["x-request-id"] == "req-500-correlated"


def test_external_request_id_is_echoed(tmp_path):
    response = _client(tmp_path).get(
        "/server_info", headers={"X-Request-ID": "client-supplied-id"}
    )
    assert response.status_code == 200
    assert response.headers["x-request-id"] == "client-supplied-id"


def test_request_context_tags_log_records(tmp_path):
    """请求上下文内的日志输出含 [req=<id>]；上下文外不打噪音。"""
    root = logging.getLogger()
    capture = _CaptureHandler()
    root.addHandler(capture)
    try:
        attach_request_id_filter()

        app = create_app(Config(session_api_keys=[]))

        @app.get("/log-me")
        async def log_me():
            get_logger("openhands.agent_server.test_request_id").info(
                "hello from route"
            )
            return {"ok": True}

        client = TestClient(app)
        client.get("/log-me", headers={"X-Request-ID": "req-42"})

        matched = [
            record.getMessage()
            for record in capture.records
            if "hello from route" in record.getMessage()
        ]
        assert matched, "route log record was not captured"
        assert any("[req=req-42]" in message for message in matched)
    finally:
        root.removeHandler(capture)


def test_generated_id_appears_in_logs_without_explicit_header(tmp_path):
    root = logging.getLogger()
    capture = _CaptureHandler()
    root.addHandler(capture)
    try:
        attach_request_id_filter()

        app = create_app(Config(session_api_keys=[]))

        @app.get("/log-me")
        async def log_me():
            get_logger("openhands.agent_server.test_request_id").info("auto id run")
            return {"ok": True}

        TestClient(app).get("/log-me")
        messages = [record.getMessage() for record in capture.records]
        tagged = [m for m in messages if "auto id run" in m]
        assert tagged, "route log record was not captured"
        # The record flows through every root handler; the tag must be
        # appended exactly once, not once per handler.
        assert all(m.count("[req=") == 1 for m in tagged)
        assert re.search(r"auto id run \[req=[0-9a-f]{16}\]", tagged[0])
    finally:
        root.removeHandler(capture)


def test_filter_is_silent_outside_request_context():
    record = logging.LogRecord(
        name="t",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="msg %s",
        args=("a",),
        exc_info=None,
    )
    assert RequestIDLogFilter().filter(record) is True
    assert record.getMessage() == "msg a"


def test_cors_preflight_with_request_id_header(tmp_path):
    client = _client(tmp_path)
    response = client.options(
        "/server_info",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-request-id,content-type",
        },
    )
    assert response.status_code == 200
    assert response.headers["x-request-id"]
    assert "x-request-id" in response.headers["access-control-allow-headers"]
    assert response.headers["access-control-allow-origin"] == "http://localhost:3000"


def test_response_exposes_request_id_header(tmp_path):
    response = _client(tmp_path).get(
        "/server_info", headers={"Origin": "http://localhost:3000"}
    )
    exposed = response.headers.get("access-control-expose-headers", "")
    assert "x-request-id" in exposed.lower()


@pytest.mark.asyncio
async def test_websocket_scope_passes_through():
    """WS 请求原样透传，不分配请求 id。"""
    seen: list[str] = []

    async def downstream(scope, receive, send):
        seen.append(scope["type"])
        await send({"type": "websocket.accept"})

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        return None

    middleware = RequestIDMiddleware(downstream)
    await middleware(
        {"type": "websocket", "path": "/ws", "headers": [], "query_string": b""},
        receive,
        send,
    )
    assert seen == ["websocket"]


def test_different_requests_get_different_ids(tmp_path):
    client = _client(tmp_path)
    first = client.get("/server_info").headers["x-request-id"]
    second = client.get("/server_info").headers["x-request-id"]
    assert first != second
