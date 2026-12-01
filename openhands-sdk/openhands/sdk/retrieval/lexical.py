"""基于 SQLite FTS5 的词法索引：建表、批量写读与按文件增量维护。

索引以 ``chunk_id`` 为主键语义（FTS5 无显式主键，故由调用方保证块标识
唯一），``relpath`` 用于按文件做增量更新。所有写操作都在单事务内完成，
异常时自动回滚，避免留下半截状态。

``search`` 采用 FTS5 的 ``bm25()`` 打分，分数越小越相关，结果按分数升序
返回。用户查询会被保守地清洗为若干安全词项，避免 ``/``、括号、引号等
FTS 语法字符导致 ``MATCH`` 报错。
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
    "chunk_id UNINDEXED, "
    "relpath UNINDEXED, "
    "start_line UNINDEXED, "
    "end_line UNINDEXED, "
    "symbol, "
    "body, "
    "tokenize='unicode61'"
    ")"
)

_INSERT_SQL = (
    "INSERT INTO chunks "
    "(chunk_id, relpath, start_line, end_line, symbol, body) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)

_SELECT_COLUMNS = "chunk_id, relpath, start_line, end_line, symbol, body, bm25(chunks)"

# 只保留"词字符"（含中文、字母、数字、下划线），剔除 FTS5 语法字符。
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class LexicalHit:
    """一次词法检索命中。

    Attributes:
        chunk_id: 块的稳定标识。
        relpath: 相对项目根的 POSIX 路径。
        start_line: 起始行号（1-based，含）。
        end_line: 结束行号（1-based，含）。
        symbol: Python 顶层定义名，可能为 ``None``。
        body: 命中块的正文。
        score: ``bm25`` 分数，越小越相关。
    """

    chunk_id: str
    relpath: str
    start_line: int
    end_line: int
    symbol: str | None
    body: str
    score: float


class LexicalIndex:
    """封装一张 FTS5 ``chunks`` 表的生命周期与增删查操作。"""

    def __init__(self, db_path: Path) -> None:
        """仅记录数据库路径；连接与建表由 :meth:`open` 负责。"""
        self._db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    @classmethod
    def open(cls, db_path: Path) -> "LexicalIndex":
        """建立父目录、打开连接并确保 FTS5 表存在。"""
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        instance = cls(db_path)
        # 索引维护可在后台触发线程执行（见 IndexManager 的去抖刷新），
        # 跨线程访问由调用方 IndexManager._guard() 的 RLock 串行化。
        connection = sqlite3.connect(str(db_path), check_same_thread=False)
        connection.execute(_CREATE_TABLE_SQL)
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
        """返回当前索引中的块总数。"""
        conn = self._require_conn()
        row = conn.execute("SELECT count(*) FROM chunks").fetchone()
        return int(row[0]) if row is not None else 0

    def index_chunks(self, chunks: Sequence[Chunk]) -> None:
        """批量插入块（纯插入，不先去重）。"""
        if not chunks:
            return
        conn = self._require_conn()
        with conn:
            conn.executemany(_INSERT_SQL, [self._row(chunk) for chunk in chunks])

    def reindex_file(self, relpath: str, chunks: Sequence[Chunk]) -> None:
        """在同一事务内先删除该文件的旧行，再插入新块。"""
        conn = self._require_conn()
        with conn:
            conn.execute("DELETE FROM chunks WHERE relpath = ?", (relpath,))
            if chunks:
                conn.executemany(_INSERT_SQL, [self._row(chunk) for chunk in chunks])

    def reindex_files(self, items: Sequence[tuple[str, Sequence[Chunk]]]) -> None:
        """在同一事务内批量重写多个文件；失败整体回滚。"""
        if not items:
            return
        conn = self._require_conn()
        with conn:
            for relpath, chunks in items:
                conn.execute("DELETE FROM chunks WHERE relpath = ?", (relpath,))
                if chunks:
                    conn.executemany(
                        _INSERT_SQL, [self._row(chunk) for chunk in chunks]
                    )

    def delete_file(self, relpath: str) -> int:
        """删除某文件的全部块，返回删除行数。"""
        conn = self._require_conn()
        with conn:
            cursor = conn.execute("DELETE FROM chunks WHERE relpath = ?", (relpath,))
        return int(cursor.rowcount)

    def delete_chunks(self, chunk_ids: Iterable[str]) -> int:
        """按 ``chunk_id`` 批量删除，返回删除行数。"""
        ids = list(chunk_ids)
        if not ids:
            return 0
        conn = self._require_conn()
        placeholders = ",".join("?" for _ in ids)
        sql = f"DELETE FROM chunks WHERE chunk_id IN ({placeholders})"
        with conn:
            cursor = conn.execute(sql, ids)
        return int(cursor.rowcount)

    def search(self, query: str, *, limit: int = 20) -> list[LexicalHit]:
        """按 ``bm25`` 升序检索；空查询或不可用词项返回空列表。"""
        match_expression = _build_match_expression(query)
        if match_expression is None:
            return []
        if limit < 1:
            return []

        conn = self._require_conn()
        sql = (
            f"SELECT {_SELECT_COLUMNS} FROM chunks "
            "WHERE chunks MATCH ? ORDER BY bm25(chunks) LIMIT ?"
        )
        rows = conn.execute(sql, (match_expression, limit)).fetchall()
        return [
            LexicalHit(
                chunk_id=row[0],
                relpath=row[1],
                start_line=int(row[2]),
                end_line=int(row[3]),
                symbol=row[4],
                body=row[5],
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
    def _row(chunk: Chunk) -> tuple[str, str, int, int, str | None, str]:
        """把 :class:`Chunk` 映射为插入语句的参数元组。"""
        return (
            chunk.chunk_id,
            chunk.relpath,
            chunk.start_line,
            chunk.end_line,
            chunk.symbol,
            chunk.body,
        )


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
