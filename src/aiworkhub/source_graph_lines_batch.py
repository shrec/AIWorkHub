"""NF-2026-03269: ``mode="lines"`` serves several places of one call.

``query`` carries a comma-separated list, no new tool argument.  With a
``target`` the entries are ranges of that file (``10-40,120-160``); without one
each entry names its file (``src/a.py:10-40,src/b.py:5-9``, split at the last
colon).  Every entry is answered by the existing single-range read, so
freshness, the READ gate, the candidate overlay and the audit rows are the
single path's own; this module only parses the list and assembles the reply
``{ok, parts, not_served}`` under the lines-mode output cap.  The reader, the
refusal builder and the cap are injected, which keeps this module free of the
worker tool module that imports it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from .source_graph import parse_file_line_range

MAX_ENTRIES = 8


def _path_range(entry: str) -> tuple[str, str] | None:
    """``(path, range)`` of a ``path:START-END`` entry, split at its last colon."""

    path, separator, window = entry.rpartition(":")
    if not separator or not path.strip() or parse_file_line_range(window.strip()) is None:
        return None
    return path.strip(), window.strip()


def is_batch(query: Any, target: Any) -> bool:
    """Whether a lines query is a list (or a lone ``path:START-END`` without target).

    One entry with a target is today's single read and stays on the old path.
    """

    if not isinstance(query, str):
        return False
    if "," in query:
        return True
    has_target = isinstance(target, str) and bool(target.strip())
    return not has_target and _path_range(query.strip()) is not None


def _size(reply: dict[str, Any]) -> int:
    return len(json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _assemble(parts: list[dict[str, Any]], not_served: list[str]) -> dict[str, Any]:
    served = any(part.get("ok") is True for part in parts)
    reply: dict[str, Any] = {"ok": served, "parts": parts, "not_served": not_served}
    if not served:
        reply["reason"] = "lines_batch_no_part_served"
    return reply


def _failed(entry: str, reply: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"ok": False, "reason": "lines_entry_failed", "requested": entry}
    if isinstance(reply, dict):
        row["reason"] = str(reply.get("reason") or reply.get("error") or row["reason"])
        if reply.get("excluded_reason"):
            row["excluded_reason"] = str(reply["excluded_reason"])
    return row


def serve(
    query: str,
    target: str | None,
    *,
    read: Callable[[str | None, str], Any],
    refuse: Callable[..., dict[str, Any]],
    cap: int,
) -> dict[str, Any]:
    """Answer each entry with ``read(target, range)`` and fit the reply to ``cap`` bytes.

    ``read`` is the single-range lines read; ``refuse(reason, **fields)`` builds
    a named refusal.  More than ``MAX_ENTRIES`` entries are refused before any
    read.  A failing entry becomes ``{ok: false, reason, requested}`` and the
    others are still served.  When the next part would push the reply over
    ``cap``, that entry and every later one go to ``not_served`` as asked.
    """

    entries = [entry.strip() for entry in query.split(",")]
    if len(entries) > MAX_ENTRIES:
        return refuse(
            "lines_batch_too_many_entries",
            requested=len(entries), max_entries=MAX_ENTRIES,
            valid_next_call=f"Ask for at most {MAX_ENTRIES} comma-separated entries per call.",
        )
    fixed = target.strip() if isinstance(target, str) and target.strip() else None
    parts: list[dict[str, Any]] = []
    # Sequential on purpose: at most MAX_ENTRIES reads, each runs the full
    # single-range path under the caller's binding, and the cap stop depends on
    # the order so a later read is never spent on an entry that cannot be kept.
    for index, entry in enumerate(entries):
        if not entry:
            # An empty query means "head" to the single read; never serve that by accident.
            part: dict[str, Any] = {"ok": False, "reason": "lines_entry_empty", "requested": entry}
        else:
            split = None if fixed else _path_range(entry)
            reply = read(*(split if split else (fixed, entry)))
            part = reply if isinstance(reply, dict) and reply.get("ok") is True else _failed(entry, reply)
        if _size(_assemble([*parts, part], entries[index + 1:])) > cap:
            return _assemble(parts, entries[index:])
        parts.append(part)
    return _assemble(parts, [])
