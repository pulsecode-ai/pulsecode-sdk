"""检索索引的服务器侧封装。

索引的打开、查询与重建都是阻塞调用（文件遍历、SQLite、embedding 请求），
这里统一交给一个两线程的执行器，事件循环只等待结果；同一个项目根只保留
一个 :class:`IndexManager`，避免重复打开同一份索引文件。
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict
from threading import Lock
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    TypeVar,
    runtime_checkable,
)

from openhands.sdk.errors import Conflict, Invalid, NotSupported, OperationFailed
from openhands.sdk.retrieval import (
    IndexManager,
    IndexStatus,
    ProjectRootError,
    SearchResponse,
    resolve_project_root,
)
from openhands.sdk.retrieval.manager import open_shared_manager
from openhands.sdk.retrieval.telemetry import API_SEARCH, get_telemetry, now_iso


if TYPE_CHECKING:
    from openhands.sdk.retrieval import ImpactResult


logger = logging.getLogger(__name__)

T = TypeVar("T")

SearchMode = Literal["hybrid", "lexical", "vector", "graph"]

# 重建被受理后到后台线程真正开始构建之间的状态。
BUILDING_STATE = "building"

_NOT_READY_STATES = frozenset({"absent"})


@runtime_checkable
class _ImpactProvider(Protocol):
    """``IndexManager`` 上可选的影响域查询能力。"""

    def impact(self, path: str) -> ImpactResult: ...


def _project_root_error(exc: ProjectRootError) -> Exception:
    """把 SDK 的项目根错误码映射为 REST 错误类别。"""
    message = str(exc)
    if exc.code == "INVALID_WORKSPACE":
        return Invalid({"code": "INVALID_WORKSPACE", "message": message})
    if exc.code in ("NEEDS_PROJECT_DIR", "BARE_REPO"):
        return Conflict({"code": "NEEDS_PROJECT_DIR", "message": message})
    return OperationFailed({"code": "INDEX_IO_ERROR", "message": "索引目录准备失败"})


def _io_error(exc: BaseException) -> OperationFailed:
    logger.error("索引 I/O 失败：error=%s", exc)
    return OperationFailed({"code": "INDEX_IO_ERROR", "message": "索引读写失败"})


class IndexService:
    """按项目根缓存管理器，并把阻塞的索引操作放到专用线程池。"""

    # 2 个 worker 时一次全量构建就能占死一半执行池，任何撞锁调用都会
    # 让 status/resolve 等只读端点整体排队；8 个 worker 给只读端点留余量。
    def __init__(self, *, max_workers: int = 8) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="retrieval-index"
        )
        self._lock = Lock()
        self._managers: dict[str, IndexManager] = {}
        self._opening: dict[str, Lock] = {}
        self._rebuild_jobs: dict[str, Future[None]] = {}
        self._ready_roots: set[str] = set()
        # 正在进行后台 ensure 的工作区（按规范化路径去重），避免重复添加
        # 同一工作区时提交重复的首次全量构建。
        self._background_ensures: set[str] = set()

    def close(self) -> None:
        """关闭线程池并清空缓存；重复调用安全。

        ``_managers`` 缓存的是 ``open_shared_manager`` 返回的进程级共享实例，
        生命周期由 SDK 的 ``close_shared_managers``（进程退出时 atexit）统一
        管理。这里只丢弃引用，绝不能调用 ``manager.close()``，否则会提前关闭
        会话触发器 / ``code_search`` 工具正在复用的同一实例。
        """
        with self._lock:
            self._managers.clear()
            self._ready_roots.clear()
            self._background_ensures.clear()
        self._executor.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------
    # 对外方法：全部在专用线程池中执行
    # ------------------------------------------------------------------
    async def status(
        self, workspace: str, *, registered: Sequence[str] | None = None
    ) -> IndexStatus:
        return await self._run(lambda: self._status(workspace, registered))

    async def ensure(
        self,
        workspace: str,
        *,
        force: bool = False,
        registered: Sequence[str] | None = None,
    ) -> IndexStatus:
        return await self._run(lambda: self._ensure(workspace, force, registered))

    async def resolve(
        self,
        workspace: str,
        *,
        exists: bool,
        registered: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """只读解析：返回项目根、模式、登记列表与存在性，不打开索引。

        ``exists=False`` 表示路径本身不是现存目录；此时不做
        ``resolve_project_root``（它对缺失路径会拒绝），直接按规范化路径与
        ``plain`` 模式返回。``exists=True`` 时才调用 ``resolve_project_root``。
        """
        return await self._run(lambda: self._resolve(workspace, exists, registered))

    def ensure_background(
        self, workspace: str, *, registered: Sequence[str] | None = None
    ) -> None:
        """在工作区注册后于后台触发一次 ``ensure``。

        立即返回、不等待索引构建；同一工作区已有后台任务在跑时直接跳过。
        ``ensure`` 本身按 manifest 幂等：已 ready 的索引会快速返回，不会重建。
        与 ``rebuild`` 的互斥在后台任务里按项目根判定（见
        :meth:`_run_background_ensure`），避免这里同步解析项目根拖慢响应。
        失败只记录日志，不影响调用方（添加工作区的 HTTP 响应）。
        """
        path = os.path.expanduser(workspace)
        if not os.path.isdir(path):
            logger.warning("跳过首次索引：工作目录不存在：workspace=%s", workspace)
            return
        key = os.path.normcase(os.path.abspath(path))
        with self._lock:
            if key in self._background_ensures:
                return
            self._background_ensures.add(key)
        try:
            future = self._executor.submit(
                self._run_background_ensure, key, workspace, registered
            )
        except RuntimeError:
            with self._lock:
                self._background_ensures.discard(key)
            logger.warning("索引服务已关闭，无法触发首次索引：workspace=%s", workspace)
            return
        future.add_done_callback(
            lambda done, task_key=key: self._forget_background_ensure(task_key, done)
        )

    async def search(
        self,
        workspace: str,
        query: str,
        *,
        mode: SearchMode = "hybrid",
        top_k: int = 10,
        path_filter: str | None = None,
        expand: int = 0,
        registered: Sequence[str] | None = None,
        source: str = API_SEARCH,
        conversation_id: str | None = None,
        conversation_title: str | None = None,
    ) -> SearchResponse:
        return await self._run(
            lambda: self._search(
                workspace,
                query,
                mode=mode,
                top_k=top_k,
                path_filter=path_filter,
                expand=expand,
                registered=registered,
                source=source,
                conversation_id=conversation_id,
                conversation_title=conversation_title,
            )
        )

    async def rebuild(
        self,
        workspace: str,
        *,
        cancel_if_running: bool = False,
        registered: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        return await self._run(
            lambda: self._submit_rebuild(workspace, cancel_if_running, registered)
        )

    async def cancel_rebuild(
        self, workspace: str, *, registered: Sequence[str] | None = None
    ) -> dict[str, bool]:
        return await self._run(lambda: self._cancel_rebuild(workspace, registered))

    async def impact(
        self,
        workspace: str,
        path: str,
        *,
        registered: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        return await self._run(lambda: self._impact(workspace, path, registered))

    # ------------------------------------------------------------------
    # 同步实现（只在执行器线程中运行）
    # ------------------------------------------------------------------
    def _status(self, workspace: str, registered: Sequence[str] | None) -> IndexStatus:
        root, manager = self._manager_for(workspace, registered)
        result = manager.status()
        self._mark_ready(root, result)
        return result

    def _ensure(
        self, workspace: str, force: bool, registered: Sequence[str] | None
    ) -> IndexStatus:
        root, manager = self._manager_for(workspace, registered)
        try:
            result = manager.rebuild() if force else manager.ensure()
        except OSError as exc:
            raise _io_error(exc) from exc
        self._mark_ready(root, result)
        return result

    def _resolve(
        self,
        workspace: str,
        exists: bool,
        registered: Sequence[str] | None,
    ) -> dict[str, Any]:
        """解析项目根；只读，绝不打开索引或创建 ``.pulsecode``。"""
        result: dict[str, Any] = {
            "registered": list(registered or []),
            "exists": exists,
            "is_git": False,
        }
        if not exists:
            result["project_root"] = os.path.abspath(os.path.expanduser(workspace))
            result["mode"] = "plain"
            return result
        try:
            project_root = resolve_project_root(
                workspace, registered_workspaces=registered
            )
        except ProjectRootError as exc:
            raise _project_root_error(exc) from exc
        result["project_root"] = str(project_root.root)
        result["mode"] = project_root.mode
        result["is_git"] = project_root.mode in ("git", "worktree")
        return result

    def _search(
        self,
        workspace: str,
        query: str,
        *,
        mode: SearchMode,
        top_k: int,
        path_filter: str | None,
        expand: int,
        registered: Sequence[str] | None,
        source: str = API_SEARCH,
        conversation_id: str | None = None,
        conversation_title: str | None = None,
    ) -> SearchResponse:
        root, manager = self._manager_for(workspace, registered)
        with self._lock:
            ready = root in self._ready_roots
        if not ready:
            state = manager.status().state
            if state in _NOT_READY_STATES:
                raise Conflict(
                    {
                        "code": "INDEX_NOT_READY",
                        "message": "索引尚未建立，请先调用 ensure",
                    }
                )
            with self._lock:
                self._ready_roots.add(root)
        started_at = now_iso()
        try:
            response = manager.search(
                query,
                mode=mode,
                top_k=top_k,
                path_filter=path_filter,
                expand=expand,
            )
        except OSError as exc:
            self._record_search(
                root,
                manager,
                query=query,
                source=source,
                top_k=top_k,
                conversation_id=conversation_id,
                conversation_title=conversation_title,
                started_at=started_at,
                response=None,
                error=str(exc),
            )
            raise _io_error(exc) from exc
        except Exception as exc:
            self._record_search(
                root,
                manager,
                query=query,
                source=source,
                top_k=top_k,
                conversation_id=conversation_id,
                conversation_title=conversation_title,
                started_at=started_at,
                response=None,
                error=str(exc),
            )
            raise
        self._record_search(
            root,
            manager,
            query=query,
            source=source,
            top_k=top_k,
            conversation_id=conversation_id,
            conversation_title=conversation_title,
            started_at=started_at,
            response=response,
            error=None,
        )
        return response

    def _record_search(
        self,
        root: str,
        manager: IndexManager,
        *,
        query: str,
        source: str,
        top_k: int,
        conversation_id: str | None,
        conversation_title: str | None,
        started_at: str,
        response: SearchResponse | None,
        error: str | None,
    ) -> None:
        """旁路记录一次 REST 检索；任何失败只记日志。"""
        try:
            telemetry = get_telemetry()
            if not telemetry.is_recording():
                return
            status: IndexStatus | None = None
            try:
                status = manager.status()
            except Exception as exc:  # noqa: BLE001 - 遥测不得影响检索主流程
                logger.warning(
                    "检索遥测获取索引状态失败（已忽略）：root=%s error=%s", root, exc
                )
            results = response.results if response is not None else []
            top = results[0] if results else None
            telemetry.record_search(
                category=source,
                workspaces=root,
                conversation_id=conversation_id,
                conversation_title=conversation_title,
                trigger_id=conversation_id,
                query=response.query if response is not None else query,
                mode=response.mode if response is not None else "",
                top_k=top_k,
                started_at=started_at,
                finished_at=now_iso(),
                took_ms=response.took_ms if response is not None else 0,
                lexical_ms=response.lexical_ms if response is not None else 0,
                vector_ms=response.vector_ms if response is not None else 0,
                graph_ms=response.graph_ms if response is not None else 0,
                stale_retries=response.stale_retries if response is not None else 0,
                hits=len(results),
                top_score=top.score if top is not None else None,
                top_path=top.path if top is not None else None,
                degraded=response.degraded if response is not None else None,
                index_state=status.state if status is not None else None,
                files_indexed=status.files_indexed if status is not None else None,
                files_total=status.files_total if status is not None else None,
                channels=status.channels if status is not None else None,
                embedding_model=status.embedding_model if status is not None else None,
                error=error,
            )
        except Exception as exc:  # noqa: BLE001 - 遥测不得影响检索主流程
            logger.warning("检索遥测记录失败（已忽略）：root=%s error=%s", root, exc)

    def _submit_rebuild(
        self,
        workspace: str,
        cancel_if_running: bool,
        registered: Sequence[str] | None,
    ) -> dict[str, Any]:
        root, manager = self._manager_for(workspace, registered)
        with self._lock:
            previous = self._rebuild_jobs.get(root)
        if previous is not None and not previous.done():
            if not cancel_if_running:
                raise Conflict(
                    {
                        "code": "REBUILD_IN_PROGRESS",
                        "message": "该工作区正在重建索引",
                    },
                    extra={"retryable": True, "hint": "retry_later"},
                    retry_after="5",
                )
            manager.cancel()
        future: Future[None] = self._executor.submit(
            self._run_rebuild, root, manager, previous
        )
        with self._lock:
            self._rebuild_jobs[root] = future
            self._ready_roots.discard(root)
        future.add_done_callback(
            lambda done, root=root: self._forget_rebuild(root, done)
        )
        return {"accepted": True, "state": BUILDING_STATE}

    def _cancel_rebuild(
        self, workspace: str, registered: Sequence[str] | None
    ) -> dict[str, bool]:
        root, manager = self._manager_for(workspace, registered)
        with self._lock:
            job = self._rebuild_jobs.get(root)
        cancelled = manager.cancel()
        if not cancelled and job is not None:
            cancelled = job.cancel()
        return {"cancelled": cancelled}

    def _impact(
        self, workspace: str, path: str, registered: Sequence[str] | None
    ) -> dict[str, Any]:
        _, manager = self._manager_for(workspace, registered)
        # 影响域查询是可选能力：管理器未提供时如实返回 501。
        if not isinstance(manager, _ImpactProvider):
            raise NotSupported(
                {
                    "code": "IMPACT_UNSUPPORTED",
                    "message": "当前索引实现不支持影响域查询",
                }
            )
        result = manager.impact(path)
        return {
            "path": result.changed,
            "upstream": [asdict(item) for item in result.upstream],
            "downstream": [asdict(item) for item in result.downstream],
        }

    # ------------------------------------------------------------------
    # 管理器缓存与线程池
    # ------------------------------------------------------------------
    async def _run(self, call: Callable[[], T]) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, call)

    def _resolve_root(self, workspace: str, registered: Sequence[str] | None) -> str:
        try:
            project_root = resolve_project_root(
                workspace, registered_workspaces=registered
            )
        except ProjectRootError as exc:
            raise _project_root_error(exc) from exc
        return str(project_root.root)

    def _manager_for(
        self, workspace: str, registered: Sequence[str] | None
    ) -> tuple[str, IndexManager]:
        root = self._resolve_root(workspace, registered)
        with self._lock:
            manager = self._managers.get(root)
            if manager is not None:
                return root, manager
            opening = self._opening.get(root)
            if opening is None:
                opening = Lock()
                self._opening[root] = opening
        try:
            with opening:
                with self._lock:
                    manager = self._managers.get(root)
                if manager is None:
                    manager = self._open_manager(workspace, registered)
                    with self._lock:
                        self._managers[root] = manager
        finally:
            with self._lock:
                if self._opening.get(root) is opening:
                    del self._opening[root]
        return root, manager

    def _open_manager(
        self, workspace: str, registered: Sequence[str] | None
    ) -> IndexManager:
        """通过 SDK 的进程级共享缓存打开管理器。

        同一项目根在 REST 索引服务、会话触发器与 ``code_search`` 工具之间
        复用同一个 ``IndexManager``，避免每个持有者各开一套 ``filelist.db``
        常开连接（Windows 下会导致 rebuild 改名失败）。
        """
        try:
            try:
                return open_shared_manager(workspace, registered_workspaces=registered)
            except TypeError:
                # T35 合入前 SDK 的 open_shared_manager 还没有
                # registered_workspaces 参数；兼容旧签名以便先落地本改动。
                return open_shared_manager(workspace)
        except ProjectRootError as exc:
            raise _project_root_error(exc) from exc
        except OSError as exc:
            raise _io_error(exc) from exc

    def _mark_ready(self, root: str, status: IndexStatus) -> None:
        with self._lock:
            if status.state in _NOT_READY_STATES:
                self._ready_roots.discard(root)
            else:
                self._ready_roots.add(root)

    def _run_rebuild(
        self,
        root: str,
        manager: IndexManager,
        previous: Future[None] | None,
    ) -> None:
        if previous is not None:
            try:
                previous.result()
            except Exception as exc:  # noqa: BLE001 - 上一次的失败不影响本次
                logger.warning("前一次索引重建失败：root=%s error=%s", root, exc)
        try:
            status = manager.rebuild()
        except Exception:  # noqa: BLE001 - 后台任务不能把异常留给线程池
            logger.exception("后台索引重建失败：root=%s", root)
            return
        self._mark_ready(root, status)

    def _forget_rebuild(self, root: str, future: Future[None]) -> None:
        with self._lock:
            if self._rebuild_jobs.get(root) is future:
                del self._rebuild_jobs[root]

    def _run_background_ensure(
        self,
        key: str,
        workspace: str,
        registered: Sequence[str] | None,
    ) -> None:
        """后台执行一次 ensure；异常只记录，绝不回抛给调用方。"""
        try:
            root, manager = self._manager_for(workspace, registered)
            with self._lock:
                rebuild = self._rebuild_jobs.get(root)
                rebuilding = rebuild is not None and not rebuild.done()
            if rebuilding:
                # 重建完成后索引即为 ready，无需再跑一次 ensure。
                logger.info("跳过首次索引：该工作区正在重建：root=%s", root)
                return
            status = manager.ensure()
            self._mark_ready(root, status)
            logger.info(
                "工作区首次索引完成：root=%s state=%s files_indexed=%d",
                root,
                status.state,
                status.files_indexed,
            )
        except Exception:  # noqa: BLE001 - 后台任务失败不得影响 add 响应
            logger.exception("工作区首次索引失败：workspace=%s", workspace)
        finally:
            with self._lock:
                self._background_ensures.discard(key)

    def _forget_background_ensure(self, key: str, _future: Future[None]) -> None:
        with self._lock:
            self._background_ensures.discard(key)


_service: IndexService | None = None
_service_lock = Lock()


def get_index_service() -> IndexService:
    """进程级索引服务，首次请求时创建。"""
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = IndexService()
    return _service
