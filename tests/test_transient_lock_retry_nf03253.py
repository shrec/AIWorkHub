"""NF-2026-03253: one transient SQLite lock error must not refuse an accept.

``task_store._schema_probe`` retries only the lock class (busy, locked,
protocol) a bounded number of times; every other storage error is reported at
once. ``accept_overlap_steer`` reads the running workers twice and names the
cause when the read still fails.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import accept_overlap_steer, task_store  # noqa: E402


class _CodedError(sqlite3.OperationalError):
    def __init__(self, message: str, code: int, name: str) -> None:
        super().__init__(message)
        self.sqlite_errorcode = code
        self.sqlite_errorname = name


def _busy() -> sqlite3.OperationalError:
    return _CodedError("database is locked", 5, "SQLITE_BUSY")


@pytest.fixture
def db(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    path = task_store.storage_readiness(root).canonical_db
    task_store.reset_storage_readiness_cache()
    yield Path(path)
    task_store.reset_storage_readiness_cache()


@pytest.fixture
def sleeps(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(task_store.time, "sleep", slept.append)
    return slept


def _fail_connect(monkeypatch, errors):
    """Raise ``errors`` in order on ``_connect``, then fall through to the real one."""
    real = task_store._connect
    calls = {"n": 0}

    def fake(*args, **kwargs):
        index = calls["n"]
        calls["n"] += 1
        if index < len(errors):
            raise errors[index]
        return real(*args, **kwargs)

    monkeypatch.setattr(task_store, "_connect", fake)
    return calls


def test_transient_lock_then_ok(db, monkeypatch, sleeps):
    calls = _fail_connect(monkeypatch, [_busy(), _CodedError("locked", 262, "SQLITE_LOCKED_X")])
    assert task_store._schema_probe(db) == "ok"
    assert calls["n"] == 3
    assert len(sleeps) == 2


def test_persistent_lock_keeps_canonical_db_unavailable(db, monkeypatch, sleeps):
    calls = _fail_connect(monkeypatch, [_busy() for _ in range(10)])
    assert task_store._schema_probe(db) == "canonical_db_unavailable:SQLITE_BUSY"
    assert calls["n"] == 4  # the first read plus at most three retries
    assert 0 < sum(sleeps) < 1.0
    assert sleeps == sorted(sleeps) and len(set(sleeps)) == len(sleeps)


def test_lock_during_read_is_retried_too(db, monkeypatch, sleeps):
    real = task_store._connect
    state = {"n": 0}

    class _Conn:
        def __init__(self, inner, fail):
            self._inner, self._fail = inner, fail

        def execute(self, *args, **kwargs):
            if self._fail:
                raise _busy()
            return self._inner.execute(*args, **kwargs)

        def close(self):
            self._inner.close()

    def fake(*args, **kwargs):
        state["n"] += 1
        return _Conn(real(*args, **kwargs), state["n"] == 1)

    monkeypatch.setattr(task_store, "_connect", fake)
    assert task_store._schema_probe(db) == "ok"
    assert state["n"] == 2


def test_corrupt_file_is_reported_without_retry(db, monkeypatch, sleeps):
    corrupt = sqlite3.DatabaseError("database disk image is malformed")
    calls = _fail_connect(monkeypatch, [corrupt])
    verdict = task_store._schema_probe(db)
    assert verdict.startswith("canonical_db_unavailable:")
    assert "malformed" in verdict
    assert calls["n"] == 1
    assert sleeps == []


def test_unreadable_garbage_file_is_not_retried(tmp_path, monkeypatch, sleeps):
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"this is not a sqlite database" * 64)
    verdict = task_store._schema_probe(garbage)
    assert verdict.startswith("canonical_db_unavailable:")
    assert sleeps == []


def test_io_error_is_not_retried(db, monkeypatch, sleeps):
    calls = _fail_connect(monkeypatch, [_CodedError("disk I/O error", 10, "SQLITE_IOERR")])
    assert task_store._schema_probe(db) == "canonical_db_unavailable:SQLITE_IOERR"
    assert calls["n"] == 1
    assert sleeps == []


def test_incomplete_schema_is_never_retried(db, monkeypatch, sleeps):
    conn = sqlite3.connect(db)
    try:
        conn.execute(f"DROP TABLE {task_store.REQUIRED_TABLES[-1]}")
        conn.commit()
    finally:
        conn.close()
    assert task_store._schema_probe(db) == "incomplete"
    assert sleeps == []


# --- accept_overlap_steer ---------------------------------------------------


def _flaky_rows(failures: int, message: str = "database is locked"):
    state = {"n": 0}

    def rows():
        state["n"] += 1
        if state["n"] <= failures:
            raise RuntimeError(message)
        return []

    return rows, state


def _steer(rows):
    return accept_overlap_steer.steer_overlapping_workers(
        "repo",
        accepted_task_id="T1",
        accept_request_id="R1",
        promoted_paths=["src/a.py"],
        commit_sha="abc",
        manager={},
        running_rows=rows,
    )


def test_steer_read_failing_once_is_retried(monkeypatch):
    monkeypatch.setattr(accept_overlap_steer.time, "sleep", lambda _s: None)
    rows, state = _flaky_rows(1)
    receipt = _steer(rows)
    assert state["n"] == 2
    assert "error" not in receipt
    assert receipt["state"] == "none"


def test_steer_read_failing_twice_names_the_cause(monkeypatch):
    monkeypatch.setattr(accept_overlap_steer.time, "sleep", lambda _s: None)
    rows, state = _flaky_rows(5, "  database   is\nlocked  ")
    receipt = _steer(rows)
    assert state["n"] == 2
    assert receipt["state"] == "failed"
    assert receipt["error"] == "overlap_steer_failed:RuntimeError:database is locked"


def test_steer_cause_is_bounded_and_optional(monkeypatch):
    monkeypatch.setattr(accept_overlap_steer.time, "sleep", lambda _s: None)
    rows, _ = _flaky_rows(5, "x" * 5000)
    prefix = "overlap_steer_failed:RuntimeError:"
    assert len(_steer(rows)["error"]) == len(prefix) + 200
    rows, _ = _flaky_rows(5, "")
    assert _steer(rows)["error"] == "overlap_steer_failed:RuntimeError"


def test_steer_after_accept_error_carries_cause():
    out = accept_overlap_steer.steer_after_accept(
        "repo", None, task_id="T1", request_id="R1", manager={"m": 1}  # type: ignore[arg-type]
    )
    assert out["state"] == "failed"
    assert out["error"].startswith("overlap_steer_failed:AttributeError:")
    assert len(out["error"]) > len("overlap_steer_failed:AttributeError:")
