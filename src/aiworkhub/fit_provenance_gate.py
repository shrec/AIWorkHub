"""Fitted versus held-out data provenance for experiment run JSON files.

NF-2026-03110: an experiment run writes a JSON file that says what every
fitted component read (``fit_provenance``) and what was held out
(``held_out``). A fitted component that read calibration or test data, even
through its context window, makes every held-out number a training number.
This module proves the split or refuses it, and is wired as a built-in check
by ``quality_evidence.run_builtin_static_checks``.

Contract (a top-level object, or a top-level array of such objects, each
checked alone)::

    "fit_provenance": [{"component": "scaler", "source": "data/x.csv",
                        "ranges": [[0, 8000]], "c": 64, "v": 10}],
    "held_out": [{"role": "CALIB", "source": "data/x.csv",
                  "ranges": [[8100, 9000]], "c": 64, "v": 10}, ...]

Every ``fit_provenance`` row is FIT. A range is half-open ``[start, end)`` in
the source's own index units; ``c`` is the context read before a sample and
``v`` the value/label span read after it, so the data a range really touches is
its TOUCH SPAN ``[start - c, end + v)``. Touch spans, never bare ranges, are
compared per normalized ``source``; FIT/CALIB, FIT/TEST and CALIB/TEST must be
disjoint, and spans that only meet end-to-start are disjoint.

Anything that cannot be read is ``unproven``, never ``disjoint``; an overlap
between readable rows wins over ``unproven``. Detection sorts and sweeps the
spans per source (O(n log n)), counts every overlapping pair exactly and
lists at most :data:`MAX_REPORTED_OVERLAPS` of them.

Only stdlib imports at module level: ``quality_evidence`` imports this module,
so its config loader and glob matcher are bound inside the functions that use
them, as ``protected_paths_gate`` does.
"""

from __future__ import annotations

import heapq
import json
import math
import posixpath
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

__all__ = [
    "MAX_REPORTED_OVERLAPS",
    "MAX_REPORTED_UNPROVEN",
    "MAX_RUN_GLOBS",
    "MAX_RUN_JSON_BYTES",
    "REPO_CONFIG_KEY",
    "STATED_VERDICT_KEY",
    "VERDICT_DISJOINT",
    "VERDICT_OVERLAP",
    "VERDICT_UNPROVEN",
    "check_run",
    "evaluate",
    "is_run_document",
    "load_run_globs",
    "summarize",
]

SCHEMA_ID = "aiworkhub.fit_provenance_gate.v1"
REPO_CONFIG_KEY = "run_json_paths"
STATED_VERDICT_KEY = "held_out_verdict"
FIT_KEY = "fit_provenance"
HELD_OUT_KEY = "held_out"

VERDICT_DISJOINT = "disjoint"
VERDICT_OVERLAP = "overlap"
VERDICT_UNPROVEN = "unproven"

ROLE_FIT = "FIT"
ROLE_CALIB = "CALIB"
ROLE_TEST = "TEST"
HELD_OUT_ROLES = (ROLE_CALIB, ROLE_TEST)
# The refused pairs FIT/CALIB, FIT/TEST and CALIB/TEST, keyed by one side.
_REFUSED_OTHER_ROLES: Mapping[str, tuple[str, ...]] = {
    ROLE_FIT: (ROLE_CALIB, ROLE_TEST),
    ROLE_CALIB: (ROLE_FIT, ROLE_TEST),
    ROLE_TEST: (ROLE_FIT, ROLE_CALIB),
}

# bounded_inputs: a run JSON larger than this is unproven, not parsed; the
# bound comfortably holds a run with several hundred thousand ranges.
MAX_RUN_JSON_BYTES = 64 * 1024 * 1024
MAX_RUN_GLOBS = 512
MAX_REPORTED_OVERLAPS = 20
MAX_REPORTED_UNPROVEN = 20
_SUMMARY_SAMPLE = 3
_SCAN_CHUNK_BYTES = 1024 * 1024
_KEY_TOKENS = (b'"' + FIT_KEY.encode() + b'"', b'"' + HELD_OUT_KEY.encode() + b'"')
_TOKEN_OVERLAP = max(len(token) for token in _KEY_TOKENS) - 1

TOUCH_SPAN_RULE = "touch span [start - c, end + v) per source; end-to-start contact is disjoint"


def _number(value: Any) -> int | float | None:
    """A finite JSON number, or ``None`` (booleans are not numbers here)."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _finite(value: int | float) -> bool:
    return not isinstance(value, float) or math.isfinite(value)


def _source(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace("\\", "/")
    if not text:
        return None
    return posixpath.normpath(text)


class _Run:
    """Defects and spans of ONE run object; spans never mix across runs."""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.defects: list[dict[str, str]] = []
        self.spans: dict[str, list[dict[str, Any]]] = {}
        self.span_count = 0

    def defect(self, where: str, reason: str) -> None:
        self.defects.append({"where": self.prefix + where, "reason": reason})

    def add_span(self, source: str, span: dict[str, Any]) -> None:
        self.spans.setdefault(source, []).append(span)
        self.span_count += 1


def _width(run: _Run, row: Mapping[str, Any], name: str, where: str) -> int | float:
    """The row's ``c``/``v``; a defect is recorded and 0 is used as a lower bound.

    A zero lower bound keeps a defective row's bare ranges in the sweep: any
    overlap they show is genuine, so a broken width can never hide one.
    """

    value = row.get(name)
    if value is None or value == "":
        run.defect(where, f"{name}_missing_or_empty")
        return 0
    number = _number(value)
    if number is None:
        run.defect(where, f"{name}_not_a_finite_number")
        return 0
    if number < 0:
        run.defect(where, f"{name}_negative")
        return 0
    return number


def _read_rows(run: _Run, payload: Mapping[str, Any], key: str) -> None:
    rows = payload.get(key)
    if rows is None:
        run.defect(key, f"{key}_missing")
        return
    if not isinstance(rows, list):
        run.defect(key, f"{key}_not_a_list")
        return
    if not rows:
        run.defect(key, f"{key}_empty")
        return
    fit = key == FIT_KEY
    for index, row in enumerate(rows):
        where = f"{key}[{index}]"
        if not isinstance(row, Mapping):
            run.defect(where, "row_not_an_object")
            continue
        side: dict[str, Any] = {"row": run.prefix + where}
        role: str | None
        if fit:
            role = ROLE_FIT
            component = row.get("component")
            if not isinstance(component, str) or not component.strip():
                run.defect(where, "component_missing_or_empty")
            else:
                side["component"] = component.strip()
        else:
            raw_role = row.get("role")
            role = raw_role if isinstance(raw_role, str) and raw_role in HELD_OUT_ROLES else None
            if role is None:
                run.defect(where, "role_not_CALIB_or_TEST")
        side["role"] = role or ""
        source = _source(row.get("source"))
        if source is None:
            run.defect(where, "source_missing_or_empty")
        c = _width(run, row, "c", where)
        v = _width(run, row, "v", where)
        ranges = row.get("ranges")
        if not isinstance(ranges, list) or not ranges:
            run.defect(where, "ranges_missing_or_empty")
            continue
        for r_index, item in enumerate(ranges):
            r_where = f"{where}.ranges[{r_index}]"
            if not isinstance(item, list) or len(item) != 2:
                run.defect(r_where, "range_not_a_[start,end]_pair")
                continue
            start, end = _number(item[0]), _number(item[1])
            if start is None or end is None:
                run.defect(r_where, "range_bound_not_a_finite_number")
                continue
            if start >= end:
                run.defect(r_where, "range_start_not_below_end")
                continue
            if role is None or source is None:
                continue
            try:
                low, high = start - c, end + v
            except (OverflowError, ArithmeticError):
                run.defect(r_where, "touch_span_overflow")
                continue
            if not (_finite(low) and _finite(high)):
                run.defect(r_where, "touch_span_overflow")
                continue
            run.add_span(source, {
                **side,
                "range": [start, end],
                "touch_span": [low, high],
            })


def _sweep(
    run: _Run, overlaps: list[dict[str, Any]], limit: int
) -> int:
    """Count every refused overlapping pair; list pairs while under ``limit``.

    Spans are sorted by touch-span start; one min-heap of ends per role holds
    the spans still open. A new span overlaps exactly the open spans of the
    other refused roles once the ends <= its start are popped, so the count is
    exact in O(n log n) and listing stops at the cap.
    """

    total = 0
    for source in sorted(run.spans):
        spans = sorted(
            run.spans[source],
            key=lambda span: (span["touch_span"][0], span["touch_span"][1]),
        )
        heaps: dict[str, list[tuple[Any, int]]] = {role: [] for role in _REFUSED_OTHER_ROLES}
        for position, span in enumerate(spans):
            low, high = span["touch_span"]
            for other in _REFUSED_OTHER_ROLES[span["role"]]:
                heap = heaps[other]
                while heap and heap[0][0] <= low:
                    heapq.heappop(heap)
                total += len(heap)
                room = limit - len(overlaps)
                for other_high, other_position in heap[:max(room, 0)]:
                    overlaps.append({
                        "source": source,
                        "interval": [low, min(high, other_high)],
                        "sides": [spans[other_position], span],
                    })
            heapq.heappush(heaps[span["role"]], (high, position))
    return total


def _result(
    verdict: str,
    *,
    overlaps: list[dict[str, Any]],
    overlap_count: int,
    unproven: list[dict[str, str]],
    unproven_count: int,
    stated_unproven: bool,
    span_count: int,
) -> dict[str, Any]:
    return {
        "schema_id": SCHEMA_ID,
        "verdict": verdict,
        "overlaps": overlaps,
        "overlap_count": overlap_count,
        "unproven": unproven,
        "unproven_count": unproven_count,
        "stated_unproven": stated_unproven,
        "span_count": span_count,
        "touch_span_rule": TOUCH_SPAN_RULE,
    }


def _unproven_only(where: str, reason: str) -> dict[str, Any]:
    return _result(
        VERDICT_UNPROVEN,
        overlaps=[],
        overlap_count=0,
        unproven=[{"where": where, "reason": reason}],
        unproven_count=1,
        stated_unproven=False,
        span_count=0,
    )


def _check(payload: Any) -> dict[str, Any]:
    if isinstance(payload, list):
        if not payload:
            return _unproven_only("$", "run_array_empty")
        items = [(f"[{index}].", item) for index, item in enumerate(payload)]
    else:
        items = [("", payload)]
    overlaps: list[dict[str, Any]] = []
    unproven: list[dict[str, str]] = []
    overlap_count = unproven_count = span_count = 0
    stated_all = True
    for prefix, item in items:
        run = _Run(prefix)
        if not isinstance(item, Mapping):
            run.defect("$", "run_not_an_object")
        else:
            _read_rows(run, item, FIT_KEY)
            _read_rows(run, item, HELD_OUT_KEY)
        run_overlaps = _sweep(run, overlaps, MAX_REPORTED_OVERLAPS)
        overlap_count += run_overlaps
        span_count += run.span_count
        unproven_count += len(run.defects)
        unproven.extend(run.defects[: max(MAX_REPORTED_UNPROVEN - len(unproven), 0)])
        if run.defects and not run_overlaps:
            stated = isinstance(item, Mapping) and item.get(STATED_VERDICT_KEY) == VERDICT_UNPROVEN
            stated_all = stated_all and stated
    if overlap_count:
        verdict = VERDICT_OVERLAP
    elif unproven_count:
        verdict = VERDICT_UNPROVEN
    else:
        verdict = VERDICT_DISJOINT
    return _result(
        verdict,
        overlaps=overlaps,
        overlap_count=overlap_count,
        unproven=unproven,
        unproven_count=unproven_count,
        # A run may state the truth about unknown provenance, never its way
        # past an overlap: the flag only exists on an unproven verdict.
        stated_unproven=verdict == VERDICT_UNPROVEN and stated_all,
        span_count=span_count,
    )


def check_run(payload: Any) -> dict[str, Any]:
    """Pure verdict for one parsed run JSON; never raises on arbitrary JSON.

    Returns ``{verdict: disjoint|overlap|unproven, overlaps, unproven, ...}``
    with the exact ``overlap_count``/``unproven_count`` beside capped lists.
    """

    try:
        return _check(payload)
    except Exception as exc:  # fail closed with a named cause, never disjoint
        return _unproven_only("$", f"checker_error:{type(exc).__name__}")


def _is_run_object(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    if FIT_KEY in value:
        return True
    held = value.get(HELD_OUT_KEY)
    return isinstance(held, list) and bool(held) and all(isinstance(row, Mapping) for row in held)


def is_run_document(document: Any) -> bool:
    """A run object, or a top-level array carrying at least one run object."""

    if isinstance(document, list):
        return any(_is_run_object(item) for item in document)
    return _is_run_object(document)


def _mentions_run_keys(path: Path) -> bool:
    """Stream ``path`` for a quoted contract key; unreadable counts as yes."""

    tail = b""
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(_SCAN_CHUNK_BYTES):
                window = tail + chunk
                if any(token in window for token in _KEY_TOKENS):
                    return True
                tail = window[-_TOKEN_OVERLAP:]
    except OSError:
        return True
    return False


def _with_path(path: str, result: dict[str, Any]) -> dict[str, Any]:
    return {"path": path, **result}


def _evaluate_path(root: Path, normalized: str, matched: bool) -> dict[str, Any] | None:
    raw = root / normalized
    try:
        resolved = raw.resolve(strict=False)
    except (OSError, RuntimeError):
        return _with_path(normalized, _unproven_only("$file", "path_unresolvable"))
    if resolved != root and root not in resolved.parents:
        return _with_path(normalized, _unproven_only("$file", "path_outside_repository"))
    try:
        info = raw.lstat()
    except FileNotFoundError:
        return None  # a deleted file has no new provenance to check
    except OSError:
        return _with_path(normalized, _unproven_only("$file", "path_unreadable"))
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return _with_path(normalized, _unproven_only("$file", "path_not_a_regular_file"))
    if info.st_size > MAX_RUN_JSON_BYTES:
        if matched or _mentions_run_keys(raw):
            return _with_path(normalized, _unproven_only(
                "$file", f"run_json_over_size_limit:{info.st_size}>{MAX_RUN_JSON_BYTES}"
            ))
        return None
    try:
        data = raw.read_bytes()
    except OSError:
        return _with_path(normalized, _unproven_only("$file", "path_unreadable"))
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        if matched or any(token in data for token in _KEY_TOKENS):
            return _with_path(normalized, _unproven_only("$file", "run_json_invalid"))
        return None
    if not matched and not is_run_document(document):
        return None
    return _with_path(normalized, check_run(document))


def evaluate(
    repo_root: Path | str,
    *,
    changed_paths: Iterable[str],
    run_globs: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """One row per changed run JSON, in path order; ``[]`` when none changed.

    A run JSON is a changed ``*.json`` that :func:`is_run_document`, or any
    changed file matching ``run_globs`` (``!`` negates), which is unproven
    when it carries neither key. Deleted files are ignored; a symlink, a
    non-regular file or a path outside the root is an unproven row.
    """

    from .quality_evidence import path_matches_globs, split_negated_globs

    root = Path(repo_root).resolve()
    positive, negated = split_negated_globs(tuple(run_globs))
    rows: list[dict[str, Any]] = []
    for relative in sorted(dict.fromkeys(str(path) for path in changed_paths)):
        normalized = relative.strip().replace("\\", "/")
        if not normalized:
            continue
        matched = bool(positive) and path_matches_globs(normalized, positive, negated)
        if not matched and not normalized.lower().endswith(".json"):
            continue
        row = _evaluate_path(root, normalized, matched)
        if row is not None:
            rows.append(row)
    return rows


def load_run_globs(policy_root: Path | str) -> tuple[str, ...]:
    """The policy repository's ``run_json_paths`` globs; ``()`` when absent.

    Fails closed like ``protected_paths_gate.load_protected_patterns``: a value
    that is not a bounded list of non-empty repo-relative strings, or that has
    no non-negated pattern, raises ``quality_evidence.MalformedConfigError``.
    """

    from .protected_paths_gate import _normalized
    from .quality_evidence import MalformedConfigError, load_repo_config

    config = load_repo_config(policy_root)
    if REPO_CONFIG_KEY not in config:
        return ()
    declared = config[REPO_CONFIG_KEY]
    if not isinstance(declared, list):
        raise MalformedConfigError(
            f"'{REPO_CONFIG_KEY}' must be a JSON array of non-empty strings,"
            f" got {type(declared).__name__}"
        )
    if len(declared) > MAX_RUN_GLOBS:
        raise MalformedConfigError(
            f"'{REPO_CONFIG_KEY}' declares {len(declared)} entries; limit {MAX_RUN_GLOBS}"
        )
    patterns: list[str] = []
    for index, entry in enumerate(declared):
        if not isinstance(entry, str) or not entry.strip():
            raise MalformedConfigError(f"'{REPO_CONFIG_KEY}'[{index}] must be a non-empty string")
        text = entry.strip()
        negate = text.startswith("!")
        normalized = _normalized(text[1:] if negate else text)
        if normalized is None:
            raise MalformedConfigError(
                f"'{REPO_CONFIG_KEY}'[{index}] is not a repo-relative path: {entry!r}"[:300]
            )
        patterns.append(("!" if negate else "") + normalized)
    if patterns and all(pattern.startswith("!") for pattern in patterns):
        raise MalformedConfigError(
            f"'{REPO_CONFIG_KEY}' needs at least one non-negated pattern"
        )
    return tuple(dict.fromkeys(patterns))


def summarize(row: Mapping[str, Any]) -> str:
    """The gate-row summary: what to fix comes first, details follow as JSON."""

    path = str(row.get("path") or "")
    verdict = row.get("verdict")
    unproven_count = int(row.get("unproven_count") or 0)
    overlap_count = int(row.get("overlap_count") or 0)
    if verdict == VERDICT_OVERLAP:
        head = (
            f"overlap: {overlap_count} fitted/held-out touch-span overlap(s) in {path};"
            " touch spans [start - c, end + v) are compared per source, never the bare"
            " ranges. Fix the rows named in 'overlaps' so FIT, CALIB and TEST touch spans"
            " are disjoint; held_out_verdict cannot waive an overlap."
        )
    elif verdict == VERDICT_UNPROVEN and row.get("stated_unproven"):
        head = (
            f"unproven: {path} states held_out_verdict \"unproven\"; {unproven_count}"
            " provenance defect(s) and no overlap among readable touch spans."
        )
    elif verdict == VERDICT_UNPROVEN:
        head = (
            f"unproven: {unproven_count} provenance defect(s) in {path} leave the"
            " held-out split unproven. Fix the rows named in 'unproven' (component,"
            " source, ranges [start, end) with start < end, finite c >= 0 and v >= 0,"
            " role CALIB or TEST); touch spans [start - c, end + v) are compared. Or state"
            " top-level held_out_verdict \"unproven\"."
        )
    else:
        head = (
            f"disjoint: {int(row.get('span_count') or 0)} FIT/CALIB/TEST touch spans in"
            f" {path} do not overlap."
        )
    detail = {
        "overlap_count": overlap_count,
        "overlaps": list(row.get("overlaps") or [])[:_SUMMARY_SAMPLE],
        "unproven_count": unproven_count,
        "unproven": list(row.get("unproven") or [])[:_SUMMARY_SAMPLE],
    }
    return head + " " + json.dumps(detail, sort_keys=True, default=str)
