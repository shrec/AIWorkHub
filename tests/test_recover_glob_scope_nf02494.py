"""NF-2026-02494: retained-candidate scope accepts glob allowed_writes entries.

``retained_terminal_rework_predecessor`` (shared by ``recover_blocked_rework``
rework / validation_only_replay and both retry paths) refused with
``retained_terminal_candidate_scope_invalid`` a path the launch/finalize scope
gate had admitted under a glob entry.  The scope check now reuses the worker
scope matcher, while ``_write_path_touches`` (collision guard) stays closed on
globs.  The scope check runs before any filesystem check, so the validator is
driven with synthetic terminal evidence and the refusal reason after the scope
gate (``..._workspace_invalid``, the repo is deliberately absent) proves the
scope gate admitted the path.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from aiworkhub import task_store

REQUEST_ID = "c" * 32
SCOPE_INVALID = "retained_terminal_candidate_scope_invalid"
PAST_SCOPE = "retained_terminal_candidate_workspace_invalid"


def _terminal(tmp_path: Path, changed: list[str], allowed: list[str]):
    baseline = {path: "file:664:" + "0" * 64 for path in changed}
    digests = {path: "1" * 64 for path in changed}
    authority = {
        "schema_id": "aiworkhub.python_candidate_authority.v1",
        "sources": [
            {"path": path, "state": "modified", "bytes_sha256": digests[path]}
            for path in changed
        ],
    }
    missing_repo = str(tmp_path / "absent-authority-repo")
    workspace = {
        "request_id": REQUEST_ID,
        "repo": missing_repo,
        "path": str(tmp_path / "absent-worktree"),
        "allowed_writes": list(allowed),
        "parent_baseline": baseline,
        "base_oid": "b" * 40,
        "python_candidate_authority": authority,
    }
    identity = {
        "request_id": REQUEST_ID,
        "task_id": "NF02494_TASK",
        "runner": "codex_worker_test",
        "topic": "needfix_conversion",
        "repo": missing_repo,
        "claim_epoch": 1,
        "allowed_writes": list(allowed),
        "parent_baseline": baseline,
        "base_oid": "b" * 40,
    }
    review = {
        "request_id": REQUEST_ID,
        "claim_epoch": 1,
        "evidence": {
            "changed_paths": list(changed),
            "changed_path_hashes": digests,
            "request_identity": identity,
            "workspace": workspace,
            "python_candidate_authority": authority,
        },
    }
    card = {
        "runner": "codex_worker_test",
        "topic": "needfix_conversion",
        "claim_epoch": 1,
        "launch_request_id": REQUEST_ID,
        "allowed_writes": list(allowed),
    }
    return card, review


def _validate(tmp_path: Path, changed: list[str], allowed: list[str]) -> str:
    card, review = _terminal(tmp_path, changed, allowed)
    descriptor, reason = task_store.retained_terminal_rework_predecessor(
        tmp_path,
        "NF02494_TASK",
        card,
        terminal_event="terminal_review",
        terminal_review=review,
        terminal_runner="codex_worker_test",
        committed_drift_proof={},
    )
    assert descriptor is None
    return reason


def test_retained_path_matched_by_glob_entry_passes_scope_gate(tmp_path: Path) -> None:
    reason = _validate(tmp_path, ["src/pkg/mod_new.py"], ["src/pkg/mod_*.py"])
    assert reason == PAST_SCOPE


def test_retained_path_not_matching_any_entry_is_still_refused(tmp_path: Path) -> None:
    reason = _validate(
        tmp_path, ["src/pkg/other.py"], ["src/pkg/mod_*.py", "tests/test_x.py"]
    )
    assert reason == SCOPE_INVALID


def test_glob_does_not_cross_path_segments(tmp_path: Path) -> None:
    reason = _validate(tmp_path, ["src/pkg/sub/mod_new.py"], ["src/pkg/mod_*.py"])
    assert reason == SCOPE_INVALID


@pytest.mark.parametrize(
    ("path", "allowed", "expected"),
    [
        ("src/pkg/mod_new.py", ["src/pkg/mod_*.py"], True),
        ("src/pkg/mod_new.py", ["src/pkg/mod_new.py"], True),
        ("src/pkg/mod_new.py", ["src/pkg/"], True),
        ("src/pkg/other.py", ["src/pkg/mod_*.py"], False),
        ("src/pkg/mod_new.py", [], False),
        ("src/pkg/mod_new.py", [7, None], False),
        ("/src/pkg/mod_new.py", ["*"], False),
        ("src/../pkg/mod_new.py", ["src/*/mod_new.py"], False),
        ("src\\pkg\\mod_new.py", ["src/pkg/mod_*.py"], False),
        ("", ["*"], False),
        (None, ["*"], False),
    ],
)
def test_candidate_path_in_scope(path: object, allowed: list[object], expected: bool) -> None:
    assert task_store._candidate_path_in_scope(path, allowed) is expected


def test_write_path_touches_still_fails_closed_on_globs() -> None:
    assert task_store._write_path_touches("src/pkg/mod_*.py", "src/pkg/mod_new.py") is False
    assert task_store._write_path_touches("src/pkg/mod_new.py", "src/pkg/mod_*.py") is False
    assert task_store._write_path_touches("src/pkg/", "src/pkg/mod_new.py") is True
    assert task_store._write_path_touches("src/pkg/mod_new.py", "src/pkg/mod_new.py") is True


def test_colon_paths_are_refused_even_when_a_glob_matches() -> None:
    # Drive-relative (escapes the workspace on Windows) and NTFS ADS shapes.
    assert task_store._candidate_path_in_scope("C:evil.py", ["*.py"]) is False
    assert task_store._candidate_path_in_scope("src/pkg/mod_a:b.py", ["src/pkg/*.py"]) is False


E2E_TASK_ID = "NF02494_GLOB_RECOVERY"
E2E_RUNNER = "codex_worker_test"
E2E_TOPIC = "needfix_conversion"
E2E_PATH = "src/pkg/mod_a.py"
E2E_ALLOWED = ["src/pkg/*.py"]


def _blocked_glob_scoped_candidate(tmp_path: Path) -> Path:
    """A blocked card whose retained terminal_failure candidate sits under a glob.

    Mirrors ``_retained_terminal_failure_fixture`` in
    tests/test_blocked_rework_recovery.py: recover_blocked_rework synthesizes
    the predecessor through ``retained_terminal_rework_predecessor``, whose
    scope gate is the one under test.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    request_id = "a" * 32
    workspace = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
    baseline = repo.joinpath(*E2E_PATH.split("/"))
    baseline.parent.mkdir(parents=True)
    baseline.write_bytes(b"baseline\n")
    baseline_token = "file:664:" + hashlib.sha256(baseline.read_bytes()).hexdigest()
    candidate = workspace.joinpath(*E2E_PATH.split("/"))
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"retained candidate\n")
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    authority = {
        "schema_id": "aiworkhub.python_candidate_authority.v1",
        "sources": [{"path": E2E_PATH, "state": "modified", "bytes_sha256": digest}],
    }
    workspace_metadata = {
        "request_id": request_id,
        "repo": str(repo),
        "path": str(workspace),
        "allowed_writes": list(E2E_ALLOWED),
        "parent_baseline": {E2E_PATH: baseline_token},
        "base_oid": "b" * 40,
        "python_candidate_authority": authority,
    }
    evidence = {
        "required_outputs": [],
        "changed_paths": [E2E_PATH],
        "changed_path_hashes": {E2E_PATH: digest},
        "request_identity": {
            "request_id": request_id,
            "task_id": E2E_TASK_ID,
            "runner": E2E_RUNNER,
            "topic": E2E_TOPIC,
            "repo": str(repo),
            "claim_epoch": 1,
            "allowed_writes": list(E2E_ALLOWED),
            "parent_baseline": {E2E_PATH: baseline_token},
            "base_oid": "b" * 40,
        },
        "workspace": workspace_metadata,
        "python_candidate_authority": authority,
    }
    card = {
        "task_id": E2E_TASK_ID,
        "runner": E2E_RUNNER,
        "topic": E2E_TOPIC,
        "allowed_writes": list(E2E_ALLOWED),
        "required_outputs": [],
        "claim_epoch": 1,
        "launch_request_id": request_id,
    }
    now = "2026-12-07T00:00:00+00:00"
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, claimed_at, "
            "started_at) VALUES (?, ?, ?, 'processing', 'in_progress', '', '', ?, ?, ?, ?, ?, ?)",
            (E2E_TASK_ID, E2E_RUNNER, E2E_TOPIC, json.dumps(card), now, now, E2E_RUNNER, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    assert task_store.mark_terminal_failure(
        repo,
        E2E_TASK_ID,
        runner=E2E_RUNNER,
        substatus="finalize_failed",
        evidence=evidence,
        request_id=request_id,
        claim_epoch=1,
    ) == (True, "blocked")
    return repo


@pytest.mark.parametrize("validation_only_replay", [False, True])
def test_recover_blocked_rework_admits_glob_scoped_retained_candidate(
    tmp_path: Path, validation_only_replay: bool
) -> None:
    repo = _blocked_glob_scoped_candidate(tmp_path)
    assert task_store.recover_blocked_rework(
        repo,
        E2E_TASK_ID,
        actor="coordinator",
        feedback_reason="NeedFix: recover glob-scoped candidate",
        validation_only_replay=validation_only_replay,
    ) == (True, "recovered")
    card = task_store.get_task(repo, E2E_TASK_ID)
    assert card is not None
    assert card["status"] == "pending"
    assert card["allowed_writes"] == E2E_ALLOWED
    assert card["rework_predecessor"]["changed_paths"] == [E2E_PATH]
    if validation_only_replay:
        assert card["validation_only_replay_authorization"]["next_claim_epoch"] == 2
    else:
        assert "validation_only_replay_authorization" not in card
