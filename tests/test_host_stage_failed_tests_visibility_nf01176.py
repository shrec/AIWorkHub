"""NF-2026-01176: a failed host validation stage names its failing tests.

failed_tests is parsed from the FAILURES/ERRORS banners under any ``-r``
flags, an accept refusal carries ``host_stage`` detail, and candidate_tree
reports the stage verdict beside the tree state.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from aiworkhub import host_validation_stage as hvs

REQUEST = "req_0123456789abcdef"
CARD = {"host_commands": [["git", "diff", "--check"]]}
ROOT = Path(__file__).resolve().parents[1]

RS_XDIST_STDOUT = """\
bringing up nodes...
........F.....F.....F.....s.....
=================================== FAILURES ===================================
____________________________________ test_x ____________________________________
[gw0] linux -- Python 3.12.3 /usr/bin/python

    def test_x():
>       assert 0
E       assert 0

tests/test_p.py:11: AssertionError
_________________________________ test_x_two ___________________________________
[gw1] linux -- Python 3.12.3 /usr/bin/python

    def test_x_two():
>       helper()

tests/test_p.py:20:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

    def helper():
>       raise AssertionError
E       AssertionError

src/helpers.py:3: AssertionError
_____________________________ TestK.test_x_three[1-2] ____________________________
[gw2] linux -- Python 3.12.3 /usr/bin/python

tests/test_p.py:31: AssertionError
=========================== short test summary info ============================
SKIPPED [53] tests/test_s.py:4: needs network
3 failed, 350 passed, 53 skipped in 12.34s
"""

EXPECTED_RS = [
    "FAILED tests/test_p.py::test_x",
    "FAILED tests/test_p.py::test_x_two",
    "FAILED tests/test_p.py::TestK::test_x_three[1-2]",
]


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _result(tmp_path: Path, payload: dict | str) -> Path:
    directory = hvs.stage_dir(tmp_path, REQUEST)
    directory.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return _write(directory / hvs.RESULT_FILE, text)


def _tree(tmp_path: Path) -> None:
    directory = hvs.stage_dir(tmp_path, REQUEST)
    directory.mkdir(parents=True, exist_ok=True)
    tree = tmp_path / "tree"
    tree.mkdir(exist_ok=True)
    _write(directory / hvs.TREE_FILE, json.dumps({"state": "ready", "path": str(tree)}))


# ------------------------------------------------------------- failure parsing


def test_rs_xdist_run_names_every_failure_from_the_banners(tmp_path):
    out = _write(tmp_path / "stdout", RS_XDIST_STDOUT)
    assert hvs.failure_summary_lines(out, tmp_path / "missing") == EXPECTED_RS


def test_default_flags_keep_exactly_the_summary_lines(tmp_path):
    out = _write(
        tmp_path / "stdout",
        "=================================== FAILURES ===================================\n"
        "____________________________________ test_a ____________________________________\n"
        "\n"
        "    def test_a():\n"
        ">       assert 0\n"
        "E       assert 0\n"
        "\n"
        "tests/t.py:3: AssertionError\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/t.py::test_a - AssertionError\n"
        "1 failed in 0.01s\n",
    )
    assert hvs.failure_summary_lines(out) == ["FAILED tests/t.py::test_a - AssertionError"]


def test_errors_section_banners_yield_error_entries(tmp_path):
    out = _write(
        tmp_path / "stdout",
        "==================================== ERRORS ====================================\n"
        "_________________________ ERROR at setup of test_y _____________________________\n"
        "\n"
        "tests/conftest.py:9: in boom\n"
        "tests/test_q.py:5: in test_y\n"
        "E   RuntimeError\n"
        "__________________________ ERROR collecting tests/test_r.py ______________________\n"
        "E   ImportError\n"
        "=========================== short test summary info ============================\n"
        "1 error in 0.01s\n",
    )
    assert hvs.failure_summary_lines(out) == [
        "ERROR tests/test_q.py::test_y",
        "ERROR tests/test_r.py",
    ]


def test_banner_without_location_keeps_the_bare_name(tmp_path):
    out = _write(
        tmp_path / "stdout",
        "= FAILURES =\n____ test_nowhere ____\nE   assert 0\n= 1 failed in 0.01s =\n",
    )
    assert hvs.failure_summary_lines(out) == ["FAILED test_nowhere"]


def test_banners_outside_failure_sections_are_ignored(tmp_path):
    out = _write(
        tmp_path / "stdout",
        "= warnings summary =\n____ test_w ____\ntests/test_w.py:1: UserWarning\n= 1 passed =\n",
    )
    assert hvs.failure_summary_lines(out) == []


def test_banner_entries_respect_the_caps(tmp_path):
    long_name = "z" * (hvs.MAX_FAILURE_LINE_CHARS * 2)
    body = "".join(
        f"____ test_{index}{long_name} ____\ntests/test_c.py:{index + 1}: AssertionError\n"
        for index in range(hvs.MAX_FAILURE_LINES * 3)
    )
    out = _write(tmp_path / "stdout", "= FAILURES =\n" + body + "= short test summary info =\n")
    lines = hvs.failure_summary_lines(out)
    assert len(lines) == hvs.MAX_FAILURE_LINES
    assert all(len(line) <= hvs.MAX_FAILURE_LINE_CHARS for line in lines)
    assert lines[0].startswith("FAILED tests/test_c.py::test_0")


def test_same_named_tests_in_two_files_are_both_named(tmp_path):
    out = _write(
        tmp_path / "stdout",
        "= FAILURES =\n"
        "____ test_same ____\ntests/test_one.py:3: AssertionError\n"
        "____ test_same ____\ntests/test_two.py:7: AssertionError\n"
        "= 2 failed in 0.01s =\n",
    )
    assert hvs.failure_summary_lines(out) == [
        "FAILED tests/test_one.py::test_same",
        "FAILED tests/test_two.py::test_same",
    ]


def test_failure_and_teardown_error_of_one_test_are_both_named(tmp_path):
    out = _write(
        tmp_path / "stdout",
        "= FAILURES =\n"
        "____ test_both ____\ntests/test_b.py:3: AssertionError\n"
        "= ERRORS =\n"
        "____ ERROR at teardown of test_both ____\ntests/test_b.py:9: RuntimeError\n"
        "= 1 failed, 1 error in 0.01s =\n",
    )
    assert hvs.failure_summary_lines(out) == [
        "FAILED tests/test_b.py::test_both",
        "ERROR tests/test_b.py::test_both",
    ]


def test_parametrize_id_with_a_slash_keeps_its_file(tmp_path):
    out = _write(
        tmp_path / "stdout",
        "= FAILURES =\n____ test_url[a/b] ____\ntests/test_u.py:4: AssertionError\n= 1 failed in 0.01s =\n",
    )
    assert hvs.failure_summary_lines(out) == ["FAILED tests/test_u.py::test_url[a/b]"]


def test_run_argv_keeps_the_argv_and_parses_banners(tmp_path):
    script = _write(tmp_path / "emit.py", f"import sys\nsys.stdout.write({RS_XDIST_STDOUT!r})\nsys.exit(1)\n")
    argv = [sys.executable, str(script), "-q", "-rs"]
    row = hvs.run_argv(argv, tmp_path)
    assert row["argv"] == argv
    assert row["returncode"] == 1
    assert row["failed_tests"] == EXPECTED_RS


def test_host_command_argv_is_not_given_a_report_flag():
    argv = [sys.executable, "-m", "pytest", "-q", "-rs", "tests/test_p.py"]
    spec = hvs.parse_host_spec({"host_commands": [argv]})
    assert spec is not None
    assert hvs.host_command_argv(spec, argv) == argv
    plain = [sys.executable, "-m", "pytest", "-q", "tests/test_p.py"]
    assert hvs.host_command_argv(hvs.parse_host_spec({"host_commands": [plain]}), plain) == plain


# ------------------------------------------------------------- refusal detail


def test_failed_stage_refusal_carries_host_stage_detail(tmp_path):
    rows = [
        {"argv": ["git", "diff", "--check"], "returncode": 0, "failed_tests": []},
        {
            "argv": ["python", "-m", "pytest"],
            "returncode": 1,
            "failed_tests": [f"FAILED tests/t.py::test_{index}" for index in range(12)],
            "stdout_log": "logs/0.stdout",
            "stderr_log": "logs/0.stderr",
        },
    ]
    _result(
        tmp_path,
        {"request_id": REQUEST, "state": "failed", "failed_step": "host_commands", "host_commands": rows},
    )
    assert hvs.accept_gate(tmp_path, CARD, REQUEST) == "host_validation_stage_failed"
    detail = hvs.refusal_detail(tmp_path, REQUEST)
    assert detail == {
        "state": "failed",
        "failed_step": "host_commands",
        "failed_tests": [f"FAILED tests/t.py::test_{index}" for index in range(8)],
        "returncode": 1,
        "stdout_log": "logs/0.stdout",
        "stderr_log": "logs/0.stderr",
    }
    assert len(detail["failed_tests"]) == hvs.MAX_REFUSAL_FAILED_TESTS == 8


def test_unreadable_and_missing_results_still_refuse(tmp_path):
    assert hvs.refusal_detail(tmp_path, REQUEST) == {"state": "missing"}
    assert hvs.accept_gate(tmp_path, CARD, REQUEST) == "host_validation_stage_missing"
    _result(tmp_path, "{not json")
    assert hvs.refusal_detail(tmp_path, REQUEST)["state"] == "unreadable"
    assert hvs.accept_gate(tmp_path, CARD, REQUEST) == "host_validation_stage_unreadable"
    assert hvs.refusal_detail(tmp_path, "../escape")["state"] == "unreadable"
    _result(tmp_path, {"request_id": "someone_else", "state": "passed"})
    assert hvs.refusal_detail(tmp_path, REQUEST) == {"state": "identity_mismatch"}
    assert hvs.accept_gate(tmp_path, CARD, REQUEST) == "host_validation_stage_identity_mismatch"


@pytest.mark.parametrize("state", ["passed", "failed", "error", "unknown", "running"])
def test_gate_decision_is_unchanged_for_every_state(tmp_path, state):
    _result(tmp_path, {"request_id": REQUEST, "state": state, "host_commands": []})
    expected = "" if state == "passed" else f"host_validation_stage_{state}"
    assert hvs.accept_gate(tmp_path, CARD, REQUEST) == expected
    assert hvs.refusal_detail(tmp_path, REQUEST)["state"] == state


def test_both_accept_call_sites_attach_host_stage():
    source = (ROOT / "src" / "aiworkhub" / "process_launcher_accept_review.py").read_text(
        encoding="utf-8"
    )
    assert source.count('"host_stage": host_validation_stage.refusal_detail(') == 2
    assert source.count("host_validation_stage.accept_step(") == 2


# ------------------------------------------------------------- candidate tree


def test_ready_tree_with_failed_stage_reports_the_verdict(tmp_path):
    _tree(tmp_path)
    _result(tmp_path, {"request_id": REQUEST, "state": "failed", "failed_step": "host_commands"})
    view = hvs.candidate_tree(tmp_path, REQUEST)
    assert view["state"] == "ready" and view["ready"] is True
    assert view["stage_state"] == "failed" and view["stage_passed"] is False


def test_ready_tree_stage_passed_and_missing(tmp_path):
    _tree(tmp_path)
    view = hvs.candidate_tree(tmp_path, REQUEST)
    assert view["ready"] is True
    assert view["stage_state"] == "missing" and view["stage_passed"] is False
    _result(tmp_path, {"request_id": REQUEST, "state": "passed"})
    view = hvs.candidate_tree(tmp_path, REQUEST)
    assert view["stage_state"] == "passed" and view["stage_passed"] is True
    _result(tmp_path, {"request_id": "someone_else", "state": "passed"})
    assert hvs.candidate_tree(tmp_path, REQUEST)["stage_passed"] is False
    _result(tmp_path, "{not json")
    view = hvs.candidate_tree(tmp_path, REQUEST)
    assert view["stage_state"] == "unreadable" and view["stage_passed"] is False
