"""IndexService 后台首次建索引：不阻塞、幂等、失败隔离。"""

import asyncio
import logging
import subprocess
import time
from concurrent.futures import Future
from pathlib import Path

import pytest

from openhands.agent_server.index_service import IndexService
from openhands.sdk.retrieval import IndexStatus
from openhands.sdk.retrieval.manager import close_shared_managers


async def _wait_for_state(
    service: IndexService,
    workspace: str,
    registered: list[str],
    expected: set[str],
) -> IndexStatus:
    last: IndexStatus | None = None
    for _ in range(200):
        last = await service.status(workspace, registered=registered)
        if last.state in expected:
            return last
        await asyncio.sleep(0.02)
    raise AssertionError(f"索引未进入 {expected}，最后状态：{last}")


async def test_ensure_background_returns_immediately_and_indexes(
    tmp_path: Path,
) -> None:
    """注册后调用立即返回，后台完成首次建索引。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "alpha.py").write_text("needle = 1\n", encoding="utf-8")
    registered = [str(workspace)]
    service = IndexService(max_workers=1)
    try:
        started = time.perf_counter()
        service.ensure_background(str(workspace), registered=registered)
        assert time.perf_counter() - started < 1.0

        status = await _wait_for_state(
            service, str(workspace), registered, {"ready", "error", "absent"}
        )
        assert status.state == "ready"
        assert status.files_indexed == 1
    finally:
        service.close()
        close_shared_managers()


async def test_second_ensure_background_does_not_rebuild(tmp_path: Path) -> None:
    """manifest 已 ready 时重复触发是快速 no-op，清单时间戳不变。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "alpha.py").write_text("needle = 1\n", encoding="utf-8")
    registered = [str(workspace)]
    service = IndexService(max_workers=1)
    try:
        service.ensure_background(str(workspace), registered=registered)
        first = await _wait_for_state(
            service, str(workspace), registered, {"ready", "error", "absent"}
        )
        assert first.state == "ready"

        service.ensure_background(str(workspace), registered=registered)
        # 给后台任务足够时间；ready 清单下 ensure 不会重写索引。
        await asyncio.sleep(0.5)
        second = await service.status(str(workspace), registered=registered)
        assert second.state == "ready"
        assert second.updated_at == first.updated_at
        assert second.files_indexed == first.files_indexed
    finally:
        service.close()
        close_shared_managers()


async def test_ensure_background_failure_is_logged_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """后台建索引失败只记录日志，不影响登记工作区的调用方。"""
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True)
    service = IndexService(max_workers=1)
    caplog.set_level(logging.WARNING)
    try:
        service.ensure_background(str(bare), registered=[str(bare)])
        messages: list[str] = []
        for _ in range(100):
            messages = [record.getMessage() for record in caplog.records]
            if any("工作区首次索引失败" in message for message in messages):
                break
            await asyncio.sleep(0.05)
        assert any("工作区首次索引失败" in message for message in messages)
    finally:
        service.close()
        close_shared_managers()


async def test_ensure_background_skips_missing_directory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """目录不存在时不提交后台任务，只记录跳过。"""
    missing = tmp_path / "missing"
    service = IndexService(max_workers=1)
    caplog.set_level(logging.WARNING)
    try:
        service.ensure_background(str(missing), registered=[str(tmp_path)])
        messages = [record.getMessage() for record in caplog.records]
        assert any("跳过首次索引" in message for message in messages)
    finally:
        service.close()
        close_shared_managers()


async def test_services_share_one_manager_per_project_root(tmp_path: Path) -> None:
    """不同的 IndexService 对同一项目根复用同一个 IndexManager 实例。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "alpha.py").write_text("needle = 1\n", encoding="utf-8")
    registered = [str(workspace)]
    first = IndexService(max_workers=1)
    second = IndexService(max_workers=1)
    try:
        root, manager = first._manager_for(str(workspace), registered)
        shared_root, shared_manager = second._manager_for(str(workspace), registered)
        assert root == shared_root
        assert manager is shared_manager
    finally:
        first.close()
        second.close()
        close_shared_managers()


async def test_close_does_not_close_shared_manager(tmp_path: Path) -> None:
    """IndexService.close 只释放自己的引用，共享实例仍可被其他持有者使用。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "alpha.py").write_text("needle = 1\n", encoding="utf-8")
    registered = [str(workspace)]
    service = IndexService(max_workers=1)
    try:
        _, manager = service._manager_for(str(workspace), registered)
        assert manager.ensure().state == "ready"

        service.close()
        assert manager.status().state == "ready"
    finally:
        close_shared_managers()


async def test_ensure_background_skips_while_rebuild_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一项目根正在重建时，后台 ensure 不再执行构建。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "alpha.py").write_text("needle = 1\n", encoding="utf-8")
    registered = [str(workspace)]
    service = IndexService(max_workers=1)
    ensure_calls: list[str] = []

    class FakeManager:
        def ensure(self) -> IndexStatus:
            ensure_calls.append("ensure")
            raise AssertionError("重建进行中不应再执行 ensure")

    try:
        service._rebuild_jobs["root-key"] = Future()
        monkeypatch.setattr(
            service,
            "_manager_for",
            lambda _workspace, _registered: ("root-key", FakeManager()),
        )

        service.ensure_background(str(workspace), registered=registered)
        await asyncio.sleep(0.2)

        assert ensure_calls == []
    finally:
        service.close()
        close_shared_managers()
