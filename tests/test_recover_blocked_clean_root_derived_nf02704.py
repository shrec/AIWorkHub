"""NF-2026-02704: a no-candidate predecessor derives its own clean root.

A terminal failure that changed nothing recovers from a clean root without the
caller passing ``clean_root_if_predecessor_missing``; every other retained
identity defect, and any predecessor that did change paths, still refuses.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable

import pytest

from aiworkhub import task_store

TASK_ID = "BLOCKED_NO_CANDIDATE_DERIVED_CLEAN_ROOT"
REQUEST_ID = "d" * 32
PATH = "src/aiworkhub/task_store.py"
FEEDBACK = "Retry provider failure from the canonical root"
NO_CANDIDATE = "retained_terminal_candidate_identity_invalid:no_candidate"


def _fixture(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    _ready, db_path = task_store._require_ready(repo)
    now = "2026-12-15T00:00:00+00:00"
    card = {
        "task_id": TASK_ID,
        "runner": "codex_worker_test",
        "topic": "aiworkhub_blocked_rework_recovery",
        "allowed_writes": [PATH],
        "required_outputs": [PATH],
        "claim_epoch": 1,
        "launch_request_id": REQUEST_ID,
    }
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, "
            "priority, objective, card_json, created_at, updated_at, claimed_by, "
            "claimed_at, started_at) VALUES "
            "(?, ?, ?, 'processing', 'in_progress', '', '', ?, ?, ?, ?, ?, ?)",
            (TASK_ID, card["runner"], card["topic"], json.dumps(card),
             now, now, card["runner"], now, now),
        )
        conn.commit()
    finally:
        conn.close()
    evidence = {
        "adapter_id": "claude_cli",
        "error": "worker_failed:runtime_error:exit_code=1",
        "exit_code": 1,
        "failure_class": "unknown",
        "request_id": REQUEST_ID,
        "required_outputs": [
            {
                "bytes": None,
                "missing": True,
                "path": PATH,
                "reason": "worker_terminal_before_output_validation",
                "sha256": "",
            }
        ],
    }
    assert task_store.mark_terminal_failure(
        repo,
        TASK_ID,
        runner=card["runner"],
        substatus="worker_failed",
        evidence=evidence,
        request_id=REQUEST_ID,
        claim_epoch=1,
    ) == (True, "blocked")
    return repo


def _card(repo: Path) -> dict[str, Any]:
    _ready, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT status, card_json FROM tasks WHERE task_id=?", (TASK_ID,)
        ).fetchone()
    finally:
        conn.close()
    card = json.loads(row[1])
    card["status"] = row[0]
    return card


def _rewrite(repo: Path, mutate: Callable[[dict, dict], None]) -> None:
    card = _card(repo)
    card.pop("status")
    failure = card["terminal_failure"]
    mutate(card, failure)
    _ready, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?",
            (json.dumps(card), TASK_ID),
        )
        conn.execute(
            "UPDATE task_events SET payload_json=? "
            "WHERE task_id=? AND event='terminal_failure'",
            (json.dumps(failure), TASK_ID),
        )


def _recover(repo: Path, **kwargs: Any) -> tuple[bool, str]:
    return task_store.recover_blocked_rework(
        repo, TASK_ID, actor="coordinator", feedback_reason=FEEDBACK, **kwargs
    )


def test_no_candidate_predecessor_derives_clean_root(tmp_path: Path) -> None:
    repo = _fixture(tmp_path)

    assert _recover(repo) == (True, "recovered")

    card = _card(repo)
    assert card["status"] == "pending"
    assert "rework_predecessor" not in card
    assert card["recovery_mode"] == "clean_root_no_candidate_terminal_failure"
    authorization = card["clean_root_recovery_authorization"]
    assert authorization["clean_root_derivation"] == "derived:no_candidate"
    assert authorization["predecessor_request_id"] == REQUEST_ID
    assert authorization["changed_path_hashes"] == {}
    assert _recover(repo) == (True, "already_recovered")


def test_explicit_flag_keeps_its_reply_without_derivation_marker(
    tmp_path: Path,
) -> None:
    repo = _fixture(tmp_path)

    assert _recover(repo, clean_root_if_predecessor_missing=True) == (
        True,
        "recovered",
    )

    authorization = _card(repo)["clean_root_recovery_authorization"]
    assert "clean_root_derivation" not in authorization
    assert authorization["recovery_mode"] == (
        "clean_root_no_candidate_terminal_failure"
    )


def test_validation_only_replay_refuses_the_derived_clean_root(
    tmp_path: Path,
) -> None:
    repo = _fixture(tmp_path)

    assert _recover(repo, validation_only_replay=True) == (
        False,
        "clean_root_incompatible_with_validation_only_replay",
    )
    assert _card(repo)["status"] == "blocked"


def test_predecessor_that_changed_paths_never_derives_a_clean_root(
    tmp_path: Path,
) -> None:
    repo = _fixture(tmp_path)
    _rewrite(
        repo,
        lambda _card, failure: failure["evidence"].update(
            changed_paths=[PATH], changed_path_hashes={PATH: "f" * 64}
        ),
    )

    ok, state = _recover(repo)

    assert not ok
    assert state.startswith("retained_terminal_candidate_identity_invalid:")
    assert state != NO_CANDIDATE
    assert _card(repo)["status"] == "blocked"


@pytest.mark.parametrize("mutation", ["hashes_without_paths", "workspace_present",
                                      "launch_request_id", "completed_output"])
def test_no_candidate_defects_keep_todays_refusal(
    tmp_path: Path, mutation: str,
) -> None:
    repo = _fixture(tmp_path)
    if mutation == "hashes_without_paths":
        _rewrite(
            repo,
            lambda _card, failure: failure["evidence"].update(
                changed_path_hashes={PATH: "f" * 64}
            ),
        )
    elif mutation == "workspace_present":
        (repo / ".aiworkhub" / "runtime" / "worktrees" / REQUEST_ID
         / "worktree").mkdir(parents=True)
    elif mutation == "launch_request_id":
        _rewrite(
            repo, lambda card, _failure: card.update(launch_request_id="e" * 32)
        )
    else:
        _rewrite(
            repo,
            lambda _card, failure: failure["evidence"]["required_outputs"][0].update(
                missing=False, bytes=1, sha256="f" * 64
            ),
        )

    assert _recover(repo) == (False, NO_CANDIDATE)
    assert _card(repo)["status"] == "blocked"


def test_live_worker_pid_still_refuses(tmp_path: Path) -> None:
    repo = _fixture(tmp_path)
    _rewrite(
        repo,
        lambda _card, failure: failure["evidence"].update(
            stall_supervisor_pid=os.getpid()
        ),
    )

    assert _recover(repo) == (False, "retained_terminal_candidate_process_live")
    assert _card(repo)["status"] == "blocked"


def test_claim_epoch_mismatch_still_refuses(tmp_path: Path) -> None:
    repo = _fixture(tmp_path)
    _rewrite(repo, lambda card, _failure: card.update(claim_epoch=2))

    assert _recover(repo) == (
        False,
        "retained_terminal_candidate_claim_epoch_invalid",
    )
    assert _card(repo)["status"] == "blocked"


@pytest.mark.parametrize("derived", [True, False])
def test_server_reply_reports_clean_root_only_when_derived(
    monkeypatch: pytest.MonkeyPatch, derived: bool,
) -> None:
    from aiworkhub import core, server

    authorization: dict[str, Any] = {
        "recovery_mode": "clean_root_no_candidate_terminal_failure",
    }
    if derived:
        authorization["clean_root_derivation"] = "derived:no_candidate"
    card = {
        "task_id": TASK_ID,
        "status": "pending",
        "worker_status": "unclaimed",
        "clean_root_recovery_authorization": authorization,
    }

    def recover(task_id: str, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "returncode": 0, "stdout": json.dumps(card), "stderr": ""}

    monkeypatch.setattr(core, "recover_blocked_rework", recover)

    result = server.aiworkhub_task_recover_blocked_rework(TASK_ID, FEEDBACK)

    assert result["ok"] is True
    if derived:
        assert result["clean_root"] == "derived:no_candidate"
    else:
        assert "clean_root" not in result
