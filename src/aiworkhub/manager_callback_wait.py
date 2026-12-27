from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

# NF-2026-03169: the floor of every claimed callback lease.  A manager that
# reviews one batch longer than a shorter lease is handed the same batch again;
# a late acknowledgement is already harmless (callback_store).  Defined here and
# imported by manager_loop_wake so both claim paths hold one definition.
CALLBACK_LEASE_SECONDS = 900


# The long-poll hold.  Measured 2026-09-08 over 206 manager waits: the model
# asked for 900 s in 112 of them, the server silently clamped to 300 s, and 83
# waits (40%) came back empty, after which the manager polled by hand (240
# Bash sleeps, 83 tail -F monitors).  The cap is now a configured value that is
# negotiated against the host's own tool timeout and ALWAYS reported back, so
# the model can stop asking for what it cannot get.
CALLBACK_WAIT_MAX_SECONDS_ENV = "AIWORKHUB_CALLBACK_WAIT_MAX_SECONDS"
CALLBACK_WAIT_MAX_SECONDS_DEFAULT = 300
_CALLBACK_WAIT_MAX_SECONDS_RANGE = (1, 3600)
# Claude Code exports its per-call MCP tool timeout to the server process in
# milliseconds; a hold longer than that is a response the host will never
# read (the lease reclaim would still recover it -- safe, but a wasted turn).
CALLBACK_WAIT_HOST_TIMEOUT_MS_ENV = "MCP_TOOL_TIMEOUT"
CALLBACK_WAIT_HOST_SAFETY_SECONDS = 15
CALLBACK_WAIT_WATCH_POLL_SECONDS = 2.0
CALLBACK_WAIT_WATCH_LIMIT = 64
CALLBACK_WAIT_SNAPSHOT_LIMIT = 64
CALLBACK_WAIT_REVIEW_WAITING_LIMIT = 20
CALLBACK_WAIT_SKIPPED_STALE_LIMIT = 50
# NF-2026-01939: dead quality-reviewer cards drop out of review_waiting.
CALLBACK_WAIT_REVIEW_WAITING_SCAN_LIMIT = 500
CALLBACK_WAIT_REVIEW_CAUSE_MAX_CHARS = 200
_QUALITY_REVIEW_TASK_PREFIX = "QUALITY_REVIEW_"
_DEAD_REVIEWER_SUBSTATUSES = frozenset(
    {
        "worker_failed",
        "launch_failed",
        "cancelled",
        "timed_out",
        "token_budget_exceeded",
        "output_budget_exceeded",
    }
)
_FAILED_SUBSTATUSES = _DEAD_REVIEWER_SUBSTATUSES | frozenset(
    {"validation_failed", "scope_rejected", "blocked"}
)
_REVIEW_TARGET_KEYS = (
    "review_target_task_id",
    "target_task_id",
    "reviewed_task_id",
)
_REVIEW_TARGET_DONE_STATUSES = frozenset(
    {"finished", "archived", "superseded", "cancelled"}
)


def callback_wait_limits() -> dict[str, Any]:
    """The effective ceiling on one ``claude_callback_wait`` hold, with its
    provenance: the configured value (env, default 300 s) negotiated down to
    stay under the host's MCP tool timeout when the host declares one."""
    configured = CALLBACK_WAIT_MAX_SECONDS_DEFAULT
    source = "default"
    raw = os.environ.get(CALLBACK_WAIT_MAX_SECONDS_ENV, "").strip()
    if raw:
        try:
            low, high = _CALLBACK_WAIT_MAX_SECONDS_RANGE
            configured = max(low, min(int(raw), high))
            source = f"env:{CALLBACK_WAIT_MAX_SECONDS_ENV}"
        except ValueError:
            source = f"default:invalid_{CALLBACK_WAIT_MAX_SECONDS_ENV}"
    host_seconds: float | None = None
    raw_host = os.environ.get(CALLBACK_WAIT_HOST_TIMEOUT_MS_ENV, "").strip()
    if raw_host:
        try:
            host_ms = int(raw_host)
        except ValueError:
            host_ms = 0
        if host_ms > 0:
            host_seconds = host_ms / 1000.0
    max_timeout = configured
    if host_seconds is not None:
        negotiated = max(1, int(host_seconds) - CALLBACK_WAIT_HOST_SAFETY_SECONDS)
        if negotiated < max_timeout:
            max_timeout = negotiated
            source = f"host:{CALLBACK_WAIT_HOST_TIMEOUT_MS_ENV}"
    return {
        "max_timeout_seconds": max_timeout,
        "configured_max_timeout_seconds": configured,
        "host_tool_timeout_seconds": host_seconds,
        "timeout_clamp_source": source,
    }


def _epoch_to_iso(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _seconds_since_iso(value: Any, now_epoch: float) -> float | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return round(max(0.0, now_epoch - parsed.timestamp()), 1)


def _claude_session_process_rows(
    session_id: str, watch_request_ids: Sequence[str],
) -> list[dict[str, Any]]:
    """Latest ledger row per request that this session launched (its task's
    ``origin_thread_id`` is the session) and is still active, plus every
    watched request regardless of state.  A pure read of the process ledger
    and the tasks table; never a reconcile."""
    from . import core  # lazy: core re-exports this module
    from . import process_event_ledger  # local import: cycle-safe
    from . import process_launcher  # local import: cycle-safe

    root = core.repo_root()
    log_path = Path(
        os.environ.get(
            process_launcher.PROCESS_LOG_ENV,
            str(root / process_launcher.PROCESS_LOG_DEFAULT_REL),
        )
    )
    if not log_path.is_file():
        return []
    active_states = (
        process_launcher.ACTIVE_PROCESS_STATES
        | process_launcher.FINALIZATION_PENDING_STATES
        | {process_launcher.REVIEWER_CLAIM_BOUND_STATE}
    )
    watched = set(watch_request_ids)
    # ``packet`` is the large launch payload; nothing in the wait or the
    # liveness snapshot reads it, so it never enters the retained projection.
    latest = process_event_ledger.latest_events_where(
        log_path,
        lambda request_id, row: (
            str(row.get("state") or "") in active_states
            or str(request_id) in watched
        ),
        key_field="request_id",
        skip_event_kinds=(process_launcher.RUNTIME_NOTICE_EVENT_KIND,),
        replace=True,
        drop_fields=("packet",),
    )
    candidates = list(latest.values())
    if not candidates:
        return []
    task_ids = sorted({str(row.get("task_id") or "") for row in candidates if row.get("task_id")})
    origins: dict[str, str] = {}
    if task_ids:
        conn = core._canonical_connect(readonly=True)
        try:
            for start in range(0, len(task_ids), 200):
                chunk = task_ids[start:start + 200]
                marks = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT task_id, origin_thread_id FROM tasks WHERE task_id IN ({marks})",
                    tuple(chunk),
                ).fetchall():
                    origins[str(row["task_id"])] = str(row["origin_thread_id"] or "")
        finally:
            conn.close()
    return [
        row for row in candidates
        if str(row.get("request_id") or "") in watched
        or origins.get(str(row.get("task_id") or "")) == session_id
    ]


def _claude_session_liveness_snapshot(
    identity: Mapping[str, str], watch_request_ids: Sequence[str],
) -> dict[str, Any]:
    """Compact, read-only evidence returned with an empty wait: what this
    session's launched requests are doing right now, and when the reconciler
    last closed a scan.  It states observations only -- ``state`` and
    ``liveness_state`` are the ledger's and the supervisor artifact's own
    words -- and never infers a terminal outcome (``status()`` already
    refuses to guess on ``pid_identity_unknown``; so does this)."""
    from . import core  # lazy: core re-exports this module
    from . import process_launcher  # local import: cycle-safe
    from . import task_reconciler  # local import: cycle-safe

    now_epoch = time.time()
    snapshot: dict[str, Any] = {
        "schema_id": "aiworkhub.callback_wait_liveness.v1",
        "inference": "none",
        "requests": [],
        "reconciler": {"status_present": False, "last_scan_age_s": None, "stale": True},
    }
    try:
        rows = core._claude_session_process_rows(str(identity.get("session_id") or ""), watch_request_ids)
    except Exception as exc:  # noqa: BLE001 -- evidence must never break the wait
        snapshot["requests_error"] = f"{type(exc).__name__}:{exc}"[:200]
        rows = []
    rows.sort(key=lambda row: str(row.get("timestamp") or ""))
    truncated = max(0, len(rows) - CALLBACK_WAIT_SNAPSHOT_LIMIT)
    for row in rows[:CALLBACK_WAIT_SNAPSHOT_LIMIT]:
        try:
            liveness = process_launcher.ProcessManager._liveness_snapshot(row)
        except Exception:  # noqa: BLE001 -- a bad artifact is reported as absent
            liveness = {}
        runtime = liveness.get("runtime_seconds")
        elapsed = (
            round(float(runtime), 1)
            if isinstance(runtime, (int, float)) and not isinstance(runtime, bool)
            else _seconds_since_iso(row.get("timestamp"), now_epoch)
        )
        last_artifact = _epoch_to_iso(liveness.get("last_meaningful_progress_epoch"))
        if last_artifact is None:
            activity_age = liveness.get("activity_age_seconds")
            if isinstance(activity_age, (int, float)) and not isinstance(activity_age, bool):
                last_artifact = _epoch_to_iso(now_epoch - float(activity_age))
        entry = {
            "request_id": str(row.get("request_id") or ""),
            "task_id": str(row.get("task_id") or ""),
            "state": str(row.get("state") or ""),
            "preparation_phase": row.get("preparation_phase"),
            "elapsed_s": elapsed,
            "last_event_ts": row.get("timestamp"),
            "last_artifact_ts": last_artifact,
            "liveness_state": liveness.get("liveness_state"),
            "reconciliation_deferred": row.get("reconciliation_deferred"),
        }
        exit_code = liveness.get("exit_code")
        if (
            entry["liveness_state"] == "lost"
            and liveness.get("supervisor_state") == "exited"
            and isinstance(exit_code, int)
            and not isinstance(exit_code, bool)
        ):
            # Display-only: the supervisor exited and only awaits finalization.
            entry["liveness_state"] = "exited_awaiting_finalization"
            entry["exit_code"] = exit_code
        progress = process_launcher.format_finalization_progress(liveness.get("finalization_progress"))
        if progress:
            entry["validation_progress"] = progress
        snapshot["requests"].append(entry)
    if truncated:
        snapshot["requests_truncated"] = truncated
    try:
        record = task_reconciler.read_status(core.repo_root())
        stale, age = task_reconciler._staleness(record)
        phase_epoch = record.get("scan_phase_started_epoch")
        phase_known = (
            bool(record.get("scan_in_progress"))
            and isinstance(phase_epoch, (int, float))
            and not isinstance(phase_epoch, bool)
        )
        snapshot["reconciler"] = {
            "status_present": bool(record),
            "last_scan_age_s": round(age, 1) if age is not None else None,
            "stale": bool(stale),
            "scan_in_progress": bool(record.get("scan_in_progress")),
            "last_error": str(record.get("last_error") or ""),
            "scan_phase": str(record.get("scan_phase") or ""),
            "scan_phase_age_s": round(now_epoch - float(phase_epoch), 1) if phase_known else None,
        }
    except Exception as exc:  # noqa: BLE001 -- evidence must never break the wait
        snapshot["reconciler"] = {
            "status_present": False, "last_scan_age_s": None, "stale": True,
            "error": f"{type(exc).__name__}"[:80],
        }
    return snapshot


def _watch_signature(rows: Sequence[Mapping[str, Any]], watch: Sequence[str]) -> dict[str, tuple]:
    by_request = {str(row.get("request_id") or ""): row for row in rows}
    signature: dict[str, tuple] = {}
    for request_id in watch:
        row = by_request.get(request_id)
        if row is None:
            signature[request_id] = ("absent", None, None, None)
            continue
        signature[request_id] = (
            str(row.get("state") or ""),
            row.get("preparation_phase"),
            row.get("exit_code"),
            str(row.get("timestamp") or ""),
        )
    return signature


def _claude_lane_refusal() -> dict[str, Any]:
    """NF-2026-00972: why the Claude callback lane refuses a non-Claude caller.

    Mirrors manager_bootstrap: the open Manager Chat seat, else the verified
    Codex route, owns this caller's wakes, and the reply names it. Only a caller
    with no verified manager route at all gets ``verified_claude_manager_required``.
    """
    from . import core  # lazy: core re-exports this module
    chat = core._active_manager_chat_record()
    if chat:
        return {
            "reason": "callback_lane_owned_by_manager_chat",
            "owning_route": {
                "provider": "manager_chat",
                "session_id": chat["session_id"],
                "delivery": "the Manager Chat loop delivers and acknowledges these wakes",
            },
        }
    codex = core._codex_manager_identity()
    if codex:
        return {
            "reason": "callback_lane_owned_by_codex",
            "owning_route": {
                "provider": "codex",
                "thread_id": str(codex.get("thread_id") or ""),
                "route_state": str(codex.get("route_state") or ""),
                "callback_supported": str(codex.get("callback_supported") or "false"),
                "delivery": "the Codex extension delivers to the verified Codex thread",
            },
        }
    return {"reason": "verified_claude_manager_required"}


def _callback_member_stale_reason(conn: sqlite3.Connection, member: Mapping[str, Any]) -> str:
    """NF-2026-01859: ``task_<state>`` when a claimed callback member no longer
    describes its task (closed, or moved off the transition it announces), else
    ''.  A member with no task row is left to the claim's own terminal-state
    recheck, which already supersedes it."""
    from . import core  # lazy: core re-exports this module
    # NF-2026-03179: a decision-outcome wake announces what a decision did, not a
    # card state, so a finished/returned/moved card never makes it stale (the
    # rule callback_store._outbox_member_deliverable applies to this prefix).
    if str(member.get("episode_id") or "").startswith(
        core.callback_store.DECISION_OUTCOME_EPISODE_PREFIX
    ):
        return ""
    task_id = str(member.get("task_id") or "")
    row = conn.execute(
        "SELECT status, worker_status, archived_at, card_json FROM tasks WHERE task_id=?",
        (task_id,),
    ).fetchone()
    if row is None:
        return ""
    try:
        card = json.loads(row["card_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        card = {}
    if not isinstance(card, dict):
        card = {}
    status = str(row["status"] or "").strip().lower()
    worker_status = str(row["worker_status"] or "").strip().lower()
    lifecycle = core._lifecycle_state({"status": status, "worker_status": worker_status})
    if str(row["archived_at"] or "").strip() or lifecycle == "archived":
        return "task_archived"
    substatus = str(card.get("terminal_substatus") or "").strip().lower()
    cancelled = {"cancelled", "canceled"}
    if status in cancelled or worker_status in cancelled or (
        lifecycle == "blocked" and substatus in cancelled
    ):
        return "task_cancelled"
    if lifecycle in {"superseded", "finished"}:
        return f"task_{lifecycle}"
    if core.callback_store._task_still_in_matching_terminal_state(
        conn,
        task_id,
        str(member.get("transition") or ""),
        str(member.get("episode_id") or "0"),
    ):
        return ""
    return "task_transition_changed" if lifecycle in {"review", "blocked"} else f"task_{lifecycle}"


def _review_waiting_cause(card: Mapping[str, Any]) -> dict[str, str]:
    """NF-2026-01939: the recorded cause of a failed card, bounded.  Looks at
    the card, then at ``terminal_review`` and its evidence; a value may be a
    plain code or a ``{code|category|reason}`` mapping.  Absent evidence yields
    no key (never an invented cause)."""
    review = card.get("terminal_review")
    evidence = review.get("evidence") if isinstance(review, Mapping) else None
    sources = [card]
    if isinstance(review, Mapping):
        sources.append(review)
    if isinstance(evidence, Mapping):
        sources.append(evidence)
    cause: dict[str, str] = {}
    for key in ("first_error", "terminal_reason"):
        for source in sources:
            value = source.get(key)
            if isinstance(value, Mapping):
                value = value.get("code") or value.get("category") or value.get("reason")
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                text = str(value).strip()
                if text:
                    cause[key] = text[:CALLBACK_WAIT_REVIEW_CAUSE_MAX_CHARS]
                    break
    return cause


def _review_waiting_target_finished(conn: sqlite3.Connection, card: Mapping[str, Any]) -> bool:
    """True only when the reviewed target card is positively known to be
    finished, archived, superseded or cancelled; an unknown target is not."""
    target_id = ""
    for key in _REVIEW_TARGET_KEYS:
        value = card.get(key)
        if isinstance(value, str) and value.strip():
            target_id = value.strip()
            break
    if not target_id:
        return False
    row = conn.execute(
        "SELECT status, worker_status, archived_at FROM tasks WHERE task_id=?", (target_id,)
    ).fetchone()
    if row is None:
        return False
    if str(row["archived_at"] or "").strip():
        return True
    return (
        str(row["status"] or "").strip().lower() in _REVIEW_TARGET_DONE_STATUSES
        or str(row["worker_status"] or "").strip().lower() == "done"
    )


def _reviewer_target_fields(conn: sqlite3.Connection, task_id: str) -> dict[str, Any]:
    """NF-2026-01112: name the card a quality reviewer callback reviews.

    A non-reviewer task gets ``{}`` -- its callback item is unchanged.  A
    ``QUALITY_REVIEW_*`` task gets ``target_task_id``/``target_request_id``
    from its own recorded binding (``quality_review.reviewer_card_binding``,
    the single owner).  An unreadable card or a binding without a target task
    yields ``None`` for both -- never a guess.  Read-only; never raises."""
    if not task_id.startswith(_QUALITY_REVIEW_TASK_PREFIX):
        return {}
    from .quality_review import reviewer_card_binding  # lazy: keep import light

    unknown: dict[str, Any] = {"target_task_id": None, "target_request_id": None}
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        card = json.loads(row[0] or "{}") if row is not None else None
    except (sqlite3.Error, TypeError, ValueError):
        return unknown
    binding = reviewer_card_binding(card if isinstance(card, dict) else None)
    target_task_id = str(binding.get("target_task_id") or "").strip()
    if not target_task_id:
        return unknown
    target_request_id = str(binding.get("target_request_id") or "").strip()
    return {
        "target_task_id": target_task_id,
        "target_request_id": target_request_id or None,
        # NF-2026-02858: the one pair a manager needs to open the target card.
        "reviewer_of": {"task_id": target_task_id, "request_id": target_request_id or None},
    }


def _callback_review_waiting(
    provider: str, session_id: str, *, include_other_origin: bool = False,
) -> dict[str, Any]:
    """NF-2026-01859: review-bucket cards of ``provider`` this wait cannot
    deliver, bounded to ``CALLBACK_WAIT_REVIEW_WAITING_LIMIT`` rows.  Visibility
    only: nothing here claims, seeds or acknowledges, and the claim's route
    scoping is untouched.  ``reason`` is other_origin (a callback row for the
    current episode belongs to another origin), deferred_review_chain (the wake
    is held for the quality-review chain) or no_callback_row.

    NF-2026-01939: a terminal (worker_failed/launch_failed/cancelled/timed_out/
    ...) ``QUALITY_REVIEW_*`` card that is other_origin, or whose reviewed target
    is already finished, is dead weight and is left out of the listing; the
    count is reported as ``review_waiting_hidden_terminal`` (only when > 0).  A
    failed card that stays listed carries its ``first_error`` /
    ``terminal_reason`` when the card recorded one.

    NF-2026-02255: by default only items owned by ``session_id`` (the task's
    ``origin_thread_id`` or a callback row for its episode names this session)
    are listed; items owned by another origin are folded into
    ``other_origin_count`` and listed only when ``include_other_origin`` is
    true.  ``review_waiting_scope`` names which listing was returned."""
    from . import core  # lazy: core re-exports this module
    waiting: list[dict[str, str]] = []
    hidden_terminal = 0
    other_origin = 0
    try:
        conn = core._canonical_connect(readonly=True)
        try:
            tasks = conn.execute(
                "SELECT task_id, status, card_json, origin_thread_id FROM tasks "
                "WHERE status IN ('review', 'blocked') AND (archived_at IS NULL OR archived_at='') "
                "ORDER BY updated_at DESC, task_id ASC LIMIT ?",
                (CALLBACK_WAIT_REVIEW_WAITING_SCAN_LIMIT,),
            )
            for task in tasks:
                try:
                    card = json.loads(task["card_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    card = {}
                if not isinstance(card, dict):
                    card = {}
                if str(card.get("coordinator_provider") or provider).strip().lower() != provider:
                    continue
                substatus = str(card.get("terminal_substatus") or "").strip()
                if str(task["status"] or "") == "blocked" and (
                    core.callback_store.normalize_callback_transition(substatus)
                    not in core.callback_store.CALLBACK_ELIGIBLE_TRANSITIONS
                ):
                    continue
                task_id = str(task["task_id"] or "")
                outbox = conn.execute(
                    "SELECT origin_thread_id, state FROM callback_outbox "
                    "WHERE task_id=? AND provider IN (?, ?) AND episode_id=?",
                    (
                        task_id,
                        provider,
                        core.callback_store.MANAGER_CHAT_PROVIDER,
                        str(card.get("claim_epoch") or 0),
                    ),
                ).fetchall()
                if any(
                    row["origin_thread_id"] == session_id
                    and row["state"] in {"pending", "inflight", "delivered"}
                    for row in outbox
                ):
                    continue
                if any(row["origin_thread_id"] != session_id for row in outbox):
                    reason = "other_origin"
                elif core.callback_store._deferred_review_wake_held(conn, task_id, card):
                    # The one hold predicate the seed, claim and peek use, so a
                    # released wake is never named deferred (NF-2026-03058).
                    reason = "deferred_review_chain"
                else:
                    reason = "no_callback_row"
                # NF-2026-02255: an item is this session's own when its task
                # or any callback row for this episode names this session;
                # own items are never folded.  An item with no recorded origin
                # at all is not provably foreign, so it stays listed.  The
                # origin check runs before the dead-reviewer branch so a
                # foreign dead reviewer is counted in other_origin_count, never
                # in this session's review_waiting_hidden_terminal.
                task_origin = str(
                    task["origin_thread_id"] or card.get("origin_thread_id") or ""
                ).strip()
                own_origin = task_origin == session_id or any(
                    row["origin_thread_id"] == session_id for row in outbox
                )
                if not own_origin and (task_origin or reason == "other_origin"):
                    other_origin += 1
                    if not include_other_origin:
                        continue
                dead_reviewer = (
                    task_id.startswith(_QUALITY_REVIEW_TASK_PREFIX)
                    and substatus in _DEAD_REVIEWER_SUBSTATUSES
                )
                if dead_reviewer and (
                    reason == "other_origin" or _review_waiting_target_finished(conn, card)
                ):
                    hidden_terminal += 1
                    continue
                if len(waiting) >= CALLBACK_WAIT_REVIEW_WAITING_LIMIT:
                    continue
                entry = {
                    "task_id": task_id,
                    "status": str(task["status"] or ""),
                    "terminal_substatus": substatus,
                    "reason": reason,
                }
                if substatus in _FAILED_SUBSTATUSES:
                    entry.update(_review_waiting_cause(card))
                waiting.append(entry)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 -- evidence must never break the wait
        # The error reply carries the same scope keys so callers never KeyError.
        return {
            "review_waiting": [],
            "review_waiting_error": type(exc).__name__,
            "review_waiting_scope": "all_origins" if include_other_origin else "own_origin",
            "other_origin_count": 0,
        }
    result: dict[str, Any] = {
        "review_waiting": waiting,
        "review_waiting_scope": "all_origins" if include_other_origin else "own_origin",
        "other_origin_count": other_origin,
    }
    if hidden_terminal:
        result["review_waiting_hidden_terminal"] = hidden_terminal
    return result


def _callback_wait_blockers(provider: str, session_id: str) -> dict[str, Any]:
    """NF-2026-03254: what keeps this wait from taking pending wakes.

    Names every card (bounded to ``CALLBACK_WAIT_REVIEW_WAITING_LIMIT``) whose
    pending wake of this lane sits on another origin -- the rows the waiting
    seat's adoption left alone -- with the card's ``status``, its
    ``terminal_substatus`` and how long ago the owning route last waited
    (``owner_last_seen_age_seconds``, None when it never has;
    ``owner_live`` is the same ROUTE_LIVE_WINDOW verdict the adoption used).
    The owner's origin id is never echoed. Empty (no key) when nothing blocks;
    read-only; evidence never breaks the wait.
    """
    from . import core  # lazy: core re-exports this module

    blockers: list[dict[str, Any]] = []
    try:
        conn = core._canonical_connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT o.task_id, o.origin_thread_id, t.status, t.card_json "
                "FROM callback_outbox o JOIN tasks t ON t.task_id=o.task_id "
                "WHERE o.provider=? AND o.state='pending' AND o.origin_thread_id<>? "
                "AND (t.archived_at IS NULL OR t.archived_at='') "
                "ORDER BY o.created_at ASC, o.outbox_id ASC LIMIT ?",
                (provider, session_id, CALLBACK_WAIT_REVIEW_WAITING_SCAN_LIMIT),
            ).fetchall()
            ages: dict[str, float | None] = {}
            listed: set[str] = set()
            live_seconds = core.callback_store.ROUTE_LIVE_WINDOW.total_seconds()
            for row in rows:
                task_id = str(row["task_id"] or "")
                if len(blockers) >= CALLBACK_WAIT_REVIEW_WAITING_LIMIT:
                    break
                if task_id in listed:
                    continue
                listed.add(task_id)
                origin = str(row["origin_thread_id"] or "")
                if origin not in ages:
                    ages[origin] = core.callback_store.route_origin_last_seen_age_seconds(
                        conn, provider, origin,
                    )
                try:
                    card = json.loads(row["card_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    card = {}
                substatus = str(card.get("terminal_substatus") or "") if isinstance(card, dict) else ""
                age = ages[origin]
                blockers.append(
                    {
                        "task_id": task_id,
                        "status": str(row["status"] or ""),
                        "terminal_substatus": substatus,
                        "owner_last_seen_age_seconds": age,
                        "owner_live": age is not None and age < live_seconds,
                    }
                )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 -- evidence must never break the wait
        return {"callback_wait_blockers_error": type(exc).__name__}
    return {"callback_wait_blockers": blockers} if blockers else {}


def _callback_launch_blocked(provider: str) -> dict[str, Any]:
    """NF-2026-01850: pending, unclaimed cards of ``provider`` carrying a
    pre-claim ``operational_blocker`` (launch_blocked, quota_circuit_reroute),
    bounded to ``CALLBACK_WAIT_REVIEW_WAITING_LIMIT`` rows.  Read-only
    visibility: the callback outbox cannot carry these because they are not
    terminal."""
    from . import core  # lazy: core re-exports this module
    blocked: list[dict[str, str]] = []
    try:
        conn = core._canonical_connect(readonly=True)
        try:
            tasks = conn.execute(
                "SELECT task_id, card_json FROM tasks "
                "WHERE status='pending' AND (archived_at IS NULL OR archived_at='') "
                "ORDER BY updated_at DESC, task_id ASC"
            )
            for task in tasks:
                if len(blocked) >= CALLBACK_WAIT_REVIEW_WAITING_LIMIT:
                    break
                try:
                    card = json.loads(task["card_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    card = {}
                if not isinstance(card, dict):
                    card = {}
                if str(card.get("coordinator_provider") or provider).strip().lower() != provider:
                    continue
                blocker = card.get("operational_blocker")
                if not isinstance(blocker, dict):
                    continue
                blocked.append(
                    {
                        "task_id": str(task["task_id"] or ""),
                        "kind": str(blocker.get("kind") or ""),
                        "reason": str(blocker.get("reason") or ""),
                        "adapter_id": str(blocker.get("adapter_id") or ""),
                        "observed_at": str(blocker.get("observed_at") or ""),
                        "request_id": str(blocker.get("request_id") or ""),
                    }
                )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 -- evidence must never break the wait
        return {"launch_blocked": [], "launch_blocked_error": type(exc).__name__}
    return {"launch_blocked": blocked}


# NF-2026-02151: a review_ready member carries the review packet's decision in
# compact form, so the manager decides without a status/show/packet round trip.
CALLBACK_REVIEW_DIGEST_STATE = "review_ready"
CALLBACK_REVIEW_DIGEST_ERROR_CHARS = 200
_CALLBACK_REVIEW_DIGEST_UNEVALUATED = "accept_preview_not_run_in_callback_wait"


def _member_review_digest(entry: Mapping[str, Any]) -> dict[str, Any]:
    """The stored-evidence review digest for one callback member.

    Reads the card through the read-only ``core.show_task`` path and folds it
    with ``completion_inbox.review_digest`` -- the review packet's own section
    and decision code. The live accept fold is never run here (it needs a
    ProcessManager), so the digest names its preview as unevaluated.
    """
    from . import completion_inbox, core  # lazy: core re-exports this module

    return completion_inbox.review_digest(
        str(entry.get("request_id") or ""),
        task_id=str(entry.get("task_id") or ""),
        show_fn=core.show_task,
        unevaluated_reason=_CALLBACK_REVIEW_DIGEST_UNEVALUATED,
    )


# NF-2026-02439: a review_ready member says which of the two review_ready wakes
# it is. ``worker_done`` is the early seed/grace wake; ``review_complete`` is
# the re-armed wake published after the review aggregate (NF-2026-01220).
CALLBACK_REVIEW_PHASE_WORKER_DONE = "worker_done"
CALLBACK_REVIEW_PHASE_COMPLETE = "review_complete"


def _member_review_phase(entry: Mapping[str, Any]) -> dict[str, Any]:
    """``review_phase`` and ``manager_ready`` for one review_ready member.

    ``manager_ready`` is true only when the card's ``manager_ready_receipt`` is
    strictly bound to the card's current request/claim epoch
    (``task_store.manager_ready_marker``) AND names this member's request.
    Anything unreadable or unbound is not ready: never read as complete.
    """
    from . import completion_inbox, core, task_store  # lazy: core re-exports this module

    ready = False
    card, _read_error = completion_inbox._show_one_card(
        core.show_task, str(entry.get("task_id") or "")
    )
    if isinstance(card, Mapping):
        marker = task_store.manager_ready_marker(card)
        aggregate = marker.get("manager_ready") if isinstance(marker, Mapping) else None
        request_id = str(entry.get("request_id") or "")
        ready = bool(
            request_id
            and isinstance(aggregate, Mapping)
            and str(aggregate.get("target_request_id") or "") == request_id
        )
    return {
        "review_phase": (
            CALLBACK_REVIEW_PHASE_COMPLETE if ready else CALLBACK_REVIEW_PHASE_WORKER_DONE
        ),
        "manager_ready": ready,
    }

# What the manager acts on after a landed accept; the whole receipt stays readable
# as ``accept_job`` of aiworkhub_agent_task_status.
ACCEPT_OUTCOME_OK_KEYS = (
    "ok", "status", "commit", "needfix_closure", "learning_clean_accept",
    "learning_commit_owed", "orphan_reviewer_cards", "dependency_autolaunch",
)
# The reply of an empty wait whose session the Stop hook wakes: measured 2026-12-27,
# 2139 empty waits in five days, each one a model turn that learned nothing.
TIMEOUT_NEXT_ARMED = (
    "nothing is pending: do other work or end the turn; the Stop hook wakes this session"
    " on a callback, do not call this tool again to poll"
)


def _member_accept_outcome(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """The finished detached accept a wake announces, or None for any other wake.

    The outcome rides on the wake itself, so the manager never sends the accept
    call (with its whole correction) again only to read it. Read-only: a refusal
    stays stored. A refusal is complete; a landed accept keeps what is acted on.
    """
    from . import accept_job, core  # lazy: core re-exports this module

    if not str(entry.get("event_id") or "").startswith(accept_job.JOB_ID_PREFIX):
        return None
    peeked = accept_job.peek(
        core.repo_root(), str(entry.get("request_id") or ""), str(entry.get("task_id") or ""), lambda: None
    )
    outcome = (peeked or {}).get("outcome")
    if not isinstance(outcome, dict):
        return None
    if not outcome.get("ok"):
        return {key: value for key, value in outcome.items() if key != "accept_phase_seconds"}
    return {key: outcome[key] for key in ACCEPT_OUTCOME_OK_KEYS if outcome.get(key)}


def _attach_review_digests(members: list[dict[str, Any]]) -> None:
    """Add ``review_digest`` to each review_ready member; other members untouched.

    A builder failure is that member's ``review_digest_error`` only -- it never
    fails, delays or blocks the wait or the batch's ack/claim. The same members
    get ``review_phase``/``manager_ready`` (NF-2026-02439); a failure there is
    fail-closed (``worker_done``, not ready) and equally non-fatal.
    """
    for entry in members:
        if entry.get("state") != CALLBACK_REVIEW_DIGEST_STATE:
            continue
        try:
            outcome = _member_accept_outcome(entry)
        except Exception:  # noqa: BLE001 -- the review digest below still answers
            outcome = None
        if outcome is not None:
            entry["accept_outcome"] = outcome
            continue
        try:
            entry["review_digest"] = _member_review_digest(entry)
        except Exception as exc:  # noqa: BLE001 -- a digest is evidence, never a failure
            entry["review_digest_error"] = {
                "error_kind": type(exc).__name__,
                "message": str(exc)[:CALLBACK_REVIEW_DIGEST_ERROR_CHARS],
            }
        try:
            entry.update(_member_review_phase(entry))
        except Exception:  # noqa: BLE001 -- phase is evidence, never a failure
            entry["review_phase"] = CALLBACK_REVIEW_PHASE_WORKER_DONE
            entry["manager_ready"] = False


# NF-2026-00240: the (wait, ack) tool names a mailbox entry point publishes in
# its replies. The Claude-named tools are aliases of the provider-neutral ones.
CLAUDE_CALLBACK_TOOLS = ("aiworkhub_claude_callback_wait", "aiworkhub_claude_callback_ack")
MANAGER_CALLBACK_TOOLS = ("aiworkhub_manager_callback_wait", "aiworkhub_manager_callback_ack")


def claude_callback_wait(
    timeout_seconds: int = 240,
    ack_batch_id: str = "",
    ack_lease_id: str = "",
    watch_request_ids: Sequence[str] | None = None,
    include_other_origin: bool = False,
) -> dict[str, Any]:
    """Wait for one callback batch belonging to this exact Claude manager.

    Returning the batch wakes the already-open Claude turn through its own
    MCP request.  Delivery remains inflight until it is acknowledged; if the
    tool response is lost, the normal lease reclaim path retries it.

    Acknowledgement rides on the next wait: ``ack_batch_id``/``ack_lease_id``
    are the ids the previous ``callback_ready`` reply carried, and they are
    acknowledged inside the same identity-checked transaction that claims the
    next batch (``callback_store.acknowledge_then_claim``).  The explicit
    ``claude_callback_ack`` remains available.  Nothing is acknowledged at
    delivery time.

    The hold is capped by :func:`callback_wait_limits`; the reply always says
    what the effective cap was.  An empty wait returns a read-only liveness
    snapshot of this session's launched requests instead of nothing, and a
    ``watch_request_ids`` list also wakes the wait when a watched request's
    ledger row changes (a non-terminal milestone), reported as
    ``watch_changed``.  When another route owns the lane, a non-empty
    ``watch_request_ids`` runs ``callback_watch.read_only_watch`` instead of
    refusing: it never claims, leases or acknowledges (NF-2026-01769).

    NF-2026-02255: ``review_waiting`` lists only this session's own-origin
    items unless ``include_other_origin`` is true; other-origin items are
    always reported as ``other_origin_count``.

    NF-2026-00240: the body is :func:`route_callback_wait`, shared with the
    provider-neutral ``manager_mailbox.manager_callback_wait``.
    """
    from . import core  # lazy: core re-exports this module
    from . import callback_watch  # local import: cycle-safe

    identity = core._claude_manager_identity()
    if identity is None:
        # seams resolve through core so monkeypatch.setattr(core, ...) keeps working
        refusal = core._claude_lane_refusal()
        if watch_request_ids and refusal["reason"] in callback_watch.WATCHABLE_LANE_OWNERS:
            return callback_watch.read_only_watch(refusal, watch_request_ids, timeout_seconds)
        return {"ok": False, **refusal}
    return route_callback_wait(
        identity, "claude", timeout_seconds, ack_batch_id, ack_lease_id,
        watch_request_ids, include_other_origin, tools=CLAUDE_CALLBACK_TOOLS,
    )


def route_callback_wait(
    identity: Mapping[str, str],
    provider: str,
    timeout_seconds: int = 240,
    ack_batch_id: str = "",
    ack_lease_id: str = "",
    watch_request_ids: Sequence[str] | None = None,
    include_other_origin: bool = False,
    *,
    tools: tuple[str, str] = MANAGER_CALLBACK_TOOLS,
) -> dict[str, Any]:
    """The one callback wait for one already-verified mailbox route.

    ``identity`` is the verified route (its ``session_id`` is the origin) and
    ``provider`` the lane it owns; the caller resolved both from the route,
    never from a parameter.  Lease/ack two-phase semantics and idempotence are
    exactly ``claude_callback_wait``'s; ``tools`` only names the wait/ack tools
    the ``ack_hint`` points at.
    """
    from . import core  # lazy: core re-exports this module
    from . import callback_watch  # local import: cycle-safe

    timeout, timing = callback_watch.callback_wait_timing(timeout_seconds)
    watch = callback_watch.normalize_watch_ids(watch_request_ids)
    ack_pending = bool(str(ack_batch_id or "").strip() or str(ack_lease_id or "").strip())
    ack_result: dict[str, Any] | None = None
    session_id = identity["session_id"]
    wait_tool, ack_tool = tools

    def _watch_rows() -> list[dict[str, Any]]:
        try:
            return core._claude_session_process_rows(session_id, watch)
        except Exception:  # noqa: BLE001 -- a watch is evidence, never a failure
            return []

    watch_baseline = _watch_signature(_watch_rows(), watch) if watch else {}
    blocked_baseline = {
        (entry["task_id"], entry["observed_at"])
        for entry in _callback_launch_blocked(provider)["launch_blocked"]
    }
    next_watch_poll = time.monotonic() + core.CALLBACK_WAIT_WATCH_POLL_SECONDS
    deadline = time.monotonic() + timeout
    skipped_stale: list[dict[str, str]] = []

    def _seed_and_claim() -> dict[str, Any] | None:
        # One attempt: seed, then acknowledge-and-claim or plain claim, on a
        # fresh connection.  ``ack_pending`` is cleared only after the
        # acknowledge succeeded, so a retry after a write lease timeout never
        # acknowledges twice and never drops the acknowledgement.
        nonlocal ack_pending, ack_result
        conn = core._canonical_connect()
        try:
            # The seed stamps this seat's liveness first; the rebind then
            # adopts the same-provider rows of an origin NOT seen within the
            # live window (NF-2026-03254), so a closed or replaced seat's
            # cards reach whoever waits. It reuses the one rebind and never
            # takes a live seat's rows or another provider's.
            core.callback_store.seed_missing_review_callbacks(
                conn,
                provider=provider,
                origin_thread_id=session_id,
            )
            core.callback_store.rebind_pending_callbacks(
                conn,
                provider=provider,
                origin_thread_id=session_id,
                skip_live_origins=True,
            )
            # Claim at route level, not just provider level: pass this verified
            # manager's own session identity through so a second manager on the
            # same repository can never lease (and then park) a batch belonging
            # to another route. The store's ``origin_thread_id`` scope is exactly
            # this guarantee; passing only ``provider`` left it unused.
            if ack_pending:
                ack_result, claimed = core.callback_store.acknowledge_then_claim(
                    conn,
                    ack_batch_id=str(ack_batch_id or ""),
                    ack_lease_id=ack_lease_id,
                    provider=provider,
                    origin_thread_id=session_id,
                    lease_seconds=max(CALLBACK_LEASE_SECONDS, timeout + 30),
                )
                ack_pending = False
                return claimed
            return core.callback_store.claim_pending_callback_batch(
                conn,
                lease_seconds=max(CALLBACK_LEASE_SECONDS, timeout + 30),
                provider=provider,
                origin_thread_id=session_id,
            )
        finally:
            conn.close()

    while True:
        # NF-2026-03169: one write lease timeout in seed, acknowledge or claim
        # must not end the whole wait; the bounded core retry re-runs the attempt.
        batch = core.retry_on_write_lease_timeout(_seed_and_claim)
        if batch is not None:
            if batch.get("origin_thread_id") != session_id:
                conn = core._canonical_connect()
                try:
                    core.callback_store.defer_batch_busy(
                        conn,
                        str(batch["batch_id"]),
                        f"callback_belongs_to_different_{provider}_session",
                        str(batch["lease_id"]),
                        delay_seconds=30.0,
                    )
                finally:
                    conn.close()
            else:
                members: list[dict[str, Any]] = []
                conn = core._canonical_connect(readonly=True)
                try:
                    for member in batch.get("members", []):
                        entry: dict[str, Any] = {
                            "task_id": str(member.get("task_id") or ""),
                            "state": str(member.get("transition") or ""),
                            "event_id": str(member.get("event_id") or ""),
                            "request_id": str(member.get("request_id") or ""),
                        }
                        # NF-2026-01112: a quality reviewer's item names its target.
                        entry.update(_reviewer_target_fields(conn, entry["task_id"]))
                        stale_reason = core._callback_member_stale_reason(conn, member)
                        if stale_reason:
                            entry["actionable"] = False
                            entry["stale_reason"] = stale_reason
                        members.append(entry)
                finally:
                    conn.close()
                stale_acked = False
                if members and all(entry.get("actionable") is False for entry in members):
                    conn = core._canonical_connect()
                    try:
                        stale_acked = core.callback_store.acknowledge_callback_batch(
                            conn,
                            str(batch["batch_id"]),
                            str(batch["lease_id"]),
                            provider=provider,
                            origin_thread_id=session_id,
                        )
                    finally:
                        conn.close()
                # An unacknowledged all-stale batch is delivered like any other, so
                # skipped_stale only ever names batches that were really consumed.
                if not stale_acked:
                    # NF-2026-02151: read-only, per-member, never raises; the
                    # batch is returned (and acknowledgeable) whatever it yields.
                    _attach_review_digests(members)
                    return {
                        "ok": True,
                        "status": "callback_ready",
                        "provider": provider,
                        "batch_id": batch["batch_id"],
                        "lease_id": batch["lease_id"],
                        "origin_thread_id": batch["origin_thread_id"],
                        "members": members,
                        "ack": ack_result,
                        "ack_hint": (
                            "pass batch_id/lease_id as ack_batch_id/ack_lease_id on the next "
                            f"{wait_tool}, or call {ack_tool}"
                        ),
                        **({"skipped_stale": list(skipped_stale)} if skipped_stale else {}),
                        **timing,
                    }
                for entry in members:
                    if len(skipped_stale) < CALLBACK_WAIT_SKIPPED_STALE_LIMIT:
                        skipped_stale.append(
                            {
                                "task_id": entry["task_id"],
                                "batch_id": str(batch["batch_id"]),
                                "stale_reason": entry["stale_reason"],
                            }
                        )
                # Claim the next batch at once, but never past the wait's deadline;
                # once it has passed, fall through to the timeout reply below.
                if deadline - time.monotonic() > 0:
                    continue
        now = time.monotonic()
        if now >= next_watch_poll:
            next_watch_poll = now + core.CALLBACK_WAIT_WATCH_POLL_SECONDS
            if watch:
                current = _watch_signature(_watch_rows(), watch)
                changes = [
                    {
                        "request_id": request_id,
                        "from": {"state": before[0], "preparation_phase": before[1], "exit_code": before[2]},
                        "to": {"state": after[0], "preparation_phase": after[1], "exit_code": after[2]},
                    }
                    for request_id, before in watch_baseline.items()
                    for after in (current.get(request_id),)
                    if after is not None and after != before
                ]
                if changes:
                    return {
                        "ok": True,
                        "status": "watch_changed",
                        "provider": provider,
                        "changes": changes,
                        "ack": ack_result,
                        "liveness": core._claude_session_liveness_snapshot(identity, watch),
                        **_callback_launch_blocked(provider),
                        **_callback_wait_blockers(provider, session_id),
                        **core._callback_review_waiting(
                            provider, session_id, include_other_origin=include_other_origin
                        ),
                        **({"skipped_stale": list(skipped_stale)} if skipped_stale else {}),
                        **timing,
                    }
            blocked_now = _callback_launch_blocked(provider)
            new_blocked = [
                entry
                for entry in blocked_now["launch_blocked"]
                if (entry["task_id"], entry["observed_at"]) not in blocked_baseline
            ]
            if new_blocked:
                return {
                    "ok": True,
                    "status": "launch_blocked",
                    "provider": provider,
                    "new_launch_blocked": new_blocked,
                    "ack": ack_result,
                    "liveness": core._claude_session_liveness_snapshot(identity, watch),
                    **blocked_now,
                    **_callback_wait_blockers(provider, session_id),
                    **core._callback_review_waiting(
                        provider, session_id, include_other_origin=include_other_origin
                    ),
                    **({"skipped_stale": list(skipped_stale)} if skipped_stale else {}),
                    **timing,
                }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "ok": True,
                "status": "timeout_no_callback",
                "provider": provider,
                "waited_seconds": timeout,
                "ack": ack_result,
                "liveness": core._claude_session_liveness_snapshot(identity, watch),
                **_callback_launch_blocked(provider),
                **_callback_wait_blockers(provider, session_id),
                **core._callback_review_waiting(
                    provider, session_id, include_other_origin=include_other_origin
                ),
                **({"skipped_stale": list(skipped_stale)} if skipped_stale else {}),
                **({"next": TIMEOUT_NEXT_ARMED} if core.manager_mailbox.wake_armed(core.repo_root(), provider) else {}),
                **timing,
            }
        time.sleep(min(0.5, remaining))


def claude_callback_ack(batch_id: str, lease_id: str) -> dict[str, Any]:
    """Durably acknowledge a callback returned by ``claude_callback_wait``.

    The explicit fallback; the same acknowledgement rides on the next wait
    (``ack_batch_id``/``ack_lease_id``) and on a same-session action naming a
    member (``claude_callback_ack_by_reference``)."""
    from . import core  # lazy: core re-exports this module
    identity = core._claude_manager_identity()
    if identity is None:
        return {"ok": False, **core._claude_lane_refusal()}
    return route_callback_ack(identity, "claude", batch_id, lease_id)


def route_callback_ack(
    identity: Mapping[str, str], provider: str, batch_id: str, lease_id: str,
) -> dict[str, Any]:
    """Acknowledge one batch on one already-verified mailbox route (NF-2026-00240).

    NF-2026-02556: an explicit ack of a batch this same lease on this same
    route already delivered (auto-acked by reference from a same-session
    accept/reject, or by the piggyback ack on the next wait) is
    ``ok: true, status: already_delivered``; every other refusal is
    ``ok: false, status: ack_rejected`` and names its ``reason``.
    """
    from . import core  # lazy: core re-exports this module
    conn = core._canonical_connect()
    try:
        result = core.callback_store.acknowledge_callback_batch_result(
            conn,
            batch_id,
            lease_id,
            provider=provider,
            origin_thread_id=identity["session_id"],
            idempotent_on_delivered=True,
        )
    finally:
        conn.close()
    acknowledged = bool(result["acknowledged"])
    reason = str(result.get("reason") or "")
    if acknowledged:
        status = "already_delivered" if reason == "already_delivered" else "delivered"
    else:
        status = "ack_rejected"
    reply: dict[str, Any] = {
        "ok": acknowledged,
        "status": status,
        "provider": provider,
        "batch_id": batch_id,
    }
    if reason:  # a plain delivered ack stays byte-identical; refusals/idempotent name why
        reply["reason"] = reason
    return reply
