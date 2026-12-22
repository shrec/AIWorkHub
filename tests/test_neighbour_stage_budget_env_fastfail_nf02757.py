"""NF-2026-02757: the neighbour stage has one wall-clock budget and fast-fails on environment faults.

A stubbed runner and a fake clock stand in for pytest: no real subprocess runs.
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
_ENV_MESSAGE = "PermissionError: forbidden_component stat C:\\"
_PAST = neighbours.NEIGHBOUR_STAGE_BUDGET_SECONDS + 1.0


def _node(index: int) -> str:
    return f"{_FILE}::test_case_{index}"


def _row(failures: Sequence[tuple[str, str]]) -> dict[str, Any]:
    items = [{"test": node, "kind": "failed", "message": text} for node, text in failures]
    digest = {"failures": items, "omitted": 0, "totals": f"{len(items)} failed, 3 passed in 1s"}
    return {"returncode": 1, "timed_out": False, "stdout_tail": "", "pytest_failure_digest": digest}


class _Stage:
    """A stubbed runner: scripted ``(rows, clock after the call)`` per call, a command log."""

    def __init__(self, script: Sequence[tuple[list[dict[str, Any]], float]]) -> None:
        self.script = list(script)
        self.commands: list[str] = []
        self.base_runs: list[str] = []
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def run(self, ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        command = authority["validation"][0]
        if ws.name == "base":
            self.base_runs.append(command)
            return [_row([(_node(0), "boom")])]
        self.commands.append(command)
        rows, self.now = self.script[min(len(self.commands), len(self.script)) - 1]
        return [dict(row) for row in rows]

    @contextmanager
    def base_workspace(self, *_args: Any) -> Iterator[Any]:
        yield SimpleNamespace(name="base")

    def call(self) -> dict[str, Any]:
        return neighbours.run_neighbour_tests(
            _SELECTION, _CARD, run=self.run, workspace=_WORKSPACE, route_metadata={},
            clock=self.clock, base_workspace=self.base_workspace,
        )

    def refusal(self) -> dict[str, Any]:
        with pytest.raises(WorkspaceError) as caught:
            self.call()
        return neighbours._refusal_detail(str(caught.value))


def test_budget_constant() -> None:
    assert neighbours.NEIGHBOUR_STAGE_BUDGET_SECONDS == 300


def test_budget_spent_after_candidate_run_defers_the_failed_nodes() -> None:
    nodes = [_node(0), _node(1)]
    stage = _Stage([([_row([(node, "boom") for node in nodes])], _PAST)])
    detail = stage.refusal()
    # NF-2026-02868: one bounded serial rerun runs even with the budget spent.
    assert len(stage.commands) == 2 and "-n 0" in stage.commands[1]
    # NF-2026-02946: base-red still runs once; the stub base fails only node 0.
    assert len(stage.base_runs) == 1
    assert detail["base_red_refused"] == f"neighbour_stage_budget_exhausted;base_green:{_node(1)}"
    assert detail["deferred_nodes"] == nodes
    assert detail["deferred_node_count"] == 2
    assert detail["failed"] == nodes  # the red nodes stay charged: fail closed


def test_budget_spent_after_the_rerun_still_runs_base_red() -> None:
    red = [_row([(_node(0), "boom")])]
    stage = _Stage([(red, 10.0), (red, _PAST)])
    evidence = stage.call()
    assert len(stage.commands) == 2  # the candidate run and one rerun
    assert len(stage.base_runs) == 1  # NF-2026-02946: base-red still runs once
    assert evidence["base_red"]["nodes"] == [_node(0)]
    assert evidence["neighbour_rerun"]["nodes"] == [_node(0)]


def test_environment_only_failure_runs_the_candidate_once() -> None:
    nodes = [_node(0), _node(1)]
    stage = _Stage([([_row([(node, _ENV_MESSAGE) for node in nodes])], 0.0)])
    detail = stage.refusal()
    assert len(stage.commands) == 1  # no rerun
    assert stage.base_runs == []  # no base-red
    assert detail["base_red_refused"] == neighbours.ENVIRONMENT_FAILURE_NOT_RERUN
    assert detail["environment_suspect"] is True
    assert sorted(detail["environment_suspect_nodes"]) == nodes
    assert "deferred_nodes" not in detail


def test_environment_plus_real_failure_keeps_the_rerun_and_base_red_path() -> None:
    mixed = [_row([(_node(0), _ENV_MESSAGE), (_node(1), "assert 1 == 2")])]
    stage = _Stage([(mixed, 0.0)])
    try:
        stage.call()
    except WorkspaceError as exc:
        reason = neighbours._refusal_detail(str(exc)).get("base_red_refused")
        assert reason != neighbours.ENVIRONMENT_FAILURE_NOT_RERUN
        assert reason != "neighbour_stage_budget_exhausted"
    assert len(stage.commands) >= 2  # the candidate run and the serial rerun
    assert stage.base_runs  # the rerun stayed red, so base-red ran


def test_environment_classification_is_fail_closed() -> None:
    assert neighbours._environment_only_failure([_row([(_node(0), "assert 1 == 2")])], None) is False
    assert neighbours._environment_only_failure([_row([(_node(0), _ENV_MESSAGE)])], None) is True
    assert neighbours._environment_only_failure([], None) is False
