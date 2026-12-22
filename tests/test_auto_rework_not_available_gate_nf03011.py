"""NF-2026-03011: a not_available quality-gate check is never an auto-return.

A blocking gate check whose row is ``not_available`` never ran: the validation
sandbox refused to launch it (``sandbox_environment_blocked:*`` /
``sandbox_unavailable:*``). That is no defect in the candidate, so it must not
auto-reject the card and relaunch a paid worker. The card is held for the
manager instead, the gate itself stays blocking, and a real failed check next to
it keeps today's auto-return for the failed check only.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    launch_replay_guard,
    quality_evidence,
    task_store,
    validation_auto_rework as auto,
    validation_failed_packet as vfp,
)

_TASK = "TASK_NF03011"
_REQ = "req-nf03011-0001"
_CMD = "python -m pytest -q tests/test_x.py"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "claude-opus-5-5"}
_CARD = {"task_id": _TASK, "runner": "claude", "topic": "t", "validation_roles": ["reproduction"]}
_UNAVAILABLE_ID = "pytest:tests/test_neighbour.py"
_REASONS = (
    "sandbox_environment_blocked:landlock refused the launcher",
    "sandbox_unavailable:sandbox runtime missing",
)


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: list(events))
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda evs, identity: [])
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: dict(_CARD))
    return events


def _green_rows() -> list[dict[str, Any]]:
    return [{"declared_command": _CMD, "returncode": 0, "stdout_tail": "3 passed", "stderr_tail": ""}]


def _unavailable_row(reason: str = _REASONS[0], check_id: str = _UNAVAILABLE_ID) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": quality_evidence.STATUS_NOT_AVAILABLE,
        "command": "python -m pytest -q tests/test_neighbour.py",
        "error": reason,
        "summary": reason,
    }


def _failed_row(check_id: str = "lint:ruff", summary: str = "E501 line too long (121 > 110)") -> dict[str, Any]:
    return {"check_id": check_id, "status": "failed", "summary": summary}


def _gate(*rows: dict[str, Any]) -> dict[str, Any]:
    return {"passed": False, "blocking_checks": [row["check_id"] for row in rows], "checks": list(rows)}


def _evidence(gate: dict[str, Any]) -> dict[str, Any]:
    return {"request_id": _REQ, "validation": _green_rows(), "quality_gate": gate}


def _plan_keys(evidence: dict[str, Any]) -> dict[str, Any]:
    return auto.plan(Path("."), _METADATA, "validation_failed", "validation_failed:x", evidence)


# --- a not_available-only gate holds for the manager, never auto-returns ---


@pytest.mark.parametrize("reason", _REASONS)
def test_not_available_only_gate_is_a_manager_hold_not_an_auto_return(history: list, reason: str) -> None:
    keys = _plan_keys(_evidence(_gate(_unavailable_row(reason))))
    record = keys["validation_auto_rework"]
    assert (record["decision"], record["cause"]) == (auto.DECISION_MANAGER, auto.GATE_CHECK_NOT_AVAILABLE_HOLD)
    assert record["quality_gate_not_available"] == [_UNAVAILABLE_ID]
    # No auto-return: the manager callback is not deferred, no reject reason is built.
    assert "manager_callback_deferred" not in keys
    assert record["decision"] not in auto._EXECUTED_DECISIONS
    assert "reason" not in record and "quality_gate_blockers" not in record
    assert record["signature"] is None


def test_the_hold_never_requests_a_relaunch() -> None:
    assert auto.GATE_CHECK_NOT_AVAILABLE_HOLD in auto.RELAUNCH_REASONS
    decision = auto.relaunch_decision(hold=auto.GATE_CHECK_NOT_AVAILABLE_HOLD)
    assert decision == {"relaunch": False, "reason": auto.GATE_CHECK_NOT_AVAILABLE_HOLD}


def test_a_repeated_not_available_gate_stays_held(history: list) -> None:
    evidence = _evidence(_gate(_unavailable_row(), _unavailable_row(_REASONS[1], "mypy")))
    for _ in range(3):
        record = _plan_keys(evidence)["validation_auto_rework"]
        assert record["cause"] == auto.GATE_CHECK_NOT_AVAILABLE_HOLD
        assert record["quality_gate_not_available"] == [_UNAVAILABLE_ID, "mypy"]


def test_not_available_row_is_neither_a_blocker_nor_a_failing_packet_entry() -> None:
    evidence = _evidence(_gate(_unavailable_row()))
    assert auto.quality_gate_blockers(evidence) == []
    assert auto.quality_gate_not_available_checks(evidence) == [_UNAVAILABLE_ID]
    packet = vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)
    assert packet["failing"] == []


# --- the gate itself stays fail-closed ---


def test_the_gate_is_left_blocking_and_unmodified(history: list) -> None:
    evidence = _evidence(_gate(_unavailable_row()))
    before = copy.deepcopy(evidence)
    _plan_keys(evidence)
    assert evidence == before
    assert evidence["quality_gate"]["passed"] is False
    assert evidence["quality_gate"]["blocking_checks"] == [_UNAVAILABLE_ID]


def test_a_blocking_id_without_a_row_is_still_a_blocker() -> None:
    gate = {"passed": False, "blocking_checks": ["ghost"], "checks": []}
    evidence = _evidence(gate)
    assert [entry["check_id"] for entry in auto.quality_gate_blockers(evidence)] == ["ghost"]
    assert auto.quality_gate_not_available_checks(evidence) == []


def test_a_passed_gate_lists_nothing_not_available() -> None:
    gate = {**_gate(_unavailable_row()), "passed": True}
    assert auto.quality_gate_not_available_checks(_evidence(gate)) == []


# --- a real failed check next to a not_available one keeps today's behaviour ---


def test_mixed_gate_auto_returns_for_the_failed_check_only(history: list) -> None:
    failed = _failed_row()
    evidence = _evidence(_gate(failed, _unavailable_row()))
    keys = _plan_keys(evidence)
    record = keys["validation_auto_rework"]
    assert (record["decision"], record["cause"]) == (auto.DECISION_AUTO_RETURN, auto.REASON_CODE)
    assert record["quality_gate_blockers"] == ["lint:ruff"]
    assert "quality_gate_not_available" not in record
    assert keys["manager_callback_deferred"] == {"reason": auto.REASON_CODE}
    reason = record["reason"]
    assert "- quality gate check lint:ruff failed" in reason
    assert _UNAVAILABLE_ID not in reason and "sandbox_environment_blocked" not in reason
    # Same signature as the failed check alone: the unavailable row adds nothing.
    alone = _plan_keys(_evidence(_gate(failed)))["validation_auto_rework"]
    assert record["signature"] == alone["signature"]
    assert record["signature"] == auto.gate_signature(auto.quality_gate_blockers(_evidence(_gate(failed))))


def test_a_failing_declared_row_with_a_not_available_gate_still_auto_returns(history: list) -> None:
    rows = _green_rows()
    rows[0].update(returncode=1, stdout_tail="FAILED tests/test_x.py::test_a - assert 1 == 2\n")
    plain = {"request_id": _REQ, "validation": rows}
    with_gate = {**plain, "quality_gate": _gate(_unavailable_row())}
    first = _plan_keys(plain)["validation_auto_rework"]
    second = _plan_keys(with_gate)["validation_auto_rework"]
    assert first["decision"] == second["decision"] == auto.DECISION_AUTO_RETURN
    assert first["signature"] == second["signature"]
    assert _UNAVAILABLE_ID not in second["reason"]


def test_environmental_disposition_still_wins(history: list) -> None:
    evidence = {**_evidence(_gate(_unavailable_row())), "validation_environment_disposition": {"kind": "environment"}}
    record = _plan_keys(evidence)["validation_auto_rework"]
    assert (record["decision"], record["cause"]) == (auto.DECISION_MANAGER, auto.ENVIRONMENTAL_HOLD)


def test_a_timed_out_check_next_to_a_not_available_one_keeps_its_timeout_verdict(history: list) -> None:
    timed_out = {"check_id": "pytest:slow", "status": "failed", "timed_out": True, "summary": "timeout after 600s"}
    mixed = _evidence(_gate(timed_out, _unavailable_row()))
    alone = _evidence(_gate(timed_out))
    rows = auto._gate_check_rows(mixed)
    assert auto.quality_gate_blockers(mixed) == auto.quality_gate_blockers(alone)
    ids = [entry["check_id"] for entry in auto.quality_gate_blockers(mixed)]
    assert auto.validation_replay_policy.gate_timeout_verdict(ids, rows) is True


# --- no reject is ever written for the hold, so no candidate_code category is recorded ---


def test_after_finalize_never_rejects_or_relaunches_the_hold(
    monkeypatch: pytest.MonkeyPatch, history: list
) -> None:
    evidence = _evidence(_gate(_unavailable_row()))
    evidence.update(_plan_keys(evidence))
    card = {
        **_CARD,
        "worker_status": "review",
        "terminal_substatus": "validation_failed",
        "terminal_review": {"evidence": evidence},
    }
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: card)
    declines: list[str] = []
    monkeypatch.setattr(auto, "record_decline", lambda repo, task_id, request_id, reason: declines.append(reason))

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a not_available gate hold must never reject or relaunch")

    monkeypatch.setattr(auto, "_reject_pinned", refuse)

    class _Manager:
        repo = Path(".")
        launch = staticmethod(refuse)

    event = {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ}
    assert auto.after_finalize(_Manager(), event) is None
    assert declines == [auto.GATE_CHECK_NOT_AVAILABLE_HOLD]
