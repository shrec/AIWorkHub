"""NF-2026-02971: a hub module's cap overflow never drops another changed module's importers.

Commit 57bc99c6 changed ``process_launcher.py`` (the hub: 160+ direct importers),
``process_launcher_ext12.py`` and ``process_launcher_launch_isolated.py``. Its accept did
not run ``tests/test_process_launcher_appcontainer_spec.py``, a direct importer of
``process_launcher_launch_isolated`` that calls ``launch_isolated``; 12 tests went red on
canonical. The tier that dropped it:

* the hub's whole-file reach adds overflowed ``REACH_CAP``, so ``select_neighbour_tests``
  handed the direct tier no candidate tree (NF-2026-02540 fail-closed rule) and the
  ``direct_unrelated`` filter never ran;
* the direct tier then pooled the importers of all three modules, ranked them by testmap
  score and cut the pool at ``DIRECT_IMPORTER_CAP`` -- one cap shared with the hub. The
  hub's high-scoring importers filled it and the spec file (score 0 for the hub) fell out
  as part of ``direct_importer_cap:64:omitted=N``.

The fix: a changed module with more importers than the cap is a hub, and only the files
that bind nothing but hubs are ranked and cut. Every importer of a non-hub changed module
is kept outside the cap. This file rebuilds that shape with a cap of 4. The live
reproduction against 57bc99c6's parent could not run here: the worker sandbox is a
sparse checkout without that test file.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_direct as direct_mod
from aiworkhub import accept_neighbour_nodes as nodes
from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import card_contract_advice
from aiworkhub import source_graph as sg

HUB_MOD = "src/aiworkhub/process_launcher.py"
EXT_MOD = "src/aiworkhub/process_launcher_ext12.py"
ISO_MOD = "src/aiworkhub/process_launcher_launch_isolated.py"
CHANGED = (HUB_MOD, EXT_MOD, ISO_MOD)
HUB = "aiworkhub.process_launcher"
EXT = "aiworkhub.process_launcher_ext12"
ISO = "aiworkhub.process_launcher_launch_isolated"
SOURCES = {
    "src/aiworkhub/__init__.py": "",
    HUB_MOD: "def hub_entry_point():\n    return 1\n",
    EXT_MOD: "def ext12_helper():\n    return 2\n",
    ISO_MOD: (
        "def launch_isolated():\n    return 3\n\n\n"
        "def isolation_profile():\n    return 4\n"
    ),
}
CAP = 4
# The hub's importers: each names the hub's changed function in a helper, outside every
# test node, so with a candidate tree the reach tier must add them as whole files.
HUBS = tuple(f"tests/test_pl_hub_{index}.py" for index in range(6))
HUB_TEXT = (
    "from aiworkhub import process_launcher\n\n\n"
    "def _helper():\n    return process_launcher.hub_entry_point()\n\n\n"
    "def test_hub():\n    assert _helper() == 1\n"
)
# Binds the hub AND the non-hub ext12 module: it is an ext12 importer, so it stays.
BOTH = "tests/test_pl_both_ext12.py"
BOTH_TEXT = (
    "from aiworkhub import process_launcher, process_launcher_ext12\n\n\n"
    "def test_both():\n    assert process_launcher_ext12.ext12_helper() == 2\n"
)
# The file 57bc99c6's accept missed: it imports the non-hub module and calls launch_isolated.
SPEC = "tests/test_process_launcher_appcontainer_spec.py"
SPEC_TEXT = (
    "from aiworkhub import process_launcher_launch_isolated as isolated\n\n\n"
    "def test_launch_isolated_spec():\n    assert isolated.launch_isolated() == 3\n"
)
TESTS = {**{path: HUB_TEXT for path in HUBS}, BOTH: BOTH_TEXT, SPEC: SPEC_TEXT}
# The testmap relates only the hub's importers, all above the two non-hub importers.
SCORES = {HUB_MOD: tuple((path, 90 - index) for index, path in enumerate(HUBS))}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _tree(root: Path) -> Path:
    for relative, text in {**SOURCES, **TESTS}.items():
        _write(root / relative, text)
    return root


def _candidate(tmp_path: Path) -> tuple[Path, Path]:
    """The parent tree and 57bc99c6's shape: the hub's function and an unrelated
    ``launch_isolated`` module function change; ``launch_isolated`` itself does not."""
    root, candidate = _tree(tmp_path / "repo"), _tree(tmp_path / "candidate")
    _write(candidate / HUB_MOD, SOURCES[HUB_MOD].replace("return 1", "return 1 + 0"))
    _write(candidate / ISO_MOD, SOURCES[ISO_MOD].replace("return 4", "return 4 + 0"))
    return root, candidate


def _empty_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(sg.SCHEMA)
    return conn


@pytest.fixture()
def graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh testmap answering ``SCORES`` per changed path, an empty call-edge index,
    and the direct cap lowered so six hub importers overflow it."""

    def fake_states(root: Path, paths: Any) -> dict[str, str]:
        return {path: "fresh" for path in paths}

    def fake_query(root: Path, mode: str, query: str, budget: int = 64, **kw: Any) -> Any:
        rows = SCORES.get(kw.get("target"), ())
        return {
            "scope": "query_matches",
            "related_tests": [
                {"file_path": path, "score": score, "reasons": []} for path, score in rows
            ],
            "truncated": False,
        }

    monkeypatch.setattr(card_contract_advice, "_freshness_states", fake_states)
    monkeypatch.setattr(sg, "analytics_query", fake_query)
    monkeypatch.setattr(nodes, "_connect", lambda _root: _empty_db())
    monkeypatch.setattr(direct_mod, "DIRECT_IMPORTER_CAP", CAP)


def test_the_non_hub_importers_survive_the_hub_overflow_cut(tmp_path: Path, graph: None) -> None:
    root = _tree(tmp_path)
    kept, omitted, reason = neighbours._direct_importers(root, CHANGED, [], 12)

    assert SPEC in kept and BOTH in kept
    # Ranked order, filtered: the cap keeps the four best hub-only files; the non-hub
    # importers (score 0) follow in path order, outside the cap.
    assert kept == (*HUBS[:CAP], BOTH, SPEC)
    assert omitted == len(HUBS) - CAP
    assert reason == f"direct_importer_cap:{CAP}:omitted={omitted}:non_hub_kept=2"


def test_the_selection_for_the_change_includes_the_spec_file(tmp_path: Path, graph: None) -> None:
    root = _tree(tmp_path)
    selection = neighbours.select_neighbour_tests(root, CHANGED, [])

    assert SPEC in selection.direct and BOTH in selection.direct
    # The development budget may defer it to the post-accept sweep; it never drops it.
    assert SPEC in (*selection.tests, *selection.deferred_tests)
    assert selection.direct_reason.startswith(f"direct_importer_cap:{CAP}:")


def test_a_reach_overflow_handoff_still_keeps_the_spec_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, graph: None
) -> None:
    """The measured path: the hub overflows REACH_CAP, the direct tier gets no candidate."""
    root, candidate = _candidate(tmp_path)
    monkeypatch.setattr(direct_mod, "REACH_CAP", 2)
    selection = neighbours.select_neighbour_tests(
        root, CHANGED, [], limit=1, candidate_root=candidate
    )

    assert selection.reach_omitted > 0
    assert SPEC not in selection.reach  # it names no changed name: only the direct tier has it
    assert "direct_unrelated" not in selection.direct_reason
    assert selection.direct_reason.startswith(f"direct_importer_cap:{CAP}:")
    assert SPEC in selection.direct and BOTH in selection.direct
    assert SPEC in (*selection.tests, *selection.deferred_tests)


def test_a_hub_alone_still_overflows_the_cap_counted_and_named(
    tmp_path: Path, graph: None
) -> None:
    root = _tree(tmp_path)
    kept, omitted, reason = neighbours._direct_importers(root, [HUB_MOD], [], 12)

    assert kept == HUBS[:CAP]
    assert omitted == len(HUBS) + 1 - CAP  # BOTH binds the hub too and scores lowest
    assert reason == f"direct_importer_cap:{CAP}:omitted={omitted}"


def test_hubs_are_counted_per_module_and_unbound_files_fail_closed() -> None:
    bindings = (
        *((path, frozenset({HUB})) for path in HUBS),
        (BOTH, frozenset({HUB, EXT})),
        (SPEC, frozenset({ISO})),
        ("tests/test_unknown.py", frozenset()),
    )
    protected = direct_mod.non_hub_importers(bindings, cap=CAP)
    assert protected == frozenset({BOTH, SPEC, "tests/test_unknown.py"})
    # Under the cap nothing is a hub: every importer is protected.
    assert direct_mod.non_hub_importers(bindings, cap=100) == frozenset(
        test for test, _bound in bindings
    )


def test_the_per_module_scan_is_identical_in_parallel_and_matches_the_flat_scan(
    tmp_path: Path,
) -> None:
    root = _tree(tmp_path)
    candidates = neighbours._collected_tests(root, bounded=False)
    modules = direct_mod.changed_modules(CHANGED)
    assert modules == (HUB, EXT, ISO)
    sequential = direct_mod.scan_direct_bindings(candidates, modules, workers=1)
    assert dict(sequential) == {
        **{path: frozenset({HUB}) for path in HUBS},
        BOTH: frozenset({HUB, EXT}),
        SPEC: frozenset({ISO}),
    }
    for workers in (2, 4, 8, neighbours._scan_workers(len(candidates))):
        assert direct_mod.scan_direct_bindings(candidates, modules, workers=workers) == sequential
    flat = direct_mod.scan_direct_importers(candidates, modules, workers=4)
    assert flat == tuple(test for test, _bound in sequential)


def test_an_unparseable_importer_binds_every_module_it_mentions(tmp_path: Path) -> None:
    broken = tmp_path / "tests" / "test_broken.py"
    _write(broken, "from aiworkhub import process_launcher_launch_isolated\ndef (:\n")
    modules = (HUB, EXT, ISO)
    # ``process_launcher`` is a prefix of the mentioned leaf: both bind, fail closed.
    assert direct_mod.direct_bindings(broken, modules) == frozenset({HUB, ISO})
    assert direct_mod.is_direct_importer(broken, modules) is True
    silent = tmp_path / "tests" / "test_silent.py"
    _write(silent, "def (:\n")
    assert direct_mod.direct_bindings(silent, modules) == frozenset()
