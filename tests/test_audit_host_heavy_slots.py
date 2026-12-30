"""Audit of src/aiworkhub/host_heavy_slots.py: proven defects, controls and branch tests.

Every ``xfail`` below is strict, names its exception and asserts the CORRECT behaviour
through a function production calls; the test beside it has the same setup and a
neighbouring input that already works. Slots live under ``tmp_path`` only.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import host_heavy_slots as hs
from aiworkhub import platform_io

_OLD_NS = 60 * 1_000_000_000  # well outside TICKET_GRACE_SECONDS


@pytest.fixture(autouse=True)
def _isolated_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two fixed slots, no elastic, no short-batch lane, no CPU admission."""

    monkeypatch.setattr(hs, "slot_count", lambda *_a, **_k: 2)
    monkeypatch.setattr(hs, "elastic_slot_count", lambda *_a, **_k: 0)
    monkeypatch.setattr(hs, "SHORT_BATCH_EXTRA_SLOTS", 0)
    monkeypatch.setattr(hs, "_cpu_busy", lambda window: (None, window))
    monkeypatch.delenv(hs.HELD_ENV, raising=False)


def _release_all(*slots: Any) -> None:
    for slot in slots:
        if slot is not None:
            slot.release()


# --- 1. elastic cooldown against a backward clock step -------------------------------


@pytest.fixture
def roomy_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_io, "total_memory_bytes", lambda: 100)
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda: 50)
    monkeypatch.setattr(hs, "elastic_slot_count", lambda *_a, **_k: 2)


def _second_elastic_index(
    slots_dir: Path, monkeypatch: pytest.MonkeyPatch, clock_shift: float
) -> int | None:
    """Admit one elastic slot, move the wall clock by ``clock_shift``, try a second."""

    first = hs._try_elastic(slots_dir, 0.3)
    assert first is not None
    real = time.time()
    monkeypatch.setattr(
        hs,
        "time",
        SimpleNamespace(
            time=lambda: real + clock_shift,
            monotonic=time.monotonic,
            time_ns=time.time_ns,
            sleep=time.sleep,
        ),
    )
    second = hs._try_elastic(slots_dir, 0.1)
    try:
        return None if second is None else second.index
    finally:
        _release_all(first, second)


def test_elastic_admission_resumes_after_the_cooldown_when_the_clock_moves_on(
    tmp_path: Path, roomy_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _second_elastic_index(tmp_path, monkeypatch, hs.ELASTIC_COOLDOWN_SECONDS + 1) == 1


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/host_heavy_slots.py:472 the elastic cooldown reads "
        "time.time() - stamp mtime, so a wall clock stepped back by H seconds reads a "
        "negative age and refuses every elastic admission for H seconds; the head waiter "
        "of each neighbour hold (neighbour_runner.py:288) stays on fixed slots while idle"
    ),
)
def test_elastic_admission_is_not_frozen_by_a_backward_clock_step(
    tmp_path: Path, roomy_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _second_elastic_index(tmp_path, monkeypatch, -3600.0) == 1


# --- 2. status shows a running benchmark as a queued waiter --------------------------


def test_status_lists_a_holder_and_a_queued_waiter_apart(tmp_path: Path) -> None:
    holder = hs.try_acquire(tmp_path, 2)
    waiting = hs._open_ticket(tmp_path, "wait", hs.ACCEPT, 2)
    assert holder is not None and waiting is not None
    try:
        reply = hs.status(tmp_path)
    finally:
        _release_all(holder)
        waiting.close()
    assert reply["ok"] is True
    assert [row["priority"] for row in reply["waiters"]] == [hs.ACCEPT]
    assert len(reply["holders"]) == 1


def _status_mid_wait_and_once_held(slots_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """``status()`` of a benchmark still waiting for one slot, then holding every slot."""

    holder = hs.try_acquire(slots_dir, 1)
    assert holder is not None
    seen: list[dict[str, Any]] = []

    def sleep(_seconds: float) -> None:
        seen.append(hs.status(slots_dir))
        holder.release()

    with hs.slot_priority(hs.BENCHMARK):
        slot, _waited, reason = hs.wait_acquire(
            30, poll_seconds=0.01, slots_dir=slots_dir, count=2, sleep=sleep
        )
    assert slot is not None and reason == "acquired_after_wait"
    try:
        return seen[0], hs.status(slots_dir)
    finally:
        _release_all(slot)


def test_status_lists_a_benchmark_still_waiting_as_a_waiter(tmp_path: Path) -> None:
    waiting, _held = _status_mid_wait_and_once_held(tmp_path)
    assert waiting["ok"] is True
    assert [row["priority"] for row in waiting["waiters"]] == [hs.BENCHMARK]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/host_heavy_slots.py:1106-1119 status() reads kind 'wait' "
        "as a queued waiter, but a running benchmark keeps its wait ticket (lines 858-861, "
        "NF-2026-03041) so hub_resource_queue.py:199 lists it as a waiter beside its slots"
    ),
)
def test_status_does_not_list_a_running_benchmark_as_a_waiter(tmp_path: Path) -> None:
    _waiting, held = _status_mid_wait_and_once_held(tmp_path)
    assert held["ok"] is True
    assert len(held["holders"]) == 2
    assert held["waiters"] == []


# --- 3. benchmark waiters are not served oldest first --------------------------------


def _benchmark_acquire_behind(
    slots_dir: Path, older_class: str
) -> tuple[Any, str]:
    older = hs._open_ticket(
        slots_dir, "wait", older_class, 2, started_ns=time.time_ns() - _OLD_NS
    )
    assert older is not None
    try:
        with hs.slot_priority(hs.BENCHMARK):
            slot, _waited, reason = hs.wait_acquire(0, slots_dir=slots_dir, count=2)
    finally:
        older.close()
    return slot, reason


def test_a_benchmark_goes_ahead_of_an_older_service_class_waiter(tmp_path: Path) -> None:
    slot, reason = _benchmark_acquire_behind(tmp_path, hs.FINALIZATION)
    try:
        assert slot is not None and reason == "acquired"
    finally:
        _release_all(slot)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/host_heavy_slots.py:844 benchmark waiters are ordered by "
        "whichever polls the free gate lock first, not by ticket age, so a benchmark that "
        "queued minutes earlier is passed by a later one (process_launcher.py:965 cards)"
    ),
)
def test_a_benchmark_does_not_pass_an_older_benchmark_waiter(tmp_path: Path) -> None:
    slot, reason = _benchmark_acquire_behind(tmp_path, hs.BENCHMARK)
    try:
        assert slot is None and reason == "wait_timeout"
    finally:
        _release_all(slot)


# --- 4. branch: an explicit slots dir needs no home directory ------------------------


def test_wait_acquire_with_an_explicit_dir_ignores_an_unresolvable_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raiser(_cls: object) -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", classmethod(raiser))
    slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
    try:
        assert slot is not None and reason == "acquired"
    finally:
        _release_all(slot)


# --- 5. light-command rules ------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "python -X utf8 -m ruff check src",
        "python -u -m ruff check src",
        "python3.12 -m ruff check src",
        '"python" -m "ruff" check src',
        "python.exe -m ruff check .",
        "PYTHON -m ruff check .",
        "python -m ruff check . && cd sub; ruff format --check .",
        "cd sub; ruff check .",
    ],
)
def test_ruff_forms_are_light(command: str) -> None:
    assert hs.is_light_command(command)


@pytest.mark.parametrize(
    "command",
    [
        "python scripts/tool.py -m ruff",
        "python -m pytest -m ruff",
        'python -c "pass" -m ruff',
        "python -m ruffx check .",
        "ruff check . & pytest -q",
        "ruff check . | pytest -q",
        "git diff --check; pytest -q",
        "echo hi",
    ],
)
def test_heavy_forms_are_not_taken_for_light(command: str) -> None:
    assert not hs.is_light_command(command)
    assert hs.batch_needs_slot(["ruff check .", command])


# --- 6. counted cost of waiting ---------------------------------------------------------


def test_one_poll_probes_every_live_waiter_ticket_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Characterization: ``_waiters_ahead`` and ``_benchmark_active`` each probe them all."""

    holders = [hs.try_acquire(tmp_path, 2) for _ in range(2)]
    waiters = [
        hs._open_ticket(
            tmp_path, "wait", hs.FINALIZATION, 2, started_ns=time.time_ns() - _OLD_NS, epoch_ns=i
        )
        for i in (1, 2)
    ]
    opened: list[str] = []
    real_open = platform_io.open_lock_file

    def counting_open(path: Path) -> int:
        if str(path).endswith(hs.TICKET_SUFFIX):
            opened.append(path.name)
        return real_open(path)

    monkeypatch.setattr(platform_io, "open_lock_file", counting_open)
    try:
        slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=2)
    finally:
        for waiter in waiters:
            assert waiter is not None
            waiter.close()
        _release_all(*holders)
    assert slot is None and reason == "wait_timeout"
    assert len(opened) <= 2 * len(waiters)  # measured today: exactly 2 * len(waiters)
    assert sorted(set(opened)) == sorted(w.info.name for w in waiters if w is not None)


def test_a_waiter_that_cannot_be_head_still_samples_cpu_every_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Characterization: elastic admission is the head's alone, yet every poll samples."""

    monkeypatch.undo()  # drop the autouse stubs; this test needs the real _cpu_busy
    monkeypatch.setattr(hs, "slot_count", lambda *_a, **_k: 1)
    now = [1000.0]
    monkeypatch.setattr(
        hs,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0], time=time.time, time_ns=time.time_ns, sleep=time.sleep
        ),
    )
    samples: list[int] = []

    def cpu_times() -> tuple[int, int]:
        samples.append(1)
        return (len(samples), 100 * len(samples))

    monkeypatch.setattr(platform_io, "system_cpu_times", cpu_times)
    sleeps: list[float] = []

    def sleep(_seconds: float) -> None:
        sleeps.append(_seconds)
        now[0] += hs.ELASTIC_WINDOW_SECONDS

    holder = hs.try_acquire(tmp_path, 1)
    older = hs._open_ticket(
        tmp_path, "wait", hs.FINALIZATION, 1, started_ns=time.time_ns() - _OLD_NS, epoch_ns=1
    )
    assert holder is not None and older is not None
    try:
        slot, _waited, reason = hs.wait_acquire(
            45.0, poll_seconds=10.0, slots_dir=tmp_path, count=1, sleep=sleep, clock=lambda: now[0]
        )
    finally:
        older.close()
        _release_all(holder)
    assert slot is None and reason == "wait_timeout"
    assert len(samples) <= len(sleeps) + 1  # measured today: one sample per poll, none usable


def test_an_out_of_range_cpu_sample_is_remeasured_with_a_full_sleep_every_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Characterization: an unmeasured run sample is never kept, so each call sleeps again."""

    monkeypatch.setattr(hs, "_RUN_BUSY", [])
    readings = iter([(0, 100), (500, 200), (0, 100), (500, 200)])
    monkeypatch.setattr(platform_io, "system_cpu_times", lambda: next(readings))
    sleeps: list[float] = []
    assert hs.run_cpu_busy(sleeps.append) is None
    assert hs.run_cpu_busy(sleeps.append) is None
    assert sleeps == [hs.ELASTIC_RUN_SAMPLE_SECONDS] * 2


# --- 7. branches no existing test covers ----------------------------------------------


def test_an_unlocked_ticket_past_the_grace_is_removed_whatever_its_stamp(tmp_path: Path) -> None:
    folder = tmp_path / hs.TICKETS_DIRNAME
    folder.mkdir()
    for shift in (-_OLD_NS, _OLD_NS):  # a stale one, and one stamped by a clock since stepped back
        name = hs._ticket_name("wait", hs.ACCEPT, 1, time.time_ns() + shift, os.getpid(), "aa", 1, 1)
        (folder / name).write_bytes(b"")
    assert hs.live_tickets(tmp_path) == []
    assert list(folder.iterdir()) == []


def test_foreign_files_and_a_directory_in_a_ticket_name_hold_nobody_back(tmp_path: Path) -> None:
    folder = tmp_path / hs.TICKETS_DIRNAME
    folder.mkdir()
    (folder / "notes.txt").write_text("x")
    (folder / "wait-accept-1.ticket").write_text("")
    impostor = hs._ticket_name("wait", hs.ACCEPT, 2, time.time_ns() - _OLD_NS, 1, "bb", 1, 1)
    (folder / impostor).mkdir()
    slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
    try:
        assert slot is not None and reason == "acquired"
        reply = hs.status(tmp_path)
    finally:
        _release_all(slot)
    assert reply["ok"] is True and reply["waiters"] == []


def test_a_ticket_dir_that_is_a_file_degrades_to_first_come_and_status_names_it(
    tmp_path: Path,
) -> None:
    (tmp_path / hs.TICKETS_DIRNAME).write_text("not a directory")
    slot, _waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
    try:
        assert slot is not None and reason == "acquired"
    finally:
        _release_all(slot)
    reply = hs.status(tmp_path)
    assert reply["ok"] is False and str(reply["error"]).startswith("slots_dir_unusable:")


def test_released_gives_the_slot_back_and_queues_for_one_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hs, "slot_count", lambda *_a, **_k: 1)
    monkeypatch.setattr(hs, "default_slots_dir", lambda: tmp_path)
    with hs.hold(5):
        assert hs.try_acquire(tmp_path, 1) is None
        with hs.released(5):
            other = hs.try_acquire(tmp_path, 1)
            assert other is not None
            other.release()
        assert hs.try_acquire(tmp_path, 1) is None  # the requeue took it back
    free = hs.try_acquire(tmp_path, 1)
    assert free is not None
    free.release()


def test_a_timed_out_requeue_in_released_runs_on_unslotted_and_leaks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hs, "slot_count", lambda *_a, **_k: 1)
    monkeypatch.setattr(hs, "default_slots_dir", lambda: tmp_path)
    with hs.hold(5):
        with hs.released(0.05):
            other = hs.try_acquire(tmp_path, 1)
            assert other is not None
        assert hs.try_acquire(tmp_path, 1) is None  # still held by ``other``
    other.release()
    assert hs.live_tickets(tmp_path) == []
    free = hs.try_acquire(tmp_path, 1)
    assert free is not None
    free.release()
