"""Audit of the database write lease (``db_writer``) and of what its holders do.

Every ``xfail(strict=True)`` test below asserts the CORRECT behaviour through a
function production code calls, and has a passing ``*_control`` test with the
same setup and a neighbouring input that already works.  A strict xfail turns
into a failure the day its defect is fixed, which is the signal to delete the
marker.  Nothing here starts a provider process or touches a real database:
every database lives under ``tmp_path``.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

import pytest
from conftest import wall_clock_scale

from aiworkhub import (
    callback_store,
    db_writer,
    review_lifecycle,
    task_retention,
    task_store,
)

_TASK_TS = "2025-01-01T00:00:00+00:00"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _lease_is_held_elsewhere(db: Path) -> bool:
    """Whether a DIFFERENT thread can not take the lease right now.

    The lease is re-entrant per thread, so the probe must run on its own thread.
    """
    seen: list[bool] = []

    def probe() -> None:
        try:
            with db_writer.write_lease(db, timeout_s=0):
                seen.append(False)
        except db_writer.WriteLeaseTimeout:
            seen.append(True)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(30)
    assert not thread.is_alive()
    assert len(seen) == 1
    return seen[0]


def _run_while_lease_held(
    db: Path, work: Callable[[], Any]
) -> tuple[bool, dict[str, Any]]:
    """Run ``work`` on its own thread while another thread holds the lease.

    Returns ``(finished_before_release, outcome)``.  A function that takes the
    lease must NOT finish while it is held elsewhere; one that finishes anyway
    either needs no serialization or is writing unserialized.
    """
    held = threading.Event()
    release = threading.Event()
    done = threading.Event()
    outcome: dict[str, Any] = {}

    def holder() -> None:
        with db_writer.write_lease(db, timeout_s=10):
            held.set()
            release.wait(60)

    def runner() -> None:
        try:
            outcome["value"] = work()
        except BaseException as exc:  # noqa: BLE001 -- the caller inspects it
            outcome["error"] = exc
        finally:
            done.set()

    holder_thread = threading.Thread(target=holder, daemon=True)
    runner_thread = threading.Thread(target=runner, daemon=True)
    holder_thread.start()
    try:
        assert held.wait(10)
        runner_thread.start()
        finished = done.wait(1.5 * wall_clock_scale())
    finally:
        release.set()
        holder_thread.join(30)
        if runner_thread.is_alive() or runner_thread.ident is not None:
            runner_thread.join(60)
    assert not holder_thread.is_alive()
    assert not runner_thread.is_alive()
    return finished, outcome


def _archived_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    """A ready repo holding one archived task old enough to be quarantined."""
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    db = task_store.canonical_db_path(repo)
    task_id = "TASK_AUDIT_LEASE"
    with closing(sqlite3.connect(db)) as conn:  # seeding only, no lease is held yet
        conn.execute(
            "INSERT INTO tasks(task_id,runner,topic,status,worker_status,card_json,"
            "created_at,updated_at,completed_at,origin_thread_id,archived_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id, "runner", "topic", "finished", "done",
                '{"task_id": "TASK_AUDIT_LEASE"}',
                _TASK_TS, _TASK_TS, _TASK_TS, "thread", _TASK_TS,
            ),
        )
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
            "VALUES(?,?,?,?,?)",
            (task_id, "archived", "manager", "{}", _TASK_TS),
        )
        conn.execute(
            "INSERT INTO callback_outbox(task_id,origin_thread_id,state,created_at,"
            "updated_at) VALUES(?,?,?,?,?)",
            (task_id, "thread", "delivered", _TASK_TS, _TASK_TS),
        )
        conn.commit()
    digest = task_retention.preview(repo, older_than_days=30)["preview_digest"]
    return repo, db, str(digest)


def _review_db(tmp_path: Path) -> Path:
    db = tmp_path / "review.sqlite"
    review_lifecycle._ensure_schema_released(db)
    return db


def _flaky_wal_connection(failures: int) -> type[sqlite3.Connection]:
    """The production leased connection, but ``journal_mode`` is locked N times."""
    remaining = [failures]

    class _FlakyWal(db_writer._LeasedConnection):
        def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
            if "journal_mode" in sql and remaining[0] > 0:
                remaining[0] -= 1
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *args)

    return _FlakyWal


def _age_current_hold(db: Path, seconds: float) -> None:
    """Make the live hold on ``db`` look ``seconds`` older (hold registry only)."""
    key = db_writer._resolve_key(db)
    with db_writer._HOLDS_GUARD:
        db_writer._HOLDS[key]["held_since_mono"] -= seconds


# ---------------------------------------------------------------------------
# 1. task_retention writes the task database without taking the lease
# ---------------------------------------------------------------------------
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium task_retention.py:117 task_retention._connect opens the canonical "
        "task DB with a bare sqlite3.connect, so quarantine (:241 BEGIN IMMEDIATE, "
        "DELETE tasks/task_events/callback_outbox), restore (:383) and purge (:437) "
        "write while another process holds the lease: the claim CAS and every leased "
        "writer race it into 'database is locked' and a PRAGMA journal_mode retry; "
        "operator-triggered, deletes rows; caller=dashboard_mcp_app.py:5045"
    ),
)
def test_quarantine_takes_the_write_lease(tmp_path: Path) -> None:
    repo, db, digest = _archived_repo(tmp_path)

    finished, outcome = _run_while_lease_held(
        db,
        lambda: task_retention.quarantine(
            repo, preview_digest=digest, older_than_days=30, confirm=True
        ),
    )

    assert not finished, (
        "quarantine deleted task rows while another writer held the lease: "
        f"{outcome.get('value') or outcome.get('error')!r}"
    )


def test_leased_writer_waits_while_the_lease_is_held_control(tmp_path: Path) -> None:
    """Same repo, same holder: the leased opener task_retention should use waits."""
    _repo, db, _digest = _archived_repo(tmp_path)

    finished, outcome = _run_while_lease_held(
        db, lambda: task_store._connect(db, ensure_indexes=False).close()
    )

    assert not finished
    assert "error" not in outcome


def test_quarantine_succeeds_when_the_lease_is_free_control(tmp_path: Path) -> None:
    repo, db, digest = _archived_repo(tmp_path)

    result = task_retention.quarantine(
        repo, preview_digest=digest, older_than_days=30, confirm=True
    )

    assert result["quarantined"] == 1
    assert _lease_is_held_elsewhere(db) is False


# ---------------------------------------------------------------------------
# 2. a read-only lookup queues behind the single writer
# ---------------------------------------------------------------------------
def _replay_lookup(db: Path) -> dict[str, dict[str, Any]]:
    return review_lifecycle.replay_sources(
        db,
        target_task_id="TASK_AUDIT",
        candidate_sha256="a" * 64,
        contract_identity_sha256="b" * 64,
        exclude_chain_id=0,
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium review_lifecycle.py:2066 replay_sources only SELECTs and parses "
        "stored receipts, yet opens review_lifecycle._connect (the write lease) where "
        "its read-only siblings use _ensure_schema_released + _read_connection: every "
        "review chain registration queues up to DEFAULT_LEASE_TIMEOUT_S behind task "
        "writers for a lookup that may only remove a duplicate run, and a "
        "WriteLeaseTimeout is not caught by the caller; "
        "caller=review_orchestrator.py:4598"
    ),
)
def test_replay_sources_does_not_wait_for_the_write_lease(tmp_path: Path) -> None:
    db = _review_db(tmp_path)

    finished, outcome = _run_while_lease_held(db, lambda: _replay_lookup(db))

    assert finished, "a read-only replay lookup was blocked by an unrelated writer"
    assert outcome.get("value") == {}


def test_read_only_lifecycle_counts_does_not_wait_for_the_lease_control(
    tmp_path: Path,
) -> None:
    """Neighbouring read-only function of the same module, same holder."""
    db = _review_db(tmp_path)

    finished, outcome = _run_while_lease_held(
        db, lambda: review_lifecycle.lifecycle_counts(db)
    )

    assert finished
    assert "error" not in outcome


def test_replay_sources_answers_on_a_free_lease_control(tmp_path: Path) -> None:
    db = _review_db(tmp_path)

    assert _replay_lookup(db) == {}
    assert _lease_is_held_elsewhere(db) is False


# ---------------------------------------------------------------------------
# 3. the hold budget equals the wait timeout
# ---------------------------------------------------------------------------
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low db_writer.py:89 WRITE_LEASE_HOLD_BUDGET_S (30 s) equals "
        "DEFAULT_LEASE_TIMEOUT_S (30 s): a holder that stalls every writer for 17-29 s "
        "is neither logged by the watchdog nor named by dispatcher health, and the "
        "first default-timeout waiter gives up before the hold is reportable, so a "
        "stall that waiters survive leaves no trace; caller=callback_bridge.py:2660"
    ),
)
def test_hold_is_reportable_before_default_waiters_give_up(tmp_path: Path) -> None:
    db = tmp_path / "task_queue.sqlite"
    age = db_writer.DEFAULT_LEASE_TIMEOUT_S - 2.0 * db_writer._watchdog_interval_s()

    with db_writer.write_lease(db):
        _age_current_hold(db, age)
        holder = db_writer.over_budget_write_lease_holder(tmp_path)

    assert holder is not None, (
        f"a hold aged {age:.0f}s is not reported although waiters give up at "
        f"{db_writer.DEFAULT_LEASE_TIMEOUT_S:.0f}s"
    )


def test_hold_older_than_the_wait_timeout_is_reported_control(tmp_path: Path) -> None:
    db = tmp_path / "task_queue.sqlite"
    age = db_writer.DEFAULT_LEASE_TIMEOUT_S + 1.0

    with db_writer.write_lease(db):
        _age_current_hold(db, age)
        holder = db_writer.over_budget_write_lease_holder(tmp_path)

    assert holder is not None
    assert holder["over_budget"] is True
    assert holder["held_s"] >= age
    assert db_writer.over_budget_write_lease_holder(tmp_path) is None


# ---------------------------------------------------------------------------
# 4/5. a lock-retry sleep runs while the lease is held
# ---------------------------------------------------------------------------
def _lease_state_at_each_sleep(
    monkeypatch: pytest.MonkeyPatch, db: Path
) -> list[bool]:
    """Replace ``time.sleep`` on this thread; record whether the lease is held."""
    real_sleep = time.sleep
    owner = threading.current_thread()
    held_at_sleep: list[bool] = []

    def spy(seconds: float) -> None:
        if threading.current_thread() is owner:
            held_at_sleep.append(_lease_is_held_elsewhere(db))
            return
        real_sleep(seconds)

    monkeypatch.setattr(time, "sleep", spy)
    return held_at_sleep


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low task_store.py:744 _set_journal_mode_wal sleeps 0.05+0.10+0.15+0.20 s "
        "between PRAGMA journal_mode=WAL retries inside task_store._connect, which "
        "took the lease at :799: every other writer on the host waits out the backoff "
        "and the five busy_timeout windows of the retries; "
        "caller=task_engine.py:116"
    ),
)
def test_task_store_wal_retry_sleeps_without_the_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "tasking" / "task_queue.sqlite"
    monkeypatch.setattr(db_writer, "_LeasedConnection", _flaky_wal_connection(2))
    held_at_sleep = _lease_state_at_each_sleep(monkeypatch, db)

    task_store._connect(db, ensure_indexes=False).close()

    assert len(held_at_sleep) == 2
    assert held_at_sleep == [False, False], "the retry slept while holding the lease"


def test_task_store_open_without_lock_retry_never_sleeps_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "tasking" / "task_queue.sqlite"
    monkeypatch.setattr(db_writer, "_LeasedConnection", _flaky_wal_connection(0))
    held_at_sleep = _lease_state_at_each_sleep(monkeypatch, db)

    conn = task_store._connect(db, ensure_indexes=False)
    try:
        assert _lease_is_held_elsewhere(db) is True  # an open writer owns the lease
    finally:
        conn.close()

    assert held_at_sleep == []
    assert _lease_is_held_elsewhere(db) is False


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low callback_store.py:219 open_db sleeps 0.05+0.10+0.15+0.20 s between "
        "PRAGMA journal_mode=WAL retries after taking the lease at :203, so every "
        "other task-DB writer waits out the backoff of an opener whose lock is held "
        "by something that is not even queued on the lease; "
        "caller=core.py:3011"
    ),
)
def test_callback_store_wal_retry_sleeps_without_the_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "tasking" / "task_queue.sqlite"
    monkeypatch.setattr(db_writer, "_LeasedConnection", _flaky_wal_connection(2))
    held_at_sleep = _lease_state_at_each_sleep(monkeypatch, db)

    callback_store.open_db(db).close()

    assert len(held_at_sleep) == 2
    assert held_at_sleep == [False, False], "the retry slept while holding the lease"


def test_callback_store_open_without_lock_retry_never_sleeps_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "tasking" / "task_queue.sqlite"
    monkeypatch.setattr(db_writer, "_LeasedConnection", _flaky_wal_connection(0))
    held_at_sleep = _lease_state_at_each_sleep(monkeypatch, db)

    conn = callback_store.open_db(db)
    try:
        assert _lease_is_held_elsewhere(db) is True
    finally:
        conn.close()

    assert held_at_sleep == []
    assert _lease_is_held_elsewhere(db) is False


# ---------------------------------------------------------------------------
# Parts read and found sound: passing tests for branches no existing test covers
# ---------------------------------------------------------------------------
def test_failed_open_gives_the_lease_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception between lease and connection hand-over must not strand the lease."""
    db = tmp_path / "tasking" / "task_queue.sqlite"

    def boom(_conn: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(task_store, "_set_journal_mode_wal", boom)

    with pytest.raises(sqlite3.OperationalError):
        task_store._connect(db, ensure_indexes=False)

    assert _lease_is_held_elsewhere(db) is False
    with db_writer.write_lease(db, timeout_s=1) as receipt:
        assert receipt["reentrant"] is False


def test_lease_opened_on_one_thread_is_given_back_by_close_on_another(
    tmp_path: Path,
) -> None:
    db = tmp_path / "q.sqlite"
    box: dict[str, sqlite3.Connection] = {}

    def opener() -> None:
        stack = ExitStack()
        stack.enter_context(db_writer.write_lease(db, timeout_s=5))
        conn = sqlite3.connect(
            str(db), factory=db_writer._LeasedConnection, check_same_thread=False
        )
        conn._lease_stack = stack  # type: ignore[attr-defined]
        box["conn"] = conn

    thread = threading.Thread(target=opener)
    thread.start()
    thread.join(30)

    assert _lease_is_held_elsewhere(db) is True
    box["conn"].close()
    assert _lease_is_held_elsewhere(db) is False


def test_uncontended_lease_pays_one_holder_write_and_one_unlink_and_never_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counted cost of the holder record: paid by every lease, read only on timeout.

    Each uncontended lease walks up to 64 frames, writes a temp file, renames it
    over the sidecar and unlinks it, all while the lock is held.  Nothing reads it
    unless a waiter times out (db_writer.py:228-260, 641 and 666).
    """
    counts = {"replace": 0, "clear": 0, "read": 0, "sites": 0}
    real_replace = db_writer.platform_io.atomic_replace
    real_clear = db_writer._clear_holder
    real_read = db_writer._read_holder
    real_sites = db_writer._holder_sites

    def replace(*args: Any, **kwargs: Any) -> Any:
        counts["replace"] += 1
        return real_replace(*args, **kwargs)

    def clear(*args: Any, **kwargs: Any) -> Any:
        counts["clear"] += 1
        return real_clear(*args, **kwargs)

    def read(*args: Any, **kwargs: Any) -> Any:
        counts["read"] += 1
        return real_read(*args, **kwargs)

    def sites() -> tuple[str, str]:
        counts["sites"] += 1
        return real_sites()

    monkeypatch.setattr(db_writer.platform_io, "atomic_replace", replace)
    monkeypatch.setattr(db_writer, "_clear_holder", clear)
    monkeypatch.setattr(db_writer, "_read_holder", read)
    monkeypatch.setattr(db_writer, "_holder_sites", sites)
    db = tmp_path / "q.sqlite"

    for _ in range(5):
        with db_writer.write_lease(db, timeout_s=5):
            pass

    assert counts == {"replace": 5, "clear": 5, "read": 0, "sites": 5}
