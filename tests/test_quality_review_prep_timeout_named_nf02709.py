"""NF-2026-02709: reviewer preparation timeouts name their site and the phase.

Three sites used to return the same bare ``quality_review_preparation_timeout``.
Each now carries its own suffix plus elapsed time, the build's last progress
phase, the active builder count and whether the build is still running.  The
waiter and owner waits are progress-gated: a build that keeps reporting phases
outlives the old fixed wait, a silent one still times out after the stall
window, and one hard cap bounds both.  Injected clocks drive the deadline
arithmetic; the threaded tests use events and sub-second windows only.
"""

from __future__ import annotations

import threading
import time

from aiworkhub import process_launcher
from aiworkhub import process_launcher_ext as prep_ext

PREFIX = "quality_review_preparation_timeout"


def _bare_process_manager(monkeypatch):
    manager = process_launcher.ProcessManager.__new__(process_launcher.ProcessManager)
    manager._quality_review_prepared = {}
    manager._quality_review_flights = {}
    monkeypatch.setattr(
        process_launcher.ProcessManager, "_QUALITY_REVIEW_PREP_ACTIVE_BUILDERS", 0
    )
    return manager


def _wait_for_idle(manager) -> None:
    with manager._QUALITY_REVIEW_PREP_CAPACITY:
        assert manager._QUALITY_REVIEW_PREP_CAPACITY.wait_for(
            lambda: manager._QUALITY_REVIEW_PREP_ACTIVE_BUILDERS == 0, timeout=5
        )


class _InjectedClock:
    """A monotonic clock that only moves when the flight's wait is entered."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _ClockedCondition:
    """Condition stand-in: ``wait`` advances the injected clock, no real sleep."""

    def __init__(self, clock: _InjectedClock, on_wait=None) -> None:
        self.clock = clock
        self.on_wait = on_wait
        self.waits: list[float] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None

    def wait(self, timeout: float) -> bool:
        assert timeout > 0
        self.waits.append(timeout)
        self.clock.now += timeout
        if self.on_wait is not None:
            self.on_wait(self.clock.now)
        return False


def _clocked_flight(clock: _InjectedClock, on_wait=None):
    flight = process_launcher._QualityReviewPrepFlight()
    flight.condition = _ClockedCondition(clock, on_wait)
    return flight


def test_hard_cap_is_a_configurable_class_constant_defaulting_to_1800() -> None:
    assert process_launcher.ProcessManager._QUALITY_REVIEW_PREP_HARD_CAP_SECONDS == 1800.0


def test_progressing_flight_outlives_stall_window_until_hard_cap(monkeypatch) -> None:
    manager = _bare_process_manager(monkeypatch)
    clock = _InjectedClock()
    flight = None

    def tick(now: float) -> None:
        flight.last_phase = "scope_audits_started"
        flight.last_progress_at = now

    flight = _clocked_flight(clock, tick)
    stall = manager._QUALITY_REVIEW_PREP_WAIT_SECONDS
    reply = prep_ext._await_prep_flight(
        manager,
        flight,
        "waiter_wait",
        call_started=0.0,
        stall_window_seconds=stall,
        clock=clock,
    )
    hard_cap = manager._QUALITY_REVIEW_PREP_HARD_CAP_SECONDS
    assert reply["error"] == f"{PREFIX}:waiter_wait"
    # Progress kept extending the deadline past the old fixed wait ...
    assert reply["elapsed_seconds"] > stall
    # ... but never beyond the single hard cap.
    assert reply["elapsed_seconds"] == hard_cap
    assert reply["hard_cap_seconds"] == hard_cap
    assert reply["stall_window_seconds"] == stall
    assert reply["last_progress_phase"] == "scope_audits_started"
    assert reply["last_progress_age_seconds"] == 0.0
    assert reply["build_still_running"] is True
    assert sum(flight.condition.waits) == hard_cap


def test_silent_flight_times_out_after_stall_window(monkeypatch) -> None:
    manager = _bare_process_manager(monkeypatch)
    clock = _InjectedClock()
    clock.now = 50.0
    flight = _clocked_flight(clock)
    flight.last_phase = "target_hashes_verified"
    flight.last_progress_at = 10.0
    stall = manager._QUALITY_REVIEW_PREP_OWNER_SECONDS
    reply = prep_ext._await_prep_flight(
        manager,
        flight,
        "owner_build",
        call_started=50.0,
        stall_window_seconds=stall,
        clock=clock,
    )
    assert reply["error"] == f"{PREFIX}:owner_build"
    assert reply["site"] == "owner_build"
    # The window runs from the later of the call start and the last tick.
    assert reply["elapsed_seconds"] == stall
    assert reply["last_progress_phase"] == "target_hashes_verified"
    assert reply["last_progress_age_seconds"] == 50.0 + stall - 10.0
    assert reply["build_still_running"] is True
    assert flight.condition.waits == [stall]


def test_done_flight_returns_its_result_without_waiting(monkeypatch) -> None:
    manager = _bare_process_manager(monkeypatch)
    clock = _InjectedClock()
    flight = _clocked_flight(clock)
    flight.done = True
    flight.result = {"ok": True, "prepared": {"packet": "x"}}
    reply = prep_ext._await_prep_flight(
        manager,
        flight,
        "waiter_wait",
        call_started=0.0,
        stall_window_seconds=1.0,
        clock=clock,
    )
    assert reply == {"ok": True, "prepared": {"packet": "x"}}
    assert flight.condition.waits == []


def test_each_site_names_itself_and_retry_hits_cache(monkeypatch) -> None:
    manager = _bare_process_manager(monkeypatch)
    monkeypatch.setattr(manager, "_QUALITY_REVIEW_PREP_MAX", 1)
    monkeypatch.setattr(manager, "_QUALITY_REVIEW_PREP_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(manager, "_QUALITY_REVIEW_PREP_OWNER_SECONDS", 0.1)
    release = threading.Event()
    calls = 0

    def silent_build(request_id, task_id, progress=None):
        nonlocal calls
        calls += 1
        progress("packet_build_started")
        progress("target_events_loaded")
        release.wait(timeout=5)
        progress("packet_built")
        return {"ok": True, "prepared": {"packet": request_id}}

    manager._build_quality_review_packet = silent_build
    try:
        owner = manager._prepared_quality_review("request-a", "task-a")
        capacity = manager._prepared_quality_review("request-b", "task-b")
        waiter = manager._prepared_quality_review("request-a", "task-a")
    finally:
        release.set()

    assert owner["ok"] is False
    assert owner["error"] == f"{PREFIX}:owner_build"
    assert owner["site"] == "owner_build"
    assert owner["elapsed_seconds"] >= 0.1
    assert owner["last_progress_phase"] == "target_events_loaded"
    assert owner["active_builders"] == 1
    assert owner["build_still_running"] is True
    assert owner["stall_window_seconds"] == 0.1
    assert owner["hard_cap_seconds"] == 1800.0
    assert "packet_build_started" in owner["phase_seconds"]

    assert capacity["error"] == f"{PREFIX}:capacity_wait"
    assert capacity["site"] == "capacity_wait"
    assert capacity["elapsed_seconds"] >= 0.1
    assert capacity["last_progress_phase"] is None
    assert capacity["active_builders"] == 1
    assert capacity["build_still_running"] is False
    assert capacity["hard_cap_seconds"] == 0.1

    assert waiter["error"] == f"{PREFIX}:waiter_wait"
    assert waiter["site"] == "waiter_wait"
    assert waiter["elapsed_seconds"] >= 0.1
    assert waiter["last_progress_phase"] == "target_events_loaded"
    assert waiter["active_builders"] == 1
    assert waiter["build_still_running"] is True

    for reply in (owner, capacity, waiter):
        assert reply["error"].startswith(PREFIX)

    _wait_for_idle(manager)
    cached = manager._prepared_quality_review("request-a", "task-a")
    assert cached["ok"] is True
    assert cached["prepared"]["packet"] == "request-a"
    assert set(cached["prepared"]["phase_seconds"]) == {
        "packet_build_started",
        "target_events_loaded",
        "packet_built",
    }
    assert all(seconds >= 0 for seconds in cached["prepared"]["phase_seconds"].values())
    assert calls == 1


def test_progressing_build_is_not_timed_out_by_fixed_wait(monkeypatch) -> None:
    manager = _bare_process_manager(monkeypatch)
    # A 2.0 s stall window against 0.05 s ticks survives a 40x scheduling
    # slowdown on a loaded host (0.4 s timed out under accept-time load);
    # 50 ticks still outlive it, so the fixed-wait regression stays proven.
    monkeypatch.setattr(manager, "_QUALITY_REVIEW_PREP_WAIT_SECONDS", 2.0)
    monkeypatch.setattr(manager, "_QUALITY_REVIEW_PREP_OWNER_SECONDS", 2.0)
    started = threading.Event()
    pace = threading.Event()  # never set: each wait is a bounded 0.05 s pause

    def progressing_build(request_id, task_id, progress=None):
        progress("packet_build_started")
        started.set()
        for _ in range(50):
            pace.wait(timeout=0.05)
            progress("scope_audits_started")
        progress("packet_built")
        return {"ok": True, "prepared": {"packet": "progressed"}}

    manager._build_quality_review_packet = progressing_build
    seen: list[str] = []
    waiter_results: list[dict] = []

    def waiter() -> None:
        assert started.wait(timeout=5)
        waiter_results.append(
            manager._prepared_quality_review("request-p", "task-p")
        )

    waiter_thread = threading.Thread(target=waiter)
    waiter_thread.start()
    begun = time.monotonic()
    owner = manager._prepared_quality_review("request-p", "task-p", seen.append)
    elapsed = time.monotonic() - begun
    waiter_thread.join(timeout=5)
    assert not waiter_thread.is_alive()

    assert owner["ok"] is True, owner
    assert elapsed > manager._QUALITY_REVIEW_PREP_OWNER_SECONDS
    assert owner["prepared"]["packet"] == "progressed"
    phase_seconds = owner["prepared"]["phase_seconds"]
    assert set(phase_seconds) == {
        "packet_build_started",
        "scope_audits_started",
        "packet_built",
    }
    # Repeated ticks of one phase accumulate into that phase's seconds.
    assert phase_seconds["scope_audits_started"] > 0.4
    # The caller's own progress callback still sees every phase, in order.
    assert seen[0] == "packet_build_started"
    assert seen[-1] == "packet_built"
    assert seen.count("scope_audits_started") == 50
    assert waiter_results and waiter_results[0]["ok"] is True, waiter_results
    assert waiter_results[0]["prepared"] is owner["prepared"]
    _wait_for_idle(manager)
