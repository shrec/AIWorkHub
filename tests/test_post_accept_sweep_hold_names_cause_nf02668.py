"""NF-2026-02668: an unparsed sweep red reruns in isolation and its hold names the cause.

Measured: sweep ``001797254414416-a88bb2b8`` was red / ``failures_unparsed`` with no
``attempts`` key and its hold named no test, so accept_preview reported a bare
``post_accept_neighbour_sweep_hold`` on every candidate. These tests drive
:func:`sweep.run_sweep` with injected executors (no pytest subprocess):

* the a88bb2b8 shape (red, no named node) through the production executor reruns
  once with the owner's serial command and records both attempts;
* a runner red that ran but lost the refusal shape (a timeout or crash row on the
  exception) is red and rerun, never an unrunnable skip;
* every red attempt carries a bounded, ANSI-stripped output tail;
* the hold, its blocker reason, the NeedFix and the callback result name the cause,
  the first nodes (the unaccounted swept nodes when none was named) and the evidence;
* NF-2026-02914: a red unnamed after its rerun is narrowed per file and holds only what
  that names; one that cannot be named is an environment outcome that never holds.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import post_accept_neighbour_sweep as sweep
from aiworkhub.worker_workspace import WorkspaceError

_HEAD = "8e69788b" + "0" * 32
_FILE = "tests/test_aiworkhub_source_graph_single_writer_owner_b953.py"
_OTHER = "tests/test_other.py"
_CRASH = "INTERNALERROR> worker 'gw2' crashed while running"
_GREEN = {"passed": True, "sweep_head": _HEAD}


@pytest.fixture()
def hub(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    root.mkdir()
    return root


@pytest.fixture(autouse=True)
def _canonical_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _HEAD)


def _enqueue(hub: Path, request_id: str, tests: list[str]) -> None:
    sweep.enqueue(
        hub, request_id=request_id, task_id="t-" + request_id, canonical_head=_HEAD,
        changed_paths=[f"src/{request_id}.py"], tests=tests, promoted_commit=_HEAD,
    )


def _refusal(*nodes: str, tail: str = "", first_failure: str = "") -> WorkspaceError:
    detail: dict[str, Any] = {
        "tests": [], "failed": list(nodes), "failed_count": len(nodes), "failed_omitted": 0,
    }
    if tail:
        detail["output_tail"] = tail
    if first_failure:
        # A named refusal carries no output_tail (NF-2026-02408), only its first failure.
        detail["first_failure"] = first_failure
    return WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))


def _row_error(stdout: str, *, timed_out: bool = True) -> WorkspaceError:
    """A runner error that ran pytest but carries no refusal detail: only its rows."""
    error = WorkspaceError("neighbour validation timed out")
    error.results = [{  # type: ignore[attr-defined]
        "command": "python -m pytest -n 4 " + _FILE,
        "returncode": None if timed_out else 3,
        "timed_out": timed_out,
        "stdout_tail": stdout,
        "stderr_tail": "",
    }]
    return error


class _Scripted:
    """Answers each call from ``outcomes``; carries a serial variant that reports serial."""

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, ...]] = []
        self.serial_calls: list[tuple[str, ...]] = []

        def serial_variant(tests: tuple[str, ...]) -> Any:
            return self._answer(tests, self.serial_calls)

        setattr(serial_variant, sweep.SERIAL_STATE_ATTR, {"serial": True, "reason": ""})
        setattr(self, sweep.SERIAL_VARIANT_ATTR, serial_variant)

    def _answer(self, tests: tuple[str, ...], record: list[tuple[str, ...]]) -> Any:
        record.append(tests)
        if not self.outcomes:
            pytest.fail(f"unexpected extra run of {tests}")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def __call__(self, tests: tuple[str, ...]) -> Any:
        return self._answer(tests, self.calls)


def _record(hub: Path, result: dict[str, Any]) -> dict[str, Any]:
    return json.loads((hub / result["evidence_path"]).read_text(encoding="utf-8"))


# --- the a88bb2b8 shape through the production executor ---------------------------------


class _Owner:
    """``base_commit_workspace`` / ``run_neighbour_tests`` stand-ins that always refuse."""

    def __init__(self, tree: Path, error: Exception) -> None:
        self.tree = tree
        self.error = error
        self.commands: list[str] = []

    @contextlib.contextmanager
    def base(self, _anchor: Any, _card: Any) -> Iterator[SimpleNamespace]:
        yield SimpleNamespace(path=self.tree, repo=self.tree, base_oid=_HEAD)

    def run_neighbour_tests(self, selection: Any, card: Any, *, run: Any, workspace: Any,
                            route_metadata: Any, base_workspace: Any) -> dict[str, Any]:
        command = neighbours.neighbour_command(
            selection.tests, tree=neighbours._tree_root(workspace)
        )
        for row in run(workspace, {"validation": [command]}, route_metadata):
            self.commands.append(row["command"])
        raise self.error


def _rows(_ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
    return [{"command": command, "returncode": 1} for command in authority["validation"]]


def test_a88bb2b8_shape_reruns_in_isolation_and_records_attempts(
    hub: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    owner = _Owner(tree, _refusal(tail=_CRASH))
    monkeypatch.setattr(neighbours, "base_commit_workspace", owner.base)
    monkeypatch.setattr(neighbours, "run_neighbour_tests", owner.run_neighbour_tests)
    monkeypatch.setattr(neighbours, "_tree_root", lambda workspace: str(workspace.path))
    monkeypatch.setattr(sweep, "_argfile_unsupported", lambda: "")
    execute = sweep.neighbour_executor(tree, {"validation": []}, _rows, {})
    _enqueue(hub, "r1", [_FILE])

    result = sweep.run_sweep(hub, execute=execute)

    # The rerun ran: the swept file once more, with the owner's serial command, each run
    # passing its node list through the owner's argfile form (NF-2026-02914).
    assert len(owner.commands) == 2
    for ran, serial in zip(owner.commands, (False, True), strict=True):
        owned = neighbours.neighbour_command([_FILE], serial=serial, tree=str(tree))
        assert ran == neighbours.argfile_command(owned, [_FILE], ran.rsplit(" ", 2)[-2][1:])
    assert result["attempt_count"] == 2
    record = _record(hub, result)
    one, two = record["attempts"]
    assert (one["attempt"], one["cause"], one["tests"]) == (1, "failures_unparsed", [_FILE])
    assert (two["attempt"], two["cause"], two["tests"]) == (2, "failures_unparsed", [_FILE])
    assert _CRASH in one["output_tail"] and _CRASH in two["output_tail"]
    # NF-2026-02914: one entry cannot be narrowed and nothing was named, so it no longer
    # holds the lane: an environment outcome naming cause, unaccounted nodes and evidence.
    assert result["status"] == sweep.STATUS_ENVIRONMENT and result["hold"] is False
    assert sweep.hold_state(hub) is None
    cause = f"{sweep.CAUSE_UNNAMED_AFTER_NARROWING}:not_narrowable:failures_unparsed"
    assert result["cause"] == cause and record["needfix"]["cause"] == cause
    assert record["needfix"]["failing_tests"] == []
    assert record["needfix"]["unaccounted_tests"] == [_FILE]
    for reason in (record["needfix"]["hold_reason"], result["hold_reason"]):
        assert cause in reason and _FILE in reason
        assert result["evidence_path"] in reason


# --- a red the runner reported only through its rows --------------------------------------


def test_a_timed_out_row_is_red_and_rerun_not_an_unrunnable_skip(hub: Path) -> None:
    _enqueue(hub, "r1", [_FILE])
    execute = _Scripted(_row_error("collected 6 items\n" + _CRASH), _GREEN)
    result = sweep.run_sweep(hub, execute=execute)
    assert execute.calls == [(_FILE,)] and execute.serial_calls == [(_FILE,)]
    assert result["status"] == sweep.STATUS_GREEN
    assert result["cause"] == sweep.CAUSE_LOAD_FLAKE_RERUN_GREEN
    assert result["hold"] is False and sweep.hold_state(hub) is None
    one, two = _record(hub, result)["attempts"]
    assert (one["status"], one["cause"]) == (sweep.STATUS_RED, "failures_unparsed")
    assert _CRASH in one["output_tail"]
    assert two["status"] == sweep.STATUS_GREEN and "output_tail" not in two


def test_a_red_that_reproduces_on_the_rerun_is_narrowed_and_holds_what_it_names(
    hub: Path,
) -> None:
    _enqueue(hub, "r1", [_OTHER, _FILE])
    node = f"{_FILE}::test_crash"
    # NF-2026-02914: unnamed twice, so each file runs alone: one names a node, one not.
    execute = _Scripted(
        _row_error("first " + _CRASH), _row_error("again " + _CRASH),
        _row_error(f"FAILED {node} - boom", timed_out=False), _row_error("third " + _CRASH),
    )
    result = sweep.run_sweep(hub, execute=execute)
    # Nothing named: the rerun covers the whole sorted union, then one run per file.
    assert execute.serial_calls == [(_FILE, _OTHER), (_FILE,), (_OTHER,)]
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert result["cause"] == "neighbour_tests_failed" and result["failed_count"] == 1
    record = _record(hub, result)
    assert [row["status"] for row in record["attempts"]] == [sweep.STATUS_RED] * 4
    assert "first " + _CRASH in record["attempts"][0]["output_tail"]
    assert "again " + _CRASH in record["attempts"][1]["output_tail"]
    assert record["attempts"][2]["failed"] == [node]
    assert [run["status"] for run in record[sweep.NARROWED_KEY]] == [sweep.STATUS_RED] * 2
    needfix = record["needfix"]
    assert needfix["cause"] == "neighbour_tests_failed" and needfix["failing_tests"] == [node]
    assert needfix["evidence_path"] == result["evidence_path"]
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == [node]
    # The named node and the file that still named nothing are both re-queued.
    [recheck] = sweep.queued_entries(hub)
    assert recheck["tests"] == [node, _OTHER]


def test_named_red_reason_lists_the_first_nodes_and_counts_the_rest(hub: Path) -> None:
    nodes = [f"{_FILE}::test_{index}" for index in range(sweep.HOLD_REASON_NODES + 2)]
    first = f"FAILED {nodes[0]} - AssertionError: boom"
    _enqueue(hub, "r1", [_FILE])
    # NF-2026-02805: a named red rerun is isolated once more (attempt 3), red again here.
    execute = _Scripted(
        _refusal(*nodes, first_failure=first), _refusal(*nodes, first_failure=first),
        _refusal(*nodes, first_failure=first),
    )
    result = sweep.run_sweep(hub, execute=execute)
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == nodes
    assert hold["cause"] == "neighbour_tests_failed" and hold["unaccounted_tests"] == []
    reason = hold["reason"]
    assert reason.startswith("post_accept_neighbour_sweep_red")
    assert all(node in reason for node in nodes[: sweep.HOLD_REASON_NODES])
    assert nodes[-1] not in reason and "(+2 more)" in reason
    assert result["failing_tests"] == nodes[: sweep.HOLD_REASON_NODES]
    assert len(reason) <= sweep.MAX_HOLD_REASON_CHARS
    # A named red without output still records its structured first failure.
    for attempt in _record(hub, result)["attempts"]:
        assert attempt["output_tail"] == first


def test_every_red_attempt_tail_is_bounded_and_ansi_free(hub: Path) -> None:
    long = "\x1b[31m" + "x" * (3 * sweep.MAX_OUTPUT_TAIL_CHARS) + "THE-END\x1b[0m"
    _enqueue(hub, "r1", [_FILE])
    result = sweep.run_sweep(hub, execute=_Scripted(_row_error(long), _row_error(long)))
    for attempt in _record(hub, result)["attempts"]:
        tail = attempt["output_tail"]
        assert len(tail) <= sweep.MAX_OUTPUT_TAIL_CHARS
        assert tail.endswith("THE-END") and "\x1b" not in tail


def test_unrunnable_without_rows_is_not_rerun_but_names_its_cause(hub: Path) -> None:
    _enqueue(hub, "r1", [_FILE])
    execute = _Scripted(RuntimeError("C:/private/someone checkout failed"))
    result = sweep.run_sweep(hub, execute=execute)
    assert len(execute.calls) == 1 and execute.serial_calls == []
    assert result["status"] == sweep.STATUS_UNRUNNABLE and result["hold"] is True
    [attempt] = _record(hub, result)["attempts"]
    # The tail never carries exception text (it can name host paths or users).
    assert attempt["output_tail"] == ""
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["cause"] == "sweep_unrunnable:RuntimeError"
    assert hold["unaccounted_tests"] == [_FILE]
    assert "sweep_unrunnable:RuntimeError" in hold["reason"] and "someone" not in hold["reason"]


def test_execute_keeps_its_five_value_contract() -> None:
    status, failed, cause, evidence, complete = sweep._execute(
        _Scripted(_row_error(_CRASH)), (_FILE,)
    )
    assert (status, failed, cause, evidence, complete) == (
        sweep.STATUS_RED, [], "failures_unparsed", None, False
    )
