"""HTTP mapping for the SDK domain errors.

``ERROR_STATUS`` is the only place a domain error category gets an HTTP
status. The exception handler in ``api.py`` resolves raised errors through it,
and routes document their error responses with :func:`error_responses`, which
reads the same table. Routers and services raise ``openhands.sdk.errors``
categories; they never build ``HTTPException`` (a guard test enforces it).
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from fastapi import status

from openhands.sdk.errors import (
    Busy,
    Conflict,
    DomainError,
    ErrorDetail,
    Forbidden,
    Gone,
    Invalid,
    Misdirected,
    NotFound,
    NotSupported,
    OperationFailed,
    RateLimited,
    TooLarge,
    Unauthenticated,
    Unavailable,
    Unprocessable,
    UpstreamFailed,
    UpstreamTimeout,
)


ERROR_STATUS: Mapping[type[DomainError], int] = {
    Invalid: status.HTTP_400_BAD_REQUEST,
    Unauthenticated: status.HTTP_401_UNAUTHORIZED,
    Forbidden: status.HTTP_403_FORBIDDEN,
    NotFound: status.HTTP_404_NOT_FOUND,
    Conflict: status.HTTP_409_CONFLICT,
    Gone: status.HTTP_410_GONE,
    TooLarge: status.HTTP_413_CONTENT_TOO_LARGE,
    Misdirected: status.HTTP_421_MISDIRECTED_REQUEST,
    Unprocessable: status.HTTP_422_UNPROCESSABLE_CONTENT,
    RateLimited: status.HTTP_429_TOO_MANY_REQUESTS,
    OperationFailed: status.HTTP_500_INTERNAL_SERVER_ERROR,
    NotSupported: status.HTTP_501_NOT_IMPLEMENTED,
    UpstreamFailed: status.HTTP_502_BAD_GATEWAY,
    Busy: status.HTTP_503_SERVICE_UNAVAILABLE,
    Unavailable: status.HTTP_503_SERVICE_UNAVAILABLE,
    UpstreamTimeout: status.HTTP_504_GATEWAY_TIMEOUT,
}

# Inverse lookup for errors that arrive carrying a status (a provider error
# with ``status_code``). Where two categories share a status, the first one
# listed in ``ERROR_STATUS`` wins (503 -> Busy).
_CATEGORY_FOR_STATUS: Mapping[int, type[DomainError]] = {
    code: category for category, code in reversed(ERROR_STATUS.items())
}


class ForwardedStatus(DomainError):
    """Relay the status another HTTP server chose (a proxied runtime's reply).

    Only for forwarding: the status is not ours to pick, so it cannot go
    through a category. Everything raised by this server uses a category.
    """

    def __init__(
        self,
        status_code: int,
        detail: ErrorDetail,
        *,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(detail, retry_after=retry_after)
        self.status_code = status_code


class GatewayTimeout(UpstreamTimeout):
    """A gateway timeout whose turn may still run.

    ``retry_safe`` is true only when no user message was saved.
    """

    def __init__(
        self,
        *,
        retry_safe: bool,
        conversation_id: UUID | None = None,
        runtime_timeout: bool = False,
    ) -> None:
        super().__init__(
            "Conversation runtime timed out"
            if runtime_timeout
            else "Agent run timed out"
        )
        self.retry_safe = retry_safe
        self.conversation_id = conversation_id


def _category_status(error_type: type[DomainError]) -> int:
    for cls in error_type.__mro__:
        if cls in ERROR_STATUS:
            return ERROR_STATUS[cls]
    return status.HTTP_500_INTERNAL_SERVER_ERROR


def status_for(exc: DomainError) -> int:
    """The HTTP status for ``exc``: its nearest category in ``ERROR_STATUS``."""
    if isinstance(exc, ForwardedStatus):
        return exc.status_code
    return _category_status(type(exc))


def error_for_status(
    status_code: int, detail: ErrorDetail, *, retry_after: str | None = None
) -> DomainError:
    """Build the category error for a status carried by a lower-level error.

    A status no category maps to is relayed unchanged (``ForwardedStatus``).
    """
    category = _CATEGORY_FOR_STATUS.get(status_code)
    if category is None:
        return ForwardedStatus(status_code, detail, retry_after=retry_after)
    return category(detail, retry_after=retry_after)


def error_responses(
    descriptions: Mapping[type[DomainError], str],
) -> dict[int | str, dict[str, Any]]:
    """``responses=`` for a route, keyed by the statuses in ``ERROR_STATUS``."""
    return {
        _category_status(error_type): {"description": description}
        for error_type, description in descriptions.items()
    }


# Every error body carries three additive top-level fields a client can branch
# on without parsing prose: ``code`` (machine-readable), ``retryable`` (safe to
# retry as-is?) and ``hint`` (a stable key the client localizes into advice).
# ``detail`` keeps its existing shape, so this stays backward compatible. The
# values below are the defaults derived from the HTTP status; a raised category
# may override them through ``DomainError.extra`` (e.g. credential binding emits
# its own ``retryable``).
_STATUS_CODE_NAMES: Mapping[int, str] = {
    status.HTTP_400_BAD_REQUEST: "BAD_REQUEST",
    status.HTTP_401_UNAUTHORIZED: "UNAUTHENTICATED",
    status.HTTP_403_FORBIDDEN: "FORBIDDEN",
    status.HTTP_404_NOT_FOUND: "NOT_FOUND",
    status.HTTP_405_METHOD_NOT_ALLOWED: "METHOD_NOT_ALLOWED",
    status.HTTP_409_CONFLICT: "CONFLICT",
    status.HTTP_410_GONE: "GONE",
    status.HTTP_413_CONTENT_TOO_LARGE: "PAYLOAD_TOO_LARGE",
    status.HTTP_421_MISDIRECTED_REQUEST: "MISDIRECTED_REQUEST",
    status.HTTP_422_UNPROCESSABLE_CONTENT: "UNPROCESSABLE",
    status.HTTP_429_TOO_MANY_REQUESTS: "RATE_LIMITED",
    status.HTTP_500_INTERNAL_SERVER_ERROR: "INTERNAL",
    status.HTTP_501_NOT_IMPLEMENTED: "NOT_IMPLEMENTED",
    status.HTTP_502_BAD_GATEWAY: "UPSTREAM_FAILED",
    status.HTTP_503_SERVICE_UNAVAILABLE: "UNAVAILABLE",
    status.HTTP_504_GATEWAY_TIMEOUT: "UPSTREAM_TIMEOUT",
}

# Statuses where an identical request may succeed later without any change.
_RETRYABLE_STATUSES: frozenset[int] = frozenset(
    {
        status.HTTP_408_REQUEST_TIMEOUT,
        status.HTTP_425_TOO_EARLY,
        status.HTTP_429_TOO_MANY_REQUESTS,
        status.HTTP_502_BAD_GATEWAY,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        status.HTTP_504_GATEWAY_TIMEOUT,
    }
)

# Stable, client-localizable advice keys keyed by status.
_STATUS_HINTS: Mapping[int, str] = {
    status.HTTP_400_BAD_REQUEST: "fix_input",
    status.HTTP_401_UNAUTHORIZED: "reconnect",
    status.HTTP_403_FORBIDDEN: "check_permissions",
    status.HTTP_404_NOT_FOUND: "check_reference",
    status.HTTP_405_METHOD_NOT_ALLOWED: "method_not_allowed",
    status.HTTP_409_CONFLICT: "resolve_conflict",
    status.HTTP_410_GONE: "check_reference",
    status.HTTP_413_CONTENT_TOO_LARGE: "reduce_payload",
    status.HTTP_421_MISDIRECTED_REQUEST: "check_target",
    status.HTTP_422_UNPROCESSABLE_CONTENT: "fix_input",
    status.HTTP_429_TOO_MANY_REQUESTS: "retry_later",
    status.HTTP_500_INTERNAL_SERVER_ERROR: "report_error",
    status.HTTP_501_NOT_IMPLEMENTED: "not_supported",
    status.HTTP_502_BAD_GATEWAY: "retry_later",
    status.HTTP_503_SERVICE_UNAVAILABLE: "retry_later",
    status.HTTP_504_GATEWAY_TIMEOUT: "retry_later",
}


def default_error_code(status_code: int) -> str:
    """The machine-readable code for a bare status, ``"ERROR"`` when unknown."""
    return _STATUS_CODE_NAMES.get(status_code, "ERROR")


def code_from_detail(detail: object, status_code: int) -> str:
    """Prefer a structured ``detail.code``; otherwise derive one from the status."""
    if isinstance(detail, Mapping):
        code = detail.get("code")
        if isinstance(code, str) and code:
            return code
    return default_error_code(status_code)


def is_retryable_status(status_code: int) -> bool:
    """Whether an identical request may succeed later without modification."""
    return status_code in _RETRYABLE_STATUSES


def hint_for_status(status_code: int) -> str | None:
    """A stable advice key for the status, or ``None`` when there is no advice."""
    return _STATUS_HINTS.get(status_code)
