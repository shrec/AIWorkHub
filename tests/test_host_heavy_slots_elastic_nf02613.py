"""Measured host load admits elastic heavy slots past the fixed floor (NF-2026-02613)."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

from aiworkhub import host_heavy_slots as hs
from aiworkhub import platform_io


@pytest.fixture
def roomy_host(monkeypatch):
    """Half the memory free and two elastic slots; CPU is passed per call."""

    monkeypatch.setattr(platform_io, "total_memory_bytes", lambda: 100)
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda: 50)
    monkeypatch.setattr(hs, "elastic_slot_count", lambda: 2)


def test_elastic_count_scales_with_capacity_past_the_fixed_floor():
    assert hs.slot_count(16) == 3 and hs.elastic_slot_count(16) == 5
    assert hs.slot_count(64) == 3 and hs.elastic_slot_count(64) == 29
    assert hs.elastic_slot_count(2) == 0


def test_low_measured_cpu_admits_one_elastic_slot_then_cools_down(tmp_path, roomy_host):
    fixed = hs.try_acquire(tmp_path, 1)
    try:
        slot = hs._try_elastic(tmp_path, 0.3)
        assert slot is not None and slot.kind == "elastic" and slot.cpu_busy == 0.3
        assert (tmp_path / "elastic-0.lock").exists()
        # A second admission inside the cooldown waits, though elastic-1 is free.
        assert hs._try_elastic(tmp_path, 0.1) is None
        stamp = tmp_path / "elastic-admit.stamp"
        old = time.time() - hs.ELASTIC_COOLDOWN_SECONDS - 1
        os.utime(stamp, (old, old))
        second = hs._try_elastic(tmp_path, 0.1)
        assert second is not None and second.index == 1
        os.utime(stamp, (old, old))
        assert hs._try_elastic(tmp_path, 0.1) is None  # both elastic slots held
        slot.release()
        second.release()
    finally:
        fixed.release()


@pytest.mark.parametrize("busy", [None, hs.ELASTIC_CPU_BUSY_MAX, 0.95])
def test_busy_or_unmeasured_cpu_admits_nothing(tmp_path, roomy_host, busy):
    assert hs._try_elastic(tmp_path, busy) is None
    assert not (tmp_path / "elastic-admit.stamp").exists()


@pytest.mark.parametrize(("total", "available"), [(100, 10), (None, 50), (100, None), (0, 0)])
def test_full_or_unmeasured_memory_admits_nothing(tmp_path, monkeypatch, total, available):
    monkeypatch.setattr(platform_io, "total_memory_bytes", lambda: total)
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda: available)
    monkeypatch.setattr(hs, "elastic_slot_count", lambda: 2)
    assert hs._try_elastic(tmp_path, 0.1) is None


def test_wait_acquire_takes_elastic_when_fixed_slots_are_full(tmp_path, roomy_host, monkeypatch):
    monkeypatch.setattr(hs, "_cpu_busy", lambda window: (0.2, window))
    fixed = hs.try_acquire(tmp_path, 1)
    try:
        slot, waited, reason = hs.wait_acquire(0, slots_dir=tmp_path, count=1)
        assert slot is not None and slot.kind == "elastic" and reason == "acquired"
        note = hs._wait_note(1, waited, slot, reason)
        assert note["slot"] == "elastic" and note["cpu_busy"] == 0.2
        slot.release()
    finally:
        fixed.release()


def test_fixed_slot_note_is_unchanged(tmp_path):
    with hs.try_acquire(tmp_path, 1) as slot:
        assert hs._wait_note(1, 1.0, slot, "acquired_after_wait") == {
            "slots": 1, "waited_seconds": 1.0, "acquired": True, "reason": "acquired_after_wait",
            "priority": "finalization",
        }


def test_cpu_window_measures_only_after_the_window(monkeypatch):
    now = [100.0]
    samples = iter([(10, 100), (85, 200)])
    monkeypatch.setattr(hs, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    monkeypatch.setattr(platform_io, "system_cpu_times", lambda: next(samples))
    busy, window = hs._cpu_busy(None)
    assert busy is None and window == [100.0, 10.0, 100.0]
    now[0] += hs.ELASTIC_WINDOW_SECONDS - 1
    assert hs._cpu_busy(window) == (None, window)  # no sample inside the window
    now[0] += 1
    busy, window = hs._cpu_busy(window)
    assert busy == pytest.approx(0.75) and window[0] == now[0]


def test_unmeasured_cpu_resets_the_window(monkeypatch):
    monkeypatch.setattr(platform_io, "system_cpu_times", lambda: None)
    assert hs._cpu_busy(None) == (None, None)


def test_live_cpu_times_are_consistent_where_measured():
    times = platform_io.system_cpu_times()
    if times is None:
        pytest.skip("host CPU times are unmeasured on this platform")
    busy, total = times
    assert 0 <= busy <= total
