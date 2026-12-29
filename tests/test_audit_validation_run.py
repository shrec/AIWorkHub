"""Audit of ``validation_runner`` and ``process_launcher_validation``.

Every ``xfail`` below is a defect proven by the test body: it asserts the CORRECT
behaviour through a function production calls and is strict, so the day the
defect is fixed the test starts failing as XPASS and must be promoted. Beside
each one sits a plain control test with the same setup and a neighbouring input
that already works.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_launcher_validation as plv
from aiworkhub import validation_runner as vr
from aiworkhub.worker_workspace import WorkspaceError

_BASE_OID = "0" * 40
_DENIAL_SCHEMA = "aiworkhub.metadata_broker_denial.v1"


def _pytest_row(node_ids: list[str], *, extra: list[str] | None = None) -> dict[str, Any]:
    """A failed pytest row whose stdout tail is pytest's real closing block."""
    lines = [
        *(extra or []),
        "=========================== short test summary info ============================",
        *(f"FAILED {node} - assert 0" for node in node_ids),
        f"============================== {len(node_ids)} failed in 0.10s ===============================",
    ]
    return {
        "returncode": 1,
        "timed_out": False,
        "stdout_tail": "\n".join(lines),
        "stderr_tail": "",
    }


def _suite_vs_base(candidate_ids: list[str], base_ids: list[str]) -> str:
    """What the suite-against-base gate answers for one candidate/base pair."""
    try:
        plv._record_pytest_suite_vs_base(
            _pytest_row(candidate_ids), _pytest_row(base_ids), _BASE_OID
        )
    except WorkspaceError as exc:
        return str(exc)
    return "no_refusal"


# --------------------------------------------------------------------------- #
# 1. a new failure recorded as pre-existing: node id cut at " - " inside [...]
# --------------------------------------------------------------------------- #


def test_control_suite_vs_base_refuses_a_new_failure_with_a_plain_param_id() -> None:
    outcome = _suite_vs_base(["tests/x.py::test_a[c]"], ["tests/x.py::test_a[b]"])
    assert outcome == "baseline_pytest_new_failures"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT high src/aiworkhub/process_launcher_validation.py:441 "
        "pytest_failed_node_ids cuts a node id at the first ' - ' even inside a "
        "parametrize id, so a NEW failure test_a[a - c] collapses onto the "
        "pre-existing test_a[a - b] and the suite-against-base gate records "
        "baseline_no_new_failures; the candidate is let through green. "
        "Callers: _compare_baseline_row (finalizer), host_validation_stage.py:2128, "
        "validation_base_triage.py:384"
    ),
)
def test_suite_vs_base_refuses_a_new_failure_whose_param_id_holds_a_dash() -> None:
    outcome = _suite_vs_base(["tests/x.py::test_a[a - c]"], ["tests/x.py::test_a[a - b]"])
    assert outcome == "baseline_pytest_new_failures"


# --------------------------------------------------------------------------- #
# 2. a captured ERROR log line counted as a failing node
# --------------------------------------------------------------------------- #

_FAILURES_BLOCK = [
    "=================================== FAILURES ===================================",
    "_________________________________ test_a _________________________________",
    "E   assert 0",
]
_CAPTURED_LOG = [
    "------------------------------ Captured log call -------------------------------",
    "ERROR    app:mod.py:3 boom",
]


def test_control_failed_node_ids_read_a_failure_without_captured_log() -> None:
    row = _pytest_row(["tests/x.py::test_a"], extra=_FAILURES_BLOCK)
    assert plv.pytest_failed_node_ids(row) == frozenset({"tests/x.py::test_a"})


@pytest.mark.xfail(
    strict=True,
    raises=WorkspaceError,
    reason=(
        "AUDIT medium src/aiworkhub/process_launcher_validation.py:440 "
        "pytest_failed_node_ids treats every line starting 'ERROR ' as a failing "
        "node, including pytest's captured-log line 'ERROR    app:mod.py:3 boom'; "
        "the count then differs from the summary and the whole comparison is "
        "refused as baseline_pytest_failures_unparsed, so a card with only a "
        "pre-existing failure stays red. Callers: _compare_baseline_row, "
        "host_validation_stage.py:2128, validation_base_triage.py:384"
    ),
)
def test_failed_node_ids_ignore_a_captured_error_log_line() -> None:
    row = _pytest_row(
        ["tests/x.py::test_a"], extra=[*_FAILURES_BLOCK, *_CAPTURED_LOG]
    )
    assert plv.pytest_failed_node_ids(row) == frozenset({"tests/x.py::test_a"})


# --------------------------------------------------------------------------- #
# 3. the failure digest mangles a parametrize id that holds " - "
# --------------------------------------------------------------------------- #


def _digest_tests(node_id: str) -> list[str]:
    stdout = "\n".join(
        [
            "=========================== short test summary info ============================",
            f"FAILED {node_id} - assert 0",
            "============================== 1 failed in 0.10s ===============================",
        ]
    )
    evidence = vr.pytest_validation_evidence(stdout, 1)
    return [item["test"] for item in evidence["pytest_failure_digest"]["failures"]]


def test_control_failure_digest_keeps_a_plain_param_id() -> None:
    assert _digest_tests("tests/x.py::test_a[b]") == ["tests/x.py::test_a[b]"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/validation_runner.py:1849 "
        "_pytest_short_summary_failures partitions the entry at the first ' - ', "
        "so test_a[a - b] is recorded as the unrunnable id test_a[a and the "
        "rest leaks into the message; the neighbour rerun and the review packet "
        "name a test that does not exist. The NF-2026-01166 repair kept a long "
        "id whole but not one that holds ' - '. Callers: worker_workspace.py:12638, "
        "host_validation_stage.py:4615"
    ),
)
def test_failure_digest_keeps_a_param_id_that_holds_a_dash() -> None:
    assert _digest_tests("tests/x.py::test_a[a - b]") == ["tests/x.py::test_a[a - b]"]


# --------------------------------------------------------------------------- #
# 4. a replay authorised from a substring of the declared command
# --------------------------------------------------------------------------- #


def _eperm_row(command: str) -> dict[str, Any]:
    return {
        "command": command,
        "returncode": 1,
        "metadata_broker_denial_attributed": True,
        "metadata_broker_denials": [
            {
                "schema": _DENIAL_SCHEMA,
                "authenticated": True,
                "terminal": True,
                "reason": "oserror_eperm",
                "syscall_nr": 90,
            }
        ],
    }


def _replay_decision(command: str) -> vr.ValidationReplayDecision:
    return vr.plan_validation_capability_replay(
        [command], [_eperm_row(command)], backend="landlock"
    )


def test_control_a_chmod_denial_is_named_and_not_replayed() -> None:
    decision = _replay_decision("python -m pytest tests/test_chmod_cache.py")
    assert decision.replay is False
    assert decision.profile is not None
    assert decision.profile.capabilities == ("chmod",)
    assert decision.reason.endswith("capabilities=chmod")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/validation_runner.py:206 "
        "derive_validation_capability_profile resolves a path-free EPERM denial "
        "with `'git' in declaration`, a substring test: the word 'digital' in a "
        "chmod test's file name is read as git metadata, the chmod denial is "
        "mislabelled git_metadata and plan_validation_capability_replay "
        "authorises a replay under outer validation authority that the chmod "
        "denial must never get. Caller: process_launcher_validation.py:914 "
        "(run_declared_validations)"
    ),
)
def test_a_chmod_denial_is_not_replayed_because_a_file_name_holds_git() -> None:
    decision = _replay_decision("python -m pytest tests/test_chmod_digital.py")
    assert decision.replay is False


# --------------------------------------------------------------------------- #
# 5. a BOM-prefixed test file is not scanned for the SemLock it needs
# --------------------------------------------------------------------------- #

_POOL_SOURCE = b"import multiprocessing\nLOCK = multiprocessing.Lock()\n"


def _needs_semlock(root: Path, data: bytes) -> bool:
    tests = root / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_pool.py").write_bytes(data)
    return vr.command_needs_multiprocessing_semlock(
        "python -m pytest tests/test_pool.py",
        source_text=lambda relative: vr.read_candidate_source(root, relative),
    )


def test_control_a_plain_utf8_file_is_scanned_for_semlock(tmp_path: Path) -> None:
    assert _needs_semlock(tmp_path, _POOL_SOURCE) is True


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/validation_runner.py:511 read_candidate_source "
        "decodes with 'utf-8', which keeps a leading BOM (Windows PowerShell "
        "writes one); ast.parse then rejects the text, the SemLock need goes "
        "undetected and the row runs where it can only fail as a plain "
        "validation_failed instead of validation_unsupported_in_sandbox. "
        "Callers: worker_workspace.py:7705, process_launcher.py:862"
    ),
)
def test_a_bom_prefixed_file_is_scanned_for_semlock(tmp_path: Path) -> None:
    assert _needs_semlock(tmp_path, b"\xef\xbb\xbf" + _POOL_SOURCE) is True


# --------------------------------------------------------------------------- #
# 6. the prior-lane failure digest drops a row that never started
# --------------------------------------------------------------------------- #


def _launch_failed(command: str) -> dict[str, Any]:
    return {
        "command": command,
        "returncode": None,
        "timed_out": False,
        "launch_error": "PermissionError",
        "execution_boundary": "windows_appcontainer",
    }


def _exit_failed(command: str) -> dict[str, Any]:
    return {
        "command": command,
        "returncode": 1,
        "timed_out": False,
        "execution_boundary": "windows_appcontainer",
    }


def test_control_prior_digest_tells_two_failed_commands_apart() -> None:
    first = plv.prior_lane_failure_digest([_exit_failed("a")], backend="landlock")
    second = plv.prior_lane_failure_digest([_exit_failed("b")], backend="landlock")
    assert first != second


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/process_launcher_validation.py:121 "
        "prior_lane_failure_digest keeps only rows whose returncode is not in "
        "(0, None), but a spawn that never started carries returncode None and "
        "is a failing row (validation_runner._is_failing_row); every "
        "launch-failed lane therefore digests to the same empty payload as a "
        "green one, and the host-lane receipt cannot show which failure it "
        "replaced. Caller: host_lane_request_metadata (retry finalization)"
    ),
)
def test_prior_digest_tells_two_never_started_commands_apart() -> None:
    first = plv.prior_lane_failure_digest([_launch_failed("a")], backend="landlock")
    second = plv.prior_lane_failure_digest([_launch_failed("b")], backend="landlock")
    assert first != second


# --------------------------------------------------------------------------- #
# passing tests for risky branches and counted costs
# --------------------------------------------------------------------------- #


def test_a_never_started_row_is_a_failing_row_and_never_a_pass() -> None:
    rows = vr.skipped_after_timeout_rows(["a", "b"], timed_out_command="t")
    assert all(vr._is_failing_row(row) for row in rows)
    state = vr.classify_validation_results(rows)
    assert state.state == vr.VALIDATION_FAILED
    assert state.blocks_acceptance is True


def test_read_candidate_source_refuses_a_path_outside_the_root(tmp_path: Path) -> None:
    (tmp_path / "inside.py").write_bytes(b"x = 1\n")
    assert vr.read_candidate_source(tmp_path, "inside.py") == "x = 1\n"
    assert vr.read_candidate_source(tmp_path, "../inside.py") is None
    assert vr.read_candidate_source(tmp_path, "sub\\inside.py") is None


def test_pytest_evidence_parses_each_stdout_line_at_most_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counted cost: outcomes and the totals line each walk the whole stdout."""
    calls: list[str] = []
    real = vr._parse_pytest_summary_line

    def counting(line: str) -> dict[str, int] | None:
        calls.append(line)
        return real(line)

    monkeypatch.setattr(vr, "_parse_pytest_summary_line", counting)
    row = _pytest_row(["tests/x.py::test_a"], extra=[f"line {n}" for n in range(200)])
    stdout = str(row["stdout_tail"])
    evidence = vr.pytest_validation_evidence(stdout, 1)
    assert evidence["pytest_outcomes"] == {"failed": 1}
    assert len(calls) <= 2 * len(stdout.splitlines())


def test_one_failed_row_is_scanned_at_most_four_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counted cost: stamp, match, xdist replay and missing-input each rescan it."""
    scans: list[int] = []
    real = vr._signature_scan

    def counting(row: Any) -> Any:
        scans.append(1)
        return real(row)

    monkeypatch.setattr(vr, "_signature_scan", counting)
    row = _pytest_row(["tests/x.py::test_a"])
    plv._stamp_signatures([row])
    vr.match_validation_environment_signature(
        [row], required_outputs=[], required_output_records=[]
    )
    vr.xdist_collection_replay_signature(
        "python -m pytest tests/x.py", row, path_exists=lambda _path: False
    )
    vr.missing_input_signature(row, missing_tracked=lambda _name: False)
    assert len(scans) <= 4
