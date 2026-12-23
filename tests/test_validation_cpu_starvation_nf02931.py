"""NF-2026-02931: a BELOW_NORMAL validation row starved by an external CPU job.

An external NORMAL-priority CPU job starved the BELOW_NORMAL validation lane
about 57x: rows took 50+ minutes and wall-clock tests failed spuriously.  The
stall watchdog now also measures starvation -- the row's process-tree CPU time
against wall time and the host's busy fraction -- and raises that tree to
NORMAL only while starved; a failed row that stayed starved is classified as
an environment failure, never as a candidate failure and never as a pass.
Every trigger is a ratio.  Probes, clocks and priority calls are injected, so
no test depends on the host's real load.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import pytest

from aiworkhub import validation_stall as vs
from aiworkhub import worker_workspace as ww
from aiworkhub.validation_replay_policy import ENVIRONMENT_FAILURE_CLASS

BELOW_NORMAL = 0x00004000
NORMAL = 0x00000020
CHILD_PID = 4242
STARVED_SHARE = 1 / 57  # the observed starvation: about 1/57 of one core


class _Host:
    """Cumulative host CPU counters driven by the test, in core-seconds."""

    def __init__(self, cpus: int) -> None:
        self.cpus = cpus
        self.busy = 0.0
        self.total = 0.0
        self.available = True

    def advance(self, wall: float, busy_fraction: float) -> None:
        self.busy += busy_fraction * wall * self.cpus
        self.total += wall * self.cpus

    def __call__(self) -> tuple[float, float] | None:
        return (self.busy, self.total) if self.available else None


class _Row:
    """Drives a meter: each step advances wall time, tree CPU and host load."""

    def __init__(self, meter: vs.StarvationMeter, host: _Host) -> None:
        self.meter = meter
        self.host = host
        self.now = 0.0
        self.cpu = 0.0
        meter.sample(self.now, self.cpu)  # baseline sample

    def step(self, wall: float, share: float, host_busy: float) -> bool:
        self.now += wall
        self.cpu += share * wall
        self.host.advance(wall, host_busy)
        return self.meter.sample(self.now, self.cpu)


def _meter(cpus: int = 4, set_priority: Any = None) -> tuple[vs.StarvationMeter, _Host]:
    host = _Host(cpus)
    meter = vs.StarvationMeter(host_load_probe=host, set_priority=set_priority, cpu_count=cpus)
    return meter, host


def _recorder(result: bool = True) -> tuple[list[bool], Any]:
    calls: list[bool] = []

    def set_priority(boost: bool) -> bool:
        calls.append(boost)
        return result

    return calls, set_priority


def test_default_lane_priority_stays_below_normal(monkeypatch):
    monkeypatch.setattr(vs.platform_io, "is_windows", lambda: True)
    assert vs.background_creationflags() == BELOW_NORMAL
    assert vs.NORMAL_PRIORITY_CLASS == NORMAL
    meter, _host = _meter()
    summary = meter.summary()
    assert summary["cpu_starved"] is False
    assert summary["priority_boosts"] == 0
    assert meter.boosted is False


def test_starved_row_is_boosted_then_restored_when_relieved():
    calls, set_priority = _recorder()
    meter, host = _meter(cpus=4, set_priority=set_priority)
    row = _Row(meter, host)

    assert row.step(5.0, STARVED_SHARE, 1.0) is True
    assert calls == []  # one starved sample is not yet a trend
    assert row.step(5.0, STARVED_SHARE, 1.0) is True
    assert calls == [True] and meter.boosted is True

    # Boosted, the row gets a full core while the external job still saturates
    # the host: the load outside the tree stays high, so the boost is kept.
    for _ in range(3):
        assert row.step(5.0, 1.0, 1.0) is False
    assert calls == [True]

    # The external job ends: only the row is left, so the boost is withdrawn.
    row.step(5.0, 1.0, 0.25)
    assert calls == [True]
    row.step(5.0, 1.0, 0.25)
    assert calls == [True, False] and meter.boosted is False

    summary = meter.summary()
    assert summary["priority_boosts"] == 1
    assert summary["priority_restores"] == 1
    assert summary["cpu_starved"] is False  # starved 2 of 7 sampled intervals


def test_busy_host_with_an_idle_tree_is_not_starvation():
    calls, set_priority = _recorder()
    meter, host = _meter(set_priority=set_priority)
    row = _Row(meter, host)
    for _ in range(5):
        assert row.step(5.0, 0.0, 1.0) is False  # waiting on a lock: no CPU wanted
    assert calls == []
    assert meter.summary()["cpu_starved"] is False


def test_idle_host_with_a_slow_tree_is_not_starvation():
    calls, set_priority = _recorder()
    meter, host = _meter(set_priority=set_priority)
    row = _Row(meter, host)
    for _ in range(5):
        assert row.step(5.0, STARVED_SHARE, 0.3) is False
    assert calls == []
    assert meter.summary()["cpu_starved"] is False


def test_missing_host_reading_is_never_starved():
    calls, set_priority = _recorder()
    meter, host = _meter(set_priority=set_priority)
    host.available = False
    row = _Row(meter, host)
    for _ in range(5):
        assert row.step(5.0, STARVED_SHARE, 1.0) is False
    assert calls == []
    summary = meter.summary()
    assert summary["cpu_starved"] is False
    assert summary["samples"] == 0


def test_missing_cpu_reading_is_never_starved():
    calls, set_priority = _recorder()
    meter, host = _meter(set_priority=set_priority)
    for second in range(6):
        host.advance(5.0, 1.0)
        assert meter.sample(float(second * 5), None) is False
    assert calls == []
    assert meter.summary()["samples"] == 0


def test_a_dropping_tree_total_is_no_sample():
    meter, host = _meter()
    meter.sample(0.0, 10.0)
    host.advance(5.0, 1.0)
    assert meter.sample(5.0, 2.0) is False  # a CPU-heavy child exited
    assert meter.summary()["samples"] == 0


@pytest.mark.parametrize("wall", [10.0, 10_000.0], ids=["short", "long"])
def test_verdict_depends_on_ratios_not_absolute_time(wall):
    meter, host = _meter()
    row = _Row(meter, host)
    for _ in range(4):
        row.step(wall, STARVED_SHARE, 1.0)
    for _ in range(2):
        row.step(wall, 1.0, 0.5)
    summary = meter.summary()
    assert summary["cpu_starved"] is True
    assert summary["starved_fraction"] == pytest.approx(4 / 6, abs=1e-6)
    assert summary["min_tree_core_share"] == pytest.approx(STARVED_SHARE, rel=1e-3)


def test_refused_boost_keeps_measuring_and_marks_the_row_starved():
    calls, set_priority = _recorder(result=False)  # POSIX: lowering niceness is EPERM
    meter, host = _meter(set_priority=set_priority)
    row = _Row(meter, host)
    for _ in range(6):
        row.step(5.0, STARVED_SHARE, 1.0)
    assert calls and all(calls)
    summary = meter.summary()
    assert meter.boosted is False
    assert summary["priority_boost_refused"] == len(calls)
    assert summary["cpu_starved"] is True
    assert summary["starved_fraction"] == pytest.approx(1.0)


def test_a_raising_priority_setter_never_breaks_the_row():
    def broken(boost: bool) -> bool:
        raise RuntimeError("denied")

    meter, host = _meter(set_priority=broken)
    row = _Row(meter, host)
    for _ in range(4):
        row.step(5.0, STARVED_SHARE, 1.0)
    assert meter.summary()["priority_boost_refused"] == 2


def test_posix_boost_permission_error_never_raises(monkeypatch):
    monkeypatch.setattr(vs.platform_io, "is_windows", lambda: False)
    monkeypatch.setattr(vs.platform_io, "is_linux", lambda: False)
    monkeypatch.setattr(vs.os, "PRIO_PROCESS", 0, raising=False)
    monkeypatch.setattr(vs.os, "getpriority", lambda which, pid: 10, raising=False)

    def denied(which, pid, value):
        raise PermissionError("not permitted")

    monkeypatch.setattr(vs.os, "setpriority", denied, raising=False)
    assert vs.set_tree_priority(CHILD_PID, boost=True) is False


def test_posix_boost_and_restore_move_niceness_by_the_increment(monkeypatch):
    calls: list[tuple[int, int, int]] = []
    monkeypatch.setattr(vs.platform_io, "is_windows", lambda: False)
    monkeypatch.setattr(vs.platform_io, "is_linux", lambda: False)
    monkeypatch.setattr(vs.os, "PRIO_PROCESS", 0, raising=False)
    monkeypatch.setattr(vs.os, "getpriority", lambda which, pid: 10, raising=False)
    monkeypatch.setattr(
        vs.os, "setpriority", lambda which, pid, value: calls.append((which, pid, value)),
        raising=False,
    )
    assert vs.set_tree_priority(CHILD_PID, boost=True) is True
    assert vs.set_tree_priority(CHILD_PID, boost=False) is True
    assert calls == [(0, CHILD_PID, 0), (0, CHILD_PID, 19)]


def test_set_tree_priority_never_touches_this_process():
    assert vs.set_tree_priority(None, boost=True) is False
    assert vs.set_tree_priority(0, boost=True) is False
    assert vs.set_tree_priority(vs.os.getpid(), boost=True) is False


class _FakeKernel32:
    def __init__(self) -> None:
        self.set_calls: list[tuple[int, int]] = []
        self.closed: list[int] = []

    def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:  # noqa: N802
        assert access & 0x0200  # PROCESS_SET_INFORMATION
        return pid + 100_000

    def SetPriorityClass(self, handle: int, priority_class: int) -> bool:  # noqa: N802
        self.set_calls.append((handle - 100_000, priority_class))
        return True

    def CloseHandle(self, handle: int) -> bool:  # noqa: N802
        self.closed.append(handle)
        return True


def test_windows_boost_sets_the_whole_tree_fenced_by_creation_time(monkeypatch):
    k32 = _FakeKernel32()
    created = {CHILD_PID: 111, CHILD_PID + 1: 222, CHILD_PID + 2: 333}
    monkeypatch.setattr(vs.platform_io, "is_windows", lambda: True)
    monkeypatch.setattr(vs, "_kernel32", lambda: k32)
    monkeypatch.setattr(
        vs, "_windows_tree", lambda pid: [(child, 0, stamp) for child, stamp in created.items()]
    )
    # CHILD_PID + 2 exited and its id was reused by an unrelated process.
    reused = {CHILD_PID: 111, CHILD_PID + 1: 222, CHILD_PID + 2: 999}
    monkeypatch.setattr(vs, "_handle_times", lambda handle: (reused[handle - 100_000], 0))

    assert vs.set_tree_priority(CHILD_PID, boost=True) is True
    assert k32.set_calls == [(CHILD_PID, NORMAL), (CHILD_PID + 1, NORMAL)]
    assert len(k32.closed) == 3

    k32.set_calls.clear()
    assert vs.set_tree_priority(CHILD_PID, boost=False) is True
    assert k32.set_calls == [(CHILD_PID, BELOW_NORMAL), (CHILD_PID + 1, BELOW_NORMAL)]


def test_watchdog_feeds_the_meter_and_starvation_never_fires_it():
    now = [0.0]
    cpu = [0.0]
    host = _Host(4)
    calls, set_priority = _recorder()
    watchdog = vs.StallWatchdog(
        60.0,
        cpu_probe=lambda: cpu[0],
        clock=lambda: now[0],
        host_load_probe=host,
        set_priority=set_priority,
    )
    assert watchdog.check() is False
    for _ in range(4):
        now[0] += 5.0
        cpu[0] += 0.1  # starved, yet progressing: never a stall
        host.advance(5.0, 1.0)
        assert watchdog.check() is False
    assert calls[:1] == [True]
    assert watchdog.starvation.summary()["cpu_starved"] is True


def test_track_pid_measures_and_boosts_the_tracked_tree(monkeypatch):
    seen: list[tuple[int | None, bool]] = []
    host = _Host(2)
    monkeypatch.setattr(vs, "host_cpu_counters", host)
    monkeypatch.setattr(
        vs, "set_tree_priority", lambda pid, *, boost: seen.append((pid, boost)) or True
    )
    cpu = [0.0]
    monkeypatch.setattr(vs, "process_tree_cpu_seconds", lambda pid: cpu[0])
    now = [0.0]
    watchdog = vs.StallWatchdog(60.0, clock=lambda: now[0])
    watchdog.track_pid(CHILD_PID)
    watchdog.restart()
    watchdog.check()
    for _ in range(2):
        now[0] += 5.0
        cpu[0] += 0.05
        host.advance(5.0, 1.0)
        watchdog.check()
    assert seen == [(CHILD_PID, True)]


def _record(returncode: int | None, *, timed_out: bool = False) -> dict[str, Any]:
    return {
        "command": "python -m pytest -q tests/test_x.py",
        "argv": ["python", "-m", "pytest", "-q", "tests/test_x.py"],
        "returncode": returncode,
        "timed_out": timed_out,
        "stdout_tail": "FAILED tests/test_x.py::test_wall_clock - AssertionError",
        "stderr_tail": "",
    }


def _summary_source(starved: bool) -> Any:
    meter, host = _meter()
    row = _Row(meter, host)
    for _ in range(4):
        row.step(5.0, STARVED_SHARE if starved else 1.0, 1.0 if starved else 0.4)
    return vs.attach_starvation(subprocess.CompletedProcess(["x"], 1, "", ""), meter)


def test_failed_starved_row_is_an_environment_failure():
    record = _record(1)
    vs.annotate_starvation(record, _summary_source(starved=True))
    assert record["cpu_starvation"]["schema_id"] == vs.STARVATION_SCHEMA_ID
    assert vs.row_cpu_starved(record) is True
    assert ww._validation_failure_class(record) == ENVIRONMENT_FAILURE_CLASS


def test_timed_out_starved_row_is_an_environment_failure():
    exc = vs.attach_starvation(vs.ValidationBackstop(["python"], 5.0), _starved_meter())
    record = _record(None, timed_out=True)
    vs.annotate_starvation(record, exc)
    assert vs.row_cpu_starved(record) is True
    assert ww._validation_failure_class(record) == ENVIRONMENT_FAILURE_CLASS


def _starved_meter() -> vs.StarvationMeter:
    meter, host = _meter()
    row = _Row(meter, host)
    for _ in range(4):
        row.step(5.0, STARVED_SHARE, 1.0)
    return meter


def test_passing_starved_row_stays_a_pass():
    record = _record(0)
    vs.annotate_starvation(record, _summary_source(starved=True))
    assert "cpu_starvation" in record
    assert vs.row_cpu_starved(record) is False
    assert ww._validation_failure_class(record) == "passed"


def test_failed_row_that_was_not_starved_stays_a_candidate_failure():
    record = _record(1)
    vs.annotate_starvation(record, _summary_source(starved=False))
    assert vs.row_cpu_starved(record) is False
    assert ww._validation_failure_class(record) == "test_failure"


def test_row_without_evidence_is_left_unchanged():
    record = _record(1)
    before = dict(record)
    vs.annotate_starvation(record, subprocess.CompletedProcess(["x"], 1, "", ""))
    vs.annotate_starvation(record, object())
    assert record == before
    assert ww._validation_failure_class(record) == "test_failure"


def test_host_counters_are_a_valid_reading_or_absent():
    reading = vs.host_cpu_counters()
    if reading is not None:
        busy, total = reading
        assert 0.0 <= busy <= total


def test_run_watched_result_carries_the_row_starvation_summary():
    result = vs.run_watched(
        [sys.executable, "-c", "pass"],
        timeout=120,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert result.returncode == 0
    summary = getattr(result, vs.STARVATION_ATTRIBUTE)
    assert summary["schema_id"] == vs.STARVATION_SCHEMA_ID
    assert summary["cpu_starved"] is False
