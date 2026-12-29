"""NF-2026-03368: an idle callback poll is read-only and takes no write lease.

The Manager Chat wake consumer (``manager_loop_wake.default_callback_source``,
once a second per repository) and the manager wait
(``manager_callback_wait.route_callback_wait``, every 2 seconds) used to open a
write connection and run the whole claim sequence on every poll, although
almost always nothing was there. ``callback_store.callback_poll_write_reason``
now decides on a read-only connection; the write path runs, unchanged, only for
a named reason.

Run: python -m pytest -q tests/test_callback_idle_poll_readonly_nf03368.py
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import (  # noqa: E402
    callback_store,
    core,
    db_writer,
    manager_loop_wake,
    task_store,
)
from aiworkhub.sqlite_readonly import connect_readonly  # noqa: E402

MLS = "mls-" + "a" * 32
MLS_OTHER = "mls-" + "b" * 32
OLD = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
NEW = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

CHAT = {"mirror": True, "rebind": True, "stamps": True, "include_seed": True}
LANE = {"rebind": True, "skip_live_origins": True}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(core, "CALLBACK_WAIT_WATCH_POLL_SECONDS", 0.05)
    monkeypatch.delenv(core.CALLBACK_WAIT_HOST_TIMEOUT_MS_ENV, raising=False)
    monkeypatch.delenv(core.CALLBACK_WAIT_MAX_SECONDS_ENV, raising=False)
    conn = core._canonical_connect()
    try:
        callback_store._ensure_tasks_origin_thread_column(conn)
        callback_store.init_db(conn)
    finally:
        conn.close()
    return root


def _insert_task(task_id: str, origin: str, *, provider: str = "claude") -> None:
    now = datetime.now(timezone.utc).isoformat()
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1",
        "task_id": task_id, "status": "review", "worker_status": "review",
        "runner": "r", "topic": "t", "origin_thread_id": origin,
        "coordinator_provider": provider, "claim_epoch": 1,
        "terminal_substatus": "review_ready", "launch_request_id": "req-1",
    }
    conn = core._canonical_connect()
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, origin_thread_id, archived_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "r", "t", "review", "review", "high", "",
             json.dumps(card, sort_keys=True), now, now, origin, ""),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_row(task_id: str, provider: str, origin: str) -> None:
    now = callback_store.utc_now()
    conn = core._canonical_connect()
    try:
        conn.execute(
            "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
            "episode_id, request_id, state, created_at, updated_at) "
            "VALUES (?, ?, ?, 'review_ready', '1', 'req-1', 'pending', ?, ?)",
            (task_id, provider, origin, now, now),
        )
        conn.commit()
    finally:
        conn.close()


def _stamp(provider: str, origin: str, age: timedelta = timedelta(0)) -> None:
    conn = core._canonical_connect()
    try:
        callback_store._record_route_origin_seen(conn, provider, origin)
        conn.execute(
            "UPDATE callback_route_seen SET last_seen_at=? WHERE provider=? AND origin_thread_id=?",
            ((datetime.now(timezone.utc) - age).isoformat(), provider, origin),
        )
        conn.commit()
    finally:
        conn.close()


def _stamp_age(provider: str, origin: str) -> timedelta | None:
    conn = core._canonical_connect(readonly=True)
    try:
        seen = callback_store._route_origin_last_seen(conn, provider, origin, readonly=True)
    finally:
        conn.close()
    return None if seen is None else datetime.now(timezone.utc) - seen


def _pending(task_id: str) -> list[tuple[str, str]]:
    conn = core._canonical_connect(readonly=True)
    try:
        return [
            (row["provider"], row["origin_thread_id"])
            for row in conn.execute(
                "SELECT provider, origin_thread_id FROM callback_outbox "
                "WHERE task_id=? AND state='pending' ORDER BY outbox_id",
                (task_id,),
            )
        ]
    finally:
        conn.close()


def _reason(provider: str, origin: str, **flags) -> str:
    return callback_store.callback_poll_write_reason(
        lambda: core._canonical_connect(readonly=True),
        provider=provider,
        origin_thread_id=origin,
        **flags,
    )


def _chat_source(**kwargs):
    claim, _ack = manager_loop_wake.default_callback_source(session_id=MLS, **kwargs)
    return claim


def _members(batch) -> list[str]:
    return [member["task_id"] for member in batch["members"]]


def _leases_taken(claim, polls: int) -> tuple[list, float]:
    db_writer.reset_stats()
    results = [claim() for _ in range(polls)]
    return results, db_writer.stats()["acquired"]


# --- idle: no lease ---------------------------------------------------------


def test_twenty_idle_manager_chat_polls_take_no_write_lease(repo):
    claim = _chat_source()
    assert claim() is None  # first poll: tables exist, the stamp does not -> write path

    results, acquired = _leases_taken(claim, 20)

    assert results == [None] * 20
    assert acquired == 0


def test_twenty_idle_explicit_provider_polls_take_no_write_lease(repo):
    claim, _ack = manager_loop_wake.default_callback_source(session_id=NEW, provider="claude")
    assert claim() is None  # first poll creates the stamp table the rebind reads

    results, acquired = _leases_taken(claim, 20)

    assert results == [None] * 20
    assert acquired == 0


def test_five_idle_wait_turns_take_no_write_lease(repo, monkeypatch):
    monkeypatch.setattr(
        core, "_claude_manager_identity", lambda: {"provider": "claude", "session_id": NEW},
    )
    assert core.claude_callback_wait(timeout_seconds=1)["status"] == "timeout_no_callback"
    asked: list[str] = []
    real = callback_store.callback_poll_write_reason

    def spy(*args, **kwargs):
        asked.append(real(*args, **kwargs))
        return asked[-1]

    monkeypatch.setattr(callback_store, "callback_poll_write_reason", spy)
    db_writer.reset_stats()

    reply = core.claude_callback_wait(timeout_seconds=1)

    assert reply["status"] == "timeout_no_callback"
    assert len(asked) >= 5 and set(asked) == {""}
    assert db_writer.stats()["acquired"] == 0


# --- each reason to write, and the full claim it leads to ---------------------


def test_a_claimable_row_is_claimed_by_the_next_poll(repo):
    claim = _chat_source()
    assert claim() is None
    _insert_task("T-1", MLS)
    _insert_row("T-1", "manager_chat", MLS)

    assert _reason("manager_chat", MLS, **CHAT) == "claimable"
    batch = claim()

    assert _members(batch) == ["T-1"]
    assert batch["_wake_provider"] == "manager_chat"


def test_a_seed_eligible_card_is_seeded_and_claimed_by_the_next_poll(repo):
    claim = _chat_source()
    assert claim() is None
    _insert_task("T-2", MLS)

    assert _reason("manager_chat", MLS, **CHAT) == "seed_eligible"

    assert _members(claim()) == ["T-2"]


def test_a_lane_row_to_mirror_is_mirrored_and_claimed_by_the_next_poll(repo):
    claim = _chat_source()
    assert claim() is None
    _insert_task("T-3", MLS)
    _insert_row("T-3", "claude", OLD)

    assert _reason("manager_chat", MLS, **CHAT) == "lane_row_to_mirror"
    batch = claim()

    assert _members(batch) == ["T-3"]
    assert ("claude", OLD) not in _pending("T-3")


def test_a_row_to_rebind_is_adopted_by_a_seat_and_ignored_by_one_without_the_seat(repo):
    _insert_task("T-4", MLS_OTHER)
    _insert_row("T-4", "manager_chat", MLS_OTHER)
    warm = _chat_source(holds_seat=False)
    assert warm() is None  # stamps; the seatless seat never rebinds

    seatless = {**CHAT, "rebind": False}
    assert _reason("manager_chat", MLS, **seatless) == ""
    _, acquired = _leases_taken(warm, 5)
    assert acquired == 0 and _pending("T-4") == [("manager_chat", MLS_OTHER)]

    assert _reason("manager_chat", MLS, **CHAT) == "row_to_rebind"
    batch = _chat_source(holds_seat=True)()

    assert _members(batch) == ["T-4"] and batch["origin_thread_id"] == MLS


def test_a_waiting_seat_adopts_only_origins_not_seen_inside_the_live_window(repo):
    claim, _ack = manager_loop_wake.default_callback_source(session_id=NEW, provider="claude")
    _insert_task("T-5", OLD)
    _insert_row("T-5", "claude", OLD)
    _stamp("claude", OLD)  # OLD is waiting: its rows are not NEW's to take

    assert _reason("claude", NEW, **LANE) == ""
    results, acquired = _leases_taken(claim, 5)
    assert results == [None] * 5 and acquired == 0
    assert _pending("T-5") == [("claude", OLD)]

    _stamp("claude", OLD, age=callback_store.ROUTE_LIVE_WINDOW + timedelta(minutes=1))

    assert _reason("claude", NEW, **LANE) == "row_to_rebind"
    batch = claim()
    assert _members(batch) == ["T-5"] and batch["origin_thread_id"] == NEW


def test_a_missing_stamp_is_written_by_the_next_poll(repo):
    claim = _chat_source()
    assert _reason("manager_chat", MLS, **CHAT) in {"tables_missing", "stamp_missing"}

    assert claim() is None

    assert _stamp_age("manager_chat", MLS) is not None
    assert _reason("manager_chat", MLS, **CHAT) == ""


def test_a_stale_stamp_is_refreshed_inside_the_live_window(repo):
    claim = _chat_source()
    assert claim() is None
    window = callback_store.ROUTE_LIVE_WINDOW
    refresh_after = window * callback_store.ROUTE_SEEN_REFRESH_FRACTION
    assert refresh_after < window / 2  # other seats read the stamp as liveness

    _stamp("manager_chat", MLS, age=refresh_after / 2)
    assert _reason("manager_chat", MLS, **CHAT) == ""
    _stamp("manager_chat", MLS, age=refresh_after + timedelta(seconds=5))
    assert _reason("manager_chat", MLS, **CHAT) == "stamp_stale"

    assert claim() is None

    assert _stamp_age("manager_chat", MLS) < timedelta(seconds=30)


def test_a_waiting_manager_stamp_never_ages_past_the_refresh_bound(repo, monkeypatch):
    monkeypatch.setattr(
        core, "_claude_manager_identity", lambda: {"provider": "claude", "session_id": NEW},
    )
    refresh_after = callback_store.ROUTE_LIVE_WINDOW * callback_store.ROUTE_SEEN_REFRESH_FRACTION
    _stamp("claude", NEW, age=refresh_after + timedelta(minutes=1))

    assert core.claude_callback_wait(timeout_seconds=1)["status"] == "timeout_no_callback"

    assert _stamp_age("claude", NEW) < timedelta(seconds=30)


def test_a_missing_stamp_for_an_explicit_provider_seat_is_not_a_reason(repo):
    # That path never stamps, so asking for a stamp would take the lease every poll.
    assert _reason("claude", NEW, **LANE) == "tables_missing"  # the stamp table is created once
    claim, _ack = manager_loop_wake.default_callback_source(session_id=NEW, provider="claude")
    assert claim() is None

    assert _reason("claude", NEW, **LANE) == ""
    assert _stamp_age("claude", NEW) is None


def test_missing_tables_and_columns_name_themselves_and_are_never_created(tmp_path):
    empty = tmp_path / "empty.sqlite"
    sqlite3.connect(str(empty)).close()

    def reason(path: Path) -> str:
        return callback_store.callback_poll_write_reason(
            lambda: connect_readonly(path), provider="claude", origin_thread_id=NEW, **CHAT,
        )

    assert reason(empty) == "tables_missing"
    check = sqlite3.connect(str(empty))
    try:
        assert check.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
    finally:
        check.close()

    old = tmp_path / "old.sqlite"
    seed = sqlite3.connect(str(old))
    try:
        seed.execute("CREATE TABLE callback_outbox(outbox_id INTEGER PRIMARY KEY, task_id TEXT)")
        seed.execute("CREATE TABLE callback_batches(batch_id TEXT PRIMARY KEY)")
        seed.commit()
    finally:
        seed.close()
    assert reason(old) == "columns_missing"
    check = sqlite3.connect(str(old))
    try:
        names = {row[1] for row in check.execute("PRAGMA table_info(callback_outbox)")}
        assert names == {"outbox_id", "task_id"}
    finally:
        check.close()


def test_missing_stamp_table_is_a_reason_for_a_stamping_poll(repo):
    claim = _chat_source()
    assert claim() is None
    conn = core._canonical_connect()
    try:
        conn.execute("DROP TABLE callback_route_seen")
        conn.commit()
    finally:
        conn.close()

    assert _reason("manager_chat", MLS, **CHAT) == "tables_missing"
    assert claim() is None
    assert _reason("manager_chat", MLS, **CHAT) == ""


def test_a_failing_read_falls_back_to_the_full_claim(repo, monkeypatch):
    claim = _chat_source()
    assert claim() is None
    _insert_task("T-6", MLS)
    _insert_row("T-6", "manager_chat", MLS)
    real_connect = core._canonical_connect

    def broken(*, readonly: bool = False, repo=None):
        if readonly:
            raise OSError("read-only open failed")
        return real_connect(readonly=readonly)

    monkeypatch.setattr(core, "_canonical_connect", broken)

    assert _reason("manager_chat", MLS, **CHAT) == "read_failed"
    assert _members(claim()) == ["T-6"]


def test_a_failing_query_names_read_failed():
    class _Broken:
        def execute(self, *_args, **_kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        def close(self) -> None:
            pass

    assert (
        callback_store.callback_poll_write_reason(
            lambda: _Broken(), provider="claude", origin_thread_id=NEW, **CHAT,
        )
        == "read_failed"
    )


def test_a_pending_quota_event_alone_is_not_a_reason_to_write(repo, monkeypatch):
    claim = _chat_source()
    assert claim() is None
    monkeypatch.setattr(
        callback_store,
        "peek_claimable_callback",
        lambda *_a, **_k: {"batch_id": "", "members": [], "quota_events_pending": [1]},
    )

    assert _reason("manager_chat", MLS, **CHAT) == ""


def test_the_decision_writes_nothing(repo):
    claim = _chat_source()
    assert claim() is None
    _insert_task("T-7", MLS)
    _insert_row("T-7", "claude", OLD)
    _stamp("manager_chat", MLS)

    def snapshot() -> tuple:
        conn = core._canonical_connect(readonly=True)
        try:
            return (
                conn.execute("PRAGMA data_version").fetchone()[0],
                conn.execute("SELECT count(*) FROM callback_outbox").fetchone()[0],
                conn.execute("SELECT group_concat(last_seen_at) FROM callback_route_seen").fetchone()[0],
                conn.execute("SELECT group_concat(state) FROM callback_outbox").fetchone()[0],
            )
        finally:
            conn.close()

    before = snapshot()
    db_writer.reset_stats()
    assert _reason("manager_chat", MLS, **CHAT) == "lane_row_to_mirror"
    assert snapshot() == before
    assert db_writer.stats()["acquired"] == 0
