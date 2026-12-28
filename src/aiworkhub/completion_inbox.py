"""READ-ONLY MCP completion-inbox view (B275 contract).

Combines four read-only facets Codex needs to orchestrate the parent task
queue into a single MCP tool:

  * review_queue              -- tasks awaiting Codex review.
  * stale_processing           -- tasks claimed (processing) with no recent
                                   artifact/validation activity.
  * runner_mismatch_warnings   -- batch-token mismatches between a runner
                                   name and the task_id it claimed.
  * latest_validation_facts    -- the most recently recorded test/verify
                                   status per task, as reported on the card.
  * read_errors (B280)         -- bounded, scoped taskctl list/show read
                                   failures. ``error_kind`` is one of
                                   ``nonzero_returncode``, ``exception``,
                                   ``not_found``, ``json_parse_error``,
                                   ``invalid_card``, or
                                   ``task_identity_mismatch``. A read-source
                                   outage never silently reads as an empty
                                   queue and never crosses this module's
                                   boundary as an uncaught exception.

Read path: every facet is derived by shelling out to the existing read-only
``taskctl.py list``/``show`` subcommands via ``core.run_taskctl`` -- the
IDENTICAL path ``taskctl.py`` itself uses internally. ``cmd_list``
(AITools/taskctl.py:544-578) and ``cmd_show`` (AITools/taskctl.py:579-589)
both read from ``_load_cards()`` -> ``taskdb.load_cards()``
(AITools/taskdb.py), backed by the live SQLite queue
``bitnnv2/data/tasking/task_queue_v1.sqlite``. This module never imports
``taskdb``/``AITools`` directly -- it stays import-light exactly like
``core.py``'s ``_lifecycle_state`` (a documented "faithful local replica" of
``taskdb.canonical_status``) and ``review_summarizer.py``'s
``_collect_review_cards``, both of which shell out to ``taskctl.py`` instead
of touching the DB module directly.

Hard invariants (asserted by tests):
  * READ-ONLY: every taskctl invocation goes through ``core.run_taskctl``/
    ``core.list_tasks``/``core.show_task`` with no ``allow_write=True`` --
    write commands stay refused by the existing write gate regardless of
    what this module passes.
  * NO LAUNCH: no subprocess/exec/fork/spawn/shell code beyond the
    pre-existing ``core.run_taskctl`` (itself only ever invokes
    ``python3 taskctl.py <args>``, never an agent/model process).
  * NO MUTATION: never calls taskctl done/review/start/auto-pickup/add-card/
    export-jsonl/usage. Only ``list`` and ``show`` (both read-only taskctl
    subcommands) are ever issued.
  * Batch-mismatch detection (``_runner_task_batch_mismatch`` below) is a
    local PURE replica of ``AITools/taskctl.py::_runner_task_batch_mismatch``
    (lines 264-295) -- no I/O, no mutation, kept in sync by comment
    reference, mirroring the ``core.py::_lifecycle_state`` precedent.
  * BOUNDED READ-ERROR HANDLING (B280): every ``list``/``show`` call is
    wrapped in ``try/except`` (see ``_fetch_full_cards``) so a subprocess-
    level failure degrades to a ``read_errors`` entry instead of an uncaught
    exception, and a non-zero LIST-call returncode is recorded instead of
    silently parsing as zero rows. Identity-mismatched, unparsable, or
    invalid live target cards fail closed (they do not authorize terminal
    exclusion). This adds no new authority: it is purely
    evidence/degrade-bounding on the existing read-only path -- no write, no
    launch, ``_authority_flags`` unchanged (all False).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from aiworkhub import (
    ci_status,
    core,
    quality_evidence,
    review_finding_context,
    task_plan,
    task_store,
    validation_runner,
)

READONLY: bool = True
LAUNCH_IMPLEMENTED: bool = False
SUBPROCESS_LAUNCH_TRIPWIRE: int = 0

# Matches AITools/task_activity_facts.py's STALE_WORKER_HOURS (24h) precedent:
# a "processing" card whose most recent queue-DB timestamp (updated_at,
# falling back to started_at then claimed_at) is older than this is flagged
# stale -- claimed but with no recent artifact/validation activity bumping
# the row.
DEFAULT_STALE_PROCESSING_HOURS = 24.0

MAX_LIMIT = 500

# Parses `taskctl.py list` line format (AITools/taskctl.py:544-578,
# cmd_list): "[status] [topic] [runner] task_id" -- one line per card, no
# banner (unlike `review-queue`'s "=== ... ===" header + " -- objective" tail).
_LIST_LINE_RE = re.compile(
    r"^\s*\[(?P<cstatus>[^\]]+)\]\s*\[(?P<topic>[^\]]+)\]\s*\[(?P<runner>[^\]]+)\]\s*(?P<task_id>\S+)"
    r"(?:\s+model=(?P<model>\S+))?"
    r"(?:\s+outcome=(?P<outcome>\S+))?\s*$"
)

# Pure regexes mirroring AITools/taskctl.py:264-275 (_runner_batch_token /
# _task_batch_token) byte-for-byte.
_RUNNER_BATCH_RE = re.compile(r"(?:^|_)b(\d+)(?=_|$)", re.IGNORECASE)
_TASK_BATCH_RE = re.compile(r"(?:^|_)B(\d+)(?=_|$)", re.IGNORECASE)


def _authority_flags() -> dict[str, bool]:
    """Same shape/contract as review_summarizer._authority_flags and
    core._launch_queue_authority_flags -- every flag stays False; only
    write_gate_enabled mirrors the parent write-gate env state for
    information only (this module writes nothing regardless of its value).
    """
    return {
        "write_gate_enabled": core.writes_allowed(),
        "readonly": READONLY,
        "process_launch": False,
        "agent_launch": False,
        "shell_invocation": False,
        "queue_write": False,
        "audit_write": False,
        "subprocess_launch_tripwire_zero": SUBPROCESS_LAUNCH_TRIPWIRE == 0,
    }


def _runner_batch_token(runner: str | None) -> str | None:
    """Pure local replica of AITools/taskctl.py:264-269 (`_runner_batch_token`)."""
    matches = _RUNNER_BATCH_RE.findall(str(runner or ""))
    return matches[-1] if matches else None


def _task_batch_token(task_id: str | None) -> str | None:
    """Pure local replica of AITools/taskctl.py:270-275 (`_task_batch_token`)."""
    matches = _TASK_BATCH_RE.findall(str(task_id or ""))
    return matches[-1] if matches else None


def _runner_task_batch_mismatch(card: dict[str, Any], runner: str | None = None) -> str:
    """Pure local replica of AITools/taskctl.py:276-295
    (`_runner_task_batch_mismatch`). Detects worker/card affinity errors like
    runner ``*_b250`` claiming task ``*_B192_*``. Only fires when BOTH sides
    declare a batch token -- not every legacy runner/task has one. No I/O, no
    mutation, never raises.
    """
    actual_runner = runner if runner is not None else card.get("runner")
    runner_batch = _runner_batch_token(actual_runner)
    task_batch = _task_batch_token(card.get("task_id"))
    if runner_batch and task_batch and runner_batch != task_batch:
        return (
            "RUNNER_TASK_BATCH_MISMATCH "
            f"runner={actual_runner} runner_batch=b{runner_batch} "
            f"task={card.get('task_id')} task_batch=B{task_batch}"
        )
    return ""


def _iso_parse(s: str | None) -> datetime | None:
    """Parse an ISO-8601 string safely, returning None on failure. Mirrors
    AITools/task_activity_facts.py::_iso_parse."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_list_task_ids(stdout: str) -> list[dict[str, str]]:
    """Parse ``taskctl.py list``'s plain-text line format into rows.
    Tolerant: lines that don't match are silently skipped (never raises)."""
    rows: list[dict[str, str]] = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = _LIST_LINE_RE.match(line)
        if m:
            rows.append(m.groupdict())
    return rows


def _result_fields(result: Any) -> tuple[Any, str, str]:
    """Pull (returncode, stdout, stderr) out of either a dict (real
    ``TaskCtlResult.as_dict()`` / test-fixture dict) or an attribute-bearing
    stub object. Never raises -- missing fields default to 0/""/"unknown"."""
    if isinstance(result, dict):
        return (
            result.get("returncode", 0),
            result.get("stdout", ""),
            result.get("stderr", "unknown"),
        )
    return (
        getattr(result, "returncode", 0),
        getattr(result, "stdout", ""),
        getattr(result, "stderr", "unknown"),
    )


def _show_one_card(show_fn, task_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        show_result = show_fn(task_id)
    except Exception as exc:  # noqa: BLE001 -- bounded degrade, never re-raise
        return None, {
            "scope": "show",
            "task_id": task_id,
            "error_kind": "exception",
            "error_message": str(exc)[:200],
        }
    returncode, stdout, stderr = _result_fields(show_result)
    text = (stdout or "").strip()
    full_stderr = str(stderr)
    if returncode not in (0, None):
        return None, {
            "scope": "show",
            "task_id": task_id,
            "error_kind": "nonzero_returncode",
            "error_message": full_stderr[:200],
            "stderr": full_stderr,
        }
    if "Task not found:" in text:
        return None, {
            "scope": "show",
            "task_id": task_id,
            "error_kind": "not_found",
            "error_message": "not_found_on_show",
        }
    if not text:
        return None, {
            "scope": "show",
            "task_id": task_id,
            "error_kind": "not_found",
            "error_message": "not_found_on_show",
        }
    try:
        card = json.loads(text)
    except json.JSONDecodeError:
        return None, {
            "scope": "show",
            "task_id": task_id,
            "error_kind": "json_parse_error",
            "error_message": "json_parse_error",
        }
    if isinstance(card, dict):
        returned_id = str(card.get("task_id") or "").strip()
        requested_id = str(task_id or "").strip()
        if returned_id != requested_id:
            return None, {
                "scope": "show",
                "task_id": requested_id,
                "error_kind": "task_identity_mismatch",
                "error_message": "task_identity_mismatch",
            }
        return card, None
    return None, {
        "scope": "show",
        "task_id": task_id,
        "error_kind": "invalid_card",
        "error_message": "invalid_card",
    }


def _enrich_artifact_target_cards(
    scanned_cards: list[dict[str, Any]],
    cards_by_id: dict[str, Any],
    show_fn,
) -> tuple[list[dict[str, Any]], bool]:
    read_errors: list[dict[str, Any]] = []

    def load_one(target_id: str):
        card, error = _show_one_card(show_fn, target_id)
        if error is not None:
            read_errors.append(error)
        return card if isinstance(card, dict) else None

    complete = task_plan.prefetch_unknown_terminal_cards(
        scanned_cards,
        cards_by_id,
        load_one,
    )
    return read_errors, not complete


def _fetch_batched_cards(
    status: str,
    topic: str | None,
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """READ-ONLY production path of ``_fetch_full_cards`` (NF-2026-00632).

    One repository-bound ``task_store.list_task_cards`` snapshot replaces
    ``core.list_tasks`` plus one ``core.show_task`` per returned row, with the
    same status/topic/limit/newest-first selection and the same card dicts.
    A row whose card cannot be decoded becomes the per-card path's ``show``
    scoped error while every other card is still returned; a failed batch
    read is a ``list`` scoped error, never an empty bucket.
    """
    decode_errors: list[dict[str, Any]] = []
    try:
        cards = task_store.list_task_cards(
            core.repo_root(),
            limit=limit,
            status=status,
            topic=topic,
            decode_errors=decode_errors,
        )
    except Exception as exc:  # noqa: BLE001 -- bounded degrade, never re-raise
        return [], [], [{
            "scope": "list",
            "status": status,
            "topic": topic,
            "error_kind": "exception",
            "error_message": str(exc)[:200],
        }]
    fetch_errors: list[dict[str, Any]] = []
    read_errors: list[dict[str, Any]] = []
    for error in decode_errors:
        message = str(error.get("error_message") or "")[:200]
        fetch_errors.append({"task_id": error["task_id"], "error": message})
        read_errors.append({
            "scope": "show",
            "task_id": error["task_id"],
            "error_kind": error["error_kind"],
            "error_message": message,
        })
    return cards, fetch_errors, read_errors


def _fetch_full_cards(
    status: str,
    topic: str | None,
    limit: int,
    *,
    _list_tasks=None,
    _show_task=None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """READ-ONLY: ``taskctl list --status <status>`` -> parse task_ids ->
    ``taskctl show <task_id>`` for each. Mirrors
    ``review_summarizer._collect_review_cards``, generalized to any canonical
    status accepted by ``cmd_list``'s alias table (pending/processing/review/
    finished/blocked). Never issues a write command -- only ``list``/``show``.

    The ``_list_tasks``/``_show_task`` kwargs exist ONLY for test stubbing;
    they are never used in production and do not weaken the read-only
    invariant (same pattern as ``review_summarizer.summarize_review_queue``'s
    ``_run_taskctl``/``_show_task`` injection points). With neither injected,
    the bucket is read by ``_fetch_batched_cards`` in one snapshot instead.

    Bounded read-error handling (B280): both the LIST call and each SHOW call
    are guarded so a read-source failure degrades to a recorded error entry
    instead of (a) silently parsing as zero rows (a LIST-call non-zero
    returncode used to be indistinguishable from a genuinely empty queue) or
    (b) an uncaught exception crossing the tool boundary (``core.run_taskctl``
    has no try/except around ``subprocess.run``, so a subprocess-level
    failure -- e.g. missing interpreter, timeout -- previously propagated
    raw). Every failure mode is caught here, in this read-only layer, and
    turned into a bounded ``read_errors`` entry; no new write/launch surface
    is introduced (``_authority_flags`` stays all-False regardless).

    Returns ``(cards, fetch_errors, read_errors)``. ``fetch_errors`` keeps its
    original shape/contents (task_id + error, SHOW-call scoped only) for
    backward compatibility with existing consumers. ``read_errors`` is the new
    additive, scoped (list vs show) facet -- see ``build_completion_inbox``.
    """
    if _list_tasks is None and _show_task is None:
        return _fetch_batched_cards(status, topic, limit)
    list_fn = _list_tasks if _list_tasks is not None else core.list_tasks
    show_fn = _show_task if _show_task is not None else core.show_task

    read_errors: list[dict[str, Any]] = []

    try:
        list_result = list_fn(status=status, topic=topic, limit=limit)
    except Exception as exc:  # noqa: BLE001 -- bounded degrade, never re-raise
        read_errors.append({
            "scope": "list",
            "status": status,
            "topic": topic,
            "error_kind": "exception",
            "error_message": str(exc)[:200],
        })
        list_result = None

    if list_result is None:
        rows: list[dict[str, str]] = []
    else:
        list_returncode, list_stdout, list_stderr = _result_fields(list_result)
        if list_returncode not in (0, None):
            read_errors.append({
                "scope": "list",
                "status": status,
                "topic": topic,
                "error_kind": "nonzero_returncode",
                "error_message": str(list_stderr)[:200],
            })
            rows = []
        else:
            rows = _parse_list_task_ids(list_stdout)

    cards: list[dict[str, Any]] = []
    fetch_errors: list[dict[str, Any]] = []
    for row in rows:
        tid = row["task_id"]
        card, error = _show_one_card(show_fn, tid)
        if error is not None:
            fetch_errors.append({
                "task_id": tid,
                "error": error.get("stderr")
                or error.get("error_message")
                or error.get("error_kind"),
            })
            read_errors.append(error)
            continue
        if not isinstance(card, dict):
            continue
        returned_id = str(card.get("task_id") or "").strip()
        if returned_id != str(tid or "").strip():
            mismatch = {
                "scope": "show",
                "task_id": tid,
                "error_kind": "task_identity_mismatch",
                "error_message": "task_identity_mismatch",
            }
            fetch_errors.append({
                "task_id": tid,
                "error": "task_identity_mismatch",
            })
            read_errors.append(mismatch)
            continue
        cards.append(card)
    return cards, fetch_errors, read_errors


def _compact_review_entry(card: dict[str, Any], mismatch: str) -> dict[str, Any]:
    terminal_review = card.get("terminal_review")
    terminal_substatus = str(
        card.get("terminal_substatus")
        or (
            terminal_review.get("substatus")
            if isinstance(terminal_review, dict)
            else ""
        )
        or ""
    )
    terminal_evidence: dict[str, Any] = {}
    if isinstance(terminal_review, dict):
        review_evidence = terminal_review.get("evidence")
        if isinstance(review_evidence, dict):
            terminal_evidence = review_evidence
    operational_error = str(
        terminal_evidence.get("error") or card.get("validation_error") or ""
    )
    manager_ready = task_store.manager_ready_marker(card)
    # Imported/legacy review rows predate terminal substatus and have no
    # automatic chain to finish them; keep those visible so the migration does
    # not strand existing work.  Every newly finalized candidate has an exact
    # substatus and therefore requires the authenticated marker.
    manager_reviewable = (
        manager_ready is not None or terminal_substatus != "review_ready"
    )
    aggregate = (
        manager_ready.get("manager_ready")
        if isinstance(manager_ready, dict)
        else {}
    )
    return {
        "task_id": card.get("task_id"),
        "runner": card.get("runner"),
        "claimed_by": card.get("claimed_by"),
        "topic": card.get("topic"),
        "priority": card.get("priority"),
        "objective": str(card.get("objective", ""))[:160],
        "allowed_writes": list(card.get("allowed_writes") or [])[:10],
        "updated_at": card.get("updated_at", ""),
        "review_at": card.get("review_at", ""),
        "validation_status": card.get("validation_status", "unreported"),
        "terminal_substatus": terminal_substatus,
        "operational_error": operational_error[:300] or None,
        "quality_reviewer_eligible": (
            terminal_substatus == "review_ready" and manager_ready is None
        ),
        "manager_reviewable": manager_reviewable,
        "manager_ready_lenses": list(aggregate.get("lenses") or []),
        "manager_ready_receipt_sha256": card.get(
            "manager_ready_receipt_sha256"
        ),
        "runner_task_batch_mismatch": mismatch or None,
    }


def _compact_blocked_entry(card: dict[str, Any], mismatch: str) -> dict[str, Any]:
    terminal_review = card.get("terminal_review")
    terminal_failure = card.get("terminal_failure")
    terminal_substatus = str(
        card.get("terminal_substatus")
        or (
            terminal_review.get("substatus")
            if isinstance(terminal_review, dict)
            else ""
        )
        or (
            terminal_failure.get("substatus")
            if isinstance(terminal_failure, dict)
            else ""
        )
        or ""
    )
    terminal_review_evidence: dict[str, Any] = {}
    if isinstance(terminal_review, dict):
        review_evidence = terminal_review.get("evidence")
        if isinstance(review_evidence, dict):
            terminal_review_evidence = review_evidence
    terminal_failure_evidence: dict[str, Any] = {}
    if isinstance(terminal_failure, dict):
        failure_evidence = terminal_failure.get("evidence")
        if isinstance(failure_evidence, dict):
            terminal_failure_evidence = failure_evidence
    request_id = (
        terminal_review_evidence.get("request_id")
        or terminal_failure_evidence.get("request_id")
        or card.get("launch_request_id")
    )
    operational_error = str(
        terminal_review_evidence.get("error")
        or terminal_failure_evidence.get("error")
        or card.get("blocker_reason")
        or card.get("validation_error")
        or ""
    )
    entry: dict[str, Any] = {
        "task_id": card.get("task_id"),
        "runner": card.get("runner"),
        "claimed_by": card.get("claimed_by"),
        "topic": card.get("topic"),
        "priority": card.get("priority"),
        "objective": str(card.get("objective", ""))[:160],
        "allowed_writes": list(card.get("allowed_writes") or [])[:10],
        "updated_at": card.get("updated_at", ""),
        "review_at": card.get("review_at", ""),
        "validation_status": card.get("validation_status", "unreported"),
        "terminal_substatus": terminal_substatus,
        "operational_error": operational_error[:300] or None,
        "quality_reviewer_eligible": False,
        "runner_task_batch_mismatch": mismatch or None,
    }
    if request_id is not None:
        entry["request_id"] = request_id
    launch_request_id = card.get("launch_request_id")
    if launch_request_id is not None:
        entry["launch_request_id"] = launch_request_id
    if "workspace_retained" in card:
        entry["workspace_retained"] = card["workspace_retained"]
    return entry


def _is_operational_finalization_failure(entry: dict[str, Any]) -> bool:
    substatus = str(entry.get("terminal_substatus") or "")
    if substatus == "finalize_failed":
        return True
    error = str(entry.get("operational_error") or "")
    return substatus == "validation_failed" and (
        error.startswith("validation_exec_scratch_unavailable:")
        or error.startswith(
            "validation_failed:validation_exec_scratch_unavailable:"
        )
    )


def _is_operational_worker_failure(entry: dict[str, Any]) -> bool:
    """Precise operational predicate for blocked ``worker_failed`` cards.

    Returns True only when the entry is ``worker_failed`` AND the recorded
    error carries a supervisor/process infrastructure signature (e.g.
    ``supervisor_incomplete:state=running:rc=None``). Ordinary provider/user
    errors -- monthly credit limits, quota exhaustion, model refusals -- are
    NOT AIWorkHub operational failures and are excluded from
    ``operational_failures``.
    """
    if str(entry.get("terminal_substatus") or "") != "worker_failed":
        return False
    error = str(entry.get("operational_error") or "")
    _supervisor_process_markers = (
        "supervisor_incomplete:",
        "supervisor_incomplete_",
        "supervisor_crashed:",
        "supervisor_died:",
        "supervisor_missing:",
        "supervisor_aborted:",
        "supervisor_unreachable:",
        "process_missing:",
        "process_crashed:",
        "process_unreachable:",
    )
    return any(marker in error for marker in _supervisor_process_markers)


def _stale_processing_entry(
    card: dict[str, Any],
    mismatch: str,
    now_dt: datetime,
    threshold_hours: float,
) -> dict[str, Any] | None:
    last_ts = card.get("updated_at") or card.get("started_at") or card.get("claimed_at")
    parsed = _iso_parse(last_ts)
    if parsed is None:
        return None
    stale_hours = (now_dt - parsed).total_seconds() / 3600.0
    if stale_hours < threshold_hours:
        return None
    return {
        "task_id": card.get("task_id"),
        "runner": card.get("runner"),
        "claimed_by": card.get("claimed_by"),
        "topic": card.get("topic"),
        "last_activity_at": last_ts,
        "last_activity_field": (
            "updated_at" if card.get("updated_at")
            else "started_at" if card.get("started_at")
            else "claimed_at"
        ),
        "stale_hours": round(stale_hours, 1),
        "runner_task_batch_mismatch": mismatch or None,
    }


def _validation_fact_entry(card: dict[str, Any], lifecycle_state: str) -> dict[str, Any]:
    return {
        "task_id": card.get("task_id"),
        "runner": card.get("runner"),
        "topic": card.get("topic"),
        "lifecycle_state": lifecycle_state,
        "validation_status": card.get("validation_status", "unreported"),
        "validation_error": (str(card.get("validation_error", ""))[:200] or None),
        "blocker_reason": (str(card.get("blocker_reason", ""))[:200] or None),
        "last_activity_at": card.get("updated_at", ""),
    }


COMPLETION_PROCESS_SUMMARY_SCHEMA_ID = "aiworkhub.completion_process_summary.v2"
_LIVE_PROCESS_STATES = frozenset({"launching", "running", "finalizing"})
_BLOCKED_LIFECYCLE_STATE = "blocked"


def fold_completion_inbox_reply(result: dict[str, Any]) -> dict[str, Any]:
    """Pure MCP-layer fold of a built completion-inbox reply.

    Keeps only live agent_processes rows (plus liveness-lost rows), drops
    blocked-card latest_validation_facts, and returns a new dict; the input
    is never mutated. Counts for every dropped row are kept under
    ``processes_by_state`` / ``processes_omitted`` and
    ``counts.latest_validation_facts_blocked_omitted``.
    """
    folded = dict(result)
    processes_block = result.get("agent_processes")
    if isinstance(processes_block, dict):
        rows = processes_block.get("processes")
        rows = rows if isinstance(rows, list) else []
        review_ids = {
            entry.get("task_id")
            for key in ("review_queue", "quality_review_pending")
            for entry in (result.get(key) or [])
            if isinstance(entry, dict) and entry.get("task_id")
        }
        by_state: dict[str, int] = {}
        kept: list[dict[str, Any]] = []
        for row in rows:
            state = str(row.get("state") or "") if isinstance(row, dict) else ""
            by_state[state] = by_state.get(state, 0) + 1
            if isinstance(row, dict) and (
                state in _LIVE_PROCESS_STATES
                or row.get("liveness_lost")
                or (state == "review_ready" and row.get("task_id") in review_ids)
            ):
                kept.append(row)
        folded["agent_processes"] = {
            **processes_block,
            "schema_id": COMPLETION_PROCESS_SUMMARY_SCHEMA_ID,
            "processes": kept,
            "processes_by_state": by_state,
            "processes_omitted": len(rows) - len(kept),
        }
    facts = result.get("latest_validation_facts")
    blocked_omitted = 0
    if isinstance(facts, list):
        kept_facts = [
            fact
            for fact in facts
            if not (
                isinstance(fact, dict)
                and fact.get("lifecycle_state") == _BLOCKED_LIFECYCLE_STATE
            )
        ]
        blocked_omitted = len(facts) - len(kept_facts)
        folded["latest_validation_facts"] = kept_facts
    counts = dict(result.get("counts") or {})
    counts["latest_validation_facts_blocked_omitted"] = blocked_omitted
    folded["counts"] = counts
    folded["blocked_validation_facts_detail_tool"] = "aiworkhub_task_show"
    return folded


def build_completion_inbox(
    topic: str | None = None,
    limit: int = 200,
    stale_processing_hours: float = DEFAULT_STALE_PROCESSING_HOURS,
    *,
    _list_tasks=None,
    _show_task=None,
) -> dict[str, Any]:
    """READ-ONLY: combined completion-inbox facts for Codex orchestration.

    Facets:
      * ``review_queue``: cards in canonical state "review" (awaiting Codex),
        excluding non-reviewable finalizer failures, newest ``updated_at``
        first.
      * ``operational_failures``: legacy ``review/finalize_failed`` cards and
        narrowly retryable validation-scratch failures that require retained
        finalization retry rather than quality review.
      * ``stale_processing``: cards in canonical state "processing" whose
        last recorded activity timestamp (``updated_at``, falling back to
        ``started_at`` then ``claimed_at``) is older than
        ``stale_processing_hours``, oldest-first.
      * ``runner_mismatch_warnings``: batch-token mismatches (runner
        ``*_bNN`` vs task_id ``*_BNN``) across every fetched pending/
        processing/review card -- a local pure replica of
        ``taskctl.py::_runner_task_batch_mismatch``.
      * ``latest_validation_facts``: ``validation_status``/
        ``validation_error``/``blocker_reason`` as currently recorded on
        every fetched card -- the only per-task validation signal available
        without executing anything.
      * ``read_errors`` (B280, additive): bounded, scoped read-tool-failure
        records -- ``scope: "list"`` for a failed/raising ``taskctl list``
        call (per canonical status queried) and ``scope: "show"`` for a
        failed/raising ``taskctl show <task_id>`` call. Each entry carries
        ``error_kind`` (``"nonzero_returncode"``, ``"exception"``,
        ``"not_found"``, ``"json_parse_error"``, ``"invalid_card"``, or
        ``"task_identity_mismatch"``) and a truncated ``error_message``.
        Missing or unusable live target evidence fails closed and never
        authorizes terminal exclusion. This is what lets a caller distinguish
        "the queue is genuinely empty" from "the read tool failed" -- neither
        case is ever an uncaught exception out of this function.

    Never mutates the parent queue: only ``list``/``show`` (read-only)
    taskctl subcommands are issued, via the existing ``core.run_taskctl``
    write gate (which stays closed by default and is never opened here).
    Every LIST/SHOW call is exception-guarded (B280) -- a read-source failure
    always degrades to a bounded ``read_errors`` entry, never an uncaught
    exception out of ``build_completion_inbox`` itself.
    """
    now_dt = _now()
    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    fetch_errors: list[dict[str, Any]] = []
    read_errors: list[dict[str, Any]] = []

    buckets: list[tuple[str, list[dict[str, Any]]]] = []
    for cstatus in ("pending", "processing", "review", "blocked"):
        cards, errs, r_errs = _fetch_full_cards(
            cstatus, topic, safe_limit, _list_tasks=_list_tasks, _show_task=_show_task
        )
        buckets.append((cstatus, cards))
        fetch_errors.extend(errs)
        read_errors.extend(r_errs)

    cards_by_status = dict(buckets)
    scanned_cards = [card for _status, cards in buckets for card in cards]
    cards_by_id = {
        str(card.get("task_id") or ""): card
        for card in scanned_cards
        if card.get("task_id")
    }
    show_fn = _show_task if _show_task is not None else core.show_task
    enrich_errors, projection_incomplete = _enrich_artifact_target_cards(
        scanned_cards, cards_by_id, show_fn
    )
    read_errors.extend(enrich_errors)
    terminal_artifacts_excluded, excluded_ids = task_plan.terminal_artifact_projection(
        scanned_cards, cards_by_id
    )
    if excluded_ids:
        buckets = [
            (
                cstatus,
                [
                    card
                    for card in cards
                    if str(card.get("task_id") or "") not in excluded_ids
                ],
            )
            for cstatus, cards in buckets
        ]
        cards_by_status = dict(buckets)

    review_entries = [
        _compact_review_entry(card, _runner_task_batch_mismatch(card))
        for card in cards_by_status["review"]
    ]
    operational_failures = [
        entry
        for entry in review_entries
        if _is_operational_finalization_failure(entry)
    ]
    quality_review_pending = [
        entry
        for entry in review_entries
        if not _is_operational_finalization_failure(entry)
        and not entry.get("manager_reviewable")
    ]
    review_queue = [
        entry
        for entry in review_entries
        if not _is_operational_finalization_failure(entry)
        and entry.get("manager_reviewable")
    ]
    review_queue.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    operational_failures.sort(
        key=lambda x: x.get("updated_at", ""), reverse=True
    )

    _blocked_failure_keys = {
        (e.get("task_id"), e.get("request_id")) for e in operational_failures
    }
    for card in cards_by_status.get("blocked", []):
        entry = _compact_blocked_entry(card, _runner_task_batch_mismatch(card))
        terminal_sub = entry.get("terminal_substatus")
        if (
            terminal_sub != "finalize_failed"
            and not _is_operational_worker_failure(entry)
        ):
            continue
        key = (entry.get("task_id"), entry.get("request_id"))
        if key in _blocked_failure_keys:
            continue
        _blocked_failure_keys.add(key)
        operational_failures.append(entry)

    stale_processing = []
    for card in cards_by_status["processing"]:
        stale_entry = _stale_processing_entry(
            card, _runner_task_batch_mismatch(card), now_dt, stale_processing_hours
        )
        if stale_entry:
            stale_processing.append(stale_entry)
    stale_processing.sort(key=lambda x: x["stale_hours"], reverse=True)

    runner_mismatch_warnings = []
    for cstatus, cards in buckets:
        for card in cards:
            mismatch = _runner_task_batch_mismatch(card)
            if mismatch:
                runner_mismatch_warnings.append({
                    "task_id": card.get("task_id"),
                    "runner": card.get("runner"),
                    "claimed_by": card.get("claimed_by"),
                    "topic": card.get("topic"),
                    "lifecycle_state": cstatus,
                    "warning": mismatch,
                })

    latest_validation_facts = [
        _validation_fact_entry(card, cstatus)
        for cstatus, cards in buckets
        for card in cards
    ]

    return {
        "tool": "aiworkhub_completion_inbox",
        "contract": "B275_v1_readonly_completion_inbox",
        "generated_at": now_dt.isoformat(),
        "readonly": True,
        "authority_flags": _authority_flags(),
        "filters": {
            "topic": topic,
            "limit": safe_limit,
            "stale_processing_hours": stale_processing_hours,
        },
        "review_queue": review_queue,
        "quality_review_pending": quality_review_pending,
        "operational_failures": operational_failures,
        "stale_processing": stale_processing,
        "runner_mismatch_warnings": runner_mismatch_warnings,
        "latest_validation_facts": latest_validation_facts,
        "terminal_artifacts_excluded": terminal_artifacts_excluded,
        "terminal_projection_incomplete": projection_incomplete,
        "counts": {
            "pending_scanned": len(cards_by_status["pending"]),
            "processing_scanned": len(cards_by_status["processing"]),
            "review_scanned": len(cards_by_status["review"]),
            "blocked_scanned": len(cards_by_status.get("blocked", [])),
            "review_queue": len(review_queue),
            "quality_review_pending": len(quality_review_pending),
            "operational_failures": len(operational_failures),
            "stale_processing": len(stale_processing),
            "runner_mismatch_warnings": len(runner_mismatch_warnings),
            "latest_validation_facts": len(latest_validation_facts),
            "terminal_artifacts_excluded": len(excluded_ids),
            "fetch_errors": len(fetch_errors),
            "read_errors": len(read_errors),
        },
        "fetch_errors": fetch_errors,
        "read_errors": read_errors,
        "mutation": {
            "queue_mutated": False,
            "write_gate_bypassed": False,
            "write_command_invoked": False,
            "agent_or_process_launched": False,
            "writes_allowed_env": core.writes_allowed(),
        },
    }


# ---------------------------------------------------------------------------
# ONE bounded review packet (audit 2026-09-08, problem 5).
#
# The evidence a manager needs to decide a ``review_ready`` candidate is
# already persisted -- validation rows with their declared commands and output
# tails, the quality gate's checks and blockers, the worker MCP gate and its
# receipt-conformance verdict, required outputs, destructive-diff checks, the
# effective tier and its per-lens status, the reviewer findings, the
# reachability observation -- and it is spread across six nested objects on one
# card. Reading it by hand was the manager's own discovery cost: measured over
# the 2026-09-08 worker audit, discovery was 39% of every byte a worker read
# and reviewer lenses spent 85% of theirs re-acquiring what the server already
# held.
#
# This assembles that into ONE object, bounded, from persisted data only. It
# reads nothing live, launches nothing, and decides nothing: every verdict here
# was already recorded by the gate that produced it. What it adds is that they
# arrive together and under a size bound.
# ---------------------------------------------------------------------------

REVIEW_PACKET_SCHEMA_ID = "aiworkhub.review_packet.v1"

# The size bound, and it is enforced by MEASUREMENT, not by hope: the packet is
# encoded, and while it exceeds this the sections below are dropped in the
# declared order and named in ``truncation``. 90 KB is the target the audit
# set; the encoder never returns more.
REVIEW_PACKET_MAX_BYTES = 90_000

# Per-field caps applied before the whole-packet bound, so a single pathological
# field cannot consume the budget and force every other section out.
_PACKET_TAIL_CHARS = 2_000
_PACKET_TEXT_CHARS = 600
# NF-2026-01115: reviewer finding summary/evidence is not held to the 600-char
# field cap; only this safety cap (marked ``<key>_clipped``) and the whole-packet
# drop order shrink it.
_PACKET_FINDING_TEXT_CHARS = 4_000
_PACKET_MAX_ROWS = 60
# Text kept on a finding or observation once its prose must shrink; the id and
# the dispose id are never touched.
_PACKET_SHORT_TEXT_CHARS = 120
# Citation-drift statuses that do not block: collapsed to counts before any
# blocking row is considered.
_PACKET_NON_BLOCKING_CITATION = ("moved", "ok")

# Dropped or collapsed in this order while the finalized packet exceeds the
# bound. Least decisive first: the advisory per-finding diff context
# (NF-2026-02396) goes first, since the worktree still holds it. Then passing
# gate rows collapse to counts, then the output tails (re-readable from the
# artifact bundle), then gate evidence. The blockers (failed destructive diff,
# broken citation) are never removed here.
# Reviewer observations and findings are never dropped: only their prose
# shrinks, so no finding id or dispose id is ever lost.
# NF-2026-01101: diff.changed_paths is never dropped either. Each path is
# already capped at 300 chars, and a packet that says changed_path_count N
# with changed_paths [] hides the one fact a reviewer cannot re-derive.
_PACKET_DROP_ORDER = (
    "finding_diff_context",
    "gate_rows_non_blocking",
    "validation_output_tails",
    "gate_checks_passed",
    "validation",
    "gate_checks",
    "reviewer_observations_prose",
    "reviewer_findings_prose",
)
# Sections no declared drop reduces further. When the packet cannot fit, the
# packet names the largest one still standing (dotted "section.child").
_PACKET_IRREDUCIBLE_SECTIONS = (
    "review.findings",
    "review.observations",
    "decision.dispose_calls",
    "decision",
    "gates.destructive_diff_checks",
    "gates.citation_drift",
    "diff.changed_paths",
)


def _packet_text(value: Any, limit: int = _PACKET_TEXT_CHARS) -> str:
    return str(value or "")[:limit]


def _packet_finding_clip_marks(finding: dict[str, Any]) -> dict[str, bool]:
    """``summary_clipped`` / ``evidence_clipped`` for text cut at the safety cap.

    NF-2026-01115: finding prose is carried whole up to ``_PACKET_FINDING_TEXT_CHARS``
    and shrinks only through the declared drop order; a cut is always marked.
    """
    return {
        f"{key}_clipped": True
        for key in ("summary", "evidence")
        if len(str(finding.get(key) or "")) > _PACKET_FINDING_TEXT_CHARS
    }


def _packet_rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [row for row in value[:_PACKET_MAX_ROWS] if isinstance(row, dict)]


def _packet_failure_digest(value: Any) -> dict[str, Any] | None:
    """Re-bound a stored ``pytest_failure_digest``; ``None`` when not one."""
    if (
        not isinstance(value, dict)
        or value.get("schema") != validation_runner.PYTEST_FAILURE_DIGEST_SCHEMA
    ):
        return None
    failures = []
    for entry in value.get("failures") or []:
        if not isinstance(entry, dict) or len(failures) >= 40:
            continue
        # NF-2026-01166: the node id keeps the identifier bound (same constant as
        # the digest producer); an id still over it is cut and flagged clipped.
        test_limit = validation_runner.PYTEST_DIGEST_TEST_MAX_CHARS
        raw_test = str(entry.get("test") or "")
        item: dict[str, Any] = {
            "kind": "error" if entry.get("kind") == "error" else "failed",
            "test": _packet_text(raw_test, test_limit),
            "message": _packet_text(entry.get("message"), 300),
        }
        if entry.get("test_clipped") is True or len(raw_test) > test_limit:
            item["test_clipped"] = True
        failures.append(item)
    omitted = value.get("omitted")
    omitted = omitted if isinstance(omitted, int) and not isinstance(omitted, bool) else 0
    totals = value.get("totals")
    return {
        "schema": validation_runner.PYTEST_FAILURE_DIGEST_SCHEMA,
        "failures": failures,
        "totals": _packet_text(totals, 300) if isinstance(totals, str) else None,
        "omitted": max(0, omitted),
    }


def _packet_validation_rows(evidence: dict[str, Any]) -> list[dict[str, Any]]:
    """Validation rows as declared/executed pairs with bounded tails."""
    rows = []
    for row in _packet_rows(evidence.get("validation")):
        returncode = row.get("returncode")
        returncode = returncode if isinstance(returncode, int) else None
        pytest_outcomes = row.get("pytest_outcomes")
        if not isinstance(pytest_outcomes, dict):
            pytest_outcomes = validation_runner.pytest_validation_evidence(
                str(row.get("stdout_tail") or ""), returncode
            ).get("pytest_outcomes")
        packet_row = {
            "declared_command": _packet_text(
                row.get("declared_command") or row.get("command")
            ),
            "executed_command": _packet_text(
                row.get("executed_command")
                or " ".join(str(v) for v in (row.get("executed_argv") or []))
            ),
            "returncode": returncode,
            "behavioral_role": _packet_text(row.get("behavioral_role"), 80),
            "duration_seconds": row.get("duration_seconds"),
            "stdout_tail": _packet_text(row.get("stdout_tail"), _PACKET_TAIL_CHARS),
            "stderr_tail": _packet_text(row.get("stderr_tail"), _PACKET_TAIL_CHARS),
            "truncated": bool(
                row.get("stdout_truncated") or row.get("stderr_truncated")
            ),
        }
        if isinstance(pytest_outcomes, dict):
            packet_row["pytest_outcomes"] = {
                str(key): value
                for key, value in pytest_outcomes.items()
                if isinstance(value, int) and not isinstance(value, bool)
            }
        if isinstance(row.get("failure_excerpt"), str) and row["failure_excerpt"]:  # NF-2026-03209
            packet_row["failure_excerpt"] = _packet_text(row["failure_excerpt"], _PACKET_TAIL_CHARS)
        first_failure = row.get("pytest_first_failure")
        if isinstance(first_failure, str) and first_failure:
            packet_row["pytest_first_failure"] = _packet_text(
                first_failure, _PACKET_TAIL_CHARS
            )
        failure_digest = _packet_failure_digest(row.get("pytest_failure_digest"))
        if failure_digest is not None:
            packet_row["pytest_failure_digest"] = failure_digest
        rows.append(packet_row)
    return rows


def _packet_gate_checks(gate: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "check_id": _packet_text(row.get("check_id"), 200),
            "kind": _packet_text(row.get("kind"), 60),
            "status": _packet_text(row.get("status"), 40),
            "command": _packet_text(row.get("command"), 300),
            "summary": _packet_text(row.get("summary")),
            "error": _packet_text(row.get("error")),
        }
        for row in _packet_rows(gate.get("checks"))
    ]


def _packet_worker_mcp_gate(evidence: dict[str, Any]) -> dict[str, Any]:
    """The MCP gate verdict plus the receipt-conformance blockers under it.

    ``receipt_conformance`` is not a top-level evidence key -- it is nested at
    ``worker_mcp_gate.verification.receipt_conformance``, which is why a
    manager reading the card by hand keeps missing it. It is a green card's
    most common late refusal.
    """
    gate = evidence.get("worker_mcp_gate")
    if not isinstance(gate, dict):
        return {"present": False, "gated": None, "satisfied": None, "blockers": []}
    verification = gate.get("verification")
    conformance = (
        verification.get("receipt_conformance") if isinstance(verification, dict) else None
    )
    conformance = conformance if isinstance(conformance, dict) else {}
    return {
        "present": True,
        "gated": bool(gate.get("gated")),
        "satisfied": gate.get("satisfied"),
        "reason": _packet_text(gate.get("reason")),
        "missing_tools": [
            _packet_text(v, 120) for v in (gate.get("missing_tools") or [])[:20]
        ],
        "stale_tools": [
            _packet_text(v, 120) for v in (gate.get("stale_tools") or [])[:20]
        ],
        "receipt_conformance_status": _packet_text(conformance.get("status"), 60),
        "receipt_conformance_blocking": bool(conformance.get("blocking")),
        "blockers": [
            _packet_text(v, 200) for v in (conformance.get("blockers") or [])[:20]
        ],
    }


def _packet_finding_key(lens: str, finding: dict[str, Any]) -> tuple[str, str, str]:
    """Dedupe key: (path, line, check_id), as the audit specified.

    Reviewer findings carry their location inside ``evidence`` prose rather
    than in structured fields, so the first ``path:line`` in that text is the
    location and the finding id is the check identity. Findings that name no
    location fall back to their own id, which cannot collide across lenses
    because the lens is part of the key.
    """
    text = str(finding.get("evidence") or "")
    match = re.search(r"([\w./\\-]+\.[A-Za-z0-9_]+):(\d+)", text)
    path = match.group(1) if match else ""
    line = match.group(2) if match else ""
    return (path, line, f"{lens}:{str(finding.get('id') or '')}" if not path else str(finding.get("id") or ""))


def _packet_reviewer_sections(
    reviewer_reports: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Deduped actionable findings, deduped observations, and the duplicate count."""
    findings: dict[tuple[str, str, str], dict[str, Any]] = {}
    observations: dict[tuple[str, str, str], dict[str, Any]] = {}
    duplicates = 0
    for report in reviewer_reports if isinstance(reviewer_reports, list) else []:
        if not isinstance(report, dict):
            continue
        lens = _packet_text(report.get("lens"), 40)
        raw_findings = report.get("findings")
        for finding in raw_findings if isinstance(raw_findings, list) else []:
            if not isinstance(finding, dict):
                continue
            key = _packet_finding_key(lens, finding)
            bucket = (
                findings
                if finding.get("disposition") == "defect"
                else observations
            )
            if key in bucket:
                duplicates += 1
                if lens not in bucket[key]["lenses"]:
                    bucket[key]["lenses"].append(lens)
                merged_reviewer = _packet_text(report.get("reviewer_request_id"), 100)
                if merged_reviewer:
                    merged_id = _packet_text(finding.get("id"), 200)
                    bucket[key].setdefault("merged_dispose_targets", []).append(
                        {
                            "reviewer_request_id": merged_reviewer,
                            "dispose_finding_id": f"reviewer:{lens}:{merged_id}",
                        }
                    )
                continue
            reviewer_request_id = _packet_text(report.get("reviewer_request_id"), 100)
            finding_id = _packet_text(finding.get("id"), 200)
            bucket[key] = {
                "id": finding_id,
                "lenses": [lens],
                "severity": _packet_text(finding.get("severity"), 30),
                "disposition": _packet_text(finding.get("disposition"), 40),
                "category": _packet_text(finding.get("category"), 60),
                "path": key[0],
                "line": key[1],
                "summary": _packet_text(finding.get("summary"), _PACKET_FINDING_TEXT_CHARS),
                "evidence": _packet_text(finding.get("evidence"), _PACKET_FINDING_TEXT_CHARS),
                **_packet_finding_clip_marks(finding),
                **(
                    {
                        "reviewer_request_id": reviewer_request_id,
                        "dispose_finding_id": f"reviewer:{lens}:{finding_id}",
                    }
                    if reviewer_request_id
                    else {}
                ),
            }
    return (
        list(findings.values())[:_PACKET_MAX_ROWS],
        list(observations.values())[:_PACKET_MAX_ROWS],
        duplicates,
    )


def _packet_encoded_bytes(packet: dict[str, Any]) -> int:
    return len(
        json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def _packet_collapse_gate_rows(
    gates: dict[str, Any],
    rows_key: str,
    summary_key: str,
    collapsible: tuple[str, ...],
) -> bool:
    """Collapse the rows of ``gates[rows_key]`` whose status is non-blocking to counts.

    Rows with any other status (a failed destructive diff, a broken citation)
    stay whole. The collapsed rows become ``gates[summary_key]``, one count per
    status plus ``rows_omitted``. Returns whether any row was collapsed.
    """
    rows = gates.get(rows_key) or []
    kept: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for row in rows:
        status = str(row.get("status") or "")
        if status in collapsible:
            counts[status] = counts.get(status, 0) + 1
        else:
            kept.append(row)
    if not counts:
        return False
    gates[rows_key] = kept
    gates[summary_key] = {**dict(sorted(counts.items())), "rows_omitted": sum(counts.values())}
    return True


def _packet_shorten_prose(rows: Any) -> bool:
    """Shorten the prose fields of finding or observation rows. Ids are never touched.

    A shortened value is its first ``_PACKET_SHORT_TEXT_CHARS`` characters plus
    an ellipsis. A value already in that form is left alone, so a second pass
    reports no change.
    """
    changed = False
    for row in rows if isinstance(rows, list) else []:
        for key in ("summary", "evidence", "claim", "reproduction", "required_validation"):
            text = row.get(key)
            if not isinstance(text, str):
                continue
            shortened = text[:_PACKET_SHORT_TEXT_CHARS] + "…"
            if len(text) > _PACKET_SHORT_TEXT_CHARS and text != shortened:
                row[key] = shortened
                # NF-2026-01115: the cut is named on the row, never implied.
                row[f"{key}_clipped"] = True
                changed = True
    return changed


def _packet_irreducible_section(packet: dict[str, Any]) -> str:
    """The largest declared irreducible section still standing, or ``""``.

    Only the dotted names in ``_PACKET_IRREDUCIBLE_SECTIONS`` are candidates:
    the parts no declared drop can reduce further. Ties go to the first one in
    tuple order.
    """

    def size(value: Any) -> int:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    best_name = ""
    best_size = -1
    for dotted in _PACKET_IRREDUCIBLE_SECTIONS:
        value: Any = packet
        for part in dotted.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value is None:
            continue
        measured = size(value)
        if measured > best_size:
            best_name, best_size = dotted, measured
    return best_name


def _packet_drop(packet: dict[str, Any], section: str) -> bool:
    """Apply one declared drop. Returns whether anything was actually removed."""
    if section == "finding_diff_context":
        # Advisory hunks, re-derivable from the worktree: the first thing to go.
        # Removing an empty stub (worktree absent) lists nothing: no evidence was lost.
        removed = packet.pop("finding_diff_context", None)
        return isinstance(removed, dict) and bool(removed.get("items"))
    if section == "gate_rows_non_blocking":
        # Both collapses run even when the first one alone would fit: the
        # passing rows are noise for the manager, and collapsing both keeps the
        # packet's gate shape the same whenever it had to shrink.
        gates = packet.get("gates", {})
        passed = _packet_collapse_gate_rows(
            gates, "destructive_diff_checks", "destructive_diff_collapsed", ("passed",)
        )
        moved = _packet_collapse_gate_rows(
            gates, "citation_drift", "citation_drift_collapsed", _PACKET_NON_BLOCKING_CITATION
        )
        return passed or moved
    if section == "validation_output_tails":
        rows = packet.get("gates", {}).get("validation") or []
        dropped = False
        for row in rows:
            if row.get("stdout_tail") or row.get("stderr_tail") or row.get("pytest_first_failure"):
                dropped = True
            row["stdout_tail"] = ""
            row["stderr_tail"] = ""
            row["tails_dropped"] = True
            row.pop("pytest_first_failure", None)
        return dropped
    if section == "gate_checks_passed":
        gates = packet.get("gates", {})
        rows = gates.get("quality_gate_checks") or []
        kept = [row for row in rows if row.get("status") != "passed"]
        gates["quality_gate_checks"] = kept
        return len(kept) != len(rows)
    if section == "reviewer_observations_prose":
        return _packet_shorten_prose(packet.get("review", {}).get("observations"))
    if section == "validation":
        gates = packet.get("gates", {})
        had = bool(gates.get("validation"))
        gates["validation"] = []
        return had
    if section == "gate_checks":
        gates = packet.get("gates", {})
        had = bool(gates.get("quality_gate_checks"))
        gates["quality_gate_checks"] = []
        return had
    if section == "reviewer_findings_prose":
        return _packet_shorten_prose(packet.get("review", {}).get("findings"))
    return False


REVIEW_DECISION_SCHEMA_ID = "aiworkhub.review_decision.v1"

# The three tools a decision section prefills. The decision test asserts every
# prefilled argument dict against that tool's own ``inspect.signature``.
_DECISION_ACCEPT_TOOL = "aiworkhub_agent_accept_review"
_DECISION_DISPOSE_TOOL = "aiworkhub_manager_review_finding_dispose"
_DECISION_REJECT_TOOL = "aiworkhub_task_reject_review"
# The accept fold's blocker kinds (process_launcher_accept_review._blocker):
# a finding blocker is answered by a disposition, the approval blocker by
# ``confirm_high_risk`` on the accept call -- two different manager acts.
_DECISION_FINDING_BLOCKER_KIND = "refinement_required"
_DECISION_HIGH_RISK_APPROVAL_KIND = "explicit_human_approval_missing"
_DECISION_HIGH_TIER = "high"
# NF-2026-01111: the reject that reaches REJECT_DEPTH_CAP is the last one
# before the card is continued as a new capped successor.
_REJECT_DEPTH_UNAVAILABLE_CHARS = 80


def continue_capped_next_action(task_id: str) -> str:
    """The exact supersede call that continues a reject-depth-capped card.

    The single owner of that call's text: the packet's reject warning and
    ``aiworkhub_task_reject_review``'s ``next_action`` replies both use it.
    """
    return f"aiworkhub_task_supersede(task_id={task_id}, continue_capped=true)"


def reject_depth_fields(card: dict[str, Any]) -> dict[str, Any]:
    """``{reject_count, reject_cap}`` for ``card``, from ``review_state_fields``.

    The count ``aiworkhub_task_show`` reports (NF-2026-02241). The packet reads
    it once where it is built, so :func:`_packet_decision` stays read-only; the
    reject reply reads it from the post-reject card. A count that cannot be
    derived is ``None`` plus ``reject_count_unavailable`` -- never a guessed 0.
    """
    try:
        repo: Any = core.repo_root()
    except Exception:  # noqa: BLE001 -- reported as unavailable, never as zero
        repo = None
    try:
        from aiworkhub import manager_card_amend

        fields = manager_card_amend.review_state_fields(card, repo=repo, manager=None)
    except Exception as exc:  # noqa: BLE001 -- advisory data must not break the packet
        return {
            "reject_count": None,
            "reject_cap": None,
            "reject_count_unavailable": type(exc).__name__[:_REJECT_DEPTH_UNAVAILABLE_CHARS],
        }
    count = fields.get("reject_count")
    cap = fields.get("reject_cap")
    depth: dict[str, Any] = {
        "reject_count": count if task_store.is_bool_safe_int(count) else None,
        "reject_cap": cap if task_store.is_bool_safe_int(cap) else None,
    }
    if depth["reject_count"] is None:
        depth["reject_count_unavailable"] = _packet_text(
            fields.get("reject_count_unavailable") or "reject_count_not_derived",
            _REJECT_DEPTH_UNAVAILABLE_CHARS,
        )
    return depth


def _decision_reject_depth(packet: dict[str, Any], task_id: str) -> dict[str, Any]:
    """``reject_call.reject_depth``: is this reject the last before continuation?

    Built only from the packet's ``reject_depth`` section. An unknown count or
    cap yields ``last_before_continuation: None`` with the cause, never False.
    """
    section = packet.get("reject_depth")
    section = section if isinstance(section, dict) else {}
    count = section.get("reject_count")
    cap = section.get("reject_cap")
    count = count if task_store.is_bool_safe_int(count) else None
    cap = cap if task_store.is_bool_safe_int(cap) else None
    last = count + 1 >= cap if count is not None and cap is not None else None
    depth: dict[str, Any] = {
        "reject_count": count,
        "reject_cap": cap,
        "last_before_continuation": last,
        "note": (
            f"this reject reaches the reject depth cap ({cap}): with relaunch=true "
            f"it continues the card as a new successor via "
            f"{continue_capped_next_action(task_id)}"
            if last
            else ""
        ),
    }
    if last is None:
        depth["reject_count_unavailable"] = _packet_text(
            section.get("reject_count_unavailable")
            or ("reject_cap_unavailable" if count is not None else "reject_depth_not_in_packet"),
            _REJECT_DEPTH_UNAVAILABLE_CHARS,
        )
    return depth


def _packet_decision(packet: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
    """Ready-to-run argument dicts for accept, dispose and reject (NF-2026-01925).

    Built only from what the packet already holds -- its identity, effective
    tier, deduped reviewer findings and the injected ``accept_preview`` fold --
    so it stays read-only. It prefills identifiers and nothing else: every
    ``disposition``, ``reason`` and ``no_new_lesson_reason`` is left empty for
    the manager, and no verdict is chosen. A finding the preview already shows
    a bound disposition for gets no dispose call.
    """
    request_id = str(packet.get("request_id") or "")
    task_id = str(packet.get("task_id") or "")
    risk = packet.get("risk")
    tier = str((risk if isinstance(risk, dict) else {}).get("effective_tier") or "")
    accept_args: dict[str, Any] = {"request_id": request_id, "task_id": task_id}
    if tier.strip().lower() == _DECISION_HIGH_TIER:
        accept_args["confirm_high_risk"] = True
    accept_args["no_new_lesson_reason"] = ""
    lens_reviewers: dict[str, str] = {}
    for row in _packet_rows(preview.get("per_lens")):
        lens = str(row.get("lens") or "")
        reviewer = str(row.get("request_id") or "")
        if lens and reviewer and row.get("usable") and lens not in lens_reviewers:
            lens_reviewers[lens] = reviewer
    disposed: set[tuple[str, str]] = set()
    for row in _packet_rows(preview.get("finding_dispositions")):
        disposed_id = str(row.get("finding_id") or "")
        if disposed_id:
            disposed.add((str(row.get("reviewer_request_id") or ""), disposed_id))
    disposed_ids = {finding_id for _, finding_id in disposed}
    review = packet.get("review")
    review = review if isinstance(review, dict) else {}
    # A process_limit observation blinds its lens until disposed
    # (NF-2026-01762), so it gets the same prefilled dispose call a defect does.
    observations = review.get("observations") or []
    findings = list(review.get("findings") or []) + [
        row
        for row in (observations if isinstance(observations, list) else [])
        if isinstance(row, dict) and row.get("disposition") == "process_limit"
    ]
    dispose_calls: list[dict[str, Any]] = []
    pending_ids: set[str] = set()
    disposed_count = 0
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        lenses = finding.get("lenses") or [""]
        lens = str(lenses[0] or "")
        primary_finding_id = str(
            finding.get("dispose_finding_id")
            or f"reviewer:{lens}:{finding.get('id') or ''}"
        )
        targets: list[tuple[str, str, str]] = [
            (lens, primary_finding_id, str(finding.get("reviewer_request_id") or ""))
        ]
        merged = finding.get("merged_dispose_targets")
        for target in merged if isinstance(merged, list) else []:
            if not isinstance(target, dict):
                continue
            merged_finding_id = str(target.get("dispose_finding_id") or "")
            merged_reviewer = str(target.get("reviewer_request_id") or "")
            if not merged_finding_id or not merged_reviewer:
                continue
            parts = merged_finding_id.split(":", 2)
            merged_lens = parts[1] if len(parts) == 3 else ""
            targets.append((merged_lens, merged_finding_id, merged_reviewer))
        for target_lens, finding_id, reviewer_request_id in targets:
            source = "reviewer_report"
            if not reviewer_request_id:
                reviewer_request_id = lens_reviewers.get(target_lens, "")
                source = (
                    "accept_preview_per_lens" if reviewer_request_id else "unresolved"
                )
            if (reviewer_request_id, finding_id) in disposed or (
                not reviewer_request_id and finding_id in disposed_ids
            ):
                disposed_count += 1
                continue
            pending_ids.add(finding_id)
            dispose_calls.append(
                {
                    "tool": _DECISION_DISPOSE_TOOL,
                    "arguments": {
                        "task_id": task_id,
                        "request_id": request_id,
                        "reviewer_request_id": reviewer_request_id,
                        "finding_id": finding_id,
                        "disposition": "",
                    },
                    "severity": _packet_text(finding.get("severity"), 30),
                    "lens": _packet_text(target_lens, 40),
                    "summary": _packet_text(finding.get("summary"), 200),
                    # NF-2026-01115: a cut is marked; the whole text stays on
                    # review.findings under the same finding id.
                    **(
                        {"summary_clipped": True}
                        if len(str(finding.get("summary") or "")) > 200
                        or finding.get("summary_clipped")
                        else {}
                    ),
                    "reviewer_request_id_source": source,
                }
            )
    preview_section = packet.get("accept_preview")
    preview_section = preview_section if isinstance(preview_section, dict) else {}
    finding_prefix = f"{_DECISION_FINDING_BLOCKER_KIND}:"
    remaining: list[dict[str, Any]] = []
    finding_blockers: list[dict[str, Any]] = []
    approval_blockers: list[dict[str, Any]] = []
    for row in _packet_rows(preview_section.get("blockers")):
        kind = str(row.get("kind") or "")
        error = str(row.get("error") or "")
        if kind == _DECISION_HIGH_RISK_APPROVAL_KIND:
            approval_blockers.append(dict(row))
        elif (
            kind == _DECISION_FINDING_BLOCKER_KIND
            and error.startswith(finding_prefix)
            and error[len(finding_prefix):] in pending_ids
        ):
            finding_blockers.append(dict(row))
        else:
            remaining.append(dict(row))
    if approval_blockers and "confirm_high_risk" not in accept_args:
        # The live preview owes explicit approval whatever tier the packet
        # recorded ('', 'critical', stale); keep the documented key order.
        lesson_reason = accept_args.pop("no_new_lesson_reason", "")
        accept_args["confirm_high_risk"] = True
        accept_args["no_new_lesson_reason"] = lesson_reason
    return {
        "schema_id": REVIEW_DECISION_SCHEMA_ID,
        "effective_tier": _packet_text(tier, 20),
        "accept_call": {"tool": _DECISION_ACCEPT_TOOL, "arguments": accept_args},
        "dispose_calls": dispose_calls,
        "reject_call": {
            "tool": _DECISION_REJECT_TOOL,
            # reject_review names the review request ``predecessor_request_id``.
            "arguments": {
                "task_id": task_id,
                "predecessor_request_id": request_id,
                "reason": "",
            },
            # NF-2026-01111: beside ``arguments``, never inside it -- those
            # keys are checked against the reject tool's own signature.
            "reject_depth": _decision_reject_depth(packet, task_id),
        },
        "already_disposed_finding_count": disposed_count,
        # Blockers no finding disposition answers; an unevaluated preview is
        # named as such, never read as "nothing remains".
        "blockers_after_dispositions": remaining,
        "blockers_after_dispositions_evaluated": bool(preview_section.get("evaluated")),
        "finding_blockers_pending_disposition": finding_blockers,
        "high_risk_approval_blockers": approval_blockers,
        "high_risk_approval_satisfied_by": (
            "accept_call.arguments.confirm_high_risk"
            if "confirm_high_risk" in accept_args and approval_blockers
            else ""
        ),
        # NF-2026-02530: name (never restate) THE policy table that decides
        # which confirmed findings accept_call's manager_correction may lift;
        # its rows live in the accept_review docstring and every refusal. Only
        # a packet carrying reviewer findings names it, so a findings-free
        # packet stays byte-identical and the bound is not spent on it.
        **(
            {
                "manager_correction_policy": (
                    quality_evidence.MANAGER_CORRECTABLE_LENS_SEVERITIES_ID
                ),
            }
            if dispose_calls or any(isinstance(row, dict) for row in findings)
            else {}
        ),
        "disposition_chosen": False,
        "verdict_chosen": False,
    }


# NF-2026-02518: the red-item fold of aiworkhub_manager_close_card. It reads only
# the packet review_packet built (decision section included) and the caller's
# own confirmation; a missing, unreadable or truncated fact is a red row of its
# own, never a pass.
CLOSE_CARD_SCHEMA_ID = "aiworkhub.manager_close_card.v1"
_CLOSE_CARD_REVIEW_READY = "review_ready"
# The lifecycle state (core._lifecycle_state, the one classifier) of a card whose
# accept already landed: close_card hands it straight to the accept tool, which
# answers ``already_accepted`` itself (process_launcher_acceptance keys on it too).
_CLOSE_CARD_FINISHED_STATE = "finished"
_CLOSE_CARD_ID_CHARS = 160
_CLOSE_CARD_REASON_CHARS = 200


def _close_card_red(item_id: Any, kind: str, reason: Any) -> dict[str, str]:
    return {
        "id": _packet_text(item_id, _CLOSE_CARD_ID_CHARS) or kind,
        "kind": kind,
        "reason": _packet_text(reason, _CLOSE_CARD_REASON_CHARS) or kind,
    }


def _close_card_tier_needs_confirmation(tier: str) -> bool | None:
    """Whether ``tier`` requires ``confirm_high_risk``; None for a tier no profile names.

    Read from the accept fold's own risk profiles, never restated here.
    """
    profiles = quality_evidence.quality_verdict_contract().get("profiles")
    profile = profiles.get(tier) if isinstance(profiles, dict) else None
    if not isinstance(profile, dict):
        return None
    return bool(profile.get("explicit_human_approval_required"))


def _close_card_next_calls(decision: dict[str, Any]) -> list[dict[str, Any]]:
    """The decision's own prefilled calls, unchanged: dispose first, then accept, then reject."""
    calls: list[dict[str, Any]] = []
    dispose_calls = decision.get("dispose_calls")
    if isinstance(dispose_calls, list):
        calls.extend(dict(call) for call in dispose_calls if isinstance(call, dict))
    elif isinstance(dispose_calls, dict):
        # NF-2026-02361: a compacted decision folds the dispose calls into one template.
        calls.append({"tool": _DECISION_DISPOSE_TOOL, "compacted": dict(dispose_calls)})
    for key in ("accept_call", "reject_call"):
        call = decision.get(key)
        if isinstance(call, dict):
            calls.append(dict(call))
    return calls


def _close_card_finding_reds(dispose_calls: Any) -> list[dict[str, str]]:
    """One red row per undisposed finding the decision still prefills a dispose call for."""
    if isinstance(dispose_calls, list):
        reds = []
        for call in dispose_calls:
            if not isinstance(call, dict):
                reds.append(_close_card_red("decision.dispose_calls", "decision_unreadable", "dispose call is not an object"))
                continue
            arguments = call.get("arguments")
            arguments = arguments if isinstance(arguments, dict) else {}
            reds.append(
                _close_card_red(
                    arguments.get("finding_id") or "finding",
                    "undisposed_finding",
                    " ".join(
                        part
                        for part in (
                            str(call.get("severity") or ""),
                            str(call.get("lens") or ""),
                            str(call.get("summary") or ""),
                        )
                        if part
                    )
                    or "reviewer finding without a disposition",
                )
            )
        return reds
    if isinstance(dispose_calls, dict):
        finding_ids = dispose_calls.get("finding_ids")
        finding_ids = finding_ids if isinstance(finding_ids, list) else []
        reds = [
            _close_card_red(finding_id, "undisposed_finding", "reviewer finding without a disposition")
            for finding_id in finding_ids
        ]
        count = dispose_calls.get("count")
        omitted = dispose_calls.get("omitted_finding_id_count")
        unnamed = max(
            count - len(finding_ids) if task_store.is_bool_safe_int(count) else 0,
            omitted if task_store.is_bool_safe_int(omitted) else 0,
        )
        if unnamed > 0 or not reds:
            reds.append(
                _close_card_red(
                    "decision.dispose_calls",
                    "undisposed_finding",
                    f"{unnamed} compacted finding(s) without a disposition"
                    if unnamed > 0
                    else "compacted dispose calls name no finding",
                )
            )
        return reds
    return [_close_card_red("decision.dispose_calls", "decision_unreadable", "dispose calls missing")]


def _close_card_validation_reds(packet: dict[str, Any]) -> list[dict[str, str]]:
    """Red rows for declared validation: any non-zero/unknown return code, none, or unreadable."""
    truncation = packet.get("truncation")
    dropped = truncation.get("dropped_sections") if isinstance(truncation, dict) else None
    gates = packet.get("gates")
    rows = gates.get("validation") if isinstance(gates, dict) else None
    if not isinstance(dropped, list) or "validation" in dropped or not isinstance(rows, list):
        return [_close_card_red("gates.validation", "validation_unreadable", "validation rows absent or dropped from the packet")]
    if not rows:
        return [_close_card_red("gates.validation", "validation_absent", "no validation row was recorded")]
    reds = []
    for index, row in enumerate(rows):
        returncode = row.get("returncode") if isinstance(row, dict) else None
        if task_store.is_bool_safe_int(returncode) and returncode == 0:
            continue
        command = row.get("declared_command") if isinstance(row, dict) else ""
        reds.append(
            _close_card_red(
                f"validation:{index}",
                "validation_red",
                f"returncode={returncode if returncode is not None else 'unknown'} {command or ''}".strip(),
            )
        )
    return reds


def close_card_red_items(
    packet: Any,
    *,
    request_id: str,
    task_id: str,
    confirm_high_risk: bool,
) -> dict[str, Any]:
    """Red items, prefilled next calls and the close verdict for one card (NF-2026-02518).

    Pure and read-only. ``packet`` is the review packet of ``request_id``;
    ``confirm_high_risk`` is the CALLER's value -- the decision prefill's
    ``confirm_high_risk`` is never read as approval. Red when: the packet is
    unreadable or not ok; its identity differs from the request; the card is
    not ``review_ready``; the effective tier is unknown, or needs confirmation
    the caller did not give; the live preview owes approval the caller did not
    give, was not evaluated, or keeps any blocker no disposition answers; a
    reviewer finding or process_limit observation is undisposed; a validation
    row is not green, missing or dropped. ``green`` is True only when ``red``
    is empty. ``already_closed`` is True for a card already done: its accept
    is the accept tool's own idempotent answer, never this fold's.
    """
    result: dict[str, Any] = {
        "schema_id": CLOSE_CARD_SCHEMA_ID,
        "green": False,
        "already_closed": False,
        "status": "",
        "red": [],
        "next_calls": [],
    }
    if not isinstance(packet, dict):
        result["red"] = [_close_card_red("review_packet", "packet_unreadable", type(packet).__name__)]
        return result
    if not packet.get("ok"):
        result["red"] = [
            _close_card_red("review_packet", "packet_error", packet.get("error") or "packet_not_ok")
        ]
        return result
    decision = packet.get("decision")
    if not isinstance(decision, dict):
        result["red"] = [_close_card_red("decision", "decision_unreadable", "packet carries no decision section")]
        return result
    result["next_calls"] = _close_card_next_calls(decision)
    status = packet.get("status")
    status = status if isinstance(status, dict) else {}
    canonical_status = str(status.get("canonical_status") or "")
    substatus = str(status.get("terminal_substatus") or "")
    result["status"] = _packet_text(canonical_status, 40)
    accept_call = decision.get("accept_call")
    accept_args = accept_call.get("arguments") if isinstance(accept_call, dict) else None
    accept_args = accept_args if isinstance(accept_args, dict) else {}
    red: list[dict[str, str]] = []
    if (
        str(accept_args.get("request_id") or "") != str(request_id)
        or str(accept_args.get("task_id") or "") != str(task_id)
    ):
        red.append(
            _close_card_red(
                "decision.accept_call",
                "identity_mismatch",
                "decision accept call does not name this request and task",
            )
        )
    if core._lifecycle_state({"status": canonical_status}) == _CLOSE_CARD_FINISHED_STATE and not red:
        result["already_closed"] = True
        return result
    if substatus != _CLOSE_CARD_REVIEW_READY:
        red.append(
            _close_card_red(
                "status.terminal_substatus",
                "not_review_ready",
                f"terminal_substatus={substatus or 'unknown'} status={canonical_status or 'unknown'}",
            )
        )
    tier = str(decision.get("effective_tier") or "").strip().lower()
    needs_confirmation = _close_card_tier_needs_confirmation(tier)
    if needs_confirmation is None:
        red.append(_close_card_red("risk.effective_tier", "tier_unknown", f"effective_tier={tier or 'missing'}"))
    elif needs_confirmation and not confirm_high_risk:
        red.append(
            _close_card_red(
                "confirm_high_risk",
                "high_risk_confirmation_missing",
                f"{tier} tier: pass confirm_high_risk=true to give the explicit approval",
            )
        )
    if not confirm_high_risk and not any(
        row["kind"] == "high_risk_confirmation_missing" for row in red
    ):
        for row in _packet_rows(decision.get("high_risk_approval_blockers")):
            red.append(
                _close_card_red(
                    "confirm_high_risk",
                    "high_risk_confirmation_missing",
                    row.get("error") or row.get("kind"),
                )
            )
            break
    if not decision.get("blockers_after_dispositions_evaluated"):
        red.append(_close_card_red("accept_preview", "preview_unevaluated", "the accept preview was not evaluated"))
    for row in _packet_rows(decision.get("blockers_after_dispositions")):
        red.append(_close_card_red(row.get("kind") or "blocker", "preview_blocker", row.get("error") or row.get("kind")))
    red.extend(_close_card_finding_reds(decision.get("dispose_calls")))
    red.extend(_close_card_validation_reds(packet))
    result["red"] = red
    result["green"] = not red
    return result


def close_card_accept_refused(tool: str, error: Any) -> dict[str, str]:
    """The one red row of a green card whose accept still refused (its own ``error``)."""
    return _close_card_red(tool, "accept_refused", error or "accept_refused")


# NF-2026-02361: the one decision field review_packet may shrink, named under
# ``truncation.compacted_sections`` when it does.
_DECISION_COMPACTED_SECTION = "decision.dispose_calls"


def _packet_compact_decision(packet: dict[str, Any], max_bytes: int) -> bool:
    """Fold ``decision.dispose_calls`` into one template and an id list.

    The accept and reject argument dicts are never touched. The per-finding
    calls become ``{count, finding_ids, omitted_finding_id_count, template}``:
    ``template`` is the dispose argument dict without ``finding_id`` (its
    ``reviewer_request_id`` is blank when the findings span several reviewers;
    ``reviewer_request_ids`` then lists them all and ``finding_reviewer_index[i]``
    is the position of finding_ids[i]'s reviewer in it). ``finding_ids`` keeps
    the call order and is never cut: no finding id or dispose id is dropped.
    Only finding prose shrinks (see ``_packet_shorten_prose``); a packet that
    still exceeds ``max_bytes`` is reported with ``within_bound`` false.
    Returns whether it compacted.
    """
    decision = packet.get("decision")
    if not isinstance(decision, dict):
        return False
    calls = decision.get("dispose_calls")
    if not isinstance(calls, list) or not calls:
        return False
    arguments = [
        call["arguments"]
        for call in calls
        if isinstance(call, dict) and isinstance(call.get("arguments"), dict)
    ]
    finding_ids = [str(args.get("finding_id") or "") for args in arguments]
    finding_reviewers = [str(args.get("reviewer_request_id") or "") for args in arguments]
    reviewer_ids = list(dict.fromkeys(finding_reviewers))
    template = {
        key: value
        for key, value in (arguments[0] if arguments else {}).items()
        if key != "finding_id"
    }
    folded: dict[str, Any] = {
        "compacted": True,
        "tool": _DECISION_DISPOSE_TOOL,
        "count": len(finding_ids),
        "finding_ids": finding_ids,
        # Every id is kept; the count stays for shape stability.
        "omitted_finding_id_count": 0,
        "template": template,
        # Whole, never row-capped: finding_reviewer_index points into it.
        "reviewer_request_ids": reviewer_ids,
    }
    if len(reviewer_ids) > 1:
        template["reviewer_request_id"] = ""
        position = {reviewer: i for i, reviewer in enumerate(reviewer_ids)}
        folded["finding_reviewer_index"] = [position[reviewer] for reviewer in finding_reviewers]
    decision["dispose_calls"] = folded
    truncation = packet.setdefault("truncation", {})
    compacted = truncation.setdefault("compacted_sections", [])
    if _DECISION_COMPACTED_SECTION not in compacted:
        compacted.append(_DECISION_COMPACTED_SECTION)
    return True


def _packet_finalized_bytes(packet: dict[str, Any]) -> int:
    """Bytes of ``packet`` once review_packet adds its own size trailer.

    ``encoded_bytes`` and ``truncation.within_bound`` are appended after the
    measurement; compaction budgets for them (with the longer ``false``) so the
    returned packet itself, not just its pre-trailer body, honours the bound.
    """
    truncation = packet.get("truncation")
    finalized = {
        **packet,
        "encoded_bytes": _packet_encoded_bytes(packet),
        "truncation": {
            **(truncation if isinstance(truncation, dict) else {}),
            "within_bound": False,
        },
    }
    return _packet_encoded_bytes(finalized)


def _packet_citation_drift_row(row: dict[str, Any]) -> dict[str, Any]:
    """One bounded citation-drift row of the packet's ``gates`` section."""
    return {
        "doc": _packet_text(row.get("doc"), 300),
        "doc_line": row.get("doc_line"),
        "citation": _packet_text(row.get("citation"), 300),
        "replacement": _packet_text(row.get("replacement"), 300),
        "status": _packet_text(row.get("status"), 40),
    }


def _packet_preview_lenses(per_lens: Any, reviewer_reports: Any) -> list[dict[str, Any]] | None:
    """Lens rows from accept_preview's live ``per_lens``, or None to keep the verdict's.

    The review-ready verdict predates the reviewers, so it reports every lens
    as skipped with no findings; the preview's per-lens state and the reviewers'
    own reports are the later, truer reading.
    """
    if not isinstance(per_lens, list) or not per_lens:
        return None
    counts: dict[str, list[int]] = {}
    for report in reviewer_reports if isinstance(reviewer_reports, list) else []:
        if not isinstance(report, dict):
            continue
        row = counts.setdefault(str(report.get("lens") or ""), [0, 0])
        raw_findings = report.get("findings")
        for finding in raw_findings if isinstance(raw_findings, list) else []:
            if isinstance(finding, dict):
                row[0 if finding.get("disposition") == "defect" else 1] += 1
    rows: list[dict[str, Any]] = []
    for entry in _packet_rows(per_lens):
        lens = str(entry.get("lens") or "")
        found, observed = counts.get(lens, [0, 0])
        rows.append(
            {
                "lens": _packet_text(lens, 40),
                "state": _packet_text(entry.get("state"), 60),
                "usable": bool(entry.get("usable")),
                "required": bool(entry.get("required")),
                "selected": bool(entry.get("selected")),
                "finding_count": found,
                "observation_count": observed,
            }
        )
    return rows


def _packet_steering_section(request_id: str) -> dict[str, Any] | None:
    """The RM-2026-00047 steering section, or ``None`` when no history exists.

    The ordered history comes from :func:`worker_steering.review_section`; a
    broken seq order is its typed conformance error, never reordered. Each
    message is bounded here to the packet's text limit (``message_sha256``
    still names the full text in the durable store). An unreadable store is
    reported as ``unavailable``, never as "no corrections".
    """

    from aiworkhub import worker_steering

    try:
        section = worker_steering.review_section(core.repo_root(), str(request_id))
    except Exception as exc:  # noqa: BLE001 -- unreadable is reported, not skipped
        return {
            "schema_id": worker_steering.REVIEW_SECTION_SCHEMA_ID,
            "request_id": _packet_text(request_id, 100),
            "state": "unavailable",
            "reason": type(exc).__name__,
        }
    if section.get("state") == "absent":
        return None
    for row in section.get("corrections") or []:
        message = str(row.get("message") or "")
        if len(message) > _PACKET_TEXT_CHARS:
            row["message"] = message[:_PACKET_TEXT_CHARS]
            row["message_clipped"] = True
    return section


def _review_packet_sections(
    request_id: str,
    *,
    card: dict[str, Any] | None = None,
    task_id: str = "",
    show_fn: Any = None,
    accept_preview: dict[str, Any] | None = None,
    reviewer_reports: Any = None,
    max_bytes: int = REVIEW_PACKET_MAX_BYTES,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The untruncated packet sections and the normalized preview (NF-2026-02151).

    The single owner of every section :func:`review_packet` and
    :func:`review_digest` read. Stored evidence only: no gate, test, CI or git
    call happens here. A packet whose ``ok`` is False is the named read error.
    """
    packet: dict[str, Any] = {
        "schema_id": REVIEW_PACKET_SCHEMA_ID,
        "request_id": str(request_id),
        "task_id": str(task_id),
        "ok": True,
        "readonly": READONLY,
    }
    if card is None:
        if not task_id:
            return {**packet, "ok": False, "error": "task_id_required_without_card"}, {}
        fetched, read_error = _show_one_card(show_fn or core.show_task, task_id)
        if fetched is None:
            return {**packet, "ok": False, "error": "card_unreadable",
                    "read_error": read_error}, {}
        card = fetched
    manager_ready = task_store.manager_ready_marker(card)
    card_terminal = card.get("terminal_review")
    card_substatus = str(
        card.get("terminal_substatus")
        or (
            card_terminal.get("substatus")
            if isinstance(card_terminal, dict)
            else ""
        )
        or ""
    )
    # NF-2026-01741: a review_ready card whose manager-ready marker is not yet
    # derived still gets its packet -- the manager needs it exactly then --
    # flagged pending with the accept fold's own outstanding blockers.
    readiness_pending = manager_ready is None and card_substatus == "review_ready"
    packet["manager_ready"] = (
        manager_ready["manager_ready"]
        if manager_ready is not None
        else None
        if readiness_pending
        else {"schema_id": "aiworkhub.manager_ready_legacy.v1"}
    )
    terminal = card.get("terminal_review")
    terminal = terminal if isinstance(terminal, dict) else {}
    evidence = terminal.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    gate = evidence.get("quality_gate")
    gate = gate if isinstance(gate, dict) else {}
    verdict = gate.get("quality_verdict")
    verdict = verdict if isinstance(verdict, dict) else {}
    # The finalizer's own observation first, the accept-time profile second:
    # they are the same computation at two moments, and where both exist the
    # review-ready one is what this candidate was actually planned against.
    profile = gate.get("review_risk_profile")
    if not isinstance(profile, dict) or profile.get("error"):
        profile = gate.get("risk_profile")
    profile = profile if isinstance(profile, dict) else {}
    identity = evidence.get("request_identity")
    identity = identity if isinstance(identity, dict) else {}
    changed_paths = [
        _packet_text(value, 300) for value in (evidence.get("changed_paths") or [])
    ][:200]
    hashes = evidence.get("changed_path_hashes")
    hashes = hashes if isinstance(hashes, dict) else {}
    if reviewer_reports is None:
        reviewer_reports = verdict.get("reviewer_reports")
    findings, observations, duplicate_count = _packet_reviewer_sections(reviewer_reports)
    preview = accept_preview if isinstance(accept_preview, dict) else {}
    preview_lenses = _packet_preview_lenses(preview.get("per_lens"), reviewer_reports)
    validation_rows = _packet_validation_rows(evidence)
    validation_skipped_total = sum(
        int(row["pytest_outcomes"].get("skipped", 0))
        for row in validation_rows
        if isinstance(row.get("pytest_outcomes"), dict)
    )
    # NF-2026-02370: re-partitioned by the card's own allowed_writes, so a gate
    # recorded before the split was stored still surfaces only actionable rows.
    from aiworkhub import quality_evidence

    drift_in_scope, drift_outside_scope = quality_evidence.partition_citation_drift_by_scope(
        _packet_rows(gate.get("review_ready_citation_drift")), card.get("allowed_writes")
    )
    drift_outside_scope = (
        drift_outside_scope
        + _packet_rows(gate.get("review_ready_citation_drift_outside_scope"))
    )[:_PACKET_MAX_ROWS]
    # NF-2026-03255: display only; a finished card never shows review_ready as current.
    from aiworkhub import mcp_summary_folds

    shown_substatus = _packet_text(terminal.get("substatus") or card_substatus, 60)
    status_block: dict[str, Any] = {
        "canonical_status": _packet_text(card.get("status"), 40),
        "terminal_substatus": shown_substatus,
        "error": _packet_text(evidence.get("error")),
    }
    finished_view = mcp_summary_folds.finished_card_display(card)
    if finished_view is not card and shown_substatus == "review_ready":
        status_block["terminal_substatus"] = "finished"
        status_block[mcp_summary_folds.FINISHED_SUBSTATUS_BEFORE_KEY] = shown_substatus
    packet.update(
        {
            "task_id": str(task_id or identity.get("task_id") or card.get("task_id") or ""),
            "identity": {
                "request_id": _packet_text(identity.get("request_id") or request_id, 100),
                "task_id": _packet_text(identity.get("task_id") or card.get("task_id"), 300),
                "runner": _packet_text(identity.get("runner") or card.get("runner"), 120),
                "topic": _packet_text(identity.get("topic") or card.get("topic"), 120),
                "claim_epoch": _packet_text(card.get("claim_epoch"), 40),
                "adapter_id": _packet_text(evidence.get("adapter_id"), 120),
                "model": _packet_text(evidence.get("model"), 120),
            },
            "status": status_block,
            "risk": {
                "effective_tier": _packet_text(profile.get("effective_tier"), 20),
                "requested_tier": _packet_text(profile.get("requested_tier"), 20),
                "signals": [_packet_text(v, 60) for v in (profile.get("signals") or [])][:30],
                "required_reviewer_lenses": [
                    _packet_text(v, 40)
                    for v in (profile.get("required_reviewer_lenses") or [])
                ][:10],
                "card_declared_risk_tier": _packet_text(card.get("risk_tier"), 20),
                "source": (
                    "review_ready_observation"
                    if isinstance(gate.get("review_risk_profile"), dict)
                    else "accept_time_profile" if gate.get("risk_profile") else "absent"
                ),
            },
            "gates": {
                "quality_gate_passed": gate.get("passed"),
                "quality_gate_blockers": [
                    _packet_text(v, 200) for v in (gate.get("blocking_checks") or [])
                ][:40],
                "quality_gate_config_error": _packet_text(gate.get("config_error")),
                "quality_gate_checks": _packet_gate_checks(gate),
                "validation": validation_rows,
                "worker_mcp_gate": _packet_worker_mcp_gate(evidence),
                "required_outputs": [
                    {
                        "path": _packet_text(row.get("path"), 300),
                        "pattern": _packet_text(row.get("pattern"), 300),
                        "bytes": row.get("bytes"),
                        "unchanged_allowed": bool(row.get("unchanged_allowed")),
                    }
                    for row in _packet_rows(evidence.get("required_outputs"))
                ],
                "destructive_diff_checks": [
                    {
                        "check_id": _packet_text(row.get("check_id"), 200),
                        "status": _packet_text(row.get("status"), 40),
                        "summary": _packet_text(row.get("summary")),
                    }
                    for row in _packet_rows(
                        gate.get("review_ready_destructive_diff_checks")
                        or evidence.get("destructive_diff_checks")
                    )
                ],
                "citation_drift": [
                    _packet_citation_drift_row(row) for row in drift_in_scope
                ],
                # NF-2026-02370: drift in a doc outside allowed_writes, which
                # the worker cannot fix; present only when there is any.
                **(
                    {
                        "citation_drift_outside_scope": [
                            _packet_citation_drift_row(row) for row in drift_outside_scope
                        ]
                    }
                    if drift_outside_scope
                    else {}
                ),
                "behavioral_gate": gate.get("behavioral_gate"),
            },
            "validation_skipped_total": validation_skipped_total,
            "review": {
                "lenses": preview_lenses
                if preview_lenses is not None
                else [
                    {
                        "lens": _packet_text(row.get("lens"), 40),
                        "status": _packet_text(row.get("status"), 60),
                        "finding_count": len(row.get("finding_ids") or []),
                        "observation_count": len(row.get("observation_ids") or []),
                        "independence_rung": _packet_text(row.get("independence_rung"), 60),
                    }
                    for row in _packet_rows(verdict.get("lenses"))
                ],
                "findings": findings,
                "observations": observations,
                "duplicate_findings_collapsed": duplicate_count,
                "refine_required": verdict.get("refine_required"),
            },
            "diff": {
                "changed_path_count": len(evidence.get("changed_paths") or []),
                "hashed_path_count": len(hashes),
                "required_output_count": len(evidence.get("required_outputs") or []),
                "changed_paths": changed_paths,
            },
            "reachability": gate.get("reachability")
            if isinstance(gate.get("reachability"), dict)
            else {"evaluated": False, "reason": "not_recorded_on_this_card"},
            "accept_preview": {
                "evaluated": bool(preview.get("evaluated")),
                "blocked": preview.get("blocked"),
                "blockers": [
                    {
                        "kind": _packet_text(row.get("kind"), 80),
                        "error": _packet_text(row.get("error"), 400),
                    }
                    for row in _packet_rows(preview.get("blockers"))
                ],
                "reviewer_request_ids": [
                    _packet_text(v, 100)
                    for v in (preview.get("reviewer_request_ids") or [])
                ][:20],
                "reviewer_request_id_source": _packet_text(
                    preview.get("reviewer_request_id_source"), 60
                ),
            },
            "truncation": {"dropped_sections": [], "max_bytes": int(max_bytes)},
            "mutation": {
                "queue_mutated": False,
                "write_gate_bypassed": False,
                "write_command_invoked": False,
                "agent_or_process_launched": False,
            },
        }
    )
    # NF-2026-01111: read here, with the card in hand, so review_packet and
    # review_digest both hand _packet_decision a packet that already holds it.
    packet["reject_depth"] = reject_depth_fields(card)
    if readiness_pending:
        # The blocker vocabulary is the accept fold's (``accept_preview``),
        # copied before truncation so a dropped section cannot erase it. An
        # unevaluated preview is named as such, never read as "no blockers".
        packet["manager_readiness"] = "pending"
        packet["outstanding_accept_blockers"] = [
            dict(row) for row in packet["accept_preview"]["blockers"]
        ]
        packet["outstanding_accept_blockers_evaluated"] = packet["accept_preview"][
            "evaluated"
        ]
    return packet, preview


# NF-2026-01200: the worker's own final result, shown when the candidate changed
# nothing. Read through the launcher's one result-line reader, never re-parsed here.
_PACKET_WORKER_RESULT_CHARS = 2_000
_PACKET_WORKER_RESULT_FIELDS = ("subtype", "is_error", "num_turns", "stop_reason")


def _packet_worker_result(request_id: str, task_id: str) -> dict[str, Any]:
    """Bounded ``worker_result`` section; a missing result is named, never empty.

    ``state`` is ``present`` with the result text (``result_clipped`` and
    ``result_chars`` mark any cut), ``absent`` with the reason no result line was
    found, or ``unavailable`` when the process log could not be read.
    """
    from pathlib import Path

    from aiworkhub import process_launcher

    try:
        row = process_launcher._latest_process_row_for_task(task_id, core.repo_root())
    except Exception as exc:  # noqa: BLE001 -- advisory data must not break the packet
        return {"state": "unavailable", "reason": type(exc).__name__}
    if row is None:
        return {"state": "absent", "reason": "no_process_row_for_task"}
    if str(row.get("request_id") or "") != str(request_id):
        return {"state": "absent", "reason": "latest_process_row_is_another_request"}
    stdout_raw = row.get("stdout_path")
    if not stdout_raw:
        return {"state": "absent", "reason": "no_stdout_path_recorded"}
    try:
        event = process_launcher._worker_result_line(Path(str(stdout_raw)))
    except Exception as exc:  # noqa: BLE001 -- advisory data must not break the packet
        return {"state": "unavailable", "reason": type(exc).__name__}
    if not event:
        return {"state": "absent", "reason": "no_result_line_in_stdout"}
    text = str(event.get("result") or "")
    section: dict[str, Any] = {
        "state": "present",
        "result": text[:_PACKET_WORKER_RESULT_CHARS],
        "result_chars": len(text),
        "result_clipped": len(text) > _PACKET_WORKER_RESULT_CHARS,
    }
    for key in _PACKET_WORKER_RESULT_FIELDS:
        value = event.get(key)
        if isinstance(value, (bool, int)):
            section[key] = value
        elif isinstance(value, str):
            section[key] = _packet_text(value, 80)
    return section


# NF-2026-03200: a test that returned this card had assertions changed or removed
# by the candidate. Built by the auto-accept lane (it reads git and the worktree,
# which this module never does) and shown only when there is something to read.
_PACKET_RETURNED_TEST_ROWS = 10
_PACKET_RETURNED_TEST_FIELDS = ("test_id", "change", "base_line", "candidate_line")


def _packet_returned_test_guard(section: Any) -> dict[str, Any] | None:
    """The bounded ``returned_test_guard`` section; ``None`` unless changed/unavailable."""
    from aiworkhub import returned_test_guard

    if not isinstance(section, dict) or section.get("state") not in (
        returned_test_guard.STATE_CHANGED,
        returned_test_guard.STATE_UNAVAILABLE,
    ):
        return None
    rows = [
        {key: _packet_text(row.get(key), 200) for key in _PACKET_RETURNED_TEST_FIELDS}
        for row in _packet_rows(section.get("findings"))
    ][:_PACKET_RETURNED_TEST_ROWS]
    count = section.get("finding_count")
    return {
        "state": _packet_text(section.get("state"), 20),
        "finding_count": count if task_store.is_bool_safe_int(count) else len(rows),
        "findings": rows,
        "reason": _packet_text(section.get("reason"), 200),
    }


def review_packet(
    request_id: str,
    *,
    card: dict[str, Any] | None = None,
    task_id: str = "",
    show_fn: Any = None,
    accept_preview: dict[str, Any] | None = None,
    reviewer_reports: Any = None,
    max_bytes: int = REVIEW_PACKET_MAX_BYTES,
    returned_test_guard: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One bounded review packet for a ``review_ready`` request, from the card.

    Read-only and total. ``card`` may be supplied directly; otherwise it is
    fetched with ``show_fn`` (default :func:`core.show_task`), the same
    read-only path every other facet in this module uses. ``accept_preview`` is
    the fold from
    :func:`process_launcher_accept_review.accept_preview` -- passed in rather
    than called, because that fold needs a live ProcessManager and this module
    holds no launch authority.

    Nothing here is a verdict. Every status in the packet was decided by the
    gate that recorded it; assembling them cannot change one, and a manager
    still accepts through ``accept_review``, which re-runs the whole fold.
    """
    packet, preview = _review_packet_sections(
        request_id,
        card=card,
        task_id=task_id,
        show_fn=show_fn,
        accept_preview=accept_preview,
        reviewer_reports=reviewer_reports,
        max_bytes=max_bytes,
    )
    if not packet.get("ok"):
        return packet
    # NF-2026-02080: advisory CI state of the commit this candidate lands on.
    # The accept preview already fetched it when present; otherwise ask once.
    # Never a blocker, never raises -- an unreadable base is "unavailable".
    base_ci = preview.get("base_ci")
    if not isinstance(base_ci, dict):
        try:
            base_ci = ci_status.base_ci_section(core.repo_root())
        except Exception as exc:  # noqa: BLE001 -- advisory data must not break the packet
            base_ci = {"state": "unavailable", "reason": type(exc).__name__, "warnings": []}
    packet["base_ci"] = base_ci
    # RM-2026-00047: the manager corrections sent to this live attempt, in seq
    # order, with delivered/acked state per seq. Present only when a history
    # exists or cannot be read; a delivered but unacked correction is listed as
    # steering_unacknowledged evidence, never an automatic reject.
    steering = _packet_steering_section(request_id)
    if steering is not None:
        packet["steering"] = steering
    # NF-2026-03200: present only when a returned test's assertions changed (or could
    # not be compared); never in _PACKET_DROP_ORDER, so evidence drops first.
    returned_section = _packet_returned_test_guard(returned_test_guard)
    if returned_section is not None:
        packet["returned_test_guard"] = returned_section
    # NF-2026-01200: a candidate that changed nothing (a read-only run) gives the
    # manager no diff to judge, so the worker's own result is the reason. Only
    # when changed_path_count is 0; a candidate with changes is byte-identical.
    if packet["diff"]["changed_path_count"] == 0:
        packet["worker_result"] = _packet_worker_result(
            request_id, str(packet.get("task_id") or task_id)
        )
    # NF-2026-02396: advisory per-finding diff context from this request's
    # retained worktree. Built before truncation and first in _PACKET_DROP_ORDER,
    # so the bound drops it before any evidence. It never raises into the packet.
    try:
        worktree = task_store._request_worktree_path(core.repo_root(), request_id)
        packet["finding_diff_context"] = review_finding_context.build_section(
            packet["review"]["findings"] + packet["review"]["observations"], worktree
        )
    except Exception as exc:  # noqa: BLE001 -- advisory data must not break the packet
        packet["finding_diff_context"] = {"items": [], "unavailable_reason": type(exc).__name__}
    # NF-2026-01925: built before truncation from the sections already above,
    # and absent from _PACKET_DROP_ORDER, so evidence is always dropped first.
    packet["decision"] = _packet_decision(packet, preview)
    bound = int(max_bytes)
    # The loop measures the finalized packet (encoded_bytes and within_bound
    # included), so a section is never kept on a size the caller will not get.
    for section in _PACKET_DROP_ORDER:
        if _packet_finalized_bytes(packet) <= bound:
            break
        if _packet_drop(packet, section):
            packet["truncation"]["dropped_sections"].append(section)
    # NF-2026-02361: still over the bound with every evidence section gone, the
    # decision is COMPACTED, never dropped: accept/reject stay whole and only
    # the per-finding dispose calls fold. A packet that already fits never
    # reaches this, so it stays byte-identical.
    if _packet_finalized_bytes(packet) > bound:
        _packet_compact_decision(packet, bound)
    within = _packet_finalized_bytes(packet) <= bound
    if not within:
        # The irreducible core does not fit: name the section that could not shrink.
        packet["truncation"]["irreducible_section"] = _packet_irreducible_section(packet)
    # Measured after every truncation key except the trailer, so encoded_bytes
    # describes the body actually returned.
    packet["encoded_bytes"] = _packet_encoded_bytes(packet)
    packet["truncation"]["within_bound"] = within
    return packet


# NF-2026-02151: the compact form of a review packet's decision, carried on a
# review_ready callback member so the manager decides without a
# status/show/packet round trip. Built by _review_packet_sections and
# _packet_decision -- the very code review_packet runs -- never a second fold.
REVIEW_DIGEST_SCHEMA_ID = "aiworkhub.review_digest.v1"
REVIEW_DIGEST_MAX_BYTES = 700
REVIEW_DIGEST_HINT = "aiworkhub_review_packet for detail"
_DIGEST_ITEM_CHARS = 80
_DIGEST_TRUNCATABLE_LISTS = ("open_finding_ids", "blocker_codes")


def review_digest_encoded_bytes(digest: dict[str, Any]) -> int:
    """Bytes of the digest under ``json.dumps`` defaults (the widest encoding)."""
    return len(json.dumps(digest, default=str).encode("utf-8"))


def _review_digest_verdict(preview_section: dict[str, Any]) -> str:
    """The accept preview's verdict; anything not a recorded False is not "clear"."""
    if not preview_section.get("evaluated"):
        return "unevaluated"
    blocked = preview_section.get("blocked")
    if blocked is True:
        return "blocked"
    if blocked is False:
        return "clear"
    return "unknown"


def _review_digest_validation(rows: Any) -> dict[str, int]:
    """Pass/fail counts of the packet's validation rows; no returncode is unknown."""
    counts = {"total": 0, "passed": 0, "failed": 0, "unknown": 0}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        counts["total"] += 1
        returncode = row.get("returncode")
        if isinstance(returncode, bool) or not isinstance(returncode, int):
            counts["unknown"] += 1
        elif returncode == 0:
            counts["passed"] += 1
        else:
            counts["failed"] += 1
    return counts


def _review_digest_fit(digest: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Drop list tails (counts stay) until the digest fits ``max_bytes``."""
    while review_digest_encoded_bytes(digest) > int(max_bytes):
        lists = [
            key
            for key in _DIGEST_TRUNCATABLE_LISTS
            if isinstance(digest.get(key), list) and digest[key]
        ]
        if not lists:
            return {
                "schema_id": REVIEW_DIGEST_SCHEMA_ID,
                "ok": False,
                "error": "digest_over_byte_bound",
                "max_bytes": int(max_bytes),
                "hint": REVIEW_DIGEST_HINT,
            }
        longest = max(lists, key=lambda key: len(digest[key]))
        digest[longest].pop()
        digest["lists_truncated"] = True
    return digest


def review_digest(
    request_id: str,
    *,
    card: dict[str, Any] | None = None,
    task_id: str = "",
    show_fn: Any = None,
    accept_preview: dict[str, Any] | None = None,
    reviewer_reports: Any = None,
    unevaluated_reason: str = "accept_preview_not_supplied",
    max_bytes: int = REVIEW_DIGEST_MAX_BYTES,
) -> dict[str, Any]:
    """A <= ``max_bytes`` digest of :func:`review_packet`'s decision.

    Read-only and stored-evidence only: the same sections and decision fold
    ``review_packet`` builds, minus the advisory ``base_ci`` lookup. An absent
    ``accept_preview`` is reported as ``unevaluated`` with ``unevaluated_reason``
    -- never computed here, never read as "no blockers".
    """
    packet, preview = _review_packet_sections(
        request_id,
        card=card,
        task_id=task_id,
        show_fn=show_fn,
        accept_preview=accept_preview,
        reviewer_reports=reviewer_reports,
    )
    if not packet.get("ok"):
        read_error = packet.get("read_error")
        return _review_digest_fit(
            {
                "schema_id": REVIEW_DIGEST_SCHEMA_ID,
                "ok": False,
                "error": _packet_text(packet.get("error"), _DIGEST_ITEM_CHARS),
                **(
                    {"read_error_kind": _packet_text(read_error.get("error_kind"), 40)}
                    if isinstance(read_error, dict)
                    else {}
                ),
                "hint": REVIEW_DIGEST_HINT,
            },
            max_bytes,
        )
    decision = _packet_decision(packet, preview)
    preview_section = packet["accept_preview"]
    blockers = preview_section.get("blockers") or []
    blocker_codes: list[str] = []
    for row in blockers:
        code = _packet_text(row.get("kind"), _DIGEST_ITEM_CHARS)
        if code not in blocker_codes:
            blocker_codes.append(code)
    open_finding_ids: list[str] = []
    for call in decision.get("dispose_calls") or []:
        finding_id = _packet_text(
            (call.get("arguments") or {}).get("finding_id"), _DIGEST_ITEM_CHARS
        )
        if finding_id and finding_id not in open_finding_ids:
            open_finding_ids.append(finding_id)
    # NF-2026-02439: stored reviewer reports are evidence of open findings even
    # when the accept preview was never run; an unevaluated preview with no
    # stored finding is *unknown*, never zero.
    open_findings_known = bool(preview_section.get("evaluated")) or bool(open_finding_ids)
    gates = packet.get("gates") or {}
    status = packet.get("status") or {}
    digest: dict[str, Any] = {
        "schema_id": REVIEW_DIGEST_SCHEMA_ID,
        "ok": True,
        "verdict": _review_digest_verdict(preview_section),
        "blocker_codes": blocker_codes,
        "blocker_count": len(blockers),
        "quality_gate_passed": gates.get("quality_gate_passed"),
        "validation": _review_digest_validation(gates.get("validation")),
        "open_finding_ids": open_finding_ids if open_findings_known else None,
        "open_finding_count": len(open_finding_ids) if open_findings_known else None,
        "changed_file_count": int((packet.get("diff") or {}).get("changed_path_count") or 0),
        "risk_tier": _packet_text(decision.get("effective_tier"), 20),
        "hint": REVIEW_DIGEST_HINT,
    }
    if not preview_section.get("evaluated"):
        digest["unevaluated_reason"] = _packet_text(unevaluated_reason, 60)
    if packet.get("manager_readiness"):
        digest["manager_readiness"] = _packet_text(packet["manager_readiness"], 20)
    substatus = str(status.get("terminal_substatus") or "")
    if substatus != "review_ready":
        # The card holds no review-ready evidence: say so rather than imply it.
        digest["card_substatus"] = _packet_text(substatus or "absent", 40)
    return _review_digest_fit(digest, max_bytes)
