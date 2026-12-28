"""NF-2026-02084: the one failure-marker table for validation output.

``mcp_summary_folds.first_failure_from_status`` (which lines of a failing row
to show) and ``validation_auto_rework.build_reason`` (which failing cases to
list) both read this table, so a framework added here reaches both. Pure
functions over already-bounded text: they never run anything and never decide
a verdict.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

# (framework, pattern, names_a_failing_case). A line matching any pattern is a
# failure-marker line; the case-header subset names one failing test/assertion.
FAILURE_MARKERS: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    ("pytest", re.compile(r"^FAILED \S"), True),
    ("pytest", re.compile(r"^_{3,} test"), False),
    ("pytest", re.compile(r"^E {3}"), False),
    ("pytest", re.compile(r"AssertionError"), False),
    ("catch2", re.compile(r"^\S.*(?::\d+:|\(\d+\):) FAILED"), True),
    ("catch2", re.compile(r"FAILED:"), False),
    ("ctest", re.compile(r"\*\*\*Failed"), True),
    ("ctest", re.compile(r"tests failed out of"), False),
    ("gtest", re.compile(r"^\s*\[  FAILED  \] (?!\d+ tests?, listed below)"), True),
    ("generic", re.compile(r"\berror:"), False),
)
CASE_HEADER_MARKERS: tuple[re.Pattern[str], ...] = tuple(
    pattern for _framework, pattern, names_case in FAILURE_MARKERS if names_case
)

FAILURE_CONTEXT_BEFORE = 5
FAILURE_CONTEXT_AFTER = 10
CASE_HEADER_LIMIT = 20
CASE_HEADER_CHARS = 160
# Bounds the scan of one tail; tails are already byte-capped upstream.
MAX_SCAN_LINES = 20_000
# gtest repeats a failed case in its summary without the "(12 ms)" suffix.
_DURATION_SUFFIX = re.compile(r"\s*\(\d+(?:\.\d+)?\s*(?:ms|s|sec)\)\s*$")


def is_failure_marker(line: str) -> bool:
    return any(pattern.search(line) for _framework, pattern, _case in FAILURE_MARKERS)


def failure_excerpt(text: str) -> str | None:
    """The first failure-marker line with a few surrounding lines; ``None`` without one."""
    lines = str(text or "").splitlines()[:MAX_SCAN_LINES]
    for index, line in enumerate(lines):
        if is_failure_marker(line):
            start = max(0, index - FAILURE_CONTEXT_BEFORE)
            return "\n".join(lines[start:index + 1 + FAILURE_CONTEXT_AFTER]).rstrip()
    return None


def failing_case_headers(text: str) -> tuple[list[str], int]:
    """Every distinct failing-case header line in order: first ``CASE_HEADER_LIMIT`` and the omitted count."""
    headers: list[str] = []
    seen: set[str] = set()
    for raw in str(text or "").splitlines()[:MAX_SCAN_LINES]:
        if not any(pattern.search(raw) for pattern in CASE_HEADER_MARKERS):
            continue
        line = raw.strip()
        key = _DURATION_SUFFIX.sub("", line)
        if key in seen:
            continue
        seen.add(key)
        headers.append(line[:CASE_HEADER_CHARS])
    return headers[:CASE_HEADER_LIMIT], max(0, len(headers) - CASE_HEADER_LIMIT)


# NF-2026-03209: the one reader of a failed run's cause lines, shared by the
# host stage (streams the full output files) and the declared-row readers (the
# full in-memory stdout/stderr). Evidence for a reader only: it never decides a
# failure class, a verdict or an environment-blocked outcome.
MAX_EXCERPT_CHARS = 6000
MAX_EXCERPT_LINE_CHARS = 300
EXCERPT_BLOCK_LINES = 10
EXCERPT_PYTEST_LINE = re.compile(r"E\s")
EXCERPT_CAUSE = re.compile(
    r"\b(?:errors?|fatal|denied|refused)\b|\bnot found\b|\bno such file\b|\bdoes not exist\b",
    re.IGNORECASE,
)
# Case headers of the native frameworks only: not the pytest rows (the ``E ``
# lines already carry a pytest cause) and not the bare ``AssertionError`` row.
_EXCERPT_CASE_HEADERS: tuple[tuple[re.Pattern[str], bool], ...] = tuple(
    (pattern, framework in ("catch2", "gtest"))
    for framework, pattern, names_case in FAILURE_MARKERS
    if names_case and framework in ("catch2", "ctest", "gtest")
)


def cause_excerpt(lines: Iterable[str]) -> str:
    """The cause lines of a failed run out of ``lines``, bounded and in output order.

    Kept: pytest ``E `` lines, lines matching :data:`EXCERPT_CAUSE` and the
    case-header line of catch2, ctest and gtest; after a catch2/gtest header, or
    a cause line that ends with ``:`` (CMake puts the path and the message on the
    next lines), also the following non-empty lines up to the first empty line,
    at most :data:`EXCERPT_BLOCK_LINES`. Deduplicated, each line cut to
    :data:`MAX_EXCERPT_LINE_CHARS`; the joined string never exceeds
    :data:`MAX_EXCERPT_CHARS`. Empty when nothing matches.
    """
    kept: list[str] = []
    seen: set[str] = set()
    used = 0
    block = 0
    for raw in lines:
        text = raw.rstrip()
        header = [with_block for pattern, with_block in _EXCERPT_CASE_HEADERS if pattern.search(text)]
        cause = bool(EXCERPT_CAUSE.search(text))
        wanted = bool(header) or cause or bool(EXCERPT_PYTEST_LINE.match(text))
        if True in header or (cause and text.endswith(":")):
            block = EXCERPT_BLOCK_LINES
        elif block:
            if not text.strip():
                block = 0
            else:
                block -= 1
                wanted = True
        if not wanted:
            continue
        line = text.strip()[:MAX_EXCERPT_LINE_CHARS]
        if not line or line in seen:
            continue
        cost = len(line) + (1 if kept else 0)
        if used + cost > MAX_EXCERPT_CHARS:
            break
        seen.add(line)
        kept.append(line)
        used += cost
    return "\n".join(kept)


def row_failure_excerpt(
    is_pytest_command: bool, stdout: str, stderr: str, output_dir: Mapping[str, Any] | None = None
) -> dict[str, str]:
    """The ``failure_excerpt`` field of a failed or timed-out declared row, or ``{}``.

    Reads the FULL in-memory stdout then stderr (the stored head/tail keep only
    4096 characters each). A pytest command has its own digest and gets none.
    ``output_dir`` is the row's ``validation_output_dir`` receipt: a refused build
    dir leads the excerpt with its path and reason, since the tool's own error
    only says it could not write there. Evidence for a reader only: the caller
    sets it after every verdict field.
    """
    if is_pytest_command:
        return {}
    refused = (
        [f"build dir write access refused: {output_dir.get('path')} ({output_dir.get('reason')})"]
        if output_dir and output_dir.get("granted") is False
        else []
    )
    excerpt = cause_excerpt(refused + str(stdout or "").splitlines() + str(stderr or "").splitlines())
    return {"failure_excerpt": excerpt} if excerpt else {}


__all__ = [
    "CASE_HEADER_CHARS",
    "CASE_HEADER_LIMIT",
    "CASE_HEADER_MARKERS",
    "EXCERPT_BLOCK_LINES",
    "EXCERPT_CAUSE",
    "EXCERPT_PYTEST_LINE",
    "FAILURE_CONTEXT_AFTER",
    "FAILURE_CONTEXT_BEFORE",
    "FAILURE_MARKERS",
    "MAX_EXCERPT_CHARS",
    "MAX_EXCERPT_LINE_CHARS",
    "MAX_SCAN_LINES",
    "cause_excerpt",
    "failing_case_headers",
    "failure_excerpt",
    "is_failure_marker",
    "row_failure_excerpt",
]
