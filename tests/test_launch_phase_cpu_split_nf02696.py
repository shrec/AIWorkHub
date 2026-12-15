"""NF-2026-02696: launch phase timings also record the launching thread's CPU.

Wall time alone cannot tell a phase that waited (GIL, lock, IO, child process)
from one that computed.  Both module clocks are substituted by counting clocks,
so every figure below is an exact tick count, never real time.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import launch_phase_timing  # noqa: E402

PHASES = launch_phase_timing.PRE_CLAIM_PHASES


class _Clock:
    """Counting clock: advances only when the test ticks it."""

    def __init__(self) -> None:
        self.ticks = 0.0

    def __call__(self) -> float:
        return self.ticks

    def tick(self, units: float = 1) -> None:
        self.ticks += units


@pytest.fixture
def clocks(monkeypatch: pytest.MonkeyPatch) -> tuple[_Clock, _Clock]:
    wall, cpu = _Clock(), _Clock()
    monkeypatch.setattr(launch_phase_timing, "CLOCK", wall)
    monkeypatch.setattr(launch_phase_timing, "CPU_CLOCK", cpu)
    return wall, cpu


def test_cpu_clock_defaults_to_thread_time() -> None:
    import time

    assert launch_phase_timing.CPU_CLOCK is time.thread_time
    assert launch_phase_timing.CLOCK is time.monotonic


def test_each_phase_reports_wall_and_cpu_and_unreached_phases_are_none(
    clocks: tuple[_Clock, _Clock],
) -> None:
    wall, cpu = clocks

    with launch_phase_timing.recording("T1") as recorder:
        wall.tick(5)
        cpu.tick(1)
        launch_phase_timing.lap("card_read")
        wall.tick(2)
        cpu.tick(2)
        launch_phase_timing.lap("project_context")
        report = recorder.snapshot()

    assert list(report["thread_cpu_seconds"]) == list(PHASES)
    assert report["phases"]["card_read"] == 5
    assert report["phases"]["project_context"] == 2
    assert report["thread_cpu_seconds"]["card_read"] == 1
    assert report["thread_cpu_seconds"]["project_context"] == 2
    for name in PHASES:
        if name not in {"card_read", "project_context"}:
            assert report["phases"][name] is None
            assert report["thread_cpu_seconds"][name] is None
    assert report["thread_cpu_total_seconds"] == 3
    assert report["total_seconds"] == 7


def test_cpu_total_runs_to_the_snapshot_before_claim_and_to_the_claim_mark_after(
    clocks: tuple[_Clock, _Clock],
) -> None:
    wall, cpu = clocks

    with launch_phase_timing.recording("T1") as recorder:
        wall.tick(5)
        cpu.tick(1)
        launch_phase_timing.lap("card_read")
        # CPU no mark claimed yet still counts toward the total at snapshot time.
        cpu.tick(4)
        before_claim = recorder.snapshot()
        wall.tick(3)
        cpu.tick(2)
        launch_phase_timing.mark_claim()
        frozen = recorder.snapshot()
        wall.tick(100)
        cpu.tick(100)
        later = recorder.snapshot()

    assert before_claim["claim_reached"] is False
    assert before_claim["thread_cpu_total_seconds"] == 5
    assert before_claim["thread_cpu_seconds"]["card_read"] == 1
    # The claim mark closes the last stretch: 4 + 2 CPU ticks land in it.
    assert frozen["claim_reached"] is True
    assert frozen["thread_cpu_seconds"]["adapter_plan_and_claim"] == 6
    assert frozen["thread_cpu_total_seconds"] == 7
    assert frozen["phases"]["adapter_plan_and_claim"] == 3
    # Frozen at the claim: later clock movement changes nothing.
    assert later is frozen


def test_a_waiting_phase_is_told_apart_from_a_computing_one(
    clocks: tuple[_Clock, _Clock],
) -> None:
    wall, cpu = clocks

    with launch_phase_timing.recording("T1") as recorder:
        wall.tick(50)  # waited: wall advanced, the thread's CPU did not
        launch_phase_timing.lap("collision_guard")
        wall.tick(4)
        cpu.tick(4)  # computed: both advanced together
        launch_phase_timing.lap("card_read")
        report = recorder.snapshot()

    assert report["phases"]["collision_guard"] == 50
    assert report["thread_cpu_seconds"]["collision_guard"] == 0
    assert report["phases"]["card_read"] == report["thread_cpu_seconds"]["card_read"] == 4


def test_a_phase_lapped_twice_accumulates_cpu_and_a_backward_cpu_clock_is_clamped(
    clocks: tuple[_Clock, _Clock],
) -> None:
    wall, cpu = clocks

    with launch_phase_timing.recording("T1") as recorder:
        wall.tick(1)
        cpu.tick(1)
        launch_phase_timing.lap("card_read")
        wall.tick(1)
        cpu.tick(2)
        launch_phase_timing.lap("card_read")
        wall.tick(1)
        cpu.tick(-2)
        launch_phase_timing.lap("repo_policy")
        report = recorder.snapshot()

    assert report["thread_cpu_seconds"]["card_read"] == 3
    assert report["thread_cpu_seconds"]["repo_policy"] == 0
    assert report["thread_cpu_total_seconds"] >= 0


def test_existing_report_keys_are_unchanged_and_the_cpu_keys_are_appended(
    clocks: tuple[_Clock, _Clock],
) -> None:
    wall, cpu = clocks

    with launch_phase_timing.recording("T1") as recorder:
        wall.tick(2)
        cpu.tick(1)
        launch_phase_timing.lap("card_read")
        report = recorder.snapshot()

    assert list(report) == [
        "schema_id",
        "clock",
        "unit",
        "claim_reached",
        "phases",
        "unattributed_seconds",
        "total_seconds",
        "dominant_phase",
        "collision_guard_cache",
        "thread_cpu_seconds",
        "thread_cpu_total_seconds",
    ]
    assert report["schema_id"] == "aiworkhub.launch_phase_timings.v1"
    assert report["clock"] == "monotonic"
    assert report["unit"] == "seconds"
    assert report["phases"]["card_read"] == 2
    assert report["dominant_phase"] == "card_read"
    assert report["total_seconds"] == 2
