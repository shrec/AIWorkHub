"""Neighbour refactor Phase 0.4: ``released`` gives the held slot back, then requeues."""

from __future__ import annotations

from typing import Any

from aiworkhub import host_heavy_slots as hs


class _Slot:
    def __init__(self, log: list[str], name: str) -> None:
        self.log, self.name = log, name

    def release(self) -> None:
        self.log.append(f"release:{self.name}")


def test_released_gives_the_slot_back_and_hold_frees_the_requeued_one(monkeypatch: Any) -> None:
    log: list[str] = []
    slots = iter([_Slot(log, "first"), _Slot(log, "second")])
    monkeypatch.delenv(hs.HELD_ENV, raising=False)
    monkeypatch.setattr(hs, "slot_count", lambda cpu_capacity=None: 2)
    monkeypatch.setattr(hs, "_queued_wait", lambda *a, **k: (next(slots), 0.0, None))
    with hs.hold(1.0):
        with hs.released(1.0):
            log.append("io")
        log.append("tests")
    assert log == ["release:first", "io", "tests", "release:second"]


def test_released_without_a_held_slot_runs_without_requeue(monkeypatch: Any) -> None:
    calls: list[object] = []
    monkeypatch.setattr(hs, "_queued_wait", lambda *a, **k: calls.append(a))
    with hs.released(1.0):
        pass
    assert calls == []
