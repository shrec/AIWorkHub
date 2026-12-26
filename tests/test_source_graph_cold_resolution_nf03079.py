"""NF-2026-03079: cold cross-file resolution through one suffix index per pass.

The Python import/annotation passes, the JS/TS import binder and the Python
imported-calls candidate loop used to scan every module per import. They now
query :mod:`aiworkhub.source_graph_suffix_index` built once per pass. The old
linear predicates are kept here verbatim as the oracle: substituted for the
index classes, they must produce a byte-identical edges table.

Measured on this file's generator scaled to 5,009 modules (385 groups), one
cold ``build_index``: Python imports 47.28 s -> 1.13 s, annotations 20.38 s ->
0.45 s, JS/TS imports 1.03 s -> 0.23 s; Python imported calls 34.00 s ->
34.51 s (unchanged: on this tree its time is the per-file source read and the
per-edge SQL, not the candidate scan, whose per-import work the counting test
pins). The per-access-line ``_python_dotted_calls`` call (result discarded)
cost 0.08 s and is gone.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import source_graph_ast as sgast
from aiworkhub import source_graph_suffix_index as sgsi
from aiworkhub.repository_state import bootstrap_repository

ORACLE_GROUPS = 52
_EDGE_COLUMNS = (
    "id", "file_path", "kind", "src_qualname", "dst_name", "dst_qualname", "line",
    "evidence_label", "extractor", "confidence", "source_hash", "source_col",
    "receiver_name",
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _python_group(root: Path, group: int, groups: int) -> None:
    other = (group * 7 + 3) % groups
    pkg = root / f"py{group}"
    _write(pkg / "__init__.py", f"def init_fn_{group}():\n    return {group}\n")
    _write(pkg / "util.py", "def util_fn():\n    return 1\n\n\nclass Shared:\n    pass\n")
    _write(
        pkg / "mod_a.py",
        f"def func_a():\n    return 1\n\n\ndef run():\n    return 2\n\n\nclass Widget{group}:\n    pass\n",
    )
    _write(pkg / "sub" / "__init__.py", "def sub_fn():\n    return 3\n")
    _write(
        pkg / "sub" / "deep.py",
        "from .. import mod_a\n"
        f"from ..mod_a import func_a, Widget{group}\n"
        "from ..util import util_fn, Shared\n"
        "from .... import beyond_root\n"
        f"import py{other}.util as other_util\n\n\n"
        f"def deep(x: Widget{group}, y: Shared) -> Shared:\n"
        "    mod_a.func_a()\n    mod_a.run()\n    func_a()\n    util_fn()\n"
        "    other_util.util_fn()\n    return Shared()\n",
    )
    _write(root / f"Py{group}Case" / "Thing.py", "class Thing:\n    pass\n\n\ndef make():\n    return Thing()\n")
    _write(
        pkg / "caller.py",
        f"import py{group}.mod_a\n"
        f"import py{other}.util as u2\n"
        f"from py{group}.mod_a import func_a, Widget{group}\n"
        f"from py{group}case.thing import Thing, make\n"
        f"from py{group} import sub\n"
        "from shared_pkg import thing\n"
        "import util\n"
        "import os.path\n"
        "from . import mod_a as local_mod\n\n\n"
        f"def call_all(x: Widget{group}, y: Thing) -> Thing:\n"
        "    func_a()\n    u2.util_fn()\n    local_mod.func_a()\n    sub.sub_fn()\n"
        "    thing.thing_fn()\n    util.util_fn()\n    make()\n    return Thing()\n",
    )


def _typescript_group(root: Path, group: int, groups: int) -> None:
    other = (group * 11 + 5) % groups
    pkg = root / f"ts{group}"
    _write(pkg / "index.ts", f"export function indexFn{group}() {{\n  return 1;\n}}\n")
    _write(pkg / "shared.ts", "export function sharedFn() {\n  return 1;\n}\n")
    _write(
        pkg / "modA.ts",
        f"export function modAFn() {{\n  return 1;\n}}\nexport class Gadget{group} {{}}\n",
    )
    _write(pkg / "lib" / "mod.ts", "export function libFn() {\n  return 2;\n}\n")
    _write(pkg / "Camel" / "Widget.ts", "export class Widget {}\n")
    _write(
        pkg / "caller.ts",
        "import { modAFn } from './modA';\n"
        f"import {{ modAFn as otherModA }} from '../ts{other}/modA';\n"
        "import { libFn } from './lib';\n"
        "import { sharedFn } from './shared';\n"
        "import lodash from 'lodash';\n"
        f"import {{ Widget }} from '../ts{group}/camel/widget';\n"
        f"import {{ indexFn{other} }} from '../ts{other}';\n"
        f"import '../ts{other}/index.js';\n"
        "export * from './modA.ts';\n\n"
        "export function callAll() {\n"
        f"  modAFn();\n  otherModA();\n  libFn();\n  sharedFn();\n  indexFn{other}();\n"
        "  return new Widget();\n}\n",
    )


def _generated_repo(tmp_path: Path, name: str, groups: int, filler: int = 0) -> Path:
    """``groups`` x (7 Python + 6 TS modules) plus ``filler`` unimported pairs."""

    root = tmp_path / name
    root.mkdir()
    bootstrap_repository(root, repo_name="generated")
    for side in ("amb_a", "amb_b"):
        _write(root / side / "shared_pkg" / "__init__.py", "")
        _write(root / side / "shared_pkg" / "thing.py", "def thing_fn():\n    return 1\n")
    for group in range(groups):
        _python_group(root, group, groups)
        _typescript_group(root, group, groups)
    for index in range(filler):
        _write(root / "filler" / f"f_{index}.py", f"def filler_fn_{index}():\n    return 1\n")
        _write(root / "fillts" / f"t_{index}.ts", f"export function fillTs{index}() {{}}\n")
    return root


# ---- the oracle: the pre-NF-2026-03079 linear predicates, verbatim ---------


def _old_python_import_suffix_files(modules: list[str], suffix: str) -> list[str]:
    if not suffix or "/" not in suffix:
        return []
    folded = suffix.casefold()
    needle = "/" + folded
    hits: list[str] = []
    for path in modules:
        stem = path.replace("\\", "/").casefold()
        if stem.endswith(".py"):
            stem = stem[:-3]
        if (
            stem == folded
            or stem.endswith(needle)
            or stem == folded + "/__init__"
            or stem.endswith(needle + "/__init__")
        ):
            hits.append(path)
    return hits


class _LinearPythonModuleIndex:
    def __init__(self, modules: list[str]) -> None:
        self.modules = list(modules)

    def files_at(self, suffix: str) -> list[str]:
        return _old_python_import_suffix_files(self.modules, suffix)

    def ending_at(self, suffix: str) -> list[str]:
        """The old rule without its refusal of a bare name (the caller's job now)."""

        def named(path: str) -> bool:
            stem = "/" + path.casefold().removesuffix(".py")
            needle = "/" + suffix.casefold()
            return stem.endswith((needle, needle + "/__init__"))

        return [path for path in self.modules if named(path)]


class _LinearImportFileIndex:
    def __init__(self, file_forms) -> None:
        self._forms = list(file_forms)

    def matching(self, target_form) -> list[int]:
        if target_form is None:
            return []
        return [
            position for position, form in enumerate(self._forms)
            if form is not None and sg._normalized_import_matches_file(target_form, form)
        ]


def _use_linear_oracle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sgsi, "PythonModuleIndex", _LinearPythonModuleIndex)
    monkeypatch.setattr(sgsi, "ImportFileIndex", _LinearImportFileIndex)


def _edges(repo: Path, *, with_id: bool) -> list[tuple[object, ...]]:
    """The edges table minus ``build_revision`` (a per-build token)."""

    columns = _EDGE_COLUMNS if with_id else _EDGE_COLUMNS[1:]
    conn = sg.connect(sg.resolve_db_path(repo), read_only=True)
    try:
        rows = [
            tuple(row)
            for row in conn.execute(f"SELECT {', '.join(columns)} FROM edges ORDER BY id")
        ]
    finally:
        conn.close()
    return rows if with_id else sorted(rows, key=repr)


def _count(rows: list[tuple[object, ...]], predicate) -> int:
    return sum(1 for row in rows if predicate(dict(zip(_EDGE_COLUMNS, row))))


def test_cold_build_edges_are_identical_to_the_linear_oracle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    indexed_repo = _generated_repo(tmp_path, "indexed", ORACLE_GROUPS)
    assert len(list(indexed_repo.rglob("*.py"))) >= 300
    assert len(list(indexed_repo.rglob("*.ts"))) >= 300
    sg.build_index(indexed_repo, incremental=False)
    indexed = _edges(indexed_repo, with_id=True)

    with monkeypatch.context() as patch:
        _use_linear_oracle(patch)
        oracle_repo = _generated_repo(tmp_path, "oracle", ORACLE_GROUPS)
        sg.build_index(oracle_repo, incremental=False)
    oracle = _edges(oracle_repo, with_id=True)

    assert indexed == oracle

    # Non-vacuous: every changed pass bound, refused and (JS) flagged edges.
    def python_imports(edge: dict) -> bool:
        return edge["kind"] == "imports" and str(edge["file_path"]).endswith(".py")

    def ts_imports(edge: dict) -> bool:
        return edge["kind"] == "imports" and str(edge["file_path"]).endswith(".ts")

    assert _count(indexed, lambda e: python_imports(e) and e["dst_qualname"]) > ORACLE_GROUPS
    assert _count(indexed, lambda e: python_imports(e) and not e["dst_qualname"]) > ORACLE_GROUPS
    assert _count(indexed, lambda e: e["kind"] == "annotates" and e["dst_qualname"]) > ORACLE_GROUPS
    assert _count(indexed, lambda e: ts_imports(e) and e["dst_qualname"]) > ORACLE_GROUPS
    assert _count(indexed, lambda e: ts_imports(e) and e["evidence_label"] == sgast.AMBIGUOUS) > 0
    assert _count(
        indexed,
        lambda e: ts_imports(e) and not e["dst_qualname"] and e["evidence_label"] != sgast.AMBIGUOUS,
    ) > 0
    # Every call in a ``caller.py`` names an imported symbol: bound = cross-file.
    assert _count(
        indexed,
        lambda e: e["kind"] == "calls" and str(e["file_path"]).endswith("caller.py")
        and bool(e["dst_qualname"]),
    ) > ORACLE_GROUPS


_PAIRWISE_PATHS = [
    "a/__init__.py", "x/__init__/__init__.py", "A/B.PY", "pkg\\win.py", "lib/mod.ts",
    "src/index.tsx", "foo.bar.ts", "/abs/__init__.py", "ns/util.py", "nsutil.py",
    "util.py", "a/b/c.d.py", "ns/util.py", "deep/ns/Util.py", "__init__.py", "", ".",
    "lib/index.js", "mylib.ts", "x/mod/mod.ts",
]
_PYTHON_SUFFIXES = [
    "a", "a/b", "x/__init__", "x", "pkg/win", "b", "", "ns/util", "NS/Util", "util",
    "abs", "a/b/c", "a/b/c.d", "/abs", "deep/ns", "x/__init__/__init__", "__init__/x",
]
_IMPORT_TARGETS = [
    "./lib", "lib", "../a/b", "util", "ns/util", "index", "./src", "foo.bar", ".", "",
    "x::mod", "LIB/MOD", "a.b.c", "../../ns/util.py", "mod", "b", "lib/index.js",
    "./x/mod", "abs", "  ./Util  ", "..\\ns\\util",
]


def test_suffix_index_lookups_equal_the_pairwise_predicates() -> None:
    python_index = sgsi.PythonModuleIndex(_PAIRWISE_PATHS)
    for suffix in _PYTHON_SUFFIXES:
        assert python_index.files_at(suffix) == _old_python_import_suffix_files(
            _PAIRWISE_PATHS, suffix,
        ), suffix
    file_index = sgsi.ImportFileIndex(map(sg._normalized_candidate_file, _PAIRWISE_PATHS))
    for target in _IMPORT_TARGETS:
        hits = file_index.matching(sg._normalized_import_target(target))
        assert [_PAIRWISE_PATHS[i] for i in hits] == [
            path for path in _PAIRWISE_PATHS if sg._import_target_matches_file(target, path)
        ], target
    assert sgsi.SuffixIndex([("ab", 0), ("b", 1), ("cab", 2)]).ending_with("ab") == {0, 2}
    assert sgsi.SuffixIndex([]).ending_with("x") == set()


def _counted_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, filler: int, *, oracle: bool,
) -> dict[str, int]:
    """Lookup/predicate work during one cold build; index construction excluded."""

    counts = {"lookups": 0, "probes": 0, "hits": 0, "pairs": 0}
    active = [False]
    real_ending_with = sgsi.SuffixIndex.ending_with
    real_pair = sg._normalized_import_matches_file
    real_old = _old_python_import_suffix_files

    def counting_bisect_left(keys: list[str], needle: str) -> int:
        low, high = 0, len(keys)
        while low < high:
            middle = (low + high) // 2
            counts["probes"] += active[0]
            if keys[middle] < needle:
                low = middle + 1
            else:
                high = middle
        return low

    def counting_ending_with(self: sgsi.SuffixIndex, suffix: str) -> set[int]:
        counts["lookups"] += 1
        active[0] = True
        try:
            hits = real_ending_with(self, suffix)
        finally:
            active[0] = False
        counts["hits"] += len(hits)
        return hits

    def counting_pair(target_form, file_form) -> bool:
        counts["pairs"] += 1
        return real_pair(target_form, file_form)

    def counting_old(modules: list[str], suffix: str) -> list[str]:
        counts["pairs"] += len(modules) if suffix and "/" in suffix else 0
        return real_old(modules, suffix)

    with monkeypatch.context() as patch:
        patch.setattr(sgsi, "bisect_left", counting_bisect_left)
        patch.setattr(sgsi.SuffixIndex, "ending_with", counting_ending_with)
        patch.setattr(sg, "_normalized_import_matches_file", counting_pair)
        patch.setitem(globals(), "_old_python_import_suffix_files", counting_old)
        if oracle:
            _use_linear_oracle(patch)
        repo = _generated_repo(tmp_path, name, 6, filler)
        sg.build_index(repo, incremental=False)
    return counts


def test_work_per_import_does_not_grow_with_the_module_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    small = _counted_build(tmp_path, monkeypatch, "small", 150, oracle=False)
    large = _counted_build(tmp_path, monkeypatch, "large", 300, oracle=False)
    assert small["lookups"] > 0 and small["probes"] > 0
    # Fixed imports: identical lookups and hits, no pairwise predicate call,
    # and the bisect probes grow by about one per lookup per doubling.
    assert large["lookups"] == small["lookups"]
    assert large["hits"] == small["hits"]
    # Pairwise calls left are the JS bare-call resolver's, per same-named
    # candidate entity: the filler names are unique, so they stay fixed.
    assert small["pairs"] == large["pairs"]
    assert large["probes"] < 2 * small["probes"]
    assert large["probes"] <= small["probes"] + 2 * large["lookups"]
    # The same counters prove the linear oracle's work grows with the modules.
    old_small = _counted_build(tmp_path, monkeypatch, "old_small", 150, oracle=True)
    old_large = _counted_build(tmp_path, monkeypatch, "old_large", 300, oracle=True)
    assert old_small["pairs"] > 10 * small["pairs"]
    assert old_large["pairs"] > 1.5 * old_small["pairs"]


def _mutate(repo: Path) -> None:
    """Add, rename and delete Python and TS modules, moving several bindings."""

    _write(repo / "py0" / "added.py", "def added_fn():\n    return 1\n")
    _write(
        repo / "py0" / "uses_added.py",
        "from py0.added import added_fn\nimport py1.mod_b\n\n\ndef go() -> None:\n    added_fn()\n",
    )
    (repo / "py1" / "mod_a.py").rename(repo / "py1" / "mod_b.py")
    (repo / "py2" / "util.py").unlink()
    (repo / "amb_b" / "shared_pkg" / "thing.py").unlink()
    _write(repo / "ts0" / "added.ts", "export function addedTs() {}\n")
    _write(repo / "ts0" / "usesAdded.ts", "import { addedTs } from './added';\naddedTs();\n")
    (repo / "ts1" / "modA.ts").rename(repo / "ts1" / "modB.ts")
    (repo / "ts2" / "shared.ts").unlink()
    for group in range(3, 6):
        (repo / f"ts{group}" / "lib" / "mod.ts").unlink()


def _cold_incremental_full(tmp_path: Path, name: str) -> tuple[list[tuple[object, ...]], ...]:
    repo = _generated_repo(tmp_path, name, 10)
    sg.build_index(repo, incremental=False)
    cold = _edges(repo, with_id=False)
    _mutate(repo)
    sg.build_index(repo, incremental=True)
    incremental = _edges(repo, with_id=False)
    sg.build_index(repo, incremental=False)
    return cold, incremental, _edges(repo, with_id=False)


def _is_python_call(row: tuple[object, ...]) -> bool:
    return row[1] == "calls" and str(row[0]).endswith(".py")


def test_incremental_build_equals_full_rebuild_after_add_rename_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cold, incremental, full = _cold_incremental_full(tmp_path, "indexed")
    with monkeypatch.context() as patch:
        _use_linear_oracle(patch)
        _, oracle_incremental, oracle_full = _cold_incremental_full(tmp_path, "oracle")

    # The index changes neither result: both equal the linear oracle's.
    assert incremental == oracle_incremental
    assert full == oracle_full
    assert incremental != cold

    # Pre-existing and reproduced by the oracle above, outside this card's
    # passes: when a callee module is renamed, the incremental imported-calls
    # reset clears ``dst_qualname`` but keeps the EXTRACTED/1.0 label the bind
    # wrote, while a full rebuild re-extracts AMBIGUOUS/0.4. Only such unbound
    # Python call rows may differ, and only in label and confidence.
    drift = set(incremental) ^ set(full)
    assert all(_is_python_call(row) and row[4] is None for row in drift), sorted(drift, key=repr)[:4]

    def without_drift_columns(rows: list[tuple[object, ...]]) -> list[tuple[object, ...]]:
        return sorted(
            [
                (*row[:6], None, row[7], None, *row[9:])
                if _is_python_call(row) and row[4] is None else row
                for row in rows
            ],
            key=repr,
        )

    assert without_drift_columns(incremental) == without_drift_columns(full)


def test_suffix_index_module_is_standalone() -> None:
    index_source = Path(str(sgsi.__file__)).read_text(encoding="utf-8")
    assert "import source_graph" not in index_source
    assert "from .source_graph import" not in index_source


def test_per_file_queries_do_not_walk_a_whole_repository_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The index has no planner statistics, so for ``file_path=? AND kind=?``
    SQLite takes the ``kind`` index and reads every import of the repository
    (63.3 ms per file at 9,637 files, 0.145 ms through ``file_path``); the same
    for ``dst_qualname IS NULL``. A unary ``+`` on the weak term prevents it.
    """

    statements: set[str] = set()

    class Traced(sqlite3.Connection):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.set_trace_callback(statements.add)

    real_connect = sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr(
            sqlite3, "connect", lambda *a, **k: real_connect(*a, **{"factory": Traced, **k}),
        )
        repo = _generated_repo(tmp_path, "plans", 6)
        sg.build_index(repo, incremental=False)
        _mutate(repo)
        sg.build_index(repo, incremental=True)

    narrow = re.compile(r"(?:file_path|dst_name)\s*(?:=\s*['?]|IN \((?:SELECT value|'))")
    weak = re.compile(r"idx_entities_kind|idx_edges_dst_qualname \(dst_qualname=\?\)")
    checked = 0
    with sqlite3.connect(sg.resolve_db_path(repo)) as conn:
        for sql in sorted(statements):
            if not narrow.search(sql) or not re.search(r"\bkind\b|dst_qualname IS NULL", sql):
                continue
            try:
                plan = [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
            except sqlite3.OperationalError:  # another database, or a dropped temp table
                continue
            checked += 1
            assert not any(weak.search(step) for step in plan), (sql[:400], plan)
    assert checked >= 8
