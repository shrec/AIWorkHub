"""Cancel-path helpers extracted from process_launcher (NF-2026-02867)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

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


def card_or_metadata(manager: Any, metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Return the canonical task card for ``metadata["task_id"]``, else the metadata.

    Only the card carries ``task_type``/``project_context``, which the review
    gate's risk derivation reads. An unreadable card degrades to a copy of the
    launch metadata: card DESCRIPTION never fails a candidate's finalization.
    """
    # Lazy: process_launcher imports this module at load time.
    from .process_launcher import _parse_card

    try:
        task_id = str(metadata["task_id"])
        card: dict[str, Any] = _parse_card(manager._show_task(task_id), task_id)
    except Exception:  # noqa: BLE001 -- description never fails a candidate
        return dict(metadata)
    return card
