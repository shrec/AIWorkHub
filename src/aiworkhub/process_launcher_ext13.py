"""Cancel-path helpers extracted from process_launcher (NF-2026-02867)."""

from __future__ import annotations

# Windows reports ERROR_INVALID_PARAMETER for a signal sent to a pid that has
# already exited; that is the same "process already gone" fact POSIX reports as
# ProcessLookupError.
WINERROR_INVALID_PARAMETER = 87
WINERROR_87_TEARDOWN_NOTE = "process_already_exited_winerror_87"


def vanished_pid_note(exc: OSError) -> str | None:
    """Classify an os.kill failure.

    Returns "" for ProcessLookupError (vanished, no note), a teardown note for
    WinError 87 (vanished, note recorded) and None for every other OSError,
    which the caller must re-raise.
    """
    if isinstance(exc, ProcessLookupError):
        return ""
    if getattr(exc, "winerror", None) == WINERROR_INVALID_PARAMETER:
        return WINERROR_87_TEARDOWN_NOTE
    return None
