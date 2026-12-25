"""ensure 快路径（变更探测锁外化 + stat_only）的回归测试。

无变更时 ensure 必须全程不取 ``_guard``：变更探测是纯 stat 只读操作，
持锁做全量枚举+逐文件内容探测会让大项目上所有 ``code_search`` 5 秒超时。
"""

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from openhands.sdk.retrieval.file_enum import enumerate_files
from openhands.sdk.retrieval.manager import IndexManager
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
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "fp@example.com")
    _git(path, "config", "user.name", "FP")
    exclude = path / ".git" / "info" / "exclude"
    exclude.write_text("/.gitignore\n/.pulsecode/\n", encoding="utf-8")
    (path / "alpha.py").write_text(
        '"""Alpha module."""\n\n\ndef alpha_function() -> str:\n'
        '    return "alphaneedle"\n',
        encoding="utf-8",
    )
    _git(path, "add", "alpha.py")
    _git(path, "commit", "-m", "init")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _init_repo(tmp_path / "repo")


@pytest.fixture
def manager(repo: Path) -> Iterator[IndexManager]:
    instance = IndexManager.open(repo, vector_backend="memory")
    try:
        yield instance
    finally:
        instance.close()


def test_second_ensure_skips_guard_when_no_changes(
    manager: IndexManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """内容未变时再次 ensure 不进入 _guard（变更探测在锁外完成）。"""
    manager.ensure()

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("无变更的 ensure 不应进入 _guard")

    monkeypatch.setattr(manager, "_guard", _fail)

    status = manager.ensure()

    assert status.state == "ready"
    assert status.files_indexed == 1


def test_ensure_reenters_guard_when_changes_detected(
    manager: IndexManager, repo: Path
) -> None:
    """快扫发现差异时必须走锁内更新路径，把新文件纳入索引。"""
    manager.ensure()
    (repo / "delta.py").write_text(
        '"""Delta module."""\n\n\ndef delta_function() -> str:\n'
        '    return "deltaneedle"\n',
        encoding="utf-8",
    )

    status = manager.ensure()

    assert status.files_indexed == 2
    hits = manager.search("deltaneedle")
    assert hits.results != []


def test_stat_only_keeps_binary_files_for_change_probe(tmp_path: Path) -> None:
    """stat_only 模式跳过二进制内容探测：探测阶段放行、不逐文件打开内容。"""
    root = _init_repo(tmp_path / "binrepo")
    (root / "blob.bin").write_bytes(b"\x00\x01binary")
    _git(root, "add", "blob.bin")

    strict = enumerate_files(resolve_project_root(root))
    probe = enumerate_files(resolve_project_root(root), stat_only=True)

    assert "blob.bin" not in {c.relpath for c in strict.files}
    assert "blob.bin" in {c.relpath for c in probe.files}
    assert "binary" not in probe.skipped
