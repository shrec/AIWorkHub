"""Provider launch slot release for terminal requests (NF-2026-02710).

``ProcessManager._active_request_ids`` is the one place every admission caller
counts live requests.  A reviewer whose ``provider_spawn_committed`` row is
judged live (long-lived MCP owner with progress, provider pid dead) kept its
slot after the attempt ended blocked, because the terminal row is not always
the latest row of the *same* request id (``_blocked`` mints a fresh one), and a
lingering provider pid in ``_live`` was counted without looking at the ledger.

``released_request_ids`` answers, from the projection the caller already holds
and with no further I/O, which requests are provably over.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from . import process_event_ledger

REVIEWER_TOPIC = "quality_review"

# Failure terminals are owned by the ledger; a reviewer additionally ends at
# ``done`` / ``review_ready`` (a worker row in those states is not a release).
_REVIEWER_ONLY_TERMINAL_STATES = frozenset({"done", "review_ready"})


def is_terminal_event(event: Mapping[str, Any]) -> bool:
    """Whether one ledger row says its request is over."""

    state = event.get("state")
    if not isinstance(state, str):
        return False
    state = state.strip().lower()
    if state in process_event_ledger._FAILURE_TERMINAL_STATES:
        return True
    return state in _REVIEWER_ONLY_TERMINAL_STATES and event.get("topic") == REVIEWER_TOPIC


def _event_time(event: Mapping[str, Any]) -> datetime | None:
    """The row's timezone-aware timestamp, or None when unreadable (fail closed)."""

    raw = event.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def released_request_ids(
    latest: Mapping[str, Mapping[str, Any]], *, spawn_state: str
) -> set[str]:
    """Requests in ``latest`` that no longer hold a process slot.

    * a request whose own latest row is terminal (this also drops a lingering
      provider pid of that request; reaping it is out of scope);
    * a ``spawn_state`` reviewer row superseded by a terminal reviewer row of
      the same card (same ``task_id``) written strictly AFTER it, under any
      request id.  A terminal row of an earlier attempt, of another card, or
      with an unreadable timestamp never frees a slot.
    """

    released: set[str] = set()
    newest_terminal: dict[str, datetime] = {}
    spawned: list[tuple[str, Mapping[str, Any]]] = []
    for request_id, event in latest.items():
        if is_terminal_event(event):
            released.add(request_id)
            task_id = event.get("task_id")
            stamp = _event_time(event)
            if (
                event.get("topic") == REVIEWER_TOPIC
                and isinstance(task_id, str)
                and task_id
                and stamp is not None
                and (task_id not in newest_terminal or stamp > newest_terminal[task_id])
            ):
                newest_terminal[task_id] = stamp
        elif event.get("state") == spawn_state:
            spawned.append((request_id, event))
    for request_id, event in _superseded_spawns(spawned, newest_terminal):
        released.add(request_id)
    return released


def _superseded_spawns(
    spawned: Iterable[tuple[str, Mapping[str, Any]]],
    newest_terminal: Mapping[str, datetime],
) -> Iterable[tuple[str, Mapping[str, Any]]]:
    for request_id, event in spawned:
        task_id = event.get("task_id")
        stamp = _event_time(event)
        if (
            event.get("topic") == REVIEWER_TOPIC
            and isinstance(task_id, str)
            and stamp is not None
            and task_id in newest_terminal
            and newest_terminal[task_id] > stamp
        ):
            yield request_id, event


# NF-2026-02709: every reviewer-preparation timeout names its site.  The prefix
# stays ``quality_review_preparation_timeout`` so ``startswith`` consumers hold.
# These helpers serve ``process_launcher_quality_reviewer.prepared_quality_review``
# through an in-body import, so that moved body's free names stay its seams.
QUALITY_REVIEW_PREP_TIMEOUT_ERROR = "quality_review_preparation_timeout"


def _close_prep_phase(flight: Any, now: float) -> None:
    """Credit the time since the last progress tick to the phase that tick began.

    The caller holds ``flight.condition``.  Phases come from the fixed set
    ``_build_quality_review_packet`` reports, so the map stays bounded.
    """
    phase = flight.last_phase
    started = flight.last_progress_at
    if phase is None or started is None:
        return
    flight.phase_seconds[phase] = flight.phase_seconds.get(phase, 0.0) + max(
        0.0, now - started
    )


def _rounded_phase_seconds(flight: Any) -> dict[str, float]:
    """Per-phase build seconds, rounded for evidence (caller holds the condition)."""
    return {phase: round(seconds, 3) for phase, seconds in flight.phase_seconds.items()}


def _prep_timeout_reply(
    self: Any,
    site: str,
    flight: Any | None,
    *,
    elapsed_seconds: float,
    stall_window_seconds: float | None,
    hard_cap_seconds: float,
    now: float,
) -> dict[str, Any]:
    """Name the timeout site, its limits and what the build was doing.

    When ``flight`` is given the caller holds ``flight.condition`` so the
    snapshot (``build_still_running`` especially) is consistent with the wait
    that just expired.  ``build_still_running`` true means the build keeps
    running in its own thread and a later call reuses its cached packet.
    """
    last_phase: str | None = None
    last_progress_age: float | None = None
    phase_seconds: dict[str, float] = {}
    running = False
    if flight is not None:
        running = not flight.done
        last_phase = flight.last_phase
        if flight.last_progress_at is not None:
            last_progress_age = round(max(0.0, now - flight.last_progress_at), 3)
        phase_seconds = _rounded_phase_seconds(flight)
    return {
        "ok": False,
        "error": f"{QUALITY_REVIEW_PREP_TIMEOUT_ERROR}:{site}",
        "site": site,
        "elapsed_seconds": round(max(0.0, elapsed_seconds), 3),
        "last_progress_phase": last_phase,
        "last_progress_age_seconds": last_progress_age,
        "phase_seconds": phase_seconds,
        "active_builders": int(self._QUALITY_REVIEW_PREP_ACTIVE_BUILDERS),
        "build_still_running": running,
        "stall_window_seconds": stall_window_seconds,
        "hard_cap_seconds": hard_cap_seconds,
    }


def _await_prep_flight(
    self: Any,
    flight: Any,
    site: str,
    *,
    call_started: float,
    stall_window_seconds: float,
    clock: Any,
) -> dict[str, Any]:
    """Wait for ``flight`` while it reports progress; name the site on timeout.

    The deadline is ``stall_window_seconds`` after the LATER of this call's
    start and the build's last progress tick, never beyond
    ``_QUALITY_REVIEW_PREP_HARD_CAP_SECONDS`` after this call's start.  A
    progress tick does not notify the condition: the waiter wakes at the
    deadline it last computed and re-derives it from the newest tick.
    """
    hard_cap_seconds = float(self._QUALITY_REVIEW_PREP_HARD_CAP_SECONDS)
    hard_deadline = call_started + hard_cap_seconds
    with flight.condition:
        while not flight.done:
            last = flight.last_progress_at
            anchor = call_started if last is None else max(call_started, last)
            now = clock()
            remaining = min(anchor + stall_window_seconds, hard_deadline) - now
            if remaining <= 0:
                return _prep_timeout_reply(
                    self,
                    site,
                    flight,
                    elapsed_seconds=now - call_started,
                    stall_window_seconds=stall_window_seconds,
                    hard_cap_seconds=hard_cap_seconds,
                    now=now,
                )
            flight.condition.wait(timeout=remaining)
        result = flight.result
    if result is None:  # a done flight always carries a result; fail closed
        return {"ok": False, "error": "quality_review_preparation_result_missing"}
    return result
