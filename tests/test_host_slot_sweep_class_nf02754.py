"""SWEEP is the lowest host heavy-slot class (NF-2026-02754)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from aiworkhub import host_heavy_slots as hs

_DEADLINE_SECONDS = 20.0


def _until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + _DEADLINE_SECONDS
    while not condition():
        assert time.monotonic() < deadline, "condition never held"
        time.sleep(0.005)


def _wait_tickets(slots_dir: Path) -> list[str]:
    tickets = slots_dir / hs.TICKETS_DIRNAME
    if not tickets.is_dir():
        return []
    return sorted(path.name for path in tickets.iterdir() if path.name.startswith("wait-"))


def _queue(slots_dir: Path, name: str, sweep: bool, poll: float, order: list[str]) -> threading.Thread:
    def waiter() -> None:
        # A thread starts from an empty context: its class is bound inside it.
        if sweep:
            with hs.sweep_priority():
                slot, _waited, reason = hs.wait_acquire(
                    _DEADLINE_SECONDS, poll_seconds=poll, slots_dir=slots_dir, count=1
                )
        else:
            slot, _waited, reason = hs.wait_acquire(
                _DEADLINE_SECONDS, poll_seconds=poll, slots_dir=slots_dir, count=1
            )
        assert slot is not None, reason
        order.append(name)
        time.sleep(0.2)
        slot.release()

    before = len(_wait_tickets(slots_dir))
    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    _until(lambda: len(_wait_tickets(slots_dir)) == before + 1)
    time.sleep(0.05)  # distinct wall-clock ticket stamps define first-come order
    return thread


def test_sweep_is_the_lowest_class_and_the_default_stays_finalization() -> None:
    assert hs.PRIORITY_CLASSES[-1] == hs.SWEEP
    assert hs.PRIORITY_CLASSES.index(hs.FINALIZATION) < hs.PRIORITY_CLASSES.index(hs.SWEEP)
    assert hs.current_priority() == hs.FINALIZATION
    with hs.sweep_priority() as effective:
        assert effective == hs.SWEEP and hs.current_priority() == hs.SWEEP
    assert hs.current_priority() == hs.FINALIZATION


def test_a_sweep_waiter_waits_behind_a_later_finalization_waiter(tmp_path: Path) -> None:
    blocker = hs.try_acquire(tmp_path, 1)
    assert blocker is not None
    order: list[str] = []
    # The sweep queued first and polls far more often: it must still go last.
    threads = [
        _queue(tmp_path, "sweep", True, 0.01, order),
        _queue(tmp_path, "finalization", False, 0.3, order),
    ]
    blocker.release()
    for thread in threads:
        thread.join(_DEADLINE_SECONDS)
        assert not thread.is_alive()
    assert order == ["finalization", "sweep"]
    assert _wait_tickets(tmp_path) == []


def test_a_sweep_holder_ticket_names_its_class(tmp_path: Path) -> None:
    with hs.sweep_priority():
        held = hs.try_acquire(tmp_path, 1)
    assert held is not None
    try:
        reply = hs.status(tmp_path)
        assert [(row["slot"], row["priority"]) for row in reply["holders"]] == [(0, "sweep")]
    finally:
        held.release()


def test_the_class_still_only_rises_under_a_sweep_binding() -> None:
    with hs.sweep_priority():
        with hs.slot_priority(hs.ACCEPT) as effective:
            assert effective == hs.ACCEPT and hs.current_priority() == hs.ACCEPT
        with hs.slot_priority(hs.RERUN) as effective:
            assert effective == hs.RERUN
        assert hs.current_priority() == hs.SWEEP
    # SWEEP never lowers a context that already outranks it.
    with hs.slot_priority(hs.ACCEPT):
        with hs.slot_priority(hs.SWEEP) as effective:
            assert effective == hs.ACCEPT
    with hs.slot_priority(hs.SWEEP) as effective:
        assert effective == hs.FINALIZATION
    with pytest.raises(ValueError, match="host_slot_priority_unknown"):
        with hs.slot_priority("background"):
            pass


def test_a_sweep_bound_call_into_an_accept_decorated_function_runs_as_accept() -> None:
    @hs.slot_priority(hs.ACCEPT)
    def accept_stage() -> str:
        return hs.current_priority()

    with hs.sweep_priority():
        assert accept_stage() == hs.ACCEPT
        assert hs.current_priority() == hs.SWEEP


def test_bind_priority_carries_sweep_to_a_pool_worker() -> None:
    with ThreadPoolExecutor(max_workers=1) as pool:
        with hs.sweep_priority():
            bound = pool.submit(hs.bind_priority(hs.current_priority))
        bare = pool.submit(hs.current_priority)
        assert bound.result() == hs.SWEEP
        assert bare.result() == hs.FINALIZATION


def test_service_key_promotes_only_an_aged_sweep_to_finalization() -> None:
    now = time.time_ns()
    limit_ns = int(hs.SWEEP_STARVATION_SECONDS * 1_000_000_000)
    fresh = hs.service_key(hs.SWEEP, 5, "n", now - limit_ns + 1_000_000_000, now)
    aged = hs.service_key(hs.SWEEP, 5, "n", now - limit_ns, now)
    assert fresh[0] == hs.PRIORITY_CLASSES.index(hs.SWEEP)
    assert aged == (hs.PRIORITY_CLASSES.index(hs.FINALIZATION), 5, "n")
    old_finalization = hs.service_key(hs.FINALIZATION, 5, "n", now - 10 * limit_ns, now)
    assert old_finalization[0] == hs.PRIORITY_CLASSES.index(hs.FINALIZATION)
    old_accept = hs.service_key(hs.ACCEPT, 5, "n", now - 10 * limit_ns, now)
    assert old_accept[0] == hs.PRIORITY_CLASSES.index(hs.ACCEPT)


def test_a_fresh_sweep_ticket_holds_nobody_back_but_an_aged_one_does(tmp_path: Path) -> None:
    now = time.time_ns()
    limit_ns = int(hs.SWEEP_STARVATION_SECONDS * 1_000_000_000)
    fresh = hs._open_ticket(tmp_path, "wait", hs.SWEEP, 1)
    assert fresh is not None
    try:
        slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
        assert slot is not None and reason == "acquired"
        slot.release()
    finally:
        fresh.close()
    old = now - 2 * limit_ns
    aged = hs._open_ticket(tmp_path, "wait", hs.SWEEP, 1, started_ns=old)
    assert aged is not None
    try:
        # Served next in FIFO: its start predates this finalization's.
        slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
        assert (slot, reason) == (None, "wait_timeout")
    finally:
        aged.close()


def test_the_starvation_bound_serves_an_old_sweep_waiter_before_a_younger_finalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finalization = hs._open_ticket(tmp_path, "wait", hs.FINALIZATION, 1)
    assert finalization is not None
    started = time.time() - 10
    try:
        with hs.sweep_priority(), hs.priority(started):
            slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
        # Within the bound the sweep stays behind the live finalization.
        assert (slot, reason) == (None, "wait_timeout")
        monkeypatch.setattr(hs, "SWEEP_STARVATION_SECONDS", 0.0)
        with hs.sweep_priority(), hs.priority(started):
            slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
        assert slot is not None and reason == "acquired"
        slot.release()
    finally:
        finalization.close()
    assert _wait_tickets(tmp_path) == []
