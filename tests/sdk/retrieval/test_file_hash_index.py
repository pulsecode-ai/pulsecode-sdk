"""T06 + T07 文件清单（filelist.db）与两阶段变更检测的测试。"""

import os
import time
from pathlib import Path, PurePosixPath

from openhands.sdk.retrieval import (
    DB_FILENAME,
    CandidateFile,
    ChangeKind,
    FileChange,
    FileHashIndex,
    FileRecord,
    hash_file,
)


INDEXED_AT = "2026-01-01T00:00:00Z"


def _write(root: Path, relpath: str, text: str) -> Path:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _candidate(root: Path, relpath: str) -> CandidateFile:
    stat_result = (root / relpath).stat()
    return CandidateFile(
        relpath=PurePosixPath(relpath).as_posix(),
        size=stat_result.st_size,
        mtime_ns=stat_result.st_mtime_ns,
    )


def _record(root: Path, relpath: str) -> FileRecord:
    path = root / relpath
    stat_result = path.stat()
    return FileRecord(
        relpath=PurePosixPath(relpath).as_posix(),
        mtime_ns=stat_result.st_mtime_ns,
        size=stat_result.st_size,
        sha256=hash_file(path),
        indexed_at=INDEXED_AT,
    )


def _seed(index: FileHashIndex, root: Path, relpaths: list[str]) -> None:
    """按 ADD 流程写入初始清单。"""
    candidates = [_candidate(root, relpath) for relpath in relpaths]
    changes = index.diff(candidates, root=root)
    assert all(change.kind is ChangeKind.ADD for change in changes)
    index.apply(changes, {relpath: _record(root, relpath) for relpath in relpaths})


def _index(tmp_path: Path) -> FileHashIndex:
    return FileHashIndex.open(tmp_path / DB_FILENAME)


def test_open_creates_db_and_tables(tmp_path: Path) -> None:
    """open 自建父目录与 files 表；初始为空。"""
    with _index(tmp_path) as index:
        assert index.db_path == tmp_path / DB_FILENAME
        assert index.db_path.exists()
        assert index.count() == 0
        assert index.load() == {}


def test_first_diff_marks_all_add(tmp_path: Path) -> None:
    """清单为空时，全部候选为 ADD。"""
    _write(tmp_path, "a.py", "print(1)\n")
    _write(tmp_path, "src/b.py", "print(2)\n")
    _write(tmp_path, "docs/c.md", "# c\n")
    candidates = [
        _candidate(tmp_path, rel) for rel in ("a.py", "src/b.py", "docs/c.md")
    ]

    with _index(tmp_path) as index:
        changes = index.diff(candidates, root=tmp_path)
        assert index.count() == 0  # diff 只读

    assert [change.relpath for change in changes] == ["a.py", "docs/c.md", "src/b.py"]
    assert {change.kind for change in changes} == {ChangeKind.ADD}


def test_unchanged_files_are_skipped(tmp_path: Path) -> None:
    """元数据与指纹都一致的候选全部 SKIP。"""
    relpaths = ["a.py", "src/b.py"]
    for relpath in relpaths:
        _write(tmp_path, relpath, "x\n")
    candidates = [_candidate(tmp_path, rel) for rel in relpaths]

    with _index(tmp_path) as index:
        _seed(index, tmp_path, relpaths)
        changes = index.diff(candidates, root=tmp_path)

    assert [change.kind for change in changes] == [ChangeKind.SKIP, ChangeKind.SKIP]


def test_mtime_only_change_is_touch(tmp_path: Path) -> None:
    """内容不变、仅 mtime 变化 → TOUCH，apply 后 sha256 不变而 mtime 更新。"""
    relpath = "a.py"
    path = _write(tmp_path, relpath, "print(1)\n")
    with _index(tmp_path) as index:
        _seed(index, tmp_path, [relpath])
        before = index.load()[relpath]

        bumped_ns = path.stat().st_mtime_ns + 1_000_000_000
        os.utime(path, ns=(bumped_ns, bumped_ns))
        candidate = _candidate(tmp_path, relpath)

        changes = index.diff([candidate], root=tmp_path)
        assert [change.kind for change in changes] == [ChangeKind.TOUCH]

        index.apply(changes)  # TOUCH 不需要 records
        after = index.load()[relpath]

    assert after.sha256 == before.sha256
    assert after.mtime_ns == candidate.mtime_ns
    assert after.mtime_ns != before.mtime_ns


def test_content_change_is_modify(tmp_path: Path) -> None:
    """内容变化（size / mtime 均变）→ MODIFY。"""
    relpath = "a.py"
    path = _write(tmp_path, relpath, "print(1)\n")
    with _index(tmp_path) as index:
        _seed(index, tmp_path, [relpath])
        before = index.load()[relpath]

        path.write_text("print(2)\nprint(3)\n", encoding="utf-8")
        candidate = _candidate(tmp_path, relpath)

        changes = index.diff([candidate], root=tmp_path)
        assert [change.kind for change in changes] == [ChangeKind.MODIFY]

        record = _record(tmp_path, relpath)
        index.apply(changes, {relpath: record})
        stored = index.load()[relpath]

    assert stored.sha256 == record.sha256 == hash_file(path)
    assert stored.sha256 != before.sha256
    assert stored.size == record.size == path.stat().st_size


def test_missing_candidate_is_delete(tmp_path: Path) -> None:
    """清单有、候选无 → DELETE；apply 后该行消失。"""
    relpaths = ["a.py", "b.py"]
    for relpath in relpaths:
        _write(tmp_path, relpath, "x\n")

    with _index(tmp_path) as index:
        _seed(index, tmp_path, relpaths)
        changes = index.diff([_candidate(tmp_path, "a.py")], root=tmp_path)
        assert [(change.kind, change.relpath) for change in changes] == [
            (ChangeKind.SKIP, "a.py"),
            (ChangeKind.DELETE, "b.py"),
        ]

        index.apply(changes)
        remaining = index.load()
        remaining_count = index.count()

    assert set(remaining) == {"a.py"}
    assert remaining_count == 1


def test_diff_paths_only_reports_requested_paths(tmp_path: Path) -> None:
    """显式路径比对不会把未请求的既有记录误判为 DELETE。"""
    relpaths = ["a.py", "b.py"]
    for relpath in relpaths:
        _write(tmp_path, relpath, "x\n")

    with _index(tmp_path) as index:
        _seed(index, tmp_path, relpaths)
        (tmp_path / "b.py").unlink()

        changes = index.diff_paths({}, ["b.py"], root=tmp_path)

    assert [(change.kind, change.relpath) for change in changes] == [
        (ChangeKind.DELETE, "b.py")
    ]


def test_diff_paths_marks_modify_and_add(tmp_path: Path) -> None:
    """显式路径同时覆盖新增与修改，缺记录的候选判 ADD。"""
    _write(tmp_path, "a.py", "print(1)\n")
    _write(tmp_path, "new.py", "print(3)\n")

    with _index(tmp_path) as index:
        _seed(index, tmp_path, ["a.py"])
        (tmp_path / "a.py").write_text("print(2)\nprint(3)\n", encoding="utf-8")
        candidates = {
            "a.py": _candidate(tmp_path, "a.py"),
            "new.py": _candidate(tmp_path, "new.py"),
        }

        changes = index.diff_paths(candidates, ["a.py", "new.py"], root=tmp_path)

    assert [(change.kind, change.relpath) for change in changes] == [
        (ChangeKind.MODIFY, "a.py"),
        (ChangeKind.ADD, "new.py"),
    ]


def test_candidate_deleted_before_hash_becomes_delete(tmp_path: Path) -> None:
    """元数据变化但文件已消失（hasher 抛 OSError）→ DELETE。"""
    relpath = "a.py"
    path = _write(tmp_path, relpath, "print(1)\n")
    with _index(tmp_path) as index:
        _seed(index, tmp_path, [relpath])
        stale = _candidate(tmp_path, relpath)
        path.unlink()
        # 模拟"枚举之后文件被删除"：元数据已变（size / mtime 与清单不一致）。
        changed = CandidateFile(
            relpath=stale.relpath,
            size=stale.size + 10,
            mtime_ns=stale.mtime_ns + 1_000,
        )

        changes = index.diff([changed], root=tmp_path)
        assert [(change.kind, change.relpath) for change in changes] == [
            (ChangeKind.DELETE, relpath)
        ]


def test_apply_batch_is_transactional_and_fast(tmp_path: Path) -> None:
    """1000 条 upsert + 200 条 delete 在单事务内完成，且 upsert 足够快。"""
    upserts = [
        FileRecord(
            relpath=f"src/module_{i:04d}.py",
            mtime_ns=1_700_000_000_000_000_000 + i,
            size=100 + i,
            sha256=f"{i:064x}",
            lang="python",
            chunk_count=1,
            indexed_at=INDEXED_AT,
        )
        for i in range(1_000)
    ]
    stale = [
        FileRecord(
            relpath=f"legacy/old_{i:04d}.py",
            mtime_ns=1_600_000_000_000_000_000 + i,
            size=10,
            sha256=f"{i + 2000:064x}",
            indexed_at=INDEXED_AT,
        )
        for i in range(200)
    ]

    with _index(tmp_path) as index:
        for record in stale:
            index.upsert(record)
        assert index.count() == 200

        changes = [
            *[FileChange(ChangeKind.ADD, record.relpath) for record in upserts],
            *[FileChange(ChangeKind.DELETE, record.relpath) for record in stale],
        ]
        records = {record.relpath: record for record in upserts}

        started = time.perf_counter()
        index.apply(changes, records)  # 1000 upsert + 200 delete，单事务
        elapsed = time.perf_counter() - started

        assert index.count() == 1_000
        assert set(index.load()) == {record.relpath for record in upserts}

    assert elapsed < 1.0, f"1000 条 upsert 耗时 {elapsed:.3f}s，超过 1.0s 上限"
