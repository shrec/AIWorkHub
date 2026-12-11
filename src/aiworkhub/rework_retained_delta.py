"""NF-2026-02564: rebuild the rework delta of a retained validation_failed worktree.

Owned here (not in ``core``) so ``core`` stays below its module-size ratchet.
Every collaborator from ``core`` and its siblings is imported lazily inside
the function, so importing this module never imports ``core``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping


def rebuilt_retained_rework_delta(
    card: Mapping[str, Any],
    *,
    task_id: str,
    request_id: str,
    claim_epoch: Any,
    identity: Any,
    workspace: Any,
    changed_hashes: Any,
) -> dict[str, Any] | None:
    """Seal the delta a validation_failed candidate never got.

    Only a retained worktree that passes the explicit-predecessor binding
    (same repo, request, task and claim epoch; a real directory) at the
    runtime-owned ``worktrees/<request>/worktree`` location, and whose every
    changed path still hashes to the sealed map, is captured.  The verified
    bytes are sealed by the same builder that seals a review_ready candidate
    (``process_launcher._terminal_rework_delta_evidence``), so no second
    descriptor format exists.  Any failure returns ``None``: the caller keeps
    the reset-to-HEAD behaviour and names ``rework_delta_descriptor_missing``.
    The caller still authenticates the descriptor with its own validator.
    """
    if not request_id or not isinstance(changed_hashes, dict) or not changed_hashes:
        return None
    from . import core, process_launcher, worker_workspace  # local: all import core
    from .successful_rework_recovery import SuccessfulReworkRecoveryError, candidate_entries

    authority_repo = core.repo_root()
    bound, bind_error = core._bind_explicit_reject_review_predecessor(
        request_id=request_id,
        task_id=task_id,
        authority_repo=authority_repo,
        card_claim_epoch=card.get("claim_epoch"),
        workspace=workspace,
        hashes=changed_hashes,
        changed_paths=list(changed_hashes),
        identity=identity,
        claim_epoch=claim_epoch,
    )
    if bind_error or bound is None or not isinstance(workspace, dict):
        return None
    try:
        expected = (
            worker_workspace.configured_runtime_root(authority_repo)
            / "worktrees" / request_id / "worktree"
        )
        retained = Path(str(workspace.get("path") or "").strip())
        if retained.resolve(strict=False) != expected.resolve(strict=False):
            return None
        entries = candidate_entries(retained, changed_hashes)
        descriptor = process_launcher._terminal_rework_delta_evidence(
            worker_workspace.WorkerWorkspace.from_metadata(workspace),
            {"task_id": task_id, "claim_epoch": claim_epoch},
            request_id,
            sorted(changed_hashes),
            captured_entries=entries,
        )
    except (
        SuccessfulReworkRecoveryError,
        worker_workspace.WorkspaceError,
        OSError,
        KeyError,
        TypeError,
        ValueError,
    ):
        return None
    if not isinstance(descriptor, dict) or descriptor.get("sealed") is not True:
        return None
    return descriptor
