"""Build bounded Source-Graph-backed scopes for independent reviewers.

The durable :mod:`aiworkhub.scoped_audit` module deliberately contains only
the packet contract.  This adapter is the production bridge: it extracts the
candidate symbols intersecting changed hunks, joins bounded caller/callee and
test evidence from the canonical Source Graph, and renders one immutable
scope per risk-selected reviewer lens.

No model prose is consumed here.  Every row comes from candidate bytes,
terminal validation receipts, the task contract, or the canonical graph.
Missing graph evidence is represented as a known unknown rather than a pass.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NamedTuple, TypeVar, cast

from . import source_graph
from . import source_graph_ast as sgast
from .evidence_levels import EvidenceLevel
from .scoped_audit import (
    BLOCKER_MIN_EVIDENCE_LEVEL,
    MAX_COLLECTION_SIZE,
    ChangedPath,
    EvidenceReference,
    KnownUnknown,
    ReviewLens,
    ScopedAuditPacket,
    TargetSymbol,
    ValidationExpectation,
    packet_fingerprint,
)


MAX_SCOPE_ROWS = MAX_COLLECTION_SIZE
_Row = TypeVar("_Row")
_TRUNCATION_PREFIX = "scope-rows-truncated-"
# Neighbourhood collections ranked nearest-first: their truncation is a sample
# of readable graph rows, not an unread changed hunk (NF-2026-01994).
SAMPLED_SCOPE_COLLECTIONS = frozenset({"caller_edges", "impact_evidence", "test_evidence"})


def is_sampling_unknown(identity: object) -> bool:
    """True only for the truncation record of a nearest-ranked neighbourhood collection."""
    return (
        isinstance(identity, str)
        and identity.startswith(_TRUNCATION_PREFIX)
        and identity[len(_TRUNCATION_PREFIX) :] in SAMPLED_SCOPE_COLLECTIONS
    )


def scope_unknowns_are_sampling_only(scope: Mapping[str, Any]) -> bool:
    """True when a scoped audit's unknowns exist and every one is a sampling record."""
    packet = scope.get("packet")
    rows: list[object] = []
    for holder in (scope, packet if isinstance(packet, Mapping) else {}):
        for key in ("unknowns", "known_unknowns"):
            value = holder.get(key)
            if isinstance(value, list):
                rows.extend(value)
    return bool(rows) and all(
        isinstance(row, Mapping) and is_sampling_unknown(row.get("identity"))
        for row in rows
    )

_LENS_RATIONALE = {
    "correctness": "Verify behavior, invariants, contracts and validation evidence.",
    "security": "Verify trust boundaries, unsafe data flow and authorization invariants.",
    "code_quality": "Verify maintainability, bounded complexity and regression risk.",
}

_SYMBOL_KIND_MAP = {
    "module": "module",
    "file": "module",
    "class": "class",
    "struct": "class",
    "enum": "class",
    "union": "class",
    "function": "function",
    "method": "method",
    "attribute": "attribute",
    "variable": "attribute",
    "constant": "attribute",
    "type_alias": "type_alias",
    "protocol": "protocol",
}


class ReviewScopeBuildError(ValueError):
    """The exact candidate scope could not be represented safely."""


def _stable_id(prefix: str, *parts: object) -> str:
    encoded = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return f"{prefix}-{hashlib.sha256(encoded).hexdigest()[:20]}"


def _strings(values: Iterable[object], *, limit: int = MAX_SCOPE_ROWS) -> tuple[str, ...]:
    rows: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in rows:
            rows.append(text[:1024])
        if len(rows) >= limit:
            break
    return tuple(rows)


def _line_span(row: Mapping[str, Any]) -> tuple[int, int]:
    """Presentation envelope for ChangedPath rows; never used to select symbols."""
    segments = row.get("segments") or []
    starts: list[int] = []
    ends: list[int] = []
    if isinstance(segments, list):
        for segment in segments[:MAX_SCOPE_ROWS]:
            if not isinstance(segment, Mapping):
                continue
            start = segment.get("candidate_start_line") or segment.get(
                "baseline_start_line"
            )
            end = segment.get("candidate_end_line") or segment.get(
                "baseline_end_line"
            )
            if isinstance(start, int) and not isinstance(start, bool) and start > 0:
                starts.append(start)
            if isinstance(end, int) and not isinstance(end, bool) and end > 0:
                ends.append(end)
    if not starts or not ends:
        return 1, 1
    return min(starts), max(max(ends), min(starts))


_Span = tuple[int, int]
# A removed path is deleted in full; no hunk row is needed to say so.
_WHOLE_FILE: tuple[_Span, ...] = ((1, 2**31 - 1),)


class _ChangedSegments(NamedTuple):
    candidate: tuple[_Span, ...]
    baseline: tuple[_Span, ...]
    replaced: tuple[_Span, ...]
    malformed: int


def _line_pair(
    segment: Mapping[str, Any], start_key: str, end_key: str
) -> _Span | None:
    start = segment.get(start_key)
    end = segment.get(end_key)
    for value in (start, end):
        if not isinstance(value, int) or isinstance(value, bool):
            return None
    if start < 1 or end < start:
        return None
    return start, end


def _merge_spans(spans: Iterable[_Span]) -> tuple[_Span, ...]:
    merged: list[_Span] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _changed_segments(row: Mapping[str, Any]) -> _ChangedSegments:
    """Merged changed intervals; deletes and replaces also carry their baseline lines."""
    rows = row.get("segments")
    if not isinstance(rows, list):
        return _ChangedSegments((), (), (), 0)
    candidate: list[_Span] = []
    baseline: list[_Span] = []
    replaced: list[_Span] = []
    malformed = 0
    for segment in rows:
        if not isinstance(segment, Mapping):
            malformed += 1
            continue
        changed = _line_pair(
            segment, "changed_start_line", "changed_end_line"
        ) or _line_pair(segment, "candidate_start_line", "candidate_end_line")
        deleted = _line_pair(segment, "baseline_start_line", "baseline_end_line")
        kind = segment.get("kind")
        is_deletion = kind == "delete" or (kind is None and changed is None)
        span = deleted if is_deletion else changed
        if span is None:
            malformed += 1
        elif is_deletion:
            baseline.append(span)
        else:
            candidate.append(span)
            # An insert's baseline range only marks where it landed; nothing was removed.
            if deleted is not None and kind != "insert":
                replaced.append(deleted)
            elif kind == "replace":
                malformed += 1
    return _ChangedSegments(
        _merge_spans(candidate),
        _merge_spans(baseline),
        _merge_spans(replaced),
        malformed,
    )


def _within(spans: tuple[_Span, ...], line: int) -> bool:
    index = bisect_left(spans, line, key=lambda span: span[1])
    return index < len(spans) and spans[index][0] <= line


def _change_kind(
    path: str,
    digest: str | None,
    graph_files: set[str],
) -> str:
    if digest is None:
        return "removed"
    return "modified" if path in graph_files else "added"


def _command_text(value: object) -> str:
    if isinstance(value, (list, tuple)):
        return " ".join(str(item) for item in value)[:1024]
    if isinstance(value, Mapping):
        return str(value.get("command") or value.get("declared_command") or "")[:1024]
    return str(value or "")[:1024]


MAX_VALIDATION_LAST_LINE_CHARS = 240


def _last_output_line(row: Mapping[str, Any]) -> str:
    """Return the last non-blank line an executed validation printed.

    The finalizer retains a bounded ``stdout_tail``/``stderr_tail`` on every
    validation row; the last line of it is the pytest summary, the traceback
    tail or the linter count -- the one line a reviewer judging test adequacy
    needs and used to re-run the command to obtain (measured: 20 pytest
    re-runs and 85 sandbox probes per 1,024 reviewer runs, 2026-09-08 audit).
    """

    for key in ("stdout_tail", "stderr_tail"):
        text = row.get(key)
        if not isinstance(text, str):
            continue
        for line in reversed(text.splitlines()):
            stripped = line.strip()
            if stripped:
                return stripped[:MAX_VALIDATION_LAST_LINE_CHARS]
    return ""


def _row_value(row: Any, field: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(field, default)
    try:
        return row[field]
    except (KeyError, IndexError, TypeError):
        return getattr(row, field, default)


def _graph_connection(authority_repo: Path) -> sqlite3.Connection | None:
    try:
        db_path = source_graph.resolve_db_path(authority_repo)
        if not db_path.is_file() or db_path.stat().st_size <= 0:
            return None
        return cast(
            sqlite3.Connection,
            source_graph.connect(db_path, read_only=True),
        )
    except (OSError, sqlite3.Error, source_graph.SourceGraphError):
        return None


def _canonical_entities(conn: sqlite3.Connection, path: str) -> list[Any]:
    return list(
        conn.execute(
            "SELECT kind,name,qualname,file_path,line_start,line_end "
            "FROM entities WHERE file_path=? ORDER BY line_start,qualname",
            (path,),
        )
    )


def _owners(
    rows: Iterable[Any], spans: tuple[_Span, ...]
) -> tuple[list[Any], list[_Span]]:
    """Symbol rows intersecting any span, and the spans no symbol row intersects."""
    owners: list[Any] = []
    depth = [0] * (len(spans) + 1)
    for row in rows:
        if str(_row_value(row, "kind", "")) not in _SYMBOL_KIND_MAP:
            continue
        line_start = int(_row_value(row, "line_start", 0))
        line_end = int(_row_value(row, "line_end", 0))
        first = bisect_left(spans, line_start, key=lambda span: span[1])
        last = bisect_right(spans, line_end, key=lambda span: span[0])
        if first < last:
            owners.append(row)
            depth[first] += 1
            depth[last] -= 1
    uncovered: list[_Span] = []
    covering = 0
    for index, span in enumerate(spans):
        covering += depth[index]
        if covering <= 0:
            uncovered.append(span)
    return owners, uncovered


def _edge_line(edge: Any) -> int:
    return max(1, int(edge.line or 1))


def _path_list(paths: Iterable[str]) -> str:
    text = ", ".join(paths)
    return text if len(text) <= 600 else f"{text[:597]}..."


MAX_RANK_SPANS_PER_PATH = 16


def _caller_rank_sql(
    changed_spans: Mapping[str, tuple[_Span, ...]],
) -> tuple[str, list[int | str]]:
    """Bounded ORDER BY key: callers in a changed path first, nearest segment first.

    The key is 0 inside a changed segment, otherwise the line gap to the
    nearest one; callers outside every changed path rank after all of them.
    Past MAX_RANK_SPANS_PER_PATH segments the last kept span is widened to the
    final segment end, so the parameter count stays bounded per path.
    """
    line = "COALESCE(line,1)"
    whens: list[str] = []
    params: list[int | str] = []
    for path, spans in sorted(changed_spans.items()):
        kept = list(spans[:MAX_RANK_SPANS_PER_PATH])
        if len(spans) > len(kept):
            kept[-1] = (kept[-1][0], spans[-1][1])
        gaps = [f"MAX(0,?-{line},{line}-?)" for _ in kept]
        # SQLite's one-argument MIN is the aggregate, so a single span stands alone.
        distance = f"MIN({','.join(gaps)})" if len(gaps) > 1 else (gaps or ["0"])[0]
        whens.append(f"WHEN file_path=? THEN {distance}")
        params.append(path)
        for start, end in kept:
            params.extend((start, end))
    if not whens:
        # A bare integer ORDER BY term is a column index in SQLite; NULL is a no-op key.
        return "NULL", []
    return f"CASE {' '.join(whens)} ELSE {2**31} END", params


def _cap(rows: list[_Row], collection: str, drops: dict[str, int]) -> list[_Row]:
    """Keep MAX_SCOPE_ROWS rows and record how many were dropped."""
    if len(rows) > MAX_SCOPE_ROWS:
        drops[collection] = drops.get(collection, 0) + len(rows) - MAX_SCOPE_ROWS
    return rows[:MAX_SCOPE_ROWS]


def _capped_strings(
    values: Iterable[object], collection: str, drops: dict[str, int]
) -> tuple[str, ...]:
    items = list(values)
    return tuple(_cap(list(_strings(items, limit=len(items))), collection, drops))


def _truncation_unknown(collection: str, dropped: int) -> KnownUnknown:
    identity = f"{_TRUNCATION_PREFIX}{collection}"
    if is_sampling_unknown(identity):
        return KnownUnknown(
            identity=identity,
            question=(
                f"What is in the {dropped} lower-ranked {collection} rows "
                "not sampled here?"
            ),
            why_relevant=(
                f"reason=scope_rows_truncated; sampling=nearest_ranked; "
                f"collection={collection}; dropped={dropped}; "
                f"the packet keeps the {MAX_SCOPE_ROWS} nearest-ranked rows (changed "
                "paths and the rows closest to the changed segments, executed "
                "validation first); the remainder is readable through your Source "
                "Graph tool. This is a sampling record, not an unread changed hunk."
            ),
        )
    return KnownUnknown(
        identity=identity,
        question=f"What is in the {dropped} {collection} rows omitted from this packet?",
        why_relevant=(
            f"reason=scope_rows_truncated; collection={collection}; dropped={dropped}; "
            f"the packet keeps at most {MAX_SCOPE_ROWS} rows per collection, so read "
            "the remaining rows through your Source Graph tool."
        ),
    )


def _finalize_unknowns(
    unknowns: Mapping[str, KnownUnknown], drops: Mapping[str, int]
) -> tuple[KnownUnknown, ...]:
    """Fit the unknowns plus one truncation record per truncated collection."""
    records = {
        collection: _truncation_unknown(collection, dropped)
        for collection, dropped in drops.items()
    }
    rows = list(unknowns.values())
    room = MAX_SCOPE_ROWS - len(records)
    if len(rows) > room:
        keep = max(0, room - 1)
        records["unknowns"] = _truncation_unknown("unknowns", len(rows) - keep)
        rows = rows[:keep]
    return tuple(rows) + tuple(records[name] for name in sorted(records))


def build_scoped_audits(
    *,
    authority_repo: Path,
    candidate_repo: Path,
    task_id: str,
    packet_seed: str,
    created_at: str,
    changed_path_hashes: Mapping[str, str | None],
    source_evidence: Mapping[str, Mapping[str, Any]],
    acceptance: Iterable[object] = (),
    forbidden_changes: Iterable[object] = (),
    required_outputs: Iterable[object] = (),
    validation: Iterable[object] = (),
    terminal_validation: Iterable[object] = (),
    lenses: Iterable[str] = ("correctness", "security", "code_quality"),
    review_scope: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return deterministic scoped-audit payloads for selected lenses.

    Candidate entities/edges are extracted directly from the exact retained
    workspace bytes.  The canonical Source Graph contributes bounded incoming
    callers and related tests.  This avoids mutating either repository while
    still covering newly added symbols that are absent from the canonical
    generation.

    Symbols and edges are selected by intersection with the union of the exact
    changed segments, never with the min-max span enclosing them.  Deleted lines
    and the baseline lines a replace overwrote resolve against canonical baseline
    symbols, so removed or renamed code keeps its callers; a deletion no symbol
    owns, or a graph that is unavailable, becomes a known unknown.
    """

    authority_repo = authority_repo.resolve()
    candidate_repo = candidate_repo.resolve()
    if not changed_path_hashes:
        raise ReviewScopeBuildError("review_scope_changed_paths_missing")
    if set(source_evidence) != set(changed_path_hashes):
        raise ReviewScopeBuildError("review_scope_source_evidence_mismatch")

    conn = _graph_connection(authority_repo)
    try:
        graph_files: set[str] = set()
        if conn is not None:
            changed_names = sorted(changed_path_hashes)
            placeholders = ",".join("?" for _ in changed_names)
            graph_files = {
                str(row[0])
                for row in conn.execute(
                    f"SELECT file_path FROM files WHERE file_path IN ({placeholders})",
                    changed_names,
                )
            }
        changed_paths: list[ChangedPath] = []
        targets: dict[str, TargetSymbol] = {}
        impact: dict[str, EvidenceReference] = {}
        tests: dict[str, EvidenceReference] = {}
        contracts: dict[str, EvidenceReference] = {}
        unknowns: dict[str, KnownUnknown] = {}
        drops: dict[str, int] = {}
        required_output_paths = {str(value) for value in required_outputs}

        target_names: set[str] = set()
        changed_spans: dict[str, tuple[_Span, ...]] = {}
        unresolved_lines: list[str] = []
        unresolved_deletions: list[str] = []
        for path, digest_value in sorted(changed_path_hashes.items()):
            digest = None if digest_value is None else str(digest_value)
            evidence_row = source_evidence[path]
            segments = _changed_segments(evidence_row)
            # NF-2026-00893: a projected path's envelope is its enclosing
            # symbols; symbol selection below still uses the exact segments.
            line_start, line_end = projected_line_span(
                review_scope, path
            ) or _line_span(evidence_row)
            changed_paths.append(
                ChangedPath(
                    path=path,
                    change_kind=_change_kind(path, digest, graph_files),
                    line_start=line_start,
                    line_end=line_end,
                )
            )

            extraction = None
            candidate = candidate_repo / path
            if digest is not None and candidate.is_file() and not candidate.is_symlink():
                extraction = sgast.extract_file(
                    candidate_repo,
                    candidate,
                    build_revision=source_graph.BUILD_REVISION,
                )
                if extraction.source_hash != digest:
                    raise ReviewScopeBuildError(
                        f"review_scope_candidate_hash_mismatch:{path}"
                    )

            entity_rows: list[Any] = []
            edge_rows: list[Any] = []
            if extraction is not None:
                entity_rows = list(extraction.entities)
                edge_rows = list(extraction.edges)
            elif conn is not None:
                entity_rows = _canonical_entities(conn, path)

            deleted_file = digest is None
            candidate_spans = () if deleted_file else segments.candidate
            deleted_spans = _WHOLE_FILE if deleted_file else segments.baseline
            replaced_spans = () if deleted_file else segments.replaced
            changed_spans[path] = _merge_spans(
                (*candidate_spans, *deleted_spans, *replaced_spans)
            )
            baseline_rows: list[Any] = []
            if deleted_file:
                baseline_rows = entity_rows
            elif (deleted_spans or replaced_spans) and conn is not None:
                baseline_rows = _canonical_entities(conn, path)

            selected, uncovered = _owners(entity_rows, candidate_spans)
            deleted, unowned = _owners(baseline_rows, deleted_spans)
            # A replace leaves candidate lines to review, so only a missing graph is unresolved.
            replaced, _ = _owners(baseline_rows, replaced_spans)
            if (unowned and (conn is None or not baseline_rows)) or (
                replaced_spans and conn is None
            ):
                unresolved_deletions.append(path)
            elif unowned:
                targets.setdefault(path, TargetSymbol(path, "module"))
            if not deleted_file and (
                segments.malformed or not (segments.candidate or segments.baseline)
            ):
                unresolved_lines.append(path)
            if entity_rows and (uncovered or not (selected or deleted)):
                selected.append(entity_rows[0])
            selected += deleted + replaced
            for entity in _cap(selected, "target_symbols", drops):
                kind = _SYMBOL_KIND_MAP.get(str(_row_value(entity, "kind", "")))
                if kind is None:
                    continue
                entity_name = str(_row_value(entity, "name", ""))
                qualname = str(_row_value(entity, "qualname", "") or entity_name)
                if not qualname:
                    continue
                targets.setdefault(qualname, TargetSymbol(qualname, kind))
                target_names.add(entity_name or qualname.rsplit(".", 1)[-1])

            scoped_edges = [
                edge
                for edge in edge_rows
                if _within(candidate_spans, _edge_line(edge))
                or (edge.src_qualname in targets and edge.src_qualname != path)
            ]
            for edge in _cap(scoped_edges, "edges", drops):
                edge_line = _edge_line(edge)
                description = (
                    f"Candidate Source Graph {edge.kind}: {edge.src_qualname} -> "
                    f"{edge.dst_qualname or edge.dst_name}; "
                    f"evidence={edge.evidence_label}; confidence={edge.confidence:.3f}"
                )
                identity = _stable_id(
                    "impact", path, edge.kind, edge.src_qualname, edge.dst_name, edge_line
                )
                impact[identity] = EvidenceReference(
                    identity=identity,
                    evidence_kind=(
                        "call_graph" if edge.kind in {"calls", "inherits"} else "data_flow"
                    ),
                    evidence_level=EvidenceLevel.STATIC_EVIDENCE,
                    path=path,
                    line_start=edge_line,
                    line_end=edge_line,
                    description=description[:1024],
                )

            if "test" in path.casefold() or "spec" in path.casefold():
                identity = _stable_id("test", path, line_start, line_end)
                tests[identity] = EvidenceReference(
                    identity=identity,
                    evidence_kind="test_target",
                    evidence_level=EvidenceLevel.STATIC_EVIDENCE,
                    path=path,
                    line_start=line_start,
                    line_end=line_end,
                    description="Changed test target extracted from exact candidate bytes.",
                )

            if path in required_output_paths and digest is not None:
                identity = _stable_id("contract", path, digest)
                contracts[identity] = EvidenceReference(
                    identity=identity,
                    evidence_kind="contract",
                    evidence_level=EvidenceLevel.STATIC_EVIDENCE,
                    path=path,
                    line_start=line_start,
                    line_end=line_end,
                    description=f"Required output is present with candidate sha256={digest}.",
                )

        if unresolved_lines:
            unknowns["changed-lines-unresolved"] = KnownUnknown(
                identity="changed-lines-unresolved",
                question=f"Which lines changed in {_path_list(unresolved_lines)}?",
                why_relevant=(
                    "Hunk evidence was missing or malformed, so the review scope "
                    "could not be narrowed to exact changed segments."
                ),
            )
        if unresolved_deletions:
            unknowns["deleted-symbols-unresolved"] = KnownUnknown(
                identity="deleted-symbols-unresolved",
                question=(
                    "Which symbols owned the deleted or replaced lines of "
                    f"{_path_list(unresolved_deletions)}?"
                ),
                why_relevant=(
                    "No canonical Source Graph symbol covered the removed baseline "
                    "lines, so callers of removed code cannot be enumerated."
                ),
            )

        if not targets:
            first = changed_paths[0]
            targets[first.path] = TargetSymbol(first.path, "module")
            unknowns["symbols-unresolved"] = KnownUnknown(
                identity="symbols-unresolved",
                question="Which semantic symbol owns the changed range?",
                why_relevant="The candidate extractor returned no supported symbol identity.",
            )

        if conn is not None and target_names:
            placeholders = ",".join("?" for _ in sorted(target_names))
            rank_sql, rank_params = _caller_rank_sql(changed_spans)
            rows = conn.execute(
                "SELECT file_path,kind,src_qualname,dst_name,dst_qualname,line,"
                "evidence_label,confidence FROM edges WHERE dst_name IN ("
                + placeholders
                + f") ORDER BY {rank_sql},file_path,line,src_qualname LIMIT ?",
                (*sorted(target_names), *rank_params, MAX_SCOPE_ROWS + 1),
            ).fetchall()
            if len(rows) > MAX_SCOPE_ROWS:
                total_callers = conn.execute(
                    "SELECT COUNT(*) FROM edges WHERE dst_name IN ("
                    + placeholders
                    + ")",
                    sorted(target_names),
                ).fetchone()[0]
                drops["caller_edges"] = drops.get("caller_edges", 0) + (
                    int(total_callers) - MAX_SCOPE_ROWS
                )
                rows = rows[:MAX_SCOPE_ROWS]
            for row in rows:
                path = str(row["file_path"])
                line = max(1, int(row["line"] or 1))
                identity = _stable_id(
                    "caller", path, row["src_qualname"], row["dst_name"], line
                )
                impact[identity] = EvidenceReference(
                    identity=identity,
                    evidence_kind="callers",
                    evidence_level=EvidenceLevel.STATIC_EVIDENCE,
                    path=path,
                    line_start=line,
                    line_end=line,
                    description=(
                        f"Canonical Source Graph caller {row['src_qualname']} -> "
                        f"{row['dst_qualname'] or row['dst_name']}; "
                        f"evidence={row['evidence_label']}; confidence={float(row['confidence']):.3f}"
                    )[:1024],
                )

            stems = {Path(path).stem.casefold() for path in changed_path_hashes}
            test_rows = conn.execute(
                "SELECT file_path,MIN(line_start) AS line_start,MAX(line_end) AS line_end "
                "FROM entities WHERE lower(file_path) LIKE '%test%' "
                "OR lower(file_path) LIKE '%spec%' GROUP BY file_path "
                "ORDER BY file_path LIMIT 256"
            ).fetchall()
            for row in test_rows:
                test_path = str(row["file_path"])
                lowered = test_path.casefold()
                if stems and not any(stem in lowered for stem in stems):
                    continue
                identity = _stable_id("testmap", test_path)
                tests[identity] = EvidenceReference(
                    identity=identity,
                    evidence_kind="test_target",
                    evidence_level=EvidenceLevel.STATIC_EVIDENCE,
                    path=test_path,
                    line_start=max(1, int(row["line_start"] or 1)),
                    line_end=max(1, int(row["line_end"] or row["line_start"] or 1)),
                    description="Canonical Source Graph related-test target.",
                )

        # Executed validation is the strongest test evidence: it ranks before
        # every static test target so the row cap can never drop it.
        executed: dict[str, EvidenceReference] = {}
        terminal_rows = _cap(list(terminal_validation), "terminal_validation", drops)
        for index, row in enumerate(terminal_rows):
            if not isinstance(row, Mapping):
                continue
            command = _command_text(row)
            returncode = row.get("returncode")
            if not command or not isinstance(returncode, int) or isinstance(returncode, bool):
                continue
            changed = changed_paths[index % len(changed_paths)]
            identity = _stable_id("validation", index, command, returncode)
            last_line = _last_output_line(row)
            description = f"Executed validation returned {returncode}: {command}"
            if last_line:
                description += f"; last output line: {last_line}"
            # NF-2026-01161: a failed row that carries its command, exit code
            # and output tail is a recorded measurement, not a bare
            # observation, so it is static evidence that may ground a blocker.
            # A failed row without a tail stays an observation and never
            # claims blocker support, so the lens-level gate still bites.
            if returncode == 0:
                level = EvidenceLevel.TESTED
            elif last_line:
                level = EvidenceLevel.STATIC_EVIDENCE
            else:
                level = EvidenceLevel.OBSERVATION
            executed[identity] = EvidenceReference(
                identity=identity,
                evidence_kind="test_target",
                evidence_level=level,
                path=changed.path,
                line_start=changed.line_start,
                line_end=changed.line_end,
                description=description[:1024],
                supports_blocker=(
                    returncode != 0 and level >= BLOCKER_MIN_EVIDENCE_LEVEL
                ),
            )
        tests = {**executed, **tests}

        if not impact:
            unknowns["impact-unresolved"] = KnownUnknown(
                identity="impact-unresolved",
                question="Are there callers, callees or state consumers outside the changed paths?",
                why_relevant="No bounded impact edge was available from candidate or canonical graph evidence.",
            )
        if not tests:
            unknowns["tests-unresolved"] = KnownUnknown(
                identity="tests-unresolved",
                question="Which tests exercise the changed behavior?",
                why_relevant="No executed validation or Source Graph test target was available.",
            )
        if conn is None:
            unknowns["canonical-graph-unavailable"] = KnownUnknown(
                identity="canonical-graph-unavailable",
                question="What canonical callers and related tests exist outside the candidate paths?",
                why_relevant="The canonical Source Graph database was unavailable for the bounded join.",
            )

        expectations: list[ValidationExpectation] = []
        declared_validation = _cap(list(validation), "validation_expectations", drops)
        for index, declared in enumerate(declared_validation):
            command = _command_text(declared)
            if not command:
                continue
            expectations.append(
                ValidationExpectation(
                    identity=_stable_id("expect", index, command),
                    validation_kind="unit",
                    command=command,
                    expected_outcome="return code 0",
                )
            )
        if not expectations:
            expectations.append(
                ValidationExpectation(
                    identity="expect-candidate-integrity",
                    validation_kind="manual",
                    command="verify packet-bound candidate hashes and scoped evidence",
                    expected_outcome="all changed-path hashes match and every finding is grounded",
                )
            )

        target_rows = tuple(_cap(list(targets.values()), "target_symbols", drops))
        impact_rows = tuple(_cap(list(impact.values()), "impact_evidence", drops))
        test_rows_kept = tuple(_cap(list(tests.values()), "test_evidence", drops))
        contract_rows = tuple(
            _cap(list(contracts.values()), "contract_evidence", drops)
        )
        forbidden_rows = _capped_strings(forbidden_changes, "forbidden_changes", drops)
        invariant_rows = _capped_strings(acceptance, "invariants", drops)
        unknown_rows = _finalize_unknowns(unknowns, drops)

        scoped: dict[str, dict[str, Any]] = {}
        for lens in sorted(dict.fromkeys(str(value) for value in lenses)):
            rationale = _LENS_RATIONALE.get(lens)
            if rationale is None:
                raise ReviewScopeBuildError(f"review_scope_lens_unsupported:{lens}")
            packet = ScopedAuditPacket(
                packet_id=_stable_id("scope", packet_seed, lens),
                task_id=task_id,
                created_at=created_at or "unknown",
                target_symbols=target_rows,
                changed_paths=tuple(changed_paths),
                forbidden_changes=forbidden_rows,
                invariants=invariant_rows,
                impact_evidence=impact_rows,
                test_evidence=test_rows_kept,
                contract_evidence=contract_rows,
                prior_lessons=(),
                review_lens=ReviewLens(
                    lens_kind=lens,
                    rationale=rationale,
                    required_evidence_level=EvidenceLevel.STATIC_EVIDENCE,
                ),
                unknowns=unknown_rows,
                validation_expectations=tuple(expectations),
            )
            scoped[lens] = {
                "schema_id": "aiworkhub.scoped_audit.v1",
                "fingerprint": packet_fingerprint(packet),
                "packet": packet.as_json(),
            }
        return scoped
    finally:
        if conn is not None:
            conn.close()


# ---------------------------------------------------------------------------
# NF-2026-00893: bounded semantic projection of the review scope.
# ---------------------------------------------------------------------------

REVIEW_SCOPE_SCHEMA_ID = "aiworkhub.review_scope.v1"
REVIEW_SCOPE_PROJECTION = "semantic_projection"
REVIEW_SCOPE_FULL_FILE = "full_file"
REVIEW_SCOPE_MODES = (REVIEW_SCOPE_PROJECTION, REVIEW_SCOPE_FULL_FILE)
# Lines of plain context kept on each side of an enclosing symbol.
PROJECTION_CONTEXT_LINES = 3
# A projection showing more than this fraction of a file's lines is a
# whole-file edit in all but name: the path keeps its full-file evidence.
PROJECTION_MAX_FILE_FRACTION = 0.5
MAX_PROJECTION_RANGES = 32
MAX_PROJECTION_IMPACT_ROWS = MAX_SCOPE_ROWS
MAX_REVIEW_SCOPE_REASON_CHARS = 200
_PROJECTION_SYMBOL_KINDS = frozenset({"class", "function", "method", "protocol"})
# Header markers of generated sources, read from the first few lines only.
_GENERATED_MARKERS = ("@generated", "do not edit", "auto-generated", "autogenerated")
_GENERATED_HEADER_LINES = 5


class _ProjectionFallback(Exception):
    """A named reason one path keeps today's whole-file review evidence."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Symbol(NamedTuple):
    start: int
    end: int
    name: str
    qualname: str


class _Removed(NamedTuple):
    position: int  # candidate line the removed baseline lines precede
    baseline: _Span


def _full_file_scope(path: str, reason: str) -> dict[str, Any]:
    return {
        "path": path,
        "review_scope": REVIEW_SCOPE_FULL_FILE,
        "reason": (reason or "unspecified")[:MAX_REVIEW_SCOPE_REASON_CHARS],
    }


def _projection_plan(
    row: Mapping[str, Any], line_count: int
) -> tuple[list[_Span], tuple[_Span, ...], list[_Removed]]:
    """Anchors, added candidate spans and removed baseline blocks of exact segments.

    The segments are today's coordinator-derived candidate-vs-base hunks; the
    projection never invents a range of its own.
    """

    segments = row.get("segments")
    if not isinstance(segments, list) or not segments:
        raise _ProjectionFallback("changed_segments_missing")
    anchors: list[_Span] = []
    added: list[_Span] = []
    removed: list[_Removed] = []
    for segment in segments:
        if not isinstance(segment, Mapping):
            raise _ProjectionFallback("changed_segments_malformed")
        kind = segment.get("kind")
        changed = _line_pair(segment, "changed_start_line", "changed_end_line")
        baseline = _line_pair(segment, "baseline_start_line", "baseline_end_line")
        if kind not in ("replace", "insert", "delete") or changed is None or baseline is None:
            raise _ProjectionFallback("changed_segments_malformed")
        if kind == "delete":
            if changed[0] > line_count + 1:
                raise _ProjectionFallback("changed_segments_malformed")
            anchor = min(changed[0], line_count)
            anchors.append((anchor, anchor))
            removed.append(_Removed(changed[0], baseline))
            continue
        if changed[1] > line_count:
            raise _ProjectionFallback("changed_segments_malformed")
        anchors.append(changed)
        added.append(changed)
        if kind == "replace":
            removed.append(_Removed(changed[0], baseline))
    return anchors, _merge_spans(added), removed


def _projection_symbols(extraction: Any, path: str) -> list[_Symbol]:
    status = str(getattr(extraction, "status", "") or "")
    if status in ("parse_error_fail_closed", "decode_error_fail_closed"):
        raise _ProjectionFallback(f"unparseable_source:{status}")
    if status.endswith("_fail_closed"):
        raise _ProjectionFallback(f"symbol_index_unavailable:{status}"[:120])
    symbols: list[_Symbol] = []
    for entity in getattr(extraction, "entities", ()) or ():
        if _SYMBOL_KIND_MAP.get(str(_row_value(entity, "kind", ""))) not in _PROJECTION_SYMBOL_KINDS:
            continue
        start = _row_value(entity, "line_start", 0)
        end = _row_value(entity, "line_end", 0)
        if not isinstance(start, int) or not isinstance(end, int) or start < 1 or end < start:
            continue
        name = str(_row_value(entity, "name", "") or "")
        qualname = str(_row_value(entity, "qualname", "") or name)
        symbols.append(_Symbol(start, end, name, qualname))
    if not symbols and not path.endswith((".py", ".pyi")):
        # Python is parsed by ast, so a module with no def/class is a known
        # shape; any other language with no symbol rows is an index gap.
        raise _ProjectionFallback("symbol_index_unavailable")
    return symbols


def _innermost(symbols: list[_Symbol], line: int) -> _Symbol | None:
    best: _Symbol | None = None
    for symbol in symbols:
        if symbol.start <= line <= symbol.end and (
            best is None or symbol.end - symbol.start < best.end - best.start
        ):
            best = symbol
    return best


def _with_newline(line: str) -> str:
    return line if line.endswith("\n") else line + "\n"


def _render_projection(
    path: str,
    windows: tuple[_Span, ...],
    owners: Mapping[str, _Symbol],
    candidate_lines: list[str],
    baseline_lines: list[str],
    added: tuple[_Span, ...],
    removed: list[_Removed],
) -> str:
    """Unified-diff-shaped excerpt of the projected windows of the candidate.

    ``+`` marks a changed candidate line, ``-`` a removed baseline line placed
    before the candidate line it preceded, `` `` an unchanged line inside the
    enclosing symbol or its context.  Every changed and removed line is shown.
    """

    removed_at: dict[int, list[_Removed]] = {}
    for block in removed:
        if block.baseline[1] > len(baseline_lines):
            raise _ProjectionFallback("baseline_segment_out_of_range")
        removed_at.setdefault(block.position, []).append(block)
    line_count = len(candidate_lines)
    rendered_blocks = 0
    header_path = json.dumps(path, ensure_ascii=True)
    chunks: list[str] = []

    def removed_lines(position: int) -> list[str]:
        nonlocal rendered_blocks
        lines: list[str] = []
        for block in removed_at.get(position, ()):
            rendered_blocks += 1
            lines.extend(
                "-" + _with_newline(text)
                for text in baseline_lines[block.baseline[0] - 1 : block.baseline[1]]
            )
        return lines

    for start, end in windows:
        labels = sorted(
            symbol.qualname
            for symbol in owners.values()
            if start <= symbol.start and symbol.end <= end
        )
        body: list[str] = [
            f"@@ path:{header_path} candidate:{start}-{end} projection "
            f"symbols:{json.dumps(labels, ensure_ascii=True)} @@\n"
        ]
        for line_number in range(start, end + 1):
            body.extend(removed_lines(line_number))
            marker = "+" if _within(added, line_number) else " "
            body.append(marker + _with_newline(candidate_lines[line_number - 1]))
        if end == line_count:
            body.extend(removed_lines(line_count + 1))
        chunks.append("".join(body))
    if rendered_blocks != len(removed):
        raise _ProjectionFallback("projection_incomplete")
    return "".join(chunks)


def _impacted_rows(
    graph: Any, path: str, names: list[str]
) -> tuple[str, list[dict[str, Any]]]:
    """Directly impacted callers/tests of the enclosing symbols, or a named fallback."""

    if not names:
        return "no_enclosing_symbol", []
    conn = graph()
    if conn is None:
        return "graph_unavailable", []
    placeholders = ",".join("?" for _ in names)
    try:
        rows = conn.execute(
            "SELECT file_path,src_qualname,line FROM edges WHERE dst_name IN ("
            + placeholders
            + ") ORDER BY file_path,line,src_qualname LIMIT ?",
            (*names, MAX_PROJECTION_IMPACT_ROWS + 1),
        ).fetchall()
    except sqlite3.Error as exc:
        raise _ProjectionFallback(
            f"impact_lookup_failed:{type(exc).__name__}"
        ) from exc
    if len(rows) > MAX_PROJECTION_IMPACT_ROWS:
        # More callers than the bounded projection can name: which of them a
        # reviewer must read is ambiguous, so the path is reviewed whole.
        raise _ProjectionFallback("impact_lookup_ambiguous")
    impacted: list[dict[str, Any]] = []
    for row in rows:
        caller_path = str(row[0] or "")
        line = row[2]
        lowered = caller_path.casefold()
        impacted.append(
            {
                "path": caller_path[:1024],
                "line": max(1, int(line)) if isinstance(line, int) else 1,
                "symbol": str(row[1] or "")[:512],
                "role": "test" if ("test" in lowered or "spec" in lowered) else "caller",
            }
        )
    return "resolved", impacted


def _project_path(
    *,
    path: str,
    digest: str,
    row: Mapping[str, Any],
    authority_repo: Path,
    candidate_repo: Path,
    graph: Any,
) -> tuple[str, dict[str, Any]]:
    """The projected excerpt and scope record of one joined path, or a fallback."""

    if (
        row.get("omission_reason")
        or row.get("baseline_omission_reason")
        or row.get("truncated")
        or row.get("diff_complete") is not True
        # NF-2026-02595: a drifted path's diff is against its recorded base;
        # re-reading ``authority_repo / path`` would restore the canonical one.
        or row.get("base_drift")
    ):
        raise _ProjectionFallback("source_evidence_incomplete")
    baseline_file = authority_repo / path
    candidate_file = candidate_repo / path
    try:
        if baseline_file.is_symlink() or not baseline_file.is_file():
            raise _ProjectionFallback("new_file")
        if candidate_file.is_symlink() or not candidate_file.is_file():
            raise _ProjectionFallback("candidate_unreadable")
        candidate_bytes = candidate_file.read_bytes()
        baseline_bytes = baseline_file.read_bytes()
    except OSError as exc:
        raise _ProjectionFallback("candidate_unreadable") from exc
    if hashlib.sha256(candidate_bytes).hexdigest() != digest:
        raise _ProjectionFallback("candidate_hash_mismatch")
    try:
        candidate_text = sgast.decode_source_text(candidate_bytes)
        baseline_text = sgast.decode_source_text(baseline_bytes)
    except UnicodeDecodeError as exc:
        raise _ProjectionFallback("source_non_utf8") from exc
    candidate_lines = candidate_text.splitlines(keepends=True)
    baseline_lines = baseline_text.splitlines(keepends=True)
    if not candidate_lines:
        raise _ProjectionFallback("candidate_empty")
    header = "".join(candidate_lines[:_GENERATED_HEADER_LINES]).casefold()
    if any(marker in header for marker in _GENERATED_MARKERS):
        raise _ProjectionFallback("generated_file")
    try:
        extraction = sgast.extract_file_from_bytes(
            candidate_repo,
            candidate_file,
            candidate_bytes,
            build_revision=source_graph.BUILD_REVISION,
        )
    except (OSError, ValueError, RecursionError, MemoryError) as exc:
        raise _ProjectionFallback(f"unparseable_source:{type(exc).__name__}") from exc
    symbols = _projection_symbols(extraction, path)
    line_count = len(candidate_lines)
    anchors, added, removed = _projection_plan(row, line_count)

    owners: dict[str, _Symbol] = {}
    windows: list[_Span] = []
    for start, end in anchors:
        low, high = start, end
        for line in (start, end):
            symbol = _innermost(symbols, line)
            if symbol is not None:
                owners.setdefault(symbol.qualname, symbol)
                low, high = min(low, symbol.start), max(high, symbol.end)
        windows.append(
            (max(1, low - PROJECTION_CONTEXT_LINES), min(line_count, high + PROJECTION_CONTEXT_LINES))
        )
    merged = _merge_spans(windows)
    if len(merged) > MAX_PROJECTION_RANGES:
        raise _ProjectionFallback("projection_ranges_over_cap")
    projected_lines = sum(end - start + 1 for start, end in merged)
    if projected_lines > line_count * PROJECTION_MAX_FILE_FRACTION:
        raise _ProjectionFallback("projection_spans_most_of_file")
    excerpt = _render_projection(
        path, merged, owners, candidate_lines, baseline_lines, added, removed
    )
    impact_state, impacted = _impacted_rows(
        graph, path, sorted({symbol.name for symbol in owners.values() if symbol.name})
    )
    record = {
        "path": path,
        "review_scope": REVIEW_SCOPE_PROJECTION,
        "reason": "receipts_joined",
        "file_lines": line_count,
        "projected_lines": projected_lines,
        "context_lines": PROJECTION_CONTEXT_LINES,
        "ranges": [
            {
                "start_line": start,
                "end_line": end,
                "symbols": sorted(
                    symbol.qualname[:512]
                    for symbol in owners.values()
                    if start <= symbol.start and symbol.end <= end
                ),
            }
            for start, end in merged
        ],
        "impact_state": impact_state,
        "impacted": impacted,
    }
    return excerpt, record


def project_review_scope(
    *,
    authority_repo: Path,
    candidate_repo: Path,
    changed_path_hashes: Mapping[str, str | None],
    source_evidence: Mapping[str, Mapping[str, Any]],
    edit_joins: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Bound each changed path's review evidence to its edited symbols, or keep it whole.

    Returns ``(source_evidence, review_scope)``.  A path whose authenticated
    semantic-edit receipts joined the candidate bytes (``edit_joins``, built by
    ``semantic_edit_evidence.semantic_edit_review_joins``) gets an excerpt of
    its exact changed segments expanded to their innermost enclosing
    function/class (Python via ast, other languages via the Source Graph
    extractor), plus ``PROJECTION_CONTEXT_LINES`` lines either side, and a
    scope record naming the ranges, the symbols and the directly impacted
    callers/tests the canonical graph returns.  ``segments`` and every other
    field of the row are kept unchanged, so scoped audits, delta and
    prior-finding line status are computed exactly as before.

    Every other path FAILS CLOSED to today's row, the very same object, and
    records ``review_scope=full_file`` with a named reason: deleted, new,
    generated or data files, unjoined/mismatched receipts, incomplete
    evidence, unparseable source, a projection spanning most of the file or
    over the evidence budget, and a failed or ambiguous impact lookup.  This
    only bounds what reviewers are shown; nothing here admits or refuses.
    """

    # Local import: quality_reviewer imports this module lazily as well.
    from . import quality_reviewer

    if set(source_evidence) != set(changed_path_hashes):
        raise ReviewScopeBuildError("review_scope_source_evidence_mismatch")
    authority_repo = Path(authority_repo).resolve()
    candidate_repo = Path(candidate_repo).resolve()
    joins = edit_joins if isinstance(edit_joins, Mapping) else {}
    projected: dict[str, dict[str, Any]] = {}
    scope_rows: dict[str, dict[str, Any]] = {}
    total = sum(len(str(row.get("excerpt") or "")) for row in source_evidence.values())
    opened: dict[str, sqlite3.Connection | None] = {}

    def graph() -> sqlite3.Connection | None:
        if "conn" not in opened:
            opened["conn"] = _graph_connection(authority_repo)
        return opened["conn"]

    try:
        for path in sorted(changed_path_hashes):
            row = source_evidence[path]
            projected[path] = row  # type: ignore[assignment]
            digest = changed_path_hashes[path]
            join = joins.get(path)
            try:
                if digest is None:
                    raise _ProjectionFallback("deleted_file")
                if not isinstance(join, Mapping):
                    raise _ProjectionFallback("edit_join_missing")
                if join.get("joined") is not True:
                    raise _ProjectionFallback(str(join.get("reason") or "edit_join_unjoined"))
                if path.endswith(quality_reviewer.DATA_FILE_SUFFIXES):
                    raise _ProjectionFallback("data_file_not_projected")
                excerpt, record = _project_path(
                    path=path,
                    digest=str(digest),
                    row=row,
                    authority_repo=authority_repo,
                    candidate_repo=candidate_repo,
                    graph=graph,
                )
                original = len(str(row.get("excerpt") or ""))
                if (
                    len(excerpt) > quality_reviewer.MAX_SOURCE_EVIDENCE_CHARS
                    or total - original + len(excerpt)
                    > quality_reviewer.MAX_SOURCE_EVIDENCE_TOTAL_CHARS
                ):
                    raise _ProjectionFallback("projection_exceeds_evidence_budget")
            except _ProjectionFallback as fallback:
                scope_rows[path] = _full_file_scope(path, fallback.reason)
                continue
            total += len(excerpt) - original
            projected_row = dict(row)
            projected_row["excerpt"] = excerpt
            projected_row["excerpt_bytes"] = len(excerpt.encode("utf-8"))
            projected_row["truncated"] = False
            projected_row["diff_complete"] = True
            projected[path] = projected_row
            scope_rows[path] = record
    finally:
        conn = opened.get("conn")
        if conn is not None:
            conn.close()
    return projected, {"schema_id": REVIEW_SCOPE_SCHEMA_ID, "paths": scope_rows}


def projected_line_span(
    review_scope: Mapping[str, Any] | None, path: str
) -> tuple[int, int] | None:
    """The projected envelope of one path, or None when it is reviewed whole."""

    paths = review_scope.get("paths") if isinstance(review_scope, Mapping) else None
    row = paths.get(path) if isinstance(paths, Mapping) else None
    if not isinstance(row, Mapping) or row.get("review_scope") != REVIEW_SCOPE_PROJECTION:
        return None
    ranges = [
        item
        for item in (row.get("ranges") or [])
        if isinstance(item, Mapping)
        and isinstance(item.get("start_line"), int)
        and isinstance(item.get("end_line"), int)
    ]
    if not ranges:
        return None
    return (
        min(int(item["start_line"]) for item in ranges),
        max(int(item["end_line"]) for item in ranges),
    )


__all__ = [
    "REVIEW_SCOPE_FULL_FILE",
    "REVIEW_SCOPE_MODES",
    "REVIEW_SCOPE_PROJECTION",
    "REVIEW_SCOPE_SCHEMA_ID",
    "SAMPLED_SCOPE_COLLECTIONS",
    "ReviewScopeBuildError",
    "build_scoped_audits",
    "is_sampling_unknown",
    "project_review_scope",
    "projected_line_span",
    "scope_unknowns_are_sampling_only",
]
