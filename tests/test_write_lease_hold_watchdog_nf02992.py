"""NF-2026-02992: a write lease held past its budget is observed, never broken."""

from __future__ import annotations

import gc
import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable, Iterator

import pytest

from aiworkhub import callback_bridge, db_writer
from conftest import wall_clock_scale

_BUDGET_S = 0.2
# A watchdog started by an earlier test may be mid-sleep for up to its
# maximum poll interval before it rereads the patched budget.
_DUMP_WAIT_S = 5.0
_DUMP_MARKER = "write_lease_hold_over_budget:"


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self._guard = threading.Lock()
        self._messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        with self._guard:
            self._messages.append(record.getMessage())

    def dumps(self) -> list[str]:
        with self._guard:
            return [m for m in self._messages if m.startswith(_DUMP_MARKER)]


@pytest.fixture
def dumps(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Collect]:
    # An earlier test of this process can leak a lease with its unclosed connection. It is
    # held until cyclic GC finalizes it, and these tests read the process-wide registry.
    gc.collect()
    monkeypatch.setattr(db_writer, "WRITE_LEASE_HOLD_BUDGET_S", _BUDGET_S)
    logger = logging.getLogger(db_writer.__name__)
    handler = _Collect()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


def _wait_for(predicate: Callable[[], object], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _hold_blocked_nf02992(
    db: Path, entered: threading.Event, release: threading.Event, nested: bool
) -> None:
    with db_writer.write_lease(db, operation="nf02992_hold"):
        if nested:
            with db_writer.write_lease(db) as inner:
                assert inner["reentrant"] is True
                entered.set()
                release.wait(30)
        else:
            entered.set()
            release.wait(30)


def _start_holder(
    db: Path, *, nested: bool = False
) -> tuple[threading.Thread, threading.Event]:
    entered = threading.Event()
    release = threading.Event()
    thread = threading.Thread(
        target=_hold_blocked_nf02992,
        args=(db, entered, release, nested),
        name="nf02992-holder",
        daemon=True,
    )
    thread.start()
    assert entered.wait(10)
    return thread, release


@pytest.mark.wall_clock_bound
def test_over_budget_hold_dumps_once_and_names_the_holder(
    tmp_path: Path, dumps: _Collect
) -> None:
    db = tmp_path / "task_queue.sqlite"
    holder, release = _start_holder(db)
    try:
        assert _wait_for(dumps.dumps, _DUMP_WAIT_S)

        timeout_s = 0.5
        started = time.monotonic()
        with pytest.raises(db_writer.WriteLeaseTimeout) as excinfo:
            with db_writer.write_lease(db, timeout_s=timeout_s):
                pass
        elapsed = time.monotonic() - started
        # Loaded hosts stall threads; the hold itself is unbounded, so any
        # bound near the timeout proves the wait ended at the timeout.
        margin = 2.0 * wall_clock_scale()
        assert excinfo.value.waited_s < timeout_s + margin
        assert elapsed < timeout_s + margin
        named = excinfo.value.holder
        assert named is not None
        assert named["pid"] == os.getpid()
        assert named["thread"] == "nf02992-holder"
        assert named["thread_id"] == holder.ident
        assert named["operation"] == "nf02992_hold"
        assert isinstance(named["held_since"], float)
        assert f"holder_pid={os.getpid()}" in str(excinfo.value)

        health = callback_bridge.dispatcher_health(tmp_path)
        lease_holder = health["write_lease_holder"]
        assert lease_holder["pid"] == os.getpid()
        assert lease_holder["thread"] == "nf02992-holder"
        assert lease_holder["held_s"] > _BUDGET_S
        assert lease_holder["over_budget"] is True
        # Scoped to the repo: another root in the same process sees no holder.
        assert db_writer.over_budget_write_lease_holder(tmp_path / "other_repo") is None

        # Many more watchdog polls (interval = budget / 4): still one dump.
        time.sleep(_BUDGET_S * 3)
        recorded = dumps.dumps()
        assert len(recorded) == 1
        dump = recorded[0]
        assert "_hold_blocked_nf02992" in dump
        assert ":thread=nf02992-holder:" in dump
        assert f":thread_id={holder.ident}:" in dump
        assert ":operation='nf02992_hold'" in dump
        # Observation only: the lease is still held by the blocked thread.
        assert holder.is_alive()
    finally:
        release.set()
        holder.join(10)
    assert not holder.is_alive()
    assert db_writer.over_budget_write_lease_holder() is None
    assert "write_lease_holder" not in callback_bridge.dispatcher_health(tmp_path)
    with db_writer.write_lease(db, timeout_s=1.0) as receipt:
        assert receipt["reentrant"] is False


@pytest.mark.wall_clock_bound
def test_lease_released_before_budget_produces_no_dump(
    tmp_path: Path, dumps: _Collect, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Generous margin: on a loaded host a nominal 50 ms hold can stretch far
    # past it, and a genuine over-budget hold is correctly dumped.
    budget_s = 3.0 * wall_clock_scale()
    monkeypatch.setattr(db_writer, "WRITE_LEASE_HOLD_BUDGET_S", budget_s)
    db = tmp_path / "task_queue.sqlite"
    started = time.monotonic()
    with db_writer.write_lease(db):
        with db_writer.write_lease(db):
            time.sleep(0.05)
    held_s = time.monotonic() - started
    assert held_s < budget_s, f"precondition: hold {held_s:.3f}s must stay under budget"
    time.sleep(budget_s + 1.0)
    assert dumps.dumps() == []
    assert db_writer.over_budget_write_lease_holder() is None
    assert "write_lease_holder" not in callback_bridge.dispatcher_health(tmp_path)


def test_reentrant_nested_hold_is_counted_once(tmp_path: Path, dumps: _Collect) -> None:
    db = tmp_path / "task_queue.sqlite"
    holder, release = _start_holder(db, nested=True)
    try:
        assert _wait_for(dumps.dumps, _DUMP_WAIT_S)
        time.sleep(_BUDGET_S * 3)
        assert len(dumps.dumps()) == 1
        with db_writer._HOLDS_GUARD:
            mine = [h for h in db_writer._HOLDS.values() if h["thread_id"] == holder.ident]
        assert len(mine) == 1
        assert db_writer.over_budget_write_lease_holder() is not None
    finally:
        release.set()
        holder.join(10)
    assert not holder.is_alive()
    assert db_writer.over_budget_write_lease_holder() is None


def test_holder_record_carries_thread_facts_and_optional_operation(tmp_path: Path) -> None:
    db = tmp_path / "task_queue.sqlite"
    with db_writer.write_lease(db, operation="enqueue"):
        record = db_writer._read_holder(db)
        assert record is not None
        assert record["pid"] == os.getpid()
        assert record["thread"] == threading.current_thread().name
        assert record["thread_id"] == threading.get_ident()
        assert record["held_since"] == record["acquired_at_epoch"]
        assert record["operation"] == "enqueue"
    with db_writer.write_lease(db):
        record = db_writer._read_holder(db)
        assert record is not None
        assert "operation" not in record


def test_watchdog_never_runs_on_a_replaced_time_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thread outlives its first holder, so a later fake clock must not feel it."""
    monkeypatch.setattr(db_writer, "WRITE_LEASE_HOLD_BUDGET_S", 0.04)
    scans = threading.Semaphore(0)
    monkeypatch.setattr(db_writer, "_watchdog_scan_once", scans.release)
    slept: list[object] = []

    def fake_sleep(seconds: float) -> None:
        if threading.current_thread().name == "aiworkhub-write-lease-watchdog":
            slept.append(seconds)

    monkeypatch.setattr(time, "sleep", fake_sleep)
    with db_writer.write_lease(tmp_path / "task_queue.sqlite"):
        pass
    # An earlier test's watchdog may still be in a poll of up to one second.
    for _ in range(3):
        assert scans.acquire(timeout=30)
    assert slept == []
