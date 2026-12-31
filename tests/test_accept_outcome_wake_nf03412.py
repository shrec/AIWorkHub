"""NF-2026-03412: the outcome wake of a detached accept survives every decided-card rule.

A detached accept files its outcome as a ``callback_outbox`` row whose episode
starts with ``DECISION_OUTCOME_EPISODE_PREFIX``.  The card is decided by then, so
each rule that drops the wake of a decided card (the watcher's skip_decided peek,
the rebind, the stale prune, the decision settle, the dead-letter recovery) used
to drop this row too and the manager was never woken.  The exemption lives in the
shared predicates; an ordinary review_ready row of a decided card is still
skipped and superseded.  Every test runs against a real store.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import callback_store, manager_callback_watch  # noqa: E402

TASK_ID = "NF-2026-90412"
SESSION = "claude-session-3412"
NEW_SESSION = "claude-session-3412-new"
REQUEST_ID = "req-3412"
EPISODE = callback_store.decision_outcome_episode("aj-3412", "tok-3412")

DECIDED_CARDS = [
    pytest.param("finished", "", id="accepted"),
    pytest.param("archived", "2026-12-30T10:00:00+00:00", id="archived"),
]


def _store(tmp_path: Path, status: str, archived_at: str) -> sqlite3.Connection:
    """A real callback store holding one decided card."""
    conn = callback_store.open_db(tmp_path / "task_queue.sqlite")
    callback_store.init_db(conn)
    now = callback_store.utc_now()
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1",
        "task_id": TASK_ID,
        "status": status,
        "worker_status": "done",
        "runner": "r",
        "topic": "task_mcp",
        "priority": "high",
        "objective": "outcome-wake",
        "origin_thread_id": SESSION,
        "claim_epoch": 0,
    }
    conn.execute(
        "INSERT INTO tasks (task_id, runner, topic, status, worker_status, priority, objective,"
        " card_json, created_at, updated_at, origin_thread_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            TASK_ID, "r", "task_mcp", status, "done", "high", card["objective"],
            json.dumps(card, sort_keys=True), now, now, SESSION,
        ),
    )
    if archived_at:
        conn.execute("UPDATE tasks SET archived_at=? WHERE task_id=?", (archived_at, TASK_ID))
    conn.commit()
    return conn


def _file_outcome(conn: sqlite3.Connection) -> None:
    assert callback_store.enqueue_callback(
        conn, TASK_ID, SESSION, "review_ready", provider="claude",
        episode_id=EPISODE, event_id="aj-3412", request_id=REQUEST_ID,
    )


def _file_ordinary(conn: sqlite3.Connection) -> None:
    assert callback_store.enqueue_callback(
        conn, TASK_ID, SESSION, "review_ready", provider="claude", episode_id="0",
    )


def _states(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        str(row["episode_id"]): str(row["state"])
        for row in conn.execute("SELECT episode_id, state FROM callback_outbox").fetchall()
    }


@pytest.mark.parametrize(("status", "archived_at"), DECIDED_CARDS)
def test_the_peek_returns_the_outcome_with_and_without_skip_decided(tmp_path, status, archived_at):
    conn = _store(tmp_path, status, archived_at)
    try:
        _file_outcome(conn)

        plain = callback_store.peek_claimable_callback(
            conn, provider="claude", origin_thread_id=SESSION
        )
        skipping = callback_store.peek_claimable_callback(
            conn, provider="claude", origin_thread_id=SESSION, skip_decided=True
        )

        assert plain is not None
        assert [m["task_id"] for m in plain["members"]] == [TASK_ID]
        assert plain["members"][0]["episode_id"] == EPISODE
        assert not callback_store.peek_batch_decided(conn, plain)
        assert skipping is not None
        assert skipping["members"] == plain["members"]
    finally:
        conn.close()


@pytest.mark.parametrize(("status", "archived_at"), DECIDED_CARDS)
def test_the_watcher_wakes_on_the_outcome(tmp_path, status, archived_at):
    conn = _store(tmp_path, status, archived_at)
    try:
        _file_outcome(conn)
        args = argparse.Namespace(provider="claude", origin_thread_id=SESSION)

        batch = manager_callback_watch._peek_once(tmp_path / "task_queue.sqlite", args, False)

        assert batch is not None
        assert [m["task_id"] for m in batch["members"]] == [TASK_ID]
    finally:
        conn.close()


def test_an_ordinary_review_ready_of_a_decided_card_is_still_skipped(tmp_path):
    conn = _store(tmp_path, "finished", "")
    try:
        _file_ordinary(conn)
        args = argparse.Namespace(provider="claude", origin_thread_id=SESSION)
        member = {"task_id": TASK_ID, "state": "review_ready"}

        # A member without the field behaves as before: decided.
        assert callback_store.peek_batch_decided(conn, {"batch_id": "b", "members": [member]})
        assert callback_store.peek_batch_decided(
            conn, {"batch_id": "b", "members": [{**member, "episode_id": "0"}]}
        )
        assert not callback_store.peek_batch_decided(
            conn, {"batch_id": "b", "members": [{**member, "episode_id": EPISODE}]}
        )
        assert callback_store.peek_claimable_callback(
            conn, provider="claude", origin_thread_id=SESSION, skip_decided=True
        ) is None
        assert manager_callback_watch._peek_once(tmp_path / "task_queue.sqlite", args, False) is None
    finally:
        conn.close()


@pytest.mark.parametrize(("status", "archived_at"), DECIDED_CARDS)
def test_the_rebind_moves_the_outcome_to_the_new_origin(tmp_path, status, archived_at):
    conn = _store(tmp_path, status, archived_at)
    try:
        _file_outcome(conn)

        moved = callback_store.rebind_pending_callbacks(
            conn, provider="claude", origin_thread_id=NEW_SESSION
        )

        row = conn.execute(
            "SELECT state, origin_thread_id FROM callback_outbox WHERE episode_id=?", (EPISODE,)
        ).fetchone()
        assert moved == 1
        assert (row["state"], row["origin_thread_id"]) == ("pending", NEW_SESSION)
    finally:
        conn.close()


@pytest.mark.parametrize(("status", "archived_at"), DECIDED_CARDS)
def test_the_prune_keeps_the_outcome_and_still_prunes_an_ordinary_row(tmp_path, status, archived_at):
    conn = _store(tmp_path, status, archived_at)
    try:
        _file_outcome(conn)
        _file_ordinary(conn)

        result = callback_store.prune_stale_pending_callbacks(conn, provider="claude")

        assert result["pruned"] == 1
        assert _states(conn) == {EPISODE: "pending", "0": "superseded"}
    finally:
        conn.close()


@pytest.mark.parametrize(("status", "archived_at"), DECIDED_CARDS)
def test_settling_the_decision_leaves_a_leased_outcome(tmp_path, status, archived_at):
    conn = _store(tmp_path, status, archived_at)
    try:
        _file_outcome(conn)
        batch = callback_store.claim_pending_callback_batch(
            conn, provider="claude", origin_thread_id=SESSION
        )
        assert batch is not None

        settled = callback_store.settle_decided_leased_batches(conn, task_id=TASK_ID)

        assert settled == []
        assert _states(conn) == {EPISODE: "inflight"}
    finally:
        conn.close()


@pytest.mark.parametrize(("status", "archived_at"), DECIDED_CARDS)
def test_the_claim_delivers_the_outcome_exactly_once_after_prune_and_settle(
    tmp_path, status, archived_at
):
    conn = _store(tmp_path, status, archived_at)
    try:
        _file_outcome(conn)
        callback_store.prune_stale_pending_callbacks(conn, provider="claude")
        callback_store.settle_decided_leased_batches(conn, task_id=TASK_ID)

        first = callback_store.claim_pending_callback_batch(
            conn, provider="claude", origin_thread_id=SESSION
        )
        second = callback_store.claim_pending_callback_batch(
            conn, provider="claude", origin_thread_id=SESSION
        )

        assert first is not None
        assert TASK_ID in json.dumps(first, default=str)
        assert second is None
        assert _states(conn) == {EPISODE: "inflight"}
    finally:
        conn.close()
