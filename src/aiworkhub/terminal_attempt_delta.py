"""NF-2026-01152: a provider-launched attempt's retained delta survives its death.

A Claude run whose OAuth session expired after 55 minutes of in-scope edits
landed on ``blocked/launch_failed`` through ``task_store.mark_launch_failed``,
which records no ``terminal_failure``.  ``core.retry_terminal_task`` then found
no ``changed_paths`` to authenticate and relaunched from HEAD with
``predecessor_carry="no_changes"`` while the edits sat in the retained
worktree.  This module measures that retained worktree with the same machinery
``task_store._transient_retry_rework_carry`` already uses (pinned runtime
worktree, ``worker_workspace.changed_paths``, the card-scope filter and
``process_launcher_evidence.retained_candidate_seal_evidence``) and binds the
result to the blocked episode through
``task_store.record_launch_failed_attempt_delta``, so the existing
NF-2026-01662 carry authenticates it unchanged.

It never imports ``process_launcher`` and never raises: a measurement failure
is a named reason, never a failed terminal transition.  A provider that never
started leaves the card exactly as before.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from . import process_launcher_evidence, task_store, worker_workspace

UNMEASURED_PREFIX = "attempt_delta_unmeasured:"
UNRECORDED_PREFIX = "attempt_delta_unrecorded:"
PROVIDER_NEVER_STARTED = "provider_never_started"
WORKSPACE_NOT_RETAINED = "attempt_workspace_not_retained"
NO_CHANGES = "no_changes"


def provider_started(
    supervisor_state: str, supervisor_status: Mapping[str, Any] | None
) -> bool:
    """True only when the supervisor recorded a spawned provider child."""
    if str(supervisor_state or "") == "spawn_failed" or not isinstance(
        supervisor_status, Mapping
    ):
        return False
    pid = supervisor_status.get("child_pid")
    if isinstance(pid, bool):
        return False
    try:
        return int(pid) > 0
    except (TypeError, ValueError):
        return False


def measure_retained_attempt_delta(
    root: str | Path,
    workspace: Any,
    metadata: Mapping[str, Any],
    request_id: str,
) -> tuple[dict[str, Any] | None, str]:
    """The attempt's terminal evidence, or ``(None, reason)``.  Never raises.

    ``changed_paths`` lists every measured path; only the in-scope ones are
    hashed and sealed, exactly as the transient retry derives them, so an
    out-of-scope path is recorded by the carry and never carried.
    """
    if workspace is None:
        return None, "attempt_workspace_not_isolated"
    try:
        workspace_path = Path(str(workspace.path))
        pinned = task_store._pinned_runtime_worktree(
            Path(str(workspace.repo)).resolve(strict=True),
            Path(root).resolve(strict=True),
            workspace_path,
            workspace_path.resolve(strict=True),
            request_id,
            collected=False,
        )
        if not pinned:
            return None, "attempt_workspace_unpinned"
        changed = list(worker_workspace.changed_paths(workspace))
        allowed = list(workspace.allowed_writes)
        in_scope = [
            path for path in changed if task_store._candidate_path_in_scope(path, allowed)
        ]
        sealed = (
            process_launcher_evidence.retained_candidate_seal_evidence(
                workspace, dict(metadata), request_id, in_scope, "processing"
            )
            if in_scope
            else {}
        )
    except Exception as exc:  # noqa: BLE001 -- measurement never blocks the terminal
        return None, f"{UNMEASURED_PREFIX}{type(exc).__name__}"
    if not changed:
        return None, NO_CHANGES
    return {**sealed, "request_id": request_id, "changed_paths": changed}, ""


def record_launch_failed_attempt_delta(
    root: str | Path,
    workspace: Any,
    metadata: Mapping[str, Any],
    request_id: str,
    *,
    supervisor_state: str,
    supervisor_status: Mapping[str, Any] | None,
    retained: bool,
) -> str:
    """Bind a blocked ``launch_failed`` attempt's delta to its card.

    Called after ``mark_launch_failed`` landed; returns the named outcome and
    never raises, so the terminal transition it follows is never undone.
    """
    if not provider_started(supervisor_state, supervisor_status):
        return PROVIDER_NEVER_STARTED
    if not retained:
        return WORKSPACE_NOT_RETAINED
    evidence, reason = measure_retained_attempt_delta(
        root, workspace, metadata, request_id
    )
    if evidence is None and reason == NO_CHANGES:
        return NO_CHANGES
    try:
        _recorded, state = task_store.record_launch_failed_attempt_delta(
            root,
            str(metadata["task_id"]),
            runner=str(metadata["runner"]),
            request_id=request_id,
            evidence=evidence,
            reason=reason,
        )
    except Exception as exc:  # noqa: BLE001 -- the transition already landed
        return f"{UNRECORDED_PREFIX}{type(exc).__name__}"
    return state
