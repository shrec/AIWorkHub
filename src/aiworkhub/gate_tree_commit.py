"""NF-2026-02589: a combined validation tree is built from ONE canonical commit.

``worker_workspace.create_combined_validation_workspace(..., head_before=oid)``
builds one union attempt; :func:`restart_on_head_move` brackets every attempt
with canonical ``HEAD``. The attempt's worktree must be detached at the
``HEAD`` resolved before the attempt started (checked right after
``create_workspace``), and canonical ``HEAD`` must still be that commit --
with no promotion in flight -- when the attempt is handed back. A moved
``HEAD`` discards the attempt (its worktree is removed) and restarts, at most
``COMBINED_TREE_HEAD_ATTEMPTS`` times; then it raises
``combined_tree_head_moved:attempts=3`` and leaves no union worktree behind.

The module lives outside ``worker_workspace`` (module-size ratchet) and is
imported there lazily, so the direct-script seed import closure is unchanged.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping

if TYPE_CHECKING:
    from .worker_workspace import WorkerWorkspace

COMBINED_TREE_HEAD_ATTEMPTS = 3
COMBINED_TREE_HEAD_MOVED_ERROR = (
    f"combined_tree_head_moved:attempts={COMBINED_TREE_HEAD_ATTEMPTS}"
)
COMBINED_TREE_HEAD_UNAVAILABLE_ERROR = "combined_tree_head_unavailable"


class _HeadMoved(Exception):
    """Canonical HEAD moved during one attempt; never a ``WorkspaceError``.

    The attempt's own ``except Exception`` cleanup removes its worktree before
    this reaches :func:`restart_on_head_move`, which restarts.
    """


def require_head(observed: str, head_before: str) -> None:
    """Raise :class:`_HeadMoved` unless ``observed`` is ``head_before``."""

    if observed != head_before:
        raise _HeadMoved(f"{observed}!={head_before}")


def canonical_head(repo: Path) -> str:
    """Canonical ``HEAD^{commit}``, resolved as the accept validation does.

    Any failure to resolve it raises ``combined_tree_head_unavailable``.
    """

    from . import worker_workspace as ws

    try:
        result = ws._run(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo)
    except (OSError, ws.GitCommandTimeout) as exc:
        raise ws.WorkspaceError(COMBINED_TREE_HEAD_UNAVAILABLE_ERROR) from exc
    head = str(result.stdout or "").strip()
    if result.returncode != 0 or not head:
        raise ws.WorkspaceError(COMBINED_TREE_HEAD_UNAVAILABLE_ERROR)
    return head


def restart_on_head_move(
    source_workspace: WorkerWorkspace,
    card: Mapping[str, Any],
    candidate_changed_paths: Iterable[str],
) -> tuple[WorkerWorkspace, dict[str, Any]]:
    """Build the combined tree from one canonical ``HEAD``, restarting when it moves.

    Each attempt resolves ``head_before`` first, so the canonical delta it
    overlays is measured against that commit; the attempt itself requires its
    worktree's ``base_oid`` to be ``head_before``. It is handed back only if
    canonical ``HEAD`` is still ``head_before`` with no promotion in flight;
    otherwise its worktree is cleaned up and the next attempt starts. Every
    other ``WorkspaceError`` propagates unchanged (after the same cleanup).
    """

    from . import worker_workspace as ws

    repo = source_workspace.repo.resolve()
    candidate = tuple(candidate_changed_paths)  # replayable across attempts
    for _attempt in range(COMBINED_TREE_HEAD_ATTEMPTS):
        head_before = canonical_head(repo)
        try:
            combined, evidence = ws.create_combined_validation_workspace(
                source_workspace, card, candidate, head_before=head_before,
            )
        except _HeadMoved:
            continue  # the attempt already removed its worktree
        try:
            if canonical_head(repo) == head_before:
                ws._refuse_if_promotion_in_flight(repo)
                return combined, evidence
        except BaseException:
            ws.cleanup_workspace(repo, combined.path, combined.home)
            raise
        ws.cleanup_workspace(repo, combined.path, combined.home)
    raise ws.WorkspaceError(COMBINED_TREE_HEAD_MOVED_ERROR)
