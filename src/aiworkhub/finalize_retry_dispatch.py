"""Detached dispatch for ``aiworkhub_agent_retry_finalization`` (NF-2026-02099).

The MCP tool used to run the whole retried finalization -- declared
validations, quality gates, cleanup -- inside the tool call. A finalize that
stalled froze the manager seat for 30+ minutes and nothing reported progress or
failure. The contract here:

* Admission (identity, retryability, seal, receipt refresh, card transition and
  the ``finalizing`` row) is still decided before the call returns, so every
  refusal reaches the caller with the request unchanged.
* Once the retry is admitted -- ``mark_admitted`` is called right after the
  ``finalizing`` row is published under a live finalizer heartbeat -- the
  caller gets a receipt. The finalize keeps running on an owned daemon thread;
  its terminal review is the callback and its heartbeat carries the progress.
* A finalize that settles inside ``SETTLE_GRACE_SECONDS`` is answered with its
  terminal outcome instead of a receipt; nothing is ever killed or abandoned
  because of elapsed time.
* At most one retry per request is in flight per process. A duplicate call gets
  a receipt naming the live one rather than queueing behind the request lock.
* A ``finalizing`` row is reclaimed only on positive evidence that its
  finalizer died (``abandoned_finalizer_state``), never by wall-clock waiting.

The retry's admission body stays on ``ProcessManager``; the post-admission
settle (``settle_admitted``), the liveness classification and the shared
``finalize_failed`` recorder (``record_finalizer_failed``) live here so
``process_launcher.py`` keeps its ratchet headroom. They read every
``process_launcher`` name through a lazy module import, so a
``monkeypatch.setattr(process_launcher, ...)`` still reaches them.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

_LOG = logging.getLogger(__name__)

# Ceiling on the synchronous admission phase. Admission is bounded work (the
# request lock is taken non-blocking), so this only guards the MCP call against
# a pathological filesystem; a retry still pending admission is reported by
# receipt, never cancelled.
ADMISSION_WAIT_SECONDS = 30.0
# How long an admitted finalize may take to settle before the caller is
# answered with a receipt instead of the terminal outcome.
SETTLE_GRACE_SECONDS = 2.0
RECEIPT_SCHEMA_ID = "aiworkhub.finalization_retry_receipt.v1"
_ERROR_MAX_CHARS = 500


class _Retry:
    """One dispatched retry: its admission/settlement signals and outcome.

    ``cancel`` is the NF-2026-02478 cooperative-cancellation signal: set (with
    ``fence_reason``) when the request is fenced as hung, it makes the running
    validation kill its own child tree and unwind. ``claim_epoch`` is the
    finalizer claim epoch this retry's ``finalizing`` row was published under
    (``None`` until admitted); only a verdict on exactly that epoch cancels it.
    """

    __slots__ = (
        "request_id", "task_id", "admitted", "settled", "done", "result",
        "cancel", "fence_reason", "claim_epoch", "after_release",
    )

    def __init__(self, request_id: str, task_id: str) -> None:
        self.request_id = request_id
        self.task_id = task_id
        self.admitted = False
        self.settled = threading.Event()  # admitted or done
        self.done = threading.Event()
        self.result: dict[str, Any] | None = None
        self.cancel = threading.Event()
        self.fence_reason = ""
        self.claim_epoch: int | None = None
        # NF-2026-03023: work to run once this retry's in-flight slot is released.
        self.after_release: Callable[[], Any] | None = None


_GUARD = threading.Lock()
# Bounded by the number of concurrently retried requests: an entry lives
# exactly as long as its dispatch thread runs.
_IN_FLIGHT: dict[str, _Retry] = {}
_CURRENT = threading.local()


class FinalizationCancelled(Exception):
    """NF-2026-02478: this thread's finalization was fenced and must unwind.

    Deliberately neither ``OSError`` nor ``subprocess.TimeoutExpired``: the
    validation loop turns those into rows and continues, a cancel must not.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"finalization_cancelled:{reason}"[:_ERROR_MAX_CHARS])
        self.reason = str(reason)


def in_flight(request_id: str) -> bool:
    """Whether a dispatched retry of ``request_id`` is still running here."""
    with _GUARD:
        return request_id in _IN_FLIGHT


def wait_idle(timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for every dispatched finalization here to settle.

    ``True`` once none is in flight. Never cancels or abandons one: a caller
    that owns a scope (a test's monkeypatches, an orderly shutdown) uses it so
    no detached finalization (NF-2026-02608) outlives that scope.
    """
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        with _GUARD:
            pending = list(_IN_FLIGHT.values())
        if not pending:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        pending[0].done.wait(remaining)


def cancel_in_flight(request_id: str, reason: str, *, claim_epoch: int | None) -> bool:
    """Ask the dispatched retry of ``request_id`` judged at ``claim_epoch`` to stop.

    ``True`` when that exact attempt runs here. A retry admitted under another
    epoch (a newer one dispatched after the verdict), one not yet admitted, or
    an unknown ``claim_epoch`` is never cancelled.

    Never kills a thread or this process: the retry's validation runner polls
    the event, terminates only its own child tree and unwinds the thread
    through its ``finally`` blocks (request lock, ``_IN_FLIGHT`` entry).
    """
    if type(claim_epoch) is not int:
        return False
    with _GUARD:
        live = _IN_FLIGHT.get(request_id)
        if live is None or live.claim_epoch != claim_epoch:
            return False
        if not live.cancel.is_set():
            live.fence_reason = str(reason)[:300]
            live.cancel.set()
        return True


def current_cancel_event() -> threading.Event | None:
    """The cancel signal of the dispatched retry running on this thread, else ``None``."""
    retry = getattr(_CURRENT, "retry", None)
    return retry.cancel if retry is not None else None


def raise_if_cancelled() -> None:
    """Raise :class:`FinalizationCancelled` when this thread's retry was fenced."""
    retry = getattr(_CURRENT, "retry", None)
    if retry is not None and retry.cancel.is_set():
        raise FinalizationCancelled(retry.fence_reason)


def mark_admitted(request_id: str, claim_epoch: int | None = None) -> None:
    """Signal that the running retry published its ``finalizing`` row.

    ``claim_epoch`` is the finalizer claim epoch that row carries: the
    identity a later hung verdict must name to cancel this retry. Only the
    dispatch thread that owns ``request_id`` can signal; a direct,
    undispatched call of the retry body is a no-op.
    """
    retry = getattr(_CURRENT, "retry", None)
    if retry is not None and retry.request_id == request_id:
        with _GUARD:
            retry.claim_epoch = claim_epoch if type(claim_epoch) is int else None
        retry.admitted = True
        retry.settled.set()


def receipt(request_id: str, task_id: str, *, admitted: bool, already_in_flight: bool) -> dict[str, Any]:
    """The immediate answer for a retry whose outcome arrives as a callback."""
    return {
        "ok": True,
        "schema_id": RECEIPT_SCHEMA_ID,
        "request_id": request_id,
        "task_id": task_id,
        "state": "finalizing" if admitted else "admission_pending",
        "deferred": True,
        "finalization_retry_dispatched": True,
        "already_in_flight": already_in_flight,
        "provider_relaunched": False,
        "workspace_retained": True,
        # Not yet admitted: a later refusal is only logged, so no callback is
        # promised and the caller polls the task status instead.
        "outcome_delivery": "terminal_review_callback" if admitted else "poll_task_status",
        "error": "",
    }


def _run_detached(retry: _Retry, run: Callable[[], dict[str, Any]]) -> None:
    _CURRENT.retry = retry
    try:
        from . import host_heavy_slots

        # NF-2026-02567: set once at entry, so every slotted stage of this retry
        # queues for a host slot with its start time, not each stage's arrival.
        with host_heavy_slots.priority(time.time()):
            result = run()
    except Exception as exc:  # noqa: BLE001 -- the owned thread must always settle
        _LOG.exception("finalization retry crashed request_id=%s", retry.request_id)
        result = {
            "ok": False,
            "request_id": retry.request_id,
            "task_id": retry.task_id,
            "error": f"finalization_retry_crashed:{type(exc).__name__}:{exc}"[:_ERROR_MAX_CHARS],
        }
    finally:
        _CURRENT.retry = None
    retry.result = result
    with _GUARD:
        if _IN_FLIGHT.get(retry.request_id) is retry:
            del _IN_FLIGHT[retry.request_id]
    retry.done.set()
    retry.settled.set()
    if not result.get("ok"):
        # Every non-ok outcome is logged, admitted or not: a refusal that lands
        # after the caller already got its receipt must never be dropped.
        _LOG.warning(
            "finalization retry ended request_id=%s admitted=%s state=%s error=%s",
            retry.request_id, retry.admitted, result.get("state"), str(result.get("error") or "")[:200],
        )
    after_release, retry.after_release = retry.after_release, None
    if after_release is not None:
        # NF-2026-03023: the in-flight slot is free, so the automatic receipt
        # refresh's own ``retry_finalization`` dispatches a fresh retry.
        try:
            after_release()
        except Exception:  # noqa: BLE001 -- the owned thread must always end
            _LOG.exception("receipt auto-refresh crashed request_id=%s", retry.request_id)


def dispatch(request_id: str, task_id: str, run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run ``run`` (the synchronous retry body) detached; answer promptly.

    Returns the body's own result when it settles before admission (every
    refusal) or within ``SETTLE_GRACE_SECONDS`` of admission, else a receipt.
    """
    with _GUARD:
        live = _IN_FLIGHT.get(request_id)
        if live is not None:
            if live.task_id and task_id and live.task_id != task_id:
                # A request belongs to exactly one task: a duplicate naming a
                # different task is refused, never answered with a receipt
                # that mislabels the live retry. An empty task_id (an after-exit
                # event that carried none) is unknown, not different: it joins.
                return {
                    "ok": False,
                    "request_id": request_id,
                    "task_id": task_id,
                    "error": (
                        f"finalization_retry_task_identity_mismatch:in_flight_task_id={live.task_id}"
                    )[:_ERROR_MAX_CHARS],
                }
            if live.cancel.is_set():
                # NF-2026-02478: the live finalizer was fenced and is unwinding;
                # say so instead of a bare already_in_flight=true.
                return {
                    **receipt(request_id, live.task_id, admitted=live.admitted, already_in_flight=True),
                    "ok": False,
                    "state": "cancelling",
                    "cancelling": True,
                    "finalization_retry_dispatched": False,
                    "finalization_end_reason": live.fence_reason,
                    "outcome_delivery": "poll_task_status",
                    "error": f"finalization_retry_cancelling:{live.fence_reason}"[:_ERROR_MAX_CHARS],
                }
            # The live retry's own admission, read under the guard: a duplicate
            # of a retry still pending admission is told exactly that.
            return receipt(
                request_id, live.task_id, admitted=live.admitted, already_in_flight=True
            )
        retry = _Retry(request_id, task_id)
        _IN_FLIGHT[request_id] = retry
    thread = threading.Thread(
        target=_run_detached,
        args=(retry, run),
        name=f"aiworkhub-retry-finalize-{request_id[:8]}",
        daemon=True,
    )
    try:
        thread.start()
    except RuntimeError as exc:
        with _GUARD:
            _IN_FLIGHT.pop(request_id, None)
        return {
            "ok": False,
            "request_id": request_id,
            "task_id": task_id,
            "error": f"finalization_retry_dispatch_failed:{exc}"[:_ERROR_MAX_CHARS],
        }
    retry.settled.wait(ADMISSION_WAIT_SECONDS)
    if retry.admitted:
        retry.done.wait(SETTLE_GRACE_SECONDS)
    if retry.done.is_set() and retry.result is not None:
        return dict(retry.result)
    return receipt(request_id, task_id, admitted=retry.admitted, already_in_flight=False)


def _finalizer_section(latest: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(status record, finalizer section)`` the supervisor status file holds now."""
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    status_now = pl.read_supervisor_status(Path(str(latest.get("supervisor_status_path") or "")))
    section = status_now.get(pl.FINALIZER_STATUS_SECTION)
    return status_now, section if isinstance(section, dict) else {}


def finalizer_event_fields(heartbeat: Any) -> dict[str, Any]:
    """NF-2026-03187: the identity of the process that runs this finalization."""
    ident = heartbeat.identity
    fields: dict[str, Any] = {
        "finalizer_pid": ident.get("pid"),
        "finalizer_pid_start_ticks": ident.get("pid_start_ticks"),
    }
    return fields


def reclaimed_finalizer_fields(latest: dict[str, Any]) -> dict[str, Any]:
    """The dead finalizer a reclaim names; read BEFORE the new heartbeat overwrites it."""
    dead = _finalizer_section(latest)[1]
    return {
        "reclaimed_finalizer_pid": dead.get("pid"),
        "reclaimed_finalizer_pid_start_ticks": dead.get("pid_start_ticks"),
    }


def abandoned_finalizer_state(latest: dict[str, Any]) -> str:
    """Classify a ``finalizing`` row's finalizer: ``abandoned``, ``unknown`` or ``live``.

    The admission lock is released before the finalize runs, so holding it
    proves nothing about a ``finalizing`` row. Only positive evidence of death
    reclaims one (``abandoned``): the row's finalizer section names an exact
    pid/start-ticks identity that no longer matches a process. A missing or
    malformed section, or a live finalizer whose heartbeat merely went stale,
    is ``unknown`` and refused with the request unchanged; a live, beating one
    is ``live`` and not retryable. Liveness decides, never elapsed time.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    status_now, section = _finalizer_section(latest)
    finalizer_pid = section.get("pid")
    finalizer_ticks = section.get("pid_start_ticks")
    if (
        # A pid <= 0 names no process at all (0/-1 address process groups),
        # so its mismatch is not evidence of death.
        type(finalizer_pid) is int
        and finalizer_pid > 0
        and type(finalizer_ticks) is int
        and not pl._pid_matches(finalizer_pid, finalizer_ticks)
    ):
        return "abandoned"
    if not pl.finalizer_liveness(latest, status_now):
        return "unknown"
    return "live"


# NF-2026-02275: the explicit reasons a ``finalizing`` row is ended with when
# nothing can settle it any more.
FINALIZER_DEAD_REASON = "finalize_failed:finalizer_dead"
VALIDATION_HUNG_REASON = "validation_failed:validation_hung"
# Every declared validation command is bounded by its ``max_row_seconds``
# backstop (default ``worker_workspace.MAX_VALIDATION_SECONDS``) and they run
# in sequence, so a validating phase older than ``total`` such backstops plus
# this grace has outlived every limit the validator enforces; a progress stamp
# older than the stall window plus this grace is hung as well (NF-2026-02486).
VALIDATION_DEADLINE_GRACE_SECONDS = 300.0
# NF-2026-02479: building the combined validation tree is its own phase, so the
# per-command deadline above starts only when the declared commands start. A
# materializing finalizer is judged by progress, never by a wall clock: it
# stamps ``materialize_progress_at_epoch`` per overlaid file and per bounded Git
# step, and is stalled once that stamp is older than its window plus this grace.
FINALIZER_MATERIALIZING_PHASE = "materializing"
MATERIALIZATION_STALLED_REASON = "finalize_failed:materialization_stalled"
MATERIALIZATION_STALL_GRACE_SECONDS = 300.0
# Reasons decided while the finalizer is alive and still holds the request lock.
_LIVE_FINALIZER_REASONS = frozenset({VALIDATION_HUNG_REASON, MATERIALIZATION_STALLED_REASON})


def materialization_stall_seconds() -> float:
    """The progress window of a materializing finalizer (NF-2026-02479).

    The longest stretch between two progress stamps is one bounded Git step,
    so the window is that step's enforced timeout: a Git step still inside its
    own limit is never reported stalled.
    """
    from .worker_workspace import WORKTREE_CREATE_TIMEOUT_SECONDS

    return float(WORKTREE_CREATE_TIMEOUT_SECONDS)


def _active_heartbeat() -> Any:
    """This thread's active finalizer heartbeat, else ``None``.

    Read from the already-loaded launcher only: a process that never imported
    it (a worker sandbox running Git) has no finalizer and pays no import.
    """
    import sys

    pl = sys.modules.get(f"{__package__}.process_launcher")
    if pl is None:
        return None
    return getattr(pl._FinalizerHeartbeat._active, "heartbeat", None)


def note_materializing(total: int) -> None:
    """Enter the materializing phase on this thread's finalizer (no-op without one).

    NF-2026-02567: the first call also fixes the finalization's host-slot priority
    epoch (:func:`finalization_slot_epoch`), so every slotted stage after it --
    declared rows, the neighbour hold, the host stage -- queues with one epoch.
    """
    heartbeat = _active_heartbeat()
    if heartbeat is not None:
        heartbeat.materialize_progress_at = time.time()
        if getattr(heartbeat, "slot_epoch", None) is None:
            heartbeat.slot_epoch = heartbeat.materialize_progress_at
        heartbeat.note(FINALIZER_MATERIALIZING_PHASE, total)


def finalization_slot_epoch() -> float | None:
    """This thread's finalization start as a host-slot priority epoch, else ``None``.

    Read by ``host_heavy_slots.current_epoch`` when no explicit ``priority`` block
    is open; it lives exactly as long as the finalizer heartbeat.
    """
    epoch = getattr(_active_heartbeat(), "slot_epoch", None)
    return epoch if type(epoch) is float else None


def note_validating(total: int) -> None:
    """Enter the validating phase: the per-command deadline starts here."""
    heartbeat = _active_heartbeat()
    if heartbeat is not None:
        from . import process_launcher as pl  # loaded: a heartbeat exists

        heartbeat.note(pl.FINALIZER_VALIDATING_PHASE, total)


# NF-2026-02604: an optional sub-stage published NEXT TO ``phase``, never as a
# ``phase`` value, so the hung/stall judgment (keyed on ``phase``) is unchanged.
FINALIZER_STAGE_NEIGHBOURS_WAITING_SLOT = "neighbours_waiting_slot"
FINALIZER_STAGE_NEIGHBOURS_RUNNING = "neighbours_running"
FINALIZER_STAGE_BASE_RED_RERUN = "base_red_rerun"
FINALIZER_STAGES = frozenset({
    FINALIZER_STAGE_NEIGHBOURS_WAITING_SLOT,
    FINALIZER_STAGE_NEIGHBOURS_RUNNING,
    FINALIZER_STAGE_BASE_RED_RERUN,
})


def note_stage(
    stage: str,
    total: int = 0,
    *,
    slots_held: int | None = None,
    slot_wait_seconds: float | None = None,
) -> None:
    """Publish this thread's finalizer sub-stage (no-op without a heartbeat).

    ``""`` clears it. Never touches the phase, its total or its start, so the
    deadline ``dead_finalizer_reason`` derives is the one it derived before.
    """
    heartbeat = _active_heartbeat()
    if heartbeat is not None:
        heartbeat.note_stage(
            stage, total, slots_held=slots_held, slot_wait_seconds=slot_wait_seconds
        )


def slot_wait_stage_callback() -> Callable[[int], None] | None:
    """``on_wait`` for ``host_heavy_slots.hold``: once every one of ``total`` slots
    is found held, publish ``neighbours_waiting_slot`` with ``total/total`` held.

    ``None`` without an active heartbeat, so a caller passes nothing at all.
    """
    if _active_heartbeat() is None:
        return None

    def on_wait(total: int) -> None:
        note_stage(FINALIZER_STAGE_NEIGHBOURS_WAITING_SLOT, total, slots_held=total)

    return on_wait


def note_materialization_progress() -> None:
    """Stamp progress of this thread's materializing finalizer (no-op otherwise)."""
    heartbeat = _active_heartbeat()
    if heartbeat is not None and heartbeat._phase == FINALIZER_MATERIALIZING_PHASE:
        heartbeat.materialize_progress_at = time.time()


def materializing_liveness_fields(heartbeat: Any) -> dict[str, Any]:
    """The heartbeat fields a materializing finalizer is judged by, else ``{}``."""
    if getattr(heartbeat, "_phase", "") != FINALIZER_MATERIALIZING_PHASE:
        return {}
    fields: dict[str, Any] = {"materialize_stall_seconds": materialization_stall_seconds()}
    stamp = getattr(heartbeat, "materialize_progress_at", None)
    if type(stamp) is float:
        fields["materialize_progress_at_epoch"] = stamp
    return fields


def _materialization_stall_reason(section: Mapping[str, Any], now: float) -> str:
    """``MATERIALIZATION_STALLED_REASON`` once the progress stamp outlived its window.

    Positive evidence only: an absent or malformed stamp or window answers ``""``.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module
    from . import validation_stall

    stamp = section.get("materialize_progress_at_epoch")
    window = section.get("materialize_stall_seconds")
    if (
        type(stamp) not in (int, float)
        or not 0 <= stamp <= now + pl.FINALIZER_CLOCK_SKEW_SECONDS
        or type(window) not in (int, float)
        or not 0 < window <= validation_stall.LIMIT_CEILING_SECONDS
    ):
        return ""
    stalled = now > float(stamp) + float(window) + MATERIALIZATION_STALL_GRACE_SECONDS
    return MATERIALIZATION_STALLED_REASON if stalled else ""


def finalizer_claim_epoch(events: Iterable[Mapping[str, Any]]) -> int:
    """The finalization claim epoch of a request's ledger rows (NF-2026-02275).

    The highest ``finalizer_claim_epoch`` a retry stamped, else the last
    integer ``claim_epoch``, else ``0``.
    """
    stamped: int | None = None
    claim = 0
    for event in events:
        value = event.get("finalizer_claim_epoch")
        if type(value) is int and (stamped is None or value > stamped):
            stamped = value
        value = event.get("claim_epoch")
        if type(value) is int:
            claim = value
    return claim if stamped is None else stamped


def bound_claim_epoch(current: int | None, events: Iterable[Mapping[str, Any]]) -> int:
    """``current`` when a retry already bound a claim epoch, else the ledger's."""
    return current if type(current) is int else finalizer_claim_epoch(events)


def finalizer_fence_path(manager: Any, request_id: str) -> Path:
    identity = hashlib.sha256(str(request_id).encode("utf-8")).hexdigest()
    return Path(manager.process_dir) / ".finalizer-fences" / f"{identity}.json"


def fence_finalizer(manager: Any, request_id: str, reason: str, latest: Mapping[str, Any]) -> int:
    """NF-2026-02275: every later write of this request's current finalizer is ignored.

    Answers the claim epoch it fenced (NF-2026-02478: the attempt identity).

    The fence names ``{request_id, claim_epoch}``: only a finalizer writing
    under exactly that epoch is dropped, so a retry under a fresh epoch
    (``fresh_finalizer_epoch``) is never fenced by an older end.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    stamped = latest.get("finalizer_claim_epoch")
    epoch = stamped if type(stamped) is int else finalizer_claim_epoch(
        manager._request_events(request_id)
    )
    path = finalizer_fence_path(manager, request_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pl.write_json_0600(path, {
        "request_id": request_id,
        "claim_epoch": epoch,
        "reason": str(reason)[:300],
        "fenced_at": pl._utcnow(),
    })
    return epoch


def stored_fence_epoch(manager: Any, request_id: str) -> int | None:
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    record = pl.read_supervisor_status(finalizer_fence_path(manager, request_id))
    if not isinstance(record, dict):  # absent/unreadable fence names no epoch
        return None
    epoch = record.get("claim_epoch")
    if record.get("request_id") != request_id or type(epoch) is not int:
        return None
    return epoch


def finalizer_fenced(manager: Any, request_id: str, claim_epoch: int | None) -> bool:
    """True only when the stored fence names this request at exactly ``claim_epoch``."""
    if type(claim_epoch) is not int:
        return False
    return stored_fence_epoch(manager, request_id) == claim_epoch


def fresh_finalizer_epoch(manager: Any, request_id: str) -> int:
    """A claim epoch above every epoch this request's ledger or fence has named."""
    stored = stored_fence_epoch(manager, request_id)
    current = finalizer_claim_epoch(manager._request_events(request_id))
    return max(current, stored if stored is not None else current) + 1


def active_finalizer_fenced(manager: Any, request_id: str) -> bool:
    """This thread's finalizer of ``request_id`` writes under a fenced epoch.

    A fence is checked only inside a finalization of this exact request (its
    heartbeat is this thread's active one), so no other writer -- the
    reconciler, cancel, GC -- ever pays for or trips over it.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    active = getattr(pl._FinalizerHeartbeat._active, "heartbeat", None)
    if active is None or not request_id or active._request_id != request_id:
        return False
    if getattr(manager, "process_dir", None) is None:  # a manager with no fence store
        return False
    return (
        finalizer_fence_path(manager, request_id).is_file()
        and finalizer_fenced(manager, request_id, active.claim_epoch)
    )


def fenced_transition_refusal(manager: Any, request_id: str) -> dict[str, Any] | None:
    """The card-transition answer for a fenced finalizer, else ``None``."""
    if not active_finalizer_fenced(manager, request_id):
        return None
    return {"ok": False, "finalizer_fenced": True, "stderr": "finalizer_fenced",
            "callback_enqueued": False}


def reconcile_pending_finalization(manager: Any, request_id: str, state: Any, task_id: str = "") -> int:
    """``1`` when this reconcile pass settled the pending request terminal, else ``0``.

    A finalizer that is provably dead, or whose validation outlived every
    enforced timeout, ends explicitly; anything else finalizes as before --
    detached (NF-2026-02608), so a finalize still running after the settle
    grace counts as not finalized for this pass and is seen terminal later.
    """
    from . import core  # lazy, like process_launcher: keeps this module import-light
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    ended = end_if_finalizer_dead(manager, request_id) if state == "finalizing" else None
    if ended is None and state == "finalizing" and not core.writes_allowed():
        # NF-2026-02417: a write-gated process must not fall through to the
        # generic finalizer for a dead or hung finalizer's row: that path would
        # record finalize_failed or race the hung finalizer that still holds the
        # request lock. The next write-enabled reconcile decides it.
        latest = _pending_latest(manager, request_id)
        if latest and dead_finalizer_reason(latest):
            return 0
    event = ended
    if event is None:
        event, _deferred = dispatch_after_exit_finalization(manager, request_id, task_id)
    return int(event is not None and event.get("state") in pl.TERMINAL_PROCESS_STATES)


# NF-2026-02608: the deferral a caller reports when it handed a finalization
# to the detached dispatcher (or found one already in flight) instead of
# running it on its own thread.
FINALIZATION_DISPATCHED = "finalization_dispatched"
_AFTER_EXIT_EVENT_KEY = "after_exit_event"


def dispatch_after_exit_finalization(
    manager: Any, request_id: str, task_id: str = "", *, lock_blocking: bool = True
) -> tuple[dict[str, Any] | None, str]:
    """Run ``manager._finalize_after_process_exit`` detached (NF-2026-02608).

    The reconciler scan thread and the read-only status surface must stay
    responsive, but a finalize waits for a host heavy slot and then runs the
    declared validations. It therefore goes through ``dispatch`` and its
    per-request ``_IN_FLIGHT`` registry: a second caller for the same request
    (another scan, a status poll, a manager retry) observes the live thread
    and never starts another. The finalize has no admission phase, so it is
    admitted at once and the caller waits at most ``SETTLE_GRACE_SECONDS``.

    Answers ``(event, deferred)``. A finalize that settles inside the grace
    answers exactly what the inline call returned and ``deferred`` is its own
    deferral, if any (``request_lock_busy`` for a non-blocking lock that is
    held, as the inline status call reported). One still running -- or
    already in flight -- answers ``(None, FINALIZATION_DISPATCHED)``; a
    refused dispatch answers ``(None, <its named error>)``.
    """

    def _run() -> dict[str, Any]:
        mark_admitted(request_id)
        try:
            if lock_blocking:
                event = manager._finalize_after_process_exit(request_id)
            else:
                event = manager._finalize_after_process_exit(request_id, lock_blocking=False)
        except OSError:
            if lock_blocking:
                raise
            # A concurrent finalizer owns the exact request lock; it stays
            # the only writer and this attempt changes nothing.
            return {"ok": True, _AFTER_EXIT_EVENT_KEY: None, "reconciliation_deferred": "request_lock_busy"}
        deferred = str(event.get("reconciliation_deferred") or "") if isinstance(event, dict) else ""
        return {"ok": True, _AFTER_EXIT_EVENT_KEY: event, "reconciliation_deferred": deferred}

    result = dispatch(request_id, task_id, _run)
    if _AFTER_EXIT_EVENT_KEY in result:
        return result[_AFTER_EXIT_EVENT_KEY], str(result.get("reconciliation_deferred") or "")
    if result.get("schema_id") == RECEIPT_SCHEMA_ID:
        return None, FINALIZATION_DISPATCHED
    return None, str(result.get("error") or "finalization_dispatch_failed")[:_ERROR_MAX_CHARS]


def drop_closed_writers(repo: Any, risks: list[Any]) -> list[Any]:
    """NF-2026-02276: a card closed by cancel or supersede is no writer."""
    from . import task_store

    return [
        risk for risk in risks
        if not (
            isinstance(risk, dict)
            and task_store.task_closed_by_disposal(repo, str(risk.get("task_id") or ""))
        )
    ]


def _identity_gone(pid: Any, ticks: Any) -> bool:
    """True only on positive evidence: an exact pid/start-ticks that no longer matches."""
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    return (
        type(pid) is int and pid > 0 and type(ticks) is int
        and not pl._pid_matches(pid, ticks)
    )


def _finalizer_identity(status_now: Any) -> tuple[int, int] | None:
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    if not isinstance(status_now, dict):  # unreadable/None status names no identity
        return None
    section = status_now.get(pl.FINALIZER_STATUS_SECTION)
    if not isinstance(section, dict):
        return None
    pid, ticks = section.get("pid"), section.get("pid_start_ticks")
    if type(pid) is not int or pid <= 0 or type(ticks) is not int:
        return None
    return pid, ticks


def _section_limits(
    section: Mapping[str, Any], now: float
) -> tuple[float | None, float, float] | None:
    """``(progress_at_epoch | None, stall, max_row)`` of a validating finalizer section.

    NF-2026-02486: absent ``stall_seconds``/``max_row_seconds`` fall back to the
    defaults (``validation_stall.STALL_SECONDS`` / ``MAX_VALIDATION_SECONDS``);
    an absent ``progress_at_epoch`` is ``None`` (the backstop formula alone).
    Any present-but-malformed value -- non-numeric, bool, outside
    ``(0, LIMIT_CEILING_SECONDS]`` or a stamp in the future -- answers
    ``None`` and the caller answers ``""``.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module
    from . import validation_stall
    from .worker_workspace import MAX_VALIDATION_SECONDS

    values: list[float] = []
    for key, default in (
        ("stall_seconds", validation_stall.STALL_SECONDS),
        ("max_row_seconds", MAX_VALIDATION_SECONDS),
    ):
        raw = section.get(key, default)
        if type(raw) not in (int, float) or not 0 < raw <= validation_stall.LIMIT_CEILING_SECONDS:
            return None
        values.append(float(raw))
    progress_at = section.get("progress_at_epoch")
    if progress_at is None:
        return None, values[0], values[1]
    if (
        type(progress_at) not in (int, float)
        or not 0 <= progress_at <= now + pl.FINALIZER_CLOCK_SKEW_SECONDS
    ):
        return None
    return float(progress_at), values[0], values[1]


def dead_finalizer_reason(latest: dict[str, Any], *, now_epoch: float | None = None) -> str:
    """Why a ``finalizing`` row can no longer settle itself, else ``""``.

    Positive evidence only; anything unreadable or ambiguous answers ``""``.
    The worker supervisor and its child must both be provably gone (exact
    pid/start-ticks no longer matching). Then:

    * the finalizer section names an exact identity that no longer matches:
      ``finalize_failed:finalizer_dead`` -- however fresh its heartbeat
      timestamp, because a beat written by a process that has since died says
      nothing about the present;
    * the finalizer is alive but its validating phase is hung:
      ``validation_failed:validation_hung``.  NF-2026-02486: with a numeric
      ``progress_at_epoch`` (the stall watchdog's last observed progress) it
      is hung once that stamp is older than ``stall_seconds`` + grace, or the
      phase outlived ``max(1, total) * max_row_seconds`` + grace; without one
      only the latter backstop applies.  A fresh heartbeat alone never
      extends either deadline.  NF-2026-02479: that deadline starts when the
      declared commands start, never during the combined-tree build;
    * the finalizer is alive but its materializing phase stopped progressing:
      ``finalize_failed:materialization_stalled`` once
      ``materialize_progress_at_epoch`` is older than
      ``materialize_stall_seconds`` + grace.  No wall-clock bound applies to
      a materializer that keeps progressing.

    A hung-but-alive validation command is handled by NF-2026-02269.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    raw_path = str(latest.get("supervisor_status_path") or "")
    if latest.get("state") != "finalizing" or raw_path in {"", "."}:
        return ""
    status_now = pl.read_supervisor_status(Path(raw_path))
    if not status_now or str(status_now.get("state") or "") in {"starting", "running"}:
        return ""
    if not _identity_gone(latest.get("pid"), latest.get("pid_start_ticks")):
        return ""
    child_pid = status_now.get("child_pid")
    if child_pid not in (None, 0, "") and not _identity_gone(
        child_pid, status_now.get("child_pid_start_ticks")
    ):
        return ""
    identity = _finalizer_identity(status_now)
    if identity is None:
        return ""
    if not pl._pid_matches(*identity):
        return FINALIZER_DEAD_REASON
    section = status_now[pl.FINALIZER_STATUS_SECTION]
    now = time.time() if now_epoch is None else now_epoch
    if section.get("phase") == FINALIZER_MATERIALIZING_PHASE:
        return _materialization_stall_reason(section, now)
    beat, elapsed, total = (
        section.get(key) for key in ("heartbeat_at_epoch", "elapsed_seconds", "total")
    )
    if (
        section.get("phase") != pl.FINALIZER_VALIDATING_PHASE
        or type(beat) not in (int, float)
        or type(elapsed) not in (int, float)
        or type(total) is not int
        or not 0 <= elapsed <= pl.FINALIZER_PROGRESS_MAX_SECONDS
        or not 0 <= total <= pl.FINALIZER_PROGRESS_MAX_TOTAL
    ):
        return ""
    limits = _section_limits(section, now)
    if limits is None:
        return ""
    progress_at, stall, max_row = limits
    # ``beat - elapsed`` is the phase start: stable while a hung finalizer's
    # heartbeat thread keeps beating, so a fresh beat cannot extend it.
    deadline = (
        float(beat) - float(elapsed)
        + max(1, total) * max_row
        + VALIDATION_DEADLINE_GRACE_SECONDS
    )
    if progress_at is not None:
        # NF-2026-02486: a progress stamp decides "hung" by liveness evidence --
        # the watchdog's last observed progress, never the heartbeat's own
        # timestamp -- and the backstop above still bounds a busy phase.
        deadline = min(deadline, progress_at + stall + VALIDATION_DEADLINE_GRACE_SECONDS)
    return VALIDATION_HUNG_REASON if now > deadline else ""


def _pending_latest(manager: Any, request_id: str) -> dict[str, Any]:
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    events = manager._request_events(request_id)
    if not events:
        return {}
    return {**manager._event_identity(events), **pl.split_lifecycle_tail(events)[0]}


def finalization_stall_report(
    latest: Mapping[str, Any], *, now_epoch: float | None = None
) -> dict[str, Any] | None:
    """A ``finalizing`` request whose finalizer stopped progressing, else ``None``.

    NF-2026-02526: unlike :func:`dead_finalizer_reason` this asks nothing of
    the supervisor state or of any pid -- a live in-MCP finalizer or a host
    validation phase still qualifies.  The finalizer section's
    ``progress_at_epoch`` (the stall watchdog's last observed progress) is
    judged against its ``stall_seconds`` through :func:`_section_limits`; the
    request is reported once that stamp is older than the window plus
    :data:`VALIDATION_DEADLINE_GRACE_SECONDS`.  No stamp, a fresh stamp, or any
    unreadable/malformed input answers ``None``.  Pure: never writes.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    try:
        if not isinstance(latest, Mapping) or latest.get("state") != "finalizing":
            return None
        raw_path = str(latest.get("supervisor_status_path") or "")
        if raw_path in {"", "."}:
            return None
        status_now = pl.read_supervisor_status(Path(raw_path))
        section = status_now.get(pl.FINALIZER_STATUS_SECTION) if isinstance(status_now, dict) else None
        if not isinstance(section, dict):
            return None
        now = time.time() if now_epoch is None else float(now_epoch)
        limits = _section_limits(section, now)
    except Exception:  # noqa: BLE001 -- unreadable evidence reports nothing, never a verdict
        return None
    if limits is None:
        return None
    progress_at, stall, _max_row = limits
    if progress_at is None:
        return None
    if now <= progress_at + stall + VALIDATION_DEADLINE_GRACE_SECONDS:
        return None
    return {
        "request_id": str(latest.get("request_id") or ""),
        "task_id": str(latest.get("task_id") or ""),
        "phase": str(section.get("phase") or ""),
        "stall_seconds": stall,
        "progress_at_epoch": progress_at,
        "stalled_for_seconds": round(now - progress_at, 3),
    }


MAX_STALLED_FINALIZATION_SCAN = 512


def stalled_finalizations(manager: Any, *, now_epoch: float | None = None) -> list[dict[str, Any]]:
    """:func:`finalization_stall_report` over the ``finalizing`` requests (read-only).

    The same rows the reconcile path enumerates (``_latest_by_request`` in
    state ``finalizing``), in request-id order, at most
    :data:`MAX_STALLED_FINALIZATION_SCAN` of them.  A ledger that cannot be
    read raises; the caller fails closed.
    """
    finalizing = sorted(
        request_id
        for request_id, event in manager._latest_by_request().items()
        if isinstance(event, Mapping) and event.get("state") == "finalizing"
    )[:MAX_STALLED_FINALIZATION_SCAN]
    reports: list[dict[str, Any]] = []
    for request_id in finalizing:
        report = finalization_stall_report(
            _pending_latest(manager, request_id), now_epoch=now_epoch
        )
        if report is not None:
            reports.append(report)
    return reports


def end_if_finalizer_dead(manager: Any, request_id: str) -> dict[str, Any] | None:
    """End a ``finalizing`` row whose finalizer cannot settle it, else ``None``.

    A dead finalizer released the request lock with its process, so its fence
    is decided under that lock (taken non-blocking; contention means a live
    finalizer owns it and nothing is changed). The lock is then released and
    the candidate the dead finalizer left is re-finalized through the same
    retry path ``agent_retry_finalization`` uses, under a fresh claim epoch:
    a sealed diff that validates reaches review, anything else fails. A hung
    finalizer still holds the lock, so ``validation_hung`` (and, NF-2026-02479,
    ``materialization_stalled``) is decided without it -- the fence written
    first makes every later write of that finalizer a no-op -- and recorded
    ``finalize_failed``.
    """
    from . import core  # lazy, like process_launcher: keeps this module import-light
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    if not core.writes_allowed():
        # A write-gated process cannot re-finalize: retry_finalization would
        # refuse with write_gate_closed and the refusal would be recorded as
        # finalize_failed. Leave the row finalizing for a write-enabled reconcile.
        return None
    latest = _pending_latest(manager, request_id)
    reason = dead_finalizer_reason(latest) if latest else ""
    if not reason:
        return None
    if reason in _LIVE_FINALIZER_REASONS:
        return _end_finalization(manager, request_id, latest, reason)
    try:
        with manager._request_lock(request_id, blocking=False):
            latest = _pending_latest(manager, request_id)
            reason = dead_finalizer_reason(latest) if latest else ""
            if reason != FINALIZER_DEAD_REASON:
                return None if not reason else _end_finalization(manager, request_id, latest, reason)
            fence_finalizer(manager, request_id, reason, latest)
    except (pl.AdvisoryLockTimeout, BlockingIOError):
        return None
    return _refinalize_dead_finalizer(manager, request_id, latest, reason)


def _refinalize_dead_finalizer(
    manager: Any, request_id: str, latest: dict[str, Any], reason: str
) -> dict[str, Any]:
    """Re-run the retry-finalization path for a fenced dead finalizer.

    Only a refusal (the retry was never admitted) falls back to
    ``finalize_failed``; an admitted retry settles the card itself.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    task_id = str(latest.get("task_id") or "")
    result = manager.retry_finalization(request_id, task_id) if task_id else {
        "ok": False, "error": "request_identity_missing",
    }
    if result.get("ok") or result.get("already_in_flight"):
        return {**result, "finalization_end_reason": reason}
    events = manager._request_events(request_id)
    tail = pl.split_lifecycle_tail(events)[0] if events else {}
    if tail.get("state") in pl.TERMINAL_PROCESS_STATES:
        return tail
    refusal = str(result.get("error") or "")
    extra = {"finalization_retry_refused": refusal[:300]}
    settled, lost_refusal = _settle_lost_worker(manager, request_id, latest, events, refusal)
    if settled is not None:
        return settled
    if lost_refusal:
        extra["lost_worker_settle_refused"] = lost_refusal[:300]
    return _record_end(manager, request_id, latest, events, reason, extra)


# The refusal ``ProcessManager.retry_finalization`` answers when the supervisor
# never recorded a successful worker exit.
RETRY_WORKER_NOT_SUCCESSFUL = "finalization_retry_worker_not_successful"


def _settle_lost_worker(
    manager: Any,
    request_id: str,
    latest: dict[str, Any],
    events: list[dict[str, Any]],
    refusal: str,
) -> tuple[dict[str, Any] | None, str]:
    """NF-2026-03387: settle a dead finalizer's lost worker as ``process_lost``.

    ``(terminal row, "")`` once ``restart_recovery.mark_lost`` blocked the card
    with the measured attempt delta and one manager callback -- the same code a
    lost worker without a finalizer goes through. ``(None, "")`` when this is
    not that case (another refusal, or a quality reviewer) and ``(None, why)``
    when the settle itself was refused, so the caller still ends the request.
    The request lock was released before the fence, so ``mark_lost`` takes it
    itself and reads the card's own claim epoch, never the fence's.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module
    from . import restart_recovery  # lazy: it imports process_launcher too

    if refusal != RETRY_WORKER_NOT_SUCCESSFUL:
        return None, ""
    row = {**manager._event_identity(events), **latest, "request_id": request_id}
    if row.get("topic") == restart_recovery._REVIEWER_TOPIC:
        return None, ""
    try:
        refused = restart_recovery.mark_lost(manager, row, dead_finalizer=True)
    except Exception as exc:  # noqa: BLE001 -- the request must never stay open
        refused = f"{type(exc).__name__}:{exc}"
    if refused:
        return None, refused
    settled = pl.split_lifecycle_tail(manager._request_events(request_id))[0]
    if settled.get("state") in pl.TERMINAL_PROCESS_STATES:
        return settled, ""
    return None, "lost_worker_row_not_terminal"


def _end_finalization(
    manager: Any, request_id: str, latest: dict[str, Any], reason: str
) -> dict[str, Any]:
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    fenced_epoch = fence_finalizer(manager, request_id, reason, latest)
    # NF-2026-02478: a hung finalizer of this process holds the request lock
    # and its dispatch entry; ask exactly the fenced attempt to stop so it
    # unwinds and releases both (a newer retry is never cancelled).
    cancel_in_flight(request_id, reason, claim_epoch=fenced_epoch)
    events = manager._request_events(request_id)
    tail = pl.split_lifecycle_tail(events)[0]
    if tail.get("state") in pl.TERMINAL_PROCESS_STATES:
        return tail  # the finalizer settled between the verdict and the fence
    return _record_end(manager, request_id, latest, events, reason, {})


def _record_end(
    manager: Any,
    request_id: str,
    latest: dict[str, Any],
    events: list[dict[str, Any]],
    reason: str,
    extra: dict[str, Any],
) -> dict[str, Any]:
    code = latest.get("exit_code")
    return record_finalizer_failed(
        manager,
        request_id,
        code if type(code) is int else None,
        {**manager._event_identity(events), **extra, "finalization_end_reason": reason},
        reason,
        0,
        time.monotonic(),
    )


def _cancel_death_evidence(latest: dict[str, Any]) -> tuple[bool, int | None]:
    """``(provably_dead, live_finalizer_pid)`` for a pending request.

    Positive evidence only: either ``dead_finalizer_reason`` names the end,
    or the supervisor is provably gone, the recorded child (if any) is
    provably gone and the finalizer section is absent or provably gone.
    Unreadable/None status, a missing path, a live or unknown supervisor,
    child or finalizer all answer "not dead".
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    raw_path = str(latest.get("supervisor_status_path") or "")
    if raw_path in {"", "."}:
        return False, None
    status_now = pl.read_supervisor_status(Path(raw_path))
    if not isinstance(status_now, dict) or not status_now:
        return False, None
    identity = _finalizer_identity(status_now)
    if identity is not None and pl._pid_matches(*identity):
        return False, identity[0]
    if dead_finalizer_reason(latest):
        return True, None
    if str(status_now.get("state") or "") in {"starting", "running"}:
        return False, None
    if not _identity_gone(latest.get("pid"), latest.get("pid_start_ticks")):
        return False, None
    child_pid = status_now.get("child_pid")
    if child_pid not in (None, 0, "") and not _identity_gone(
        child_pid, status_now.get("child_pid_start_ticks")
    ):
        return False, None
    if pl.FINALIZER_STATUS_SECTION in status_now and identity is None:
        return False, None  # a present but unreadable section is unknown
    return True, None


def cancel_pending_finalization(manager: Any, request_id: str, reason: str) -> dict[str, Any]:
    """``agent_cancel_task`` for a request in ``FINALIZATION_PENDING_STATES``.

    Proceeds only on positive death evidence (``_cancel_death_evidence``);
    a provably alive finalizer keeps the refusal, naming its pid, and every
    unknown keeps it too. The request lock -- released by its holder's death
    -- is then taken non-blocking; held means a finalizer still owns the
    writer boundary and the request is unchanged. Under it the request is
    fenced, its card released as ``cancelled`` and the cancel recorded. A
    failed release is reported ``ok=False``, never ``cancelled``.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    def refusal(state: Any, finalizer_pid: int | None) -> dict[str, Any]:
        return {
            "ok": False,
            "request_id": request_id,
            "state": state,
            "blocked_reason": "finalization_pending",
            "finalizer_alive": finalizer_pid is not None,
            "finalizer_pid": finalizer_pid,
        }

    latest = _pending_latest(manager, request_id)
    dead, alive_pid = _cancel_death_evidence(latest) if latest else (False, None)
    if not dead:
        return refusal(latest.get("state"), alive_pid)
    try:
        with manager._request_lock(request_id, blocking=False):
            latest = _pending_latest(manager, request_id)
            state = latest.get("state")
            if state in pl.TERMINAL_PROCESS_STATES:
                return {"ok": True, "request_id": request_id, "state": state, "idempotent_noop": True}
            dead, alive_pid = _cancel_death_evidence(latest)
            if not dead or state not in pl.FINALIZATION_PENDING_STATES:
                return refusal(state, alive_pid)
            cancel_reason = f"finalizer_dead_cancel:{reason}"[:300]
            task_id = str(latest.get("task_id") or "")
            runner = str(latest.get("runner") or "")
            if not task_id or not runner:
                return {"ok": False, "request_id": request_id, "state": state,
                        "release_transition_ok": False, "stderr": "request_identity_missing"}
            fence_finalizer(manager, request_id, cancel_reason, latest)
            release = pl.task_engine.mark_terminal_failure(
                manager.repo, task_id, runner, "cancelled",
                evidence={"request_id": request_id, "reason": cancel_reason,
                          "cancelled_from_state": state},
                request_id=request_id,
            )
            if not isinstance(release, dict) or not release.get("ok"):
                release = release if isinstance(release, dict) else {}
                return {
                    "ok": False,
                    "request_id": request_id,
                    "state": state,
                    "finalizer_fenced": True,
                    "release_transition_ok": False,
                    "stderr": str(
                        release.get("stderr") or release.get("stdout") or "release_transition_failed"
                    )[:500],
                }
            event = manager._retention_event({
                **manager._event_identity(manager._request_events(request_id)),
                "request_id": request_id,
                "state": "cancelled",
                "reason": cancel_reason,
                "cancelled_from_state": state,
                "finished_at": pl._utcnow(),
                "finalizer_fenced": True,
                "release_transition_ok": True,
                "callback_enqueued": bool(release.get("callback_enqueued")),
                **pl.terminal_failure_classification.terminal_event_authority(
                    state="cancelled", exit_code=None, error=cancel_reason
                ),
            }, disposition="retained_in_place")
            return {
                "ok": True,
                "request_id": request_id,
                "state": event.get("state"),
                "cancelled_from_state": state,
                "finalizer_fenced": True,
                "release_transition_ok": True,
            }
    except (pl.AdvisoryLockTimeout, BlockingIOError):
        return refusal(latest.get("state"), None)


def record_finalizer_failed(
    manager: Any,
    request_id: str,
    supervisor_returncode: int | None,
    event_identity: dict[str, Any],
    error: str,
    finalize_attempts: int,
    finalization_started: float,
) -> dict[str, Any]:
    """Decide a finalize that cannot settle itself as ``finalize_failed``.

    Moves the card through ``mark_terminal_failure`` (which enqueues the
    manager callback) and records the matching retained terminal event.
    Shared by the exhausted ``ProcessManager._finalize_after_process_exit``
    and the detached finalization retry (``settle_admitted``).
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module
    from . import process_launcher_ext12 as _cancel_gate

    if active_finalizer_fenced(manager, request_id):
        # NF-2026-02275: a fenced (cancelled or ended) finalizer never moves the card.
        return {**event_identity, "request_id": request_id, "finalizer_fenced": True, "recorded": False}
    events = manager._request_events(request_id)
    tail = pl.split_lifecycle_tail(events)[0]
    if tail.get("state") == "review_ready" or (
        tail.get("state") == "accepted" and tail.get("accepted") is True
    ):
        # NF-2026-01680: a request that already SUCCEEDED (e.g. an accepted
        # reviewer) keeps that decision; a late exhausted finalize appends no
        # terminal row over it and moves no card, so no callback is enqueued
        # either. Any other tail (exited, failed, ...) still moves the card.
        return {
            **tail,
            "request_id": request_id,
            "skipped_decided_tail": True,
            "recorded": False,
        }
    task_id = str(event_identity.get("task_id") or "")
    runner = str(event_identity.get("runner") or "")
    release_result: dict[str, Any] = {
        "ok": False,
        "stderr": "request_identity_missing",
        "callback_enqueued": False,
    }
    if task_id and runner:
        release_result = pl.task_engine.mark_terminal_failure(
            manager.repo,
            task_id,
            runner,
            "finalize_failed",
            evidence={
                "request_id": request_id,
                "error": error[:500],
                "supervisor_returncode": supervisor_returncode,
                "finalize_attempts": finalize_attempts,
            },
            request_id=request_id,
        )
    transition_reason = str(
        release_result.get("stderr") or release_result.get("stdout") or ""
    )
    # "retries exhausted" must mean the attempt is over, not that the next
    # reconcile round begins. When the terminal transition fails because the
    # target card is no longer processing -- archived, deleted, or reclaimed
    # -- no future reconcile can move it, so terminalize as
    # ``finalize_abandoned`` (a terminal, non-re-arming state) with a named
    # cause an operator can count. Only a card that may still be processing
    # keeps ``reconcile_pending`` so its legitimate retry survives.
    abandon_cause = (
        None
        if release_result.get("ok")
        else pl._finalizer_card_not_processing(transition_reason)
    )
    if release_result.get("ok"):
        terminal_state = "finalize_failed"
        error_detail = error
        pl.unlink_if_regular(manager._terminal_authority_grant_path(request_id))
    elif abandon_cause is not None and _cancel_gate.reserved_launch_cancelled(manager, request_id):
        # NF-2026-03320: nothing failed here. The manager cancelled a launch that
        # held no card yet, so the row says so instead of naming a finalizer fault.
        terminal_state = "cancelled"
        error_detail = f"{_cancel_gate.CANCELLED_BEFORE_CLAIM}:cancel_marker"
    elif abandon_cause is not None:
        terminal_state = "finalize_abandoned"
        error_detail = (
            error + ":finalize_abandoned:" + abandon_cause + ":" + transition_reason
        )
    else:
        terminal_state = "reconcile_pending"
        error_detail = error + ":terminal_transition_failed:" + transition_reason
    return manager._retention_event({
        **event_identity,
        "request_id": request_id,
        "state": terminal_state,
        "worker_terminal_state": (
            terminal_state
            if terminal_state in {"finalize_abandoned", "cancelled"}
            else "finalize_failed"
        ),
        "exit_code": supervisor_returncode,
        "finished_at": pl._utcnow(),
        "finalizer_abandoned": terminal_state == "finalize_abandoned",
        "release_transition_ok": bool(release_result.get("ok")),
        "callback_enqueued": bool(release_result.get("callback_enqueued")),
        "finalization_duration_ms": round(
            (time.monotonic() - finalization_started) * 1000.0, 3
        ),
        **pl.terminal_failure_classification.terminal_event_authority(
            state=terminal_state, exit_code=supervisor_returncode, error=error_detail[:500]
        ),
    }, disposition="retained_in_place")


def settle_admitted(manager: Any, request_id: str, task_id: str) -> dict[str, Any]:
    """Settle an admitted retry, then re-enter a drift-only failure once (NF-2026-03023).

    ``_finalize_isolated_request`` is called here directly, so the one
    automatic receipt refresh ``_finalize_after_process_exit`` and
    ``finalize_validation_replay`` already apply never ran for a retried
    finalization: a drift left ``finalize_failed`` until a manual retry. The
    refresh is routed through ``toolchain_authority.auto_refresh_drifted_receipt``
    (one definition: tamper codes and ``AUTO_REFRESH_LIMIT`` stay its own).
    """
    result = _settle_admitted_once(manager, request_id, task_id)
    from . import toolchain_authority  # lazy: keep this module's import graph flat

    if toolchain_authority.finalization_receipt_drift_code(result):
        retry = getattr(_CURRENT, "retry", None)
        if retry is not None and retry.request_id == request_id:
            # This dispatch's in-flight slot is still held: re-entering
            # ``retry_finalization`` now would only get an ``already_in_flight``
            # receipt. ``_run_detached`` runs it once the slot is released.
            retry.after_release = lambda: toolchain_authority.auto_refresh_drifted_receipt(
                manager, result
            )
        else:
            toolchain_authority.auto_refresh_drifted_receipt(manager, result)
    return result


DATABASE_BUSY_DEFERRAL_REASON = "database_write_lease_busy"


def is_contended_database(exc: BaseException) -> bool:
    """True for a CONTENDED task database only (NF-2026-03369): a write-lease wait that
    timed out, or an ``sqlite3.OperationalError`` that says locked or busy.

    It proves nothing about the candidate, so a finalize defers it instead of ending
    ``finalize_failed``. An ``OSError`` or any other exception is a deterministic fault
    and keeps its terminal outcome: re-running a whole validation for it is not wanted.
    """
    from . import db_writer  # lazy: keep this module's import graph flat

    if isinstance(exc, db_writer.WriteLeaseTimeout):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        text = str(exc).lower()
        return "locked" in text or "busy" in text
    return False


def database_deferral_budget_left(manager: Any, request_id: str) -> bool:
    """Same finite budget ``_finalize_after_process_exit`` spends, counted on the request.

    The detached retry records no deferral of its own: the reconciler pass that picks
    the row up records each one, so a row that keeps hitting a contended database
    still settles as ``finalize_failed`` once that budget is spent.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    used = sum(
        1 for prior in manager._request_events(request_id) if prior.get("finalizer_transient_deferral")
    )
    return used < pl.FINALIZER_TRANSIENT_DEFERRAL_BUDGET


def _settle_admitted_once(manager: Any, request_id: str, task_id: str) -> dict[str, Any]:
    """Run an admitted retry's finalize and end its ``finalizing`` row truthfully.

    Past admission the finalize is detached, so a raise or a run with no
    terminal event must still end the row truthfully. It is decided
    ``finalize_failed`` (manager callback enqueued) by the same recorder
    ``_finalize_after_process_exit`` uses once exhausted. That wrapper itself
    is not reused: it re-runs the finalize and carries out the auto-return that
    ``retry_finalization`` already owns. Its deferral signals are honoured
    exactly as it honours them: a contended request lock, an unknown pid
    identity or a pending bridge cancellation proves nothing about the
    candidate, so the row is left for the reconciler and never terminalized.
    """
    from . import process_launcher as pl  # lazy: process_launcher imports this module

    finalization_started = time.monotonic()
    deferred_reason = ""
    try:
        event = manager._finalize_isolated_request(request_id, 0)
        failure = "" if event is not None else "finalization_retry_no_terminal_event"
    except FinalizationCancelled as exc:
        # NF-2026-02478: the fence already recorded this request's end
        # (validation_hung); the cancelled finalizer unwinds and records nothing.
        cancelled_events = manager._request_events(request_id)
        return {
            "ok": False,
            "request_id": request_id,
            "task_id": task_id,
            "state": (
                str(pl.split_lifecycle_tail(cancelled_events)[0].get("state") or "")
                if cancelled_events
                else ""
            ),
            "finalization_cancelled": True,
            "finalization_end_reason": exc.reason,
            "provider_relaunched": False,
            "workspace_retained": True,
            "error": str(exc)[:_ERROR_MAX_CHARS],
        }
    except pl._BridgeCancellationDeferred:
        event, failure, deferred_reason = None, "", "bridge_cancellation_pending"
    except pl._PidIdentityUnknownDeferred:
        event, failure, deferred_reason = None, "", "pid_identity_unknown"
    except pl.AdvisoryLockTimeout:
        event, failure, deferred_reason = None, "", "request_lock_busy"
    except Exception as exc:  # noqa: BLE001 -- the detached finalize must settle
        event = None
        if is_contended_database(exc) and database_deferral_budget_left(manager, request_id):
            # NF-2026-03369: a held write lease is contention, not a verdict on the candidate.
            failure, deferred_reason = "", DATABASE_BUSY_DEFERRAL_REASON
        else:
            failure = (
                f"finalization_retry_crashed:{type(exc).__name__}:"
                f"{pl.exception_text_with_site(exc)}"
            )
    if deferred_reason:
        deferred_events = manager._request_events(request_id)
        return {
            "ok": False,
            "request_id": request_id,
            "task_id": task_id,
            "state": (
                str(pl.split_lifecycle_tail(deferred_events)[0].get("state") or "")
                if deferred_events
                else ""
            ),
            "reconciliation_deferred": deferred_reason,
            "provider_relaunched": False,
            "workspace_retained": True,
            "error": f"finalization_retry_deferred:{deferred_reason}",
        }
    if event is None:
        settled = manager._request_events(request_id)
        if not settled or str(pl.split_lifecycle_tail(settled)[0].get("state") or "") != "finalizing":
            return {
                "ok": False,
                "request_id": request_id,
                "task_id": task_id,
                "error": failure[:_ERROR_MAX_CHARS],
            }
        event = record_finalizer_failed(
            manager, request_id, 0, manager._event_identity(settled), failure, 1, finalization_started
        )
    return {
        "ok": str(event.get("state") or "") == "review_ready",
        "request_id": request_id,
        "task_id": task_id,
        "state": event.get("state"),
        "provider_relaunched": False,
        "workspace_retained": event.get("workspace_retained"),
        "error": event.get("error") or failure[:_ERROR_MAX_CHARS],
    }
