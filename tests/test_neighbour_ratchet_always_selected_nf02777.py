"""NF-2026-02777: a changed module's ratchet/seam test is always in its neighbour set.

Measured 2026-12-17: the accept of 4433eb26 grew ``src/aiworkhub/worker_workspace.py``
past ``WORKER_WORKSPACE_MAX_LINES`` and the base-green seam test went red, yet the
accept neighbour stage did not refuse: that test reads the module by path / binds its
size ratchet instead of importing a changed symbol, so the referencing rank cap
(``MAX_REFERENCING_TESTS``) or the development budget (``DEV_NEIGHBOUR_BUDGET_FILES``,
which cut an entry another lane already held as a ranked one) moved it out of the
accept run. A test binding a changed ``src/`` file's ``<STEM>_MAX_LINES`` ratchet is
now pinned (``structural_reference``, reason ``ratchet_binding``): never cut by either,
recorded with its reason, and every other entry selects as before. A test that only
names the module's repo path is not pinned: it stays ranked and capped.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import card_contract_advice

ENGINE = "src/tinypkg/engine.py"
BUDGET = neighbours.DEV_NEIGHBOUR_BUDGET_FILES
REPO = Path(__file__).resolve().parent.parent
# Reads the module by its repo path only: no import edge, no ratchet binding.
STRUCTURAL = (
    "from pathlib import Path\n\n"
    'SOURCE = Path(__file__).resolve().parent.parent / "src/tinypkg/engine.py"\n\n\n'
    "def test_engine_keeps_its_seams():\n"
    "    assert SOURCE.name == 'engine.py'\n"
)
# The measured shape: reads the module by path and binds its size ratchet, no import.
SEAM = (
    "from pathlib import Path\n\n"
    'SOURCE = Path(__file__).resolve().parent.parent / "src/tinypkg/engine.py"\n'
    "ENGINE_MAX_LINES = 13_000\n\n\n"
    "def test_engine_has_ratchet_headroom():\n"
    "    assert ENGINE_MAX_LINES\n"
)
RATCHETED = (
    "from tinypkg import engine\n\n"
    "ENGINE_MAX_LINES = 13_000\n\n\n"
    "def test_ok():\n    assert engine\n"
)
PLAIN = "def test_ok():\n    assert True\n"
_STRUCTURAL_TEST = "tests/test_zz_engine_structure.py"
_SEAM_TEST = "tests/test_zz_engine_seams.py"


def _write(root: Path, relative: str, text: str = PLAIN) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _no_testmap(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared testmap pass relates nothing: only the referencing scan selects."""

    def fake_states(_root: Path, paths: Any) -> dict[str, str]:
        return {path: "fresh" for path in paths}

    def fake_related(_root: Path, consulted: Any, _states: Any, _named: Any) -> Any:
        return {}, [], [], len(consulted)

    monkeypatch.setattr(card_contract_advice, "_freshness_states", fake_states)
    monkeypatch.setattr(card_contract_advice, "_related_tests", fake_related)


def _cap_fillers(root: Path) -> list[str]:
    """Higher-ranked rank-0 ratchets that sort first and exhaust the referencing cap."""
    ratchets = [f"tests/test_a{index:02d}.py" for index in range(neighbours.MAX_REFERENCING_TESTS)]
    for path in ratchets:
        _write(root, path, RATCHETED)
    return ratchets


def test_seam_ratchet_survives_the_referencing_cap_and_the_dev_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ratchets = _cap_fillers(tmp_path)
    _write(tmp_path, _SEAM_TEST, SEAM)
    _write(tmp_path, "tests/test_unrelated.py")
    _no_testmap(monkeypatch)
    selection = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [])
    # The drop first: before the fix the cap (12 rank-0 entries ahead) cut it.
    assert _SEAM_TEST in selection.tests
    assert _SEAM_TEST not in selection.deferred_tests
    assert set(ratchets) <= set(selection.tests)
    assert "tests/test_unrelated.py" not in selection.tests
    assert selection.referencing == (*ratchets, _SEAM_TEST)
    assert selection.referencing_omitted == 0
    assert selection.structural_reference == (*ratchets, _SEAM_TEST)
    record = selection.evidence()
    rows = {row["test"]: row for row in record["structural_reference_reasons"]}
    assert rows[_SEAM_TEST] == {
        "test": _SEAM_TEST, "reason": neighbours.RATCHET_BINDING_REASON, "path": ENGINE,
    }
    assert {row["reason"] for row in rows.values()} == {neighbours.RATCHET_BINDING_REASON}
    assert rows[ratchets[0]]["path"] == ENGINE
    assert record["structural_reference"] == [*ratchets, _SEAM_TEST]


def test_a_bare_path_mention_is_not_pinned_and_stays_under_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of NF-2026-02777: a test naming ``src/<pkg>/<changed>.py`` only as a string
    (no ``<STEM>_MAX_LINES`` binding) is ranked like before, so the cap may cut it."""
    ratchets = _cap_fillers(tmp_path)
    _write(tmp_path, _STRUCTURAL_TEST, STRUCTURAL)
    _no_testmap(monkeypatch)
    selection = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [])
    patterns = neighbours._structural_pin_patterns([ENGINE])
    assert neighbours._structural_pin(STRUCTURAL, patterns) is None
    assert _STRUCTURAL_TEST not in selection.structural_reference
    assert _STRUCTURAL_TEST not in selection.tests
    assert selection.referencing == tuple(ratchets)
    assert selection.referencing_omitted == 1
    assert selection.structural_reference == tuple(ratchets)


def test_seam_ratchet_a_ranked_lane_holds_is_not_deferred_by_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The measured shape: the impact lane already holds the seam test (it imports the
    module), so the referencing tier skipped it and the budget cut it as a ranked one."""
    ranked = tuple(f"tests/test_impact_{index:02d}.py" for index in range(30))
    impact = neighbours.NeighbourSelection(
        tests=(*ranked, _SEAM_TEST), reason="", limit=12, lane=neighbours.LANE_IMPACT_MAP
    )
    _write(tmp_path, _SEAM_TEST, SEAM)
    monkeypatch.setattr(neighbours, "_impact_lane", lambda *_args: (impact, ""))
    selection = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [])
    assert _SEAM_TEST in selection.tests
    assert _SEAM_TEST not in selection.deferred_tests
    # Every other entry is selected exactly as before: the pin only adds.
    assert selection.tests == (*ranked[:BUDGET], _SEAM_TEST)
    assert selection.deferred_tests == ranked[BUDGET:]
    assert selection.referencing == ()
    assert selection.structural_reference == (_SEAM_TEST,)
    assert selection.budget_used_files == BUDGET + 1


def test_the_budget_with_pins_is_a_superset_of_the_budget_without() -> None:
    ranked = tuple(f"tests/test_rank_{index:03d}.py" for index in range(40))
    reach = tuple(f"tests/test_reach_{index:02d}.py" for index in range(BUDGET))
    pins = (ranked[5], ranked[-1])
    plain = neighbours.NeighbourSelection(
        tests=(*ranked, *reach), reason="", limit=12, reach=reach
    )
    pinned = replace(plain, structural_reference=pins)
    without = neighbours._with_dev_budget(plain, (), ())
    with_pins = neighbours._with_dev_budget(pinned, (), ())
    assert without.tests == reach
    kept = set(without.tests) | set(pins)
    assert with_pins.tests == tuple(entry for entry in plain.tests if entry in kept)
    assert with_pins.deferred_tests == tuple(
        entry for entry in without.deferred_tests if entry not in pins
    )
    assert with_pins.budget_used_files == BUDGET + 2


def test_declared_runs_are_not_repinned_and_limit_zero_selects_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, _SEAM_TEST, SEAM)
    _no_testmap(monkeypatch)
    declared = [f"python -m pytest {_SEAM_TEST} -q"]
    covered = neighbours.select_neighbour_tests(tmp_path, [ENGINE], declared)
    assert _SEAM_TEST not in covered.tests
    assert covered.structural_reference == ()
    assert "structural_reference" not in covered.evidence()
    disabled = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [], limit=0)
    assert disabled.tests == () and disabled.structural_reference == ()


def test_a_pin_already_in_another_tier_is_recorded_not_duplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ratchet = neighbours.INVARIANT_TESTS[0]
    _write(tmp_path, ratchet, "ENGINE_MAX_LINES = 10\n")
    _no_testmap(monkeypatch)
    selection = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [])
    assert selection.tests.count(ratchet) == 1
    assert selection.invariant == (ratchet,)
    assert selection.referencing == ()
    assert selection.structural_reference == (ratchet,)


def test_partial_reuse_always_reruns_pinned_tests_on_a_change() -> None:
    assert "structural_reference" in neighbours._ALWAYS_FORCED_TIERS


def test_a_failed_pin_scan_leaves_the_selection_uncut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ranked = tuple(f"tests/test_impact_{index:02d}.py" for index in range(20))
    impact = neighbours.NeighbourSelection(
        tests=ranked, reason="", limit=12, lane=neighbours.LANE_IMPACT_MAP
    )
    monkeypatch.setattr(neighbours, "_impact_lane", lambda *_args: (impact, ""))

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(neighbours, "_with_referencing", broken)
    selection = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [])
    assert selection.tests == ranked and selection.deferred_tests == ()
    assert selection.referencing_reason == "referencing_scan_failed:PermissionError"
    assert selection.evidence()["budget_reason"] == "dev_budget_skipped:referencing_scan_failed"


def test_the_measured_seam_test_is_pinned_in_the_real_tree() -> None:
    relative = "tests/test_worker_workspace_extraction_seams_nf02649.py"
    source = REPO / relative
    if not source.is_file():
        pytest.skip(f"{relative} is not in this checkout")
    patterns = neighbours._structural_pin_patterns(["src/aiworkhub/worker_workspace.py"])
    pin = neighbours._structural_pin(neighbours._read_test(source), patterns)
    assert pin is not None and pin[1] == "src/aiworkhub/worker_workspace.py"
