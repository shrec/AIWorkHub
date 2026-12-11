"""NF-2026-02489: the neighbour xdist width is one heavy slot's core budget."""

from __future__ import annotations

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import host_heavy_slots, parallelism, platform_io

ENV = "AIWORKHUB_XDIST_WORKER_MEMORY_BYTES"
AMPLE_MEMORY = 1 << 40


def _host(monkeypatch: pytest.MonkeyPatch, cores: int, memory: int | None = AMPLE_MEMORY) -> None:
    monkeypatch.setattr(neighbours.os, "cpu_count", lambda: cores)
    monkeypatch.setattr(parallelism, "get_cpu_capacity", lambda: cores)
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda *a, **k: memory)
    # NF-2026-02617: a loaded host (90% CPU busy) keeps the fixed per-run budget.
    monkeypatch.setattr(host_heavy_slots, "run_cpu_busy", lambda *a, **k: LOADED_BUSY)
    monkeypatch.delenv(ENV, raising=False)


LOADED_BUSY = 0.9


def _files(count: int) -> list[str]:
    return [f"tests/test_n{index:03d}.py" for index in range(count)]


def test_sixteen_cores_loaded_host_falls_back_to_the_per_run_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _host(monkeypatch, 16)
    tests = _files(20)
    assert neighbours.neighbour_width(tests) == host_heavy_slots.per_run_cores(16) == 4
    assert host_heavy_slots.elastic_run_cores(16) == 4
    assert " -n 4 " in neighbours.neighbour_command(tests)


@pytest.mark.parametrize("cores", [8, 16, 32, 64])
def test_concurrent_slotted_runs_leave_one_run_of_headroom(
    monkeypatch: pytest.MonkeyPatch, cores: int
) -> None:
    _host(monkeypatch, cores)
    width = neighbours.neighbour_width(_files(200))
    assert width == host_heavy_slots.per_run_cores(cores)
    assert host_heavy_slots.slot_count(cores) * width <= cores - host_heavy_slots.per_run_cores(
        cores
    )


def test_slot_count_and_per_run_cores_are_unchanged() -> None:
    capacities = (2, 4, 8, 16, 32)
    assert tuple(host_heavy_slots.slot_count(c) for c in capacities) == (1, 1, 3, 3, 3)
    assert tuple(host_heavy_slots.per_run_cores(c) for c in capacities) == (2, 2, 2, 4, 8)


def test_per_run_cores_defaults_to_the_cpu_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parallelism, "get_cpu_capacity", lambda: 16)
    assert host_heavy_slots.per_run_cores() == 4
    assert host_heavy_slots.slot_count() == 3


def test_memory_bound_still_wins_when_lower(monkeypatch: pytest.MonkeyPatch) -> None:
    # 6 GiB free leaves 4.5 GiB = 3 workers, below the 4-core slot budget.
    _host(monkeypatch, 16, 6 * (1 << 30))
    assert neighbours.neighbour_width(_files(20)) == 3


@pytest.mark.parametrize("cores", [1, 2, 4, 16, 64])
@pytest.mark.parametrize("files", [1, 2, 3, 20])
def test_width_is_between_one_and_the_distinct_file_count(
    monkeypatch: pytest.MonkeyPatch, cores: int, files: int
) -> None:
    _host(monkeypatch, cores)
    width = neighbours.neighbour_width(_files(files))
    assert 1 <= width <= files


def test_width_is_one_for_no_files(monkeypatch: pytest.MonkeyPatch) -> None:
    _host(monkeypatch, 16)
    assert neighbours.neighbour_width([]) == 1
