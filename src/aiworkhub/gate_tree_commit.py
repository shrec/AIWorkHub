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

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping

if TYPE_CHECKING:
    from .worker_workspace import WorkerWorkspace

COMBINED_TREE_HEAD_ATTEMPTS = 3
COMBINED_TREE_HEAD_MOVED_ERROR = (
    f"combined_tree_head_moved:attempts={COMBINED_TREE_HEAD_ATTEMPTS}"
)
COMBINED_TREE_HEAD_UNAVAILABLE_ERROR = "combined_tree_head_unavailable"
PROMOTION_IN_FLIGHT_PREFIX = "worktree_seed_refused_promotion_in_flight"
PROMOTION_OWNER_UNKNOWN_MARKER = "owner_unknown"
PROMOTION_WAIT_POLL_SECONDS = 0.25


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


def _is_live_promotion_refusal(exc: BaseException) -> bool:
    """True for the in-flight refusal naming a LIVE owner (waitable).

    ``owner_unknown`` and every other error are not waitable: fail closed.
    """

    text = str(exc)
    return text.startswith(PROMOTION_IN_FLIGHT_PREFIX) and (
        PROMOTION_OWNER_UNKNOWN_MARKER not in text
    )


def _promotion_wait_budget_seconds() -> float:
    """The accept promotion lock wait budget (``server.ACCEPT_LOCK_WAIT_SECONDS``).

    Read at call time; an unreadable budget is zero, i.e. refuse at once.
    """

    try:
        from . import server

        return max(0.0, float(server.ACCEPT_LOCK_WAIT_SECONDS))
    except (ImportError, AttributeError, TypeError, ValueError):
        return 0.0


def wait_for_promotion_clear(repo: Path) -> None:
    """Poll until no live promotion marker remains, within the lock wait budget.

    Only the accept combined-tree path waits; the worker seed callers of
    ``_refuse_if_promotion_in_flight`` still refuse at once. A marker still
    live after the budget re-raises that refusal; an unknown/dead-unprovable
    owner (``owner_unknown``) refuses immediately.
    """

    from . import worker_workspace as ws

    deadline = time.monotonic() + _promotion_wait_budget_seconds()
    while True:
        try:
            ws._refuse_if_promotion_in_flight(repo)
            return
        except ws.WorkspaceError as exc:
            if not _is_live_promotion_refusal(exc):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(PROMOTION_WAIT_POLL_SECONDS, remaining))


def candidate_file_state(repo: Path, candidate: Iterable[str]) -> dict[str, str | None]:
    """Content digest of each candidate path in canonical (``None`` if absent).

    NF-2026-03212: only the candidate paths are compared, never the whole
    canonical delta (tracked databases and logs change all the time). A path
    that cannot be read yields a never-equal marker, so the attempt restarts
    (bounded by ``COMBINED_TREE_HEAD_ATTEMPTS``) instead of passing unproven.
    The candidate set is a handful of files, so this stays sequential.
    """

    from . import worker_workspace as ws

    state: dict[str, str | None] = {}
    for relative in sorted({ws._relative_repo_path(value) for value in candidate}):
        try:
            state[relative] = ws._hash_path(repo / relative)
        except OSError as exc:
            state[relative] = f"unreadable:{type(exc).__name__}:{time.monotonic_ns()}"
    return state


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
        # NF-2026-02942: another accept may be promoting; wait (bounded) for it
        # to finish instead of refusing the whole accept.
        wait_for_promotion_clear(repo)
        head_before = canonical_head(repo)
        # NF-2026-03212: the candidate paths' canonical bytes are read while the
        # tree is built, so they must be the same bytes before and after.
        files_before = candidate_file_state(repo, candidate)
        try:
            combined, evidence = ws.create_combined_validation_workspace(
                source_workspace, card, candidate, head_before=head_before,
            )
        except _HeadMoved:
            continue  # the attempt already removed its worktree
        except ws.WorkspaceError as exc:
            if _is_live_promotion_refusal(exc):
                continue  # a promotion began mid-build; wait and rebuild
            raise
        try:
            if (
                canonical_head(repo) == head_before
                and candidate_file_state(repo, candidate) == files_before
            ):
                try:
                    ws._refuse_if_promotion_in_flight(repo)
                    return combined, evidence
                except ws.WorkspaceError as exc:
                    if not _is_live_promotion_refusal(exc):
                        raise
                    # a promotion began during the build: discard, wait, retry
        except BaseException:
            ws.cleanup_workspace(repo, combined.path, combined.home)
            raise
        ws.cleanup_workspace(repo, combined.path, combined.home)
    raise ws.WorkspaceError(COMBINED_TREE_HEAD_MOVED_ERROR)
