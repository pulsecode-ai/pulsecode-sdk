"""检索遥测：进程级单例采集检索时机与性能指标，并导出 CSV。

开发者调试页在打开记录后，所有检索旁路都会把一次检索的时机与性能指标
投到这里的进程级单例。遥测是只读旁路：状态机、上限判定、CSV 序列化中
的任何异常都只记日志，绝不向检索主流程抛出。

状态机::

    idle → recording → (stopped | expired) → idle

- ``recording`` 由 ``start()`` 进入，最长 ``MAX_DURATION_SECONDS``；
- 到点后由后端判定为 ``expired``，停止追加但保留已采数据；
- ``stop()`` 导出 CSV 后清空缓冲并回到 ``idle``。
"""

from __future__ import annotations

import csv
import io
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


logger = logging.getLogger(__name__)


MAX_DURATION_SECONDS = 600
MAX_RECORDS = 5000

STATE_IDLE = "idle"
STATE_RECORDING = "recording"
STATE_STOPPED = "stopped"
STATE_EXPIRED = "expired"

AGENT_TOOL = "agent_tool"
USER_SEARCH = "user_search"
API_SEARCH = "api_search"
INDEX_MAINTENANCE = "index_maintenance"

# Public spans recorded for every conversation, whether or not the code index
# is on. Retrieval-specific categories stay only when code indexing runs.
THINKING = "thinking"
TOOL = "tool"
SUMMARY = "summary"

_PUBLIC_SPAN_CATEGORIES: frozenset[str] = frozenset({THINKING, TOOL, SUMMARY})

# Three leading columns, then common columns shared by every row, then columns
# that only a retrieval / index-maintenance row fills. The layout is fixed so a
# CSV taken with the code index on and one taken with it off are comparable.
CSV_HEADER = [
    "seq",
    "workspace_conversation_title_conversation_id",
    "category_trigger_id",
    "started_at",
    "finished_at",
    "duration_ms",
    "step_index",
    "tool",
    "kind",
    "target",
    "status",
    "result_size",
    "query",
    "mode",
    "top_k",
    "path_filter",
    "lexical_ms",
    "vector_ms",
    "graph_ms",
    "overhead_ms",
    "stale_retries",
    "hits",
    "top_score",
    "top_path",
    "index_state",
    "files_indexed",
    "files_total",
    "channels",
    "embedding_model",
    "error",
]

# Count of the retrieval-only columns after the common block.
_RETRIEVAL_COLUMNS = 18

_THINKING_CONTEXT: ContextVar[tuple[str | None, str | None, int | None] | None] = (
    ContextVar("retrieval_thinking_context", default=None)
)


@contextmanager
def thinking_context(
    conversation_id: str | None,
    workspace: str | None,
    step_index: int | None,
) -> Iterator[None]:
    """Expose the current conversation to LLM call-sites for thinking spans."""
    token: Token = _THINKING_CONTEXT.set((conversation_id, workspace, step_index))
    try:
        yield
    finally:
        _THINKING_CONTEXT.reset(token)


def current_thinking_context() -> tuple[str | None, str | None, int | None]:
    return _THINKING_CONTEXT.get() or (None, None, None)


class TelemetryConflict(Exception):
    """``start`` / ``stop`` 与当前状态冲突（由路由层翻译为 409）。"""


@dataclass(frozen=True)
class TelemetryRecord:
    """一次检索或索引维护的遥测记录。"""

    workspaces: str | None
    conversation_title: str | None
    conversation_id: str | None
    category: str
    trigger_id: str | None
    started_at: str
    finished_at: str
    query: str = ""
    mode: str = ""
    top_k: int | None = None
    path_filter: str | None = None
    took_ms: int = 0
    step_index: int | None = None
    tool: str | None = None
    kind: str = ""
    target: str | None = None
    status: str = ""
    result_size: int | None = None
    lexical_ms: int = 0
    vector_ms: int = 0
    graph_ms: int = 0
    stale_retries: int = 0
    hits: int = 0
    top_score: float | None = None
    top_path: str | None = None
    degraded: str | None = None
    index_state: str | None = None
    files_indexed: int | None = None
    files_total: int | None = None
    channels: str | None = None
    embedding_model: str | None = None
    error: str | None = None


@dataclass
class _Session:
    """一次记录会话的内存缓冲。"""

    session_id: str
    started_at: datetime
    started_monotonic: float
    max_duration_s: int
    tz: tzinfo
    tz_label: str
    records: list[TelemetryRecord] = field(default_factory=list)
    truncated: bool = False

    @property
    def deadline_monotonic(self) -> float:
        return self.started_monotonic + self.max_duration_s

    @property
    def deadline_at(self) -> datetime:
        return self.started_at + timedelta(seconds=self.max_duration_s)


def now_iso() -> str:
    """UTC ISO-8601 时间戳。"""
    return datetime.now(tz=UTC).isoformat()


def _offset_label(tz: tzinfo) -> str:
    """把时区渲染为 ``UTC+08:00`` 形式。"""
    offset = datetime.now(tz=tz).utcoffset() or timedelta(0)
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _resolve_timezone(
    tz_name: str | None, utc_offset_minutes: int | None
) -> tuple[tzinfo, str]:
    """解析会话时区；IANA 名不可用时回退到偏移或服务器本地时区。

    浏览器 ``getTimezoneOffset()`` 对 UTC+8 返回 ``-480``，与 ``timezone()``
    的符号相反，因此这里对偏移取负。Windows 可能缺少 IANA 时区库，
    ``ZoneInfo`` 会抛 ``ZoneInfoNotFoundError``，此时继续尝试偏移回退。
    """
    if tz_name:
        try:
            return ZoneInfo(tz_name), tz_name
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            logger.warning(
                "无法解析时区名（回退到偏移或本地时区）：timezone=%s error=%s",
                tz_name,
                exc,
            )
    if utc_offset_minutes is not None:
        try:
            zone = timezone(timedelta(minutes=-utc_offset_minutes))
            return zone, _offset_label(zone)
        except ValueError as exc:
            logger.warning(
                "无法解析 UTC 偏移（回退到本地时区）：offset_minutes=%s error=%s",
                utc_offset_minutes,
                exc,
            )
    local = datetime.now().astimezone().tzinfo or UTC
    return local, _offset_label(local)


def _monotonic_now() -> float:
    return time.monotonic()


def _text(value: Any, missing: str = "") -> str:
    if value is None:
        return missing
    text = str(value).strip()
    return text or missing


def _optional(value: Any) -> str:
    return "" if value is None else str(value)


def _format_score(value: float | None) -> str:
    return "" if value is None else f"{value:.4f}"


def _format_channels(channels: Any) -> str:
    """把 ``{通道: 状态}`` 渲染为 ``channel:state,...``。"""
    if not channels:
        return ""
    if isinstance(channels, str):
        return channels
    try:
        items = sorted(channels.items())
    except Exception:  # noqa: BLE001 - 遥测不得因脏数据中断
        return str(channels)
    return ",".join(f"{key}:{value}" for key, value in items)


def _filename_for(started_at: datetime, tz: tzinfo) -> str:
    local = started_at.astimezone(tz)
    return f"pulsecode-{local:%Y%m%d-%H%M%S}-log.csv"


def _fmt_local_time(value: str, tz: tzinfo) -> str:
    """把内部 UTC 时间戳转成会话时区；解析失败时原样返回。"""
    try:
        return datetime.fromisoformat(value).astimezone(tz).isoformat()
    except (TypeError, ValueError):
        return value


def _fmt_duration(value: int, participated: bool) -> str:
    """未参与本次检索的通道留空；不足 1 毫秒用中文表达。"""
    if not participated:
        return ""
    if value < 1:
        return "小于1毫秒"
    return str(value)


def _overhead_ms(record: TelemetryRecord) -> int:
    return max(
        0,
        record.took_ms - (record.lexical_ms + record.vector_ms + record.graph_ms),
    )


def _title_cells(
    record: TelemetryRecord, titles: dict[str, str]
) -> tuple[str, str, str]:
    if record.category == INDEX_MAINTENANCE:
        return _text(record.workspaces, "-"), "workspace-level", "-"
    title = titles.get(record.conversation_id) if record.conversation_id else None
    return (
        _text(record.workspaces, "-"),
        _text(title or record.conversation_title, "-"),
        _text(record.conversation_id, "-"),
    )


def _error_cell(record: TelemetryRecord) -> str:
    """把降级原因并入 ``error`` 列，避免单独占列。"""
    degraded = _text(record.degraded)
    error = _text(record.error)
    if degraded and error:
        return f"degraded: {degraded}; {error}"
    if degraded:
        return f"degraded: {degraded}"
    return error


def _status_cell(record: TelemetryRecord) -> str:
    """Explicit status, else derived from the error/degraded signal."""
    if record.status:
        return record.status
    if record.error or record.degraded:
        return "error"
    return "ok"


def _row(
    seq: int,
    record: TelemetryRecord,
    tz: tzinfo,
    titles: dict[str, str],
) -> list[str]:
    workspaces = " | ".join(_title_cells(record, titles))
    category_trigger = " - ".join(
        [_text(record.category, "-"), _text(record.trigger_id, "-")]
    )
    is_public_span = record.category in _PUBLIC_SPAN_CATEGORIES
    # 索引维护不属于任何召回通道，CSV 里用 ``index`` 明确标识；thinking/tool
    # 是公共 span，不属于任何检索模式，mode 留空。
    if is_public_span:
        mode_cell = ""
    elif record.category == INDEX_MAINTENANCE:
        mode_cell = "index"
    else:
        mode_cell = record.mode
    mode = (mode_cell or "").strip().lower()
    lexical_participated = not is_public_span and mode in {
        "hybrid",
        "lexical",
        "graph",
    }
    vector_participated = not is_public_span and mode in {"hybrid", "vector"}
    graph_participated = not is_public_span and mode in {"hybrid", "graph"}
    row = [
        str(seq),
        workspaces,
        category_trigger,
        _fmt_local_time(record.started_at, tz),
        _fmt_local_time(record.finished_at, tz),
        _fmt_duration(record.took_ms, True),
        _optional(record.step_index),
        _text(record.tool),
        _text(record.kind),
        _text(record.target),
        _status_cell(record),
        _optional(record.result_size),
    ]
    if is_public_span:
        # Public spans have no retrieval metrics; keep the columns, leave empty.
        row.extend([""] * _RETRIEVAL_COLUMNS)
        return row
    row.extend(
        [
            record.query,
            mode_cell,
            _optional(record.top_k),
            _optional(record.path_filter),
            _fmt_duration(record.lexical_ms, lexical_participated),
            _fmt_duration(record.vector_ms, vector_participated),
            _fmt_duration(record.graph_ms, graph_participated),
            _fmt_duration(_overhead_ms(record), True),
            str(record.stale_retries),
            str(record.hits),
            _format_score(record.top_score),
            _optional(record.top_path),
            _optional(record.index_state),
            _optional(record.files_indexed),
            _optional(record.files_total),
            _optional(record.channels),
            _optional(record.embedding_model),
            _error_cell(record),
        ]
    )
    return row


def _summary_records(session: _Session) -> list[TelemetryRecord]:
    """One row per public metric total, appended at export for A/B comparison."""
    totals = {"thinking": 0, "lookup": 0, "read": 0, "write": 0}
    counts = dict.fromkeys(totals, 0)
    for record in session.records:
        if record.category == THINKING:
            totals["thinking"] += record.took_ms
            counts["thinking"] += 1
        elif record.category == TOOL and record.kind in totals:
            totals[record.kind] += record.took_ms
            counts[record.kind] += 1
    started = session.started_at.isoformat()
    finished = datetime.now(tz=session.tz).isoformat()
    return [
        TelemetryRecord(
            workspaces=None,
            conversation_title=None,
            conversation_id=None,
            category=SUMMARY,
            trigger_id=None,
            started_at=started,
            finished_at=finished,
            took_ms=totals[key],
            tool="summary",
            kind=key,
            target=f"{key}_total_ms",
            status="ok",
            result_size=counts[key],
        )
        for key in ("thinking", "lookup", "read", "write")
    ]


def _render_csv(session: _Session, titles: dict[str, str] | None = None) -> str:
    """把会话内的记录渲染为 UTF-8(BOM) CSV；额度和转义交给 csv 模块。"""
    resolved_titles = titles or {}
    buffer = io.StringIO()
    writer = csv.writer(buffer, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    writer.writerow(CSV_HEADER)
    for seq, record in enumerate(session.records, start=1):
        writer.writerow(_row(seq, record, session.tz, resolved_titles))
    summary = _summary_records(session)
    for seq, record in enumerate(summary, start=len(session.records) + 1):
        writer.writerow(_row(seq, record, session.tz, resolved_titles))
    if session.truncated:
        note = [
            "",
            f"truncated: record limit {MAX_RECORDS} reached; "
            "additional records dropped",
        ]
        note.extend([""] * (len(CSV_HEADER) - len(note)))
        writer.writerow(note)
    # 以 U+FEFF 作为 BOM；csv 模块只负责正文的行转义。
    return "\ufeff" + buffer.getvalue()


class RetrievalTelemetry:
    """进程级检索遥测记录器（线程安全的单例）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = STATE_IDLE
        self._session: _Session | None = None

    # ------------------------------------------------------------------
    # 状态机
    # ------------------------------------------------------------------
    def start(
        self,
        *,
        timezone_name: str | None = None,
        utc_offset_minutes: int | None = None,
    ) -> dict[str, Any]:
        """开始记录；已有记录中或未导出的终态会话时抛 ``TelemetryConflict``。"""
        with self._lock:
            self._refresh_expiry_locked()
            if self._state == STATE_RECORDING:
                raise TelemetryConflict("已有记录中的会话，请先停止记录")
            if self._state in (STATE_STOPPED, STATE_EXPIRED):
                raise TelemetryConflict("上一段记录尚未导出，请先停止并导出 CSV")
            tz, tz_label = _resolve_timezone(timezone_name, utc_offset_minutes)
            started_at = datetime.now(tz=tz)
            session = _Session(
                session_id=str(uuid.uuid4()),
                started_at=started_at,
                started_monotonic=_monotonic_now(),
                max_duration_s=MAX_DURATION_SECONDS,
                tz=tz,
                tz_label=tz_label,
            )
            self._session = session
            self._state = STATE_RECORDING
            return {
                "session_id": session.session_id,
                "started_at": started_at.isoformat(),
                "deadline_at": session.deadline_at.isoformat(),
                "max_duration_s": session.max_duration_s,
                "state": STATE_RECORDING,
            }

    def stop(
        self, *, conversation_titles: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """停止记录并导出 CSV；空闲或尚未开始时抛 ``TelemetryConflict``。"""
        with self._lock:
            if self._session is None or self._state == STATE_IDLE:
                raise TelemetryConflict("当前没有记录中的会话")
            self._refresh_expiry_locked()
            session = self._session
            terminal = STATE_EXPIRED if self._state == STATE_EXPIRED else STATE_STOPPED
            stopped_at = datetime.now(tz=session.tz)
            csv_text = _render_csv(session, conversation_titles)
            result = {
                "session_id": session.session_id,
                "started_at": session.started_at.astimezone(session.tz).isoformat(),
                "stopped_at": stopped_at.isoformat(),
                "state": terminal,
                "record_count": len(session.records),
                "csv": csv_text,
                "csv_filename": _filename_for(session.started_at, session.tz),
            }
            self._session = None
            self._state = STATE_IDLE
            return result

    def status(self) -> dict[str, Any]:
        """返回当前状态快照；到点时会先惰性切换为 ``expired``。"""
        with self._lock:
            self._refresh_expiry_locked()
            session = self._session
            result: dict[str, Any] = {
                "state": self._state,
                "record_count": len(session.records) if session is not None else 0,
                "max_duration_s": (
                    session.max_duration_s
                    if session is not None
                    else MAX_DURATION_SECONDS
                ),
            }
            if session is not None:
                result["session_id"] = session.session_id
                result["started_at"] = session.started_at.astimezone(
                    session.tz
                ).isoformat()
                if self._state == STATE_RECORDING:
                    remaining = session.deadline_monotonic - _monotonic_now()
                    result["remaining_s"] = max(0, int(remaining))
            return result

    def pending_conversation_ids(self) -> set[str]:
        """返回当前记录会话中出现过的非空会话 id，供停止时回查标题。"""
        with self._lock:
            self._refresh_expiry_locked()
            if self._session is None:
                return set()
            return {
                record.conversation_id
                for record in self._session.records
                if record.conversation_id
            }

    def is_recording(self) -> bool:
        """是否正在记录；顺带完成到点判定，调用方用它在展开昂贵采集前短路。"""
        with self._lock:
            self._refresh_expiry_locked()
            return self._state == STATE_RECORDING

    def reset(self) -> None:
        """清空状态与缓冲，供测试或进程内重新初始化使用。"""
        with self._lock:
            self._state = STATE_IDLE
            self._session = None

    # ------------------------------------------------------------------
    # 采集入口（全部吞异常，绝不向检索主流程抛出）
    # ------------------------------------------------------------------
    def record(self, record: TelemetryRecord) -> bool:
        """追加一条记录；未记录、已到点或已满额时返回 ``False``。"""
        try:
            with self._lock:
                if self._state != STATE_RECORDING or self._session is None:
                    return False
                self._refresh_expiry_locked()
                if self._state != STATE_RECORDING or self._session is None:
                    return False
                session = self._session
                if len(session.records) >= MAX_RECORDS:
                    session.truncated = True
                    return False
                session.records.append(record)
                return True
        except Exception as exc:  # noqa: BLE001 - 遥测失败不得影响主流程
            logger.warning("检索遥测记录失败（已忽略）：error=%s", exc)
            return False

    def record_search(
        self,
        *,
        category: str,
        workspaces: str | None,
        conversation_id: str | None = None,
        conversation_title: str | None = None,
        trigger_id: str | None = None,
        query: str = "",
        mode: str = "",
        top_k: int | None = None,
        path_filter: str | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
        took_ms: int = 0,
        lexical_ms: int = 0,
        vector_ms: int = 0,
        graph_ms: int = 0,
        stale_retries: int = 0,
        hits: int = 0,
        top_score: float | None = None,
        top_path: str | None = None,
        degraded: str | None = None,
        index_state: str | None = None,
        files_indexed: int | None = None,
        files_total: int | None = None,
        channels: Any = None,
        embedding_model: str | None = None,
        error: str | None = None,
    ) -> bool:
        """记录一次召回检索。任何字段拼装失败都只记日志。"""
        try:
            record = TelemetryRecord(
                workspaces=workspaces,
                conversation_title=conversation_title,
                conversation_id=conversation_id,
                category=category,
                trigger_id=trigger_id,
                started_at=started_at or now_iso(),
                finished_at=finished_at or now_iso(),
                query=query,
                mode=mode,
                top_k=top_k,
                path_filter=path_filter,
                took_ms=took_ms,
                lexical_ms=lexical_ms,
                vector_ms=vector_ms,
                graph_ms=graph_ms,
                stale_retries=stale_retries,
                hits=hits,
                top_score=top_score,
                top_path=top_path,
                degraded=degraded,
                index_state=index_state,
                files_indexed=files_indexed,
                files_total=files_total,
                channels=_format_channels(channels),
                embedding_model=embedding_model,
                error=error,
            )
        except Exception as exc:  # noqa: BLE001 - 遥测失败不得影响主流程
            logger.warning("检索遥测记录拼装失败（已忽略）：error=%s", exc)
            return False
        return self.record(record)

    def record_index_maintenance(
        self,
        *,
        project_root: str | None,
        started_at: str | None = None,
        finished_at: str | None = None,
        took_ms: int = 0,
        state: str | None = None,
        files_indexed: int | None = None,
        files_total: int | None = None,
        channels: Any = None,
        embedding_model: str | None = None,
        error: str | None = None,
    ) -> bool:
        """记录一次索引维护（ensure / rebuild），不伪造召回指标。"""
        try:
            record = TelemetryRecord(
                workspaces=project_root,
                conversation_title=None,
                conversation_id=None,
                category=INDEX_MAINTENANCE,
                trigger_id=project_root,
                started_at=started_at or now_iso(),
                finished_at=finished_at or now_iso(),
                took_ms=took_ms,
                index_state=state,
                files_indexed=files_indexed,
                files_total=files_total,
                channels=_format_channels(channels),
                embedding_model=embedding_model,
                error=error,
            )
        except Exception as exc:  # noqa: BLE001 - 遥测失败不得影响主流程
            logger.warning("索引维护遥测拼装失败（已忽略）：error=%s", exc)
            return False
        return self.record(record)

    def record_thinking(
        self,
        *,
        model: str,
        started_at: str | None = None,
        finished_at: str | None = None,
        duration_ms: int = 0,
        step_index: int | None = None,
        status: str = "ok",
        error: str | None = None,
        workspaces: str | None = None,
        conversation_id: str | None = None,
        conversation_title: str | None = None,
    ) -> bool:
        """记录一次 LLM completion（公共 ``thinking`` span）。

        ``tool`` 列固定为 ``llm``，``target`` 列放模型名；检索专属列留空。
        """
        context_conversation, context_workspace, context_step = (
            current_thinking_context()
        )
        workspaces = workspaces if workspaces is not None else context_workspace
        conversation_id = (
            conversation_id if conversation_id is not None else context_conversation
        )
        step_index = step_index if step_index is not None else context_step
        try:
            record = TelemetryRecord(
                workspaces=workspaces,
                conversation_title=conversation_title,
                conversation_id=conversation_id,
                category=THINKING,
                trigger_id=None,
                started_at=started_at or now_iso(),
                finished_at=finished_at or now_iso(),
                took_ms=duration_ms,
                step_index=step_index,
                tool="llm",
                kind="thinking",
                target=model,
                status=status or "ok",
                error=error,
            )
        except Exception as exc:  # noqa: BLE001 - 遥测失败不得影响主流程
            logger.warning("thinking 遥测拼装失败（已忽略）：error=%s", exc)
            return False
        return self.record(record)

    def record_tool(
        self,
        *,
        tool: str,
        started_at: str | None = None,
        finished_at: str | None = None,
        duration_ms: int = 0,
        step_index: int | None = None,
        target: str | None = None,
        kind: str = "other",
        status: str = "ok",
        result_size: int | None = None,
        error: str | None = None,
        workspaces: str | None = None,
        conversation_id: str | None = None,
        conversation_title: str | None = None,
    ) -> bool:
        """记录一次工具执行（公共 ``tool`` span）。

        工具名放 ``tool`` 列、参数摘要放 ``target`` 列；检索专属列留空。
        """
        try:
            record = TelemetryRecord(
                workspaces=workspaces,
                conversation_title=conversation_title,
                conversation_id=conversation_id,
                category=TOOL,
                trigger_id=None,
                started_at=started_at or now_iso(),
                finished_at=finished_at or now_iso(),
                took_ms=duration_ms,
                step_index=step_index,
                tool=tool,
                kind=kind,
                target=target,
                status=status or "ok",
                result_size=result_size,
                error=error,
            )
        except Exception as exc:  # noqa: BLE001 - 遥测失败不得影响主流程
            logger.warning("tool 遥测拼装失败（已忽略）：error=%s", exc)
            return False
        return self.record(record)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _refresh_expiry_locked(self) -> None:
        """到点即转为 ``expired``，停止追加但保留已采数据。"""
        if (
            self._state == STATE_RECORDING
            and self._session is not None
            and _monotonic_now() >= self._session.deadline_monotonic
        ):
            self._state = STATE_EXPIRED


_INSTANCE: RetrievalTelemetry | None = None
_INSTANCE_LOCK = threading.Lock()


def get_telemetry() -> RetrievalTelemetry:
    """返回进程级单例；首次调用时创建。"""
    global _INSTANCE
    if _INSTANCE is None:
        with _INSTANCE_LOCK:
            if _INSTANCE is None:
                _INSTANCE = RetrievalTelemetry()
    return _INSTANCE
