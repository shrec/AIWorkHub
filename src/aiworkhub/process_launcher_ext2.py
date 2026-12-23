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
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .task_fsm import LEGAL_SOURCE_STATUSES_FOR_TERMINAL_REVIEW

EXPIRED_RESERVATION_REASON = "expired_reservation"
ORPHANED_RESERVATION_REASON = "orphaned_reservation"  # NF-2026-02594
DECIDED_NEVER_LAUNCHED_REASON = "task_decided_never_launched"
EXPIRED_DECIDED_CARD_REASON = "expired_starting_reservation_decided_card"  # NF-2026-02850
_DECIDED_STATUSES = frozenset(
    {"archived", "superseded", "finished", "completed", "accepted", "stale_already_done"}
)
_DECIDED_WORKER_STATUSES = frozenset({"superseded", "done", "accepted"})
_LIVE_STATUSES = LEGAL_SOURCE_STATUSES_FOR_TERMINAL_REVIEW  # pending/processing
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
            _note_orphaned_relaunch(manager, request_id, event)
    return retired


def _note_orphaned_relaunch(manager: Any, request_id: str, event: Mapping[str, Any]) -> bool:
    """NF-2026-03031: hand a retired orphan to the owed-relaunch drain.

    Filesystem-only (no task-store I/O under the registry lock): the drain,
    outside the lock, relaunches the card when the orphan was the auto-rework
    relaunch and drops the note otherwise.  Never raises into the retire pass.
    """

    task_id = str(event.get("task_id") or "").strip()
    if not task_id:
        return False
    try:
        from . import validation_auto_rework  # local import: cycle-safe

        return validation_auto_rework.note_orphaned_relaunch(
            Path(manager.repo), task_id, request_id,
            runner=str(event.get("runner") or ""), topic=str(event.get("topic") or ""),
        )
    except Exception:  # noqa: BLE001 -- the terminal row already committed
        return False


def _quiescent(manager: Any, event: Mapping[str, Any]) -> bool:
    """True when no preparation progress and no live prewarm keeps the row alive."""

    return not manager._starting_owner_has_progress(
        event
    ) and not manager._reviewer_source_graph_prewarm_live_event(event)


def _lease_expired(event: Mapping[str, Any], now: float, grace: float) -> bool:
    """True only for a finite positive lease that ended ``grace`` seconds ago."""

    try:
        deadline = float(event.get("reservation_expires_at_epoch"))
    except (TypeError, ValueError, OverflowError):
        return False
    return 0.0 < deadline < math.inf and deadline + grace < now


def _read_card(manager: Any, task_id: str, cards: dict[str, Any]) -> Mapping[str, Any] | None:
    """One bounded card read per task per pass; an unreadable card proves nothing."""

    if task_id not in cards:
        try:
            from . import task_store  # local import: cycle-safe

            card = task_store.get_task(manager.repo, task_id)
        except Exception:  # noqa: BLE001 -- store ambiguity fails closed
            card = None
        cards[task_id] = card if isinstance(card, Mapping) else None
    return cards[task_id]


def _card_is_decided(card: Mapping[str, Any] | None, request_id: str) -> bool:
    """NF-2026-02850: archived/superseded/finished, or owned by another request.

    A card still pending/processing on this very request is not decided,
    whatever its ``worker_status`` says.  A card that names no request and
    carries no decided status proves nothing.
    """

    if card is None:
        return False
    status = str(card.get("status") or "").strip().lower()
    named = {str(card.get(key) or "").strip() for key in ("launch_request_id", "request_id")}
    named.discard("")
    if request_id in named and status in _LIVE_STATUSES:
        return False
    if str(card.get("archived_at") or "").strip():
        return True
    worker_status = str(card.get("worker_status") or "").strip().lower()
    if status in _DECIDED_STATUSES:
        return True
    if status not in _LIVE_STATUSES and worker_status in _DECIDED_WORKER_STATUSES:
        return True
    return bool(named) and request_id not in named


def _legacy_row_expired(
    manager: Any,
    event: Mapping[str, Any],
    *,
    now: float,
    grace: float,
    parse_durable_pid: ParseDurablePid,
) -> bool:
    """Ledger-only half: an expired, quiescent legacy worker row.

    Legacy means no ``provider_launched`` and no owner.  No task-store I/O.
    """

    if event.get("state") != "starting" or event.get("topic") == "quality_review":
        return False
    if "provider_launched" in event or not _pid_null(event, parse_durable_pid):
        return False
    owner_pid, owner_ambiguous = parse_durable_pid(event.get("owner_pid"))
    if owner_pid or owner_ambiguous:
        return False
    return _lease_expired(event, now, grace) and _quiescent(manager, event)


def decided_starting_requests(
    manager: Any,
    rows: Mapping[str, Mapping[str, Any]],
    *,
    parse_durable_pid: ParseDurablePid,
) -> frozenset[str]:
    """Expired legacy rows whose card is decided (NF-2026-02850).

    Reads the task store, so call it BEFORE the registry lock.  ``rows`` is the
    caller's lock-free snapshot and is only read.  No grace applies here: the
    retire pass re-checks each row, with its grace, under the lock.
    """

    now = time.time()
    cards: dict[str, Any] = {}
    decided: set[str] = set()
    for request_id, event in list(rows.items()):
        if not _legacy_row_expired(
            manager, event, now=now, grace=0.0, parse_durable_pid=parse_durable_pid
        ):
            continue
        task_id = str(event.get("task_id") or "").strip()
        if task_id and _card_is_decided(_read_card(manager, task_id, cards), request_id):
            decided.add(request_id)
    return frozenset(decided)


def retire_expired_never_launched_reservations(
    manager: Any,
    snapshot: tuple[dict[str, dict[str, Any]], Any],
    *,
    now_epoch: Callable[[], float],
    grace_seconds: Callable[[], float],
    parse_durable_pid: ParseDurablePid,
    decided_requests: frozenset[str] | None = None,
) -> int:
    """Terminalize expired pid-null reservations that can never launch.

    Two kinds: ``provider_launched=False`` rows (``expired_reservation``) and,
    NF-2026-02850, legacy worker rows without that field or an owner whose
    request id is in ``decided_requests``
    (``expired_starting_reservation_decided_card``).  That set comes from
    :func:`decided_starting_requests`, taken before the lock; ``None`` retires
    no legacy row.  No card is read or mutated here: this runs under the
    caller's registry lock on a proven snapshot, and each legacy row is
    re-checked against it.  Returns the number of rows retired.  A snapshot
    without a proven generation retires nothing (a concurrent append may be
    hidden behind it).
    """

    latest, generation = snapshot
    if generation is None:
        return 0
    now = now_epoch()
    grace = grace_seconds()
    retired = 0
    for request_id, event in list(latest.items()):
        if event.get("state") != "starting":
            continue
        if event.get("provider_launched") is False:
            if not _pid_null(event, parse_durable_pid):
                continue
            if not _lease_expired(event, now, grace) or not _quiescent(manager, event):
                continue
            reason = EXPIRED_RESERVATION_REASON
        elif (
            decided_requests is not None
            and request_id in decided_requests
            and _legacy_row_expired(
                manager, event, now=now, grace=grace, parse_durable_pid=parse_durable_pid
            )
        ):
            reason = EXPIRED_DECIDED_CARD_REASON
        else:
            continue
        if _append_terminal(manager, latest, request_id, event, reason):
            retired += 1
    return retired


def close_never_launched_requests(
    manager: Any, task_id: str, *, parse_durable_pid: ParseDurablePid
) -> dict[str, Any]:
    """Close every pid-null ``starting`` request of one decided card.

    The snapshot is taken outside the registry lock and re-proven inside it,
    the same boundary the reconciler uses, so a concurrent spawn commit is
    never contradicted.  Besides ``provider_launched=False`` rows, an expired
    legacy worker row whose card is decided is closed too (NF-2026-02850); the
    card is read before the lock and each row is re-checked inside it.
    """

    task_id = str(task_id or "").strip()
    if not task_id:
        return {"state": "skipped_no_task_id", "closed": []}
    candidate = manager._latest_by_request_stable()
    # Phase one, lock-free: collect the legacy rows, then read their card.
    now = time.time()
    expired = {
        request_id: event.get("reservation_expires_at_epoch")
        for request_id, event in list(candidate[0].items())
        if str(event.get("task_id") or "") == task_id
        and _legacy_row_expired(
            manager, event, now=now, grace=0.0, parse_durable_pid=parse_durable_pid
        )
    }
    cards: dict[str, Any] = {}
    card = _read_card(manager, task_id, cards) if expired else None
    with manager._lock, manager._registry_lock():
        proven = manager._resolved_reservation_snapshot(candidate)
        if proven is None or proven[1] is None:
            return {"state": "deferred_ledger_unproven", "closed": []}
        latest = proven[0]
        closed: list[str] = []
        for request_id, event in list(latest.items()):
            if str(event.get("task_id") or "") != task_id or event.get("state") != "starting":
                continue
            if event.get("provider_launched") is False:
                # A reviewer/worker reservation without the field keeps its own
                # intent-backed retirement unless the legacy rule below applies.
                # A live reservation (unexpired or unreadable lease, fresh
                # preparation heartbeat, live prewarm) is never closed here; the
                # reconciler rule retires it once that progress stops.
                if not _pid_null(event, parse_durable_pid) or not _quiescent(manager, event):
                    continue
                reason = DECIDED_NEVER_LAUNCHED_REASON
            elif (
                request_id in expired
                and event.get("reservation_expires_at_epoch") == expired[request_id]
                and _legacy_row_expired(
                    manager, event, now=now, grace=0.0, parse_durable_pid=parse_durable_pid
                )
                and _card_is_decided(card, request_id)
            ):
                reason = EXPIRED_DECIDED_CARD_REASON
            else:
                continue
            if _append_terminal(manager, latest, request_id, event, reason):
                closed.append(request_id)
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
