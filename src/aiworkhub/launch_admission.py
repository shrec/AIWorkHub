"""Launch admission: wait for capacity instead of failing the card.

A launch refused for host memory or the concurrency cap says nothing about the
card.  A deferred reviewer thread therefore waits here, in a process-wide
priority queue (reviewers before workers, first come first served within a
rank), and a direct worker launch stamps its still-pending card so the
transient-retry reconciler relaunches it; the MCP server thread never waits.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from . import task_store

WAIT_SECONDS_ENV = "AIWORKHUB_LAUNCH_ADMISSION_WAIT_SECONDS"
DEFAULT_WAIT_SECONDS = 1800
DEFAULT_POLL_SECONDS = 5
# Cadence at which a deferred card is offered back to the reconciler; the wait
# itself ends when capacity frees, not after a fixed number of tries.
DEFERRED_RETRY_AFTER_SECONDS = 30

MEMORY_REFUSAL_PREFIX = "memory_launch_capacity_denied:"
CONCURRENCY_REFUSAL = "concurrency_limit_reached"
# ProcessManager._provider_launch_refusal: "<prefix><provider key>:<limit>".  The
# slot frees when a run of that provider ends, so the card waits, not blocks.
PROVIDER_LIMIT_REFUSAL_PREFIX = "provider_launch_limit_reached:"
EXPIRED_REASON = "admission_wait_expired"
OUTRANKED_REASON = "admission_outranked_by_queued_reviewer"

_RANKS = {"reviewer": 0, "worker": 1}

_lock = threading.Lock()
_waiters: list["_Waiter"] = []
_sequence = itertools.count()


class _Waiter:
    __slots__ = ("rank", "sequence")

    def __init__(self, rank: int) -> None:
        self.rank = rank
        self.sequence = next(_sequence)

    def order(self) -> tuple[int, int]:
        return (self.rank, self.sequence)


def configured_wait_seconds() -> float:
    raw = os.environ.get(WAIT_SECONDS_ENV, "").strip()
    if not raw:
        return float(DEFAULT_WAIT_SECONDS)
    try:
        value = float(raw)
    except ValueError:
        return float(DEFAULT_WAIT_SECONDS)
    # inf would park a reviewer thread for good; nan compares false to everything.
    return max(0.0, value) if math.isfinite(value) else float(DEFAULT_WAIT_SECONDS)


def await_memory_admission(
    *,
    kind: str,
    probe: Callable[[], Mapping[str, Any]],
    wait_seconds: float,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Block until ``probe`` admits this waiter or ``wait_seconds`` elapses.

    Only the head waiter (lowest rank, then earliest arrival) may take an
    admission, so a freed slot goes to the highest-priority waiter.  Every
    return path, including an exception from ``probe``, removes the waiter.
    ``wait_seconds <= 0`` is exactly one probe, refused unprobed while a
    higher-ranked waiter is queued so a direct launch cannot take its slot.
    """
    if kind not in _RANKS:
        raise ValueError(f"unknown_admission_kind:{kind}")
    if wait_seconds <= 0:
        with _lock:
            outranked = any(w.rank < _RANKS[kind] for w in _waiters)
        if outranked:
            return {
                "admit": False,
                "retryable": True,
                "reason": OUTRANKED_REASON,
                "waited_seconds": 0.0,
            }
        return {**probe(), "waited_seconds": 0.0}
    waiter = _Waiter(_RANKS[kind])
    started = monotonic()
    with _lock:
        _waiters.append(waiter)
    last: Mapping[str, Any] | None = None
    try:
        while True:
            with _lock:
                is_head = min(_waiters, key=_Waiter.order) is waiter
            if is_head:
                last = probe()
                if last.get("admit") is True:
                    return {**last, "waited_seconds": round(monotonic() - started, 3)}
            waited = monotonic() - started
            if waited >= wait_seconds:
                return {
                    **(last or {}),
                    "admit": False,
                    "retryable": True,
                    "reason": EXPIRED_REASON,
                    "waited_seconds": round(waited, 3),
                }
            sleep(max(0.0, min(poll_seconds, wait_seconds - waited)))
    finally:
        with _lock:
            _waiters.remove(waiter)


def is_admission_refusal(reason: str) -> bool:
    return (
        reason == CONCURRENCY_REFUSAL
        or reason.startswith(MEMORY_REFUSAL_PREFIX)
        or reason.startswith(PROVIDER_LIMIT_REFUSAL_PREFIX)
    )


def admission_reason(reason: str) -> str:
    if not reason.startswith(MEMORY_REFUSAL_PREFIX):
        return reason
    try:
        detail = json.loads(reason[len(MEMORY_REFUSAL_PREFIX):])
    except ValueError:
        return "memory_capacity_insufficient"
    named = detail.get("reason") if isinstance(detail, dict) else None
    return str(named) if named else "memory_capacity_insufficient"


def defer_card(
    repo: Path | str,
    task_id: str,
    runner: str,
    reason: str,
    *,
    request_id: str = "",
) -> tuple[bool, str]:
    """Stamp the pending card for reconciler relaunch; never raises.

    ``request_id`` (NF-2026-02411) is the queued request's id; it is stored on
    ``transient_retry.request_id`` so the relaunch can link back to it.
    """
    try:
        return task_store.mark_admission_deferred(
            repo,
            task_id,
            runner=runner,
            reason=admission_reason(reason),
            retry_after_seconds=DEFERRED_RETRY_AFTER_SECONDS,
            request_id=request_id,
        )
    except (task_store.TaskStoreError, sqlite3.Error, OSError, ValueError) as exc:
        return False, f"admission_deferral_failed:{type(exc).__name__}"


def queued_receipt_fields(reason: str) -> dict[str, Any]:
    return {
        "retryable": True,
        "retry_after_seconds": DEFERRED_RETRY_AFTER_SECONDS,
        "admission_reason": admission_reason(reason),
    }


QUEUED_STATE = "admission_queued"
QUEUE_POSITION_BASIS = "retry_not_before_order"
RELAUNCH_RECONCILER = "transient_retry_reconciler"
START_NOTIFICATION_TOOL = "aiworkhub_agent_task_status"


def waits_for(reason: str) -> dict[str, str]:
    """The admission resource a capacity refusal ``reason`` waits on; ``unknown`` otherwise."""
    if reason == CONCURRENCY_REFUSAL:
        resource = "concurrency_slot"
    elif reason.startswith(PROVIDER_LIMIT_REFUSAL_PREFIX):
        resource = "provider_slot"
    elif reason.startswith(MEMORY_REFUSAL_PREFIX):
        resource = "host_memory"
    else:
        resource = "unknown"
    return {"resource": resource, "reason": admission_reason(reason)}


def queue_position(repo: Path | str, task_id: str) -> tuple[int | None, int, str]:
    """``(1-based position, queue length, error)``; position ``None`` when unknown."""
    try:
        queue = task_store.admission_deferred_queue(repo)
    except (task_store.TaskStoreError, sqlite3.Error, OSError, ValueError) as exc:
        return None, 0, f"admission_queue_unreadable:{type(exc).__name__}"
    for index, entry in enumerate(queue, start=1):
        if entry["task_id"] == task_id:
            return index, len(queue), ""
    return None, len(queue), "task_not_in_admission_queue"


def normalize_queued_reply(repo: Path | str, reply: dict[str, Any]) -> dict[str, Any]:
    """An ``admission_queued`` launch reply as a non-failure; others unchanged."""
    if reply.get("state") != QUEUED_STATE:
        return reply
    task_id = str(reply.get("task_id") or "")
    position, length, error = queue_position(repo, task_id)
    return {
        **reply,
        "ok": True,
        "queued": True,
        "waits_for": waits_for(str(reply.get("blocked_reason") or "")),
        "queue_position": position,
        "queue_length": length,
        "queue_position_basis": QUEUE_POSITION_BASIS,
        **({"queue_position_error": error} if error else {}),
        "relaunch": {
            "automatic": True,
            "by": RELAUNCH_RECONCILER,
            "interval_seconds": DEFERRED_RETRY_AFTER_SECONDS,
        },
        "start_notification": {"tool": START_NOTIFICATION_TOOL, "task_id": task_id},
    }


# NF-2026-03203: a full counter names the requests that hold its slots.
SLOT_HOLDERS_MAX = 16
SLOT_HOLDER_TEXT_MAX = 128


def slot_holders(
    active: "set[str] | frozenset[str]",
    latest: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, str]]:
    """Holders of the launch slots, oldest ``since`` first, at most ``SLOT_HOLDERS_MAX``.

    ``active`` is the set ``ProcessManager._active_request_ids`` computed and
    ``latest`` the latest ledger row per request id.  A holder without a row, or
    a row without a field, reads as an empty string rather than raising.
    """

    def text(value: Any) -> str:
        return ("" if value is None else str(value))[:SLOT_HOLDER_TEXT_MAX]

    holders: list[dict[str, str]] = []
    for request_id in active:
        row = latest.get(request_id)
        row = row if isinstance(row, Mapping) else {}
        holders.append({
            "request_id": text(request_id),
            "task_id": text(row.get("task_id")),
            "state": text(row.get("state")),
            "since": text(row.get("timestamp")),
        })
    holders.sort(key=lambda holder: (holder["since"], holder["request_id"]))
    return holders[:SLOT_HOLDERS_MAX]
