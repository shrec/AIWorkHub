"""NF-2026-03338: skip reasons are printed whatever ``-r`` option the card declares.

pytest's ``-r`` is a store option, so a declared ``-rxX`` on the command line wins
over the lane's ``PYTEST_ADDOPTS=-rs``: the sandbox skips then had no readable
reason and the row was withheld instead of routed to the host.  A withheld
env-skip row must also reach the worker as ``validation_environment``, never as a
spawn failure of an interpreter that had just run.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_validation_env_skip_not_green_nf02307 as lane  # noqa: E402

from aiworkhub import validation_skip_audit as audit  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub import worker_host_env_skip  # noqa: E402

_BASE = ["python", "-m", "pytest", "-q"]


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        (["-rxX"], ["-rxXs"]),
        (["-r", "xX"], ["-r", "xXs"]),
        (["-rN"], ["-rNs"]),
        (["-rs"], ["-rs"]),
        (["-r", "s"], ["-r", "s"]),
        (["-ra"], ["-ra"]),
        (["-rA"], ["-rA"]),
        (["-rfEsxX"], ["-rfEsxX"]),
        ([], []),
        (["--", "-rxX"], ["--", "-rxX"]),
        (["-rxX", "--", "-rN"], ["-rxXs", "--", "-rN"]),
        (["-rfE", "-rxX"], ["-rfE", "-rxXs"]),  # the last declared -r wins in pytest
        (["-rs", "-rxX"], ["-rs", "-rxXs"]),
        (["-rsN"], ["-rsNs"]),  # N resets what came before it
    ],
)
def test_argv_with_skip_report(declared: list[str], expected: list[str]) -> None:
    argv = [*_BASE, *declared, "tests/test_x.py"]
    assert audit.argv_with_skip_report(argv) == [*_BASE, *expected, "tests/test_x.py"]


def test_argv_with_skip_report_never_mutates_its_input() -> None:
    argv = [*_BASE, "-rxX"]
    audit.argv_with_skip_report(argv)
    assert argv == [*_BASE, "-rxX"]


def _lane_with_argv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> tuple[dict, list[dict]]:
    seen: list[list[dict]] = []

    def _recording(reason: str, launched: list[dict]):
        seen.append(launched)
        return _real(reason, launched)

    _real = lane._fake_pytest
    monkeypatch.setattr(lane, "_fake_pytest", _recording)
    row = lane._run_lane(monkeypatch, tmp_path, "inside the sandbox lane", command)
    return row, seen[0]


def test_declared_report_letters_route_the_row_like_the_plain_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plain, _ = _lane_with_argv(monkeypatch, tmp_path / "plain", lane._PYTEST)
    declared = lane._PYTEST.replace("-q", "-q -rxX")
    row, launched = _lane_with_argv(monkeypatch, tmp_path / "declared", declared)
    assert "-rxXs" in launched[0]["argv"] and "-rxX" not in launched[0]["argv"]
    assert [item["reason"] for item in row["env_skipped_tests"]] == [
        "inside the sandbox lane"
    ]
    assert row["command"] == plain["command"].replace("-q", "-q -rxX")  # as declared
    # Same audit outcome as the plain row, so the same routing decision follows.
    assert row["env_skipped_tests"] == plain["env_skipped_tests"]
    assert worker_host_env_skip.routed_fields(row) == worker_host_env_skip.routed_fields(plain)
    assert (audit.ENV_SKIP_ROUTE_WITHHELD_REASON in row) == (
        audit.ENV_SKIP_ROUTE_WITHHELD_REASON in plain
    )


def test_withheld_fields_are_empty_unless_the_row_was_env_skipped() -> None:
    assert worker_host_env_skip.withheld_fields(None) == {}
    assert worker_host_env_skip.withheld_fields({"returncode": 0}) == {}
    assert worker_host_env_skip.withheld_fields({audit.VALIDATION_ENV_SKIPPED: False}) == {}


def _withheld_row() -> dict:
    return {
        "returncode": None,
        "pytest_returncode": 0,
        "failure_class": "validation_environment",
        audit.VALIDATION_ENV_SKIPPED: True,
        "infrastructure": "validation_env_skipped:tests/test_a.py:3 (inside the sandbox)",
        "pytest_outcomes": {"passed": 8, "skipped": 2, "xfailed": 5},
        audit.ENV_SKIP_ROUTE_WITHHELD_REASON: "candidate_not_changed",
        "stdout_tail": "x" * 5000 + "END",
    }


def test_withheld_fields_name_the_outcome_and_bound_the_tail() -> None:
    fields = worker_host_env_skip.withheld_fields(_withheld_row())
    assert fields["failure_class"] == "validation_environment"
    assert fields["reason"].startswith("validation_env_skipped:")
    assert fields["pytest_returncode"] == 0
    assert fields["pytest_outcomes"] == {"passed": 8, "skipped": 2, "xfailed": 5}
    assert fields[audit.ENV_SKIP_ROUTE_WITHHELD_REASON] == "candidate_not_changed"
    assert len(fields["diagnostic_tail"]) == 2000 and fields["diagnostic_tail"].endswith("END")
    assert "spawn_diagnosis" not in fields


def _receipt(tmp_path: Path, row: dict | None) -> dict:
    worktree = tmp_path / "worktree"
    worktree.mkdir(exist_ok=True)
    ctx = w.WorkerToolContext(
        task_id="TASK_NF03338",
        runner="claude_worker",
        topic="task_mcp",
        request_id="req-nf03338",
        repo=worktree,
        authority_repo=tmp_path,
        source_graph_targets=(),
        session_topic="task_mcp",
        audit_ledger_path=None,
        audit_hmac_key_path=None,
        contract_packet_path=tmp_path / "packet.json",
    )
    return w._contained_validation_receipt(
        ctx,
        index=0,
        command="python -m pytest -q -rxX tests/test_a.py",
        command_sha256="0" * 64,
        memo_key=None,  # type: ignore[arg-type]
        row=row,
        failure="no row",
        run_dir=tmp_path,
    )


def test_withheld_row_is_validation_environment_without_spawn_diagnosis(tmp_path: Path) -> None:
    receipt = _receipt(tmp_path, _withheld_row())
    assert receipt["failure_class"] == "validation_environment"
    assert receipt["returncode"] is None and "spawn_diagnosis" not in receipt
    assert receipt["pytest_outcomes"]["skipped"] == 2
    assert receipt["diagnostic_tail"].endswith("END")
    assert receipt["reason"].startswith("validation_env_skipped:")


def test_real_launch_failure_keeps_its_spawn_diagnosis(tmp_path: Path) -> None:
    row = {
        "returncode": None,
        "declared_argv": ["definitely-not-a-tool-nf03338"],
        "launch_error_message": "[WinError 2] The system cannot find the file specified",
    }
    receipt = _receipt(tmp_path, row)
    assert receipt["failure_class"] == "tool_unavailable"
    assert receipt["returncode"] is None and "spawn_diagnosis" in receipt
