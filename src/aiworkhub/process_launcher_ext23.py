"""Exit-unknown retry admission for process_launcher (NF-2026-03384).

``process_launcher`` is held at its size ceiling, so the launcher-side glue of
``retry_finalization`` for a worker whose supervisor vanished lives here. After a
machine restart or a killed supervisor nobody saw the worker's exit code; the
retry is admitted only on proof (``terminal_failure_classification``) and the
evidence says ``worker_exit: unknown_supervisor_lost`` -- never exit code 0.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import terminal_failure_classification as _tfc

NOT_SUCCESSFUL_REFUSAL = "finalization_retry_worker_not_successful"
_STAMP_STATES = frozenset({"starting", "running"})


def lost_candidate(manager: Any, latest: Mapping[str, Any]) -> bool:
    """Admission-list pre-filter: a ``worker_failed`` request whose supervisor record has no exit code.

    Only a candidate: :func:`worker_exit_gate` proves the supervisor and child
    dead and the request not cancelled, timed out or over a budget. A request
    whose exit was observed keeps the ordinary ``not_retryable`` refusal.
    """
    raw_path = str(latest.get("supervisor_status_path") or "")
    if str(latest.get("state") or "") != "worker_failed" or not raw_path:
        return False
    try:
        record = manager._read_supervisor_status(Path(raw_path))
    except Exception:  # noqa: BLE001 -- an unreadable record is not a candidate
        return False
    return bool(record) and record.get("exit_code") is None


def _has_retained_changes(workspace: Any) -> bool:
    from . import worker_workspace

    try:
        return bool(worker_workspace.changed_paths(workspace))
    except Exception:  # noqa: BLE001 -- an unmeasurable worktree is not evidence of work
        return False


def worker_exit_gate(
    manager: Any,
    events: Sequence[Mapping[str, Any]],
    metadata: Mapping[str, Any],
    workspace: Any,
    status_path: Path,
    supervisor_status: Mapping[str, Any],
    allow_unfinished: bool,
) -> dict[str, Any]:
    """The retry's worker-exit verdict: ``{}`` (exit 0 observed), ``{"error": ...}`` or evidence fields.

    Evidence fields (``worker_exit``, ``result_event``) mean the exit code was
    never observed, the supervisor and child are proven dead, and the request
    was not cancelled, timed out or over a budget. Without a successful final
    result event the retry is admitted only for ``allow_unfinished`` (the
    manager tool) and only when the retained worktree has changes.
    """
    state = str(supervisor_status.get("state") or "")
    exit_code = _tfc.recovered_exit_code(
        metadata.get("adapter_id"), metadata.get("stdout_path"), supervisor_status.get("exit_code")
    )
    if state == "exited" and exit_code == 0:
        return {}
    refusal = {"error": NOT_SUCCESSFUL_REFUSAL}
    if not _tfc.exit_unknown_after_supervisor_loss(
        supervisor_status, events, manager._event_identity(events)
    ):
        return refusal
    result_event = _tfc.successful_final_result_event(metadata.get("stdout_path"))
    if not result_event and not (allow_unfinished and _has_retained_changes(workspace)):
        return refusal
    if state in _STAMP_STATES:
        # The same settle the launcher gives any dead supervisor's record.
        from . import process_launcher

        process_launcher.finalize_supervisor_record(
            status_path, dict(supervisor_status), "worker_failed",
            _tfc.supervisor_incomplete_reason(state, None).render(),
        )
    return {
        "worker_exit": _tfc.WORKER_EXIT_UNKNOWN_SUPERVISOR_LOST,
        "result_event": result_event,
    }


def exit_unknown(latest: Mapping[str, Any]) -> bool:
    """True when this finalize was admitted by :func:`worker_exit_gate` with an unknown exit."""
    return latest.get("worker_exit") == _tfc.WORKER_EXIT_UNKNOWN_SUPERVISOR_LOST


def unknown_exit_error(latest: Mapping[str, Any], error: str) -> str:
    """The supervisor's incomplete-record text is not this worker's error: clear it."""
    return "" if exit_unknown(latest) else error


def exit_evidence(latest: Mapping[str, Any]) -> dict[str, Any]:
    """The review evidence naming an unobserved exit and whether a result event was seen."""
    if not exit_unknown(latest):
        return {}
    return {
        "worker_exit": _tfc.WORKER_EXIT_UNKNOWN_SUPERVISOR_LOST,
        "result_event": latest.get("result_event") is True,
    }
