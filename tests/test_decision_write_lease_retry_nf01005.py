"""NF-2026-01005: a manager reject survives a write lease held by another writer.

Measured: a lock held for 37 s made ``aiworkhub_task_reject_review`` fail on its
first ``write_lease_timeout``, and a plain retry then succeeded.  The reject now
retries (bounded, ``core.retry_on_write_lease_timeout``) only the steps that
precede its durable write -- the lease acquisition and the atomic archive
transition -- so a retry can never apply the decision twice.  A timeout that
persists is still raised, with the holder and duration in its message.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core, db_writer, task_store

_NOW = "2026-10-24T00:00:00+00:00"
_RUNNER = "claude_task_mcp_runtime_wiring"
_TOPIC = "task_mcp"
_MANAGER = "nf01005-manager"
_REQUEST_ID = "d" * 32
_TASK_ID = "NF-2026-01005-card"


def _timeout() -> db_writer.WriteLeaseTimeout:
    holder = {"pid": 4242, "acquired_at_epoch": time.time() - 37.0, "callsite": "other_writer"}
    return db_writer.WriteLeaseTimeout("task_queue.sqlite", 10.0, 10.0, holder)


def _db(root: Path) -> str:
    readiness = task_store.storage_readiness(root)
    assert readiness.ready, readiness.reason
    return str(readiness.canonical_db)


def _seed_review_ready(root: Path) -> None:
    conn = sqlite3.connect(_db(root))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, mode, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, origin_thread_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_TASK_ID, _RUNNER, _TOPIC, "solo", "pending", "unclaimed", "normal", "objective",
             json.dumps({"origin_thread_id": "nf01005-thread"}), _NOW, _NOW, None,
             "nf01005-thread"),
        )
        conn.commit()
    finally:
        conn.close()
    assert core.claim_start_exact(_TASK_ID, _RUNNER, _TOPIC)["ok"] is True
    assert core.mark_review(_TASK_ID, runner=_RUNNER, topic=_TOPIC)["ok"] is True
    conn = sqlite3.connect(_db(root))
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (_TASK_ID,)).fetchone()
        card = json.loads(row[0])
        terminal = card.get("terminal_review")
        terminal = terminal if isinstance(terminal, dict) else {}
        evidence = terminal.get("evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        evidence["request_identity"] = {"request_id": _REQUEST_ID, "task_id": _TASK_ID}
        terminal["evidence"] = evidence
        card["terminal_review"] = terminal
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?", (json.dumps(card), _TASK_ID)
        )
        conn.commit()
    finally:
        conn.close()


def _rows(root: Path) -> tuple[str, int]:
    conn = sqlite3.connect(_db(root))
    try:
        status = conn.execute(
            "SELECT status FROM tasks WHERE task_id=?", (_TASK_ID,)
        ).fetchone()[0]
        events = conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id=? AND event='reject_review'",
            (_TASK_ID,),
        ).fetchone()[0]
    finally:
        conn.close()
    return status, events


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setattr(core, "WRITE_LEASE_RETRY_BACKOFF_S", 0.0)
    monkeypatch.setattr(core, "_verified_manager_actor", lambda: _MANAGER)
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **kw: None)
    _seed_review_ready(root)
    return root


def _arm_connect(monkeypatch: pytest.MonkeyPatch, *, failures: int | None) -> list[int]:
    """Make write connections raise a timeout ``failures`` times (``None`` = always)."""
    real = core._canonical_connect
    attempts: list[int] = []

    def connect(*, readonly: bool = False, repo: Any = None) -> Any:
        if readonly:
            return real(readonly=True) if repo is None else real(readonly=True, repo=repo)
        attempts.append(1)
        if failures is None or len(attempts) <= failures:
            raise _timeout()
        return real() if repo is None else real(repo=repo)

    monkeypatch.setattr(core, "_canonical_connect", connect)
    return attempts


def test_reject_retries_a_first_write_lease_timeout_and_applies_once(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    attempts = _arm_connect(monkeypatch, failures=1)

    result = core.reject_review(_TASK_ID, "rework the thing", to="pending")

    assert result["ok"] is True, result
    assert len(attempts) >= 2
    assert _rows(repo) == ("pending", 1)


def test_reject_with_a_persistent_timeout_still_reports_holder_and_duration(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    before = _rows(repo)
    attempts = _arm_connect(monkeypatch, failures=None)

    with pytest.raises(db_writer.WriteLeaseTimeout) as caught:
        core.reject_review(_TASK_ID, "rework the thing", to="pending")

    message = str(caught.value)
    assert message.startswith("write_lease_timeout:")
    assert "holder_pid=4242" in message and "held_ms=" in message
    assert "callsite=other_writer" in message
    assert len(attempts) == core.WRITE_LEASE_RETRY_ATTEMPTS
    assert _rows(repo) == before  # nothing durable was applied


def test_archive_reject_retries_a_first_write_lease_timeout_and_applies_once(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    real = task_store.archive_task
    calls: list[int] = []

    def archive(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise _timeout()
        return real(*args, **kwargs)

    monkeypatch.setattr(task_store, "archive_task", archive)

    result = core.reject_review(_TASK_ID, "retire it", to="archived")

    assert result["ok"] is True, result
    assert len(calls) == 2
    status, _events = _rows(repo)
    assert status == "archived"
