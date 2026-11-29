"""T01 项目根解析与索引目录准备的测试。"""

import subprocess
import uuid
from pathlib import Path

import pytest

from openhands.sdk.retrieval.paths import (
    ProjectRootError,
    ensure_gitignored,
    ensure_index_dir,
    resolve_project_root,
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "--no-pager", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} 失败：{result.stderr}"
    return result.stdout.strip()


def _init_repo(path: Path) -> Path:
    """初始化一个带单次提交的普通 Git 仓库。"""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "t01@example.com")
    _git(path, "config", "user.name", "T01")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    return path


def test_git_repository_resolves_to_repo_root(tmp_path: Path) -> None:
    """普通 Git 仓库：mode=git，root 为仓库根，并准备索引布局。"""
    repo = _init_repo(tmp_path / "repo")

    root = resolve_project_root(repo)

    assert root.mode == "git"
    assert root.root == repo.resolve()
    # git 模式下 workdir 与 root 同为仓库根。
    assert root.workdir == repo.resolve()
    assert root.git_head is not None
    assert root.branch is not None
    assert root.branch != "HEAD"

    # 设计强约束：忽略规则先于索引目录创建。
    assert ensure_gitignored(root) == "ok"
    paths = ensure_index_dir(root)

    # 目录布局完整，且索引目录直系位于项目根下。
    assert paths.root == repo.resolve() / ".pulsecode" / "index"
    assert paths.root.parent.parent == repo.resolve()
    assert paths.manifest == paths.root / "manifest.json"
    assert paths.filelist == paths.root / "filelist.db"
    assert paths.lexical == paths.root / "lexical.sqlite"
    assert paths.vectors == paths.root / "vectors"
    assert paths.graph == paths.root / "graph.json"
    assert paths.lock == paths.root / ".index.lock"
    assert paths.tmp == paths.root / "tmp"
    for directory in (paths.root, paths.vectors, paths.tmp):
        assert directory.is_dir()
    # manifest 不在 T01 范围内，不得被创建。
    assert not paths.manifest.exists()

    # 幂等：第二次调用仍为 ok，且规则只出现一次。
    assert ensure_gitignored(root) == "ok"
    gitignore_lines = (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert gitignore_lines.count("/.pulsecode/") == 1


def test_worktree_resolves_to_main_repository_root(tmp_path: Path) -> None:
    """隔离 worktree：root 反查到主仓根，而不是检出目录。"""
    repo = _init_repo(tmp_path / "repo")
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-b", "t01-worktree", str(worktree))

    root = resolve_project_root(worktree)

    assert root.mode == "worktree"
    assert root.root == repo.resolve()
    # workdir 是 worktree 检出目录，不同于主仓根。
    assert root.workdir == worktree.resolve()
    # HEAD/分支取自检出目录，即被索引内容所在的提交。
    assert root.branch == "t01-worktree"


def test_plain_registered_directory_is_accepted(tmp_path: Path) -> None:
    """非 Git 但已登记：mode=plain，root 为目录本身；无 .gitignore 时跳过。"""
    project = tmp_path / "plain-project"
    project.mkdir()

    root = resolve_project_root(project, registered_workspaces=[project])

    assert root.mode == "plain"
    assert root.root == project.resolve()
    # plain 模式下 workdir 与 root 同为目录本身。
    assert root.workdir == project.resolve()
    assert root.git_head is None
    assert root.branch is None

    assert ensure_gitignored(root) == "skipped"
    (project / ".gitignore").write_text("*.log\n", encoding="utf-8")
    assert ensure_gitignored(root) == "ok"
    assert ensure_gitignored(root) == "ok"
    lines = (project / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert lines.count("/.pulsecode/") == 1


def test_plain_unregistered_directory_is_rejected(tmp_path: Path) -> None:
    """非 Git 且未登记：返回 NEEDS_PROJECT_DIR，且不产生索引目录。"""
    project = tmp_path / "unregistered"
    project.mkdir()

    with pytest.raises(ProjectRootError) as excinfo:
        resolve_project_root(project, registered_workspaces=[])

    assert excinfo.value.code == "NEEDS_PROJECT_DIR"
    assert not (project / ".pulsecode").exists()


def test_dev_session_workspace_is_rejected(tmp_path: Path) -> None:
    """dev 风格的会话临时目录（32 位 hex）必须被拒绝。"""
    session = tmp_path / "agent-canvas" / "workspaces" / uuid.uuid4().hex
    session.mkdir(parents=True)

    with pytest.raises(ProjectRootError) as excinfo:
        resolve_project_root(session, registered_workspaces=[])

    assert excinfo.value.code == "NEEDS_PROJECT_DIR"
    assert not (session / ".pulsecode").exists()


def test_submodule_resolves_to_its_own_toplevel(tmp_path: Path) -> None:
    """submodule 检出：root 为 submodule 自身顶层，mode 仍为 git。"""
    superproject = _init_repo(tmp_path / "super")
    sub_source = _init_repo(tmp_path / "sub-source")
    _git(
        superproject,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        sub_source.as_posix(),
        "sub",
    )
    _git(superproject, "commit", "-m", "add submodule")

    submodule = superproject / "sub"
    root = resolve_project_root(submodule)

    assert root.mode == "git"
    assert root.root == submodule.resolve()
    # submodule 检出按普通 git 处理，workdir 同为其顶层。
    assert root.workdir == submodule.resolve()


def test_bare_repository_is_rejected(tmp_path: Path) -> None:
    """bare 仓库没有工作树：返回 BARE_REPO。"""
    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "--bare", str(bare))

    with pytest.raises(ProjectRootError) as excinfo:
        resolve_project_root(bare)

    assert excinfo.value.code == "BARE_REPO"
