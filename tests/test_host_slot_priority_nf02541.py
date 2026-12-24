"""Host heavy slots serve accept, then reruns, then finalization (NF-2026-02541)."""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import host_heavy_slots as hs
from aiworkhub import hub_resource_queue as hrq
from aiworkhub import process_launcher_accept_review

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


def _queue(
    slots_dir: Path, name: str, priority_class: str, poll: float, order: list[str]
) -> threading.Thread:
    """Start one waiter thread; it records its name when it gets the slot, then frees it."""

    def waiter() -> None:
        # A thread starts from an empty context: its class is set inside it.
        with hs.slot_priority(priority_class):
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
    # Wall-clock ticket stamps of two waiters never tie on a coarse clock.
    time.sleep(0.05)
    return thread


def _drain(threads: list[threading.Thread]) -> None:
    for thread in threads:
        thread.join(_DEADLINE_SECONDS)
        assert not thread.is_alive()


def test_accept_waiter_takes_the_freed_slot_before_an_earlier_finalization_waiter(
    tmp_path: Path,
) -> None:
    blocker = hs.try_acquire(tmp_path, 1)
    assert blocker is not None
    order: list[str] = []
    # The finalization waiter queued first and polls 30x as often: first-come
    # polling handed it the slot; priority must hand it to the accept waiter.
    threads = [
        _queue(tmp_path, "finalization", hs.FINALIZATION, 0.01, order),
        _queue(tmp_path, "accept", hs.ACCEPT, 0.3, order),
    ]
    blocker.release()
    _drain(threads)
    assert order == ["accept", "finalization"]
    assert _wait_tickets(tmp_path) == []


def test_rerun_outranks_finalization_and_accept_outranks_rerun(tmp_path: Path) -> None:
    blocker = hs.try_acquire(tmp_path, 1)
    assert blocker is not None
    order: list[str] = []
    threads = [
        _queue(tmp_path, "finalization", hs.FINALIZATION, 0.01, order),
        _queue(tmp_path, "rerun", hs.RERUN, 0.05, order),
        _queue(tmp_path, "accept", hs.ACCEPT, 0.3, order),
    ]
    blocker.release()
    _drain(threads)
    assert order == ["accept", "rerun", "finalization"]


def test_within_one_class_the_earlier_waiter_is_served_first(tmp_path: Path) -> None:
    blocker = hs.try_acquire(tmp_path, 1)
    assert blocker is not None
    order: list[str] = []
    threads = [
        _queue(tmp_path, "first", hs.FINALIZATION, 0.3, order),
        _queue(tmp_path, "second", hs.FINALIZATION, 0.01, order),
    ]
    blocker.release()
    _drain(threads)
    assert order == ["first", "second"]


def test_a_live_higher_ticket_holds_a_free_slot_until_it_is_gone(tmp_path: Path) -> None:
    ticket = hs._open_ticket(tmp_path, "wait", hs.ACCEPT, 1)
    assert ticket is not None
    try:
        slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
        assert (slot, reason) == (None, "wait_timeout")
        # A slot outside the accept waiter's range (the short-batch lane) is free to take.
        slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=2)
        assert slot is not None and (slot.index, reason) == (1, "acquired")
        slot.release()
    finally:
        ticket.close()
    slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
    assert slot is not None and reason == "acquired"
    slot.release()


def test_a_dead_waiters_ticket_is_removed_and_blocks_nobody(tmp_path: Path) -> None:
    tickets = tmp_path / hs.TICKETS_DIRNAME
    tickets.mkdir()
    started = time.time_ns() - int(10 * hs.TICKET_GRACE_SECONDS * 1_000_000_000)
    stale = tickets / f"wait-{hs.ACCEPT}-3-{started}-999999-deadbeef{hs.TICKET_SUFFIX}"
    stale.write_bytes(b"")
    slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
    try:
        assert slot is not None and reason == "acquired"
    finally:
        if slot is not None:
            slot.release()
    assert not stale.exists()


def test_a_far_future_unlocked_ticket_is_probed_and_removed(tmp_path: Path) -> None:
    tickets = tmp_path / hs.TICKETS_DIRNAME
    tickets.mkdir()
    future_ns = time.time_ns() + 3600 * 1_000_000_000
    stale = tickets / f"wait-{hs.ACCEPT}-1-{future_ns}-1-abcd{hs.TICKET_SUFFIX}"
    stale.touch()
    assert hs.live_tickets(tmp_path) == []
    assert not stale.exists()


def test_an_unusable_slots_dir_still_fails_open(tmp_path: Path) -> None:
    not_a_dir = tmp_path / "file"
    not_a_dir.write_text("x")
    with hs.slot_priority(hs.ACCEPT):
        slot, _waited, reason = hs.wait_acquire(5, slots_dir=not_a_dir, count=1)
    assert (slot, reason) == (None, "slots_dir_unusable")
    reply = hs.status(not_a_dir)
    assert reply["ok"] is False and reply["error"].startswith("slots_dir_unusable:")


def test_the_class_only_rises_and_an_unknown_class_is_refused() -> None:
    assert hs.current_priority() == hs.FINALIZATION
    with hs.slot_priority(hs.ACCEPT):
        with hs.slot_priority(hs.RERUN) as effective:
            assert effective == hs.ACCEPT
        assert hs.current_priority() == hs.ACCEPT
    with hs.slot_priority(hs.RERUN):
        assert hs.current_priority() == hs.RERUN
    assert hs.current_priority() == hs.FINALIZATION
    with pytest.raises(ValueError, match="host_slot_priority_unknown"):
        with hs.slot_priority("urgent"):
            pass
    assert hs.PRIORITY_CLASSES == (hs.ACCEPT, hs.RERUN, hs.FINALIZATION)


def _starved(monkeypatch: pytest.MonkeyPatch, seen: list[str]) -> None:
    monkeypatch.delenv(hs.HELD_ENV, raising=False)
    monkeypatch.setattr(hs, "slot_count", lambda: 3)
    monkeypatch.setattr(hs, "SHORT_BATCH_EXTRA_SLOTS", 0)

    def wait_acquire(limit: float, count: int) -> tuple[None, float, str]:
        seen.append(hs.current_priority())
        return None, 1.25, "wait_timeout"

    monkeypatch.setattr(hs, "wait_acquire", wait_acquire)


def test_the_note_keeps_its_keys_and_adds_the_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    _starved(monkeypatch, seen)

    @hs.slotted(5)
    def batch() -> list[dict[str, Any]]:
        return [{"command": "c"}]

    with hs.slot_priority(hs.ACCEPT):
        rows = batch()
    assert rows[0]["host_slot_wait"] == {
        "slots": 3, "waited_seconds": 1.25, "acquired": False, "reason": "wait_timeout",
        "priority": "accept",
    }
    assert batch()[0]["host_slot_wait"]["priority"] == "finalization"
    assert seen == ["accept", "finalization"]


def test_the_class_reaches_the_slotted_wrapper_across_a_thread_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    _starved(monkeypatch, seen)

    @hs.slotted(5)
    def batch() -> list[dict[str, Any]]:
        return [{"command": "c"}]

    with ThreadPoolExecutor(max_workers=2) as pool:
        with hs.slot_priority(hs.ACCEPT):
            bound = [pool.submit(hs.bind_priority(batch)) for _ in range(2)]
            bare = pool.submit(batch)
        bound_rows = [future.result() for future in bound]
        bare_rows = bare.result()
    assert [rows[0]["host_slot_wait"]["priority"] for rows in bound_rows] == ["accept"] * 2
    assert bare_rows[0]["host_slot_wait"]["priority"] == "finalization"
    assert sorted(seen) == ["accept", "accept", "finalization"]


def test_status_reports_holders_and_waiters_in_service_order(tmp_path: Path) -> None:
    with hs.slot_priority(hs.RERUN):
        held = hs.try_acquire(tmp_path, 2)
    finalization = hs._open_ticket(tmp_path, "wait", hs.FINALIZATION, 2)
    accept = hs._open_ticket(tmp_path, "wait", hs.ACCEPT, 2)
    assert held is not None and finalization is not None and accept is not None
    try:
        reply = hs.status(tmp_path)
        assert reply["ok"] is True
        assert reply["service_order"] == ["accept", "rerun", "finalization"]
        assert [(row["slot"], row["priority"]) for row in reply["holders"]] == [(0, "rerun")]
        assert [row["priority"] for row in reply["waiters"]] == ["accept", "finalization"]
        for row in reply["waiters"]:
            assert row["eligible_slots"] == 2
            assert row["wait_started_at"].endswith("+00:00")
            assert row["waited_seconds"] >= 0
    finally:
        for item in (held, finalization, accept):
            item.release() if isinstance(item, hs.HostSlot) else item.close()


@contextmanager
def _legacy_wait_ticket(slots_dir: Path, started_ns: int) -> Iterator[str]:
    """A live wait ticket an older version wrote under its removed class name ``sweep``."""
    from aiworkhub import platform_io

    name = hs._ticket_name(
        "wait", "sweep", 1, started_ns, os.getpid(), "0legacy0", started_ns,
        threading.get_ident(),
    )
    path = slots_dir / hs.TICKETS_DIRNAME / name
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = platform_io.open_lock_file(path)
    try:
        platform_io.lock_fd(fd, blocking=False)
        yield name
    finally:
        platform_io.unlock_fd(fd)
        os.close(fd)
        path.unlink(missing_ok=True)


def test_a_request_of_the_removed_sweep_class_is_served_last_and_raises_nothing(
    tmp_path: Path,
) -> None:
    assert hs.PRIORITY_CLASSES == (hs.ACCEPT, hs.RERUN, hs.FINALIZATION)
    # Older than any live waiter: first-come alone would serve it first.
    started = time.time_ns() - 3600 * 1_000_000_000
    with _legacy_wait_ticket(tmp_path, started) as name:
        info = hs._parse_ticket(name)
        assert info is not None and info.priority == "sweep"
        assert info.key == (len(hs.PRIORITY_CLASSES), started, name)
        for known in hs.PRIORITY_CLASSES:
            assert hs.service_key(known, time.time_ns(), "z") < info.key
        reply = hs.status(tmp_path)
        assert reply["ok"] is True
        assert reply["service_order"] == ["accept", "rerun", "finalization"]
        assert [row["priority"] for row in reply["waiters"]] == ["sweep"]
        # A finalization waiter, the lowest live class, is served before it.
        slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
        assert slot is not None and reason == "acquired"
        slot.release()
    assert hs.status(tmp_path)["holders"] == [] and hs.status(tmp_path)["waiters"] == []


def test_resource_status_reply_carries_the_host_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slots = tmp_path / "slots"
    monkeypatch.setattr(hs, "default_slots_dir", lambda: slots)
    ticket = hs._open_ticket(slots, "wait", hs.ACCEPT, 1)
    assert ticket is not None
    try:
        reply = hrq.status_reply(tmp_path / "not-a-repo")
    finally:
        ticket.close()
    assert reply["ok"] is False
    assert reply["host_slots"]["slots_dir"] == str(slots)
    assert [row["priority"] for row in reply["host_slots"]["waiters"]] == ["accept"]


_CARD = {"allowed_writes": ["src/aiworkhub/engine.py"], "validation": ["x"]}
_SELECTION = neighbours.NeighbourSelection(
    tests=("tests/test_b.py", "tests/test_a.py"), reason="", limit=12,
    production_paths=("src/aiworkhub/engine.py",), related_count=2,
)
_NODE = "tests/test_a.py::test_load_sensitive"
_RED = {
    "command": "c", "returncode": 1, "timed_out": False,
    "stdout_tail": f"FAILED {_NODE} - AssertionError: slow\n",
}


class _Runner:
    """Always red; records the slot class each validation call runs under."""

    def __init__(self) -> None:
        self.classes: list[str] = []

    def __call__(self, workspace: Any, authority: Any, route_metadata: Any) -> Any:
        self.classes.append(hs.current_priority())
        return [dict(_RED)]


@contextmanager
def _base(workspace: Any, card: Any) -> Iterator[Any]:
    yield SimpleNamespace(base_oid="b" * 40, path=workspace)


@pytest.mark.parametrize(
    ("outer", "expected"),
    [
        (None, ["finalization", "rerun", "rerun"]),
        (hs.ACCEPT, ["accept", "accept", "accept"]),
    ],
)
def test_the_rerun_and_base_red_run_wait_under_the_rerun_class(
    monkeypatch: pytest.MonkeyPatch, outer: str | None, expected: list[str]
) -> None:
    monkeypatch.setenv(hs.HELD_ENV, "1")  # no real host slot in this test
    monkeypatch.setattr(neighbours.os, "cpu_count", lambda: 16)
    runner = _Runner()

    def run() -> dict[str, Any]:
        return neighbours.run_neighbour_tests(
            _SELECTION, _CARD, run=runner, workspace="union", route_metadata={},
            base_workspace=_base,
        )

    if outer is None:
        evidence = run()
    else:
        with hs.slot_priority(outer):
            evidence = run()
    assert evidence["base_red"]["nodes"] == [_NODE]
    assert runner.classes == expected


def test_manager_accept_validation_runs_under_the_accept_class() -> None:
    source = inspect.getsource(process_launcher_accept_review)
    decorated = (
        "@host_heavy_slots.slot_priority(host_heavy_slots.ACCEPT)\n"
        "            def _validate_combined_tree():"
    )
    assert source.count(decorated) == 1


_METRIC_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "host_slot_priority_metric.py"
_METRIC_PREFIX = "AIWORKHUB_METRIC:"


def _metric(policy: str) -> dict[str, Any]:
    done = subprocess.run(
        [sys.executable, str(_METRIC_SCRIPT), "--policy", policy],
        capture_output=True, text=True, timeout=600, check=False,
    )
    assert done.returncode == 0, done.stderr
    lines = [line for line in done.stdout.splitlines() if line.startswith(_METRIC_PREFIX)]
    assert len(lines) == 1, done.stdout
    payload = json.loads(lines[0][len(_METRIC_PREFIX):])
    assert isinstance(payload, dict)
    return payload


def test_the_metric_script_counts_fewer_grants_ahead_of_accept_under_priority() -> None:
    fifo = _metric("fifo")
    priority = _metric("priority")
    for payload in (fifo, priority):
        assert (payload["metric"], payload["unit"]) == ("accept_waiter_grants_ahead", "grants")
        assert payload["direction"] == "lower" and payload["max_regression_percent"] == 0
    assert priority["value"] < fifo["value"]
