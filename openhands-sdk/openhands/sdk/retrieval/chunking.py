"""源码文件分块：Python 按 AST 符号切分，其余语言按固定窗口切分。

分块是词法索引的基本单位。一个块永远对应文件内一段连续的行，行号统一
使用 1-based、闭区间 ``[start_line, end_line]``，且 ``end_line`` 不超过文件
行数。对于 Python 文件优先用标准库 :mod:`ast` 取顶层定义的符号区间，使
``symbol`` 字段可用于精确召回；其余行按 ``window_lines`` 行窗口、
``overlap_lines`` 行重叠补齐，避免符号之间的游离代码丢失。

当单个块正文超过 ``max_chars`` 时，按行继续拆分为多个行号连续的块，
跨块之间不重叠，从而让每条 FTS 记录保持较小体积。
"""

import ast
import hashlib
import logging
from collections.abc import Iterable
from dataclasses import dataclass


logger = logging.getLogger(__name__)

DEFAULT_WINDOW_LINES = 60
DEFAULT_OVERLAP_LINES = 15
DEFAULT_MAX_CHARS = 1500

_PYTHON_SUFFIX = ".py"
_SYMBOL_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


@dataclass(frozen=True)
class Chunk:
    """文件内一个连续的行区间块。

    Attributes:
        relpath: 相对项目根的 POSIX 路径。
        start_line: 起始行号（1-based，含）。
        end_line: 结束行号（1-based，含）。
        body: 该区间内的原始文本（行之间以 ``\\n`` 连接）。
        symbol: Python 顶层定义名；非符号块或非 Python 文件为 ``None``。
        chunk_id: 由 :func:`make_chunk_id` 生成的稳定标识。
    """

    relpath: str
    start_line: int
    end_line: int
    body: str
    symbol: str | None = None
    chunk_id: str = ""


def make_chunk_id(relpath: str, start_line: int, end_line: int, body: str) -> str:
    """生成块标识：``sha1(relpath|start|end|sha1(body))`` 的十六进制摘要。

    同一路径、同一行区间、同一正文总是得到同一标识，因此增量重建时可以
    用 ``chunk_id`` 稳定地描述"某块是否发生变化"。
    """
    body_digest = hashlib.sha1(body.encode("utf-8")).hexdigest()
    raw = f"{relpath}|{start_line}|{end_line}|{body_digest}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def chunk_file(
    relpath: str,
    text: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    window_lines: int = DEFAULT_WINDOW_LINES,
    overlap_lines: int = DEFAULT_OVERLAP_LINES,
) -> list[Chunk]:
    """把单个文件切分为块列表。

    切分策略：

    1. ``relpath`` 以 ``.py`` 结尾且语法合法时，顶层
       ``FunctionDef``/``AsyncFunctionDef``/``ClassDef`` 按 ``[lineno,
       end_lineno]`` 生成带 ``symbol`` 的块（类取类名，函数取函数名）。
    2. 其余未覆盖的连续行按 ``window_lines``/``overlap_lines`` 滑窗补齐。
    3. Python 语法错误时退化为整文件滑窗，不抛异常。
    4. 任意块正文超过 ``max_chars`` 时，按行继续拆分为连续区间。
    5. 正文去空白后为空的块（纯空行/注释）会被丢弃。

    Returns:
        按 ``start_line`` 升序、无重复块（``chunk_id`` 唯一）的块列表；同一输入
        多次调用结果完全一致（``chunk_id`` 稳定）。
    """
    if window_lines < 1:
        raise ValueError(f"window_lines 必须为正整数：{window_lines}")
    if overlap_lines < 0:
        raise ValueError(f"overlap_lines 不能为负数：{overlap_lines}")
    if max_chars < 1:
        raise ValueError(f"max_chars 必须为正整数：{max_chars}")

    # splitlines 丢弃末尾换行带来的空元素，使行号与"文件行数"语义一致。
    lines = text.splitlines()
    total_lines = len(lines)
    if total_lines == 0:
        return []

    raw = _raw_spans(relpath, text, lines, total_lines, window_lines, overlap_lines)

    chunks: list[Chunk] = []
    for start, end, body, symbol in raw:
        if len(body) <= max_chars:
            chunks.append(_build_chunk(relpath, start, end, body, symbol))
            continue
        for sub_start, sub_end, sub_body in _split_by_max_chars(
            lines, start, end, max_chars
        ):
            if not sub_body.strip():
                continue
            chunks.append(_build_chunk(relpath, sub_start, sub_end, sub_body, symbol))

    chunks.sort(key=lambda chunk: chunk.start_line)
    return _drop_duplicate_starts(chunks)


def _build_chunk(
    relpath: str, start: int, end: int, body: str, symbol: str | None
) -> Chunk:
    """组装一个块并填充稳定标识。"""
    return Chunk(
        relpath=relpath,
        start_line=start,
        end_line=end,
        body=body,
        symbol=symbol,
        chunk_id=make_chunk_id(relpath, start, end, body),
    )


def _raw_spans(
    relpath: str,
    text: str,
    lines: list[str],
    total_lines: int,
    window_lines: int,
    overlap_lines: int,
) -> list[tuple[int, int, str, str | None]]:
    """返回拆分前的 ``(start, end, body, symbol)`` 列表。"""
    symbol_spans: list[tuple[int, int, str]] = []
    if relpath.endswith(_PYTHON_SUFFIX):
        symbol_spans = _python_symbol_spans(text, total_lines)

    if not symbol_spans:
        # 非 Python 文件，或 Python 语法错误：整文件按窗口切分。
        result: list[tuple[int, int, str, str | None]] = []
        for start, end in _window_ranges(1, total_lines, window_lines, overlap_lines):
            body = _join_lines(lines, start, end)
            if body.strip():
                result.append((start, end, body, None))
        return result

    result = []
    covered: set[int] = set()
    for start, end, symbol in symbol_spans:
        body = _join_lines(lines, start, end)
        covered.update(range(start, end + 1))
        if body.strip():
            result.append((start, end, body, symbol))

    # 未覆盖的连续行按窗口/重叠补齐，避免顶层定义之间的游离代码丢失。
    for gap_start, gap_end in _uncovered_ranges(total_lines, covered):
        for start, end in _window_ranges(
            gap_start, gap_end, window_lines, overlap_lines
        ):
            body = _join_lines(lines, start, end)
            if body.strip():
                result.append((start, end, body, None))
    return result


def _python_symbol_spans(text: str, total_lines: int) -> list[tuple[int, int, str]]:
    """解析 Python 顶层定义区间；语法错误时返回空列表以触发退化切分。"""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        logger.debug("Python 语法错误，退化为窗口切分")
        return []

    spans: list[tuple[int, int, str]] = []
    for node in tree.body:
        if not isinstance(node, _SYMBOL_NODES):
            continue
        end = node.end_lineno
        if end is None:
            continue
        # AST 行号理论上不会越界，仍做一次防御性裁剪。
        start = max(1, node.lineno)
        end = min(end, total_lines)
        if start > end:
            continue
        spans.append((start, end, node.name))
    return spans


def _window_ranges(
    first: int, last: int, window_lines: int, overlap_lines: int
) -> Iterable[tuple[int, int]]:
    """在 ``[first, last]`` 上生成滑窗区间，步长为窗口减重叠。"""
    step = window_lines - overlap_lines
    if step <= 0:
        # 重叠不小于窗口会让窗口原地踏步，退化为不重叠切分。
        step = window_lines
    cursor = first
    while cursor <= last:
        end = min(cursor + window_lines - 1, last)
        yield cursor, end
        if end >= last:
            break
        cursor += step


def _uncovered_ranges(total_lines: int, covered: set[int]) -> list[tuple[int, int]]:
    """返回 ``1..total_lines`` 中未被覆盖的连续行区间。"""
    ranges: list[tuple[int, int]] = []
    start: int | None = None
    for line_no in range(1, total_lines + 1):
        if line_no in covered:
            if start is not None:
                ranges.append((start, line_no - 1))
                start = None
        elif start is None:
            start = line_no
    if start is not None:
        ranges.append((start, total_lines))
    return ranges


def _split_by_max_chars(
    lines: list[str], start: int, end: int, max_chars: int
) -> list[tuple[int, int, str]]:
    """把 ``[start, end]`` 按行拆成若干正文不超过 ``max_chars`` 的连续区间。

    单行本身超过 ``max_chars`` 时（minified 产物、lockfile 等），按 ``max_chars``
    字符窗口硬切分为多个共享同一行号的块；不产生超限正文。
    """
    pieces: list[tuple[int, int, str]] = []
    buffer: list[str] = []
    buffer_start = start
    buffer_len = 0

    for line_no in range(start, end + 1):
        line = lines[line_no - 1]
        addition = len(line) if not buffer else len(line) + 1
        if buffer and buffer_len + addition > max_chars:
            pieces.append((buffer_start, line_no - 1, "\n".join(buffer)))
            buffer = []
            buffer_start = line_no
            buffer_len = 0
            addition = len(line)
        if len(line) > max_chars:
            for window_start in range(0, len(line), max_chars):
                pieces.append(
                    (line_no, line_no, line[window_start : window_start + max_chars])
                )
            buffer_start = line_no + 1
            buffer_len = 0
            continue
        buffer.append(line)
        buffer_len += addition

    if buffer:
        pieces.append((buffer_start, end, "\n".join(buffer)))
    return pieces


def _join_lines(lines: list[str], start: int, end: int) -> str:
    """取 ``[start, end]``（1-based 闭区间）的文本，行间用 ``\\n`` 连接。"""
    return "\n".join(lines[start - 1 : end])


def _drop_duplicate_starts(chunks: list[Chunk]) -> list[Chunk]:
    """按 ``chunk_id`` 去重，同一文件内不出现重复块。

    超长单行硬切分出的多个窗口共享同一 ``start_line``，内容互不相同，
    不属于重复，必须全部保留。
    """
    result: list[Chunk] = []
    seen: set[str] = set()
    for chunk in chunks:
        if chunk.chunk_id in seen:
            continue
        seen.add(chunk.chunk_id)
        result.append(chunk)
    return result
