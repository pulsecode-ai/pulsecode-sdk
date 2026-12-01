"""T11 FTS5 词法索引与 T12 增量接入接口的单元测试。"""

import sqlite3
from pathlib import Path

from openhands.sdk.retrieval.chunking import Chunk, make_chunk_id
from openhands.sdk.retrieval.lexical import LexicalHit, LexicalIndex


def _chunk(
    relpath: str, start_line: int, body: str, symbol: str | None = None
) -> Chunk:
    """按正文行数推断 end_line 并填充稳定标识，构造测试用块。"""
    end_line = start_line + body.count("\n")
    return Chunk(
        relpath=relpath,
        start_line=start_line,
        end_line=end_line,
        body=body,
        symbol=symbol,
        chunk_id=make_chunk_id(relpath, start_line, end_line, body),
    )


def _index(tmp_path: Path) -> LexicalIndex:
    """在临时子目录中打开索引，顺带验证父目录会被创建。"""
    return LexicalIndex.open(tmp_path / "nested" / "lexical.sqlite")


def test_search_hits_and_bm25_order(tmp_path: Path) -> None:
    """插入 3 个块后 search 命中，且按 bm25 升序（越相关越靠前）。"""
    rich = _chunk("a.py", 1, "alpha alpha alpha beta")
    sparse = _chunk("a.py", 10, "alpha gamma")
    unrelated = _chunk("b.py", 1, "beta delta")

    with _index(tmp_path) as index:
        index.index_chunks([rich, sparse, unrelated])
        assert index.count() == 3

        hits = index.search("alpha")

        assert len(hits) == 2
        assert all(isinstance(hit, LexicalHit) for hit in hits)
        # 词频更高的块应排在前面（bm25 分数更小）。
        assert hits[0].chunk_id == rich.chunk_id
        assert hits[0].score <= hits[1].score
        assert hits[0].start_line == 1
        # contentless 不落正文，命中需由检索层回源填充。
        assert hits[0].body is None


def test_reindex_file_is_idempotent(tmp_path: Path) -> None:
    """同一文件重复 reindex_file 不产生重复行。"""
    first = [_chunk("a.py", 1, "alpha one"), _chunk("a.py", 5, "alpha two")]

    with _index(tmp_path) as index:
        index.reindex_file("a.py", first)
        assert index.count() == 2
        index.reindex_file("a.py", first)
        assert index.count() == 2

        expanded = [
            _chunk("a.py", 1, "alpha one"),
            _chunk("a.py", 5, "alpha two"),
            _chunk("a.py", 9, "alpha three"),
        ]
        index.reindex_file("a.py", expanded)
        assert index.count() == 3
        assert len(index.search("alpha", limit=10)) == 3


def test_delete_file_removes_hits(tmp_path: Path) -> None:
    """delete_file 后该文件的块不再被检索命中。"""
    a_chunk = _chunk("a.py", 1, "needle alpha")
    b_chunk = _chunk("b.py", 1, "needle beta")

    with _index(tmp_path) as index:
        index.index_chunks([a_chunk, b_chunk])
        assert len(index.search("needle")) == 2

        removed = index.delete_file("a.py")

        assert removed == 1
        assert index.count() == 1
        hits = index.search("needle")
        assert [hit.relpath for hit in hits] == ["b.py"]

        # delete_chunks 同样生效，空输入返回 0。
        assert index.delete_chunks([b_chunk.chunk_id]) == 1
        assert index.search("needle") == []
        assert index.delete_chunks([]) == 0


def test_empty_query_returns_empty_list(tmp_path: Path) -> None:
    """空查询或纯空白查询返回空列表，不抛异常。"""
    with _index(tmp_path) as index:
        index.index_chunks([_chunk("a.py", 1, "alpha beta")])
        assert index.search("") == []
        assert index.search("   ") == []
        assert index.search("\t\n") == []


def test_mixed_cjk_and_symbol_query_does_not_raise(tmp_path: Path) -> None:
    """中文与 FTS 语法字符混合的查询不报错，且返回列表。"""
    with _index(tmp_path) as index:
        index.index_chunks(
            [_chunk("cn.py", 1, "这是 中文 分块 测试 包含符号 括号 内容")]
        )
        result = index.search("中文/符号混合('")
        assert isinstance(result, list)


def test_reopen_persists_index(tmp_path: Path) -> None:
    """关闭后重新打开同一数据库，已写入的块仍在。"""
    db_path = tmp_path / "nested" / "lexical.sqlite"
    with LexicalIndex.open(db_path) as index:
        index.index_chunks([_chunk("a.py", 1, "persist alpha")])

    reopened = LexicalIndex.open(db_path)
    try:
        assert reopened.count() == 1
        assert len(reopened.search("alpha")) == 1
    finally:
        reopened.close()


def test_contentless_table_does_not_store_body(tmp_path: Path) -> None:
    """contentless 表里 SELECT body 恒为 NULL，正文不落盘。"""
    db_path = tmp_path / "nested" / "lexical.sqlite"
    with LexicalIndex.open(db_path) as index:
        index.index_chunks([_chunk("a.py", 1, "durable body needle")])

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT body FROM chunks").fetchall()
    finally:
        conn.close()
    assert rows == [(None,)]


def test_chunk_meta_rowid_aligns_with_fts_rowid(tmp_path: Path) -> None:
    """chunk_meta.chunk_id 与 FTS5 rowid 一一对应，ext_id 保留原块标识。"""
    db_path = tmp_path / "nested" / "lexical.sqlite"
    first = _chunk("a.py", 1, "alpha one")
    second = _chunk("a.py", 5, "alpha two")
    with LexicalIndex.open(db_path) as index:
        index.reindex_file("a.py", [first, second])

    conn = sqlite3.connect(str(db_path))
    try:
        meta = dict(conn.execute("SELECT chunk_id, ext_id FROM chunk_meta"))
        fts_rowids = {int(row[0]) for row in conn.execute("SELECT rowid FROM chunks")}
        assert set(meta) == fts_rowids
        # ext_id 以 20 字节 sha1 原值存 BLOB，读取时再还原为 hex str。
        assert all(
            isinstance(blob, bytes) and len(blob) == 20 for blob in meta.values()
        )
        assert {bytes(blob).hex() for blob in meta.values()} == {
            first.chunk_id,
            second.chunk_id,
        }
    finally:
        conn.close()


def test_delete_file_removes_meta_and_fts_by_relpath(tmp_path: Path) -> None:
    """按 relpath 删除时双表同步清理，且不影响其它文件。"""
    db_path = tmp_path / "nested" / "lexical.sqlite"
    a1 = _chunk("a.py", 1, "needle alpha one")
    a2 = _chunk("a.py", 7, "needle alpha two")
    b1 = _chunk("b.py", 1, "needle beta")
    with LexicalIndex.open(db_path) as index:
        index.reindex_file("a.py", [a1, a2])
        index.reindex_file("b.py", [b1])

        removed = index.delete_file("a.py")

        assert removed == 2
        assert index.count() == 1
        assert [hit.relpath for hit in index.search("needle")] == ["b.py"]

    conn = sqlite3.connect(str(db_path))
    try:
        remaining = [row[0] for row in conn.execute("SELECT relpath FROM chunk_meta")]
        assert remaining == ["b.py"]
        assert conn.execute("SELECT count(*) FROM chunks").fetchone() == (1,)
    finally:
        conn.close()
