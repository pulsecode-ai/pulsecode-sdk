"""T09 渐进可用：向量阶段预算耗尽后索引先行 ready、后台补嵌收敛。

验收映射：
- 默认（600s 下限）下小项目不受影响：慢嵌入也全部嵌完，零回归护栏；
- 覆盖率达标（50%）且下限已过后：本地通道（词法+图）完成即 ready，
  延后文件记入补嵌清单，词法检索不受影响；
- 补嵌分批执行且不设轮次上限，清单最终清零。
"""

import json
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from openhands.sdk.retrieval.manager import IndexManager


def _git(cwd: Path, *args: str) -> None:
    import subprocess

    result = subprocess.run(
        ["git", "--no-pager", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} 失败：{result.stderr}"


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Path]:
    """初始化含四个源文件的 Git 仓库。"""
    path = tmp_path / "repo"
    path.mkdir(parents=True)
    _git(path, "init")
    _git(path, "config", "user.email", "t09@example.com")
    _git(path, "config", "user.name", "T09")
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
    (path / "gamma.py").write_text(
        '"""Gamma module."""\n\n\ndef gamma_function() -> str:\n'
        '    return "gammaneedle"\n',
        encoding="utf-8",
    )
    (path / "delta.py").write_text(
        '"""Delta module."""\n\n\ndef delta_function() -> str:\n'
        '    return "deltaneedle"\n',
        encoding="utf-8",
    )
    _git(path, "add", "alpha.py", "beta.py", "gamma.py", "delta.py")
    _git(path, "commit", "-m", "init")
    yield path


class _SlowEmbedder:
    model_id = "BAAI/bge-m3"
    dimension = 4

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        time.sleep(1.0)
        return [[0.0, 0.0, 0.0, 0.0] for _ in texts]


class _FastEmbedder:
    model_id = "BAAI/bge-m3"
    dimension = 4

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


def test_default_budget_off_embeds_every_file(repo: Path) -> None:
    """回归护栏：默认不设预算时，慢嵌入也全部嵌完、无补嵌清单。"""
    embedder = _SlowEmbedder()
    instance = IndexManager.open(repo, vector_backend="memory", embedder=embedder)
    try:
        status = instance.ensure()

        assert status.state == "ready"
        assert status.files_indexed == 4
        # 每文件恰好嵌入一次（4 次），行为与既往完全一致。
        assert embedder.calls == 4
        assert status.vector_failed_count == 0
        assert not instance._vector_failures
        retry_path = repo / ".pulsecode" / "index" / "vector-retry.json"
        if retry_path.exists():
            payload = json.loads(retry_path.read_text(encoding="utf-8"))
            assert payload["relpaths"] == []
    finally:
        instance.close()


def test_budget_cutoff_keeps_lexical_ready_and_defers_vectors(repo: Path) -> None:
    """预算 0.5s + 每文件嵌入 1s：构建先行 ready，词法可用，向量延后补嵌。"""
    embedder = _SlowEmbedder()
    instance = IndexManager.open(
        repo,
        vector_backend="memory",
        embedder=embedder,
        progressive_min_seconds=0.5,
    )
    try:
        status = instance.ensure()

        assert status.state == "ready"
        # 四文件词法+图全部落盘（files_indexed 按 filelist 计）。
        assert status.files_indexed == 4
        # 前 2 个被 worker 立即领走在飞（正常嵌入），后 2 个留队列被延后：
        # 实际嵌入调用只有 2 次（决定性信号，不依赖墙钟）。
        assert embedder.calls == 2
        assert status.vector_failed_count == 2
        # 词法检索不受向量延后影响。
        hits = instance.search("alphaneedle")
        assert hits.results != []
        # 补嵌清单落盘，供后台重试。
        payload = json.loads(
            (repo / ".pulsecode" / "index" / "vector-retry.json").read_text(
                encoding="utf-8"
            )
        )
        assert set(payload["relpaths"]) == set(instance._vector_failures)
    finally:
        instance.close()


def test_deferred_vectors_filled_by_retry(repo: Path) -> None:
    """延后文件经补嵌重试（快嵌入）后缺失清零，清单同步清空。"""
    embedder = _SlowEmbedder()
    instance = IndexManager.open(
        repo,
        vector_backend="memory",
        embedder=embedder,
        progressive_min_seconds=0.5,
    )
    try:
        status = instance.ensure()
        deferred = status.vector_failed_count
        assert deferred == 2

        instance._embedder = _FastEmbedder()
        instance._retry_vector_failures()

        status = instance.status()
        assert status.vector_failed_count == 0
        assert not instance._vector_failures
        # 词法检索仍正常。
        hits = instance.search("betaneedle")
        assert hits.results != []
    finally:
        instance.close()


def test_large_deferred_set_filled_in_batches(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """延后文件超过单批大小时分批补嵌，最终全部清零。"""
    from openhands.sdk.retrieval import manager as manager_module

    # 8 文件：2 个在飞被正常嵌入，覆盖率达 50%（4 个）后切断 → 4 个延后。
    files = ["alpha", "beta", "gamma", "delta", "eps", "zeta", "eta", "theta"]
    for name in files[2:]:
        (repo / f"{name}.py").write_text(
            f'"""{name.title()} module."""\n\n\ndef {name}_function() -> str:\n'
            f'    return "{name}needle"\n',
            encoding="utf-8",
        )
    _git(repo, "add", *(f"{n}.py" for n in files))
    _git(repo, "commit", "-m", "more")

    monkeypatch.setattr(manager_module, "_REEMBED_BATCH_SIZE", 2)
    embedder = _SlowEmbedder()
    instance = IndexManager.open(
        repo,
        vector_backend="memory",
        embedder=embedder,
        progressive_min_seconds=0.5,
    )
    try:
        status = instance.ensure()

        assert status.state == "ready"
        assert status.files_indexed == 8
        assert status.vector_failed_count == 4
        assert embedder.calls == 4

        instance._embedder = _FastEmbedder()
        instance._retry_vector_failures()

        status = instance.status()
        assert status.vector_failed_count == 0
        assert not instance._vector_failures
    finally:
        instance.close()


def test_retry_scheduling_never_gives_up(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """退避轮次超过既有序列后仍继续调度（用最长间隔循环），不放弃剩余文件。"""
    instance = IndexManager.open(repo, vector_backend="memory")
    try:
        instance._vector_failures.add("alpha.py")
        instance._vector_retry_attempts = 99
        instance._schedule_vector_retry()

        timer = instance._vector_retry_timer
        assert timer is not None
        assert timer.interval == 600.0
        timer.cancel()
    finally:
        instance.close()
