"""NF-2026-03008: a forked/resumed Claude session's copied history is stored once.

Claude copies the prior history into a resumed or forked session file with the
same message ``uuid`` and a new ``sessionId``.  Capture keyed the idempotency
digest by session, so every copied message was appended again under the new
thread and Context Graph search returned it twice.  These tests pin that a copy
is now idempotent by uuid, that a genuinely new message is still captured, and
that copies already stored are removed by an idempotent, index-consistent repair.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiworkhub import context_capture, context_graph, feature_settings, task_store


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    result = feature_settings.update(
        repo,
        changes={"context_graph": True},
        expected_revision=feature_settings.load(repo)["revision"],
    )
    assert result["features"]["context_graph"] is True
    return repo


def _record(uuid: str, session: str, role: str, text: str, second: int) -> dict[str, Any]:
    return {
        "type": role,
        "uuid": uuid,
        "sessionId": session,
        "timestamp": f"2026-12-01T00:00:{second:02d}Z",
        "message": {"role": role, "content": text},
    }


def _history(session: str) -> list[dict[str, Any]]:
    return [
        _record("u1", session, "user", "forkalpha first question", 0),
        _record("a1", session, "assistant", "forkbeta first answer", 1),
    ]


def _rows(repo: Path, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    con, _repo_id = context_graph._connect(repo, read_only=True)
    try:
        return [tuple(row) for row in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def _legacy_append(repo: Path, uuid: str, session: str, role: str, text: str) -> int:
    """Store a row exactly as capture did before the fix: session-keyed, no uuid dedupe."""
    result = context_graph.append_event(
        repo,
        thread_id=session,
        session_id=session,
        provider="claude",
        role=role,
        event_type="chat_message",
        content=text,
        source_ref=f"claude_transcript:{uuid}",
        idempotency_key=context_capture.claude_idempotency_key(session, uuid),
        metadata={"manager_only": True, "session_id": session, "item_id": uuid},
    )
    assert result["ok"] and not result["idempotent"]
    return int(result["event_id"])


def _snapshot(repo: Path) -> dict[str, Any]:
    return {
        "events": _rows(repo, "SELECT event_id,event_uid,thread_id,source_ref FROM conversation_events ORDER BY event_id"),
        "fts": _rows(repo, "SELECT rowid,event_uid FROM conversation_events_fts ORDER BY rowid"),
        "edges": sorted(_rows(repo, "SELECT edge_id,src_node_id,relation,dst_node_id,source_event_id FROM context_edges")),
        "nodes": sorted(_rows(repo, "SELECT node_id,source_event_id FROM context_nodes")),
        "refs": sorted(_rows(repo, "SELECT kind,ref FROM context_last_search_refs")),
    }


def test_fork_copy_is_idempotent_and_new_message_is_captured(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    first = context_capture.capture_claude_records(repo, _history("sess-a"))
    assert (first["captured"], first["idempotent"]) == (2, 0)
    before = _rows(repo, "SELECT event_id,event_uid,thread_id,occurred_at FROM conversation_events ORDER BY event_id")

    # The resumed session repeats u1/a1 under a new sessionId and adds one new message.
    resumed = [*_history("sess-b"), _record("u3", "sess-b", "user", "forkgamma resumed question", 5)]
    second = context_capture.capture_claude_records(repo, resumed)
    assert (second["seen"], second["captured"], second["idempotent"]) == (3, 1, 2)

    rows = _rows(repo, "SELECT event_id,event_uid,thread_id,occurred_at FROM conversation_events ORDER BY event_id")
    assert rows[:2] == before  # first-seen events and their thread unchanged
    assert len(rows) == 3
    assert _rows(repo, "SELECT thread_id FROM conversation_events WHERE source_ref=?", ("claude_transcript:u3",)) == [
        ("sess-b",)
    ]
    assert context_graph.search(repo, "forkalpha")["count"] == 1
    assert context_graph.search(repo, "forkgamma")["count"] == 1

    # Same-session replay stays idempotent by its own key.
    replay = context_capture.capture_claude_records(repo, _history("sess-a"))
    assert (replay["captured"], replay["idempotent"]) == (0, 2)
    assert len(_rows(repo, "SELECT event_id FROM conversation_events")) == 3


def test_repair_keeps_lowest_event_and_leaves_consistent_indexes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    kept_u1 = _legacy_append(repo, "u1", "sess-a", "user", "forkalpha first question")
    kept_a1 = _legacy_append(repo, "a1", "sess-a", "assistant", "forkbeta first answer")
    copy_u1 = _legacy_append(repo, "u1", "sess-b", "user", "forkalpha first question")
    copy_a1 = _legacy_append(repo, "a1", "sess-b", "assistant", "forkbeta first answer")
    new_u3 = _legacy_append(repo, "u3", "sess-b", "user", "forkgamma resumed question")
    # Another provider's row with the same ref is not a Claude copy and stays.
    other = context_graph.append_event(
        repo, thread_id="other", session_id="other", provider="codex", role="user",
        event_type="chat_message", content="forkdelta unrelated", source_ref="claude_transcript:u1",
        idempotency_key="other-provider-u1",
    )
    hits = context_graph.search(repo, "forkalpha")
    assert hits["count"] == 2  # the defect: one message, two hits
    assert context_graph.record_query_telemetry(repo, operation="search", result=hits)
    removed_uids = {
        str(uid) for (uid,) in _rows(
            repo, "SELECT event_uid FROM conversation_events WHERE event_id IN (?,?)", (copy_u1, copy_a1)
        )
    }

    result = context_graph.remove_claude_fork_duplicates(repo)
    assert result["ok"] and result["removed_events"] == 2

    events = _rows(repo, "SELECT event_id,thread_id FROM conversation_events ORDER BY event_id")
    assert events == [
        (kept_u1, "sess-a"), (kept_a1, "sess-a"), (new_u3, "sess-b"), (int(other["event_id"]), "other")
    ]
    assert context_graph.search(repo, "forkalpha")["count"] == 1
    assert context_graph.search(repo, "forkbeta")["count"] == 1
    assert context_graph.search(repo, "forkgamma")["count"] == 1

    # No dangling FTS row, edge, node or last-search ref.
    snap = _snapshot(repo)
    event_ids = {row[0] for row in snap["events"]}
    assert {row[0] for row in snap["fts"]} == event_ids
    assert {row[4] for row in snap["edges"]} <= event_ids
    assert {row[1] for row in snap["nodes"]} <= event_ids
    removed_nodes = {f"event:{uid}" for uid in removed_uids}
    assert not [e for e in snap["edges"] if e[1] in removed_nodes or e[3] in removed_nodes]
    assert not [n for n in snap["nodes"] if n[0] in removed_nodes]
    assert all(int(ref) in event_ids for kind, ref in snap["refs"] if kind == "event")
    assert not [ref for kind, ref in snap["refs"] if kind == "node" and ref in removed_nodes]

    # The projection equals a from-scratch rebuild of the remaining ledger.
    assert context_graph.rebuild_projection(repo)["ok"]
    rebuilt = _snapshot(repo)
    assert rebuilt["edges"] == snap["edges"]
    assert rebuilt["nodes"] == snap["nodes"]

    # A second run changes nothing.
    again = context_graph.remove_claude_fork_duplicates(repo)
    assert again["ok"] and again["removed_events"] == 0
    assert _snapshot(repo) == rebuilt
    meta = _rows(repo, "SELECT value FROM context_projection_meta WHERE key=?", (context_graph.FORK_DUPLICATE_META_KEY,))
    third = context_graph.remove_claude_fork_duplicates(repo)
    assert third["removed_events"] == 0
    assert _snapshot(repo) == rebuilt
    assert _rows(repo, "SELECT value FROM context_projection_meta WHERE key=?", (context_graph.FORK_DUPLICATE_META_KEY,)) == meta


def test_repair_examines_events_after_its_mark_and_a_bad_mark_rescans(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _legacy_append(repo, "u1", "sess-a", "user", "forkalpha first question")
    assert context_graph.remove_claude_fork_duplicates(repo)["removed_events"] == 0
    _legacy_append(repo, "u1", "sess-b", "user", "forkalpha first question")
    assert context_graph.remove_claude_fork_duplicates(repo)["removed_events"] == 1

    # An unreadable mark is no mark: the whole ledger is examined, never a copy missed.
    _legacy_append(repo, "u1", "sess-c", "user", "forkalpha first question")
    con, _repo_id = context_graph._connect(repo)
    try:
        con.execute(
            "INSERT OR REPLACE INTO context_projection_meta(key,value) VALUES(?,?)",
            (context_graph.FORK_DUPLICATE_META_KEY, "not-a-number"),
        )
        con.commit()
    finally:
        con.close()
    assert context_graph.remove_claude_fork_duplicates(repo)["removed_events"] == 1
    assert context_graph.search(repo, "forkalpha")["count"] == 1


def test_capture_removes_copies_stored_before_the_fix(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _legacy_append(repo, "u1", "sess-a", "user", "forkalpha first question")
    _legacy_append(repo, "u1", "sess-b", "user", "forkalpha first question")
    assert context_graph.search(repo, "forkalpha")["count"] == 2

    summary = context_capture.capture_claude_records(
        repo, [_record("u3", "sess-b", "user", "forkgamma resumed question", 5)]
    )
    assert summary["captured"] == 1
    assert context_graph.search(repo, "forkalpha")["count"] == 1
    assert _rows(
        repo, "SELECT thread_id FROM conversation_events WHERE source_ref=?", ("claude_transcript:u1",)
    ) == [("sess-a",)]


def test_uuid_lookup_is_index_backed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    context_capture.capture_claude_records(repo, _history("sess-a"))
    plan = " ".join(
        str(row[-1]) for row in _rows(
            repo, "EXPLAIN QUERY PLAN " + context_graph.SOURCE_REF_FIRST_EVENT_SQL,
            ("claude_transcript:u1", "claude"),
        )
    )
    assert "idx_conversation_events_source_ref" in plan
    assert "SCAN conversation_events" not in plan

    # The repair walks only the rowid range past its mark; each candidate costs one index seek.
    repair_plan = [
        str(row[-1]) for row in _rows(
            repo,
            "EXPLAIN QUERY PLAN SELECT event_id FROM conversation_events WHERE "
            + context_graph._FORK_DUPLICATE_WHERE + " ORDER BY event_id DESC LIMIT ?",
            (0, "claude", "claude_transcript:", "claude_transcript;", 256),
        )
    ]
    assert "USING INTEGER PRIMARY KEY" in repair_plan[0]
    assert any("idx_conversation_events_source_ref" in line for line in repair_plan[1:])
    assert not [line for line in repair_plan if "TEMP B-TREE" in line or line.startswith("SCAN")]
