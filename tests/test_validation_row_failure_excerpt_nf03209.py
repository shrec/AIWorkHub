"""NF-2026-03209: a failed declared row keeps the cause lines read from the FULL output.

``cmake --build`` prints the compiler error and then hundreds of progress lines,
so the stored 4096-character head/tail miss it. The row gets a bounded
``failure_excerpt`` from the one shared reader (``cause_excerpt``); the packet,
first-failure, review-packet and worker-receipt readers show it; no verdict,
failure class or signature reads it.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from aiworkhub import (
    completion_inbox,
    host_validation_stage as hvs,
    mcp_summary_folds,
    validation_failed_packet as vfp,
    validation_failure_markers as vfm,
    validation_runner,
    worker_ai_tools_mcp as wat,
    worker_workspace as ww,
)

_CLANG = "a.cpp(167,33): error: no member named 'parse' in 'Config'"
_PROGRESS = "".join(
    f"[{i}/680] Building CXX object src/CMakeFiles/lib.dir/file{i}.cpp.o\n" for i in range(363, 680)
)
_EARLY = "".join(
    f"[{i}/680] Building CXX object src/CMakeFiles/lib.dir/file{i}.cpp.o\n" for i in range(1, 200)
)
_NINJA_OUT = (
    _EARLY
    + f"FAILED: src/a.cpp.o\n{_CLANG}\n"
    + _PROGRESS
    + "ninja: build stopped: subcommand failed.\n"
)
_CMAKE_ARGV = ["cmake", "--build", "build"]


def _failed_row(stdout: str, stderr: str = "") -> dict[str, Any]:
    return {
        "command": "cmake --build build",
        "returncode": 1,
        "stdout_head": stdout[:4096],
        "stdout_tail": stdout[-4096:],
        "stdout_truncated": len(stdout) > 8192,
        "stderr_head": stderr[:4096],
        "stderr_tail": stderr[-4096:],
        "stderr_truncated": len(stderr) > 8192,
    }


def _excerpt_of(text: str) -> str:
    return vfm.cause_excerpt(text.splitlines())


def _attach(row: dict[str, Any], argv: list[str], stdout: str, stderr: str) -> None:
    """The run_validations call: the row helper's fields merged into the row."""
    row.update(vfm.row_failure_excerpt(ww._is_pytest_validation_command(argv), stdout, stderr))


def test_cause_outside_both_windows_is_kept_and_leads_the_packet_tail():
    assert len(_NINJA_OUT) > 8192 + 400
    row = _failed_row(_NINJA_OUT)
    assert _CLANG not in row["stdout_head"] and _CLANG not in row["stdout_tail"]
    _attach(row, _CMAKE_ARGV, _NINJA_OUT, "")
    assert _CLANG in row["failure_excerpt"].splitlines()
    assert vfp._failing_row(row, 0, [])["tail"].startswith(_CLANG)


def test_excerpt_is_empty_without_a_cause_so_no_field_is_set():
    row = _failed_row("[1/2] Building\nninja: build stopped\n")
    _attach(row, _CMAKE_ARGV, "[1/2] Building\n", "")
    assert "failure_excerpt" not in row


def test_pytest_row_gets_no_excerpt():
    row = _failed_row(_NINJA_OUT)
    _attach(row, ["python", "-m", "pytest", "-q"], _NINJA_OUT, "")
    assert "failure_excerpt" not in row


def test_stderr_is_read_after_stdout():
    row = _failed_row("progress\n", _CLANG + "\n")
    _attach(row, _CMAKE_ARGV, "progress\n", _CLANG + "\n")
    assert row["failure_excerpt"] == _CLANG


def test_catch2_block_with_following_lines_is_kept():
    text = (
        "[3/9] Building\n"
        "tests/x.cpp(84): FAILED:\n"
        "  CHECK( parse(a) == 3 )\n"
        "with expansion:\n"
        "  2 == 3\n"
        "\n"
        "unrelated line after the block\n"
    ) + _PROGRESS
    lines = _excerpt_of(text).splitlines()
    assert lines == [
        "tests/x.cpp(84): FAILED:",
        "CHECK( parse(a) == 3 )",
        "with expansion:",
        "2 == 3",
    ]


def test_catch2_block_is_limited_to_ten_following_lines():
    text = "tests/x.cpp:5: FAILED:\n" + "".join(f"  detail {i}\n" for i in range(30))
    lines = _excerpt_of(text).splitlines()
    assert lines[0] == "tests/x.cpp:5: FAILED:"
    assert lines[1:] == [f"detail {i}" for i in range(10)]


def test_gtest_and_ctest_headers_outside_the_windows_are_kept():
    text = (
        "[  FAILED  ] Suite.Case (3 ms)\n"
        "  more about it\n"
        "\n"
        "      Start  2: other\n"
        "2/3 Test  #2: other ...***Failed    0.01 sec\n"
        "ctest follow-up line that is not a cause\n"
    ) + _PROGRESS
    lines = _excerpt_of(text).splitlines()
    assert "[  FAILED  ] Suite.Case (3 ms)" in lines
    assert "more about it" in lines
    assert "2/3 Test  #2: other ...***Failed    0.01 sec" in lines
    assert "ctest follow-up line that is not a cause" not in lines
    row = _failed_row(text)
    _attach(row, ["ctest", "--output-on-failure"], text, "")
    assert "***Failed" in row["failure_excerpt"]


def test_summary_header_of_gtest_and_bare_assertion_error_are_not_cases():
    assert _excerpt_of("[  FAILED  ] 2 tests, listed below:\nplain AssertionError text\n") == ""


def test_total_and_line_bounds():
    text = "".join(f"error {i}: {'x' * 1000}\n" for i in range(100))
    excerpt = _excerpt_of(text)
    lines = excerpt.splitlines()
    assert 0 < len(excerpt) <= vfm.MAX_EXCERPT_CHARS == 6000
    assert all(len(line) <= vfm.MAX_EXCERPT_LINE_CHARS == 300 for line in lines)


def test_host_stage_and_shared_function_agree(tmp_path: Path):
    text = _NINJA_OUT + "E   assert 0\ntests/x.cpp(84): FAILED:\n  CHECK( a )\n"
    out = tmp_path / "out.log"
    out.write_bytes(text.encode("utf-8"))
    err = tmp_path / "missing.log"
    assert hvs.failure_excerpt(out, err) == _excerpt_of(text)
    assert hvs.MAX_FAILURE_EXCERPT_CHARS == vfm.MAX_EXCERPT_CHARS
    assert hvs.MAX_FAILURE_EXCERPT_LINE_CHARS == vfm.MAX_EXCERPT_LINE_CHARS


def test_first_failure_prefers_the_excerpt_and_is_unchanged_without_it():
    row = _failed_row(_NINJA_OUT)
    before = mcp_summary_folds._pick_tail(copy.deepcopy(row))
    row["failure_excerpt"] = _CLANG
    tail, label = mcp_summary_folds._pick_tail(row)
    assert (tail, label) == (_CLANG, "failure_excerpt")
    long_row = dict(row, failure_excerpt="e" * 5000)
    assert len(mcp_summary_folds._pick_tail(long_row)[0].encode()) <= mcp_summary_folds.FIRST_FAILURE_TAIL_BYTES
    assert before[1] in ("stdout", "stderr", None)
    assert mcp_summary_folds._pick_tail({"stdout_tail": "x\n", "failure_excerpt": "  "}) == ("x", "stdout")


def test_review_packet_row_carries_the_excerpt_only_when_present():
    row = _failed_row(_NINJA_OUT)
    plain = completion_inbox._packet_validation_rows({"validation": [row]})[0]
    assert "failure_excerpt" not in plain
    with_excerpt = completion_inbox._packet_validation_rows(
        {"validation": [dict(row, failure_excerpt=_CLANG)]}
    )[0]
    assert with_excerpt["failure_excerpt"] == _CLANG
    assert {k: v for k, v in with_excerpt.items() if k != "failure_excerpt"} == plain


def test_worker_receipt_direct_path_carries_a_capped_excerpt():
    receipt = {"returncode": 1, "timed_out": False, "argv": _CMAKE_ARGV}
    wat._attach_receipt_excerpt(receipt, text=_NINJA_OUT)
    assert receipt["failure_excerpt"].splitlines()[0] == _CLANG
    assert _CLANG in receipt["failure_excerpt"]
    big = {"returncode": 1, "timed_out": False, "argv": _CMAKE_ARGV}
    wat._attach_receipt_excerpt(big, text="".join(f"error: line {i} {'y' * 200}\n" for i in range(100)))
    assert len(big["failure_excerpt"]) <= wat.MAX_VALIDATION_DIAGNOSTIC_TAIL_CHARS


def test_worker_receipt_sandbox_path_copies_the_row_excerpt():
    receipt = {"returncode": 124, "timed_out": True, "argv": _CMAKE_ARGV}
    wat._attach_receipt_excerpt(receipt, row={"failure_excerpt": _CLANG})
    assert receipt["failure_excerpt"] == _CLANG


def test_worker_receipt_green_and_pytest_are_unchanged():
    green = {"returncode": 0, "timed_out": False, "argv": _CMAKE_ARGV}
    wat._attach_receipt_excerpt(green, text=_NINJA_OUT)
    assert green == {"returncode": 0, "timed_out": False, "argv": _CMAKE_ARGV}
    pytest_receipt = {"returncode": 1, "timed_out": False, "argv": ["python", "-m", "pytest"]}
    wat._attach_receipt_excerpt(pytest_receipt, text=_NINJA_OUT)
    assert "failure_excerpt" not in pytest_receipt


def test_excerpt_changes_no_verdict_even_when_it_imitates_an_environment_restriction():
    plain = _failed_row(_NINJA_OUT)
    imitating = dict(
        plain,
        failure_excerpt="PermissionError: Permission denied\nNo module named 'ruff'\nnot found",
    )
    assert validation_runner.classify_validation_results([plain]) == (
        validation_runner.classify_validation_results([imitating])
    )
    assert validation_runner.row_restriction(plain) == validation_runner.row_restriction(imitating)
    assert validation_runner.validation_environment_signature(plain) == (
        validation_runner.validation_environment_signature(imitating)
    )
    assert ww._validation_failure_class(plain) == ww._validation_failure_class(imitating)
    assert ww._validation_failure_receipt(plain) == ww._validation_failure_receipt(imitating)


_PKG = "D:/tree/out/build/default/CMakeFiles/pkgRedirects"
_CMAKE_ERR = (
    "CMake Error: Unable to (re)create the private pkgRedirects directory:\n"
    f"  {_PKG}\n"
    "This may be caused by not having read/write access to the build directory.\n"
    "Try specifying a location with read/write access like:\n"
    "  cmake -B build\n"
    "\n"
    "Preset CMake variables: unrelated\n"
)


def test_a_cause_line_ending_with_a_colon_keeps_the_lines_that_name_the_path():
    lines = _excerpt_of(_CMAKE_ERR).splitlines()
    assert lines[1] == _PKG
    assert lines[-1] == "cmake -B build"  # stops at the empty line


def test_a_refused_build_dir_leads_the_excerpt_with_its_reason():
    refused = {
        "path": "out/build/default",
        "granted": False,
        "reason": "validation_output_dir_not_granted:tracked_files",
    }
    lines = vfm.row_failure_excerpt(False, "", _CMAKE_ERR, refused)["failure_excerpt"].splitlines()
    assert "out/build/default" in lines[0] and "tracked_files" in lines[0]
    assert _PKG in lines
    plain = vfm.row_failure_excerpt(False, "", _CMAKE_ERR)
    assert vfm.row_failure_excerpt(False, "", _CMAKE_ERR, dict(refused, granted=True)) == plain
    assert vfm.row_failure_excerpt(True, "", _CMAKE_ERR, refused) == {}
