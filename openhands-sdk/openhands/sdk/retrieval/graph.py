"""依赖图与影响域查询。

纯标准库实现的文件级/符号级有向图。节点为文件（``src/a.py``）与顶层符号
（``src/a.py::foo``），边分两类：

- ``imports``：文件引用被导入的模块或符号（符号能被解析到时指向符号节点，
  否则指向文件节点）；
- ``defines``：文件定义顶层函数/类。

邻接表用 ``dict`` 维护并额外保留反向表，不使用第三方图库；序列化只落盘
``{"nodes", "edges"}``，反向表由 ``edges`` 派生，``from_dict`` 用二者重建，
因此往返等价且不重复存储反向邻接。
"""

import ast
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast


Kind = Literal["file", "symbol"]
EdgeType = Literal["imports", "defines"]
Direction = Literal["up", "down"]

_JS_IMPORT_RE = re.compile(
    r"""
    \bimport\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]
    | \brequire\s*\(\s*['"]([^'"]+)['"]\s*\)
    | ^\s*#\s*include\s+['"]([^'"]+)['"]
    """,
    re.MULTILINE | re.VERBOSE,
)

_JS_EXTENSIONS: tuple[str, ...] = (
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".vue",
)


@dataclass(frozen=True)
class GraphNode:
    """图节点。``node_id`` 对文件是 ``relpath``，对符号是 ``relpath::qualname``。"""

    node_id: str
    kind: Kind
    relpath: str
    line: int | None = None


@dataclass(frozen=True)
class GraphEdge:
    """有向边。``source``/``target`` 都是节点 id。"""

    source: str
    target: str
    edge_type: EdgeType


@dataclass(frozen=True)
class ImpactItem:
    """影响域中的一项。``needs_check`` 表示被引用的目标节点已不存在。"""

    relpath: str
    edge_type: str
    hops: int
    needs_check: bool = False


@dataclass(frozen=True)
class ImpactResult:
    """某个变更文件的影响域：上游（谁引用它）与下游（它引用谁）。"""

    changed: str
    upstream: list[ImpactItem]
    downstream: list[ImpactItem]


@dataclass(frozen=True)
class _PendingImport:
    """尚未能解析到已知文件的导入引用，留待后续新增文件时重试。"""

    source: str
    level: int
    module: str | None
    names: tuple[str, ...]


class DependencyGraph:
    """文件/符号依赖图，支持增量登记、删除与影响域查询。"""

    def __init__(self) -> None:
        self._nodes: dict[str, GraphNode] = {}
        self._edges: dict[tuple[str, str, str], GraphEdge] = {}
        self._forward: dict[str, dict[str, str]] = {}
        self._reverse: dict[str, dict[str, str]] = {}
        # relpath -> 该文件的文件节点与符号节点，使删除/覆盖只触碰自身节点。
        self._nodes_by_relpath: dict[str, set[str]] = {}
        self._files: set[str] = set()
        # 模块名/路径后缀 -> 文件，替代每次解析导入时全量重建文件集。
        self._module_files: dict[str, set[str]] = {}
        self._absolute_index: dict[str, set[str]] = {}
        # 未解析导入按"可能使它们可解析的模块键"索引，新增文件只触发相关项。
        self._unresolved: set[_PendingImport] = set()
        self._pending_by_key: dict[str, set[_PendingImport]] = {}
        self._pending_by_source: dict[str, set[_PendingImport]] = {}

    # ------------------------------------------------------------------
    # 登记与删除
    # ------------------------------------------------------------------
    def add_file(self, relpath: str, text: str) -> None:
        """解析 ``text`` 并登记文件节点、符号节点及 ``defines``/``imports`` 边。

        重复登记同一文件时先移除它自身的节点与出边、保留其它文件的入边，
        这样目标符号被改名/删除后，旧的入边会变成悬空边，从而让上游影响项
        在 ``impact`` 中标记 ``needs_check``。
        """
        relpath = _normalize(relpath)
        self._remove_own(relpath)
        self._remove_pending_source(relpath)
        self._register_node(GraphNode(relpath, "file", relpath))

        if relpath.endswith((".py", ".pyi")):
            self._add_python(relpath, text)
        else:
            self._add_other(relpath, text)

        self._retry_pending(_file_lookup_keys(relpath))

    def remove_file(self, relpath: str) -> None:
        """删除文件及其全部符号节点，以及任何以它们为端点的边。"""
        relpath = _normalize(relpath)
        own = self._nodes_by_relpath.get(relpath)
        if own:
            for node_id in list(own):
                for target, edge_type in list(self._forward.get(node_id, {}).items()):
                    self._drop_edge((node_id, target, edge_type))
                for source, edge_type in list(self._reverse.get(node_id, {}).items()):
                    self._drop_edge((source, node_id, edge_type))
            self._unregister_nodes(set(own))
        self._remove_pending_source(relpath)

    def has_file(self, relpath: str) -> bool:
        node = self._nodes.get(_normalize(relpath))
        return node is not None and node.kind == "file"

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def files(self) -> list[str]:
        return sorted(self._files)

    def symbols_of(self, relpath: str) -> list[str]:
        relpath = _normalize(relpath)
        return sorted(
            node_id
            for node_id in self._nodes_by_relpath.get(relpath, set())
            if self._nodes[node_id].kind == "symbol"
        )

    def edge_count(self) -> int:
        return len(self._edges)

    def neighbors(self, relpath: str, *, direction: Direction = "down") -> list[str]:
        """返回 ``relpath`` 直接相邻（仅 ``imports`` 边、1 跳）的文件路径。"""
        relpath = _normalize(relpath)
        found: set[str] = set()
        if direction == "down":
            for target, edge_type in self._forward.get(relpath, {}).items():
                if edge_type != "imports":
                    continue
                via = self._relpath_of(target)
                if via is not None and via != relpath:
                    found.add(via)
        else:
            for seed in self._upstream_seeds(relpath):
                for source, edge_type in self._reverse.get(seed, {}).items():
                    if edge_type != "imports":
                        continue
                    via = self._relpath_of(source)
                    if via is not None and via != relpath:
                        found.add(via)
        return sorted(found)

    def impact(
        self,
        relpath: str,
        *,
        upstream_depth: int | None = None,
        downstream_depth: int = 1,
    ) -> ImpactResult:
        """计算影响域。

        - ``upstream``：反向 BFS（谁引用它），默认不限深度；
        - ``downstream``：正向 BFS（它引用谁），默认 1 跳。

        只沿 ``imports`` 边遍历；遍历时若被引用目标节点已不存在，则对应
        影响项 ``needs_check=True``（找不到定义视为待校验）。
        """
        relpath = _normalize(relpath)
        upstream = self._walk_upstream(relpath, upstream_depth)
        downstream = self._walk_downstream(relpath, max(1, downstream_depth))
        return ImpactResult(changed=relpath, upstream=upstream, downstream=downstream)

    # ------------------------------------------------------------------
    # 序列化
    # ------------------------------------------------------------------
    def to_dict(self) -> dict[str, object]:
        nodes = [
            _node_payload(node)
            for node in sorted(self._nodes.values(), key=lambda n: n.node_id)
        ]
        edges = [
            {
                "source": edge.source,
                "target": edge.target,
                "edge_type": edge.edge_type,
            }
            for edge in sorted(
                self._edges.values(),
                key=lambda e: (e.source, e.target, e.edge_type),
            )
        ]
        return {"nodes": nodes, "edges": edges}

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "DependencyGraph":
        graph = cls()
        for raw in _as_list(payload.get("nodes")):
            item = cast(Mapping[str, object], raw)
            node_id = cast(str, item["node_id"])
            node = GraphNode(
                node_id=node_id,
                kind=cast(Kind, item["kind"]),
                relpath=cast(str, item.get("relpath")) or node_id.split("::", 1)[0],
                line=cast(int | None, item.get("line")),
            )
            graph._register_node(node)
        for raw in _as_list(payload.get("edges")):
            item = cast(Mapping[str, object], raw)
            graph._index_edge(
                GraphEdge(
                    source=cast(str, item["source"]),
                    target=cast(str, item["target"]),
                    edge_type=cast(EdgeType, item["edge_type"]),
                )
            )
        return graph

    # ------------------------------------------------------------------
    # 内部：图维护
    # ------------------------------------------------------------------
    def _index_edge(self, edge: GraphEdge) -> None:
        key = (edge.source, edge.target, edge.edge_type)
        if key in self._edges:
            return
        self._edges[key] = edge
        self._forward.setdefault(edge.source, {})[edge.target] = edge.edge_type
        self._reverse.setdefault(edge.target, {})[edge.source] = edge.edge_type

    def _drop_edge(self, key: tuple[str, str, str]) -> None:
        edge = self._edges.pop(key, None)
        if edge is None:
            return
        _discard(self._forward, edge.source, edge.target)
        _discard(self._reverse, edge.target, edge.source)

    def _remove_own(self, relpath: str) -> None:
        own = self._nodes_by_relpath.get(relpath)
        if not own:
            return
        for node_id in list(own):
            for target, edge_type in list(self._forward.get(node_id, {}).items()):
                self._drop_edge((node_id, target, edge_type))
        self._unregister_nodes(set(own))

    def _register_node(self, node: GraphNode) -> None:
        if node.node_id in self._nodes:
            self._unregister_nodes({node.node_id})
        self._nodes[node.node_id] = node
        self._nodes_by_relpath.setdefault(node.relpath, set()).add(node.node_id)
        if node.kind != "file":
            return
        self._files.add(node.relpath)
        module = _module_key(node.relpath)
        if module is None:
            return
        self._module_files.setdefault(module, set()).add(node.relpath)
        for key in _suffix_keys(module):
            self._absolute_index.setdefault(key, set()).add(node.relpath)

    def _unregister_nodes(self, node_ids: set[str]) -> None:
        for node_id in node_ids:
            node = self._nodes.pop(node_id, None)
            if node is None:
                continue
            bucket = self._nodes_by_relpath.get(node.relpath)
            if bucket is not None:
                bucket.discard(node_id)
                if not bucket:
                    self._nodes_by_relpath.pop(node.relpath, None)
            if node.kind != "file":
                continue
            self._files.discard(node.relpath)
            module = _module_key(node.relpath)
            if module is None:
                continue
            module_bucket = self._module_files.get(module)
            if module_bucket is not None:
                module_bucket.discard(node.relpath)
                if not module_bucket:
                    self._module_files.pop(module, None)
            for key in _suffix_keys(module):
                suffix_bucket = self._absolute_index.get(key)
                if suffix_bucket is not None:
                    suffix_bucket.discard(node.relpath)
                    if not suffix_bucket:
                        self._absolute_index.pop(key, None)

    def _add_pending(self, ref: _PendingImport) -> None:
        if ref in self._unresolved:
            return
        self._unresolved.add(ref)
        self._pending_by_source.setdefault(ref.source, set()).add(ref)
        for key in _pending_keys(ref):
            self._pending_by_key.setdefault(key, set()).add(ref)

    def _drop_pending(self, ref: _PendingImport) -> None:
        if ref not in self._unresolved:
            return
        self._unresolved.discard(ref)
        by_source = self._pending_by_source.get(ref.source)
        if by_source is not None:
            by_source.discard(ref)
            if not by_source:
                self._pending_by_source.pop(ref.source, None)
        for key in _pending_keys(ref):
            bucket = self._pending_by_key.get(key)
            if bucket is not None:
                bucket.discard(ref)
                if not bucket:
                    self._pending_by_key.pop(key, None)

    def _remove_pending_source(self, source: str) -> None:
        for ref in list(self._pending_by_source.get(source, set())):
            self._drop_pending(ref)

    def _retry_pending(self, keys: set[str]) -> None:
        """只重试"新文件可能使其可解析"的悬空导入，避免每次登记全量重扫。"""
        candidates: set[_PendingImport] = set()
        for key in keys:
            candidates.update(self._pending_by_key.get(key, set()))
        for ref in candidates:
            targets = self._resolve_ref(ref)
            if not targets:
                continue
            self._drop_pending(ref)
            for target in targets:
                if target != ref.source:
                    self._index_edge(GraphEdge(ref.source, target, "imports"))

    def _relpath_of(self, node_id: str) -> str | None:
        node = self._nodes.get(node_id)
        if node is not None:
            return node.relpath
        if "::" in node_id:
            return node_id.split("::", 1)[0]
        return None

    def _upstream_seeds(self, relpath: str) -> set[str]:
        seeds = {relpath}
        prefix = f"{relpath}::"
        seeds.update(key for key in self._reverse if key.startswith(prefix))
        return seeds

    def _walk_upstream(self, relpath: str, max_hops: int | None) -> list[ImpactItem]:
        seeds = self._upstream_seeds(relpath)
        distances = {seed: 0 for seed in seeds}
        frontier = list(seeds)
        aggregate: dict[str, tuple[int, bool]] = {}
        while frontier:
            nxt: list[str] = []
            for current in frontier:
                hops = distances[current]
                if max_hops is not None and hops >= max_hops:
                    continue
                needs_check = current not in self._nodes
                for source, edge_type in self._reverse.get(current, {}).items():
                    if edge_type != "imports":
                        continue
                    next_hops = hops + 1
                    if source not in distances:
                        distances[source] = next_hops
                        nxt.append(source)
                    via = self._relpath_of(source)
                    if via is None or via == relpath:
                        continue
                    _merge(aggregate, via, next_hops, needs_check)
            frontier = nxt
        return _to_items(aggregate)

    def _walk_downstream(self, relpath: str, max_hops: int) -> list[ImpactItem]:
        distances = {relpath: 0}
        frontier = [relpath]
        aggregate: dict[str, tuple[int, bool]] = {}
        while frontier:
            nxt: list[str] = []
            for current in frontier:
                hops = distances[current]
                if hops >= max_hops:
                    continue
                for target, edge_type in self._forward.get(current, {}).items():
                    if edge_type != "imports":
                        continue
                    next_hops = hops + 1
                    if target not in distances:
                        distances[target] = next_hops
                        nxt.append(target)
                    via = self._relpath_of(target)
                    if via is None or via == relpath:
                        continue
                    _merge(aggregate, via, next_hops, target not in self._nodes)
            frontier = nxt
        return _to_items(aggregate)

    # ------------------------------------------------------------------
    # 内部：Python 解析
    # ------------------------------------------------------------------
    def _add_python(self, relpath: str, text: str) -> None:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return

        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                node_id = f"{relpath}::{stmt.name}"
                self._register_node(GraphNode(node_id, "symbol", relpath, stmt.lineno))
                self._index_edge(GraphEdge(relpath, node_id, "defines"))

        for stmt in ast.walk(tree):
            ref: _PendingImport | None = None
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    self._apply_ref(_PendingImport(relpath, 0, alias.name, ()))
                continue
            if isinstance(stmt, ast.ImportFrom):
                names = tuple(a.name for a in stmt.names if a.name != "*")
                ref = _PendingImport(relpath, stmt.level or 0, stmt.module, names)
            if ref is not None:
                self._apply_ref(ref)

    def _add_other(self, relpath: str, text: str) -> None:
        for match in _JS_IMPORT_RE.finditer(text):
            spec = next((g for g in match.groups() if g), None)
            if not spec:
                continue
            target = self._resolve_spec(relpath, spec)
            if target is not None and target != relpath:
                self._index_edge(GraphEdge(relpath, target, "imports"))

    def _resolve_spec(self, source: str, spec: str) -> str | None:
        """把 JS/C 风格导入路径解析为已存在的 relpath，找不到返回 ``None``。"""
        candidates: list[str] = []
        if spec.startswith("."):
            joined = posixpath.normpath(posixpath.join(posixpath.dirname(source), spec))
            candidates.append(joined)
        else:
            candidates.append(posixpath.normpath(spec.lstrip("/")))
            dir_joined = posixpath.normpath(
                posixpath.join(posixpath.dirname(source), spec)
            )
            candidates.append(dir_joined)

        files = self._files
        for candidate in candidates:
            for variant in _spec_variants(candidate):
                if variant in files:
                    return variant
        return None

    # ------------------------------------------------------------------
    # 内部：导入解析
    # ------------------------------------------------------------------
    def _apply_ref(self, ref: _PendingImport) -> None:
        targets = self._resolve_ref(ref)
        if not targets:
            self._add_pending(ref)
            return
        for target in targets:
            if target != ref.source:
                self._index_edge(GraphEdge(ref.source, target, "imports"))

    def _resolve_ref(self, ref: _PendingImport) -> set[str]:
        targets: set[str] = set()
        if ref.level > 0:
            base = posixpath.dirname(ref.source)
            for _ in range(ref.level - 1):
                base = posixpath.dirname(base)
            if ref.module:
                module_path = posixpath.join(base, ref.module.replace(".", "/"))
                module_file = self._match_module_file(module_path)
                if module_file is not None:
                    targets |= self._targets_for(module_file, ref.names)
            elif ref.names:
                for name in ref.names:
                    submodule = self._match_module_file(posixpath.join(base, name))
                    if submodule is not None:
                        targets.add(submodule)
            else:
                package_file = self._match_module_file(base)
                if package_file is not None:
                    targets.add(package_file)
        elif ref.module:
            module_file = self._match_absolute(ref.module)
            if module_file is not None:
                targets |= self._targets_for(module_file, ref.names)
        return targets

    def _targets_for(self, module_file: str, names: tuple[str, ...]) -> set[str]:
        if not names:
            return {module_file}
        targets: set[str] = set()
        package_dir = posixpath.dirname(module_file)
        for name in names:
            symbol = f"{module_file}::{name}"
            if symbol in self._nodes:
                targets.add(symbol)
                continue
            submodule = self._match_module_file(posixpath.join(package_dir, name))
            targets.add(submodule if submodule is not None else module_file)
        return targets

    def _match_module_file(self, path: str) -> str | None:
        bucket = self._module_files.get(path)
        if not bucket:
            return None
        for candidate in (f"{path}.py", f"{path}/__init__.py"):
            if candidate in bucket:
                return candidate
        return None

    def _match_absolute(self, module: str) -> str | None:
        bucket = self._absolute_index.get(module.replace(".", "/"))
        if bucket is not None and len(bucket) == 1:
            return next(iter(bucket))
        return None


def _node_payload(node: GraphNode) -> dict[str, object]:
    """节点序列化：``relpath`` 可由 ``node_id`` 派生，``line`` 为空时省略。"""
    payload: dict[str, object] = {"node_id": node.node_id, "kind": node.kind}
    if node.line is not None:
        payload["line"] = node.line
    return payload


def _normalize(relpath: str) -> str:
    return relpath.replace("\\", "/").strip("/")


def _module_key(relpath: str) -> str | None:
    """把 ``.py`` 文件映射为可被 ``_match_module_file`` 命中的模块路径。"""
    if not relpath.endswith(".py"):
        return None
    module = relpath[: -len(".py")]
    if module.endswith("/__init__"):
        module = module[: -len("/__init__")]
    return module


def _suffix_keys(module: str) -> list[str]:
    """模块路径及其全部路径后缀，对应 ``_match_absolute`` 的后缀匹配。"""
    parts = module.split("/")
    return ["/".join(parts[index:]) for index in range(len(parts))]


def _file_lookup_keys(relpath: str) -> set[str]:
    """新增文件能触发哪些悬空导入重试。"""
    module = _module_key(relpath)
    return set() if module is None else set(_suffix_keys(module))


def _pending_keys(ref: _PendingImport) -> set[str]:
    """一个悬空导入可能被哪些新增模块路径解析。"""
    keys: set[str] = set()
    if ref.level > 0:
        base = posixpath.dirname(ref.source)
        for _ in range(ref.level - 1):
            base = posixpath.dirname(base)
        if ref.module:
            keys.add(posixpath.join(base, ref.module.replace(".", "/")))
        elif ref.names:
            keys.update(posixpath.join(base, name) for name in ref.names)
        else:
            keys.add(base)
    elif ref.module:
        keys.add(ref.module.replace(".", "/"))
    return keys


def _discard(adjacency: dict[str, dict[str, str]], outer: str, inner: str) -> None:
    bucket = adjacency.get(outer)
    if bucket is None:
        return
    bucket.pop(inner, None)
    if not bucket:
        adjacency.pop(outer, None)


def _merge(
    aggregate: dict[str, tuple[int, bool]], relpath: str, hops: int, needs_check: bool
) -> None:
    current = aggregate.get(relpath)
    if current is None or hops < current[0]:
        aggregate[relpath] = (hops, needs_check)
    elif hops == current[0]:
        aggregate[relpath] = (current[0], current[1] or needs_check)


def _to_items(aggregate: Mapping[str, tuple[int, bool]]) -> list[ImpactItem]:
    items = [
        ImpactItem(relpath, "imports", hops, needs_check)
        for relpath, (hops, needs_check) in aggregate.items()
    ]
    items.sort(key=lambda item: (item.hops, item.relpath))
    return items


def _spec_variants(candidate: str) -> list[str]:
    if posixpath.splitext(candidate)[1]:
        variants = [candidate]
    else:
        variants = [f"{candidate}{ext}" for ext in _JS_EXTENSIONS]
        variants.append(candidate)
    variants.extend(posixpath.join(candidate, f"index{ext}") for ext in _JS_EXTENSIONS)
    return variants


def _as_list(value: object) -> list[object]:
    if isinstance(value, list):
        return value
    return []
