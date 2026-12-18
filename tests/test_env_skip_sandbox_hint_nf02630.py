"""NF-2026-02630: a marker-less sandbox skip in a candidate-changed test file reaches the host.

A skip reason that mentions the sandbox without an ``ENVIRONMENT_SKIP_MARKERS``
entry was an ordinary skip, so a card could go green although the test file it
changed never ran.  Such a skip now routes like a marker skip, but only when
the candidate changed the skipping file; elsewhere it stays an ordinary skip.
"""

from __future__ import annotations

from typing import Any

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import validation_runner, validation_skip_audit as audit

CHANGED = "tests/test_changed.py"
OTHER = "tests/test_other.py"
HINT = "cannot run in the worker Sandbox"
MARKER = "requires host"
COMMAND = f"python -m pytest -q -n 0 {CHANGED} {OTHER}"


def _output(*skips: tuple[str, str], passed: int = 3) -> str:
    lines = [f"SKIPPED [1] {location}: {reason}" for location, reason in skips]
    return "\n".join([*lines, f"{passed} passed, {len(skips)} skipped in 0.10s"]) + "\n"


def _row(stdout: str, **extra: Any) -> dict[str, Any]:
    return {
        "command": COMMAND,
        "declared_command": COMMAND,
        "returncode": 0,
        "stdout_tail": stdout,
        **validation_runner.pytest_validation_evidence(stdout, 0),
        **extra,
    }


def _audit(stdout: str, changed: tuple[str, ...] = (CHANGED,), **extra: Any) -> dict[str, Any]:
    return audit.apply_env_skip_audit(_row(stdout, **extra), stdout, changed_paths=lambda: changed)


def _host_paths(row: dict[str, Any]) -> list[str]:
    card = hvs.card_with_env_skip_host_commands({"validation": [COMMAND]}, [row])
    return [path for entry in card.get(hvs.HOST_ENV_SKIP_PATHS, []) for path in entry["paths"]]


def test_hint_is_the_markers_own_word_but_not_itself_a_marker() -> None:
    assert any(audit.SANDBOX_SKIP_HINT in marker for marker in audit.ENVIRONMENT_SKIP_MARKERS)
    assert not audit.is_environment_reason(HINT)
    assert audit.environment_skips(_output((f"{CHANGED}:5", HINT))) == []


@pytest.mark.parametrize("changed", [CHANGED, "tests\\test_changed.py"])
@pytest.mark.parametrize("location", [f"{CHANGED}:5", CHANGED, "tests\\test_changed.py:5"])
def test_hint_skip_in_changed_file_is_listed(location: str, changed: str) -> None:
    row = _audit(_output((location, HINT)), (changed,))
    assert _host_paths(row) == [CHANGED]
    assert row["returncode"] == 0
    assert row[audit.ENV_SKIP_CANDIDATE_CHANGED] == [CHANGED]
    assert row[audit.ENV_SKIP_CANDIDATE_AUTHORED] == [CHANGED]
    assert row[audit.HOST_STAGE_COMMAND] == COMMAND


@pytest.mark.parametrize("changed", [("src/aiworkhub/a.py",), ("tests/conftest.py",), ()])
def test_hint_skip_in_unchanged_file_is_an_ordinary_skip(changed: tuple[str, ...]) -> None:
    output = _output((f"{OTHER}:5", HINT))
    assert _audit(output, changed) == _row(output)
    assert _host_paths(_audit(output, changed)) == []


def test_only_the_changed_files_hint_skip_is_listed() -> None:
    row = _audit(_output((f"{OTHER}:5", HINT), (f"{CHANGED}:6", HINT)))
    assert _host_paths(row) == [CHANGED]
    assert [item["location"] for item in row["env_skipped_tests"]] == [f"{CHANGED}:6"]


def test_changed_file_skip_without_the_hint_stays_ordinary() -> None:
    output = _output((f"{CHANGED}:5", "needs a posix platform"))
    assert _audit(output) == _row(output)


def test_marker_rows_keep_their_classification() -> None:
    marker = (f"{OTHER}:5", MARKER)
    canonical = _audit(_output(marker, (f"{OTHER}:9", HINT)))
    assert canonical[audit.ENV_SKIP_CANONICAL] == [OTHER]
    assert [item["reason"] for item in canonical["env_skipped_tests"]] == [MARKER]
    mixed = _audit(_output(marker, (f"{CHANGED}:6", HINT)))
    assert _host_paths(mixed) == [OTHER, CHANGED]
    assert mixed[audit.ENV_SKIP_CANDIDATE_AUTHORED] == [CHANGED]


def test_changed_rootdir_file_withholds_like_a_marker_skip() -> None:
    row = _audit(_output((f"{CHANGED}:5", HINT)), (CHANGED, "pyproject.toml"))
    assert row["returncode"] is None
    assert row[audit.ENV_SKIP_ROUTE_WITHHELD_REASON] == "rootdir_file_changed:pyproject.toml"


def test_unknown_authorship_withholds() -> None:
    """Fail closed: when the changed paths are unknown the hint skip may be the candidate's."""
    output = _output((f"{CHANGED}:5", HINT))

    def _boom() -> list[str]:
        raise RuntimeError("git delta unreadable")

    for row, reason in (
        (audit.apply_env_skip_audit(_row(output), output), "no_changed_paths_callable"),
        (_audit(output, timed_out=True), "timed_out"),
        (
            audit.apply_env_skip_audit(_row(output), output, changed_paths=_boom),
            "changed_paths_error:RuntimeError:git delta unreadable",
        ),
        (_audit(_output(("/abs/tests/test_changed.py:5", HINT))), "report_truncated"),
    ):
        assert row["returncode"] is None
        assert row[audit.ENV_SKIP_ROUTE_WITHHELD_REASON] == reason


def test_all_hint_skipped_row_is_explained_by_its_route() -> None:
    row = _audit(_output((f"{CHANGED}:5", HINT), passed=0))
    tally = {"passed": 0, "skipped": 1}
    assert audit.routed_env_skip_explains(row, tally)
    unauthored = {**row, audit.ENV_SKIP_CANDIDATE_AUTHORED: [OTHER]}
    assert not audit.routed_env_skip_explains(unauthored, tally)


@pytest.mark.parametrize(
    ("stdout", "failed"),
    [
        (_output((f"{CHANGED}:5", HINT)), True),  # the routed file still did not run
        (_output(("/abs/tests/test_changed.py:5", HINT)), True),  # unreadable location
        (_output((f"{OTHER}:5", HINT)), False),  # not the file this command was routed for
        ("4 passed in 0.10s\n", False),
    ],
)
def test_hint_skip_still_skipping_on_the_host_fails_the_stage(stdout: str, failed: bool) -> None:
    routed = _audit(_output((f"{CHANGED}:5", HINT)))
    spec = hvs.parse_host_spec(
        hvs.card_with_env_skip_host_commands({"validation": [COMMAND]}, [routed])
    )
    assert spec is not None
    row = {"returncode": 0, "stdout_tail": stdout, "stderr_tail": ""}
    assert hvs.host_command_failed(spec, spec.commands[0], row) is failed
