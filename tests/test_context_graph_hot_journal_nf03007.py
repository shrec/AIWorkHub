"""NF-2026-03007: read-only Context Graph readers recover a hot rollback journal.

A capture writer that dies mid-transaction leaves ``<transcript>-journal`` behind
(journal_mode=delete). A ``mode=ro`` reader cannot roll it back, so before this fix
every read failed with ``attempt to write a readonly database`` until some writer
happened to open the file.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from aiworkhub import context_capture, context_graph, storage_registry

try:
    from test_context_graph import _append, _enable, _repo
except ImportError:  # tests/ imported as a package
    from tests.test_context_graph import _append, _enable, _repo

UNCOMMITTED = "uncommittedmarker"


def _transcript(repo: Path) -> Path:
    registry = storage_registry.load_storage_registry(repo)
    return storage_registry.resolve_database_path(registry, "transcript")


def _journal(db: Path) -> Path:
    return db.with_name(db.name + "-journal")


def _committed_repo(tmp_path: Path) -> tuple[Path, list[dict]]:
    repo = _repo(tmp_path)
    _enable(repo)
    events = [_append(repo, suffix=str(i), content=f"committed note {i}") for i in range(1, 4)]
    assert all(event["ok"] for event in events)
    return repo, events


def _leave_hot_journal(db: Path, scratch: Path) -> None:
    """Snapshot db + journal while a write transaction is open, then restore the pair.

    The restored pair is exactly what a writer killed mid-transaction leaves: a db
    holding uncommitted pages and a hot journal, with no process holding a lock.
    """
    journal = _journal(db)
    scratch.mkdir()
    committed_bytes = db.read_bytes()
    con = sqlite3.connect(db, isolation_level=None)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        con.execute("PRAGMA cache_size=2")  # spill uncommitted pages into the db file
        con.execute("BEGIN IMMEDIATE")
        con.executemany(
            "INSERT INTO conversation_events(event_uid,repo_id,thread_id,session_id,task_id,"
            "provider,role,event_type,content,metadata_json,source_ref,occurred_at,"
            "ingested_at,content_sha256) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    f"uncommitted-{i}", "repo", "thread-1", "session-1", "TASK-1", "codex",
                    "assistant", "message", f"{UNCOMMITTED} {i} " + "x" * 2000, "{}",
                    f"test:uncommitted-{i}", "2026-07-31T00:01:00+00:00",
                    "2026-07-31T00:01:00+00:00", "0" * 64,
                )
                for i in range(200)
            ],
        )
        assert journal.is_file() and journal.stat().st_size > 0
        shutil.copyfile(db, scratch / db.name)
        shutil.copyfile(journal, scratch / journal.name)
        con.execute("ROLLBACK")
    finally:
        con.close()
    assert not journal.exists()
    assert (scratch / db.name).read_bytes() != committed_bytes  # uncommitted pages on disk
    shutil.copyfile(scratch / db.name, db)
    shutil.copyfile(scratch / journal.name, journal)


def test_readers_recover_hot_journal_and_return_committed_rows(tmp_path: Path) -> None:
    repo, events = _committed_repo(tmp_path)
    db = _transcript(repo)
    _leave_hot_journal(db, tmp_path / "scratch")
    assert _journal(db).is_file()

    found = context_graph.search(repo, "committed")

    assert found["ok"] is True
    assert found["count"] == 3
    assert not _journal(db).exists()
    assert context_graph.search(repo, UNCOMMITTED)["count"] == 0
    window = context_graph.get_range(
        repo, thread_id="thread-1", around_event_id=events[1]["event_id"], before=5, after=5
    )
    assert window["ok"] is True
    assert [item["excerpt"] for item in window["events"]] == [
        "committed note 1", "committed note 2", "committed note 3",
    ]


def test_capture_reader_recovers_hot_journal(tmp_path: Path) -> None:
    repo, _events = _committed_repo(tmp_path)
    db = _transcript(repo)
    _leave_hot_journal(db, tmp_path / "scratch")

    assert context_capture.captured_claude_sessions(repo, ["session-unseen"]) == {}
    assert not _journal(db).exists()


def test_recovery_is_attempted_once_and_failure_names_sqlite_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _events = _committed_repo(tmp_path)
    db = _transcript(repo)
    _leave_hot_journal(db, tmp_path / "scratch")
    calls: list[Path] = []
    monkeypatch.setattr(
        context_graph, "_recover_hot_journal", lambda path, _timeout: calls.append(path)
    )

    with pytest.raises(context_graph.ContextGraphError) as raised:
        context_graph.search(repo, "committed")

    assert str(raised.value) == (
        "context_graph_search_failed:OperationalError:attempt to write a readonly database"
    )
    assert calls == [db]
    assert _journal(db).is_file()


def test_non_readonly_error_raises_without_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, events = _committed_repo(tmp_path)
    db = _transcript(repo)
    db.write_bytes(b"this is not a sqlite database file " * 64)
    calls: list[Path] = []
    monkeypatch.setattr(
        context_graph, "_recover_hot_journal", lambda path, _timeout: calls.append(path)
    )

    with pytest.raises(context_graph.ContextGraphError) as searched:
        context_graph.search(repo, "committed")
    with pytest.raises(context_graph.ContextGraphError) as ranged:
        context_graph.get_range(repo, thread_id="thread-1", around_event_id=events[0]["event_id"])

    assert str(searched.value) == "context_graph_search_failed:DatabaseError:file is not a database"
    assert str(ranged.value) == "context_graph_range_failed:DatabaseError:file is not a database"
    assert calls == []


def test_storage_failure_message_is_one_bounded_line() -> None:
    exc = sqlite3.OperationalError("first line\nsecond " + "y" * 1000)

    error = context_graph.storage_failure("context_graph_search_failed", exc)

    prefix = "context_graph_search_failed:OperationalError:"
    text = str(error)
    assert isinstance(error, context_graph.ContextGraphError)
    assert text.startswith(prefix + "first line second y")
    assert "\n" not in text
    assert len(text) == len(prefix) + context_graph.SQLITE_MESSAGE_MAX_CHARS
