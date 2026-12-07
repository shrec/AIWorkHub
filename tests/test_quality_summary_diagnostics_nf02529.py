"""NF-2026-02529: a failed check's cut summary keeps its diagnostic lines.

Compiler, doctest, ctest and pytest output put the line that says what broke in
the middle of the log. The summary must keep those lines, must stay within
``MAX_SUMMARY_CHARS``, and must only claim ``failure lines above`` when it
really kept a failure block.
"""

from __future__ import annotations

import pytest

from aiworkhub.quality_evidence import (
    MAX_SUMMARY_CHARS,
    SUMMARY_TRUNCATION_MARKER,
    _bounded_summary,
)


def _pad(prefix: str, count: int) -> list[str]:
    return [f"{prefix} {i:06d} passing output line" for i in range(count)]


def test_compiler_error_in_the_middle_of_a_20kb_log_is_kept() -> None:
    error = "foo.cpp:12:3: error: x"
    lines = _pad("[ 50%] Building", 400)
    lines[len(lines) // 2] = error
    text = "\n".join(lines) + "\n"
    assert len(text) >= 10_000

    summary = _bounded_summary(text, status="failed")

    assert error in summary.splitlines()
    assert len(summary) <= MAX_SUMMARY_CHARS
    assert SUMMARY_TRUNCATION_MARKER in summary


def test_doctest_log_keeps_all_nine_error_lines() -> None:
    configure = [f"-- CMake configure noise {i:05d} checking for things" for i in range(120)]
    body: list[str] = []
    errors: list[str] = []
    for n in range(9):
        body.extend(_pad(f"[doctest] passing group {n} a", 25))
        body.append(f"TEST CASE:  case_{n}")
        error = f"tests/unit/test_case_{n}.cpp({10 + n}): ERROR: CHECK( a == b ) is NOT correct!"
        errors.append(error)
        body.append(error)
        body.extend(_pad(f"[doctest] passing group {n} b", 5))
    tail = ["[doctest] Status: FAILURE!", "tests/unit failed with exit code 1"]
    text = "\n".join(configure + body + tail) + "\n"
    assert len(text) >= 15_000

    summary = _bounded_summary(text, status="failed")
    kept = summary.splitlines()

    assert len(summary) <= MAX_SUMMARY_CHARS
    for error in errors:
        assert error in kept
    assert "tests/unit failed with exit code 1" in kept
    assert "failure lines above" in summary


@pytest.mark.parametrize(
    "line",
    [
        "tests/test_x.py::test_y FAILED",
        "FAILED tests/test_x.py::test_y - assert 1 == 2",
        "E       assert 1 == 2",
        "Traceback (most recent call last):",
        "  1/3 Test #1: foo ...***Failed    0.01 sec",
        "main.c:3:1: fatal error: nope.h: No such file or directory",
        "a.cpp(4): error C2065: 'x': undeclared identifier",
        "ld: foo.o: undefined reference to `bar'",
        "TEST CASE:  my_case",
    ],
)
def test_each_diagnostic_pattern_is_kept(line: str) -> None:
    lines = _pad("ok", 400)
    lines[200] = line
    text = "\n".join(lines) + "\n"

    summary = _bounded_summary(text, status="failed")

    assert line in summary.splitlines()
    assert len(summary) <= MAX_SUMMARY_CHARS


def test_no_diagnostic_line_keeps_head_and_tail_without_false_claim() -> None:
    lines = _pad("ok", 800)
    text = "\n".join(lines) + "\n"
    assert len(text) > 3 * MAX_SUMMARY_CHARS

    summary = _bounded_summary(text, status="failed")

    assert len(summary) <= MAX_SUMMARY_CHARS
    assert SUMMARY_TRUNCATION_MARKER in summary
    assert "failure lines above" not in summary
    assert "no diagnostic line recognised" in summary
    assert summary.startswith(lines[0])
    assert summary.endswith(lines[-1] + "\n")


def test_marker_lines_beat_context_when_windows_do_not_fit() -> None:
    errors = [f"src/mod_{n}.cpp:{n}:1: error: broken {n}" for n in range(30)]
    lines: list[str] = []
    for error in errors:
        lines.extend(_pad("ctx before", 3))
        lines.append(error)
        lines.extend(_pad("ctx after", 3))
    lines.extend(_pad("ok", 200))
    text = "\n".join(lines) + "\n"

    summary = _bounded_summary(text, status="failed")
    kept = summary.splitlines()

    assert len(summary) <= MAX_SUMMARY_CHARS
    assert errors[0] in kept
    assert errors[1] in kept
    # The first errors are kept before any context window is spent elsewhere.
    kept_errors = [e for e in errors if e in kept]
    assert kept_errors == errors[: len(kept_errors)]
    assert len(kept_errors) >= 10
    assert summary.endswith(lines[-1] + "\n")


def test_failure_block_may_exceed_half_the_room() -> None:
    errors = [f"x.cpp:{n}:1: error: " + ("e" * 120) for n in range(8)]
    text = "\n".join(_pad("ok", 300) + errors + _pad("ok2", 300)) + "\n"

    summary = _bounded_summary(text, status="failed")
    kept = summary.splitlines()

    assert len(summary) <= MAX_SUMMARY_CHARS
    assert all(error in kept for error in errors)
