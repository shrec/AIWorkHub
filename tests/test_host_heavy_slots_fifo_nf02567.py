"""Host heavy slots serve the oldest priority epoch first (NF-2026-02567)."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import finalize_retry_dispatch as frd
from aiworkhub import host_heavy_slots as hs

_DEADLINE_SECONDS = 20.0


class _Stop(Exception):
    """Raised from an injected ``sleep`` to end a wait mid-queue."""


@pytest.fixture(autouse=True)
def _fixed_slots_only(monkeypatch: pytest.MonkeyPatch) -> None:
    # The real CPU window may admit an elastic slot after 10 s of waiting; these
    # tests measure the fixed-slot queue only.
    monkeypatch.setattr(hs, "_cpu_busy", lambda window: (None, window))
    monkeypatch.delenv(hs.HELD_ENV, raising=False)


@pytest.fixture
def pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A 1-slot default pool in a tmp dir, short-batch lane off."""

    directory = tmp_path / "host-slots"
    monkeypatch.setattr(hs, "default_slots_dir", lambda: directory)
    monkeypatch.setattr(hs, "slot_count", lambda cpu_capacity=None: 1)
    monkeypatch.setattr(hs, "SHORT_BATCH_EXTRA_SLOTS", 0)
    return directory


def _until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + _DEADLINE_SECONDS
    while not condition():
        assert time.monotonic() < deadline, "condition never held"
        time.sleep(0.005)


def _wait_tickets(slots_dir: Path) -> list[str]:
    folder = slots_dir / hs.TICKETS_DIRNAME
    if not folder.is_dir():
        return []
    return sorted(path.name for path in folder.iterdir() if path.name.startswith("wait-"))


def _await_tickets(slots_dir: Path, count: int) -> None:
    _until(lambda: len(_wait_tickets(slots_dir)) == count)


def test_waiters_acquire_in_priority_epoch_order_not_start_order(tmp_path: Path) -> None:
    blocker = hs.try_acquire(tmp_path, 1)
    assert blocker is not None
    base = time.time() - 3600.0
    epochs = {"t0": base, "t1": base + 1.0, "t2": base + 2.0}
    order: list[str] = []
    errors: list[BaseException] = []

    def waiter(name: str) -> None:
        try:
            with hs.priority(epochs[name]):
                slot, _waited, reason = hs.wait_acquire(
                    _DEADLINE_SECONDS, poll_seconds=0.01, slots_dir=tmp_path, count=1
                )
            assert slot is not None, reason
            order.append(name)
            time.sleep(0.1)
            slot.release()
        except BaseException as exc:  # surfaced below, never swallowed
            errors.append(exc)

    threads: list[threading.Thread] = []
    for queued, name in enumerate(("t2", "t0", "t1"), start=1):
        thread = threading.Thread(target=waiter, args=(name,), daemon=True)
        thread.start()
        threads.append(thread)
        _await_tickets(tmp_path, queued)  # started in this order while the slot is held
    blocker.release()
    for thread in threads:
        thread.join(_DEADLINE_SECONDS)
        assert not thread.is_alive()
    assert errors == []
    assert order == ["t0", "t1", "t2"]
    assert _wait_tickets(tmp_path) == []


def test_a_dead_pids_ticket_is_removed_and_blocks_nobody(tmp_path: Path) -> None:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        child.wait(timeout=60)
    folder = tmp_path / hs.TICKETS_DIRNAME
    folder.mkdir()
    # Freshly stamped (inside the create/lock grace), the oldest epoch, the highest
    # class, never locked: only its dead pid says it holds nobody back.
    stale = folder / hs._ticket_name(
        "wait", hs.ACCEPT, 1, time.time_ns(), child.pid, "deadbeef", 1, 1
    )
    stale.write_bytes(b"")
    slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
    try:
        assert slot is not None and reason == "acquired"
    finally:
        if slot is not None:
            slot.release()
    assert not stale.exists()


def test_a_timed_out_waiter_leaves_no_ticket(tmp_path: Path) -> None:
    blocker = hs.try_acquire(tmp_path, 1)
    assert blocker is not None
    seen: list[list[str]] = []

    def sleep(seconds: float) -> None:
        seen.append(_wait_tickets(tmp_path))
        time.sleep(seconds)

    try:
        slot, _waited, reason = hs.wait_acquire(
            0.05, poll_seconds=0.01, slots_dir=tmp_path, count=1, sleep=sleep
        )
    finally:
        blocker.release()
    assert (slot, reason) == (None, "wait_timeout")
    assert seen and all(len(names) == 1 for names in seen)  # it did queue
    assert _wait_tickets(tmp_path) == []


def test_a_raising_waiter_leaves_no_ticket(tmp_path: Path) -> None:
    blocker = hs.try_acquire(tmp_path, 1)
    assert blocker is not None
    seen: list[list[str]] = []

    def sleep(_seconds: float) -> None:
        seen.append(_wait_tickets(tmp_path))
        raise _Stop

    try:
        with pytest.raises(_Stop):
            hs.wait_acquire(5, slots_dir=tmp_path, count=1, sleep=sleep)
    finally:
        blocker.release()
    assert len(seen) == 1 and len(seen[0]) == 1
    assert _wait_tickets(tmp_path) == []


def _queued_epoch_ns(slots_dir: Path) -> int:
    """The priority epoch one starved wait queues with, read from its live ticket."""

    seen: list[int] = []

    def sleep(_seconds: float) -> None:
        seen.extend(info.epoch_ns for info in hs.live_tickets(slots_dir, kinds=("wait",)))
        raise _Stop

    blocker = hs.try_acquire(slots_dir, 1)
    assert blocker is not None
    try:
        with pytest.raises(_Stop):
            hs.wait_acquire(5, slots_dir=slots_dir, count=1, sleep=sleep)
    finally:
        blocker.release()
    assert len(seen) == 1
    return seen[0]


def test_inside_priority_the_wait_queues_with_that_epoch_else_its_start(tmp_path: Path) -> None:
    with hs.priority(1234.5):
        assert _queued_epoch_ns(tmp_path) == int(1234.5 * 1_000_000_000)
    before = time.time_ns()
    epoch_ns = _queued_epoch_ns(tmp_path)
    assert before <= epoch_ns <= time.time_ns()


def test_nested_priority_keeps_the_older_epoch_and_bad_epochs_are_refused() -> None:
    assert hs.current_epoch() is None
    with hs.priority(200.0):
        with hs.priority(300.0) as inner:
            assert inner == 200.0 and hs.current_epoch() == 200.0
        with hs.priority(100.0) as older:
            assert older == 100.0 and hs.current_epoch() == 100.0
        assert hs.current_epoch() == 200.0
    assert hs.current_epoch() is None
    bad: list[Any] = [float("nan"), float("inf"), -1.0, "soon", True, None]
    for epoch in bad:
        with pytest.raises(ValueError, match="host_slot_priority_epoch_invalid"):
            with hs.priority(epoch):
                pass
    assert hs.current_epoch() is None


def test_a_free_slot_goes_only_to_waiters_among_the_k_oldest(tmp_path: Path) -> None:
    older = hs._open_ticket(tmp_path, "wait", hs.FINALIZATION, 2, epoch_ns=1)
    assert older is not None
    try:
        # Two free slots, one older waiter: this waiter is 2nd of k=2 and may take one.
        slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=2)
        assert slot is not None and reason == "acquired"
        try:
            # One free slot left and one older waiter: k=1, it is not this waiter's.
            other, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=2)
            assert (other, reason) == (None, "wait_timeout")
        finally:
            slot.release()
    finally:
        older.close()
    slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=2)
    assert slot is not None and reason == "acquired"
    slot.release()


def test_a_free_slot_above_every_rivals_range_is_not_held_for_them(tmp_path: Path) -> None:
    # Two older waiters of width 4 and free slots 3 and 5 of 6: slot 3 is theirs,
    # slot 5 is out of their range, so this waiter takes it at once.
    held = [hs.try_acquire(tmp_path, 6, start=index) for index in (0, 1, 2, 4)]
    assert [slot.index for slot in held if slot is not None] == [0, 1, 2, 4]
    rivals = [hs._open_ticket(tmp_path, "wait", hs.FINALIZATION, 4, epoch_ns=n) for n in (1, 2)]
    try:
        assert all(rival is not None for rival in rivals)
        slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=6)
        assert slot is not None and reason == "acquired"
        assert slot.index == 5
        slot.release()
    finally:
        for rival in rivals:
            if rival is not None:
                rival.close()
        for held_slot in held:
            if held_slot is not None:
                held_slot.release()


def test_elastic_admission_is_offered_only_to_the_oldest_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    offered: list[object] = []

    def try_elastic(slots_dir: object, busy: object) -> None:
        offered.append(busy)

    monkeypatch.setattr(hs, "_try_elastic", try_elastic)
    blocker = hs.try_acquire(tmp_path, 1)
    older = hs._open_ticket(tmp_path, "wait", hs.FINALIZATION, 1, epoch_ns=1)
    assert blocker is not None and older is not None
    try:
        assert hs.wait_acquire(0, slots_dir=tmp_path, count=1)[2] == "wait_timeout"
        assert offered == []
        older.close()
        assert hs.wait_acquire(0, slots_dir=tmp_path, count=1)[2] == "wait_timeout"
        assert offered == [None]
    finally:
        older.close()
        blocker.release()


def test_the_wait_note_names_the_queue_position_and_the_epoch(pool: Path) -> None:
    blocker = hs.try_acquire(pool, 1)
    older = hs._open_ticket(pool, "wait", hs.FINALIZATION, 1, epoch_ns=1)
    assert blocker is not None and older is not None
    try:
        with hs.priority(1000.0):
            with hs.hold(0.05) as note:
                pass
            rows = hs.slotted(0.05)(lambda: [{"command": "c"}])()
    finally:
        older.close()
        blocker.release()
    assert note is not None and note["reason"] == "wait_timeout"
    assert (note["queue_position_at_start"], note["priority_epoch"]) == (1, 1000.0)
    row_note = rows[0]["host_slot_wait"]
    assert (row_note["queue_position_at_start"], row_note["priority_epoch"]) == (1, 1000.0)


def _starved_stage_epochs(slots_dir: Path) -> list[float]:
    """A neighbour-stage ``hold`` and a declared ``slotted`` batch, both starved."""

    blocker = hs.try_acquire(slots_dir, 1)
    assert blocker is not None
    try:
        with hs.hold(0.05) as note:
            pass
        rows = hs.slotted(0.05)(lambda: [{"command": "c"}])()
    finally:
        blocker.release()
    assert note is not None
    return [note["priority_epoch"], rows[0]["host_slot_wait"]["priority_epoch"]]


def test_the_in_process_finalization_entry_sets_one_epoch_for_every_stage(
    pool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heartbeat = SimpleNamespace(materialize_progress_at=None, note=lambda *args: None)
    monkeypatch.setattr(frd, "_active_heartbeat", lambda: heartbeat)
    frd.note_materializing(2)
    epoch = heartbeat.slot_epoch
    assert isinstance(epoch, float)
    time.sleep(0.01)
    frd.note_materializing(2)  # set once: a later stage never moves it
    assert heartbeat.slot_epoch == epoch
    assert hs.current_epoch() == epoch
    hold_epoch, batch_epoch = _starved_stage_epochs(pool)
    assert hold_epoch == batch_epoch == pytest.approx(epoch, abs=1e-3)


def test_the_retry_finalization_entry_sets_one_epoch_for_every_stage(pool: Path) -> None:
    seen: dict[str, Any] = {}

    def run() -> dict[str, Any]:
        seen["epoch"] = hs.current_epoch()
        seen["stages"] = _starved_stage_epochs(pool)
        return {"ok": True}

    before = time.time()
    retry = frd._Retry("req-nf02567", "task-nf02567")
    frd._run_detached(retry, run)
    assert retry.result == {"ok": True}
    epoch = seen["epoch"]
    assert isinstance(epoch, float) and before <= epoch <= time.time()
    hold_epoch, batch_epoch = seen["stages"]
    assert hold_epoch == batch_epoch == pytest.approx(epoch, abs=1e-3)
    assert hs.current_epoch() is None  # the block closed with the finalization


def test_bind_priority_carries_the_epoch_into_a_pool_thread() -> None:
    with ThreadPoolExecutor(max_workers=1) as executor:
        with hs.priority(500.0):
            bound = executor.submit(hs.bind_priority(hs.current_epoch))
        bare = executor.submit(hs.current_epoch)
        assert bound.result() == 500.0
        assert bare.result() is None
