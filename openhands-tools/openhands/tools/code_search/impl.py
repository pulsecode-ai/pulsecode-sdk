"""Executor for the ``code_search`` tool."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from openhands.sdk.logger import get_logger
from openhands.sdk.retrieval.routing import classify_query
from openhands.sdk.retrieval.telemetry import AGENT_TOOL, get_telemetry, now_iso
from openhands.sdk.tool import ToolExecutor
from openhands.tools.code_search.definition import (
    CodeSearchAction,
    CodeSearchObservation,
)


if TYPE_CHECKING:
    from openhands.sdk.conversation import LocalConversation
    from openhands.sdk.retrieval.manager import IndexStatus, SearchResponse


logger = get_logger(__name__)


class IndexManagerLike(Protocol):
    """The subset of ``IndexManager`` used by the tool."""

    def search(
        self,
        query: str,
        *,
        mode: str = "hybrid",
        top_k: int = 10,
        path_filter: str | None = None,
        expand: int = 0,
    ) -> SearchResponse: ...

    def status(self) -> IndexStatus: ...

    def rebuild(self) -> IndexStatus: ...


type ManagerFactory = Callable[[str], IndexManagerLike]


def _open_manager(working_dir: str) -> IndexManagerLike:
    """Open the shared index manager lazily so tool registration stays cheap.

    ``open_shared_manager`` reuses one ``IndexManager`` per project root across
    the agent server, conversation triggers and this tool, so a workspace never
    ends up with several long-lived ``filelist.db`` connections.
    """
    from openhands.sdk.retrieval.manager import open_shared_manager

    return open_shared_manager(working_dir)


class CodeSearchExecutor(ToolExecutor[CodeSearchAction, CodeSearchObservation]):
    """Query the workspace retrieval index for search/status/rebuild."""

    def __init__(
        self,
        working_dir: str | Path | None,
        *,
        manager_factory: ManagerFactory | None = None,
    ) -> None:
        """Initialize the executor.

        Args:
            working_dir: Workspace directory the index belongs to. ``None``
                means no workspace is available and every call reports an error.
            manager_factory: Override for tests; defaults to
                ``open_shared_manager``.
        """
        self.working_dir: Path | None = (
            Path(working_dir).resolve() if working_dir else None
        )
        self._manager_factory = manager_factory or _open_manager
        self._manager: IndexManagerLike | None = None
        self._manager_lock = threading.Lock()

    def _get_manager(self) -> IndexManagerLike:
        """Return the cached manager, opening it on first use."""
        manager = self._manager
        if manager is not None:
            return manager
        with self._manager_lock:
            if self._manager is None:
                assert self.working_dir is not None
                self._manager = self._manager_factory(str(self.working_dir))
            return self._manager

    def __call__(
        self,
        action: CodeSearchAction,
        conversation: LocalConversation | None = None,  # noqa: ARG002
    ) -> CodeSearchObservation:
        started = time.perf_counter()
        started_at = now_iso()
        hits = 0
        search_attempted = False
        search_response: SearchResponse | None = None
        search_error: str | None = None
        resolved_mode: str | None = None
        try:
            if self.working_dir is None:
                return self._error(
                    "code_search 不可用：未提供工作目录"
                    "（workspace.working_dir 缺失）。",
                    action.action,
                )
            if not self.working_dir.is_dir():
                return self._error(
                    f"code_search 不可用：工作目录不存在或不是目录：{self.working_dir}",
                    action.action,
                )

            if action.action == "search":
                if not action.query or not action.query.strip():
                    return self._error("search 需要非空的 query 参数。", action.action)
                search_attempted = True
                resolved_mode = self._resolve_mode(action)
                search_response = self._get_manager().search(
                    action.query,
                    mode=resolved_mode,
                    top_k=action.top_k,
                    path_filter=action.path_filter,
                )
                # graph mode is lexical+graph; an empty lexical set leaves graph
                # no input, so retry all three channels to protect recall.
                if resolved_mode == "graph" and not search_response.results:
                    resolved_mode = "hybrid"
                    search_response = self._get_manager().search(
                        action.query,
                        mode="hybrid",
                        top_k=action.top_k,
                        path_filter=action.path_filter,
                    )
                hits = len(search_response.results)
                text = self._render_search(search_response)
            elif action.action == "rebuild":
                status = self._get_manager().rebuild()
                text = "重建完成。\n" + self._render_status(status)
            else:
                text = self._render_status(self._get_manager().status())

            return CodeSearchObservation.from_text(
                text=text,
                action=action.action,
                results_count=hits,
            )
        except Exception as e:
            search_error = str(e)
            logger.warning("code_search %s failed: %s", action.action, e)
            return self._error(
                f"code_search {action.action} 执行失败：{e}", action.action
            )
        finally:
            took_ms = int((time.perf_counter() - started) * 1000)
            logger.info(
                "code_search action=%s took_ms=%d hits=%d",
                action.action,
                took_ms,
                hits,
            )
            if search_attempted:
                self._record_agent_search(
                    action=action,
                    conversation=conversation,
                    started_at=started_at,
                    took_ms=took_ms,
                    response=search_response,
                    mode=resolved_mode or action.mode,
                    error=search_error,
                    hits=hits,
                )

    @staticmethod
    def _resolve_mode(action: CodeSearchAction) -> str:
        """返回本次检索实际使用的模式。

        工具层强制按查询类型路由：无论模型是否显式传入 ``mode``，一律忽略
        并由分类器决定通道。REST ``/api/retrieval/search`` 与前端手动检索
        不经过这里，仍可显式指定模式。
        """
        return classify_query(action.query or "")

    @staticmethod
    def _error(text: str, action: str) -> CodeSearchObservation:
        return CodeSearchObservation.from_text(
            text=text,
            is_error=True,
            action=action,
        )

    def _record_agent_search(
        self,
        *,
        action: CodeSearchAction,
        conversation: LocalConversation | None,
        started_at: str,
        took_ms: int,
        response: SearchResponse | None,
        mode: str,
        error: str | None,
        hits: int,
    ) -> None:
        """旁路记录一次 agent 主动检索；任何失败只记日志。"""
        try:
            telemetry = get_telemetry()
            if not telemetry.is_recording():
                return
            conversation_id, conversation_title, trigger_id = (
                self._conversation_telemetry(conversation)
            )
            status = None
            try:
                status = self._get_manager().status()
            except Exception as exc:  # noqa: BLE001 - 遥测不得影响检索主流程
                logger.warning(
                    "code_search 遥测获取索引状态失败（已忽略）：error=%s", exc
                )
            top = (
                response.results[0]
                if response is not None and response.results
                else None
            )
            workspaces = (
                status.project_root
                if status is not None
                else (str(self.working_dir) if self.working_dir is not None else None)
            )
            telemetry.record_search(
                category=AGENT_TOOL,
                workspaces=workspaces,
                conversation_id=conversation_id,
                conversation_title=conversation_title,
                trigger_id=trigger_id,
                query=action.query or "",
                mode=mode,
                top_k=action.top_k,
                path_filter=action.path_filter,
                started_at=started_at,
                finished_at=now_iso(),
                took_ms=took_ms,
                lexical_ms=response.lexical_ms if response is not None else 0,
                vector_ms=response.vector_ms if response is not None else 0,
                graph_ms=response.graph_ms if response is not None else 0,
                stale_retries=response.stale_retries if response is not None else 0,
                hits=len(response.results) if response is not None else hits,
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
            logger.warning("code_search 遥测记录失败（已忽略）：error=%s", exc)

    @staticmethod
    def _conversation_telemetry(
        conversation: LocalConversation | None,
    ) -> tuple[str | None, str | None, str | None]:
        """返回 ``(会话 id, 标题, 触发事件 id)``；不可得时返回 ``None``。"""
        if conversation is None:
            return None, None, None
        conversation_id: str | None = None
        event_id: str | None = None
        try:
            conversation_id = str(conversation.id)
        except Exception:  # noqa: BLE001 - 遥测不得影响检索主流程
            conversation_id = None
        try:
            leaf = conversation.state.leaf_event_id
            event_id = str(leaf) if leaf is not None else None
        except Exception:  # noqa: BLE001 - 遥测不得影响检索主流程
            event_id = None
        return conversation_id, None, event_id

    @staticmethod
    def _render_search(response: SearchResponse) -> str:
        lines = [
            f'检索 "{response.query}"：mode={response.mode}，'
            f"命中 {len(response.results)} 条，耗时 {response.took_ms}ms"
        ]
        if response.degraded:
            lines.append(f"降级原因：{response.degraded}")
        if not response.results:
            lines.append("未命中（可尝试 rebuild）")
            return "\n".join(lines)

        for hit in response.results:
            sources = ",".join(hit.sources) if hit.sources else "none"
            lines.append(
                f"{hit.path}:{hit.start_line}-{hit.end_line} "
                f"(score={hit.score:.4f}, sources={sources})"
            )
            if hit.snippet:
                lines.append(hit.snippet)
        return "\n".join(lines)

    @staticmethod
    def _render_status(status: IndexStatus) -> str:
        channels = (
            ", ".join(f"{name}:{state}" for name, state in status.channels.items())
            or "none"
        )
        lines = [
            f"索引状态：state={status.state}",
            f"工作区：{status.workspace}（project_root={status.project_root}）",
            (
                f"文件：files_total={status.files_total} "
                f"files_indexed={status.files_indexed} "
                f"files_pending={status.files_pending} "
                f"files_skipped={status.files_skipped}"
            ),
            f"模式：mode={status.mode} size_bytes={status.size_bytes}",
            (
                f"版本：schema_version={status.schema_version} "
                f"algo_version={status.algo_version}"
            ),
            f"embedding_model={status.embedding_model or 'none'}",
            f"channels={channels}",
            f"gitignore={status.gitignore}",
            f"updated_at={status.updated_at or '（尚无）'}",
            f"head_changed={status.head_changed}",
            f"last_error={status.last_error or 'none'}",
        ]
        return "\n".join(lines)
