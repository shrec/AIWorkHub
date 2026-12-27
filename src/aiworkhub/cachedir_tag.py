"""Cache Directory Tagging detection for the manifest scope fallback (NF-2026-02631).

Tool caches (``.ruff_cache``, ``.mypy_cache``, ``.pytest_cache`` ...) mark their
root directory with a ``CACHEDIR.TAG`` file (https://bford.info/cachedir/).
``worker_workspace._manifest_changed_paths`` walks the tree without Git, so it asks
this module whether a path new since workspace creation lies in such a tagged
directory.  Only stdlib imports: ``worker_workspace`` imports this module.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath

CACHEDIR_TAG_NAME = "CACHEDIR.TAG"
CACHEDIR_TAG_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"


def _open_nonblocking(path: str, flags: int) -> int:
    """``open()`` opener: a FIFO swapped in after ``lstat`` must not block the check."""

    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _holds_cachedir_tag(directory: Path) -> bool:
    """Whether ``directory`` holds a regular ``CACHEDIR.TAG`` carrying the signature.

    Reads at most the signature's 43 bytes.  A missing, non-regular (symlink,
    directory) or unreadable tag is not a tag: the path then stays candidate
    delta, the fail-closed direction.
    """

    tag = directory / CACHEDIR_TAG_NAME
    try:
        before = os.lstat(tag)
        if not stat.S_ISREG(before.st_mode):
            return False
        with open(tag, "rb", opener=_open_nonblocking) as handle:
            # The opened file must be the one lstat vetted (no swap in between).
            if not os.path.samestat(before, os.fstat(handle.fileno())):
                return False
            return handle.read(len(CACHEDIR_TAG_SIGNATURE)) == CACHEDIR_TAG_SIGNATURE
    except OSError:
        return False


def in_tagged_cache_dir(root: Path, relative: str, memo: dict[str, bool]) -> bool:
    """Whether the repo-relative ``relative`` lies inside a tagged cache directory.

    Checks the path's parent and every ancestor directory strictly below
    ``root``; a tag at ``root`` itself never counts.  The tag file itself is
    covered because its parent is the tagged directory.  ``memo`` is a
    caller-owned, one-call cache keyed by the relative directory, so it is
    bounded by the number of directories that call visits.
    """

    parts = PurePosixPath(relative).parts
    for depth in range(1, len(parts)):
        directory = "/".join(parts[:depth])
        tagged = memo.get(directory)
        if tagged is None:
            tagged = memo[directory] = _holds_cachedir_tag(root / directory)
        if tagged:
            return True
    return False
