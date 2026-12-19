"""NF-2026-02711: a launch's request id, reserved durably before provisioning.

``aiworkhub_agent_launch_task`` learned its request id only from
``ProcessManager.launch``'s reply, which arrives after preflight, project
context and worktree/runtime provisioning; a slow launch outlived the MCP call
and the only copy of the id was lost.  The server now reserves the id first
(one ``dispatching`` launch-log row written through
``ProcessManager._append_event``), returns it when the launch outlives the
reply bound, and passes it to ``ProcessManager.launch(request_id=...)`` so every
outcome of that attempt ends under it.

``dispatching`` is deliberately NOT an active process state: it holds no
process slot and is never a duplicate of the launch it reserves.  A reservation
whose owner is proven dead, or whose lease expired while its launch is not
proven still in flight in its owning process, is settled
``blocked``/``dispatch_abandoned`` by the expired-reservation reconciliation
(``ProcessManager._reconcile_expired_starting_reservations``).
"""

from __future__ import annotations

import contextvars
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

DISPATCH_RESERVATION_STATE = "dispatching"
DISPATCH_ABANDONED_REASON = "dispatch_abandoned"
# A non-failure pointer row (precedent: ``admission_relaunched``): the reserved
# id's launch succeeded under another request, named by ``successor_request_id``.
DISPATCH_ATTACHED_STATE = "dispatch_attached"
# The bound on a refusal reason persisted or echoed (one line, this many chars).
_REASON_MAX_CHARS = 200
# The lease of a launch's ``dispatching`` row, and of the ``starting`` row that
# follows it.  Past it a ``dispatching`` row is settled unless its owner is this
# live process and its launch is still in flight here (NF-2026-02861); the
# pinned launch then refuses to resurrect the settled id.
DISPATCH_RESERVATION_SECONDS = 900.0
# The terminal states a refused launch reply carries, mirrored as-is onto the
# reserved id; anything else a refusal names is recorded as ``blocked``.
_MIRRORED_REFUSAL_STATES = frozenset({"refused", "blocked", "launch_failed", "admission_queued"})
_REQUEST_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
# ``(request_id, task_id)`` of the launch attempt running in this context.
_PINNED_REQUEST_ID: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "aiworkhub_nf02711_pinned_launch_request_id", default=None
)


def pinned_request_id() -> str | None:
    """The reserved id the running launch attempt records under, else ``None``."""

    pin = _PINNED_REQUEST_ID.get()
    return pin[0] if pin is not None else None


def blocked_request_id(manager: Any, request_id: str | None, task_id: str) -> str:
    """The id a ``_blocked`` row of ``task_id`` is recorded under.

    Inside a pinned attempt of the same task, an id the launcher minted for a
    refusal of its own (no ledger row yet) yields to the reserved one, so a
    preflight refusal's reply and row carry the reserved id.  An id that
    already has rows (a claimed card's own prior request) is kept.
    """

    pin = _PINNED_REQUEST_ID.get()
    if pin is None or pin[1] != task_id:
        return request_id or uuid.uuid4().hex
    if not request_id or request_id == pin[0]:
        return pin[0]
    try:
        has_rows = bool(manager._request_events(request_id))
    except (OSError, ValueError, TypeError):
        has_rows = True  # unreadable: keep the launcher's own id
    return request_id if has_rows else pin[0]


def valid_request_id(value: object) -> bool:
    """A request id as ``uuid.uuid4().hex`` mints it: 32 lowercase hex digits."""

    return isinstance(value, str) and _REQUEST_ID_PATTERN.fullmatch(value) is not None


def bounded_reason(value: object, default: str) -> str:
    """``value``'s first line, capped at ``_REASON_MAX_CHARS``; ``default`` if empty.

    A refusal's free text can carry provider output, tracebacks or secrets, so
    only its first line, bounded, is ever persisted or echoed.
    """

    lines = str(value or "").splitlines()
    first = lines[0][:_REASON_MAX_CHARS] if lines else ""
    return first if first.strip() else default


def refusal_reason(reply: Mapping[str, Any], default: str = "launch_refused") -> str:
    """The persisted reason of a refused reply: ``blocked_reason``, else ``error``.

    Never ``stderr``; reduced by ``bounded_reason``.
    """

    return bounded_reason(reply.get("blocked_reason") or reply.get("error"), default)


def refuse_if_abandoned(
    manager: Any, request_id: str, latest: Mapping[str, Mapping[str, Any]] | None = None
) -> None:
    """Refuse a launch's first post-preflight write under an abandoned id.

    Called at the ``starting`` reservation, under the registry lock the
    expired-reservation reconciliation (``settle_abandoned_dispatches``) holds
    and on its proven snapshot ``latest``, so check and write are atomic: a
    reservation settled ``dispatch_abandoned`` during preflight is never
    resurrected by its late launch.  Raises ``LaunchRejected``; writes nothing.
    """

    from . import process_launcher as _pl

    if not request_id:
        return
    if latest is not None:
        row: Mapping[str, Any] = latest.get(request_id) or {}
    else:
        row = _request_tail(manager, request_id)[1]
    if row.get("blocked_reason") == DISPATCH_ABANDONED_REASON:
        raise _pl.LaunchRejected(f"{DISPATCH_ABANDONED_REASON}:{request_id}")


def _request_tail(manager: Any, request_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from . import process_launcher as _pl

    events = manager._request_events(request_id)
    if not events:
        return [], {}
    return events, dict(_pl.stated_lifecycle_tail(events)[0])


def reserve_dispatch(
    manager: Any,
    *,
    task_id: str,
    runner: str | None = None,
    topic: str | None = None,
    adapter_id: str | None = None,
) -> str:
    """Append the ``dispatching`` reservation row and return its fresh id.

    Raises ``OSError`` when the ledger did not record the row: an id that is
    not durable is never handed out.
    """

    from . import process_launcher as _pl

    request_id = uuid.uuid4().hex
    owner_pid = os.getpid()
    row = manager._append_event({
        "request_id": request_id,
        "task_id": str(task_id or ""),
        "runner": str(runner or ""),
        "topic": str(topic or ""),
        "adapter_id": str(adapter_id or ""),
        "state": DISPATCH_RESERVATION_STATE,
        "owner_pid": owner_pid,
        "owner_pid_start_ticks": _pl._pid_start_ticks(owner_pid),
        "reservation_expires_at_epoch": time.time() + DISPATCH_RESERVATION_SECONDS,
    })
    if not isinstance(row, Mapping) or row.get("recorded") is False:
        raise OSError("dispatch_reservation_not_recorded")
    return request_id


def _refusal(task_id: str, reason: str, request_id: str | None) -> dict[str, Any]:
    """A pre-write refusal of a pinned launch, shaped as ``_blocked`` replies."""

    from . import process_launcher as _pl

    return {
        "ok": False,
        "launch_implemented": _pl.LAUNCH_IMPLEMENTED,
        "launch_enabled": _pl.launch_gates_open(),
        "request_id": request_id,
        "task_id": task_id,
        "state": "refused",
        "blocked_reason": reason,
        "shell": False,
    }


def launch_pinned(
    manager: Any,
    request_id: object,
    launch: Callable[..., Any],
    kwargs: Mapping[str, Any],
) -> Any:
    """Run one launch attempt whose outcome rows all carry ``request_id``.

    An id that is not 32 lowercase hex, one that was never reserved for THIS
    task (its first row is not this task's ``dispatching`` reservation -- e.g.
    another task's request id), or one the reconciliation already settled as
    abandoned, is refused before any write.  The id is pinned for the attempt
    (every place the launcher would mint a fresh id reads it), and when the
    attempt returns or raises without leaving a row of its own under the id,
    its outcome is mirrored there, so the id never stays dispatching.
    """

    task_id = str(kwargs.get("task_id") or "")
    if not valid_request_id(request_id):
        return _refusal(task_id, "request_id_invalid:expected_32_lowercase_hex", None)
    pinned = str(request_id)
    events, latest = _request_tail(manager, pinned)
    first = events[0] if events else {}
    if (
        first.get("state") != DISPATCH_RESERVATION_STATE
        or str(first.get("task_id") or "") != task_id
    ):
        return _refusal(task_id, f"request_id_not_reserved:{pinned}", None)
    if latest.get("blocked_reason") == DISPATCH_ABANDONED_REASON:
        return _refusal(task_id, f"{DISPATCH_ABANDONED_REASON}:{pinned}", pinned)
    token = _PINNED_REQUEST_ID.set((pinned, task_id))
    try:
        result = launch(manager, **kwargs)
    except BaseException as exc:
        settle_unrecorded(manager, pinned, None, f"dispatch_raised:{type(exc).__name__}")
        raise
    finally:
        _PINNED_REQUEST_ID.reset(token)
    settle_unrecorded(manager, pinned, result)
    return result


def settle_unrecorded(
    manager: Any,
    request_id: str,
    result: Any,
    raised_reason: str = "",
) -> dict[str, Any] | None:
    """Mirror a finished attempt's outcome onto a still-dispatching reservation.

    A no-op once any later row exists for the id (the launch recorded its own
    outcome there).  Otherwise one row is appended: the refusal's own state and
    bounded reason (``refusal_reason``), a ``dispatch_attached`` pointer naming
    the request that carried a successful outcome (``successor_request_id``),
    or ``blocked``.  Never raises: it runs on the way out of a launch whose own
    result or exception must reach the caller.
    """

    try:
        events, latest = _request_tail(manager, request_id)
        if latest.get("state") != DISPATCH_RESERVATION_STATE:
            return None
        reply = result if isinstance(result, Mapping) else {}
        outcome_id = str(reply.get("request_id") or "")
        state = "blocked"
        if raised_reason:
            reason = raised_reason
        elif not isinstance(result, Mapping):
            reason = "dispatch_reply_invalid"
        elif reply.get("ok") is not True:
            reply_state = str(reply.get("state") or "")
            state = reply_state if reply_state in _MIRRORED_REFUSAL_STATES else "blocked"
            reason = refusal_reason(reply)
        elif outcome_id and outcome_id != request_id:
            state, reason = DISPATCH_ATTACHED_STATE, ""
        else:
            reason = "dispatch_unrecorded"
        return _append_outcome(manager, request_id, events, state, reason, outcome_id)
    except Exception:  # noqa: BLE001 - the reconciliation settles what this missed
        return None


def record_successor(manager: Any, request_id: str, successor_id: str) -> dict[str, Any] | None:
    """Point a reserved id whose attempt ended at the request that relaunched it.

    The validation-replay auto-recovery, and the reject-cap continuation's
    successor task, relaunch under a fresh id; the reserved id then names that
    successor in a ``dispatch_attached`` pointer row (no failure, as
    ``admission_relaunched``), so a caller polling it is led to the live
    launch.  Never raises.
    """

    if not successor_id or successor_id == request_id:
        return None
    try:
        events, _latest = _request_tail(manager, request_id)
        if not events:
            return None
        return _append_outcome(
            manager, request_id, events, DISPATCH_ATTACHED_STATE, "", successor_id
        )
    except Exception:  # noqa: BLE001 - the successor's own reply still reaches the caller
        return None


def _append_outcome(
    manager: Any,
    request_id: str,
    events: list[dict[str, Any]],
    state: str,
    reason: str,
    outcome_id: str,
) -> dict[str, Any]:
    identity = manager._event_identity(events)
    return manager._append_event({
        "request_id": request_id,
        "task_id": str(identity.get("task_id") or ""),
        "runner": str(identity.get("runner") or ""),
        "topic": str(identity.get("topic") or ""),
        "adapter_id": str(identity.get("adapter_id") or ""),
        "state": state,
        # A successor pointer (``dispatch_attached``) is no failure: no reason.
        **({"blocked_reason": reason[:_REASON_MAX_CHARS]} if reason else {}),
        **(
            {"successor_request_id": outcome_id}
            if outcome_id and outcome_id != request_id
            else {}
        ),
    })


def owner_identity_verdict(event: Mapping[str, Any]) -> Any:
    """The ``PidIdentityVerdict`` of a reservation row's ``owner_pid``.

    ``None`` when the row names no single owner pid or its identity cannot be
    read; ``None`` is never proof of life or death.
    """

    from . import process_launcher as _pl

    owner_pid, ambiguous = _pl._parse_durable_pid(event.get("owner_pid"))
    if not owner_pid or ambiguous:
        return None
    try:
        return _pl._pid_identity_evidence(
            owner_pid, event.get("owner_pid_start_ticks")
        ).verdict
    except (TypeError, ValueError, OverflowError):
        return None


def owner_proven_dead(event: Mapping[str, Any]) -> bool:
    """Whether the row's owner process is proven gone (identity ``MISMATCH``)."""

    from . import process_launcher as _pl

    return owner_identity_verdict(event) is _pl.PidIdentityVerdict.MISMATCH


def settle_abandoned_dispatches(manager: Any, latest: dict[str, dict[str, Any]]) -> int:
    """Settle ``dispatching`` rows whose owner is dead, or whose lease lapsed.

    Runs inside the expired-reservation reconciliation, on its proven snapshot
    and under its registry lock; settled rows are mirrored back into
    ``latest``.  A proven-live owner is bounded by
    ``DISPATCH_RESERVATION_SECONDS`` too (NF-2026-02861): its owner is the
    long-lived server, so a row its launch leaked would otherwise never settle.
    Past the lease it is kept only while its launch is still registered in
    flight in THIS process (``process_launcher_ext8.request_in_flight``); that
    launch settles the id itself when it ends (``settle_unrecorded``).  An
    unreadable identity or lease never counts as dead or expired.
    """

    from . import process_launcher as _pl
    from . import process_launcher_ext8

    settled = 0
    own = pinned_request_id()
    for request_id, event in list(latest.items()):
        # The attempt reconciling here never settles its own reservation.
        if event.get("state") != DISPATCH_RESERVATION_STATE or request_id == own:
            continue
        expired = not _pl._reservation_deadline_is_live(
            event.get("reservation_expires_at_epoch")
        )
        verdict = owner_identity_verdict(event)
        if verdict is _pl.PidIdentityVerdict.MATCH:
            if not expired or process_launcher_ext8.request_in_flight(request_id):
                continue
            cause = "lease_expired_owner_alive"
        elif verdict is _pl.PidIdentityVerdict.MISMATCH:
            cause = "owner_dead"
        elif expired:
            cause = "reservation_expired"
        else:
            continue
        row = manager._append_event({
            "request_id": request_id,
            "task_id": str(event.get("task_id") or ""),
            "runner": str(event.get("runner") or ""),
            "topic": str(event.get("topic") or ""),
            "adapter_id": str(event.get("adapter_id") or ""),
            "state": "blocked",
            "blocked_reason": DISPATCH_ABANDONED_REASON,
            "abandon_cause": cause,
        })
        if not isinstance(row, Mapping) or row.get("recorded") is False:
            continue
        latest[request_id] = dict(row)
        settled += 1
    return settled
