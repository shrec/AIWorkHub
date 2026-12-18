"""NF-2026-02719: never-launched pid-null reservations reach a terminal row.

A ``starting`` reservation that carries ``provider_launched=False`` (today the
coordinator's validation-only replay) owns no provider and no reviewer claim
epoch.  Every existing retirement path funnels into the reviewer terminal
intent, which refuses such a row as ``identity_incomplete``, and the shared
reconciliation preserves any row whose owner is the long-lived MCP server.
Such a row therefore sat in ``starting`` forever, listed in callback liveness.

Two rules close it, both ledger-only (no task-store I/O under the registry
lock), both mirrored into the caller's proven snapshot:

* :func:`retire_expired_never_launched_reservations` -- the reconciler rule.
  Once ``reservation_expires_at_epoch`` plus the existing lost-recovery grace
  has passed and the reservation shows no preparation progress (the one
  owner-progress predicate the reviewer path already uses), the row is
  terminalized with ``blocked_reason=expired_reservation``, whatever its
  ``execution_mode``.  A stuck row already in the ledger is closed on the
  first pass; this is a rule, not a migration.
* :func:`close_never_launched_requests` -- the archive/supersede rule.  The
  card decision is the authority, so no grace applies: every pid-null
  ``starting`` row of the decided card that shows no live progress (the same
  progress predicate as above) is closed at once.  A still-live reservation
  is left to the reconciler rule.

Ambiguous evidence (malformed pid, malformed or non-finite lease) always
preserves the row.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Callable, Mapping

EXPIRED_RESERVATION_REASON = "expired_reservation"
ORPHANED_RESERVATION_REASON = "orphaned_reservation"  # NF-2026-02594
DECIDED_NEVER_LAUNCHED_REASON = "task_decided_never_launched"
_TERMINAL_STATE = "blocked"
_ERROR_MAX_CHARS = 160

ParseDurablePid = Callable[[object], "tuple[int, bool]"]


def _pid_null(event: Mapping[str, Any], parse_durable_pid: ParseDurablePid) -> bool:
    """True only for a trustworthy absent pid; an ambiguous pid preserves."""

    pid, ambiguous = parse_durable_pid(event.get("pid"))
    return not pid and not ambiguous


def _append_terminal(
    manager: Any,
    latest: dict[str, dict[str, Any]],
    request_id: str,
    event: Mapping[str, Any],
    reason: str,
) -> bool:
    """Append one ledger-only terminal row and mirror it into ``latest``."""

    row = {
        "request_id": request_id,
        "task_id": event.get("task_id"),
        "runner": event.get("runner"),
        "topic": event.get("topic"),
        "adapter_id": event.get("adapter_id"),
        "state": _TERMINAL_STATE,
        "blocked_reason": reason,
        "reservation_expires_at_epoch": event.get("reservation_expires_at_epoch"),
        "execution_mode": event.get("execution_mode"),
    }
    if "provider_launched" in event:
        # Carried, never invented: a worker reservation does not record it.
        row["provider_launched"] = event["provider_launched"]
    appended = manager._append_event(row)
    if isinstance(appended, Mapping) and appended.get("recorded") is False:
        # A fenced finalizer owns this request; it writes the terminal row.
        return False
    latest[request_id] = {**event, "state": _TERMINAL_STATE, "blocked_reason": reason}
    return True


def retire_orphaned_starting_reservations(
    manager: Any,
    snapshot: tuple[dict[str, dict[str, Any]], Any],
    *,
    parse_durable_pid: ParseDurablePid,
    pid_identity_evidence: Callable[[Any, Any], Any],
    identity_mismatch: object,
) -> int:
    """Terminalize pid-null reservations whose recorded owner is proven gone.

    NF-2026-02594.  The proof is the shared PID identity evidence: MISMATCH
    means the owner pid is dead or now belongs to a process with other start
    ticks.  It overrides the lease, so the card can relaunch at once.  MATCH,
    UNKNOWN, an ambiguous pid and a legacy row without an owner all preserve
    the row for the expiry rules.  Ledger-only: no process is ever signaled.

    Reviewer rows are excluded because the reviewer reconciliation already
    applies this owner check and must record a terminal intent first.

    Runs under the caller's registry lock on a proven snapshot, and returns
    the number of rows retired.
    """

    latest, generation = snapshot
    if generation is None:
        return 0
    retired = 0
    for request_id, event in list(latest.items()):
        if event.get("state") != "starting" or event.get("topic") == "quality_review":
            continue
        if not _pid_null(event, parse_durable_pid):
            continue
        owner_pid, owner_ambiguous = parse_durable_pid(event.get("owner_pid"))
        if owner_ambiguous or not owner_pid:
            continue
        try:
            verdict = pid_identity_evidence(
                owner_pid, event.get("owner_pid_start_ticks")
            ).verdict
        except (TypeError, ValueError, OverflowError):
            # Malformed persisted identity proves nothing: preserve the row.
            continue
        if verdict is not identity_mismatch:
            continue
        if _append_terminal(manager, latest, request_id, event, ORPHANED_RESERVATION_REASON):
            retired += 1
    return retired


def retire_expired_never_launched_reservations(
    manager: Any,
    snapshot: tuple[dict[str, dict[str, Any]], Any],
    *,
    now_epoch: Callable[[], float],
    grace_seconds: Callable[[], float],
    parse_durable_pid: ParseDurablePid,
) -> int:
    """Terminalize expired ``provider_launched=False`` pid-null reservations.

    Runs under the caller's registry lock on a proven snapshot.  Returns the
    number of rows retired.  A snapshot without a proven generation retires
    nothing (a concurrent append may be hidden behind it).
    """

    latest, generation = snapshot
    if generation is None:
        return 0
    now = now_epoch()
    grace = grace_seconds()
    retired = 0
    for request_id, event in list(latest.items()):
        if event.get("state") != "starting" or event.get("provider_launched") is not False:
            continue
        if not _pid_null(event, parse_durable_pid):
            continue
        try:
            deadline = float(event.get("reservation_expires_at_epoch"))
        except (TypeError, ValueError, OverflowError):
            continue
        if not (0.0 < deadline < math.inf) or deadline + grace >= now:
            continue
        if manager._starting_owner_has_progress(event):
            continue
        if manager._reviewer_source_graph_prewarm_live_event(event):
            continue
        if _append_terminal(manager, latest, request_id, event, EXPIRED_RESERVATION_REASON):
            retired += 1
    return retired


def close_never_launched_requests(
    manager: Any, task_id: str, *, parse_durable_pid: ParseDurablePid
) -> dict[str, Any]:
    """Close every pid-null ``starting`` request of one decided card.

    The snapshot is taken outside the registry lock and re-proven inside it,
    the same boundary the reconciler uses, so a concurrent spawn commit is
    never contradicted.
    """

    task_id = str(task_id or "").strip()
    if not task_id:
        return {"state": "skipped_no_task_id", "closed": []}
    candidate = manager._latest_by_request_stable()
    with manager._lock, manager._registry_lock():
        proven = manager._resolved_reservation_snapshot(candidate)
        if proven is None or proven[1] is None:
            return {"state": "deferred_ledger_unproven", "closed": []}
        latest = proven[0]
        closed = [
            request_id
            for request_id, event in list(latest.items())
            if str(event.get("task_id") or "") == task_id
            and event.get("state") == "starting"
            # Same scope as the reconciler rule: a reviewer/worker reservation
            # keeps its own intent-backed (claim-epoch) retirement.
            and event.get("provider_launched") is False
            and _pid_null(event, parse_durable_pid)
            # A live reservation (unexpired or unreadable lease, fresh
            # preparation heartbeat, live prewarm) is never closed here; the
            # reconciler rule retires it once that progress stops.
            and not manager._starting_owner_has_progress(event)
            and not manager._reviewer_source_graph_prewarm_live_event(event)
            and _append_terminal(
                manager, latest, request_id, event, DECIDED_NEVER_LAUNCHED_REASON
            )
        ]
    return {"state": "closed", "closed": closed}


def close_never_launched_requests_after_decision(
    repo: str | Path, task_id: str
) -> dict[str, Any]:
    """Archive/supersede hook: never raises, never fails the decision.

    The decision is already committed; a failure here is reported under
    ``never_launched_close_error`` and the next reconciler pass still retires
    an expired row through :func:`retire_expired_never_launched_reservations`.
    """

    try:
        from . import process_launcher  # local import: cycle-safe

        manager = process_launcher.ProcessManager(repo=Path(repo), isolation_enabled=False)
        outcome = close_never_launched_requests(
            manager, task_id, parse_durable_pid=process_launcher._parse_durable_pid
        )
    except Exception as exc:  # noqa: BLE001 -- a courtesy close, never a gate
        return {
            "never_launched_closed": [],
            "never_launched_close_error": f"{type(exc).__name__}:{exc}"[:_ERROR_MAX_CHARS],
        }
    return {
        "never_launched_closed": outcome["closed"],
        "never_launched_close_state": outcome["state"],
    }
