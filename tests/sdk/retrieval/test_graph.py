"""T13-T16 依赖图与影响域查询测试。"""

from collections.abc import Mapping
from typing import cast

from openhands.sdk.retrieval.graph import DependencyGraph


def _nodes(graph: DependencyGraph) -> list[dict[str, object]]:
    payload = graph.to_dict()
    return cast(list[dict[str, object]], payload["nodes"])


def _edges(graph: DependencyGraph) -> set[tuple[object, object, object]]:
    payload = graph.to_dict()
    raw = cast(list[Mapping[str, object]], payload["edges"])
    return {(item["source"], item["target"], item["edge_type"]) for item in raw}


def test_chain_imports_build_edges() -> None:
    """三文件链式 a→b→c 建出两条 imports 边，edge_count 正确。"""
    graph = DependencyGraph()
    # 逆依赖顺序登记，验证后加入的文件能解析先前失败的绝对导入。
    graph.add_file("a.py", "import b\n")
    graph.add_file("b.py", "import c\n")
    graph.add_file("c.py", "value = 1\n")

    assert graph.edge_count() == 2
    assert _edges(graph) == {
        ("a.py", "b.py", "imports"),
        ("b.py", "c.py", "imports"),
    }


def test_relative_import_resolves_to_symbol() -> None:
    """``from .b import f`` 解析到同级 ``src/b.py`` 的符号节点。"""
    graph = DependencyGraph()
    graph.add_file("src/a.py", "from .b import f\n")
    graph.add_file("src/b.py", "def f():\n    return 1\n")

    assert ("src/a.py", "src/b.py::f", "imports") in _edges(graph)


def test_defines_edges_carry_line_numbers() -> None:
    """顶层函数与类各生成一条 defines 边，line 为定义行。"""
    text = "import os\n\n\ndef foo():\n    pass\n\n\nclass Bar:\n    pass\n"
    graph = DependencyGraph()
    graph.add_file("src/m.py", text)

    defines = {
        (edge[0], edge[1], edge[2]) for edge in _edges(graph) if edge[2] == "defines"
    }
    assert defines == {
        ("src/m.py", "src/m.py::foo", "defines"),
        ("src/m.py", "src/m.py::Bar", "defines"),
    }
    lines = {
        node["node_id"]: node["line"]
        for node in _nodes(graph)
        if node["kind"] == "symbol"
    }
    assert lines == {"src/m.py::foo": 4, "src/m.py::Bar": 8}


def test_non_python_import_build_edge() -> None:
    """非 Python 文件按 ``import x from './y.js'`` 建 imports 边。"""
    graph = DependencyGraph()
    graph.add_file("web/y.js", "export const y = 1\n")
    graph.add_file("web/a.js", "import y from './y.js'\n")

    assert ("web/a.js", "web/y.js", "imports") in _edges(graph)


def test_impact_upstream_and_downstream() -> None:
    """被 3 个文件引用时上游 3 项、hops=1；下游默认 1 跳。"""
    graph = DependencyGraph()
    graph.add_file("e.py", "value = 1\n")
    graph.add_file("a.py", "import e\n")
    graph.add_file("b.py", "import a\n")
    graph.add_file("c.py", "import a\n")
    graph.add_file("d.py", "import a\n")

    result = graph.impact("a.py")

    assert [item.relpath for item in result.upstream] == ["b.py", "c.py", "d.py"]
    assert all(item.hops == 1 for item in result.upstream)
    assert all(item.edge_type == "imports" for item in result.upstream)
    assert [(item.relpath, item.hops) for item in result.downstream] == [("e.py", 1)]


def test_remove_file_drops_edges_and_downstream() -> None:
    """删除 b 后 a 的 imports 边消失，影响域不再把 b 列为下游。"""
    graph = DependencyGraph()
    graph.add_file("c.py", "value = 1\n")
    graph.add_file("b.py", "value = 2\n")
    graph.add_file("a.py", "import b\nimport c\n")

    assert {"b.py", "c.py"} <= {
        item.relpath for item in graph.impact("a.py").downstream
    }
    assert graph.has_file("b.py") is True

    graph.remove_file("b.py")

    assert graph.has_file("b.py") is False
    assert ("a.py", "b.py", "imports") not in _edges(graph)
    assert [item.relpath for item in graph.impact("a.py").downstream] == ["c.py"]


def test_roundtrip_and_symbol_removal_needs_check() -> None:
    """to_dict/from_dict 往返影响域一致；目标符号消失后上游 needs_check=True。"""
    graph = DependencyGraph()
    graph.add_file("a.py", "from b import foo\n")
    graph.add_file("b.py", "def foo():\n    pass\n")

    before = graph.impact("b.py")
    assert [
        (item.relpath, item.hops, item.needs_check) for item in before.upstream
    ] == [("a.py", 1, False)]

    loaded = DependencyGraph.from_dict(graph.to_dict())
    assert loaded.edge_count() == graph.edge_count()
    assert loaded.impact("b.py") == before

    # 重新解析 b.py 移除 foo：a 指向旧符号的入边变悬空，祖先只做存在性校验。
    graph.add_file("b.py", "def bar():\n    pass\n")
    after = graph.impact("b.py")

    assert ("a.py", 1, True) in [
        (item.relpath, item.hops, item.needs_check) for item in after.upstream
    ]


def test_to_dict_omits_derived_reverse_adjacency() -> None:
    """序列化只落盘 nodes/edges，反向邻接由 from_dict 从边重建。"""
    graph = DependencyGraph()
    graph.add_file("a.py", "import b\n")
    graph.add_file("b.py", "value = 1\n")

    payload = graph.to_dict()

    assert set(payload) == {"nodes", "edges"}
    loaded = DependencyGraph.from_dict(payload)
    assert loaded.impact("b.py") == graph.impact("b.py")


def test_pending_import_is_retried_only_for_later_module_files() -> None:
    """悬空导入在目标模块后来加入时被解析，且不影响既有的正常边。"""
    graph = DependencyGraph()
    graph.add_file("a.py", "import os\nfrom . import target\n")
    graph.add_file("other.py", "import os\n")

    assert ("a.py", "target.py", "imports") not in _edges(graph)

    graph.add_file("target.py", "value = 1\n")

    assert ("a.py", "target.py", "imports") in _edges(graph)
    assert graph.edge_count() == 1


def test_relative_package_init_resolves_pending_import() -> None:
    """``from .pkg import thing`` 在 ``pkg/__init__.py`` 加入后解析到文件节点。"""
    graph = DependencyGraph()
    graph.add_file("src/a.py", "from .pkg import thing\n")

    graph.add_file("src/pkg/__init__.py", '"""Package."""\n')

    assert ("src/a.py", "src/pkg/__init__.py", "imports") in _edges(graph)
