"""Request-id prefix resolution shared by every tool that takes ``request_id``.

NF-2026-01000: replies display the first 8 characters of a request id, and the
status tools answered ``not_found`` when handed exactly that.  The shared
resolver (``server._request_id_for_tool``) calls this once, so no tool needs
its own prefix handling.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import process_event_ledger, process_launcher

MIN_PREFIX_CHARS = 8
# A launched request id is ``uuid.uuid4().hex``: 32 lowercase hex characters.
# Anything that long (or not lowercase hex) is taken as a full id, unchanged.
_PREFIX_RE = re.compile(r"[0-9a-f]{%d,31}" % MIN_PREFIX_CHARS)
MAX_CANDIDATES = 5


def resolve_request_id_prefix(
    request_id: str, tool: str, *, log_path: Path | None = None
) -> tuple[str, dict[str, Any] | None]:
    """Return ``(full_request_id, refusal)`` for a caller-supplied request id.

    A full id (or any value that is not an 8..31 character lowercase hex
    string) is returned untouched with no ledger lookup. A unique known prefix
    resolves to its full id; an ambiguous one refuses with
    ``request_id_prefix_ambiguous`` and at most ``MAX_CANDIDATES`` candidate
    ids; an unknown one, or an unreadable ledger, returns the input unchanged so
    the caller keeps its ``not_found`` behaviour.
    """

    if not _PREFIX_RE.fullmatch(request_id):
        return request_id, None
    try:
        path = log_path or process_launcher.default_manager().process_log_path
        matches = process_event_ledger.latest_events_where(
            path,
            lambda key, _row: key.startswith(request_id),
            key_field="request_id",
            skip_event_kinds=process_launcher._LATEST_BY_REQUEST_SKIP_KINDS,
            replace=True,
            drop_fields=process_launcher._LATEST_BY_REQUEST_DROP_FIELDS,
        )
    except (OSError, ValueError):
        return request_id, None
    if len(matches) == 1:
        return next(iter(matches)), None
    if not matches:
        return request_id, None
    return "", {
        "ok": False,
        "tool": tool,
        "error": "request_id_prefix_ambiguous",
        "request_id_prefix": request_id,
        "candidate_count": len(matches),
        "candidates": sorted(matches)[:MAX_CANDIDATES],
    }
