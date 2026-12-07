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
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any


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


CSV_HEADER = [
    "seq",
    "workspace_conversation_title_conversation_id",
    "category_trigger_id",
    "started_at",
    "finished_at",
    "query",
    "mode",
    "top_k",
    "path_filter",
    "took_ms",
    "lexical_ms",
    "vector_ms",
    "graph_ms",
    "stale_retries",
    "hits",
    "top_score",
    "top_path",
    "degraded",
    "index_state",
    "files_indexed",
    "files_total",
    "channels",
    "embedding_model",
    "error",
]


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


def _now_local() -> datetime:
    return datetime.now().astimezone()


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


def _filename_for(started_at: datetime) -> str:
    local = started_at.astimezone()
    return f"pulsecode-{local:%Y%m%d-%H%M%S}-log.csv"


def _row(seq: int, record: TelemetryRecord) -> list[str]:
    workspaces = " | ".join(
        [
            _text(record.workspaces, "-"),
            _text(record.conversation_title, "-"),
            _text(record.conversation_id, "-"),
        ]
    )
    category_trigger = " - ".join(
        [_text(record.category, "-"), _text(record.trigger_id, "-")]
    )
    return [
        str(seq),
        workspaces,
        category_trigger,
        record.started_at,
        record.finished_at,
        record.query,
        record.mode,
        _optional(record.top_k),
        _optional(record.path_filter),
        str(record.took_ms),
        str(record.lexical_ms),
        str(record.vector_ms),
        str(record.graph_ms),
        str(record.stale_retries),
        str(record.hits),
        _format_score(record.top_score),
        _optional(record.top_path),
        _optional(record.degraded),
        _optional(record.index_state),
        _optional(record.files_indexed),
        _optional(record.files_total),
        _optional(record.channels),
        _optional(record.embedding_model),
        _optional(record.error),
    ]


def _render_csv(session: _Session) -> str:
    """把会话内的记录渲染为 UTF-8(BOM) CSV；额度和转义交给 csv 模块。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    writer.writerow(CSV_HEADER)
    for seq, record in enumerate(session.records, start=1):
        writer.writerow(_row(seq, record))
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
    def start(self) -> dict[str, Any]:
        """开始记录；已有记录中或未导出的终态会话时抛 ``TelemetryConflict``。"""
        with self._lock:
            self._refresh_expiry_locked()
            if self._state == STATE_RECORDING:
                raise TelemetryConflict("已有记录中的会话，请先停止记录")
            if self._state in (STATE_STOPPED, STATE_EXPIRED):
                raise TelemetryConflict("上一段记录尚未导出，请先停止并导出 CSV")
            session = _Session(
                session_id=str(uuid.uuid4()),
                started_at=_now_local(),
                started_monotonic=_monotonic_now(),
                max_duration_s=MAX_DURATION_SECONDS,
            )
            self._session = session
            self._state = STATE_RECORDING
            return {
                "session_id": session.session_id,
                "started_at": session.started_at.isoformat(),
                "deadline_at": session.deadline_at.isoformat(),
                "max_duration_s": session.max_duration_s,
                "state": STATE_RECORDING,
            }

    def stop(self) -> dict[str, Any]:
        """停止记录并导出 CSV；空闲或尚未开始时抛 ``TelemetryConflict``。"""
        with self._lock:
            if self._session is None or self._state == STATE_IDLE:
                raise TelemetryConflict("当前没有记录中的会话")
            self._refresh_expiry_locked()
            session = self._session
            terminal = STATE_EXPIRED if self._state == STATE_EXPIRED else STATE_STOPPED
            stopped_at = _now_local()
            csv_text = _render_csv(session)
            result = {
                "session_id": session.session_id,
                "started_at": session.started_at.isoformat(),
                "stopped_at": stopped_at.isoformat(),
                "state": terminal,
                "record_count": len(session.records),
                "csv": csv_text,
                "csv_filename": _filename_for(session.started_at),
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
                result["started_at"] = session.started_at.isoformat()
                if self._state == STATE_RECORDING:
                    remaining = session.deadline_monotonic - _monotonic_now()
                    result["remaining_s"] = max(0, int(remaining))
            return result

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
