"""NF-2026-03022: the exclusive ``benchmark`` host-slot class."""

from __future__ import annotations

import contextvars
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aiworkhub import host_heavy_slots as hs

SLOTS = 2


@pytest.fixture(autouse=True)
def _fixed_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hs, "slot_count", lambda *_a, **_k: SLOTS)
    monkeypatch.setattr(hs, "elastic_slot_count", lambda *_a, **_k: 0)
    monkeypatch.setattr(hs, "SHORT_BATCH_EXTRA_SLOTS", 0)


def _plain(tmp_path: Path, wait: float = 0.0):
    return hs.wait_acquire(wait, slots_dir=tmp_path, count=SLOTS, poll_seconds=0.01)


def _benchmark(tmp_path: Path, wait: float = 0.0, **kwargs):
    with hs.slot_priority(hs.BENCHMARK):
        return hs.wait_acquire(
            wait, slots_dir=tmp_path, count=SLOTS, poll_seconds=0.01, **kwargs
        )


def test_benchmark_is_a_known_class_and_not_a_service_class() -> None:
    assert hs.BENCHMARK not in hs.PRIORITY_CLASSES
    with hs.slot_priority(hs.BENCHMARK) as effective:
        assert effective == hs.BENCHMARK
    with pytest.raises(ValueError, match="host_slot_priority_unknown"):
        with hs.slot_priority("nonsense"):
            pass


def test_benchmark_takes_every_slot_exclusively(tmp_path: Path) -> None:
    slot, _waited, reason = _benchmark(tmp_path)
    assert slot is not None and reason == "acquired"
    assert hs.try_acquire(tmp_path, SLOTS) is None
    other, _waited, other_reason = _plain(tmp_path)
    assert other is None and other_reason == "wait_timeout"
    slot.release()
    slot.release()  # idempotent
    freed = hs.try_acquire(tmp_path, SLOTS)
    assert freed is not None
    freed.release()


def test_benchmark_waits_for_running_holder_and_blocks_new_runs(tmp_path: Path) -> None:
    holder = hs.try_acquire(tmp_path, SLOTS)
    assert holder is not None
    seen: list[str] = []

    def sleep(_seconds: float) -> None:
        if not seen:
            # Slot 1 is free, yet no other heavy run may start while a benchmark waits.
            # A fresh context: the benchmark's own class must not leak into the rival.
            other, _waited, reason = contextvars.Context().run(_plain, tmp_path)
            assert other is None
            seen.append(reason)
            holder.release()

    slot, _waited, reason = _benchmark(tmp_path, wait=30.0, sleep=sleep)
    assert seen == ["wait_timeout"]
    assert slot is not None and reason == "acquired_after_wait"
    slot.release()


def test_benchmark_timeout_releases_everything(tmp_path: Path) -> None:
    holder = hs.try_acquire(tmp_path, SLOTS)
    assert holder is not None
    slot, _waited, reason = _benchmark(tmp_path)
    assert slot is None and reason == "wait_timeout"
    holder.release()
    free = _plain(tmp_path)[0]
    assert free is not None
    free.release()


def test_live_benchmark_ticket_stops_other_runs_until_closed(tmp_path: Path) -> None:
    ticket = hs._open_ticket(tmp_path, "wait", hs.BENCHMARK, SLOTS)
    assert ticket is not None
    assert hs._benchmark_active(tmp_path)
    other, _waited, reason = _plain(tmp_path)
    assert other is None and reason == "wait_timeout"
    ticket.close()
    assert not hs._benchmark_active(tmp_path)
    other, _waited, _reason = _plain(tmp_path)
    assert other is not None
    other.release()


def test_second_benchmark_serializes_behind_the_first(tmp_path: Path) -> None:
    first = _benchmark(tmp_path)[0]
    assert first is not None
    second, _waited, reason = _benchmark(tmp_path)
    assert second is None and reason == "wait_timeout"
    first.release()
    second, _waited, _reason = _benchmark(tmp_path)
    assert second is not None
    second.release()


def test_cards_without_a_resource_class_share_slots_as_before(tmp_path: Path) -> None:
    assert not hs._benchmark_active(tmp_path)
    first, _waited, reason = _plain(tmp_path)
    second, _waited, _reason = _plain(tmp_path)
    assert first is not None and second is not None and reason == "acquired"
    assert _plain(tmp_path)[0] is None  # full: only the fixed slots, no benchmark effect
    first.release()
    second.release()


_CHILD = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from aiworkhub import host_heavy_slots as hs
hs.slot_count = lambda *a, **k: 2
hs.elastic_slot_count = lambda *a, **k: 0
hs.SHORT_BATCH_EXTRA_SLOTS = 0
slots = Path(sys.argv[2])
with hs.slot_priority(hs.BENCHMARK):
    slot, _w, reason = hs.wait_acquire(10, slots_dir=slots, count=2)
assert slot is not None, reason
Path(sys.argv[3]).write_text("ready")
time.sleep(600)
"""


def test_crashed_benchmark_holder_frees_the_slots(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    marker = tmp_path / "ready"
    src_root = str(Path(hs.__file__).resolve().parent.parent)
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD, src_root, str(slots), str(marker)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while not marker.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "benchmark child did not take the slots"
        assert hs.try_acquire(slots, SLOTS) is None
        child.kill()
        child.wait(timeout=30)
        slot, _waited, _reason = hs.wait_acquire(
            30.0, slots_dir=slots, count=SLOTS, poll_seconds=0.05
        )
        assert slot is not None
        slot.release()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)
