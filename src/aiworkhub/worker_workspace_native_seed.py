"""Native build-driver support seeding for the sparse worker worktree.

NF-2026-02079: ``worker_workspace._declared_workspace_seed_closure`` follows
python imports, js requires, literal assets and npm support, none of which can
reach what a native build driver reads: ``CMakePresets.json``, the whole
``CMakeLists.txt`` tree, target sources no card names, ``third_party/``.  A
native build graph is defined by repository content the card never nominates,
so when a declared validation row runs one of :data:`NATIVE_BUILD_DRIVERS` as
its executable, the full *tracked* tree of ``source_root`` becomes immutable
support.  Untracked and ignored files stay out (the git index remains the only
authority for repository-owned source), and a card with no native driver row
never runs git here, so its seed set is byte-identical to before.

The row parser, the tracked-path helper and the error type are owned by
``worker_workspace``; they are imported lazily so this module defines only the
driver vocabulary and the tree expansion, never a second command parser.
"""

from __future__ import annotations

import ntpath
import posixpath
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path

# Executable basenames (case-insensitive, Windows launcher suffix stripped)
# that drive a native build or test graph.
NATIVE_BUILD_DRIVERS = frozenset(
    {
        "cargo",
        "cmake",
        "ctest",
        "dotnet",
        "go",
        "gradle",
        "make",
        "meson",
        "msbuild",
        "mvn",
        "ninja",
        "nmake",
    }
)
_LAUNCHER_SUFFIXES = (".exe", ".cmd", ".bat")


def native_build_driver(executable: str) -> str | None:
    """Return the driver name ``executable`` invokes, or ``None``.

    Only the exact basename counts: ``/usr/bin/cmake`` and ``CMake.exe`` are
    drivers, ``mycmake`` and ``cmake_helper`` are not.  ``ntpath.basename``
    splits on both separators, so POSIX and Windows spellings agree.
    """
    name = ntpath.basename(str(executable)).lower()
    for suffix in _LAUNCHER_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name if name in NATIVE_BUILD_DRIVERS else None


def _native_driver_rows(rows: Iterable[str]) -> Iterator[tuple[list[str], str | None]]:
    """Yield ``(tokens, cd_relative)`` for every row that runs a native driver.

    Rows go through ``worker_workspace``'s own validation parser, which
    already strips a supported leading env assignment and ``cd DIR &&``
    prefix and refuses every other shell form with ``WorkspaceError``.
    """
    from .worker_workspace import _parse_validation_command_detailed

    for row in rows:
        parsed = _parse_validation_command_detailed(row)
        tokens = parsed[0]
        if tokens and native_build_driver(tokens[0]) is not None:
            yield tokens, parsed[3]


def invokes_native_build_driver(rows: Iterable[str]) -> bool:
    """Whether any validation row's executable is a native build driver."""
    return next(_native_driver_rows(rows), None) is not None


def _make_directory_arguments(tokens: list[str]) -> list[str]:
    """Directories named by ``-C DIR``, ``-CDIR``, ``--directory=DIR`` and ``--directory DIR``.

    An option with no value is refused by name: ``make`` itself would fail and
    the build root cannot be guessed.
    """
    directories: list[str] = []
    index = 1
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token == "--":
            break
        value: str | None = None
        if token in ("-C", "--directory"):
            if index >= len(tokens):
                value = ""
            else:
                value = tokens[index]
                index += 1
        elif token.startswith("--directory="):
            value = token[len("--directory="):]
        elif token.startswith("-C"):
            value = token[2:]
        if value is None:
            continue
        if not value:
            from .worker_workspace import WorkspaceError

            raise WorkspaceError(f"validation_native_make_directory_missing:{token}")
        directories.append(value)
    return directories


def _make_names_makefile(tokens: list[str]) -> bool:
    """Whether a ``make`` row names its makefile with ``-f``/``--file``/``--makefile``."""
    for token in tokens[1:]:
        if token == "--":
            return False
        if token.startswith(("-f", "--file", "--makefile")):
            return True
    return False


def _make_build_root(tokens: list[str], cd_relative: str | None) -> str:
    """Repository-relative build root of one native row; ``"."`` keeps the whole tree.

    Only ``make`` with ``-C``/``--directory`` narrows the root.  Repeated
    options compose like GNU make (each relative to the previous), starting at
    the row's ``cd`` prefix.  An absolute directory or one that leaves the
    repository is refused by name.
    """
    if native_build_driver(tokens[0]) != "make":
        return "."
    directories = _make_directory_arguments(tokens)
    if not directories or _make_names_makefile(tokens):
        # ``-f FILE`` resolves against the -C root and may name a makefile
        # outside it: keep the whole tracked tree rather than guess.
        return "."
    from .worker_workspace import WorkspaceError, _relative_repo_path

    joined = "."
    for raw in ([cd_relative] if cd_relative else []) + directories:
        value = raw.replace("\\", "/")
        if value.startswith("/") or "\x00" in value or ntpath.splitdrive(value)[0]:
            raise WorkspaceError(f"validation_native_make_directory_unsafe:{raw}")
        joined = posixpath.normpath(posixpath.join(joined, value))
    if joined == ".":
        return "."
    if joined == ".." or joined.startswith("../"):
        raise WorkspaceError(f"validation_native_make_directory_unsafe:{joined}")
    return _relative_repo_path(joined)


def native_build_roots(rows: Iterable[str]) -> tuple[str, ...]:
    """Repository-relative roots a card's native rows build from.

    ``()`` when no row runs a native driver.  Any native row without a
    ``make -C DIR`` keeps today's whole-repository root ``(".",)``.
    """
    roots = {_make_build_root(tokens, cd) for tokens, cd in _native_driver_rows(rows)}
    if "." in roots:
        return (".",)
    return tuple(sorted(roots))


_MAKEFILE_NAMES = ("GNUmakefile", "makefile", "Makefile")
_MAX_MAKEFILE_INCLUDE_FILES = 64
_MAX_MAKEFILE_BYTES = 1 << 20
_MAKEFILE_INCLUDE_RE = re.compile(
    r"^[ \t]*(?:-include|sinclude|include)[ \t]+([^#\r\n]+)", re.MULTILINE
)


def _makefile_includes(source_root: Path, relative: str, root: str) -> list[str]:
    """Literal include targets of one makefile as repository-relative paths.

    ``make`` resolves ``include`` against its working directory (the ``-C``
    root), not the including file.  Variable, wildcard, absolute and
    repository-escaping targets are skipped: they cannot be named statically.
    """
    path = source_root / relative
    try:
        if path.is_symlink() or not path.is_file():
            return []
        if path.stat().st_size > _MAX_MAKEFILE_BYTES:
            return []
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found: list[str] = []
    for match in _MAKEFILE_INCLUDE_RE.finditer(text):
        for name in match.group(1).split():
            value = name.replace("\\", "/")
            if value.startswith("/") or any(c in value for c in "$*?[%\x00"):
                continue
            joined = posixpath.normpath(posixpath.join(root, value))
            if joined in ("", ".", "..") or joined.startswith("../"):
                continue
            found.append(joined)
    return found


def _makefile_include_closure(
    source_root: Path, roots: tuple[str, ...], tracked: set[str]
) -> set[str]:
    """Tracked files the Makefiles under ``roots`` include, outside ``tracked``.

    Follows includes transitively, bounded by ``_MAX_MAKEFILE_INCLUDE_FILES``;
    the git index stays the only authority, so an untracked include is not
    seeded.
    """
    from .worker_workspace import WorkspaceError, _tracked_repository_paths

    extra: set[str] = set()
    visited: set[str] = set()
    pending = [
        (f"{root}/{name}", root)
        for root in roots
        for name in _MAKEFILE_NAMES
        if f"{root}/{name}" in tracked
    ]
    while pending:
        relative, root = pending.pop()
        if relative in visited:
            continue
        visited.add(relative)
        found_all = set(_makefile_includes(source_root, relative, root))
        # An include already seeded (e.g. inside the -C root) is still a
        # makefile whose own includes must be followed.
        seeded_now = tracked | extra
        pending.extend((found, root) for found in sorted(found_all & seeded_now))
        candidates = sorted(found_all - seeded_now)
        for found in sorted(_tracked_repository_paths(source_root, candidates)):
            if found in extra:
                continue
            extra.add(found)
            if len(extra) > _MAX_MAKEFILE_INCLUDE_FILES:
                raise WorkspaceError(
                    "validation_native_make_include_limit_exceeded:"
                    f"{_MAX_MAKEFILE_INCLUDE_FILES}"
                )
            pending.append((found, root))
    return extra


def native_build_support(source_root: Path, rows: Iterable[str]) -> tuple[str, ...]:
    """Tracked regular files of the build root(s) when a row runs a native driver.

    Returns ``()`` without touching git for a card with no native driver row.
    The root is ``source_root`` itself unless every native row is
    ``make -C DIR``/``--directory DIR``: then only ``DIR`` plus the tracked
    files its Makefiles include are seeded, never the repository root.
    Tracked symlinks, gitlinks and tracked-but-deleted paths are not regular
    files the seed copier accepts and are left out.  A successful but empty
    tracked listing (a root with no tracked file) is refused by name rather
    than seeding a tree the declared driver cannot build.  A listing that
    *fails* (git unavailable, not a repository, a timeout) is not an empty one:
    ``_tracked_repository_paths`` retries it and then raises
    ``TrackedListingError`` (NF-2026-03251), which propagates from here.  The
    result is bounded by ``MAX_SEED_FILES`` like every other
    support expansion.
    """
    roots = native_build_roots(rows)
    if not roots:
        return ()
    from .validation_inputs import CONFIG_RELATIVE_PATH, native_exclude_patterns
    from .worker_workspace import (
        MAX_SEED_FILES,
        WorkspaceError,
        _matches,
        _relative_repo_path,
        _tracked_repository_paths,
        seed_file_limit_error,
    )

    tracked: set[str] = set()
    for root in roots:
        listed = _tracked_repository_paths(source_root, (root,))
        if not listed:
            raise WorkspaceError("validation_native_build_tree_unlisted")
        tracked |= listed
    if roots != (".",):
        tracked |= _makefile_include_closure(source_root, roots, tracked)
    # NF-2026-03206: the project may declare tracked folders no build reads
    # (``native_exclude``); they leave only this whole-tree seed, never a file
    # the card itself names.
    excluded = native_exclude_patterns(source_root)
    if excluded:
        tracked = {row for row in tracked if not _matches(row, excluded)}
    if len(tracked) > MAX_SEED_FILES:
        refusal = seed_file_limit_error(
            len(tracked), source="native seed", entry=",".join(roots), files=tracked
        )
        # NF-2026-03318: name the folders that fill the seed and the setting that
        # leaves a data folder out, or the reader cannot act on the refusal.
        heaviest = Counter(row.split("/", 1)[0] for row in tracked).most_common(3)
        raise WorkspaceError(
            f"{refusal} largest={','.join(f'{name}:{count}' for name, count in heaviest)}"
            f" (tracked folders no build reads belong in native_exclude, {CONFIG_RELATIVE_PATH})"
        )
    seeded: set[str] = set()
    # NF-2026-02079: a tracked path under a symlinked parent directory
    # resolves outside the repository, so only files inside source_root count.
    root_path = source_root.resolve()
    inside: dict[Path, bool] = {}  # one resolve per directory: the file itself is no symlink
    for row in sorted(tracked):
        relative = _relative_repo_path(row)
        candidate = source_root / relative
        if candidate.is_symlink() or not candidate.is_file():
            continue
        parent = candidate.parent
        if parent not in inside:
            inside[parent] = parent.resolve().is_relative_to(root_path)
        if inside[parent]:
            seeded.add(relative)
    return tuple(sorted(seeded))
