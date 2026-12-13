"""Self-contained bodygrep line helpers split out of ``source_graph``.

Row shaping, bounded streaming of oversized targets, the ASCII pre-decode
rejection, the noise-token vocabulary and quote unwrapping. ``source_graph``
imports back only the five helpers it calls; ``_bodygrep_stream_chunks``,
``_BODYGREP_STREAM_LINE_BYTES`` and ``_BODYGREP_NOISE_TOKENS`` live only here.
This module must never import ``source_graph``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Most bytes of one line held at once; the rest of a longer line is read past
# and dropped, so a single huge line can never grow memory.
_BODYGREP_STREAM_LINE_BYTES = 1 << 20


def _bodygrep_match_row(
    file_path: str, search_term: str, match_kind: str, line_number: int, line: str,
    token_hits: int | None = None,
) -> dict[str, Any]:
    row = {
        "file_path": file_path,
        "kind": "body_match",
        "name": search_term,
        "qualname": f"{file_path}:{line_number}",
        "line_start": line_number,
        "line_end": line_number,
        "signature": line.strip()[:320],
        "evidence_label": "EXTRACTED",
        "confidence": 1.0,
    }
    if match_kind != "literal":
        row["match_kind"] = match_kind
    if token_hits is not None:
        row["token_hits"] = token_hits
    return row


def _bodygrep_stream_chunks(
    path: Path, start: int, ceiling: int,
) -> Iterator[tuple[int, int, str]]:
    """Yield ``(line_offset, next_offset, text)`` for each ``\\n``-ended line.

    Binary reads, one decoded line at a time (undecodable bytes become U+FFFD so
    line numbers stay exact). It stops once ``ceiling`` bytes were consumed since
    ``start``; the caller learns where from the last ``next_offset``.
    """

    pos = start
    with path.open("rb") as handle:
        handle.seek(start)
        while pos - start < ceiling:
            head = handle.readline(_BODYGREP_STREAM_LINE_BYTES)
            if not head:
                return
            consumed = len(head)
            if not head.endswith(b"\n") and consumed >= _BODYGREP_STREAM_LINE_BYTES:
                while True:
                    rest = handle.readline(_BODYGREP_STREAM_LINE_BYTES)
                    consumed += len(rest)
                    if not rest or rest.endswith(b"\n"):
                        break
            yield pos, pos + consumed, head.decode("utf-8", "replace")
            pos += consumed


def _bodygrep_stream_file(
    candidate: Path, file_path: str, *, needle: str, match_kind: str,
    tokens: list[str], search_term: str, budget: int, start_after: int,
    offset: int, offset_line: int, ceiling: int,
) -> dict[str, Any]:
    """Scan one oversized explicit target in bounded memory (NF-2026-02487).

    Matches line by line with the in-memory path's semantics and line numbers
    (each ``\\n``-ended chunk is split with ``str.splitlines``, which equals
    splitting the whole text). ``token_and_file`` cannot prove file-level
    coverage without holding the file, so it degrades to ``token_and_line``.
    ``resume`` is ``(line, byte_offset)`` when the match budget filled or the
    ceiling stopped the scan before EOF, else ``None``.
    """

    degraded = match_kind == "token_and_file"
    row_kind = "token_and_line" if degraded else match_kind
    rows: list[dict[str, Any]] = []
    marks: dict[int, tuple[int, int]] = {}
    line_number = offset_line
    pos = offset
    for chunk_offset, next_offset, text in _bodygrep_stream_chunks(
        candidate, offset, ceiling,
    ):
        base_line = line_number
        for line in text.splitlines():
            line_number += 1
            if line_number <= start_after:
                continue
            folded = line.casefold()
            if match_kind == "literal":
                if needle not in folded:
                    continue
            elif not all(token in folded for token in tokens):
                continue
            rows.append(_bodygrep_match_row(
                file_path, search_term, row_kind, line_number, line,
                len(tokens) if degraded else None,
            ))
            marks[line_number] = (chunk_offset, base_line)
        pos = next_offset
        if len(rows) >= budget:
            break
    try:
        size = candidate.stat().st_size
    except OSError:
        size = pos
    return {
        "rows": rows,
        "marks": marks,
        "bytes_read": pos - offset,
        "resume": (line_number, pos) if pos < size or len(rows) >= budget else None,
    }


def _bodygrep_bytes_proves_no_match(needle: str, raw: bytes) -> bool:
    """Return True only when ``raw`` provably cannot hold a casefold match.

    This is the sound pre-decode rejection for the scan hot path.  When both the
    (already casefolded) needle and the raw bytes are pure ASCII,
    ``str.casefold()`` on any line is exactly ASCII lowercasing, so a
    case-insensitive ASCII byte substring search is exact: absent there means no
    line can match.  The search is a copy-free ``re.IGNORECASE`` bytes scan
    (bytes patterns fold only ASCII letters), so no full-size lowercase copy of
    ``raw`` is ever materialized on the rejection path.  Any non-ASCII needle or
    non-ASCII bytes cannot be proven
    absent this way (casefold can expand ``\\u00df`` to ``ss`` or map ``U+212A``
    to ``k``), so those candidates fall through to the decode path and keep
    Unicode casefold semantics exact.
    """
    if not needle.isascii() or not raw.isascii():
        return False
    return re.search(re.escape(needle.encode("ascii")), raw, re.IGNORECASE) is None


# Query words too common to evidence a line on their own. Matching is a
# substring test, so "def" also lands inside DEFAULT and "the" inside "other":
# a line holding only such words says nothing about the query. Short ASCII
# tokens fail for the same reason and are caught by length, not listed.
_BODYGREP_NOISE_TOKENS: frozenset[str] = frozenset({
    "all", "also", "and", "any", "are", "been", "but", "can", "class", "def",
    "did", "does", "false", "for", "from", "get", "had", "has", "have", "how",
    "import", "into", "its", "none", "not", "return", "self", "set", "task",
    "than", "that", "the", "their", "then", "there", "these", "they", "this",
    "those", "true", "was", "were", "what", "when", "where", "which", "who",
    "why", "will", "with", "would", "you",
})


def _bodygrep_noise_token(token: str) -> bool:
    """True when a query token is too common to count toward a line's score."""

    return token in _BODYGREP_NOISE_TOKENS or (token.isascii() and len(token) < 3)


def _bodygrep_unquote(term: str) -> tuple[str, bool]:
    """Strip one outer pair of matching quotes wrapping the whole term.

    Seats naturally wrap an exact phrase in quotes, but the literal scan
    matches characters, not intent, so the quotes were searched for too.
    Only ONE outer pair is removed, and only when both ends match and the
    inner text is non-empty -- an inner quote (``record["derived_state"]``),
    a lone leading/trailing quote, and an empty pair (``""``) all pass
    through unchanged. Callers pass an already-stripped term (bodygrep_query
    strips at entry).
    """

    if len(term) >= 2 and term[0] == term[-1] and term[0] in ('"', "'"):
        inner = term[1:-1]
        if inner:
            return inner, True
    return term, False
