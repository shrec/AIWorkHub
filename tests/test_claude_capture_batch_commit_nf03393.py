"""NF-2026-03393: Claude capture commits once per batch of messages, not once per message.

``capture_transcript`` used to pass one record at a time to ``capture_claude_records``; every
message then cost two write transactions (the fork-duplicate repair and the append).  These
tests count the write transactions of a 60-message turn, pin that batch and one-by-one capture
store the same rows, edges and counts, and pin the cursor rules around a bad record and a
failed commit.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import claude_stop_capture as capture
from aiworkhub import context_capture, context_graph, feature_settings, task_store

SESSION = "7c1d2e3f-4051-4b62-a7d8-e9f0a1b2c3d4"
BATCH = capture.CAPTURE_BATCH_MESSAGES


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    result = feature_settings.update(
        repo,
        changes={"context_graph": True},
        expected_revision=feature_settings.load(repo)["revision"],
    )
    assert result["features"]["context_graph"] is True
    return repo


def _seed(repo: Path) -> None:
    """One unrelated row, so the schema exists and the fork-repair mark has work to do."""
    result = context_graph.append_event(
        repo,
        thread_id="seed",
        session_id="seed",
        provider="claude",
        role="user",
        event_type="chat_message",
        content="seed row",
        source_ref="seed:1",
        idempotency_key="seed-key-0001",
    )
    assert result["ok"] and not result["idempotent"]


def _message(index: int, cwd: Path) -> dict[str, Any]:
    return {
        "type": "user" if index % 2 == 0 else "assistant",
        "uuid": f"m{index:03d}",
        "sessionId": SESSION,
        "cwd": str(cwd),
        "timestamp": f"2026-12-12T00:{index // 60:02d}:{index % 60:02d}Z",
        "message": {
            "role": "user" if index % 2 == 0 else "assistant",
            "content": f"batchalpha message number {index}",
        },
    }


def _transcript(path: Path, repo: Path, count: int) -> Path:
    path.write_text(
        "\n".join(json.dumps(_message(index, repo)) for index in range(count)) + "\n",
        encoding="utf-8",
    )
    return path


def _rows(repo: Path, sql: str) -> list[tuple[Any, ...]]:
    con, _repo_id = context_graph._connect(repo, read_only=True)
    try:
        return [tuple(row) for row in con.execute(sql).fetchall()]
    finally:
        con.close()


def _events(repo: Path) -> int:
    return len(_rows(repo, "SELECT event_id FROM conversation_events"))


def _cursor_file(repo: Path) -> Path:
    return capture.cursor_path(repo, SESSION)


def _cursor_uuid(repo: Path) -> str:
    return json.loads(_cursor_file(repo).read_text(encoding="utf-8"))["uuid"]


def _snapshot(repo: Path) -> dict[str, Any]:
    """Rows, edges and nodes with the per-repository identities replaced by stable names."""
    probe, repo_id = context_graph._connect(repo, read_only=True)
    probe.close()
    uids = dict(_rows(repo, "SELECT event_uid,source_ref FROM conversation_events"))

    def norm(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        for uid, ref in uids.items():
            value = value.replace(uid, ref)
        return value.replace(repo_id, "REPO")

    def table(sql: str) -> list[tuple[Any, ...]]:
        return sorted(tuple(norm(cell) for cell in row) for row in _rows(repo, sql))

    return {
        "events": table(
            "SELECT event_id,thread_id,session_id,role,event_type,content,source_ref,"
            "occurred_at,content_sha256,metadata_json FROM conversation_events"
        ),
        "fts": table("SELECT rowid,content,source_ref FROM conversation_events_fts"),
        "edges": table(
            "SELECT src_node_id,relation,dst_node_id,source_event_id FROM context_edges"
        ),
        "nodes": table("SELECT node_id,source_event_id FROM context_nodes"),
    }


@pytest.fixture
def write_transactions(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Count every BEGIN the Context Graph issues on a writer connection it opens."""
    counter = {"begin": 0}
    real = context_graph._connect

    def counting(repo: Path | str, *, read_only: bool = False):
        con, repo_id = real(repo, read_only=read_only)
        if not read_only:

            def trace(statement: str) -> None:
                if statement.lstrip().upper().startswith("BEGIN"):
                    counter["begin"] += 1

            con.set_trace_callback(trace)
        return con, repo_id

    monkeypatch.setattr(context_graph, "_connect", counting)
    return counter


class _CommitGate:
    """A writer connection whose commit of ledger inserts fails once ``allow`` commits passed."""

    def __init__(self, con: sqlite3.Connection, state: dict[str, int]) -> None:
        self._con = con
        self._state = state
        self._dirty = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)

    def execute(self, sql: str, *args: Any) -> Any:
        if "INSERT INTO conversation_events(" in sql:
            self._dirty = True
        return self._con.execute(sql, *args)

    def commit(self) -> None:
        if self._dirty:
            if self._state["committed"] >= self._state["allow"]:
                raise sqlite3.OperationalError("disk I/O error")
            self._state["committed"] += 1
        self._con.commit()


def _gate_commits(monkeypatch: pytest.MonkeyPatch, allow: int) -> dict[str, int]:
    state = {"allow": allow, "committed": 0}
    real = context_graph._connect

    def gated(repo: Path | str, *, read_only: bool = False):
        con, repo_id = real(repo, read_only=read_only)
        return (con if read_only else _CommitGate(con, state)), repo_id

    monkeypatch.setattr(context_graph, "_connect", gated)
    return state


def test_sixty_messages_make_at_most_two_write_transactions_per_batch(
    tmp_path: Path, write_transactions: dict[str, int]
) -> None:
    repo = _repo(tmp_path)
    _seed(repo)
    transcript = _transcript(tmp_path / "session.jsonl", repo, 60)
    write_transactions["begin"] = 0

    result = capture.capture_transcript(repo, str(transcript), SESSION)

    assert result["captured"] == 60 and result["messages"] == 60 and result["complete"] is True
    batches = -(-60 // BATCH)
    assert write_transactions["begin"] <= 2 * batches, write_transactions
    assert _events(repo) == 61
    assert result["cursor"] == "m059" and _cursor_uuid(repo) == "m059"


def _mixed_records() -> list[dict[str, Any]]:
    def record(uuid: str, session: str, role: str, text: Any) -> dict[str, Any]:
        return {
            "type": role,
            "uuid": uuid,
            "sessionId": session,
            "timestamp": "2026-12-01T00:00:00Z",
            "message": {"role": role, "content": text},
        }

    return [
        record("u1", "sess-a", "user", "mixalpha first question"),
        record("a1", "sess-a", "assistant", "mixbeta answer about NF-2026-03393"),
        record("t1", "sess-a", "user", [{"type": "tool_result", "content": "not text"}]),
        record("b1", "bad session!", "user", "mixgamma rejected session"),
        record("u1", "sess-a", "user", "mixalpha first question"),  # same-session replay
        record("a1", "sess-b", "assistant", "mixbeta answer about NF-2026-03393"),  # fork copy
        record("u2", "sess-a", "user", "mixdelta second question"),
        record("a2", "sess-a", "assistant", "mixepsilon second answer"),
    ]


def test_batch_and_one_by_one_capture_store_the_same_rows_edges_and_counts(
    tmp_path: Path,
) -> None:
    batch_repo = _repo(tmp_path, "batch")
    single_repo = _repo(tmp_path, "single")
    records = _mixed_records()

    batch = context_capture.capture_claude_records(batch_repo, records)
    totals = {"seen": 0, "captured": 0, "idempotent": 0, "skipped": 0, "rejected": 0}
    rejected: list[dict[str, str]] = []
    for item in records:
        one = context_capture.capture_claude_records(single_repo, [item])
        for key in totals:
            totals[key] += one[key]
        rejected.extend(one["rejected_records"])

    assert {key: batch[key] for key in totals} == totals
    assert batch["rejected_records"] == rejected
    assert totals == {"seen": 8, "captured": 4, "idempotent": 2, "skipped": 1, "rejected": 1}
    snapshot = _snapshot(batch_repo)
    assert snapshot == _snapshot(single_repo)
    assert len(snapshot["events"]) == 4
    assert any(edge[1] == "PRECEDES" for edge in snapshot["edges"])
    assert any(edge[1] == "MENTIONS" for edge in snapshot["edges"])


def test_transcript_captured_in_batches_equals_one_message_at_a_time(
    tmp_path: Path,
) -> None:
    batch_repo = _repo(tmp_path, "batch")
    single_repo = _repo(tmp_path, "single")
    batch_transcript = _transcript(tmp_path / "batch.jsonl", batch_repo, 30)
    single_transcript = _transcript(tmp_path / "single.jsonl", single_repo, 30)

    batched = capture.capture_transcript(batch_repo, str(batch_transcript), SESSION)
    for _ in range(40):
        step = capture.capture_transcript(
            single_repo, str(single_transcript), SESSION, max_messages=1
        )
        if step["complete"]:
            break

    assert batched["captured"] == 30 and batched["cursor"] == "m029"
    assert _cursor_uuid(single_repo) == "m029"
    assert _snapshot(batch_repo)["events"] == _snapshot(single_repo)["events"]
    assert _snapshot(batch_repo)["edges"] == _snapshot(single_repo)["edges"]


def _event(index: int, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "thread_id": "thr",
        "session_id": "ses",
        "provider": "claude",
        "role": "user",
        "event_type": "chat_message",
        "content": f"appendbatch content {index}",
        "source_ref": f"ref:{index}",
        "idempotency_key": f"append-batch-key-{index:04d}",
    }
    fields.update(overrides)
    return fields


def test_append_events_results_equal_append_event_results(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    single = context_graph.append_event(repo, **_event(0))
    batch = context_graph.append_events(repo, [_event(1), _event(0), _event(2)])

    assert [item["idempotent"] for item in batch] == [False, True, False]
    assert set(batch[0]) == set(single)
    assert batch[1]["event_id"] == single["event_id"] and batch[1]["content_conflict"] is False
    assert [item["event_id"] for item in (batch[0], batch[2])] == [
        single["event_id"] + 1,
        single["event_id"] + 2,
    ]
    assert context_graph.append_events(repo, []) == []


def test_invalid_event_keeps_its_error_and_leaves_its_neighbours_stored(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    results = context_graph.append_events(
        repo, [_event(1), _event(2, role="nobody"), _event(3)]
    )

    assert [item["ok"] for item in results] == [True, False, True]
    assert results[1]["error"] == "invalid_role"
    assert _events(repo) == 2
    with pytest.raises(context_graph.ContextGraphError, match="invalid_role"):
        context_graph.append_event(repo, **_event(2, role="nobody"))


def test_event_failing_inside_the_transaction_is_undone_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    real = context_graph._project_row

    def project(con: sqlite3.Connection, row: sqlite3.Row) -> None:
        if "poison" in str(row["content"]):
            raise context_graph.ContextGraphError("poisoned_projection")
        real(con, row)

    monkeypatch.setattr(context_graph, "_project_row", project)
    results = context_graph.append_events(
        repo, [_event(1), _event(2, content="poison"), _event(3)]
    )

    assert [item["ok"] for item in results] == [True, False, True]
    assert results[1]["error"] == "poisoned_projection"
    assert [row[0] for row in _rows(repo, "SELECT source_ref FROM conversation_events")] == [
        "ref:1",
        "ref:3",
    ]
    assert len(_rows(repo, "SELECT rowid FROM conversation_events_fts")) == 2


def test_error_during_commit_leaves_the_cursor_and_the_next_run_stores_everything_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    transcript = _transcript(tmp_path / "session.jsonl", repo, 30)
    state = _gate_commits(monkeypatch, allow=1)

    failed = capture.capture_transcript(repo, str(transcript), SESSION)

    # The first batch committed and moved the cursor to its last message; the second batch,
    # and the one-by-one repeat of it, could not commit, so the cursor stayed there.
    assert failed["reason"] == "capture_unavailable" and failed["complete"] is False
    assert failed["captured"] == BATCH and failed["messages"] == BATCH
    assert _cursor_uuid(repo) == f"m{BATCH - 1:03d}"
    assert _events(repo) == BATCH

    state["allow"] = 10**6
    again = capture.capture_transcript(repo, str(transcript), SESSION)
    assert again["complete"] is True and again["cursor"] == "m029"
    assert _events(repo) == 30
    assert len(set(_rows(repo, "SELECT source_ref FROM conversation_events"))) == 30


def test_first_batch_commit_error_writes_no_cursor_and_nothing_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    transcript = _transcript(tmp_path / "session.jsonl", repo, 10)
    state = _gate_commits(monkeypatch, allow=0)

    failed = capture.capture_transcript(repo, str(transcript), SESSION)

    assert failed["reason"] == "capture_unavailable"
    assert failed["captured"] == 0 and failed["messages"] == 0
    assert not _cursor_file(repo).exists()
    assert _events(repo) == 0

    state["allow"] = 10**6
    again = capture.capture_transcript(repo, str(transcript), SESSION)
    assert again["captured"] == 10 and _events(repo) == 10


def test_failed_batch_falls_back_to_one_message_at_a_time_up_to_the_bad_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    transcript = _transcript(tmp_path / "session.jsonl", repo, 10)
    real = context_graph.append_events

    def append_events(repo_arg: Path | str, events: list[dict[str, Any]]):
        if len(events) > 1 or "number 6" in events[0]["content"]:
            raise context_graph.ContextGraphError("batch_failed")
        return real(repo_arg, events)

    monkeypatch.setattr(context_graph, "append_events", append_events)
    result = capture.capture_transcript(repo, str(transcript), SESSION)

    assert result["reason"] == "capture_unavailable"
    assert result["captured"] == 6 and result["messages"] == 6
    assert _cursor_uuid(repo) == "m005"
    assert _events(repo) == 6


def test_deadline_is_checked_before_every_batch_but_the_first(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    transcript = _transcript(tmp_path / "session.jsonl", repo, 60)

    result = capture.capture_transcript(repo, str(transcript), SESSION, max_seconds=0.0)

    assert result["reason"] == "time_bound" and result["messages"] == BATCH
    assert result["captured"] == BATCH and _cursor_uuid(repo) == f"m{BATCH - 1:03d}"
