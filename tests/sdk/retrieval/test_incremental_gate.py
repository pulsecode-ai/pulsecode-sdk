"""T12 增量更新门禁：工具调用按 `_BUILD_REGISTRY` 全局状态等待。"""

import os
import threading
import time

import pytest

from openhands.sdk.retrieval.manager import (
    _BUILD_REGISTRY,
    _BUILD_REGISTRY_LOCK,
    _BuildProgress,
    incremental_build_in_flight,
    wait_for_incremental_build,
)


@pytest.fixture
def registered_root(tmp_path):
    """登记一个虚拟项目根的构建项，返回其登记键。"""
    key = os.path.normcase(str(tmp_path))
    with _BUILD_REGISTRY_LOCK:
        _BUILD_REGISTRY[key] = _BuildProgress(
            owner=threading.get_ident(),
            first_build=False,
            building_since="2026-12-13T00:00:00+00:00",
        )
    yield key
    with _BUILD_REGISTRY_LOCK:
        _BUILD_REGISTRY.pop(key, None)


def _pop(key: str) -> None:
    with _BUILD_REGISTRY_LOCK:
        _BUILD_REGISTRY.pop(key, None)


def test_incremental_build_in_flight_detects_registry_entry():
    key = os.path.normcase("/some/project")
    with _BUILD_REGISTRY_LOCK:
        _BUILD_REGISTRY[key] = _BuildProgress(
            owner=1, first_build=False, building_since=""
        )
    try:
        assert incremental_build_in_flight(key) is True
    finally:
        _pop(key)


def test_first_build_never_gates():
    key = os.path.normcase("/some/project")
    with _BUILD_REGISTRY_LOCK:
        _BUILD_REGISTRY[key] = _BuildProgress(
            owner=1, first_build=True, building_since=""
        )
    try:
        assert incremental_build_in_flight(key) is False
        finished = threading.Event()

        def wait():
            wait_for_incremental_build(key, poll_interval=0.01)
            finished.set()

        thread = threading.Thread(target=wait)
        thread.start()
        assert finished.wait(timeout=1.0), "首建构建不应阻塞工具调用"
        thread.join(timeout=1.0)
        assert not thread.is_alive()
    finally:
        _pop(key)


def test_incremental_build_blocks_until_registry_entry_disappears(
    registered_root,
):
    finished = threading.Event()

    def wait():
        wait_for_incremental_build(registered_root, poll_interval=0.01)
        finished.set()

    thread = threading.Thread(target=wait)
    thread.start()
    time.sleep(0.15)
    assert not finished.is_set(), "增量构建期间工具调用应被阻塞"
    _pop(registered_root)
    assert finished.wait(timeout=2.0), "构建结束后门控应自动解除"
    thread.join(timeout=1.0)
    assert not thread.is_alive()


def test_build_failure_releases_gate(registered_root):
    """增量任务失败（登记项被移除）后 Agent 自动恢复，无超时放行。"""
    finished = threading.Event()

    def wait():
        wait_for_incremental_build(registered_root, poll_interval=0.01)
        finished.set()

    thread = threading.Thread(target=wait)
    thread.start()
    time.sleep(0.15)
    assert not finished.is_set()
    _pop(registered_root)  # 模拟失败/取消后 _end_build 移除登记项
    assert finished.wait(timeout=2.0)
    thread.join(timeout=1.0)
    assert not thread.is_alive()


def test_multiple_sessions_wait_on_the_same_incremental_build(registered_root):
    """多会话按项目根一起等待：任一会话的门控与全局状态一致。"""
    blockers = []

    def wait():
        wait_for_incremental_build(registered_root, poll_interval=0.01)
        blockers.append(threading.get_ident())

    threads = [threading.Thread(target=wait) for _ in range(3)]
    for thread in threads:
        thread.start()
    time.sleep(0.15)
    assert all(thread.is_alive() for thread in threads), "A 不应等 B 先跑"
    _pop(registered_root)
    for thread in threads:
        thread.join(timeout=2.0)
        assert not thread.is_alive()
    assert len(blockers) == 3


def test_user_cancellation_releases_gate_immediately(registered_root):
    finished = threading.Event()

    def wait():
        wait_for_incremental_build(
            registered_root, poll_interval=0.05, is_cancelled=lambda: True
        )
        finished.set()

    thread = threading.Thread(target=wait)
    thread.start()
    assert finished.wait(timeout=1.0), "用户取消应立即解除门控"
    thread.join(timeout=1.0)
    assert not thread.is_alive()


def test_no_deadlock_lock_not_held_while_waiting(registered_root):
    """等待期间不持有登记锁：并发 status 查询仍可完成。"""
    status_done = threading.Event()
    gate_entered = threading.Event()

    def wait():
        gate_entered.set()
        wait_for_incremental_build(registered_root, poll_interval=0.01)

    def status_probe():
        """轮询读登记状态：能取到锁即证明等待线程没持锁。"""
        while not status_done.is_set():
            with _BUILD_REGISTRY_LOCK:
                _BUILD_REGISTRY.get(registered_root)

    waiter = threading.Thread(target=wait)
    prober = threading.Thread(target=status_probe)
    waiter.start()
    gate_entered.wait(timeout=1.0)
    prober.start()
    time.sleep(0.1)
    _pop(registered_root)
    waiter.join(timeout=2.0)
    assert not waiter.is_alive()
    status_done.set()
    prober.join(timeout=1.0)
    assert not prober.is_alive()
