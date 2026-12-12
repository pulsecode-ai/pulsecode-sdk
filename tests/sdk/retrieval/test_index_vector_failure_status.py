"""T07 IndexStatus 透出向量嵌入失败状态：待补嵌数、重试次数与最近错误。"""

import subprocess
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from openhands.sdk.retrieval.manager import IndexManager, IndexStatus
from openhands.sdk.retrieval.vector import EmbeddingError


class _FailingEmbedder:
    """始终抛 ``EmbeddingError`` 的嵌入器，用于制造稳定失败。"""

    model_id = "failing"
    dimension = 4

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        raise EmbeddingError("embedding backend down")


class _FlakyEmbedder:
    """首次调用失败、之后成功的嵌入器，用于验证补嵌后状态归零。"""

    model_id = "flaky"
    dimension = 4

    def __init__(self) -> None:
        self.failed_once = False

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not self.failed_once:
            self.failed_once = True
            raise EmbeddingError("simulated transient failure")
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
    _git(path, "config", "user.email", "t07@example.com")
    _git(path, "config", "user.name", "T07")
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


def test_status_exposes_vector_failure(repo: Path) -> None:
    """嵌入失败后状态可见：ready 状态下 vector_failed_count>0 且错误非空。"""
    instance = IndexManager.open(
        repo, vector_backend="memory", embedder=_FailingEmbedder()
    )
    try:
        status = instance.ensure()
        assert status.state == "ready"
        assert status.vector_failed_count == 3
        assert status.last_vector_error and "embedding backend down" in (
            status.last_vector_error
        )

        follow_up = instance.status()
        assert follow_up.vector_failed_count == 3
        assert follow_up.vector_retry_attempts == 0
    finally:
        instance.close()


def test_retry_success_clears_failure_status(repo: Path) -> None:
    """补嵌成功后 state 归零：vector_failed_count==0 且 last_vector_error is None。"""
    instance = IndexManager.open(
        repo, vector_backend="memory", embedder=_FlakyEmbedder()
    )
    try:
        status = instance.ensure()
        assert status.state == "ready"
        assert status.vector_failed_count == 1
        assert status.last_vector_error is not None

        instance._retry_vector_failures()

        after = instance.status()
        assert after.vector_failed_count == 0
        assert after.last_vector_error is None
        assert instance._vector_failures == set()
    finally:
        instance.close()


def test_retry_attempts_increment(repo: Path) -> None:
    """每次定向补嵌重试 vector_retry_attempts 递增。"""
    instance = IndexManager.open(
        repo, vector_backend="memory", embedder=_FailingEmbedder()
    )
    try:
        instance.ensure()
        assert instance.status().vector_retry_attempts == 0

        instance._retry_vector_failures()
        assert instance.status().vector_retry_attempts == 1

        instance._retry_vector_failures()
        assert instance.status().vector_retry_attempts == 2
        assert instance.status().last_vector_error is not None
    finally:
        instance.close()


def test_index_status_defaults_keep_backward_compatibility() -> None:
    """旧消费者不传新字段仍可构造：三个新字段取默认值。"""
    snapshot = IndexStatus(
        workspace="w",
        project_root="/root",
        mode="local",
        state="ready",
        files_total=0,
        files_indexed=0,
        files_pending=0,
        files_skipped=0,
        size_bytes=0,
        schema_version=1,
        algo_version=1,
        embedding_model=None,
        channels={},
        gitignore="ok",
        updated_at="",
        last_error=None,
        head_changed=False,
    )
    assert snapshot.vector_failed_count == 0
    assert snapshot.vector_retry_attempts == 0
    assert snapshot.last_vector_error is None
