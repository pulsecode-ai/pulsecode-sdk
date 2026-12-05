"""T35 索引重建原子化测试：版本目录 + ``current`` 指针切换。

覆盖：

1. 另一实例常开 ``filelist.db`` 时重建：不抛 Windows 文件占用错误，旧索引仍可
   检索，``current`` 指向新版本且新版本清单完整；
2. 切换指针失败：``current`` 保持旧版本，旧索引继续 ``ready``；
3. 旧扁平布局（无 ``current``）仍可 ensure/status/update/search，重建后迁移到
   版本目录布局；
4. 成功切换后清理过旧的版本目录（保留当前与最近一个旧版本）；
5. ``open_shared_manager`` 透传 ``registered_workspaces``。
"""

import sqlite3
import subprocess
from pathlib import Path

import pytest

import openhands.sdk.retrieval.manager as manager_module
from openhands.sdk.retrieval.manager import (
    IndexManager,
    close_shared_managers,
    open_shared_manager,
)
from openhands.sdk.retrieval.manifest import load_manifest
from openhands.sdk.retrieval.paths import ProjectRootError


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
    _git(path, "config", "user.email", "t35@example.com")
    _git(path, "config", "user.name", "T35")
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


def _index_dir(repo: Path) -> Path:
    return repo / ".pulsecode" / "index"


def _read_current(repo: Path) -> str:
    return (_index_dir(repo) / "current").read_text(encoding="utf-8").strip()


def test_rebuild_survives_other_instance_holding_filelist(tmp_path: Path) -> None:
    """另一实例常开扁平 filelist.db 时重建仍成功切换，且不丢 manifest。"""
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA, "beta.py": BETA})
    index_dir = _index_dir(repo)

    with IndexManager.open(repo, vector_backend="memory") as manager:
        assert manager.ensure().state == "ready"
        flat_db = index_dir / "filelist.db"
        assert flat_db.exists()

        # 模拟另一进程/实例：常开旧活动目录的 filelist.db。
        conn = sqlite3.connect(str(flat_db), check_same_thread=False)
        try:
            before = conn.execute("SELECT count(*) FROM files").fetchone()[0]
            assert before >= 1

            # 旧实现会在这里对 filelist.db 做 os.replace，Windows 上抛 WinError 32。
            status = manager.rebuild()

            assert status.state == "ready"
            assert [hit.path for hit in manager.search("alphaneedle").results] == [
                "alpha.py"
            ]
            # 旧索引文件未被移走/破坏，占用连接仍可正常读取。
            assert conn.execute("SELECT count(*) FROM files").fetchone()[0] == before
        finally:
            conn.close()

        version = _read_current(repo)
        assert version.startswith("v-")
        new_dir = index_dir / version
        assert (new_dir / "manifest.json").exists()
        assert load_manifest(new_dir / "manifest.json") is not None
        # 旧扁平索引的 manifest 仍然存在，没有被「先移走」的半截状态破坏。
        assert (index_dir / "manifest.json").exists()
        assert manager.status().state == "ready"


def test_rebuild_pointer_failure_keeps_old_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """切换 current 失败时回滚：指针仍指旧版本，旧索引继续 ready。"""
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA})

    with IndexManager.open(repo, vector_backend="memory") as manager:
        assert manager.ensure().state == "ready"
        assert manager.rebuild().state == "ready"
        current_before = _read_current(repo)
        assert current_before.startswith("v-")

        def _boom(_paths: object, _version: str) -> None:
            raise OSError("simulated current pointer failure")

        monkeypatch.setattr(manager_module, "write_current_pointer", _boom)

        status = manager.rebuild()

        assert status.state == "ready"
        assert _read_current(repo) == current_before
        assert [hit.path for hit in manager.search("alphaneedle").results] == [
            "alpha.py"
        ]
        # 失败构建出的临时版本目录不应残留成为可选活动版本。
        versions = sorted(
            entry.name
            for entry in _index_dir(repo).iterdir()
            if entry.is_dir() and entry.name.startswith("v-")
        )
        assert versions == [current_before]


def test_flat_index_stays_compatible_then_migrates_on_rebuild(
    tmp_path: Path,
) -> None:
    """无 current 的旧扁平索引可正常使用；一次 rebuild 后迁移到版本目录。"""
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA})
    index_dir = _index_dir(repo)

    with IndexManager.open(repo, vector_backend="memory") as manager:
        assert manager.ensure().state == "ready"
        assert not (index_dir / "current").exists()
        assert (index_dir / "manifest.json").exists()

    # 重新打开旧扁平索引：ensure/status/update/search 均按扁平布局工作。
    with IndexManager.open(repo, vector_backend="memory") as manager:
        assert manager.status().state == "ready"
        assert manager.ensure().state == "ready"
        assert manager.search("alphaneedle").results
        assert manager.update().added == 0
        assert not (index_dir / "current").exists()

        assert manager.rebuild().state == "ready"

    version = _read_current(repo)
    assert version.startswith("v-")
    new_dir = index_dir / version
    assert (new_dir / "manifest.json").exists()
    assert (new_dir / "filelist.db").exists()
    assert (new_dir / "lexical.sqlite").exists()

    # 迁移后重新打开以 current 指向的版本目录为活动索引。
    with IndexManager.open(repo, vector_backend="memory") as manager:
        assert manager.status().state == "ready"
        assert [hit.path for hit in manager.search("alphaneedle").results] == [
            "alpha.py"
        ]


def test_rebuild_prunes_older_versions(tmp_path: Path) -> None:
    """连续重建保留当前与最近一个旧版本，更旧的版本目录被清理。"""
    repo = _init_repo(tmp_path / "repo", {"alpha.py": ALPHA})
    index_dir = _index_dir(repo)

    with IndexManager.open(repo, vector_backend="memory") as manager:
        assert manager.ensure().state == "ready"
        versions: list[str] = []
        for _ in range(3):
            assert manager.rebuild().state == "ready"
            versions.append(_read_current(repo))

    assert len(set(versions)) == 3
    assert (index_dir / versions[2]).is_dir()
    assert (index_dir / versions[1]).is_dir()
    assert not (index_dir / versions[0]).is_dir()


def test_open_shared_manager_passes_registered_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """open_shared_manager 把 registered_workspaces 透传给项目根解析与 open。"""
    from openhands.sdk.retrieval import manager as manager_module
    from openhands.sdk.retrieval.vector import NullEmbedder

    # 生产链路改为必需真实向量嵌入器；此用例只验证工作区透传，注入空实现以避免联网。
    monkeypatch.setattr(
        manager_module, "_build_default_embedder", lambda: NullEmbedder()
    )
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "alpha.py").write_text(ALPHA, encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()

    with pytest.raises(ProjectRootError) as exc_info:
        open_shared_manager(plain, registered_workspaces=[other])
    assert exc_info.value.code == "NEEDS_PROJECT_DIR"

    manager = open_shared_manager(plain, registered_workspaces=[plain])
    try:
        assert manager.status().mode == "plain"
        assert manager.ensure().state == "ready"
        assert manager.search("alphaneedle").results
        # 同一项目根复用同一实例。
        assert open_shared_manager(plain, registered_workspaces=[plain]) is manager
    finally:
        close_shared_managers()
