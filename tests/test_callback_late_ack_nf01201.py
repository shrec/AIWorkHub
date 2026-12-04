"""NF-2026-01201: an ack that arrives after its claim lease expired.

A review can outlive ``lease_seconds``; another claim's
``_reclaim_expired_batches`` then reverts the batch to pending.  The expired
owner's ack on that still-pending batch is a late ack (delivered, never
redelivered); on a batch already re-claimed under a successor lease it is
``lease_superseded`` and mutates nothing.  Foreign leases and other routes
refuse exactly as before.  The clock is injected; nothing sleeps.
"""
from __future__ import annotations

import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiworkhub import callback_store  # noqa: E402
from test_callback_store_lease_cas import _claim_one, _outbox_states  # noqa: E402

OTHER_THREAD = "nf01201-other-thread"


def _advance_clock(monkeypatch, seconds: float) -> str:
    """Inject a ``utc_now`` ``seconds`` past the real clock (same isoformat)."""
    later = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
    monkeypatch.setattr(callback_store, "utc_now", lambda: later)
    return later


def _full_row(conn, batch_id: str) -> dict:
    return dict(
        conn.execute("SELECT * FROM callback_batches WHERE batch_id=?", (batch_id,)).fetchone()
    )


def _route(conn, batch_id: str) -> tuple[str, str]:
    row = _full_row(conn, batch_id)
    return str(row["provider"]), str(row["origin_thread_id"])


def _ack(conn, batch_id: str, lease_id: str, provider: str, origin_thread_id: str) -> dict:
    """The shared ack predicate in its own write transaction, so the refusal
    reason is observable without a claim riding on it."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = callback_store._acknowledge_inside_transaction(
            conn,
            batch_id=batch_id,
            lease_id=lease_id,
            provider=provider,
            origin_thread_id=origin_thread_id,
            now_iso=callback_store.utc_now(),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return result


def _expire_and_reclaim_elsewhere(conn, monkeypatch, batch_id: str, lease_a: str) -> None:
    """Advance past the lease and let ANOTHER route's claim run the unscoped
    reclaim; that claim's pick is scoped away, so the batch stays pending."""
    _advance_clock(monkeypatch, 3600)
    assert (
        callback_store.claim_pending_callback_batch(
            conn, lease_seconds=30, origin_thread_id=OTHER_THREAD,
        )
        is None
    )
    row = _full_row(conn, batch_id)
    assert row["state"] == "pending"
    assert row["lease_id"] == ""
    assert row["expired_lease_id"] == lease_a
    assert _outbox_states(conn, batch_id) == ["pending"]


def test_late_ack_on_pending_batch_is_acknowledged_and_not_redelivered(tmp_path, monkeypatch):
    conn, claim = _claim_one(tmp_path)
    batch_id, lease_a = claim["batch_id"], claim["lease_id"]
    provider, thread = _route(conn, batch_id)
    _expire_and_reclaim_elsewhere(conn, monkeypatch, batch_id, lease_a)

    # The seeded route carries no provider, which ``acknowledge_then_claim``
    # refuses up front, so the shared ack predicate is driven directly and
    # the route's own claim follows it.
    ack = _ack(conn, batch_id, lease_a, provider, thread)

    assert ack == {
        "acknowledged": True, "batch_id": batch_id, "reason": "late_ack_after_lease_expiry",
    }
    assert callback_store.claim_pending_callback_batch(
        conn, lease_seconds=30, origin_thread_id=thread,
    ) is None
    assert _full_row(conn, batch_id)["state"] == "delivered"
    assert _outbox_states(conn, batch_id) == ["delivered"]
    assert callback_store.claim_pending_callback_batch(conn, lease_seconds=30) is None
    # A second ack of the same batch keeps refusing.
    assert _ack(conn, batch_id, lease_a, provider, thread)["reason"] == "batch_not_inflight:delivered"
    # The claim loop's re-apply after a rollback recognises its own late ack
    # (the late ack restored lease_id, so the idempotent path matches it).
    conn.execute("BEGIN IMMEDIATE")
    try:
        again = callback_store._acknowledge_inside_transaction(
            conn, batch_id=batch_id, lease_id=lease_a, provider=provider,
            origin_thread_id=thread, now_iso=callback_store.utc_now(),
            idempotent_on_delivered=True,
        )
    finally:
        conn.rollback()
    assert again["reason"] == "already_delivered"


def test_explicit_ack_accepts_late_ack(tmp_path, monkeypatch):
    conn, claim = _claim_one(tmp_path)
    batch_id, lease_a = claim["batch_id"], claim["lease_id"]
    provider, thread = _route(conn, batch_id)
    _expire_and_reclaim_elsewhere(conn, monkeypatch, batch_id, lease_a)

    assert callback_store.acknowledge_callback_batch(
        conn, batch_id, lease_a, provider=provider, origin_thread_id=thread,
    ) is True
    assert _full_row(conn, batch_id)["state"] == "delivered"
    assert _outbox_states(conn, batch_id) == ["delivered"]
    assert callback_store.claim_pending_callback_batch(conn, lease_seconds=30) is None


def test_stale_ack_on_reclaimed_batch_is_lease_superseded_without_mutation(tmp_path, monkeypatch):
    conn, claim_a = _claim_one(tmp_path)
    batch_id, lease_a = claim_a["batch_id"], claim_a["lease_id"]
    provider, thread = _route(conn, batch_id)

    _advance_clock(monkeypatch, 3600)
    claim_b = callback_store.claim_pending_callback_batch(conn, lease_seconds=7200)
    assert claim_b is not None and claim_b["batch_id"] == batch_id
    lease_b = claim_b["lease_id"]
    assert lease_b != lease_a
    before = _full_row(conn, batch_id)
    assert before["state"] == "inflight"
    assert before["lease_id"] == lease_b
    assert before["expired_lease_id"] == lease_a

    assert _ack(conn, batch_id, lease_a, provider, thread) == {
        "acknowledged": False, "batch_id": batch_id, "reason": "lease_superseded",
    }
    assert callback_store.acknowledge_callback_batch(
        conn, batch_id, lease_a, provider=provider, origin_thread_id=thread,
    ) is False
    assert _full_row(conn, batch_id) == before
    assert _outbox_states(conn, batch_id) == ["inflight"]

    assert callback_store.acknowledge_callback_batch(
        conn, batch_id, lease_b, provider=provider, origin_thread_id=thread,
    ) is True
    assert _full_row(conn, batch_id)["state"] == "delivered"
    assert _outbox_states(conn, batch_id) == ["delivered"]


def test_foreign_lease_on_expired_batch_refuses_as_before(tmp_path, monkeypatch):
    conn, claim = _claim_one(tmp_path)
    batch_id, lease_a = claim["batch_id"], claim["lease_id"]
    provider, thread = _route(conn, batch_id)
    _expire_and_reclaim_elsewhere(conn, monkeypatch, batch_id, lease_a)
    before = _full_row(conn, batch_id)
    foreign = uuid.uuid4().hex
    assert foreign != lease_a

    assert _ack(conn, batch_id, foreign, provider, thread) == {
        "acknowledged": False, "batch_id": batch_id, "reason": "batch_not_inflight:pending",
    }
    assert _full_row(conn, batch_id) == before
    assert _outbox_states(conn, batch_id) == ["pending"]

    # Crash recovery is unchanged: the unacked batch is redelivered.
    redelivered = callback_store.claim_pending_callback_batch(conn, lease_seconds=7200)
    assert redelivered is not None and redelivered["batch_id"] == batch_id


@pytest.mark.parametrize("mismatch", ["origin_thread", "provider"])
def test_expired_lease_from_another_route_refuses(tmp_path, monkeypatch, mismatch):
    conn, claim = _claim_one(tmp_path)
    batch_id, lease_a = claim["batch_id"], claim["lease_id"]
    provider, thread = _route(conn, batch_id)
    _expire_and_reclaim_elsewhere(conn, monkeypatch, batch_id, lease_a)
    before = _full_row(conn, batch_id)
    if mismatch == "origin_thread":
        thread = OTHER_THREAD
    else:
        provider = provider + "-other"

    assert _ack(conn, batch_id, lease_a, provider, thread) == {
        "acknowledged": False, "batch_id": batch_id, "reason": "batch_not_inflight:pending",
    }
    assert _full_row(conn, batch_id) == before
    assert _outbox_states(conn, batch_id) == ["pending"]
