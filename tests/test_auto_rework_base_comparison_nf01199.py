"""NF-2026-01199: the out-of-scope refusal names what the base check said about each source."""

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
)

_TASK = "TASK_BASE_CMP"
_REQ = "req-base-cmp-0001"
_CMD = "python -m pytest -q tests/test_release_cut_nf01147.py"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "claude-opus-5-5"}
_ALLOWED = ["src/aiworkhub/release_cut.py", "tests/test_release_cut_nf01147.py"]
_NEIGHBOUR = "tests/test_release_cut_incremental_nf00976.py"
_NEIGHBOUR_CMD = "python -m pytest -q " + _NEIGHBOUR
_OUT_OF_SCOPE_DECLARED = "tests/test_other_module.py"


@pytest.fixture
def card(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    current: dict[str, Any] = {"task_id": _TASK, "runner": "claude", "topic": "t",
                               "validation_roles": ["reproduction"], "allowed_writes": list(_ALLOWED)}
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: [])
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda evs, identity: [])
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: current)
    return current


def _row(command: str, nodeids: list[str], *, returncode: int = 1, **extra: Any) -> dict[str, Any]:
    tail = "".join(f"FAILED {nodeid} - AssertionError\n" for nodeid in nodeids)
    tail += f"{len(nodeids)} failed, 4 passed in 2.10s\n" if nodeids else "exit 1\n"
    return {"declared_command": command, "command": command, "returncode": returncode,
            "stdout_tail": tail, "stderr_tail": "", **extra}


def _plan(evidence: dict[str, Any], error: str = "validation_failed:x") -> dict[str, Any]:
    return auto.plan(Path("."), _METADATA, "validation_failed", error, evidence)


def _neighbour_refusal(nodeids: list[str], base_red_refused: str | None = None) -> tuple[dict[str, Any], str]:
    """The incident shape: declared row green, neighbour row and recorded run red."""
    detail: dict[str, Any] = {"tests": [_NEIGHBOUR], "failed": nodeids, "failed_count": len(nodeids),
                              "failure_kind": neighbours.FAILURE_KIND_TEST}
    if base_red_refused is not None:
        detail["base_red_refused"] = base_red_refused
    error = "validation_failed:" + neighbours.FINALIZATION_FAILURE_PREFIX + json.dumps(detail)
    evidence = {
        "request_id": _REQ,
        "validation": [
            _row(_CMD, [], returncode=0),
            _row(_NEIGHBOUR_CMD, nodeids, finalization_neighbour=True),
        ],
        "quality_gate": {"full_validation_snapshot": {"neighbour_tests": {
            "passed": False, "selected": [_NEIGHBOUR], "failed": nodeids,
            "error": neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail),
            "failure_kind": neighbours.FAILURE_KIND_TEST}}},
    }
    return evidence, error


def _assert_refused(keys: dict[str, Any], paths: list[str]) -> dict[str, Any]:
    record = keys["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_MANAGER
    assert record["cause"] == "auto_rework_refused:failing_tests_outside_allowed_writes"
    assert record["cause"] == auto.OUT_OF_SCOPE_CAUSE
    assert record["proposed_allowed_writes_amendment"] == paths
    assert "reason" not in record
    assert "manager_callback_deferred" not in keys
    return record


def test_base_green_verdict_and_detail_are_named(card: dict) -> None:
    evidence, error = _neighbour_refusal([f"{_NEIGHBOUR}::test_a"], "base_green:tests/x.py::t")
    # NF-2026-02682: a base-green tests/ neighbour is auto-amended and returned, not held.
    record = _plan(evidence, error)["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert record["auto_amend_allowed_writes"] == [_NEIGHBOUR]
    assert record["base_comparison"] == [{
        "source": "finalization_neighbour", "verdict": "base_green", "detail": "base_green:tests/x.py::t",
    }]


def test_base_unavailable_verdict_is_named(card: dict) -> None:
    refused = "base_unavailable:OSError:no worktree"
    evidence, error = _neighbour_refusal([f"{_NEIGHBOUR}::test_a"], refused)
    record = _assert_refused(_plan(evidence, error), [_NEIGHBOUR])
    assert record["base_comparison"] == [{
        "source": "finalization_neighbour", "verdict": "base_unavailable", "detail": refused,
    }]


def test_declared_only_out_of_scope_failure_is_not_compared(card: dict) -> None:
    evidence = {"request_id": _REQ, "validation": [_row(_CMD, [f"{_OUT_OF_SCOPE_DECLARED}::test_a"])]}
    record = _assert_refused(_plan(evidence), [_OUT_OF_SCOPE_DECLARED])
    assert record["base_comparison"] == [{"source": "declared_validation", "verdict": "not_compared"}]


def test_refusal_without_base_red_refused_key_is_unknown(card: dict) -> None:
    evidence, error = _neighbour_refusal([f"{_NEIGHBOUR}::test_a"])
    record = _assert_refused(_plan(evidence, error), [_NEIGHBOUR])
    assert record["base_comparison"] == [{"source": "finalization_neighbour", "verdict": "unknown", "detail": ""}]


def test_unparseable_recorded_refusal_is_unknown_and_never_raises(card: dict) -> None:
    nodeid = f"{_NEIGHBOUR}::test_a"
    evidence = {
        "request_id": _REQ,
        "validation": [_row(_CMD, [], returncode=0), _row(_NEIGHBOUR_CMD, [], finalization_neighbour=True)],
        "quality_gate": {"full_validation_snapshot": {"neighbour_tests": {
            "passed": False, "selected": [_NEIGHBOUR], "failed": [nodeid],
            "error": neighbours.NEIGHBOUR_FAILURE_PREFIX + "{not json",
            "failure_kind": neighbours.FAILURE_KIND_TEST}}},
    }
    record = _assert_refused(_plan(evidence), [_NEIGHBOUR])
    assert record["base_comparison"] == [{"source": "finalization_neighbour", "verdict": "unknown", "detail": ""}]


def test_detail_is_clipped_to_300_characters(card: dict) -> None:
    evidence, error = _neighbour_refusal([f"{_NEIGHBOUR}::test_a"], "base_green:" + "x" * 400)
    # NF-2026-02682: base-green is now an auto-return; the comparison rides on it.
    entry = _plan(evidence, error)["validation_auto_rework"]["base_comparison"][0]
    assert entry["verdict"] == "base_green"
    assert len(entry["detail"]) == 300


def test_base_comparison_leaves_decision_and_amendment_unchanged(card: dict) -> None:
    # NF-2026-02682: only base_green changes the decision now; any other verdict does not.
    with_base = _plan(*_neighbour_refusal([f"{_NEIGHBOUR}::test_a"], "base_unavailable:x"))["validation_auto_rework"]
    without_base = _plan(*_neighbour_refusal([f"{_NEIGHBOUR}::test_a"]))["validation_auto_rework"]
    assert "base_comparison" in with_base and "base_comparison" in without_base
    strip = lambda record: {k: v for k, v in record.items() if k != "base_comparison"}  # noqa: E731
    assert strip(with_base) == strip(without_base)
    assert with_base["proposed_allowed_writes_amendment"] == [_NEIGHBOUR]
    assert with_base["cause"] == auto.OUT_OF_SCOPE_CAUSE
    assert with_base["auto_scope_refused"] == auto.AUTO_SCOPE_NOT_BASE_GREEN
