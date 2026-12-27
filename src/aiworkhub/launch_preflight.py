"""Launch preflight: the finalizer's launch-fixed checks, before any spend (NF-2026-02497).

A card that cannot be won from its own inputs used to burn a full provider run
before finalization refused it.  This module owns no second policy: it calls
the finalizer's own functions on the launch-time (dependency-enriched) card
against the canonical repository, in the order the provisioning seed closure
(``worker_workspace._declared_workspace_seed_closure``) runs them, and refuses
with exactly the code those functions raise.

Checks whose inputs are fixed at launch and are covered here:

* validation file operands and exact required card inputs (``immutable_inputs``
  / ``read_first``, including the ``dependency_materialized_inputs`` exemption)
  -- ``worker_workspace._validation_file_operands`` and
  ``worker_workspace._exact_required_card_inputs``;
* a required output that ``allowed_writes`` can never cover -- the per-pattern
  scope check below, which ``worker_workspace.validate_required_outputs``
  itself calls, so the refusal is the finalizer's ``required_output_mismatch``
  code with the same ``required_output_not_allowed:<pattern>`` legacy code;
* a required output that names a directory (``required_output_is_directory``,
  NF-2026-00432) -- ``required_output_directory_refusal``, the same helper
  task creation and pending-card amend refuse with, so an already-stored card
  carrying one never spawns a worker that could only end in the finalizer's
  ``non_file_promotion_target``.

``depends_on`` acceptance is refused earlier, by ``launch_dependency_gate`` in
``ProcessManager._preflight_card`` (``dependency_not_done:<id>``).

One check here is NOT a finalizer check: ``disk_space_refusal`` refuses with
``disk_space_low:free_bytes=<n>,floor_bytes=<n>`` when the worktree volume's
free space is below ``max(5 GiB, 5% of the volume)`` (NF-2026-02726), so a card
is never launched into a full disk.
"""

from __future__ import annotations

import json
import math
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import worker_workspace

DISK_SPACE_LOW = "disk_space_low"
DISK_SPACE_FLOOR_BYTES = 5 * 1024**3
DISK_SPACE_FLOOR_FRACTION = 0.05


def required_output_scope_violation(
    pattern: str, allowed_writes: Iterable[str]
) -> tuple[dict[str, str], str] | None:
    """Return the finalizer's scope-violation record and legacy code, else ``None``.

    ``pattern`` is an already-normalized required-output pattern.  This is the
    single definition shared by the finalizer and the launch preflight.
    """
    if worker_workspace._matches(pattern, allowed_writes):
        return None
    return (
        {"path": pattern, "reason": "required_output_not_allowed"},
        f"required_output_not_allowed:{pattern}",
    )


REQUIRED_OUTPUT_IS_DIRECTORY = "required_output_is_directory"


def required_output_directory_refusal(repo: Path | str, raw: str) -> str | None:
    """``required_output_is_directory:<path>`` for a directory entry, else ``None``.

    The single definition used by task creation, pending-card amend and the
    launch preflight (NF-2026-00432).  A required output must be a file: an
    entry ending in ``/`` or naming an existing directory under ``repo`` can
    only end in the finalizer's ``non_file_promotion_target`` after a full
    provider run.  Glob entries and not-yet-existing paths are not judged here.
    """
    value = str(raw).strip().replace("\\", "/")
    path = value.rstrip("/")
    if value.endswith("/"):
        return f"{REQUIRED_OUTPUT_IS_DIRECTORY}:{path}"
    if not path or any(ch in path for ch in "*?["):
        return None
    if (Path(repo) / path).is_dir():
        return f"{REQUIRED_OUTPUT_IS_DIRECTORY}:{path}"
    return None


def required_output_directory_hint(code: str) -> str:
    """The contract hint for a ``required_output_directory_refusal`` code."""
    path = code.partition(":")[2]
    return (
        f"required_outputs names files, not directories; write {path}/** "
        "to require the files under it"
    )


def required_output_mismatch_error(
    missing: list[str],
    unchanged: list[str],
    scope_violations: list[dict[str, str]],
    records: list[dict[str, Any]],
    legacy_error_codes: list[str],
) -> worker_workspace.WorkspaceError:
    """Build the finalizer's one deterministic ``required_output_mismatch`` error."""
    diagnostics = {
        "missing_required_artifacts": missing,
        "unchanged_mandatory_outputs": unchanged,
        "scope_violations": scope_violations,
        "primary_validation_result": records,
        "legacy_error_codes": legacy_error_codes,
    }
    return worker_workspace.WorkspaceError(
        "required_output_mismatch:"
        + json.dumps(diagnostics, sort_keys=True, separators=(",", ":"))
    )


def _existing_ancestor(path: Path) -> Path | None:
    """``path`` or its nearest existing ancestor (the worktree root may not exist yet)."""
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    return None


def disk_space_floor_bytes(total_bytes: int) -> int:
    """The free-space floor of a volume of ``total_bytes``: ``max(5 GiB, 5 %)``.

    The single definition shared by the launch refusal and the doctor storage
    row (NF-2026-03279).
    """
    return max(DISK_SPACE_FLOOR_BYTES, math.ceil(total_bytes * DISK_SPACE_FLOOR_FRACTION))


def disk_space_refusal(repo: Path) -> str | None:
    """``disk_space_low:...`` when the worktree volume is nearly full, else ``None``.

    A launch materialises a multi-GB workspace; on a nearly full volume it used
    to fail later as an unrelated SQLite I/O error (``SQLITE_IOERR_SHMSIZE``,
    NF-2026-02726).  The floor is ``max(DISK_SPACE_FLOOR_BYTES,
    DISK_SPACE_FLOOR_FRACTION * total)`` of the volume holding the configured
    worktree root.  An ``OSError`` from the probe does not refuse: the volume's
    state is then unknown, and the launch's own I/O reports the real error.
    """
    root = Path(repo)
    try:
        target = worker_workspace.configured_worktree_root(root)
    except (OSError, worker_workspace.WorkspaceError):
        target = root
    try:
        probe = _existing_ancestor(Path(os.path.abspath(target)))
        if probe is None:
            return None
        usage = shutil.disk_usage(probe)
    except OSError:
        return None
    floor = disk_space_floor_bytes(usage.total)
    if usage.free < floor:
        return f"{DISK_SPACE_LOW}:free_bytes={usage.free},floor_bytes={floor}"
    return None


def launch_refusal(repo: Path, card: Mapping[str, Any]) -> str | None:
    """Return the launch refusal for ``card``, else ``None``.

    The finalizer's own launch-fixed checks run first (their refusal is the
    more specific one); the free-disk floor follows, for every card; the
    bounded all-skipped probe of role-bearing pytest rows runs last because it
    is the only check that starts a subprocess (NF-2026-02798).
    """
    reason = _finalizer_refusal(repo, card)
    if reason is not None:
        return reason
    reason = disk_space_refusal(repo)
    if reason is not None:
        return reason
    from . import validation_skip_probe

    return validation_skip_probe.role_row_all_skipped_refusal(repo, card)


def _finalizer_refusal(repo: Path, card: Mapping[str, Any]) -> str | None:
    """Return the finalizer's refusal code for an unwinnable card, else ``None``.

    Every function is looked up on ``worker_workspace`` at call time, so the
    preflight and the finalizer can never drift onto two implementations.

    A card with no ``allowed_writes`` key is not judged here: every check below
    is relative to that scope, and ``worker_workspace.create_workspace`` --
    which the launcher runs next, still before any claim or provider -- owns
    and raises the ``allowed_writes_missing`` refusal itself.  This is a
    deferral to the single owner of that refusal, never a pass.
    """
    raw_allowed = card.get("allowed_writes")
    if raw_allowed is None:
        return None
    try:
        allowed = tuple(worker_workspace._relative_repo_path(v) for v in raw_allowed)
        root = Path(repo).resolve()
        worker_workspace._validation_file_operands(root, card, allowed)
        worker_workspace._exact_required_card_inputs(root, card, allowed)
        scope_violations: list[dict[str, str]] = []
        legacy_error_codes: list[str] = []
        for raw in card.get("required_outputs") or []:
            pattern = worker_workspace._relative_repo_path(raw)
            directory = required_output_directory_refusal(root, raw)
            if directory is not None:
                raise worker_workspace.WorkspaceError(directory)
            violation = required_output_scope_violation(pattern, allowed)
            if violation is not None:
                scope_violations.append(violation[0])
                legacy_error_codes.append(violation[1])
        if scope_violations:
            raise required_output_mismatch_error(
                [], [], scope_violations, [], legacy_error_codes
            )
    except worker_workspace.WorkspaceError as exc:
        return str(exc)
    return None


def _start_disk_space_cleanup(repo: Path) -> str:
    """Start the ordinary repository cleanup once, in the background (NF-2026-03279).

    Returns the ``cleanup=...`` marker the refusal carries.  It reuses
    ``storage_retention``'s own coalescing lane (one sweep per repository, held
    under its cross-process lock), never a second remover: while a sweep is
    running no new hint is scheduled, so a burst of refused launches starts
    exactly one cleanup.  The call only schedules a daemon thread and never
    raises, so it cannot block or break the launch answer.
    """
    try:
        from . import storage_retention

        if storage_retention.repository_cleanup_status(repo).get("running"):
            return "cleanup=already_running"
        if storage_retention.schedule_repository_cleanup(repo):
            return "cleanup=started"
        return "cleanup=already_running"
    except Exception as exc:  # noqa: BLE001 -- a failed hint must not change the refusal
        return f"cleanup=not_started:{type(exc).__name__}"


def refuse_unwinnable_launch(
    repo: Path,
    card: Mapping[str, Any],
    reject: Callable[[str], BaseException],
) -> None:
    """Raise ``reject(<finalizer code>)`` before any claim, workspace or provider.

    ``reject`` is the launcher's refusal type, passed in so this module never
    imports ``process_launcher``.  A ``disk_space_low`` refusal also starts the
    repository cleanup and names that in its text, so the launcher's recorded
    launch blocker (the manager-visible surface) says free bytes, the floor and
    what is being done about it (NF-2026-03279).
    """
    reason = launch_refusal(repo, card)
    if reason is not None:
        if reason.startswith(f"{DISK_SPACE_LOW}:"):
            reason = f"{reason},{_start_disk_space_cleanup(repo)}"
        raise reject(reason)
