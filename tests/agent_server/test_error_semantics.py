"""Every error body carries the machine-readable trio ``code``/``retryable``/``hint``.

These fields are additive next to ``detail`` so a client can branch on failures
without parsing prose. ``detail`` keeps its existing shape (backward compatible).
"""

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openhands.agent_server.api import _add_exception_handlers
from openhands.agent_server.errors import ERROR_STATUS
from openhands.sdk.errors import (
    Busy,
    Conflict,
    DomainError,
    Invalid,
    NotFound,
    OperationFailed,
    RateLimited,
    Unavailable,
    UpstreamTimeout,
)


def _client(raise_error: BaseException) -> TestClient:
    app = FastAPI()
    _add_exception_handlers(app)

    @app.get("/boom")
    def boom() -> None:
        raise raise_error

    return TestClient(app, raise_server_exceptions=False)


def _body(error: BaseException) -> dict[str, Any]:
    response = _client(error).get("/boom")
    body: dict[str, Any] = response.json()
    return body


@pytest.mark.parametrize("category", list(ERROR_STATUS), ids=lambda c: c.__name__)
def test_every_category_carries_the_machine_readable_trio(
    category: type[DomainError],
) -> None:
    body = _body(category("boom"))
    assert isinstance(body["code"], str) and body["code"]
    assert isinstance(body["retryable"], bool)
    assert isinstance(body["hint"], str) and body["hint"]


@pytest.mark.parametrize(
    "category",
    [Busy, RateLimited, Unavailable, UpstreamTimeout],
    ids=lambda c: c.__name__,
)
def test_retryable_categories_are_flagged_retryable(
    category: type[DomainError],
) -> None:
    assert _body(category("boom"))["retryable"] is True


@pytest.mark.parametrize(
    "category",
    [Invalid, NotFound, Conflict, OperationFailed],
    ids=lambda c: c.__name__,
)
def test_non_retryable_categories_are_not_flagged_retryable(
    category: type[DomainError],
) -> None:
    assert _body(category("boom"))["retryable"] is False


def test_structured_detail_code_is_lifted_to_the_top_level() -> None:
    body = _body(Conflict({"code": "REBUILD_IN_PROGRESS", "message": "busy"}))
    assert body["code"] == "REBUILD_IN_PROGRESS"
    assert body["retryable"] is False
    assert body["hint"] == "resolve_conflict"


def test_hint_is_a_stable_key_for_the_status() -> None:
    assert _body(NotFound("x"))["hint"] == "check_reference"
    assert _body(Busy("x"))["hint"] == "retry_later"


def test_retry_after_header_and_flag_on_rate_limit() -> None:
    response = _client(RateLimited("slow down", retry_after="30")).get("/boom")
    assert response.headers["retry-after"] == "30"
    body: dict[str, Any] = response.json()
    assert body["retryable"] is True
    assert body["code"] == "RATE_LIMITED"


def test_unhandled_exception_is_an_internal_non_retryable_error() -> None:
    app = FastAPI()
    _add_exception_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("kaboom")

    body: dict[str, Any] = (
        TestClient(app, raise_server_exceptions=False).get("/boom").json()
    )
    assert body["detail"] == "Internal Server Error"
    assert body["code"] == "INTERNAL"
    assert body["retryable"] is False
    assert body["hint"] == "report_error"
    assert isinstance(body["error_id"], str) and len(body["error_id"]) == 32
