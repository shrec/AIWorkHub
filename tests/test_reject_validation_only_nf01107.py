"""NF-2026-01107: ``aiworkhub_task_reject_review(validation_only=true)`` replays the candidate.

Re-validating an unchanged candidate after a canonical/base fix used to need a
``failure_category`` (validation_environment or base_drift) that misstated the
cause.  ``validation_only=true`` routes the ``to=pending`` reject straight to the
existing provider-free validation-only replay, whatever the category.  These
tests run the real ``server.aiworkhub_task_reject_review`` and
``core.reject_review`` over a tmp repo; only the replay's recovery call, the
process manager and ``server._launch_task_internal`` are recorders.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    core,
    feature_settings,
    launch_replay_guard,
    process_launcher,
    server,
    task_store,
)
from aiworkhub.learning_commit import FailureCategory  # noqa: E402

NOW = "2026-12-03T00:00:00+00:00"
SESSION_ID = "019f5097-6dbe-7172-870a-945afc5f3bfb"
TASK_ID = "T_NF01107"
REQUEST_ID = "REQ_REVIEWED"
REPLAY_REQUEST_ID = "REQ_REPLAY"
REASON = "canonical main fixed the lane shim; re-validate the same candidate"


def _insert(root: Path) -> None:
    card = {
        "allowed_writes": ["src/aiworkhub/process_launcher.py"],
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {"request_identity": {
                "request_id": REQUEST_ID, "task_id": TASK_ID,
                "runner": "claude_coding", "topic": "coding",
            }},
        },
    }
    conn = sqlite3.connect(task_store.canonical_db_path(root))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id,runner,topic,mode,status,worker_status,priority,"
            "objective,card_json,created_at,updated_at,claimed_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (TASK_ID, "claude_coding", "coding", "solo", "review", "review", "normal",
             "obj", json.dumps(card), NOW, NOW, "claude_coding"),
        )
        conn.commit()
    finally:
        conn.close()


def _reject_events(root: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(task_store.canonical_db_path(root))
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in conn.execute("SELECT * FROM task_events")]
    finally:
        conn.close()
    return [row for row in rows if row["event"] == "reject_review"]


class _Recorder:
    """Records calls and replies as told."""

    def __init__(self, reply: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reply = reply

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append({"args": args, **kwargs})
        return self.reply


class _Manager:
    def __init__(self) -> None:
        self.launch = _Recorder(
            {"ok": True, "provider_launched": False, "request_id": REPLAY_REQUEST_ID}
        )


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    feature_settings.update(root, changes={"context_graph": True}, expected_revision=0)
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setattr(core, "manager_bootstrap", lambda: {
        "ok": True,
        "role": "manager",
        "provider": "codex",
        "repo": str(root),
        "manager_route": {"provider": "codex", "session_id": SESSION_ID, "thread_id": SESSION_ID},
    })
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    # The coordinator token file needs chmod 0600, which the sandbox denies;
    # the capability itself is not what this regression is about.
    monkeypatch.setattr(
        core, "_verify_coordinator_capability", lambda _runner: (True, "test_coordinator")
    )
    monkeypatch.setattr(
        core, "classify_terminal_disposition", lambda _card: FailureCategory.CANDIDATE_CODE
    )
    _insert(root)
    return root


@pytest.fixture
def recovery(monkeypatch) -> _Recorder:
    recorder = _Recorder({"ok": True})
    monkeypatch.setattr(core, "recover_blocked_rework", recorder)
    monkeypatch.setattr(core, "scrub_coordinator_capability_from_environment", lambda: None)
    # NF-2026-02870: the reject re-reads the provider-free replay grant before launch.
    # The real recovery writes that grant on the card; this recorder does not, so the
    # launcher's grant predicate answers as it would once a recovery call has landed.
    monkeypatch.setattr(
        process_launcher,
        "validation_only_replay_authorization",
        lambda _card, task_id: {"task_id": task_id} if recorder.calls else None,
    )
    return recorder


@pytest.fixture
def manager(repo, monkeypatch) -> _Manager:
    """A real ProcessManager whose ``launch`` alone is a recorder."""

    ledger_dir = repo / "process_ledger"
    ledger_dir.mkdir()
    real = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=ledger_dir / "processes.jsonl",
        process_dir=ledger_dir / "requests",
    )
    fake = _Manager()
    monkeypatch.setattr(real, "launch", fake.launch, raising=False)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: real)
    return fake


@pytest.fixture
def launches(monkeypatch) -> _Recorder:
    recorder = _Recorder({"ok": True, "request_id": "REQ_LAUNCHED"})
    monkeypatch.setattr(server, "_launch_task_internal", recorder)
    return recorder


def test_validation_only_reject_starts_one_validation_only_replay(
    repo, recovery, manager, launches
):
    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, validation_only=True
    )

    assert reply["ok"] is True, reply
    assert reply["validation_only"] is True
    # NF-2026-03260: the nameless validation-only reject is pinned as
    # validation_environment, so the replay is reported under that category.
    assert reply["automatic_validation_replay"] == {
        "attempted": True,
        "succeeded": True,
        "reason": "validation_only_replay_started:validation_environment",
        "request_id": REPLAY_REQUEST_ID,
    }
    # The existing validation-only replay path, once, for this exact card.
    assert len(recovery.calls) == 1
    assert recovery.calls[0]["args"] == (TASK_ID,)
    assert recovery.calls[0]["validation_only_replay"] is True
    assert recovery.calls[0]["feedback_reason"]
    assert manager.launch.calls == [{"args": (), "task_id": TASK_ID}]
    # No provider relaunch, and the reject itself landed exactly once.
    assert launches.calls == []
    assert "relaunch" not in reply
    assert len(_reject_events(repo)) == 1


def test_validation_only_with_an_infra_category_replays_exactly_once(
    repo, recovery, manager, launches
):
    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, failure_category="validation_environment",
        validation_only=True,
    )

    assert reply["ok"] is True, reply
    assert len(recovery.calls) == 1
    assert len(manager.launch.calls) == 1
    replay = reply["automatic_validation_replay"]
    assert replay["reason"] == "validation_only_replay_started:validation_environment"


def _assert_nothing_changed(repo: Path, recovery: _Recorder, launches: _Recorder) -> None:
    assert recovery.calls == []
    assert launches.calls == []
    assert _reject_events(repo) == []
    assert task_store.get_task(repo, TASK_ID)["status"] == "review"


@pytest.mark.parametrize("disposition", ["pending", "blocked"])
def test_validation_only_with_relaunch_is_refused_before_anything_changes(
    repo, recovery, manager, launches, disposition
):
    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, to=disposition, validation_only=True, relaunch=True,
    )

    assert reply == {"ok": False, "error": "validation_only_conflicts_with_relaunch"}
    _assert_nothing_changed(repo, recovery, launches)


@pytest.mark.parametrize("disposition", ["blocked", "archived", "superseded"])
def test_validation_only_requires_pending(repo, recovery, manager, launches, disposition):
    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, to=disposition, validation_only=True,
    )

    assert reply == {"ok": False, "error": "validation_only_requires_pending"}
    _assert_nothing_changed(repo, recovery, launches)


def test_without_the_flag_no_replay_is_started(repo, recovery, manager, launches):
    reply = server.aiworkhub_task_reject_review(task_id=TASK_ID, reason=REASON)

    assert reply["ok"] is True, reply
    assert "automatic_validation_replay" not in reply
    assert "validation_only" not in reply
    assert recovery.calls == []
    assert manager.launch.calls == []
    assert launches.calls == []


def test_validation_only_reject_is_not_counted_toward_the_reject_cap(
    repo, recovery, manager, launches
):
    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, validation_only=True
    )

    assert reply["ok"] is True, reply
    events = [json.loads(row["payload_json"]) for row in _reject_events(repo)]
    card = task_store.get_task(repo, TASK_ID)
    assert launch_replay_guard.counted_candidate_code_rejects(
        events, launch_replay_guard.task_contract_identity(card)
    ) == []
