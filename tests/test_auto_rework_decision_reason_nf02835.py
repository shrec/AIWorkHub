"""NF-2026-02835: auto-rework records why it did or did not relaunch."""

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
    core,
    launch_replay_guard,
    server,
    task_store,
    validation_auto_rework as auto,
    validation_failed_packet,
)

_TASK = "TASK_DECISION_REASON"
_REQ = "req-decision-0001"
_EVENT = {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ, "runner": "claude", "topic": "t"}


def test_the_reason_vocabulary_is_closed_and_every_reason_is_reachable() -> None:
    cap = launch_replay_guard.REJECT_DEPTH_CAP
    cases: dict[str, dict[str, Any]] = {
        "relaunch_requested": {},
        "relaunch_not_requested": {"requested": False},
        "no_current_plan": {"current_plan": False},
        "environmental": {"hold": "environmental"},
        "card_unreadable": {"hold": "card_unreadable"},
        "no_failing_declared_command": {"hold": "no_failing_declared_command"},
        "scope_change_needed": {"hold": "scope_change_needed"},
        auto.OUT_OF_SCOPE_CAUSE: {"hold": auto.OUT_OF_SCOPE_CAUSE},
        "no_progress": {"no_progress": True},
        "repeat_signature": {"repeat_signature": True},
        "auto_return_cap": {"prior_auto_returns": auto.MAX_AUTO_RETURNS},
        "rework_depth_cap": {"counted_rejects": cap - 1},
        "launch_identity_missing": {"launch_identity": False},
        # NF-2026-02986: a gate-flake replay that is red again is held for the manager.
        auto.GATE_FLAKE_REPLAY_RED_HOLD: {"hold": auto.GATE_FLAKE_REPLAY_RED_HOLD},
        # NF-2026-03160: a gate file red on the candidate and on the base is held for the manager.
        auto.GATE_RED_ON_BASE_HOLD: {"hold": auto.GATE_RED_ON_BASE_HOLD},
        # NF-2026-03011: a gate blocked only by not_available checks is held for the manager.
        auto.GATE_CHECK_NOT_AVAILABLE_HOLD: {"hold": auto.GATE_CHECK_NOT_AVAILABLE_HOLD},
    }
    assert sorted(auto.RELAUNCH_REASONS) == sorted(cases)
    for reason, facts in cases.items():
        assert auto.relaunch_decision(**facts) == {"relaunch": reason == "relaunch_requested", "reason": reason}


def test_an_unknown_hold_is_never_a_relaunch_and_never_a_new_reason() -> None:
    assert auto.relaunch_decision(hold="plan_failed:OSError") == {"relaunch": False, "reason": "no_current_plan"}


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    conn = task_store._connect(task_store.canonical_db_path(repo))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id,runner,topic,mode,status,worker_status,priority,"
            "objective,card_json,created_at,updated_at,claimed_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (_TASK, "claude", "t", "solo", "review", "review", "normal", "obj",
             json.dumps({"task_id": _TASK}), "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "claude"),
        )
        conn.commit()
    finally:
        conn.close()
    return repo


def _declines(repo: Path) -> list[dict[str, Any]]:
    conn = task_store._connect(task_store.canonical_db_path(repo))
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id = ? AND event = ? ORDER BY event_id",
            (_TASK, "validation_auto_rework_declined"),
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(row[0]) for row in rows]


def _reject(monkeypatch: pytest.MonkeyPatch, *, ok: bool = True, **kwargs: Any) -> dict[str, Any]:
    card = {"task_id": _TASK, "status": "pending", "worker_status": "unclaimed"}
    monkeypatch.setattr(core, "reject_review", lambda **_: {
        "ok": ok, "returncode": 0 if ok else 1, "stdout": json.dumps(card) if ok else "", "stderr": "",
    })
    return server.aiworkhub_task_reject_review(task_id=_TASK, reason="redo it", **kwargs)


@pytest.mark.parametrize("disposition", ["pending", "blocked"])
def test_a_reject_without_relaunch_writes_one_decline_event(
    root: Path, monkeypatch: pytest.MonkeyPatch, disposition: str
) -> None:
    reply = _reject(monkeypatch, to=disposition)
    assert reply["ok"] is True and "relaunch" not in reply
    assert [event["reason"] for event in _declines(root)] == ["relaunch_not_requested"]


def test_a_reject_with_relaunch_or_a_refused_reject_writes_no_decline(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "_bounded_relaunch_after_reject", lambda task_id, **_: {"ok": True})
    assert _reject(monkeypatch, relaunch=True)["relaunch"] == {"ok": True}
    assert _reject(monkeypatch, ok=False)["ok"] is False
    assert _declines(root) == []


class _Manager:
    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("a declined plan must not launch")


def _review_card(monkeypatch: pytest.MonkeyPatch, record: dict[str, Any] | None) -> None:
    evidence: dict[str, Any] = {"request_id": _REQ}
    if record is not None:
        evidence["validation_auto_rework"] = record
    card = {"task_id": _TASK, "worker_status": "review", "terminal_substatus": "validation_failed",
            "terminal_review": {"request_id": _REQ, "evidence": evidence}}
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: card)


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        (None, "no_current_plan"),
        ({"decision": "manager", "cause": "rework_depth_cap"}, "rework_depth_cap"),
        ({"decision": "manager", "cause": "scope_change_needed"}, "scope_change_needed"),
        ({"decision": "manager", "cause": "plan_failed:OSError"}, "no_current_plan"),
    ],
)
def test_a_card_without_an_executable_plan_writes_one_decline_event(
    root: Path, monkeypatch: pytest.MonkeyPatch, record: dict[str, Any] | None, reason: str
) -> None:
    _review_card(monkeypatch, record)
    assert auto.after_finalize(_Manager(root), _EVENT) is None
    assert [(event["reason"], event["request_id"]) for event in _declines(root)] == [(reason, _REQ)]


def test_an_unknown_task_or_repo_root_writes_nothing(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert auto.record_decline(root, "TASK_WITHOUT_A_CARD", "", "relaunch_not_requested") is False

    def boom() -> Path:
        raise RuntimeError("no root")

    monkeypatch.setattr(core, "repo_root", boom)
    assert auto.record_decline(None, _TASK, "", "relaunch_not_requested") is False
    assert _declines(root) == []


def test_a_failed_decline_write_never_loses_the_reject_receipt(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("store down")

    monkeypatch.setattr(auto, "_record_event", boom)
    assert _reject(monkeypatch, to="blocked")["ok"] is True


def test_a_failed_decline_write_changes_nothing(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("store down")

    _review_card(monkeypatch, None)
    monkeypatch.setattr(auto, "_record_event", boom)
    monkeypatch.setattr(auto, "_wake_manager", lambda *args: pytest.fail("a decline write woke the manager"))
    assert auto.after_finalize(_Manager(root), _EVENT) is None


def test_the_packet_shows_the_last_decline_reason_only_when_one_exists(root: Path) -> None:
    card = {"task_id": _TASK, "terminal_substatus": "validation_failed",
            "terminal_review": {"request_id": _REQ, "evidence": {}}}
    before = validation_failed_packet.build_packet(card, repo_root=root)
    assert before is not None and "auto_rework_decline_reason" not in before
    assert auto.record_decline(root, _TASK, _REQ, "relaunch_not_requested") is True
    assert auto.record_decline(root, _TASK, _REQ, "no_current_plan") is True
    packet = validation_failed_packet.build_packet(card, repo_root=root)
    assert packet is not None and packet["auto_rework_decline_reason"] == "no_current_plan"
