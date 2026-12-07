"""NF-2026-01130: neighbours that reach a change through a fake; changed tests that only skip.

Reproduction, recorded against the live Source Graph index on 2026-12-02 (git was not
runnable in the worker sandbox and the canonical tests/ tree is read-denied there, so the
selector's own inputs -- testmap, call edges, file text -- were queried instead):

* e5b470bd changed ``core.supersede_task``. tests/test_server.py was NOT selected.
  Node lane: ``supersede_task <- server.aiworkhub_task_supersede <-
  server.aiworkhub_manager_task_supersede <- test`` is three hops. The first edge is an
  unresolved INFERRED one; ``_calls_edges_and_unattributed_count`` attributes it because
  ``supersede_task`` has a single non-test definition, so the walk reaches the second
  production caller at hop 2 and ``_symbol_nodes`` falls back (``depth_exceeded``; were the
  name ambiguous it would be ``unattributed``, also a file fallback) and the file lane
  decides. Node narrowing did not drop it. File lane: testmap for core.py relates 126 test files and
  test_server.py is not in its top 40, so ``MAX_NEIGHBOUR_TESTS = 12`` drops it. Direct
  tier: the file imports ``server``, never ``core`` (``server.core`` / bare setattr
  names), so ``binds_module`` is False. Dropped at FILE level by every lane.
* 71de7c61 changed ``process_launcher_quality_reviewer.prepared_quality_review``.
  tests/test_quality_reviewer_launch_reservation.py was NOT selected. testmap returns 0
  related tests and the symbol has 0 incoming call edges: process_launcher imports it as
  ``_qr_prepared_quality_review`` behind ``ProcessManager._prepared_quality_review``. The
  test file never spells ``process_launcher_quality_reviewer`` (0 bodygrep hits), it
  imports ``process_launcher`` and monkeypatches ``"_prepared_quality_review"``. Node
  lane ``no_test_callers``, file lane empty, direct tier blind: dropped at FILE level.

After the fix the reach tier selects both files whole (``reach``). The fixture repos
below copy each shape -- the import lines and setattr spellings -- and pin which step
dropped the file (``_with_reach`` disabled) and that it is selected after the fix.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_direct as direct
from aiworkhub import accept_neighbour_nodes as nodes
from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import card_contract_advice
from aiworkhub import source_graph as sg
from aiworkhub.validation_skip_audit import env_skip_row_fields

# --- fixture repos ----------------------------------------------------------------------

CORE = "src/hub/core.py"
SERVER = "src/hub/server.py"
TEST_SERVER = "tests/test_server.py"
TEST_CORE_PLAN = "tests/test_core_plan.py"
QR = "src/hub/process_launcher_quality_reviewer.py"
LAUNCHER = "src/hub/process_launcher.py"
TEST_RESERVATION = "tests/test_quality_reviewer_launch_reservation.py"

CORE_TEXT = (
    "def repo_root():\n"
    "    return '.'\n"
    "\n"
    "\n"
    "def supersede_task(task_id):\n"
    "    return {'ok': True, 'task': task_id}\n"
)
CORE_CANDIDATE = CORE_TEXT.replace("{'ok': True,", "{'ok': bool(repo_root()),")
SERVER_TEXT = (
    "from . import core\n"
    "\n"
    "\n"
    "def hub_task_supersede(task_id):\n"
    "    return core.supersede_task(task_id)\n"
    "\n"
    "\n"
    "def hub_manager_task_supersede(task_id):\n"
    "    return hub_task_supersede(task_id)\n"
    "\n"
    "\n"
    "def other_tool():\n"
    "    return None\n"
)
TEST_SERVER_TEXT = (
    "from hub import server\n"
    "\n"
    "\n"
    "def test_manager_archive_and_supersede_use_verified_manager_actor(\n"
    "    monkeypatch, tmp_path\n"
    "):\n"
    "    monkeypatch.setattr(server.core, 'repo_root', lambda: tmp_path)\n"
    "    assert server.hub_manager_task_supersede('T')['ok'] is True\n"
)
QR_TEXT = (
    "def prepared_quality_review(manager, request_id):\n"
    "    return {'prepared': request_id}\n"
)
QR_CANDIDATE = (
    "def prepared_quality_review(manager, request_id):\n"
    "    if not isinstance(request_id, str):\n"
    "        raise ValueError('fail closed')\n"
    "    return {'prepared': request_id}\n"
)
LAUNCHER_TEXT = (
    "from .process_launcher_quality_reviewer import (\n"
    "    prepared_quality_review as _qr_prepared_quality_review,\n"
    ")\n"
    "\n"
    "\n"
    "class ProcessManager:\n"
    "    def _prepared_quality_review(self, request_id):\n"
    "        return _qr_prepared_quality_review(self, request_id)\n"
    "\n"
    "    def launch_quality_reviewer(self, request_id):\n"
    "        return self._prepared_quality_review(request_id)\n"
)
TEST_RESERVATION_TEXT = (
    "import pytest\n"
    "\n"
    "from hub import process_launcher\n"
    "\n"
    "\n"
    "def test_launch_quality_reviewer_is_idempotent_for_live_reservation(monkeypatch):\n"
    "    manager = process_launcher.ProcessManager()\n"
    "    monkeypatch.setattr(\n"
    "        manager,\n"
    "        '_prepared_quality_review',\n"
    "        lambda *_args, **_kwargs: pytest.fail('must not prepare a duplicate reviewer'),\n"
    "    )\n"
    "\n"
    "\n"
    "def test_launch_with_a_fake_packet():\n"
    "    manager = process_launcher.ProcessManager()\n"
    "    assert manager.launch_quality_reviewer(object())\n"
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(
    tmp_path: Path, files: dict[str, str], candidate: dict[str, str]
) -> tuple[Path, Path]:
    """Canonical repo and a candidate copy that differs only in ``candidate``."""
    root, cand = tmp_path / "repo", tmp_path / "candidate"
    for side in (root, cand):
        for relative, text in files.items():
            _write(side / relative, text)
    for relative, text in candidate.items():
        _write(cand / relative, text)
    return root, cand


def _db(entities: list[tuple[Any, ...]], edges: list[tuple[Any, ...]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(sg.SCHEMA)
    conn.executemany(
        "INSERT INTO entities (file_path, kind, name, qualname, line_start, line_end, "
        "evidence_label, extractor, confidence, source_hash, build_revision) "
        "VALUES (?, ?, ?, ?, ?, ?, 'ast', 'python', 1.0, 'h', 'r')",
        entities,
    )
    conn.executemany(
        "INSERT INTO edges (file_path, kind, src_qualname, dst_name, dst_qualname, line, "
        "evidence_label, extractor, confidence, source_hash, build_revision) "
        "VALUES (?, 'calls', ?, ?, ?, 1, 'ast', 'python', 1.0, 'h', 'r')",
        edges,
    )
    return conn


def _fake_index(
    monkeypatch: pytest.MonkeyPatch,
    related: list[tuple[str, int]],
    entities: list[tuple[Any, ...]],
    edges: list[tuple[Any, ...]],
) -> None:
    """A fresh testmap answering ``related`` and a call-edge index for the node lane."""

    def fake_states(root: Path, paths: Any) -> dict[str, str]:
        return {path: "fresh" for path in paths}

    def fake_query(root: Path, mode: str, query: str, budget: int = 64, **_: Any) -> Any:
        rows = [{"file_path": path, "score": score, "reasons": []} for path, score in related]
        return {"scope": "query_matches", "related_tests": rows, "truncated": False}

    monkeypatch.setattr(card_contract_advice, "_freshness_states", fake_states)
    monkeypatch.setattr(sg, "analytics_query", fake_query)
    monkeypatch.setattr(nodes, "_connect", lambda _root: _db(entities, edges))


def _without_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    """The selector as it was before NF-2026-01130."""
    monkeypatch.setattr(neighbours, "_with_reach", lambda root, selection, *_a, **_k: selection)


# --- e5b470bd: reached through a re-exporting module and ``server.core`` -------------------

SUPERSEDE_TEST = "test_manager_archive_and_supersede_use_verified_manager_actor"
SUPERSEDE_ENTITIES = [
    (CORE, "function", "repo_root", f"{CORE}::repo_root", 1, 2),
    (CORE, "function", "supersede_task", f"{CORE}::supersede_task", 5, 6),
    (SERVER, "function", "hub_task_supersede", f"{SERVER}::hub_task_supersede", 4, 5),
    (SERVER, "function", "hub_manager_task_supersede",
     f"{SERVER}::hub_manager_task_supersede", 8, 9),
    (TEST_SERVER, "function", SUPERSEDE_TEST, f"{TEST_SERVER}::{SUPERSEDE_TEST}", 4, 8),
    (TEST_CORE_PLAN, "function", "test_supersede_task_direct",
     f"{TEST_CORE_PLAN}::test_supersede_task_direct", 4, 5),
]
SUPERSEDE_EDGES = [
    (TEST_CORE_PLAN, f"{TEST_CORE_PLAN}::test_supersede_task_direct", "supersede_task",
     f"{CORE}::supersede_task"),
    (SERVER, f"{SERVER}::hub_task_supersede", "supersede_task", f"{CORE}::supersede_task"),
    (SERVER, f"{SERVER}::hub_manager_task_supersede", "hub_task_supersede",
     f"{SERVER}::hub_task_supersede"),
    (TEST_SERVER, f"{TEST_SERVER}::{SUPERSEDE_TEST}", "hub_manager_task_supersede",
     f"{SERVER}::hub_manager_task_supersede"),
]


def _supersede_repo(tmp_path: Path) -> tuple[Path, Path]:
    return _repo(
        tmp_path,
        {
            "src/hub/__init__.py": "",
            CORE: CORE_TEXT,
            SERVER: SERVER_TEXT,
            TEST_SERVER: TEST_SERVER_TEXT,
            TEST_CORE_PLAN: (
                "from hub import core\n\n\ndef test_supersede_task_direct():\n"
                "    assert core.supersede_task('T')['ok']\n"
            ),
            # Binds the re-exporter but names nothing of the change: never selected.
            "tests/test_server_other.py": (
                "from hub import server\n\n\ndef test_other():\n"
                "    assert server.other_tool() is None\n"
            ),
            # Names the changed function but binds nothing of the package: never selected.
            "tests/test_lookalike.py": (
                "def supersede_task():\n    return 1\n\n\ndef test_lookalike():\n"
                "    assert supersede_task() == 1\n"
            ),
        },
        {CORE: CORE_CANDIDATE},
    )


# The live index records server's call to ``supersede_task`` as an unresolved INFERRED
# edge (no ``dst_qualname``); with a single non-test definition it is attributed anyway.
SUPERSEDE_EDGES_UNRESOLVED = [
    (file, src, name, None if file == SERVER and name == "supersede_task" else dst)
    for file, src, name, dst in SUPERSEDE_EDGES
]


@pytest.mark.parametrize(
    "edges", [SUPERSEDE_EDGES, SUPERSEDE_EDGES_UNRESOLVED], ids=["resolved", "unresolved"]
)
def test_e5b470bd_shape_was_dropped_at_file_level_before_the_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edges: list[tuple[Any, ...]]
) -> None:
    root, candidate = _supersede_repo(tmp_path)
    _fake_index(monkeypatch, [(TEST_CORE_PLAN, 90)], SUPERSEDE_ENTITIES, edges)
    real_with_reach = neighbours._with_reach
    _without_reach(monkeypatch)
    before = neighbours.select_neighbour_tests(root, [CORE], [], candidate_root=candidate)
    evidence = before.evidence()
    # Node lane: a production caller at hop 2 -> file fallback, so narrowing dropped nothing.
    assert evidence["selection_mode"] == "file_fallback"
    assert evidence["fallback_reasons"] == [{"path": CORE, "reason": "depth_exceeded"}]
    # File lane holds only the testmap file; the direct tier sees no import of hub.core.
    assert before.tests == (TEST_CORE_PLAN,)
    assert before.direct == (TEST_CORE_PLAN,)
    monkeypatch.setattr(neighbours, "_with_reach", real_with_reach)
    after = neighbours.select_neighbour_tests(root, [CORE], [], candidate_root=candidate)
    # NF-2026-02540: every site lies inside one test node, so that node is appended.
    assert after.tests == (TEST_CORE_PLAN, SUPERSEDE_NODE) and after.reach == (SUPERSEDE_NODE,)


SUPERSEDE_NODE = f"{TEST_SERVER}::{SUPERSEDE_TEST}"


def test_e5b470bd_shape_is_selected_whole_after_the_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _supersede_repo(tmp_path)
    _fake_index(monkeypatch, [(TEST_CORE_PLAN, 90)], SUPERSEDE_ENTITIES, SUPERSEDE_EDGES)
    after = neighbours.select_neighbour_tests(root, [CORE], [], candidate_root=candidate)
    # NF-2026-02540: selected at node level -- the reaching node, not the whole file.
    assert after.tests == (TEST_CORE_PLAN, SUPERSEDE_NODE)
    assert after.reach == (SUPERSEDE_NODE,)
    evidence = after.evidence()
    assert evidence["reach"] == [SUPERSEDE_NODE]
    assert evidence["reach_folded"] == [] and evidence["reach_omitted"] == 0
    assert evidence["omitted"] == 0  # the reach tier is outside the ranked count
    assert not any(test.startswith("tests/test_server_other.py") for test in after.tests)
    assert not any(test.startswith("tests/test_lookalike.py") for test in after.tests)
    # Without a candidate tree the changed names are unknown, yet ``server.core`` still
    # names the changed module through its re-exporter (a file the direct tier does not
    # own, so its reaching node is enough).
    no_tree = neighbours.select_neighbour_tests(root, [CORE], [])
    assert no_tree.reach == (SUPERSEDE_NODE,)
    # A declared run that already names the file is not run twice.
    named = neighbours.select_neighbour_tests(
        root, [CORE], [f"python -m pytest -q {TEST_SERVER}"], candidate_root=candidate
    )
    assert named.reach == ()
    assert not any(test.split("::", 1)[0] == TEST_SERVER for test in named.tests)


# --- 71de7c61: reached through an aliased import and a monkeypatched private wrapper -----

QR_ENTITIES = [
    (QR, "function", "prepared_quality_review", f"{QR}::prepared_quality_review", 1, 2),
]


def _reservation_repo(tmp_path: Path) -> tuple[Path, Path]:
    return _repo(
        tmp_path,
        {
            "src/hub/__init__.py": "",
            QR: QR_TEXT,
            LAUNCHER: LAUNCHER_TEXT,
            TEST_RESERVATION: TEST_RESERVATION_TEXT,
            "tests/test_launcher_other.py": (
                "from hub import process_launcher\n\n\ndef test_other():\n"
                "    assert process_launcher.ProcessManager\n"
            ),
        },
        {QR: QR_CANDIDATE},
    )


def test_71de7c61_shape_was_dropped_at_file_level_before_the_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _reservation_repo(tmp_path)
    _fake_index(monkeypatch, [], QR_ENTITIES, [])
    _without_reach(monkeypatch)
    before = neighbours.select_neighbour_tests(root, [QR], [], candidate_root=candidate)
    assert before.tests == ()
    assert before.reason == "no_related_tests"  # testmap relates nothing to the module
    evidence = before.evidence()
    assert evidence["fallback_reasons"] == [{"path": QR, "reason": "no_test_callers"}]
    assert before.direct == ()  # nothing imports process_launcher_quality_reviewer


def test_71de7c61_shape_is_selected_whole_after_the_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _reservation_repo(tmp_path)
    _fake_index(monkeypatch, [], QR_ENTITIES, [])
    after = neighbours.select_neighbour_tests(root, [QR], [], candidate_root=candidate)
    # NF-2026-02540: the stub site lies inside one test node; only that node runs.
    reservation_node = (
        f"{TEST_RESERVATION}::test_launch_quality_reviewer_is_idempotent_for_live_reservation"
    )
    assert after.tests == (reservation_node,)
    assert after.reach == (reservation_node,)
    assert f"{TEST_RESERVATION}::test_launch_with_a_fake_packet" not in after.tests
    assert not any(test.startswith("tests/test_launcher_other.py") for test in after.tests)


def test_reexporter_scan_records_the_import_alias(tmp_path: Path) -> None:
    root, _candidate = _reservation_repo(tmp_path)
    sources = [
        (LAUNCHER, root / LAUNCHER),
        (QR, root / QR),
        ("src/hub/__init__.py", root / "src/hub/__init__.py"),
    ]
    reexporters, module_aliases, name_aliases = direct.scan_reexporters(
        sources, ("hub.process_launcher_quality_reviewer",),
        frozenset({"prepared_quality_review"}), workers=1,
    )
    assert reexporters == ("hub.process_launcher",)
    assert module_aliases == frozenset()
    assert name_aliases == frozenset({"_qr_prepared_quality_review"})


# --- node narrowing never drops a node it cannot prove unrelated ------------------------

MOD = "src/pkg/mod.py"
TEST_MOD = "tests/test_mod.py"
MOD_TEXT = (
    "def helper_value():\n"
    "    return 2\n"
    "\n"
    "\n"
    "def wrapper():\n"
    "    return globals()['helper_value']()\n"
)
TEST_MOD_FAKE = (
    "from pkg import mod\n"
    "\n"
    "\n"
    "def test_direct():\n"
    "    assert mod.helper_value() == 2\n"
    "\n"
    "\n"
    "def test_through_fake(monkeypatch):\n"
    "    monkeypatch.setattr(mod, 'helper_value', lambda: 3)\n"
    "    assert mod.wrapper() == 3\n"
)
TEST_MOD_PLAIN = "from pkg import mod\n\n\ndef test_direct():\n    assert mod.helper_value() == 2\n"
MOD_ENTITIES = [
    (MOD, "function", "helper_value", f"{MOD}::helper_value", 1, 2),
    (MOD, "function", "wrapper", f"{MOD}::wrapper", 5, 6),
    (TEST_MOD, "function", "test_direct", f"{TEST_MOD}::test_direct", 4, 5),
    (TEST_MOD, "function", "test_through_fake", f"{TEST_MOD}::test_through_fake", 8, 10),
]
MOD_EDGES = [(TEST_MOD, f"{TEST_MOD}::test_direct", "helper_value", f"{MOD}::helper_value")]


def _mod_repo(tmp_path: Path, test_text: str) -> tuple[Path, Path]:
    return _repo(
        tmp_path,
        {"src/pkg/__init__.py": "", MOD: MOD_TEXT, TEST_MOD: test_text},
        {MOD: MOD_TEXT.replace("return 2", "return 2 + 0")},
    )


def test_a_node_reaching_through_a_fake_folds_the_file_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _mod_repo(tmp_path, TEST_MOD_FAKE)
    _fake_index(monkeypatch, [(TEST_MOD, 90)], MOD_ENTITIES, MOD_EDGES)
    _without_reach(monkeypatch)
    before = neighbours.select_neighbour_tests(root, [MOD], [], candidate_root=candidate)
    # Node-level narrowing kept only the node whose body calls the changed function.
    assert before.tests == (f"{TEST_MOD}::test_direct",)
    monkeypatch.undo()
    _fake_index(monkeypatch, [(TEST_MOD, 90)], MOD_ENTITIES, MOD_EDGES)
    after = neighbours.select_neighbour_tests(root, [MOD], [], candidate_root=candidate)
    assert after.tests == (TEST_MOD,)
    assert after.reach == (TEST_MOD,) and after.reach_folded == (TEST_MOD,)
    evidence = after.evidence()
    assert evidence["selection_mode"] == "node" and evidence["node_count"] == 0
    assert evidence["omitted"] == 0


def test_node_ids_stay_when_every_site_is_inside_a_selected_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _mod_repo(tmp_path, TEST_MOD_PLAIN)
    _fake_index(monkeypatch, [(TEST_MOD, 90)], MOD_ENTITIES[:3], MOD_EDGES)
    selection = neighbours.select_neighbour_tests(root, [MOD], [], candidate_root=candidate)
    assert selection.tests == (f"{TEST_MOD}::test_direct",)
    assert selection.reach == () and "reach" not in selection.evidence()


# --- the changed-name diff ----------------------------------------------------------------


def test_changed_symbols_names_functions_methods_and_bindings() -> None:
    old = (
        "X = 1\n\nclass Box:\n    def volume(self):\n        return 1\n\n"
        "def factor():\n    return 1\n"
    )
    assert direct.changed_symbols(old, old.replace("return 1\n\ndef", "return 2\n\ndef")) == (
        frozenset({"volume"}), ""
    )
    # A distinctive method that gains a line marks only itself, never its class.
    grown = old.replace("        return 1\n\ndef", "        y = 1\n        return y\n\ndef")
    assert direct.changed_symbols(old, grown) == (frozenset({"volume"}), "")
    # A changed binding whose only names are too short to spell is unnamed too.
    assert direct.changed_symbols(old, old.replace("X = 1", "X = 2")) == (
        frozenset({"X"}), "unnamed_change"
    )
    assert direct.changed_symbols(old, old + "print(X)\n") == (frozenset(), "module_level")
    assert direct.changed_symbols(None, "def gadget():\n    pass\n") == (
        frozenset({"gadget"}), ""
    )
    names, problem = direct.changed_symbols(old, "def (:\n")
    assert names == frozenset() and problem == "unparseable:SyntaxError"


def test_short_names_never_tie_a_test_to_a_change() -> None:
    found = direct.reach_names({"run", "_get", "__init__", "supersede_task", "_prepared_x_y"})
    assert found == frozenset({"supersede_task", "prepared_x_y"})


@pytest.mark.parametrize("method", ["__init__", "run"])
def test_a_dunder_or_short_method_change_names_its_class(method: str) -> None:
    old = f"class Reservation:\n    def {method}(self):\n        self.x = 1\n"
    names, problem = direct.changed_symbols(old, old.replace("self.x = 1", "self.x = 2"))
    assert direct.reach_names(names) == frozenset({"Reservation"})
    assert problem == ""


def test_a_change_no_site_could_spell_is_unnamed() -> None:
    old = "def run():\n    return 1\n"
    names, problem = direct.changed_symbols(old, old.replace("return 1", "return 2"))
    assert direct.reach_names(names) == frozenset() and problem == "unnamed_change"
    # A short class whose dunder changed names nothing either.
    box = "class Box:\n    def __init__(self):\n        self.x = 1\n"
    assert direct.changed_symbols(box, box.replace("= 1", "= 2"))[1] == "unnamed_change"
    # Several problems are all reported.
    both = direct.changed_symbols(old, old.replace("return 1", "return 2") + "print(1)\n")
    assert both[1] == "module_level,unnamed_change"


def test_an_unparseable_change_nothing_reaches_still_records_the_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _repo(
        tmp_path,
        {
            "src/pkg/__init__.py": "",
            MOD: MOD_TEXT,
            "tests/test_unrelated.py": "def test_unrelated():\n    assert True\n",
        },
        {MOD: "def (:\n"},
    )
    _fake_index(monkeypatch, [], [], [])
    selection = neighbours.select_neighbour_tests(root, [MOD], [], candidate_root=candidate)
    assert selection.reach == () and selection.tests == ()
    assert "unparseable:" in selection.reach_reason
    assert f"unparseable:SyntaxError:{MOD}" in selection.reach_reason.split(";")
    assert selection.evidence()["reach_reason"] == selection.reach_reason


# --- an added test skipped in every lane is unexecuted, not a passing neighbour ---------

REAL_OS = "tests/test_real_os.py"
REAL_OS_TEXT = (
    "import os\n"
    "\n"
    "import pytest\n"
    "\n"
    "\n"
    "@pytest.mark.skipif(os.name != 'nt', reason='requires Windows')\n"
    "def test_real_os_pipe():\n"
    "    assert True\n"
    "\n"
    "\n"
    "@pytest.mark.skipif(os.name != 'nt', reason='requires Windows')\n"
    "def test_real_os_job():\n"
    "    assert True\n"
)
SKIP_LINES = (
    "..ss\n"
    "==== short test summary info ====\n"
    f"SKIPPED [1] {REAL_OS}:6: requires Windows\n"
    f"SKIPPED [1] {REAL_OS}:11: requires Windows\n"
    "2 passed, 2 skipped in 0.10s\n"
)


def _row(stdout: str, outcomes: dict[str, int]) -> dict[str, Any]:
    return {"returncode": 0, "stdout_tail": stdout, "stderr_tail": "", "pytest_outcomes": outcomes}


def _selection(*tests: str, changed: tuple[str, ...] = (REAL_OS,)) -> Any:
    return neighbours.NeighbourSelection(tests=tests, reason="", limit=12, changed_tests=changed)


def _run(tmp_path: Path, selection: Any, rows: list[dict[str, Any]]) -> dict[str, Any]:
    _write(tmp_path / REAL_OS, REAL_OS_TEXT)
    return neighbours.run_neighbour_tests(
        selection, {}, run=lambda *_: rows, workspace=SimpleNamespace(path=str(tmp_path)),
        route_metadata={},
    )


def test_an_added_test_skipped_in_every_row_is_reported_unexecuted(tmp_path: Path) -> None:
    selection = _selection("tests/test_a.py", REAL_OS)
    evidence = _run(tmp_path, selection, [_row(SKIP_LINES, {"passed": 2, "skipped": 2})])
    assert evidence["unexecuted"] == [{
        "test": REAL_OS,
        "nodes": [f"{REAL_OS}::test_real_os_job", f"{REAL_OS}::test_real_os_pipe"],
        "reasons": ["requires Windows"],
    }]
    assert evidence["passed_neighbours"] == ["tests/test_a.py"]


def test_a_test_run_alone_that_only_skips_is_unexecuted(tmp_path: Path) -> None:
    evidence = _run(
        tmp_path, _selection(REAL_OS), [_row("ss\n2 skipped in 0.01s\n", {"skipped": 2})]
    )
    assert [row["test"] for row in evidence["unexecuted"]] == [REAL_OS]
    assert evidence["passed_neighbours"] == []


def test_an_env_skipped_row_of_an_added_test_is_unexecuted(tmp_path: Path) -> None:
    skips = [
        {"location": f"{REAL_OS}:6", "count": 1, "reason": "requires host AppContainer"},
        {"location": f"{REAL_OS}:11", "count": 1, "reason": "requires host AppContainer"},
    ]
    row = {**_row("", {"passed": 1, "skipped": 2}), **env_skip_row_fields(skips)}
    evidence = _run(tmp_path, _selection("tests/test_a.py", REAL_OS), [row])
    assert evidence["env_skipped"] == skips
    assert evidence["unexecuted"][0]["reasons"] == ["requires host AppContainer"]
    assert evidence["passed_neighbours"] == ["tests/test_a.py"]


def test_unchanged_or_partly_run_files_keep_todays_reading(tmp_path: Path) -> None:
    unchanged = _selection("tests/test_a.py", REAL_OS, changed=())
    evidence = _run(tmp_path, unchanged, [_row(SKIP_LINES, {"passed": 2, "skipped": 2})])
    assert "unexecuted" not in evidence and "passed_neighbours" not in evidence
    one_skip = f"SKIPPED [1] {REAL_OS}:6: requires Windows\n3 passed, 1 skipped in 0.1s\n"
    partly = _run(
        tmp_path, _selection("tests/test_a.py", REAL_OS),
        [_row(one_skip, {"passed": 3, "skipped": 1})],
    )
    assert "unexecuted" not in partly and "unexecuted_unknown" not in partly


def test_skips_the_report_cannot_place_are_unknown_never_passed(tmp_path: Path) -> None:
    truncated = _run(
        tmp_path, _selection("tests/test_a.py", REAL_OS),
        [_row("2 passed, 2 skipped in 0.1s\n", {"passed": 2, "skipped": 2})],
    )
    assert truncated["unexecuted_unknown"] == [REAL_OS]
    assert "unexecuted" not in truncated
    assert truncated["passed_neighbours"] == ["tests/test_a.py"]


def test_the_selection_records_the_changed_tests_without_changing_equality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _mod_repo(tmp_path, TEST_MOD_PLAIN)
    _fake_index(monkeypatch, [(TEST_MOD, 90)], MOD_ENTITIES[:3], MOD_EDGES)
    with_test = neighbours.select_neighbour_tests(
        root, [MOD, REAL_OS, "docs/x.md"], [], candidate_root=candidate
    )
    assert with_test.changed_tests == (REAL_OS,)
    assert "changed_tests" not in with_test.evidence()
    plain = neighbours.select_neighbour_tests(root, [MOD], [], candidate_root=candidate)
    assert with_test == plain
