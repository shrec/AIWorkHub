"""NF-2026-02617: one neighbour run widens to the cores measured idle on the host."""

from __future__ import annotations

import math

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import host_heavy_slots, parallelism, platform_io
from aiworkhub import validation_runner as vr

GIB = 1 << 30
ENV = "AIWORKHUB_XDIST_WORKER_MEMORY_BYTES"
AMPLE_MEMORY = 1 << 40
IDLE_BUSY = 0.1
LOADED_BUSY = 0.9


def _host(
    monkeypatch: pytest.MonkeyPatch,
    cores: int,
    busy: float | None,
    memory: int | None = AMPLE_MEMORY,
) -> None:
    monkeypatch.setattr(neighbours.os, "cpu_count", lambda: cores)
    monkeypatch.setattr(parallelism, "get_cpu_capacity", lambda: cores)
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda *a, **k: memory)
    monkeypatch.setattr(host_heavy_slots, "run_cpu_busy", lambda *a, **k: busy)
    monkeypatch.delenv(ENV, raising=False)


def _files(count: int) -> list[str]:
    return [f"tests/test_n{index:03d}.py" for index in range(count)]


# --- (a) idle host: wider than the fixed slot budget, never every core ---------------------


def test_idle_sixteen_core_host_widens_past_per_run_cores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _host(monkeypatch, 16, IDLE_BUSY)
    tests = _files(20)
    width = neighbours.neighbour_width(tests)
    assert host_heavy_slots.per_run_cores(16) < width < 16
    # floor(16 * 0.9) = 14 idle cores, less ceil(16 * 0.25) = 4 of headroom.
    assert width == host_heavy_slots.elastic_run_cores(16, busy=IDLE_BUSY) == 10
    assert f" -n {width} " in neighbours.neighbour_command(tests)


@pytest.mark.parametrize("cores", [8, 16, 32, 64])
def test_fully_idle_host_still_keeps_headroom(cores: int) -> None:
    headroom = math.ceil(cores * vr.XDIST_HEADROOM_FRACTION)
    assert host_heavy_slots.elastic_run_cores(cores, busy=0.0) == cores - headroom
    assert host_heavy_slots.elastic_run_cores(cores, busy=0.0) < cores


# --- (b) busy host and (c) unmeasured host: today's per_run_cores -----------------------------


@pytest.mark.parametrize("busy", [LOADED_BUSY, None])
@pytest.mark.parametrize("cores", [4, 8, 16, 32])
def test_busy_or_unmeasured_host_keeps_per_run_cores(
    monkeypatch: pytest.MonkeyPatch, cores: int, busy: float | None
) -> None:
    _host(monkeypatch, cores, busy)
    fixed = host_heavy_slots.per_run_cores(cores)
    assert host_heavy_slots.elastic_run_cores(cores) == fixed
    assert neighbours.neighbour_width(_files(200)) == min(fixed, vr.bounded_xdist_workers())


@pytest.mark.parametrize("busy", [float("nan"), -0.1, 1.5])
def test_out_of_range_busy_fails_closed(busy: float) -> None:
    assert host_heavy_slots.elastic_run_cores(16, busy=busy) == host_heavy_slots.per_run_cores(16)


def test_unreadable_cpu_times_are_unmeasured_without_sleeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_heavy_slots, "_RUN_BUSY", [])
    monkeypatch.setattr(platform_io, "system_cpu_times", lambda *a, **k: None)
    slept: list[float] = []
    assert host_heavy_slots.run_cpu_busy(sleep=slept.append) is None
    assert slept == []
    assert host_heavy_slots._RUN_BUSY == []


def test_run_cpu_busy_measures_one_window_and_reuses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_heavy_slots, "_RUN_BUSY", [])
    samples = iter([(100, 1000), (110, 1100)])
    monkeypatch.setattr(platform_io, "system_cpu_times", lambda *a, **k: next(samples))
    slept: list[float] = []
    assert host_heavy_slots.run_cpu_busy(sleep=slept.append) == pytest.approx(0.1)
    assert slept == [host_heavy_slots.ELASTIC_RUN_SAMPLE_SECONDS]
    # Within the TTL the measured value is reused: no third sample, no second sleep.
    assert host_heavy_slots.run_cpu_busy(sleep=slept.append) == pytest.approx(0.1)
    assert len(slept) == 1


def test_a_second_unreadable_sample_is_unmeasured_and_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_heavy_slots, "_RUN_BUSY", [])
    samples = iter([(100, 1000), None])
    monkeypatch.setattr(platform_io, "system_cpu_times", lambda *a, **k: next(samples))
    assert host_heavy_slots.run_cpu_busy(sleep=lambda _s: None) is None
    assert host_heavy_slots._RUN_BUSY == []


# --- (d) never above distinct files or bounded_xdist_workers ---------------------------------


@pytest.mark.parametrize("memory", [AMPLE_MEMORY, 6 * GIB, None])
@pytest.mark.parametrize("busy", [0.0, IDLE_BUSY, 0.5, LOADED_BUSY, None])
@pytest.mark.parametrize("files", [1, 3, 20, 200])
@pytest.mark.parametrize("cores", [2, 8, 16, 64])
def test_width_never_exceeds_files_or_bounded_xdist_workers(
    monkeypatch: pytest.MonkeyPatch,
    cores: int,
    files: int,
    busy: float | None,
    memory: int | None,
) -> None:
    _host(monkeypatch, cores, busy, memory)
    width = neighbours.neighbour_width(_files(files))
    bound = vr.bounded_xdist_workers()
    assert 1 <= width <= files
    assert width <= bound
    # Never narrower than the fixed width it replaces.
    assert width >= min(files, bound, host_heavy_slots.per_run_cores(cores))


def test_low_memory_caps_an_idle_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # 6 GiB free leaves 4.5 GiB = 3 workers, below even the fixed 4-core budget.
    _host(monkeypatch, 16, IDLE_BUSY, 6 * GIB)
    assert neighbours.neighbour_width(_files(20)) == 3


def test_few_files_never_sample_host_cpu(monkeypatch: pytest.MonkeyPatch) -> None:
    _host(monkeypatch, 16, IDLE_BUSY)

    def refuse(*_a: object, **_k: object) -> float:
        raise AssertionError("sampled host CPU for a run the file count already caps")

    monkeypatch.setattr(host_heavy_slots, "run_cpu_busy", refuse)
    assert neighbours.neighbour_width(_files(3)) == 3


def test_width_changes_only_the_n_token(monkeypatch: pytest.MonkeyPatch) -> None:
    tests = _files(20)
    _host(monkeypatch, 16, IDLE_BUSY)
    idle = neighbours.neighbour_command(tests)
    _host(monkeypatch, 16, LOADED_BUSY)
    loaded = neighbours.neighbour_command(tests)
    assert idle != loaded
    assert idle.replace(" -n 10 ", " -n 4 ", 1) == loaded
