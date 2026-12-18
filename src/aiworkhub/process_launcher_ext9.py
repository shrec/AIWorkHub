"""The one owner of request-directory creation (NF-2026-02828).

On POSIX a request directory is created owner-only, ``0o700``, exactly as every
caller did before.  On Windows the same ``mkdir(mode=0o700)`` is not a no-op:
CPython 3.13+ turns it into a protected, owner-only DACL that blocks
inheritance, so an AppContainer's inherited modify ACE on the request HOME never
reaches the new directory and the worker cannot write its own home, temp or
``CODEX_HOME``.  There the directory is created without a mode and inherits the
ACL of the directory it is created in.

Dependency-free beyond ``platform_io`` so ``worker_supervisor`` can import it
when it runs as a direct script.
"""

from __future__ import annotations

import os
from pathlib import Path

try:
    from .platform_io import posix_path_modes_supported
except ImportError:  # direct-script entrypoint (worker_supervisor)
    from platform_io import posix_path_modes_supported  # type: ignore[no-redef]

__all__ = ["REQUEST_DIR_MODE", "make_request_dir"]

# The POSIX mode every request directory has always been created with.
REQUEST_DIR_MODE = 0o700


def make_request_dir(
    path: str | os.PathLike[str],
    *,
    parents: bool = False,
    exist_ok: bool = False,
    platform_name: str | None = None,
) -> Path:
    """Create ``path`` with :meth:`Path.mkdir` semantics and return it.

    ``parents`` and ``exist_ok`` mean exactly what they mean to ``mkdir``, so a
    caller relying on ``FileExistsError`` or ``FileNotFoundError`` keeps it.
    ``REQUEST_DIR_MODE`` is applied only where POSIX modes are enforceable
    (:func:`platform_io.posix_path_modes_supported`); ``platform_name``
    overrides ``os.name`` for that decision only.
    """
    target = Path(path)
    if posix_path_modes_supported(platform_name):
        target.mkdir(mode=REQUEST_DIR_MODE, parents=parents, exist_ok=exist_ok)
    else:
        target.mkdir(parents=parents, exist_ok=exist_ok)
    return target
