"""The typed failure of a git tracked-file listing (NF-2026-03251).

``worker_workspace._tracked_repository_paths`` used to answer a failed or
timed-out ``git ls-files`` with the empty set, which every seed closure reads as
"this repository tracks nothing here".  Under load one failed listing therefore
failed a sound candidate's validation.  The listing is now retried a small,
bounded number of times and, if it still fails, raises
:class:`TrackedListingError`: one error that names the command, its exit code or
timeout and a bounded stderr tail, and is distinct from a repository that really
tracks nothing (a successful listing with no rows is still the empty set).

The leading token is minted here once; ``terminal_failure_classification`` names
it (it does not import it) and a test asserts the two are identical.  This
module imports ``worker_workspace`` at import time, so it is imported lazily by
the listing function and never by ``worker_workspace`` itself.
"""

from __future__ import annotations

import time
from collections.abc import Sequence

from .worker_workspace import WorkspaceError

TRACKED_LISTING_FAILED = "tracked_listing_failed"

# One listing is tried this many times in all.  Three covers a transient
# fork/EAGAIN, a stale ``index.lock`` and a brief load spike without letting a
# really broken repository hold a provisioning walk for long: the pause below
# is multiplied by the attempt number, so the worst case adds 0.75 s of sleeping
# to the (timeout-bounded) listings themselves.
TRACKED_LISTING_ATTEMPTS = 3
TRACKED_LISTING_RETRY_PAUSE_SECONDS = 0.25

# The stderr tail a failure message may carry.  Whitespace is collapsed so the
# ``:``-separated message stays one parseable line.
TRACKED_LISTING_STDERR_TAIL_CHARS = 512
_COMMAND_HEAD_ARGS = 6


class TrackedListingError(WorkspaceError):
    """A git tracked-file listing failed on every attempt (environment fault)."""

    def __init__(
        self,
        *,
        argv: Sequence[str],
        attempts: int,
        returncode: int | None = None,
        timeout: float | None = None,
        error: str = "",
        stderr: str = "",
    ) -> None:
        head = list(argv[:_COMMAND_HEAD_ARGS])
        omitted = max(0, len(argv) - len(head))
        command = " ".join(head) + (f" ...(+{omitted} args)" if omitted else "")
        if timeout is not None:
            outcome = f"timeout={timeout:g}"
        elif returncode is not None:
            outcome = f"exit_code={returncode}"
        else:
            outcome = f"error={error or 'unknown'}"
        tail = " ".join(str(stderr or "").split())[-TRACKED_LISTING_STDERR_TAIL_CHARS:]
        super().__init__(
            f"{TRACKED_LISTING_FAILED}:command={command}:{outcome}"
            f":attempts={attempts}:stderr={tail}"
        )
        self.argv = tuple(argv)
        self.attempts = attempts
        self.returncode = returncode
        self.timeout = timeout
        self.stderr_tail = tail


def pause_before_retry(attempt: int) -> None:
    """Sleep briefly after failed attempt number ``attempt`` (1-based)."""
    time.sleep(TRACKED_LISTING_RETRY_PAUSE_SECONDS * attempt)
