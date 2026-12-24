"""NF-2026-02851: reviewer prewarm liveness comes from a heartbeat, not row age.

A reviewer launch whose owned Source Graph prewarm was still building used to be
terminalized as ``quality_review_launch_timeout`` once its started row was older
than the preparation stall ceiling.  The launch owner now refreshes that row
while the build is in flight, and a separate outer bound measured from a fixed
start epoch still ends a build that never returns.
"""

from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from aiworkhub import process_launcher, reviewer_prewarm_capacity as rpc
from aiworkhub import reviewer_launch_admission as rla

from test_reviewer_prewarm_wedge_nf00027 import (
    _plain_manager,
    _reviewer_row,
    _wait_until,
)

_COMPLETE = "reviewer_source_graph_prewarm_complete"
_STALL = 300.0
_OUTER = 1800.0


class _Clock:
    """Wall clock and owner-join clock that only tests move past a ceiling."""

    def __init__(self, monkeypatch) -> None:
        self.wall = 0.0
        self.owner = 0.0
        real_wall, real_monotonic = time.time, time.monotonic
        monkeypatch.setattr(time, "time", lambda: real_wall() + self.wall)
        monkeypatch.setattr(
            rla,
            "time",
            SimpleNamespace(monotonic=lambda: real_monotonic() + self.owner),
        )


def _launch(manager, monkeypatch, request_id, build):
    """Run the real reviewer launch owner around a stub prewarm ``build``."""

    # Beats and owner polls are quick in real time; the ceilings they are judged
    # against keep production size and are only crossed by moving the clock.
    monkeypatch.setattr(rpc, "HEARTBEAT_SECONDS", 0.05)
    # A host busier than its cores would grant one more production-size ceiling.
    monkeypatch.setattr(rla.timeout_settings, "host_load", lambda: {"exceeded": False})
    monkeypatch.setattr(process_launcher, "preparation_stall_seconds", lambda: _STALL)
    monkeypatch.setattr(
        process_launcher, "reviewer_prewarm_max_seconds", lambda: _OUTER
    )
    manager._append_event(_reviewer_row(request_id, expires_at=time.time() + 600))
    prepared = {
        "worker_adapter_id": "claude_cli",
        "packet": {},
        "workspace": SimpleNamespace(as_metadata=dict),
        "changed_hashes": {},
    }
    monkeypatch.setattr(
        manager,
        "_prepared_quality_review",
        lambda *_a, **_k: {"ok": True, "prepared": prepared},
        raising=False,
    )
    monkeypatch.setattr(
        process_launcher.quality_reviewer, "build_lens_packet", lambda *_a, **_k: {}
    )

    def launch_task(*, prewarm_progress, **_kwargs):
        prewarm_progress(rpc.PREWARM_STARTED)
        build()
        prewarm_progress(_COMPLETE)
        return {"ok": True, "request_id": request_id}

    monkeypatch.setattr(manager, "launch_task", launch_task, raising=False)
    manager._launch_reserved_quality_reviewer(
        request_id=request_id,
        target_request_id="target-req-1",
        target_task_id="TARGET_TASK_1",
        reviewer_task_id=f"REVIEWER_{request_id}",
        runner="claude_worker_reviewer",
        adapter_id="claude_cli",
        lens="correctness",
        model=None,
        timeout_seconds=30,
    )
    return manager._request_events(request_id)


def _age_by_beats(manager, clock, request_id, seconds):
    """Age the in-flight prewarm, waiting for a beat after every 200 s."""

    for _ in range(int(seconds // 200)):
        clock.wall += 200
        moved = time.time()
        assert _wait_until(
            lambda: manager._latest_by_request()[request_id][
                "preparation_heartbeat_epoch"
            ] >= moved,
            timeout=60,
        ), "no heartbeat while the build was in flight"


def _started_rows(events):
    return [e for e in events if e.get("preparation_phase") == rpc.PREWARM_STARTED]


def _assert_timed_out(events):
    phases = [event.get("preparation_phase") for event in events]
    assert "launch_timeout_evidence" in phases
    assert events[-1]["state"] == "blocked"
    assert "quality_review_launch_timeout" in json.dumps(events[-1])
    # Nothing was beaten back to life after the owner gave up.
    assert rpc.PREWARM_STARTED not in phases[phases.index("launch_timeout_evidence"):]


def test_heartbeating_prewarm_outlasts_the_stall_ceiling(tmp_path, monkeypatch):
    manager = _plain_manager(tmp_path)
    clock = _Clock(monkeypatch)
    request_id = "slow-prewarm"
    polls: list[bool] = []
    read_live = manager._reviewer_source_graph_prewarm_live

    def owner_poll(rid):
        polls.append(read_live(rid))
        return polls[-1]

    monkeypatch.setattr(
        manager, "_reviewer_source_graph_prewarm_live", owner_poll, raising=False
    )

    def build():
        _age_by_beats(manager, clock, request_id, 800)
        # The owner's first ceiling is long gone; only liveness can extend it.
        clock.owner += 1000
        seen = len(polls)
        assert _wait_until(lambda: len(polls) >= seen + 2, timeout=60)
        assert polls[-1] is True

    events = _launch(manager, monkeypatch, request_id, build)

    assert events[-1]["state"] == "starting", events[-1]
    assert events[-1]["preparation_phase"] == _COMPLETE
    assert rpc.PREWARM_STARTED_EPOCH not in events[-1]
    rows = _started_rows(events)
    beats = [row["preparation_heartbeat_epoch"] for row in rows]
    assert len(beats) > 4 and beats == sorted(beats)
    assert len({row[rpc.PREWARM_STARTED_EPOCH] for row in rows}) == 1


def test_prewarm_that_stops_heartbeating_times_out(tmp_path, monkeypatch):
    manager = _plain_manager(tmp_path)
    clock = _Clock(monkeypatch)
    release = threading.Event()

    def lost_heartbeat(*_args, **_kwargs):
        raise OSError("ledger unavailable")

    def build():
        clock.wall += _STALL + 1
        clock.owner += 1000
        release.wait(60)

    monkeypatch.setattr(rpc, "refresh_heartbeat", lost_heartbeat)
    try:
        events = _launch(manager, monkeypatch, "silent-prewarm", build)
    finally:
        release.set()
    assert len(_started_rows(events)) == 1
    _assert_timed_out(events)


def test_heartbeating_prewarm_past_the_outer_bound_times_out(tmp_path, monkeypatch):
    manager = _plain_manager(tmp_path)
    clock = _Clock(monkeypatch)
    release = threading.Event()

    def build():
        _age_by_beats(manager, clock, "hung-prewarm", _OUTER - 200)
        # The last heartbeat is only 200 s old here: the outer bound ends it.
        clock.wall += 201
        clock.owner += 1000
        release.wait(60)

    try:
        events = _launch(manager, monkeypatch, "hung-prewarm", build)
    finally:
        release.set()
    assert len(_started_rows(events)) > 1
    _assert_timed_out(events)


def test_outlived_judges_heartbeat_and_total_age_separately(monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(rpc, "time", SimpleNamespace(time=lambda: now))

    def outlived(*, beat, **started):
        return rpc.prewarm_outlived(
            {"preparation_heartbeat_epoch": now - beat, **started}, 300.0, 1800.0
        )

    field = rpc.PREWARM_STARTED_EPOCH
    assert not outlived(beat=10, **{field: now - 1700})
    assert outlived(beat=301, **{field: now - 400})
    assert outlived(beat=10, **{field: now - 1801})
    # A row without a readable start epoch keeps the heartbeat-only reading.
    assert not outlived(beat=10)
    assert outlived(beat=301)
    for unreadable in ("soon", None, float("nan"), float("inf"), 0):
        assert not outlived(beat=10, **{field: unreadable})
        assert outlived(beat=301, **{field: unreadable})


def test_refresh_never_revives_a_row_it_must_not_touch(tmp_path):
    manager = _plain_manager(tmp_path)

    def refresh(request_id, **changes):
        row = _reviewer_row(request_id, expires_at=time.time() + 600)
        row.update(
            preparation_phase=rpc.PREWARM_STARTED,
            preparation_heartbeat_epoch=time.time() - 5,
            **{rpc.PREWARM_STARTED_EPOCH: time.time() - 5},
        )
        row.update(changes)
        manager._append_event(row)
        before = len(manager._request_events(request_id))
        kept = rpc.refresh_heartbeat(manager, request_id, outer_bound=1800.0)
        return kept, len(manager._request_events(request_id)) - before

    assert refresh("in-flight") == (True, 1)
    assert refresh("completed", preparation_phase=_COMPLETE) == (False, 0)
    assert refresh("terminal", state="blocked") == (False, 0)
    assert refresh("legacy", **{rpc.PREWARM_STARTED_EPOCH: None}) == (False, 0)
    assert refresh("too-old", **{rpc.PREWARM_STARTED_EPOCH: 1.0}) == (False, 0)


def test_beat_stops_with_the_phase_and_with_the_launcher():
    beats: list[int] = []
    beaten = threading.Event()

    def refresh():
        beats.append(1)
        beaten.set()
        return True

    heartbeat = rpc.PrewarmHeartbeat(lambda *_a: None, refresh, lambda: 0.03)
    for end in (lambda: heartbeat.progress(_COMPLETE), heartbeat.stop):
        beaten.clear()
        heartbeat.progress(rpc.PREWARM_STARTED)
        assert beaten.wait(10)
        end()
        count = len(beats)
        time.sleep(0.1)
        assert len(beats) == count


def test_heartbeating_prewarm_holds_one_slot_until_it_outlives(tmp_path, monkeypatch):
    manager = _plain_manager(tmp_path)
    monkeypatch.setattr(rpc, "capacity", lambda: 1)
    row = _reviewer_row("busy", expires_at=time.time() + 600)
    row["preparation_phase"] = rpc.PREWARM_STARTED

    def wait(age: float) -> str | None:
        manager._append_event({
            **row,
            "preparation_heartbeat_epoch": time.time(),
            rpc.PREWARM_STARTED_EPOCH: time.time() - age,
        })
        return rpc.wait_for_slot(
            manager,
            "waiter",
            lambda *_a: None,
            ceiling=0.0,
            owner_ticks=process_launcher._pid_start_ticks(os.getpid()),
        )

    assert str(wait(1000)).startswith(f"{rpc.CAPACITY_EXHAUSTED}:in_flight=1:capacity=1")
    assert wait(2000) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 1800.0), ("junk", 1800.0), ("1", 300.0), ("3600", 3600.0), ("1e9", 14_400.0)],
)
def test_outer_bound_is_env_bounded(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(process_launcher.REVIEWER_PREWARM_MAX_ENV, raising=False)
    else:
        monkeypatch.setenv(process_launcher.REVIEWER_PREWARM_MAX_ENV, raw)
    assert process_launcher.reviewer_prewarm_max_seconds() == expected


def test_cadence_is_bounded_and_fits_the_stall_ceiling():
    assert rpc.heartbeat_interval(3600.0) == rpc.heartbeat_interval(180.0) == 30.0
    assert rpc.heartbeat_interval(30.0) == 10.0
