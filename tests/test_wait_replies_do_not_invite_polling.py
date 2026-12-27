"""A wait or accept reply never tells an auto-woken manager to poll.

Measured 2026-12-27 over five days of manager seats: 2139 empty callback waits
and 554 accept calls sent again word for word, 365 of them only to read
``validating``. The empty wait now says the Stop hook wakes the session, and the
wake of a detached accept carries the accept's outcome.
"""

from __future__ import annotations

import json

import pytest

from aiworkhub import accept_job, callback_store, core, manager_callback_wait, manager_mailbox, task_store, tool_guard_hook
from aiworkhub import host_validation_stage as hvs

SESSION = "11111111-2222-4333-8444-555555555555"
TASK, REQUEST = "T-WAIT", "r" * 32


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: {"provider": "claude", "session_id": SESSION})
    monkeypatch.setattr(core, "_current_chat_provider", lambda *_a, **_k: "claude")
    monkeypatch.setattr(callback_store, "read_origin_thread", lambda *_a, **_k: SESSION)
    (root / ".claude" / "settings.json").unlink()  # initialize installs the waking Stop hook
    manager_mailbox.clear_mailbox_notice_cache()
    conn = core._canonical_connect()
    try:
        callback_store._ensure_tasks_origin_thread_column(conn)
        callback_store.init_db(conn)
        # an accepted card: a decision-outcome wake is delivered while its task row exists
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, objective, card_json, "
            "created_at, updated_at, origin_thread_id, archived_at) "
            "VALUES(?, 'r', 't', 'finished', 'done', 'high', '', '{}', '2026-12-27', '2026-12-27', ?, '')",
            (TASK, SESSION),
        )
        conn.commit()
    finally:
        conn.close()
    return root


def _arm(root):
    row = {"type": "command", "command": f"python hook.py {tool_guard_hook.WATCH_WAKE_FLAG}", "asyncRewake": True}
    (root / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [row]}]}}), encoding="utf-8")


def _finished_accept(root, outcome):
    directory = accept_job.job_dir(root, REQUEST, TASK)
    directory.mkdir(parents=True)
    hvs._write_json(directory / hvs.RESULT_FILE, {"schema_id": accept_job.RESULT_SCHEMA_ID, "outcome": outcome})
    sent = accept_job.deliver_outcome(TASK, REQUEST, accept_job.job_id(REQUEST, TASK), "token")
    assert sent == {"callback_enqueued": True}
    return directory


def test_an_empty_wait_sends_an_armed_session_back_to_work(repo):
    assert "next" not in core.claude_callback_wait(timeout_seconds=1)
    _arm(repo)
    reply = core.claude_callback_wait(timeout_seconds=1)
    assert reply["status"] == "timeout_no_callback"
    assert reply["next"] == manager_callback_wait.TIMEOUT_NEXT_ARMED


def test_the_backlog_notice_names_the_watcher_only_when_nothing_else_wakes(repo):
    _finished_accept(repo, {"ok": True})
    route = {"provider": "claude", "session_id": SESSION}
    assert "watch_argv" in manager_mailbox.mailbox_notice(repo, route)["next"]
    _arm(repo)
    manager_mailbox.clear_mailbox_notice_cache()
    assert manager_mailbox.mailbox_notice(repo, route)["next"] == "call aiworkhub_manager_callback_wait"


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (
            {"ok": True, "status": "finished", "commit": {"sha": "abc"}, "source_graph_refresh": {"big": "x"}},
            {"ok": True, "status": "finished", "commit": {"sha": "abc"}},
        ),
        (
            {"ok": False, "error": "refused", "host_stage": {"rc": 1}, "accept_phase_seconds": {"a": 1}},
            {"ok": False, "error": "refused", "host_stage": {"rc": 1}},
        ),
    ],
)
def test_the_wake_of_a_detached_accept_carries_its_outcome(repo, outcome, expected):
    directory = _finished_accept(repo, outcome)
    reply = core.claude_callback_wait(timeout_seconds=1)
    (member,) = reply.get("members") or [reply]
    assert member["accept_outcome"] == expected
    assert "review_digest" not in member and "review_digest_error" not in member
    # read-only: the stored result still answers the accept call once
    assert (directory / hvs.RESULT_FILE).exists()


def test_another_wake_keeps_its_review_digest(repo):
    _finished_accept(repo, {"ok": True, "status": "finished"})
    member = {"state": "review_ready", "event_id": "evt-1", "request_id": REQUEST, "task_id": TASK}
    manager_callback_wait._attach_review_digests([member])
    assert "accept_outcome" not in member
    assert "review_digest" in member or "review_digest_error" in member


def test_no_accept_text_asks_for_the_same_call_again():
    for text in (accept_job.VALIDATING_HINT, accept_job.ACCEPT_IN_PROGRESS_HINT):
        assert "accept_outcome" in text and "same parameters" not in text
