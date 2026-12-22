"""NF-2026-02946: the base-red comparison still runs after the neighbour early exits.

A spent stage budget (NF-2026-02757) still gets one bounded serial ``-n 0`` rerun of at
most ``MAX_FLAKY_RERUN_NODES`` nodes before base-red (NF-2026-02868), and a red set the
rerun planner declines as ``not_rerunnable`` (NF-2026-02558/02583) with every
red node parsed goes straight to the same base-red run: nodes red on canonical HEAD are
excused as ``base_red``, a node green there stays charged and is named. A collection
error of a file with selected nodes counts as inside the selection (NF-2026-02729). A
stubbed runner, a stubbed base and a fake clock stand in for pytest: no real subprocess
runs.
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Iterator, Sequence

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub.worker_workspace import WorkspaceError

_FILE = "tests/test_hooks.py"
_CARD = {"task_id": "T", "validation": ["python -m pytest tests/test_declared.py -q"]}
_SELECTION = neighbours.NeighbourSelection(
    tests=(_FILE,), reason="", limit=12, production_paths=("src/aiworkhub/engine.py",),
    related_count=1,
)
_WORKSPACE = SimpleNamespace(name="candidate")
_PAST = neighbours.NEIGHBOUR_STAGE_BUDGET_SECONDS + 1.0
_BUDGET = neighbours.NEIGHBOUR_STAGE_BUDGET_EXHAUSTED
_NOT_RERUNNABLE = neighbours.RERUN_NOT_ATTEMPTED + "not_rerunnable"


def _node(index: int) -> str:
    return f"{_FILE}::test_case_{index}"


def _row(nodes: Sequence[str], totals: str | None = "auto") -> dict[str, Any]:
    items = [{"test": node, "kind": "failed", "message": "assert 1 == 2"} for node in nodes]
    digest: dict[str, Any] = {"failures": items, "omitted": 0}
    if totals == "auto":
        digest["totals"] = f"{len(items)} failed, 3 passed in 1s"
    elif totals is not None:
        digest["totals"] = totals
    return {"returncode": 1, "timed_out": False, "stdout_tail": "", "pytest_failure_digest": digest}


class _Stage:
    """Candidate rows and clock per call, the nodes the base fails, and a call log."""

    def __init__(
        self,
        candidate: list[dict[str, Any]],
        *,
        base_red: Sequence[str],
        now_after_candidate: float = 0.0,
        verdict: bool = True,
        base_unbuildable: bool = False,
    ) -> None:
        self.candidate = candidate
        self.base_red = list(base_red)
        self.now_after_candidate = now_after_candidate
        self.verdict = verdict
        self.base_unbuildable = base_unbuildable
        self.commands: list[str] = []
        self.base_runs: list[str] = []
        self.base_built = 0
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def run(self, ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        command = authority["validation"][0]
        if ws.name == "base":
            self.base_runs.append(command)
            return [_row(self.base_red)]
        self.commands.append(command)
        self.now = self.now_after_candidate
        rows = [dict(row) for row in self.candidate]
        if not self.verdict:
            # A refusal that is not a plain test verdict, still carrying red rows.
            exc = WorkspaceError("validation_spawn_refused")
            exc.results = rows  # type: ignore[attr-defined]
            raise exc
        return rows

    @contextmanager
    def base_workspace(self, *_args: Any) -> Iterator[Any]:
        self.base_built += 1
        if self.base_unbuildable:
            raise WorkspaceError("base_unbuildable")
        yield SimpleNamespace(name="base", base_oid="b" * 40)

    def call(self) -> dict[str, Any]:
        return neighbours.run_neighbour_tests(
            _SELECTION, _CARD, run=self.run, workspace=_WORKSPACE, route_metadata={},
            clock=self.clock, base_workspace=self.base_workspace,
        )

    def refusal(self) -> dict[str, Any]:
        with pytest.raises(WorkspaceError) as caught:
            self.call()
        return neighbours._refusal_detail(str(caught.value))


def test_budget_spent_and_every_node_red_on_base_is_base_red() -> None:
    nodes = [_node(0), _node(1)]
    stage = _Stage([_row(nodes)], base_red=nodes, now_after_candidate=_PAST)
    evidence = stage.call()
    # NF-2026-02868: a small red gets one serial rerun even with the budget spent.
    assert len(stage.commands) == 2
    assert "-n 0" in stage.commands[1]
    assert len(stage.base_runs) == 1  # base-red ran once, after the rerun
    assert evidence["base_red"]["nodes"] == nodes
    assert evidence["base_red"]["base_source"] == "canonical_head"
    assert evidence["validation"][0]["returncode"] == 1
    assert evidence["neighbour_rerun"]["nodes"] == nodes


def test_budget_spent_and_the_serial_rerun_green_is_flaky_not_base_red() -> None:
    nodes = [_node(0), _node(1)]
    stage = _Stage([_row(nodes)], base_red=nodes, now_after_candidate=_PAST)
    green = [{"returncode": 0, "timed_out": False, "stdout_tail": ""}]
    candidate_run = stage.run

    def run(ws: Any, authority: Any, meta: Any) -> list[dict[str, Any]]:
        if ws.name != "base" and stage.commands:  # the rerun is the second candidate call
            stage.commands.append(authority["validation"][0])
            return green
        return candidate_run(ws, authority, meta)

    stage.run = run  # type: ignore[method-assign]
    evidence = stage.call()
    assert len(stage.commands) == 2 and "-n 0" in stage.commands[1]
    assert stage.base_runs == []  # the rerun decided: no base-red
    assert evidence["neighbour_flaky_rerun"]["nodes"] == nodes
    assert "base_red" not in evidence


def test_budget_spent_over_the_flaky_cap_gets_no_rerun() -> None:
    count = neighbours.MAX_FLAKY_RERUN_NODES + 1
    nodes = [_node(index) for index in range(count)]
    stage = _Stage([_row(nodes)], base_red=nodes, now_after_candidate=_PAST)
    detail = stage.refusal()
    assert len(stage.commands) == 1  # past the cap the serial rerun is refused
    assert stage.base_runs == []
    assert f"over_max_nodes:{count}" in detail["base_red_refused"]


def test_collection_error_of_a_file_with_selected_nodes_is_inside_the_selection() -> None:
    selected = [f"{_FILE}::test_a", f"{_FILE}::test_b"]
    assert neighbours._node_outside_selection([_FILE], selected) == ""
    assert neighbours._node_outside_selection([_FILE, selected[0]], selected) == ""
    other = "tests/test_other.py"
    assert neighbours._node_outside_selection([other], selected) == other
    assert neighbours._node_outside_selection([f"{_FILE}::test_c"], selected) == (
        f"{_FILE}::test_c"
    )


def test_budget_spent_and_a_node_green_on_base_refuses_naming_it() -> None:
    nodes = [_node(0), _node(1)]
    stage = _Stage([_row(nodes)], base_red=[_node(0)], now_after_candidate=_PAST)
    detail = stage.refusal()
    assert len(stage.commands) == 2  # the candidate run and one serial rerun
    assert len(stage.base_runs) == 1
    assert detail["base_red"] is False
    assert detail["base_red_refused"] == f"{_BUDGET};base_green:{_node(1)}"
    assert detail["deferred_nodes"] == nodes
    assert detail["failed"] == nodes  # still charged: fail closed


def test_budget_spent_and_an_unbuildable_base_refuses_as_before() -> None:
    nodes = [_node(0)]
    stage = _Stage([_row(nodes)], base_red=nodes, now_after_candidate=_PAST,
                   base_unbuildable=True)
    detail = stage.refusal()
    assert stage.base_built == 1 and stage.base_runs == []
    assert detail["base_red_refused"] == (
        f"{_BUDGET};base_unavailable:WorkspaceError:base_unbuildable"
    )
    assert detail["deferred_nodes"] == nodes


def test_budget_spent_over_the_base_red_cap_refuses_without_a_base() -> None:
    count = neighbours.MAX_BASE_RED_NODES + 1
    nodes = [_node(index) for index in range(count)]
    stage = _Stage([_row(nodes)], base_red=nodes, now_after_candidate=_PAST)
    detail = stage.refusal()
    assert stage.base_built == 0 and stage.base_runs == []
    assert detail["base_red_refused"] == f"{_BUDGET};over_max_base_red_nodes:{count}"


def test_rerun_not_attempted_and_red_on_base_is_excused() -> None:
    nodes = [_node(0)]
    stage = _Stage([_row(nodes)], base_red=nodes, verdict=False)
    evidence = stage.call()
    assert len(stage.commands) == 1  # never re-run on the candidate
    assert len(stage.base_runs) == 1
    assert evidence["base_red"]["nodes"] == nodes


def test_rerun_not_attempted_and_green_on_base_refuses_naming_it() -> None:
    nodes = [_node(0)]
    stage = _Stage([_row(nodes)], base_red=[], verdict=False)
    detail = stage.refusal()
    assert detail["base_red_refused"] == f"{_NOT_RERUNNABLE};base_green:{_node(0)}"
    assert "deferred_nodes" not in detail


@pytest.mark.parametrize("totals", [None, "5 failed, 3 passed in 1s"])
def test_rerun_not_attempted_with_unaccounted_failures_refuses_as_before(
    totals: str | None,
) -> None:
    # Pytest's red count must equal the parsed nodes: an unparsed failure may be real.
    nodes = [_node(0)]
    stage = _Stage([_row(nodes, totals=totals)], base_red=nodes, verdict=False)
    detail = stage.refusal()
    assert stage.base_built == 0 and stage.base_runs == []
    assert detail["base_red_refused"] == _NOT_RERUNNABLE


def test_rerun_not_attempted_with_a_timed_out_row_refuses_as_before() -> None:
    nodes = [_node(0)]
    row = {**_row(nodes), "timed_out": True}
    stage = _Stage([row], base_red=nodes, verdict=False)
    detail = stage.refusal()
    assert stage.base_built == 0
    assert detail["base_red_refused"] == _NOT_RERUNNABLE
