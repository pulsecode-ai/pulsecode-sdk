"""检索索引管理器：串联文件清单、词法、图与向量三路通道。

``IndexManager`` 把各索引组件编排成一个面向调用的生命周期：

- :meth:`IndexManager.open` 解析项目根、准备目录、打开全部索引；
- :meth:`IndexManager.ensure` 在首次或版本漂移时全量建索引，否则做无内容
  IO 的轻量快扫；
- :meth:`IndexManager.update` 按两阶段变更检测做增量索引（T08/T12/T16/T19）；
- :meth:`IndexManager.search` 融合词法/向量/图三路召回（RRF）；
- :meth:`IndexManager.status` 汇报覆盖度与通道状态；
- :meth:`IndexManager.rebuild` 在新的 ``v-<ts>`` 版本目录完整构建后，仅原子
  切换 ``current`` 指针，失败保留旧索引；
- :meth:`IndexManager.cancel` 请求中止正在进行的重建。

所有写操作在进程内 ``threading.RLock`` 与项目级 ``filelock``（``.index.lock``，
30s 超时）内串行执行，避免多进程/多线程同时改写同一份索引。
"""

import atexit
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import (
    Future,
    ThreadPoolExecutor,
    TimeoutError as FuturesTimeoutError,
)
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Literal, TypedDict

from filelock import FileLock

from openhands.sdk.retrieval.chunking import DEFAULT_MAX_CHARS, Chunk, chunk_file
from openhands.sdk.retrieval.file_enum import (
    EnumerationResult,
    classify_paths,
    enumerate_files,
)
from openhands.sdk.retrieval.file_hash_index import (
    ChangeKind,
    FileChange,
    FileHashIndex,
    FileRecord,
    hash_file,
)
from openhands.sdk.retrieval.fusion import (
    DEFAULT_WEIGHTS,
    FusionHit,
    merge_sources,
    reciprocal_rank_fusion,
)
from openhands.sdk.retrieval.graph import DependencyGraph, ImpactResult
from openhands.sdk.retrieval.lexical import LexicalHit, LexicalIndex
from openhands.sdk.retrieval.manifest import (
    ALGO_VERSION,
    SCHEMA_VERSION,
    ChannelStates,
    IndexManifest,
    IndexStats,
    RebuildAction,
    load_manifest,
    needs_rebuild,
    write_manifest,
)
from openhands.sdk.retrieval.paths import (
    GitignoreStatus,
    IndexPaths,
    ProjectRoot,
    ProjectRootError,
    active_index_dir,
    ensure_gitignored,
    ensure_index_dir,
    list_version_dirs,
    new_version_dir,
    resolve_project_root,
    write_current_pointer,
)
from openhands.sdk.retrieval.telemetry import get_telemetry, now_iso
from openhands.sdk.retrieval.vector import (
    DEFAULT_DIMENSION,
    Embedder,
    NullEmbedder,
    VectorHit,
    VectorIndex,
    build_pooled_embedder,
    build_vector_index,
)


logger = logging.getLogger(__name__)

MAX_EMBED_CHARS = 24000

_COMMAND_WRITE_RE = re.compile(
    r"pytest|python\s+-m|npm\s|uv\s|pip\s|build|make\s|mv\s|cp\s|rm\s|del\s|"
    r"remove-item|mkdir|sed\s+-i|set-content|out-file|new-item|touch|apply|patch|"
    r"\bcheckout\b|\bpull\b|\breset\b|format",
    re.IGNORECASE,
)
_COMMAND_READ_RE = re.compile(
    r"get-childitem|get-content|select-string|\bls\b|\bcat\b|\bgrep\b|\brg\b|"
    r"\bfind\b|\bdir\b|\btype\b|git\s+(?:--?[\w-]+\s+)*(status|log|diff|show)|"
    r"write-output|select-object|\bpwd\b|\becho\b",
    re.IGNORECASE,
)


def _command_class(command: str | None) -> str:
    """Classify a terminal command for observability only; never gates triggers."""
    if not command:
        return "unknown"
    if _COMMAND_WRITE_RE.search(command):
        return "write"
    if _COMMAND_READ_RE.search(command):
        return "read"
    return "other"


def _command_excerpt(command: str | None, limit: int = 120) -> str:
    """One-line, bounded command excerpt for log lines."""
    if not command:
        return ""
    return " ".join(command.split())[:limit]


LOCK_TIMEOUT_SECONDS = 30.0
# 单文件嵌入失败后的补嵌重试退避（秒）；最多重试 len(delays) 轮。
_VECTOR_RETRY_DELAYS = (60.0, 180.0, 600.0)
# T09 渐进可用：已嵌入文件覆盖率达到该比例（且本地通道完成、向量阶段运行
# 至少 ``_progressive_min_seconds``）即先行 ready，剩余文件后台补嵌。
_VECTOR_COVERAGE_THRESHOLD = 0.5
# 后台补嵌分批大小：每批独立取锁，批间释放，避免大批补嵌长时间持锁拖死检索。
_REEMBED_BATCH_SIZE = 500
# 构建进度 checkpoint：按项目规模自适应，避免小项目承担无谓落盘开销。
_CHECKPOINT_SMALL_LIMIT = 500
_CHECKPOINT_MEDIUM_LIMIT = 5000
_CHECKPOINT_MEDIUM_EVERY = 200
_CHECKPOINT_LARGE_EVERY = 500
_CHECKPOINT_MIN_SECONDS = 30.0
# T11 三路并行：两个有界工作队列的容量（满则生产者阻塞，形成背压）。
_PIPELINE_QUEUE_MAX = 256
# 向量通道消费者数（与 T05 嵌入池默认 2 worker 对齐）。
_VECTOR_PIPELINE_WORKERS = 2
# 本地 worker 每处理 N 个文件落盘一次批次，控制内存峰值。
_PIPELINE_LOCAL_FLUSH_EVERY = 200
# 生产者等待通道排空时周期性保存 checkpoint 的间隔（秒）。
_PIPELINE_CHECKPOINT_INTERVAL = 30.0
# 非持锁线程等待 _guard() 的上限；构建期间撞锁的调用快失败而非无限排队。
GUARD_WAIT_SECONDS = 5.0
# 命中 stale 的定向刷新在后台去抖合并，避免检索热路径同步写索引。
STALE_REFRESH_DEBOUNCE_SECONDS = 0.2
# 构建看门狗：独立后台线程按固定间隔检查是否有进度心跳；只有真正长时间
# 无进度才中止，正常构建（每处理一个文件即刷新心跳）不会被误杀。
_WATCHDOG_INTERVAL_SECONDS = 60.0
# 按阶段分档的空进度阈值（秒）：哈希阶段允许更长，嵌入阶段 10 分钟。
_WATCHDOG_PHASE_THRESHOLDS: dict[str, float] = {
    "hashing": 30 * 60.0,
    "embedding": 10 * 60.0,
}
# 其它阶段（枚举/词法/收尾）的兜底阈值；与哈希阶段一致，避免误杀。
_WATCHDOG_DEFAULT_THRESHOLD_SECONDS = 30 * 60.0


class _ThreadState(threading.local):
    """线程本地状态：记录当前线程是否已持有文件锁。"""

    depth: int = 0


@dataclass(frozen=True)
class _BuildCheckpoint:
    """落盘的未完成构建进度（跨进程/重启续建依据）。"""

    schema_version: int
    project_root: str
    algo_version: int
    embedding_model: str | None
    embedding_dim: int | None
    git_head: str | None
    phase: str
    started_at: str
    updated_at: str
    candidates_fingerprint: str
    files_total: int
    files_done: int


@dataclass
class _BuildProgress:
    """进程级构建进度登记项：同一项目根的所有 ``IndexManager`` 实例共享。"""

    owner: int
    first_build: bool
    building_since: str
    files_total: int = 0
    files_indexed: int = 0
    phase: str = "enumerating"


# 构建进度按规范化项目根登记，使 status 查询无论命中哪个实例都能毫秒级
# 返回 building 快照，而不是退到「持锁 + 全量枚举」的慢路径。
_BUILD_REGISTRY: dict[str, _BuildProgress] = {}
_BUILD_REGISTRY_LOCK = threading.Lock()

# 工具调用门禁的状态键（T12）：前端据此在思考折叠面板展示「增量索引更新中」。
BUILD_GATE_STATE_KEY = "retrieval_index_gate"


def incremental_build_in_flight(project_root: str) -> bool:
    """该项目根的增量（非首建）构建是否仍在进行。

    按项目根全局判定：同一项目根的多个会话一起等待，不搞「A 等 B 先跑」。
    首次全量构建（first_build=True）不门禁。
    """
    with _BUILD_REGISTRY_LOCK:
        progress = _BUILD_REGISTRY.get(os.path.normcase(project_root))
    return progress is not None and not progress.first_build


def wait_for_incremental_build(
    project_root: str,
    *,
    poll_interval: float = 0.25,
    is_cancelled: Callable[[], bool] | None = None,
) -> None:
    """阻塞调用线程直到该项目根的增量构建结束。

    构建成功/失败/被看门狗取消都会让登记项消失，因此任何终态都能解除
    门控（故障恢复，不是超时放行）。只读全局登记、轮询而非持锁等待，
    用户取消经 ``is_cancelled`` 立即解除。
    """
    key = os.path.normcase(project_root)
    while not (is_cancelled and is_cancelled()):
        with _BUILD_REGISTRY_LOCK:
            progress = _BUILD_REGISTRY.get(key)
        if progress is None or progress.first_build:
            return
        time.sleep(poll_interval)


SNIPPET_SCAN_CHARS = 2000
# 切换成功后保留的旧版本目录数（当前版本之外），便于回滚与惰性清理。
_KEEP_PREVIOUS_VERSIONS = 1
_GRAPH_FILENAME = "graph.json"
_FILELIST_FILENAME = "filelist.db"
_LEXICAL_FILENAME = "lexical.sqlite"
_VECTORS_DIRNAME = "vectors"
_MANIFEST_FILENAME = "manifest.json"
# 生产链路默认使用的真实向量嵌入模型；缺 key 时由 LLMEmbedder 抛错而非降级。
_DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"

# 后缀 -> 语言标识；未收录的后缀取去点的小写后缀。
_LANGUAGES: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".vue": "vue",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".rb": "ruby",
    ".php": "php",
    ".cs": "csharp",
    ".swift": "swift",
    ".md": "markdown",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
}


class IndexState(str, Enum):
    """索引的对外状态。"""

    READY = "ready"
    BUILDING = "building"
    STALE = "stale"
    ERROR = "error"
    ABSENT = "absent"


@dataclass(frozen=True)
class IndexStatus:
    """一次状态快照；所有字段都是可序列化的基础类型。"""

    workspace: str
    project_root: str
    mode: str
    state: str
    files_total: int
    files_indexed: int
    files_pending: int
    files_skipped: int
    size_bytes: int
    schema_version: int
    algo_version: int
    embedding_model: str | None
    channels: dict[str, str]
    gitignore: str
    updated_at: str
    last_error: str | None
    head_changed: bool
    # 仅当「没有任何可用清单的首次全量建索引」进行中时为真；用于把首次
    # 初始化与后续增量/主动重建区分开。
    first_build: bool = False
    # 首次全量构建的开始时间；非构建期间为 ``None``。
    building_since: str | None = None
    # 构建阶段（enumerating/hashing/embedding/lexical/finalizing）；
    # 非构建期间为 ``None``。只用于可观测，不影响检索语义。
    phase: str | None = None
    # 嵌入失败待补嵌的文件数；补嵌成功后归零。供运维页显示
    # 「ready（N 个文件向量待补嵌）」。
    vector_failed_count: int = 0
    # 已尝试补嵌重试的次数。
    vector_retry_attempts: int = 0
    # 最近一次向量失败的错误信息；补嵌成功后清除。
    last_vector_error: str | None = None


@dataclass(frozen=True)
class SearchHit:
    """一条融合后的检索命中。"""

    chunk_id: str
    path: str
    start_line: int
    end_line: int
    snippet: str
    truncated: bool
    sources: list[str]
    ranks: dict[str, int]
    score: float
    symbol: str | None
    language: str | None


@dataclass(frozen=True)
class SearchResponse:
    """一次检索的完整响应。"""

    query: str
    mode: str
    took_ms: int
    results: list[SearchHit]
    degraded: str | None
    # 逐通道耗时（毫秒）；未参与或不可用的通道记 0。
    lexical_ms: int = 0
    vector_ms: int = 0
    graph_ms: int = 0
    # 因 stale 回源而重新检索的次数。
    stale_retries: int = 0


@dataclass(frozen=True)
class _SearchOnceOutcome:
    """一次纯读融合检索的结果与逐通道耗时。"""

    results: list[SearchHit]
    degraded: str | None
    stale: list[str]
    lexical_ms: int
    vector_ms: int
    graph_ms: int


@dataclass(frozen=True)
class UpdateResult:
    """一次增量更新的统计结果。"""

    added: int
    modified: int
    deleted: int
    touched: int
    skipped: int
    took_ms: int
    affected: list[str]


def _has_index_content_changes(result: UpdateResult | None) -> bool:
    """True when added/modified/deleted changed index content (touched excluded)."""
    if result is None:
        return False
    return (result.added + result.modified + result.deleted) > 0


def _should_record_index_maintenance(
    *,
    error: str | None,
    rebuilt: bool,
    result: UpdateResult | None,
) -> bool:
    """Record only real work: errors, rebuilds, or actual content changes."""
    if error is not None:
        return True
    if rebuilt:
        return True
    return _has_index_content_changes(result)


@dataclass
class _Bundle:
    """一组指向同一索引目录的通道实例。"""

    fh: FileHashIndex
    lexical: LexicalIndex
    graph: DependencyGraph
    vector: VectorIndex


@dataclass(slots=True)
class _PipelineJob:
    """T11 三路流水线的单文件作业：本地通道与向量通道各自消费自己的队列。

    ``kind``：

    - ``"upsert"``：本地通道——词法重索引 + 图重建 + filelist 记录；
    - ``"delete"``：本地通道——词法/图删除 + filelist 记录（DELETE 变更）；
    - ``"vector_upsert"``：向量通道——嵌入 + chroma upsert；
    - ``"vector_delete"``：向量通道——按已记录 chunk id 删除向量。
    """

    kind: str
    relpath: str = ""
    text: str = ""
    chunks: list[Chunk] = field(default_factory=list)
    record: FileRecord | None = None
    change: FileChange | None = None


class _PipelineState(TypedDict):
    """T11 流水线共享状态：本地完成数、已推进前缀、向量完成集合。"""

    local: int
    announced: int
    vector_done: set[str]
    vector_inflight: int


class _Cancelled(Exception):
    """内部信号：重建被 :meth:`IndexManager.cancel` 中止。"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _language_of(relpath: str) -> str | None:
    suffix = PurePosixPath(relpath).suffix.lower()
    if not suffix:
        return None
    return _LANGUAGES.get(suffix, suffix.lstrip("."))


def _read_graph(path: Path) -> DependencyGraph:
    """从 ``graph.json`` 载入图；缺失或损坏时返回空图。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return DependencyGraph()
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("图索引载入失败，回退为空图：path=%s error=%s", path, exc)
        return DependencyGraph()
    if not isinstance(payload, dict):
        logger.warning("图索引格式非法，回退为空图：path=%s", path)
        return DependencyGraph()
    try:
        return DependencyGraph.from_dict(payload)
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("图索引结构非法，回退为空图：path=%s error=%s", path, exc)
        return DependencyGraph()


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _dir_size(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for item in root.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


class IndexManager:
    """三路检索索引的编排入口；请通过 :meth:`open` 构造。"""

    def __init__(
        self,
        working_dir: Path,
        project_root: ProjectRoot,
        paths: IndexPaths,
        *,
        embedder: Embedder | None,
        vector_backend: Literal["auto", "memory", "chroma"],
        embedding_model: str | None,
        embedding_dim: int | None,
        gitignore: GitignoreStatus,
        progressive_min_seconds: float = 600.0,
    ) -> None:
        self._working_dir = Path(working_dir).resolve()
        self._project_root = project_root
        self._paths = paths
        self._embedder: Embedder = embedder if embedder is not None else NullEmbedder()
        self._vector_backend: Literal["auto", "memory", "chroma"] = vector_backend
        self._embedding_model = embedding_model
        self._embedding_dim = embedding_dim
        self._gitignore = gitignore

        self._process_lock = threading.RLock()
        self._tls = _ThreadState()
        self._file_lock = FileLock(str(paths.lock), timeout=LOCK_TIMEOUT_SECONDS)
        self._cancel_event = threading.Event()
        self._rebuilding = False
        # 构建期状态由独立短锁保护：``status()`` 在构建进行中直接读取它并
        # 立即返回，避免等待 ``_process_lock``/``filelock``（一次全量构建可能
        # 持续数分钟）。
        self._build_lock = threading.Lock()
        self._building = False
        self._first_build = False
        self._building_since: str | None = None
        self._build_files_total = 0
        self._build_files_indexed = 0
        self._build_phase = "enumerating"
        # 进度心跳：任何进度推进都刷新单调整时间；看门狗据此判断是否无进度。
        self._build_heartbeat_at = time.monotonic()
        self._build_heartbeat_interval = _CHECKPOINT_MIN_SECONDS
        # 看门狗状态：取消原因与是否由看门狗触发，供状态机决定置 error。
        self._cancel_reason: str | None = None
        self._watchdog_triggered = False
        self._watchdog_lock = threading.Lock()
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._watchdog_interval = _WATCHDOG_INTERVAL_SECONDS
        self._watchdog_thresholds = dict(_WATCHDOG_PHASE_THRESHOLDS)
        self._watchdog_default_threshold = _WATCHDOG_DEFAULT_THRESHOLD_SECONDS
        self._build_key = os.path.normcase(str(self._project_root.root))
        self._closed = False
        self._last_error: str | None = None
        self._vector_pending: int = 0
        self._vector_failures: set[str] = set()
        self._vector_retry_attempts = 0
        self._last_vector_error: str | None = None
        self._vector_retry_timer: threading.Timer | None = None
        self._vector_retry_lock = threading.Lock()
        # 向量通道多 worker 共享的待补嵌计数与 chunk id 映射（T11）。
        self._vector_channel_lock = threading.Lock()
        # T09 渐进可用：本地通道（词法+图）全部完成、向量阶段至少运行
        # ``_progressive_min_seconds`` 且已嵌入覆盖率达标（默认 50%）时，
        # 停止嵌入先行 ready，剩余文件由后台分批补嵌收敛。
        self._progressive_min_seconds = progressive_min_seconds
        self._vector_cutoff_event = threading.Event()
        self._vector_retry_path = paths.root / "vector-retry.json"
        self._load_vector_failures()
        self._chunk_ids_by_path: dict[str, set[str]] = {}
        self._stale_lock = threading.Lock()
        self._stale_timer: threading.Timer | None = None
        self._stale_pending: set[str] = set()
        # 活动版本目录：存在 ``current`` 指针时是 ``index/v-<ts>/``，否则是
        # 旧版扁平 ``index/`` 本身（向后兼容）。
        self._active_dir = active_index_dir(paths)
        self._bundle = self._open_bundle(self._active_dir)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    @classmethod
    def open(
        cls,
        working_dir: str | Path,
        *,
        registered_workspaces: Sequence[str | Path] | None = None,
        embedder: Embedder | None = None,
        vector_backend: Literal["auto", "memory", "chroma"] = "auto",
        embedding_model: str | None = None,
        embedding_dim: int | None = None,
        progressive_min_seconds: float = 600.0,
    ) -> "IndexManager":
        """解析项目根、准备索引布局并打开全部通道。

        Args:
            progressive_min_seconds: T09 渐进可用的最短向量阶段时长（秒）。
                本地通道（词法+图）全部完成、向量阶段运行至少该时长且已
                嵌入覆盖率达到 ``_VECTOR_COVERAGE_THRESHOLD``（50%）时，
                停止嵌入先行 ready，剩余文件由后台分批补嵌收敛。

        Raises:
            ProjectRootError: 项目根不可解析或忽略规则无法生效。
        """
        project_root = resolve_project_root(
            working_dir, registered_workspaces=registered_workspaces
        )
        gitignore = ensure_gitignored(project_root)
        paths = ensure_index_dir(project_root)
        logger.info(
            "索引管理器打开：root=%s mode=%s backend=%s",
            project_root.root,
            project_root.mode,
            vector_backend,
        )
        return cls(
            Path(working_dir),
            project_root,
            paths,
            embedder=embedder,
            vector_backend=vector_backend,
            embedding_model=embedding_model,
            embedding_dim=embedding_dim,
            gitignore=gitignore,
            progressive_min_seconds=progressive_min_seconds,
        )

    def __enter__(self) -> "IndexManager":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """关闭全部索引并释放锁；重复调用安全。"""
        self._stop_watchdog()
        with self._stale_lock:
            timer = self._stale_timer
            self._stale_timer = None
            self._stale_pending.clear()
        if timer is not None:
            timer.cancel()
        with self._vector_retry_lock:
            vector_timer = self._vector_retry_timer
            self._vector_retry_timer = None
        if vector_timer is not None:
            vector_timer.cancel()
        with self._process_lock:
            if self._closed:
                return
            self._cancel_event.set()
            self._close_bundle(self._bundle)
            self._closed = True
        with _BUILD_REGISTRY_LOCK:
            progress = _BUILD_REGISTRY.get(self._build_key)
            if progress is not None and progress.owner == id(self):
                _BUILD_REGISTRY.pop(self._build_key, None)

    # ------------------------------------------------------------------
    # ensure / update
    # ------------------------------------------------------------------
    def ensure(self) -> IndexStatus:
        """确保索引可用：首次/版本漂移全量重建，否则轻量快扫后返回状态。

        快路径（无重建需求且无变更）全程不取构建锁：变更探测是纯 stat
        只读操作，若像旧实现那样持锁做全量枚举+逐文件内容探测，大项目上
        动辄分钟级，期间所有 ``code_search`` 都会 5 秒超时报 index busy。
        """
        started_at = now_iso()
        started = time.perf_counter()
        status: IndexStatus | None = None
        error: str | None = None
        result: UpdateResult | None = None
        rebuilt = False
        enumeration: EnumerationResult | None = None
        self._require_open()
        manifest = load_manifest(self._manifest_path)
        action = needs_rebuild(
            manifest,
            project_root=self._project_root.root,
            embedding_model=self._embedding_model_name(),
            embedding_dim=self._embedding_dim_name(),
        )
        if action is RebuildAction.NONE and not self._backend_lost_data(manifest):
            enumeration = enumerate_files(self._project_root, stat_only=True)
            if not self._differs_from_records(enumeration):
                status = self._build_status(enumeration)
        if status is None:
            with self._guard():
                self._require_open()
                manifest = load_manifest(self._manifest_path)
                action = needs_rebuild(
                    manifest,
                    project_root=self._project_root.root,
                    embedding_model=self._embedding_model_name(),
                    embedding_dim=self._embedding_dim_name(),
                )
                try:
                    result, enumeration, rebuilt = self._ensure_index(manifest, action)
                    self._last_error = None
                except _Cancelled as exc:
                    # 看门狗协作式中止：保留进度供续建，状态转为 error 而非 building。
                    enumeration = None
                    self._last_error = str(exc) or "索引构建已被看门狗中止"
                    error = self._last_error
                    logger.warning(
                        "ensure 已被看门狗中止：root=%s reason=%s",
                        self._project_root.root,
                        self._last_error,
                    )
                except Exception as exc:  # noqa: BLE001 - 状态需要捕获任意失败
                    enumeration = None
                    self._last_error = str(exc)
                    error = self._last_error
                    logger.exception("ensure 失败：root=%s", self._project_root.root)
                status = (
                    self._build_status(enumeration)
                    if enumeration is not None
                    else self._build_status_light()
                )
        recorded = _should_record_index_maintenance(
            error=error, rebuilt=rebuilt, result=result
        )
        if recorded:
            self._record_index_maintenance(
                started_at, started, status=status, error=error
            )
        logger.info(
            "[index-maintain] source=ensure recorded=%s changed=%s added=%d "
            "modified=%d deleted=%d touched=%d skipped=%d rebuilt=%s error=%s "
            "took_ms=%d root=%s",
            recorded,
            _has_index_content_changes(result),
            result.added if result is not None else 0,
            result.modified if result is not None else 0,
            result.deleted if result is not None else 0,
            result.touched if result is not None else 0,
            result.skipped if result is not None else 0,
            rebuilt,
            error,
            _elapsed_ms(started),
            self._project_root.root,
        )
        self._save_vector_failures()
        self._schedule_vector_retry()
        return status

    def _ensure_index(
        self, manifest: IndexManifest | None, action: RebuildAction
    ) -> tuple[UpdateResult | None, EnumerationResult | None, bool]:
        """执行 ensure 决定的动作，返回更新统计、全量枚举与是否重建。"""
        if action is RebuildAction.FULL or action is RebuildAction.VECTOR_ONLY:
            # 未完成的首次构建：不 reset，直接从 filelist 已有记录继续。
            if action is RebuildAction.FULL:
                checkpoint = self._load_build_checkpoint()
                if checkpoint is not None and self._checkpoint_matches(checkpoint):
                    logger.info(
                        "检测到未完成构建，续建：root=%s files_done=%d/%d",
                        self._project_root.root,
                        checkpoint.files_done,
                        checkpoint.files_total,
                    )
                    self._begin_build(first=manifest is None)
                    try:
                        result, enumeration = self._run_update(
                            self._bundle,
                            None,
                            base_dir=self._active_dir,
                            checkpoint=checkpoint,
                        )
                        return result, enumeration, False
                    finally:
                        self._end_build()
            # 没有清单时的全量重建才是真正的「首次建索引」；版本漂移全量
            # 重建仍算修复既有索引，不向 T34 前端暴露首次初始化。
            self._begin_build(first=manifest is None)
            try:
                self._reset_indexes()
                self._clear_build_checkpoint()
                checkpoint = (
                    self._new_build_checkpoint()
                    if action is RebuildAction.FULL
                    else None
                )
                result, enumeration = self._run_update(
                    self._bundle,
                    None,
                    base_dir=self._active_dir,
                    checkpoint=checkpoint,
                )
                return result, enumeration, True
            finally:
                self._end_build()
        if self._backend_lost_data(manifest):
            # manifest 有效但索引后端数据被删除/截断：全量重建自愈。
            logger.warning(
                "索引后端数据与 manifest 不一致，触发全量重建：root=%s",
                self._project_root.root,
            )
            self._begin_build(first=False)
            try:
                self._reset_indexes()
                result, enumeration = self._run_update(
                    self._bundle, None, base_dir=self._active_dir
                )
                return result, enumeration, True
            finally:
                self._end_build()
        if self._probe_changes():
            self._begin_build(first=False)
            try:
                result, enumeration = self._run_update(
                    self._bundle, None, base_dir=self._active_dir
                )
                return result, enumeration, False
            finally:
                self._end_build()
        return None, None, False

    def update(self, changed_paths: Sequence[str] | None = None) -> UpdateResult:
        """按增量方式更新索引。

        Args:
            changed_paths: 指定相对路径时只处理这些文件；``None`` 表示全量快扫。
        """
        started_at = now_iso()
        started = time.perf_counter()
        enumeration: EnumerationResult | None = None
        with self._guard():
            self._require_open()
            try:
                result, enumeration = self._run_update(
                    self._bundle, changed_paths, base_dir=self._active_dir
                )
                self._last_error = None
            except Exception as exc:  # noqa: BLE001
                self._last_error = str(exc)
                logger.exception("update 失败：root=%s", self._project_root.root)
                raise
        recorded = _has_index_content_changes(result)
        if recorded:
            status = (
                self._build_status(enumeration) if enumeration is not None else None
            )
            self._record_index_maintenance(
                started_at, started, status=status, error=None
            )
        logger.info(
            "[index-maintain] source=update recorded=%s paths=%s added=%d "
            "modified=%d deleted=%d touched=%d skipped=%d took_ms=%d root=%s",
            recorded,
            len(changed_paths) if changed_paths is not None else "all",
            result.added,
            result.modified,
            result.deleted,
            result.touched,
            result.skipped,
            result.took_ms,
            self._project_root.root,
        )
        return result

    def _run_update(
        self,
        bundle: _Bundle,
        changed_paths: Sequence[str] | None,
        *,
        base_dir: Path,
        checkpoint: _BuildCheckpoint | None = None,
    ) -> tuple[UpdateResult, EnumerationResult | None]:
        """在已持有锁的前提下执行一次增量更新。

        Returns:
            更新统计，以及本次全量枚举结果（显式 ``changed_paths`` 时为
            ``None``，因为那只是候选全集的一个子集）。
        """
        started = time.perf_counter()
        if changed_paths is None:
            self._set_build_phase("enumerating")
            enumeration = enumerate_files(self._project_root)
            candidates = enumeration.files
            self._set_build_phase("hashing")
            changes = bundle.fh.diff(candidates, root=self._workdir)
            candidates_count: int | None = len(candidates)
            self._set_build_total(candidates_count)
            if checkpoint is not None:
                checkpoint = replace(
                    checkpoint,
                    phase="hashing",
                    files_total=candidates_count,
                    candidates_fingerprint=self._candidates_fingerprint(enumeration),
                    updated_at=_utc_now(),
                )
                self._save_build_checkpoint(checkpoint)
        else:
            explicit = list(
                dict.fromkeys(
                    self._normalize_relpath(relpath) for relpath in changed_paths
                )
            )
            enumeration = classify_paths(self._project_root, explicit)
            candidates = enumeration.files
            candidate_map = {candidate.relpath: candidate for candidate in candidates}
            changes = bundle.fh.diff_paths(candidate_map, explicit, root=self._workdir)
            candidates_count = None

        counts = {"added": 0, "modified": 0, "deleted": 0, "touched": 0, "skipped": 0}
        applied: list[FileChange] = []
        records: list[FileRecord] = []
        affected: set[str] = set()
        lexical_batches: list[tuple[str, list[Chunk]]] = []
        indexed_at = _utc_now()

        processed = 0
        last_checkpoint = time.monotonic()
        last_heartbeat = time.monotonic()
        checkpoint_every = (
            self._checkpoint_every(candidates_count)
            if checkpoint is not None and candidates_count is not None
            else None
        )
        # 续建时已有 ``files_done`` 个文件可能已落盘；以该值为基数继续推进，
        # 避免进度回退。这些文件在本轮 diff 中表现为 SKIP/DELETE，不再重复计数。
        resume_base = checkpoint.files_done if checkpoint is not None else 0
        if resume_base > 0:
            self._seed_build_progress(resume_base)
        # T11 三路并行：生产者（本线程）逐文件读文本+切块后投递到两个有界队列；
        # 本地 worker 独占 lexical/graph/filelist 状态（SQLite 单线程，避免跨
        # 线程连接）；向量通道 2 个 worker 并发消费（嵌入并发由嵌入池承载，
        # chroma 写入在 _upsert_vectors 内串行化）。落盘以前缀语义推进。
        local_q: queue.Queue = queue.Queue(maxsize=_PIPELINE_QUEUE_MAX)
        vector_q: queue.Queue = queue.Queue(maxsize=_PIPELINE_QUEUE_MAX)
        local_done = threading.Event()
        vector_done = threading.Event()
        pipeline_state: _PipelineState = {
            "local": 0,
            "announced": 0,
            "vector_done": set(),
            "vector_inflight": 0,
        }
        pipeline_lock = threading.Lock()
        vector_enabled = self._vector_available()
        local_thread = threading.Thread(
            target=self._pipeline_local_worker,
            args=(
                bundle,
                local_q,
                applied,
                records,
                affected,
                lexical_batches,
                counts,
                base_dir,
                local_done,
                pipeline_state,
                pipeline_lock,
                vector_enabled,
            ),
            name="index-local-worker",
            daemon=True,
        )
        vector_threads = [
            threading.Thread(
                target=self._pipeline_vector_worker,
                args=(
                    bundle,
                    vector_q,
                    vector_done,
                    applied,
                    pipeline_state,
                    pipeline_lock,
                    vector_enabled,
                ),
                name=f"index-vector-worker-{index}",
                daemon=True,
            )
            for index in range(_VECTOR_PIPELINE_WORKERS)
        ]
        self._vector_cutoff_event.clear()
        local_thread.start()
        if vector_enabled:
            for thread in vector_threads:
                thread.start()
        else:
            vector_done.set()
        self._set_build_phase("embedding")
        vector_stage_started = time.monotonic()
        try:
            for change in changes:
                self._raise_if_cancelled()
                if resume_base > 0 and change.kind in (
                    ChangeKind.SKIP,
                    ChangeKind.DELETE,
                ):
                    self._touch_build_heartbeat()
                processed += 1
                should_checkpoint = self._should_checkpoint(
                    processed, checkpoint_every, last_checkpoint
                )
                heartbeat_due = (
                    checkpoint is not None
                    and (time.monotonic() - last_heartbeat)
                    >= self._build_heartbeat_interval
                )
                if checkpoint is not None and (should_checkpoint or heartbeat_due):
                    # 心跳：进度推进时刷新落盘 ``updated_at``，让跨进程/重启也能
                    # 判断构建是否仍在推进，并为看门狗提供可读依据。
                    checkpoint = replace(
                        checkpoint,
                        phase=self._current_build_phase(),
                        files_done=self._current_build_done(),
                        updated_at=_utc_now(),
                    )
                    self._save_build_checkpoint(checkpoint)
                    last_heartbeat = time.monotonic()
                if should_checkpoint:
                    last_checkpoint = time.monotonic()

                if change.kind is ChangeKind.SKIP:
                    counts["skipped"] += 1
                    continue
                if change.kind is ChangeKind.TOUCH:
                    counts["touched"] += 1
                    continue
                if change.kind is ChangeKind.DELETE:
                    counts["deleted"] += 1
                    self._submit_pipeline_job(
                        local_q,
                        _PipelineJob("delete", relpath=change.relpath, change=change),
                    )
                    if vector_enabled:
                        self._submit_pipeline_job(
                            vector_q,
                            _PipelineJob("vector_delete", relpath=change.relpath),
                        )
                    continue

                try:
                    text = self._read_text(change.relpath)
                except OSError:
                    # 枚举与读取之间文件消失：降级为删除，避免残留失效记录。
                    counts["deleted"] += 1
                    synthetic = FileChange(
                        ChangeKind.DELETE,
                        change.relpath,
                        change.size,
                        change.mtime_ns,
                    )
                    self._submit_pipeline_job(
                        local_q,
                        _PipelineJob(
                            "delete", relpath=change.relpath, change=synthetic
                        ),
                    )
                    if vector_enabled:
                        self._submit_pipeline_job(
                            vector_q,
                            _PipelineJob("vector_delete", relpath=change.relpath),
                        )
                    continue

                chunks = chunk_file(change.relpath, text)
                record = FileRecord(
                    relpath=change.relpath,
                    mtime_ns=change.mtime_ns or 0,
                    size=change.size or 0,
                    sha256=self._safe_hash(change.relpath),
                    lang=_language_of(change.relpath),
                    chunk_count=len(chunks),
                    indexed_at=indexed_at,
                )
                self._submit_pipeline_job(
                    local_q,
                    _PipelineJob(
                        "upsert",
                        relpath=change.relpath,
                        text=text,
                        chunks=chunks,
                        record=record,
                        change=change,
                    ),
                )
                if vector_enabled:
                    self._submit_pipeline_job(
                        vector_q,
                        _PipelineJob(
                            "vector_upsert", relpath=change.relpath, chunks=chunks
                        ),
                    )

            # 通道排空：等两个 worker 收尾，仅检查取消与周期 checkpoint。
            # 注意：不得在此刷新心跳——嵌入阶段的推进信号必须来自向量 worker
            # 的真实完成，否则看门狗会把「向量卡死」误判为「仍在推进」。
            self._raise_if_cancelled()
            self._submit_pipeline_job(local_q, None)
            if vector_enabled:
                for _ in range(_VECTOR_PIPELINE_WORKERS):
                    self._submit_pipeline_job(vector_q, None)
            last_drain_checkpoint = time.monotonic()
            while not (local_done.is_set() and vector_done.is_set()):
                self._raise_if_cancelled()

                if (
                    local_done.is_set()
                    and not self._vector_cutoff_event.is_set()
                    and time.monotonic() - vector_stage_started
                    >= self._progressive_min_seconds
                ):
                    # T09 渐进可用：本地通道（词法+图）已全部完成、向量阶段
                    # 至少运行了 ``_progressive_min_seconds``，且「已嵌入+在飞」
                    # 覆盖率达到阈值——停止嵌入，剩余文件交后台补嵌，索引
                    # 先行 ready。按「实测嵌入进度」而非预估耗时切断，不受
                    # chunk 密度/并发数/上游限流影响；在飞文件已开始嵌入、
                    # 必然完成，计入覆盖判据保证切断时机确定（无竞速窗口）。
                    with pipeline_lock:
                        vector_done_now = pipeline_state["vector_done"]
                        inflight = pipeline_state["vector_inflight"]
                    vector_total = counts["added"] + counts["modified"]
                    covered = len(vector_done_now) + inflight
                    if (
                        vector_total > 0
                        and covered >= _VECTOR_COVERAGE_THRESHOLD * vector_total
                    ):
                        self._vector_cutoff_event.set()
                        logger.info(
                            "向量阶段达到渐进可用覆盖阈值，剩余文件延后补嵌："
                            "done=%d inflight=%d total=%d min_seconds=%.0f",
                            len(vector_done_now),
                            inflight,
                            vector_total,
                            self._progressive_min_seconds,
                        )

                if (
                    checkpoint is not None
                    and time.monotonic() - last_drain_checkpoint
                    >= _PIPELINE_CHECKPOINT_INTERVAL
                ):
                    last_drain_checkpoint = time.monotonic()
                    checkpoint = replace(
                        checkpoint,
                        phase=self._current_build_phase(),
                        files_done=self._current_build_done(),
                        updated_at=_utc_now(),
                    )
                    self._save_build_checkpoint(checkpoint)
                time.sleep(0.05)
            local_thread.join()
            for thread in vector_threads:
                if thread.is_alive():
                    thread.join()
            # 单文件项目：循环结束后若已收到取消信号，仍须在写 manifest 前退出。
            self._raise_if_cancelled()
            self._set_build_phase("lexical")
            with pipeline_lock:
                vector_done = pipeline_state["vector_done"]
            self._flush_index_prefix(
                bundle,
                applied,
                records,
                lexical_batches,
                base_dir,
                vector_done,
                vector_enabled,
            )
            self._set_build_phase("finalizing")
            self._write_manifest(
                bundle, candidates_count=candidates_count, base_dir=base_dir
            )
            if checkpoint is not None:
                self._clear_build_checkpoint()
        except _Cancelled:
            # 协作式取消：worker 侧已做前缀落盘，这里补一次（幂等）并保存进度，
            # 再向上抛出让 finally 释放锁；下次 ensure 命中 checkpoint 续建
            # （不 reset、不回退，未落盘文件重做）。
            self._stop_pipeline(
                local_q,
                vector_q,
                local_thread,
                vector_threads,
                vector_enabled,
            )
            with pipeline_lock:
                vector_done = pipeline_state["vector_done"]
            try:
                self._flush_index_prefix(
                    bundle,
                    applied,
                    records,
                    lexical_batches,
                    base_dir,
                    vector_done,
                    vector_enabled,
                )
            except Exception as exc:  # noqa: BLE001 - 落盘失败不应覆盖取消语义
                logger.warning("取消时落盘部分索引失败（已忽略）：error=%s", exc)
            if checkpoint is not None:
                self._save_build_checkpoint(
                    replace(
                        checkpoint,
                        phase=self._current_build_phase(),
                        files_done=self._current_build_done(),
                        updated_at=_utc_now(),
                    )
                )
            raise
        finally:
            self._stop_pipeline(
                local_q,
                vector_q,
                local_thread,
                vector_threads,
                vector_enabled,
            )
        result = UpdateResult(
            added=counts["added"],
            modified=counts["modified"],
            deleted=counts["deleted"],
            touched=counts["touched"],
            skipped=counts["skipped"],
            took_ms=_elapsed_ms(started),
            affected=sorted(affected),
        )
        logger.info(
            "索引增量更新完成：added=%d modified=%d deleted=%d touched=%d "
            "skipped=%d took_ms=%d",
            result.added,
            result.modified,
            result.deleted,
            result.touched,
            result.skipped,
            result.took_ms,
        )
        return result, enumeration if changed_paths is None else None

    def _submit_pipeline_job(
        self, queue_: queue.Queue, job: _PipelineJob | None
    ) -> None:
        """投递流水线作业；队列满时阻塞并协作式检查取消（背压）。"""
        while True:
            try:
                queue_.put(job, timeout=0.5)
                return
            except queue.Full:
                self._raise_if_cancelled()

    def _stop_pipeline(
        self,
        local_q: queue.Queue,
        vector_q: queue.Queue,
        local_thread: threading.Thread,
        vector_threads: list[threading.Thread],
        vector_enabled: bool,
    ) -> None:
        """向存活的 worker 投递停止哨兵并等待退出（正常/取消/异常路径兜底）。"""
        sentinel_counts = ((local_q, 1), (vector_q, len(vector_threads)))
        for queue_, count in sentinel_counts:
            if not vector_enabled and queue_ is vector_q:
                continue
            for _ in range(count):
                try:
                    queue_.put(None, timeout=0.5)
                except queue.Full:
                    pass
        for thread in (local_thread, *vector_threads):
            if thread is not threading.current_thread() and thread.is_alive():
                thread.join(timeout=5.0)

    def _announce_pipeline_progress(
        self,
        applied: list[FileChange],
        state: _PipelineState,
        lock: threading.Lock,
        vector_enabled: bool,
    ) -> None:
        """文件双通道都完成后才推进构建进度（语义同串行版的逐文件完成）。

        向量通道多消费者乱序完成，以「最长已完成前缀」计：跳过首个未在
        ``state["vector_done"]`` 的文件；向量通道不可用时以本地完成数计。
        """
        with lock:
            prefix = (
                len(applied)
                if not vector_enabled
                else self._vector_prefix_locked(applied, state["vector_done"])
            )
            if prefix <= state["announced"]:
                return
            state["announced"] = prefix
        self._advance_build_progress()

    @staticmethod
    def _vector_prefix_locked(applied: list[FileChange], vector_done: set[str]) -> int:
        """最长已完成前缀：首个向量未完成的文件之前的所有文件。"""
        prefix = 0
        for change in applied:
            if change.relpath not in vector_done:
                break
            prefix += 1
        return prefix

    def _flush_index_prefix(
        self,
        bundle: _Bundle,
        applied: list[FileChange],
        records: list[FileRecord],
        lexical_batches: list[tuple[str, list[Chunk]]],
        base_dir: Path,
        vector_done: set[str],
        vector_enabled: bool,
    ) -> None:
        """按向量通道完成集合落盘前缀，保证 filelist/词法/图与向量状态一致。

        两个通道按相同文件序投递；向量通道多消费者时可乱序完成，故以
        「首个向量未完成的文件」为界落盘，其余留待向量追平（或取消后续建
        重做）后再写，避免 filelist 已记而向量缺失的不一致窗口。
        ``vector_enabled`` 为 False 时整体落盘。
        """
        total = len(applied)
        prefix = (
            total
            if not vector_enabled
            else self._vector_prefix_locked(applied, vector_done)
        )
        if prefix <= 0:
            return
        prefix_applied = applied[:prefix]
        prefix_records = {record.relpath: record for record in records[:prefix]}
        prefix_lexical = lexical_batches[:prefix]
        if prefix_lexical:
            bundle.lexical.reindex_files(prefix_lexical)
        if prefix_applied:
            bundle.fh.apply(prefix_applied, prefix_records)
        _write_json_atomic(base_dir / _GRAPH_FILENAME, bundle.graph.to_dict())
        del applied[:prefix]
        del records[:prefix]
        del lexical_batches[:prefix]

    def _pipeline_local_worker(
        self,
        bundle: _Bundle,
        queue_: queue.Queue,
        applied: list[FileChange],
        records: list[FileRecord],
        affected: set[str],
        lexical_batches: list[tuple[str, list[Chunk]]],
        counts: dict[str, int],
        base_dir: Path,
        done: threading.Event,
        state: _PipelineState,
        lock: threading.Lock,
        vector_enabled: bool,
    ) -> None:
        """本地通道：词法重索引 + 图重建 + filelist 记录（单线程独占索引状态）。

        累积在有序结构里，落盘统一走 :meth:`_flush_index_prefix` 前缀语义；
        每处理 N 个文件尝试落盘一次控制内存；任何单文件异常只跳过该文件，
        不中止整轮构建。收尾（含取消）同样只做前缀落盘并置完成事件。
        """
        processed = 0
        try:
            while not self._cancel_event.is_set():
                try:
                    job = queue_.get(timeout=0.5)
                except queue.Empty:
                    continue
                if job is None:
                    return
                try:
                    if job.kind == "delete":
                        bundle.lexical.delete_file(job.relpath)
                        bundle.graph.remove_file(job.relpath)
                        applied.append(job.change)
                    else:
                        lexical_batches.append((job.relpath, job.chunks))
                        bundle.graph.remove_file(job.relpath)
                        bundle.graph.add_file(job.relpath, job.text)
                        records.append(job.record)
                        applied.append(job.change)
                        affected.add(job.relpath)
                        if job.change is not None and job.change.kind is ChangeKind.ADD:
                            counts["added"] += 1
                        else:
                            counts["modified"] += 1
                            self._extend_affected(bundle, job.relpath, affected)
                    processed += 1
                    with lock:
                        state["local"] += 1
                    self._announce_pipeline_progress(
                        applied, state, lock, vector_enabled
                    )
                    if processed % _PIPELINE_LOCAL_FLUSH_EVERY == 0:
                        with lock:
                            vector_done = state["vector_done"]
                        self._flush_index_prefix(
                            bundle,
                            applied,
                            records,
                            lexical_batches,
                            base_dir,
                            vector_done,
                            vector_enabled,
                        )
                except Exception as exc:  # noqa: BLE001 - 单文件失败不得中止整轮构建
                    logger.warning(
                        "本地通道处理失败（跳过该文件）：relpath=%s error=%s",
                        job.relpath,
                        exc,
                    )
        finally:
            try:
                with lock:
                    vector_done = state["vector_done"]
                self._flush_index_prefix(
                    bundle,
                    applied,
                    records,
                    lexical_batches,
                    base_dir,
                    vector_done,
                    vector_enabled,
                )
            except Exception as exc:  # noqa: BLE001 - 收尾落盘失败不影响取消语义
                logger.warning("本地通道收尾落盘失败：error=%s", exc)
            done.set()

    def _pipeline_vector_worker(
        self,
        bundle: _Bundle,
        queue_: queue.Queue,
        done: threading.Event,
        applied: list[FileChange],
        state: _PipelineState,
        lock: threading.Lock,
        vector_enabled: bool,
    ) -> None:
        """向量通道（可多消费者）：嵌入（池内并发）+ chroma upsert 落盘。"""
        try:
            while not self._cancel_event.is_set():
                try:
                    job = queue_.get(timeout=0.5)
                except queue.Empty:
                    continue
                if job is None:
                    return
                try:
                    if job.kind == "vector_delete":
                        with self._vector_channel_lock:
                            ids = self._chunk_ids_by_path.pop(job.relpath, None)
                        if ids:
                            bundle.vector.delete(sorted(ids))
                    else:
                        # 领取即计入在飞：切断判据用「完成+在飞」对齐阈值，
                        # 避免 worker 完成当前文件后立刻领走下一批导致切不断。
                        with lock:
                            state["vector_inflight"] += 1
                        try:
                            if self._vector_cutoff_event.is_set():
                                # T09 渐进可用：覆盖率达标后不再嵌入，延后
                                # 补嵌；计入 vector_done 让前缀落盘包含其
                                # 词法/图数据（与既有单文件失败路径语义一致）。
                                self._mark_vector_failure(
                                    job.relpath,
                                    error="deferred: progressive coverage",
                                )
                            else:
                                self._upsert_vectors(bundle, job.relpath, job.chunks)
                        finally:
                            with lock:
                                state["vector_inflight"] -= 1
                    with lock:
                        state["vector_done"].add(job.relpath)
                    self._announce_pipeline_progress(
                        applied, state, lock, vector_enabled
                    )
                except Exception as exc:  # noqa: BLE001 - 单文件失败不得中止整轮构建
                    logger.warning(
                        "向量通道处理失败（跳过该文件）：relpath=%s error=%s",
                        job.relpath,
                        exc,
                    )
        finally:
            done.set()

    def _delete_file(self, bundle: _Bundle, relpath: str) -> None:
        bundle.lexical.delete_file(relpath)
        bundle.graph.remove_file(relpath)
        ids = self._chunk_ids_by_path.pop(relpath, None)
        if not ids:
            return
        try:
            bundle.vector.delete(sorted(ids))
        except Exception as exc:  # noqa: BLE001 - 向量残留可被 search 过滤
            logger.warning("向量删除失败：relpath=%s error=%s", relpath, exc)

    def _upsert_vectors(
        self, bundle: _Bundle, relpath: str, chunks: list[Chunk]
    ) -> None:
        if not chunks:
            return
        embeddable = [c for c in chunks if len(c.body) <= MAX_EMBED_CHARS]
        dropped = len(chunks) - len(embeddable)
        if dropped:
            logger.warning(
                "跳过超长块（超过嵌入输入上限，不阻塞构建）：relpath=%s dropped=%d "
                "max_chars=%d",
                relpath,
                dropped,
                MAX_EMBED_CHARS,
            )
            with self._vector_channel_lock:
                self._vector_pending += dropped
        if not embeddable:
            return
        texts = [chunk.body for chunk in embeddable]
        try:
            embeddings = self._embedder.embed(texts)
        except Exception as exc:  # noqa: BLE001 - 单文件失败不得中止整轮构建
            logger.warning(
                "嵌入失败，跳过该文件向量（构建继续，稍后自动重试）："
                "relpath=%s error=%s",
                relpath,
                exc,
            )
            with self._vector_channel_lock:
                self._vector_pending += len(embeddable)
            self._mark_vector_failure(relpath, str(exc))
            return
        if len(embeddings) != len(embeddable):
            mismatch = (
                f"embedding count mismatch: expected={len(embeddable)} "
                f"got={len(embeddings)}"
            )
            logger.warning(
                "嵌入数量不匹配，跳过向量写入：relpath=%s expected=%d got=%d",
                relpath,
                len(embeddable),
                len(embeddings),
            )
            with self._vector_channel_lock:
                self._vector_pending += len(embeddable)
            self._mark_vector_failure(relpath, mismatch)
            return

        ids = [chunk.chunk_id for chunk in embeddable]
        metadatas = [
            {
                "relpath": relpath,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "symbol": chunk.symbol,
                "lang": _language_of(relpath),
                "snippet": chunk.body[:DEFAULT_MAX_CHARS],
                "truncated": len(chunk.body) > DEFAULT_MAX_CHARS,
            }
            for chunk in embeddable
        ]
        try:
            bundle.vector.upsert(ids, texts, metadatas, embeddings)
        except Exception as exc:  # noqa: BLE001
            logger.warning("向量写入失败：relpath=%s error=%s", relpath, exc)
            with self._vector_channel_lock:
                self._vector_pending += len(embeddable)
            self._mark_vector_failure(relpath, str(exc))
            return
        with self._vector_channel_lock:
            self._chunk_ids_by_path[relpath] = set(ids)
        self._clear_vector_failure(relpath)

    def _load_vector_failures(self) -> None:
        """读取上次构建遗留的嵌入失败清单（跨进程重启继续补嵌）。"""
        try:
            data = json.loads(self._vector_retry_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as exc:  # noqa: BLE001 - 清单损坏不应阻塞打开索引
            logger.warning(
                "读取向量失败清单失败：path=%s error=%s",
                self._vector_retry_path,
                exc,
            )
            return
        relpaths = data.get("relpaths") if isinstance(data, dict) else None
        if isinstance(relpaths, list):
            self._vector_failures = {p for p in relpaths if isinstance(p, str)}

    def _save_vector_failures(self) -> None:
        """把嵌入失败清单落盘；失败只告警，不影响构建结果。"""
        with self._vector_retry_lock:
            relpaths = sorted(self._vector_failures)
        try:
            payload = json.dumps({"relpaths": relpaths}, ensure_ascii=False)
            tmp = self._vector_retry_path.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self._vector_retry_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "写入向量失败清单失败：path=%s error=%s",
                self._vector_retry_path,
                exc,
            )

    def _mark_vector_failure(self, relpath: str, error: str | None = None) -> None:
        """记录嵌入失败文件；``error`` 提供时刷新最近一次错误文本。"""
        with self._vector_retry_lock:
            self._vector_failures.add(relpath)
            if error is not None:
                self._last_vector_error = error

    def _clear_vector_failure(self, relpath: str) -> None:
        with self._vector_retry_lock:
            self._vector_failures.discard(relpath)
            if not self._vector_failures:
                self._last_vector_error = None

    def _schedule_vector_retry(self) -> None:
        """构建结束后为失败文件调度补嵌重试（递增退避、循环使用、不设上限）。"""
        with self._vector_retry_lock:
            if self._closed or not self._vector_failures:
                return
            if self._vector_retry_timer is not None:
                return
            attempt = self._vector_retry_attempts
            # 退避序列用尽后固定用最长间隔循环，绝不放弃剩余文件——大项目
            # 的补嵌量可能远超三个轮次。
            delay = _VECTOR_RETRY_DELAYS[min(attempt, len(_VECTOR_RETRY_DELAYS) - 1)]
            timer = threading.Timer(delay, self._retry_vector_failures)
            timer.daemon = True
            self._vector_retry_timer = timer
            timer.start()
        logger.info(
            "已调度向量补嵌重试：delay=%.0fs attempt=%d count=%d",
            delay,
            attempt + 1,
            len(self._vector_failures),
        )

    def _retry_vector_failures(self) -> None:
        """对失败文件做一次定向增量重试；仍失败的按更长时间再排一次。"""
        with self._vector_retry_lock:
            self._vector_retry_timer = None
            pending = sorted(self._vector_failures)
            if not pending or self._closed:
                return
            self._vector_retry_attempts += 1
            attempt = self._vector_retry_attempts
        logger.info("开始向量补嵌重试：attempt=%d count=%d", attempt, len(pending))
        try:
            self._reembed_paths(pending)
        except Exception as exc:  # noqa: BLE001 - 构建忙/网络异常都稍后再试
            logger.warning("向量补嵌重试失败：error=%s", exc)
        self._save_vector_failures()
        with self._vector_retry_lock:
            still_pending = bool(self._vector_failures) and not self._closed
        if still_pending:
            self._schedule_vector_retry()

    def _reembed_paths(self, relpaths: Sequence[str]) -> None:
        """强制重新嵌入指定文件（分批取锁，批间释放，避免长时间持锁）。

        不能用 ``update()``：其哈希 diff 会把这些「内容未变、只是上次嵌入失败」
        的文件判为 SKIP，永远不会重新嵌入。锁竞争失败时立即返回，剩余文件
        交给下一轮补嵌定时器。
        """
        for start in range(0, len(relpaths), _REEMBED_BATCH_SIZE):
            batch = relpaths[start : start + _REEMBED_BATCH_SIZE]
            try:
                with self._guard():
                    self._require_open()
                    for relpath in batch:
                        if self._cancel_event.is_set():
                            return
                        try:
                            text = self._read_text(relpath)
                        except Exception as exc:  # noqa: BLE001 - 单文件失败继续
                            logger.warning(
                                "补嵌读取失败：relpath=%s error=%s",
                                relpath,
                                exc,
                            )
                            continue
                        chunks = chunk_file(relpath, text)
                        self._upsert_vectors(self._bundle, relpath, chunks)
            except Exception as exc:  # noqa: BLE001 - 撞锁等失败交下一轮
                logger.warning("补嵌批次未完成（剩余交下一轮重试）：error=%s", exc)
                return

    def _should_checkpoint(
        self, processed: int, every: int | None, last: float
    ) -> bool:
        if every is None:
            return False
        return (
            processed % every == 0
            or (time.monotonic() - last) >= _CHECKPOINT_MIN_SECONDS
        )

    def _checkpoint_every(self, files_total: int) -> int | None:
        """按项目规模决定 checkpoint 间隔；小项目不 checkpoint。"""
        if files_total < _CHECKPOINT_SMALL_LIMIT:
            return None
        if files_total < _CHECKPOINT_MEDIUM_LIMIT:
            return _CHECKPOINT_MEDIUM_EVERY
        return _CHECKPOINT_LARGE_EVERY

    def _new_build_checkpoint(self) -> _BuildCheckpoint:
        now = _utc_now()
        return _BuildCheckpoint(
            schema_version=SCHEMA_VERSION,
            project_root=os.path.normcase(str(self._project_root.root)),
            algo_version=ALGO_VERSION,
            embedding_model=self._embedding_model_name(),
            embedding_dim=self._embedding_dim_name(),
            git_head=self._project_root.git_head,
            phase="enumerating",
            started_at=now,
            updated_at=now,
            candidates_fingerprint="",
            files_total=0,
            files_done=0,
        )

    def _checkpoint_matches(self, checkpoint: _BuildCheckpoint) -> bool:
        """只有索引身份与嵌入配置完全一致才允许续建。"""
        return (
            checkpoint.project_root == os.path.normcase(str(self._project_root.root))
            and checkpoint.schema_version == SCHEMA_VERSION
            and checkpoint.algo_version == ALGO_VERSION
            and checkpoint.embedding_model == self._embedding_model_name()
            and checkpoint.embedding_dim == self._embedding_dim_name()
        )

    def _candidates_fingerprint(self, enumeration: EnumerationResult) -> str:
        digest = hashlib.sha256()
        for candidate in sorted(enumeration.files, key=lambda item: item.relpath):
            digest.update(
                (
                    f"{candidate.relpath}\t{candidate.size}\t{candidate.mtime_ns}\n"
                ).encode()
            )
        return digest.hexdigest()

    def _load_build_checkpoint(self) -> _BuildCheckpoint | None:
        path = self._paths.build_progress
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return _BuildCheckpoint(**data)
        except FileNotFoundError:
            return None
        except Exception as exc:  # noqa: BLE001 - 损坏的进度文件按全量重建处理
            logger.warning(
                "读取构建进度文件失败，按全量重建处理：path=%s error=%s", path, exc
            )
            return None

    def _save_build_checkpoint(self, checkpoint: _BuildCheckpoint) -> None:
        path = self._paths.build_progress
        try:
            payload = json.dumps(asdict(checkpoint), ensure_ascii=False)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入构建进度文件失败：path=%s error=%s", path, exc)

    def _clear_build_checkpoint(self) -> None:
        try:
            self._paths.build_progress.unlink(missing_ok=True)
        except OSError as exc:  # pragma: no cover - 只读目录等异常
            logger.warning(
                "删除构建进度文件失败：path=%s error=%s",
                self._paths.build_progress,
                exc,
            )

    def _flush_index_batches(
        self,
        bundle: _Bundle,
        applied: list[FileChange],
        records: dict[str, FileRecord],
        lexical_batches: list[tuple[str, list[Chunk]]],
        base_dir: Path,
    ) -> None:
        """把当前批次落到三路索引；用于 checkpoint 与最终收尾共用。"""
        if lexical_batches:
            bundle.lexical.reindex_files(lexical_batches)
            lexical_batches.clear()
        if applied or records:
            bundle.fh.apply(applied, records)
            applied.clear()
            records.clear()
        _write_json_atomic(base_dir / _GRAPH_FILENAME, bundle.graph.to_dict())

    def _extend_affected(
        self, bundle: _Bundle, relpath: str, affected: set[str]
    ) -> None:
        try:
            impact: ImpactResult = bundle.graph.impact(relpath)
        except Exception as exc:  # noqa: BLE001 - 影响域只是附加信息
            logger.warning("影响域计算失败：relpath=%s error=%s", relpath, exc)
            return
        for item in (*impact.upstream, *impact.downstream):
            affected.add(item.relpath)

    def _write_manifest(
        self, bundle: _Bundle, *, candidates_count: int | None, base_dir: Path
    ) -> None:
        manifest = load_manifest(base_dir / _MANIFEST_FILENAME)
        if manifest is None:
            manifest = IndexManifest.new(
                self._project_root.root,
                self._project_root.mode,
                git_head=self._project_root.git_head,
                branch=self._project_root.branch,
                embedding_model=self._embedding_model_name(),
                embedding_dim=self._embedding_dim_name(),
            )
        manifest.schema_version = SCHEMA_VERSION
        manifest.algo_version = ALGO_VERSION
        manifest.git_head = self._project_root.git_head
        manifest.branch = self._project_root.branch
        manifest.embedding_model = self._embedding_model_name()
        manifest.embedding_dim = self._embedding_dim_name()
        manifest.channels = ChannelStates(
            lexical="ok",
            graph="ok",
            vector="ok" if self._vector_available() else "unavailable",
        )
        if candidates_count is None:
            # 定向增量不枚举全量，沿用清单里的候选总数；无清单时退回已索引数。
            files_total = manifest.stats.files_total or bundle.fh.count()
        else:
            files_total = candidates_count
        manifest.stats = IndexStats(
            files_total=files_total,
            files_indexed=bundle.fh.count(),
            files_pending=0,
            size_bytes=_dir_size(base_dir),
            lexical_chunks=bundle.lexical.count(),
        )
        manifest.updated_at = _utc_now()
        write_manifest(base_dir / _MANIFEST_FILENAME, manifest)

    # ------------------------------------------------------------------
    # search
    # ------------------------------------------------------------------
    def search(
        self,
        query: str,
        *,
        mode: str = "hybrid",
        top_k: int = 10,
        path_filter: str | None = None,
        expand: int = 0,
    ) -> SearchResponse:
        """融合检索。

        Args:
            query: 查询文本；空白查询直接返回空结果。
            mode: ``hybrid`` / ``lexical`` / ``vector`` / ``graph``。
            top_k: 返回上限。
            path_filter: 对 ``relpath`` 做子串过滤。
            expand: 预留的上下文扩展跳数；本版本仅支持 ``0``。

        Raises:
            ValueError: ``mode`` 未知、``top_k`` 非正或 ``expand`` 非 0。
        """
        if expand != 0:
            raise ValueError(f"本期仅支持 expand=0，收到：{expand}")
        if mode not in ("hybrid", "lexical", "vector", "graph"):
            raise ValueError(f"未知检索模式：{mode!r}")
        if top_k < 1:
            raise ValueError(f"top_k 必须为正整数：{top_k}")

        started = time.perf_counter()
        lexical_ms = 0
        vector_ms = 0
        graph_ms = 0
        stale_retries = 0
        if not query or not query.strip():
            return SearchResponse(
                query=query,
                mode=mode,
                took_ms=_elapsed_ms(started),
                results=[],
                degraded=None,
            )

        outcome = self._search_once(
            query, mode=mode, top_k=top_k, path_filter=path_filter
        )
        results = outcome.results
        degraded = outcome.degraded
        lexical_ms = outcome.lexical_ms
        vector_ms = outcome.vector_ms
        graph_ms = outcome.graph_ms

        # 回源发现的 stale 文件：必须退出 _guard() 后再同步增量重建（filelock
        # 不可重入），否则会自锁。整次检索最多重建重搜 1 轮；仍 stale 则清空
        # 可疑片段并降级返回，绝不无限循环。
        if outcome.stale:
            stale = outcome.stale
            try:
                self.update(changed_paths=stale)
            except Exception as exc:  # noqa: BLE001 - 刷新失败不得中断检索
                logger.warning(
                    "检索回源发现 stale，但当场重建失败：paths=%s error=%s",
                    stale,
                    exc,
                )
                results = _blank_stale_snippets(results, stale)
                degraded = _merge_reason(
                    degraded, f"stale: refresh failed ({len(stale)} path(s))"
                )
            else:
                stale_retries += 1
                retried = self._search_once(
                    query, mode=mode, top_k=top_k, path_filter=path_filter
                )
                results = retried.results
                degraded = retried.degraded
                lexical_ms = retried.lexical_ms
                vector_ms = retried.vector_ms
                graph_ms = retried.graph_ms
                if retried.stale:
                    results = _blank_stale_snippets(results, retried.stale)
                    degraded = _merge_reason(
                        degraded,
                        (f"stale: refresh incomplete ({len(retried.stale)} path(s))"),
                    )

        return SearchResponse(
            query=query,
            mode=mode,
            took_ms=_elapsed_ms(started),
            results=results,
            degraded=degraded,
            lexical_ms=lexical_ms,
            vector_ms=vector_ms,
            graph_ms=graph_ms,
            stale_retries=stale_retries,
        )

    def _search_once(
        self,
        query: str,
        *,
        mode: str,
        top_k: int,
        path_filter: str | None,
    ) -> _SearchOnceOutcome:
        """在 ``_guard()`` 内完成一次纯读检索。

        Returns:
            结果、降级原因、需回源重建的 stale 路径与逐通道耗时；stale
            路径已去重排序。
        """
        with self._guard():
            self._require_open()
            rankings: dict[str, list[str]] = {}
            lexical_hits: dict[str, LexicalHit] = {}
            vector_meta: dict[str, dict[str, object]] = {}
            degraded: str | None = None
            lexical_ms = 0
            vector_ms = 0
            graph_ms = 0

            if mode in ("hybrid", "lexical", "graph"):
                channel_started = time.perf_counter()
                hits = self._bundle.lexical.search(query, limit=top_k * 2)
                lexical_ms = _elapsed_ms(channel_started)
                for hit in hits:
                    lexical_hits[hit.chunk_id] = hit
                if lexical_hits:
                    rankings["lexical"] = sorted(lexical_hits)

            if mode in ("hybrid", "vector"):
                channel_started = time.perf_counter()
                vector_hits, reason = self._vector_search(query, top_k)
                vector_ms = _elapsed_ms(channel_started)
                if reason is not None:
                    degraded = reason
                for hit in vector_hits:
                    vector_meta.setdefault(hit.id, dict(hit.metadata))
                if vector_hits:
                    rankings["vector"] = sorted(vector_meta)

            if mode in ("hybrid", "graph"):
                channel_started = time.perf_counter()
                graph_ids = self._graph_ranking(lexical_hits)
                graph_ms = _elapsed_ms(channel_started)
                if graph_ids:
                    rankings["graph"] = graph_ids

            fused = reciprocal_rank_fusion(rankings)
            sources = merge_sources(rankings)
            results: list[SearchHit] = []
            for fused_hit in fused:
                hit = self._build_hit(fused_hit, sources, lexical_hits, vector_meta)
                if hit is None:
                    continue
                if path_filter and path_filter not in hit.path:
                    continue
                results.append(hit)
                if len(results) >= top_k:
                    break

            stale = self.stale_paths(results) if results else []
            if results:
                self._schedule_stale_refresh(results, stale=stale)
            return _SearchOnceOutcome(
                results=results,
                degraded=degraded,
                stale=stale,
                lexical_ms=lexical_ms,
                vector_ms=vector_ms,
                graph_ms=graph_ms,
            )

    def _vector_search(
        self, query: str, top_k: int
    ) -> tuple[list[VectorHit], str | None]:
        """执行向量检索；仅 ``NullEmbedder`` 降级为空结果，其余失败向上冒泡。

        ``NullEmbedder`` 代表未启用向量路的场景，返回 ``vector: unavailable``
        降级原因而不抛异常。真实嵌入器（``LLMEmbedder``）的查询向量化或底层
        向量查询失败都不再降级，异常直接冒泡由上层处理（对应 HTTP 500）。
        """
        if isinstance(self._embedder, NullEmbedder):
            return [], "vector: embedder unavailable (NullEmbedder)"
        embeddings = self._embedder.embed([query])
        if not embeddings or not embeddings[0]:
            return [], "vector: empty query embedding"
        hits = self._bundle.vector.query(embeddings[0], top_k=top_k * 2)
        return hits, None

    def _graph_ranking(self, lexical_hits: dict[str, LexicalHit]) -> list[str]:
        """基于词法命中路径的 1 跳邻居扩展图通道排名。"""
        by_path: dict[str, list[str]] = {}
        symbolic_paths: set[str] = set()
        for hit in lexical_hits.values():
            by_path.setdefault(hit.relpath, []).append(hit.chunk_id)
            if hit.symbol:
                symbolic_paths.add(hit.relpath)
        found: set[str] = set()
        for relpath in symbolic_paths:
            for neighbor in self._bundle.graph.neighbors(relpath):
                found.update(by_path.get(neighbor, []))
        return sorted(found)

    def _build_hit(
        self,
        fused_hit: FusionHit,
        sources: dict[str, list[str]],
        lexical_hits: dict[str, LexicalHit],
        vector_meta: dict[str, dict[str, object]],
    ) -> SearchHit | None:
        """把融合结果组装为 :class:`SearchHit`。"""
        lexical = lexical_hits.get(fused_hit.key)
        meta = vector_meta.get(fused_hit.key)
        if lexical is not None:
            relpath: str | None = lexical.relpath
        else:
            relpath = _as_str(meta, "relpath")
        if not relpath:
            return None

        start_line = (
            lexical.start_line
            if lexical is not None
            else _as_int(meta, "start_line", default=1)
        )
        end_line = (
            lexical.end_line
            if lexical is not None
            else _as_int(meta, "end_line", default=start_line)
        )
        if lexical is not None:
            symbol: str | None = lexical.symbol
        else:
            symbol = _as_str(meta, "symbol")
        if lexical is not None:
            snippet, truncated = self._read_snippet(relpath, start_line, end_line)
        else:
            snippet = _as_str(meta, "snippet") or ""
            truncated = bool(meta.get("truncated")) if meta is not None else False
            if not snippet:
                snippet, fallback_truncated = self._read_snippet(
                    relpath, start_line, end_line
                )
                truncated = truncated or fallback_truncated

        return SearchHit(
            chunk_id=fused_hit.key,
            path=relpath,
            start_line=start_line,
            end_line=end_line,
            snippet=snippet,
            truncated=truncated,
            sources=list(sources.get(fused_hit.key, [])),
            ranks=dict(fused_hit.ranks),
            score=fused_hit.score,
            symbol=symbol,
            language=_language_of(relpath),
        )

    def _read_snippet(
        self, relpath: str, start_line: int, end_line: int
    ) -> tuple[str, bool]:
        """从磁盘读取行区间作为片段；返回 ``(片段, 是否截断)``。"""
        try:
            text = self._read_text(relpath)
        except OSError:
            return "", False
        lines = text.splitlines()
        start = max(1, start_line)
        end = max(start, min(end_line, len(lines) or start))
        body = "\n".join(lines[start - 1 : end])[:SNIPPET_SCAN_CHARS]
        truncated = len(body) >= SNIPPET_SCAN_CHARS
        if len(body) > DEFAULT_MAX_CHARS:
            body = body[:DEFAULT_MAX_CHARS]
            truncated = True
        return body, truncated

    # ------------------------------------------------------------------
    # stale 校验
    # ------------------------------------------------------------------
    def stale_paths(self, hits: Sequence[SearchHit]) -> list[str]:
        """只读校验命中文件的 mtime/大小，返回与索引记录不一致的路径。

        检索热路径只做 stat，不写索引；确需刷新时由 :meth:`search` 合并到
        后台去抖任务，避免放大检索延迟或破坏只读语义。
        """
        records = self._bundle.fh.load()
        stale: set[str] = set()
        for hit in hits:
            record = records.get(hit.path)
            try:
                stat = self._abs_path(hit.path).stat()
            except OSError:
                if record is not None:
                    stale.add(hit.path)
                continue
            if (
                record is None
                or record.mtime_ns != stat.st_mtime_ns
                or record.size != stat.st_size
            ):
                stale.add(hit.path)
        return sorted(stale)

    def _schedule_stale_refresh(
        self,
        hits: Sequence[SearchHit],
        *,
        stale: Sequence[str] | None = None,
    ) -> None:
        """命中 stale 时合并到去抖后台任务定向刷新；任何失败都只记日志。

        ``stale`` 已由调用方算好时直接复用，避免重复加载文件清单。
        """
        try:
            resolved = list(stale) if stale is not None else self.stale_paths(hits)
        except Exception as exc:  # noqa: BLE001 - 校验失败不得影响检索
            logger.warning("命中 stale 校验失败（已忽略）：error=%s", exc)
            return
        if not resolved:
            return
        with self._stale_lock:
            if self._closed:
                return
            self._stale_pending.update(resolved)
            if self._stale_timer is not None:
                self._stale_timer.cancel()
            timer = threading.Timer(STALE_REFRESH_DEBOUNCE_SECONDS, self._refresh_stale)
            timer.daemon = True
            self._stale_timer = timer
        timer.start()

    def _refresh_stale(self) -> None:
        """后台定向刷新命中 stale 的文件。"""
        with self._stale_lock:
            self._stale_timer = None
            paths = sorted(self._stale_pending)
            self._stale_pending.clear()
            if self._closed or not paths:
                return
        try:
            self.update(changed_paths=paths)
        except Exception as exc:  # noqa: BLE001 - 触发失败不得上抛
            logger.warning(
                "命中 stale 定向更新失败（已忽略）：paths=%s error=%s", paths, exc
            )
        else:
            logger.info("命中 stale 已异步定向更新：paths=%s", paths)

    # ------------------------------------------------------------------
    # status / rebuild / cancel
    # ------------------------------------------------------------------
    def status(self) -> IndexStatus:
        """返回当前索引的状态快照。

        构建进行中时直接返回轻量快照，不等待构建线程释放进程锁/文件锁，
        否则首次全量建索引期间 ``GET /retrieval/index/status`` 会一直挂起。
        """
        building = self._building_status()
        if building is not None:
            return building
        # 只读快照不持写锁：构建线程持锁数小时，status 若排队等锁就必然
        # 5 秒超时（index busy）。读 manifest/目录不依赖数据库连接，可并发。
        self._require_open()
        return self._build_status_light()

    def _build_status_light(self) -> IndexStatus:
        """非构建期的轻量状态快照：不枚举候选文件。

        ``status`` 会被前端高频轮询；旧实现每次调用都 ``enumerate_files``
        全量扫描数万文件并持锁约 40 秒，多个轮询互相排队后表现为
        ``index busy`` / 页面持续报错。候选总数改用 manifest 已落盘统计，
        已索引数取 manifest 落盘统计，全部为毫秒级读取且不碰索引数据库连接
        （构建 ``_reset_indexes`` 会关闭/重开连接，读 ``self._bundle`` 会抛
        「文件清单已关闭」）。
        """
        manifest = load_manifest(self._manifest_path)
        if manifest is not None:
            files_total = manifest.stats.files_total
            files_indexed = manifest.stats.files_indexed
        else:
            files_total = 0
            files_indexed = 0
        files_pending = max(0, files_total - files_indexed)
        head, _ = self._current_identity()
        head_changed = (
            manifest is not None
            and manifest.git_head is not None
            and head is not None
            and manifest.git_head != head
        )
        if self._rebuilding:
            state = IndexState.BUILDING.value
        elif self._last_error is not None:
            # 失败/看门狗中止优先于「无清单」：否则首次构建失败会被误报为 absent。
            state = IndexState.ERROR.value
        elif manifest is None:
            state = IndexState.ABSENT.value
        elif files_pending > 0:
            state = IndexState.STALE.value
        else:
            state = IndexState.READY.value
        with self._vector_retry_lock:
            vector_failed_count = len(self._vector_failures)
            vector_retry_attempts = self._vector_retry_attempts
            last_vector_error = self._last_vector_error
        return IndexStatus(
            workspace=str(self._working_dir),
            project_root=str(self._project_root.root),
            mode=self._project_root.mode,
            state=state,
            files_total=files_total,
            files_indexed=files_indexed,
            files_pending=files_pending,
            files_skipped=0,
            size_bytes=_dir_size(self._active_dir),
            schema_version=(
                manifest.schema_version if manifest is not None else SCHEMA_VERSION
            ),
            algo_version=(
                manifest.algo_version if manifest is not None else ALGO_VERSION
            ),
            embedding_model=(
                manifest.embedding_model
                if manifest is not None
                else self._embedding_model_name()
            ),
            channels=(
                manifest.channels.model_dump()
                if manifest is not None
                else ChannelStates().model_dump()
            ),
            gitignore=self._gitignore,
            updated_at=manifest.updated_at if manifest is not None else "",
            last_error=self._last_error,
            head_changed=head_changed,
            vector_failed_count=vector_failed_count,
            vector_retry_attempts=vector_retry_attempts,
            last_vector_error=last_vector_error,
        )

    def _building_status(self) -> IndexStatus | None:
        """构建中返回轻量状态快照；跨实例可见，未构建或已关闭时为 ``None``。

        进度优先取进程级登记表：构建由任一实例发起时，其余实例（含设置页
        status 查询新建的那个）都能立即看到 building 进度，不必退到
        「持锁 + 全量枚举」的慢路径。
        """
        progress: _BuildProgress | None = None
        first_build = False
        building_since = ""
        files_total = 0
        files_indexed = 0
        phase = "enumerating"
        with _BUILD_REGISTRY_LOCK:
            progress = _BUILD_REGISTRY.get(self._build_key)
            if progress is not None:
                first_build = progress.first_build
                building_since = progress.building_since
                files_total = progress.files_total
                files_indexed = progress.files_indexed
                phase = progress.phase
        if progress is None:
            with self._build_lock:
                if not self._building or self._closed:
                    return None
                first_build = self._first_build
                building_since = self._building_since or ""
                files_total = self._build_files_total
                files_indexed = self._build_files_indexed
                phase = self._build_phase
        elif self._closed:
            return None
        with self._vector_retry_lock:
            vector_failed_count = len(self._vector_failures)
            vector_retry_attempts = self._vector_retry_attempts
            last_vector_error = self._last_vector_error
        return IndexStatus(
            workspace=str(self._working_dir),
            project_root=str(self._project_root.root),
            mode=self._project_root.mode,
            state=IndexState.BUILDING.value,
            # 构建期间清单尚未落盘：进度以「已处理候选文件数」逼近。
            files_total=files_total,
            files_indexed=files_indexed,
            files_pending=max(0, files_total - files_indexed),
            files_skipped=0,
            size_bytes=0,
            schema_version=SCHEMA_VERSION,
            algo_version=ALGO_VERSION,
            embedding_model=self._embedding_model_name(),
            channels=ChannelStates().model_dump(),
            gitignore=self._gitignore,
            updated_at=building_since,
            last_error=None,
            head_changed=False,
            first_build=first_build,
            building_since=building_since,
            phase=phase,
            vector_failed_count=vector_failed_count,
            vector_retry_attempts=vector_retry_attempts,
            last_vector_error=last_vector_error,
        )

    def _begin_build(self, *, first: bool) -> None:
        """标记一次全量构建开始；``first`` 表示没有任何既有清单。"""
        building_since = _utc_now()
        # 每次构建开始重置取消信号与看门狗原因，避免上一轮残留误杀新构建。
        self._cancel_event.clear()
        self._cancel_reason = None
        self._watchdog_triggered = False
        with self._build_lock:
            self._building = True
            self._first_build = first
            self._building_since = building_since
            self._build_files_total = 0
            self._build_files_indexed = 0
            self._build_phase = "enumerating"
            self._build_heartbeat_at = time.monotonic()
        with _BUILD_REGISTRY_LOCK:
            _BUILD_REGISTRY[self._build_key] = _BuildProgress(
                owner=id(self),
                first_build=first,
                building_since=building_since,
                phase="enumerating",
            )
        self._start_watchdog()

    def _set_build_phase(self, phase: str) -> None:
        """更新构建阶段；非构建期（增量 update）不生效。"""
        with self._build_lock:
            if not self._building:
                return
            self._build_phase = phase
            self._build_heartbeat_at = time.monotonic()
        with _BUILD_REGISTRY_LOCK:
            progress = _BUILD_REGISTRY.get(self._build_key)
            if progress is not None and progress.owner == id(self):
                progress.phase = phase

    def _set_build_total(self, total: int) -> None:
        """记录本次全量构建的候选文件总数。"""
        with self._build_lock:
            if not self._building:
                return
            self._build_files_total = total
            self._build_heartbeat_at = time.monotonic()
        with _BUILD_REGISTRY_LOCK:
            progress = _BUILD_REGISTRY.get(self._build_key)
            if progress is not None and progress.owner == id(self):
                progress.files_total = total

    def _advance_build_progress(self) -> None:
        """推进构建进度并刷新心跳；非构建期（增量更新）不做任何事。"""
        with self._build_lock:
            if not self._building:
                return
            self._build_files_indexed += 1
            indexed = self._build_files_indexed
            self._build_heartbeat_at = time.monotonic()
        with _BUILD_REGISTRY_LOCK:
            progress = _BUILD_REGISTRY.get(self._build_key)
            if progress is not None and progress.owner == id(self):
                progress.files_indexed = indexed

    def _touch_build_heartbeat(self) -> None:
        """仅刷新心跳而不推进计数；用于续建时已落盘文件的 SKIP/DELETE。"""
        with self._build_lock:
            if self._building:
                self._build_heartbeat_at = time.monotonic()

    def _seed_build_progress(self, done: int) -> None:
        """续建时以既有 ``files_done`` 为进度基数，保证进度不回退。"""
        with self._build_lock:
            if not self._building:
                return
            self._build_files_indexed = done
            self._build_heartbeat_at = time.monotonic()
        with _BUILD_REGISTRY_LOCK:
            progress = _BUILD_REGISTRY.get(self._build_key)
            if progress is not None and progress.owner == id(self):
                progress.files_indexed = done

    def _current_build_done(self) -> int:
        with self._build_lock:
            return self._build_files_indexed

    def _current_build_phase(self) -> str:
        with self._build_lock:
            return self._build_phase

    def _raise_if_cancelled(self) -> None:
        """协作式取消检查：仅构建进行中且收到取消信号时抛出内部异常。"""
        if (self._building or self._rebuilding) and self._cancel_event.is_set():
            raise _Cancelled(self._cancel_reason or "索引构建已被取消")

    def _persist_cancelled_progress(
        self,
        bundle: _Bundle,
        applied: list[FileChange],
        records: dict[str, FileRecord],
        lexical_batches: list[tuple[str, list[Chunk]]],
        base_dir: Path,
        checkpoint: _BuildCheckpoint | None,
    ) -> None:
        """取消时落盘已处理批次并保存进度，供下次 ``ensure`` 续建。

        落盘失败只告警，不影响取消语义（最坏是下次从更早的 checkpoint 续建）。
        """
        try:
            self._flush_index_batches(
                bundle, applied, records, lexical_batches, base_dir
            )
        except Exception as exc:  # noqa: BLE001 - 落盘失败不应覆盖取消
            logger.warning("取消时落盘部分索引失败（已忽略）：error=%s", exc)
        if checkpoint is not None:
            self._save_build_checkpoint(
                replace(
                    checkpoint,
                    phase=self._current_build_phase(),
                    files_done=self._current_build_done(),
                    updated_at=_utc_now(),
                )
            )

    def _start_watchdog(self) -> None:
        """启动构建看门狗后台线程；重复调用不会叠加线程。"""
        with self._watchdog_lock:
            if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
                return
            self._watchdog_stop.clear()
            thread = threading.Thread(
                target=self._watchdog_loop,
                args=(self._watchdog_interval,),
                name="index-watchdog",
                daemon=True,
            )
            self._watchdog_thread = thread
        thread.start()

    def _stop_watchdog(self) -> None:
        """停止看门狗线程并等待其退出；可由任意线程安全调用。"""
        with self._watchdog_lock:
            thread = self._watchdog_thread
            self._watchdog_thread = None
            self._watchdog_stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def _watchdog_loop(self, interval: float) -> None:
        while not self._watchdog_stop.wait(interval):
            try:
                self._watchdog_tick()
            except Exception as exc:  # noqa: BLE001 - 看门狗自身故障不得影响构建
                logger.warning("构建看门狗检查失败（已忽略）：error=%s", exc)

    def _watchdog_tick(self) -> None:
        """单次检查：``building`` 且心跳超过当前阶段阈值则记 warning 并取消。"""
        with self._build_lock:
            if not self._building or self._closed:
                return
            if self._cancel_event.is_set():
                return
            phase = self._build_phase
            last_heartbeat = self._build_heartbeat_at
        threshold = self._watchdog_thresholds.get(
            phase, self._watchdog_default_threshold
        )
        if threshold is None:
            return
        idle = time.monotonic() - last_heartbeat
        if idle < threshold:
            return
        reason = (
            f"索引构建在 {phase} 阶段超过 {int(threshold)} 秒无进度，"
            "看门狗已中止（可从断点续建）"
        )
        logger.warning(
            "构建看门狗触发中止：root=%s phase=%s idle=%.1fs threshold=%.0fs",
            self._project_root.root,
            phase,
            idle,
            threshold,
        )
        self._cancel_reason = reason
        self._watchdog_triggered = True
        self._cancel_event.set()

    def _end_build(self) -> None:
        """清除构建期标记与进程级登记项，并停止看门狗。"""
        with self._build_lock:
            self._building = False
            self._first_build = False
            self._building_since = None
            self._build_files_total = 0
            self._build_files_indexed = 0
        with _BUILD_REGISTRY_LOCK:
            progress = _BUILD_REGISTRY.get(self._build_key)
            if progress is not None and progress.owner == id(self):
                _BUILD_REGISTRY.pop(self._build_key, None)
        self._stop_watchdog()

    def _build_status(self, enumeration: EnumerationResult | None) -> IndexStatus:
        """构造状态快照；``enumeration`` 非空时复用同一次全量枚举结果。"""
        manifest = load_manifest(self._manifest_path)
        if enumeration is None:
            enumeration = enumerate_files(self._project_root)
        records = self._bundle.fh.load()
        indexed_in_candidates = sum(
            1 for candidate in enumeration.files if candidate.relpath in records
        )
        files_pending = len(enumeration.files) - indexed_in_candidates
        files_skipped = sum(enumeration.skipped.values())
        head, _ = self._current_identity()
        head_changed = (
            manifest is not None
            and manifest.git_head is not None
            and head is not None
            and manifest.git_head != head
        )
        if self._rebuilding:
            state = IndexState.BUILDING.value
        elif self._last_error is not None:
            # 失败/看门狗中止优先于「无清单」：否则首次构建失败会被误报为 absent。
            state = IndexState.ERROR.value
        elif manifest is None:
            state = IndexState.ABSENT.value
        elif files_pending > 0:
            state = IndexState.STALE.value
        else:
            state = IndexState.READY.value
        with self._vector_retry_lock:
            vector_failed_count = len(self._vector_failures)
            vector_retry_attempts = self._vector_retry_attempts
            last_vector_error = self._last_vector_error
        return IndexStatus(
            workspace=str(self._working_dir),
            project_root=str(self._project_root.root),
            mode=self._project_root.mode,
            state=state,
            files_total=len(enumeration.files),
            files_indexed=self._bundle.fh.count(),
            files_pending=max(0, files_pending),
            files_skipped=files_skipped,
            size_bytes=_dir_size(self._active_dir),
            schema_version=(
                manifest.schema_version if manifest is not None else SCHEMA_VERSION
            ),
            algo_version=(
                manifest.algo_version if manifest is not None else ALGO_VERSION
            ),
            embedding_model=(
                manifest.embedding_model
                if manifest is not None
                else self._embedding_model_name()
            ),
            channels=(
                manifest.channels.model_dump()
                if manifest is not None
                else ChannelStates().model_dump()
            ),
            gitignore=self._gitignore,
            updated_at=manifest.updated_at if manifest is not None else "",
            last_error=self._last_error,
            head_changed=head_changed,
            vector_failed_count=vector_failed_count,
            vector_retry_attempts=vector_retry_attempts,
            last_vector_error=last_vector_error,
        )

    def rebuild(self) -> IndexStatus:
        """在全新版本目录重建后仅原子切换 ``current`` 指针；失败保留旧索引。

        Returns:
            状态快照。构建/切换失败时不抛异常，旧索引保持可用并继续
            ``ready``（首次无索引时除外，此时为 ``absent``）。
        """
        started_at = now_iso()
        started = time.perf_counter()
        status: IndexStatus | None = None
        error: str | None = None
        with self._guard():
            self._require_open()
            self._begin_build(first=load_manifest(self._manifest_path) is None)
            try:
                status = self._rebuild_locked()
            except Exception as exc:
                error = str(exc)
                raise
            finally:
                self._end_build()
        self._record_index_maintenance(started_at, started, status=status, error=error)
        logger.info(
            "[index-maintain] source=rebuild took_ms=%d root=%s",
            _elapsed_ms(started),
            self._project_root.root,
        )
        self._save_vector_failures()
        self._schedule_vector_retry()
        self._clear_build_checkpoint()
        return status

    def _rebuild_locked(self) -> IndexStatus:
        """在调用方持有 ``_guard()`` 时执行重建主体。

        重建不再移动正式目录中的任何文件：新内容写入独立的 ``v-<ts>/``，
        成功后才原子替换 ``current`` 指针。因此其它实例常开的 ``filelist.db``
        不会导致 ``os.replace`` 失败，失败时活动版本也始终完整。
        """
        self._rebuilding = True
        self._cancel_event.clear()
        # 重建失败不代表既有索引坏了；恢复原错误态，避免把 ready 误报为 error。
        previous_error = self._last_error
        new_dir = new_version_dir(self._paths)
        new_bundle: _Bundle | None = None
        try:
            if new_dir.exists():
                shutil.rmtree(new_dir)
            new_dir.mkdir(parents=True)
            new_bundle = self._open_bundle(new_dir)
            result, _ = self._run_update(new_bundle, None, base_dir=new_dir)
            logger.info(
                "版本索引构建完成：version=%s affected=%d",
                new_dir.name,
                len(result.affected),
            )
            self._close_bundle(new_bundle)
            new_bundle = None
        except _Cancelled as exc:
            logger.warning("重建已取消：root=%s", self._project_root.root)
            self._cleanup(new_bundle, new_dir)
            if self._watchdog_triggered:
                # 看门狗中止属于故障态：必须暴露 error + last_error，不得停在 building。
                self._last_error = str(exc) or "索引重建被看门狗中止"
            else:
                # 用户主动取消不代表既有索引损坏，恢复原错误态。
                self._last_error = previous_error
            self._rebuilding = False
            return self._build_status(None)
        except Exception:  # noqa: BLE001 - rebuild 以状态对象汇报失败
            logger.exception("重建失败，保留旧索引：root=%s", self._project_root.root)
            self._cleanup(new_bundle, new_dir)
            self._last_error = previous_error
            self._rebuilding = False
            return self._build_status(None)

        # 先独立打开一次新版本做完整性校验，再切换指针；校验失败仍可回滚。
        try:
            new_bundle = self._open_bundle(new_dir)
        except Exception:  # noqa: BLE001
            logger.exception("重建产物无法打开，保留旧索引：version=%s", new_dir.name)
            shutil.rmtree(new_dir, ignore_errors=True)
            self._last_error = previous_error
            self._rebuilding = False
            return self._build_status(None)

        try:
            write_current_pointer(self._paths, new_dir.name)
        except Exception:  # noqa: BLE001 - 指针未切换即回滚
            logger.exception("索引指针切换失败，保留旧索引：version=%s", new_dir.name)
            self._cleanup(new_bundle, new_dir)
            self._last_error = previous_error
            self._rebuilding = False
            return self._build_status(None)

        old_bundle = self._bundle
        old_dir = self._active_dir
        self._bundle = new_bundle
        self._active_dir = new_dir
        new_bundle = None
        self._chunk_ids_by_path.clear()
        self._close_bundle(old_bundle)
        self._last_error = None
        self._rebuilding = False
        self._prune_old_versions(keep=new_dir.name)
        logger.info(
            "索引已切换到新版本：version=%s previous=%s",
            new_dir.name,
            old_dir.name,
        )
        return self._build_status(None)

    def cancel(self) -> bool:
        """请求中止正在进行的重建；无重建进行时返回 ``False``。"""
        if not self._rebuilding:
            return False
        self._cancel_event.set()
        return True

    def _prune_old_versions(self, *, keep: str) -> None:
        """清理过旧的版本目录，保留当前版本与最近一个旧版本。

        旧版本可能仍被其它进程的 SQLite 连接占用，Windows 上删除会失败；
        这里保守地忽略失败，留待下次切换再清。
        """
        versions = list_version_dirs(self._paths)
        keep_names = {keep}
        previous = [entry.name for entry in reversed(versions) if entry.name != keep]
        keep_names.update(previous[:_KEEP_PREVIOUS_VERSIONS])
        for entry in versions:
            if entry.name in keep_names:
                continue
            try:
                shutil.rmtree(entry)
                logger.info("已清理旧索引版本：version=%s", entry.name)
            except OSError as exc:
                logger.warning(
                    "旧索引版本清理失败（可能仍被占用）：version=%s error=%s",
                    entry.name,
                    exc,
                )

    def _cleanup(self, bundle: _Bundle | None, version_dir: Path) -> None:
        if bundle is not None:
            self._close_bundle(bundle)
        shutil.rmtree(version_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _record_index_maintenance(
        self,
        started_at: str,
        started: float,
        *,
        status: IndexStatus | None,
        error: str | None,
    ) -> None:
        """旁路记录一次 ensure/rebuild；任何失败只记日志。"""
        try:
            get_telemetry().record_index_maintenance(
                project_root=str(self._project_root.root),
                started_at=started_at,
                finished_at=now_iso(),
                took_ms=_elapsed_ms(started),
                state=status.state if status is not None else None,
                files_indexed=status.files_indexed if status is not None else None,
                files_total=status.files_total if status is not None else None,
                channels=status.channels if status is not None else None,
                embedding_model=(
                    status.embedding_model if status is not None else None
                ),
                error=error or (status.last_error if status is not None else None),
            )
        except Exception as exc:  # noqa: BLE001 - 遥测不得影响索引主流程
            logger.warning(
                "索引维护遥测记录失败（已忽略）：root=%s error=%s",
                self._project_root.root,
                exc,
            )

    @property
    def _workdir(self) -> Path:
        return self._project_root.workdir or self._project_root.root

    @property
    def _manifest_path(self) -> Path:
        """当前活动版本目录下的清单路径。"""
        return self._active_dir / _MANIFEST_FILENAME

    def _read_text(self, relpath: str) -> str:
        path = self._abs_path(relpath)
        return path.read_text(encoding="utf-8", errors="replace")

    def _abs_path(self, relpath: str) -> Path:
        return self._workdir.joinpath(*PurePosixPath(relpath).parts)

    def _safe_hash(self, relpath: str) -> str:
        try:
            return hash_file(self._abs_path(relpath))
        except OSError:
            return ""

    def _normalize_relpath(self, value: str | Path) -> str:
        raw = str(value).replace("\\", "/")
        path = Path(raw)
        if path.is_absolute():
            try:
                raw = path.resolve().relative_to(self._workdir.resolve()).as_posix()
            except ValueError as exc:
                raise ValueError(f"路径不在项目工作目录内：{value}") from exc
        return PurePosixPath(raw).as_posix()

    def _vector_available(self) -> bool:
        return not isinstance(self._embedder, NullEmbedder)

    def _embedding_model_name(self) -> str | None:
        if self._embedding_model is not None:
            return self._embedding_model
        if isinstance(self._embedder, NullEmbedder):
            return None
        return self._embedder.model_id or None

    def _embedding_dim_name(self) -> int | None:
        if self._embedding_dim is not None:
            return self._embedding_dim
        dimension = self._embedder.dimension
        return dimension if dimension > 0 else None

    def _vector_dimension(self) -> int:
        dimension = self._embedding_dim_name()
        return dimension if dimension else DEFAULT_DIMENSION

    def _backend_lost_data(self, manifest: IndexManifest | None) -> bool:
        """manifest 标记已建索引，但清单/词法后端行数对不上。

        删除 ``lexical.sqlite`` 后重开会重建空表，而 manifest 与文件清单仍
        有效；若只看文件指纹会误判为"无变化"，导致 ``ready`` 但检索为空。
        这里用持久化的行数核对，发现丢失时由 :meth:`ensure` 触发全量重建。
        """
        if manifest is None:
            return False
        stats = manifest.stats
        if stats.files_indexed > 0 and self._bundle.fh.count() != stats.files_indexed:
            return True
        chunks = self._bundle.lexical.count()
        if stats.lexical_chunks > 0:
            return chunks != stats.lexical_chunks
        # 旧版 manifest 未记录 chunk 数：已建文件却没有任何词法行，视为丢失。
        return stats.files_indexed > 0 and chunks == 0

    def _probe_changes(self) -> bool:
        """只读 stat 的轻量快扫：是否与清单存在任何差异。"""
        enumeration = enumerate_files(self._project_root, stat_only=True)
        return self._differs_from_records(enumeration)

    def _differs_from_records(self, enumeration: EnumerationResult) -> bool:
        """把 stat 枚举结果与 ``filelist`` 记录逐条比对（纯只读）。"""
        records = self._bundle.fh.load()
        seen: set[str] = set()
        for candidate in enumeration.files:
            seen.add(candidate.relpath)
            record = records.get(candidate.relpath)
            if (
                record is None
                or record.size != candidate.size
                or record.mtime_ns != candidate.mtime_ns
            ):
                return True
        return any(relpath not in seen for relpath in records)

    def _current_identity(self) -> tuple[str | None, str | None]:
        try:
            root = resolve_project_root(self._working_dir)
        except (ProjectRootError, OSError):
            return None, None
        return root.git_head, root.branch

    def _open_bundle(self, base: Path) -> _Bundle:
        return _Bundle(
            fh=FileHashIndex.open(base / _FILELIST_FILENAME),
            lexical=LexicalIndex.open(base / _LEXICAL_FILENAME),
            graph=_read_graph(base / _GRAPH_FILENAME),
            vector=build_vector_index(
                base / _VECTORS_DIRNAME,
                backend=self._vector_backend,
                dimension=self._vector_dimension(),
            ),
        )

    def _close_bundle(self, bundle: _Bundle) -> None:
        for closer in (bundle.lexical.close, bundle.fh.close, bundle.vector.close):
            try:
                closer()
            except Exception as exc:  # noqa: BLE001 - 关闭时尽力而为
                logger.warning("关闭索引组件失败：error=%s", exc)

    def _reset_indexes(self) -> None:
        """清空活动版本目录的索引文件并重新打开一组空通道。"""
        self._close_bundle(self._bundle)
        for name in (
            _FILELIST_FILENAME,
            _LEXICAL_FILENAME,
            _GRAPH_FILENAME,
            _MANIFEST_FILENAME,
        ):
            (self._active_dir / name).unlink(missing_ok=True)
        vectors = self._active_dir / _VECTORS_DIRNAME
        shutil.rmtree(vectors, ignore_errors=True)
        vectors.mkdir(parents=True, exist_ok=True)
        self._chunk_ids_by_path.clear()
        self._bundle = self._open_bundle(self._active_dir)

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("IndexManager 已关闭，不能再执行索引操作")

    @contextmanager
    def _guard(self) -> Iterator[None]:
        """可重入的进程内锁 + 跨进程 ``filelock``。

        非持锁线程最多等待 ``GUARD_WAIT_SECONDS``。一次全量构建可能持续数小时，
        无限等待会把 agent-server 的执行线程池逐个占死，连带拖垮 status/resolve
        等只读端点；超时后快抛「索引正忙」，由调用方决定重试节奏。
        """
        if not self._process_lock.acquire(timeout=GUARD_WAIT_SECONDS):
            raise RuntimeError("索引正在构建中，请稍后再试（index busy）")
        depth = self._tls.depth
        acquired = False
        try:
            if depth == 0:
                self._file_lock.acquire()
                acquired = True
            self._tls.depth = depth + 1
            try:
                yield
            finally:
                self._tls.depth = depth
                if acquired:
                    self._file_lock.release()
        finally:
            self._process_lock.release()


# ----------------------------------------------------------------------
# 会话触发矩阵
# ----------------------------------------------------------------------
_TRIGGERS_ENV = "PULSECODE_RETRIEVAL_TRIGGERS"

_SHARED_MANAGERS: dict[str, "IndexManager"] = {}
_SHARED_MANAGERS_LOCK = threading.Lock()

# 进程级共享嵌入 key：agent-server 在设置加载/更新时写入，供所有
# open_shared_manager 调用点（REST 索引服务、会话触发器、code_search 工具）
# 统一取用。优先级：显式参数 > 此全局值 > 环境变量。
_SHARED_EMBEDDING_API_KEY: str | None = None
_SHARED_EMBEDDING_API_KEY_LOCK = threading.Lock()


def set_shared_embedding_api_key(api_key: str | None) -> None:
    """设置进程级共享嵌入 key；key 变化时关闭已缓存的共享管理器。

    供 agent-server 在设置加载/更新后调用。key 为空/空白视作未配置。
    """
    global _SHARED_EMBEDDING_API_KEY
    normalized = api_key.strip() if api_key and api_key.strip() else None
    with _SHARED_EMBEDDING_API_KEY_LOCK:
        changed = normalized != _SHARED_EMBEDDING_API_KEY
        _SHARED_EMBEDDING_API_KEY = normalized
    if changed:
        close_shared_managers()


def _effective_shared_embedding_api_key() -> str | None:
    with _SHARED_EMBEDDING_API_KEY_LOCK:
        return _SHARED_EMBEDDING_API_KEY


def _build_default_embedder(api_key: str | None = None) -> Embedder:
    """按环境构造真实向量嵌入器；缺配置直接抛错，绝不降级为 NullEmbedder。

    多 key（``SILICONFLOW_API_KEYS``）时返回 2 worker 的嵌入池，单 key 退化为
    串行单实例；嵌入并发的收益由 :class:`PooledEmbedder` 的批队列承载。
    key 来源优先级：显式参数 > 进程级共享值（界面设置）> 环境变量。
    """
    return build_pooled_embedder(
        api_key=api_key or _effective_shared_embedding_api_key()
    )


def open_shared_manager(
    working_dir: str | Path,
    *,
    registered_workspaces: Sequence[str | Path] | None = None,
    embedding_api_key: str | None = None,
) -> "IndexManager":
    """按项目根复用 :class:`IndexManager`。

    会话触发的索引与 REST 检索应共享同一份打开状态，避免同一份索引被多个
    线程/进程重复打开。管理器生命周期为进程级，进程退出时统一关闭。

    Args:
        working_dir: 会话工作目录。
        registered_workspaces: 非 Git 目录的项目白名单，透传给
            :meth:`IndexManager.open` 与项目根解析。
        embedding_api_key: 显式注入的嵌入 API key；缺失时依次回退进程级
            共享值（界面设置）与 ``SILICONFLOW_API_KEY(S)`` 环境变量，均缺失
            则抛 :class:`EmbeddingError`。
    """

    resolved = Path(working_dir).resolve()
    key = str(
        resolve_project_root(resolved, registered_workspaces=registered_workspaces).root
    )
    with _SHARED_MANAGERS_LOCK:
        manager = _SHARED_MANAGERS.get(key)
        if manager is not None:
            return manager
    candidate = IndexManager.open(
        resolved,
        registered_workspaces=registered_workspaces,
        embedder=_build_default_embedder(embedding_api_key),
        vector_backend="chroma",
        embedding_model=_DEFAULT_EMBEDDING_MODEL,
    )
    with _SHARED_MANAGERS_LOCK:
        existing = _SHARED_MANAGERS.get(key)
        if existing is not None:
            candidate.close()
            return existing
        _SHARED_MANAGERS[key] = candidate
        return candidate


def close_shared_managers() -> None:
    """关闭进程级共享管理器；重复调用安全。"""
    with _SHARED_MANAGERS_LOCK:
        managers = list(_SHARED_MANAGERS.values())
        _SHARED_MANAGERS.clear()
    for manager in managers:
        try:
            manager.close()
        except Exception as exc:  # noqa: BLE001 - 关闭时尽力而为
            logger.warning("关闭共享索引管理器失败：error=%s", exc)


atexit.register(close_shared_managers)


def _triggers_enabled_by_default() -> bool:
    raw = os.environ.get(_TRIGGERS_ENV, "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class RetrievalTriggerController:
    """把会话生命周期事件翻译为轻量的索引触发。

    触发点：

    - :meth:`start`：会话启动时快扫，最多阻塞 ``ensure_timeout`` 秒，超时后
      任务继续在后台线程中执行；
    - :meth:`on_file_write`：文件写类工具完成后，对单个相对路径做定向更新；
    - :meth:`on_terminal`：终端命令完成后，以 ``terminal_debounce`` 秒去抖合并
      连续命令，只触发一次快扫。

    所有触发都会吞掉异常并记日志，任何索引失败都不得影响会话主流程。
    """

    ENSURE_TIMEOUT_SECONDS = 0.3
    TERMINAL_DEBOUNCE_SECONDS = 2.0

    def __init__(
        self,
        working_dir: str | Path,
        *,
        manager_factory: Callable[[], "IndexManager"] | None = None,
        ensure_timeout: float = ENSURE_TIMEOUT_SECONDS,
        terminal_debounce: float = TERMINAL_DEBOUNCE_SECONDS,
        enabled: bool | None = None,
    ) -> None:
        self._working_dir = Path(working_dir)
        self._manager_factory = manager_factory or (
            lambda: open_shared_manager(self._working_dir)
        )
        self._ensure_timeout = max(0.0, ensure_timeout)
        self._terminal_debounce = max(0.0, terminal_debounce)
        self._enabled = _triggers_enabled_by_default() if enabled is None else enabled

        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._executor: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="retrieval-trigger")
            if self._enabled
            else None
        )
        self._manager: IndexManager | None = None
        self._manager_resolved = False
        self._debounce_timer: threading.Timer | None = None

    # ------------------------------------------------------------------
    # 触发入口
    # ------------------------------------------------------------------
    def start(self) -> None:
        """会话启动快扫：最多等待 ``ensure_timeout``，未完成则留在后台。"""
        future = self._submit(self._ensure_once)
        if future is None:
            return
        try:
            future.result(timeout=self._ensure_timeout)
        except FuturesTimeoutError:
            logger.debug("索引快扫超过 %.2fs，已转入后台", self._ensure_timeout)
        except Exception as exc:  # noqa: BLE001 - 触发失败不得上抛
            logger.warning("启动索引快扫失败（已忽略）：error=%s", exc)

    def on_file_write(self, relpath: str) -> None:
        """文件写类工具完成后，对本次变更路径做定向更新。"""
        if not relpath:
            return
        logger.info("[index-trigger] source=file_editor path=%s", relpath)
        self._submit(self._update_paths, [relpath])

    def on_terminal(self, command: str | None = None) -> None:
        """终端命令完成后触发去抖快扫，合并窗口内的连续命令。"""
        with self._lock:
            if not self._enabled or self._closed.is_set():
                return
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
            timer = threading.Timer(self._terminal_debounce, self._terminal_fire)
            timer.daemon = True
            self._debounce_timer = timer
        logger.info(
            "[index-trigger] source=terminal class=%s command=%s",
            _command_class(command),
            _command_excerpt(command),
        )
        timer.start()

    def close(self) -> None:
        """取消未触发的去抖并等待后台任务退出；重复调用安全。"""
        with self._lock:
            self._closed.set()
            timer = self._debounce_timer
            self._debounce_timer = None
            executor = self._executor
            self._executor = None
        if timer is not None:
            timer.cancel()
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)

    # ------------------------------------------------------------------
    # 内部执行
    # ------------------------------------------------------------------
    def _submit(self, fn: Callable[..., None], *args: Any) -> Future[None] | None:
        with self._lock:
            if not self._enabled or self._closed.is_set():
                return None
            executor = self._executor
        if executor is None:
            return None
        try:
            return executor.submit(fn, *args)
        except RuntimeError:
            # close() 与提交并发时线程池可能已 shutdown；触发是尽力而为的。
            return None

    def _terminal_fire(self) -> None:
        with self._lock:
            self._debounce_timer = None
        self._submit(self._ensure_once)

    def _ensure_once(self) -> None:
        manager = self._get_manager()
        if manager is None or self._closed.is_set():
            return
        try:
            manager.ensure()
        except Exception as exc:  # noqa: BLE001 - 触发失败不得上抛
            logger.warning("后台索引快扫失败（已忽略）：error=%s", exc)

    def _update_paths(self, paths: list[str]) -> None:
        manager = self._get_manager()
        if manager is None or self._closed.is_set():
            return
        try:
            manager.update(changed_paths=paths)
        except Exception as exc:  # noqa: BLE001 - 触发失败不得上抛
            logger.warning("定向索引更新失败（已忽略）：paths=%s error=%s", paths, exc)

    def _get_manager(self) -> IndexManager | None:
        with self._lock:
            if self._manager_resolved:
                return self._manager
        try:
            manager = self._manager_factory()
        except Exception as exc:  # noqa: BLE001 - 目录不可索引时静默停用
            logger.info(
                "索引管理器不可用，检索触发已停用：dir=%s error=%s",
                self._working_dir,
                exc,
            )
            manager = None
        with self._lock:
            self._manager_resolved = True
            self._manager = manager
            return self._manager


def _merge_reason(existing: str | None, extra: str) -> str:
    """合并降级原因，保留已有信息（例如向量通道不可用）。"""
    return f"{existing}; {extra}" if existing else extra


def _blank_stale_snippets(
    hits: Sequence[SearchHit], stale: Sequence[str]
) -> list[SearchHit]:
    """清空 stale 路径上来自词法的片段，避免返回按旧行号切出的错误正文。

    contentless 索引只存行区间，正文按行号回源；若刷新未成功，行号可能已过期，
    此时宁可返回空片段也不返回错位内容。向量通道自带的片段不在此列。
    """
    stale_paths = set(stale)
    return [
        replace(hit, snippet="", truncated=False)
        if hit.path in stale_paths and "lexical" in hit.sources
        else hit
        for hit in hits
    ]


def _as_str(meta: dict[str, object] | None, key: str) -> str | None:
    if meta is None:
        return None
    value = meta.get(key)
    return value if isinstance(value, str) else None


def _as_int(meta: dict[str, object] | None, key: str, *, default: int) -> int:
    if meta is None:
        return default
    value = meta.get(key)
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return default


__all__ = [
    "DEFAULT_WEIGHTS",
    "IndexManager",
    "IndexState",
    "IndexStatus",
    "RetrievalTriggerController",
    "SearchHit",
    "SearchResponse",
    "UpdateResult",
    "close_shared_managers",
    "open_shared_manager",
    "set_shared_embedding_api_key",
]
