"""T09 触发矩阵：SessionStart 快扫、定向更新、terminal 去抖与异常隔离。"""

import threading
import time
from collections.abc import Callable
from typing import cast

from openhands.sdk.retrieval.manager import IndexManager, RetrievalTriggerController


class _FakeManager:
    """记录 ensure/update 调用；可选阻塞 ensure 或让 update 失败。"""

    def __init__(self) -> None:
        self.ensure_calls = 0
        self.update_calls: list[list[str]] = []
        self.update_attempts = 0
        self.ensure_gate: threading.Event | None = None
        self.fail_update = False

    def ensure(self) -> None:
        self.ensure_calls += 1
        if self.ensure_gate is not None:
            self.ensure_gate.wait(timeout=5)

    def update(self, changed_paths: list[str] | None = None) -> None:
        self.update_attempts += 1
        if self.fail_update:
            raise RuntimeError("index update boom")
        self.update_calls.append(list(changed_paths or []))


def _wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _controller(
    tmp_path, manager: _FakeManager, **kwargs
) -> RetrievalTriggerController:
    return RetrievalTriggerController(
        tmp_path, manager_factory=lambda: cast(IndexManager, manager), **kwargs
    )


def test_session_start_runs_ensure_before_returning(tmp_path) -> None:
    manager = _FakeManager()
    controller = _controller(tmp_path, manager)
    try:
        controller.start()
        assert manager.ensure_calls == 1
    finally:
        controller.close()


def test_session_start_does_not_block_past_timeout(tmp_path) -> None:
    manager = _FakeManager()
    manager.ensure_gate = threading.Event()
    controller = _controller(tmp_path, manager, ensure_timeout=0.05)
    started = time.perf_counter()
    try:
        controller.start()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.5, f"SessionStart 被索引快扫阻塞 {elapsed:.2f}s"
        assert _wait_until(lambda: manager.ensure_calls == 1)
    finally:
        manager.ensure_gate.set()
        controller.close()


def test_file_write_triggers_directed_update(tmp_path) -> None:
    manager = _FakeManager()
    controller = _controller(tmp_path, manager)
    try:
        controller.on_file_write("src/app.py")
        assert _wait_until(lambda: manager.update_calls == [["src/app.py"]])
    finally:
        controller.close()


def test_terminal_debounce_coalesces_bursts(tmp_path) -> None:
    manager = _FakeManager()
    controller = _controller(tmp_path, manager, terminal_debounce=0.1)
    try:
        for _ in range(5):
            controller.on_terminal()
        assert _wait_until(lambda: manager.ensure_calls == 1)
        time.sleep(0.2)
        assert manager.ensure_calls == 1, "连续终端事件应只触发一次快扫"
    finally:
        controller.close()


def test_update_failure_is_swallowed(tmp_path) -> None:
    manager = _FakeManager()
    manager.fail_update = True
    controller = _controller(tmp_path, manager)
    try:
        # 不应抛出：触发失败不得影响会话/工具主流程。
        controller.on_file_write("src/app.py")
        assert _wait_until(lambda: manager.update_attempts == 1)
    finally:
        controller.close()


def test_close_cancels_pending_terminal_debounce(tmp_path) -> None:
    manager = _FakeManager()
    controller = _controller(tmp_path, manager, terminal_debounce=0.1)
    controller.on_terminal()
    controller.close()
    time.sleep(0.2)
    assert manager.ensure_calls == 0


def test_close_is_idempotent(tmp_path) -> None:
    manager = _FakeManager()
    controller = _controller(tmp_path, manager)
    controller.close()
    controller.close()


def test_disabled_by_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PULSECODE_RETRIEVAL_TRIGGERS", "0")
    manager = _FakeManager()
    controller = RetrievalTriggerController(
        tmp_path,
        manager_factory=lambda: cast(IndexManager, manager),
        terminal_debounce=0.05,
    )
    try:
        controller.start()
        controller.on_file_write("src/app.py")
        controller.on_terminal()
        time.sleep(0.2)
        assert manager.ensure_calls == 0
        assert manager.update_calls == []
    finally:
        controller.close()


def test_explicit_enabled_false_skips_all_triggers(tmp_path) -> None:
    """会话级开关关闭时，SessionStart / on_file_write / on_terminal 都不触发。"""
    manager = _FakeManager()
    controller = _controller(tmp_path, manager, enabled=False, terminal_debounce=0.05)
    try:
        controller.start()
        controller.on_file_write("src/app.py")
        controller.on_terminal()
        time.sleep(0.2)
        assert manager.ensure_calls == 0
        assert manager.update_calls == []
    finally:
        controller.close()
