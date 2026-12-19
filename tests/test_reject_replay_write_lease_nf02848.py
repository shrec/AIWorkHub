"""NF-2026-02848: the automatic reject replay and its learning close-out survive a
``WriteLeaseTimeout`` under load.

Measured: ``recovery_raised:WriteLeaseTimeout`` left the card pending with no
replay and no retry path, and the learning close-out failed the same way.  Only
``WriteLeaseTimeout`` is retried (bounded); a replay that still cannot start is
recorded as ``replay_owed`` on the card, which the validation-only recovery
consumes and clears.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core, db_writer, process_launcher, server, task_store, worker_workspace

TASK_ID = "NF-2026-02848-card"
TOPIC = "reject_replay_write_lease"
_CATEGORY = "validation_environment"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A task store with no git history: nothing here needs a candidate workspace."""
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    task_store.initialize_repository(root)
    return root


def _insert_blocked(repo_root: Path, card: dict[str, Any]) -> None:
    _readiness, db_path = task_store._require_ready(repo_root)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, "
            "card_json, created_at, updated_at) "
            "VALUES (?, 'codex', ?, 'blocked', 'blocked', ?, 'now', 'now')",
            (TASK_ID, TOPIC, json.dumps(card, sort_keys=True)),
        )
        conn.commit()
    finally:
        conn.close()


def _timeout() -> db_writer.WriteLeaseTimeout:
    return db_writer.WriteLeaseTimeout("task_queue.sqlite", 1.0, 1.0)


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core, "WRITE_LEASE_RETRY_BACKOFF_S", 0.0)


class _Manager:
    def __init__(self) -> None:
        self.launches = 0

    def launch(self, **_kwargs: Any) -> dict[str, Any]:
        self.launches += 1
        return {"ok": True, "provider_launched": False, "request_id": "a" * 32}


def _install(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[Any]
) -> tuple[list[int], _Manager]:
    calls: list[int] = []
    manager = _Manager()

    def recover(*_a: Any, **_k: Any) -> dict[str, Any]:
        calls.append(1)
        outcome = outcomes[min(len(calls), len(outcomes)) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(core, "recover_blocked_rework", recover)
    monkeypatch.setattr(core, "scrub_coordinator_capability_from_environment", lambda: None)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    return calls, manager


def test_timeout_on_first_attempt_then_success_starts_the_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, manager = _install(monkeypatch, [_timeout(), {"ok": True}])

    report = server._automatic_validation_replay(TASK_ID, _CATEGORY, {})

    assert len(calls) == 2 and manager.launches == 1
    assert report["succeeded"] is True and report["attempted"] is True
    assert report["reason"] == f"validation_only_replay_started:{_CATEGORY}"
    assert "state" not in report


def test_timeout_on_every_attempt_records_replay_owed_and_reports_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, manager = _install(monkeypatch, [_timeout()])
    recorded: list[dict[str, Any]] = []

    def record(task_id: str, *, category: str, feedback_reason: str) -> dict[str, Any]:
        owed = {"category": category, "reason_identity": {"bytes": 1}, "at": "now"}
        recorded.append({"task_id": task_id, **owed})
        return {"ok": True, core.REPLAY_OWED_KEY: owed}

    monkeypatch.setattr(core, "record_replay_owed", record)

    report = server._automatic_validation_replay(TASK_ID, _CATEGORY, {})

    assert len(calls) == core.WRITE_LEASE_RETRY_ATTEMPTS and manager.launches == 0
    assert report["succeeded"] is False
    assert report["state"] == "replay_owed"
    assert report["reason"].startswith("replay_owed:recovery_raised:WriteLeaseTimeout")
    assert report["replay_owed"]["category"] == _CATEGORY
    assert [entry["task_id"] for entry in recorded] == [TASK_ID]


def test_unrecordable_replay_owed_is_not_claimed(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, [_timeout()])
    monkeypatch.setattr(
        core,
        "record_replay_owed",
        lambda *_a, **_k: {"ok": False, "error": "replay_owed_not_recorded:WriteLeaseTimeout"},
    )

    report = server._automatic_validation_replay(TASK_ID, _CATEGORY, {})

    assert report["state"] == "replay_not_started" and report["replay_owed"] is None
    assert "replay_owed_not_recorded:WriteLeaseTimeout" in report["reason"]


def test_timeout_after_the_recovery_committed_is_not_retried_or_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _calls, manager = _install(monkeypatch, [{"ok": True}])
    calls: list[int] = []
    recorded: list[int] = []

    def commits_then_times_out(*_a: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(1)
        kwargs["infra_reject_preimage_out"]["card_json"] = "{}"
        raise _timeout()

    monkeypatch.setattr(core, "recover_blocked_rework", commits_then_times_out)
    monkeypatch.setattr(core, "record_replay_owed", lambda *_a, **_k: recorded.append(1))

    report = server._automatic_validation_replay(TASK_ID, _CATEGORY, {})

    assert len(calls) == 1 and recorded == [] and manager.launches == 0
    assert report["succeeded"] is False
    assert report["reason"] == "recovery_raised:WriteLeaseTimeout:after_commit"
    assert report["state"] == "replay_not_started" and report["replay_owed"] is None


def test_any_other_exception_is_not_retried_and_reported_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, manager = _install(monkeypatch, [RuntimeError("boom")])

    report = server._automatic_validation_replay(TASK_ID, _CATEGORY, {})

    assert len(calls) == 1 and manager.launches == 0
    assert report == {
        "attempted": True,
        "succeeded": False,
        "reason": "recovery_raised:RuntimeError",
        "request_id": None,
    }


def test_retry_helper_stops_at_the_bound_and_passes_other_errors_through() -> None:
    seen: list[int] = []

    def always_times_out() -> None:
        seen.append(1)
        raise _timeout()

    with pytest.raises(db_writer.WriteLeaseTimeout):
        core.retry_on_write_lease_timeout(always_times_out)
    assert len(seen) == core.WRITE_LEASE_RETRY_ATTEMPTS

    def broken() -> None:
        raise ValueError("not a lease problem")

    with pytest.raises(ValueError):
        core.retry_on_write_lease_timeout(broken)


def test_total_backoff_bound_caps_the_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core, "WRITE_LEASE_RETRY_BACKOFF_S", 10.0)
    monkeypatch.setattr(core, "WRITE_LEASE_RETRY_TOTAL_BACKOFF_BOUND_S", 1.0)
    slept: list[float] = []
    monkeypatch.setattr(core.time, "sleep", slept.append)
    seen: list[int] = []

    def always_times_out() -> None:
        seen.append(1)
        raise _timeout()

    with pytest.raises(db_writer.WriteLeaseTimeout):
        core.retry_on_write_lease_timeout(always_times_out)
    assert len(seen) == 1 and slept == []


# --- replay_owed on the stored card is consumed by the validation-only recovery ---


_PREDECESSOR = "b" * 32


def _owed_card_repo(repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The row a default infrastructure reject really leaves: pending, unclaimed,
    with its disposition pinning a retained predecessor worktree on disk."""
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(repo_root.parent / "worktrees"))
    monkeypatch.setattr(core, "repo_root", lambda: repo_root)
    monkeypatch.setattr(core, "_verified_manager_actor", lambda: core.CODEX_RUNNER)
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *_a, **_k: None)
    monkeypatch.setattr(core, "_validation_replay_predecessor_gate_missing", lambda *_a, **_k: False)
    monkeypatch.setattr(core, "_reconcile_retained_workspaces", lambda result: result)
    workspace = (
        worker_workspace.configured_worktree_root(repo_root) / _PREDECESSOR / "worktree"
    )
    workspace.mkdir(parents=True)
    candidate = b"candidate\n"
    (workspace / "out.txt").write_bytes(candidate)
    card = {
        "task_id": TASK_ID,
        "topic": TOPIC,
        "runner": "codex",
        "status": "pending",
        "worker_status": "unclaimed",
        "claim_epoch": 1,
        "allowed_writes": ["out.txt"],
        "rework_predecessor": {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "request_id": _PREDECESSOR,
            "task_id": TASK_ID,
            "claim_epoch": 1,
            "workspace": {
                "request_id": _PREDECESSOR,
                "repo": str(repo_root),
                "path": str(workspace.resolve()),
            },
            "changed_path_hashes": {"out.txt": hashlib.sha256(candidate).hexdigest()},
        },
        "rejection_disposition": {
            "schema_id": "aiworkhub.rejection_disposition.v1",
            "to": "pending",
            "failure_category": _CATEGORY,
            "request_id": _PREDECESSOR,
        },
    }
    assert task_store._infra_reject_replay_refusal(card, "pending") is None
    _insert_blocked(repo_root, card)
    predecessor = card["rework_predecessor"]
    identity = {"request_id": _PREDECESSOR, "repo": str(repo_root)}
    # The predecessor's own terminal review, which the replay is checked against.
    terminal = {
        "substatus": "validation_failed",
        "runner": "codex",
        "request_id": _PREDECESSOR,
        "task_id": TASK_ID,
        "claim_epoch": 1,
        "recorded_at": "now",
        "evidence": {
            "request_id": _PREDECESSOR,
            "error": "validation_sandbox_launch_failed",
            "changed_path_hashes": predecessor["changed_path_hashes"],
            "request_identity": {**identity, "task_id": TASK_ID},
            "workspace": {**identity, "path": predecessor["workspace"]["path"]},
        },
    }
    _readiness, db_path = task_store._require_ready(repo_root)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE tasks SET status='pending', worker_status='unclaimed' WHERE task_id=?",
            (TASK_ID,),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_review', 'codex', ?, 'now')",
            (TASK_ID, json.dumps(terminal, sort_keys=True)),
        )
        conn.commit()
    finally:
        conn.close()


def _stored(repo_root: Path) -> dict[str, Any]:
    card = task_store.get_task(repo_root, TASK_ID)
    assert card is not None
    return card


def _record_owed(feedback_reason: str = "why") -> None:
    recorded = core.record_replay_owed(
        TASK_ID, category=_CATEGORY, feedback_reason=feedback_reason
    )
    assert recorded["ok"] is True


def test_replay_owed_is_recorded_on_the_card_then_cleared(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _owed_card_repo(repo, monkeypatch)

    _record_owed()

    card = _stored(repo)
    owed = card[core.REPLAY_OWED_KEY]
    assert owed["category"] == _CATEGORY and owed["at"]
    assert owed["reason_identity"]["bytes"] == len(b"why")
    assert card["status"] == "pending"

    assert core.clear_replay_owed(TASK_ID) == {"ok": True, "cleared": True}
    assert core.REPLAY_OWED_KEY not in _stored(repo)
    assert core.clear_replay_owed(TASK_ID) == {"ok": True, "cleared": False}


def test_validation_only_recovery_consumes_replay_owed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _owed_card_repo(repo, monkeypatch)
    _record_owed()

    result = core.recover_blocked_rework(TASK_ID, validation_only_replay=True)

    assert result["ok"] is True, result.get("stderr")
    assert result["replay_owed_cleared"] == {"ok": True, "cleared": True}
    stored = _stored(repo)
    assert core.REPLAY_OWED_KEY not in stored
    assert stored["validation_only_replay_authorization"]["predecessor_request_id"] == _PREDECESSOR


def test_pending_card_without_replay_owed_is_still_not_blocked(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _owed_card_repo(repo, monkeypatch)

    result = core.recover_blocked_rework(TASK_ID, validation_only_replay=True)

    assert result["ok"] is False
    assert "not_blocked:current=pending" in result["stderr"]
    assert "validation_only_replay_authorization" not in _stored(repo)


def test_undoing_a_failed_launch_keeps_replay_owed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _owed_card_repo(repo, monkeypatch)
    _record_owed()
    preimage: dict[str, Any] = {}

    result = core.recover_blocked_rework(
        TASK_ID, validation_only_replay=True, infra_reject_preimage_out=preimage
    )
    assert result["ok"] is True, result.get("stderr")
    assert core.REPLAY_OWED_KEY not in _stored(repo)
    preimage["recovered_claim_epoch"] = _stored(repo)["claim_epoch"]

    assert task_store.undo_infra_reject_replay(repo, TASK_ID, preimage=preimage) == (
        True,
        "restored",
    )

    assert _stored(repo)[core.REPLAY_OWED_KEY]["category"] == _CATEGORY


# --- the reject receipt states the real replay state ---


def test_reject_receipt_reports_replay_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    rejected = {
        "task_id": TASK_ID,
        "status": "pending",
        "worker_status": "unclaimed",
        "rejection_disposition": {"failure_category": _CATEGORY, "request_id": "p" * 32},
    }
    owed_report = {
        "attempted": True,
        "succeeded": False,
        "reason": "replay_owed:recovery_raised:WriteLeaseTimeout",
        "request_id": None,
        "state": "replay_owed",
        "replay_owed": {"category": _CATEGORY},
    }
    monkeypatch.setattr(
        core,
        "reject_review",
        lambda **_k: {"ok": True, "returncode": 0, "stdout": json.dumps(rejected), "stderr": ""},
    )
    monkeypatch.setattr(
        core,
        "show_task",
        lambda _task_id: {"ok": True, "returncode": 0, "stdout": json.dumps(rejected)},
    )
    monkeypatch.setattr(
        server,
        "_reject_review_receipt_fields",
        lambda *_a, **_k: {"to": "pending", "failure_category": _CATEGORY, "request_id": "p" * 32},
    )
    monkeypatch.setattr(server, "_with_learning_closeout", lambda receipt, **_k: receipt)
    monkeypatch.setattr(server, "_attach_reviewer_process_cancellation", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_automatic_validation_replay", lambda *_a, **_k: dict(owed_report))

    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason="sandbox launch failed", to="pending", failure_category=_CATEGORY
    )

    assert reply["automatic_validation_replay"] == owed_report
    assert reply["replay_state"] == "replay_owed"
    assert reply["replay_owed"] == {"category": _CATEGORY}


# --- the learning close-out ---


def _closeout(receipt: dict[str, Any]) -> dict[str, Any]:
    return server._with_learning_closeout(
        receipt,
        task_id=TASK_ID,
        request_id="r" * 32,
        lesson_candidate="a lesson",
        promote_ai_memory=False,
        extra_evidence_ids=None,
        no_new_lesson_reason=None,
        skip_unresolved=True,
    )


def test_learning_closeout_retries_a_write_lease_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies: list[Any] = [_timeout(), {"ok": True, "committed": True}]
    calls: list[int] = []

    def commit(**_k: Any) -> dict[str, Any]:
        calls.append(1)
        reply = replies[len(calls) - 1]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(server, "aiworkhub_manager_learning_commit", commit)

    receipt = _closeout({"ok": True, "learning_commit_owed": {"request_id": "r" * 32}})

    assert len(calls) == 2
    assert receipt["learning_commit"] == {"ok": True, "committed": True}


def test_learning_closeout_that_never_gets_the_lease_keeps_commit_owed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def commit(**_k: Any) -> dict[str, Any]:
        calls.append(1)
        raise _timeout()

    monkeypatch.setattr(server, "aiworkhub_manager_learning_commit", commit)

    owed = {"request_id": "r" * 32}
    receipt = _closeout({"ok": True, "learning_commit_owed": owed})

    assert len(calls) == core.WRITE_LEASE_RETRY_ATTEMPTS
    assert receipt["learning_commit"] == {
        "ok": False,
        "error": "learning_closeout_failed:WriteLeaseTimeout",
    }
    assert receipt["learning_commit_owed"] == owed and receipt["ok"] is True


def test_learning_closeout_does_not_retry_other_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def commit(**_k: Any) -> dict[str, Any]:
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(server, "aiworkhub_manager_learning_commit", commit)

    receipt = _closeout({"ok": True, "learning_commit_owed": {"request_id": "r" * 32}})

    assert len(calls) == 1
    assert receipt["learning_commit"]["error"] == "learning_closeout_failed:RuntimeError"
