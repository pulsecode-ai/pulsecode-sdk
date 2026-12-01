"""T27 一致性、降级与自愈测试。

覆盖 5 类场景：

1. 删除源文件：检索不再命中，status 文件数下降；
2. ``git checkout`` 回滚：命中恢复且不返回过期片段；
3. 索引目录损坏：manifest 删除/截断后自动重建，FTS5 db 损坏时明确报错；
4. chromadb 缺失：向量通道降级为词法+图，``degraded`` 原因可见；
5. 非 Git（plain）工作区：未登记目录 ``NEEDS_PROJECT_DIR``，已登记可用。

验收标准：系统要么自愈（重建后命中恢复），要么明确报错/降级，且不返回
过期内容。测试只用 monkeypatch 模拟 chromadb 缺失，不安装任何依赖。
"""

import importlib
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

import openhands.sdk.retrieval.vector as vector_module
from openhands.sdk.retrieval.manager import IndexManager
from openhands.sdk.retrieval.paths import ProjectRootError
from openhands.sdk.retrieval.vector import (
    ChromaUnavailable,
    InMemoryVectorIndex,
    build_vector_index,
)


ALPHA = 'def alpha_function():\n    return "alphaneedle"\n'
BETA = 'def beta_function():\n    return "betaneedle"\n'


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


def _init_repo(path: Path, files: dict[str, str]) -> Path:
    """初始化含一次提交的 Git 仓库；索引相关文件经 info/exclude 排除。"""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t27@example.com")
    _git(path, "config", "user.name", "T27")
    _git(path, "config", "commit.gpgsign", "false")
    (path / ".git" / "info" / "exclude").write_text(
        "/.gitignore\n/.pulsecode/\n", encoding="utf-8"
    )
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _paths(repo: Path) -> Path:
    return repo / ".pulsecode" / "index"


# ----------------------------------------------------------------------
# 场景 1：删除源文件
# ----------------------------------------------------------------------
def test_deleted_source_file_disappears_from_search_and_status(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA, "beta.py": BETA})
    with IndexManager.open(repo, vector_backend="memory") as manager:
        first = manager.ensure()
        assert first.files_total == 2
        assert first.files_indexed == 2
        assert [hit.path for hit in manager.search("alphaneedle").results] == [
            "alpha.py"
        ]

        (repo / "alpha.py").unlink()
        result = manager.update()
        status = manager.status()

        assert result.deleted == 1
        assert manager.search("alphaneedle").results == []
        assert status.files_total == 1
        assert status.files_indexed == 1
        assert status.files_pending == 0


# ----------------------------------------------------------------------
# 场景 2：git checkout 回滚
# ----------------------------------------------------------------------
def test_git_checkout_rollback_restores_hits_without_stale_snippet(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA})
    with IndexManager.open(repo, vector_backend="memory") as manager:
        manager.ensure()

        (repo / "alpha.py").write_text(
            'def alpha_function():\n    return "changedtext"\n', encoding="utf-8"
        )
        manager.update(changed_paths=["alpha.py"])
        assert manager.search("alphaneedle").results == []

        _git(repo, "checkout", "--", "alpha.py")
        manager.update(changed_paths=["alpha.py"])

        response = manager.search("alphaneedle")
        assert [hit.path for hit in response.results] == ["alpha.py"]
        snippet = response.results[0].snippet
        assert "alphaneedle" in snippet
        assert "changedtext" not in snippet


# ----------------------------------------------------------------------
# 场景 3：索引目录损坏
# ----------------------------------------------------------------------
def test_deleted_manifest_triggers_full_rebuild(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA})
    with IndexManager.open(repo, vector_backend="memory") as manager:
        manager.ensure()

    (_paths(repo) / "manifest.json").unlink()

    with IndexManager.open(repo, vector_backend="memory") as manager:
        status = manager.ensure()
        assert status.state == "ready"
        assert status.files_indexed == 1
        assert [hit.path for hit in manager.search("alphaneedle").results] == [
            "alpha.py"
        ]


def test_truncated_manifest_triggers_full_rebuild(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA})
    with IndexManager.open(repo, vector_backend="memory") as manager:
        manager.ensure()

    (_paths(repo) / "manifest.json").write_text("{ broken json", encoding="utf-8")

    with IndexManager.open(repo, vector_backend="memory") as manager:
        status = manager.ensure()
        assert status.state == "ready"
        assert status.files_indexed == 1
        assert [hit.path for hit in manager.search("alphaneedle").results] == [
            "alpha.py"
        ]


def test_truncated_fts_db_fails_loudly_instead_of_serving_stale(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA})
    with IndexManager.open(repo, vector_backend="memory") as manager:
        manager.ensure()

    (_paths(repo) / "lexical.sqlite").write_bytes(b"corrupted-not-sqlite" * 8)

    with pytest.raises(sqlite3.DatabaseError):
        IndexManager.open(repo, vector_backend="memory")


def test_deleted_fts_db_should_rebuild_or_error(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA})
    with IndexManager.open(repo, vector_backend="memory") as manager:
        manager.ensure()

    (_paths(repo) / "lexical.sqlite").unlink()

    with IndexManager.open(repo, vector_backend="memory") as manager:
        status = manager.ensure()
        hits = manager.search("alphaneedle").results
        assert hits, (
            f"删除 FTS db 后仍应自愈或明确报错，而不是静默丢数据："
            f"state={status.state} files_indexed={status.files_indexed}"
        )
        assert [hit.path for hit in hits] == ["alpha.py"]


def test_partial_fts_data_loss_triggers_full_rebuild(tmp_path: Path) -> None:
    """词法库仍在但部分行缺失时，依据 manifest 记录的块数触发全量重建。"""
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA, "beta.py": BETA})
    with IndexManager.open(repo, vector_backend="memory") as manager:
        manager.ensure()
        assert manager.search("alphaneedle").results

    conn = sqlite3.connect(str(_paths(repo) / "lexical.sqlite"))
    try:
        with conn:
            rowids = [
                int(row[0])
                for row in conn.execute(
                    "SELECT chunk_id FROM chunk_meta WHERE relpath = ?", ("alpha.py",)
                )
            ]
            assert rowids, "chunk_meta 应记录 alpha.py 的行区间"
            # contentless 表只能按 rowid 删除，按列删除是静默无效的。
            conn.executemany(
                "DELETE FROM chunks WHERE rowid = ?", [(r,) for r in rowids]
            )
            conn.execute("DELETE FROM chunk_meta WHERE relpath = ?", ("alpha.py",))
    finally:
        conn.close()

    with IndexManager.open(repo, vector_backend="memory") as manager:
        status = manager.ensure()
        assert status.state == "ready"
        assert [hit.path for hit in manager.search("alphaneedle").results] == [
            "alpha.py"
        ]


# ----------------------------------------------------------------------
# 场景 4：chromadb 缺失降级
# ----------------------------------------------------------------------
def _simulate_missing_chromadb(monkeypatch: pytest.MonkeyPatch) -> None:
    """把 ``vector`` 模块命名空间里的 ``importlib`` 换成拒绝 chromadb 的替身。

    只替换 ``openhands.sdk.retrieval.vector`` 的模块属性，避免影响全局
    ``importlib``；其他包仍走真实导入。
    """
    real_import_module = importlib.import_module

    class _MissingChroma:
        @staticmethod
        def import_module(name: str, package: str | None = None) -> Any:
            if name == "chromadb":
                raise ImportError("simulated missing chromadb")
            return real_import_module(name, package)

    monkeypatch.setattr(vector_module, "importlib", _MissingChroma())


def test_chromadb_missing_falls_back_to_memory_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _simulate_missing_chromadb(monkeypatch)

    backend = build_vector_index(tmp_path / "vectors", backend="auto")
    try:
        assert isinstance(backend, InMemoryVectorIndex)
    finally:
        backend.close()

    with pytest.raises(ChromaUnavailable):
        build_vector_index(tmp_path / "chroma", backend="chroma")


def test_chromadb_missing_degrades_to_lexical_and_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _simulate_missing_chromadb(monkeypatch)
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA})

    with IndexManager.open(repo, vector_backend="auto") as manager:
        status = manager.ensure()
        response = manager.search("alphaneedle")

        assert status.channels["lexical"] == "ok"
        assert status.channels["graph"] == "ok"
        assert status.channels["vector"] == "unavailable"
        assert response.degraded is not None
        assert "vector" in response.degraded
        assert [hit.path for hit in response.results] == ["alpha.py"]
        assert all("lexical" in hit.sources for hit in response.results)


# ----------------------------------------------------------------------
# 场景 5：非 Git（plain）工作区
# ----------------------------------------------------------------------


def test_unregistered_plain_workspace_needs_project_dir(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "alpha.py").write_text(ALPHA, encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()

    with pytest.raises(ProjectRootError) as exc_info:
        IndexManager.open(plain, registered_workspaces=[other], vector_backend="memory")

    assert exc_info.value.code == "NEEDS_PROJECT_DIR"


def test_registered_plain_workspace_is_usable(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "alpha.py").write_text(ALPHA, encoding="utf-8")

    with IndexManager.open(
        plain, registered_workspaces=[plain], vector_backend="memory"
    ) as manager:
        status = manager.ensure()

        assert status.mode == "plain"
        assert status.state == "ready"
        assert status.files_indexed == 1
        assert [hit.path for hit in manager.search("alphaneedle").results] == [
            "alpha.py"
        ]
