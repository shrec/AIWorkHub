"""NF-2026-02894: session_current_state tells the truth about its own rows."""

from __future__ import annotations

import inspect
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aiworkhub import (
    context_writes,
    core,
    learning_commit_store,
    manager_ai_tools,
    server,
    storage_registry,
    task_store,
    transcript_store,
)
from aiworkhub import worker_ai_tools_mcp as worker_tools

THREAD_ID = "019f5097-6dbe-7172-870a-945afc5f3bfa"
EPISODE_ID = "episode_nf02894"


def _transcript_db(repo: Path) -> Path:
    return storage_registry.resolve_database_path(
        storage_registry.load_storage_registry(repo), "transcript"
    )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    con = sqlite3.connect(_transcript_db(root))
    try:
        con.executescript(
            "DROP TABLE documents_fts; DROP TABLE documents;"
            "CREATE TABLE documents("
            "doc_id INTEGER PRIMARY KEY AUTOINCREMENT,source TEXT NOT NULL,"
            "source_id TEXT NOT NULL,session_id INTEGER,timestamp TEXT,kind TEXT,"
            "speaker TEXT,content TEXT NOT NULL,tags TEXT);"
            "CREATE VIRTUAL TABLE documents_fts USING fts5("
            "content,kind,tags,content='documents',content_rowid='doc_id');"
        )
        con.commit()
    finally:
        con.close()
    # The route the reader resolves: thread id and session id differ, as they do
    # for a Codex chat, whose decisions are stored under the session id.
    monkeypatch.setattr(core, "manager_bootstrap", lambda: {
        "ok": True, "role": "manager", "provider": "codex", "repo": str(root),
        "manager_route": {
            "provider": "codex", "session_id": EPISODE_ID, "thread_id": THREAD_ID,
        },
    })
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    return root


def _insert(repo: Path, *, topic: str, timestamp: str | None, content: str = "durable row") -> None:
    con = sqlite3.connect(_transcript_db(repo))
    try:
        transcript_store.insert_document(
            con, source_id=f"manager:codex:{THREAD_ID}:{topic}", timestamp=timestamp,
            kind="checkpoint", content=content, source="aiworkhub", speaker="manager", tags=topic,
        )
        con.commit()
    finally:
        con.close()


def _ago(**delta: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


def _decide(monkeypatch: pytest.MonkeyPatch, repo: Path, session_id: str, request_id: str) -> None:
    """Record one decision through the real writer, as ``session_id``."""
    monkeypatch.setattr(core, "_manager_chat_seat_identity", lambda: {
        "provider": "codex", "session_id": session_id, "thread_id": THREAD_ID,
    })
    written = learning_commit_store.record_decision_event(
        repo, task_id="T-1", request_id=request_id, decision="rejected",
        changed_path_hashes={f"src/{index:03}.py": "b" * 64 for index in range(20)},
        failure_category="candidate_code",
    )
    assert written["state"] == "applied", written


def _worker_ctx(repo: Path, topic: str) -> worker_tools.WorkerToolContext:
    return worker_tools.WorkerToolContext(
        task_id="TASK-W", runner="codex_worker", topic=topic, request_id="request-w",
        repo=repo, authority_repo=repo, source_graph_targets=(), session_topic=topic,
        audit_ledger_path=None, audit_hmac_key_path=None,
    )


def test_topic_b_write_does_not_refresh_topic_a(repo: Path) -> None:
    written_a = _ago(hours=2)
    _insert(repo, topic="topic-a", timestamp=written_a)
    _insert(repo, topic="topic-b", timestamp=_ago(seconds=1))

    reply = manager_ai_tools.session_current_state(topic="topic-a")

    assert reply["last_write_at"] == written_a
    assert json.loads(reply["content"])["last_write_at"] == written_a
    assert reply["freshness"]["last_write_at"] == written_a
    assert reply["freshness"]["state"] == "current"


@pytest.mark.parametrize(
    ("topic", "match_kind"),
    [("topic-empty", "own_thread"), ("mentioned-topic", "content_substring")],
)
def test_broadened_rows_never_make_an_empty_topic_current(
    repo: Path, monkeypatch: pytest.MonkeyPatch, topic: str, match_kind: str,
) -> None:
    written_b = _ago(seconds=1)
    _insert(repo, topic="topic-b", timestamp=written_b, content="about mentioned-topic")
    if match_kind == "content_substring":
        # Another thread's caller: only the content can match.
        route = core.manager_bootstrap()
        route["manager_route"] = {"provider": "codex", "session_id": "episode_other"}
        monkeypatch.setattr(core, "manager_bootstrap", lambda: route)

    reply = manager_ai_tools.session_current_state(topic=topic)

    assert reply["match_kind"] == match_kind
    assert reply["last_write_at"] == written_b
    assert reply["freshness"]["state"] == "unknown"
    assert reply["freshness"]["age_seconds"] is None
    assert reply["freshness"]["reason"] == f"broadened_match:{match_kind}"
    assert json.loads(reply["content"])["state"] == "unknown"


def test_old_topic_reports_stale_with_age_and_threshold(repo: Path) -> None:
    _insert(repo, topic="topic-a", timestamp=_ago(days=30))
    _insert(repo, topic="topic-b", timestamp=_ago(seconds=1))

    reply = manager_ai_tools.session_current_state(topic="topic-a")

    assert json.loads(reply["content"])["state"] == "stale"
    freshness = reply["freshness"]
    assert freshness["state"] == "stale"
    assert freshness["stale_after_seconds"] == worker_tools.SESSION_STALE_AFTER_SECONDS
    month = 30 * 24 * 60 * 60
    assert month <= freshness["age_seconds"] < month + 3600

    # A delta receipt replaces the content, never the freshness verdict.
    replay = manager_ai_tools.session_current_state(topic="topic-a")
    assert replay["unchanged_reference"] is True
    assert replay["freshness"]["state"] == "stale"


def test_callers_own_review_decisions_appear_newest_first_and_bounded(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert(repo, topic="topic-a", timestamp=_ago(days=30))
    count = worker_tools.SESSION_REVIEW_DECISION_LIMIT + 2
    for index in range(count):
        _decide(monkeypatch, repo, EPISODE_ID, f"R-{index}")
    _decide(monkeypatch, repo, "episode_other", "R-foreign")

    reply = manager_ai_tools.session_current_state(topic="topic-a")

    assert reply["session_id"] == THREAD_ID
    assert [row["request_id"] for row in reply["review_decisions"]] == [
        f"R-{index}" for index in reversed(range(2, count))
    ]
    assert reply["review_decisions_truncated"] is True
    newest = reply["review_decisions"][0]
    assert (newest["decision"], newest["task_id"]) == ("rejected", "T-1")
    assert newest["failure_category"] == "candidate_code"
    # The decisions are fresh; the topic they were read beside still is not.
    assert reply["freshness"]["state"] == "stale"


@pytest.mark.parametrize("timestamp", [None, "", "not-a-time", "9999-01-01T00:00:00+00:00"])
def test_unusable_timestamp_is_never_current(repo: Path, timestamp: str | None) -> None:
    _insert(repo, topic="topic-a", timestamp=timestamp)

    reply = manager_ai_tools.session_current_state(topic="topic-a")

    assert reply["hit_count"] == 1
    assert reply["freshness"]["state"] == "unknown"
    assert reply["freshness"]["age_seconds"] is None
    assert json.loads(reply["content"])["state"] == "unknown"


def test_worker_never_sees_manager_decisions_even_when_ids_are_passed(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _decide(monkeypatch, repo, EPISODE_ID, "R-1")
    context_writes.session_write(
        repo, actor={
            "role": "manager", "actor_id": THREAD_ID, "task_id": "T-1",
            "provider": "codex", "session_id": THREAD_ID,
        },
        action="checkpoint", topic="topic-b", content="another topic",
        idempotency_key="session:nf02894:0001", provenance="worker isolation",
    )

    reply = worker_tools.session_current_state(
        _worker_ctx(repo, "topic-a"),
        decision_source_ids=(f"manager:codex:{EPISODE_ID}:review_decision",),
    )

    assert reply["ok"] is True and reply["hit_count"] == 0
    assert reply["last_write_at"] is None
    assert reply["freshness"]["state"] == "unknown"
    assert "review_decisions" not in reply and "session_id" not in reply


def test_session_id_is_not_a_caller_argument() -> None:
    for surface in (
        manager_ai_tools.session_current_state,
        server.aiworkhub_manager_session_current_state,
    ):
        assert set(inspect.signature(surface).parameters) == {"topic", "limit"}
