"""NF-2026-03312: a contained worker's env-skipped rows run on the host stage while it lives.

A Windows AppContainer worker's validation lane env-skips the tests that need
the host (nested sandbox, native git); until now those rows ran on the host only
in the finalizer, after the worker stopped, so a red one always cost a paid
rework attempt. The worker MCP server of such a worker runs on the host, so
after a green contained run of ALL declared rows ``validation_run`` calls
:func:`attach`, which runs the EXISTING pre-review host stage
(``host_validation_stage.run_env_skip_stage_before_review``) for the routed rows
and hands the worker the failing node ids in the same attempt.

Authority is unchanged: the card is read from the canonical task store of
``ctx.authority_repo`` (never the worker packet) and must name this worker's
task, live claim and request; only commands that card declares and the stage
routes run, on the stage's own tree. The worker passes no argument to it.

Advisory only: every failure of the worker-time run itself (busy CPU slot, live
marker, stage error, unreadable card, bytes moved during the run, any
exception) is ``{"state": "unavailable", "reason": ...}`` and never turns a
green run red; only a judged ``failed`` stage does. The stage result is archived
under its running marker (``archive_result``), so the finalizer and accept never
read it as final; the finalizer's own stage reuses its passed rows (RowReuse).

Without a routed row :func:`attach` returns at once: no stage import, no key in
the result, no cost.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import validation_skip_audit

RESULT_KEY = "host_env_skip"
UNAVAILABLE = "unavailable"
HOST_RUN_LIMIT = "host_run_limit"
# The worker-time stage waits at most this long for the CPU slot.
HOST_RESOURCE_WAIT_SECONDS = 120.0
MAX_HOST_RUNS_PER_REQUEST = 3
MAX_FAILURE_TAIL_CHARS = 2048
MAX_REPORTED_FAILURES = 16
MAX_REASON_CHARS = 300
# Bounded process-local state (one worker server serves one request).
MAX_MEMO_ENTRIES = 64
LIVE_WORKER_STATUSES = frozenset({"claimed", "in_progress"})
# The row fields that route a green row to the host stage, kept on the receipt.
ROUTED_FIELDS: tuple[str, ...] = (
    validation_skip_audit.HOST_STAGE_COMMAND,
    *validation_skip_audit.ENV_SKIP_ROUTED_KEYS,
)

_LOCK = threading.Lock()
# (request id, candidate digest) -> the judged record of that exact candidate.
_MEMO: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
# request id -> host stage runs started for it.
_RUNS: OrderedDict[str, int] = OrderedDict()


class _Unavailable(Exception):
    """The worker-time run cannot judge this candidate now; the reason is reported."""


def reset() -> None:
    """Clear the memo and the per-request run counts (tests)."""
    with _LOCK:
        _MEMO.clear()
        _RUNS.clear()


def _routes(row: Mapping[str, Any]) -> bool:
    return any(row.get(key) for key in validation_skip_audit.ENV_SKIP_ROUTED_KEYS)


def routed_fields(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """The routed env-skip fields of one lane row; ``{}`` for a row that does not route.

    ``{}`` keeps a non-routed receipt byte-for-byte what it was.
    """
    if not isinstance(row, Mapping) or not _routes(row):
        return {}
    return {key: row[key] for key in ROUTED_FIELDS if row.get(key)}


def withheld_fields(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """The receipt fields of a green row withheld as an environment skip; ``{}`` otherwise.

    NF-2026-03338: such a row ran to completion (``returncode`` is ``None`` only
    because the audit withheld the green), so it is a ``validation_environment``
    outcome with its counts and output tail, never a launch failure.
    """
    if not isinstance(row, Mapping) or row.get(validation_skip_audit.VALIDATION_ENV_SKIPPED) is not True:
        return {}
    return {
        "failure_class": "validation_environment",
        "reason": str(row.get("infrastructure") or "")[:MAX_REASON_CHARS],
        "pytest_returncode": row.get("pytest_returncode"),
        "pytest_outcomes": row.get("pytest_outcomes"),
        validation_skip_audit.ENV_SKIP_ROUTE_WITHHELD_REASON: row.get(
            validation_skip_audit.ENV_SKIP_ROUTE_WITHHELD_REASON
        ),
        "diagnostic_tail": str(row.get("stdout_tail") or "")[-2000:],
    }


def unavailable(reason: str) -> dict[str, Any]:
    """The advisory state of a worker-time run that judged nothing."""
    return {"state": UNAVAILABLE, "reason": str(reason)[:MAX_REASON_CHARS]}


def attach(ctx: Any, result: dict[str, Any], workspace: Any, candidate_digest: str) -> bool:
    """Run the routed rows of *result* on the host stage; the new ``all_passed``.

    Called only after a green contained run of every declared row. Never
    raises. ``False`` (and ``result["all_passed"] = False``) only for a judged
    ``failed`` host stage; ``result["host_env_skip"]`` then carries, per
    failing row, the command, returncode, failing node ids and bounded tails.
    """
    rows = [row for row in result.get("results") or () if isinstance(row, Mapping)]
    if not any(_routes(row) for row in rows):
        return True
    try:
        outcome = _outcome(ctx, rows, workspace, str(candidate_digest or ""))
    except _Unavailable as exc:
        outcome = unavailable(str(exc))
    except Exception as exc:  # noqa: BLE001 -- advisory: never raises, never turns green red
        outcome = unavailable(f"{type(exc).__name__}:{exc}")
    result[RESULT_KEY] = outcome
    if outcome.get("state") == "failed":
        result["all_passed"] = False
        return False
    return True


def _outcome(
    ctx: Any, rows: Sequence[Mapping[str, Any]], workspace: Any, candidate_digest: str
) -> dict[str, Any]:
    request_id, task_id = str(ctx.request_id), str(ctx.task_id)
    if not candidate_digest:
        raise _Unavailable("candidate_digest_unknown")
    key = (request_id, candidate_digest)
    with _LOCK:
        cached = _MEMO.get(key)
        if cached is not None:
            return {**cached, "unchanged_since_last_run": True}
        if _RUNS.get(request_id, 0) >= MAX_HOST_RUNS_PER_REQUEST:
            raise _Unavailable(HOST_RUN_LIMIT)
    card = _canonical_card(ctx)
    evidence = _evidence(rows, workspace)
    from . import host_validation_stage as hvs

    if not hvs.evidence_has_env_skip_routes(evidence):
        raise _Unavailable("env_skip_route_unrouted")
    if hvs.running_marker_live(hvs.stage_dir(ctx.authority_repo, request_id)):
        raise _Unavailable("host_stage_marker_live")
    with _LOCK:
        runs = _RUNS.pop(request_id, 0)
        if runs >= MAX_HOST_RUNS_PER_REQUEST:
            _RUNS[request_id] = runs
            raise _Unavailable(HOST_RUN_LIMIT)
        _RUNS[request_id] = runs + 1
        while len(_RUNS) > MAX_MEMO_ENTRIES:
            _RUNS.popitem(last=False)
    stage = hvs.run_env_skip_stage_before_review(
        ctx.authority_repo,
        card,
        request_id,
        task_id,
        workspace,
        evidence,
        resource_wait_seconds=HOST_RESOURCE_WAIT_SECONDS,
        archive_result=True,
    )
    if stage is None:
        raise _Unavailable("env_skip_route_unrouted")
    if _current_digest(workspace) != candidate_digest:
        raise _Unavailable("candidate_bytes_moved")
    record = hvs.env_skip_run_record(card, evidence, stage)
    if record["state"] == "failed":
        record["failures"] = _failures(hvs, card, evidence, stage)
    elif record["state"] != "passed":
        raise _Unavailable(f"host_stage_state:{record['state']}")
    with _LOCK:
        _MEMO[key] = dict(record)
        while len(_MEMO) > MAX_MEMO_ENTRIES:
            _MEMO.popitem(last=False)
    return record


def _canonical_card(ctx: Any) -> dict[str, Any]:
    """This worker's card from the canonical task store, or :class:`_Unavailable` naming why."""
    from . import task_store

    try:
        card = task_store.get_task(ctx.authority_repo, str(ctx.task_id))
    except Exception as exc:  # noqa: BLE001 -- an unreadable card is reported, never a pass
        raise _Unavailable(f"card_unreadable:{type(exc).__name__}:{exc}") from exc
    if not isinstance(card, Mapping):
        raise _Unavailable("card_unreadable:not_found")
    if card.get("task_id") != ctx.task_id:
        raise _Unavailable("card_task_mismatch")
    if (
        str(card.get("worker_status") or "") not in LIVE_WORKER_STATUSES
        or str(card.get("claimed_by") or "") != str(ctx.runner)
    ):
        raise _Unavailable("card_claim_not_live")
    if str(card.get("launch_request_id") or "") != str(ctx.request_id):
        raise _Unavailable("card_request_mismatch")
    return dict(card)


def _evidence(rows: Sequence[Mapping[str, Any]], workspace: Any) -> dict[str, Any]:
    """``{validation, changed_path_hashes}`` built with the finalizer's own helpers.

    The changed paths (plus the packet's inherited rework paths) are captured and
    hashed by ``successful_rework_recovery`` exactly as the finalizer seals them,
    so the stage's row input digest matches and the finalizer reuses a passed
    row. A different path set only costs that reuse, never a verdict.
    """
    from . import worker_workspace
    from .successful_rework_recovery import capture_candidate_paths, captured_path_hashes

    changed = set(worker_workspace.changed_paths(workspace))
    changed.update(str(path) for path in getattr(workspace, "inherited_rework_paths", ()) or ())
    hashes = captured_path_hashes(capture_candidate_paths(Path(workspace.path), sorted(changed)))
    if not hashes:
        raise _Unavailable("candidate_empty")
    return {"validation": [dict(row) for row in rows], "changed_path_hashes": dict(hashes)}


def _current_digest(workspace: Any) -> str:
    from .worker_ai_tools_mcp import _candidate_bytes_digest

    return _candidate_bytes_digest(Path(workspace.path), workspace.allowed_writes)


def _tail(text: object) -> str:
    value = str(text or "")
    return value[-MAX_FAILURE_TAIL_CHARS:]


def _failures(
    hvs: Any, card: Mapping[str, Any], evidence: Mapping[str, Any], stage: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Per failing host row: command, returncode, failing node ids and bounded tails."""
    return [
        {
            "command": row.get("command"),
            "returncode": row.get("returncode"),
            "host_returncode": row.get("host_returncode"),
            "timed_out": bool(row.get("timed_out")),
            "failed_node_ids": hvs._failed_node_ids(row),
            "stdout_tail": _tail(row.get("stdout_tail")),
            "stderr_tail": _tail(row.get("stderr_tail")),
        }
        for row in hvs.env_skip_failure_rows(card, evidence, stage)[:MAX_REPORTED_FAILURES]
    ]
