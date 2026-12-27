"""NF-2026-03146: lean presentation of a single-page bodygrep reply.

The engine's bodygrep payload repeats the whole query and the file path in
every row and carries ~20 constant scan fields.  ``lean`` groups consecutive
rows of one file under ``hits`` (``{"file": path, "lines": ["680: text"]}``) and
drops the constants, so a page of 60 hits costs a fraction of the bytes and the
wrapper's size fit stops cutting it in half.  ``unlean`` rebuilds the engine's
exact row dicts through the engine's own row builder.

Fail closed: ``lean`` answers ``None`` (the caller keeps today's elided format
for the WHOLE reply) for any payload it cannot invert exactly.  The canonical
payload, ``canonical_bytes`` and ``content_sha256`` are never touched here; this
is a presentation view only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .source_graph_bodygrep_text import _bodygrep_match_row

# Constant scan configuration and diagnostics: no decision rests on them.
_DROPPED = frozenset({
    "budget", "bytes_scanned", "cache_hits", "scan_file_cap", "scan_byte_cap",
    "scan_scope", "scope", "regex_pattern", "regex_file_deadline_seconds",
    "regex_matcher_processes", "regex_required_literal", "query_tokens",
    "query_tokens_source",
})
_DROPPED_PREFIX = "literal_index"
_DROPPED_WHEN_FALSE = frozenset({"truncated", "scan_truncated"})
_DROPPED_WHEN_NONE = frozenset({"cursor", "next_cursor"})
_DROPPED_WHEN_EMPTY = frozenset({
    "oversized_files", "missing_files", "regex_files_skipped", "candidate_files",
})
# Envelope fields the wrapper adds AFTER the size fit; the probe counts them.
_LATE_ENVELOPE_KEYS = (
    "result_state", "scan_truncated", "files_scanned", "files_total", "next_cursor",
)


def envelope_pair(envelope: Mapping[str, Any] | None) -> tuple[Any, Any]:
    """The reply envelope's ``(query, target)``, ``(None, None)`` when absent."""
    if not envelope:
        return None, None
    return envelope.get("query"), envelope.get("target")


def _row_name(content: Mapping[str, Any], envelope_query: Any) -> str | None:
    """The ``name`` the engine writes on every row: the unquoted search term."""
    if content.get("query_unquoted"):
        literal = content.get("query_literal")
        return literal if isinstance(literal, str) else None
    query = content.get("query", envelope_query)
    return query if isinstance(query, str) else None


def _is_dropped(
    key: str, value: Any, files: set[str], query: Any, target: Any,
) -> bool:
    if key in _DROPPED or key.startswith(_DROPPED_PREFIX):
        return True
    if key in _DROPPED_WHEN_FALSE:
        return value is False
    if key in _DROPPED_WHEN_NONE:
        return value is None
    if key == "oversized_files_skipped":
        return type(value) is int and value == 0
    if key == "pages_scanned":
        return type(value) is int and value == 1
    if key == "query":
        return isinstance(value, str) and value == query
    if key == "target":
        return value is None or (isinstance(value, str) and value == target)
    if key == "candidate_files":
        return value == [] or (
            isinstance(value, list)
            and all(isinstance(item, str) for item in value)
            and len(value) == len(files) and set(value) == files
        )
    if key in _DROPPED_WHEN_EMPTY:
        return value == []
    return False


def lean(
    payload: Any, envelope_query: Any = None, envelope_target: Any = None,
) -> dict[str, Any] | None:
    """Lean view of one standard bodygrep payload, else ``None``."""
    if not isinstance(payload, dict) or payload.get("mode") != "bodygrep":
        return None
    rows = payload.get("matches")
    name = _row_name(payload, None)
    kind = payload.get("match_kind", "literal")
    if not isinstance(rows, list) or not rows or name is None or not isinstance(kind, str):
        return None
    if not isinstance(rows[0], dict):
        return None
    token_mode = "token_hits" in rows[0]
    hits: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        file_path, line = row.get("file_path"), row.get("line_start")
        signature, token = row.get("signature"), row.get("token_hits")
        if (
            not isinstance(file_path, str) or type(line) is not int
            or not isinstance(signature, str)
            or type(row.get("line_end")) is not int
            or type(row.get("confidence")) is not float
            or ("token_hits" in row) != token_mode
            or (token_mode and type(token) is not int)
        ):
            return None
        if row != _bodygrep_match_row(file_path, name, kind, line, signature, token):
            return None
        if not hits or hits[-1]["file"] != file_path:
            hits.append({"file": file_path, "lines": []})
            if token_mode:
                hits[-1]["token_hits"] = []
        hits[-1]["lines"].append(f"{line}: {signature}")
        if token_mode:
            hits[-1]["token_hits"].append(token)
    files = {hit["file"] for hit in hits}
    view: dict[str, Any] = {}
    for key, value in payload.items():
        if key == "matches":
            view["hits"] = hits
        elif not _is_dropped(key, value, files, envelope_query, envelope_target):
            view[key] = value
    return view


def unlean(
    content: Any, envelope_query: Any = None, envelope_target: Any = None,
) -> dict[str, Any] | None:
    """Rebuild ``matches`` (and ``query``/``target``) from a lean view.

    ``None`` when ``content`` is not a lean view.  Dropped scan diagnostics do
    not come back.
    """
    hits = content.get("hits") if isinstance(content, dict) else None
    if not isinstance(hits, list):
        return None
    name = _row_name(content, envelope_query)
    kind = content.get("match_kind", "literal")
    if name is None or not isinstance(kind, str):
        return None
    rows: list[dict[str, Any]] = []
    try:
        for hit in hits:
            tokens = hit.get("token_hits")
            for index, text in enumerate(hit["lines"]):
                number, _, signature = text.partition(": ")
                rows.append(_bodygrep_match_row(
                    hit["file"], name, kind, int(number), signature,
                    None if tokens is None else tokens[index],
                ))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None
    restored: dict[str, Any] = {}
    for key, value in content.items():
        if key == "hits":
            restored["matches"] = rows
        else:
            restored[key] = value
    if "query" not in restored:
        restored["query"] = envelope_query if isinstance(envelope_query, str) else name
    restored.setdefault("target", envelope_target or None)
    return restored


def fits(
    meta: Mapping[str, Any], payload: Any, view: dict[str, Any] | None,
    cap_bytes: int, measure: Callable[[Mapping[str, Any]], int],
) -> bool:
    """Whether the whole reply carrying ``view`` fits ``cap_bytes``.

    Measured with every envelope field the wrapper adds after the fit, so a
    reply this accepts cannot trip the later paging check.
    """
    if view is None or not isinstance(payload, dict):
        return False
    probe: dict[str, Any] = {
        **meta,
        **{key: payload[key] for key in _LATE_ENVELOPE_KEYS if key in payload},
        "truncated": True, "outer_truncated": False, "internal_truncated": True,
        "bytes": 10 ** 9, "content": view, "content_sha256": "0" * 64,
    }
    return measure(probe) <= cap_bytes


def without_constant_fields(
    content: Mapping[str, Any], envelope_query: Any = None, envelope_target: Any = None,
) -> dict[str, Any]:
    """A NEW dict of a ``files_only`` page without its constants (NF-2026-03271).

    Same predicate as ``lean``: ``candidate_files`` goes only while it is a copy of the
    ``matches`` files, ``query_tokens`` and the constant scan counters always, a flag only
    at its expected value.  ``content`` itself is never mutated (the wrapper caches it).
    """
    rows = content.get("matches")
    files = {
        row["file"] for row in rows if isinstance(row, dict) and isinstance(row.get("file"), str)
    } if isinstance(rows, list) else set()
    return {
        key: value for key, value in content.items()
        if not _is_dropped(key, value, files, envelope_query, envelope_target)
        and not (key == "result_state" and value == "complete")
    }
