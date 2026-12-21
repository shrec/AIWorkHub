"""NF-2026-02932: a cancelled reservation is never claimed or spawned.

``ProcessManager.cancel`` of a request still in its reservation phase (its
``starting`` row, pid 0) settles that row terminally, but the launch that
reserved it kept running and later claimed the card and spawned the worker.
This module owns the one cancel record such a launch honours and the gate the
launch passes, under the registry lock, right before ``claim_start_exact`` and
again right before spawn:

``record_reserved_cancel``
    Called by cancel, under the registry lock, for an unspawned reservation.
    Writes a durable per-request marker beside the request's other files.

``raise_if_cancelled`` / ``cancel_cause``
    The launch's re-check: the marker, or a terminal lifecycle tail for its
    own request, stops it with a named outcome and without a claim.

``abandon_cancelled_launch``
    The launch's reply for that stop.  It appends no ledger row: the cancel
    already settled the reservation, exactly once.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

SCHEMA_ID = "aiworkhub.reserved_launch_cancel.v1"
CANCELLED_BEFORE_CLAIM = "cancelled_before_claim"
CANCELLED_BEFORE_SPAWN = "cancelled_before_spawn"
MARKER_SUFFIX = ".reserved-cancel.json"
_REASON_LIMIT = 300
_DETAIL_LIMIT = 500


class LaunchCancelledBeforeClaim(Exception):
    """The launch's own reservation was cancelled; it stops without spawning.

    ``outcome`` is ``CANCELLED_BEFORE_CLAIM`` when no claim was made, or
    ``CANCELLED_BEFORE_SPAWN`` when the cancel landed after the claim.
    """

    def __init__(self, request_id: str, outcome: str, cause: str) -> None:
        super().__init__(f"{outcome}:{cause}")
        self.request_id = request_id
        self.outcome = outcome
        self.cause = cause


def marker_path(process_dir: Path | str, request_id: str) -> Path:
    """Where cancel records the reservation cancel of ``request_id``."""

    return Path(process_dir) / f"{request_id}{MARKER_SUFFIX}"


def is_unspawned_reservation(latest: Mapping[str, Any], pid: int) -> bool:
    """Whether ``latest`` is a ``starting`` reservation no provider holds yet."""

    return latest.get("state") == "starting" and not pid


def record_reserved_cancel(
    manager: Any,
    request_id: str,
    latest: Mapping[str, Any],
    pid: int,
    reason: str,
) -> dict[str, Any] | None:
    """Leave the cancel record an in-flight launch of ``request_id`` honours.

    Called by cancel under the registry lock.  ``None`` when the request is no
    unspawned reservation, or once the record is durable.  A cancel the launch
    could never see would be no cancel, so a failed write fails the cancel
    closed with ``cancel_marker_failed`` instead of finalizing the row.
    """

    if not request_id or not is_unspawned_reservation(latest, pid):
        return None
    from . import process_launcher as _pl

    path = marker_path(manager.process_dir, request_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _pl.write_json_0600(path, {
            "schema_id": SCHEMA_ID,
            "request_id": request_id,
            "task_id": latest.get("task_id"),
            "reason": str(reason or "")[:_REASON_LIMIT],
            "requested_at": datetime.now(timezone.utc).isoformat(),
        })
    except OSError as exc:
        return {
            "ok": False,
            "request_id": request_id,
            "state": latest.get("state"),
            "blocked_reason": f"cancel_marker_failed:{exc}"[:_DETAIL_LIMIT],
        }
    return None


def _marker_cause(manager: Any, request_id: str) -> str:
    """``""`` without a cancel marker for ``request_id``, else its named cause.

    An unreadable marker location counts as cancelled: a cancel nobody can
    disprove keeps the reservation from being claimed (fail closed).
    """

    try:
        marker_path(manager.process_dir, request_id).lstat()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"cancel_marker_unreadable:{type(exc).__name__}"
    return "cancel_marker"


def reserved_launch_cancelled(manager: Any, request_id: str) -> bool:
    """Whether cancel provably recorded ``request_id``'s reservation as cancelled.

    Only a marker proven present counts.  An unreadable marker location does
    not count here: this answers the duplicate guard, which must keep refusing
    a live reservation it cannot prove cancelled (fail closed).  The launch-side
    gate (``cancel_cause``) treats the same unreadable marker as cancelled.
    """

    return bool(request_id) and _marker_cause(manager, request_id) == "cancel_marker"


def cancel_cause(manager: Any, request_id: str) -> str:
    """``""`` when the launch of ``request_id`` may go on, else the named cause.

    Read under the caller's registry lock.  The marker is cancel's own record;
    a terminal lifecycle tail means somebody already settled this launch's
    reservation, and a claim after that is exactly the orphan this prevents.
    """

    if not request_id:
        return ""
    from . import process_launcher as _pl

    marker = _marker_cause(manager, request_id)
    if marker:
        return marker
    events = manager._request_events(request_id)
    if events:
        state = _pl.split_lifecycle_tail(events)[0].get("state")
        if state in _pl.TERMINAL_PROCESS_STATES:
            return f"lifecycle_terminal:{state}"
    return ""


def raise_if_cancelled(manager: Any, request_id: str, outcome: str) -> None:
    """Stop the launch of ``request_id`` if its reservation was cancelled.

    Re-reads under the registry lock cancel writes its marker under, so a
    cancel either landed before this check or sees the launch's later rows.
    """

    if not request_id:
        return
    with manager._registry_lock():
        cause = cancel_cause(manager, request_id)
    if cause:
        raise LaunchCancelledBeforeClaim(request_id, outcome, cause)


def locked_cancel_cause(manager: Any, request_id: str) -> str:
    """``cancel_cause`` under the registry lock, for the launch-failure path."""

    if not request_id:
        return ""
    with manager._registry_lock():
        return cancel_cause(manager, request_id)


def abandon_cancelled_launch(
    manager: Any,
    cancelled: LaunchCancelledBeforeClaim,
    *,
    task_id: str,
    runner: str,
    topic: str,
    adapter_id: str,
    claimed: bool,
    launch_implemented: Any,
) -> dict[str, Any]:
    """The reply of a launch stopped by its reservation's cancel.

    Never claims and never appends a ledger row.  A card this launch already
    claimed (the cancel landed between claim and spawn) is moved, once, to
    the truthful launch-failure state, so no ``processing`` card outlives a
    launch that will never spawn its worker.
    """

    detail = f"{cancelled.outcome}:{cancelled.cause}"
    claimed_task_transition = "not_claimed"
    if claimed:
        from . import process_launcher as _pl

        failed = _pl.task_engine.mark_launch_failed(
            manager.repo,
            task_id,
            runner,
            reason=detail[:_DETAIL_LIMIT],
            request_id=cancelled.request_id,
        )
        claimed_task_transition = (
            "launch_failed"
            if failed.get("ok")
            else "launch_failure_transition_failed:"
            + str(failed.get("stderr") or failed.get("stdout") or "")[:200]
        )
    return {
        "ok": False,
        "launch_implemented": launch_implemented,
        "launch_enabled": True,
        "request_id": cancelled.request_id,
        "task_id": task_id,
        "runner": runner,
        "topic": topic,
        "adapter_id": adapter_id,
        "state": "cancelled",
        "launch_outcome": cancelled.outcome,
        "blocked_reason": detail[:_DETAIL_LIMIT],
        "claimed_task_transition": claimed_task_transition,
        "provider_spawned": False,
        "shell": False,
    }
