"""NF-2026-03071: a failed host row keeps the failing test's name and the cause.

pytest's one-underscore banner (a long, terminal-centred name) is read as a
failure name while the ``_ _ _`` traceback separator is not; a FAILED row
carries a bounded ``failure_excerpt`` read from the full output, for pytest and
non-pytest tools alike; the validation_failed packet and the automatic rework
reason built from such a row keep the cause line inside their byte bounds.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from aiworkhub import (
    host_validation_stage as hvs,
    validation_auto_rework as auto,
    validation_failed_packet as vfp,
)

_REQ = "req-nf03071-0001"
_TASK = "TASK_NF03071"
_CAUSE = 'CMake Error: The source directory "/w/missing" does not exist.'
_CMAKE_ARGV = ["cmake", "-S", "src", "-B", "build"]
_SUMMARY_LINE = "1 failed, 33 passed in 1.00s"

# The cause is printed first, then far more than SECTION_TAIL_CHARS of
# ordinary progress output, so the stored tails no longer hold it.
_CMAKE_SCRIPT = r"""
import sys
sys.stderr.write('CMake Error: The source directory "/w/missing" ' + 'does not exist.\n')
sys.stderr.write(''.join('-- step %d configured\n' % i for i in range(200)))
sys.stdout.write('1 failed, 33 passed in 1.00s\n')
sys.exit(1)
"""

_PYTEST_SCRIPT = r"""
import sys
out = sys.stdout
out.write('=' * 30 + ' FAILURES ' + '=' * 30 + '\n')
out.write('_ test_live_cmake_ninja_something_long _\n\n')
out.write('    def test_live_cmake_ninja_something_long():\n')
out.write('>       assert 0\n')
out.write('E       assert 0\n\n')
out.write('tests/test_live.py:3: AssertionError\n')
out.write(''.join('PASSED tests/test_ok.py::test_%d\n' % i for i in range(100)))
out.write('1 failed, 33 passed in 1.00s\n')
sys.exit(1)
"""


def _run(tmp_path: Path, script: str) -> dict[str, Any]:
    return hvs.run_argv([sys.executable, "-c", script], tmp_path, env=dict(os.environ))


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


# ------------------------------------------------------------- failure banners


def test_one_underscore_banner_is_a_name_and_the_separator_is_not(tmp_path):
    out = _write(
        tmp_path / "stdout",
        b"=================== FAILURES ===================\n"
        b"_ test_live_cmake_ninja_something_long _\n"
        b"\n"
        b"tests/test_live.py:12: in test_live_cmake_ninja_something_long\n"
        b"_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _\n"
        b"src/helpers.py:3: AssertionError\n"
        b"_ test_b __\n"
        b"tests/test_b.py:4: AssertionError\n"
        b"=========== short test summary info ============\n",
    )
    assert hvs.failure_summary_lines(out) == [
        "FAILED tests/test_live.py::test_live_cmake_ninja_something_long",
        "FAILED tests/test_b.py::test_b",
    ]


def test_three_underscore_banner_is_unchanged(tmp_path):
    out = _write(
        tmp_path / "stdout",
        b"= FAILURES =\n____ test_a ____\ntests/test_a.py:3: AssertionError\n= 1 failed =\n",
    )
    assert hvs.failure_summary_lines(out) == ["FAILED tests/test_a.py::test_a"]


def test_a_lone_separator_in_a_failures_section_names_nothing(tmp_path):
    out = _write(tmp_path / "stdout", b"= FAILURES =\n_ _ _ _ _\n_ _\n= 1 failed =\n")
    assert hvs.failure_summary_lines(out) == []


# ------------------------------------------------------------ failure_excerpt


def test_failed_cmake_row_carries_the_cause_line(tmp_path):
    row = _run(tmp_path, _CMAKE_SCRIPT)
    assert row["returncode"] == 1
    excerpt = row["failure_excerpt"]
    assert excerpt == _CAUSE
    assert len(excerpt) <= hvs.MAX_FAILURE_EXCERPT_CHARS
    summary = hvs._row_summary(row)
    assert summary["failure_excerpt"] == _CAUSE
    # The stored tails lost the cause: only the excerpt still names it.
    assert _CAUSE not in summary["stderr_tail"] and _CAUSE not in summary["output_tail"]
    assert row["stderr_tail"].index(_CAUSE) < len(row["stderr_tail"]) - hvs.SECTION_TAIL_CHARS


def test_failed_pytest_row_names_the_long_test_and_keeps_its_e_line(tmp_path):
    row = _run(tmp_path, _PYTEST_SCRIPT)
    assert row["returncode"] == 1
    assert row["failed_tests"] == ["FAILED tests/test_live.py::test_live_cmake_ninja_something_long"]
    assert row["failure_excerpt"] == "E       assert 0"


def test_passed_row_has_no_failure_excerpt(tmp_path):
    row = _run(tmp_path, "print('error: none; fatal: none; does not exist: none')")
    assert row["returncode"] == 0
    assert "failure_excerpt" not in row
    assert "failure_excerpt" not in hvs._row_summary(row)


def test_failed_row_without_a_matching_line_has_no_failure_excerpt(tmp_path):
    row = _run(tmp_path, "import sys\nprint('boom')\nsys.exit(2)")
    assert row["returncode"] == 2
    assert "failure_excerpt" not in row
    assert "failure_excerpt" not in hvs._row_summary(row)


def test_excerpt_is_read_in_bounded_lines_and_output_order(tmp_path):
    out = _write(
        tmp_path / "stdout",
        b"x" * (3 * 1024 * 1024)
        + b"\nfatal: unable to access the remote\n"
        + b"E   assert 1 == 2\n"
        + b"fatal: unable to access the remote\n",
    )
    err = _write(tmp_path / "stderr", b"ls: cannot open 'a': No such file or directory\n")
    assert hvs.failure_excerpt(out, err, tmp_path / "missing") == (
        "fatal: unable to access the remote\n"
        "E   assert 1 == 2\n"
        "ls: cannot open 'a': No such file or directory"
    )


def test_excerpt_lines_and_total_are_capped(tmp_path):
    body = "".join(f"error number {index} " + "z" * 400 + "\n" for index in range(100))
    out = _write(tmp_path / "stdout", ("error " + "y" * 200_000 + "\n" + body).encode("utf-8"))
    excerpt = hvs.failure_excerpt(out)
    lines = excerpt.split("\n")
    assert len(excerpt) <= hvs.MAX_FAILURE_EXCERPT_CHARS
    assert all(len(line) <= hvs.MAX_FAILURE_EXCERPT_LINE_CHARS for line in lines)
    assert lines[0].startswith("error yyy") and lines[1].startswith("error number 0 ")


def test_word_fragments_are_not_causes(tmp_path):
    out = _write(
        tmp_path / "stdout",
        b"tests/test_error_handling.py::test_errors_x PASSED\ng++ -Werror -c a.cpp\nAssertionError\n",
    )
    assert hvs.failure_excerpt(out) == ""


# ------------------------------------------------- packet and rework delivery


def _host_result(tmp_path: Path) -> dict[str, Any]:
    summary = hvs._row_summary(_run(tmp_path, _CMAKE_SCRIPT))
    summary["declared_argv"] = list(_CMAKE_ARGV)
    return {"request_id": _REQ, "state": "failed", "host_commands": [summary]}


def _evidence(tmp_path: Path, red_rows: int) -> dict[str, Any]:
    rows: list[dict[str, Any]] = [{"declared_command": "ruff check", "returncode": 0, "stdout_tail": "ok"}]
    rows.extend(
        {"declared_command": f"python -m pytest -q tests/t{index}.py", "returncode": 1,
         "stdout_tail": "y" * 2000 + "\n1 failed\n", "stderr_tail": ""}
        for index in range(red_rows)
    )
    return {"validation": rows, vfp.HOST_STAGE_EVIDENCE_KEY: _host_result(tmp_path)}


def test_packet_tail_leads_with_the_cause_then_the_stream_tail(tmp_path):
    packet = vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=_evidence(tmp_path, 0), roles=None)
    (entry,) = packet["failing"]
    assert entry["command"] == " ".join(_CMAKE_ARGV)
    assert entry["tail"].startswith(_CAUSE + vfp.TAIL_CAUSE_MARK)
    assert entry["tail"].rstrip().endswith(_SUMMARY_LINE)
    assert len(entry["tail"].encode("utf-8")) <= vfp._TAIL_MAX_BYTES
    assert vfp._packet_bytes(packet) <= vfp.MAX_PACKET_BYTES
    assert _CAUSE in auto.build_reason(packet, "0" * 64, 1)


def test_the_cause_survives_the_packet_bound_and_reaches_the_rework_reason(tmp_path):
    packet = vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=_evidence(tmp_path, 3), roles=None)
    assert packet["truncated"] is True
    assert vfp._packet_bytes(packet) <= vfp.MAX_PACKET_BYTES
    host = packet["failing"][-1]
    assert host["source"] == vfp.HOST_STAGE_SOURCE
    assert host["tail"].startswith(_CAUSE)
    reason = auto.build_reason(packet, "0" * 64, 1)
    assert _CAUSE in reason
    assert len(reason.encode("utf-8")) <= auto.REASON_MAX_BYTES


def test_cut_tail_keeps_the_head_and_shrinks_the_stream_first():
    tail = _CAUSE + vfp.TAIL_CAUSE_MARK + "s" * 3000 + "END"
    cut = vfp.cut_tail(tail, 256)
    assert len(cut.encode("utf-8")) <= 256
    assert cut.startswith(_CAUSE + vfp.TAIL_CAUSE_MARK) and cut.endswith("END")


def test_a_tail_without_an_excerpt_is_cut_exactly_as_before():
    plain = "abc\n" * 1000
    for limit in (256, 1024, 5000):
        assert vfp.cut_tail(plain, limit) == vfp._last_bytes(plain, limit)


_LONG_CAUSE = (
    'CMake Error: The source directory "D:/Src/AIWorkHub/.aiworkhub/runtime/worktrees/'
    + "9" * 32
    + '/worktree/native/build/cmake_project_root_with_a_long_name" does not exist.'
)


def test_a_long_cause_line_survives_the_smallest_cut_whole(tmp_path):
    host_row = {
        "argv": list(_CMAKE_ARGV),
        "declared_argv": list(_CMAKE_ARGV),
        "returncode": 1,
        "timed_out": False,
        "stdout_tail": _SUMMARY_LINE + "\n",
        "stderr_tail": "-- step configured\n" * 60,
        "failure_excerpt": _LONG_CAUSE + "\nE   assert 0",
    }
    evidence = _evidence(tmp_path, 6)
    evidence[vfp.HOST_STAGE_EVIDENCE_KEY] = {"request_id": _REQ, "state": "failed", "host_commands": [host_row]}
    packet = vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)
    assert vfp._packet_bytes(packet) <= vfp.MAX_PACKET_BYTES
    assert len(packet["failing"]) == 7
    host = packet["failing"][-1]
    assert len(host["tail"].encode("utf-8")) <= vfp._TAIL_MIN_BYTES
    assert host["tail"].startswith(_LONG_CAUSE)
    reason = auto.build_reason(packet, "0" * 64, 1)
    assert _LONG_CAUSE in reason
    assert len(reason.encode("utf-8")) <= auto.REASON_MAX_BYTES
