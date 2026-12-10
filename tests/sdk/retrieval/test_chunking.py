"""T10 分块器的单元测试。"""

from openhands.sdk.retrieval.chunking import (
    DEFAULT_MAX_CHARS,
    Chunk,
    chunk_file,
    make_chunk_id,
)


def test_python_symbol_chunking_line_numbers() -> None:
    """Python 顶层函数/类按 AST 行号生成符号块。"""
    source = "\n".join(
        [
            "import os",  # 1
            "",  # 2
            "def foo():",  # 3
            "    return 1",  # 4
            "",  # 5
            "class Bar:",  # 6
            "    x = 1",  # 7
            "    def method(self):",  # 8
            "        return 2",  # 9
        ]
    )

    chunks = chunk_file("pkg/mod.py", source)

    by_start = {chunk.start_line: chunk for chunk in chunks}
    assert by_start[3].symbol == "foo"
    assert (by_start[3].start_line, by_start[3].end_line) == (3, 4)
    assert by_start[6].symbol == "Bar"
    assert (by_start[6].start_line, by_start[6].end_line) == (6, 9)

    # 未覆盖的 import 行被窗口补齐，纯空行块被跳过。
    assert by_start[1].symbol is None
    assert (by_start[1].start_line, by_start[1].end_line) == (1, 2)

    # 行号升序、无重复块，且 chunk_id 与公式一致。
    starts = [chunk.start_line for chunk in chunks]
    assert starts == sorted(starts)
    assert len(starts) == len(set(starts))
    for chunk in chunks:
        assert chunk.chunk_id == make_chunk_id(
            chunk.relpath, chunk.start_line, chunk.end_line, chunk.body
        )


def test_long_function_split_by_max_chars() -> None:
    """长函数按 max_chars 拆成多个行号连续、无重叠的块。"""
    body_lines = [f"    value_{index} = {index}" for index in range(40)]
    source = "\n".join(["def big():", *body_lines])
    total_lines = len(source.splitlines())

    chunks = chunk_file("pkg/big.py", source, max_chars=120)

    assert len(chunks) > 1
    assert all(chunk.symbol == "big" for chunk in chunks)
    assert all(chunk.chunk_id for chunk in chunks)
    assert chunks[0].start_line == 1
    assert chunks[-1].end_line == total_lines
    for chunk in chunks:
        assert len(chunk.body) <= 120
    for previous, current in zip(chunks, chunks[1:]):
        # 拆块不重叠且行号连续。
        assert current.start_line == previous.end_line + 1


def test_syntax_error_degrades_to_window_chunks() -> None:
    """Python 语法错误时退化为窗口切分且不抛异常。"""
    source = "\n".join(
        ["def broken(:", *[f"line {index} = {index}" for index in range(1, 100)]]
    )
    total_lines = len(source.splitlines())

    chunks = chunk_file("pkg/broken.py", source, window_lines=20, overlap_lines=5)

    assert chunks
    assert all(chunk.symbol is None for chunk in chunks)
    for chunk in chunks:
        assert 1 <= chunk.start_line <= chunk.end_line <= total_lines
    starts = [chunk.start_line for chunk in chunks]
    assert starts == sorted(starts)
    assert len(starts) == len(set(starts))


def test_non_python_window_and_stable_chunk_id() -> None:
    """非 Python 文件按 60/15 窗口切分，且 chunk_id 稳定。"""
    source = "\n".join(f"row {index}" for index in range(1, 101))

    chunks = chunk_file("docs/notes.txt", source)

    assert [(chunk.start_line, chunk.end_line) for chunk in chunks] == [
        (1, 60),
        (46, 100),
    ]
    assert all(chunk.symbol is None for chunk in chunks)

    # 同一输入两次切分得到完全相同的 chunk_id 序列。
    again = chunk_file("docs/notes.txt", source)
    assert [chunk.chunk_id for chunk in chunks] == [chunk.chunk_id for chunk in again]

    # 自定义参数与空文件边界。
    assert chunk_file("empty.txt", "") == []
    chunk = chunks[0]
    assert isinstance(chunk, Chunk)
    assert chunk.chunk_id == make_chunk_id("docs/notes.txt", 1, 60, chunk.body)
    # DEFAULT_MAX_CHARS 只是默认参数，未超出时不触发额外拆块。
    assert DEFAULT_MAX_CHARS > 0


def test_single_overlong_line_hard_split() -> None:
    """超长单行（minified 产物、lockfile）按 max_chars 硬切分，不产生超限块。"""
    line = "".join(f"{i:04d}" + "y" * 146 for i in range(32)) + "z" * 8
    source = line + '\nprint("ok")\n'
    chunks = chunk_file("pkg/bundle.min.js", source, max_chars=1500)

    assert all(len(c.body) <= 1500 for c in chunks)
    line1 = [c for c in chunks if c.start_line == 1]
    assert len(line1) == 4
    assert all(c.end_line == 1 for c in line1)
    joined = "".join(c.body for c in line1)
    assert joined == line
    assert len(line1[0].body) == 1500
    assert len({c.chunk_id for c in line1}) == 4
