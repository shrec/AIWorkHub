"""Post-exit workspace mutation at the finalization scope gate (NF-2026-02625).

Measured on rework request 44447a42516b4a6385c1946638899d02: the worker
exited at 18:52:10Z after editing only its allowed test file; at
19:01:42.668-.669Z, while a retried finalization ran, four tracked files
outside ``allowed_writes`` were truncated to 0 bytes within 1 ms, and the
retried ``enforce_scope`` charged them to the worker as a candidate
``scope_violation``.

Writer: in-process, the only code that creates canonical tracked files a
sparse candidate worktree never materialized is
``quality_evidence._fill_sparse_toolchain_inputs``. ``run_declared_checks``
runs it on the retained review worktree, and the fill opens every absent file
with ``open("xb")`` in a thread pool before it copies the bytes. A finalizer
killed between that exclusive create and the copy leaves exactly this shape:
several 0-byte files created within a millisecond. ``_remove_sparse_fill``
never runs, because a killed process runs no cleanup. ``tree_baseline``, the
creation-time manifest of the worktree, tells that writer class apart from
any other post-exit process.

Stopping it: ``process_launcher`` checks the finalization fence immediately
before ``run_review_ready_quality_gate``, so a fenced finalizer never starts a
fill in the candidate worktree, and ``enforce_scope_after_worker_exit`` reaps
residue a dead fill left (``reap_sparse_fill_residue``) before re-measuring.

This module re-judges one ``scope_violation`` raised by ``enforce_scope``.
When EVERY outside path meets all three conditions, the failure becomes
``workspace_mutated_after_worker_exit``:
(a) the worker's semantic-edit receipts never name it;
(b) it is still a regular file;
(c) its last modification is strictly after the supervisor-recorded worker
exit, plus a filesystem-granularity slack.
That is an infrastructure class. Its terminal state ``finalize_failed``
projects to ``validation_environment`` and so never counts toward the
candidate-code reject-depth cap. The finalizer can retry it, and it keeps the
worker's in-scope delta. Any other combination, and any unknown input
(missing exit time, unreadable receipts, a deleted or unreadable path), keeps
the original candidate ``scope_violation``.
"""

from __future__ import annotations

import math
import stat
from typing import Any, Callable, Iterable, Mapping

from .semantic_edit_evidence import (
    _apply_receipts_by_path,
    _bounded_apply_receipts,
    _exception_declarations_by_digest,
    semantic_edit_path_identifier,
)
from .worker_workspace import (
    WorkerWorkspace,
    WorkspaceError,
    _matches,
    _relative_repo_path,
    changed_paths,
)

WORKSPACE_MUTATED_AFTER_WORKER_EXIT = "workspace_mutated_after_worker_exit"
# Infrastructure terminal: projects to validation_environment (never
# candidate_code), is finalization-retryable and keeps the workspace.
TERMINAL_STATE = "finalize_failed"
SCOPE_VIOLATION_PREFIX = "scope_violation:"
# A path absent from the creation-time manifest that appeared after the worker
# exited: the shape the sparse toolchain fill leaves when its finalizer dies.
WRITER_SPARSE_FILL_RESIDUE = "sparse_toolchain_fill_residue"
# A path present at creation that changed after the worker exited.
WRITER_POST_EXIT_PROCESS = "post_exit_process"
WRITER_CLASSES = frozenset({WRITER_SPARSE_FILL_RESIDUE, WRITER_POST_EXIT_PROCESS})
# FAT/exFAT mtime granularity is 2 s; a write inside the slack stays the worker's.
POST_EXIT_MTIME_SLACK_NS = 2_000_000_000
MAX_REPORTED_PATHS = 20


class PostExitWorkspaceMutation(WorkspaceError):
    """A scope failure proven to be written after the worker exited."""

    def __init__(
        self,
        *,
        mutated: tuple[dict[str, Any], ...],
        in_scope_paths: tuple[str, ...],
        worker_exit_epoch: float,
    ) -> None:
        self.mutated = mutated
        self.in_scope_paths = in_scope_paths
        self.worker_exit_epoch = worker_exit_epoch
        self.writer_classes = tuple(sorted({str(row["writer"]) for row in mutated}))
        shown = ",".join(str(row["path"]) for row in mutated[:MAX_REPORTED_PATHS])
        super().__init__(
            f"{WORKSPACE_MUTATED_AFTER_WORKER_EXIT}:writer={'+'.join(self.writer_classes)}"
            f":worker_exit_epoch={worker_exit_epoch:.3f}:paths={shown}"
        )


def worker_exit_epoch(supervisor_status: Mapping[str, Any] | None) -> float | None:
    """The supervisor-recorded worker exit time; ``None`` when absent or malformed."""

    if not isinstance(supervisor_status, Mapping):
        return None
    raw = supervisor_status.get("finished_at_epoch")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    return value if math.isfinite(value) and value > 0 else None


def receipt_paths(worker_mcp_gate: Mapping[str, Any] | None) -> frozenset[str] | None:
    """Opaque path ids (``semantic_edit_path_identifier``) the worker's ledger names.

    Both apply receipts and raw-edit exception declarations count as touched.
    ``None`` (unknown, so the caller fails closed): no gate, an unverified
    ledger, or an apply receipt that cannot be joined to a path. The ledger
    reading is ``semantic_edit_evidence``'s own, never a second parser.
    """

    if not isinstance(worker_mcp_gate, Mapping):
        return None
    verification = worker_mcp_gate.get("verification")
    if not isinstance(verification, dict) or verification.get("ok") is not True:
        return None
    receipts = _bounded_apply_receipts(verification)
    applied = _apply_receipts_by_path(receipts)
    if "" in applied:
        return None  # an apply this ledger cannot attribute to a path
    return frozenset(applied) | frozenset(_exception_declarations_by_digest(verification))


def classify_scope_violation(
    workspace: WorkerWorkspace,
    error: BaseException,
    *,
    worker_exit_epoch: float | None,
    touched_path_ids: Callable[[], Iterable[str] | None],
    git_phase: str,
    git_timeout: float,
    measure: Callable[[], list[str]] | None = None,
) -> PostExitWorkspaceMutation | None:
    """Reclassify a ``scope_violation`` written only after the worker exited.

    Returns ``None`` (keep the original candidate scope violation) unless every
    outside path is proven post-exit and untouched by the worker's receipts.
    ``measure`` re-measures the candidate delta; it defaults to the same
    ``worker_workspace.changed_paths`` the scope gate used.
    """

    if not str(error).startswith(SCOPE_VIOLATION_PREFIX) or worker_exit_epoch is None:
        return None
    try:
        changed = (
            measure() if measure is not None
            else changed_paths(workspace, git_phase=git_phase, git_timeout=git_timeout)
        )
    except (OSError, WorkspaceError):
        return None  # the re-measure failed: keep the original scope violation
    outside = [path for path in changed if not _matches(path, workspace.allowed_writes)]
    if not outside:
        return None
    try:
        touched = touched_path_ids()
    except Exception:  # noqa: BLE001 - unreadable receipts are unknown: fail closed
        return None
    if touched is None:
        return None
    touched_set = frozenset(str(path_id) for path_id in touched)
    exit_floor_ns = int(worker_exit_epoch * 1_000_000_000) + POST_EXIT_MTIME_SLACK_NS
    baseline = workspace.tree_baseline
    mutated: list[dict[str, Any]] = []
    for relative in outside:
        normalized = _relative_repo_path(relative)
        if semantic_edit_path_identifier(normalized) in touched_set:
            return None
        try:
            info = (workspace.path / normalized).lstat()
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_mtime_ns <= exit_floor_ns:
            return None
        writer = (
            WRITER_SPARSE_FILL_RESIDUE
            if baseline is not None and normalized not in baseline
            else WRITER_POST_EXIT_PROCESS
        )
        mutated.append({
            "path": normalized,
            "writer": writer,
            "bytes": int(info.st_size),
            "mtime_epoch": info.st_mtime_ns / 1_000_000_000,
            "mtime_ns": int(info.st_mtime_ns),
        })
    in_scope = tuple(path for path in changed if _matches(path, workspace.allowed_writes))
    return PostExitWorkspaceMutation(
        mutated=tuple(mutated),
        in_scope_paths=in_scope,
        worker_exit_epoch=worker_exit_epoch,
    )


def reap_sparse_fill_residue(
    workspace: WorkerWorkspace, mutation: PostExitWorkspaceMutation
) -> tuple[str, ...]:
    """Remove a dead finalizer's sparse-fill residue from the candidate worktree.

    The fill's own cleanup (``_remove_sparse_fill``) never runs in a killed
    finalizer, so its files outlive it and the next scope gate would charge
    them to the worker. Only when EVERY mutated row is
    ``WRITER_SPARSE_FILL_RESIDUE`` (absent from the creation manifest, written
    after the worker exited, never named by its receipts) and each path is
    still the regular file of exactly the size and mtime the classifier
    recorded, those files are unlinked and returned. Anything else -- another
    writer class, a path that changed since classification, a failed unlink --
    returns ``()`` and the caller keeps the infrastructure failure.
    """

    rows = mutation.mutated
    if not rows or any(row.get("writer") != WRITER_SPARSE_FILL_RESIDUE for row in rows):
        return ()
    for row in rows:
        try:
            info = (workspace.path / str(row["path"])).lstat()
        except OSError:
            return ()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size != row.get("bytes")
            or info.st_mtime_ns != row.get("mtime_ns")
        ):
            return ()
    reaped: list[str] = []
    for row in rows:
        try:
            (workspace.path / str(row["path"])).unlink()
        except OSError:
            return ()
        reaped.append(str(row["path"]))
    return tuple(reaped)


def enforce_scope_after_worker_exit(
    workspace: WorkerWorkspace,
    *,
    enforce: Callable[[], list[str]],
    classify: Callable[[BaseException], PostExitWorkspaceMutation | None],
) -> list[str]:
    """The finalization scope gate with the post-exit judgement applied.

    ``enforce`` is the real scope gate and ``classify`` binds
    :func:`classify_scope_violation` to this request. A candidate scope
    violation propagates unchanged. A post-exit mutation that is wholly sparse
    fill residue is reaped once and the gate re-measured; any other post-exit
    mutation raises :class:`PostExitWorkspaceMutation`.
    """

    try:
        return enforce()
    except WorkspaceError as scope_error:
        mutation = classify(scope_error)
        if mutation is None:
            raise
        if not reap_sparse_fill_residue(workspace, mutation):
            raise mutation from scope_error
    try:
        return enforce()
    except WorkspaceError as scope_error:
        mutation = classify(scope_error)
        if mutation is None:
            raise
        raise mutation from scope_error
