"""NF-2026-02861: the launch lock covers one admission decision, not a launch.

The server held one global lock across every whole launch, so eight launches
reserved together started about six minutes apart.  This module owns what
replaced that:

``TASK_LAUNCH_LOCK`` / ``decision_section``
    The lock, held only while ``ProcessManager._launch_reservation`` decides
    (concurrency slot, provider slot, duplicate task, abandoned id) and appends
    the ``starting`` row.  Order: lifecycle -> launch -> manager -> registry.
    Nothing inside takes the lifecycle lock.

``task_launch_claim``
    At most one server launch per card.  The card itself is claimed only after
    provisioning, so without this a second launch of a pending card would run
    its own preflight and record a blocker on the card the first is launching.

``reservation_in_flight`` / ``request_in_flight`` / ``launch_in_flight``
    An admitted launch holds its slot until it ends.  Its ``starting`` lease is
    finite and its owner is the long-lived server, so neither says whether the
    launch still runs; the owning process knows exactly and records it here,
    from the ``dispatching`` reservation on.

``annotate_event``
    ``lock_wait_ms``, ``lock_held_ms`` and the phase durations on the launch's
    own lifecycle rows, beside ``launch_phase_timings``.
"""

from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from typing import Any

from . import launch_phase_timing

SCHEMA_ID = "aiworkhub.launch_lock_timings.v1"
EVENT_KEY = "launch_lock_timings"
LAUNCH_IN_PROGRESS_REASON = "task_launch_in_progress"
# A launch's own ledger rows: ``dispatching``, ``starting`` and its outcome.
_ROWS_PER_LAUNCH = 3

TASK_LAUNCH_LOCK = threading.RLock()

# Guards the two registries below; only ever held for one dict operation.
_REGISTRY_GUARD = threading.Lock()
_LAUNCHING_TASKS: dict[str, str] = {}
# request id -> how many nested ``reservation_in_flight`` blocks hold it.
_IN_FLIGHT_REQUESTS: dict[str, int] = {}

_ADMISSION_PHASE = "launch_reservation"
_ADMISSION_INDEX = launch_phase_timing.PRE_CLAIM_PHASES.index(_ADMISSION_PHASE)
# The recorder's phases, in launch order, folded into the reported durations.
# ``claim`` is the admission decision, lock wait included; the card's own
# ``claim_start`` transition ends ``provisioning``.
_PHASE_GROUPS: dict[str, tuple[str, ...]] = {
    "preflight": launch_phase_timing.PRE_CLAIM_PHASES[:_ADMISSION_INDEX],
    "claim": (_ADMISSION_PHASE,),
    "provisioning": launch_phase_timing.PRE_CLAIM_PHASES[_ADMISSION_INDEX + 1 :],
}


class _LaunchLockStats:
    """One launch's lock and spawn marks, bound to its phase recorder."""

    __slots__ = ("recorder", "wait_ms", "held_ms", "claimed_at", "spawn_ms")

    def __init__(self, recorder: launch_phase_timing.LaunchPhaseRecorder) -> None:
        self.recorder = recorder
        self.wait_ms: float | None = None
        self.held_ms: float | None = None
        self.claimed_at: float | None = None
        self.spawn_ms: float | None = None


_STATS: contextvars.ContextVar[_LaunchLockStats | None] = contextvars.ContextVar(
    "aiworkhub_launch_lock_stats", default=None
)


def _launch_stats() -> _LaunchLockStats | None:
    """The running launch's stats; ``None`` outside ``ProcessManager.launch``."""

    recorder = launch_phase_timing.active()
    if recorder is None:
        return None
    stats = _STATS.get()
    if stats is None or stats.recorder is not recorder:
        stats = _LaunchLockStats(recorder)
        _STATS.set(stats)
    return stats


@contextmanager
def decision_section(
    process_lock: AbstractContextManager[Any], registry_lock: AbstractContextManager[Any]
) -> Iterator[None]:
    """Hold the launch, manager and registry locks for one admission decision.

    Waiting for any of the three counts as waiting, so contention on the
    cross-process registry lock is never reported as work done under the lock.
    A decision that has to re-snapshot the ledger leaves and re-enters, so the
    recorded wait and held times are sums over its rounds.
    """

    stats = _launch_stats()
    asked = time.perf_counter()
    with TASK_LAUNCH_LOCK, process_lock, registry_lock:
        acquired = time.perf_counter()
        try:
            yield
        finally:
            if stats is not None:
                held = time.perf_counter() - acquired
                stats.wait_ms = (stats.wait_ms or 0.0) + (acquired - asked) * 1000.0
                stats.held_ms = (stats.held_ms or 0.0) + held * 1000.0


@contextmanager
def task_launch_claim(task_id: str, request_id: str | None) -> Iterator[str | None]:
    """Claim ``task_id`` for one launch; yields ``None``, or the holder's id.

    The holder's id is ``""`` when that launch has no reserved request id.  Only
    the claiming launch releases the claim, however it ends.
    """

    with _REGISTRY_GUARD:
        holder = _LAUNCHING_TASKS.get(task_id)
        if holder is None:
            _LAUNCHING_TASKS[task_id] = request_id or ""
    if holder is not None:
        yield holder
        return
    try:
        yield None
    finally:
        with _REGISTRY_GUARD:
            _LAUNCHING_TASKS.pop(task_id, None)


def sibling_append_rounds() -> int:
    """Extra admission rounds for the launches now running in this process.

    An admission retries when the ledger moved between its snapshot and the
    lock, a bounded number of times.  Launches running in parallel append rows
    of their own in that window, so without this a burst of them refuses some
    as ``ledger_snapshot_unproven``.  A lost round needs at least one append,
    so the rows those launches append bound the rounds they can cost.
    """

    with _REGISTRY_GUARD:
        return _ROWS_PER_LAUNCH * len(_LAUNCHING_TASKS)


def launch_in_progress_reply(task_id: str, holder: str) -> dict[str, Any]:
    """The reply for a launch of a card another launch is already starting.

    Shaped as the launcher's idempotent ``already_attached`` observation: no
    task-store or ledger write, so the running launch is not disturbed.
    """

    return {
        "ok": False,
        "request_id": holder or None,
        "existing_request_id": holder or None,
        "task_id": task_id,
        "state": "already_attached",
        "blocked_reason": f"{LAUNCH_IN_PROGRESS_REASON}:{holder or 'unidentified'}",
        "idempotent": True,
        "shell": False,
    }


@contextmanager
def reservation_in_flight(request_id: str) -> Iterator[None]:
    """Mark a launch's request as running in this process until the block ends.

    Nests: the server registers the id for its whole dispatch and the admitted
    launch again for its ``starting`` reservation; the id stays registered until
    the outermost block ends.  An empty id registers nothing.
    """

    if not request_id:
        yield
        return
    with _REGISTRY_GUARD:
        _IN_FLIGHT_REQUESTS[request_id] = _IN_FLIGHT_REQUESTS.get(request_id, 0) + 1
    try:
        yield
    finally:
        with _REGISTRY_GUARD:
            remaining = _IN_FLIGHT_REQUESTS.get(request_id, 1) - 1
            if remaining > 0:
                _IN_FLIGHT_REQUESTS[request_id] = remaining
            else:
                _IN_FLIGHT_REQUESTS.pop(request_id, None)


def request_in_flight(request_id: str) -> bool:
    """Whether the launch of ``request_id`` still runs in this process.

    Any state; ``False`` for an empty id, and no proof of death either way.
    """

    if not request_id:
        return False
    with _REGISTRY_GUARD:
        return request_id in _IN_FLIGHT_REQUESTS


def launch_in_flight(event: Mapping[str, Any]) -> bool:
    """Whether ``event`` is the ``starting`` row of a launch still running here.

    ``False`` is no proof of death: another process's launch is judged by its
    owner identity and lease, as before.  A row without a request id never is.
    """

    if event.get("state") != "starting":
        return False
    return request_in_flight(str(event.get("request_id") or ""))


def mark_claimed() -> None:
    """The canonical claim committed: what follows, up to the next row, is spawn."""

    launch_phase_timing.mark_claim()
    stats = _launch_stats()
    if stats is not None and stats.claimed_at is None:
        stats.claimed_at = time.perf_counter()


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


def _report(stats: _LaunchLockStats, phases: Mapping[str, Any]) -> dict[str, Any]:
    if stats.claimed_at is not None and stats.spawn_ms is None:
        # Fixed by the first row after the claim, so a repeated row is equal.
        stats.spawn_ms = (time.perf_counter() - stats.claimed_at) * 1000.0
    phase_ms: dict[str, float | None] = {}
    for group, names in _PHASE_GROUPS.items():
        reached = [float(phases[name]) for name in names if phases.get(name) is not None]
        phase_ms[group] = _rounded(sum(reached) * 1000.0) if reached else None
    phase_ms["spawn"] = _rounded(stats.spawn_ms)
    return {
        "schema_id": SCHEMA_ID,
        "lock_wait_ms": _rounded(stats.wait_ms),
        "lock_held_ms": _rounded(stats.held_ms),
        "phase_ms": phase_ms,
    }


def annotate_event(event: dict[str, Any]) -> dict[str, Any]:
    """``launch_phase_timing.annotate_event`` plus this launch's lock timings.

    The phase recorder decides which rows are the launch's own (never the
    ``starting`` reservation, which claim binding snapshots).  A value the
    launch never reached is ``None``, never ``0``.
    """

    annotated = launch_phase_timing.annotate_event(event)
    stats = _launch_stats()
    if annotated is event or stats is None:
        return annotated
    phases = annotated[launch_phase_timing.REPLY_KEY]["phases"]
    return {**annotated, EVENT_KEY: _report(stats, phases)}
