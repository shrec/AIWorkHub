"""NF-2026-03208: a validation row is told which files the candidate changed.

Every row runs where git cannot read the worktree (its ``.git`` file names a
host admin directory the sandbox does not expose), so a project whose test
runner can select the affected tests would otherwise run all of them in every
lane.  The host asks git once per ``run_validations`` call and hands each row a
file listing the paths in ``AWH_CHANGED_PATHS_FILE``.  An absent variable means
"run everything": every unknown, failure or ambiguity yields no variable, never
a short list.

Imported lazily by its two callers (``worker_workspace.run_validations`` and
``worker_ai_tools_mcp._validation_child_env``) like ``validation_compiler_cache``.
"""

from __future__ import annotations

import os
from collections.abc import Collection
from pathlib import Path
from typing import Any

CHANGED_PATHS_FILE_ENV = "AWH_CHANGED_PATHS_FILE"

# One bounded git ask per validation call; a timeout means "unknown", not "none".
_GIT_TIMEOUT_SECONDS = 60.0
_IGNORE_TIMEOUT_SECONDS = 30.0


def git_delta_stdout(
    run: Any, error_cls: type[Exception], workspace: Any, diff_ref: str, *,
    git_phase: str, git_timeout: float,
) -> str:
    """NUL-separated tracked delta against ``diff_ref`` plus untracked, unignored paths.

    ``--no-renames`` splits a staged rename into an explicit delete of the
    source and an add of the destination, so ``git mv src/a.py src/b.py``
    records both sides.  With Git's default rename detection, ``--name-only``
    would report only the destination and hide the deleted source from the
    scope check.  The one place both Git calls live (``worker_workspace.
    changed_paths`` and ``delta_from_base``).  ``run`` is the caller's git
    runner (``worker_workspace._run``, looked up at call time) and
    ``error_cls`` its ``WorkspaceError``; raises ``error_cls``
    (``git_diff_failed`` / ``git_untracked_failed``) or whatever ``run``
    raises (``GitCommandTimeout``).
    """
    tracked = run(
        ["git", "diff", "--name-only", "--no-renames", "-z", diff_ref],
        cwd=workspace.path, timeout=git_timeout, phase=git_phase,
    )
    if tracked.returncode != 0:
        raise error_cls(f"git_diff_failed:{tracked.stderr[:300]}")
    untracked = run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=workspace.path, timeout=git_timeout, phase=git_phase,
    )
    if untracked.returncode != 0:
        raise error_cls(f"git_untracked_failed:{untracked.stderr[:300]}")
    return tracked.stdout + untracked.stdout


def ignored_paths(run: Any, workspace: Any, paths: list[str], *, git_phase: str) -> set[str]:
    """The subset of ``paths`` Git ignores, tracked paths excluded; empty when Git cannot say.

    For the manifest fallback of a timed-out ``git_delta_stdout``: that delta never
    lists an untracked ignored file, so a build or test output the fallback sealed
    would be missing at accept.  ``check-ignore`` reads the index and the ignore
    files, not the tree.  An unanswered ask keeps every path (fail closed).
    """
    if not paths:
        return set()
    try:
        result = run(
            ["git", "check-ignore", "-z", "--stdin"], cwd=workspace.path, phase=git_phase,
            timeout=_IGNORE_TIMEOUT_SECONDS, input_text="".join(f"{path}\0" for path in paths),
        )
    except (OSError, RuntimeError, ValueError):
        return set()
    if result.returncode != 0:  # 1: none is ignored; 128: Git failed
        return set()
    return {path for path in str(result.stdout).split("\0") if path}


def delta_from_base(workspace: Any) -> tuple[str, ...] | None:
    """Every repo-relative POSIX path whose bytes differ from ``workspace.base_oid``.

    Modified, added, deleted and untracked-not-ignored paths, sorted.  It is a
    SUPERSET contract: a retained predecessor's file on a rework and a dirty
    seeded file are listed (the scope-filtered ``worker_workspace.changed_paths``
    result is deliberately not used), because a list that is too short makes a
    project skip tests.  ``None`` when the base commit is unknown, git fails or
    times out, nothing differs, or a path contains a line break (the file format
    is one path per line).  Never raises for these.
    """
    base_oid = getattr(workspace, "base_oid", None)
    if not isinstance(base_oid, str) or not base_oid:
        return None
    from . import worker_workspace  # lazy: this module stays importable on its own

    try:
        stdout = git_delta_stdout(
            worker_workspace._run, worker_workspace.WorkspaceError, workspace, base_oid,
            git_phase="validation_changed_paths", git_timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (worker_workspace.WorkspaceError, OSError, ValueError):
        return None
    paths = sorted({item for item in stdout.split("\x00") if item})
    if not paths or any("\n" in item or "\r" in item for item in paths):
        return None
    return tuple(paths)


def changed_paths_env(
    paths: tuple[str, ...] | None,
    *,
    host_dir: Path,
    visible_dir: Path | str,
    name: str,
    declared: Collection[str],
) -> dict[str, str]:
    """``{AWH_CHANGED_PATHS_FILE: <visible_dir>/<name>}`` after writing the list, or ``{}``.

    The file is created exclusively (mode ``x``): the scratch is writable by the
    candidate's earlier rows, so an existing file or a planted link is neither
    written through nor trusted.  UTF-8, LF, one path per line.  ``declared``
    holds the names the row itself sets; a declared value is never replaced.
    Any OSError (``FileExistsError`` included) yields ``{}``.
    """
    if paths is None or CHANGED_PATHS_FILE_ENV in declared:
        return {}
    target = Path(host_dir) / name
    # Windows ``open(path, "x")`` on a DANGLING symlink creates the link's
    # target (CREATE_NEW follows the link), so refuse any existing entry,
    # link included, before the exclusive open.
    if os.path.lexists(target):
        return {}
    try:
        with open(target, "x", encoding="utf-8", newline="\n") as handle:
            handle.write("".join(f"{item}\n" for item in paths))
    except (OSError, UnicodeError):
        return {}
    return {CHANGED_PATHS_FILE_ENV: str(Path(visible_dir) / name)}
