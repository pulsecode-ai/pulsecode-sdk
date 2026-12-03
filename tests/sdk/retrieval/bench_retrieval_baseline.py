"""T26 性能基线：原生 grep/glob 对照三索引融合检索（IndexManager.search）。

在临时目录合成至少 5000 个 ``.py`` 文件（含 import 依赖链、跨文件符号引用与
重复符号），随后测量：

- 首次建索引耗时，以及实际启用的检索通道；
- 单文件增量更新耗时；
- 固定 24 条查询 × 多次重复的检索 P50/P95，原生全盘扫描 vs 融合；
- ``.pulsecode/index`` 体积与源码体积的比值。

原生基线与 SDK 在无 ``rg`` 时的行为对齐：``os.walk`` 枚举 ``.py`` 后逐文件
做子串扫描（等价于 grep 的 Python 回退），不建任何索引。

复跑（默认 5000 文件、12 次重复）：

    uv run --frozen python tests/sdk/retrieval/bench_retrieval_baseline.py

可选参数：

    --files 5000     合成文件数（正式基线需 >= 5000；更小值仅用于冒烟验证）
    --reps 12        每条查询重复次数
    --top-k 10       融合检索返回上限
    --root <dir>     复用已有仓库目录而不是新建临时目录
    --keep           结束后保留临时仓库，便于复查
    --out <json>     额外写出完整指标 JSON

本脚本离线运行，不注入 Embedder，也不联网；向量通道若因缺少
``SILICONFLOW_API_KEY`` / ``chromadb`` 不可用，会在输出中明确标注为
“两路（词法+图）”，绝不编造向量路数据。
"""

import argparse
import importlib.util
import json
import math
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from openhands.sdk.retrieval.manager import IndexManager
from openhands.sdk.retrieval.vector import LLMEmbedder


DEFAULT_FILES = 5000
DEFAULT_REPS = 12
DEFAULT_TOP_K = 10
WARMUP = 1

_SKIP_DIRS = frozenset({".git", ".pulsecode", "__pycache__", ".venv", "node_modules"})
# 前 1200 个模块构成 import 依赖链；其余模块只保留重复符号，控制图规模。
_CHAIN_LENGTH = 1200
_UNIQUE_SYMBOLS = (7, 421, 1111, 2048, 3999)
_SHARED_FUNCTIONS = ("sharedparseneedle", "commonhelper", "helperutility")
_STRING_VALUES = (42, 1234, 2500)
_MARKER_VALUES = (500, 4000)
_IMPORT_TARGETS = (101, 700, 900, 1100, 1199)
_COMMON_TOKENS = (
    "packageindex",
    "toolkitapi",
    "queryneedle",
    "searchneedle",
    "importneedle",
    "cachehelper",
)


def _module_source(index: int) -> str:
    """生成单个合成模块。

    前面 ``_CHAIN_LENGTH`` 个模块通过 ``index // 2`` 串成依赖链（后向引用，
    保证解析时目标已存在）；全部模块都在文档字符串里重复同一组符号，使

    词法通道同时覆盖唯一符号与高频共享词。每个模块只定义一个顶层类，
    从而把图的节点/边规模压在基准可接受的范围内。合成仓库只含仓内可解析
    的 import，不含 ``import os`` 之类无法解析的悬空引用（否则会触发图
    ``_retry_unresolved`` 的平方级重试，属另一条性能缺陷，单独上报）。
    """
    lines = [
        f'"""Module mod{index:04d}.',
        f"Unique tokens: symbolxyz{index:04d} magicvalue{index:04d} "
        f"markertext{index:04d}.",
        "Shared tokens: sharedparseneedle helperutility commonhelper "
        "packageindex toolkitapi queryneedle searchneedle importneedle cachehelper.",
        '"""',
    ]
    if 0 < index < _CHAIN_LENGTH:
        prev = index // 2
        lines.append(f"from pkg.mod{prev:04d} import symbolxyz{prev:04d}")
    lines += [
        "",
        f"def symbolxyz{index:04d}():",
        f'    return "magicvalue{index:04d}"',
        "",
        f"class WidgetClass{index:04d}:",
        f'    markertext = "markertext{index:04d}"',
        "",
        "    def sharedparseneedle(self, value):",
        "        return helperutility + commonhelper + packageindex + toolkitapi",
        "",
    ]
    return "\n".join(lines)


def _registry_source(targets: tuple[int, ...]) -> str:
    """汇总若干跨文件导入，使远离导入链的模块名也能被检索到。"""
    lines = ['"""Import registry for cross-file queries."""']
    for target in targets:
        lines.append(f"from pkg.mod{target:04d} import symbolxyz{target:04d}")
    lines += ["", "def registry_symbol():", "    return packageindex", ""]
    return "\n".join(lines)


def _generate_repo(root: Path, total: int) -> None:
    """在 ``root`` 下合成 ``total`` 个模块并 ``git init``（无需提交）。"""
    package = root / "src" / "pkg"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text('"""Synthetic package."""\n', encoding="utf-8")
    for index in range(total):
        (package / f"mod{index:04d}.py").write_text(
            _module_source(index), encoding="utf-8"
        )
    (package / "registry.py").write_text(
        _registry_source(_IMPORT_TARGETS), encoding="utf-8"
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    # 与测试夹具一致：把索引目录和 .gitignore 自身排除出候选文件。
    (root / ".git" / "info" / "exclude").write_text(
        "/.gitignore\n/.pulsecode/\n", encoding="utf-8"
    )


def _build_queries() -> list[tuple[str, str]]:
    """固定 24 条查询：符号名、函数名、字符串、跨文件 import 与高频词。"""
    queries: list[tuple[str, str]] = []
    queries += [("symbol", f"symbolxyz{index:04d}") for index in _UNIQUE_SYMBOLS]
    queries += [("function", name) for name in _SHARED_FUNCTIONS]
    queries += [("string", f"magicvalue{index:04d}") for index in _STRING_VALUES]
    queries += [("string", f"markertext{index:04d}") for index in _MARKER_VALUES]
    queries += [("import", f"mod{index:04d}") for index in _IMPORT_TARGETS]
    queries += [("common", name) for name in _COMMON_TOKENS]
    return queries


def _iter_py_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in _SKIP_DIRS]
        for name in filenames:
            if name.endswith(".py"):
                yield Path(dirpath) / name


def _native_grep(root: Path, needle: str) -> int:
    """无索引全盘扫描：逐文件读入后做子串匹配，返回命中文件数。"""
    matches = 0
    for path in _iter_py_files(root):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if needle in text:
            matches += 1
    return matches


def _native_glob(root: Path) -> int:
    return sum(1 for _ in _iter_py_files(root))


def _percentile(values: list[float], percentile: float) -> float:
    """线性插值分位数；空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (percentile / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[int(rank)]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _timed(callable_, reps: int) -> list[float]:
    """先预热一次再计时 ``reps`` 次，返回每次耗时（毫秒）。"""
    for _ in range(WARMUP):
        callable_()
    durations: list[float] = []
    for _ in range(reps):
        started = time.perf_counter()
        callable_()
        durations.append((time.perf_counter() - started) * 1000.0)
    return durations


def _source_bytes(root: Path) -> int:
    total = 0
    for path in _iter_py_files(root):
        try:
            total += path.stat().st_size
        except OSError:
            continue
    return total


def _directory_bytes(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for path in root.rglob("*"):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def _vector_channel_note() -> list[str]:
    """说明向量通道为何未纳入基线（只读探测，不安装、不联网）。"""
    notes: list[str] = []
    chroma_installed = importlib.util.find_spec("chromadb") is not None
    key_present = bool(os.environ.get("SILICONFLOW_API_KEY"))
    if not chroma_installed:
        notes.append("chromadb 未安装（auto 后端回退为内存实现）")
    if not key_present:
        notes.append("SILICONFLOW_API_KEY 未配置（NullEmbedder，不产生向量）")
    notes.append("基准脚本离线运行，未注入远程 Embedder")
    return notes


def _print_report(metrics: dict[str, object]) -> None:
    search = metrics["search"]
    index = metrics["index"]
    assert isinstance(search, dict)
    assert isinstance(index, dict)

    print("\n## T26 检索性能（原生 vs 融合）\n")
    print("| 指标 | 原生 grep（全盘扫描） | 三索引融合 | Δ(融合-原生) |")
    print("|---|---|---|---|")
    for label in ("p50", "p95"):
        native = float(search[f"native_{label}_ms"])
        fused = float(search[f"fused_{label}_ms"])
        print(
            f"| 检索 {label.upper()} (ms) | {native:.2f} | {fused:.2f} "
            f"| {fused - native:+.2f} |"
        )
    print(
        f"| 命中文件数（首条查询） | {search['native_first_hits']} "
        f"| {search['fused_first_hits']} | — |"
    )
    print(f"| 原生 glob 枚举 (ms) | {search['native_glob_ms']:.2f} | — | — |")

    print("\n## T26 索引指标\n")
    print("| 指标 | 实测 | 目标 | 结论 |")
    print("|---|---|---|---|")
    build_ms = float(index["build_ms"])
    index_p50 = float(index["incremental_p50_ms"])
    index_p95 = float(index["incremental_p95_ms"])
    ratio = float(index["size_ratio"])
    fused_p95 = float(search["fused_p95_ms"])
    print(f"| 首次建索引 (ms) | {build_ms:.0f} | — | — |")
    print(
        f"| 增量 1 文件 P50/P95 (ms) | {index_p50:.0f} / {index_p95:.0f} "
        f"| ≤ 500 | {'达标' if index_p95 <= 500 else '不达标'} |"
    )
    print(
        f"| 索引体积比 | {ratio:.2f}x | ≤ 2.5x "
        f"| {'达标' if ratio <= 2.5 else '不达标'} |"
    )
    print(
        f"| 检索 P95 (ms) | {fused_p95:.2f} | ≤ 2000 "
        f"| {'达标' if fused_p95 <= 2000 else '不达标'} |"
    )

    print("\n通道状态：")
    print(f"- files_indexed: {index['files_indexed']}")
    print(f"- channels: {index['channels']}")
    print(f"- 实际启用通道: {metrics['channels_enabled']}")
    for note in metrics["vector_notes"]:
        print(f"- 向量路未纳入根因: {note}")


def _run(args: argparse.Namespace) -> dict[str, object]:
    if args.files < DEFAULT_FILES:
        # 小规模运行只用于冒烟验证脚本可跑通；正式基线结论必须用默认 5000。
        print(
            f"警告：--files={args.files} < {DEFAULT_FILES}，"
            "结果仅用于冒烟验证，不能作为 T26 正式基线数据"
        )

    owned = args.root is None
    root = (
        Path(tempfile.mkdtemp(prefix="pulsecode-t26-")).resolve()
        if owned
        else Path(args.root).resolve()
    )

    try:
        if not root.exists():
            root.mkdir(parents=True)
        if not (root / "src" / "pkg").exists():
            print(f"合成 {args.files} 个 .py 文件到：{root}")
            _generate_repo(root, args.files)
        else:
            print(f"复用已有仓库：{root}")

        manager_open_started = time.perf_counter()
        if args.live:
            manager = IndexManager.open(
                root, embedder=LLMEmbedder(), vector_backend="chroma"
            )
            print("三路真实模式：LLMEmbedder(bge-m3) + chroma（不降级）")
        else:
            manager = IndexManager.open(root, vector_backend="auto")
        open_ms = (time.perf_counter() - manager_open_started) * 1000.0
        try:
            build_started = time.perf_counter()
            status = manager.ensure()
            build_ms = (time.perf_counter() - build_started) * 1000.0

            channels = status.channels
            enabled = [
                name
                for name in ("lexical", "graph", "vector")
                if channels.get(name) == "ok"
            ]

            queries = _build_queries()
            fused_durations: list[float] = []
            native_durations: list[float] = []
            first_native_hits = 0
            first_fused_hits = 0

            for position, (_, query) in enumerate(queries):
                native = _timed(lambda q=query: _native_grep(root, q), args.reps)
                fused = _timed(
                    lambda q=query: manager.search(q, top_k=args.top_k), args.reps
                )
                native_hits = _native_grep(root, query)
                fused_hits = len(manager.search(query, top_k=args.top_k).results)
                if position == 0:
                    first_native_hits = native_hits
                    first_fused_hits = fused_hits
                if native_hits == 0 or fused_hits == 0:
                    print(f"警告：查询 {query!r} 未命中（native={native_hits}）")
                native_durations += native
                fused_durations += fused

            glob_ms = _timed(lambda: _native_glob(root), args.reps)
            glob_p50 = _percentile(glob_ms, 50)

            # 增量：逐次追加内容改变文件大小，确保走 MODIFY 而非 TOUCH。
            target_rel = "src/pkg/mod0123.py"
            target = root / target_rel
            incremental: list[float] = []
            for rep in range(5):
                content = target.read_text(encoding="utf-8")
                target.write_text(
                    f'{content}\nCHANGED_MARKER_{rep} = "changedneedle"\n',
                    encoding="utf-8",
                )
                started = time.perf_counter()
                result = manager.update(changed_paths=[target_rel])
                incremental.append((time.perf_counter() - started) * 1000.0)
                if result.modified != 1:
                    raise SystemExit(
                        f"增量更新异常：期望 modified=1，实际 {result.modified}"
                    )

            source_bytes = _source_bytes(root)
            index_bytes = _directory_bytes(root / ".pulsecode" / "index")
            ratio = index_bytes / source_bytes if source_bytes else 0.0

            metrics: dict[str, object] = {
                "repo": str(root),
                "files_requested": args.files,
                "reps": args.reps,
                "top_k": args.top_k,
                "channels_enabled": "+".join(enabled) if enabled else "none",
                "vector_notes": _vector_channel_note(),
                "index": {
                    "open_ms": round(open_ms, 2),
                    "build_ms": round(build_ms, 2),
                    "files_indexed": status.files_indexed,
                    "files_total": status.files_total,
                    "channels": channels,
                    "incremental_p50_ms": round(_percentile(incremental, 50), 2),
                    "incremental_p95_ms": round(_percentile(incremental, 95), 2),
                    "incremental_max_ms": round(max(incremental), 2),
                    "source_bytes": source_bytes,
                    "index_bytes": index_bytes,
                    "size_ratio": round(ratio, 3),
                },
                "search": {
                    "query_count": len(queries),
                    "native_p50_ms": round(_percentile(native_durations, 50), 2),
                    "native_p95_ms": round(_percentile(native_durations, 95), 2),
                    "fused_p50_ms": round(_percentile(fused_durations, 50), 2),
                    "fused_p95_ms": round(_percentile(fused_durations, 95), 2),
                    "native_first_hits": first_native_hits,
                    "fused_first_hits": first_fused_hits,
                    "native_glob_ms": round(glob_p50, 2),
                },
            }
            return metrics
        finally:
            manager.close()
    finally:
        if owned and not args.keep:
            shutil.rmtree(root, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=DEFAULT_FILES)
    parser.add_argument("--reps", type=int, default=DEFAULT_REPS)
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--root", type=Path, default=None)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument(
        "--live",
        action="store_true",
        help="用真实 LLMEmbedder(bge-m3)+chroma 跑三路（不降级）",
    )
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    metrics = _run(args)
    _print_report(metrics)

    if args.out is not None:
        args.out.write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"\n完整指标已写入：{args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
