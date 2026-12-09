"""NF-2026-02585: short validation batches get a slot neighbour stages never take.

Measured: 60 s declared rows waited 937-3278 s for a heavy slot held by
5-40 min neighbour stages. ``slotted`` batches may use one slot beyond
``slot_count()``; ``hold`` (neighbour stages) still contends for
``slot_count()`` only.
"""

from __future__ import annotations

import pytest

from aiworkhub import host_heavy_slots as hs


def test_short_batch_runs_while_every_stage_slot_is_held(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(hs, "default_slots_dir", lambda: tmp_path)
    monkeypatch.setattr(hs, "slot_count", lambda cpu_capacity=None: 2)
    monkeypatch.delenv(hs.HELD_ENV, raising=False)
    held = [hs.try_acquire(count=2), hs.try_acquire(count=2)]
    assert all(slot is not None for slot in held)
    try:

        @hs.slotted(0)
        def batch() -> list[dict]:
            return [{}]

        # Acquired at once on the short-batch slot: no wait recorded.
        assert batch() == [{}]

        # A neighbour stage never takes that slot: it times out instead.
        with hs.hold(0) as note:
            assert note is not None
            assert note["acquired"] is False
            assert note["slots"] == 2
    finally:
        for slot in held:
            slot.release()
