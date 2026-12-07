"""检索遥测的调试端点：开始/停止记录并导出 CSV。

三个端点挂在 ``/api/retrieval/debug``（本路由器前缀 ``/retrieval/debug``，
由 ``index_router`` 在 ``/api`` 下挂载）：

- ``POST /start``：开始一段进程级记录；
- ``POST /stop``：停止并直接返回 CSV 文本；
- ``GET /status``：返回状态与剩余时间。

记录器是进程级单例、只存内存；不同后端进程天然隔离。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter
from pydantic import BaseModel

from openhands.sdk.errors import Conflict
from openhands.sdk.retrieval.telemetry import TelemetryConflict, get_telemetry


logger = logging.getLogger(__name__)

retrieval_debug_router = APIRouter(prefix="/retrieval/debug", tags=["Retrieval"])


class StartResponse(BaseModel):
    """``POST /start`` 的响应。"""

    session_id: str
    started_at: str
    deadline_at: str
    max_duration_s: int
    state: str


class StopResponse(BaseModel):
    """``POST /stop`` 的响应；``csv`` 是完整 CSV 文本。"""

    session_id: str
    started_at: str
    stopped_at: str
    state: str
    record_count: int
    csv: str
    csv_filename: str


class StatusResponse(BaseModel):
    """``GET /status`` 的状态快照。"""

    state: str
    session_id: str | None = None
    started_at: str | None = None
    remaining_s: int | None = None
    record_count: int
    max_duration_s: int


def _conflict(exc: TelemetryConflict) -> Conflict:
    return Conflict(
        {
            "code": "RETRIEVAL_TELEMETRY_CONFLICT",
            "message": str(exc),
        }
    )


@retrieval_debug_router.post("/start", response_model=StartResponse)
async def start() -> StartResponse | Conflict:
    """开始记录；已有记录中或未导出的终态会话返回 409。"""
    try:
        return StartResponse(**get_telemetry().start())
    except TelemetryConflict as exc:
        raise _conflict(exc) from exc


@retrieval_debug_router.post("/stop", response_model=StopResponse)
async def stop() -> StopResponse | Conflict:
    """停止记录并导出 CSV；没有记录中的会话时返回 409。"""
    try:
        return StopResponse(**get_telemetry().stop())
    except TelemetryConflict as exc:
        raise _conflict(exc) from exc


@retrieval_debug_router.get("/status", response_model=StatusResponse)
async def status() -> StatusResponse:
    """返回当前状态与剩余秒数。"""
    return StatusResponse(**get_telemetry().status())
