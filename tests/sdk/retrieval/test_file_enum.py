"""T04 文件枚举与排除规则的测试。"""

import subprocess
from pathlib import Path

from openhands.sdk.retrieval.file_enum import (
    MAX_FILE_BYTES,
    EnumerationResult,
    classify_paths,
    enumerate_files,
)
from openhands.sdk.retrieval.paths import resolve_project_root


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
    """初始化一个带单次提交的普通 Git 仓库。

    显式把仓库内的 ``.git/info/exclude`` 设为本地 excludes 文件，屏蔽宿主
    环境里可能存在的全局忽略规则（如全局忽略 ``node_modules``），保证硬排除
    测试验证的是本模块的目录剪枝而非用户的全局配置。
    """
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "t04@example.com")
    _git(path, "config", "user.name", "T04")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "config", "core.excludesFile", str(path / ".git" / "info" / "exclude"))
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    return path


def _relpaths(result: EnumerationResult) -> set[str]:
    return {candidate.relpath for candidate in result.files}


def test_git_enumerates_tracked_and_untracked(tmp_path: Path) -> None:
    """tracked 与未被忽略的 untracked 都出现；被忽略的不出现；路径用 "/"。"""
    repo = _init_repo(tmp_path / "repo")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    (repo / "ignored.txt").write_text("x\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")

    result = enumerate_files(resolve_project_root(repo))

    paths = _relpaths(result)
    assert result.mode == "git"
    assert "README.md" in paths  # tracked
    assert "src/app.py" in paths  # untracked，未被忽略
    assert "ignored.txt" not in paths  # 被 .gitignore 忽略
    assert all("\\" not in relpath for relpath in paths)


def test_hard_excluded_dirs_are_skipped(tmp_path: Path) -> None:
    """硬排除目录（任意层级）即使未被忽略也不进入候选。"""
    repo = _init_repo(tmp_path / "repo")
    for rel in (
        "node_modules/a.js",
        ".pulsecode/index/x",
        "dist/y",
        "build/z",
        "src/main.py",
    ):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n", encoding="utf-8")

    result = enumerate_files(resolve_project_root(repo))

    paths = _relpaths(result)
    assert "node_modules/a.js" not in paths
    assert ".pulsecode/index/x" not in paths
    assert "dist/y" not in paths
    assert "build/z" not in paths
    assert "src/main.py" in paths


def test_sensitive_files_are_skipped(tmp_path: Path) -> None:
    """.env、.env.*、*.pem 等敏感文件被跳过并计入 sensitive。"""
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".env").write_text("A=1\n", encoding="utf-8")
    (project / ".env.local").write_text("B=2\n", encoding="utf-8")
    (project / "secret.pem").write_text("key\n", encoding="utf-8")
    (project / "app.py").write_text("print(1)\n", encoding="utf-8")

    result = enumerate_files(
        resolve_project_root(project, registered_workspaces=[project])
    )

    paths = _relpaths(result)
    assert ".env" not in paths
    assert ".env.local" not in paths
    assert "secret.pem" not in paths
    assert "app.py" in paths
    assert result.skipped.get("sensitive") == 3


def test_too_large_file_is_skipped(tmp_path: Path) -> None:
    """超过 1 MiB 的文件被跳过并计入 too_large。"""
    project = tmp_path / "proj"
    project.mkdir()
    big_bytes = int(1.5 * 1024 * 1024)
    assert big_bytes > MAX_FILE_BYTES
    (project / "big.txt").write_bytes(b"a" * big_bytes)
    (project / "small.txt").write_text("ok\n", encoding="utf-8")

    result = enumerate_files(
        resolve_project_root(project, registered_workspaces=[project])
    )

    paths = _relpaths(result)
    assert "big.txt" not in paths
    assert "small.txt" in paths
    assert result.skipped.get("too_large", 0) >= 1


def test_binary_file_is_skipped(tmp_path: Path) -> None:
    """前 8 KiB 含 \\x00 的文件被跳过并计入 binary。"""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "blob.bin").write_bytes(b"abc\x00def")
    (project / "text.txt").write_text("hello\n", encoding="utf-8")

    result = enumerate_files(
        resolve_project_root(project, registered_workspaces=[project])
    )

    paths = _relpaths(result)
    assert "blob.bin" not in paths
    assert "text.txt" in paths
    assert result.skipped.get("binary", 0) >= 1


def test_plain_directory_uses_walk_and_relative_paths(tmp_path: Path) -> None:
    """非 Git 目录：mode=walk，relpath 相对该目录。"""
    project = tmp_path / "plain"
    (project / "sub").mkdir(parents=True)
    (project / "top.txt").write_text("t\n", encoding="utf-8")
    (project / "sub" / "inner.py").write_text("x = 1\n", encoding="utf-8")

    root = resolve_project_root(project, registered_workspaces=[project])
    result = enumerate_files(root)

    assert result.mode == "walk"
    assert root.workdir == project.resolve()
    assert _relpaths(result) == {"top.txt", "sub/inner.py"}


def test_truncation_and_determinism(tmp_path: Path) -> None:
    """max_files 截断为排序后的前 max_files 个，且两次调用完全一致。"""
    project = tmp_path / "det"
    project.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (project / name).write_text("x\n", encoding="utf-8")

    root = resolve_project_root(project, registered_workspaces=[project])
    first = enumerate_files(root, max_files=2)
    second = enumerate_files(root, max_files=2)

    assert first.truncated is True
    assert len(first.files) == 2
    assert [candidate.relpath for candidate in first.files] == ["a.txt", "b.txt"]
    assert first == second


def test_classify_paths_only_touches_requested_files(tmp_path: Path) -> None:
    """显式路径过滤不枚举目录，只返回给定且通过的候选。"""
    project = tmp_path / "explicit"
    project.mkdir()
    (project / "a.py").write_text("x = 1\n", encoding="utf-8")
    (project / "b.py").write_text("x = 2\n", encoding="utf-8")
    (project / "secret.pem").write_text("key\n", encoding="utf-8")

    root = resolve_project_root(project, registered_workspaces=[project])
    result = classify_paths(root, ["a.py", "secret.pem", "missing.py"])

    assert [candidate.relpath for candidate in result.files] == ["a.py"]
    assert result.skipped.get("sensitive") == 1
    assert result.skipped.get("missing") == 1
