"""NF-2026-02583: a red neighbour that is not retried names which exit refused it.

``_rerun_nodes`` had six early exits that all surfaced as the single refusal
``rerun_not_attempted:no_rerunnable_failed_nodes``. Each exit now reports its own
``rerun_not_attempted:<reason>``; the prefix is unchanged.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Sequence

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub.worker_workspace import WorkspaceError

_FILE = "tests/test_hooks.py"
_OTHER = "tests/test_other.py"
_CARD = {"task_id": "T", "validation": ["python -m pytest tests/test_declared.py -q"]}
_SELECTION = neighbours.NeighbourSelection(
    tests=(_FILE,), reason="", limit=12, production_paths=("src/aiworkhub/engine.py",),
    related_count=1,
)
_WORKSPACE = SimpleNamespace(name="candidate")
_PREFIX = "rerun_not_attempted:"


def _nodes(count: int, path: str = _FILE) -> list[str]:
    return [f"{path}::test_case_{index}" for index in range(count)]


def _row(
    failed: Sequence[str], totals: str | None = "auto", clipped: bool = False
) -> dict[str, Any]:
    failures = [{"test": node, "kind": "failed", "message": "boom"} for node in failed]
    if clipped:
        failures[0]["test_clipped"] = True
    digest: dict[str, Any] = {"failures": failures, "omitted": 0}
    if totals == "auto":
        totals = f"{len(failed)} failed, 3 passed in 1.20s"
    if totals is not None:
        digest["totals"] = totals
    return {"returncode": 1, "timed_out": False, "stdout_tail": "", "pytest_failure_digest": digest}


def _plan(rows: Sequence[dict[str, Any]], rerunnable: bool = True) -> tuple[list[str], str]:
    return neighbours._rerun_plan(_SELECTION, rows, rerunnable)


def _refused_reason(rows: list[dict[str, Any]]) -> str:
    def run(_ws: Any, _authority: Any, _meta: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in rows]

    with pytest.raises(WorkspaceError) as caught:
        neighbours.run_neighbour_tests(
            _SELECTION, _CARD, run=run, workspace=_WORKSPACE, route_metadata={},
            clock=lambda: 0.0,
        )
    refused = neighbours._refusal_detail(str(caught.value))["base_red_refused"]
    assert isinstance(refused, str)
    return refused


def test_prefix_is_unchanged() -> None:
    assert neighbours.RERUN_NOT_ATTEMPTED == _PREFIX


def test_not_rerunnable() -> None:
    assert _plan([_row(_nodes(1))], rerunnable=False) == ([], "not_rerunnable")


def test_no_rows() -> None:
    assert _plan([]) == ([], "no_rows")


def test_clipped_node() -> None:
    assert _plan([_row(_nodes(1), clipped=True)]) == ([], "clipped_node")


def test_truncated_node() -> None:
    legacy = [f"{_FILE}::test_x[{'1' * 290}..."]
    assert _plan([_row(legacy)]) == ([], "truncated_node")


def test_over_max_nodes() -> None:
    count = neighbours.MAX_RERUN_NODES + 1
    assert _plan([_row(_nodes(count))]) == ([], f"over_max_nodes:{count}")


def test_totals_mismatch() -> None:
    count = neighbours.MAX_REPORTED_FAILURES + 1
    row = _row(_nodes(count), totals=f"{count + 5} failed, 3 passed in 1.20s")
    assert _plan([row]) == ([], "totals_mismatch")


def test_node_outside_selection() -> None:
    outside = _nodes(1, _OTHER)[0]
    assert _plan([_row([*_nodes(1), outside])]) == ([], f"node_outside_selection:{outside}")


def test_no_failed_nodes() -> None:
    assert _plan([_row([])]) == ([], "no_failed_nodes")


def test_rerunnable_set_has_no_reason() -> None:
    nodes = _nodes(2)
    assert _plan([_row(nodes)]) == (nodes, "")
    assert neighbours._rerun_nodes(_SELECTION, [_row(nodes)], True) == nodes
    assert neighbours._rerun_nodes(_SELECTION, [], True) == []


def test_refusal_carries_the_reason_of_the_exit_that_fired() -> None:
    count = neighbours.MAX_RERUN_NODES + 1
    outside = _nodes(1, _OTHER)[0]
    assert _refused_reason([_row(_nodes(count))]) == f"{_PREFIX}over_max_nodes:{count}"
    assert _refused_reason([_row([outside])]) == f"{_PREFIX}node_outside_selection:{outside}"
    assert _refused_reason([_row(_nodes(1), clipped=True)]) == f"{_PREFIX}clipped_node"


def test_refusal_without_a_verdict_is_not_rerunnable() -> None:
    def refused(_ws: Any, _authority: Any, _meta: Any) -> list[dict[str, Any]]:
        raise WorkspaceError("validation_spawn_refused")

    with pytest.raises(WorkspaceError) as caught:
        neighbours.run_neighbour_tests(
            _SELECTION, _CARD, run=refused, workspace=_WORKSPACE, route_metadata={},
        )
    detail = neighbours._refusal_detail(str(caught.value))
    assert detail["base_red_refused"] == f"{_PREFIX}not_rerunnable"
