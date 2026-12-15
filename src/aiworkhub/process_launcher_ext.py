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
