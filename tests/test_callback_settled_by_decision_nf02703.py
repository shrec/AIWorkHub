"""NF-2026-02703: deciding a card settles its leased callback batch.

After accept / reject_review / archive / supersede the leased (inflight) batch
that carried the card's wake is acknowledged by AIWorkHub itself
(``settled_by_decision``) when every member is decided; an expired-lease batch
of decided members is settled by the claim path instead of redelivered; the
explicit ack of a settled batch is idempotent (``already_settled``).  A batch
with any undecided member, and every other route's batch, is left untouched.
The clock is injected; nothing sleeps.
"""
from __future__ import annotations

import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiworkhub import callback_store, core  # noqa: E402
from test_callback_store_lease_cas import (  # noqa: E402
    _make_db,
    _outbox_states,
    _seed_review_task,
)


def _new_task(conn, session_id: str) -> str:
    task_id = f"TASK_{uuid.uuid4().hex[:12]}"
    _seed_review_task(conn, task_id, session_id)
    return task_id


def _set_status(conn, task_id: str, status: str) -> None:
    conn.execute("UPDATE tasks SET status=? WHERE task_id=?", (status, task_id))
    conn.commit()


def _batch(conn, batch_id: str) -> dict:
    return dict(
        conn.execute("SELECT * FROM callback_batches WHERE batch_id=?", (batch_id,)).fetchone()
    )


def _settled_events(conn, task_id: str) -> list[dict]:
    import json

    rows = conn.execute(
        "SELECT payload_json FROM task_events WHERE task_id=? AND event='callback_settled'",
        (task_id,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def _expire(monkeypatch, seconds: float = 3600) -> None:
    later = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
    monkeypatch.setattr(callback_store, "utc_now", lambda: later)


def _claim(conn, session_id: str) -> dict:
    claim = callback_store.claim_pending_callback_batch(
        conn, lease_seconds=30, origin_thread_id=session_id
    )
    assert claim is not None
    return claim


def test_accept_settles_the_leased_batch(tmp_path):
    conn = _make_db(tmp_path)
    session = str(uuid.uuid4())
    task_id = _new_task(conn, session)
    claim = _claim(conn, session)
    batch_id = claim["batch_id"]
    _set_status(conn, task_id, "finished")

    assert callback_store.settle_decided_leased_batches(conn, task_id=task_id) == [batch_id]

    row = _batch(conn, batch_id)
    assert row["state"] == "delivered"
    assert row["settled_reason"] == callback_store.SETTLED_BY_DECISION_REASON == "settled_by_decision"
    assert row["lease_id"] == claim["lease_id"]
    assert _outbox_states(conn, batch_id) == ["delivered"]
    events = _settled_events(conn, task_id)
    assert [e["reason"] for e in events] == ["settled_by_decision"]
    assert events[0]["batch_id"] == batch_id
    # Nothing is left to redeliver and a second pass settles nothing.
    assert callback_store.settle_decided_leased_batches(conn, task_id=task_id) == []
    assert callback_store.claim_pending_callback_batch(conn, lease_seconds=30) is None


def test_reject_settles_the_leased_batch_even_though_the_card_is_pending_again(tmp_path):
    conn = _make_db(tmp_path)
    session = str(uuid.uuid4())
    task_id = _new_task(conn, session)
    batch_id = _claim(conn, session)["batch_id"]
    _set_status(conn, task_id, "pending")  # reject_review(to="pending") requeues the card

    assert callback_store.settle_decided_leased_batches(conn, task_id=task_id) == [batch_id]
    assert _batch(conn, batch_id)["state"] == "delivered"
    assert _outbox_states(conn, batch_id) == ["delivered"]


def test_without_a_decision_claim_the_batch_stays_inflight(tmp_path):
    conn = _make_db(tmp_path)
    session = str(uuid.uuid4())
    task_id = _new_task(conn, session)
    batch_id = _claim(conn, session)["batch_id"]

    assert callback_store.settle_decided_leased_batches(
        conn, task_id=task_id, decided_now=False
    ) == []
    assert _batch(conn, batch_id)["state"] == "inflight"
    assert _outbox_states(conn, batch_id) == ["inflight"]


def test_mixed_batch_with_an_undecided_member_is_not_settled(tmp_path):
    conn = _make_db(tmp_path)
    session = str(uuid.uuid4())
    decided = _new_task(conn, session)
    undecided = _new_task(conn, session)
    claim = _claim(conn, session)
    batch_id = claim["batch_id"]
    assert len(claim["members"]) == 2
    _set_status(conn, decided, "finished")

    assert callback_store.settle_decided_leased_batches(conn, task_id=decided) == []

    row = _batch(conn, batch_id)
    assert row["state"] == "inflight"
    assert row["settled_reason"] == ""
    assert _outbox_states(conn, batch_id) == ["inflight", "inflight"]
    assert _settled_events(conn, decided) == []
    assert _settled_events(conn, undecided) == []
    # Once the second member is decided too, the whole batch settles.
    _set_status(conn, undecided, "archived")
    assert callback_store.settle_decided_leased_batches(conn, task_id=undecided) == [batch_id]
    assert len(_settled_events(conn, decided)) == 1
    assert len(_settled_events(conn, undecided)) == 1


def test_claim_path_settles_an_expired_batch_of_decided_members(tmp_path, monkeypatch):
    conn = _make_db(tmp_path)
    session = str(uuid.uuid4())
    task_id = _new_task(conn, session)
    claim = _claim(conn, session)
    batch_id = claim["batch_id"]
    _set_status(conn, task_id, "superseded")
    _expire(monkeypatch)

    again = callback_store.claim_pending_callback_batch(
        conn, lease_seconds=30, origin_thread_id=session
    )

    assert again is None  # not re-leased, not redelivered
    row = _batch(conn, batch_id)
    assert row["state"] == "delivered"
    assert row["settled_reason"] == "settled_by_decision"
    assert row["attempts"] == 1
    assert _outbox_states(conn, batch_id) == ["delivered"]
    assert [e["reason"] for e in _settled_events(conn, task_id)] == ["settled_by_decision"]


def test_claim_path_still_redelivers_an_expired_batch_with_an_undecided_member(
    tmp_path, monkeypatch
):
    conn = _make_db(tmp_path)
    session = str(uuid.uuid4())
    decided = _new_task(conn, session)
    _new_task(conn, session)
    batch_id = _claim(conn, session)["batch_id"]
    _set_status(conn, decided, "finished")
    _expire(monkeypatch)

    again = callback_store.claim_pending_callback_batch(
        conn, lease_seconds=30, origin_thread_id=session
    )

    assert again is not None
    assert again["batch_id"] == batch_id
    assert again["attempts"] == 2
    assert _batch(conn, batch_id)["settled_reason"] == ""


def test_explicit_ack_of_a_settled_batch_is_already_settled_and_changes_nothing(tmp_path):
    conn = _make_db(tmp_path)
    session = str(uuid.uuid4())
    task_id = _new_task(conn, session)
    claim = _claim(conn, session)
    batch_id, lease_id = claim["batch_id"], claim["lease_id"]
    _set_status(conn, task_id, "finished")
    callback_store.settle_decided_leased_batches(conn, task_id=task_id)
    before = _batch(conn, batch_id)

    result = callback_store.acknowledge_callback_batch_result(
        conn, batch_id, lease_id,
        provider=str(before["provider"]), origin_thread_id=str(before["origin_thread_id"]),
    )

    assert result == {"acknowledged": True, "batch_id": batch_id, "reason": "already_settled"}
    assert _batch(conn, batch_id) == before
    assert _outbox_states(conn, batch_id) == ["delivered"]
    # A foreign lease is still refused, not swallowed by the settled marker.
    foreign = callback_store.acknowledge_callback_batch_result(
        conn, batch_id, uuid.uuid4().hex,
        provider=str(before["provider"]), origin_thread_id=str(before["origin_thread_id"]),
    )
    assert foreign["acknowledged"] is False


def test_other_routes_and_other_batches_are_never_touched(tmp_path, monkeypatch):
    conn = _make_db(tmp_path)
    session_a, session_b = str(uuid.uuid4()), str(uuid.uuid4())
    task_a = _new_task(conn, session_a)
    task_b = _new_task(conn, session_b)
    batch_a = _claim(conn, session_a)["batch_id"]
    batch_b = _claim(conn, session_b)["batch_id"]
    _set_status(conn, task_a, "finished")

    assert callback_store.settle_decided_leased_batches(conn, task_id=task_a) == [batch_a]

    assert _batch(conn, batch_a)["state"] == "delivered"
    other = _batch(conn, batch_b)
    assert other["state"] == "inflight"
    assert other["settled_reason"] == ""
    assert _outbox_states(conn, batch_b) == ["inflight"]
    assert _settled_events(conn, task_b) == []

    # The claim path settles only the claimer's own route.
    _set_status(conn, task_b, "finished")
    _expire(monkeypatch)
    callback_store.claim_pending_callback_batch(
        conn, lease_seconds=30, origin_thread_id=session_a
    )
    assert _batch(conn, batch_b)["settled_reason"] == ""


def test_core_wrapper_reports_settled_ids_and_never_raises(tmp_path, monkeypatch):
    conn = _make_db(tmp_path)
    session = str(uuid.uuid4())
    task_id = _new_task(conn, session)
    batch_id = _claim(conn, session)["batch_id"]
    _set_status(conn, task_id, "finished")

    monkeypatch.setattr(core, "_canonical_connect", lambda: conn)
    assert core.settle_callbacks_after_decision(task_id) == {"callback_settled": [batch_id]}

    def _boom():
        raise RuntimeError("store down")

    monkeypatch.setattr(core, "_canonical_connect", _boom)
    reply = core.settle_callbacks_after_decision(task_id)
    assert reply["callback_settled"] == []
    assert reply["callback_settle_error"] == "store_unavailable:RuntimeError"
