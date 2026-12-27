"""NF-2026-03254: callbacks and cards follow the live manager after a session change.

The owner closes one manager session and opens another; cards the old session
launched keep its origin, so the new manager waited and never got their
callbacks. A waiting verified manager now adopts the same-provider rows of an
origin not seen within ROUTE_LIVE_WINDOW (never a live seat's, never another
provider's), a launch binds the task to the launching manager, and a wait the
rows it may not take block names the card's state, substatus and the owner's
last-seen age.

Run: python -m pytest -q tests/test_callbacks_follow_live_manager_nf03254.py
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import callback_store, core, process_launcher, server, task_store  # noqa: E402

OLD = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
NEW = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
OTHER = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
CODEX_OLD = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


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
    return root


def _as_manager(monkeypatch, session_id: str) -> None:
    monkeypatch.setattr(
        core, "_claude_manager_identity",
        lambda: {"provider": "claude", "session_id": session_id},
    )


def _insert_task(
    task_id: str, origin: str, *, provider: str = "claude", status: str = "review",
    worker_status: str = "review", launch_request_id: str = "req-1",
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1",
        "task_id": task_id, "status": status, "worker_status": worker_status,
        "runner": "r", "topic": "t", "origin_thread_id": origin,
        "coordinator_provider": provider, "claim_epoch": 1,
        "terminal_substatus": "review_ready" if status == "review" else "",
        "launch_request_id": launch_request_id,
    }
    conn = core._canonical_connect()
    try:
        callback_store._ensure_tasks_origin_thread_column(conn)
        callback_store.init_db(conn)
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, origin_thread_id, archived_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "r", "t", status, worker_status, "high", "",
             json.dumps(card, sort_keys=True), now, now, origin, ""),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_row(task_id: str, provider: str, origin: str, state: str = "pending") -> None:
    now = callback_store.utc_now()
    conn = core._canonical_connect()
    try:
        conn.execute(
            "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
            "episode_id, request_id, state, created_at, updated_at) "
            "VALUES (?, ?, ?, 'review_ready', '1', 'req-1', ?, ?, ?)",
            (task_id, provider, origin, state, now, now),
        )
        conn.commit()
    finally:
        conn.close()


def _stamp(provider: str, origin: str, *, age: timedelta = timedelta(0)) -> None:
    conn = core._canonical_connect()
    try:
        callback_store._record_route_origin_seen(conn, provider, origin)
        if age:
            conn.execute(
                "UPDATE callback_route_seen SET last_seen_at=? WHERE provider=? AND origin_thread_id=?",
                ((datetime.now(timezone.utc) - age).isoformat(), provider, origin),
            )
            conn.commit()
    finally:
        conn.close()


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


def test_a_waiting_manager_adopts_the_rows_of_a_same_provider_origin_not_seen(repo, monkeypatch):
    _insert_task("T-OLD", OLD)
    _insert_row("T-OLD", "claude", OLD)
    _as_manager(monkeypatch, NEW)

    reply = core.claude_callback_wait(timeout_seconds=1)

    assert reply["status"] == "callback_ready"
    assert reply["origin_thread_id"] == NEW
    assert [member["task_id"] for member in reply["members"]] == ["T-OLD"]
    assert (("claude", OLD) not in _pending("T-OLD"))


def test_an_origin_seen_inside_the_live_window_keeps_its_rows(repo, monkeypatch):
    _insert_task("T-LIVE", OLD)
    _insert_row("T-LIVE", "claude", OLD)
    _stamp("claude", OLD)
    _as_manager(monkeypatch, NEW)

    reply = core.claude_callback_wait(timeout_seconds=1)

    assert reply["status"] == "timeout_no_callback"
    assert ("claude", OLD) in _pending("T-LIVE")
    assert ("claude", NEW) not in _pending("T-LIVE")


def test_an_origin_last_seen_past_the_live_window_is_adopted(repo, monkeypatch):
    _insert_task("T-STALE", OLD)
    _insert_row("T-STALE", "claude", OLD)
    _stamp("claude", OLD, age=callback_store.ROUTE_LIVE_WINDOW + timedelta(minutes=1))
    _as_manager(monkeypatch, NEW)

    reply = core.claude_callback_wait(timeout_seconds=1)

    assert reply["status"] == "callback_ready"
    assert reply["origin_thread_id"] == NEW


def test_another_providers_origin_is_never_taken(repo, monkeypatch):
    _insert_task("T-CODEX", CODEX_OLD, provider="codex")
    _insert_row("T-CODEX", "codex", CODEX_OLD)
    _as_manager(monkeypatch, NEW)

    reply = core.claude_callback_wait(timeout_seconds=1)

    assert reply["status"] == "timeout_no_callback"
    assert _pending("T-CODEX") == [("codex", CODEX_OLD)]
    conn = core._canonical_connect()
    try:
        assert callback_store.rebind_pending_callbacks(
            conn, provider="claude", origin_thread_id=NEW, skip_live_origins=True,
        ) == 0
    finally:
        conn.close()
    assert _pending("T-CODEX") == [("codex", CODEX_OLD)]


def test_a_blocked_wait_names_card_state_substatus_and_owner_last_seen_age(repo, monkeypatch):
    _insert_task("T-BLOCK", OLD)
    _insert_row("T-BLOCK", "claude", OLD)
    _stamp("claude", OLD, age=timedelta(seconds=90))
    _as_manager(monkeypatch, NEW)

    reply = core.claude_callback_wait(timeout_seconds=1)

    assert reply["status"] == "timeout_no_callback"
    (blocker,) = reply["callback_wait_blockers"]
    assert blocker["task_id"] == "T-BLOCK"
    assert blocker["status"] == "review"
    assert blocker["terminal_substatus"] == "review_ready"
    assert 89.0 <= blocker["owner_last_seen_age_seconds"] < 150.0
    assert blocker["owner_live"] is True
    assert OLD not in json.dumps(reply)  # never a full origin id


def test_a_wait_with_nothing_blocking_adds_no_blocker_key(repo, monkeypatch):
    _as_manager(monkeypatch, NEW)

    reply = core.claude_callback_wait(timeout_seconds=1)

    assert "callback_wait_blockers" not in reply


def test_two_managers_waiting_at_once_split_nothing_each_row_goes_to_one(repo):
    for index in range(4):
        task_id = f"T-RACE-{index}"
        _insert_task(task_id, OLD)
        _insert_row(task_id, "claude", OLD)
    _stamp("claude", NEW)
    _stamp("claude", OTHER)
    moved: dict[str, int] = {}
    barrier = threading.Barrier(2)

    def adopt(origin: str) -> None:
        # The canonical connection holds the database write lease until it
        # closes, so the barrier comes first: both seats reach the store
        # together and the lease serializes the two rebinds.
        barrier.wait(timeout=10)
        conn = core._canonical_connect()
        try:
            moved[origin] = callback_store.rebind_pending_callbacks(
                conn, provider="claude", origin_thread_id=origin, skip_live_origins=True,
            )
        finally:
            conn.close()

    threads = [threading.Thread(target=adopt, args=(origin,)) for origin in (NEW, OTHER)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sum(moved.values()) == 4
    holders = {origin for index in range(4) for _p, origin in _pending(f"T-RACE-{index}")}
    assert len(holders) == 1 and holders <= {NEW, OTHER}
    assert all(len(_pending(f"T-RACE-{index}")) == 1 for index in range(4))


def test_adoption_is_idempotent(repo):
    _insert_task("T-IDEM", OLD)
    _insert_row("T-IDEM", "claude", OLD)
    conn = core._canonical_connect()
    try:
        first = callback_store.rebind_pending_callbacks(
            conn, provider="claude", origin_thread_id=NEW, skip_live_origins=True,
        )
        second = callback_store.rebind_pending_callbacks(
            conn, provider="claude", origin_thread_id=NEW, skip_live_origins=True,
        )
    finally:
        conn.close()
    assert (first, second) == (1, 0)
    assert _pending("T-IDEM") == [("claude", NEW)]


def test_the_default_rebind_still_takes_a_live_origin_for_bootstrap(repo):
    _insert_task("T-BOOT", OLD)
    _insert_row("T-BOOT", "claude", OLD)
    _stamp("claude", OLD)
    conn = core._canonical_connect()
    try:
        assert callback_store.rebind_pending_callbacks(
            conn, provider="claude", origin_thread_id=NEW,
        ) == 1
    finally:
        conn.close()
    assert _pending("T-BOOT") == [("claude", NEW)]


def test_binding_a_task_to_the_launching_manager_is_idempotent(repo):
    _insert_task("T-BIND", OLD, status="pending", worker_status="unclaimed")
    conn = core._canonical_connect()
    try:
        assert callback_store.bind_task_origin(conn, "T-BIND", NEW) is True
        conn.commit()
        assert callback_store.bind_task_origin(conn, "T-BIND", NEW) is False
        assert callback_store.bind_task_origin(conn, "T-BIND", "") is False
        assert callback_store.bind_task_origin(conn, "T-MISSING", NEW) is False
        assert callback_store.read_origin_thread(conn, "T-BIND") == NEW
        card = json.loads(conn.execute(
            "SELECT card_json FROM tasks WHERE task_id='T-BIND'").fetchone()["card_json"])
        assert card["origin_thread_id"] == NEW
    finally:
        conn.close()


def _origin(task_id: str) -> str | None:
    conn = core._canonical_connect(readonly=True)
    try:
        return conn.execute(
            "SELECT origin_thread_id FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()["origin_thread_id"]
    finally:
        conn.close()


@pytest.fixture
def launches(repo, monkeypatch):
    """The server's real launch route; only the launcher under it is recorded."""
    ledger = repo / "process_ledger"
    ledger.mkdir()
    manager = process_launcher.ProcessManager(
        repo=repo, process_log_path=ledger / "processes.jsonl", process_dir=ledger / "requests",
    )
    seen: list[str] = []

    def launch(**kwargs):
        seen.append(kwargs["task_id"])
        return {"ok": True, "state": "running", "request_id": kwargs.get("request_id")}

    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    monkeypatch.setattr(server, "_launch_task_internal", launch)
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setattr(core, "_codex_manager_identity", lambda: None)
    _as_manager(monkeypatch, NEW)
    _stamp("claude", OLD)  # the old seat is still live: only a launch can move a card
    return seen


def test_a_relaunch_after_a_reject_binds_the_card_to_the_rejecting_manager(launches):
    _insert_task("T-REJECTED", OLD, status="pending", worker_status="unclaimed")

    server._bounded_relaunch_after_reject("T-REJECTED", adapter_id="")

    assert launches == ["T-REJECTED"]
    assert _origin("T-REJECTED") == NEW


def test_an_automatic_launch_or_a_running_card_keeps_its_live_origin(launches):
    _insert_task("T-AUTO", OLD, status="pending", worker_status="unclaimed")
    _insert_task("T-RUNNING", OLD, status="processing", worker_status="claimed")

    server._launch_task_once(task_id="T-AUTO")
    server.aiworkhub_agent_launch_task(task_id="T-RUNNING")

    assert _origin("T-AUTO") == OLD
    assert _origin("T-RUNNING") == OLD


def test_a_relaunch_from_a_new_manager_sends_the_next_callback_to_it(launches):
    _insert_task("T-RELAUNCH", OLD, status="pending", worker_status="unclaimed")

    reply = server.aiworkhub_agent_launch_task(task_id="T-RELAUNCH")

    assert reply["ok"], reply
    conn = core._canonical_connect()
    try:
        assert callback_store.read_origin_thread(conn, "T-RELAUNCH") == NEW
        # The terminal transition files its callback on the persisted origin.
        conn.execute(
            "UPDATE tasks SET status='review', worker_status='review', card_json=? WHERE task_id=?",
            (json.dumps({
                "task_id": "T-RELAUNCH", "status": "review", "worker_status": "review",
                "runner": "r", "topic": "t", "origin_thread_id": NEW,
                "coordinator_provider": "claude", "claim_epoch": 1,
                "terminal_substatus": "review_ready", "launch_request_id": "req-2",
            }, sort_keys=True), "T-RELAUNCH"),
        )
        conn.commit()
        assert callback_store.enqueue_callback(
            conn, "T-RELAUNCH", callback_store.read_origin_thread(conn, "T-RELAUNCH") or "",
            "review_ready", provider="claude", episode_id="1", request_id="req-2",
        )
    finally:
        conn.close()

    reply = core.claude_callback_wait(timeout_seconds=1)

    assert reply["status"] == "callback_ready"
    assert [member["task_id"] for member in reply["members"]] == ["T-RELAUNCH"]


def test_an_unverified_process_binds_no_origin(monkeypatch):
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: None)
    monkeypatch.setattr(core, "_codex_manager_identity", lambda: None)
    assert core._verified_launch_origin() == ""
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: {"session_id": "not-a-uuid"})
    assert core._verified_launch_origin() == ""
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: {"session_id": NEW})
    assert core._verified_launch_origin() == NEW
