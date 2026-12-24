"""NF-2026-02734: a fixed development budget over every neighbour tier.

``select_neighbour_tests`` cuts its composed selection to
``DEV_NEIGHBOUR_BUDGET_FILES`` files in tier order and names the rest in
``deferred_tests``.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours

BUDGET = neighbours.DEV_NEIGHBOUR_BUDGET_FILES
_CHANGED_MODULE = "src/aiworkhub/budget_mod.py"
_CHANGED_TEST = "tests/test_changed_budget.py"
_PRIMARY = "tests/test_budget_mod.py"
_DECLARED_FREE = "tests/test_declared_free.py"
_DECLARED = (f"python -m pytest -q {_DECLARED_FREE}",)
_RANKED_NODES = ("tests/test_rank_000.py::test_x", "tests/test_rank_000.py::test_y")
_RANKED = (*_RANKED_NODES, *(f"tests/test_rank_{index:03d}.py" for index in range(1, 89)))
_REFERENCING = (
    "tests/test_ref_0.py", "tests/test_ref_1.py", "tests/test_ref_2.py", "tests/test_ref_3.py",
)
_DIRECT = (
    "tests/test_direct_0.py::test_a", "tests/test_direct_0.py::test_b",
    "tests/test_direct_1.py", "tests/test_direct_2.py",
)
_CONTRACT_TIER = tuple(f"tests/test_contract_{index}.py" for index in range(5))


def _file(entry: str) -> str:
    return entry.partition("::")[0]


def _big_selection() -> neighbours.NeighbourSelection:
    """>= 100 entries across every tier; the files no tier claims fill last."""
    tests = (
        *_RANKED, _CHANGED_TEST, _DECLARED_FREE,
        *neighbours.INVARIANT_TESTS, neighbours.CONTRACT_GATE_TEST, *_CONTRACT_TIER,
        *_REFERENCING, *_DIRECT, _PRIMARY,
    )
    return neighbours.NeighbourSelection(
        tests=tests, reason="", limit=12, related_count=len(_RANKED) + 2,
        invariant=neighbours.INVARIANT_TESTS,
        contract_gate=(neighbours.CONTRACT_GATE_TEST,),
        contract_tier=_CONTRACT_TIER,
        referencing=_REFERENCING, direct=_DIRECT, direct_added=len(_DIRECT),
        primary_test=(_PRIMARY,),
    )


# --- the selector's budget -------------------------------------------------------------


def test_budget_is_a_fixed_constant() -> None:
    assert BUDGET == 12


def test_over_budget_selection_keeps_twelve_files_in_tier_order() -> None:
    selection = _big_selection()
    assert len(selection.tests) >= 100
    budgeted = neighbours._with_dev_budget(
        selection, (_CHANGED_MODULE, _CHANGED_TEST), _DECLARED
    )
    charged = {_file(entry) for entry in budgeted.tests} - {_DECLARED_FREE}
    # NF-2026-02784: a contract-tier guard is pinned past the budget, never deferred.
    filled = charged - set(_CONTRACT_TIER)
    assert len(filled) == BUDGET and set(_CONTRACT_TIER) <= charged
    assert budgeted.budget_used_files == BUDGET + len(_CONTRACT_TIER)
    # Tier 1: the candidate-changed test and the changed module's primary test;
    # tier 2: referencing tests and direct importers (two node ids of one file count
    # once); tier 3: the invariants and the contract gate fill the last three slots.
    assert filled == {
        _CHANGED_TEST, _PRIMARY, *_REFERENCING, *(_file(e) for e in _DIRECT),
        *neighbours.INVARIANT_TESTS, neighbours.CONTRACT_GATE_TEST,
    }
    # A file the declared validation collects whole costs nothing and is kept.
    assert _DECLARED_FREE in budgeted.tests
    # Kept entries keep their selection order; node ids stay exact.
    assert budgeted.tests == tuple(
        entry for entry in selection.tests if _file(entry) in charged | {_DECLARED_FREE}
    )
    assert "tests/test_direct_0.py::test_a" in budgeted.tests
    # Everything else -- the whole ranking -- is deferred, sorted.
    expected_deferred = sorted(_RANKED)
    assert list(budgeted.deferred_tests) == expected_deferred
    assert set(budgeted.tests).isdisjoint(budgeted.deferred_tests)
    assert len(budgeted.tests) + len(budgeted.deferred_tests) == len(selection.tests)
    record = budgeted.evidence()
    assert record["deferred_tests"] == expected_deferred
    assert record["deferred_count"] == len(expected_deferred)
    assert record["budget_files"] == BUDGET
    assert record["selected"] == list(budgeted.tests)
    # No tier is removed: each tier tuple still records what it selected.
    assert budgeted.contract_tier == _CONTRACT_TIER and budgeted.direct == _DIRECT
    assert record["omitted"] == selection.evidence()["omitted"]


def test_tier_order_beats_selection_order() -> None:
    """An unclaimed file listed first still yields to every higher tier."""
    direct = tuple(f"tests/test_direct_{index:02d}.py" for index in range(BUDGET))
    ranked = tuple(f"tests/test_ranked_{index:02d}.py" for index in range(20))
    selection = neighbours.NeighbourSelection(
        tests=(*ranked, *direct), reason="", limit=12, direct=direct
    )
    budgeted = neighbours._with_dev_budget(selection, (), ())
    assert budgeted.tests == direct
    assert budgeted.deferred_tests == ranked


def test_under_budget_selection_is_unchanged() -> None:
    tests = ("tests/test_one.py", "tests/test_two.py::test_a", "tests/test_two.py::test_b")
    selection = neighbours.NeighbourSelection(tests=tests, reason="", limit=12)
    budgeted = neighbours._with_dev_budget(selection, (), ())
    assert budgeted.tests == tests and budgeted.deferred_tests == ()
    assert budgeted == selection  # byte-identical in tests, nothing deferred
    assert budgeted.evidence()["deferred_tests"] == []
    assert budgeted.evidence()["deferred_count"] == 0
    assert budgeted.budget_used_files == 2


def test_budget_failure_keeps_the_selection_uncut(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(neighbours, "_apply_dev_budget", broken)
    selection = _big_selection()
    budgeted = neighbours._with_dev_budget(selection, (), ())
    assert budgeted.tests == selection.tests and budgeted.deferred_tests == ()
    assert budgeted.evidence()["budget_reason"] == "dev_budget_failed:RuntimeError"


def test_select_neighbour_tests_applies_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ranked = tuple(f"tests/test_ranked_{index:02d}.py" for index in range(30))

    def base(
        root: Path, selection: neighbours.NeighbourSelection, changed: Any, declared: Any
    ) -> neighbours.NeighbourSelection:
        return replace(selection, tests=selection.tests + ranked)

    monkeypatch.setattr(neighbours, "_with_invariants", base)
    selection = neighbours.select_neighbour_tests(tmp_path, (), ())
    assert selection.tests == ranked[:BUDGET]
    assert selection.deferred_tests == ranked[BUDGET:]
    assert selection.evidence()["deferred_count"] == len(ranked) - BUDGET

