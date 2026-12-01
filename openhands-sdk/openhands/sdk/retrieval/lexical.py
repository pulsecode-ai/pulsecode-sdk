"""基于 SQLite FTS5 的词法索引：建表、批量写读与按文件增量维护。

词法索引采用 **contentless** FTS5 表：``body`` 只用于构建倒排，明文不落盘，
因此索引体积远小于源码本身；命中所需的行区间与路径元数据存放在同库的普通
表 ``chunk_meta`` 中。两张表通过 ``chunk_meta.chunk_id``（AUTOINCREMENT，即
其 rowid）与 FTS5 的隐藏列 ``rowid`` 严格一一对应。

contentless 表不支持按列删除，所有删除都必须先经 ``chunk_meta`` 查到 rowid，
再 ``DELETE FROM chunks WHERE rowid IN (...)``；否则 SQLite 会静默地删 0 行。
所有写操作都在单事务内同时更新两张表，异常时整体回滚，避免双表错位。

``search`` 采用 FTS5 的 ``bm25()`` 打分，分数越小越相关，结果按分数升序
返回；由于 contentless 不携带正文，返回的 :class:`LexicalHit` 不含 ``body``，
由检索层按行区间回源切片。用户查询会被保守地清洗为若干安全词项，避免
``/``、括号、引号等 FTS 语法字符导致 ``MATCH`` 报错。
"""

import logging
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from openhands.sdk.retrieval.chunking import Chunk


logger = logging.getLogger(__name__)

_CREATE_TABLE_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5("
    "relpath UNINDEXED, "
    "symbol, "
    "body, "
    "content='', "
    "contentless_delete=1, "
    "tokenize='unicode61'"
    ")"
)

# 行区间与 ext_id 元数据。chunk_id 即本表 rowid，与 FTS5 的 rowid 一一对应。
# ext_id 存 sha1 原始 20 字节（BLOB），读取时再还原成 hex str 作为融合 key；
# 相比 40 字符 TEXT 显著压缩了行数据体积，且无需 ext_id 索引。
_CREATE_META_SQL = """
CREATE TABLE IF NOT EXISTS chunk_meta (
  chunk_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  ext_id     BLOB,
  relpath    TEXT,
  start_line INTEGER,
  end_line   INTEGER,
  symbol     TEXT
)
"""

# 仅 relpath 需要索引（按文件删除高频）；ext_id 的查找改为低频全表扫描。
_CREATE_META_INDEXES_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_chunk_meta_relpath ON chunk_meta(relpath)",
)

_INSERT_META_SQL = (
    "INSERT INTO chunk_meta (ext_id, relpath, start_line, end_line, symbol) "
    "VALUES (?, ?, ?, ?, ?)"
)
_INSERT_SQL = "INSERT INTO chunks (rowid, relpath, symbol, body) VALUES (?, ?, ?, ?)"

_SELECT_SEARCH_SQL = (
    "SELECT m.chunk_id, m.ext_id, m.relpath, m.start_line, m.end_line, m.symbol, "
    "bm25(chunks) "
    "FROM chunks JOIN chunk_meta m ON m.chunk_id = chunks.rowid "
    "WHERE chunks MATCH ? ORDER BY bm25(chunks) LIMIT ?"
)

# ``IN (...)`` 的占位符数量上限，避免超长 SQL 变量数限制。
_DELETE_BATCH_SIZE = 900

# 只保留"词字符"（含中文、字母、数字、下划线），剔除 FTS5 语法字符。
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class LexicalHit:
    """一次词法检索命中。

    Attributes:
        chunk_id: 块的稳定标识（``chunk_meta.ext_id``），融合层以此为 key。
        relpath: 相对项目根的 POSIX 路径。
        start_line: 起始行号（1-based，含）。
        end_line: 结束行号（1-based，含）。
        symbol: Python 顶层定义名，可能为 ``None``。
        body: 恒为 ``None``；contentless 索引不落正文，由检索层回源填充。
        score: ``bm25`` 分数，越小越相关。
    """

    chunk_id: str
    relpath: str
    start_line: int
    end_line: int
    symbol: str | None
    body: str | None
    score: float


class LexicalIndex:
    """封装 FTS5 ``chunks`` 表与 ``chunk_meta`` 元数据表的增删查操作。"""

    def __init__(self, db_path: Path) -> None:
        """仅记录数据库路径；连接与建表由 :meth:`open` 负责。"""
        self._db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    @classmethod
    def open(cls, db_path: Path) -> "LexicalIndex":
        """建立父目录、打开连接并确保两张表存在。"""
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        instance = cls(db_path)
        # 索引维护可在后台触发线程执行（见 IndexManager 的去抖刷新），
        # 跨线程访问由调用方 IndexManager._guard() 的 RLock 串行化。
        connection = sqlite3.connect(str(db_path), check_same_thread=False)
        connection.execute(_CREATE_TABLE_SQL)
        connection.execute(_CREATE_META_SQL)
        for statement in _CREATE_META_INDEXES_SQL:
            connection.execute(statement)
        connection.commit()
        instance._conn = connection
        logger.debug("词法索引已打开：%s", db_path)
        return instance

    def close(self) -> None:
        """关闭底层连接；重复调用是安全的。"""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "LexicalIndex":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def count(self) -> int:
        """返回当前索引中的块总数（以 FTS5 表为准）。"""
        conn = self._require_conn()
        row = conn.execute("SELECT count(*) FROM chunks").fetchone()
        return int(row[0]) if row is not None else 0

    def index_chunks(self, chunks: Sequence[Chunk]) -> None:
        """批量插入块（纯插入，不先去重）。"""
        if not chunks:
            return
        conn = self._require_conn()
        with conn:
            for chunk in chunks:
                self._store_chunk(conn, chunk.relpath, chunk)

    def reindex_file(self, relpath: str, chunks: Sequence[Chunk]) -> None:
        """在同一事务内先删除该文件的旧行，再插入新块。"""
        conn = self._require_conn()
        with conn:
            self._delete_relpath_rows(conn, relpath)
            for chunk in chunks:
                self._store_chunk(conn, relpath, chunk)

    def reindex_files(self, items: Sequence[tuple[str, Sequence[Chunk]]]) -> None:
        """在同一事务内批量重写多个文件；失败整体回滚。"""
        if not items:
            return
        conn = self._require_conn()
        with conn:
            for relpath, chunks in items:
                self._delete_relpath_rows(conn, relpath)
                for chunk in chunks:
                    self._store_chunk(conn, relpath, chunk)

    def delete_file(self, relpath: str) -> int:
        """删除某文件的全部块，返回删除的行数。"""
        conn = self._require_conn()
        with conn:
            return self._delete_relpath_rows(conn, relpath)

    def delete_chunks(self, chunk_ids: Iterable[str]) -> int:
        """按 ``chunk_id``（``ext_id``）批量删除，返回删除的行数。

        ``ext_id`` 不建索引，因此这里是低频的全表扫描路径；正确性由 ext_id
        的 BLOB 精确匹配保证。
        """
        ids = list(dict.fromkeys(chunk_ids))
        if not ids:
            return 0
        conn = self._require_conn()
        removed = 0
        with conn:
            for batch in _batched(ids, _DELETE_BATCH_SIZE):
                blobs = [_ext_id_to_blob(ext_id) for ext_id in batch]
                placeholders = ",".join("?" for _ in blobs)
                rows = conn.execute(
                    "SELECT chunk_id FROM chunk_meta WHERE ext_id IN ("
                    + placeholders
                    + ")",
                    blobs,
                ).fetchall()
                rowids = [int(row[0]) for row in rows]
                if not rowids:
                    continue
                _delete_rowids(conn, rowids)
                conn.execute(
                    "DELETE FROM chunk_meta WHERE chunk_id IN ("
                    + ",".join("?" for _ in rowids)
                    + ")",
                    rowids,
                )
                removed += len(rowids)
        return removed

    def search(self, query: str, *, limit: int = 20) -> list[LexicalHit]:
        """按 ``bm25`` 升序检索；空查询或不可用词项返回空列表。

        返回的 :class:`LexicalHit` 不含正文（``body`` 恒为 ``None``），调用方
        需按 ``(relpath, start_line, end_line)`` 回源切片。
        """
        match_expression = _build_match_expression(query)
        if match_expression is None:
            return []
        if limit < 1:
            return []

        conn = self._require_conn()
        rows = conn.execute(_SELECT_SEARCH_SQL, (match_expression, limit)).fetchall()
        return [
            LexicalHit(
                chunk_id=_blob_to_ext_id(row[1]) if row[1] is not None else str(row[0]),
                relpath=str(row[2]),
                start_line=int(row[3]),
                end_line=int(row[4]),
                symbol=row[5],
                body=None,
                score=float(row[6]),
            )
            for row in rows
        ]

    def _require_conn(self) -> sqlite3.Connection:
        """返回已打开的连接；未打开时抛出明确错误。"""
        if self._conn is None:
            raise RuntimeError(
                "LexicalIndex 尚未打开，请先调用 LexicalIndex.open(db_path)"
            )
        return self._conn

    @staticmethod
    def _store_chunk(conn: sqlite3.Connection, relpath: str, chunk: Chunk) -> None:
        """插入一条元数据并以同一 rowid 写入 FTS5 倒排（双表对齐）。"""
        cursor = conn.execute(
            _INSERT_META_SQL,
            (
                _ext_id_to_blob(chunk.chunk_id),
                relpath,
                chunk.start_line,
                chunk.end_line,
                chunk.symbol,
            ),
        )
        rowid = cursor.lastrowid
        if rowid is None:
            raise RuntimeError(f"写入 chunk_meta 未返回 rowid：{relpath}")
        conn.execute(
            _INSERT_SQL,
            (rowid, relpath, chunk.symbol, chunk.body),
        )

    @staticmethod
    def _delete_relpath_rows(conn: sqlite3.Connection, relpath: str) -> int:
        """按 relpath 先查 rowid、删 FTS5 行，再删元数据；返回删除行数。"""
        rowids = [
            int(row[0])
            for row in conn.execute(
                "SELECT chunk_id FROM chunk_meta WHERE relpath = ?", (relpath,)
            ).fetchall()
        ]
        if rowids:
            _delete_rowids(conn, rowids)
        conn.execute("DELETE FROM chunk_meta WHERE relpath = ?", (relpath,))
        return len(rowids)


def _ext_id_to_blob(ext_id: str) -> bytes:
    """把 sha1 hex 字符串还原为 20 字节原始值（块标识恒为 hex）。"""
    try:
        return bytes.fromhex(ext_id)
    except ValueError as exc:
        raise ValueError(f"非法 ext_id（应为 sha1 hex）：{ext_id!r}") from exc


def _blob_to_ext_id(value: object) -> str:
    """把 ``chunk_meta.ext_id`` 的 BLOB 还原成 hex str 融合 key。"""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return str(value)


def _delete_rowids(conn: sqlite3.Connection, rowids: Sequence[int]) -> None:
    """按 rowid 批量删除 FTS5 行（contentless 不支持按列删除）。"""
    for batch in _batched(list(rowids), _DELETE_BATCH_SIZE):
        placeholders = ",".join("?" for _ in batch)
        conn.execute(
            f"DELETE FROM chunks WHERE rowid IN ({placeholders})",
            batch,
        )


def _batched[T](items: Sequence[T], size: int) -> Iterable[list[T]]:
    """把序列按 ``size`` 分片，供批量 SQL 使用。"""
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def _build_match_expression(query: str) -> str | None:
    """把用户查询清洗为安全的 FTS5 ``MATCH`` 表达式。

    仅保留 ``\\w+`` 词项并用双引号包裹后以 ``OR`` 连接，因此 ``/``、括号、
    引号、``*`` 等语法字符不会进入表达式。没有任何词项时返回 ``None``。
    """
    if query is None:
        return None
    tokens = _TOKEN_RE.findall(query)
    if not tokens:
        return None
    return " OR ".join(f'"{token}"' for token in tokens)
