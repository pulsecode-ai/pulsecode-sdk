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
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.sdk.errors import Conflict
from openhands.sdk.retrieval.telemetry import TelemetryConflict, get_telemetry


logger = logging.getLogger(__name__)

retrieval_debug_router = APIRouter(prefix="/retrieval/debug", tags=["Retrieval"])


class StartRequest(BaseModel):
    """``POST /start`` 的可选请求体：浏览器时区。

    ``utc_offset_minutes`` 直接使用浏览器 ``getTimezoneOffset()`` 的返回值，
    该值对 UTC+8 为 ``-480``；时区换算在后端完成。
    """

    timezone: str | None = None
    utc_offset_minutes: int | None = None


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
async def start(payload: StartRequest | None = None) -> StartResponse | Conflict:
    """开始记录；已有记录中或未导出的终态会话返回 409。"""
    timezone = payload.timezone if payload is not None else None
    utc_offset_minutes = payload.utc_offset_minutes if payload is not None else None
    try:
        return StartResponse(
            **get_telemetry().start(
                timezone_name=timezone,
                utc_offset_minutes=utc_offset_minutes,
            )
        )
    except TelemetryConflict as exc:
        raise _conflict(exc) from exc


@retrieval_debug_router.post("/stop", response_model=StopResponse)
async def stop(
    conversations: Annotated[ConversationService, Depends(get_conversation_service)],
) -> StopResponse | Conflict:
    """停止记录并导出 CSV；没有记录中的会话时返回 409。"""
    telemetry = get_telemetry()
    titles: dict[str, str] = {}
    for conversation_id in telemetry.pending_conversation_ids():
        try:
            conversation = await conversations.get_conversation(UUID(conversation_id))
        except Exception as exc:  # noqa: BLE001 - 标题回查失败不得阻断导出
            logger.warning(
                "回查会话标题失败（已忽略）：conversation_id=%s error=%s",
                conversation_id,
                exc,
            )
            continue
        if conversation is not None and conversation.title:
            titles[conversation_id] = conversation.title
    try:
        return StopResponse(**telemetry.stop(conversation_titles=titles))
    except TelemetryConflict as exc:
        raise _conflict(exc) from exc


@retrieval_debug_router.get("/status", response_model=StatusResponse)
async def status() -> StatusResponse:
    """返回当前状态与剩余秒数。"""
    return StatusResponse(**get_telemetry().status())
