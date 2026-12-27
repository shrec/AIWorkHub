"""NF-2026-02820: a queued review_ready callback waits for its live review chain.

Measured in one manager session: 70 of 261 callback_wait replies delivered only
cards whose quality-review chain was still running, so the manager woke, could
decide nothing, acked and waited again. The seed already held such a card; the
claim and the watcher's peek did not, and the seed let go after 30 minutes even
while the chain was live.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import callback_store, core, review_lifecycle, task_store  # noqa: E402

SESSION = "SESSION-NF02820"
PROVIDER = "claude"
GRACE = callback_store.DEFERRED_REVIEW_WAKE_GRACE
CEILING = callback_store.DEFERRED_REVIEW_LIVE_CHAIN_CEILING
PAST_GRACE = GRACE + timedelta(minutes=15)


@contextmanager
def _db(*, readonly: bool = False):
    conn = core._canonical_connect(readonly=readonly)
    try:
        yield conn
    finally:
        conn.close()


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
    monkeypatch.setattr(
        core, "_claude_manager_identity",
        lambda: {"provider": PROVIDER, "session_id": SESSION},
    )
    with _db() as conn:
        callback_store.init_db(conn)
        callback_store._ensure_tasks_origin_thread_column(conn)
        review_lifecycle.ensure_schema(conn)
        conn.commit()
    return root


def _insert_card(
    task_id: str, *, age: timedelta = PAST_GRACE, deferred: bool = True,
    status: str = "review", substatus: str = "review_ready",
) -> None:
    now = callback_store.utc_now()
    request_id = f"req-{task_id}"
    evidence: dict = {"request_id": request_id}
    if deferred:
        evidence["manager_callback_deferred"] = {"reason": "system_quality_review_pending"}
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1",
        "task_id": task_id, "status": status, "worker_status": status,
        "runner": "r", "topic": "t", "origin_thread_id": SESSION,
        "coordinator_provider": PROVIDER, "terminal_substatus": substatus,
        "claim_epoch": 1, "launch_request_id": request_id,
        "terminal_review": {
            "substatus": substatus,
            "recorded_at": (datetime.now(timezone.utc) - age).isoformat(),
            "evidence": evidence,
        },
    }
    with _db() as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, origin_thread_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "r", "t", status, status, "high", "",
             json.dumps(card, sort_keys=True), now, now, SESSION),
        )
        conn.commit()


def _insert_chain(task_id: str, action_states: list[str]) -> None:
    now = callback_store.utc_now()
    request_id = f"req-{task_id}"
    with _db() as conn:
        chain_id = conn.execute(
            "INSERT INTO review_chains(target_task_id, target_request_id, claim_epoch, "
            "packet_sha256, candidate_sha256, chain_identity_json, chain_identity_sha256, "
            "created_at) VALUES(?,?,?,?,?,?,?,?)",
            (task_id, request_id, "1", "p" * 64, "c" * 64, "{}", uuid.uuid4().hex, now),
        ).lastrowid
        for index, state in enumerate(action_states):
            conn.execute(
                "INSERT INTO review_action_outbox(chain_id, action_index, phase, action_type, "
                "target_task_id, target_request_id, claim_epoch, descriptor_json, "
                "descriptor_sha256, state, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (chain_id, index, "review", f"action_{index}", task_id, request_id, "1",
                 "{}", "d" * 64, state, now, now),
            )
        conn.commit()


def _queue(task_id: str, transition: str = "review_ready") -> None:
    with _db() as conn:
        assert callback_store.enqueue_callback(
            conn, task_id, SESSION, transition, provider=PROVIDER,
            episode_id="1", request_id=f"req-{task_id}",
        )


def _held_card(task_id: str = "T-HELD", *, age: timedelta = PAST_GRACE) -> None:
    """A queued review_ready callback whose review chain is still running."""
    _insert_card(task_id, age=age)
    _insert_chain(task_id, ["completed", "pending"])
    _queue(task_id)


def _failed_card(task_id: str = "T-FAILED") -> None:
    _insert_card(task_id, deferred=False, status="blocked", substatus="worker_failed")
    _queue(task_id, "worker_failed")


def _put_in_pending_batch(batch_id: str, *task_ids: str) -> None:
    now = callback_store.utc_now()
    with _db() as conn:
        conn.execute(
            "INSERT INTO callback_batches(batch_id, provider, origin_thread_id, state, "
            "created_at, updated_at, member_count) VALUES(?,?,?,'pending',?,?,?)",
            (batch_id, PROVIDER, SESSION, now, now, len(task_ids)),
        )
        for task_id in task_ids:
            conn.execute(
                "UPDATE callback_outbox SET batch_id=? WHERE task_id=?", (batch_id, task_id)
            )
        conn.commit()


def _write_receipt(task_id: str) -> None:
    with _db() as conn:
        card = json.loads(
            conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]
        )
        card["manager_ready_receipt"] = {"manager_ready": {"target_task_id": task_id}}
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?", (json.dumps(card), task_id)
        )
        conn.commit()


def _finish_chain(task_id: str) -> None:
    with _db() as conn:
        conn.execute(
            "UPDATE review_action_outbox SET state='failed' "
            "WHERE target_task_id=? AND state IN ('pending', 'leased')", (task_id,),
        )
        conn.commit()


def _claim(**kwargs):
    with _db() as conn:
        return callback_store.claim_pending_callback_batch(
            conn, provider=PROVIDER, origin_thread_id=SESSION, **kwargs
        )


def _peek():
    with _db(readonly=True) as conn:
        return callback_store.peek_claimable_callback(
            conn, provider=PROVIDER, origin_thread_id=SESSION
        )


def _rows(sql: str, *params) -> list[tuple]:
    with _db() as conn:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]


def _outbox(task_id: str) -> list[tuple]:
    return _rows("SELECT state, batch_id FROM callback_outbox WHERE task_id=?", task_id)


def _ids(batch) -> list[str]:
    return [member["task_id"] for member in batch["members"]]


# --- acceptance: the wait and the peek hold a live chain's member ------------

@pytest.mark.parametrize("live_state", ["pending", "leased"])
def test_wait_and_peek_hold_a_queued_review_with_a_live_chain_past_the_grace(repo, live_state):
    _insert_card("T-HELD")
    _insert_chain("T-HELD", ["completed", live_state])
    _queue("T-HELD")

    assert _peek() is None
    reply = core.claude_callback_wait(timeout_seconds=1)

    assert reply["status"] == "timeout_no_callback"
    assert "skipped_stale" not in reply
    assert _outbox("T-HELD") == [("pending", "")]
    # Polling a held card leaves no lease and no batch rows behind.
    assert _rows("SELECT batch_id FROM callback_batches") == []


@pytest.mark.parametrize("finish", [_write_receipt, _finish_chain])
def test_the_held_row_is_delivered_once_the_chain_finishes(repo, finish):
    _held_card()
    assert _claim() is None

    finish("T-HELD")

    assert [m["task_id"] for m in _peek()["members"]] == ["T-HELD"]
    reply = core.claude_callback_wait(timeout_seconds=1)
    assert reply["status"] == "callback_ready"
    assert _ids(reply) == ["T-HELD"]
    assert _outbox("T-HELD") == [("inflight", reply["batch_id"])]


def test_a_mixed_queue_delivers_only_the_actionable_member(repo):
    _held_card()
    _failed_card()

    assert [m["task_id"] for m in _peek()["members"]] == ["T-FAILED"]
    first = core.claude_callback_wait(timeout_seconds=1)
    assert first["status"] == "callback_ready"
    assert _ids(first) == ["T-FAILED"]
    assert _outbox("T-HELD") == [("pending", "")]

    _write_receipt("T-HELD")
    second = core.claude_callback_wait(
        timeout_seconds=1, ack_batch_id=first["batch_id"], ack_lease_id=first["lease_id"]
    )
    assert second["ack"]["acknowledged"] is True
    assert _ids(second) == ["T-HELD"]
    assert _outbox("T-FAILED") == [("delivered", first["batch_id"])]


# --- batches that already exist ---------------------------------------------

def test_an_existing_mixed_batch_is_claimed_without_its_held_member(repo):
    _held_card()
    _failed_card()
    _put_in_pending_batch("b-mixed", "T-HELD", "T-FAILED")

    assert [m["task_id"] for m in _peek()["members"]] == ["T-FAILED"]
    batch = _claim()

    assert batch["batch_id"] == "b-mixed"
    assert _ids(batch) == ["T-FAILED"]
    assert _outbox("T-HELD") == [("pending", "")]
    assert _rows("SELECT member_count FROM callback_batches") == [(1,)]


def test_a_wholly_held_batch_is_left_alone_and_blocks_nothing_behind_it(repo):
    _held_card()
    _put_in_pending_batch("b-held", "T-HELD")
    assert _peek() is None
    assert _claim() is None

    _failed_card()
    assert _ids(_claim()) == ["T-FAILED"]
    assert _outbox("T-HELD") == [("pending", "b-held")]
    assert _rows(
        "SELECT state, lease_id, attempts FROM callback_batches WHERE batch_id='b-held'"
    ) == [("pending", "", 0)]


def test_held_rows_do_not_use_up_the_batch_limit(repo):
    _held_card("T-HELD-1")
    _held_card("T-HELD-2")
    _failed_card()
    assert _ids(_claim(max_members=1)) == ["T-FAILED"]


def test_a_held_card_that_moved_on_is_superseded_as_before(repo):
    _held_card()
    with _db() as conn:
        conn.execute("UPDATE tasks SET status='finished', worker_status='done'")
        conn.commit()
    assert _claim() is None
    assert _outbox("T-HELD")[0][0] == "superseded"


def test_a_card_whose_automatic_accept_is_running_waits_for_its_outcome(repo):
    """NF-2026-03266: every reviewer action is terminal while the lane accepts."""
    from aiworkhub import auto_accept_lane

    _insert_card("T-HELD")
    _insert_chain("T-HELD", ["completed", "completed"])
    _queue("T-HELD")
    now = callback_store.utc_now()
    with _db() as conn:
        assert auto_accept_lane.claim_attempt(
            conn, chain_id=1, task_id="T-HELD", request_id="req-T-HELD", owner="lane", now=now,
        )
        conn.commit()
    assert _peek() is None
    assert _claim() is None

    # An owner that cannot be proven alive holds only while its claim is young.
    with _db() as conn:
        conn.execute(
            "UPDATE auto_accept_lane_attempts SET started_at='2020-01-01T00:00:00+00:00'"
        )
        conn.commit()
    assert [m["task_id"] for m in _peek()["members"]] == ["T-HELD"]

    with _db() as conn:
        conn.execute("UPDATE auto_accept_lane_attempts SET started_at=?", (now,))
        auto_accept_lane.finish_attempt(conn, chain_id=1, outcome={"state": "refused"}, now=now)
        conn.commit()
    assert _ids(_claim()) == ["T-HELD"]


# --- how long a hold may last -------------------------------------------------

def test_a_missing_chain_is_held_only_for_the_grace(repo):
    _insert_card("T-YOUNG", age=GRACE - timedelta(minutes=5))
    _queue("T-YOUNG")
    assert _claim() is None

    _insert_card("T-OLD", age=PAST_GRACE)
    _queue("T-OLD")
    assert _ids(_claim()) == ["T-OLD"]
    assert _outbox("T-YOUNG") == [("pending", "")]


def test_a_live_chain_is_held_at_most_until_the_ceiling(repo):
    _held_card("T-BELOW", age=CEILING - timedelta(minutes=5))
    assert _claim() is None

    _held_card("T-ABOVE", age=CEILING + timedelta(minutes=5))
    assert _ids(_claim()) == ["T-ABOVE"]
    assert _outbox("T-BELOW") == [("pending", "")]


def test_the_seed_holds_a_live_chain_past_the_grace_too(repo):
    _insert_card("T-SEED")
    _insert_chain("T-SEED", ["pending"])
    with _db() as conn:
        assert callback_store.seed_missing_review_callbacks(
            conn, provider=PROVIDER, origin_thread_id=SESSION
        ) == 0
    assert _peek() is None
    assert _outbox("T-SEED") == []


# --- an explicit release ------------------------------------------------------

def _release(task_id: str) -> bool:
    with _db() as conn:
        return callback_store.release_deferred_review_wake(conn, task_id, reason="no reviewer")


def test_a_release_of_an_already_queued_wake_unholds_it(repo):
    _held_card()
    assert _claim() is None

    # Nothing new is enqueued, but the release is recorded, exactly once.
    assert _release("T-HELD") is False
    assert _release("T-HELD") is False
    assert _rows(
        "SELECT COUNT(*) FROM task_events WHERE task_id='T-HELD' AND event='review_wake_released'"
    ) == [(1,)]

    assert [m["task_id"] for m in _peek()["members"]] == ["T-HELD"]
    assert _ids(_claim()) == ["T-HELD"]


def test_a_release_of_another_episode_does_not_unhold(repo):
    _held_card()
    with _db() as conn:
        callback_store.append_event(
            conn, "T-HELD", "review_wake_released", "", {"episode_id": "0", "reason": "old"}
        )
    assert _claim() is None


# --- a DB that holds callbacks only -------------------------------------------

def test_a_callback_only_db_without_tasks_holds_nothing(tmp_path, monkeypatch):
    # As in test_manager_callback_watch_nf01892: the stale-member check needs a
    # populated tasks table, the hold must not.
    monkeypatch.setattr(
        callback_store, "_task_still_in_matching_terminal_state", lambda *a, **k: True
    )
    conn = sqlite3.connect(tmp_path / "callbacks.sqlite")
    conn.row_factory = sqlite3.Row
    try:
        # Not init_db: that one creates ``tasks`` as well.
        callback_store._ensure_callback_outbox_table(conn)
        callback_store._ensure_callback_batches_table(conn)
        now = callback_store.utc_now()
        conn.execute(
            "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
            "episode_id, event_id, request_id, state, created_at, updated_at) "
            "VALUES('T1',?,?,'review_ready','1','','req-T1','pending',?,?)",
            (PROVIDER, SESSION, now, now),
        )
        conn.commit()
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='tasks'").fetchone() is None

        peeked = callback_store.peek_claimable_callback(
            conn, provider=PROVIDER, origin_thread_id=SESSION
        )
        assert [m["task_id"] for m in peeked["members"]] == ["T1"]
        batch = callback_store.claim_pending_callback_batch(
            conn, provider=PROVIDER, origin_thread_id=SESSION
        )
        assert _ids(batch) == ["T1"]
    finally:
        conn.close()
