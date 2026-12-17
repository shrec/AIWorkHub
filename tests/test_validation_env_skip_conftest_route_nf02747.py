"""NF-2026-02747: a candidate-changed conftest on an env-skip path routes to the host stage.

A card whose product is a ``tests/conftest.py`` fix validated a git-touching
test; pytest exited 0 with NF-2026-01044 AppContainer git-cwd skips, and the
audit withheld the row as ``conftest_changed:tests/conftest.py`` on every lane
replay, so the card could never pass.  That obstacle now routes exactly like a
candidate-authored skipping file (NF-2026-02374): green row, ``known_unknown``,
``host_stage_command``, the candidate-authored marker and the changed conftest
listed.  The accept-time host stage fails closed when a routed file still
skips (or did not run) on the host.  ``rootdir_file_changed``,
``report_truncated`` and ``unparseable_location`` still withhold.
"""

from __future__ import annotations

from typing import Any

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import validation_runner, validation_skip_audit as audit

CONFTEST = "tests/conftest.py"
SKIP_FILE = "tests/test_retention_recovery_truth.py"
REASON = "AppContainer lane: git cannot use the worktree as cwd (NF-2026-01044)"
LANE_OUTPUT = f"""\
.....s
=========================== short test summary info ===========================
SKIPPED [1] {SKIP_FILE}:57: {REASON}
5 passed, 1 skipped in 2.40s
"""
COMMAND = f"python -m pytest -q -n 0 -p no:cacheprovider {SKIP_FILE}"
WITHHELD = audit.ENV_SKIP_ROUTE_WITHHELD_REASON


def _green_row(stdout: str, **extra: Any) -> dict[str, Any]:
    return {
        "command": COMMAND,
        "declared_command": COMMAND,
        "returncode": 0,
        "sandbox_backend": "windows_appcontainer",
        "stdout_tail": stdout,
        **validation_runner.pytest_validation_evidence(stdout, 0),
        **extra,
    }


def _audit(stdout: str = LANE_OUTPUT, changed: Any = (CONFTEST,)) -> dict[str, Any]:
    return audit.apply_env_skip_audit(_green_row(stdout), stdout, changed_paths=lambda: changed)


def _assert_withheld(row: dict[str, Any], reason: str) -> None:
    assert row["returncode"] is None
    assert row[audit.VALIDATION_ENV_SKIPPED] is True
    assert row[WITHHELD] == reason
    for key in (
        audit.HOST_STAGE_COMMAND,
        audit.ENV_SKIP_CANONICAL,
        audit.ENV_SKIP_CANDIDATE_CHANGED,
        audit.ENV_SKIP_CANDIDATE_AUTHORED,
        audit.ENV_SKIP_CHANGED_CONFTESTS,
    ):
        assert key not in row


# --- reproduction: on HEAD this row was withheld as conftest_changed:tests/conftest.py


def test_changed_conftest_on_skip_path_routes_green_row() -> None:
    row = _audit(changed=(CONFTEST, "tests/test_conftest_lane_git_skip_nf01046.py"))
    assert row["returncode"] == 0
    assert row.get("failure_class") is None
    assert audit.VALIDATION_ENV_SKIPPED not in row
    assert WITHHELD not in row
    assert audit.ENV_SKIP_CANONICAL not in row
    assert row[audit.ENV_SKIP_CANDIDATE_CHANGED] == [SKIP_FILE]
    assert row[audit.ENV_SKIP_CANDIDATE_AUTHORED] == [CONFTEST]
    assert row[audit.ENV_SKIP_CHANGED_CONFTESTS] == [CONFTEST]
    assert row[audit.HOST_STAGE_COMMAND] == COMMAND
    assert [item["location"] for item in row["env_skipped_tests"]] == [f"{SKIP_FILE}:57"]
    (known,) = row["known_unknown"]
    assert known["kind"] == audit.ENV_SKIP_CANDIDATE_CHANGED
    assert known["paths"] == [SKIP_FILE]
    assert known[audit.ENV_SKIP_CANDIDATE_AUTHORED] == [CONFTEST]
    assert known[audit.ENV_SKIP_CHANGED_CONFTESTS] == [CONFTEST]
    assert "conftest" in known["reason"]


def test_split_names_the_conftest_and_is_never_canonical() -> None:
    skips = audit.environment_skips(LANE_OUTPUT, 1)
    split, reason = audit.env_skip_split_or_reason(skips, {"tests\\conftest.py"})
    assert reason == ""
    assert split == ([SKIP_FILE], [CONFTEST])
    assert audit.canonical_env_skip_paths(skips, {CONFTEST}) is None


def test_changed_skip_file_and_conftests_are_all_marked() -> None:
    output = (
        "SKIPPED [1] tests/lane/test_a.py:3: requires host AppContainer\n"
        "SKIPPED [2] tests/test_b.py:9: requires host AppContainer\n"
        "3 skipped in 0.20s\n"
    )
    row = _audit(output, changed=("tests/lane/conftest.py", "conftest.py", "tests/test_b.py"))
    assert row["returncode"] == 0
    assert row[audit.ENV_SKIP_CANDIDATE_CHANGED] == ["tests/lane/test_a.py", "tests/test_b.py"]
    assert row[audit.ENV_SKIP_CANDIDATE_AUTHORED] == [
        "tests/test_b.py",
        "conftest.py",
        "tests/lane/conftest.py",
    ]
    assert row[audit.ENV_SKIP_CHANGED_CONFTESTS] == ["conftest.py", "tests/lane/conftest.py"]


def test_skip_raised_inside_the_changed_conftest_routes() -> None:
    output = f"SKIPPED [3] {CONFTEST}:88: {REASON}\n2 passed, 3 skipped in 0.30s\n"
    row = _audit(output)
    assert row["returncode"] == 0
    assert row[audit.ENV_SKIP_CANDIDATE_CHANGED] == [CONFTEST]
    assert row[audit.ENV_SKIP_CANDIDATE_AUTHORED] == [CONFTEST]
    assert row[audit.ENV_SKIP_CHANGED_CONFTESTS] == [CONFTEST]


# --- accept-time host stage: routed and fail closed


def _routed_spec(row: dict[str, Any]) -> hvs.HostStageSpec:
    card = hvs.card_with_env_skip_host_commands({"task_id": "t", "validation": [COMMAND]}, [row])
    assert card["host_commands"] == [COMMAND.split()]
    assert hvs.card_requests_host_stage(card)
    spec = hvs.parse_host_spec(card)
    assert spec is not None
    return spec


def test_conftest_routed_row_joins_host_commands() -> None:
    spec = _routed_spec(_audit())
    assert spec.commands == (tuple(COMMAND.split()),)
    assert spec.env_skip_paths == ((tuple(COMMAND.split()), (SKIP_FILE,)),)
    assert hvs.host_command_argv(spec, spec.commands[0]) == [
        *COMMAND.split(),
        audit.SKIP_REPORT_FLAG,
    ]


def test_host_run_still_skipping_or_not_run_fails_closed() -> None:
    spec = _routed_spec(_audit())
    argv = spec.commands[0]
    still = {"returncode": 0, "stdout_tail": LANE_OUTPUT, "stderr_tail": ""}
    assert hvs.host_command_failed(spec, argv, still)
    unreadable = {"returncode": 0, "stdout_tail": "5 passed, 1 skipped in 2.40s\n", "stderr_tail": ""}
    assert hvs.host_command_failed(spec, argv, unreadable)
    not_run = {"returncode": 5, "stdout_tail": "no tests ran in 0.01s\n", "stderr_tail": ""}
    assert hvs.host_command_failed(spec, argv, not_run)
    ran = {"returncode": 0, "stdout_tail": "6 passed in 2.40s\n", "stderr_tail": ""}
    assert not hvs.host_command_failed(spec, argv, ran)


def test_host_run_still_skipping_inside_the_conftest_fails_closed() -> None:
    output = f"SKIPPED [3] {CONFTEST}:88: {REASON}\n2 passed, 3 skipped in 0.30s\n"
    spec = _routed_spec(_audit(output))
    argv = spec.commands[0]
    assert hvs.host_command_failed(spec, argv, {"returncode": 0, "stdout_tail": output})
    assert not hvs.host_command_failed(
        spec, argv, {"returncode": 0, "stdout_tail": "5 passed in 0.30s\n"}
    )


# --- regression: the other withhold reasons still withhold, even with a changed conftest


@pytest.mark.parametrize("rootdir_file", ["pyproject.toml", "tests/pytest.ini"])
def test_rootdir_file_changed_still_withholds(rootdir_file: str) -> None:
    row = _audit(changed=(CONFTEST, rootdir_file))
    _assert_withheld(row, f"rootdir_file_changed:{rootdir_file}")


def test_report_truncated_still_withholds() -> None:
    lines = "".join(
        f"SKIPPED [1] tests/test_m{index}.py:1: {REASON}\n"
        for index in range(audit.MAX_REPORTED_SKIPS)
    )
    output = f"{lines}{audit.MAX_REPORTED_SKIPS + 1} skipped in 0.1s\n"
    _assert_withheld(_audit(output), "report_truncated")


def test_unparseable_location_still_withholds() -> None:
    output = f"SKIPPED [1] /abs/{SKIP_FILE}:57: {REASON}\n1 skipped in 0.01s\n"
    skips = audit.environment_skips(output, 1)
    # Without a scan the stored list is all that is known: the location is named.
    assert audit.env_skip_split_or_reason(skips, {CONFTEST}) == (None, "unparseable_location")
    # The lane's scan counts a dropped location as truncation; either way it withholds.
    _assert_withheld(_audit(output), "report_truncated")


# --- no behaviour change without env skips or without a changed conftest


def test_ordinary_skip_with_changed_conftest_is_untouched() -> None:
    output = "SKIPPED [1] tests/test_x.py:3: needs a posix platform\n4 passed, 1 skipped in 0.1s\n"
    row = _audit(output)
    assert row == _green_row(output)


def test_canonical_env_skip_without_changed_conftest_is_unchanged() -> None:
    row = _audit(changed=("src/aiworkhub/other.py", "tests/other/conftest.py"))
    assert row["returncode"] == 0
    assert row[audit.ENV_SKIP_CANONICAL] == [SKIP_FILE]
    assert audit.ENV_SKIP_CANDIDATE_AUTHORED not in row
    assert audit.ENV_SKIP_CHANGED_CONFTESTS not in row
    assert [item["kind"] for item in row["known_unknown"]] == [audit.ENV_SKIP_CANONICAL]


def test_changed_skip_file_without_conftest_has_no_conftest_key() -> None:
    row = _audit(changed=(SKIP_FILE,))
    assert row[audit.ENV_SKIP_CANDIDATE_AUTHORED] == [SKIP_FILE]
    assert audit.ENV_SKIP_CHANGED_CONFTESTS not in row
    (known,) = row["known_unknown"]
    assert audit.ENV_SKIP_CHANGED_CONFTESTS not in known
    assert known["reason"] == "environment skip in candidate-changed test file; host stage decides"
