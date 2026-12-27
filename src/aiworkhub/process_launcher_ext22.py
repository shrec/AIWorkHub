"""Lock-timeout diagnostics extracted from ``process_launcher`` (NF-2026-03265)."""

from __future__ import annotations

import os

from .platform_io import AdvisoryLockTimeout, describe_lock_holder


def request_lock_timeout(
    exc: TimeoutError, lock_path: str | os.PathLike[str]
) -> AdvisoryLockTimeout:
    """The timeout of one request's reconciliation lock, naming that lock.

    Names the lock by its file (the request-id hash) and carries the holder
    recorded beside it, or ``holder=unknown``, the same shape the registry
    lock's timeout has; the errno of the underlying timeout is preserved.
    """

    return AdvisoryLockTimeout(
        f"process_request_lock {os.path.basename(os.fspath(lock_path))}: {exc} "
        f"{describe_lock_holder(lock_path)}",
        errno=getattr(exc, "errno", None),
    )
