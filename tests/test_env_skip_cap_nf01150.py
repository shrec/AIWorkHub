"""NF-2026-01150: >= MAX_REPORTED_SKIPS fully parsed env-skips are not a truncated report.

``environment_skips`` caps the stored list at ``MAX_REPORTED_SKIPS``; routing
used to read ``len(skips) >= MAX_REPORTED_SKIPS`` as truncation and withheld a
green row whose report was complete.  Truncation is now an explicit flag that is
true only when an env-skip entry was actually dropped, and the routing path set
comes from every parsed location.
"""

from __future__ import annotations

from typing import Any

from aiworkhub import validation_runner, validation_skip_audit as audit

FILES = ("tests/test_lane_a.py", "tests/test_lane_b.py")
TOTAL = audit.MAX_REPORTED_SKIPS + 6
COMMAND = "python -m pytest -q -n 0 -p no:cacheprovider tests/test_lane_a.py tests/test_lane_b.py"


def _lines(total: int = TOTAL) -> list[str]:
    return [
        f"SKIPPED [1] {FILES[index % 2]}:{index + 1}: AppContainer lane cannot nest the sandbox"
        for index in range(total)
    ]


def _output(lines: list[str], skipped: int | None = None) -> str:
    count = len(lines) if skipped is None else skipped
    return "\n".join([".s.s", "short test summary info", *lines, f"3 passed, {count} skipped in 1s", ""])


def _audit(stdout: str, changed: tuple[str, ...] = ("src/aiworkhub/other.py",)) -> dict[str, Any]:
    row = {
        "command": COMMAND,
        "declared_command": COMMAND,
        "returncode": 0,
        "stdout_tail": stdout,
        **validation_runner.pytest_validation_evidence(stdout, 0),
    }
    return audit.apply_env_skip_audit(row, stdout, changed_paths=lambda: changed)


def test_complete_report_over_the_cap_routes_like_a_short_one() -> None:
    row = _audit(_output(_lines()))
    assert row["returncode"] == 0
    assert audit.VALIDATION_ENV_SKIPPED not in row
    assert row[audit.ENV_SKIP_CANONICAL] == list(FILES)
    assert audit.ENV_SKIP_CANDIDATE_CHANGED not in row
    assert row[audit.HOST_STAGE_COMMAND] == COMMAND
    short = _audit(_output(_lines(4)))
    assert short[audit.ENV_SKIP_CANONICAL] == list(FILES)


def test_complete_report_over_the_cap_with_changed_file_is_candidate_routed() -> None:
    row = _audit(_output(_lines()), changed=(FILES[1],))
    assert row["returncode"] == 0
    assert row[audit.ENV_SKIP_CANDIDATE_CHANGED] == list(FILES)
    assert row[audit.ENV_SKIP_CANDIDATE_AUTHORED] == [FILES[1]]
    assert row[audit.HOST_STAGE_COMMAND] == COMMAND


def test_unparseable_location_over_the_cap_still_withholds() -> None:
    lines = _lines()
    lines.append("SKIPPED [1] /abs/tests/test_lane_a.py:9: requires host")
    row = _audit(_output(lines))
    assert row["returncode"] is None
    assert row[audit.VALIDATION_ENV_SKIPPED] is True
    assert audit.HOST_STAGE_COMMAND not in row
    assert audit.ENV_SKIP_CANONICAL not in row


def test_unparseable_location_dropped_past_the_cap_is_still_detected() -> None:
    lines = _lines(audit.MAX_REPORTED_SKIPS + 1)
    lines[-1] = "SKIPPED [1] ../escape/test_x.py:1: requires host"
    scan = audit.scan_environment_skips(_output(lines))
    assert len(scan.skips) == audit.MAX_REPORTED_SKIPS
    assert scan.truncated is True
    assert scan.paths is None


def test_dropped_unreported_skip_withholds() -> None:
    row = _audit(_output(_lines(), skipped=TOTAL + 1))
    assert row["returncode"] is None
    assert row[audit.VALIDATION_ENV_SKIPPED] is True
    assert audit.HOST_STAGE_COMMAND not in row


def test_stored_list_stays_capped_but_paths_cover_every_location() -> None:
    scan = audit.scan_environment_skips(_output(_lines()))
    assert len(scan.skips) == audit.MAX_REPORTED_SKIPS
    assert len(audit.environment_skips(_output(_lines()))) == audit.MAX_REPORTED_SKIPS
    assert scan.truncated is False
    assert scan.paths == list(FILES)
    row = _audit(_output(_lines()))
    assert len(row["env_skipped_tests"]) == audit.MAX_REPORTED_SKIPS


def test_path_only_in_dropped_tail_reaches_the_routing_set() -> None:
    lines = _lines(audit.MAX_REPORTED_SKIPS)
    lines.append("SKIPPED [1] tests/test_tail_only.py:3: requires host")
    scan = audit.scan_environment_skips(_output(lines))
    assert scan.paths == [*FILES, "tests/test_tail_only.py"]
    row = _audit(_output(lines), changed=("tests/test_tail_only.py",))
    assert row[audit.ENV_SKIP_CANDIDATE_AUTHORED] == ["tests/test_tail_only.py"]


def test_split_without_scan_stays_fail_closed_at_the_cap() -> None:
    skips = audit.environment_skips(_output(_lines()))
    assert audit.env_skip_path_split(skips, ()) is None
