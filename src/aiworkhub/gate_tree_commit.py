"""NF-2026-02589: a combined validation tree is built from ONE canonical commit.

``worker_workspace.create_combined_validation_workspace(..., head_before=oid)``
builds one union attempt; :func:`restart_on_head_move` brackets every attempt
with canonical ``HEAD``. The attempt's worktree must be detached at the
``HEAD`` resolved before the attempt started (checked right after
``create_workspace``), and when the attempt is handed back no promotion may be
in flight and the tree must hold one commit: canonical ``HEAD`` is still that
commit, or it moved over paths the tree holds unmixed (:func:`holds_one_commit`).
Otherwise the attempt is discarded (its worktree is removed) and restarted, at
most ``COMBINED_TREE_HEAD_ATTEMPTS`` times; then it raises
``combined_tree_head_moved:attempts=3`` and leaves no union worktree behind.

The module lives outside ``worker_workspace`` (module-size ratchet) and is
imported there lazily, so the direct-script seed import closure is unchanged.
"""

from __future__ import annotations

import os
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


def holds_one_commit(repo: Path, tree: Path, before: str, now: str) -> bool:
    """True when ``tree`` holds every path that moved from ``before`` to ``now`` at one commit.

    Another accept usually commits files this build never read live, so the tree
    is still exactly ``before`` (or, when it overlaid that accept's uncommitted
    files, exactly ``now``): throwing it away cost a second and third full build
    and then the accept. It is as good as a tree whose ``HEAD`` moved right after
    it was handed back, which the accept re-checks under the promotion lock. A
    path left out by the sparse checkout is in neither state; a git failure or a
    path that is no plain file proves nothing and restarts.
    """

    if before == now:
        return True
    from . import worker_workspace as ws
    from .process_launcher_validation import committed_delta_paths

    moved = committed_delta_paths(repo, before, now)
    if moved is None:
        return False

    def git(*argv: str, input_text: str | None = None) -> str:
        done = ws._run(["git", *argv], cwd=tree, input_text=input_text)
        if done.returncode != 0:
            raise ValueError(argv[0])
        return str(done.stdout)

    try:
        present = sorted(path for path in moved if os.path.lexists(tree / path))
        oids = git(
            "hash-object", "--stdin-paths", input_text="".join(f"{path}\n" for path in present)
        ).split() if present else []
        held = dict(zip(present, oids, strict=True))
        sparse = {
            row[2:] for row in git("ls-files", "-t", "-z").split("\0") if row.startswith("S ")
        }
        checked = moved - (sparse - held.keys())
        for commit in (before, now):
            rows = (row.partition("\t") for row in git("ls-tree", "-r", "-z", commit).split("\0") if row)
            blobs = {path: meta.split()[2] for meta, _tab, path in rows}
            if all(held.get(path) == blobs.get(path) for path in checked):
                return True
    except (OSError, ValueError, ws.GitCommandTimeout):
        pass
    return False


def restart_on_head_move(
    source_workspace: WorkerWorkspace,
    card: Mapping[str, Any],
    candidate_changed_paths: Iterable[str],
) -> tuple[WorkerWorkspace, dict[str, Any]]:
    """Build the combined tree from one canonical ``HEAD``, restarting when it moves.

    Each attempt resolves ``head_before`` first, so the canonical delta it
    overlays is measured against that commit; the attempt itself requires its
    worktree's ``base_oid`` to be ``head_before``. It is handed back only if no
    promotion is in flight and canonical ``HEAD`` is still ``head_before`` or
    moved without tearing the tree (:func:`holds_one_commit`); otherwise its
    worktree is cleaned up and the next attempt starts. Every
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
                holds_one_commit(repo, combined.path, head_before, canonical_head(repo))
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
