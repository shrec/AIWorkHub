"""NF-2026-00999: an automatic rework relaunch carries the manager's last reject reason."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import launch_replay_guard, task_store, validation_auto_rework as auto  # noqa: E402

_TASK = "TASK_MANAGER_FEEDBACK"
_REQ = "req-feedback-0001"
_CMD = "python -m pytest -q tests/test_x.py"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "claude-opus-5-5"}
_CARD = {"task_id": _TASK, "runner": "claude", "topic": "t", "validation_roles": ["reproduction", "lint"]}
_SECTION = "manager feedback from the last reject (still applies):"
_SIGNATURE = "ab" * 32
_PACKET = {
    "failing": [
        {"command": _CMD, "exit_code": 1, "timed_out": False, "failing_nodeids": [], "tail": "1 failed\n"}
    ],
}


@pytest.fixture(autouse=True)
def history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda evs, identity: [])
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: dict(_CARD))


def _evidence() -> dict[str, Any]:
    return {
        "request_id": _REQ,
        "validation": [
            {"declared_command": _CMD, "command": "/abs/" + _CMD, "returncode": 1,
             "stdout_tail": "FAILED tests/test_x.py::test_a - AssertionError: assert 1 == 2\n1 failed in 1.23s\n",
             "stderr_tail": ""},
        ],
    }


def _decide(reject_events: list[dict[str, Any]]) -> dict[str, Any]:
    return auto._decide(Path("."), _METADATA, "validation_failed", "validation_failed:x", _evidence(), reject_events)


def _auto_row() -> dict[str, Any]:
    return {"reason": auto._HEADER.format(signature=_SIGNATURE, count=1) + "\nreason_code=validation_auto_rework"}


def test_build_reason_carries_feedback_with_header_on_line_one() -> None:
    reason = auto.build_reason(_PACKET, _SIGNATURE, 1, manager_feedback="use the X helper")
    assert "use the X helper" in reason
    assert _SECTION in reason
    first_line = reason.split("\n", 1)[0]
    assert first_line == auto._HEADER.format(signature=_SIGNATURE, count=1)
    match = auto._HEADER_RE.match(reason)
    assert match is not None and match.group(1) == _SIGNATURE
    assert reason.index(_SECTION) < reason.index("- failing command:")


def test_build_reason_without_feedback_has_no_section() -> None:
    assert _SECTION not in auto.build_reason(_PACKET, _SIGNATURE, 1)


def test_decide_carries_latest_manager_reject_after_an_auto_return() -> None:
    record = _decide([_auto_row(), {"reason": "use the X helper"}])
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert "use the X helper" in record["reason"]
    assert record["manager_feedback_carried"] is True
    assert auto._HEADER_RE.match(record["reason"]) is not None


def test_decide_prefers_the_most_recent_manager_reject() -> None:
    record = _decide([{"reason": "old advice"}, _auto_row(), {"reason": "newest advice"}])
    assert "newest advice" in record["reason"]
    assert "old advice" not in record["reason"]


def test_decide_with_only_auto_returns_carries_no_feedback() -> None:
    record = _decide([_auto_row()])
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert record["manager_feedback_carried"] is False
    assert _SECTION not in record["reason"]


def test_oversized_manager_reason_stays_within_reason_max_bytes() -> None:
    record = _decide([{"reason": "use the X helper " * 2000}])
    assert record["manager_feedback_carried"] is True
    assert _SECTION in record["reason"]
    assert len(record["reason"].encode("utf-8")) <= auto.REASON_MAX_BYTES
    assert auto._HEADER_RE.match(record["reason"]) is not None


def test_oversized_feedback_keeps_its_head_not_its_tail() -> None:
    feedback = "HEADMARK use the X helper " + "filler " * 1000 + "TAILMARK"
    reason = auto.build_reason(_PACKET, _SIGNATURE, 1, manager_feedback=feedback)
    assert "HEADMARK" in reason
    assert "TAILMARK" not in reason
    assert len(reason.encode("utf-8")) <= auto.REASON_MAX_BYTES


def test_feedback_never_pushes_the_failure_tail_out() -> None:
    tail = "".join(f"log line {n:04d}\n" for n in range(600)) + "LASTLINE the failure end"
    assert len(tail.encode("utf-8")) > auto._TAIL_MAX_BYTES
    nodeids = [f"tests/test_x.py::test_case_{n:03d}" for n in range(40)]
    packet = {
        "failing": [
            {"command": _CMD, "exit_code": 1, "timed_out": False, "failing_nodeids": nodeids, "tail": tail}
        ],
    }
    feedback = "HEADMARK " + "advice " * 2000 + "TAILMARK"
    reason, carried = auto.reason_with_feedback(packet, _SIGNATURE, 1, manager_feedback=feedback)
    assert "LASTLINE the failure end" in reason
    assert len(reason.encode("utf-8")) <= auto.REASON_MAX_BYTES
    assert carried is (_SECTION in reason)
    assert "TAILMARK" not in reason
    assert auto._HEADER_RE.match(reason) is not None


def test_feedback_is_omitted_when_no_room_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    packet = {
        "failing": [
            {"command": _CMD, "exit_code": 1, "timed_out": False, "failing_nodeids": [],
             "tail": "".join(f"log line {n:04d}\n" for n in range(600)) + "LASTLINE the failure end"}
        ],
    }
    base = len(auto.build_reason(packet, _SIGNATURE, 1).encode("utf-8"))
    monkeypatch.setattr(auto, "REASON_MAX_BYTES", base + 20)
    reason, carried = auto.reason_with_feedback(packet, _SIGNATURE, 1, manager_feedback="use the X helper")
    assert carried is False
    assert _SECTION not in reason
    assert "LASTLINE the failure end" in reason
    assert len(reason.encode("utf-8")) <= auto.REASON_MAX_BYTES
