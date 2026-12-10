"""Tests for workspaces_router endpoints.

Workspaces persisted on the agent-server (workspace/.openhands/workspaces.json)
replace the previous browser-local Zustand store, so every client connected to
the same server sees the same list. These tests cover the HTTP surface the
GUI consumes plus the file-locked persistence underneath it.
"""

import json
import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.index_service import get_index_service


class _RecordingIndexService:
    """记录后台建索引触发，不真正打开索引。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def ensure_background(
        self, workspace: str, *, registered: list[str] | None = None
    ) -> None:
        self.calls.append((workspace, tuple(registered or ())))


@pytest.fixture
def client(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        monkeypatch.setenv("OH_PERSISTENCE_DIR", str(Path(tmpdir) / "persist"))
        config = Config(static_files_path=None, session_api_keys=[], secret_key=None)
        app = create_app(config)
        yield TestClient(app)


@pytest.fixture
def client_with_index(monkeypatch):
    """``/api/workspaces`` 客户端，索引服务替换为仅记录触发的假实现。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        monkeypatch.setenv("OH_PERSISTENCE_DIR", str(Path(tmpdir) / "persist"))
        config = Config(static_files_path=None, session_api_keys=[], secret_key=None)
        app = create_app(config)
        service = _RecordingIndexService()
        app.dependency_overrides[get_index_service] = lambda: service
        yield TestClient(app), service


@pytest.fixture
def client_with_auth(monkeypatch):
    """Same as ``client`` but with ``session_api_keys`` configured so the
    ``/api`` header-only auth dependency is active. Used to prove that the
    workspaces router inherits the same auth as the rest of ``/api``.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        monkeypatch.setenv("OH_PERSISTENCE_DIR", str(Path(tmpdir) / "persist"))
        config = Config(
            static_files_path=None,
            session_api_keys=["test-key-123"],
            secret_key=None,
        )
        app = create_app(config)
        yield TestClient(app, raise_server_exceptions=False)


def test_list_workspaces_empty_when_no_file(client):
    # Act
    response = client.get("/api/workspaces")

    # Assert
    assert response.status_code == 200
    assert response.json() == {"workspaces": [], "workspaceParents": []}


def test_add_workspaces_persists_camelcase_parent_path_and_dedupes_by_path(client):
    # Arrange
    payload = {
        "workspaces": [
            {"id": "/a", "name": "a", "path": "/a"},
            {
                "id": "/b",
                "name": "b",
                "path": "/b",
                "parentPath": "/parents/root",
            },
        ]
    }

    # Act: first add seeds the list; second add with an overlapping path is a no-op
    first = client.post("/api/workspaces", json=payload)
    second = client.post(
        "/api/workspaces",
        json={"workspaces": [{"id": "/a", "name": "a", "path": "/a"}]},
    )
    listed = client.get("/api/workspaces")

    # Assert
    assert first.status_code == 200
    assert second.status_code == 200
    assert listed.status_code == 200
    body = listed.json()
    assert [w["path"] for w in body["workspaces"]] == ["/a", "/b"]
    # camelCase wire format preserved — TS LocalWorkspace shape is unchanged.
    assert body["workspaces"][1]["parentPath"] == "/parents/root"


def test_delete_workspace_returns_404_when_path_absent(client):
    # Arrange
    client.post(
        "/api/workspaces",
        json={"workspaces": [{"id": "/a", "name": "a", "path": "/a"}]},
    )

    # Act
    removed_present = client.delete("/api/workspaces", params={"path": "/a"})
    removed_missing = client.delete("/api/workspaces", params={"path": "/nope"})
    remaining = client.get("/api/workspaces").json()

    # Assert
    assert removed_present.status_code == 200
    assert removed_present.json() == {"deleted": True}
    assert removed_missing.status_code == 404
    assert remaining["workspaces"] == []


def test_workspace_parents_add_and_remove_independent_of_workspaces(client):
    # Arrange: seed one workspace and one parent so we can prove they don't
    # collide when mutated independently.
    client.post(
        "/api/workspaces",
        json={"workspaces": [{"id": "/w", "name": "w", "path": "/w"}]},
    )

    # Act
    added = client.post(
        "/api/workspaces/parents",
        json={"parents": [{"id": "/p", "name": "p", "path": "/p"}]},
    )
    after_add = client.get("/api/workspaces").json()
    removed = client.delete("/api/workspaces/parents", params={"path": "/p"})
    missing = client.delete("/api/workspaces/parents", params={"path": "/p"})
    after_remove = client.get("/api/workspaces").json()

    # Assert
    assert added.status_code == 200
    assert [p["path"] for p in after_add["workspaceParents"]] == ["/p"]
    assert [w["path"] for w in after_add["workspaces"]] == ["/w"]
    assert removed.status_code == 200
    assert missing.status_code == 404
    assert after_remove["workspaceParents"] == []
    # Workspace survived the parent's removal.
    assert [w["path"] for w in after_remove["workspaces"]] == ["/w"]


def test_workspaces_survive_across_requests_via_disk_persistence(client):
    # Arrange: write something
    client.post(
        "/api/workspaces",
        json={"workspaces": [{"id": "/keep", "name": "keep", "path": "/keep"}]},
    )

    # Act: confirm it's on disk, then re-read through a new server on the same
    # directory (a restart: its stores are built from scratch).
    persist_dir = Path(os.environ["OH_PERSISTENCE_DIR"])
    assert (persist_dir / "workspaces.json").exists()

    restarted = TestClient(
        create_app(Config(static_files_path=None, session_api_keys=[], secret_key=None))
    )
    listed_again = restarted.get("/api/workspaces").json()

    # Assert
    assert [w["path"] for w in listed_again["workspaces"]] == ["/keep"]


def test_add_workspaces_dedupes_duplicate_paths_within_single_payload(client):
    """A single POST body with the same ``path`` twice must persist only once.

    Regression for the case where the dedupe set was computed from the
    pre-existing list only, so duplicates inside the incoming payload slipped
    through.
    """
    # Arrange
    payload = {
        "workspaces": [
            {"id": "first", "name": "first", "path": "/dup"},
            {"id": "second", "name": "second", "path": "/dup"},
        ]
    }

    # Act
    response = client.post("/api/workspaces", json=payload)
    listed = client.get("/api/workspaces")

    # Assert
    assert response.status_code == 200
    body = listed.json()
    assert [w["path"] for w in body["workspaces"]] == ["/dup"]
    # The first occurrence wins.
    assert body["workspaces"][0]["id"] == "first"


def test_add_workspace_parents_dedupes_duplicate_paths_within_single_payload(client):
    """Same dedupe contract for the ``/parents`` endpoint."""
    # Arrange
    payload = {
        "parents": [
            {"id": "first", "name": "first", "path": "/p"},
            {"id": "second", "name": "second", "path": "/p"},
        ]
    }

    # Act
    response = client.post("/api/workspaces/parents", json=payload)
    listed = client.get("/api/workspaces")

    # Assert
    assert response.status_code == 200
    body = listed.json()
    assert [p["path"] for p in body["workspaceParents"]] == ["/p"]
    assert body["workspaceParents"][0]["id"] == "first"


def test_workspace_with_id_equal_to_long_path_is_accepted(client):
    """The GUI sends ``id == path``; a path longer than the old 512-char
    ``id`` cap must still validate now that the cap matches ``path`` (4096).
    Covers both ``WorkspaceItem`` and ``WorkspaceParentItem``.
    """
    # Arrange: a 1024-char path — comfortably past the old 512 cap, well
    # under the 4096 ceiling shared with ``path``.
    long_path = "/" + ("a" * 1023)

    # Act
    add_workspace = client.post(
        "/api/workspaces",
        json={"workspaces": [{"id": long_path, "name": "deep", "path": long_path}]},
    )
    add_parent = client.post(
        "/api/workspaces/parents",
        json={"parents": [{"id": long_path, "name": "deep", "path": long_path}]},
    )
    listed = client.get("/api/workspaces").json()

    # Assert
    assert add_workspace.status_code == 200, add_workspace.text
    assert add_parent.status_code == 200, add_parent.text
    assert [w["path"] for w in listed["workspaces"]] == [long_path]
    assert [p["path"] for p in listed["workspaceParents"]] == [long_path]
    assert listed["workspaces"][0]["id"] == long_path


def test_unset_parent_path_is_omitted_from_response_and_on_disk_json(client):
    """A workspace without ``parentPath`` must serialize as an absent key,
    not ``"parentPath": null``.

    Both the wire format and ``workspaces.json`` must match the GUI's
    ``LocalWorkspace.parentPath?: string`` shape — emitting ``null`` violates
    the contract and breaks strict TS clients.
    """
    # Arrange
    client.post(
        "/api/workspaces",
        json={
            "workspaces": [
                {"id": "/no-parent", "name": "no-parent", "path": "/no-parent"},
                {
                    "id": "/has-parent",
                    "name": "has-parent",
                    "path": "/has-parent",
                    "parentPath": "/parents/root",
                },
            ]
        },
    )

    # Act
    listed = client.get("/api/workspaces").json()
    on_disk_path = Path(os.environ["OH_PERSISTENCE_DIR"]) / "workspaces.json"
    on_disk = json.loads(on_disk_path.read_text(encoding="utf-8"))

    # Assert: wire format
    no_parent_wire = next(w for w in listed["workspaces"] if w["path"] == "/no-parent")
    has_parent_wire = next(
        w for w in listed["workspaces"] if w["path"] == "/has-parent"
    )
    assert "parentPath" not in no_parent_wire
    assert has_parent_wire["parentPath"] == "/parents/root"

    # Assert: on-disk format mirrors the wire shape.
    no_parent_disk = next(w for w in on_disk["workspaces"] if w["path"] == "/no-parent")
    has_parent_disk = next(
        w for w in on_disk["workspaces"] if w["path"] == "/has-parent"
    )
    assert "parentPath" not in no_parent_disk
    assert has_parent_disk["parentPath"] == "/parents/root"


def test_list_workspaces_returns_409_when_persisted_file_is_corrupted(client):
    """A corrupted ``workspaces.json`` must NOT be silently masked as empty.

    Returning an empty list on corruption would let a subsequent POST
    overwrite the still-on-disk (potentially recoverable) data with defaults.
    """
    # Arrange: seed a real workspace, then clobber the file with garbage.
    client.post(
        "/api/workspaces",
        json={"workspaces": [{"id": "/a", "name": "a", "path": "/a"}]},
    )
    persist_dir = Path(os.environ["OH_PERSISTENCE_DIR"])
    (persist_dir / "workspaces.json").write_text("{not valid json", encoding="utf-8")

    # Act
    response = client.get("/api/workspaces")

    # Assert
    assert response.status_code == 409
    assert "corrupt" in response.json()["detail"].lower()


# ── Auth ─────────────────────────────────────────────────────────────────
#
# The /api router applies a header-only ``X-Session-API-Key`` dependency when
# ``session_api_keys`` is configured. These tests prove the workspaces router
# inherits that gate — i.e. an unauthenticated client cannot read or mutate
# server-side workspace state.


def test_workspaces_endpoints_require_session_api_key_when_configured(
    client_with_auth,
):
    # Act: hit every state-changing endpoint plus GET without the header.
    no_header_get = client_with_auth.get("/api/workspaces")
    no_header_post = client_with_auth.post(
        "/api/workspaces",
        json={"workspaces": [{"id": "/a", "name": "a", "path": "/a"}]},
    )
    no_header_delete = client_with_auth.delete("/api/workspaces", params={"path": "/a"})
    no_header_parents_post = client_with_auth.post(
        "/api/workspaces/parents",
        json={"parents": [{"id": "/p", "name": "p", "path": "/p"}]},
    )
    no_header_parents_delete = client_with_auth.delete(
        "/api/workspaces/parents", params={"path": "/p"}
    )
    bad_header = client_with_auth.get(
        "/api/workspaces", headers={"X-Session-API-Key": "wrong-key"}
    )

    # Assert
    assert no_header_get.status_code == 401
    assert no_header_post.status_code == 401
    assert no_header_delete.status_code == 401
    assert no_header_parents_post.status_code == 401
    assert no_header_parents_delete.status_code == 401
    assert bad_header.status_code == 401


def test_workspaces_endpoints_accept_valid_session_api_key(client_with_auth):
    """A valid ``X-Session-API-Key`` lets the same endpoints serve normally."""
    # Arrange
    headers = {"X-Session-API-Key": "test-key-123"}

    # Act
    listed = client_with_auth.get("/api/workspaces", headers=headers)
    added = client_with_auth.post(
        "/api/workspaces",
        headers=headers,
        json={"workspaces": [{"id": "/a", "name": "a", "path": "/a"}]},
    )
    deleted = client_with_auth.delete(
        "/api/workspaces", headers=headers, params={"path": "/a"}
    )

    # Assert
    assert listed.status_code == 200
    assert added.status_code == 200
    assert deleted.status_code == 200


def test_refused_deletes_on_fresh_directory_create_no_workspaces_file(client):
    # Arrange
    persist_dir = Path(os.environ["OH_PERSISTENCE_DIR"])

    # Act
    workspace = client.delete("/api/workspaces", params={"path": "/never"})
    parent = client.delete("/api/workspaces/parents", params={"path": "/never"})

    # Assert: both are 404 and, like a read, write no registry file.
    assert workspace.status_code == 404
    assert workspace.json()["detail"] == "Workspace not found"
    assert parent.status_code == 404
    assert parent.json()["detail"] == "Workspace parent not found"
    assert not (persist_dir / "workspaces.json").exists()


def test_noop_writes_do_not_save_and_keep_their_answer(client, monkeypatch):
    # Arrange: seed one workspace and one parent, then make every save fail,
    # standing in for storage the server cannot write.
    from openhands.agent_server.persistence.store import FileWorkspacesStore

    workspace = {"id": "/a", "name": "a", "path": "/a"}
    parent = {"id": "/p", "name": "p", "path": "/p"}
    assert client.post("/api/workspaces", json={"workspaces": [workspace]}).is_success
    assert client.post("/api/workspaces/parents", json={"parents": [parent]}).is_success
    ws_file = Path(os.environ["OH_PERSISTENCE_DIR"]) / "workspaces.json"
    stamp = (ws_file.stat().st_ino, ws_file.stat().st_mtime_ns)

    def failing_save(self, workspaces):
        raise OSError("read-only file system")

    monkeypatch.setattr(FileWorkspacesStore, "save", failing_save)

    # Act
    readd = client.post("/api/workspaces", json={"workspaces": [workspace]})
    readd_parent = client.post("/api/workspaces/parents", json={"parents": [parent]})
    delete_unknown = client.delete("/api/workspaces", params={"path": "/never"})
    delete_unknown_parent = client.delete(
        "/api/workspaces/parents", params={"path": "/never"}
    )
    real_add = client.post(
        "/api/workspaces",
        json={"workspaces": [{"id": "/b", "name": "b", "path": "/b"}]},
    )

    # Assert: only the real change tries to write.
    assert readd.status_code == 200
    assert [w["path"] for w in readd.json()["workspaces"]] == ["/a"]
    assert readd_parent.status_code == 200
    assert [p["path"] for p in readd_parent.json()["workspaceParents"]] == ["/p"]
    assert delete_unknown.status_code == 404
    assert delete_unknown_parent.status_code == 404
    assert real_add.status_code == 500
    assert "Failed to save workspaces" in real_add.json()["exception"]
    assert (ws_file.stat().st_ino, ws_file.stat().st_mtime_ns) == stamp


def test_add_workspaces_triggers_background_index(client_with_index):
    """登记成功后对每个请求的工作区触发一次后台首次建索引。"""
    client, service = client_with_index

    response = client.post(
        "/api/workspaces",
        json={
            "workspaces": [
                {"id": "/a", "name": "a", "path": "/a"},
                {"id": "/b", "name": "b", "path": "/b"},
            ]
        },
    )

    assert response.status_code == 200
    assert [call[0] for call in service.calls] == ["/a", "/b"]
    # registered 是全量已登记目录，供非 Git 工作区的白名单校验使用。
    assert service.calls[0][1] == ("/a", "/b")


def test_add_workspace_parents_does_not_trigger_index(client_with_index):
    """父目录只是选择器范围，不对其自身建索引。"""
    client, service = client_with_index

    response = client.post(
        "/api/workspaces/parents",
        json={"parents": [{"id": "/p", "name": "p", "path": "/p"}]},
    )

    assert response.status_code == 200
    assert service.calls == []


# ── Auto git init on registration ────────────────────────────────────────
#
# A workspace directory that has never been `git init`-ed must be turned
# into a repo at registration time, before the first index build, so the
# retrieval index enumerates via `git ls-files` and respects `.gitignore`
# instead of falling back to a full `os.walk`.


def test_add_workspaces_git_inits_existing_non_repo_directory(client_with_index):
    client, service = client_with_index

    with tempfile.TemporaryDirectory() as tmpdir:
        workspace_path = Path(tmpdir) / "plain-project"
        workspace_path.mkdir()

        response = client.post(
            "/api/workspaces",
            json={
                "workspaces": [
                    {
                        "id": str(workspace_path),
                        "name": "plain",
                        "path": str(workspace_path),
                    }
                ]
            },
        )

        assert response.status_code == 200
        assert (workspace_path / ".git").is_dir()
        assert [call[0] for call in service.calls] == [str(workspace_path)]


def test_add_workspaces_keeps_existing_git_repository_intact(client_with_index):
    client, _ = client_with_index

    from openhands.sdk.git.utils import run_git_command

    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir) / "already-repo"
        repo_path.mkdir()
        run_git_command(["git", "init"], repo_path)
        before = (repo_path / ".git" / "HEAD").stat().st_mtime_ns

        response = client.post(
            "/api/workspaces",
            json={
                "workspaces": [
                    {"id": str(repo_path), "name": "repo", "path": str(repo_path)}
                ]
            },
        )

        assert response.status_code == 200
        assert (repo_path / ".git" / "HEAD").exists()
        assert (repo_path / ".git" / "HEAD").stat().st_mtime_ns == before


def test_add_workspaces_does_not_init_missing_directory(client_with_index):
    """A typo'd/nonexistent path must stay inert: no directory created,
    no `.git` spawned, registration still succeeds (ensure_background
    skips it the same way)."""
    client, service = client_with_index

    with tempfile.TemporaryDirectory() as tmpdir:
        missing_path = Path(tmpdir) / "does-not-exist"

        response = client.post(
            "/api/workspaces",
            json={
                "workspaces": [
                    {
                        "id": str(missing_path),
                        "name": "missing",
                        "path": str(missing_path),
                    }
                ]
            },
        )

        assert response.status_code == 200
        assert not missing_path.exists()
        assert [call[0] for call in service.calls] == [str(missing_path)]
