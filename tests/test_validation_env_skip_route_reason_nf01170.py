"""NF-2026-01170: a withheld env-skip row names why, and the lane delta no longer raises.

A green pytest row with environment skips is either routed to the host stage or
withheld.  Every withhold branch now records ``env_skip_route_withheld_reason``;
a routed row carries no such key.  These tests are git-free: callables are stubs
and the workspace regression replaces the Git runner.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import validation_runner, validation_skip_audit as audit
from aiworkhub import worker_workspace as ww

REASON = audit.ENV_SKIP_ROUTE_WITHHELD_REASON
COMMAND = "python -m pytest -q -n 0 -p no:cacheprovider tests/test_test_impact_nf02054.py"
SKIP_FILE = "tests/test_test_impact_nf02054.py"


def _lane_output() -> str:
    """64 env-skip lines plus 27 non-env skips: pytest's '91 skipped' fully accounted for."""
    lines = [f"SKIPPED [1] {SKIP_FILE}:{10 + index}: requires host AppContainer" for index in range(64)]
    lines.append("SKIPPED [27] tests/test_other_platform.py:5: needs a posix platform")
    lines.append("34 passed, 91 skipped in 12.50s")
    return "\n".join(lines) + "\n"


def _row(stdout: str, **extra: Any) -> dict[str, Any]:
    return {
        "command": COMMAND,
        "declared_command": COMMAND,
        "returncode": 0,
        "stdout_tail": stdout[-4096:],
        **validation_runner.pytest_validation_evidence(stdout, 0),
        **extra,
    }


def test_raising_changed_paths_names_the_error() -> None:
    def _boom() -> list[str]:
        raise RuntimeError("git delta\nunreadable " + "x" * 400)

    output = _lane_output()
    row = audit.apply_env_skip_audit(_row(output), output, changed_paths=_boom)
    assert row["returncode"] is None
    assert row[audit.VALIDATION_ENV_SKIPPED] is True
    assert audit.HOST_STAGE_COMMAND not in row
    reason = row[REASON]
    assert reason.startswith("changed_paths_error:RuntimeError:git delta unreadable")
    assert len(reason) <= len("changed_paths_error:RuntimeError:") + 200


def test_lane_shaped_64_skip_output_with_two_path_delta_routes() -> None:
    output = _lane_output()
    delta = [
        "src/aiworkhub/test_impact_select.py",
        "tests/test_test_impact_untracked_dependency_nf01169.py",
    ]
    row = audit.apply_env_skip_audit(
        _row(output, **{REASON: "stale"}), output, changed_paths=lambda: delta
    )
    assert row["returncode"] == 0
    assert row[audit.HOST_STAGE_COMMAND] == COMMAND
    assert row[audit.ENV_SKIP_CANONICAL] == [SKIP_FILE]
    assert REASON not in row
    assert audit.VALIDATION_ENV_SKIPPED not in row


def test_conftest_delta_routes_and_names_the_conftest() -> None:
    output = _lane_output()
    row = audit.apply_env_skip_audit(
        _row(output), output, changed_paths=lambda: ("tests/conftest.py", "src/a.py")
    )
    assert row["returncode"] == 0
    assert row[audit.HOST_STAGE_COMMAND]
    assert REASON not in row
    assert row[audit.ENV_SKIP_CHANGED_CONFTESTS] == ["tests/conftest.py"]


def test_rootdir_file_delta_names_the_file() -> None:
    output = _lane_output()
    row = audit.apply_env_skip_audit(_row(output), output, changed_paths=lambda: ("pyproject.toml",))
    assert row[REASON] == "rootdir_file_changed:pyproject.toml"


def test_callable_and_timeout_branches_are_named() -> None:
    output = _lane_output()
    assert audit.apply_env_skip_audit(_row(output), output)[REASON] == "no_changed_paths_callable"
    timed_out = audit.apply_env_skip_audit(
        _row(output, timed_out=True), output, changed_paths=lambda: ()
    )
    assert timed_out[REASON] == "timed_out"


@pytest.mark.parametrize(
    "output",
    [
        "1 skipped in 0.01s\n",
        "SKIPPED [1] C:\\work\\tests\\test_a.py:9: needs nested sandbox support\n"
        "1 skipped in 0.01s\n",
    ],
)
def test_unreadable_reports_are_named(output: str) -> None:
    row = audit.apply_env_skip_audit(_row(output), output, changed_paths=lambda: ())
    assert row[REASON] == "report_truncated"


def test_unparseable_location_without_scan_is_named() -> None:
    skips = [{"location": "/abs/tests/test_a.py:9", "count": 1, "reason": "requires host"}]
    split, reason = audit.env_skip_split_or_reason(skips, ())
    assert split is None
    assert reason == "unparseable_location"
    assert audit.env_skip_path_split(skips, ()) is None


def test_missing_declared_command_is_named() -> None:
    output = _lane_output()
    row = _row(output)
    row.pop("command")
    row.pop("declared_command")
    out = audit.apply_env_skip_audit(row, output, changed_paths=lambda: ())
    assert out[REASON] == "no_declared_command"
    assert audit.HOST_STAGE_COMMAND not in out


def _workspace(tmp_path: Path, *, with_baseline: bool = True) -> ww.WorkerWorkspace:
    root = tmp_path / "wt"
    (root / "tests").mkdir(parents=True)
    kept = root / "tests" / "test_kept.py"
    kept.write_text("x = 1\n", encoding="utf-8")
    return ww.WorkerWorkspace(
        request_id="r",
        repo=tmp_path / "repo",
        path=root,
        home=tmp_path / "home",
        allowed_writes=("tests/test_new.py",),
        parent_baseline={},
        workspace_baseline={},
        tree_baseline={"tests/test_kept.py": ww._hash_path(kept)} if with_baseline else None,
        inherited_rework_paths=("src/inherited.py",),
    )


def _git_unavailable(*_args: Any, **_kwargs: Any) -> Any:
    raise FileNotFoundError("git")


def _git_fails(argv: list[str], **_kwargs: Any) -> Any:
    return subprocess.CompletedProcess(argv, 128, "", "fatal: detected dubious ownership")


@pytest.mark.parametrize("runner", [_git_unavailable, _git_fails])
def test_lane_audit_delta_survives_a_non_timeout_git_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: Any
) -> None:
    """Regression: only GitCommandTimeout fell back to the manifest; any other Git failure raised."""
    workspace = _workspace(tmp_path)
    (workspace.path / "tests" / "test_new.py").write_text("y = 2\n", encoding="utf-8")
    monkeypatch.setattr(ww, "_run", runner)
    with pytest.raises((OSError, ww.WorkspaceError)):
        ww.changed_paths(workspace, git_phase="validation_env_skip_audit")  # shared path unchanged
    delta = ww._env_skip_audit_changed_paths(workspace)
    assert sorted(delta) == ["src/inherited.py", "tests/test_new.py"]
    output = _lane_output()
    row = audit.apply_env_skip_audit(
        _row(output), output, changed_paths=lambda: ww._env_skip_audit_changed_paths(workspace)
    )
    assert row[audit.HOST_STAGE_COMMAND] == COMMAND
    assert REASON not in row


def test_lane_audit_delta_failing_both_ways_is_withheld_with_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path, with_baseline=False)
    monkeypatch.setattr(ww, "_run", _git_unavailable)
    with pytest.raises(ww.WorkspaceError, match="validation_env_skip_audit_git_fallback_failed"):
        ww._env_skip_audit_changed_paths(workspace)
    output = _lane_output()
    row = audit.apply_env_skip_audit(
        _row(output), output, changed_paths=lambda: ww._env_skip_audit_changed_paths(workspace)
    )
    assert row["returncode"] is None
    assert row[REASON].startswith("changed_paths_error:WorkspaceError:")
