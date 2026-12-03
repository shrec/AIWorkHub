"""NF-2026-01152: an auth-killed provider attempt's retained delta is carried.

A provider-launched attempt whose credential expired mid-run lands on
``blocked/launch_failed`` through ``task_store.mark_launch_failed``, which
recorded no ``terminal_failure``; ``task_retry_terminal`` then reported
``predecessor_carry="no_changes"`` while the in-scope edits sat in the
retained worktree.  ``terminal_attempt_delta.record_launch_failed_attempt_delta``
(called by the launcher right after that transition) now binds the measured
delta as the episode's ``terminal_failure``, so the NF-2026-01662 carry
authenticates it.  A provider that never started, and a measurement that
fails, keep today's behaviour -- the latter with a named reason.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core, task_store, terminal_attempt_delta, worker_workspace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_retry_carries_attempt_delta import (  # noqa: E402
    CANDIDATE,
    IN_SCOPE,
    OUT_OF_SCOPE,
    REQUEST_ID,
    RUNNER,
    TASK_ID,
    _attempt,
    _card,
    _cleanup as _cleanup_workspaces,
    _materialize,
    _metadata,
    coordinator_repo,  # noqa: F401 -- the fixture ``repo`` builds on
    repo,  # noqa: F401 -- reused, not re-invented
)

STARTED = {"supervisor_state": "exited", "supervisor_status": {"child_pid": 4242}}
NEVER_STARTED = {"supervisor_state": "spawn_failed", "supervisor_status": {}}


def _cleanup(repo: Path, *workspaces: Any) -> None:
    """Finish the card first: a blocked card naming the attempt holds its worktree.

    ``workspace_cleanup_retry.live_candidate_hold`` refuses to remove a
    worktree a non-terminal card still names, and several tests here end on
    ``blocked/launch_failed`` by design.
    """
    conn = sqlite3.connect(task_store.storage_readiness(repo).canonical_db)
    try:
        conn.execute(
            "UPDATE tasks SET status='finished', worker_status='done' WHERE task_id=?",
            (TASK_ID,),
        )
        conn.commit()
    finally:
        conn.close()
    _cleanup_workspaces(repo, *workspaces)


def _launch_failed(repo: Path) -> None:
    """The transition the launcher's credential-expiry branch makes today."""
    assert task_store.mark_launch_failed(
        repo, TASK_ID, runner=RUNNER, reason="claude_auth_expired", request_id=REQUEST_ID
    ) == (True, "blocked")


def _record(repo: Path, workspace: Any, **supervisor: Any) -> str:
    return terminal_attempt_delta.record_launch_failed_attempt_delta(
        repo, workspace, _metadata(), REQUEST_ID, retained=True, **supervisor
    )


def _retry(repo: Path) -> dict[str, Any]:
    result = core.retry_terminal_task(TASK_ID, REQUEST_ID, "launch_failed", "credential back")
    assert result["ok"] is True, result
    return _card(repo)


def test_a_provider_launched_attempt_records_and_carries_its_delta(repo: Path) -> None:
    workspace = _attempt(repo, files={IN_SCOPE: CANDIDATE})
    successor = None
    try:
        _launch_failed(repo)

        assert _record(repo, workspace, **STARTED) == "recorded"

        blocked = _card(repo)
        assert (blocked["status"], blocked["worker_status"]) == ("blocked", "launch_failed")
        evidence = blocked["terminal_failure"]["evidence"]
        assert evidence["changed_paths"] == [IN_SCOPE]
        assert evidence["changed_path_hashes"] == {
            IN_SCOPE: hashlib.sha256(CANDIDATE).hexdigest()
        }
        assert evidence["request_identity"]["request_id"] == REQUEST_ID
        assert blocked["terminal_failure"]["claim_epoch"] == 1
        assert blocked["launch_failed_attempt_delta"]["changed_paths"] == [IN_SCOPE]

        card = _retry(repo)
        assert (card["status"], card["worker_status"]) == ("pending", "unclaimed")
        assert card["terminal_retry"]["predecessor_carry"] == "carried"
        assert card["terminal_retry"]["carried_paths"] == [IN_SCOPE]
        predecessor = card["rework_predecessor"]
        assert predecessor["request_id"] == REQUEST_ID
        assert predecessor["changed_path_hashes"] == {
            IN_SCOPE: hashlib.sha256(CANDIDATE).hexdigest()
        }

        successor = _materialize(repo, predecessor)
        assert (successor.path / IN_SCOPE).read_bytes() == CANDIDATE
        assert successor.inherited_rework_paths == (IN_SCOPE,)
    finally:
        _cleanup(repo, successor, workspace)


def test_a_out_of_scope_edit_is_recorded_and_never_carried(repo: Path) -> None:
    workspace = _attempt(repo, files={IN_SCOPE: CANDIDATE, OUT_OF_SCOPE: b"stray\n"})
    try:
        _launch_failed(repo)

        assert _record(repo, workspace, **STARTED) == "recorded"
        evidence = _card(repo)["terminal_failure"]["evidence"]
        assert sorted(evidence["changed_paths"]) == [IN_SCOPE, OUT_OF_SCOPE]
        assert set(evidence["changed_path_hashes"]) == {IN_SCOPE}

        card = _retry(repo)
        assert card["terminal_retry"]["predecessor_carry"] == "carried"
        assert card["terminal_retry"]["out_of_scope_paths"] == [OUT_OF_SCOPE]
        assert card["rework_predecessor"]["changed_paths"] == [IN_SCOPE]
    finally:
        _cleanup(repo, workspace)


def test_b_provider_never_started_keeps_todays_no_changes(repo: Path) -> None:
    workspace = _attempt(repo, files={IN_SCOPE: CANDIDATE})
    try:
        _launch_failed(repo)
        before = _card(repo)

        assert _record(repo, workspace, **NEVER_STARTED) == "provider_never_started"

        assert _card(repo) == before
        assert "terminal_failure" not in before
        card = _retry(repo)
        assert "rework_predecessor" not in card
        assert card["terminal_retry"]["predecessor_carry"] == "no_changes"
    finally:
        _cleanup(repo, workspace)


def test_b_a_cleaned_workspace_is_never_measured(repo: Path) -> None:
    workspace = _attempt(repo, files={IN_SCOPE: CANDIDATE})
    try:
        _launch_failed(repo)
        before = _card(repo)
        outcome = terminal_attempt_delta.record_launch_failed_attempt_delta(
            repo, workspace, _metadata(), REQUEST_ID, retained=False, **STARTED
        )
        assert outcome == terminal_attempt_delta.WORKSPACE_NOT_RETAINED
        assert _card(repo) == before
    finally:
        _cleanup(repo, workspace)


def test_c_measurement_failure_names_its_reason_and_keeps_the_terminal(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _attempt(repo, files={IN_SCOPE: CANDIDATE})
    try:
        _launch_failed(repo)

        def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("git status unreadable")

        with monkeypatch.context() as patch:
            patch.setattr(worker_workspace, "changed_paths", broken)
            outcome = _record(repo, workspace, **STARTED)

        assert outcome == "attempt_delta_unmeasured:OSError"
        blocked = _card(repo)
        assert (blocked["status"], blocked["worker_status"]) == ("blocked", "launch_failed")
        assert "terminal_failure" not in blocked
        assert blocked["launch_failed_attempt_delta"]["state"] == outcome
        card = _retry(repo)
        assert "rework_predecessor" not in card
        assert card["terminal_retry"]["predecessor_carry"] == "no_changes"
    finally:
        _cleanup(repo, workspace)


def test_c_a_failed_recording_never_undoes_the_terminal(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _attempt(repo, files={IN_SCOPE: CANDIDATE})
    try:
        _launch_failed(repo)
        before = _card(repo)

        def unavailable(*_args: Any, **_kwargs: Any) -> Any:
            raise task_store.TaskStoreError("store unavailable")

        monkeypatch.setattr(task_store, "record_launch_failed_attempt_delta", unavailable)
        outcome = _record(repo, workspace, **STARTED)

        assert outcome == "attempt_delta_unrecorded:TaskStoreError"
        assert _card(repo) == before
    finally:
        _cleanup(repo, workspace)


def test_store_refuses_a_card_that_is_not_this_launch_failed_episode(repo: Path) -> None:
    workspace = _attempt(repo, files={IN_SCOPE: CANDIDATE})
    try:
        evidence = {"request_id": REQUEST_ID, "changed_paths": [IN_SCOPE]}
        # Still processing: nothing to attach to.
        assert task_store.record_launch_failed_attempt_delta(
            repo, TASK_ID, runner=RUNNER, request_id=REQUEST_ID, evidence=evidence
        ) == (False, "not_launch_failed:current=processing/claimed")
        _launch_failed(repo)
        assert task_store.record_launch_failed_attempt_delta(
            repo, TASK_ID, runner=RUNNER, request_id="0" * 32, evidence=evidence
        ) == (False, "launch_request_mismatch")
        assert _record(repo, workspace, **STARTED) == "recorded"
        # Recorded exactly once: a replay never rewrites the attested record.
        assert task_store.record_launch_failed_attempt_delta(
            repo, TASK_ID, runner=RUNNER, request_id=REQUEST_ID, evidence=evidence
        ) == (False, "attempt_delta_already_recorded")
    finally:
        _cleanup(repo, workspace)


def _relaunch_episode(repo: Path, request_id: str) -> None:
    """A later launch of the same card lands on ``blocked/launch_failed`` again."""
    conn = sqlite3.connect(task_store.storage_readiness(repo).canonical_db)
    try:
        (raw,) = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (TASK_ID,)
        ).fetchone()
        card = json.loads(raw)
        card["launch_request_id"] = request_id
        conn.execute(
            "UPDATE tasks SET status='blocked', worker_status='launch_failed', "
            "card_json=? WHERE task_id=?",
            (json.dumps(card, sort_keys=True), TASK_ID),
        )
        conn.commit()
    finally:
        conn.close()


def test_a_later_launch_failed_episode_records_its_own_delta(repo: Path) -> None:
    """Idempotent per request, not per card: episode B is never refused by A."""
    workspace = _attempt(repo, files={IN_SCOPE: CANDIDATE})
    try:
        _launch_failed(repo)
        assert _record(repo, workspace, **STARTED) == "recorded"
        first = _card(repo)
        assert first["launch_failed_attempt_delta"]["request_id"] == REQUEST_ID
        evidence_a = first["terminal_failure"]["evidence"]

        second_request = "b" * 32
        _relaunch_episode(repo, second_request)
        evidence_b = dict(evidence_a, request_id=second_request)
        assert task_store.record_launch_failed_attempt_delta(
            repo, TASK_ID, runner=RUNNER, request_id=second_request, evidence=evidence_b
        ) == (True, "recorded")

        card = _card(repo)
        assert card["launch_failed_attempt_delta"]["request_id"] == second_request
        assert card["terminal_failure"]["request_id"] == second_request
        assert card["terminal_failure"]["evidence"]["changed_paths"] == [IN_SCOPE]
        # The same episode replayed is still refused.
        assert task_store.record_launch_failed_attempt_delta(
            repo, TASK_ID, runner=RUNNER, request_id=second_request, evidence=evidence_b
        ) == (False, "attempt_delta_already_recorded")
    finally:
        _cleanup(repo, workspace)


@pytest.mark.parametrize(
    ("state", "status", "started"),
    [
        ("exited", {"child_pid": 7}, True),
        ("exited", {"child_pid": "7"}, True),
        ("spawn_failed", {"child_pid": 7}, False),
        ("exited", {"child_pid": True}, False),
        ("exited", {"child_pid": 0}, False),
        ("exited", {}, False),
        ("exited", None, False),
    ],
)
def test_provider_started_requires_a_recorded_child(
    state: str, status: Any, started: bool
) -> None:
    assert terminal_attempt_delta.provider_started(state, status) is started


def test_launcher_launch_failed_branch_records_the_delta() -> None:
    """The launcher hook is one call right after ``mark_launch_failed``."""
    source = (
        Path(__file__).resolve().parents[1] / "src" / "aiworkhub" / "process_launcher.py"
    ).read_text(encoding="utf-8")
    branch = source.split('elif terminal_state == "launch_failed":', 1)[1].split("else:", 1)[0]
    assert "task_engine.mark_launch_failed" in branch
    hook = "terminal_attempt_delta.record_launch_failed_attempt_delta("
    assert hook in branch
    # Measured only after the transition landed: it can never block it.
    assert branch.index("task_engine.mark_launch_failed") < branch.index(hook)
    assert 'release_result["attempt_delta"] = ' + hook in branch
    assert "retained=not cleanup" in branch
