"""NF-2026-03031: validation auto-rework acts once per request; an orphaned relaunch is never silent.

Two after_finalize calls for one validation_failed request (the finalize and
the retry-finalization call sites) must yield exactly one pinned reject and
one relaunch; the loser records a neutral decline, never ``reject_failed`` and
never a manager wake. A relaunch whose starting reservation is then retired as
orphaned is handed to the owed-relaunch drain, which relaunches the card.
Every launch here is a fake: no real worker is started.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    process_launcher,
    process_launcher_ext2,
    task_engine,
    task_store,
    validation_auto_rework as auto,
)

_TASK = "TASK_NF03031"
_RUNNER = "claude_worker_nf03031"
_REQ = "req-nf03031-1"
_NEXT = "req-nf03031-next"
_CMD = "python -m pytest -q tests/test_x.py"
_ADAPTER = "claude_cli"
_MODEL = "claude-opus-5-5"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": _ADAPTER, "model": _MODEL}
_FINALIZED = {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ, "runner": "claude", "topic": "t"}
_GATE_ENVS = (process_launcher.ALLOW_LAUNCH_ENV, process_launcher.ALLOW_WRITES_ENV)
_EXPECTED_LAUNCH = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": _ADAPTER, "model": _MODEL}


def _sql(repo: Path, statement: str, params: tuple = ()) -> list:
    conn = task_store._connect(task_store.canonical_db_path(repo))
    try:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _events(repo: Path, event: str) -> list[dict[str, Any]]:
    rows = _sql(repo, "SELECT payload_json FROM task_events WHERE task_id=? AND event=? ORDER BY event_id",
                (_TASK, event))
    return [json.loads(row[0]) for row in rows]


@pytest.fixture
def wakes(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    calls: list[tuple] = []

    def enqueue(repo: Path, task_id: str, card: Any, transition: str, request_id: str) -> bool:
        calls.append((task_id, transition, request_id))
        return True

    monkeypatch.setattr(auto, "_enqueue_wake", enqueue)
    return calls


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real canonical store with a planned validation_failed review; gates open."""
    for name in _GATE_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    now = datetime.now(timezone.utc).isoformat()
    card = {"task_id": _TASK, "callback_required": True, "coordinator_provider": "claude", "claim_epoch": 1,
            "allowed_writes": ["src/x.py", "tests/test_x.py"], "required_outputs": ["src/x.py"],
            "validation": [_CMD], "validation_roles": ["reproduction"]}
    _sql(repo,
         "INSERT INTO tasks(task_id, runner, topic, status, worker_status, card_json,"
         " created_at, updated_at, claimed_by, origin_thread_id)"
         " VALUES (?, ?, 't', 'processing', 'processing', ?, ?, ?, ?, ?)",
         (_TASK, _RUNNER, json.dumps(card), now, now, _RUNNER, "thread-nf03031"))
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    monkeypatch.setenv("AIWORKHUB_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(
        auto, "_base_triage",
        lambda repo_, card_, record: (auto._unrunnable_triage("nf03031_test"), {"failing": []}),
    )
    monkeypatch.setattr(auto, "_manager_accept_in_flight", lambda repo_, request_id, task_id: False)

    def resolve(card_: Any, *, task_id: str, authority_repo: Path, predecessor_request_id: str | None) -> tuple:
        evidence = (card_.get("terminal_review") or {}).get("evidence") or {}
        if predecessor_request_id != evidence.get("request_id"):
            return None, f"predecessor_request_id_stale:{predecessor_request_id}"
        return None, None

    monkeypatch.setattr(core, "_resolve_reject_review_predecessor", resolve)
    tail = "FAILED tests/test_x.py::test_a - AssertionError: assert 1 == 2\n1 failed in 1.0s\n"
    evidence: dict[str, Any] = {
        "request_id": _REQ,
        "request_identity": {"request_id": _REQ, "task_id": _TASK},
        "validation": [{"declared_command": _CMD, "command": _CMD, "returncode": 1,
                        "stdout_tail": tail, "stderr_tail": ""}],
    }
    evidence.update(auto.plan(repo, _METADATA, "validation_failed", "validation_failed:x", evidence))
    assert evidence["validation_auto_rework"]["decision"] == auto.DECISION_AUTO_RETURN
    marked = task_engine.mark_terminal_review(repo, _TASK, _RUNNER, "validation_failed", evidence=evidence)
    assert marked["ok"] is True, marked
    return repo


class _Manager:
    def __init__(self, repo: Path, request_id: str = _NEXT) -> None:
        self.repo = repo
        self.request_id = request_id
        self.launches: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            self.launches.append(kwargs)
        return {"ok": True, "request_id": self.request_id}


def _assert_once(store: Path, manager: _Manager, wakes: list[tuple], second: dict[str, Any] | None) -> None:
    assert manager.launches == [_EXPECTED_LAUNCH]
    assert len(_events(store, "reject_review")) == 1
    # None: the reject cleared the planned review, so no plan is current any more.
    assert second is None or second["state"] != "reject_failed"
    assert second is None or "manager_woken" not in second
    assert wakes == []
    # The loser never shadows the winner's receipt (the packet and the drain read it).
    assert auto.executed_auto_return_state(store, _TASK, _REQ) == "relaunched"
    assert [e["state"] for e in _events(store, auto.EVENT)] == ["relaunched"]


def test_concurrent_after_finalize_rejects_and_relaunches_once(
    store: Path, wakes: list[tuple], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both calls pass the review check and sit in base triage (the long window)
    # before either rejects: the incident's overlap.
    barrier = threading.Barrier(2, timeout=60)

    def triage(repo_: Path, card_: Any, record: Any) -> tuple:
        barrier.wait()
        return auto._unrunnable_triage("nf03031_test"), {"failing": []}

    monkeypatch.setattr(auto, "_base_triage", triage)
    manager = _Manager(store)
    receipts: list[dict[str, Any]] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            receipt = auto.after_finalize(manager, _FINALIZED)
            assert receipt is not None
            receipts.append(receipt)
        except BaseException as exc:  # noqa: BLE001 -- surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not errors, errors
    assert sorted(r["state"] for r in receipts) == sorted(["relaunched", auto.SIBLING_HANDLED]), receipts
    loser = next(r for r in receipts if r["state"] == auto.SIBLING_HANDLED)
    _assert_once(store, manager, wakes, loser)
    declines = _events(store, auto.DECLINE_EVENT)
    # The neutral skip, in the closed reason vocabulary a sequential caller uses too.
    assert [(d["request_id"], d["reason"]) for d in declines] == [(_REQ, auto.NO_CURRENT_PLAN)]
    assert auto.NO_CURRENT_PLAN in auto.RELAUNCH_REASONS


def test_sequential_second_after_finalize_is_neutral(store: Path, wakes: list[tuple]) -> None:
    manager = _Manager(store)

    first = auto.after_finalize(manager, _FINALIZED)
    second = auto.after_finalize(manager, _FINALIZED)

    assert first is not None and first["state"] == "relaunched", first
    _assert_once(store, manager, wakes, second)


def test_sibling_reject_seen_after_a_stale_card_read_is_neutral(
    store: Path, wakes: list[tuple], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The second caller read the card before the first committed its reject.
    manager = _Manager(store)
    snapshot = task_store.get_task(store, _TASK)
    assert auto.after_finalize(manager, _FINALIZED)["state"] == "relaunched"
    real_get = auto.task_store.get_task
    reads = iter([snapshot])

    def stale_first_read(repo: Any, task_id: str) -> Any:
        return next(reads, None) or real_get(repo, task_id)

    monkeypatch.setattr(auto.task_store, "get_task", stale_first_read)
    second = auto.after_finalize(manager, _FINALIZED)

    assert second is not None and second["state"] == auto.SIBLING_HANDLED, second
    _assert_once(store, manager, wakes, second)


def _planned_reason(store: Path) -> str:
    card = task_store.get_task(store, _TASK)
    return str(card["terminal_review"]["evidence"]["validation_auto_rework"]["reason"])


@pytest.mark.parametrize("manager_reason", ["other", "prefix"])
def test_genuine_reject_refusal_still_records_reject_failed_and_wakes(
    store: Path, wakes: list[tuple], monkeypatch: pytest.MonkeyPatch, manager_reason: str
) -> None:
    # A reject row of this very request, but not this plan's reason (a manager's);
    # one that is a strict prefix of the plan's reason is still not the sibling.
    planned = _planned_reason(store)
    reason = "manager says no" if manager_reason == "other" else planned.strip()[:22]
    assert reason != planned.strip()
    now = datetime.now(timezone.utc).isoformat()
    _sql(store,
         "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
         (_TASK, "reject_review", "manager", json.dumps({"request_id": _REQ, "reason": reason}), now))
    refusal = {"ok": False, "error": f"reject_not_reviewable:task_id={_TASK} -- the card is not in review"}
    monkeypatch.setattr(auto, "_reject_pinned", lambda *_a, **_k: dict(refusal))
    manager = _Manager(store)

    receipt = auto.after_finalize(manager, _FINALIZED)

    assert receipt is not None and receipt["state"] == "reject_failed", receipt
    assert receipt["error"].startswith("reject_not_reviewable")
    assert receipt["manager_woken"] is True
    assert wakes == [(_TASK, "validation_failed", _REQ)]
    assert manager.launches == []
    assert auto.executed_auto_return_state(store, _TASK, _REQ) == "reject_failed"
    assert _events(store, auto.DECLINE_EVENT) == []


class _Ledger:
    """The retire pass's manager surface: the repo and a ledger append."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.rows: list[dict[str, Any]] = []

    def _append_event(self, row: dict[str, Any]) -> dict[str, Any]:
        self.rows.append(dict(row))
        return {"recorded": True}


def _retire_orphan(repo: Path, request_id: str) -> int:
    ticks = process_launcher._pid_start_ticks(os.getpid())
    assert ticks is not None
    reservation = {
        "request_id": request_id, "task_id": _TASK, "runner": "claude", "topic": "t",
        "adapter_id": _ADAPTER, "state": "starting",
        # The owner pid now carries other start ticks: proven gone.
        "owner_pid": os.getpid(), "owner_pid_start_ticks": ticks + 1,
    }
    latest = {request_id: reservation}
    retired = process_launcher_ext2.retire_orphaned_starting_reservations(
        _Ledger(repo), (latest, ("generation",)),
        parse_durable_pid=process_launcher._parse_durable_pid,
        pid_identity_evidence=process_launcher._pid_identity_evidence,
        identity_mismatch=process_launcher.PidIdentityVerdict.MISMATCH,
    )
    assert latest[request_id]["blocked_reason"] == process_launcher_ext2.ORPHANED_RESERVATION_REASON
    return retired


def test_orphaned_auto_rework_relaunch_is_owed_and_drained(store: Path, wakes: list[tuple]) -> None:
    assert auto.after_finalize(_Manager(store), _FINALIZED)["state"] == "relaunched"
    assert task_store.canonical_status(task_store.get_task(store, _TASK)) == "pending"

    assert _retire_orphan(store, _NEXT) == 1

    marker = auto.owed_relaunch_path(store, _TASK)
    noted = json.loads(marker.read_text(encoding="utf-8"))
    assert noted["schema_id"] == auto.ORPHANED_RELAUNCH_SCHEMA_ID
    assert noted["orphaned_request_id"] == _NEXT
    drainer = _Manager(store, request_id="req-nf03031-third")

    settled = auto.drain_owed_relaunch(drainer, marker.name)

    assert settled == {"state": "relaunched", "reason": ""}, settled
    assert drainer.launches == [_EXPECTED_LAUNCH]
    assert not marker.exists()
    latest = _events(store, auto.EVENT)[-1]
    assert latest["state"] == "relaunched" and latest["request_id"] == _REQ
    assert latest["orphaned_request_id"] == _NEXT
    assert latest["relaunch"]["request_id"] == "req-nf03031-third"
    assert wakes == []
    assert [e["state"] for e in _events(store, auto.EVENT)] == ["relaunched", auto.STATE_RELAUNCH_OWED, "relaunched"]
    # Drained once: a second pass finds nothing to launch.
    assert auto.drain_owed_relaunch(drainer, marker.name)["state"] == "gone"
    assert len(drainer.launches) == 1

    # The replacement is orphaned too: bounded, the manager is woken instead.
    assert _retire_orphan(store, "req-nf03031-third") == 1
    again = auto.drain_owed_relaunch(drainer, marker.name)

    assert again == {"state": "dropped", "reason": "manager_woken:orphaned_again"}, again
    assert len(drainer.launches) == 1
    assert wakes == [(_TASK, "launch_failed", _REQ)]
    assert auto.executed_auto_return_state(store, _TASK, _REQ) == "relaunch_failed"
    assert not marker.exists()


class _OwnerDied(BaseException):
    """The launching process dies inside ``launch``: no receipt is ever written."""


class _DyingManager(_Manager):
    def launch(self, **kwargs: Any) -> dict[str, Any]:
        super().launch(**kwargs)
        raise _OwnerDied


def test_orphan_before_the_receipt_wakes_the_manager_for_the_request(store: Path, wakes: list[tuple]) -> None:
    with pytest.raises(_OwnerDied):
        auto.after_finalize(_DyingManager(store), _FINALIZED)
    assert task_store.canonical_status(task_store.get_task(store, _TASK)) == "pending"
    assert auto.executed_auto_return_state(store, _TASK, _REQ) == ""
    assert _retire_orphan(store, "req-nf03031-lost") == 1
    marker = auto.owed_relaunch_path(store, _TASK)
    drainer = _Manager(store)

    settled = auto.drain_owed_relaunch(drainer, marker.name)

    assert settled == {"state": "dropped", "reason": "manager_woken:orphaned_before_receipt"}, settled
    assert drainer.launches == []
    assert wakes == [(_TASK, "launch_failed", _REQ)]
    latest = _events(store, auto.EVENT)[-1]
    assert latest["state"] == "relaunch_failed" and latest["request_id"] == _REQ
    assert latest["manager_woken"] is True
    assert not marker.exists()


def test_orphan_that_is_not_the_auto_rework_relaunch_is_dropped(store: Path) -> None:
    assert auto.after_finalize(_Manager(store), _FINALIZED)["state"] == "relaunched"
    assert _retire_orphan(store, "req-nf03031-someone-else") == 1
    marker = auto.owed_relaunch_path(store, _TASK)
    drainer = _Manager(store)

    settled = auto.drain_owed_relaunch(drainer, marker.name)

    assert settled == {"state": "dropped", "reason": "not_auto_rework_relaunch"}
    assert drainer.launches == []
    assert not marker.exists()


def test_orphan_note_never_replaces_an_owed_marker(tmp_path: Path) -> None:
    owed = {"schema_id": auto.OWED_RELAUNCH_SCHEMA_ID, "request_id": _REQ, "owner_prompt": "", **_EXPECTED_LAUNCH}
    path = auto._write_owed_marker(tmp_path, owed)
    data = path.read_bytes()

    assert auto.note_orphaned_relaunch(tmp_path, _TASK, _NEXT, runner="claude", topic="t") is False
    assert path.read_bytes() == data


def test_newer_orphan_replaces_an_older_orphan_note(tmp_path: Path) -> None:
    assert auto.note_orphaned_relaunch(tmp_path, _TASK, _NEXT, runner="claude", topic="t") is True
    assert auto.note_orphaned_relaunch(tmp_path, _TASK, "req-newer", runner="claude", topic="t") is True
    noted = json.loads(auto.owed_relaunch_path(tmp_path, _TASK).read_bytes())
    assert noted["orphaned_request_id"] == "req-newer"


def test_failed_wake_keeps_the_orphan_note(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(_OwnerDied):
        auto.after_finalize(_DyingManager(store), _FINALIZED)
    assert _retire_orphan(store, "req-nf03031-lost") == 1
    marker = auto.owed_relaunch_path(store, _TASK)

    def boom(*_args: Any) -> bool:
        raise OSError("callback store unavailable")

    monkeypatch.setattr(auto, "_wake_relaunch_failed", boom)

    settled = auto.drain_owed_relaunch(_Manager(store), marker.name)

    assert settled == {"state": "kept", "reason": "wake_failed:OSError"}, settled
    assert marker.exists()
