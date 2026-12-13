"""CORS middleware for the agent server.

``CORSDispatcher`` routes requests to one of two CORS configurations
based on path:

* Workspace cookie endpoints (``/api/auth/workspace-session`` and
  ``/api/conversations/{id}/workspace/*``) — wildcard CORS that echoes
  the request Origin on every response. These are the only routes that
  authenticate via an ambient (cookie) credential.
* Everything else — ``LocalhostCORSMiddleware``, which honors the
  operator's ``allow_cors_origins`` / ``allow_cors_origin_regex`` and always
  allows localhost and ``DOCKER_HOST_ADDR`` (matches OpenHands/OpenHands#4624
  intent).
"""

import contextvars
import logging
import os
import re
import uuid
from urllib.parse import urlparse

from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send


_REQUEST_ID_HEADER = "X-Request-ID"

# Request-scoped id shared by the ASGI middleware, the log filter and the
# uncaught-exception handler. Defaults to None outside an HTTP request.
_request_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)


def get_request_id() -> str | None:
    """Return the request id bound to the current context, if any."""
    return _request_id_ctx.get()


def new_request_id() -> str:
    """Generate a fresh 16-char request id."""
    return uuid.uuid4().hex[:16]


class RequestIDMiddleware:
    """Bind ``X-Request-ID`` to every HTTP request and its context.

    Pure ASGI (not ``BaseHTTPMiddleware``) so streaming responses are not
    buffered. WebSocket scopes pass through untouched: a connection is
    tracked by its own connection id, not a request id.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = Headers(scope=scope).get(_REQUEST_ID_HEADER) or new_request_id()
        token = _request_id_ctx.set(request_id)

        async def send_with_request_id(message: dict[str, object]) -> None:
            if message["type"] == "http.response.start":
                # Mutating the raw header list in place keeps streaming
                # responses intact (no intermediate buffering).
                MutableHeaders(raw=message["headers"])[_REQUEST_ID_HEADER] = request_id
            await send(message)  # type: ignore[arg-type]

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            _request_id_ctx.reset(token)


class RequestIDLogFilter(logging.Filter):
    """Append ``[req=<id>]`` to records emitted inside a request context.

    Reads the request id from the context variable, so no existing logger
    call site needs to change. Outside a request context the record passes
    through untouched (no log noise). Appending to the format string keeps
    ``%``-style ``args`` rendering intact. A record object is shared by
    every handler it reaches, so a per-record guard keeps the tag from
    being appended once per handler.
    """

    _TAGGED_ATTR = "request_id_tagged"

    def filter(self, record: logging.LogRecord) -> bool:
        request_id = _request_id_ctx.get()
        if (
            request_id
            and isinstance(record.msg, str)
            and not getattr(record, self._TAGGED_ATTR, False)
        ):
            record.msg = f"{record.msg} [req={request_id}]"
            setattr(record, self._TAGGED_ATTR, True)
        return True


_WORKSPACE_SESSION_PATH = "/api/auth/workspace-session"
_WORKSPACE_STATIC_RE = re.compile(r"^/api/conversations/[^/]+/workspace(/|$)")


def _is_workspace_cookie_path(path: str) -> bool:
    if path == _WORKSPACE_SESSION_PATH:
        return True
    return bool(_WORKSPACE_STATIC_RE.match(path))


class LocalhostCORSMiddleware(CORSMiddleware):
    """``CORSMiddleware`` that always allows localhost and ``DOCKER_HOST_ADDR``."""

    def __init__(
        self,
        app: ASGIApp,
        allow_origins: list[str],
        allow_origin_regex: str | None = None,
    ) -> None:
        super().__init__(
            app,
            allow_origins=allow_origins,
            allow_origin_regex=allow_origin_regex,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            # Frontend JS can only read response headers the server explicitly
            # exposes; without this the client cannot correlate errors with
            # its own request log.
            expose_headers=[_REQUEST_ID_HEADER],
        )

    def is_allowed_origin(self, origin: str) -> bool:
        if origin:
            hostname = urlparse(origin).hostname or ""
            if hostname in ("localhost", "127.0.0.1"):
                return True
            docker_host_addr = os.environ.get("DOCKER_HOST_ADDR")
            if docker_host_addr and hostname == docker_host_addr:
                return True
        return bool(super().is_allowed_origin(origin))


class CORSDispatcher:
    """Dispatches each request to the workspace or default CORS middleware.

    The workspace branch uses ``allow_origin_regex=r"https?://.+"`` rather
    than ``allow_origins=["*"]`` for two reasons:

    1. Starlette emits a literal ``*`` on simple responses when
       ``allow_all_origins`` is set and the request has no ``Cookie``
       header — which browsers reject together with
       ``Access-Control-Allow-Credentials: true``. The regex path always
       echoes the request Origin (with ``Vary: Origin``).
    2. Anchoring to ``http(s)://`` excludes ``Origin: null`` (sandboxed
       iframes, ``data:`` / ``blob:`` URLs), which have no defined CHIPS
       partition key and are not legitimate clients.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        allow_origins: list[str],
        allow_origin_regex: str | None = None,
    ) -> None:
        self._default_cors = LocalhostCORSMiddleware(
            app,
            allow_origins=list(allow_origins),
            allow_origin_regex=allow_origin_regex,
        )
        self._workspace_cors = CORSMiddleware(
            app,
            allow_origin_regex=r"https?://.+",
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http":
            # Strip FastAPI ``root_path`` so dispatch works behind
            # reverse proxies mounted under a sub-path.
            root_path = scope.get("root_path", "")
            path = scope.get("path", "/")
            route_path = path.removeprefix(root_path) if root_path else path
            if _is_workspace_cookie_path(route_path or "/"):
                await self._workspace_cors(scope, receive, send)
                return
        await self._default_cors(scope, receive, send)
