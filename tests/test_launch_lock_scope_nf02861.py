"""NF-2026-02861: the launch lock covers one admission decision, not a launch.

Every test goes through the real server entry point, ``ProcessManager.launch``,
``_launch_reservation`` and process ledger over a tmp repository.  Only the lane
that would create a worktree and start a provider is replaced.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    launch_phase_timing,
    launch_request_reservation,
    process_launcher,
    process_launcher_ext8,
    server,
    task_store,
)

RUNNER = "claude_coding"
TOPIC = "coding"
ADAPTER = "claude_cli"
# Only a safety net so a broken test cannot hang the run; never the expectation.
SAFETY_SECONDS = 30.0


@pytest.fixture
def manager(tmp_path, monkeypatch) -> process_launcher.ProcessManager:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    ledger_dir = root / "process_ledger"
    ledger_dir.mkdir()
    real = process_launcher.ProcessManager(
        repo=root,
        process_log_path=ledger_dir / "processes.jsonl",
        process_dir=ledger_dir / "requests",
    )
    monkeypatch.setattr(process_launcher, "default_manager", lambda: real)
    monkeypatch.setattr(process_launcher, "_provider_launch_limits", lambda: {})
    monkeypatch.setattr(real, "_launch_merge_risks", lambda _task_id: [])
    return real


def _limit(monkeypatch: pytest.MonkeyPatch, value: int) -> None:
    monkeypatch.setattr(process_launcher, "_configured_limit", lambda: value)


class _Lane:
    """The isolated lane's shape: reserve, provision, claim, spawn, record.

    ``provision(task_id)`` stands in for the worktree and packet build.  A
    refusal or failure is recorded through ``_blocked`` as the real lane does.
    """

    def __init__(
        self,
        manager: process_launcher.ProcessManager,
        monkeypatch: pytest.MonkeyPatch,
        provision: Callable[[str], None],
    ) -> None:
        self.manager = manager
        self.provision = provision
        self.entered: list[str] = []
        self.active = 0
        self.max_active = 0
        self._guard = threading.Lock()
        for name in ("_launch_isolated", "_launch_direct_for_tests"):
            monkeypatch.setattr(manager, name, self)

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        task_id = kwargs["task_id"]
        request_id = launch_request_reservation.pinned_request_id()
        assert request_id is not None
        self.entered.append(task_id)
        identity = {
            "request_id": request_id, "task_id": task_id, "runner": RUNNER,
            "topic": TOPIC, "adapter_id": ADAPTER,
        }
        ticks = process_launcher._pid_start_ticks(os.getpid())
        admitted = False
        try:
            with self.manager._launch_reservation({
                **identity, "model": None,
                "owner_pid": os.getpid(), "owner_pid_start_ticks": ticks,
            }):
                admitted = True
                with self._guard:
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                try:
                    self.provision(task_id)
                finally:
                    with self._guard:
                        self.active -= 1
                launch_phase_timing.lap("workspace_creation")
                process_launcher._committed_claim_card(
                    {"ok": True, "returncode": 0, "stdout": json.dumps({
                        "task_id": task_id, "runner": RUNNER, "topic": TOPIC,
                        "launch_request_id": request_id, "claim_epoch": 1,
                    })},
                    request_id=request_id, task_id=task_id, runner=RUNNER, topic=TOPIC,
                )
                self.manager._append_event({
                    **identity, "state": "running",
                    "pid": os.getpid(), "pid_start_ticks": ticks,
                })
        except Exception as exc:  # noqa: BLE001 - recorded, as the real lane does
            return self.manager._blocked(
                task_id, RUNNER, TOPIC, ADAPTER, str(exc), request_id=request_id,
                state="launch_failed" if admitted else "blocked",
            )
        return {"ok": True, "request_id": request_id, "task_id": task_id, "state": "running"}


def _launch(task_id: str) -> dict[str, Any]:
    return server.aiworkhub_agent_launch_task(
        task_id=task_id, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER
    )


def _lock_free_from_another_thread() -> bool:
    seen: list[bool] = []

    def probe() -> None:
        acquired = server._TASK_LAUNCH_LOCK.acquire(blocking=False)
        if acquired:
            server._TASK_LAUNCH_LOCK.release()
        seen.append(acquired)

    helper = threading.Thread(target=probe, daemon=True)
    helper.start()
    helper.join(SAFETY_SECONDS)
    return seen == [True]


def _expire_lease(manager: process_launcher.ProcessManager, request_id: str) -> None:
    manager._append_event({
        **manager._latest_by_request()[request_id],
        "reservation_expires_at_epoch": time.time() - 1.0,
    })


def test_the_server_and_the_launcher_share_one_launch_lock():
    assert server._TASK_LAUNCH_LOCK is process_launcher_ext8.TASK_LAUNCH_LOCK


def test_independent_launches_provision_in_parallel_with_the_lock_free(
    manager, monkeypatch
):
    # The barrier, not a wall-clock bound, proves the provisions overlap: a
    # saturated host stretched a 9 s bound to 18.7 s with all six active.
    count, seconds = 6, 0.5
    _limit(monkeypatch, count)
    # Passes only once every launch is provisioning at the same time.
    together = threading.Barrier(count)
    lock_free: list[bool] = []

    def provision(_task_id: str) -> None:
        together.wait(SAFETY_SECONDS)
        lock_free.append(_lock_free_from_another_thread())
        time.sleep(seconds)

    lane = _Lane(manager, monkeypatch, provision)
    with ThreadPoolExecutor(count) as pool:
        replies = list(pool.map(_launch, [f"NF2861_P{index}" for index in range(count)]))

    assert [reply["state"] for reply in replies] == ["running"] * count
    assert lane.max_active == count
    assert lock_free == [True] * count


def test_concurrent_launches_never_exceed_the_limit(manager, monkeypatch):
    count, limit = 6, 2
    _limit(monkeypatch, limit)
    release = threading.Event()
    lane = _Lane(manager, monkeypatch, lambda _task_id: _wait(release))

    with ThreadPoolExecutor(count) as pool:
        pending = [pool.submit(_launch, f"NF2861_L{index}") for index in range(count)]
        try:
            deadline = time.monotonic() + SAFETY_SECONDS
            while sum(future.done() for future in pending) < count - limit:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert manager._active_count() == limit
        finally:
            release.set()
        replies = [future.result(SAFETY_SECONDS) for future in pending]

    assert lane.max_active == limit
    assert sum(reply["ok"] is True for reply in replies) == limit
    refused = [reply for reply in replies if reply["ok"] is not True]
    assert {reply["blocked_reason"] for reply in refused} == {"concurrency_limit_reached"}


def _wait(event: threading.Event) -> None:
    assert event.wait(SAFETY_SECONDS)


def test_a_second_launch_of_a_card_being_launched_never_reaches_the_launcher(
    manager, monkeypatch
):
    _limit(monkeypatch, 8)
    provisioning, release = threading.Event(), threading.Event()

    def provision(_task_id: str) -> None:
        provisioning.set()
        _wait(release)

    lane = _Lane(manager, monkeypatch, provision)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(_launch, "NF2861_SAME")
        try:
            assert provisioning.wait(SAFETY_SECONDS)
            second = _launch("NF2861_SAME")
            # A caller that bypasses the server tool is refused by the ledger.
            bypass_id = manager.reserve_launch_request(task_id="NF2861_SAME")
            bypass = manager.launch(
                task_id="NF2861_SAME", runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER,
                request_id=bypass_id,
            )
        finally:
            release.set()
        winner = first.result(SAFETY_SECONDS)

    assert winner["state"] == "running"
    assert second["ok"] is False
    assert second["state"] == "already_attached"
    assert second["request_id"] == winner["request_id"]
    assert second["blocked_reason"] == f"task_launch_in_progress:{winner['request_id']}"
    assert bypass["blocked_reason"] == f"duplicate_reserved_task:{winner['request_id']}"
    assert lane.max_active == 1
    assert lane.entered == ["NF2861_SAME", "NF2861_SAME"]  # the winner and the bypass


def test_a_launch_failing_after_admission_gives_back_its_slot_and_its_card(
    manager, monkeypatch
):
    _limit(monkeypatch, 1)
    failures = iter([OSError("worktree exploded")])

    def provision(_task_id: str) -> None:
        error = next(failures, None)
        if error is not None:
            raise error

    _Lane(manager, monkeypatch, provision)

    failed = _launch("NF2861_FAIL")

    assert failed["ok"] is False
    assert failed["state"] == "launch_failed"
    assert manager._active_count() == 0
    assert _lock_free_from_another_thread()
    # The only slot and the same card are both free again.
    assert _launch("NF2861_FAIL")["state"] == "running"


def test_a_launch_raising_out_of_the_launcher_releases_its_card(manager, monkeypatch):
    calls: list[str] = []

    def explode(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["task_id"])
        raise RuntimeError("launcher exploded")

    monkeypatch.setattr(server, "_launch_task_internal", explode)

    for _attempt in range(2):
        with pytest.raises(RuntimeError, match="launcher exploded"):
            _launch("NF2861_RAISE")
    assert calls == ["NF2861_RAISE", "NF2861_RAISE"]


def test_a_launch_provisioning_past_its_lease_keeps_its_slot(manager, monkeypatch):
    """Parallel provisioning outlasts a lease; a lapsed one must not over-admit."""

    _limit(monkeypatch, 1)
    provisioning, release = threading.Event(), threading.Event()

    def provision(_task_id: str) -> None:
        provisioning.set()
        _wait(release)

    lane = _Lane(manager, monkeypatch, provision)
    with ThreadPoolExecutor(1) as pool:
        slow = pool.submit(_launch, "NF2861_SLOW")
        try:
            assert provisioning.wait(SAFETY_SECONDS)
            (request_id,) = manager._latest_by_request()
            _expire_lease(manager, request_id)

            other = _launch("NF2861_OTHER")

            assert other["blocked_reason"] == "concurrency_limit_reached"
            # The other launch's reconciliation did not retire the live one.
            assert manager._latest_by_request()[request_id]["state"] == "starting"
            with pytest.raises(process_launcher.LaunchRejected, match="duplicate_reserved_task"):
                manager._assert_no_duplicate_task("NF2861_SLOW")
        finally:
            release.set()
        assert slow.result(SAFETY_SECONDS)["state"] == "running"
    assert lane.max_active == 1


def test_a_lapsed_reservation_whose_launch_ended_holds_no_slot(manager):
    ticks = process_launcher._pid_start_ticks(os.getpid())
    with manager._launch_reservation({
        "request_id": "a" * 32, "task_id": "NF2861_GONE", "runner": RUNNER,
        "topic": TOPIC, "adapter_id": ADAPTER, "model": None,
        "owner_pid": os.getpid(), "owner_pid_start_ticks": ticks,
    }):
        _expire_lease(manager, "a" * 32)
        assert manager._active_count() == 1
    assert manager._active_count() == 0


def test_a_launch_records_its_lock_and_phase_timings_on_its_own_row(manager, monkeypatch):
    _limit(monkeypatch, 8)
    provision_seconds, lock_seconds = 0.2, 0.1
    _Lane(manager, monkeypatch, lambda _task_id: time.sleep(provision_seconds))
    about_to_decide = threading.Event()
    snapshot = manager._latest_by_request_stable

    def snapshot_then_signal() -> Any:
        taken = snapshot()
        about_to_decide.set()
        return taken

    monkeypatch.setattr(manager, "_latest_by_request_stable", snapshot_then_signal)

    with ThreadPoolExecutor(1) as pool:
        with server._TASK_LAUNCH_LOCK:
            launching = pool.submit(_launch, "NF2861_TIMED")
            assert about_to_decide.wait(SAFETY_SECONDS)
            time.sleep(lock_seconds)
        request_id = launching.result(SAFETY_SECONDS)["request_id"]

    rows = {event["state"]: event for event in manager._request_events(request_id)}
    timings = rows["running"]["launch_lock_timings"]
    assert timings["lock_wait_ms"] >= lock_seconds * 1000 / 2
    # The lock was not held across provisioning.
    assert 0 < timings["lock_held_ms"]
    phases = timings["phase_ms"]
    assert set(phases) == {"preflight", "claim", "provisioning", "spawn"}
    assert all(isinstance(value, float) and value >= 0 for value in phases.values())
    assert phases["provisioning"] >= provision_seconds * 1000 * 0.8
    assert phases["claim"] >= timings["lock_wait_ms"] * 0.8
    # Claim binding snapshots the reservation row, so it stays as reserved.
    assert "launch_lock_timings" not in rows["starting"]


def test_a_launch_refused_at_admission_records_the_phases_it_reached(manager, monkeypatch):
    _limit(monkeypatch, 0)
    _Lane(manager, monkeypatch, lambda _task_id: None)

    request_id = _launch("NF2861_REFUSED")["request_id"]

    timings = manager._latest_by_request()[request_id]["launch_lock_timings"]
    assert timings["lock_wait_ms"] is not None
    assert timings["lock_held_ms"] is not None
    assert timings["phase_ms"]["provisioning"] is None
    assert timings["phase_ms"]["spawn"] is None


def _reserve_dispatch(manager: process_launcher.ProcessManager, task_id: str) -> str:
    """A ``dispatching`` row owned by this (live) process, as the server reserves it."""

    return manager.reserve_launch_request(
        task_id=task_id, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER
    )


def test_a_live_owners_dispatching_row_in_flight_here_outlives_its_lease(
    manager, monkeypatch
):
    _limit(monkeypatch, 8)
    _Lane(manager, monkeypatch, lambda _task_id: None)
    request_id = _reserve_dispatch(manager, "NF2861_WAIT")
    _expire_lease(manager, request_id)

    with process_launcher_ext8.reservation_in_flight(request_id):
        manager._reconcile_expired_starting_reservations()

    assert manager._latest_by_request()[request_id]["state"] == "dispatching"
    # Its launch, admitted late, still proceeds under the reserved id.
    launched = manager.launch(
        task_id="NF2861_WAIT", runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER,
        request_id=request_id,
    )
    assert launched["state"] == "running"


def test_a_live_owners_dispatching_row_within_its_lease_is_untouched(manager):
    request_id = _reserve_dispatch(manager, "NF2861_FRESH")

    manager._reconcile_expired_starting_reservations()

    assert manager._latest_by_request()[request_id]["state"] == "dispatching"


def test_a_live_owners_leaked_dispatching_row_settles_once_its_lease_lapses(manager):
    """The owner is the long-lived server: alive is no proof its launch still runs."""

    request_id = _reserve_dispatch(manager, "NF2861_LEAK")
    _expire_lease(manager, request_id)
    assert not process_launcher_ext8.request_in_flight(request_id)

    manager._reconcile_expired_starting_reservations()

    latest = manager._latest_by_request()[request_id]
    assert latest["state"] == "blocked"
    assert latest["blocked_reason"] == launch_request_reservation.DISPATCH_ABANDONED_REASON
    assert latest["abandon_cause"] == "lease_expired_owner_alive"


def test_a_server_launch_waiting_past_its_lease_keeps_its_dispatching_id(
    manager, monkeypatch
):
    seen: dict[str, Any] = {}

    def waiting(**kwargs: Any) -> dict[str, Any]:
        request_id = kwargs["request_id"]
        _expire_lease(manager, request_id)
        # Another caller's reconciliation, outside this launch's pinned context.
        with ThreadPoolExecutor(1) as pool:
            pool.submit(manager._reconcile_expired_starting_reservations).result(
                SAFETY_SECONDS
            )
        seen["state"] = manager._latest_by_request()[request_id]["state"]
        seen["in_flight"] = process_launcher_ext8.request_in_flight(request_id)
        return {
            "ok": False, "request_id": request_id, "task_id": kwargs["task_id"],
            "state": "blocked", "blocked_reason": "nf2861_probe",
        }

    monkeypatch.setattr(server, "_launch_task_internal", waiting)

    reply = _launch("NF2861_QUEUED")

    assert seen == {"state": "dispatching", "in_flight": True}
    assert not process_launcher_ext8.request_in_flight(reply["request_id"])


DEAD_PID = 4_000_001


def _starting_row(task_id: str, request_id: str, owner_pid: int, ticks: Any) -> dict[str, Any]:
    return {
        "request_id": request_id, "task_id": task_id, "runner": RUNNER,
        "topic": TOPIC, "adapter_id": ADAPTER, "model": None, "state": "starting",
        "owner_pid": owner_pid, "owner_pid_start_ticks": ticks,
        "reservation_expires_at_epoch": (
            time.time() + launch_request_reservation.DISPATCH_RESERVATION_SECONDS
        ),
    }


def test_a_dead_owners_starting_row_holds_no_slot_within_its_lease(manager, monkeypatch):
    real_evidence = process_launcher._pid_identity_evidence

    def evidence(pid: int, ticks: Any) -> Any:
        if pid == DEAD_PID:
            return SimpleNamespace(verdict=process_launcher.PidIdentityVerdict.MISMATCH)
        return real_evidence(pid, ticks)

    monkeypatch.setattr(process_launcher, "_pid_identity_evidence", evidence)
    dead, live = "b" * 32, "c" * 32
    manager._append_event(_starting_row("NF2861_DEADOWNER", dead, DEAD_PID, "1"))
    manager._append_event(_starting_row(
        "NF2861_LIVEOWNER", live, os.getpid(), process_launcher._pid_start_ticks(os.getpid())
    ))

    active = manager._active_request_ids()

    assert dead not in active
    assert live in active


def test_an_empty_request_id_is_never_in_flight():
    with process_launcher_ext8.reservation_in_flight(""):
        assert "" not in process_launcher_ext8._IN_FLIGHT_REQUESTS
        assert not process_launcher_ext8.request_in_flight("")
        assert not process_launcher_ext8.launch_in_flight({"state": "starting"})
        assert not process_launcher_ext8.launch_in_flight(
            {"state": "starting", "request_id": ""}
        )


def test_nested_in_flight_registrations_hold_until_the_outermost_ends():
    request_id = "d" * 32
    with process_launcher_ext8.reservation_in_flight(request_id):
        with process_launcher_ext8.reservation_in_flight(request_id):
            pass
        assert process_launcher_ext8.request_in_flight(request_id)
        assert process_launcher_ext8.launch_in_flight(
            {"state": "starting", "request_id": request_id}
        )
        assert not process_launcher_ext8.launch_in_flight(
            {"state": "dispatching", "request_id": request_id}
        )
    assert not process_launcher_ext8.request_in_flight(request_id)


def test_a_launch_never_needs_the_lifecycle_lock(manager, monkeypatch):
    """Lock order is lifecycle -> launch: a held lifecycle lock blocks no launch."""

    _limit(monkeypatch, 8)
    _Lane(manager, monkeypatch, lambda _task_id: None)

    with server._TASK_LIFECYCLE_WRITE_LOCK:
        reply = _launch("NF2861_ORDER")

    assert reply["state"] == "running"
