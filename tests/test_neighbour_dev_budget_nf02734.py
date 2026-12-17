"""NF-2026-02734: a fixed development budget over every neighbour tier.

``select_neighbour_tests`` cuts its composed selection to
``DEV_NEIGHBOUR_BUDGET_FILES`` files in tier order and names the rest in
``deferred_tests``; the accept stage queues them for the post-accept sweep (inline in
budget-sized chunks when the queue cannot be written), reuses a green finalization
record at every known risk tier, and across a manager correction runs only the
correction's own budgeted selection. No native git: ``worker_workspace._run`` answers
partial reuse's two git shapes from canned data, and every runner is a stand-in.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import post_accept_neighbour_sweep as sweep
from aiworkhub.worker_workspace import WorkspaceError

BUDGET = neighbours.DEV_NEIGHBOUR_BUDGET_FILES
_CHANGED_MODULE = "src/aiworkhub/budget_mod.py"
_CHANGED_TEST = "tests/test_changed_budget.py"
_PRIMARY = "tests/test_budget_mod.py"
_DECLARED_FREE = "tests/test_declared_free.py"
_DECLARED = (f"python -m pytest -q {_DECLARED_FREE}",)
_RANKED_NODES = ("tests/test_rank_000.py::test_x", "tests/test_rank_000.py::test_y")
_RANKED = (*_RANKED_NODES, *(f"tests/test_rank_{index:03d}.py" for index in range(1, 89)))
_REFERENCING = ("tests/test_ref_0.py",)
_REACH = ("tests/test_reach_0.py", "tests/test_reach_1.py", "tests/test_reach_2.py")
_DIRECT = (
    "tests/test_direct_0.py::test_a", "tests/test_direct_0.py::test_b",
    "tests/test_direct_1.py", "tests/test_direct_2.py",
)
_CONTRACT_TIER = tuple(f"tests/test_contract_{index}.py" for index in range(5))


def _file(entry: str) -> str:
    return entry.partition("::")[0]


def _big_selection() -> neighbours.NeighbourSelection:
    """>= 100 entries across every tier, in the order the selector appends them."""
    tests = (
        *_RANKED, _CHANGED_TEST, _DECLARED_FREE,
        *neighbours.INVARIANT_TESTS, neighbours.CONTRACT_GATE_TEST, *_CONTRACT_TIER,
        *_REFERENCING, *_REACH, *_DIRECT, _PRIMARY,
    )
    return neighbours.NeighbourSelection(
        tests=tests, reason="", limit=12, related_count=len(_RANKED) + 2,
        invariant=neighbours.INVARIANT_TESTS,
        contract_gate=(neighbours.CONTRACT_GATE_TEST,),
        contract_tier=_CONTRACT_TIER,
        referencing=_REFERENCING, reach=_REACH, direct=_DIRECT, direct_added=len(_DIRECT),
        primary_test=(_PRIMARY,), lane=neighbours.LANE_IMPACT_MAP,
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
    # tier 2: referencing, reach and direct importers (two node ids of one file count
    # once); tier 3: the invariants and the contract gate fill the last three slots.
    assert filled == {
        _CHANGED_TEST, _PRIMARY, *_REFERENCING, *_REACH, *(_file(e) for e in _DIRECT),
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
    """A ranked file listed first still yields to every higher tier."""
    reach = tuple(f"tests/test_reach_{index:02d}.py" for index in range(BUDGET))
    ranked = tuple(f"tests/test_ranked_{index:02d}.py" for index in range(20))
    selection = neighbours.NeighbourSelection(
        tests=(*ranked, *reach), reason="", limit=12, reach=reach
    )
    budgeted = neighbours._with_dev_budget(selection, (), ())
    assert budgeted.tests == reach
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
    ranked = tuple(f"tests/test_impact_{index:02d}.py" for index in range(30))
    impact = neighbours.NeighbourSelection(
        tests=ranked, reason="", limit=12, lane=neighbours.LANE_IMPACT_MAP
    )
    monkeypatch.setattr(neighbours, "_impact_lane", lambda *_args: (impact, ""))
    selection = neighbours.select_neighbour_tests(tmp_path, (), ())
    assert selection.tests == ranked[:BUDGET]
    assert selection.deferred_tests == ranked[BUDGET:]
    assert selection.evidence()["deferred_count"] == len(ranked) - BUDGET


# --- the accept stage --------------------------------------------------------------------

_ALPHA = "tests/test_alpha.py"
_BETA = "tests/test_beta.py"
_GAMMA = "tests/test_gamma.py"
_CAND_TEST = "tests/test_cand.py"
_REQUEST = "req-budget"
_TASK = "task-budget"
_CANDIDATE = ("src/pkg/cand.py",)
_FIN = "a" * 40
_ACC = "b" * 40
_FILES = {
    "pyproject.toml": "",
    "src/pkg/__init__.py": "",
    "src/pkg/helper.py": "H = 1\n",
    "src/pkg/alpha.py": "from pkg import helper\n\nA = helper.H\n",
    "src/pkg/beta.py": "B = 1\n",
    "src/pkg/cand.py": "C = 1\n",
    _ALPHA: "from pkg import alpha\n\n\ndef test_a():\n    assert alpha.A\n",
    _BETA: "from pkg import beta\n\n\ndef test_b():\n    assert beta.B\n",
}


@pytest.fixture()
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    for relative, text in _FILES.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


@pytest.fixture()
def hub(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    root.mkdir()
    return root


@pytest.fixture(autouse=True)
def git(monkeypatch: pytest.MonkeyPatch) -> None:
    """HEAD moved from ``_FIN`` to ``_ACC`` touching ``src/pkg/helper.py``."""

    def run(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        argv = list(argv)
        if argv[:4] == ["git", "rev-parse", "--verify", "--quiet"] and len(argv) == 5:
            oid = argv[4].removesuffix("^{commit}")
            return SimpleNamespace(
                returncode=0 if oid in {_FIN, _ACC} else 1, stdout=oid + "\n", stderr=""
            )
        if argv[:5] == ["git", "diff", "--name-status", "-z", "--no-renames"]:
            return SimpleNamespace(returncode=0, stdout="M\x00src/pkg/helper.py\x00", stderr="")
        raise AssertionError(f"unexpected git argv: {argv}")

    monkeypatch.setattr(neighbours._workspace, "_run", run)


def _reuse(tree: Path) -> dict[str, Any]:
    """A green finalizer record whose candidate digests are taken from ``tree`` now."""
    record = {
        "selected": [_ALPHA, _BETA], "command": "c", "passed": True,
        neighbours.CANDIDATE_DIGESTS_KEY: neighbours.candidate_digests(tree, _CANDIDATE),
    }
    return {
        "full_validation_snapshot": {
            "request_id": _REQUEST,
            "snapshot_base_oid": _FIN,
            "combined_tree": {"canonical_delta_paths": []},
            "tree_identity_sha256": "id-1",
            "neighbour_tests": record,
        },
    }


def _selection(deferred: tuple[str, ...] = (_GAMMA,)) -> neighbours.NeighbourSelection:
    return neighbours.NeighbourSelection(
        tests=(_ALPHA, _BETA), reason="", limit=12, deferred_tests=deferred,
        budget_files=BUDGET,
    )


class _Never:
    """An inline runner the stage must not call."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def __call__(self, *args: Any) -> dict[str, Any]:
        self.calls.append(args)
        return {"passed": True, "duration_seconds": 1.0}


def _stage(
    tree: Path, hub: Any, selection: neighbours.NeighbourSelection, reuse: Any, *,
    tier: str = "medium", inline: Any = None, run_subset: Any = None, **extra: Any,
) -> dict[str, Any]:
    return sweep.accept_neighbour_stage(
        selection, reuse, None,
        inline=inline or (lambda: {**selection.evidence(), "passed": True}),
        combined_tree={"canonical_delta_paths": []},
        workspace=SimpleNamespace(repo=tree, path=tree, base_oid=_ACC),
        request_id=_REQUEST, task_id=_TASK, candidate_paths=_CANDIDATE,
        risk_tier=tier, repo=hub, run_subset=run_subset, **extra,
    )


def test_deferred_tests_land_in_the_sweep_queue_on_an_inline_accept(
    tree: Path, hub: Path
) -> None:
    run_subset = _Never()
    evidence = _stage(tree, hub, _selection(), None, run_subset=run_subset)
    assert evidence[sweep.PATH_KEY] == sweep.PATH_INLINE
    assert run_subset.calls == []
    assert evidence[sweep.QUEUED_TESTS_KEY] == [_GAMMA]
    assert evidence[sweep.QUEUED_COUNT_KEY] == 1
    [entry] = sweep.queued_entries(hub)
    assert entry["request_id"] == _REQUEST and entry["tests"] == [_GAMMA]


@pytest.mark.parametrize("tier", ["high", "critical"])
def test_high_risk_green_record_runs_no_inline_neighbours(
    tree: Path, hub: Path, tier: str
) -> None:
    inline, run_subset = _Never(), _Never()
    evidence = _stage(
        tree, hub, _selection(), _reuse(tree), tier=tier, inline=inline, run_subset=run_subset
    )
    assert inline.calls == [] and run_subset.calls == []
    assert evidence[sweep.PATH_KEY] == sweep.PATH_DEFERRED
    assert evidence["passed"] is True
    # The canonical-drift remainder and the budget's deferred tests share one entry.
    [entry] = sweep.queued_entries(hub)
    assert entry["tests"] == [_ALPHA, _GAMMA]
    assert evidence[sweep.QUEUED_TESTS_KEY] == [_ALPHA, _GAMMA]


def test_unknown_risk_tier_still_runs_inline(tree: Path, hub: Path) -> None:
    evidence = _stage(tree, hub, _selection(), _reuse(tree), tier="")
    assert evidence[sweep.PATH_KEY] == sweep.PATH_INLINE
    assert evidence[sweep.DEFERRAL_DECLINED_KEY] == "risk_tier:unknown"


def test_manager_correction_reselects_only_its_own_paths(tree: Path, hub: Path) -> None:
    reuse = _reuse(tree)
    (tree / "src/pkg/cand.py").write_text("C = 2\n", encoding="utf-8")  # the correction
    asked: list[list[str]] = []
    ran: list[tuple[str, ...]] = []

    def select_corrected(paths: Any) -> neighbours.NeighbourSelection:
        asked.append(list(paths))
        return neighbours.NeighbourSelection(
            tests=(_CAND_TEST,), reason="", limit=12, deferred_tests=("tests/test_late.py",)
        )

    def run_subset(subset: neighbours.NeighbourSelection) -> dict[str, Any]:
        ran.append(subset.tests)
        return {**subset.evidence(), "passed": True}

    inline = _Never()
    evidence = _stage(
        tree, hub, _selection(), None, tier="high", inline=inline, run_subset=run_subset,
        finalization_record=reuse, corrected_paths=list(_CANDIDATE),
        select_corrected=select_corrected,
    )
    assert asked == [list(_CANDIDATE)]
    assert ran == [(_CAND_TEST,)]  # only the correction's own selection ran inline
    assert inline.calls == []
    assert evidence[sweep.PATH_KEY] == sweep.PATH_CORRECTED
    assert evidence["passed"] is True
    assert evidence[sweep.CORRECTION_SELECTION_KEY]["selected"] == [_CAND_TEST]
    [entry] = sweep.queued_entries(hub)
    assert _CAND_TEST not in entry["tests"]
    assert {_GAMMA, "tests/test_late.py"} <= set(entry["tests"])


def test_queue_write_failure_runs_deferred_inline_in_budget_chunks(
    tree: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(sweep, "enqueue", refuse)
    deferred = tuple(sorted(f"tests/test_deferred_{index:02d}.py" for index in range(BUDGET + 3)))
    ran: list[tuple[str, ...]] = []

    def run_subset(subset: neighbours.NeighbourSelection) -> dict[str, Any]:
        assert subset.deferred_tests == ()
        ran.append(subset.tests)
        return {"passed": True, "duration_seconds": 0.5}

    evidence = _stage(tree, hub, _selection(deferred), None, run_subset=run_subset)
    assert ran == [deferred[:BUDGET], deferred[BUDGET:]]
    assert evidence[sweep.DEFERRED_QUEUE_FAILED_KEY] == "queue_write_failed:OSError"
    assert [run["test_count"] for run in evidence[sweep.DEFERRED_INLINE_RUNS_KEY]] == [
        BUDGET, 3
    ]
    assert sweep.queued_entries(hub) == []


def test_queue_write_failure_without_a_runner_refuses_naming_the_cause(
    tree: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(sweep, "enqueue", refuse)
    with pytest.raises(WorkspaceError, match="deferred_unrunnable:queue_write_failed:OSError"):
        _stage(tree, hub, _selection(), None)
