"""Launch-side bound on in-process reviewer Source Graph prewarms (NF-2026-00027).

A reviewer reservation reads as a live prewarm while its latest phase is
``reviewer_source_graph_prewarm_started`` and its owner -- the long-lived MCP
server -- is alive.  That alone kept a hung build, or a launcher that left
without retiring the phase, "live" for the whole server lifetime: its launch
owner waited forever and the row held a launch slot past its reservation
deadline.  Three such rows filled the default queue until a restart changed the
owner pid.  Judging the row by its age instead terminalized healthy builds that
were merely slow (NF-2026-02851).  So :class:`PrewarmHeartbeat` refreshes the
row while the build is in flight, :func:`prewarm_outlived` ends it on a stale
heartbeat or past an outer bound on its total age, and :func:`wait_for_slot`
bounds how many prewarms one server runs at once.

The bound is measured.  Prewarms run as threads inside the MCP server, so they
are GIL-bound: on the 16-core owner host (12 real repository files per
candidate, k concurrent real ``prewarm_quality_review_source_graph`` threads)
the batch took 7.0 s at k=1, 10.5 s at k=2, 17.9 s at k=3, 20.8 s at k=4 and
30.2 s at k=6.  Throughput stops rising at k=2 (0.14 -> 0.19 builds/s, then
flat); every further concurrent build only stretches each build's wall time
toward the stall ceiling.  So the capacity is that plateau, reduced on a small
host so one core always stays with the interactive server.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from typing import Any, Callable, Mapping

from . import parallelism

_LOG = logging.getLogger(__name__)

CAPACITY_EXHAUSTED = "reviewer_prewarm_capacity_exhausted"
PREWARM_STARTED = "reviewer_source_graph_prewarm_started"
PREWARM_QUEUED = "reviewer_source_graph_prewarm_queued"
# Row field holding the fixed epoch the outer bound is measured from.
PREWARM_STARTED_EPOCH = "prewarm_started_epoch"
# Longest gap between two heartbeats of one in-flight prewarm.
HEARTBEAT_SECONDS = 30.0
# Measured throughput plateau of concurrent in-process prewarms (module docstring).
_MEASURED_PLATEAU = 2
# ponytail: polls the cached ledger projection; a Condition fed by the
# complete/failed publishes would wake sooner if queue latency ever matters.
_POLL_SECONDS = 0.25
# Serializes "count live prewarms, then publish started" so two launchers can
# never both take the last slot.
_SLOT_LOCK = threading.Lock()


def capacity() -> int:
    """Concurrent in-process reviewer prewarms this host admits."""

    return max(1, min(_MEASURED_PLATEAU, parallelism.get_cpu_capacity() - 1))


def _started_epoch(event: Mapping[str, Any]) -> float | None:
    """The row's fixed prewarm start, or ``None`` when absent or unreadable."""

    raw: Any = event.get(PREWARM_STARTED_EPOCH)
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value > 0.0 else None


def started_epoch_field(base: Mapping[str, Any], phase: str) -> dict[str, float]:
    """The start-epoch field a progress row for ``phase`` carries.

    A republished started row keeps the epoch its first row fixed, so a
    heartbeat can never extend the outer bound.  Other phases carry nothing.
    """

    if phase != PREWARM_STARTED:
        return {}
    carried = (
        _started_epoch(base)
        if base.get("preparation_phase") == PREWARM_STARTED
        else None
    )
    return {PREWARM_STARTED_EPOCH: time.time() if carried is None else carried}


def prewarm_outlived(
    event: Mapping[str, Any], ceiling: float, outer_bound: float = math.inf
) -> bool:
    """True once a started prewarm row lost its heartbeat or ran too long.

    The heartbeat is stale past ``ceiling`` seconds; the prewarm as a whole
    ends past ``outer_bound`` seconds from its fixed start epoch however fresh
    the heartbeat is.  A row without a readable start epoch is judged on its
    heartbeat alone: :func:`refresh_heartbeat` never refreshes such a row, so
    that age is still the prewarm's age and stays bounded by ``ceiling``.  A
    missing or malformed heartbeat is ambiguous and keeps the live reading.
    """

    now = time.time()
    started = _started_epoch(event)
    if started is not None and now - started > outer_bound:
        return True
    heartbeat: Any = event.get("preparation_heartbeat_epoch")
    try:
        return now - float(heartbeat) > ceiling
    except (TypeError, ValueError):
        return False


def heartbeat_interval(ceiling: float) -> float:
    """Seconds between beats: three fit in one stall ceiling, 30 s at most."""

    return max(0.01, min(HEARTBEAT_SECONDS, ceiling / 3.0))


def refresh_heartbeat(manager: Any, request_id: str, *, outer_bound: float) -> bool:
    """Republish a started prewarm row; ``False`` once it must not be refreshed.

    Terminalization decides under the registry lock, so the row is re-read and
    appended under that same lock: a beat can never revive a reservation that
    was terminalized, or a prewarm already past its outer bound.  An unproven
    ledger read publishes nothing and leaves the decision to the next beat.
    """

    def _decide(proven: Any) -> bool:
        if proven is None:
            return True
        event = proven[0].get(request_id) or {}
        if event.get("state") != "starting":
            return False
        if event.get("preparation_phase") != PREWARM_STARTED:
            return False
        started = _started_epoch(event)
        if started is None or time.time() - started > outer_bound:
            return False
        manager._publish_reviewer_progress(request_id, PREWARM_STARTED)
        return True

    return bool(
        manager._decide_on_proven_snapshot(
            manager._latest_by_request_stable(), _decide
        )
    )


class PrewarmHeartbeat:
    """Publish one launch's phases, beating while its prewarm phase is started.

    The started phase begins the beat and the next phase (complete, failed,
    skipped) ends it.  The launcher also calls :meth:`stop` when its thread
    leaves, which covers an exit that publishes no phase.  ``_lock`` orders
    every beat against those transitions, so no beat can land after the phase
    that retired it.  The thread is a daemon and dies with the owner process.
    """

    def __init__(
        self,
        publish: Callable[[str, str | None], None],
        refresh: Callable[[], bool],
        stall_seconds: Callable[[], float],
    ) -> None:
        self._publish = publish
        self._refresh = refresh
        self._stall_seconds = stall_seconds
        self._lock = threading.Lock()
        self._stopped: threading.Event | None = None

    def progress(self, phase: str, detail: str | None = None) -> None:
        with self._lock:
            self._retire()
            self._publish(phase, detail)
            if phase != PREWARM_STARTED:
                return
            stopped = threading.Event()
            threading.Thread(
                target=self._run,
                args=(stopped, heartbeat_interval(self._stall_seconds())),
                name="aiworkhub-reviewer-prewarm-heartbeat",
                daemon=True,
            ).start()
            self._stopped = stopped

    def stop(self) -> None:
        """End the beat; on return no further beat can be published."""

        with self._lock:
            self._retire()

    def _retire(self) -> None:
        if self._stopped is not None:
            self._stopped.set()
            self._stopped = None

    def _run(self, stopped: threading.Event, interval: float) -> None:
        while not stopped.wait(interval):
            with self._lock:
                if stopped.is_set():
                    return
                try:
                    if not self._refresh():
                        return
                except Exception:  # noqa: BLE001 -- a missed beat only ages the row
                    _LOG.warning("reviewer prewarm heartbeat failed", exc_info=True)


def wait_for_slot(
    manager: Any,
    request_id: str | None,
    progress: Callable[..., None],
    *,
    ceiling: float,
    owner_ticks: Any,
) -> str | None:
    """Publish the started phase once this server runs fewer than ``capacity()``.

    Queue with a bounded wait, never refuse at the door: the canonical review
    launches its three lenses together, and a refusal would only hand the third
    lens back to the caller to retry, while the measured plateau shows the
    batch finishes no sooner when it runs.  The wait runs in the reviewer's
    background launcher thread, never in the MCP handler.  It is bounded by
    ``ceiling``; a heartbeating prewarm keeps its slot until it completes,
    fails or outlives its bounds, which can take longer than that, so a waiter
    still without a slot by then returns the named
    ``reviewer_prewarm_capacity_exhausted`` reason.

    Counted rows are this process's live prewarms, read from the durable ledger
    through ``manager._reviewer_source_graph_prewarm_live_event``, so the count
    heals itself and no in-memory slot can leak.  Returns ``None`` once the
    started phase is published, else the refusal reason.
    """

    owner_pid = os.getpid()
    deadline = time.monotonic() + ceiling
    queued = False
    while True:
        with _SLOT_LOCK:
            in_flight = sum(
                1
                for other, event in manager._latest_by_request().items()
                if other != request_id
                and event.get("owner_pid") == owner_pid
                and event.get("owner_pid_start_ticks") == owner_ticks
                and manager._reviewer_source_graph_prewarm_live_event(event)
            )
            limit = capacity()
            if in_flight < limit:
                progress(PREWARM_STARTED)
                return None
        if time.monotonic() >= deadline:
            return (
                f"{CAPACITY_EXHAUSTED}:in_flight={in_flight}:capacity={limit}"
                f":waited={ceiling:.0f}s"
            )
        if not queued:
            queued = True
            progress(PREWARM_QUEUED, f"in_flight={in_flight}:capacity={limit}")
        time.sleep(_POLL_SECONDS)
