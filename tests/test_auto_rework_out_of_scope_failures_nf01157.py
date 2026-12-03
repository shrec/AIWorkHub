"""NF-2026-01157: no auto-rework relaunch when a failing test lies outside allowed_writes."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_neighbour_tests as neighbours,
    launch_replay_guard,
    task_store,
    validation_auto_rework as auto,
    validation_failed_packet,
)

_TASK = "TASK_SCOPE"
_REQ = "req-scope-0001"
_CMD = "python -m pytest -q tests/test_release_cut_nf01147.py"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "claude-opus-5-5"}
_ALLOWED = ["src/aiworkhub/release_cut.py", "tests/test_release_cut_nf01147.py"]
# The incident's three neighbour modules, deliberately out of order.
_NEIGHBOURS = (
    "tests/test_release_cut_wsl_git_init_nf02194.py",
    "tests/test_release_cut_incremental_nf00976.py",
    "tests/test_release_cut_bump_projection_selection_nf01132.py",
)


def _card(**extra: Any) -> dict[str, Any]:
    return {"task_id": _TASK, "runner": "claude", "topic": "t", "validation_roles": ["reproduction"],
            "allowed_writes": list(_ALLOWED), **extra}


@pytest.fixture
def card(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    current = _card()
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: [])
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda evs, identity: [])
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: current)
    return current


def _row(command: str, nodeids: list[str], *, returncode: int = 1, **extra: Any) -> dict[str, Any]:
    tail = "".join(f"FAILED {nodeid} - AssertionError: no collected line\n" for nodeid in nodeids)
    tail += f"{len(nodeids)} failed, 4 passed in 2.10s\n" if nodeids else "exit 1\n"
    return {"declared_command": command, "command": command, "returncode": returncode,
            "stdout_tail": tail, "stderr_tail": "", **extra}


def _evidence(*rows: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"request_id": _REQ, "validation": list(rows), **extra}


def _plan(evidence: dict[str, Any], error: str = "validation_failed:x") -> dict[str, Any]:
    return auto.plan(Path("."), _METADATA, "validation_failed", error, evidence)


def _neighbour_failure(nodeids: list[str]) -> tuple[dict[str, Any], str]:
    """The incident's shape: declared row green, neighbour row and recorded run red."""
    detail = json.dumps({"tests": list(_NEIGHBOURS), "failed": nodeids, "failed_count": len(nodeids),
                         "failure_kind": neighbours.FAILURE_KIND_TEST})
    error = "validation_failed:" + neighbours.FINALIZATION_FAILURE_PREFIX + detail
    evidence = _evidence(
        _row(_CMD, [], returncode=0),
        _row("python -m pytest -q " + " ".join(_NEIGHBOURS), nodeids, finalization_neighbour=True),
        quality_gate={"full_validation_snapshot": {"neighbour_tests": {
            "passed": False, "selected": list(_NEIGHBOURS), "failed": nodeids,
            "error": neighbours.NEIGHBOUR_FAILURE_PREFIX + detail,
            "failure_kind": neighbours.FAILURE_KIND_TEST}}},
    )
    return evidence, error


def _assert_refused(keys: dict[str, Any], paths: list[str]) -> dict[str, Any]:
    record = keys["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_MANAGER
    assert record["cause"] == "auto_rework_refused:failing_tests_outside_allowed_writes"
    assert record["cause"] == auto.OUT_OF_SCOPE_CAUSE
    assert record["proposed_allowed_writes_amendment"] == paths
    assert "reason" not in record
    # No deferral marker: the manager callback is enqueued as for any manager decision.
    assert "manager_callback_deferred" not in keys
    return record


def test_incident_neighbour_failures_outside_scope_are_refused_with_sorted_paths(card: dict) -> None:
    nodeids = [f"{path}::test_case_{i}" for i, path in enumerate(_NEIGHBOURS * 2)]
    evidence, error = _neighbour_failure(nodeids)
    record = _assert_refused(_plan(evidence, error), sorted(_NEIGHBOURS))
    assert record["prior_auto_returns"] == 0
    # The manager's validation_failed packet names the refusal, uncut.
    packet = validation_failed_packet.packet_from_evidence(
        task_id=_TASK, request_id=_REQ, evidence={**evidence, "validation_auto_rework": record}, roles=None)
    assert packet["auto_rework_decision"] == auto.OUT_OF_SCOPE_CAUSE


def test_declared_row_failing_outside_scope_is_refused(card: dict) -> None:
    evidence = _evidence(_row(_CMD, ["tests/test_other_module.py::test_a", "tests/test_release_cut_nf01147.py::test_b"]))
    _assert_refused(_plan(evidence), ["tests/test_other_module.py"])


def test_only_the_out_of_scope_files_are_proposed(card: dict) -> None:
    nodeids = ["tests/test_release_cut_nf01147.py::test_in_scope", f"{_NEIGHBOURS[1]}::test_out"]
    evidence, error = _neighbour_failure(nodeids)
    _assert_refused(_plan(evidence, error), [_NEIGHBOURS[1]])


def test_out_of_scope_file_named_only_by_the_refusal_text_is_refused(card: dict) -> None:
    # Neighbour row tail without FAILED lines and no recorded run: the error detail still names it.
    detail = json.dumps({"tests": [_NEIGHBOURS[0]], "failed": [f"{_NEIGHBOURS[0]}::test_x"]})
    error = "validation_failed:" + neighbours.FINALIZATION_FAILURE_PREFIX + detail
    evidence = _evidence(_row(_CMD, [], returncode=0), _row("python -m pytest -q x", [], finalization_neighbour=True))
    _assert_refused(_plan(evidence, error), [_NEIGHBOURS[0]])


def test_all_failures_in_scope_still_auto_return(card: dict) -> None:
    evidence = _evidence(_row(_CMD, ["tests/test_release_cut_nf01147.py::test_a"]))
    keys = _plan(evidence)
    record = keys["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert "proposed_allowed_writes_amendment" not in record
    assert keys["manager_callback_deferred"] == {"reason": auto.REASON_CODE}


def test_directory_entry_and_windows_separators_count_as_in_scope(card: dict) -> None:
    card["allowed_writes"] = ["src/aiworkhub/release_cut.py", "tests/release_cut/"]
    evidence = _evidence(_row(_CMD, [r".\tests\release_cut\test_a.py::test_a"]))
    assert _plan(evidence)["validation_auto_rework"]["decision"] == auto.DECISION_AUTO_RETURN


def test_glob_entry_counts_as_in_scope() -> None:
    evidence = _evidence(_row(_CMD, ["tests/test_x_a.py::test_one"]))
    error = "validation_failed:x"
    packet = validation_failed_packet.packet_from_evidence(
        task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)
    covered = ["src/x.py", "tests/test_x_*.py"]
    assert auto.failing_tests_outside_allowed_writes(packet, evidence, error, covered) == []
    uncovered = ["src/x.py", "tests/test_y_*.py"]
    assert auto.failing_tests_outside_allowed_writes(packet, evidence, error, uncovered) == ["tests/test_x_a.py"]


@pytest.mark.parametrize("nodeids", [[], ["/abs/elsewhere/test_y.py::test_a"], ["../escape/test_y.py::test_a"]])
def test_undeterminable_failing_files_keep_todays_auto_return(card: dict, nodeids: list[str]) -> None:
    keys = _plan(_evidence(_row(_CMD, nodeids)))
    assert keys["validation_auto_rework"]["decision"] == auto.DECISION_AUTO_RETURN


@pytest.mark.parametrize("allowed", [None, [], "tests/test_release_cut_nf01147.py"])
def test_unknown_scope_never_refuses(card: dict, allowed: Any) -> None:
    if allowed is None:
        card.pop("allowed_writes")
    else:
        card["allowed_writes"] = allowed
    keys = _plan(_evidence(_row(_CMD, ["tests/test_other_module.py::test_a"])))
    assert keys["validation_auto_rework"]["decision"] == auto.DECISION_AUTO_RETURN


def test_environmental_failure_keeps_its_cause(card: dict) -> None:
    evidence = _evidence(_row(_CMD, ["tests/test_other_module.py::test_a"]),
                         validation_environment_disposition={"kind": "blocked"})
    assert _plan(evidence)["validation_auto_rework"]["cause"] == "environmental"


class _Manager:
    repo = Path(".")

    def __init__(self) -> None:
        self.launches: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launches.append(kwargs)
        return {"ok": True, "request_id": "req-next"}


def test_a_refused_plan_neither_rejects_nor_relaunches(card: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    evidence, error = _neighbour_failure([f"{_NEIGHBOURS[0]}::test_a"])
    evidence.update(_plan(evidence, error))
    card.update(worker_status="review", terminal_substatus="validation_failed",
                terminal_review={"substatus": "validation_failed", "evidence": evidence})
    rejects: list[Any] = []
    monkeypatch.setattr(auto, "_reject_pinned", lambda *args: rejects.append(args) or {"ok": True})
    manager = _Manager()
    receipt = auto.after_finalize(manager, {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ})
    assert receipt is None
    assert rejects == [] and manager.launches == []
