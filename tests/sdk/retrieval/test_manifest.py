"""T02 索引清单（manifest）的模型、原子读写与重建判定测试。"""

from datetime import datetime
from pathlib import Path

import pytest

import openhands.sdk.retrieval.manifest as manifest_module
from openhands.sdk.retrieval.manifest import (
    ALGO_VERSION,
    SCHEMA_VERSION,
    ChannelStates,
    IndexManifest,
    IndexStats,
    RebuildAction,
    load_manifest,
    needs_rebuild,
    write_manifest,
)


def _manifest_path(tmp_path: Path) -> Path:
    return tmp_path / ".pulsecode" / "index" / "manifest.json"


def test_roundtrip_preserves_all_fields(tmp_path: Path) -> None:
    """new → write → load 后逐字段一致，且时间戳可解析。"""
    root = tmp_path / "repo"
    root.mkdir()
    manifest = IndexManifest.new(
        root,
        "git",
        git_head="3f9c1a2",
        branch="main",
        embedding_model="bge-m3",
        embedding_dim=1024,
    )
    path = _manifest_path(tmp_path)

    write_manifest(path, manifest)
    loaded = load_manifest(path)

    assert loaded is not None
    assert loaded == manifest
    assert loaded.schema_version == SCHEMA_VERSION
    assert loaded.algo_version == ALGO_VERSION
    assert loaded.mode == "git"
    assert loaded.git_head == "3f9c1a2"
    assert loaded.branch == "main"
    assert loaded.embedding_model == "bge-m3"
    assert loaded.embedding_dim == 1024
    assert loaded.project_root == root.resolve().as_posix()
    assert "\\" not in loaded.project_root
    assert loaded.channels == ChannelStates(
        lexical="pending", vector="pending", graph="pending"
    )
    assert loaded.stats == IndexStats(
        files_total=0, files_indexed=0, files_pending=0, size_bytes=0
    )
    assert loaded.created_at == loaded.updated_at
    created = datetime.fromisoformat(loaded.created_at)
    updated = datetime.fromisoformat(loaded.updated_at)
    assert created.tzinfo is not None
    assert updated == created


def test_load_missing_file_returns_none(tmp_path: Path) -> None:
    """清单不存在时返回 None，而不是抛错。"""
    assert load_manifest(_manifest_path(tmp_path)) is None


def test_load_corrupted_json_returns_none(tmp_path: Path) -> None:
    """JSON 损坏（或被截断）时返回 None，不抛异常。"""
    path = _manifest_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    assert load_manifest(path) is None


def test_needs_rebuild_matrix(tmp_path: Path) -> None:
    """重建判定矩阵：全量/向量/不重建三类分支。"""
    root = tmp_path / "repo"
    root.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    base = IndexManifest.new(root, "git", embedding_model="bge-m3", embedding_dim=1024)

    def action(
        manifest: IndexManifest | None,
        *,
        model: str | None = "bge-m3",
        dim: int | None = 1024,
    ) -> RebuildAction:
        return needs_rebuild(
            manifest, project_root=root, embedding_model=model, embedding_dim=dim
        )

    assert action(None) == RebuildAction.FULL
    assert action(base.model_copy(update={"schema_version": 999})) == RebuildAction.FULL
    assert action(base.model_copy(update={"algo_version": 999})) == RebuildAction.FULL
    assert (
        action(base.model_copy(update={"project_root": other.resolve().as_posix()}))
        == RebuildAction.FULL
    )
    assert action(base, model="another-model") == RebuildAction.VECTOR_ONLY
    assert action(base, dim=768) == RebuildAction.VECTOR_ONLY
    assert action(base) == RebuildAction.NONE


def test_write_failure_keeps_old_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``os.replace`` 失败时抛错，且旧清单内容不被破坏。"""
    path = _manifest_path(tmp_path)
    old = IndexManifest.new(tmp_path, "plain")
    write_manifest(path, old)
    replacement = old.model_copy(update={"embedding_model": "changed"})

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(manifest_module.os, "replace", boom)
    with pytest.raises(OSError, match="replace failed"):
        write_manifest(path, replacement)

    assert load_manifest(path) == old


def test_failed_write_leaves_no_tmp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写入失败后目录里不残留任何 ``*.tmp`` 临时文件。"""
    path = _manifest_path(tmp_path)
    write_manifest(path, IndexManifest.new(tmp_path, "plain"))

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(manifest_module.os, "replace", boom)
    with pytest.raises(OSError, match="replace failed"):
        write_manifest(path, IndexManifest.new(tmp_path, "plain"))

    index_dir = path.parent
    assert list(index_dir.glob("*.tmp")) == []
    assert list(index_dir.glob(".*.tmp")) == []
