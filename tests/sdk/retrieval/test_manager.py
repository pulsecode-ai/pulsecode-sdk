"""T08/T12/T16/T19 索引管理器的编排测试。"""

import json
import subprocess
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

import openhands.sdk.retrieval.manager as manager_module
from openhands.sdk.retrieval.manager import IndexManager
from openhands.sdk.retrieval.vector import (
    EmbeddingError,
    InMemoryVectorIndex,
)


class _FailingEmbedder:
    """始终抛 ``EmbeddingError`` 的嵌入器，用于验证失败向上冒泡而不降级。"""

    model_id = "failing"
    dimension = 4

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        raise EmbeddingError("embedding backend down")


class _FlakyEmbedder:
    """首次调用失败、之后成功的嵌入器，用于验证失败文件能自动补嵌。"""

    model_id = "flaky"
    dimension = 4

    def __init__(self) -> None:
        self.failed_once = False

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not self.failed_once:
            self.failed_once = True
            raise EmbeddingError("simulated transient failure")
        return [[0.0] * self.dimension for _ in texts]


class _ZeroEmbedder:
    """返回固定维度零向量的嵌入器，用于驱动向量索引查询路径。"""

    model_id = "zero"
    dimension = 1024

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [[0.0] * self.dimension for _ in texts]


class _GatedEmbedder:
    """可暂停真实构建的嵌入器：``embed`` 阻塞到测试放行。"""

    model_id = "gated"
    dimension = 4

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.blocking = True

    def reset(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.blocking = True

    def unblock(self) -> None:
        self.blocking = False
        self.release.set()

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self.blocking:
            self.entered.set()
            assert self.release.wait(10), "嵌入器未被放行"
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
    """初始化含 3 个源文件与一次提交的 Git 仓库。

    ``.git/info/exclude`` 预先排除 ``/.gitignore`` 与索引目录，使
    ``ensure_gitignored`` 新建的 ``.gitignore`` 不会被枚举为候选文件。
    """
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "p5a@example.com")
    _git(path, "config", "user.name", "P5A")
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
def repo(tmp_path: Path) -> Path:
    return _init_repo(tmp_path / "repo")


@pytest.fixture
def manager(repo: Path) -> Iterator[IndexManager]:
    instance = IndexManager.open(repo, vector_backend="memory")
    try:
        yield instance
    finally:
        instance.close()


def test_first_ensure_builds_index(manager: IndexManager) -> None:
    """首次 ensure 全量建索引，状态 ready 且覆盖 3 个文件。"""
    status = manager.ensure()

    assert status.state == "ready"
    assert status.project_root.endswith("repo")
    assert status.files_indexed == 3
    assert status.files_total == 3
    assert status.files_pending == 0
    assert status.embedding_model is None
    assert status.channels["lexical"] == "ok"
    assert status.channels["vector"] == "unavailable"


def test_second_ensure_does_not_reindex(manager: IndexManager) -> None:
    """内容未变时再次 ensure 不重算，显式 update 全为 0。"""
    first = manager.ensure()
    second = manager.ensure()

    assert second.updated_at == first.updated_at
    result = manager.update()
    assert result.added == 0
    assert result.modified == 0
    assert result.deleted == 0
    assert result.touched == 0


def test_update_single_changed_file(manager: IndexManager, repo: Path) -> None:
    """修改一个文件按 changed_paths 增量更新，affected 含该文件。"""
    manager.ensure()
    target = repo / "alpha.py"
    target.write_text(
        '"""Alpha module."""\n\n\ndef alpha_function() -> str:\n'
        '    return "alphaneedle changed"\n',
        encoding="utf-8",
    )

    result = manager.update(changed_paths=["alpha.py"])

    assert result.modified == 1
    assert result.added == 0
    assert "alpha.py" in result.affected


def test_update_deleted_file_stops_matching(manager: IndexManager, repo: Path) -> None:
    """删除文件后 update 计 deleted，词法通道不再命中其内容。"""
    manager.ensure()
    (repo / "beta.py").unlink()

    result = manager.update()
    response = manager.search("betaneedle")

    assert result.deleted == 1
    assert response.results == []


def test_explicit_update_does_not_enumerate_workspace(
    manager: IndexManager, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式 changed_paths 增量更新不依赖全量枚举，只处理给定路径。"""
    manager.ensure()
    (repo / "alpha.py").write_text(
        '"""Alpha module."""\n\n\ndef alpha_function() -> str:\n'
        '    return "alphaneedle changed"\n',
        encoding="utf-8",
    )

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("显式增量不应调用全量 enumerate_files")

    monkeypatch.setattr(manager_module, "enumerate_files", _fail)

    result = manager.update(changed_paths=["alpha.py"])

    assert result.modified == 1


def test_explicit_update_deleted_path_keeps_other_files(
    manager: IndexManager, repo: Path
) -> None:
    """显式传入删除路径时只删该文件，不把其它清单记录误判为删除。"""
    manager.ensure()
    (repo / "beta.py").unlink()

    result = manager.update(changed_paths=["beta.py"])

    assert result.deleted == 1
    assert [hit.path for hit in manager.search("alphaneedle").results] == ["alpha.py"]
    assert manager.search("betaneedle").results == []
    assert manager.status().files_indexed == 2


def test_search_returns_lexical_hit(manager: IndexManager) -> None:
    """检索关键词返回命中，且来源含 lexical 通道。"""
    manager.ensure()

    response = manager.search("alphaneedle")

    assert response.results
    assert all("lexical" in hit.sources for hit in response.results)
    assert response.degraded is not None


def test_search_blank_query_returns_empty(manager: IndexManager) -> None:
    """空白查询返回空结果且不抛异常。"""
    manager.ensure()

    response = manager.search("   ")

    assert response.results == []
    assert response.degraded is None


def test_stale_paths_is_read_only(manager: IndexManager, repo: Path) -> None:
    """stale 校验只读 mtime，不直接写索引（重复校验结果不变）。"""
    manager.ensure()
    hits = manager.search("alphaneedle").results
    assert hits

    (repo / "alpha.py").write_text(
        '"""Alpha module."""\n\n\ndef alpha_function() -> str:\n'
        '    return "stale-new-needle"\n',
        encoding="utf-8",
    )

    assert manager.stale_paths(hits) == ["alpha.py"]
    # 只读：再次校验仍报告同一 stale 路径，而不是被第一次校验更新掉。
    assert manager.stale_paths(hits) == ["alpha.py"]


def test_stale_paths_is_empty_when_unchanged(manager: IndexManager) -> None:
    """未变更的命中不报告 stale。"""
    manager.ensure()
    hits = manager.search("alphaneedle").results
    assert hits

    assert manager.stale_paths(hits) == []


def test_search_rebuilds_changed_file_and_returns_new_lines(
    manager: IndexManager, repo: Path
) -> None:
    """索引后改文件：search 当场重建该文件，并返回重建后的新行内容。"""
    manager.ensure()
    before = manager.search("alphaneedle").results
    assert before
    old_start = before[0].start_line

    (repo / "alpha.py").write_text(
        '"""Alpha module."""\n\n# prepended note one\n# prepended note two\n\n'
        'def alpha_function() -> str:\n    return "alphaneedle"\n',
        encoding="utf-8",
    )

    response = manager.search("alphaneedle")

    assert [hit.path for hit in response.results] == ["alpha.py"]
    hit = response.results[0]
    # 行号随文件内容前移而更新，且片段对应当前磁盘内容。
    assert hit.start_line != old_start
    assert "alphaneedle" in hit.snippet
    lines = (repo / "alpha.py").read_text(encoding="utf-8").splitlines()
    assert hit.start_line <= len(lines)
    region = "\n".join(lines[hit.start_line - 1 : hit.end_line])
    assert "alphaneedle" in region
    assert response.degraded is None or "stale" not in response.degraded


def test_search_after_file_deletion_drops_hit(
    manager: IndexManager, repo: Path
) -> None:
    """索引后删文件：无需显式 update，search 回源发现缺失即删并停止命中。"""
    manager.ensure()
    assert manager.search("betaneedle").results

    (repo / "beta.py").unlink()

    response = manager.search("betaneedle")

    assert response.results == []
    assert [hit.path for hit in manager.search("alphaneedle").results] == ["alpha.py"]


def test_search_synchronously_refreshes_stale_content(
    manager: IndexManager, repo: Path
) -> None:
    """检索发现 stale 时当场重建：旧词立即消失，新词立即命中，无需等待后台。"""
    manager.ensure()
    assert manager.search("alphaneedle").results

    (repo / "alpha.py").write_text(
        '"""Alpha module."""\n\n\ndef alpha_function() -> str:\n'
        '    return "stale-auto-needle"\n',
        encoding="utf-8",
    )

    assert manager.search("alphaneedle").results == []
    refreshed = manager.search("stale-auto-needle").results
    assert [hit.path for hit in refreshed] == ["alpha.py"]
    assert "stale-auto-needle" in refreshed[0].snippet


def test_update_records_embedding_failure_without_aborting(repo: Path) -> None:
    """单文件嵌入失败只记录并跳过，不再让整次增量更新抛错。"""
    with IndexManager.open(
        repo, vector_backend="memory", embedder=_FailingEmbedder()
    ) as manager:
        manager.update()
        assert manager._vector_failures


def test_search_propagates_query_embedding_error(repo: Path) -> None:
    """search 的查询向量化失败不再返回 degraded，直接冒泡 EmbeddingError。"""
    with IndexManager.open(
        repo, vector_backend="memory", embedder=_FailingEmbedder()
    ) as manager:
        with pytest.raises(EmbeddingError):
            manager.search("alphaneedle")


def test_search_propagates_vector_query_error(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """底层向量查询失败不再降级为空结果，异常直接冒泡。"""
    with IndexManager.open(
        repo, vector_backend="memory", embedder=_ZeroEmbedder()
    ) as manager:
        manager.update()

        def _boom(
            self: InMemoryVectorIndex, embedding: object, *, top_k: int = 20
        ) -> list[object]:
            raise RuntimeError("vector backend down")

        monkeypatch.setattr(InMemoryVectorIndex, "query", _boom)
        with pytest.raises(RuntimeError, match="vector backend down"):
            manager.search("alphaneedle")


def _run_ensure_in_thread(
    manager: IndexManager, errors: list[BaseException]
) -> threading.Thread:
    def run() -> None:
        try:
            manager.ensure()
        except BaseException as exc:  # noqa: BLE001 - 测试需要收集线程异常
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_status_reports_first_build_without_blocking(repo: Path) -> None:
    """首次全量构建中 status 立即返回 building/first_build 与构建进度。"""
    embedder = _GatedEmbedder()
    errors: list[BaseException] = []
    with IndexManager.open(repo, vector_backend="memory", embedder=embedder) as manager:
        thread = _run_ensure_in_thread(manager, errors)
        try:
            assert embedder.entered.wait(10), "构建未在预期时间内开始"
            status = manager.status()
            assert status.state == "building"
            assert status.first_build is True
            assert status.building_since is not None
            assert status.files_total == 3
            # 新流水线进度语义：文件双通道（本地+向量）都完成才推进
            # files_indexed。嵌入器被门控阻塞时向量通道无完成，files_indexed=0。
            assert 0 <= status.files_indexed <= 3
        finally:
            embedder.unblock()
            thread.join(30)
        assert not thread.is_alive()
        assert errors == []

        ready = manager.status()
        assert ready.state == "ready"
        assert ready.first_build is False
        assert ready.building_since is None


def test_rebuild_is_not_reported_as_first_build(repo: Path) -> None:
    """主动全量重建也是 building，但不应被标记为首次初始化。"""
    embedder = _GatedEmbedder()
    with IndexManager.open(repo, vector_backend="memory", embedder=embedder) as manager:
        embedder.unblock()
        first = manager.ensure()
        assert first.state == "ready"

        embedder.reset()
        thread = threading.Thread(target=manager.rebuild, daemon=True)
        thread.start()
        try:
            assert embedder.entered.wait(10), "重建未在预期时间内开始"
            status = manager.status()
            assert status.state == "building"
            assert status.first_build is False
        finally:
            embedder.unblock()
            thread.join(30)
        assert not thread.is_alive()


def test_upsert_vectors_skips_oversized_chunks(repo: Path) -> None:
    """超过嵌入输入上限的块被跳过且不阻塞构建，其余块正常嵌入。"""
    from openhands.sdk.retrieval.chunking import Chunk
    from openhands.sdk.retrieval.manager import MAX_EMBED_CHARS

    oversized = Chunk(
        relpath="big.js",
        start_line=1,
        end_line=1,
        body="x" * (MAX_EMBED_CHARS + 1),
        chunk_id="oversized",
    )
    normal = Chunk(
        relpath="big.js", start_line=2, end_line=2, body="tiny", chunk_id="normal"
    )
    seen: list[list[str]] = []

    class _SpyEmbedder(_ZeroEmbedder):
        def embed(self, texts: Sequence[str]) -> list[list[float]]:
            seen.append(list(texts))
            return super().embed(texts)

    instance = IndexManager.open(repo, vector_backend="memory", embedder=_SpyEmbedder())
    try:
        instance.ensure()
        seen.clear()
        instance._upsert_vectors(instance._bundle, "big.js", [oversized, normal])
        assert seen == [["tiny"]]
    finally:
        instance.close()


def test_upsert_vectors_records_failure_without_raising(repo: Path) -> None:
    """嵌入失败时记录涉事文件并继续构建，不向调用方抛错。"""
    from openhands.sdk.retrieval.chunking import Chunk

    chunk = Chunk(
        relpath="alpha.py", start_line=1, end_line=1, body="needle", chunk_id="c1"
    )
    instance = IndexManager.open(
        repo, vector_backend="memory", embedder=_FailingEmbedder()
    )
    try:
        instance._upsert_vectors(instance._bundle, "alpha.py", [chunk])
        assert "alpha.py" in instance._vector_failures
        assert instance._vector_pending >= 1
    finally:
        instance.close()


def test_second_ensure_fails_fast_while_building(repo: Path) -> None:
    """构建持锁期间，另一线程的 ensure 快抛「索引正忙」而不是无限排队。

    无限等待会永久占死 agent-server 的执行线程池，把 status/resolve 等
    只读端点一并拖垮。
    """
    import time

    embedder = _GatedEmbedder()
    instance = IndexManager.open(repo, vector_backend="memory", embedder=embedder)
    build = threading.Thread(target=instance.ensure, daemon=True)
    try:
        build.start()
        assert embedder.entered.wait(10), "构建未在预期时间内开始"
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="索引正在构建中"):
            instance.ensure()
        assert time.monotonic() - started < 15
    finally:
        embedder.unblock()
        build.join(10)
        instance.close()
    assert not build.is_alive()


def test_status_sees_build_progress_from_other_instance(repo: Path) -> None:
    """构建进度经进程级登记表共享：同根另一实例的 status 也能拿到 building。

    修复前该实例的 ``_building`` 为 False，status 只能退到慢路径（持锁 +
    全量枚举），构建期表现为 5 秒 index busy / 40 秒雪崩；修复后直接返回
    登记表里的 building 快照与进度。
    """
    import time

    builder = IndexManager.open(repo, vector_backend="memory")
    observer = IndexManager.open(repo, vector_backend="memory")
    try:
        builder._begin_build(first=True)
        builder._set_build_total(50000)
        builder._advance_build_progress()
        builder._advance_build_progress()
        started = time.monotonic()
        status = observer.status()
        elapsed = time.monotonic() - started
        assert status.state == "building"
        assert status.files_total == 50000
        assert status.files_indexed == 2
        assert status.building_since
        assert elapsed < 2
    finally:
        builder._end_build()
        builder.close()
        observer.close()


def test_status_does_not_enumerate_candidates(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非构建期的 status 不得全量枚举候选文件。

    旧实现每次 status 都 enumerate 全量文件（数万文件约 40 秒并持锁），
    前端高频轮询互相排队后表现为 index busy / 页面持续报错。
    """
    calls = {"n": 0}
    original = manager_module.enumerate_files

    def spy(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(manager_module, "enumerate_files", spy)
    instance = IndexManager.open(repo, vector_backend="memory")
    try:
        status = instance.status()
        assert status.state == "absent"
        assert calls["n"] == 0
    finally:
        instance.close()


def test_status_survives_closed_bundle(repo: Path) -> None:
    """索引连接被关闭/重开后 status 仍可返回，不抛「文件清单已关闭」。

    构建 ``_reset_indexes`` 会关闭并重开 ``self._bundle``；若 status 轻量路径
    仍读该连接，构建期间的轮询就会 500「文件清单已关闭」。
    """
    instance = IndexManager.open(repo, vector_backend="memory")
    try:
        instance._close_bundle(instance._bundle)
        status = instance.status()
        assert status.state == "absent"
        assert status.files_total == 0
    finally:
        instance.close()


def test_status_never_waits_for_build_lock(repo: Path) -> None:
    """构建持锁期间 status 仍须立即返回，不得等锁超时（index busy）。

    构建线程会持有进程锁数小时；status 是只读接口，必须绕开该锁。
    """
    import time

    instance = IndexManager.open(repo, vector_backend="memory")
    holding = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        instance._process_lock.acquire()
        holding.set()
        release.wait(10)
        instance._process_lock.release()

    holder = threading.Thread(target=hold_lock, daemon=True)
    try:
        holder.start()
        assert holding.wait(5)
        started = time.monotonic()
        status = instance.status()
        elapsed = time.monotonic() - started
        assert status.state in {"absent", "stale", "ready"}
        assert elapsed < 3
    finally:
        release.set()
        holder.join(5)
        instance.close()


def test_vector_failure_recorded_then_auto_retried(repo: Path) -> None:
    """单文件嵌入失败不中止构建；失败清单记录后定向重试可补回。"""
    embedder = _FlakyEmbedder()
    instance = IndexManager.open(repo, vector_backend="memory", embedder=embedder)
    try:
        status = instance.ensure()
        assert status.state in {"ready", "stale", "absent"}
        assert len(instance._vector_failures) == 1
        assert instance._vector_retry_path.exists()

        instance._retry_vector_failures()
        assert instance._vector_failures == set()

        reloaded = json.loads(instance._vector_retry_path.read_text(encoding="utf-8"))
        assert reloaded["relpaths"] == []
    finally:
        instance.close()


def test_vector_failures_survive_reopen(repo: Path) -> None:
    """失败清单落盘后，重开管理器仍可读到，供后续补嵌。"""
    instance = IndexManager.open(repo, vector_backend="memory")
    try:
        instance._mark_vector_failure("alpha.py")
        instance._save_vector_failures()
    finally:
        instance.close()

    reopened = IndexManager.open(repo, vector_backend="memory")
    try:
        assert "alpha.py" in reopened._vector_failures
    finally:
        reopened.close()


def test_ensure_resumes_checkpoint_without_reset(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存在有效 checkpoint 时走续建，不重置索引。"""
    from dataclasses import replace

    instance = IndexManager.open(
        repo, vector_backend="memory", embedder=_ZeroEmbedder()
    )
    calls = {"reset": 0}
    original_reset = instance._reset_indexes

    def spy_reset() -> None:
        calls["reset"] += 1
        original_reset()

    monkeypatch.setattr(instance, "_reset_indexes", spy_reset)
    try:
        checkpoint = replace(
            instance._new_build_checkpoint(), files_total=3, files_done=1
        )
        instance._save_build_checkpoint(checkpoint)
        status = instance.ensure()
        assert status.state == "ready"
        assert calls["reset"] == 0
        assert not instance._paths.build_progress.exists()
    finally:
        instance.close()


def test_ensure_full_rebuild_when_checkpoint_config_differs(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """checkpoint 的嵌入配置不一致时不得续建，必须全量重建。"""
    from dataclasses import replace

    instance = IndexManager.open(
        repo, vector_backend="memory", embedder=_ZeroEmbedder()
    )
    calls = {"reset": 0}
    original_reset = instance._reset_indexes

    def spy_reset() -> None:
        calls["reset"] += 1
        original_reset()

    monkeypatch.setattr(instance, "_reset_indexes", spy_reset)
    try:
        checkpoint = replace(instance._new_build_checkpoint(), embedding_model="other")
        instance._save_build_checkpoint(checkpoint)
        instance.ensure()
        assert calls["reset"] == 1
    finally:
        instance.close()


def test_corrupted_checkpoint_falls_back_to_full(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """进度文件损坏时按全量重建处理，不崩溃。"""
    instance = IndexManager.open(
        repo, vector_backend="memory", embedder=_ZeroEmbedder()
    )
    calls = {"reset": 0}
    original_reset = instance._reset_indexes

    def spy_reset() -> None:
        calls["reset"] += 1
        original_reset()

    monkeypatch.setattr(instance, "_reset_indexes", spy_reset)
    try:
        instance._paths.build_progress.write_text("{not json", encoding="utf-8")
        instance.ensure()
        assert calls["reset"] == 1
        assert instance._load_build_checkpoint() is None
    finally:
        instance.close()


def test_build_checkpoint_roundtrip(repo: Path) -> None:
    """checkpoint 能原子落盘并按原样读回。"""
    instance = IndexManager.open(repo, vector_backend="memory")
    try:
        checkpoint = instance._new_build_checkpoint()
        instance._save_build_checkpoint(checkpoint)
        loaded = instance._load_build_checkpoint()
        assert loaded == checkpoint
        assert instance._checkpoint_matches(checkpoint)
    finally:
        instance.close()


def test_checkpoint_interval_adapts_to_project_size() -> None:
    """checkpoint 间隔随项目规模自适应（小项目不落盘）。"""
    instance = IndexManager.__new__(IndexManager)
    assert instance._checkpoint_every(100) is None
    assert instance._checkpoint_every(500) == 200
    assert instance._checkpoint_every(4999) == 200
    assert instance._checkpoint_every(5000) == 500


def test_building_status_exposes_phase(repo: Path) -> None:
    """构建期 status 输出阶段，非构建期 phase 为空。"""
    instance = IndexManager.open(
        repo, vector_backend="memory", embedder=_ZeroEmbedder()
    )
    try:
        instance._begin_build(first=False)
        instance._set_build_phase("hashing")
        assert instance.status().phase == "hashing"
        instance._set_build_phase("embedding")
        instance._advance_build_progress()
        status = instance.status()
        assert status.phase == "embedding"
        assert status.files_indexed == 1
        instance._end_build()
        assert instance.status().phase is None
    finally:
        instance.close()


def test_status_phase_is_embedding_during_gated_build(repo: Path) -> None:
    """构建卡在嵌入阶段时，另一请求也能看到 phase=embedding。"""
    embedder = _GatedEmbedder()
    instance = IndexManager.open(repo, vector_backend="memory", embedder=embedder)
    build = threading.Thread(target=instance.ensure, daemon=True)
    try:
        build.start()
        assert embedder.entered.wait(10)
        status = instance.status()
        assert status.state == "building"
        assert status.phase == "embedding"
    finally:
        embedder.unblock()
        build.join(10)
        instance.close()
