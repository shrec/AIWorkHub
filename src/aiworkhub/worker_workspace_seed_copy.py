"""Fast tree preparation for worker and accept workspaces (NF-2026-03163).

``git worktree add`` already placed the tracked bytes, so only files that differ
from the live parent are copied; independent file hashing runs on a pool sized
from the observed core count; git-ignored build output matched only by an
allowed glob is neither walked nor hashed.  Results stay identical to the
sequential path, only the time changes.  ``worker_workspace`` is imported inside
each function (it imports this module lazily too) and its helpers are looked up
at call time because tests monkeypatch them.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

_COMPARE_CHUNK = 1024 * 1024
_IGNORED_LISTING = (
    "git", "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory",
)
_GLOB_CHARS = "*?["


def pool_size(count: int) -> int:
    """Worker count for ``count`` independent IO-bound items: cores minus one."""
    return max(1, min(count, max(1, (os.cpu_count() or 2) - 1)))


def map_pooled(function: Callable[[Any], Any], items: Iterable[Any]) -> list[Any]:
    """``list(map(function, items))`` on a thread pool; the first error in input order re-raises."""
    rows = list(items)
    if not rows:
        return []
    with ThreadPoolExecutor(max_workers=pool_size(len(rows))) as pool:
        return list(pool.map(function, rows))


def _already_placed(source: Path, destination: Path) -> bool:
    """True when ``destination`` is a regular non-symlink file equal to ``source`` in size, bytes and mode."""
    try:
        source_stat = os.lstat(source)
        destination_stat = os.lstat(destination)
    except OSError:
        return False
    if not (stat.S_ISREG(source_stat.st_mode) and stat.S_ISREG(destination_stat.st_mode)):
        return False
    if source_stat.st_size != destination_stat.st_size:
        return False
    if stat.S_IMODE(source_stat.st_mode) != stat.S_IMODE(destination_stat.st_mode):
        return False
    try:
        with open(source, "rb") as left, open(destination, "rb") as right:
            while True:
                chunk = left.read(_COMPARE_CHUNK)
                if chunk != right.read(_COMPARE_CHUNK):
                    return False
                if not chunk:
                    return True
    except OSError:
        return False


def copy_seeds(
    repo: Path, path: Path, live_seeded: Iterable[str], support_seeded: Iterable[str]
) -> list[str]:
    """Copy the live and support seeds that Git did not already place; return those paths."""
    from . import worker_workspace as ww

    def place(job: tuple[Path, Path]) -> bool:
        source, destination = job
        if _already_placed(source, destination):
            return False
        ww._copy_one(source, destination)  # call-time lookup: tests monkeypatch it
        return True

    live = list(dict.fromkeys(live_seeded))
    live_jobs: list[tuple[Path, Path]] = []
    for relative in live:
        ww._require_beneath(path, path / relative)
        ww._require_beneath(repo, repo / relative)
        live_jobs.append((repo / relative, path / relative))
    copied = [rel for rel, did in zip(live, map_pooled(place, live_jobs)) if did]
    support = list(dict.fromkeys(support_seeded))
    support_jobs: list[tuple[Path, Path]] = []
    for relative in support:
        source, support_path = repo / relative, path / relative
        ww._require_beneath(repo, source)
        ww._require_beneath(path, support_path)
        if source.is_symlink() or not source.is_file():
            raise ww.WorkspaceError(f"validation_worker_support_missing:{relative}")
        support_jobs.append((source, support_path))
    for relative, (_source, support_path), did in zip(
        support, support_jobs, map_pooled(place, support_jobs)
    ):
        if not did:
            continue
        if support_path.is_symlink() or not support_path.is_file():
            raise ww.WorkspaceError(f"validation_worker_support_missing:{relative}")
        copied.append(relative)
    return copied


def hash_paths(root: Path, relatives: Iterable[str]) -> dict[str, str | None]:
    """``_hash_path(root / relative)`` for each path, in order, on the pool."""
    from . import worker_workspace as ww

    rows = list(relatives)
    return dict(zip(rows, map_pooled(lambda relative: ww._hash_path(root / relative), rows)))


def ignored_skip(
    root: Path, run: Callable[..., Any], keep: Iterable[str], required: Iterable[str]
) -> Callable[[str, bool], bool] | None:
    """Predicate ``skip(relative, is_dir)`` for git-ignored untracked paths, or ``None``.

    One ``git ls-files --others --ignored --directory`` listing names every ignored
    file and whole ignored directory.  A path in ``keep`` (seeded) or matching a
    ``required`` output pattern is never skipped, and a directory that could hold
    one is walked rather than pruned.  Any git failure returns ``None``: the
    caller then keeps today's full expansion.
    """
    from . import worker_workspace as ww

    try:
        listed = run(list(_IGNORED_LISTING), cwd=root, phase="workspace_provision", text=False)
    except Exception:  # noqa: BLE001 - any listing failure keeps the full expansion
        return None
    if listed.returncode != 0:
        return None
    raw = listed.stdout
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    ignored_files: set[str] = set()
    ignored_dirs: set[str] = set()
    for entry in text.split("\0"):
        if entry.endswith("/"):
            ignored_dirs.add(entry[:-1])
        elif entry:
            ignored_files.add(entry)
    kept = set(keep)
    patterns = list(required)
    literals: list[list[str]] = []
    for pattern in patterns:
        parts: list[str] = []
        for part in pattern.split("/"):
            if any(ch in part for ch in _GLOB_CHARS):
                break
            parts.append(part)
        literals.append(parts)
    guarded = {"/".join(p[:i]) for p in (rel.split("/") for rel in kept) for i in range(1, len(p))}

    def ignored(relative: str) -> bool:
        parts = relative.split("/")
        return relative in ignored_files or any(
            "/".join(parts[:i]) in ignored_dirs for i in range(1, len(parts) + 1)
        )

    def holds_kept(directory: str) -> bool:
        if directory in guarded:
            return True
        parts = directory.split("/")
        return any(parts[:n] == lit[:n] for lit in literals for n in (min(len(parts), len(lit)),))

    def skip(relative: str, is_dir: bool) -> bool:
        if not ignored(relative):
            return False
        if is_dir:
            return not holds_kept(relative)
        return relative not in kept and not ww._matches(relative, patterns)

    return skip


def declared_baseline(
    root: Path,
    allowed: Iterable[str],
    run: Callable[..., Any],
    *,
    required: Iterable[str],
    keep: Iterable[str],
    prune: bool,
) -> dict[str, str | None]:
    """Hash the declared inputs of ``root``; glob-only ignored build output is left out."""
    from . import worker_workspace as ww

    declared = list(allowed)
    skip = None
    if prune and any(ch in entry for entry in declared for ch in _GLOB_CHARS):
        skip = ignored_skip(root, run, keep, [ww._relative_repo_path(v) for v in required])
    return hash_paths(root, ww._expand_declared(root, declared, skip=skip))


def workspace_baseline_from(
    manifest: Mapping[str, str | None], path: Path, relatives: Iterable[str]
) -> dict[str, str | None]:
    """Baseline of ``relatives`` from the worktree manifest; only paths it lacks are hashed."""
    rows = sorted(set(relatives))
    fresh = hash_paths(path, [relative for relative in rows if relative not in manifest])
    return {relative: manifest[relative] if relative in manifest else fresh[relative] for relative in rows}


def rehash_changed(
    root: Path,
    previous: Mapping[str, str | None],
    paths: Iterable[str],
    changed: Iterable[str],
) -> dict[str, str | None]:
    """Re-hash only changed paths, paths never hashed and paths that were absent; reuse the rest."""
    rows = list(paths)
    changed_set = set(changed)
    fresh = hash_paths(
        root, [r for r in rows if r in changed_set or previous.get(r) is None]
    )
    return {relative: fresh[relative] if relative in fresh else previous[relative] for relative in rows}


def gitignore_hide_candidates(copied: Iterable[str], *seeded: Iterable[str]) -> list[str]:
    """Copied seeds plus every seeded ``.gitignore``, for the NF-2026-01889 hide step.

    A ``.gitignore`` that Git already placed with equal bytes is cheap to re-check
    (one batched ``ls-tree`` and ``hash-object``) and keeps the hide step's git
    process bound independent of how many files the copy skipped.
    """
    ignore_files = (r for rows in seeded for r in rows if r.rsplit("/", 1)[-1] == ".gitignore")
    return list(dict.fromkeys((*copied, *ignore_files)))
