"""T11 三路并行构建：慢向量通道下的构建正确性、融合一致性与失败隔离。

验收映射：
- 向量通道慢（每文件嵌入有延迟）时构建仍完成、两路命中集合正确；
- 本地通道与向量通道重叠执行（嵌入调用被并发消费，构建时长接近向量通道
  而非串行叠加）；
- 向量失败的文件不阻塞构建、记入补嵌清单，词法检索不受影响。
"""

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
    """初始化含两个源文件的 Git 仓库。"""
    path = tmp_path / "repo"
    path.mkdir(parents=True)
    _git(path, "init")
    _git(path, "config", "user.email", "t11@example.com")
    _git(path, "config", "user.name", "T11")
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
    _git(path, "add", "alpha.py", "beta.py")
    _git(path, "commit", "-m", "init")
    yield path


def test_slow_vector_channel_overlaps_local_channel(repo: Path) -> None:
    """向量通道每文件 1s 时，两文件构建时长显著低于串行叠加。"""

    class _SlowEmbedder:
        model_id = "BAAI/bge-m3"
        dimension = 4

        def embed(self, texts: Sequence[str]) -> list[list[float]]:
            time.sleep(1.0)
            return [[0.0, 0.0, 0.0, 0.0] for _ in texts]

    instance = IndexManager.open(
        repo, vector_backend="memory", embedder=_SlowEmbedder()
    )
    try:
        started = time.monotonic()
        status = instance.ensure()
        elapsed = time.monotonic() - started
        assert status.state == "ready"
        assert status.files_indexed == 2
        # 串行基线：枚举开销 + 本地处理 + 嵌入串行（2s）。两路重叠后嵌入
        # 并行（~1s），总耗时应显著低于串行叠加的 3s+。
        assert elapsed < 2.5, f"构建未体现通道重叠：{elapsed:.2f}s"
        hits = instance.search("needle", top_k=10).results
        relpaths = {hit.path for hit in hits}
        assert {"alpha.py", "beta.py"} <= relpaths
    finally:
        instance.close()


def test_vector_failure_file_does_not_block_build(repo: Path) -> None:
    """单文件嵌入失败：构建完成、其余文件向量正常、失败文件进补嵌清单。"""

    class _FailOne:
        model_id = "BAAI/bge-m3"
        dimension = 4

        def embed(self, texts: Sequence[str]) -> list[list[float]]:
            if any("betaneedle" in text for text in texts):
                raise RuntimeError("injected embed failure")
            return [[0.0, 0.0, 0.0, 0.0] for _ in texts]

    instance = IndexManager.open(repo, vector_backend="memory", embedder=_FailOne())
    try:
        status = instance.ensure()
        assert status.state == "ready"
        assert status.files_indexed == 2
        assert status.vector_failed_count == 1
        assert instance._vector_retry_path.exists(), "失败文件应写入 vector-retry.json"
        # 词法检索不受向量失败影响；向量通道跳过失败文件。
        hits = instance.search("alphaneedle", top_k=5, mode="lexical").results
        assert any("alpha.py" in hit.path for hit in hits)
        hits = instance.search("betaneedle", top_k=5, mode="lexical").results
        assert any("beta.py" in hit.path for hit in hits)
    finally:
        instance.close()
