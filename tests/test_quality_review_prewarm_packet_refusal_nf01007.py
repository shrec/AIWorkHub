"""NF-2026-01007: a reviewer prewarm packet refusal is reported alone.

A packet refused on size during the reviewer's Source Graph prewarm must reach
the launch as that refusal -- naming the measured bytes and the limit -- and
never as ``quality_review_source_graph_prewarm_failed``.  The reviewer
workspace cleanup that follows must not chain the cleanup hold on the live
candidate (``workspace_cleanup_live_candidate_retained``) onto it as a failure,
and the candidate stays retained.  The refusal mapping is driven with a
constructed ``WorkerToolError``; no real process is started.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    process_launcher,
    process_launcher_launch_isolated as launch,
    quality_reviewer,
    worker_ai_tools_mcp,
    workspace_cleanup_retry,
)

MEASURED = 5_000_000
LIMIT = worker_ai_tools_mcp.MAX_QUALITY_REVIEW_PACKET_BYTES
REFUSAL = quality_reviewer.packet_too_large_refusal(MEASURED, LIMIT)
REVIEWER_REQUEST = "req-reviewer-nf01007"
HOLD = "non_terminal_candidate:blocked:task-reviewer-nf01007"


def _prewarm(message: str, phases: list[tuple[Any, ...]]) -> str:
    refusal = launch.reviewer_prewarm_refusal(
        worker_ai_tools_mcp.WorkerToolError(message),
        lambda *args: phases.append(args),
    )
    assert isinstance(refusal, process_launcher.LaunchRejected)
    return str(refusal)


def _reviewer_workspace(tmp_path: Path) -> SimpleNamespace:
    repo = tmp_path / "repo"
    repo.mkdir()
    root = tmp_path / "runtime" / REVIEWER_REQUEST
    (root / "worktree").mkdir(parents=True)
    (root / "home").mkdir()
    (root / "worktree" / "candidate.py").write_text("VALUE = 1\n", encoding="utf-8")
    return SimpleNamespace(repo=repo, path=root / "worktree", home=root / "home")


def test_packet_too_large_during_prewarm_names_bytes_and_limit() -> None:
    phases: list[tuple[Any, ...]] = []

    # Prewarm re-raises the packet verifier's refusal as the error code itself.
    reason = _prewarm(REFUSAL, phases)

    assert reason == REFUSAL
    assert f"bytes={MEASURED}" in reason
    assert f"limit={LIMIT}" in reason
    assert "quality_review_source_graph_prewarm_failed" not in reason
    assert phases == [("reviewer_source_graph_prewarm_failed",)]


def test_refusal_substring_inside_another_error_is_not_relabelled() -> None:
    # A path inside an integrity error may contain the refusal text; only an
    # error whose code IS the size refusal is reported as one.
    message = "candidate_hash_mismatch:src/" + REFUSAL + ".py"
    phases: list[tuple[Any, ...]] = []

    reason = _prewarm(message, phases)

    assert reason == "quality_review_source_graph_prewarm_failed:" + message
    assert phases == [("reviewer_source_graph_prewarm_failed",)]


def test_other_untolerated_prewarm_errors_keep_the_prewarm_failed_reason() -> None:
    message = "candidate_hash_mismatch:src/aiworkhub/example.py"
    assert not process_launcher.quality_review.classify_prewarm_error(message)[
        "tolerated"
    ]
    phases: list[tuple[Any, ...]] = []

    reason = _prewarm(message, phases)

    assert reason == "quality_review_source_graph_prewarm_failed:" + message
    assert phases == [("reviewer_source_graph_prewarm_failed",)]


def test_prewarm_call_stays_inline_after_the_target_recheck() -> None:
    # NF-2026-02357 ordering contract: the literal prewarm call lives in
    # launch_isolated after the re-check; only the refusal mapping is factored.
    source = inspect.getsource(launch.launch_isolated)
    recheck = source.index("recheck_reviewer_target(self")
    prewarm = source.index("prewarm_quality_review_source_graph(")
    mapping = source.index("reviewer_prewarm_refusal(exc")
    assert recheck < prewarm < mapping


def test_reviewer_cleanup_hold_is_not_a_failure_and_candidate_stays_retained(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    held: list[str] = []

    def fake_hold(repo: Path, request_id: str) -> str:
        held.append(request_id)
        return HOLD

    monkeypatch.setattr(workspace_cleanup_retry, "live_candidate_hold", fake_hold)
    workspace = _reviewer_workspace(tmp_path)

    errors = process_launcher._release_launch_request_resources(
        bridge_request=None, workspace=workspace
    )
    failures = launch.launch_release_failures(errors, reviewer=True)
    reason = REFUSAL + "".join(":" + failure for failure in failures)

    # The real cleanup ran and refused on the hold, before touching anything.
    assert held == [REVIEWER_REQUEST]
    assert errors == [launch.LIVE_CANDIDATE_RETAINED + HOLD]
    assert failures == []
    assert reason == REFUSAL
    assert "workspace_cleanup_live_candidate_retained" not in reason
    assert "cleanup_failed" not in reason
    assert (workspace.path / "candidate.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert workspace.home.is_dir()


def test_other_release_errors_are_still_reported() -> None:
    hold = launch.LIVE_CANDIDATE_RETAINED + HOLD
    errors = [
        "bridge_cancel_failed:bridge_gone",
        "cleanup_failed:workspace_cleanup_directory_retained",
        hold,
    ]

    assert launch.launch_release_failures(errors, reviewer=True) == errors[:2]
    # A worker launch's hold is not reinterpreted by this reviewer rule.
    assert launch.launch_release_failures(errors, reviewer=False) == errors
