"""候选文件枚举与内置排除规则。

枚举以 ``ProjectRoot.workdir`` 为起点：Git 仓库（含隔离 worktree）复用
``git ls-files --cached --others --exclude-standard`` 尊重用户 ``.gitignore``，
非 Git 目录走 ``os.walk(followlinks=False)``。返回的 ``relpath`` 统一为相对
项目根的 POSIX 路径，并叠加 ``git rev-parse --show-prefix`` 以把"相对 workdir"
还原为"相对项目根"。

除 ``.gitignore`` 外的硬性排除（目录剪枝、符号链接、敏感文件、超大与二进制
文件）在任何模式下都生效，命中的文件按原因计入 ``skipped``。本模块只读文件
元数据与前 8 KiB 内容用于二进制判定，不做内容缓存、不写磁盘、不改 ``.gitignore``。
"""

import logging
import os
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal

from openhands.sdk.git.exceptions import GitCommandError
from openhands.sdk.git.utils import run_git_command
from openhands.sdk.retrieval.paths import ProjectRoot


logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 1_048_576  # 1 MiB
DEFAULT_MAX_FILES = 50_000
BINARY_PROBE_BYTES = 8192

# 无论 .gitignore 如何配置都必须排除的目录（任意层级命中即剪枝）。
HARD_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".pulsecode",
        "node_modules",
        "dist",
        "build",
        ".venv",
        "__pycache__",
        ".next",
        "target",
        ".idea",
        ".vscode",
    }
)
SENSITIVE_SUFFIXES: frozenset[str] = frozenset({".pem", ".key", ".p12", ".pfx"})

SkipReason = Literal[
    "too_large",
    "binary",
    "sensitive",
    "symlink",
    "missing",
    "outside_root",
]
EnumerationMode = Literal["git", "walk"]


@dataclass(frozen=True)
class CandidateFile:
    """通过全部过滤规则的候选文件；``relpath`` 为相对项目根的 POSIX 路径。"""

    relpath: str
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class EnumerationResult:
    """一次枚举的完整结果；``skipped`` 只记录出现过的原因。"""

    files: list[CandidateFile]
    skipped: dict[str, int] = field(default_factory=dict)
    mode: EnumerationMode = "git"
    truncated: bool = False


def enumerate_files(
    project_root: ProjectRoot,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    stat_only: bool = False,
) -> EnumerationResult:
    """枚举 ``project_root`` 下的候选文件并按内置规则过滤。

    Args:
        project_root: 已解析的项目根，``workdir`` 为实际枚举起点。
        max_files: 通过过滤后的候选上限；超出时按 ``relpath`` 升序截断。
        stat_only: 只做 stat 过滤（大小/敏感/硬排除），跳过二进制内容探测。
            变更探测专用：纯 stat 不会逐文件打开内容，规避 Windows 上
            杀软/文件锁导致的打开阻塞；探测放行的二进制文件会在真正
            建索引阶段被 ``_classify`` 拒绝，不会污染索引。

    Raises:
        ValueError: ``max_files`` 为负数。
        GitCommandError: Git 模式下 ``git ls-files`` 执行失败。
    """
    if max_files < 0:
        raise ValueError(f"max_files 不能为负数：{max_files}")

    workdir = project_root.workdir
    if workdir is None:
        workdir = project_root.root

    if project_root.mode in ("git", "worktree"):
        mode: EnumerationMode = "git"
        candidates = _iter_git_candidates(workdir)
    else:
        mode = "walk"
        candidates = _iter_walk_candidates(workdir)

    skipped: dict[str, int] = {}
    collected: list[CandidateFile] = []
    seen: set[str] = set()
    for relpath, path in candidates:
        if relpath in seen:
            continue
        seen.add(relpath)
        if _is_outside(relpath):
            _bump(skipped, "outside_root")
            continue
        if _is_hard_excluded(relpath):
            continue
        candidate = _classify(path, relpath, skipped, stat_only=stat_only)
        if candidate is not None:
            collected.append(candidate)

    collected.sort(key=lambda item: item.relpath)
    truncated = len(collected) > max_files
    if truncated:
        collected = collected[:max_files]

    logger.debug(
        "文件枚举完成：root=%s workdir=%s mode=%s files=%d skipped=%s truncated=%s",
        project_root.root,
        workdir,
        mode,
        len(collected),
        skipped,
        truncated,
    )
    return EnumerationResult(
        files=collected, skipped=skipped, mode=mode, truncated=truncated
    )


def classify_paths(
    project_root: ProjectRoot, relpaths: Iterable[str]
) -> EnumerationResult:
    """只对显式给出的 ``relpath`` 应用候选过滤，不遍历目录。

    定向增量更新时调用方已经知道哪些文件发生变化，因此这里不再枚举整个
    工作区，只对给定路径做 stat 与二进制探测。未通过过滤的路径按原因计入
    ``skipped``，调用方据此判断是否需要按删除处理。
    """
    workdir = project_root.workdir
    if workdir is None:
        workdir = project_root.root

    mode: EnumerationMode = (
        "git" if project_root.mode in ("git", "worktree") else "walk"
    )
    skipped: dict[str, int] = {}
    collected: list[CandidateFile] = []
    seen: set[str] = set()
    for relpath in relpaths:
        if relpath in seen:
            continue
        seen.add(relpath)
        if _is_outside(relpath):
            _bump(skipped, "outside_root")
            continue
        if _is_hard_excluded(relpath):
            continue
        candidate = _classify(_abs_in_workdir(workdir, relpath), relpath, skipped)
        if candidate is not None:
            collected.append(candidate)

    collected.sort(key=lambda item: item.relpath)
    logger.debug(
        "显式路径过滤完成：root=%s mode=%s paths=%d files=%d skipped=%s",
        project_root.root,
        mode,
        len(seen),
        len(collected),
        skipped,
    )
    return EnumerationResult(files=collected, skipped=skipped, mode=mode)


def _iter_git_candidates(workdir: Path) -> Iterator[tuple[str, Path]]:
    """用 ``git ls-files`` 产出 ``(相对项目根路径, 绝对路径)``。"""
    prefix = _show_prefix(workdir)
    output = run_git_command(
        [
            "git",
            "--no-pager",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
        workdir,
        strip=False,
    )
    for raw in output.split("\x00"):
        if not raw:
            continue
        yield _join_prefix(prefix, raw), _abs_in_workdir(workdir, raw)


def _iter_walk_candidates(root: Path) -> Iterator[tuple[str, Path]]:
    """用 ``os.walk`` 产出 ``(相对路径, 绝对路径)``，并按硬排除目录剪枝。"""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in HARD_EXCLUDED_DIRS and not Path(dirpath, name).is_symlink()
        ]
        for name in filenames:
            path = Path(dirpath, name)
            relpath = PurePosixPath(path.relative_to(root)).as_posix()
            yield relpath, path


def _show_prefix(workdir: Path) -> str:
    """``git rev-parse --show-prefix``：workdir 相对仓库根的 POSIX 前缀。"""
    try:
        prefix = run_git_command(
            ["git", "--no-pager", "rev-parse", "--show-prefix"],
            workdir,
            expected_failure=True,
        )
    except GitCommandError:
        return ""
    return prefix.strip()


def _join_prefix(prefix: str, rel: str) -> str:
    # PurePosixPath 会归一化掉 "./" 与前导分隔符，保证输出为纯 POSIX 相对路径。
    return PurePosixPath(f"{prefix}{rel}").as_posix()


def _abs_in_workdir(workdir: Path, rel: str) -> Path:
    return workdir.joinpath(*PurePosixPath(rel).parts)


def _is_outside(relpath: str) -> bool:
    path = PurePosixPath(relpath)
    return path.is_absolute() or ".." in path.parts or relpath in ("", ".")


def _is_hard_excluded(relpath: str) -> bool:
    parents = PurePosixPath(relpath).parts[:-1]
    return any(part in HARD_EXCLUDED_DIRS for part in parents)


def _is_sensitive(name: str) -> bool:
    if name == ".env" or name.startswith(".env."):
        return True
    return PurePosixPath(name).suffix.lower() in SENSITIVE_SUFFIXES


def _classify(
    path: Path,
    relpath: str,
    skipped: dict[str, int],
    *,
    stat_only: bool = False,
) -> CandidateFile | None:
    """按固定顺序过滤单个候选，命中时计数并返回 ``None``。"""
    try:
        stat_result = os.lstat(path)
    except OSError:
        _bump(skipped, "missing")
        return None

    if stat.S_ISLNK(stat_result.st_mode):
        _bump(skipped, "symlink")
        return None
    if not stat.S_ISREG(stat_result.st_mode):
        _bump(skipped, "missing")
        return None
    if _is_sensitive(PurePosixPath(relpath).name):
        _bump(skipped, "sensitive")
        return None
    if stat_result.st_size > MAX_FILE_BYTES:
        _bump(skipped, "too_large")
        return None

    if not stat_only:
        probe = _read_probe(path)
        if probe is None:
            _bump(skipped, "missing")
            return None
        if b"\x00" in probe:
            _bump(skipped, "binary")
            return None

    return CandidateFile(
        relpath=relpath,
        size=stat_result.st_size,
        mtime_ns=stat_result.st_mtime_ns,
    )


def _read_probe(path: Path) -> bytes | None:
    try:
        with path.open("rb") as handle:
            return handle.read(BINARY_PROBE_BYTES)
    except OSError:
        return None


def _bump(skipped: dict[str, int], reason: SkipReason) -> None:
    skipped[reason] = skipped.get(reason, 0) + 1
