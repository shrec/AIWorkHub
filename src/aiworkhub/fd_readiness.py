"""Single fd-readiness helper shared by every long-lived reader.

``select.select`` raises ``ValueError`` for any fd >= FD_SETSIZE (1024 on Linux),
which a busy hub process can reach.  ``selectors.DefaultSelector`` (epoll/poll
on Linux, kqueue on macOS, select on Windows) has no such ceiling on POSIX, so
every readiness wait routes through :func:`wait_readable`.
"""

from __future__ import annotations

import selectors
from typing import Any, Iterable


def wait_readable(fileobjs: Iterable[Any], timeout: float | None = None) -> list[Any]:
    """Return the objects in ``fileobjs`` readable within ``timeout`` seconds.

    ``timeout=None`` blocks until at least one object is readable.  Each entry
    may be an int fd or any object with a ``fileno()`` method; the returned
    list holds the original objects.
    """

    always_ready: list[Any] = []
    with selectors.DefaultSelector() as selector:
        for candidate in fileobjs:
            try:
                selector.register(candidate, selectors.EVENT_READ, data=candidate)
            except PermissionError:
                # epoll refuses fds without poll support (regular files: EPERM);
                # select.select reported those as always readable, so do we.
                always_ready.append(candidate)
        if always_ready:
            timeout = 0
        return always_ready + [key.data for key, _ in selector.select(timeout)]
