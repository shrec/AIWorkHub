"""CPU-only progress is credited only up to the output-silence cap (NF-2026-02660)."""

from __future__ import annotations

import pytest

from aiworkhub import validation_stall as vs

WINDOW = 10.0


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Cpu:
    """A cpu_probe that rises on every sample unless ``rising`` is False."""

    def __init__(self, rising: bool = True) -> None:
        self.value = 0.0
        self.rising = rising

    def __call__(self) -> float:
        if self.rising:
            self.value += 1.0
        return self.value


@pytest.fixture(autouse=True)
def _no_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(vs.OUTPUT_SILENCE_SECONDS_ENV, raising=False)
    monkeypatch.delenv(vs.STALL_SECONDS_ENV, raising=False)


def _watchdog(clock: _Clock, cpu: _Cpu, **kwargs: float) -> vs.StallWatchdog:
    return vs.StallWatchdog(WINDOW, cpu_probe=cpu, clock=clock, **kwargs)


def test_rising_cpu_without_output_fires_after_the_cap_with_its_reason() -> None:
    clock, cpu = _Clock(), _Cpu()
    watchdog = _watchdog(clock, cpu)
    cap = WINDOW * vs.OUTPUT_SILENCE_FACTOR
    assert watchdog.silence_cap == cap
    fired_at = None
    while clock.now <= cap * 2:
        if watchdog.check():
            fired_at = clock.now
            break
        clock.now += 1.0
    assert fired_at == cap
    assert watchdog.stall_reason == vs.STALL_REASON_CPU_BUSY
    assert watchdog.fired_seconds == cap


def test_cpu_busy_stall_is_annotated_distinctly() -> None:
    exc = vs.ValidationStalled(["x"], 30.0, reason=vs.STALL_REASON_CPU_BUSY)
    record: dict[str, object] = {}
    vs.annotate_stalled(record, exc, "cmd")
    assert record["stalled"] is True
    assert record["stall_reason"] == vs.STALL_REASON_CPU_BUSY
    assert str(record["failure_reason"]) == f"validation_hung:cmd:30:{vs.STALL_REASON_CPU_BUSY}"
    plain: dict[str, object] = {}
    vs.annotate_stalled(plain, vs.ValidationStalled(["x"], 10.0), "cmd")
    assert plain["failure_reason"] == "validation_hung:cmd:10"
    assert plain["stall_reason"] == vs.STALL_REASON_NO_PROGRESS


def test_rising_cpu_with_output_inside_the_cap_never_fires() -> None:
    clock, cpu = _Clock(), _Cpu()
    watchdog = _watchdog(clock, cpu)
    for step in range(1, 400):
        clock.now += 1.0
        if step % 20 == 0:
            watchdog.note_output(1)
        assert not watchdog.check(), clock.now


def test_zero_cpu_and_zero_output_fires_after_the_window_as_before() -> None:
    clock, cpu = _Clock(), _Cpu(rising=False)
    watchdog = _watchdog(clock, cpu)
    assert not watchdog.check()
    clock.now = WINDOW - 0.5
    assert not watchdog.check()
    clock.now = WINDOW
    assert watchdog.check()
    assert watchdog.stall_reason == vs.STALL_REASON_NO_PROGRESS
    assert watchdog.fired_seconds == WINDOW


def test_small_cap_does_not_blame_idle_cpu() -> None:
    clock, cpu = _Clock(), _Cpu(rising=False)
    watchdog = _watchdog(clock, cpu, silence_cap=2.0)
    assert not watchdog.check()
    clock.now = 5.0
    assert not watchdog.check()
    clock.now = WINDOW
    assert watchdog.check()
    assert watchdog.stall_reason == vs.STALL_REASON_NO_PROGRESS


def test_output_resets_the_silence_clock() -> None:
    clock, cpu = _Clock(), _Cpu()
    watchdog = _watchdog(clock, cpu)
    cap = WINDOW * vs.OUTPUT_SILENCE_FACTOR
    clock.now = cap - 1.0
    assert not watchdog.check()
    watchdog.note_output(5)
    assert not watchdog.check()  # output observed at cap - 1: the silence clock restarts
    clock.now = cap
    assert not watchdog.check()
    clock.now = cap - 1.0 + cap - 1.0
    assert not watchdog.check()
    clock.now = cap - 1.0 + cap
    assert watchdog.check()
    assert watchdog.stall_reason == vs.STALL_REASON_CPU_BUSY


def test_restart_resets_the_silence_clock() -> None:
    clock, cpu = _Clock(), _Cpu()
    watchdog = _watchdog(clock, cpu)
    cap = WINDOW * vs.OUTPUT_SILENCE_FACTOR
    for tick in range(int(cap) - 1):
        clock.now = float(tick)
        assert not watchdog.check()
    clock.now = cap - 1.0
    watchdog.restart()
    for tick in range(1, int(cap)):
        clock.now = cap - 1.0 + tick
        assert not watchdog.check()
    clock.now = cap - 1.0 + cap
    assert watchdog.check()
    assert watchdog.stall_reason == vs.STALL_REASON_CPU_BUSY


def test_cap_is_overridable_by_argument_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _watchdog(_Clock(), _Cpu(), silence_cap=15.0).silence_cap == 15.0
    monkeypatch.setenv(vs.OUTPUT_SILENCE_SECONDS_ENV, "25")
    assert _watchdog(_Clock(), _Cpu()).silence_cap == 25.0
    monkeypatch.setenv(vs.OUTPUT_SILENCE_SECONDS_ENV, "-4")
    assert _watchdog(_Clock(), _Cpu()).silence_cap == WINDOW * vs.OUTPUT_SILENCE_FACTOR


@pytest.mark.parametrize("bad", [0.0, -1.0])
def test_non_positive_cap_override_is_refused(bad: float) -> None:
    with pytest.raises(ValueError, match="output_silence_cap_not_positive"):
        _watchdog(_Clock(), _Cpu(), silence_cap=bad)


def test_one_cpu_tick_then_idle_waits_for_the_window() -> None:
    clock, cpu = _Clock(), _Cpu()
    watchdog = _watchdog(clock, cpu, silence_cap=2.0)
    assert not watchdog.check()  # baseline sample
    clock.now = 1.0
    assert not watchdog.check()  # one CPU rise inside the cap
    cpu.rising = False
    clock.now = 5.0
    assert not watchdog.check()  # silent past the cap, but CPU idle since: not busy
    clock.now = 1.0 + WINDOW
    assert watchdog.check()
    assert watchdog.stall_reason == vs.STALL_REASON_NO_PROGRESS
