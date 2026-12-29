"""NF-2026-03369: a write-lease wait during finalization defers, it never blocks the card.

A finished card was set ``finalize_failed`` only because another thread held the
task database write lease past its bounded wait. ``WriteLeaseTimeout`` is a
``RuntimeError`` so the closed transient vocabulary never saw it, and the body of
``_finalize_isolated_request`` turned it into a terminal row before the bounded
deferral could.
"""

from __future__ import annotations

import errno
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    db_writer,
    finalize_retry_dispatch,
    process_launcher,
    terminal_failure_classification,
)

_TIMEOUT_TEXT = "write_lease_timeout:task_queue.sqlite"


def _lease_timeout() -> db_writer.WriteLeaseTimeout:
    return db_writer.WriteLeaseTimeout("x/task_queue.sqlite", 30.0, 30.0)


def _manager(tmp_path: Path) -> process_launcher.ProcessManager:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        isolation_enabled=False,
    )


def _seed(mgr: process_launcher.ProcessManager, request_id: str, task_id: str) -> None:
    mgr._append_event(
        {
            "request_id": request_id,
            "task_id": task_id,
            "runner": "worker-l",
            "topic": "task_mcp",
            "state": "finalizing",
        }
    )


def _capture_terminal_failures(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def _mark(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"ok": True, "callback_enqueued": True}

    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_failure", _mark)
    return calls


def test_write_lease_timeout_is_transient_and_a_plain_runtime_error_is_not() -> None:
    is_transient = terminal_failure_classification.finalizer_attempt_is_transient
    assert is_transient(_lease_timeout()) is True
    assert is_transient(db_writer.WriteLeaseError("other")) is False
    assert is_transient(RuntimeError("no_terminal_event")) is False
    assert is_transient(TypeError("bug")) is False
    assert is_transient(None) is False
    assert is_transient(OSError("io")) is True
    assert is_transient(sqlite3.OperationalError("database is locked")) is True


def test_contended_database_is_only_the_lease_wait_or_a_locked_database() -> None:
    contended = finalize_retry_dispatch.is_contended_database
    assert contended(_lease_timeout()) is True
    assert contended(sqlite3.OperationalError("database is locked")) is True
    assert contended(sqlite3.OperationalError("database table is Busy")) is True
    assert contended(sqlite3.OperationalError("no such table: tasks")) is False
    assert contended(OSError(errno.EACCES, "denied")) is False
    assert contended(TypeError("bug")) is False
    assert contended(RuntimeError("boom")) is False


def test_lease_timeout_in_the_body_defers_then_the_reconciler_settles_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(process_launcher.time, "sleep", lambda *a, **k: None)
    mgr = _manager(tmp_path)
    rid, tid = "req-lease", "TASK-LEASE"
    _seed(mgr, rid, tid)
    calls = _capture_terminal_failures(monkeypatch)
    attempts = {"n": 0}

    def _timeout(request_id: str, supervisor_returncode: int | None = None, *, lock_blocking: bool = True):
        attempts["n"] += 1
        raise _lease_timeout()

    monkeypatch.setattr(mgr, "_finalize_isolated_request", _timeout)

    deferred = mgr._finalize_after_process_exit(rid)
    assert deferred["state"] == "reconcile_pending"
    assert deferred["finalizer_transient_deferral"] is True
    assert deferred["reconciliation_deferred"] == process_launcher.FINALIZER_TRANSIENT_DEFERRAL_REASON
    assert attempts["n"] == 3
    assert calls == []  # no terminal transition: the card stays processing

    def _settles(request_id: str, supervisor_returncode: int | None = None, *, lock_blocking: bool = True):
        return mgr._append_event(
            {"request_id": request_id, "task_id": tid, "runner": "worker-l", "topic": "task_mcp", "state": "review_ready"}
        )

    monkeypatch.setattr(mgr, "_finalize_isolated_request", _settles)
    stats = mgr._reconcile_persisted_requests()
    assert stats["finalized"] == 1
    assert mgr._latest_by_request()[rid]["state"] == "review_ready"
    assert calls == []


def test_lease_timeout_every_pass_ends_finalize_failed_once_with_the_timeout_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(process_launcher.time, "sleep", lambda *a, **k: None)
    mgr = _manager(tmp_path)
    rid, tid = "req-lease-budget", "TASK-LEASE-BUDGET"
    _seed(mgr, rid, tid)
    calls = _capture_terminal_failures(monkeypatch)

    def _timeout(request_id: str, supervisor_returncode: int | None = None, *, lock_blocking: bool = True):
        raise _lease_timeout()

    monkeypatch.setattr(mgr, "_finalize_isolated_request", _timeout)

    budget = process_launcher.FINALIZER_TRANSIENT_DEFERRAL_BUDGET
    states = []
    for _ in range(budget + 3):
        mgr._reconcile_persisted_requests()
        states.append(mgr._latest_by_request()[rid]["state"])

    assert states[:budget] == ["reconcile_pending"] * budget
    assert states[budget:] == ["finalize_failed"] * (len(states) - budget)
    assert len(calls) == 1
    assert calls[0][0][3] == "finalize_failed"
    assert _TIMEOUT_TEXT in calls[0][1]["evidence"]["error"]


class _StubManager:
    def __init__(self, exc: BaseException, events: list[dict[str, Any]] | None = None) -> None:
        self.exc = exc
        self.events = events or [{"request_id": "r", "task_id": "t", "state": "finalizing"}]

    def _finalize_isolated_request(self, request_id: str, returncode: int, **_: Any) -> dict[str, Any]:
        raise self.exc

    def _request_events(self, request_id: str) -> list[dict[str, Any]]:
        return list(self.events)


def test_detached_retry_leaves_the_row_for_the_reconciler_on_a_lease_timeout() -> None:
    result = finalize_retry_dispatch._settle_admitted_once(_StubManager(_lease_timeout()), "r", "t")
    assert result["ok"] is False
    assert result["reconciliation_deferred"] == finalize_retry_dispatch.DATABASE_BUSY_DEFERRAL_REASON
    assert result["state"] == "finalizing"
    assert result["provider_relaunched"] is False
    assert result["workspace_retained"] is True


def test_detached_retry_deferral_is_bounded_by_the_same_budget() -> None:
    budget = process_launcher.FINALIZER_TRANSIENT_DEFERRAL_BUDGET
    spent = [{"request_id": "r", "state": "reconcile_pending", "finalizer_transient_deferral": True}] * budget
    manager = _StubManager(_lease_timeout(), spent)
    assert finalize_retry_dispatch.database_deferral_budget_left(manager, "r") is False
    assert finalize_retry_dispatch.database_deferral_budget_left(_StubManager(_lease_timeout()), "r") is True
