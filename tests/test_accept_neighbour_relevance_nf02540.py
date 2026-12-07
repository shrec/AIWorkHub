"""NF-2026-02540: the structural neighbour lane cuts by relevance, not by count.

Measured on the accepts of NF-02491 and NF-02452: ~1095 s of ~1290 s went to
neighbour_tests, which appended 64 whole reach files (``reach_cap:64:omitted=161..233``)
and 64 whole direct importers (``direct_importer_cap:64:omitted=177..198``). The
reach tier now appends the test nodes that hold its sites, uncapped, and caps only
whole-file adds ordered by testmap score. With every changed name known, the direct
tier keeps only the importers the testmap relates to a changed path. It fails closed
to the NF-2026-02390 tier without a candidate tree, on any changed-name problem, or
when the testmap does not answer.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_direct as direct
from aiworkhub import accept_neighbour_nodes as nodes
from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import card_contract_advice
from aiworkhub import source_graph as sg

MOD = "src/pkg/ledger_math.py"
MOD_TEXT = (
    "def compute_total(value):\n"
    "    return value + 1\n"
    "\n"
    "\n"
    "def other_helper(value):\n"
    "    return value\n"
)
MOD_CANDIDATE = MOD_TEXT.replace("return value + 1", "return value + 1 + 0")
# Names the changed function inside one test node only; the other node does not.
NAMING = "tests/test_naming.py"
NAMING_TEXT = (
    "from pkg import ledger_math\n"
    "\n"
    "\n"
    "def test_total():\n"
    "    assert ledger_math.compute_total(1) == 2\n"
    "\n"
    "\n"
    "def test_other():\n"
    "    assert ledger_math.other_helper(1) == 1\n"
)
# Reaches the changed module as an attribute (``pkg.ledger_math``) in one node and
# binds it inside another: a reach hit the direct tier also owns.
LEAF = "tests/test_leaf.py"
LEAF_TEXT = (
    "import pkg\n"
    "\n"
    "\n"
    "def test_leaf():\n"
    "    assert pkg.ledger_math.compute_total(1) == 2\n"
    "\n"
    "\n"
    "def test_rest():\n"
    "    from pkg.ledger_math import other_helper\n"
    "    assert other_helper(1) == 1\n"
)
# Direct importers that never name the change.
IMP_A, IMP_B, IMP_C = (f"tests/test_imp_{name}.py" for name in "abc")
IMPORTER_TEXT = (
    "from pkg import ledger_math\n\n\ndef test_value():\n"
    "    assert ledger_math.other_helper(2) == 2\n"
)
ALL_IMPORTERS = (IMP_A, IMP_B, IMP_C, LEAF, NAMING)
# Whole-file reachers: the only site lies in a helper, outside every test node.
WHOLE = tuple(f"tests/test_whole_{name}.py" for name in "abcde")
WHOLE_TEXT = (
    "from pkg import ledger_math\n\n\ndef _helper():\n"
    "    return ledger_math.compute_total(1)\n\n\ndef test_it():\n"
    "    assert _helper() == 2\n"
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(
    tmp_path: Path, tests: dict[str, str], candidate_text: str = MOD_CANDIDATE
) -> tuple[Path, Path]:
    root, cand = tmp_path / "repo", tmp_path / "candidate"
    for side in (root, cand):
        _write(side / "src/pkg/__init__.py", "")
        _write(side / MOD, MOD_TEXT)
        for relative, text in tests.items():
            _write(side / relative, text)
    _write(cand / MOD, candidate_text)
    return root, cand


def _importer_repo(tmp_path: Path, candidate_text: str = MOD_CANDIDATE) -> tuple[Path, Path]:
    tests = {IMP_A: IMPORTER_TEXT, IMP_B: IMPORTER_TEXT, IMP_C: IMPORTER_TEXT}
    return _repo(tmp_path, {**tests, NAMING: NAMING_TEXT, LEAF: LEAF_TEXT}, candidate_text)


def _empty_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(sg.SCHEMA)
    return conn


def _fake_index(monkeypatch: pytest.MonkeyPatch, related: list[tuple[str, int]]) -> None:
    """A fresh testmap answering ``related`` and an empty call-edge index."""

    def fake_states(root: Path, paths: Any) -> dict[str, str]:
        return {path: "fresh" for path in paths}

    def fake_query(root: Path, mode: str, query: str, budget: int = 64, **_: Any) -> Any:
        rows = [{"file_path": path, "score": score, "reasons": []} for path, score in related]
        return {"scope": "query_matches", "related_tests": rows, "truncated": False}

    monkeypatch.setattr(card_contract_advice, "_freshness_states", fake_states)
    monkeypatch.setattr(sg, "analytics_query", fake_query)
    monkeypatch.setattr(nodes, "_connect", lambda _root: _empty_db())


RELATED = [(IMP_C, 70), (IMP_A, 60)]


# --- reach: node-level adds ---------------------------------------------------------------


def test_reach_appends_the_reaching_nodes_uncapped_and_the_direct_tier_keeps_related(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _importer_repo(tmp_path)
    _fake_index(monkeypatch, RELATED)
    monkeypatch.setattr(direct, "REACH_CAP", 1)  # node ids are never counted against it
    selection = neighbours.select_neighbour_tests(root, [MOD], [], candidate_root=candidate)

    node_ids = (f"{LEAF}::test_leaf", f"{NAMING}::test_total")
    assert selection.reach == node_ids
    assert selection.reach_omitted == 0 and selection.reach_reason == ""
    assert set(node_ids) <= set(selection.tests)
    assert NAMING not in selection.tests and LEAF not in selection.tests
    assert f"{NAMING}::test_other" not in selection.tests
    assert f"{LEAF}::test_rest" not in selection.tests
    # Direct tier: only the testmap-related importers, highest score first.
    assert selection.direct == (IMP_C, IMP_A)
    assert selection.direct_omitted == 3
    assert selection.direct_reason == "direct_unrelated:omitted=3"
    assert IMP_B not in selection.tests
    record = selection.evidence()
    assert record["reach"] == list(node_ids)
    assert record["direct_reason"] == "direct_unrelated:omitted=3"
    assert record["omitted"] == 0  # the reach entries are outside the ranked count
    # The pytest command takes the mix of whole files and node ids as it is.
    assert record["selection_mode"] == "file_fallback"
    command = neighbours.neighbour_command(selection.tests)
    for test in selection.tests:
        assert f" {test} " in command
    assert neighbours.neighbour_width(selection.tests) >= 1


# --- reach: whole-file adds stay capped, by testmap score ---------------------------------


def test_whole_file_reach_overflow_keeps_the_highest_testmap_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _repo(tmp_path, {path: WHOLE_TEXT for path in WHOLE})
    # The ranked lane (limit 1) holds the top file; the reach tier sees the other four.
    _fake_index(monkeypatch, [(WHOLE[4], 95), (WHOLE[3], 80), (WHOLE[2], 70)])
    monkeypatch.setattr(direct, "REACH_CAP", 2)
    selection = neighbours.select_neighbour_tests(
        root, [MOD], [], limit=1, candidate_root=candidate
    )
    assert WHOLE[4] in selection.tests
    # Path order would keep a and b; the score order keeps d (80) and c (70).
    assert selection.reach == (WHOLE[2], WHOLE[3])
    assert selection.reach_omitted == 2
    assert selection.reach_reason == "reach_cap:2:omitted=2"
    assert WHOLE[0] not in selection.reach and WHOLE[1] not in selection.reach
    # The reach cap dropped a and b: the direct tier fails closed and keeps them.
    assert WHOLE[0] in selection.tests and WHOLE[1] in selection.tests
    assert "direct_unrelated" not in selection.direct_reason


def test_whole_file_reach_overflow_without_a_testmap_answer_says_unranked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _repo(tmp_path, {path: WHOLE_TEXT for path in WHOLE})
    _fake_index(monkeypatch, [])
    monkeypatch.setattr(
        neighbours, "_testmap_related", lambda *_a, **_k: (None, {}, [], False)
    )
    monkeypatch.setattr(direct, "REACH_CAP", 2)
    selection = neighbours.select_neighbour_tests(root, [MOD], [], candidate_root=candidate)
    assert selection.reach == WHOLE[:2]
    assert selection.reach_omitted == 3
    assert selection.reach_reason == "reach_cap:2:omitted=3:unranked:testmap_not_answered"


# --- direct: the three fail-closed cases ----------------------------------------------------


def test_direct_fails_closed_without_a_candidate_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _candidate = _importer_repo(tmp_path)
    _fake_index(monkeypatch, RELATED)
    selection = neighbours.select_neighbour_tests(root, [MOD], [])
    assert selection.direct == ALL_IMPORTERS
    assert selection.direct_omitted == 0 and selection.direct_reason == ""
    # Unknown names: a reaching file that binds the changed module stays whole, so the
    # direct tier never sees it narrowed to the node holding the attribute site.
    assert selection.reach == (LEAF,)
    assert set(ALL_IMPORTERS) <= set(selection.tests)
    assert not any("::" in test for test in selection.tests)


def test_direct_fails_closed_on_a_changed_name_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _importer_repo(tmp_path, MOD_CANDIDATE + "print(1)\n")
    _fake_index(monkeypatch, RELATED)
    selection = neighbours.select_neighbour_tests(root, [MOD], [], candidate_root=candidate)
    assert f"module_level:{MOD}" in selection.reach_reason.split(";")
    assert selection.direct == ALL_IMPORTERS
    assert selection.direct_omitted == 0 and selection.direct_reason == ""
    assert selection.reach == (LEAF, NAMING)  # whole: no node is provably unrelated
    assert set(ALL_IMPORTERS) <= set(selection.tests)


@pytest.mark.parametrize(
    "answer",
    [
        (None, {}, [], False),
        (None, {IMP_C: (70, MOD)}, [{"path": MOD, "reason": "stale"}], True),
        RuntimeError("testmap"),
    ],
    ids=["not_answered", "partial", "raised"],
)
def test_direct_fails_closed_when_the_testmap_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    root, candidate = _importer_repo(tmp_path)
    _fake_index(monkeypatch, RELATED)

    def related(*_a: Any, **_k: Any) -> Any:
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(neighbours, "_testmap_related", related)
    kept, omitted, reason = neighbours._direct_importers(
        root, [MOD], [], 12, candidate_root=candidate
    )
    assert kept == ALL_IMPORTERS and omitted == 0 and reason == ""
    # Over the cap the old ranked cut decides, and an unanswered map says unranked.
    monkeypatch.setattr(direct, "DIRECT_IMPORTER_CAP", 3)
    kept, omitted, reason = neighbours._direct_importers(
        root, [MOD], [], 12, candidate_root=candidate
    )
    assert omitted == 2 and reason.startswith("direct_importer_cap:3:omitted=2")
    if isinstance(answer, tuple) and answer[3]:
        assert kept[0] == IMP_C and reason == "direct_importer_cap:3:omitted=2"
    else:
        assert kept == ALL_IMPORTERS[:3] and ":unranked:" in reason


def test_known_names_with_a_complete_answer_filter_even_under_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, candidate = _importer_repo(tmp_path)
    _fake_index(monkeypatch, RELATED)
    kept, omitted, reason = neighbours._direct_importers(
        root, [MOD], [], 12, candidate_root=candidate
    )
    assert kept == (IMP_C, IMP_A) and omitted == 3
    assert reason == f"{direct.DIRECT_UNRELATED_REASON}:omitted=3"
    # The shared changed-name result is honoured; a problem in it fails closed.
    shared = (frozenset({"compute_total"}), (f"module_level:{MOD}",))
    kept, omitted, reason = neighbours._direct_importers(
        root, [MOD], [], 12, candidate_root=candidate, changed=shared
    )
    assert kept == ALL_IMPORTERS and omitted == 0 and reason == ""


def test_an_importer_the_reach_tier_never_scanned_is_not_dropped_as_unrelated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reach lists files within REFERENCING_SCAN_MAX_BYTES; a larger importer is unknown."""
    root, candidate = _importer_repo(tmp_path)
    _write(root / IMP_B, IMPORTER_TEXT + "#" * 400 + "\n")
    _fake_index(monkeypatch, RELATED)
    monkeypatch.setattr(neighbours, "REFERENCING_SCAN_MAX_BYTES", 300)
    kept, omitted, reason = neighbours._direct_importers(
        root, [MOD], [], 12, candidate_root=candidate
    )
    assert kept == (IMP_C, IMP_A, IMP_B)
    assert omitted == 2 and reason == "direct_unrelated:omitted=2"
