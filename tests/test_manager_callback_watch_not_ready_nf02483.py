"""NF-2026-02483: ``--follow`` rides out a transient ``callback_store_not_ready``."""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

from aiworkhub import callback_store, manager_callback_watch


def _load_follow_module():
    """Reuse the NF-2026-01020 clock/argv helpers without copying them."""

    path = Path(__file__).with_name("test_manager_callback_watch_follow_nf01020.py")
    spec = importlib.util.spec_from_file_location("_nf01020_follow_helpers", path)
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
NOT_READY_REASON = "storage_readiness_unavailable"


def _flaky_peek(monkeypatch, failures: int, error: Exception | None = None):
    """Peek raising ``error`` (default not-ready) ``failures`` times, then a batch."""

    calls: list[dict] = []
    raised = error if error is not None else callback_store.CallbackStoreNotReadyError(NOT_READY_REASON)

    def _peek(conn, **kwargs):
        calls.append(kwargs)
        if len(calls) <= failures:
            raise raised
        return BATCH

    monkeypatch.setattr(callback_store, "peek_claimable_callback", _peek)
    return calls


def test_follow_retries_not_ready_then_emits_pending(db_path, tmp_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    _flaky_peek(monkeypatch, failures=2)

    code = manager_callback_watch.main(_argv("--follow"))

    assert code == manager_callback_watch.EXIT_TIMEOUT
    assert code != manager_callback_watch.EXIT_ERROR
    lines = _lines(capsys)
    assert [line["status"] for line in lines] == [
        "store_not_ready",
        "store_not_ready",
        "callback_pending",
        "timeout",
    ]
    assert [line["attempt"] for line in lines[:2]] == [1, 2]
    assert all(line["reason"] == NOT_READY_REASON for line in lines[:2])
    assert lines[2]["batch_id"] == "B1"
    assert not _heartbeat_path(tmp_path).exists()


def test_follow_retries_not_ready_from_resolve_db_path(db_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    resolves: list[str] = []

    def _resolve(repo):
        resolves.append(repo)
        if len(resolves) <= 2:
            raise callback_store.CallbackStoreNotReadyError(NOT_READY_REASON)
        return db_path

    monkeypatch.setattr(callback_store, "resolve_db_path", _resolve)
    _flaky_peek(monkeypatch, failures=0)

    assert manager_callback_watch.main(_argv("--follow")) == manager_callback_watch.EXIT_TIMEOUT
    statuses = [line["status"] for line in _lines(capsys)]
    assert statuses == ["store_not_ready", "store_not_ready", "callback_pending", "timeout"]


def test_follow_not_ready_backoff_is_exponential_and_capped(db_path, capsys, monkeypatch):
    clock = _ManualClock()
    naps: list[float] = []
    real_sleep = clock.sleep

    def _sleep(seconds: float) -> None:
        naps.append(seconds)
        real_sleep(seconds)

    clock.sleep = _sleep
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    monkeypatch.setattr(manager_callback_watch, "NOT_READY_BACKOFF_CAP_SECONDS", 0.35)
    _flaky_peek(monkeypatch, failures=4)

    code = manager_callback_watch.main(_argv("--follow", timeout="100"))

    assert code == manager_callback_watch.EXIT_TIMEOUT
    assert naps[:4] == [0.1, 0.2, 0.35, 0.35]
    assert naps[4] == 0.1  # back to poll_interval once the store is ready


def test_follow_not_ready_beyond_wall_clock_limit_exits_error(db_path, tmp_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    monkeypatch.setattr(manager_callback_watch, "NOT_READY_WALL_CLOCK_SECONDS", 1.0)
    _flaky_peek(monkeypatch, failures=10**6)

    code = manager_callback_watch.main(_argv("--follow", timeout="1000"))

    assert code == manager_callback_watch.EXIT_ERROR
    lines = _lines(capsys)
    assert [line["status"] for line in lines] == ["store_not_ready"] * 4 + ["error"]
    assert [line["attempt"] for line in lines[:-1]] == [1, 2, 3, 4]
    assert "callback_store_not_ready" in lines[-1]["reason"]
    assert not _heartbeat_path(tmp_path).exists()


def test_follow_not_ready_resets_wall_clock_after_recovery(db_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    monkeypatch.setattr(manager_callback_watch, "NOT_READY_WALL_CLOCK_SECONDS", 0.25)

    state = {"n": 0}
    script = [True, True, False, True, True, False]

    def _scripted(conn, **kwargs):
        index = state["n"]
        state["n"] += 1
        if index < len(script) and script[index]:
            raise callback_store.CallbackStoreNotReadyError(NOT_READY_REASON)
        return None

    monkeypatch.setattr(callback_store, "peek_claimable_callback", _scripted)

    code = manager_callback_watch.main(_argv("--follow", timeout="3"))

    # With the reset each streak measures at most 0.1 s (< 0.25 s limit); without
    # it the second streak's first not-ready poll measures 0.4 s and exits, so a
    # missing not_ready_since reset fails here by a 0.15 s margin, not by rounding.
    assert code == manager_callback_watch.EXIT_TIMEOUT
    attempts = [line["attempt"] for line in _lines(capsys) if line["status"] == "store_not_ready"]
    assert attempts == [1, 2, 1, 2]


def test_follow_other_store_error_exits_error_immediately(db_path, tmp_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    error = callback_store.CallbackStoreError("callback_store_wal_setup", "wal_operation_failed")
    _flaky_peek(monkeypatch, failures=1, error=error)

    assert manager_callback_watch.main(_argv("--follow")) == manager_callback_watch.EXIT_ERROR

    lines = _lines(capsys)
    assert [line["status"] for line in lines] == ["error"]
    assert "callback_store_wal_setup" in lines[0]["reason"]
    assert clock.sleeps == 0
    assert not _heartbeat_path(tmp_path).exists()


def test_follow_sqlite_error_exits_error_immediately(db_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    _flaky_peek(monkeypatch, failures=1, error=sqlite3.OperationalError("disk I/O error"))

    assert manager_callback_watch.main(_argv("--follow")) == manager_callback_watch.EXIT_ERROR

    lines = _lines(capsys)
    assert [line["status"] for line in lines] == ["error"]
    assert "OperationalError" in lines[0]["reason"]
    assert clock.sleeps == 0


def test_without_follow_not_ready_still_exits_error(db_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    _flaky_peek(monkeypatch, failures=1)

    assert manager_callback_watch.main(_argv()) == manager_callback_watch.EXIT_ERROR

    lines = _lines(capsys)
    assert [line["status"] for line in lines] == ["error"]
    assert "callback_store_not_ready" in lines[0]["reason"]
    assert clock.sleeps == 0


def test_without_follow_resolve_db_path_not_ready_exits_error(db_path, capsys, monkeypatch):
    clock = _ManualClock()
    monkeypatch.setattr(manager_callback_watch, "time", clock)

    def _resolve(repo):
        raise callback_store.CallbackStoreNotReadyError(NOT_READY_REASON)

    monkeypatch.setattr(callback_store, "resolve_db_path", _resolve)

    assert manager_callback_watch.main(_argv()) == manager_callback_watch.EXIT_ERROR
    assert [line["status"] for line in _lines(capsys)] == ["error"]
    assert clock.sleeps == 0
