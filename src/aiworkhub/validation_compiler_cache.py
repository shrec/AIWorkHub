"""Shared content-addressed compiler cache for validation lanes (NF-2026-02097).

Every validation run starts in a fresh worktree, so a native C/C++ build
compiled every translation unit again at finalization, at each rework and at
accept.  When ccache is available, this module points CMake builds at entries
earlier runs left behind.  ccache keys an entry by the full compiler input, so a
run only ever takes an object its own sources and flags would produce; build
directories are never shared.

Three stores, all below the gitignored runtime tree (measured on a hosted C++
project with 540 compilations: 106 s of build cold, 50 s with 99 % hits)::

    compiler-cache/accepted/              read-only for every run
    compiler-cache/candidate/<request>/   read-only, this card's validation only
    <exec scratch>/compiler-cache/        writable, dies with the run

A sandboxed command can write its own scratch only, so an unreviewed candidate
cannot plant an entry another card hits: what its sealed validation compiled is
copied to ``candidate/<request>`` afterwards (:func:`keep_candidate_entries`),
and only an accept moves it to ``accepted`` (:func:`accept_candidate_entries`).
Residual risk: an accepted candidate's own build steps could have written a
false entry; the manager reviewed that code.

sccache is deliberately unsupported: a running sccache server ignores
``SCCACHE_DIR`` and the first lane would leave a daemon behind.

Fail open: without a usable ccache, or when any cache directory is (or cannot be
proven not to be) a symlink/junction, the returned mapping is empty and the
build runs as before.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .platform_io import atomic_replace, is_windows

#: In-repo cache root, relative to the canonical repository (owner rule:
#: nothing outside the repo; ``.aiworkhub/runtime`` is already gitignored).
COMPILER_CACHE_RELATIVE = Path(".aiworkhub") / "runtime" / "compiler-cache"
#: Size the accepted store is trimmed to at an accept.
ACCEPTED_MAX_BYTES = 5 * 1024**3
#: A candidate's entries are deleted when no accept took them this long.
CANDIDATE_STALE_SECONDS = 7 * 24 * 3600
#: The run's private directory below its exec scratch.
PRIVATE_DIR = "compiler-cache"
_STATS_LOG_READ_CHARS = 8 * 1024 * 1024
_LAUNCHER_NAMES = ("CMAKE_C_COMPILER_LAUNCHER", "CMAKE_CXX_COMPILER_LAUNCHER")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
#: ccache's file storage layout, ``<2 digits>/<rest of the digest>``.
_SHARD = re.compile(r"[0-9a-z]{2}")
_DIGEST = re.compile(r"[0-9a-z]{16,128}")

_WINDOWS = is_windows()
_lstat = os.lstat

Which = Callable[..., "str | None"]

#: The request whose sealed candidate the current validation run checks.
_CANDIDATE: ContextVar[str] = ContextVar("compiler_cache_candidate", default="")


@contextmanager
def candidate_entries(request_id: object) -> Iterator[None]:
    """Let the validation run inside read and keep this request's own entries.

    Only for a sealed candidate.  A worker's own test run, a baseline and a
    replay stay outside it: they read accepted entries and keep nothing.
    """
    name = str(request_id or "")
    token = _CANDIDATE.set(name if _REQUEST_ID.fullmatch(name) else "")
    try:
        yield
    finally:
        _CANDIDATE.reset(token)


def _link_state(path: Path) -> bool | None:
    """``True`` for a symlink/junction, ``False`` when provably neither.

    ``None`` means the check could not be made; callers must refuse then,
    never assume "not a link".
    """
    try:
        info = _lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return None
    if not _WINDOWS:
        return False  # POSIX has no junctions; S_ISLNK above is the whole check.
    attributes = getattr(info, "st_file_attributes", None)
    if not isinstance(attributes, int):
        return None
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _cache_dir(repo_root: Path, *parts: str, create: bool = False) -> Path | None:
    """The real directory ``<repo>/.aiworkhub/runtime/compiler-cache/<parts>``, or ``None``.

    Every component below the repository root must be a real directory, never a
    symlink or junction, so the cache cannot be redirected outside the
    repository.  ``create`` makes missing ones, one at a time.
    """
    current = Path(repo_root)
    for part in (*COMPILER_CACHE_RELATIVE.parts, *parts):
        current = current / part
        if _link_state(current) is not False:
            return None
        try:
            if create:
                current.mkdir(exist_ok=True)
            info = _lstat(current)
        except OSError:
            return None
        if not stat.S_ISDIR(info.st_mode) or _link_state(current) is not False:
            return None
    return current


def _launcher(backend: str, registered: Sequence[str], path: str | None, which: Which) -> str:
    """The absolute ccache a row on ``backend`` can start, or ``""``.

    An AppContainer may execute registered toolchain directories only; a ccache
    found anywhere else would fail every compilation with access denied.
    """
    from .worker_workspace import WINDOWS_APPCONTAINER_BACKEND

    search = [part for root in registered for part in (root, os.path.join(root, "bin"))]
    if backend != WINDOWS_APPCONTAINER_BACKEND and path:
        search.append(path)
    found = which("ccache", path=os.pathsep.join(search)) if search else None
    return found if found and Path(found).is_absolute() else ""


def compiler_cache_env(
    workspace: Any,
    backend: str,
    scratch_dir: Path,
    visible_scratch: str,
    declared_env: Mapping[str, str] | None = None,
    *,
    which: Which = shutil.which,
) -> dict[str, str]:
    """Return the ccache env for one validation command of ``workspace``, or ``{}``.

    ``scratch_dir`` is the run's exec scratch on the host, ``visible_scratch``
    the same directory as the command sees it.
    ``CCACHE_BASEDIR`` and ``CCACHE_NOHASHDIR`` make the same sources (including
    ``-g`` builds) under different worktree paths hash to the same entries.  A
    row that configures ccache or a compiler launcher itself is left alone.
    """
    from .toolchain_registry import registered_read_dirs, workspace_registry
    from .worker_workspace import SANDBOX_WORKSPACE

    declared = declared_env or {}
    if any(name.startswith("CCACHE_") or name in _LAUNCHER_NAMES for name in declared):
        return {}
    registered = registered_read_dirs(registry_root=workspace_registry(workspace))
    launcher = _launcher(backend, registered, declared.get("PATH"), which)
    if not launcher:
        return {}
    repo_root = workspace.repo
    accepted = _cache_dir(repo_root, "accepted", create=True)
    if accepted is None:
        return {}
    try:
        (scratch_dir / PRIVATE_DIR).mkdir(exist_ok=True)
    except OSError:
        return {}
    candidate = _CANDIDATE.get()
    own = _cache_dir(repo_root, "candidate", candidate) if candidate else None
    private = Path(visible_scratch) / PRIVATE_DIR
    stores = [f"{store.as_uri()}|read-only=true" for store in (accepted, own) if store is not None]
    return {
        "CCACHE_DIR": str(private / "local"),
        "CCACHE_REMOTE_ONLY": "1",
        "CCACHE_REMOTE_STORAGE": " ".join([*stores, (private / "new").as_uri()]),
        "CCACHE_STATSLOG": str(private / "stats.log"),
        "CCACHE_BASEDIR": SANDBOX_WORKSPACE if backend == "bubblewrap" else str(workspace.path),
        "CCACHE_NOHASHDIR": "1",
        **dict.fromkeys(_LAUNCHER_NAMES, launcher),
    }


def read_root(repo_root: Path) -> list[str]:
    """The cache root a sandbox may read: empty until a run has used the cache."""
    root = _cache_dir(repo_root)
    return [str(root)] if root is not None else []


def row_evidence(tokens: Sequence[str], scratch_dir: Path, env: Mapping[str, str]) -> dict[str, Any]:
    """``{"compiler_cache": ...}``: the row's hits and misses, or why a CMake build had none."""
    log = scratch_dir / PRIVATE_DIR / "stats.log"
    try:
        counted: list[str] = []
        if stat.S_ISREG(_lstat(log).st_mode):
            with open(log, encoding="utf-8", errors="replace") as handle:
                counted = handle.read(_STATS_LOG_READ_CHARS).splitlines()
            log.unlink()  # the next row of this run counts from zero
    except OSError:
        counted = []
    hits = counted.count("direct_cache_hit") + counted.count("preprocessed_cache_hit")
    misses = counted.count("cache_miss")
    if hits or misses:
        return {"compiler_cache": {"hits": hits, "misses": misses}}
    if (
        "--build" in tokens
        and re.split(r"[\\/]", tokens[0])[-1].lower() in {"cmake", "cmake.exe"}
        and not any(name in env for name in _LAUNCHER_NAMES)
    ):
        return {"compiler_cache": {"status": "off", "reason": "ccache_not_registered"}}
    return {}


def _entries(store: Path) -> Iterator[tuple[str, str, os.DirEntry[str]]]:
    """``(shard, digest, entry)`` of every regular file in ccache's own layout."""
    for shard in os.scandir(store):
        if not _SHARD.fullmatch(shard.name) or _link_state(Path(shard.path)) is not False:
            continue
        if shard.is_dir(follow_symlinks=False):
            for entry in os.scandir(shard.path):
                if _DIGEST.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    yield shard.name, entry.name, entry


def keep_candidate_entries(repo_root: Path, scratch_dir: Path) -> None:
    """Copy what this sealed candidate's run compiled to its own store.  Never raises.

    A copy, not a move: a file the sandbox created carries the sandbox's write
    permission along, and a later run could then change it.
    """
    candidate = _CANDIDATE.get()
    source = scratch_dir / PRIVATE_DIR / "new"
    try:
        if not candidate or not source.is_dir() or _link_state(source) is not False:
            return
        target = _cache_dir(repo_root, "candidate", candidate, create=True)
        if target is None:
            return
        for shard, digest, entry in _entries(source):
            kept = target / shard / digest
            if not kept.exists():
                kept.parent.mkdir(exist_ok=True)
                partial = kept.with_name(f"{digest}.partial")
                shutil.copyfile(entry.path, partial, follow_symlinks=False)
                atomic_replace(partial, kept)
    except OSError:
        return


def accept_candidate_entries(repo_root: Path, request_id: str) -> None:
    """Move an accepted request's entries to the store every run reads.  Never raises."""
    try:
        candidate = (
            _cache_dir(repo_root, "candidate", request_id)
            if _REQUEST_ID.fullmatch(request_id) else None
        )
        accepted = _cache_dir(repo_root, "accepted")
        if candidate is not None and accepted is not None:
            for shard, digest, entry in _entries(candidate):
                shared = accepted / shard / digest
                if not shared.exists():
                    shared.parent.mkdir(exist_ok=True)
                    atomic_replace(entry.path, shared)
            shutil.rmtree(candidate, ignore_errors=True)
            _trim(accepted)
        _drop_stale_candidates(repo_root)
    except OSError:
        return


def _trim(accepted: Path) -> None:
    """Delete the oldest accepted entries beyond :data:`ACCEPTED_MAX_BYTES`.

    ponytail: by age, not by last use; a read-only hit cannot mark an entry used.
    An entry still needed is compiled and kept again.
    """
    files = [(info.st_mtime, info.st_size, entry.path)
             for _shard, _digest, entry in _entries(accepted)
             for info in (entry.stat(follow_symlinks=False),)]
    excess = sum(size for _mtime, size, _path in files) - ACCEPTED_MAX_BYTES
    for _mtime, size, path in sorted(files):
        if excess <= 0:
            return
        try:
            os.unlink(path)  # Windows refuses while a build reads it: the next accept retries
        except OSError:
            continue
        excess -= size


def _drop_stale_candidates(repo_root: Path) -> None:
    root = _cache_dir(repo_root, "candidate")
    if root is None:
        return
    cutoff = time.time() - CANDIDATE_STALE_SECONDS
    for entry in os.scandir(root):
        path = Path(entry.path)
        if _link_state(path) is False and entry.stat(follow_symlinks=False).st_mtime < cutoff:
            shutil.rmtree(path, ignore_errors=True)
