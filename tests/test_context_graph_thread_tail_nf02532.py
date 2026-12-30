"""NF-2026-02532: a manager thread keeps every turn in the Context Graph, or says it did not.

A hosted project's manager thread lost its Context Graph tail after event 19. The loop wrote
through ``_manager_event_write`` and dropped silently on four paths: a reused turn key kept
the OLD row, a reply over 64 KiB failed ``invalid_content``, a ``chat_message`` error was
swallowed, and an authority mismatch returned ``ok``. Each is now a recorded failure, and
``manager_loop_service.status`` reports the threads whose indexed turns lag the transcript.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    context_graph,
    core,
    feature_settings,
    manager_ai_tools,
    manager_loop_service,
    storage_registry,
    task_store,
)
from aiworkhub import manager_loop as ml

from test_manager_loop import Harness, _used

WINDOW = 1_000_000
TURN_KEY_RE = re.compile(r"^manager-loop-(?P<session>.+)-turn-(?P<turn>\d+)-(?P<tag>[0-9a-f]{12})$")


def _bind_authority(monkeypatch: pytest.MonkeyPatch, authority: Path) -> None:
    context = SimpleNamespace(authority_repo=authority)
    manager = {"session_id": "fixture", "provider": "fixture"}
    monkeypatch.setattr(manager_ai_tools, "_manager_context", lambda **_kw: (context, manager))
    monkeypatch.setattr(core, "writes_allowed", lambda: True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    result = feature_settings.update(
        root,
        changes={"context_graph": True},
        expected_revision=feature_settings.load(root)["revision"],
    )
    assert result["features"]["context_graph"] is True
    _bind_authority(monkeypatch, root)
    return root


class RealWriterHarness(Harness):
    """The ``Harness`` fake loop, but every turn goes through the production event writer."""

    def __init__(self, root: Path, repo: Path, **options: Any) -> None:
        self.repo = repo
        super().__init__(root, **options)

    def graph_write(self, **fields: Any) -> Any:
        # The orchestrator keeps its fake adapter; the production writer is bound to a
        # real-looking provider because NF-2026-02822 refuses fake/test writers.
        if context_graph.is_test_provider(fields.get("provider")):
            fields["provider"] = "manager_chat"
        self.graph_events.append(dict(fields))
        return ml._manager_event_write(repo=self.repo, **fields)


@pytest.fixture
def harness(tmp_path: Path, repo: Path):
    made = RealWriterHarness(tmp_path, repo)
    yield made
    made.orch.close()


def _database(repo: Path) -> Path:
    registry = storage_registry.load_storage_registry(repo)
    return storage_registry.resolve_database_path(registry, "transcript")


def _rows(repo: Path, thread_id: str | None = None) -> list[sqlite3.Row]:
    con = sqlite3.connect(_database(repo))
    con.row_factory = sqlite3.Row
    try:
        if thread_id is None:
            return con.execute("SELECT * FROM conversation_events ORDER BY event_id").fetchall()
        return con.execute(
            "SELECT * FROM conversation_events WHERE thread_id=? ORDER BY event_id", (thread_id,)
        ).fetchall()
    finally:
        con.close()


def _found(repo: Path, term: str) -> list[dict[str, Any]]:
    result = context_graph.search(repo, term, limit=context_graph.MAX_RESULTS)
    assert result["ok"] is True
    return result["results"]


def _compacting_reply(message: str) -> list[dict[str, Any]]:
    """A completed turn whose provider compacted its own context (NF-2026-02420 pattern)."""
    return [
        {"type": "provider_compacted", "payload": {"trigger": "auto", "pre_tokens": 188_000}},
        # The usage events add their own text; a trailing space keeps the token whole.
        {"type": "assistant_text", "payload": {"text": f"ack: {message} "}},
        *_used(input=1, output=1, context_window=WINDOW, context_fill=0.15),
        {"type": "turn_end", "payload": {}},
    ]


def _converse(harness: RealWriterHarness, turns: int, *, compact_at: int, rotate_after: int) -> dict[str, str]:
    """``turns`` owner messages, one provider compaction and one explicit rotation; token -> session."""
    harness.orch.start("fake", "model-a")
    sent: dict[str, str] = {}
    for number in range(1, turns + 1):
        token = f"umsg{number:03d}z"
        if number == compact_at:
            harness.backends[-1].script.append(_compacting_reply(token))
        result = harness.orch.send(token)
        assert result["ok"] is True, result["errors"]
        sent[token] = result["session_id"]
        if number == rotate_after:
            assert harness.orch.rotate("operator_request")["session"] is not None
            # An operator rotation closes the seat; the next owner message starts a new one.
            harness.orch.start("fake", "model-a")
    return sent


def test_a_long_conversation_with_compaction_and_rotation_is_fully_indexed(harness, repo) -> None:
    sent = _converse(harness, 28, compact_at=9, rotate_after=19)

    sessions = harness.store.sessions()
    assert len(sessions) >= 3, "the compaction and the explicit rotation each started a session"
    assert len(set(sent.values())) >= 3
    for token, session_id in sent.items():
        hits = _found(repo, token)
        assert {(hit["thread_id"], hit["event_type"], hit["role"]) for hit in hits} == {
            (session_id, ml.TURN_EVENT_TYPE, "manager"),
            (session_id, "chat_message", "user"),
            (session_id, "chat_message", "assistant"),
        }, token
    # Every session's whole thread is reachable through get_range.
    for session in sessions:
        rows = _rows(repo, session.session_id)
        ids = [int(row["event_id"]) for row in rows]
        turns = [row for row in rows if row["event_type"] == ml.TURN_EVENT_TYPE]
        # A rotation's handoff request takes a turn number but is no conversation turn.
        handoffs = [e for e in harness.store.events(session.session_id) if e["type"] == "handoff_request"]
        assert len(turns) == session.turn_count - len(handoffs), session.session_id
        if not ids:
            continue
        ranged = context_graph.get_range(
            repo, thread_id=session.session_id, around_event_id=ids[len(ids) // 2],
            before=context_graph.MAX_RANGE_SIDE, after=context_graph.MAX_RANGE_SIDE,
        )
        assert [event["event_id"] for event in ranged["events"]] == ids, session.session_id
    health = manager_loop_service._context_graph_health(repo, harness.store)
    assert health == {
        "enabled": True, "ok": True, "checked": len(sessions), "lagging_count": 0, "lagging": [],
    }


def test_a_turn_number_reused_after_a_restore_keeps_its_new_content(harness, repo) -> None:
    harness.orch.start("fake", "model-a")
    for token in ("first0001z", "second002z", "third003z"):
        assert harness.orch.send(token)["ok"] is True
    session = harness.orch.session
    # A restore or reload that rewinds the counter: the next turn reuses number 2.
    harness.orch._session = dataclasses.replace(session, turn_count=1)
    assert harness.orch.send("reused004z")["ok"] is True

    turns = [row for row in _rows(repo, session.session_id) if row["event_type"] == ml.TURN_EVENT_TYPE]
    assert [row["content"].split("\n")[0] for row in turns] == [
        "first0001z", "second002z", "third003z", "reused004z",
    ]
    for term in ("second002z", "reused004z"):
        assert {hit["event_type"] for hit in _found(repo, term)} == {ml.TURN_EVENT_TYPE, "chat_message"}
    keys = [event["idempotency_key"] for event in harness.graph_events]
    assert len(set(keys)) == len(keys)
    assert [TURN_KEY_RE.fullmatch(key)["turn"] for key in keys] == ["1", "2", "3", "2"]


def test_the_turn_key_names_the_content_and_a_retry_stays_idempotent(harness, repo) -> None:
    harness.orch.start("fake", "model-a")
    harness.orch.send("hello0001z")
    event = harness.graph_events[0]
    match = TURN_KEY_RE.fullmatch(event["idempotency_key"])
    assert match is not None and match["session"] == harness.orch.session.session_id
    assert match["tag"] == hashlib.sha256(event["content"].encode("utf-8")).hexdigest()[:12]

    retried = ml._manager_event_write(repo=repo, **event)

    assert retried["ok"] is True and retried["idempotent"] is True
    assert retried["content_conflict"] is False
    assert "chat_message_errors" not in retried
    assert len(_found(repo, "hello0001z")) == 3


def _event(repo: Path, content: str, **changes: Any) -> dict[str, Any]:
    fields: dict[str, Any] = dict(
        thread_id="thread-nf02532", session_id="session-nf02532", provider="manager_chat",
        role="assistant", event_type="chat_message", content=content,
        source_ref="test:nf02532", idempotency_key="nf02532-conflict-key",
    )
    fields.update(changes)
    return context_graph.append_event(repo, **fields)


def test_a_known_key_with_other_content_is_a_named_conflict_and_never_overwrites(repo) -> None:
    first = _event(repo, "original text")
    assert first["ok"] is True and first["idempotent"] is False

    conflict = _event(repo, "different text")

    assert conflict["ok"] is True and conflict["idempotent"] is True
    assert conflict["content_conflict"] is True
    assert conflict["existing_content_sha256"] == hashlib.sha256(b"original text").hexdigest()
    assert conflict["event_id"] == first["event_id"]
    rows = _rows(repo, "thread-nf02532")
    assert [row["content"] for row in rows] == ["original text"]
    assert rows[0]["content_sha256"] == conflict["existing_content_sha256"]

    same = _event(repo, "original text")

    assert same["ok"] is True and same["idempotent"] is True and same["content_conflict"] is False
    assert [row["content"] for row in _rows(repo, "thread-nf02532")] == ["original text"]


def test_the_turn_writer_records_a_content_conflict_as_a_failed_write(tmp_path: Path) -> None:
    made = Harness(tmp_path)
    try:
        made.graph_result = {"ok": True, "idempotent": True, "content_conflict": True}
        made.orch.start("fake", "model-a")
        result = made.orch.send("hello0001z")
    finally:
        made.orch.close()

    assert result["ok"] is False
    assert result["errors"] == [
        {"source": "context_graph_event_write", "error": "context_graph_content_conflict"}
    ]
    recorded = [e for e in made.store.events(result["session_id"]) if e["type"] == "error"]
    assert [e["payload"] for e in recorded] == result["errors"]


def test_a_reply_over_64_kib_is_stored_clipped_never_dropped(harness, repo) -> None:
    harness.orch.start("fake", "model-a")
    big = "bigtext0001z " + "x" * (context_graph.MAX_CONTENT_BYTES + 4096)
    harness.backends[-1].script.append(
        [{"type": "assistant_text", "payload": {"text": big}}, {"type": "turn_end", "payload": {}}]
    )

    result = harness.orch.send(big)

    assert result["ok"] is True, result["errors"]
    chat = [
        row for row in _rows(repo, result["session_id"]) if row["event_type"] == "chat_message"
    ]
    assert sorted(row["role"] for row in chat) == ["assistant", "user"]
    for row in chat:
        assert row["content"].startswith("bigtext0001z")
        assert len(row["content"].encode("utf-8")) <= context_graph.MAX_CONTENT_BYTES
    user = next(row for row in chat if row["role"] == "user")
    assert user["content"].endswith("[truncated]")
    assert len(_found(repo, "bigtext0001z")) == 3


def test_a_chat_message_write_failure_is_a_turn_error_event(harness, repo, monkeypatch) -> None:
    original = context_graph.append_event

    def failing(repo_arg: Any, **fields: Any) -> dict[str, Any]:
        if fields["event_type"] == "chat_message":
            raise context_graph.ContextGraphError("invalid_content")
        return original(repo_arg, **fields)

    monkeypatch.setattr(context_graph, "append_event", failing)
    harness.orch.start("fake", "model-a")

    result = harness.orch.send("hello0001z")

    assert result["ok"] is False
    assert result["errors"] == [
        {"source": "context_graph_chat_message", "error": "user:invalid_content"},
        {"source": "context_graph_chat_message", "error": "assistant:invalid_content"},
    ]
    recorded = [e["payload"] for e in harness.store.events(result["session_id"]) if e["type"] == "error"]
    assert recorded == result["errors"]
    # The turn row itself still landed.
    assert [row["event_type"] for row in _rows(repo, result["session_id"])] == [ml.TURN_EVENT_TYPE]


def test_an_authority_mismatch_writes_nothing_elsewhere_and_is_a_recorded_error(
    tmp_path: Path, repo: Path, monkeypatch
) -> None:
    other = tmp_path / "other_authority"
    other.mkdir()
    _bind_authority(monkeypatch, other)

    direct = ml._manager_event_write(
        repo=repo, thread_id="thread-nf02532", user_text="hello", assistant_text="hi",
        role="manager", event_type=ml.TURN_EVENT_TYPE, content="hello", source_ref="test:nf02532",
        idempotency_key="nf02532-authority-key",
    )
    assert direct == {"ok": False, "error": "manager_authority_mismatch_skipped"}

    made = RealWriterHarness(tmp_path, repo)
    try:
        made.orch.start("fake", "model-a")
        result = made.orch.send("hello0001z")
    finally:
        made.orch.close()
    assert result["ok"] is False and result["reply"] == "ack: hello0001z"
    assert result["errors"] == [
        {"source": "context_graph_event_write", "error": "manager_authority_mismatch_skipped"}
    ]
    assert list(other.iterdir()) == []
    assert _rows(repo) == []


def test_status_lists_a_session_whose_context_graph_rows_are_gone(harness, repo, monkeypatch) -> None:
    _converse(harness, 6, compact_at=3, rotate_after=5)
    sessions = harness.store.sessions()
    lost = sessions[0]
    indexed = [row for row in _rows(repo, lost.session_id) if row["event_type"] == ml.TURN_EVENT_TYPE]
    assert len(indexed) > 0
    assert manager_loop_service._context_graph_health(repo, harness.store)["lagging"] == []
    con = sqlite3.connect(_database(repo))
    try:
        con.execute("DELETE FROM conversation_events WHERE thread_id=?", (lost.session_id,))
        con.commit()
    finally:
        con.close()

    health = manager_loop_service._context_graph_health(repo, harness.store)

    assert health["ok"] is True and health["checked"] == len(sessions)
    assert health["lagging"] == [
        {"thread_id": lost.session_id, "transcript_turns": len(indexed), "indexed_turns": 0}
    ]
    assert health["lagging_count"] == 1

    # NF-2026-03392: status() no longer carries the health; doctor.diagnose reads it on demand.
    entry = SimpleNamespace(
        orchestrator=SimpleNamespace(session=None, store=harness.store, thinking_display=False),
        queue_lock=threading.Lock(), send_queue=[], last_turn=None, turn_lock=threading.Lock(),
    )
    monkeypatch.setattr(manager_loop_service, "_entry_or_error", lambda _repo: (entry, None))
    monkeypatch.setattr(manager_loop_service, "_wake_status", lambda _entry: {})
    status = manager_loop_service.status(repo)
    assert status["ok"] is True and "context_graph_health" not in status


def test_health_is_one_group_by_over_at_most_50_sessions(harness, repo, monkeypatch) -> None:
    harness.orch.start("fake", "model-a")
    assert harness.orch.send("hello0001z")["ok"] is True
    template = harness.orch.session
    for number in range(60):
        harness.store.save(dataclasses.replace(
            template, session_id=f"bulk-session-{number:04d}", turn_count=1,
            created_at=f"2026-10-01T00:00:{number:02d}+00:00",
        ))
    statements: list[str] = []
    real_connect = context_graph._connect

    def traced(repo_arg: Any, **kwargs: Any):
        con, repo_id = real_connect(repo_arg, **kwargs)
        con.set_trace_callback(statements.append)
        return con, repo_id

    monkeypatch.setattr(context_graph, "_connect", traced)

    health = manager_loop_service._context_graph_health(repo, harness.store)

    assert health["checked"] == 50 and health["lagging_count"] == 50
    assert sum("GROUP BY" in sql for sql in statements) == 1
    assert sum("FROM conversation_events" in sql for sql in statements) == 1
    newest = {f"bulk-session-{number:04d}" for number in range(10, 60)}
    assert {item["thread_id"] for item in health["lagging"]} == newest


def test_health_disabled_and_query_error_never_fail_status(harness, repo, monkeypatch) -> None:
    harness.orch.start("fake", "model-a")
    harness.orch.send("hello0001z")

    def broken(*_args: Any, **_kwargs: Any) -> dict[str, int]:
        raise context_graph.ContextGraphError("canonical_transcript_unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(context_graph, "thread_event_counts", broken)
        failed = manager_loop_service._context_graph_health(repo, harness.store)
    assert failed["ok"] is False and "canonical_transcript_unavailable" in failed["error"]

    current = feature_settings.load(repo)["revision"]
    feature_settings.update(repo, changes={"context_graph": False}, expected_revision=current)
    assert manager_loop_service._context_graph_health(repo, harness.store) == {"enabled": False}


class _CountingStore:
    """The real store, counting how often the health probe reads a session's event log."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self.event_reads = 0

    def sessions(self) -> Any:
        return self._store.sessions()

    def events(self, session_id: str) -> Any:
        self.event_reads += 1
        return self._store.events(session_id)

    def seq_range(self, session_id: str) -> Any:
        # NF-2026-02937: the health memo keys on the log's seq range.
        return self._store.seq_range(session_id)


def _one_failed_turn_then_a_good_one(harness: RealWriterHarness) -> str:
    """Turn 1 raises inside ``_exchange`` (it still uses its number); turn 2 completes."""
    harness.orch.start("fake", "model-a")
    exchange = harness.orch._exchange
    state = {"raised": False}

    def flaky(session: Any, turn: int, message: str) -> Any:
        if not state["raised"]:
            state["raised"] = True
            raise RuntimeError("backend died")
        return exchange(session, turn, message)

    harness.orch._exchange = flaky
    with pytest.raises(RuntimeError, match="backend died"):
        harness.orch.send("failed001z")
    assert harness.orch.session.turn_count == 1
    result = harness.orch.send("good0002z")
    assert result["ok"] is True, result["errors"]
    return result["session_id"]


def test_a_consumed_turn_number_is_not_a_lagging_thread(harness, repo) -> None:
    session_id = _one_failed_turn_then_a_good_one(harness)
    assert harness.orch.session.turn_count == 2
    assert "turn_consumed" in [event["type"] for event in harness.store.events(session_id)]
    counting = _CountingStore(harness.store)

    health = manager_loop_service._context_graph_health(repo, counting)

    assert health == {"enabled": True, "ok": True, "checked": 1, "lagging_count": 0, "lagging": []}
    assert counting.event_reads == 1, "only the session whose rows trail its counter reads events"


def test_a_dropped_write_after_a_consumed_turn_is_still_lagging(harness, repo, monkeypatch) -> None:
    monkeypatch.setattr(ml, "_manager_event_write", lambda **_fields: {"ok": True})
    session_id = _one_failed_turn_then_a_good_one(harness)

    health = manager_loop_service._context_graph_health(repo, harness.store)

    assert health["lagging"] == [{"thread_id": session_id, "transcript_turns": 1, "indexed_turns": 0}]
    assert health["lagging_count"] == 1


def test_a_fully_indexed_session_costs_no_event_reads(harness, repo) -> None:
    harness.orch.start("fake", "model-a")
    for token in ("alpha001z", "beta0002z"):
        assert harness.orch.send(token)["ok"] is True
    counting = _CountingStore(harness.store)

    health = manager_loop_service._context_graph_health(repo, counting)

    assert health["lagging"] == [] and health["checked"] == 1
    assert counting.event_reads == 0
