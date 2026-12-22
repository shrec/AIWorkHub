"""NF-2026-02976: a changed module's ratchet test is always in the accept neighbour set.

A ratchet test checks the changed module's own file -- ``<module>.__file__`` read for a
line count (``tests/test_process_launcher_extraction_seams_nf01729.py::
test_process_launcher_has_ratchet_headroom``) or parsed for its imports
(``tests/test_exit_preflight_module_limits_nf02648.py`` reads ``w.__file__`` of
``worker_ai_tools_mcp``). No testmap score ties it to the change, so the hub cap of the
direct tier and the development budget would cut it first.

On canonical the ``process_launcher`` case did not reproduce: its ratchet file was already
pinned by the ``PROCESS_LAUNCHER_MAX_LINES`` binding (NF-2026-02777) and ran past the
budget; only the direct tier still counted it in ``direct_importer_cap:N:omitted``. The
``<module>.__file__``-only shape (nf02648) did reproduce: unpinned, the budget deferred it
(the pre-fix arm of ``test_a_module_file_read_pins_its_test_without_a_max_lines_binding``).
The fix pins every collected test that reads a changed module's ``__file__``
(``module_file_read``) and keeps pinned tests outside the direct tier's hub cap.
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
WORKER_MOD = "src/aiworkhub/worker_ai_tools_mcp.py"
OTHER_MOD = "src/aiworkhub/other_mod.py"
HUB = "aiworkhub.process_launcher"
WORKER = "aiworkhub.worker_ai_tools_mcp"
SOURCES = {
    "src/aiworkhub/__init__.py": "",
    HUB_MOD: "def hub_entry_point():\n    return 1\n",
    WORKER_MOD: "def exit_preflight():\n    return 2\n",
    OTHER_MOD: "def other():\n    return 3\n",
}
CAP = 4
HUBS = tuple(f"tests/test_pl_hub_{index}.py" for index in range(6))
HUB_TEXT = (
    "from aiworkhub import process_launcher\n\n\n"
    "def test_hub():\n    assert process_launcher.hub_entry_point() == 1\n"
)
RATCHET = "tests/test_process_launcher_extraction_seams_nf01729.py"
RATCHET_NODE = f"{RATCHET}::test_process_launcher_has_ratchet_headroom"
RATCHET_TEXT = (
    "from pathlib import Path\n\n"
    "from aiworkhub import process_launcher\n\n"
    "PROCESS_LAUNCHER_MAX_LINES = 13000\n\n\n"
    "def test_process_launcher_has_ratchet_headroom() -> None:\n"
    "    source = Path(str(process_launcher.__file__)).read_text(encoding='utf-8')\n"
    "    assert len(source.splitlines()) <= PROCESS_LAUNCHER_MAX_LINES\n"
)
# Reads the hub's file through the full dotted chain, with no ``_MAX_LINES`` binding.
PL_FILE_READ = "tests/test_pl_file_read.py"
PL_FILE_READ_TEXT = (
    "from pathlib import Path\n\nimport aiworkhub.process_launcher\n\n\n"
    "def test_hub_source_size() -> None:\n"
    "    path = Path(aiworkhub.process_launcher.__file__)\n"
    "    assert len(path.read_text(encoding='utf-8').splitlines()) < 50\n"
)
# Imports the hub but reads only its own path and an unchanged module's file: no pin.
OWN_FILE = "tests/test_pl_own_file.py"
OWN_FILE_TEXT = (
    "from pathlib import Path\n\nfrom aiworkhub import other_mod, process_launcher\n\n"
    "ROOT = Path(__file__).resolve().parents[1]\n\n\n"
    "def test_own() -> None:\n"
    "    assert Path(other_mod.__file__).name == 'other_mod.py'\n"
    "    assert process_launcher.hub_entry_point() == 1\n"
)
# The nf02648 shape: reads ``w.__file__`` to parse the module; no ``_MAX_LINES`` binding.
LIMITS = "tests/test_exit_preflight_module_limits_nf02648.py"
LIMITS_TEXT = (
    "import ast\nfrom pathlib import Path\n\n"
    "from aiworkhub import worker_ai_tools_mcp as w\n\n\n"
    "def test_the_worker_server_only_compares_numbers() -> None:\n"
    "    tree = ast.parse(Path(w.__file__).read_text(encoding='utf-8'))\n"
    "    assert tree.body\n"
)
WORKERS = tuple(f"tests/test_worker_tool_{index}.py" for index in range(3))
WORKER_TEXT = (
    "from aiworkhub import worker_ai_tools_mcp\n\n\n"
    "def test_tool():\n    assert worker_ai_tools_mcp.exit_preflight() == 2\n"
)
TESTS = {
    **{path: HUB_TEXT for path in HUBS},
    RATCHET: RATCHET_TEXT,
    PL_FILE_READ: PL_FILE_READ_TEXT,
    OWN_FILE: OWN_FILE_TEXT,
    LIMITS: LIMITS_TEXT,
    **{path: WORKER_TEXT for path in WORKERS},
}
# The testmap relates only the ordinary importers; every ratchet test scores 0.
SCORES = {
    HUB_MOD: tuple((path, 90 - index) for index, path in enumerate(HUBS)),
    WORKER_MOD: tuple((path, 80 - index) for index, path in enumerate(WORKERS)),
}
# A module no test reads the file of: its selection must not change.
PLAIN_MOD = "src/aiworkhub/plain_mod.py"
PLAIN_TEST = "tests/test_plain_mod_user.py"
PLAIN_TEXT = (
    "from pathlib import Path\n\nfrom aiworkhub import plain_mod\n\n"
    "HERE = Path(__file__).parent\n\n\n"
    "def test_plain() -> None:\n    assert plain_mod.plain() == 5\n"
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _tree(root: Path) -> Path:
    for relative, text in {**SOURCES, **TESTS}.items():
        _write(root / relative, text)
    return root


def _candidate(tmp_path: Path) -> tuple[Path, Path]:
    root, candidate = _tree(tmp_path / "repo"), _tree(tmp_path / "candidate")
    _write(candidate / HUB_MOD, SOURCES[HUB_MOD].replace("return 1", "return 1 + 0"))
    _write(candidate / WORKER_MOD, SOURCES[WORKER_MOD].replace("return 2", "return 2 + 0"))
    return root, candidate


def _empty_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(sg.SCHEMA)
    return conn


@pytest.fixture()
def graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh testmap answering ``SCORES``, an empty call-edge index, the direct cap
    lowered so the hub overflows it, and a one-file development budget."""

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
    monkeypatch.setattr(neighbours, "DEV_NEIGHBOUR_BUDGET_FILES", 1)


def _runs(tests: tuple[str, ...], file: str, node: str | None = None) -> bool:
    """Whether the selection runs ``node`` (or the whole ``file``): the file or the node id."""
    return any(entry == file or (node is not None and entry == node) for entry in tests)


def _reasons(selection: Any) -> dict[str, str]:
    return {row["test"]: row["reason"] for row in selection.structural_reference_reasons}


@pytest.mark.parametrize("with_candidate", [False, True], ids=["no_candidate", "candidate_tree"])
def test_a_process_launcher_change_always_runs_its_ratchet_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, graph: None, with_candidate: bool
) -> None:
    if with_candidate:
        root, candidate = _candidate(tmp_path)
        monkeypatch.setattr(direct_mod, "REACH_CAP", 2)
    else:
        root, candidate = _tree(tmp_path), None
    selection = neighbours.select_neighbour_tests(
        root, [HUB_MOD], [], limit=1, candidate_root=candidate
    )

    # The direct tier trimmed the importer list -- the hub cap without a candidate tree,
    # the ``direct_unrelated`` cut with one -- so this is not a vacuous pass; the pinned
    # ratchet importer survives either cut.
    prefix = "direct_unrelated:" if with_candidate else f"direct_importer_cap:{CAP}:"
    assert selection.direct_reason.startswith(prefix)
    assert selection.direct_omitted > 0
    assert RATCHET in selection.direct
    # Run for real, not deferred: the budget of one file cut the scored hub importers.
    assert _runs(selection.tests, RATCHET, RATCHET_NODE)
    assert RATCHET not in selection.deferred_tests
    assert _reasons(selection)[RATCHET] == neighbours.RATCHET_BINDING_REASON
    # The scored hub importers (whole files or node ids) were deferred by the budget.
    assert set(HUBS) & {entry.split("::", 1)[0] for entry in selection.deferred_tests}


def test_the_hub_cap_never_trims_a_pinned_ratchet_importer(tmp_path: Path, graph: None) -> None:
    root = _tree(tmp_path)
    selection = neighbours.select_neighbour_tests(root, [HUB_MOD], [], limit=1)

    # The hub overflows the cap of four; the pinned importers stay outside it.
    assert selection.direct_reason.startswith(f"direct_importer_cap:{CAP}:")
    assert RATCHET in selection.direct and PL_FILE_READ in selection.direct
    assert OWN_FILE not in selection.direct  # unpinned and score 0: cut by the cap
    kept, omitted, reason = neighbours._direct_importers(
        root, [HUB_MOD], [], 12, pinned=frozenset({RATCHET, PL_FILE_READ})
    )
    assert kept == (*HUBS[:CAP], PL_FILE_READ, RATCHET)
    assert omitted == len(HUBS) - CAP + 1  # the rest of the hubs and OWN_FILE
    assert reason == f"direct_importer_cap:{CAP}:omitted={omitted}:non_hub_kept=2"


def test_a_module_file_read_pins_its_test_without_a_max_lines_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, graph: None
) -> None:
    root = _tree(tmp_path)
    worker = neighbours.select_neighbour_tests(root, [WORKER_MOD], [], limit=1)
    assert _reasons(worker)[LIMITS] == neighbours.MODULE_FILE_READ_REASON
    assert _runs(worker.tests, LIMITS) and LIMITS not in worker.deferred_tests

    hub = neighbours.select_neighbour_tests(root, [HUB_MOD], [], limit=1)
    reasons = _reasons(hub)
    assert reasons[PL_FILE_READ] == neighbours.MODULE_FILE_READ_REASON
    assert _runs(hub.tests, PL_FILE_READ) and PL_FILE_READ not in hub.deferred_tests
    # Its own path and an unchanged module's file pin nothing.
    assert OWN_FILE not in reasons and LIMITS not in reasons

    # The reproduction: without the new pin (the pre-fix selector) the nf02648 shape is
    # unpinned and the budget defers it behind the scored importers.
    monkeypatch.setattr(direct_mod, "module_file_reads", lambda _text, _modules: frozenset())
    before = neighbours.select_neighbour_tests(root, [WORKER_MOD], [], limit=1)
    assert LIMITS not in before.structural_reference
    assert LIMITS in {entry.split("::", 1)[0] for entry in before.deferred_tests}
    assert not _runs(before.tests, LIMITS)


def test_a_change_without_a_ratchet_test_selects_exactly_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, graph: None
) -> None:
    root = _tree(tmp_path)
    _write(root / PLAIN_MOD, "def plain():\n    return 5\n")
    _write(root / PLAIN_TEST, PLAIN_TEXT)
    after = neighbours.select_neighbour_tests(root, [PLAIN_MOD], [], limit=1)
    assert after.structural_reference == ()
    assert _runs(after.tests, PLAIN_TEST)
    # With the new pin disabled (the pre-fix selector) the selection is identical.
    monkeypatch.setattr(direct_mod, "module_file_reads", lambda _text, _modules: frozenset())
    before = neighbours.select_neighbour_tests(root, [PLAIN_MOD], [], limit=1)
    assert after == before
    assert after.structural_reference == before.structural_reference


def test_an_unchanged_modules_file_read_pins_only_for_that_module(
    tmp_path: Path, graph: None
) -> None:
    root = _tree(tmp_path)
    selection = neighbours.select_neighbour_tests(root, [OTHER_MOD], [], limit=1)

    # OWN_FILE reads other_mod's file: a change to other_mod pins it, and nothing else.
    assert _reasons(selection) == {OWN_FILE: neighbours.MODULE_FILE_READ_REASON}
    assert direct_mod.module_file_reads(HUB_TEXT, (HUB, WORKER)) == frozenset()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("from aiworkhub import worker_ai_tools_mcp as w\nx = w.__file__\n", {WORKER}),
        ("import aiworkhub.process_launcher\nx = aiworkhub.process_launcher.__file__\n", {HUB}),
        ("import aiworkhub.process_launcher as pl\nx = pl.__file__\n", {HUB}),
        ("from aiworkhub import process_launcher\nx = process_launcher.__file__\n", {HUB}),
        ("from aiworkhub import process_launcher\nROOT = __file__\n", set()),
        ("from aiworkhub import other_mod\nx = other_mod.__file__\n", set()),
        (
            "from aiworkhub import process_launcher_ext12 as process_launcher\n"
            "x = process_launcher.__file__\n",
            set(),
        ),
        ("x = process_launcher.__file__\n", set()),  # an unbound name is no read
        # Unparseable: every module it mentions beside ``.__file__`` (fail closed).
        ("from aiworkhub import process_launcher\nprocess_launcher.__file__\ndef (:\n", {HUB}),
        ("from aiworkhub import process_launcher\ndef (:\n", set()),
    ],
    ids=[
        "from_alias", "dotted_chain", "import_alias", "from_import", "own_file",
        "unchanged_module", "shadowing_alias", "unbound", "unparseable", "unparseable_no_read",
    ],
)
def test_module_file_reads_finds_only_reads_of_a_bound_changed_module(
    text: str, expected: set[str]
) -> None:
    assert direct_mod.module_file_reads(text, (HUB, WORKER)) == frozenset(expected)
