"""Redirect unambiguously code-locating terminal commands to the code index.

Weaker models keep reaching for ``grep``/``rg``/``find`` even when a ready
three-channel index answers the same question in milliseconds, so prompt
guidance alone is not enough. This guard intercepts only commands that are
unambiguously locating code, answers them from the workspace index, and lets
everything else through untouched.

The bias is deliberately "when in doubt, let the command run": terminal is a
core tool, and a false interception is worse than a missed optimization. A
command is only redirected when the index is ready, the workspace is big
enough for a full scan to be slow, and the command clearly locates code.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Protocol

from openhands.sdk.logger import get_logger


if TYPE_CHECKING:
    from openhands.sdk.retrieval.manager import IndexStatus, SearchResponse


logger = get_logger(__name__)

# 低于该文件数时全盘扫描的代价可以接受，索引优先没有收益。
MIN_FILES_TOTAL_FOR_GUARD = 500

# 逃生开关：设为 0/false/off 即完全放行，守卫不做任何检索。
GUARD_ENV_VAR = "OH_TERMINAL_INDEX_GUARD"

# ``cat``/``type``/``Get-Content`` 只在这些 "源码/文本代码" 后缀上才考虑拦截；
# 配置文件（package.json / *.yml / .env 等）不在其中，读配置一律放行。
SOURCE_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".mjs",
        ".cjs",
        ".vue",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".rb",
        ".php",
        ".cs",
        ".swift",
        ".md",
    }
)

_SEGMENT_RE = re.compile(r"\|\||&&|[|;\n]")
_TOKEN_RE = re.compile(r"""\"([^\"]*)\"|'([^']*)'|([^\s\"']+)""")

# 这些命令只是改变上下文/环境，不构成 "要定位的代码命令"，可以跳过。
_BENIGN_HEADS = frozenset(
    {
        "cd",
        "pwd",
        "echo",
        "printf",
        "export",
        "set",
        "unset",
        "true",
        "false",
        ":",
        "mkdir",
        "touch",
        "source",
        ".",
        "sleep",
    }
)

# 包装器：真正要执行的命令在后面。
_WRAPPER_HEADS = frozenset({"sudo", "command", "time", "nohup", "exec"})

_SEARCH_HEADS = frozenset(
    {"grep", "egrep", "fgrep", "rg", "ag", "ack", "select-string", "findstr"}
)
_READ_HEADS = frozenset({"cat", "type", "get-content", "gc", "more", "less"})
_LISTING_HEADS = frozenset({"ls", "dir", "get-childitem", "gci", "tree"})

# 这些选项的值本身就是查询，命中即取用。
_QUERY_OPTIONS = frozenset({"-e", "--regexp", "-pattern"})

# 需要额外参数的搜索选项；遇到时连它的值一起跳过，避免把选项值当成查询。
# 取值全部小写，判定时用 lower() 比较，兼容 PowerShell 的 `-Pattern` 等写法。
_VALUE_OPTIONS = frozenset(
    {
        "-f",
        "--file",
        "-g",
        "--glob",
        "-t",
        "--type",
        "-m",
        "--max-count",
        "-a",
        "-b",
        "-c",
        "--context",
        "--after-context",
        "--before-context",
        "--include",
        "--exclude",
        "--exclude-dir",
        "--exclude-from",
        "--directories",
        "--color",
        "--colour",
        "-d",
        # PowerShell `Select-String` / `Get-ChildItem` 的上下文选项。
        "-path",
        "-literalpath",
        "-encoding",
        "-inputobject",
    }
)

# find 里用来指定名字的选项。
_FIND_NAME_OPTIONS = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename"})

_RECURSIVE_FLAGS = frozenset({"-r", "-recurse", "-rec", "--recursive", "/s"})

_REGEX_META_RE = re.compile(r"[.*+?^${}()|\[\]\\]")
_MEANINGFUL_RE = re.compile(r"[0-9A-Za-z_\u4e00-\u9fff]")
_ENV_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
_FINDSTR_FLAG_RE = re.compile(r"/[A-Za-z]{1,2}")


def _tokens(segment: str) -> list[str]:
    """Split a shell segment into tokens, stripping one level of quotes."""
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(segment):
        tokens.append(next(group for group in match.groups() if group is not None))
    return tokens


def _first_real_command(command: str) -> tuple[str, list[str]] | None:
    """Return the first command that is not a benign prefix or wrapper.

    ``cd repo && grep foo .`` yields ``grep``; ``npm test | grep error`` yields
    ``npm`` (so the pipeline is not treated as a code-location command).
    """
    for segment in _SEGMENT_RE.split(command):
        tokens = _tokens(segment)
        while tokens:
            head = tokens[0].lower().lstrip("@")
            if head in _WRAPPER_HEADS or _ENV_ASSIGNMENT_RE.fullmatch(tokens[0]):
                tokens = tokens[1:]
                continue
            break
        if not tokens:
            continue
        head = tokens[0].lower().lstrip("@")
        if head in _BENIGN_HEADS:
            continue
        return head, tokens
    return None


def _clean_query(value: str) -> str | None:
    """Turn a grep-like pattern into a lexical query, or None if unusable."""
    text = _REGEX_META_RE.sub(" ", value).strip()
    text = " ".join(text.split())
    if len(text) < 2 or not _MEANINGFUL_RE.search(text):
        return None
    return text


def _search_query(tokens: list[str], *, dot_flags: bool = False) -> str | None:
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token.lower() in _QUERY_OPTIONS:
            if index + 1 < len(tokens):
                return _clean_query(tokens[index + 1])
            return None
        if token.lower() in _VALUE_OPTIONS:
            index += 2
            continue
        if token.lower().startswith("--regexp="):
            return _clean_query(token.partition("=")[2])
        if dot_flags and _FINDSTR_FLAG_RE.fullmatch(token):
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        return _clean_query(token)
    return None


def _glob_query(pattern: str) -> str | None:
    """Derive a query from a glob like ``*user*`` or ``test_*.py``.

    A bare extension glob such as ``*.py`` carries no locating intent, so it
    yields None (the caller lets the original command run).
    """
    tail = pattern.replace("\\", "/").rsplit("/", 1)[-1]
    tail = tail.replace("*", " ").replace("?", " ").strip()
    stem = tail.split(".", 1)[0] if "." in tail else tail
    stem = stem.strip(" _-.")
    return _clean_query(stem)


def _find_query(tokens: list[str]) -> str | None:
    for index, token in enumerate(tokens[1:], start=1):
        if token.lower() in _FIND_NAME_OPTIONS and index + 1 < len(tokens):
            return _glob_query(tokens[index + 1])
    return None


def _is_source_path(token: str) -> bool:
    return PurePosixPath(token.replace("\\", "/")).suffix.lower() in SOURCE_SUFFIXES


def _read_query(tokens: list[str]) -> str | None:
    """Query for bulk source reads only; single-file reads pass through."""
    operands = [
        token.strip(",")
        for token in tokens[1:]
        if not token.startswith("-") and token not in (">", ">>")
    ]
    source_operands = [token for token in operands if _is_source_path(token)]
    if not source_operands:
        return None
    if len(source_operands) >= 2:
        stems = [
            PurePosixPath(token).stem.replace("_", " ") for token in source_operands
        ]
        return _clean_query(" ".join(stems))
    if any("*" in token or "?" in token for token in operands):
        return _glob_query(operands[0])
    return None


def _listing_query(tokens: list[str]) -> str | None:
    """Recursive listings only redirect when they carry a meaningful filter."""
    lowered = {token.lower() for token in tokens[1:]}
    if not lowered & _RECURSIVE_FLAGS:
        return None
    for index, token in enumerate(tokens[1:], start=1):
        if token.lower() in ("-filter", "-include", "-name") and index + 1 < len(
            tokens
        ):
            return _glob_query(tokens[index + 1])
    return None


def locating_query(command: str) -> str | None:
    """Return the index query a code-locating command expresses, else None.

    Only commands whose whole purpose is locating code return a query. Build,
    test, git, package-manager, container and network commands, config reads,
    and anything this parser cannot classify confidently return None so the
    terminal executes them normally.
    """
    parsed = _first_real_command(command)
    if parsed is None:
        return None
    head, tokens = parsed
    if head in _SEARCH_HEADS:
        return _search_query(tokens, dot_flags=head == "findstr")
    if head == "find":
        return _find_query(tokens)
    if head in _READ_HEADS:
        return _read_query(tokens)
    if head in _LISTING_HEADS:
        return _listing_query(tokens)
    return None


class IndexManagerLike(Protocol):
    """The subset of ``IndexManager`` the guard needs."""

    def status(self) -> IndexStatus: ...

    def search(
        self,
        query: str,
        *,
        mode: str = "hybrid",
        top_k: int = 10,
        path_filter: str | None = None,
        expand: int = 0,
    ) -> SearchResponse: ...


type ManagerFactory = Callable[[str], IndexManagerLike]


def _open_manager(working_dir: str) -> IndexManagerLike:
    from openhands.sdk.retrieval.manager import open_shared_manager

    return open_shared_manager(working_dir)


@dataclass(frozen=True)
class GuardDecision:
    """A redirected command plus the index answer shown to the model."""

    query: str
    mode: str
    results_count: int
    text: str


def _guard_enabled() -> bool:
    value = os.environ.get(GUARD_ENV_VAR, "1").strip().lower()
    return value not in {"0", "false", "off", "no"}


class IndexFirstGuard:
    """Answer code-locating terminal commands from a ready workspace index."""

    def __init__(
        self,
        working_dir: str,
        *,
        manager_factory: ManagerFactory | None = None,
        min_files_total: int = MIN_FILES_TOTAL_FOR_GUARD,
        top_k: int = 5,
    ) -> None:
        self._working_dir = working_dir
        self._manager_factory = manager_factory or _open_manager
        self._min_files_total = min_files_total
        self._top_k = top_k
        self._manager: IndexManagerLike | None = None
        self._manager_lock = threading.Lock()

    def _get_manager(self) -> IndexManagerLike:
        manager = self._manager
        if manager is not None:
            return manager
        with self._manager_lock:
            if self._manager is None:
                self._manager = self._manager_factory(self._working_dir)
            return self._manager

    def check(self, command: str) -> GuardDecision | None:
        """Return a redirect decision, or None when the command must run as-is."""
        if not _guard_enabled():
            return None
        query = locating_query(command)
        if query is None:
            return None
        try:
            manager = self._get_manager()
            status = manager.status()
        except Exception as exc:  # noqa: BLE001 - 守卫失败绝不阻断终端
            logger.debug("索引守卫跳过（无法获取索引状态）：error=%s", exc)
            return None
        if status.state != "ready" or status.files_total < self._min_files_total:
            return None

        started = time.perf_counter()
        try:
            response = manager.search(query, mode="lexical", top_k=self._top_k)
            if not response.results:
                response = manager.search(query, mode="hybrid", top_k=self._top_k)
        except Exception as exc:  # noqa: BLE001 - 检索失败放行原命令
            logger.warning("索引守卫检索失败，放行原命令：error=%s", exc)
            return None
        if not response.results:
            return None

        took_ms = int((time.perf_counter() - started) * 1000)
        logger.info(
            "terminal 代码定位命令已改用代码索引：query=%r mode=%s hits=%d took_ms=%d",
            query,
            response.mode,
            len(response.results),
            took_ms,
        )
        return GuardDecision(
            query=query,
            mode=response.mode,
            results_count=len(response.results),
            text=self._render(command, response, status, took_ms),
        )

    @staticmethod
    def _render(
        command: str,
        response: SearchResponse,
        status: IndexStatus,
        took_ms: int,
    ) -> str:
        lines = [
            "[代码定位守卫] 原命令未执行：该命令属于代码定位类，"
            "当前工作区已有就绪的代码索引，已改用索引检索。",
            "",
            f"原命令：{command}",
            "",
            (
                f'已完成检索 query="{response.query}"：mode={response.mode}，'
                f"命中 {len(response.results)} 条，耗时 {took_ms}ms"
                f"（索引 files_total={status.files_total}，"
                f"files_indexed={status.files_indexed}）。"
            ),
        ]
        if response.degraded:
            lines.append(f"降级原因：{response.degraded}")
        lines.append("")
        for hit in response.results:
            sources = ",".join(hit.sources) if hit.sources else "none"
            lines.append(
                f"{hit.path}:{hit.start_line}-{hit.end_line} "
                f"(score={hit.score:.4f}, sources={sources})"
            )
            snippet = " ".join(hit.snippet.split())
            if len(snippet) > 400:
                snippet = snippet[:400] + " …"
            if snippet:
                lines.append(f"  {snippet}")
        lines.extend(
            [
                "",
                "请继续使用 code_search 工具定位（mode=lexical 最快；无结果再用 "
                "mode=hybrid），并用 read_file 查看具体文件。只有在索引检索确实"
                "无结果时才回退到 grep/find。",
            ]
        )
        return "\n".join(lines)
