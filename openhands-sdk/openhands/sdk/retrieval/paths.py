"""项目根解析与索引目录布局。

索引的逻辑归属永远是"项目根"：普通仓库根、隔离 worktree 背后的主仓根，
或通过白名单校验的非 Git 目录本身。物理落盘统一为
``<项目根>/.pulsecode/index``，绝不写进 worktree、会话目录或系统临时目录。
"""

import locale
import logging
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from openhands.sdk.git.exceptions import GitCommandError
from openhands.sdk.git.utils import run_git_command


logger = logging.getLogger(__name__)

ProjectRootMode = Literal["git", "worktree", "plain"]
ProjectRootErrorCode = Literal[
    "INVALID_WORKSPACE",
    "NEEDS_PROJECT_DIR",
    "BARE_REPO",
    "GITIGNORE_UNWRITABLE",
]
GitignoreStatus = Literal["ok", "skipped", "degraded"]

INDEX_DIR_NAME = ".pulsecode"
INDEX_SUBDIR = "index"
# 版本目录名前缀与活动版本指针文件名。索引正文写入 ``index/v-<毫秒>/``，
# ``index/current`` 仅记录活动版本目录名，切换时只需原子替换这个小文件。
VERSION_PREFIX = "v-"
CURRENT_POINTER_NAME = "current"
# 追加到 .gitignore 的固定内容（前置换行用于与既有内容隔开）。
GITIGNORE_ENTRY = "\n# pulsecode retrieval index\n/.pulsecode/\n"
GITIGNORE_RULE = "/.pulsecode/"
# 允许在忽略规则无法生效时降级（仅索引已跟踪文件）的环境变量开关。
ALLOW_UNIGNORED_ENV = "OH_RETRIEVAL_ALLOW_UNIGNORED"


@dataclass(frozen=True)
class ProjectRoot:
    """解析出的项目根及其版本控制身份。

    ``root`` 是索引的逻辑归属（普通仓库根、worktree 背后的主仓根，或非 Git
    目录本身）；``workdir`` 是实际检出的工作目录，也是文件枚举的起点。
    git / plain 模式下两者相同；worktree 模式下 ``root`` 为主仓根，而
    ``workdir`` 指 worktree 检出目录，故枚举路径需再用 ``show-prefix`` 还原
    到项目根视角。为向后兼容，未显式给 ``workdir`` 时回落到 ``root``。
    """

    root: Path
    mode: ProjectRootMode
    git_head: str | None
    branch: str | None
    workdir: Path | None = None

    def __post_init__(self) -> None:
        if self.workdir is None:
            object.__setattr__(self, "workdir", self.root)


@dataclass(frozen=True)
class IndexPaths:
    """``<项目根>/.pulsecode/index`` 下的目录布局。

    ``manifest`` / ``filelist`` 等字段描述的是「扁平索引」布局（旧版直接落在
    ``index/`` 下）；``current`` 是活动版本指针。实际活动目录请用
    :func:`active_index_dir` 解析：存在 ``current`` 时为 ``index/v-<ts>/``，
    否则回退到扁平 ``index/`` 本身。
    """

    root: Path
    manifest: Path
    filelist: Path
    lexical: Path
    vectors: Path
    graph: Path
    lock: Path
    tmp: Path
    current: Path
    build_progress: Path


class ProjectRootError(Exception):
    """项目根解析或索引目录准备失败，携带机器可读的 ``code``。"""

    def __init__(self, code: ProjectRootErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


def _is_safe_version_name(name: str) -> bool:
    """版本目录名必须是不含路径分隔符的普通目录名（防目录穿越）。"""
    if not name or name in {".", ".."} or name.startswith("."):
        return False
    if any(separator in name for separator in ("/", "\\", ":")):
        return False
    return all(char.isalnum() or char in "._-" for char in name)


def read_current_version(paths: IndexPaths) -> str | None:
    """读取 ``current`` 指针指向的版本目录名。

    指针缺失、内容非法或目标目录不存在时返回 ``None``，调用方按旧版扁平
    布局（``index/`` 本身）处理，从而兼容尚未迁移的索引。
    """
    try:
        raw = paths.current.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning(
            "读取索引版本指针失败，按扁平布局处理：path=%s error=%s",
            paths.current,
            exc,
        )
        return None
    if not _is_safe_version_name(raw):
        logger.warning(
            "索引版本指针内容非法，按扁平布局处理：path=%s value=%r",
            paths.current,
            raw,
        )
        return None
    if not (paths.root / raw).is_dir():
        logger.warning(
            "索引版本指针指向的目录不存在，按扁平布局处理：version=%s path=%s",
            raw,
            paths.root / raw,
        )
        return None
    return raw


def active_index_dir(paths: IndexPaths) -> Path:
    """返回当前活动的索引正文目录（版本目录或旧版扁平 ``index/``）。"""
    version = read_current_version(paths)
    if version is None:
        return paths.root
    return paths.root / version


def new_version_dir(paths: IndexPaths, *, now_ms: int | None = None) -> Path:
    """返回一个尚不存在的 ``v-<毫秒>`` 版本目录路径（不创建）。"""
    candidate = int(time.time() * 1000) if now_ms is None else now_ms
    while True:
        target = paths.root / f"{VERSION_PREFIX}{candidate}"
        if not target.exists():
            return target
        # 同一毫秒内连续重建时顺延，保证目录名唯一。
        candidate += 1


def write_current_pointer(paths: IndexPaths, version: str) -> None:
    """原子地把 ``current`` 指针切换到 ``version``。

    只写入一个极小的指针文件，先写 ``current.tmp`` 再 ``os.replace``；这种
    小文件重命名不会被其它实例常开的 ``filelist.db`` 连接阻塞，因此重建切换
    不会出现 Windows ``WinError 32``。
    """
    if not _is_safe_version_name(version):
        raise ValueError(f"非法的索引版本目录名：{version!r}")
    target = paths.root / version
    if not target.is_dir():
        raise FileNotFoundError(f"索引版本目录不存在：{target}")
    tmp = paths.current.with_name(f"{CURRENT_POINTER_NAME}.tmp")
    try:
        tmp.write_text(f"{version}\n", encoding="utf-8")
        os.replace(tmp, paths.current)
    finally:
        tmp.unlink(missing_ok=True)


def list_version_dirs(paths: IndexPaths) -> list[Path]:
    """列出 ``index/`` 下所有版本目录，按名字（毫秒时间戳）升序。"""
    try:
        entries = list(paths.root.iterdir())
    except OSError as exc:
        logger.warning("枚举索引版本目录失败：root=%s error=%s", paths.root, exc)
        return []
    return sorted(
        (
            entry
            for entry in entries
            if entry.is_dir() and entry.name.startswith(VERSION_PREFIX)
        ),
        key=lambda entry: entry.name,
    )


def _git(cwd: Path, *args: str) -> str | None:
    """执行只读 git 探测；命令失败返回 ``None``，由调用方按"不可解析"处理。"""
    try:
        return run_git_command(["git", "--no-pager", *args], cwd, expected_failure=True)
    except GitCommandError:
        return None


def _git_path(value: str) -> Path:
    """把 git 的路径输出还原成真实路径。

    ``run_git_command`` 以文本模式读取子进程输出，Windows 上用系统 ANSI
    代码页解码，而 git 输出的是 UTF-8 字节；项目路径含非 ASCII 字符时
    会得到 mojibake。这里按同一代码页还原字节，再用文件系统编码解码。
    """
    encoding = locale.getpreferredencoding(False)
    if encoding.replace("-", "").lower() == "utf8":
        return Path(value).resolve()
    try:
        raw = value.encode(encoding)
    except UnicodeEncodeError:
        return Path(value).resolve()
    return Path(os.fsdecode(raw)).resolve()


def _is_within(path: Path, parent: Path) -> bool:
    """判断 ``path`` 等于或位于 ``parent`` 之下（Windows 下按大小写不敏感比较）。"""
    normalized_path = Path(os.path.normcase(str(path)))
    normalized_parent = Path(os.path.normcase(str(parent)))
    try:
        normalized_path.relative_to(normalized_parent)
    except ValueError:
        return False
    return True


def _read_git_identity(workdir: Path) -> tuple[str | None, str | None]:
    """读取 ``(HEAD sha, 分支名)``；分支名在 detached HEAD 时原样为 ``"HEAD"``。"""
    head = _git(workdir, "rev-parse", "HEAD")
    branch = _git(workdir, "rev-parse", "--abbrev-ref", "HEAD")
    return head or None, branch or None


def resolve_project_root(
    working_dir: str | Path,
    *,
    registered_workspaces: Sequence[str | Path] | None = None,
) -> ProjectRoot:
    """把工作目录解析为唯一的项目根。

    判定顺序（顺序不可调换）：

    1. 工作目录不是目录 → ``INVALID_WORKSPACE``。
    2. bare 仓库没有工作树 → ``BARE_REPO``。
    3. ``--show-toplevel`` 记 T，``--path-format=absolute --git-common-dir`` 记 C。
    4. submodule 检出：T 即 submodule 自身顶层，不沿 common-dir 上溯。
    5. ``C.parent == T`` → ``mode="git"``；否则是隔离 worktree，root 取主仓根。
    6. git 探测失败 → ``mode="plain"``，root 为工作目录本身；此时若给了
       ``registered_workspaces``，root 必须等于或位于其中任一目录之下，
       否则 ``NEEDS_PROJECT_DIR``（``None`` 表示跳过白名单，供内部/测试调用）。

    Args:
        working_dir: 调用方当前的会话工作目录。
        registered_workspaces: 已登记的项目目录白名单，仅用于非 Git 场景。

    Returns:
        已 ``resolve()`` 的项目根与版本控制身份。

    Raises:
        ProjectRootError: 上述任何一种拒绝场景。
    """
    candidate = Path(working_dir).expanduser()
    if not candidate.is_dir():
        raise ProjectRootError(
            "INVALID_WORKSPACE",
            f"工作目录不存在或不是目录：{candidate}",
        )
    workdir = candidate.resolve()

    # bare 仓库没有工作树，无法枚举文件，因此也不存在可建索引的项目根。
    if _git(workdir, "rev-parse", "--is-bare-repository") == "true":
        raise ProjectRootError(
            "BARE_REPO",
            f"工作目录是 bare 仓库（无工作树），不能建立索引：{workdir}",
        )

    # worktree 内 --show-toplevel 返回的是检出目录而不是主仓根，
    # 需要再用 common-dir 的父目录反查主仓；两者相等才是普通仓库。
    toplevel = _git(workdir, "rev-parse", "--show-toplevel")
    common_dir = (
        _git(workdir, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if toplevel
        else None
    )

    if toplevel and common_dir:
        top = _git_path(toplevel)
        common = _git_path(common_dir)
        # HEAD 取自检出目录：那才是被索引内容的真实提交。
        head, branch = _read_git_identity(workdir)

        # submodule 的 common-dir 落在主仓 .git/modules 下，但逻辑归属是
        # submodule 自身顶层，因此必须在 C.parent 判定之前分流。
        superproject = _git(workdir, "rev-parse", "--show-superproject-working-tree")
        if superproject:
            logger.debug("识别为 submodule：root=%s", top)
            return ProjectRoot(
                root=top, mode="git", git_head=head, branch=branch, workdir=top
            )

        if common.parent == top:
            logger.debug("识别为普通仓库：root=%s", top)
            return ProjectRoot(
                root=top, mode="git", git_head=head, branch=branch, workdir=top
            )

        logger.debug("识别为隔离 worktree：检出=%s 主仓根=%s", top, common.parent)
        return ProjectRoot(
            root=common.parent,
            mode="worktree",
            git_head=head,
            branch=branch,
            workdir=workdir,
        )

    # 非 Git 目录：root 就是工作目录本身，但必须通过已登记 workspace 白名单，
    # 以免把索引写进随会话删除的临时目录。
    if registered_workspaces is not None:
        registered = [
            Path(workspace).expanduser().resolve()
            for workspace in registered_workspaces
        ]
        if not any(_is_within(workdir, workspace) for workspace in registered):
            raise ProjectRootError(
                "NEEDS_PROJECT_DIR",
                f"工作目录不是 Git 仓库，且未登记为项目目录：{workdir}；"
                "请显式选择项目目录后重试",
            )

    logger.debug("识别为非 Git 目录：root=%s", workdir)
    return ProjectRoot(
        root=workdir, mode="plain", git_head=None, branch=None, workdir=workdir
    )


def ensure_index_dir(project_root: ProjectRoot) -> IndexPaths:
    """创建 ``<项目根>/.pulsecode/index`` 及 ``tmp/``、``vectors/``。

    只创建目录，不创建 manifest（那是 manifest 模块的职责）；返回完整布局，
    便于调用方直接使用``IndexPaths`` 内的各路径。

    Raises:
        RuntimeError: 布局不满足"索引目录直系位于项目根下"的硬约束。
    """
    dot_dir = project_root.root / INDEX_DIR_NAME
    index_dir = dot_dir / INDEX_SUBDIR
    # 硬约束：索引目录必须是项目根的直系子目录（<root>/.pulsecode/index），
    # 绝不允许落进 worktree 或会话临时目录。
    if not _is_within(index_dir, project_root.root) or (
        Path(os.path.normcase(str(dot_dir.parent)))
        != Path(os.path.normcase(str(project_root.root)))
    ):
        raise RuntimeError(
            "索引目录不在项目根下，拒绝创建："
            f"index={index_dir} root={project_root.root}"
        )

    paths = IndexPaths(
        root=index_dir,
        manifest=index_dir / "manifest.json",
        filelist=index_dir / "filelist.db",
        lexical=index_dir / "lexical.sqlite",
        vectors=index_dir / "vectors",
        graph=index_dir / "graph.json",
        lock=index_dir / ".index.lock",
        tmp=index_dir / "tmp",
        current=index_dir / CURRENT_POINTER_NAME,
        build_progress=index_dir / "build-progress.json",
    )
    for directory in (paths.root, paths.vectors, paths.tmp):
        directory.mkdir(parents=True, exist_ok=True)
    logger.debug("索引目录就绪：root=%s index=%s", project_root.root, paths.root)
    return paths


def ensure_gitignored(project_root: ProjectRoot) -> GitignoreStatus:
    """确保项目根的 ``.gitignore`` 忽略 ``/.pulsecode/``。

    - ``mode ∈ {git, worktree}``：必须写入 ``<root>/.gitignore``（主仓根，
      不是 worktree 内的检出副本），写后用 ``git check-ignore`` 校验。
    - ``mode="plain"``：``.gitignore`` 不存在则返回 ``"skipped"``，存在则追加。
    - 幂等：已包含该规则时返回 ``"ok"``，不重复写。

    Returns:
        ``"ok"`` / ``"skipped"`` / ``"degraded"``。

    Raises:
        ProjectRootError: 写入失败或忽略规则未生效，且未设置
            ``OH_RETRIEVAL_ALLOW_UNIGNORED=1``。
    """
    gitignore = project_root.root / ".gitignore"

    if project_root.mode == "plain" and not gitignore.exists():
        logger.debug("非 Git 目录没有 .gitignore，跳过：root=%s", project_root.root)
        return "skipped"

    try:
        _append_gitignore_entry(gitignore)
    except OSError as exc:
        return _deny_or_degrade(project_root, gitignore, f"写入失败：{exc}")

    # 非 Git 目录没有 git 可校验，追加成功即视为生效。
    if project_root.mode == "plain":
        return "ok"

    if _check_ignored(project_root.root):
        return "ok"
    return _deny_or_degrade(project_root, gitignore, "git check-ignore 未生效")


def _append_gitignore_entry(path: Path) -> None:
    """幂等、原子地把忽略规则追加到 ``path``。"""
    existing = ""
    if path.exists():
        existing = path.read_text(encoding="utf-8", errors="replace")
        if any(line.strip() == GITIGNORE_RULE for line in existing.splitlines()):
            logger.debug("忽略规则已存在：%s", path)
            return

    tmp_path = path.with_name(f".{path.name}.pulsecode.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{existing}{GITIGNORE_ENTRY}")
        os.replace(tmp_path, path)
        logger.debug("已写入索引忽略规则：%s", path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _check_ignored(root: Path) -> bool:
    """用 ``git check-ignore -q`` 校验索引目录是否真的被忽略。"""
    try:
        run_git_command(
            ["git", "--no-pager", "check-ignore", "-q", ".pulsecode/index"],
            root,
            expected_failure=True,
        )
    except GitCommandError:
        return False
    return True


def _deny_or_degrade(
    project_root: ProjectRoot, gitignore: Path, reason: str
) -> Literal["degraded"]:
    """忽略规则不可用时：默认拒绝建索引，显式开关存在时降级。"""
    if os.environ.get(ALLOW_UNIGNORED_ENV) == "1":
        logger.warning(
            "忽略规则未生效，降级为仅索引已跟踪文件："
            "root=%s mode=%s gitignore=%s reason=%s",
            project_root.root,
            project_root.mode,
            gitignore,
            reason,
        )
        return "degraded"
    raise ProjectRootError(
        "GITIGNORE_UNWRITABLE",
        f"无法确保 .gitignore 忽略索引目录，拒绝建立索引："
        f"root={project_root.root} gitignore={gitignore} reason={reason}；"
        f"如确需继续，可设置 {ALLOW_UNIGNORED_ENV}=1 降级",
    )
