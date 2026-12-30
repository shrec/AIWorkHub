"""NF-2026-03392: the loop status poll never opens the Context Graph; one read-only open has one deadline.

``manager_loop_service.status`` is polled about every 10 s by the VS Code panel, which gives up
after 20 s; one caught call waited 20.4 s inside ``context_graph.thread_event_counts`` behind a
writer's lock. The health now rides ``doctor.diagnose``, and a read-only open of the transcript
database shares one deadline across connect, probe and one hot-journal recovery.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import context_graph, doctor, manager_loop_service, storage_registry
from conftest import wall_clock_scale  # noqa: E402

try:
    from test_context_graph import _append, _enable, _repo
except ImportError:  # tests/ imported as a package
    from tests.test_context_graph import _append, _enable, _repo

DEADLINE = context_graph.READER_OPEN_DEADLINE_SECONDS
MARGIN_SECONDS = 2.0
# A status poll must return well inside the panel's 20 s give-up, and far inside one lock wait.
STATUS_SECONDS = 1.0
_INSERT_SQL = (
    "INSERT INTO conversation_events(event_uid,repo_id,thread_id,session_id,task_id,provider,"
    "role,event_type,content,metadata_json,source_ref,occurred_at,ingested_at,content_sha256) "
    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


def _transcript(repo: Path) -> Path:
    registry = storage_registry.load_storage_registry(repo)
    return storage_registry.resolve_database_path(registry, "transcript")


def _journal(db: Path) -> Path:
    return db.with_name(db.name + "-journal")


def _uncommitted_rows(con: sqlite3.Connection, count: int, size: int) -> None:
    rows = [
        (
            f"live-uid-{i:04d}", "repo-live", "thread-live", "session-live", "", "manager_chat",
            "user", "message", "x" * size, "{}", f"live-ref-{i:04d}", "2026-12-30T00:00:00Z",
            "2026-12-30T00:00:00Z", "0" * 64,
        )
        for i in range(count)
    ]
    con.executemany(_INSERT_SQL, rows)


def _session(session_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id, title=session_id, status="idle", backend_id="fake", model="m",
        created_at="2026-12-21T00:00:00+00:00", turn_count=1, passive=False,
    )


class _Store:
    def sessions(self) -> list[SimpleNamespace]:
        return [_session("alpha")]

    def readable_sessions(self) -> list[SimpleNamespace]:
        return self.sessions()

    def events(self, _session_id: str) -> list[dict[str, Any]]:
        return [{"seq": 1, "type": "assistant_text", "turn": 1}]

    def seq_range(self, _session_id: str) -> tuple[int, int]:
        return (1, 1)


@pytest.fixture
def loop_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = SimpleNamespace(
        orchestrator=SimpleNamespace(session=None, store=_Store(), thinking_display=False),
        queue_lock=threading.Lock(), send_queue=[], last_turn=None, turn_lock=threading.Lock(),
    )
    monkeypatch.setattr(manager_loop_service, "_entry_or_error", lambda _repo: (entry, None))
    monkeypatch.setattr(manager_loop_service, "_wake_status", lambda _entry: {})
    monkeypatch.setattr(manager_loop_service, "_budget_status", lambda _orch, _session: {})


@pytest.mark.wall_clock_bound
def test_status_returns_quickly_behind_an_exclusive_lock(
    tmp_path: Path, loop_entry: None
) -> None:
    repo = _repo(tmp_path)
    _enable(repo)
    _append(repo, suffix="1", content="committed note 1")
    holder = sqlite3.connect(_transcript(repo), isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        result = manager_loop_service.status(repo)
        elapsed = time.monotonic() - started
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert result["ok"] is True
    assert "context_graph_health" not in result
    assert elapsed < STATUS_SECONDS * wall_clock_scale()


@pytest.mark.wall_clock_bound
def test_reader_behind_an_exclusive_lock_fails_within_one_deadline(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _enable(repo)
    _append(repo, suffix="1", content="committed note 1")
    holder = sqlite3.connect(_transcript(repo), isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        with pytest.raises(context_graph.ContextGraphError) as raised:
            context_graph.search(repo, "committed")
        elapsed = time.monotonic() - started
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert str(raised.value).startswith("context_graph_search_failed:OperationalError:")
    assert "database is locked" in str(raised.value)
    assert elapsed < (DEADLINE + MARGIN_SECONDS) * wall_clock_scale()


def test_live_writer_journal_is_read_through_not_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _enable(repo)
    _append(repo, suffix="1", content="committed note 1")
    db = _transcript(repo)
    calls: list[Path] = []
    monkeypatch.setattr(
        context_graph, "_recover_hot_journal", lambda path, _timeout: calls.append(path)
    )
    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        _uncommitted_rows(writer, 1, 16)  # a rollback journal, the database file untouched
        assert _journal(db).is_file()
        found = context_graph.search(repo, "committed")
    finally:
        writer.execute("ROLLBACK")
        writer.close()

    assert found["ok"] is True and found["count"] == 1
    assert calls == []


@pytest.mark.wall_clock_bound
def test_live_writer_with_spilled_pages_is_not_recovered_and_fails_within_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _enable(repo)
    _append(repo, suffix="1", content="committed note 1")
    db = _transcript(repo)
    calls: list[Path] = []
    monkeypatch.setattr(
        context_graph, "_recover_hot_journal", lambda path, _timeout: calls.append(path)
    )
    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("PRAGMA cache_size=2")  # spill uncommitted pages into the database file
    writer.execute("BEGIN IMMEDIATE")
    try:
        _uncommitted_rows(writer, 200, 4000)
        assert _journal(db).is_file()
        started = time.monotonic()
        with pytest.raises(context_graph.ContextGraphError) as raised:
            context_graph.search(repo, "committed")
        elapsed = time.monotonic() - started
    finally:
        writer.execute("ROLLBACK")
        writer.close()

    assert "database is locked" in str(raised.value)
    assert elapsed < (DEADLINE + MARGIN_SECONDS) * wall_clock_scale()
    assert calls == []


@pytest.fixture
def doctor_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The doctor finds its repository from the working directory; pin it to ``tmp_path``."""
    from aiworkhub import repository_state

    monkeypatch.setattr(
        repository_state, "inspect_repository", lambda *_a, **_k: SimpleNamespace(root=tmp_path)
    )
    return tmp_path


def test_doctor_diagnose_carries_the_health_without_changing_its_verdict(
    doctor_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = {"enabled": True, "ok": True, "checked": 0, "lagging_count": 0, "lagging": []}
    monkeypatch.setattr(manager_loop_service, "context_graph_health", lambda _root: sentinel)
    probes = {"p": lambda: {"ok": True}}

    report = doctor.diagnose(probes)
    assert report["context_graph_health"] == sentinel
    assert "storage" in report

    monkeypatch.setattr(
        manager_loop_service, "context_graph_health", lambda _root: {"ok": False, "error": "x"}
    )
    assert doctor.diagnose(probes)["verdict"] == report["verdict"]


def test_doctor_health_probe_never_raises(
    doctor_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_root: str) -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(manager_loop_service, "context_graph_health", boom)

    report = doctor.diagnose({"p": lambda: {"ok": True}})

    assert report["context_graph_health"] == {
        "ok": False, "error": "context_graph_health_failed:RuntimeError",
    }


def test_doctor_drops_the_health_key_before_the_holder_cmdlines(
    doctor_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oversized = {"ok": True, "blob": "x" * doctor.REPLY_MAX_BYTES}
    monkeypatch.setattr(manager_loop_service, "context_graph_health", lambda _root: oversized)

    report = doctor.diagnose({"p": lambda: {"ok": True}})

    assert "context_graph_health" not in report
    assert report["context_graph_health_dropped"] is True
