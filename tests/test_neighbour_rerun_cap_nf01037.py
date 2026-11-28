"""NF-2026-01037: a red set over the reporting cap still reruns and meets base.

Measured in a Windows AppContainer: a neighbour run went red with 41 failed and
12 errors from sandbox denials only. ``_rerun_nodes`` returned ``[]`` once more
than ``MAX_REPORTED_FAILURES`` nodes were red, so neither the serial rerun nor
the base comparison ran and the card was refused. The rerun limit is now
``MAX_RERUN_NODES``; the reporting cap only caps what a refusal reports.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Sequence

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub.worker_workspace import WorkspaceError

_CARD = {
    "allowed_writes": ["src/aiworkhub/engine.py"],
    "validation": ["python -m pytest tests/test_declared.py -q"],
}
_FILE = "tests/test_hooks.py"
_OTHER = "tests/test_other.py"
_SELECTION = neighbours.NeighbourSelection(
    tests=(_FILE, _OTHER), reason="", limit=12,
    production_paths=("src/aiworkhub/engine.py",), related_count=2,
)
_WORKSPACE = SimpleNamespace(name="candidate")
_BASE = SimpleNamespace(name="base", base_oid="b" * 40)


def _nodes(count: int) -> list[str]:
    return [f"{_FILE}::test_case_{index}" for index in range(count)]


def _row(
    failed: Sequence[str], errors: Sequence[str] = (), totals: str | None = "auto"
) -> dict[str, Any]:
    failures = [{"test": node, "kind": "failed", "message": "denied"} for node in failed]
    failures += [{"test": node, "kind": "error", "message": "denied"} for node in errors]
    digest: dict[str, Any] = {"failures": failures, "omitted": 0}
    if totals == "auto":
        totals = f"{len(failed)} failed, 3 passed, {len(errors)} errors in 1.20s"
    if totals is not None:
        digest["totals"] = totals
    return {
        "returncode": 1, "timed_out": False, "stdout_tail": "", "pytest_failure_digest": digest,
    }


class _Runner:
    """Answers the candidate runs in order and the base run separately."""

    def __init__(self, candidate: list[dict[str, Any]], base: dict[str, Any] | None = None):
        self.candidate = list(candidate)
        self.base = base
        self.calls = 0

    def __call__(self, workspace: Any, _authority: Any, _route: Any) -> list[dict[str, Any]]:
        self.calls += 1
        if workspace is _BASE:
            assert self.base is not None
            return [dict(self.base)]
        return [dict(self.candidate.pop(0))]


@contextlib.contextmanager
def _base_workspace(_workspace: Any, _card: Any) -> Iterator[Any]:
    yield _BASE


def _run(runner: _Runner) -> dict[str, Any]:
    return neighbours.run_neighbour_tests(
        _SELECTION, _CARD, run=runner, workspace=_WORKSPACE, route_metadata={},
        clock=lambda: 0.0, base_workspace=_base_workspace,
    )


def _detail(exc: pytest.ExceptionInfo[WorkspaceError]) -> dict[str, Any]:
    text = str(exc.value)
    assert text.startswith(neighbours.NEIGHBOUR_FAILURE_PREFIX)
    detail: dict[str, Any] = json.loads(text[len(neighbours.NEIGHBOUR_FAILURE_PREFIX):])
    return detail


def test_rerun_limit_is_separate_from_the_reporting_cap() -> None:
    assert neighbours.MAX_REPORTED_FAILURES == 20
    assert neighbours.MAX_RERUN_NODES > neighbours.MAX_REPORTED_FAILURES


def test_over_cap_red_set_reruns_and_is_base_red() -> None:
    nodes = _nodes(41)
    red = _row(nodes)
    runner = _Runner([red, red], base=red)
    evidence = _run(runner)
    assert evidence["neighbour_rerun"]["nodes"] == nodes
    assert evidence["base_red"]["nodes"] == nodes
    assert evidence["base_red"]["base_oid"] == _BASE.base_oid
    assert runner.calls == 3


def test_file_only_collection_error_is_compared_as_its_file() -> None:
    nodes = _nodes(24)
    red = _row(nodes, errors=[_OTHER])
    evidence = _run(_Runner([red, red], base=red))
    assert evidence["base_red"]["nodes"] == [*nodes, _OTHER]


def test_file_only_collection_error_green_on_base_refuses_capped() -> None:
    nodes = _nodes(24)
    red = _row(nodes, errors=[_OTHER])
    with pytest.raises(WorkspaceError) as exc:
        _run(_Runner([red, red], base=_row(nodes)))
    detail = _detail(exc)
    assert detail["base_red_refused"] == f"base_green:{_OTHER}"
    assert len(detail["failed"]) == neighbours.MAX_REPORTED_FAILURES


def test_node_count_disagreeing_with_totals_refuses_without_rerun() -> None:
    runner = _Runner([_row(_nodes(25), totals="30 failed, 2 passed in 1.00s")])
    with pytest.raises(WorkspaceError) as exc:
        _run(runner)
    assert runner.calls == 1
    assert len(_detail(exc)["failed"]) == neighbours.MAX_REPORTED_FAILURES


def test_over_cap_red_set_without_totals_refuses_without_rerun() -> None:
    runner = _Runner([_row(_nodes(25), totals=None)])
    with pytest.raises(WorkspaceError):
        _run(runner)
    assert runner.calls == 1


def test_totals_fall_back_to_the_stdout_summary_line() -> None:
    nodes = _nodes(22)
    red = _row(nodes, totals=None)
    red["stdout_tail"] = "\n==== 22 failed, 1 passed in 3.10s ====\n"
    evidence = _run(_Runner([red, red], base=red))
    assert evidence["base_red"]["nodes"] == nodes


def test_more_than_max_rerun_nodes_refuses_without_rerun() -> None:
    runner = _Runner([_row(_nodes(neighbours.MAX_RERUN_NODES + 1))])
    with pytest.raises(WorkspaceError) as exc:
        _run(runner)
    assert runner.calls == 1
    assert len(_detail(exc)["failed"]) == neighbours.MAX_REPORTED_FAILURES


def test_unselected_node_over_cap_refuses_without_rerun() -> None:
    runner = _Runner([_row([*_nodes(24), "tests/test_elsewhere.py::test_x"])])
    with pytest.raises(WorkspaceError):
        _run(runner)
    assert runner.calls == 1


def test_over_cap_still_red_but_green_on_base_refuses() -> None:
    nodes = _nodes(30)
    red = _row(nodes)
    with pytest.raises(WorkspaceError) as exc:
        _run(_Runner([red, red], base=_row(nodes[:29])))
    detail = _detail(exc)
    assert detail["base_red_refused"] == f"base_green:{nodes[29]}"
    assert len(detail["failed"]) <= neighbours.MAX_REPORTED_FAILURES


def _workspace_module() -> Any:
    path = Path(__file__).with_name("test_worker_workspace.py")
    spec = importlib.util.spec_from_file_location("_nf01037_worker_workspace", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_prefix_lstat_chained_permission_denial_is_not_permitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _workspace_module()._host_prefix_lstat_permitted

    def denied(_path: Any) -> Any:
        try:
            raise PermissionError(5, "Access is denied")
        except PermissionError as cause:
            raise FileNotFoundError(2, "denied by sandbox") from cause

    monkeypatch.setattr(os, "lstat", denied)
    assert probe() is False


def test_prefix_lstat_unchained_missing_prefix_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _workspace_module()._host_prefix_lstat_permitted

    def missing(_path: Any) -> Any:
        raise FileNotFoundError(2, "no such prefix")

    monkeypatch.setattr(os, "lstat", missing)
    with pytest.raises(FileNotFoundError):
        probe()


def test_real_digest_past_its_message_cap_still_reruns_and_meets_base() -> None:
    """Measured: 50 failed + 131 errors left a 40-item digest, so the parsed
    set never matched the totals and the rerun was skipped. The digest now
    carries the bare node ids past its message cap."""
    from aiworkhub import validation_runner

    failed, errors = _nodes(50), [f"{_OTHER}::test_setup_{i}" for i in range(131)]
    summary = [f"FAILED {node} - denied" for node in failed]
    summary += [f"ERROR {node} - denied" for node in errors]
    stdout = "\n".join([
        "=========================== short test summary info ============================",
        *summary,
        "===== 50 failed, 3 passed, 131 errors in 9.00s =====",
    ])
    digest = validation_runner._pytest_failure_digest(stdout)
    assert digest is not None and digest["omitted"] == 141
    assert len(digest["nodeids"]) == 181
    red = {"returncode": 1, "timed_out": False, "stdout_tail": "", "pytest_failure_digest": digest}
    evidence = _run(_Runner([red, red], base=red))
    assert evidence["base_red"]["nodes"] == [*failed, *errors]


def test_small_digest_carries_no_nodeids() -> None:
    from aiworkhub import validation_runner

    stdout = "== short test summary info ==\nFAILED tests/t.py::a - x\n== 1 failed in 0.10s =="
    digest = validation_runner._pytest_failure_digest(stdout)
    assert digest is not None and "nodeids" not in digest


@pytest.mark.parametrize("param", ["HEAD~1", "--output={target}"])
def test_parametrize_id_with_brace_or_tilde_still_reruns(param: str) -> None:
    # Measured on the dashboard replay: two of 181 red ids carried ``~`` / ``{}``
    # and the whole rerun refused, so the base comparison never ran.
    nodes = [*_nodes(24), f"{_FILE}::test_overlay[{param}]"]
    red = _row(nodes)
    evidence = _run(_Runner([red, red], base=red))
    assert evidence["base_red"]["nodes"] == nodes
