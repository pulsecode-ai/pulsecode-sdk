"""文件清单（``filelist.db``）与两阶段变更检测。

``files`` 表保存每个已索引文件的元数据与内容指纹，是增量索引的"已见集合"：

- 阶段 1（快扫，无内容 IO）：把本次枚举到的候选与清单按 ``(size, mtime_ns)``
  比对，得到 ``ADD`` / ``CANDIDATE`` / ``SKIP`` / ``DELETE``；
- 阶段 2（指纹）：仅对 ``CANDIDATE`` 计算 sha256，与原指纹相同即 ``TOUCH``
  （只更新 ``mtime_ns`` / ``size``），不同即 ``MODIFY``；读取时文件已消失则降级
  为 ``DELETE``。

本模块只负责清单的读写与判定，不生成 ``indexed_at``、不做并发控制（由上层
manager 用项目级 ``filelock`` 串行），也不打印文件内容。
"""

import hashlib
import logging
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath

from openhands.sdk.retrieval.file_enum import CandidateFile


logger = logging.getLogger(__name__)

DB_FILENAME = "filelist.db"
DEFAULT_CHUNK_SIZE = 1 << 20  # 1 MiB

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS files (
  relpath     TEXT PRIMARY KEY,
  mtime_ns    INTEGER NOT NULL,
  size        INTEGER NOT NULL,
  sha256      TEXT NOT NULL,
  lang        TEXT,
  chunk_count INTEGER NOT NULL DEFAULT 0,
  indexed_at  TEXT NOT NULL
)
"""


_UPSERT = """
INSERT INTO files (relpath, mtime_ns, size, sha256, lang, chunk_count, indexed_at)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(relpath) DO UPDATE SET
  mtime_ns    = excluded.mtime_ns,
  size        = excluded.size,
  sha256      = excluded.sha256,
  lang        = excluded.lang,
  chunk_count = excluded.chunk_count,
  indexed_at  = excluded.indexed_at
"""
_TOUCH = """
UPDATE files
SET mtime_ns = COALESCE(?, mtime_ns),
    size     = COALESCE(?, size)
WHERE relpath = ?
"""
_DELETE = "DELETE FROM files WHERE relpath = ?"
_SELECT_ALL = """
SELECT relpath, mtime_ns, size, sha256, lang, chunk_count, indexed_at FROM files
"""

# 与 files 表列顺序一致的一行数据。
_Row = tuple[str, int, int, str, str | None, int, str]


@dataclass(frozen=True)
class FileRecord:
    """清单中单个文件的元数据快照；``relpath`` 为相对项目根的 POSIX 路径。"""

    relpath: str
    mtime_ns: int
    size: int
    sha256: str
    lang: str | None = None
    chunk_count: int = 0
    indexed_at: str = ""  # UTC ISO8601，由调用方写入


class ChangeKind(str, Enum):
    """两阶段变更检测的六种结论。"""

    ADD = "add"
    CANDIDATE = "candidate"
    SKIP = "skip"
    DELETE = "delete"
    TOUCH = "touch"
    MODIFY = "modify"


@dataclass(frozen=True)
class FileChange:
    """一条待应用（或已判定）的文件变更。

    ``size`` / ``mtime_ns`` 是磁盘快照；``TOUCH`` 应用时只用它们更新元数据。
    """

    kind: ChangeKind
    relpath: str
    size: int | None = None
    mtime_ns: int | None = None


def hash_file(path: Path, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    """分块流式计算文件的十六进制 sha256。

    Raises:
        FileNotFoundError: ``path`` 不存在。
        ValueError: ``chunk_size`` 非正数。
    """
    if chunk_size <= 0:
        raise ValueError(f"chunk_size 必须为正数：{chunk_size}")

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


class FileHashIndex:
    """``filelist.db`` 的读写封装；写操作均落在单个事务内。"""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        # 索引维护可在后台触发线程执行（见 IndexManager 的去抖刷新），
        # 跨线程访问由调用方 IndexManager._guard() 的 RLock 串行化。
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            self._db_path, check_same_thread=False
        )

    @classmethod
    def open(cls, db_path: Path) -> "FileHashIndex":
        """建父目录与 ``files`` 表后返回实例。"""
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        index = cls(path)
        conn = index._connection
        try:
            with conn:
                conn.execute(_CREATE_TABLE)
        except BaseException:
            index.close()
            raise
        logger.info("文件清单已打开：db=%s", path)
        return index

    def close(self) -> None:
        """关闭连接；重复调用安全。"""
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()

    def __enter__(self) -> "FileHashIndex":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @property
    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError(f"文件清单已关闭：{self._db_path}")
        return self._conn

    @property
    def db_path(self) -> Path:
        return self._db_path

    def load(self) -> dict[str, FileRecord]:
        """读取全量清单，返回 ``relpath -> FileRecord``。"""
        rows = self._connection.execute(_SELECT_ALL).fetchall()
        return {row[0]: self._to_record(row) for row in rows}

    def count(self) -> int:
        """返回清单中的文件行数。"""
        row = self._connection.execute("SELECT COUNT(*) FROM files").fetchone()
        return 0 if row is None else int(row[0])

    def diff(
        self,
        candidates: Sequence[CandidateFile],
        *,
        root: Path,
        hasher: Callable[[Path], str] = hash_file,
    ) -> list[FileChange]:
        """两阶段比对磁盘候选与清单，只读不写。

        阶段 1 按元数据给出 ``ADD`` / ``SKIP`` / ``CANDIDATE`` / ``DELETE``；
        阶段 2 对 ``CANDIDATE`` 计算指纹，判定 ``TOUCH`` / ``MODIFY``，
        读取失败（文件已删）转为 ``DELETE``。结果按 ``relpath`` 升序。
        """
        records = self.load()
        changes: list[FileChange] = []
        seen: set[str] = set()

        for candidate in candidates:
            seen.add(candidate.relpath)
            record = records.get(candidate.relpath)
            if record is None:
                kind = ChangeKind.ADD
            elif (
                record.size == candidate.size and record.mtime_ns == candidate.mtime_ns
            ):
                kind = ChangeKind.SKIP
            else:
                kind = ChangeKind.CANDIDATE
            changes.append(
                FileChange(
                    kind=kind,
                    relpath=candidate.relpath,
                    size=candidate.size,
                    mtime_ns=candidate.mtime_ns,
                )
            )

        for relpath, record in records.items():
            if relpath not in seen:
                changes.append(
                    FileChange(
                        kind=ChangeKind.DELETE,
                        relpath=relpath,
                        size=record.size,
                        mtime_ns=record.mtime_ns,
                    )
                )

        resolved = [self._resolve(change, records, root, hasher) for change in changes]
        resolved.sort(key=lambda change: change.relpath)
        counts = _count_kinds(resolved)
        logger.info(
            "变更检测完成：db=%s candidates=%d %s",
            self._db_path,
            len(candidates),
            counts,
        )
        return resolved

    def diff_paths(
        self,
        candidates: Mapping[str, CandidateFile],
        relpaths: Sequence[str],
        *,
        root: Path,
        hasher: Callable[[Path], str] = hash_file,
    ) -> list[FileChange]:
        """只比对显式给出的路径，不把其它清单记录误判为删除。

        与 :meth:`diff` 的区别：``diff`` 以"候选全集"推导删除，而这里以
        ``relpaths`` 为全集——未出现在 ``candidates`` 中的路径（文件已删除
        或被过滤规则排除）仅在该路径已有记录时判定为 ``DELETE``。
        """
        records = self.load()
        changes: list[FileChange] = []
        seen: set[str] = set()

        for relpath in relpaths:
            if relpath in seen:
                continue
            seen.add(relpath)
            candidate = candidates.get(relpath)
            record = records.get(relpath)
            if candidate is None:
                if record is not None:
                    changes.append(
                        FileChange(
                            kind=ChangeKind.DELETE,
                            relpath=relpath,
                            size=record.size,
                            mtime_ns=record.mtime_ns,
                        )
                    )
                continue
            if record is None:
                kind = ChangeKind.ADD
            elif (
                record.size == candidate.size and record.mtime_ns == candidate.mtime_ns
            ):
                kind = ChangeKind.SKIP
            else:
                kind = ChangeKind.CANDIDATE
            changes.append(
                FileChange(
                    kind=kind,
                    relpath=candidate.relpath,
                    size=candidate.size,
                    mtime_ns=candidate.mtime_ns,
                )
            )

        resolved = [self._resolve(change, records, root, hasher) for change in changes]
        resolved.sort(key=lambda change: change.relpath)
        logger.info(
            "显式路径变更检测完成：db=%s paths=%d %s",
            self._db_path,
            len(seen),
            _count_kinds(resolved),
        )
        return resolved

    def apply(
        self,
        changes: Sequence[FileChange],
        records: Mapping[str, FileRecord] | None = None,
    ) -> None:
        """在单个事务内应用变更批次；任一异常整体回滚。

        ``ADD`` / ``MODIFY`` 必须能从 ``records`` 取到记录，否则 ``ValueError``；
        ``TOUCH`` 不需要记录，仅用 change 的 ``mtime_ns`` / ``size`` 更新并保留
        ``sha256``；``DELETE`` 只删行；``SKIP`` 无操作。
        """
        if not changes:
            return

        sources: Mapping[str, FileRecord] = records if records is not None else {}
        upserts: list[_Row] = []
        touches: list[tuple[int | None, int | None, str]] = []
        deletes: list[str] = []

        # 先完成全部校验，避免写入中途才抛 ValueError。
        for change in changes:
            if change.kind is ChangeKind.ADD or change.kind is ChangeKind.MODIFY:
                record = sources.get(change.relpath)
                if record is None:
                    raise ValueError(
                        f"{change.kind.value} 变更缺少文件记录：{change.relpath}"
                    )
                upserts.append(
                    (
                        record.relpath,
                        record.mtime_ns,
                        record.size,
                        record.sha256,
                        record.lang,
                        record.chunk_count,
                        record.indexed_at,
                    )
                )
            elif change.kind is ChangeKind.TOUCH:
                touches.append((change.mtime_ns, change.size, change.relpath))
            elif change.kind is ChangeKind.DELETE:
                deletes.append(change.relpath)
            elif change.kind is ChangeKind.SKIP:
                continue
            elif change.kind is ChangeKind.CANDIDATE:
                raise ValueError(
                    f"CANDIDATE 尚未完成指纹判定，不能应用：{change.relpath}"
                )

        conn = self._connection
        with conn:
            if upserts:
                conn.executemany(_UPSERT, upserts)
            if touches:
                conn.executemany(_TOUCH, touches)
            if deletes:
                conn.executemany(_DELETE, [(relpath,) for relpath in deletes])

        logger.info(
            "变更已应用：db=%s upsert=%d touch=%d delete=%d",
            self._db_path,
            len(upserts),
            len(touches),
            len(deletes),
        )

    def upsert(self, record: FileRecord) -> None:
        """写入或覆盖单条记录。"""
        with self._connection as conn:
            conn.execute(
                _UPSERT,
                (
                    record.relpath,
                    record.mtime_ns,
                    record.size,
                    record.sha256,
                    record.lang,
                    record.chunk_count,
                    record.indexed_at,
                ),
            )

    def delete_many(self, relpaths: Iterable[str]) -> None:
        """批量删除；不存在的路径静默跳过。"""
        targets = list(relpaths)
        if not targets:
            return
        with self._connection as conn:
            conn.executemany(_DELETE, [(relpath,) for relpath in targets])
        logger.info("清单行已删除：db=%s count=%d", self._db_path, len(targets))

    @staticmethod
    def _to_record(row: _Row) -> FileRecord:
        relpath, mtime_ns, size, sha256, lang, chunk_count, indexed_at = row
        return FileRecord(
            relpath=relpath,
            mtime_ns=mtime_ns,
            size=size,
            sha256=sha256,
            lang=lang,
            chunk_count=chunk_count,
            indexed_at=indexed_at,
        )

    @staticmethod
    def _resolve(
        change: FileChange,
        records: Mapping[str, FileRecord],
        root: Path,
        hasher: Callable[[Path], str],
    ) -> FileChange:
        """对 ``CANDIDATE`` 做阶段 2 指纹判定，其余类型原样返回。"""
        if change.kind is not ChangeKind.CANDIDATE:
            return change

        record = records.get(change.relpath)
        if record is None:  # diff 保证 CANDIDATE 必有记录，这里只是类型收窄。
            return FileChange(ChangeKind.DELETE, change.relpath)

        try:
            digest = hasher(root.joinpath(*PurePosixPath(change.relpath).parts))
        except OSError:
            # 枚举与指纹之间存在删除：视为删除，避免残留失效记录。
            return FileChange(
                kind=ChangeKind.DELETE,
                relpath=change.relpath,
                size=change.size,
                mtime_ns=change.mtime_ns,
            )

        kind = ChangeKind.TOUCH if digest == record.sha256 else ChangeKind.MODIFY
        return FileChange(
            kind=kind,
            relpath=change.relpath,
            size=change.size,
            mtime_ns=change.mtime_ns,
        )


def _count_kinds(changes: Sequence[FileChange]) -> str:
    """把变更按类型计数，供单行日志使用。"""
    counts: dict[str, int] = {}
    for change in changes:
        counts[change.kind.value] = counts.get(change.kind.value, 0) + 1
    return " ".join(f"{kind}={counts[kind]}" for kind in sorted(counts))
