"""NF-2026-02651: the cross-file resolution extraction keeps every seam.

The lexical-language resolver and the Python imported-name resolvers moved from
``source_graph`` into ``source_graph_cross_file`` to give ``source_graph.py``
ratchet headroom.  The moved bodies re-bind each ``source_graph`` module-level
name they use on entry.  These tests pin that every moved name is still the
identical object on ``source_graph``, that each seam tuple is the complete
runtime free-name set of its body, that the new module never imports
``source_graph`` at import time, and that a patch of ``source_graph`` reaches
the moved code.
"""

from __future__ import annotations

import ast
import builtins
import importlib.util
import inspect
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import source_graph
from aiworkhub import source_graph_ast as sgast
from aiworkhub import source_graph_cross_file as cross_file

SOURCE_GRAPH_MAX_LINES = 13000
MOVED_BLOCK_MIN_LINES = 800

# (moved function, seam tuple attribute on the new module)
EXTRACTIONS: tuple[tuple[str, str], ...] = (
    ("_resolve_cpp_cross_file_edges", "RESOLVE_CPP_CROSS_FILE_EDGES_SEAM_NAMES"),
    ("_python_dotted_calls", "PYTHON_DOTTED_CALLS_SEAM_NAMES"),
    ("_python_imported_member_accesses", "PYTHON_IMPORTED_MEMBER_ACCESSES_SEAM_NAMES"),
    ("_indexed_python_source", "INDEXED_PYTHON_SOURCE_SEAM_NAMES"),
    ("_resolve_python_imported_references", "RESOLVE_PYTHON_IMPORTED_REFERENCES_SEAM_NAMES"),
    ("_resolve_python_imported_calls", "RESOLVE_PYTHON_IMPORTED_CALLS_SEAM_NAMES"),
    ("_SELF_CALL_RE", "SELF_CALL_RE_SEAM_NAMES"),
    ("_resolve_python_self_method_calls", "RESOLVE_PYTHON_SELF_METHOD_CALLS_SEAM_NAMES"),
)
EXTRACTION_IDS = [entry[0] for entry in EXTRACTIONS]
MOVED_CONSTANTS = (
    "CROSS_FILE_RESOLUTION_STALL_SECONDS",
    "CROSS_FILE_RESOLUTION_WALL_CLOCK_CAP_SECONDS",
)


def _tree(module: Any) -> ast.Module:
    return ast.parse(Path(str(module.__file__)).read_text(encoding="utf-8"))


def _function_node(tree: ast.Module, name: str) -> ast.FunctionDef:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


def _seam_rebinds(fn: ast.FunctionDef) -> list[str]:
    """Names re-bound as ``name = _sg.name`` in the function's top-level body."""
    rebinds: list[str] = []
    for stmt in fn.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, ast.Attribute)
            and isinstance(stmt.value.value, ast.Name)
            and stmt.value.value.id == "_sg"
        ):
            assert stmt.value.attr == stmt.targets[0].id, ast.dump(stmt)
            rebinds.append(stmt.targets[0].id)
    return rebinds


def _body_runtime_loads(fn: ast.FunctionDef) -> set[str]:
    """Names loaded at runtime by the body: annotations, defaults and decorators
    of ``fn`` itself are evaluated (or not) outside the body and are excluded."""
    annotation_ids: set[int] = set()
    for stmt in fn.body:
        for node in ast.walk(stmt):
            for attr in ("annotation", "returns"):
                value = getattr(node, attr, None)
                if isinstance(value, ast.AST):
                    annotation_ids.update(id(sub) for sub in ast.walk(value))
    return {
        node.id
        for stmt in fn.body
        for node in ast.walk(stmt)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and id(node) not in annotation_ids
    }


def _body_locals(fn: ast.FunctionDef, seams: set[str]) -> set[str]:
    """Names the body binds itself -- the seam re-binds excluded."""
    names: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.arguments):
            for arg in (*node.posonlyargs, *node.args, *node.kwonlyargs):
                names.add(arg.arg)
            for extra in (node.vararg, node.kwarg):
                if extra is not None:
                    names.add(extra.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not fn:
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
    return names - seams


def _toplevel_source_graph_imports(tree: ast.Module) -> list[str]:
    """Import statements executed at import time that name ``source_graph`` itself."""
    found: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[-1] == "source_graph"]
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[-1] == "source_graph":
                found.append(node.module or "")
            found += [a.name for a in node.names if a.name == "source_graph"]
    return found


def test_source_graph_has_ratchet_headroom() -> None:
    source = Path(str(source_graph.__file__)).read_text(encoding="utf-8")
    assert len(source.splitlines()) <= SOURCE_GRAPH_MAX_LINES


def test_moved_block_is_large_and_lives_in_the_new_module() -> None:
    tree = _tree(cross_file)
    moved_functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    assert sorted(node.name for node in moved_functions) == sorted(cross_file.MOVED_NAMES)
    lines = sum(
        node.end_lineno - min([node.lineno, *(d.lineno for d in node.decorator_list)]) + 1
        for node in moved_functions
    )
    assert lines >= MOVED_BLOCK_MIN_LINES, lines
    assert Path(str(cross_file.__file__)).name == "source_graph_cross_file.py"


@pytest.mark.parametrize("name", cross_file.MOVED_NAMES + MOVED_CONSTANTS)
def test_every_moved_name_is_the_identical_object_on_source_graph(name: str) -> None:
    assert getattr(source_graph, name) is getattr(cross_file, name)


def test_moved_names_have_a_single_definition() -> None:
    defined = {
        node.name for node in _tree(source_graph).body if isinstance(node, ast.FunctionDef)
    }
    assigned = {
        target.id
        for node in _tree(source_graph).body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert defined.isdisjoint(cross_file.MOVED_NAMES)
    assert assigned.isdisjoint(MOVED_CONSTANTS)
    assert list(cross_file.MOVED_NAMES) == sorted(cross_file.MOVED_NAMES)


def test_new_module_does_not_import_source_graph_at_import_time() -> None:
    assert _toplevel_source_graph_imports(_tree(cross_file)) == []
    # Executing a private copy with ``source_graph`` absent must not pull it in.
    saved = sys.modules.pop("aiworkhub.source_graph", None)
    try:
        spec = importlib.util.spec_from_file_location(
            "aiworkhub._nf02651_probe", str(cross_file.__file__)
        )
        assert spec is not None and spec.loader is not None
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)
        assert "aiworkhub.source_graph" not in sys.modules
        assert probe.MOVED_NAMES == cross_file.MOVED_NAMES
    finally:
        if saved is not None:
            sys.modules["aiworkhub.source_graph"] = saved


def test_default_arguments_use_the_single_defined_constants() -> None:
    parameters = inspect.signature(source_graph._resolve_cpp_cross_file_edges).parameters
    assert (
        parameters["wall_clock_cap_seconds"].default
        is cross_file.CROSS_FILE_RESOLUTION_WALL_CLOCK_CAP_SECONDS
    )
    assert parameters["stall_seconds"].default is cross_file.CROSS_FILE_RESOLUTION_STALL_SECONDS


def test_every_moved_function_is_covered_by_a_seam_tuple() -> None:
    # ``_python_owner_class`` is pure: it loads no name outside its own body, so
    # it has no seam tuple; the test below pins that.
    assert sorted(name for name, _ in EXTRACTIONS) == sorted(
        set(cross_file.MOVED_NAMES) - {"_python_owner_class"}
    )


def test_python_owner_class_has_no_free_names_to_seam() -> None:
    fn = _function_node(_tree(cross_file), "_python_owner_class")
    free = _body_runtime_loads(fn) - _body_locals(fn, set()) - set(dir(builtins))
    assert free == set()
    assert _seam_rebinds(fn) == []


@pytest.mark.parametrize(("func_name", "seam_attr"), EXTRACTIONS, ids=EXTRACTION_IDS)
def test_every_seam_exists_on_source_graph_and_is_not_captured_at_import(
    func_name: str, seam_attr: str
) -> None:
    seams: tuple[str, ...] = getattr(cross_file, seam_attr)
    assert seams, seam_attr
    assert list(seams) == sorted(set(seams)), "seam tuple must be sorted and unique"
    missing = [name for name in seams if not hasattr(source_graph, name)]
    assert missing == []
    # A module attribute of the same name would be an import-time capture;
    # the moved siblings are the one legitimate exception (they are re-bound
    # from ``source_graph`` on entry, so a patch still wins).
    captured = [name for name in seams if name in vars(cross_file) and name not in cross_file.MOVED_NAMES]
    assert captured == []


@pytest.mark.parametrize(("func_name", "seam_attr"), EXTRACTIONS, ids=EXTRACTION_IDS)
def test_seam_tuple_is_the_complete_free_name_set_of_the_moved_body(
    func_name: str, seam_attr: str
) -> None:
    seams = set(getattr(cross_file, seam_attr))
    fn = _function_node(_tree(cross_file), func_name)

    # The preamble re-binds exactly the declared tuple, once each.
    rebinds = _seam_rebinds(fn)
    assert sorted(rebinds) == sorted(seams)

    builtin_names = set(dir(builtins))
    local_names = _body_locals(fn, seams)
    loads = _body_runtime_loads(fn)
    runtime_free = loads - local_names - builtin_names
    assert runtime_free <= seams, sorted(runtime_free - seams)
    # No stale seam: every declared name is actually used by the body.
    assert seams <= loads, sorted(seams - loads)
    # A builtin shadowed on ``source_graph`` must be a seam too.
    shadowed = {n for n in (loads & builtin_names) - local_names if n in vars(source_graph)}
    assert shadowed <= seams, sorted(shadowed - seams)


def _edge_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE files (file_path TEXT, language TEXT, source_hash TEXT);"
        "CREATE TABLE entities (file_path TEXT, name TEXT, qualname TEXT, kind TEXT,"
        " signature TEXT, extractor TEXT, id INTEGER PRIMARY KEY);"
        "CREATE TABLE edges (id INTEGER PRIMARY KEY, extractor TEXT, kind TEXT,"
        " file_path TEXT, line INTEGER, source_col INTEGER, receiver_name TEXT,"
        " dst_name TEXT, dst_qualname TEXT, src_qualname TEXT, evidence_label TEXT,"
        " confidence REAL);"
    )
    return conn


def test_imported_member_accesses_observes_a_source_graph_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = "import os\nos.path\n"
    assert cross_file._python_imported_member_accesses(source) != {}
    monkeypatch.setattr(source_graph, "PYTHON_IMPORT_REPARSE_MAX_SOURCE_CHARS", 0)
    assert source_graph._python_imported_member_accesses(source) == {}
    assert cross_file._python_imported_member_accesses(source) == {}


def test_references_resolver_observes_source_graph_monkeypatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _edge_db()
    conn.executemany(
        "INSERT INTO files VALUES (?, 'python', 'h')", [("a.py",), ("x.py",)]
    )
    conn.executemany(
        "INSERT INTO entities (file_path, name, qualname, kind, signature, extractor)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("a.py", "x", "a.py.x", "import", "x", sgast.EXTRACTOR_ID),
            ("x.py", "x", "x.py", "module", "", sgast.EXTRACTOR_ID),
            ("x.py", "y", "x.py.y", "function", "def y()", sgast.EXTRACTOR_ID),
        ],
    )
    conn.execute(
        "INSERT INTO edges (extractor, kind, file_path, line, source_col, receiver_name, dst_name)"
        " VALUES (?, 'references', 'a.py', 1, 0, 'x', 'y')",
        (sgast.EXTRACTOR_ID,),
    )
    seen: list[tuple[str, ...]] = []

    def _patched_source(connection: Any, repo_root: Path, file_path: str) -> str:
        seen.append(("source", file_path))
        return "patched-source"

    def _patched_accesses(source: str) -> dict[tuple[object, ...], frozenset[str]]:
        seen.append(("accesses", source))
        return {}

    monkeypatch.setattr(source_graph, "_indexed_python_source", _patched_source)
    monkeypatch.setattr(source_graph, "_python_imported_member_accesses", _patched_accesses)
    assert source_graph._resolve_python_imported_references(conn, Path(".")) == 0
    assert seen == [("source", "a.py"), ("accesses", "patched-source")]


def test_cpp_resolver_observes_a_source_graph_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _edge_db()
    events: list[Any] = []

    class _PatchedProgress:
        def __init__(self, **kwargs: Any) -> None:
            events.append(("scope", kwargs["scope"]))

        def begin_phase(self, phase: str, edges_total: int) -> None:
            events.append((phase, edges_total))

        def step(self, file_path: str, resolved: int) -> None:
            raise AssertionError("no edge exists")

        def finish(self) -> None:
            events.append("finish")

    monkeypatch.setattr(source_graph, "_CrossFileResolutionProgress", _PatchedProgress)
    assert source_graph._resolve_cpp_cross_file_edges(conn) == 0
    assert events == [
        ("scope", "full"),
        ("unique_name", 0),
        ("import_disambiguation", 0),
        "finish",
    ]
