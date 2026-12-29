"""NF-2026-03365: the periodic pass retries a refused dependent once its hold is due.

No accept happens in these tests. The only trigger is ``reconcile_transient_due``,
which the task reconciler calls on every scan.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

autolaunch = importlib.import_module("aiworkhub.dependency_autolaunch")
db_writer = importlib.import_module("aiworkhub.db_writer")
task_store = importlib.import_module("aiworkhub.task_store")

CARD_UPDATED = "2026-12-01T00:00:00+00:00"
DEP = "DEP-NF03365"
CHILD = "CHILD-NF03365"
NOT_DUE = "2026-12-29T10:05:00+00:00"
DUE_LATER = "2026-12-29T10:05:30+00:00"
PAST = "2026-12-29T09:59:00+00:00"


class _Clock:
    def __init__(self, now: str) -> None:
        self.now = now


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock("2026-12-29T10:00:00+00:00")
    monkeypatch.setattr(autolaunch, "_now", lambda: fake.now)
    return fake


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    return repo


def _db(root: Path) -> Path:
    return task_store.storage_readiness(root).canonical_db


def _insert(
    root: Path, task_id: str, *, status: str, worker_status: str, depends_on=(), released=()
) -> None:
    card = {
        "task_id": task_id,
        "runner": "runner_nf03365",
        "topic": "task_mcp",
        "status": status,
        "worker_status": worker_status,
        "depends_on": list(depends_on),
        "serialization_released": list(released),
    }
    conn = sqlite3.connect(_db(root))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, status, worker_status, claimed_by, "
            "card_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                "runner_nf03365",
                "task_mcp",
                status,
                worker_status,
                "",
                json.dumps(card),
                CARD_UPDATED,
                CARD_UPDATED,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _put_hold(root: Path, task_id: str, *, kind: str = "transient", next_attempt_at: str) -> None:
    conn = sqlite3.connect(_db(root))
    try:
        autolaunch._ensure_holds_table(conn)
        conn.execute(
            "INSERT INTO dependency_autolaunch_holds (task_id, reason, kind, attempts, "
            "card_updated_at, next_attempt_at, recorded_at) VALUES (?,?,?,?,?,?,?)",
            (task_id, "no_free_slot", kind, 1, CARD_UPDATED, next_attempt_at, PAST),
        )
        conn.commit()
    finally:
        conn.close()


def _put_manager_hold(root: Path, task_id: str) -> None:
    conn = sqlite3.connect(_db(root))
    try:
        autolaunch._ensure_manager_holds_table(conn)
        conn.execute(
            "INSERT INTO dependency_autolaunch_manager_holds (trigger_task_id, recorded_at) VALUES (?,?)",
            (task_id, PAST),
        )
        conn.commit()
    finally:
        conn.close()


def _status(root: Path, task_id: str) -> tuple[str, str]:
    conn = sqlite3.connect(_db(root))
    try:
        row = conn.execute(
            "SELECT status, worker_status FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
    finally:
        conn.close()
    return row[0], row[1]


def _launcher(root: Path, calls: list[str]):
    """Claims the way ``claim_start_exact`` does: only a pending, unclaimed row."""

    def launch(task_id: str, runner: str, topic: str, request_id: str) -> dict:
        calls.append(task_id)
        conn = sqlite3.connect(_db(root))
        try:
            cur = conn.execute(
                "UPDATE tasks SET status='processing', worker_status='claimed', claimed_by=? "
                "WHERE task_id=? AND status='pending' AND worker_status='unclaimed'",
                (runner, task_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return {"ok": False, "stderr": f"claim_conflict:task_id={task_id}"}
            conn.commit()
            return {"ok": True}
        finally:
            conn.close()

    return launch


def _accepted_dependency_and_waiting_child(root: Path, *, next_attempt_at: str) -> None:
    _insert(root, DEP, status="finished", worker_status="finished")
    _insert(root, CHILD, status="pending", worker_status="unclaimed", depends_on=[DEP])
    _put_hold(root, CHILD, next_attempt_at=next_attempt_at)


def test_refused_dependent_is_delayed_before_its_hold_passes_then_launched_by_a_later_pass(
    tmp_path, clock
):
    root = _init_repo(tmp_path)
    _accepted_dependency_and_waiting_child(root, next_attempt_at=NOT_DUE)
    calls: list[str] = []

    before = autolaunch.reconcile_transient_due(root, launch=_launcher(root, calls))

    assert calls == []
    assert before["launched"] == []
    assert {
        "task_id": CHILD,
        "reason": "transient_backoff_hold",
        "next_attempt_at": NOT_DUE,
    } in before["delayed"]
    assert _status(root, CHILD) == ("pending", "unclaimed")

    clock.now = DUE_LATER
    after = autolaunch.reconcile_transient_due(root, launch=_launcher(root, calls))

    assert calls == [CHILD]
    assert [row["task_id"] for row in after["launched"]] == [CHILD]
    assert _status(root, CHILD) == ("processing", "claimed")

    # Claimed by the first due pass, so a second pass starts nothing.
    again = autolaunch.reconcile_transient_due(root, launch=_launcher(root, calls))
    assert calls == [CHILD]
    assert again["launched"] == []


def test_card_whose_serialization_was_released_is_retried_once_its_hold_passes(tmp_path, clock):
    """A launch drops a stopped serialization blocker from ``depends_on`` before it is refused."""
    root = _init_repo(tmp_path)
    _insert(root, CHILD, status="pending", worker_status="unclaimed", released=[DEP])
    _put_hold(root, CHILD, next_attempt_at=NOT_DUE)
    calls: list[str] = []

    autolaunch.reconcile_transient_due(root, launch=_launcher(root, calls))
    assert calls == []

    clock.now = DUE_LATER
    outcome = autolaunch.reconcile_transient_due(root, launch=_launcher(root, calls))

    assert calls == [CHILD]
    assert [row["task_id"] for row in outcome["launched"]] == [CHILD]


def test_pending_dependent_without_a_hold_is_never_launched_by_the_periodic_pass(tmp_path, clock):
    root = _init_repo(tmp_path)
    _insert(root, DEP, status="finished", worker_status="finished")
    _insert(root, CHILD, status="pending", worker_status="unclaimed", depends_on=[DEP])
    clock.now = "2030-01-01T00:00:00+00:00"
    calls: list[str] = []

    outcome = autolaunch.reconcile_transient_due(root, launch=_launcher(root, calls))

    assert calls == []
    assert outcome["launched"] == []
    assert _status(root, CHILD) == ("pending", "unclaimed")


def test_deterministic_hold_is_never_retried_by_the_periodic_pass(tmp_path, clock):
    root = _init_repo(tmp_path)
    _insert(root, DEP, status="finished", worker_status="finished")
    _insert(root, CHILD, status="pending", worker_status="unclaimed", depends_on=[DEP])
    _put_hold(root, CHILD, kind="deterministic", next_attempt_at="")
    clock.now = "2030-01-01T00:00:00+00:00"
    calls: list[str] = []

    outcome = autolaunch.reconcile_transient_due(root, launch=_launcher(root, calls))

    assert calls == []
    assert outcome["launched"] == []
    assert _status(root, CHILD) == ("pending", "unclaimed")


def test_manager_hold_on_the_trigger_is_respected(tmp_path, clock):
    root = _init_repo(tmp_path)
    _accepted_dependency_and_waiting_child(root, next_attempt_at=PAST)
    _put_manager_hold(root, DEP)
    clock.now = DUE_LATER
    calls: list[str] = []

    outcome = autolaunch.reconcile_transient_due(root, launch=_launcher(root, calls))

    assert calls == []
    assert outcome["launched"] == []
    assert any(
        row["task_id"] == CHILD and row["reason"] == autolaunch.HELD_BY_MANAGER
        for row in outcome["delayed"]
    )
    assert _status(root, CHILD) == ("pending", "unclaimed")


def test_manager_hold_on_the_card_itself_is_respected(tmp_path, clock):
    root = _init_repo(tmp_path)
    _accepted_dependency_and_waiting_child(root, next_attempt_at=PAST)
    _put_manager_hold(root, CHILD)
    clock.now = DUE_LATER
    calls: list[str] = []

    outcome = autolaunch.reconcile_transient_due(root, launch=_launcher(root, calls))

    assert calls == []
    assert outcome["launched"] == []
    assert _status(root, CHILD) == ("pending", "unclaimed")


def test_idle_pass_on_an_initialised_store_takes_no_write_lease(tmp_path, clock, monkeypatch):
    root = _init_repo(tmp_path)
    _insert(root, DEP, status="finished", worker_status="finished")
    _insert(root, CHILD, status="pending", worker_status="unclaimed", depends_on=[DEP])
    # The first pass creates the hold tables if the store does not have them yet;
    # that is the only write this path is allowed to make.
    autolaunch.reconcile_transient_due(root, launch=_launcher(root, []))

    leases: list[str] = []
    real_write_lease = db_writer.write_lease

    @contextmanager
    def counting_write_lease(db_path, **kwargs):
        leases.append(str(db_path))
        with real_write_lease(db_path, **kwargs) as receipt:
            yield receipt

    monkeypatch.setattr(db_writer, "write_lease", counting_write_lease)
    calls: list[str] = []

    outcome = autolaunch.reconcile_transient_due(root, launch=_launcher(root, calls))

    assert leases == []
    assert calls == []
    assert outcome["launched"] == []
    assert outcome["delayed"] == []
