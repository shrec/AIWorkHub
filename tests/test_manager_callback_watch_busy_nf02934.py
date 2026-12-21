"""NF-2026-02934: a busy/locked peek is retried, in both modes, instead of exiting 2."""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from aiworkhub import callback_store, manager_callback_watch


def _load_follow_module():
    """Reuse the NF-2026-01020 clock/argv helpers without copying them."""

    path = Path(__file__).with_name("test_manager_callback_watch_follow_nf01020.py")
    spec = importlib.util.spec_from_file_location("_nf01020_follow_helpers_busy", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_follow = _load_follow_module()
db_path = _follow.db_path  # pytest fixture, re-exported for this module
_ManualClock = _follow._ManualClock
_argv = _follow._argv
_lines = _follow._lines
_heartbeat_path = _follow._heartbeat_path

BATCH = {"batch_id": "B1", "members": [{"task_id": "T1", "request_id": "req-T1", "state": "review_ready"}]}


def _flaky_peek(monkeypatch, failures: int, error: Exception):
    """Peek raising ``error`` ``failures`` times, then a batch."""

    calls: list[dict] = []

    def _peek(conn, **kwargs):
        calls.append(kwargs)
        if len(calls) <= failures:
            raise error
        return BATCH

    monkeypatch.setattr(callback_store, "peek_claimable_callback", _peek)
    return calls


@pytest.mark.parametrize(
    "message", ["database is locked", "database is busy", "database table is locked"]
)
def test_without_follow_busy_then_batch_exits_pending(db_path, tmp_path, capsys, monkeypatch, message):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    _flaky_peek(monkeypatch, 1, sqlite3.OperationalError(message))

    code = manager_callback_watch.main(_argv())

    assert code == manager_callback_watch.EXIT_PENDING
    lines = _lines(capsys)
    assert [line["status"] for line in lines] == ["store_busy", "callback_pending"]
    assert lines[0]["attempt"] == 1
    assert lines[0]["reason"] == f"OperationalError: {message}"
    assert lines[1]["batch_id"] == "B1"
    assert clock.sleeps == 1
    assert not _heartbeat_path(tmp_path).exists()


def test_follow_busy_then_batch_emits_pending_then_timeout(db_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    _flaky_peek(monkeypatch, 2, sqlite3.OperationalError("database is locked"))

    code = manager_callback_watch.main(_argv("--follow"))

    assert code == manager_callback_watch.EXIT_TIMEOUT
    lines = _lines(capsys)
    assert [line["status"] for line in lines] == ["store_busy", "store_busy", "callback_pending", "timeout"]
    assert [line["attempt"] for line in lines[:2]] == [1, 2]


def test_busy_backoff_is_exponential_and_capped(db_path, capsys, monkeypatch):
    clock = _ManualClock()
    naps: list[float] = []
    real_sleep = clock.sleep

    def _sleep(seconds: float) -> None:
        naps.append(seconds)
        real_sleep(seconds)

    clock.sleep = _sleep
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    monkeypatch.setattr(manager_callback_watch, "NOT_READY_BACKOFF_CAP_SECONDS", 0.35)
    _flaky_peek(monkeypatch, 4, sqlite3.OperationalError("database is locked"))

    assert manager_callback_watch.main(_argv(timeout="100")) == manager_callback_watch.EXIT_PENDING
    assert naps == [0.1, 0.2, 0.35, 0.35]


def test_busy_past_deadline_returns_timeout(db_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    _flaky_peek(monkeypatch, 10**6, sqlite3.OperationalError("database is locked"))

    code = manager_callback_watch.main(_argv(timeout="0.3"))

    assert code == manager_callback_watch.EXIT_TIMEOUT
    statuses = [line["status"] for line in _lines(capsys)]
    assert statuses[-1] == "timeout"
    assert set(statuses[:-1]) == {"store_busy"}


@pytest.mark.parametrize("follow", [(), ("--follow",)])
def test_busy_beyond_wall_clock_limit_exits_error(db_path, tmp_path, capsys, monkeypatch, follow):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    monkeypatch.setattr(manager_callback_watch, "NOT_READY_WALL_CLOCK_SECONDS", 1.0)
    _flaky_peek(monkeypatch, 10**6, sqlite3.OperationalError("database is locked"))

    code = manager_callback_watch.main(_argv(*follow, timeout="1000"))

    assert code == manager_callback_watch.EXIT_ERROR
    lines = _lines(capsys)
    assert [line["status"] for line in lines] == ["store_busy"] * 4 + ["error"]
    assert "database is locked" in lines[-1]["reason"]
    assert not _heartbeat_path(tmp_path).exists()


def test_busy_resets_wall_clock_after_recovery(db_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    monkeypatch.setattr(manager_callback_watch, "NOT_READY_WALL_CLOCK_SECONDS", 0.25)
    state = {"n": 0}
    script = [True, True, False, True, True, False]

    def _scripted(conn, **kwargs):
        index = state["n"]
        state["n"] += 1
        if index < len(script) and script[index]:
            raise sqlite3.OperationalError("database is locked")
        return None

    monkeypatch.setattr(callback_store, "peek_claimable_callback", _scripted)

    code = manager_callback_watch.main(_argv("--follow", timeout="3"))

    assert code == manager_callback_watch.EXIT_TIMEOUT
    attempts = [line["attempt"] for line in _lines(capsys) if line["status"] == "store_busy"]
    assert attempts == [1, 2, 1, 2]


@pytest.mark.parametrize("follow", [(), ("--follow",)])
@pytest.mark.parametrize(
    "error",
    [
        sqlite3.OperationalError("no such table: x"),
        sqlite3.OperationalError("attempt to write a readonly database"),
        sqlite3.DatabaseError("file is not a database"),
        sqlite3.DatabaseError("database disk image is malformed"),
    ],
)
def test_other_sqlite_errors_exit_error_on_first_poll(db_path, tmp_path, capsys, monkeypatch, follow, error):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    calls = _flaky_peek(monkeypatch, 1, error)

    assert manager_callback_watch.main(_argv(*follow)) == manager_callback_watch.EXIT_ERROR

    lines = _lines(capsys)
    assert [line["status"] for line in lines] == ["error"]
    assert type(error).__name__ in lines[0]["reason"]
    assert len(calls) == 1
    assert clock.sleeps == 0
    assert not _heartbeat_path(tmp_path).exists()


@pytest.mark.parametrize(
    "exc",
    [
        sqlite3.OperationalError("database is locked"),
        sqlite3.OperationalError("Database Is Busy"),
        sqlite3.OperationalError("database table is locked: t"),
    ],
)
def test_is_busy_error_accepts_busy_operational_errors(exc):
    assert manager_callback_watch._is_busy_error(exc)


@pytest.mark.parametrize(
    "exc",
    [
        sqlite3.OperationalError("no such table: x"),
        sqlite3.DatabaseError("database is locked"),
        ValueError("database is locked"),
    ],
)
def test_is_busy_error_rejects_everything_else(exc):
    assert not manager_callback_watch._is_busy_error(exc)
