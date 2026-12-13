"""T04 构建看门狗：卡死构建自动中止、释放锁、可续建、正常构建不误杀。"""

import subprocess
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from openhands.sdk.retrieval.manager import IndexManager


class _HangingEmbedder:
    """可解除阻塞的「卡死」嵌入器。

    首个 ``embed`` 正常返回（让流水线至少完成一个文件），之后阻塞直到构建
    收到看门狗取消信号才返回，模拟一个「永不返回」的后端；协作式取消后由
    ``_run_update`` 在下一个检查点退出。
    """

    model_id = "hanging"
    dimension = 4

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.cancel_event: threading.Event | None = None
        self.hang = True
        self.calls = 0

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        if self.hang and self.calls > 1:
            self.entered.set()
            assert self.cancel_event is not None
            self.cancel_event.wait(10)
        return [[0.0] * self.dimension for _ in texts]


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
    """初始化含 3 个源文件的 Git 仓库。"""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "t04@example.com")
    _git(path, "config", "user.name", "T04")
    _git(path, "config", "commit.gpgsign", "false")
    exclude = path / ".git" / "info" / "exclude"
    exclude.write_text("/.gitignore\n/.pulsecode/\n", encoding="utf-8")
    (path / "alpha.py").write_text(
        '"""Alpha module."""\n\n\ndef alpha_function() -> str:\n'
        '    return "alphaneedle"\n',
        encoding="utf-8",
    )
    (path / "beta.py").write_text(
        '"""Beta module."""\n\n\ndef beta_function() -> str:\n'
        '    return "betaneedle"\n',
        encoding="utf-8",
    )
    (path / "gamma.md").write_text("# Gamma\n\ngammaneedle\n", encoding="utf-8")
    _git(path, "add", "alpha.py", "beta.py", "gamma.md")
    _git(path, "commit", "-m", "init")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Path]:
    yield _init_repo(tmp_path / "repo")


def _shrink_watchdog(instance: IndexManager, *, threshold: float = 0.2) -> None:
    """只压低嵌入阶段的看门狗阈值，其余阶段保持宽阈值以免误杀枚举/哈希。"""
    instance._watchdog_interval = 0.02
    instance._watchdog_thresholds = {"embedding": threshold}
    instance._watchdog_default_threshold = 30 * 60.0


def _restore_watchdog(instance: IndexManager) -> None:
    """恢复较宽阈值，避免续建等快速路径被误杀。"""
    instance._watchdog_thresholds = {"hashing": 30 * 60.0, "embedding": 10 * 60.0}
    instance._watchdog_default_threshold = 30 * 60.0


def test_watchdog_aborts_hanging_embedder_and_releases_lock(repo: Path) -> None:
    """嵌入阶段无进度超阈值 → 看门狗中止、锁释放、状态可读为 error。"""
    embedder = _HangingEmbedder()
    instance = IndexManager.open(repo, vector_backend="memory", embedder=embedder)
    embedder.cancel_event = instance._cancel_event
    _shrink_watchdog(instance)
    build = threading.Thread(target=instance.ensure, daemon=True)
    try:
        build.start()
        assert embedder.entered.wait(5), "嵌入器未进入阻塞"
        build.join(10)
        assert not build.is_alive(), "看门狗未能中止卡死的构建"

        status = instance.status()
        assert status.state == "error"
        assert status.last_error and "看门狗" in status.last_error
        assert status.state != "building"

        # 锁已释放：后续 status 立即返回（不会撞上被卡死线程持有的锁）。
        started = time.monotonic()
        again = instance.status()
        assert time.monotonic() - started < 2
        assert again.state == "error"
    finally:
        embedder.hang = False
        build.join(5)
        instance.close()


def test_cancelled_build_resumes_without_reset(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """看门狗取消后，下次 ensure 复用 checkpoint 续建：不 reset、不丢进度。"""
    embedder = _HangingEmbedder()
    instance = IndexManager.open(repo, vector_backend="memory", embedder=embedder)
    embedder.cancel_event = instance._cancel_event
    _shrink_watchdog(instance)

    reset_calls = {"n": 0}
    original_reset = instance._reset_indexes

    def spy_reset() -> None:
        reset_calls["n"] += 1
        original_reset()

    monkeypatch.setattr(instance, "_reset_indexes", spy_reset)
    build = threading.Thread(target=instance.ensure, daemon=True)
    try:
        build.start()
        assert embedder.entered.wait(5)
        build.join(10)
        assert not build.is_alive()
        assert instance.status().state == "error"

        checkpoint = instance._load_build_checkpoint()
        assert checkpoint is not None, "取消后必须保留进度文件"
        done_at_cancel = checkpoint.files_done
        assert done_at_cancel >= 1
        resets_before_resume = reset_calls["n"]

        # 放开嵌入后端后再次 ensure：应续建并快速完成，进度不回退。
        embedder.hang = False
        _restore_watchdog(instance)
        status = instance.ensure()
        assert status.state == "ready"
        assert status.files_indexed == 3
        assert reset_calls["n"] == resets_before_resume
        assert not instance._paths.build_progress.exists()
    finally:
        embedder.hang = False
        build.join(5)
        instance.close()


def test_fast_build_not_killed_by_watchdog(repo: Path) -> None:
    """正常快速构建不会被看门狗误杀。"""
    instance = IndexManager.open(repo, vector_backend="memory")
    instance._watchdog_interval = 0.02
    try:
        status = instance.ensure()
        assert status.state == "ready"
        assert instance.status().state == "ready"
        assert not instance._cancel_event.is_set()
    finally:
        instance.close()


def test_advance_progress_refreshes_heartbeat(repo: Path) -> None:
    """进度推进时刷新心跳时间戳（看门狗据此判定有无进度）。"""
    instance = IndexManager.open(repo, vector_backend="memory")
    try:
        instance._begin_build(first=True)
        try:
            before = instance._build_heartbeat_at
            time.sleep(0.01)
            instance._advance_build_progress()
            after = instance._build_heartbeat_at
            assert after > before
        finally:
            instance._end_build()
    finally:
        instance.close()
