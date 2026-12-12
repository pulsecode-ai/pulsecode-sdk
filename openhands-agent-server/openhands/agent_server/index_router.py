"""检索索引的 REST 端点。

六个 server 级端点挂在 ``/api/retrieval`` 下，另有一个会话级别的检索别名
``/api/conversations/{conversation_id}/retrieval/search``：调用方不必先知道
会话的工作目录，由服务端按会话解析。
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Annotated, Any, TypeVar, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import (
    get_conversation_service,
    get_settings_store,
    get_workspaces_store,
)
from openhands.agent_server.experimental_features import (
    CODE_INDEX,
    feature_enabled_now,
)
from openhands.agent_server.index_service import (
    BUILDING_STATE,
    IndexService,
    SearchMode,
    get_index_service,
)
from openhands.agent_server.persistence import (
    FileSettingsStore,
    FileWorkspacesStore,
    run_store,
)
from openhands.agent_server.retrieval_debug_router import retrieval_debug_router
from openhands.sdk.errors import Invalid, NotFound, OperationFailed
from openhands.sdk.retrieval import IndexStatus, SearchResponse
from openhands.sdk.retrieval.telemetry import USER_SEARCH


logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Awaitable[Any]])

_WORKSPACE_DESCRIPTION = "已登记的工作区 id，或一个存在的绝对目录路径"


class SearchOptions(BaseModel):
    """会话级别名与 server 级检索共享的检索参数。"""

    query: str = Field(default="", max_length=4096, description="检索文本")
    mode: SearchMode = Field(default="hybrid", description="检索通道")
    top_k: int = Field(default=10, ge=1, le=50, description="返回条数上限")
    expand: int = Field(default=0, ge=0, le=0, description="上下文扩展跳数")
    path_filter: str | None = Field(default=None, description="相对路径子串过滤")


class SearchRequest(SearchOptions):
    workspace: str = Field(..., min_length=1, description=_WORKSPACE_DESCRIPTION)


class EnsureRequest(BaseModel):
    workspace: str = Field(..., min_length=1, description=_WORKSPACE_DESCRIPTION)
    force: bool = Field(default=False, description="强制全量重建，忽略增量判定")
    background: bool = Field(
        default=False,
        description="仅在后台触发建索引并立即返回，不等待构建完成",
    )


class EnsureAcceptedResponse(BaseModel):
    """``ensure(background=true)`` 的受理响应。"""

    accepted: bool = True
    state: str = BUILDING_STATE


class ResolveResponse(BaseModel):
    """只读的项目根解析结果，不会打开索引或创建索引目录。"""

    project_root: str
    mode: str
    registered: list[str]
    exists: bool
    is_git: bool


class RebuildRequest(BaseModel):
    workspace: str = Field(..., min_length=1, description=_WORKSPACE_DESCRIPTION)
    cancel_if_running: bool = Field(
        default=False, description="已有重建时先取消再重新开始"
    )


class WorkspaceRequest(BaseModel):
    workspace: str = Field(..., min_length=1, description=_WORKSPACE_DESCRIPTION)


class RebuildResponse(BaseModel):
    accepted: bool
    state: str


class CancelResponse(BaseModel):
    cancelled: bool


class ImpactResponse(BaseModel):
    path: str
    upstream: list[dict[str, Any]] = Field(default_factory=list)
    downstream: list[dict[str, Any]] = Field(default_factory=list)


def _io_error_response(exc: OperationFailed) -> JSONResponse:
    """``INDEX_IO_ERROR`` 的 500 响应。

    服务端对 5xx 的 ``detail`` 默认脱敏，而这个 ``code`` 属于对外契约，
    因此这里直接构造响应，而不是走统一的错误处理器。
    """
    detail: Mapping[str, object]
    if isinstance(exc.detail, Mapping):
        detail = exc.detail
    else:
        detail = {"code": "INDEX_IO_ERROR", "message": str(exc)}
    body = dict(detail)
    return JSONResponse(
        status_code=500,
        content={
            "detail": body,
            "code": str(body.get("code", "INDEX_IO_ERROR")),
            "retryable": False,
            "hint": "report_error",
        },
    )


def _endpoint(name: str) -> Callable[[F], F]:
    """记录 endpoint 与耗时，并把 ``INDEX_IO_ERROR`` 固定为契约化的 500。"""

    def decorate(fn: F) -> F:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            try:
                return await fn(*args, **kwargs)
            except OperationFailed as exc:
                return _io_error_response(exc)
            finally:
                logger.info(
                    "retrieval endpoint=%s took_ms=%d",
                    name,
                    int((time.perf_counter() - started) * 1000),
                )

        return cast(F, wrapper)

    return decorate


async def _resolve_workspace(
    workspace: str, store: FileWorkspacesStore
) -> tuple[str, list[str]]:
    """返回 ``(工作区绝对路径, 已登记项目目录)``；未知标识一律 400。"""

    def read() -> tuple[str, list[str]]:
        persisted = store.load()
        items = (
            [*persisted.workspaces, *persisted.workspace_parents]
            if persisted is not None
            else []
        )
        registered = [item.path for item in items]
        raw = workspace.strip()
        for item in items:
            if item.id == raw:
                return item.path, registered
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute() or not candidate.is_dir():
            raise Invalid(
                {
                    "code": "INVALID_WORKSPACE",
                    "message": f"未知的 workspace 标识或路径：{workspace}",
                }
            )
        return str(candidate.resolve()), registered

    try:
        return await run_store(read)
    except OSError as exc:
        raise OperationFailed(
            {"code": "INDEX_IO_ERROR", "message": "无法读取工作区清单"}
        ) from exc


async def _resolve_workspace_maybe_missing(
    workspace: str, store: FileWorkspacesStore
) -> tuple[str, list[str], bool]:
    """解析 ``(路径, 已登记项目目录, 是否存在)``。

    与 :func:`_resolve_workspace` 的 id / 绝对路径解析一致，但允许绝对路径
    指向尚不存在的目录，供只读 ``resolve`` 端点返回 ``exists=false``。既不是
    已登记 id、也不是绝对路径的输入仍按契约返回 400 ``INVALID_WORKSPACE``。
    """

    def read() -> tuple[str, list[str], bool]:
        persisted = store.load()
        items = (
            [*persisted.workspaces, *persisted.workspace_parents]
            if persisted is not None
            else []
        )
        registered = [item.path for item in items]
        raw = workspace.strip()
        for item in items:
            if item.id == raw:
                path = Path(item.path).expanduser()
                return str(path.resolve()), registered, path.is_dir()
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            raise Invalid(
                {
                    "code": "INVALID_WORKSPACE",
                    "message": f"未知的 workspace 标识或路径：{workspace}",
                }
            )
        return str(candidate.resolve()), registered, candidate.is_dir()

    try:
        return await run_store(read)
    except OSError as exc:
        raise OperationFailed(
            {"code": "INDEX_IO_ERROR", "message": "无法读取工作区清单"}
        ) from exc


def _require_query(query: str) -> None:
    if not query.strip():
        raise Invalid({"code": "EMPTY_QUERY", "message": "query 不能为空"})


async def _require_code_index(settings_store: FileSettingsStore) -> None:
    """404 when the code-index switch is off.

    Debug routes (``/api/retrieval/debug/*``) are deliberately not gated so the
    CSV can still be exported while indexing is disabled.
    """
    if not await feature_enabled_now(CODE_INDEX.key, settings_store):
        raise NotFound({"code": "CODE_INDEX_DISABLED", "message": "代码索引已关闭"})


async def _conversation_workspace(
    conversation_id: UUID, service: ConversationService
) -> tuple[str, str | None]:
    conversation = await service.get_conversation(conversation_id)
    if conversation is None:
        raise NotFound(f"Conversation not found: {conversation_id}")
    working_dir = conversation.workspace.working_dir
    if not working_dir:
        raise NotFound(f"Conversation has no workspace: {conversation_id}")
    return working_dir, conversation.title


retrieval_router = APIRouter(prefix="/retrieval", tags=["Retrieval"])
conversation_retrieval_router = APIRouter(tags=["Retrieval"])
index_router = APIRouter()


@retrieval_router.get("/index/status", response_model=IndexStatus)
@_endpoint("index_status")
async def index_status(
    workspace: Annotated[str, Query(min_length=1, description=_WORKSPACE_DESCRIPTION)],
    service: Annotated[IndexService, Depends(get_index_service)],
    store: Annotated[FileWorkspacesStore, Depends(get_workspaces_store)],
    settings_store: Annotated[FileSettingsStore, Depends(get_settings_store)],
) -> IndexStatus | JSONResponse:
    """返回工作区索引的状态快照。"""
    await _require_code_index(settings_store)
    path, registered = await _resolve_workspace(workspace, store)
    return await service.status(path, registered=registered)


@retrieval_router.get("/index/resolve", response_model=ResolveResponse)
@_endpoint("index_resolve")
async def index_resolve(
    workspace: Annotated[str, Query(min_length=1, description=_WORKSPACE_DESCRIPTION)],
    service: Annotated[IndexService, Depends(get_index_service)],
    store: Annotated[FileWorkspacesStore, Depends(get_workspaces_store)],
    settings_store: Annotated[FileSettingsStore, Depends(get_settings_store)],
) -> ResolveResponse | JSONResponse:
    """只读解析项目根，不打开索引、不创建索引目录、不写 .gitignore。"""
    await _require_code_index(settings_store)
    path, registered, exists = await _resolve_workspace_maybe_missing(workspace, store)
    result = await service.resolve(path, exists=exists, registered=registered)
    return ResolveResponse(**result)


@retrieval_router.post(
    "/index/ensure",
    response_model=IndexStatus | EnsureAcceptedResponse,
)
@_endpoint("index_ensure")
async def index_ensure(
    payload: EnsureRequest,
    service: Annotated[IndexService, Depends(get_index_service)],
    store: Annotated[FileWorkspacesStore, Depends(get_workspaces_store)],
    settings_store: Annotated[FileSettingsStore, Depends(get_settings_store)],
) -> IndexStatus | EnsureAcceptedResponse | JSONResponse:
    """确保索引可用：必要时建立，``force`` 时全量重建。

    ``background=true`` 时只提交后台建索引并立即返回 202 语义的受理响应，
    不阻塞到构建完成；默认（``background=false``）保持原有同步语义。
    """
    await _require_code_index(settings_store)
    path, registered = await _resolve_workspace(payload.workspace, store)
    if payload.background:
        # ensure_background 内部会解析项目根（可能调起 git），放到线程执行避免
        # 阻塞事件循环；它本身立即返回，不会等待索引构建完成。
        await asyncio.to_thread(service.ensure_background, path, registered=registered)
        return EnsureAcceptedResponse(accepted=True, state=BUILDING_STATE)
    return await service.ensure(path, force=payload.force, registered=registered)


@retrieval_router.post("/index/rebuild", response_model=RebuildResponse)
@_endpoint("index_rebuild")
async def index_rebuild(
    payload: RebuildRequest,
    service: Annotated[IndexService, Depends(get_index_service)],
    store: Annotated[FileWorkspacesStore, Depends(get_workspaces_store)],
    settings_store: Annotated[FileSettingsStore, Depends(get_settings_store)],
) -> RebuildResponse | JSONResponse:
    """在后台开始一次全量重建；已有重建时默认返回 409。"""
    await _require_code_index(settings_store)
    path, registered = await _resolve_workspace(payload.workspace, store)
    result = await service.rebuild(
        path,
        cancel_if_running=payload.cancel_if_running,
        registered=registered,
    )
    return RebuildResponse(**result)


@retrieval_router.post("/index/rebuild/cancel", response_model=CancelResponse)
@_endpoint("index_rebuild_cancel")
async def index_rebuild_cancel(
    payload: WorkspaceRequest,
    service: Annotated[IndexService, Depends(get_index_service)],
    store: Annotated[FileWorkspacesStore, Depends(get_workspaces_store)],
    settings_store: Annotated[FileSettingsStore, Depends(get_settings_store)],
) -> CancelResponse | JSONResponse:
    """请求中止进行中的重建。"""
    await _require_code_index(settings_store)
    path, registered = await _resolve_workspace(payload.workspace, store)
    result = await service.cancel_rebuild(path, registered=registered)
    return CancelResponse(**result)


@retrieval_router.post("/search", response_model=SearchResponse)
@_endpoint("search")
async def search(
    payload: SearchRequest,
    service: Annotated[IndexService, Depends(get_index_service)],
    store: Annotated[FileWorkspacesStore, Depends(get_workspaces_store)],
    settings_store: Annotated[FileSettingsStore, Depends(get_settings_store)],
) -> SearchResponse | JSONResponse:
    """在工作区索引上做融合检索。"""
    await _require_code_index(settings_store)
    _require_query(payload.query)
    path, registered = await _resolve_workspace(payload.workspace, store)
    return await service.search(
        path,
        payload.query,
        mode=payload.mode,
        top_k=payload.top_k,
        path_filter=payload.path_filter,
        expand=payload.expand,
        registered=registered,
    )


@retrieval_router.get("/graph/impact", response_model=ImpactResponse)
@_endpoint("graph_impact")
async def graph_impact(
    workspace: Annotated[str, Query(min_length=1, description=_WORKSPACE_DESCRIPTION)],
    path: Annotated[str, Query(min_length=1, description="变更文件的相对路径")],
    service: Annotated[IndexService, Depends(get_index_service)],
    store: Annotated[FileWorkspacesStore, Depends(get_workspaces_store)],
    settings_store: Annotated[FileSettingsStore, Depends(get_settings_store)],
) -> ImpactResponse | JSONResponse:
    """查询一个文件的上下游影响域；管理器未提供该能力时返回 501。"""
    await _require_code_index(settings_store)
    resolved, registered = await _resolve_workspace(workspace, store)
    result = await service.impact(resolved, path, registered=registered)
    return ImpactResponse(**result)


@conversation_retrieval_router.post(
    "/conversations/{conversation_id}/retrieval/search",
    response_model=SearchResponse,
)
@_endpoint("conversation_search")
async def conversation_search(
    conversation_id: UUID,
    payload: SearchOptions,
    service: Annotated[IndexService, Depends(get_index_service)],
    conversations: Annotated[ConversationService, Depends(get_conversation_service)],
    settings_store: Annotated[FileSettingsStore, Depends(get_settings_store)],
) -> SearchResponse | JSONResponse:
    """用会话自己的工作目录做检索，调用方无需传 workspace。"""
    await _require_code_index(settings_store)
    _require_query(payload.query)
    workspace, title = await _conversation_workspace(conversation_id, conversations)
    return await service.search(
        workspace,
        payload.query,
        mode=payload.mode,
        top_k=payload.top_k,
        path_filter=payload.path_filter,
        expand=payload.expand,
        source=USER_SEARCH,
        conversation_id=str(conversation_id),
        conversation_title=title,
    )


index_router.include_router(retrieval_router)
index_router.include_router(conversation_retrieval_router)
index_router.include_router(retrieval_debug_router)
