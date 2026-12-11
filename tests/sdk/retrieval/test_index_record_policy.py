from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openhands.sdk.retrieval.manager import (
    IndexManager,
    UpdateResult,
    _has_index_content_changes,
    _should_record_index_maintenance,
)
from openhands.sdk.retrieval.manifest import RebuildAction


def _result(
    *,
    added: int = 0,
    modified: int = 0,
    deleted: int = 0,
    touched: int = 0,
    skipped: int = 0,
) -> UpdateResult:
    return UpdateResult(
        added=added,
        modified=modified,
        deleted=deleted,
        touched=touched,
        skipped=skipped,
        took_ms=1,
        affected=[],
    )


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (_result(added=1), True),
        (_result(modified=1), True),
        (_result(deleted=1), True),
        (_result(added=1, touched=2), True),
        (_result(touched=1), False),
        (_result(skipped=1), False),
        (None, False),
    ],
)
def test_has_index_content_changes(result: UpdateResult | None, expected: bool) -> None:
    assert _has_index_content_changes(result) is expected


@pytest.mark.parametrize(
    ("error", "rebuilt", "result", "expected"),
    [
        ("boom", False, None, True),
        (None, True, None, True),
        (None, True, _result(touched=1), True),
        (None, False, _result(added=1), True),
        (None, False, _result(touched=1), False),
        (None, False, _result(skipped=1), False),
        (None, False, None, False),
    ],
)
def test_should_record_index_maintenance(
    error: str | None,
    rebuilt: bool,
    result: UpdateResult | None,
    expected: bool,
) -> None:
    assert (
        _should_record_index_maintenance(error=error, rebuilt=rebuilt, result=result)
        is expected
    )


def _manager_stub(monkeypatch: pytest.MonkeyPatch) -> IndexManager:
    manager = IndexManager.__new__(IndexManager)
    monkeypatch.setattr(manager, "_bundle", object(), raising=False)
    monkeypatch.setattr(manager, "_active_dir", None, raising=False)
    monkeypatch.setattr(
        manager,
        "_paths",
        SimpleNamespace(build_progress=Path("build-progress.json")),
        raising=False,
    )
    monkeypatch.setattr(
        manager,
        "_project_root",
        SimpleNamespace(root=Path("repo"), git_head=None),
        raising=False,
    )
    monkeypatch.setattr(manager, "_embedding_model_name", lambda: "m", raising=False)
    monkeypatch.setattr(manager, "_embedding_dim_name", lambda: 1024, raising=False)
    monkeypatch.setattr(manager, "_load_build_checkpoint", lambda: None, raising=False)
    monkeypatch.setattr(manager, "_clear_build_checkpoint", lambda: None, raising=False)
    monkeypatch.setattr(
        manager, "_new_build_checkpoint", lambda: object(), raising=False
    )
    monkeypatch.setattr(
        manager, "_save_build_checkpoint", lambda checkpoint: None, raising=False
    )
    return manager


def test_ensure_index_no_change_reports_no_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager_stub(monkeypatch)
    monkeypatch.setattr(manager, "_backend_lost_data", lambda manifest: False)
    monkeypatch.setattr(manager, "_probe_changes", lambda: False)

    result, enumeration, rebuilt = manager._ensure_index(None, RebuildAction.NONE)

    assert result is None
    assert enumeration is None
    assert rebuilt is False


def test_ensure_index_probe_change_reports_update_without_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager_stub(monkeypatch)
    expected = _result(modified=1)
    monkeypatch.setattr(manager, "_backend_lost_data", lambda manifest: False)
    monkeypatch.setattr(manager, "_probe_changes", lambda: True)
    monkeypatch.setattr(manager, "_begin_build", lambda **kwargs: None)
    monkeypatch.setattr(manager, "_end_build", lambda: None)
    monkeypatch.setattr(
        manager, "_run_update", lambda *args, **kwargs: (expected, None)
    )

    result, enumeration, rebuilt = manager._ensure_index(None, RebuildAction.NONE)

    assert result is expected
    assert enumeration is None
    assert rebuilt is False


def test_ensure_index_full_rebuild_reports_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager_stub(monkeypatch)
    expected = _result(added=2)
    monkeypatch.setattr(manager, "_begin_build", lambda **kwargs: None)
    monkeypatch.setattr(manager, "_end_build", lambda: None)
    monkeypatch.setattr(manager, "_reset_indexes", lambda: None)
    monkeypatch.setattr(
        manager, "_run_update", lambda *args, **kwargs: (expected, None)
    )

    result, enumeration, rebuilt = manager._ensure_index(None, RebuildAction.FULL)

    assert result is expected
    assert enumeration is None
    assert rebuilt is True
