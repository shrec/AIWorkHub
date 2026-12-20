"""NF-2026-02584: accept neighbours of changed non-Python files.

A fixture C repository with a ``compile_commands.json`` selects exactly the test targets
that compile, include or link a changed file; a path nothing maps runs the project's
declared full command; the selection's evidence names the method; and Python-only changes
select what they selected before. The last group runs the selection through the real
neighbour runner with a fake command runner, since a selection nobody executes proves
nothing.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import native_test_impact as native
from aiworkhub import source_graph
from aiworkhub import test_impact_select as tis
from aiworkhub.neighbour_select import NeighbourSelection
from aiworkhub.repository_state import PROJECT_MANIFEST_REL

FULL = "ctest --test-dir build --output-on-failure"
TARGET = FULL + " -R ^{target}$"
DECLARED: dict[str, Any] = {"full_test_command": FULL, "target_test_command": TARGET}
# target -> the sources compiled into it
TARGETS = {
    "test_math": ("tests/test_math.c", "src/math.c"),
    "test_text": ("tests/test_text.c", "src/text.c"),
    "test_both": ("tests/test_both.c", "src/math.c", "src/text.c"),
}
FILES = {
    "include/math.h": "int add(int, int);\n",
    "include/text.h": '#include "base.h"\nint len(const char *);\n',
    "include/base.h": "#define BASE 1\n",
    "src/math.c": '#include "math.h"\nint add(int a, int b) { return a + b; }\n',
    "src/text.c": "#include <text.h>\nint len(const char *s) { return *s ? 1 : 0; }\n",
    "tests/test_math.c": '#include <stdio.h>\n#include "math.h"\nint main(void) { return 0; }\n',
    "tests/test_text.c": '#include "text.h"\nint main(void) { return 0; }\n',
    "tests/test_both.c": "int main(void) { return 0; }\n",
    "assets/logo.bin": "x\n",
}


def _write(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _declare(root: Path, section: Any) -> None:
    _write(root, {PROJECT_MANIFEST_REL.as_posix(): json.dumps({native.DECLARATION_KEY: section})})


def _database(root: Path, targets: dict[str, tuple[str, ...]]) -> None:
    build = root / "build"
    rows = [
        {
            "directory": str(build),
            "file": str(root / source),
            "arguments": ["cc", "-I" + str(root / "include"), "-c", str(root / source)],
            "output": f"CMakeFiles/{target}.dir/{source}.o",
        }
        for target, sources in targets.items()
        for source in sources
    ]
    _write(root, {"build/compile_commands.json": json.dumps(rows)})


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root, FILES)
    _database(root, TARGETS)
    _declare(root, DECLARED)
    return root


def _labels(selection: Any) -> list[str]:
    return [label for label, _commands in selection.native.entries]


def _commands(selection: Any) -> list[str]:
    return [
        command
        for entry in selection.tests
        if native.is_native_entry(entry)
        for command in native.entry_commands(entry)
    ]


def _select(root: Path, *changed: str, declared: tuple[str, ...] = ()) -> Any:
    return neighbours.select_neighbour_tests(root, list(changed), list(declared))


# --- compile_commands -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("src/math.c", ["test_both", "test_math"]),
        ("src/text.c", ["test_both", "test_text"]),
        ("tests/test_math.c", ["test_math"]),
        ("include/math.h", ["test_both", "test_math"]),
        ("include/base.h", ["test_both", "test_text"]),  # reached through text.h
    ],
)
def test_a_one_file_change_selects_exactly_its_dependents(
    repo: Path, changed: str, expected: list[str]
) -> None:
    selection = _select(repo, changed)
    assert _labels(selection) == expected
    assert _commands(selection) == [TARGET.replace("{target}", name) for name in expected]
    evidence = selection.evidence()
    assert evidence["selection_method"] == native.METHOD_COMPILE_COMMANDS
    assert evidence["native_test_impact"]["paths"] == [
        {
            "path": changed, "method": "compile_commands", "source": "compile_database",
            "targets": expected,
        }
    ]


def test_command_strings_and_missing_output_are_read(repo: Path) -> None:
    rows = [
        {
            "directory": str(repo / "build"),
            "file": "../src/math.c",
            "command": "cc -I ../include -o CMakeFiles/test_math.dir/math.c.o -c ../src/math.c",
        }
    ]
    _write(repo, {"build/compile_commands.json": json.dumps(rows)})
    assert _labels(_select(repo, "include/math.h")) == ["test_math"]


def test_a_library_change_needs_every_test_targets_links(repo: Path) -> None:
    _database(repo, {
        "mathlib": ("src/math.c",),
        "test_math": ("tests/test_math.c",),
        "test_text": ("tests/test_text.c", "src/text.c"),
    })
    _declare(repo, {**DECLARED, "links": {"test_math": ["mathlib"]}})
    partial = _select(repo, "src/math.c")
    assert _commands(partial) == [FULL]
    assert "link_relation_undeclared:mathlib:test_text" in partial.native.reason

    _declare(repo, {**DECLARED, "links": {"test_math": ["mathlib"], "test_text": []}})
    assert _labels(_select(repo, "src/math.c")) == ["test_math"]


def test_a_macro_include_counts_as_using_every_header(repo: Path) -> None:
    _write(repo, {"tests/test_both.c": "#include CONFIG_H\nint main(void) { return 0; }\n"})
    assert _labels(_select(repo, "include/base.h")) == ["test_both", "test_text"]
    _write(repo, {"src/text.c": "int len(const char *s) { return 1; }\n"})
    assert _labels(_select(repo, "include/base.h")) == ["test_both", "test_text"]


def test_a_declared_mapping_decides_first(repo: Path) -> None:
    _declare(repo, {**DECLARED, "mapping": [{"paths": ["assets/**"], "targets": ["test_text"]}]})
    selection = _select(repo, "assets/logo.bin")
    assert _labels(selection) == ["test_text"]
    assert selection.native.rows[0]["source"] == "declared_mapping"


def test_prepare_commands_precede_the_tests_and_run_once(repo: Path) -> None:
    _declare(repo, {**DECLARED, "prepare_commands": ["cmake --build build"]})
    selection = _select(repo, "src/math.c")
    command = neighbours.neighbour_command(selection.tests)
    assert neighbours.neighbour_authority({}, command)["validation"] == [
        "cmake --build build",
        TARGET.replace("{target}", "test_both"),
        TARGET.replace("{target}", "test_math"),
    ]


# --- fail closed ----------------------------------------------------------------------


@pytest.mark.parametrize("changed", ["assets/logo.bin", "src/added.c", "CMakeLists.txt"])
def test_an_unmapped_path_runs_the_declared_full_command(repo: Path, changed: str) -> None:
    selection = _select(repo, changed, "src/math.c")  # one unmapped path decides for all
    assert _commands(selection) == [FULL]
    evidence = selection.evidence()
    assert evidence["selection_method"] == native.METHOD_FULL_FALLBACK
    assert evidence["native_test_impact"]["reason"].endswith(changed)


@pytest.mark.parametrize("content", ["not json", "[]", "{}", '[{"file": 1}]'])
def test_an_unusable_database_runs_the_full_command(repo: Path, content: str) -> None:
    _write(repo, {"build/compile_commands.json": content})
    assert _commands(_select(repo, "src/math.c")) == [FULL]


def test_a_declared_but_missing_database_runs_the_full_command(repo: Path) -> None:
    _declare(repo, {**DECLARED, "compile_commands": "out/compile_commands.json"})
    selection = _select(repo, "src/math.c")
    assert _commands(selection) == [FULL]
    assert selection.native.reason.startswith("compile_commands_unreadable:")


def test_a_database_older_than_a_build_file_runs_the_full_command(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        native, "_mtime_ns", lambda path: 2 if path == repo / "src" / "CMakeLists.txt" else 1
    )
    selection = _select(repo, "src/math.c")
    assert _commands(selection) == [FULL]
    assert selection.native.reason.startswith("compile_commands_stale:src/CMakeLists.txt")


def test_a_subset_without_its_command_runs_the_full_command(repo: Path) -> None:
    _declare(repo, {"full_test_command": FULL})
    selection = _select(repo, "src/math.c")
    assert _commands(selection) == [FULL]
    assert selection.native.reason == "target_test_command_undeclared"


@pytest.mark.parametrize("changed", ["assets/logo.bin", "src/math.c", "web/app.js"])
def test_an_undeclared_project_looks_nothing_up_and_says_so(
    repo: Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    looked: list[str] = []
    monkeypatch.setattr(native._Resolver, "resolve", lambda _self, path: looked.append(path))
    monkeypatch.setattr(native, "_graph_closure", lambda _root, path: looked.append(path))
    (repo / PROJECT_MANIFEST_REL).unlink()
    selection = _select(repo, changed)
    assert selection.tests == () and looked == []
    evidence = selection.evidence()
    assert evidence["native_test_impact"]["reason"] == f"full_test_command_undeclared:{changed}"
    assert evidence["selection_method"] != native.METHOD_FULL_FALLBACK  # no full command ran
    assert evidence["selection_reason"] == (
        f"native_test_impact:full_test_command_undeclared:{changed}"
    )


def _recorded_selection(repo: Path, path: str) -> NeighbourSelection:
    """A Python impact-map selection whose map recorded ``path`` at its current content."""
    payload = {
        "schema_id": tis.SCHEMA_ID,
        "digests": {path: tis.content_digest((repo / path).read_bytes())},
    }
    map_path = tis.map_directory(repo) / tis.MAP_FILE_NAME
    _write(repo, {map_path.relative_to(repo).as_posix(): json.dumps(payload)})
    return NeighbourSelection(
        tests=("tests/test_x.py::test_x",), reason="", limit=12,
        lane=neighbours.LANE_IMPACT_MAP, lane_reason="impact_map_fresh:1",
    )


def test_an_undeclared_unrecorded_path_is_named_on_the_receipt(repo: Path) -> None:
    (repo / PROJECT_MANIFEST_REL).unlink()
    _write(repo, {"src/foo.c": "int foo(void) { return 0; }\n"})
    recorded = _recorded_selection(repo, "assets/logo.bin")
    changed = ["assets/logo.bin", "src/foo.c"]
    tiered = neighbours._with_contract_tier(repo, recorded, changed, [], None)
    selection = neighbours._with_dev_budget(tiered, changed, [])
    assert selection.tests == recorded.tests  # no native entry: there is no command to run
    evidence = selection.evidence()
    assert evidence["selection_method"] == native.METHOD_PYTHON_RECORDER
    assert evidence["selection_reason"] == (
        "native_test_impact:full_test_command_undeclared:src/foo.c"
    )
    assert evidence["native_test_impact"]["method"] == native.METHOD_FULL_FALLBACK


def test_an_undeclared_project_with_only_recorded_paths_keeps_its_receipt(repo: Path) -> None:
    (repo / PROJECT_MANIFEST_REL).unlink()
    recorded = _recorded_selection(repo, "assets/logo.bin")
    changed = ["assets/logo.bin"]
    tiered = neighbours._with_contract_tier(repo, recorded, changed, [], None)
    selection = neighbours._with_dev_budget(tiered, changed, [])
    assert selection.tests == recorded.tests
    evidence = selection.evidence()
    assert evidence["selection_method"] == native.METHOD_PYTHON_RECORDER
    assert "selection_reason" not in evidence
    assert "full_test_command_undeclared" not in json.dumps(evidence)


def test_a_failed_merge_refuses_instead_of_dropping_the_native_tests(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_label: str, _commands: Any) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(native, "encode_entry", broken)
    selection = _select(repo, "src/math.c")
    command = neighbours.neighbour_command(selection.tests)
    with pytest.raises(neighbours.WorkspaceError, match="native_test_impact:RuntimeError"):
        neighbours.neighbour_authority({}, command)


@pytest.mark.parametrize(
    "section",
    [
        [], {}, {"full_test_command": ""}, {**DECLARED, "typo": 1},
        {**DECLARED, "target_test_command": "ctest"}, {**DECLARED, "links": {"a b": []}},
        {**DECLARED, "compile_commands": "../outside.json"},
        {**DECLARED, "mapping": [{"paths": ["/abs"], "targets": ["t"]}]},
    ],
)
def test_a_malformed_declaration_refuses_the_run(repo: Path, section: Any) -> None:
    _declare(repo, section)
    selection = _select(repo, "src/math.c")
    command = neighbours.neighbour_command(selection.tests)
    with pytest.raises(neighbours.WorkspaceError, match="native_test_impact:declaration_invalid"):
        neighbours.neighbour_authority({}, command)


def test_the_full_command_is_not_run_twice_when_declared_validation_runs_it(repo: Path) -> None:
    selection = _select(repo, "assets/logo.bin", declared=(FULL,))
    assert selection.tests == ()
    assert selection.evidence()["selection_method"] == native.METHOD_FULL_FALLBACK


# --- Source Graph ---------------------------------------------------------------------


@pytest.fixture
def graph_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """app.js <- view.js <- view.test.js; other.test.js is unrelated."""
    root = tmp_path / "web"
    names = ["src/app.js", "src/view.js", "test/view.test.js", "test/other.test.js", "src/lone.js"]
    _write(root, {name: "// fixture\n" for name in names})
    _declare(root, {"full_test_command": "npm test", "test_file_command": "node --test {test}"})
    database = tmp_path / "graph.sqlite"
    with contextlib.closing(sqlite3.connect(database)) as conn:
        conn.executescript(source_graph.SCHEMA)
        conn.executemany(
            "INSERT INTO files (file_path, language, status, source_hash, indexed_at, "
            "build_revision) VALUES (?, 'javascript', 'ok', '', '', '')",
            [(name,) for name in names],
        )
        conn.executemany(
            "INSERT INTO entities (file_path, kind, name, qualname, line_start, line_end, "
            "evidence_label, extractor, confidence, source_hash, build_revision) "
            "VALUES (?, 'module', ?, ?, 1, 1, '', '', 1, '', '')",
            [(name, name, name) for name in names],
        )
        conn.executemany(
            "INSERT INTO edges (file_path, kind, src_qualname, dst_name, dst_qualname, line, "
            "evidence_label, extractor, confidence, source_hash, build_revision) "
            "VALUES (?, 'imports', ?, ?, ?, 1, '', '', 1, '', '')",
            [
                ("src/view.js", "src/view.js", "./app", "src/app.js"),  # resolved by the index
                ("test/view.test.js", "test/view.test.js", "../src/view.js", None),
            ],
        )
        conn.commit()
    monkeypatch.setattr(source_graph, "resolve_db_path", lambda _root: database)
    monkeypatch.setattr(
        neighbours._advice, "_freshness_states", lambda _root, paths: dict.fromkeys(paths, "fresh")
    )
    monkeypatch.setattr(neighbours._advice, "_related_tests", lambda *_a, **_k: ({}, [], [], 1))
    return root


def test_source_graph_selects_the_reverse_closure(graph_repo: Path) -> None:
    selection = _select(graph_repo, "src/app.js")
    assert _commands(selection) == ["node --test test/view.test.js"]
    assert selection.evidence()["selection_method"] == native.METHOD_SOURCE_GRAPH


def test_a_file_no_test_reaches_runs_the_full_command(graph_repo: Path) -> None:
    selection = _select(graph_repo, "src/lone.js")
    assert _commands(selection) == ["npm test"]
    assert "source_graph_reaches_no_test" in selection.native.reason


def test_a_stale_index_runs_the_full_command(
    graph_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        neighbours._advice, "_freshness_states", lambda _root, paths: dict.fromkeys(paths, "stale")
    )
    assert _commands(_select(graph_repo, "src/app.js")) == ["npm test"]


# --- the Python lanes -----------------------------------------------------------------


def test_a_path_the_recorder_decided_adds_nothing(repo: Path) -> None:
    path = "assets/logo.bin"
    payload = {
        "schema_id": tis.SCHEMA_ID,
        "digests": {path: tis.content_digest((repo / path).read_bytes())},
    }
    map_path = tis.map_directory(repo) / tis.MAP_FILE_NAME
    _write(repo, {map_path.relative_to(repo).as_posix(): json.dumps(payload)})
    recorded = NeighbourSelection(
        tests=("tests/test_x.py::test_x",), reason="", limit=12,
        lane=neighbours.LANE_IMPACT_MAP, lane_reason="impact_map_fresh:1",
    )
    tiered = neighbours._with_contract_tier(repo, recorded, [path], [], None)
    selection = neighbours._with_dev_budget(tiered, [path], [])
    assert selection.tests == recorded.tests
    assert selection.evidence()["selection_method"] == native.METHOD_PYTHON_RECORDER
    # Content the map did not record is not the recorder's to decide.
    _write(repo, {path: "changed\n"})
    stale = neighbours._with_contract_tier(repo, recorded, [path], [], None)
    assert stale.native.method == native.METHOD_FULL_FALLBACK


@pytest.mark.parametrize("lane", [neighbours.LANE_IMPACT_MAP, neighbours.LANE_STRUCTURAL])
def test_a_python_change_only_gains_the_method_name(repo: Path, lane: str) -> None:
    changed = ["src/pkg/mod.py", "docs/guide.md"]
    plain = NeighbourSelection(
        tests=("tests/test_mod.py",), reason="", limit=12, lane=lane, lane_reason="r",
        production_paths=("src/pkg/mod.py",), related_count=1,
    )
    tiered = neighbours._with_contract_tier(repo, plain, changed, [], None)
    assert tiered is plain
    selection = neighbours._with_dev_budget(tiered, changed, [])
    before = neighbours._apply_dev_budget(plain, changed, [])
    assert selection == before and before == selection and hash(selection) == hash(before)
    evidence = selection.evidence()
    method = evidence.pop("selection_method")
    assert method == {
        neighbours.LANE_IMPACT_MAP: "python_recorder", neighbours.LANE_STRUCTURAL: "source_graph",
    }[lane]
    assert evidence == before.evidence()


def test_a_pytest_command_is_unchanged() -> None:
    command = neighbours.neighbour_command(["tests/test_a.py::test_x"])
    assert neighbours.neighbour_authority({"task_id": "t"}, command) == {
        "task_id": "t", "validation": [command],
    }


def test_native_entries_survive_the_development_budget(repo: Path) -> None:
    plan = native.plan_native(repo, ["src/math.c"])
    wide = NeighbourSelection(
        tests=tuple(f"tests/test_{index}.py" for index in range(40)), reason="", limit=12,
        lane=neighbours.LANE_STRUCTURAL, lane_reason="r",
    )
    selection = neighbours._with_dev_budget(native.with_plan(wide, plan), ["src/math.c"], [])
    assert len(_commands(selection)) == 2
    assert selection.deferred_tests
    assert not any(native.is_native_entry(test) for test in selection.deferred_tests)


# --- running the selection ------------------------------------------------------------


class _Runner:
    """The accept's command runner: every command runs, then any red one raises."""

    def __init__(self, red: frozenset[str] = frozenset(), pytest_red: str = "") -> None:
        self.red = red
        self.pytest_red = pytest_red
        self.calls: list[list[str]] = []

    def __call__(self, _workspace: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        commands = list(authority["validation"])
        self.calls.append(commands)
        rows = []
        for command in commands:
            failed = command in self.red or ("-m pytest" in command and bool(self.pytest_red))
            tail = f"FAILED {self.pytest_red}" if "-m pytest" in command and failed else ""
            rows.append({"command": command, "returncode": int(failed), "stdout_tail": tail})
        if any(row["returncode"] for row in rows):
            raise neighbours.ValidationRunError("validation_failed", rows)
        return rows


@pytest.fixture
def lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        neighbours.host_heavy_slots, "hold", lambda *_a, **_k: contextlib.nullcontext(None)
    )
    monkeypatch.setattr(neighbours, "request_impact_refresh", lambda *_a, **_k: {})


def _finalize(repo: Path, runner: _Runner, *changed: str) -> Any:
    return neighbours.run_finalization_neighbours(
        repo, list(changed), {}, [], run=runner,
        workspace=SimpleNamespace(path=repo, repo=repo), route_metadata={},
    )


@pytest.mark.parametrize("broken", ["src/math.c", "src/text.c", ""])
def test_the_subset_gives_the_full_runs_verdict(repo: Path, lane: None, broken: str) -> None:
    changed = broken or "src/math.c"
    red = {
        TARGET.replace("{target}", name) for name, sources in TARGETS.items() if broken in sources
    }
    subset = _Runner(frozenset(red | ({FULL} if red else set())))
    record = _finalize(repo, subset, changed)
    assert record["selection_method"] == "compile_commands"
    assert len(subset.calls[0]) == 2 < len(TARGETS)  # the third test is not run

    (repo / "build/compile_commands.json").unlink()
    _declare(repo, {**DECLARED, "compile_commands": "build/compile_commands.json"})
    full = _finalize(repo, _Runner(subset.red), changed)
    assert full["selection_method"] == "full_fallback"
    assert record["passed"] is full["passed"] is (not broken)


def test_a_native_failure_is_not_rerun_away_by_a_flaky_pytest_node(
    repo: Path, lane: None
) -> None:
    node = "tests/test_x.py::test_x"
    plan = native.plan_native(repo, ["tests/test_math.c"])
    plain = NeighbourSelection(
        tests=("tests/test_x.py",), reason="", limit=12,
        lane=neighbours.LANE_STRUCTURAL, lane_reason="r",
    )
    selection = native.with_native_entries(native.with_plan(plain, plan), [])
    command = TARGET.replace("{target}", "test_math")
    runner = _Runner(frozenset({command}), pytest_red=node)
    with pytest.raises(neighbours.WorkspaceError, match="node_outside_selection"):
        neighbours.run_neighbour_tests(
            selection, {}, run=runner,
            workspace=SimpleNamespace(path=repo, repo=repo), route_metadata={},
        )
    assert len(runner.calls) == 1  # no pytest-only rerun
    assert runner.calls[0][0] == command and "tests/test_x.py" in runner.calls[0][1]
    # The post-accept sweep rebuilds a selection from the bare strings.
    queued = replace(plain, tests=tuple(sorted(selection.tests)))
    assert neighbours.run_neighbour_tests(
        queued, {}, run=(green := _Runner()),
        workspace=SimpleNamespace(path=repo, repo=repo), route_metadata={},
    )["validation"]
    assert green.calls == runner.calls
