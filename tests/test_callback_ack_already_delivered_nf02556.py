"""NF-2026-02556: an explicit ack after the batch was already delivered.

A batch auto-acked by reference (same-session accept/reject, or the piggyback
ack on the next wait) is ``delivered`` under its lease.  The explicit
``callback_ack`` of that same lease on that same route is idempotent
(``already_delivered``); a different lease or an unknown batch still refuses
and every reply names its reason.  The bool ``acknowledge_callback_batch``
keeps refusing a second ack.
"""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import callback_store, core, manager_callback_wait  # noqa: E402


def _claim_one(tmp_path):
    """Seed one review-ready callback for a fresh session and claim it."""
    conn = callback_store.open_db(tmp_path / "task_queue.sqlite")
    callback_store.init_db(conn)
    session_id = str(uuid.uuid4())
    task_id = f"TASK_{uuid.uuid4().hex[:12]}"
    now = callback_store.utc_now()
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1",
        "task_id": task_id,
        "status": "review",
        "worker_status": "review",
        "runner": "r",
        "topic": "task_mcp",
        "priority": "high",
        "objective": "nf02556",
        "origin_thread_id": session_id,
        "claim_epoch": 0,
    }
    conn.execute(
        """
        INSERT INTO tasks (
          task_id, runner, topic, status, worker_status, priority, objective,
          card_json, created_at, updated_at, origin_thread_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            task_id, "r", "task_mcp", "review", "review", "high", card["objective"],
            json.dumps(card, ensure_ascii=False, sort_keys=True), now, now, session_id,
        ),
    )
    conn.commit()
    callback_store.enqueue_callback(conn, task_id, session_id, "review_ready", episode_id="0")
    claim = callback_store.claim_pending_callback_batch(conn, lease_seconds=30)
    assert claim is not None
    return conn, claim


def _route(conn, batch_id: str) -> tuple[str, str]:
    row = conn.execute(
        "SELECT provider, origin_thread_id FROM callback_batches WHERE batch_id=?",
        (batch_id,),
    ).fetchone()
    return str(row["provider"]), str(row["origin_thread_id"])


def _deliver_by_reference(conn, batch_id, lease_id, provider, thread) -> None:
    assert callback_store.acknowledge_callback_batch(
        conn, batch_id, lease_id, provider=provider, origin_thread_id=thread,
    ) is True


class _KeepOpen:
    """Connection proxy so ``route_callback_ack`` cannot close the test conn."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self) -> None:
        return None


def _route_ack(monkeypatch, conn, provider, thread, batch_id, lease_id) -> dict:
    monkeypatch.setattr(core, "_canonical_connect", lambda: _KeepOpen(conn))
    return manager_callback_wait.route_callback_ack(
        {"session_id": thread}, provider, batch_id, lease_id,
    )


def test_explicit_ack_after_delivery_is_already_delivered(tmp_path, monkeypatch):
    conn, claim = _claim_one(tmp_path)
    batch_id, lease_id = claim["batch_id"], claim["lease_id"]
    provider, thread = _route(conn, batch_id)
    _deliver_by_reference(conn, batch_id, lease_id, provider, thread)

    reply = _route_ack(monkeypatch, conn, provider, thread, batch_id, lease_id)

    assert reply["ok"] is True
    assert reply["status"] == "already_delivered"
    assert reply["reason"] == "already_delivered"
    assert reply["batch_id"] == batch_id


def test_first_explicit_ack_is_delivered(tmp_path, monkeypatch):
    conn, claim = _claim_one(tmp_path)
    batch_id, lease_id = claim["batch_id"], claim["lease_id"]
    provider, thread = _route(conn, batch_id)

    reply = _route_ack(monkeypatch, conn, provider, thread, batch_id, lease_id)

    assert reply["ok"] is True
    assert reply["status"] == "delivered"
    assert "reason" not in reply  # a plain success stays byte-identical


def test_wrong_lease_after_delivery_is_lease_mismatch(tmp_path, monkeypatch):
    conn, claim = _claim_one(tmp_path)
    batch_id, lease_id = claim["batch_id"], claim["lease_id"]
    provider, thread = _route(conn, batch_id)
    _deliver_by_reference(conn, batch_id, lease_id, provider, thread)

    reply = _route_ack(monkeypatch, conn, provider, thread, batch_id, uuid.uuid4().hex)

    assert reply["ok"] is False
    assert reply["status"] == "ack_rejected"
    assert reply["reason"] == "lease_mismatch"


def test_wrong_lease_on_inflight_batch_is_lease_mismatch(tmp_path, monkeypatch):
    conn, claim = _claim_one(tmp_path)
    batch_id = claim["batch_id"]
    provider, thread = _route(conn, batch_id)

    reply = _route_ack(monkeypatch, conn, provider, thread, batch_id, uuid.uuid4().hex)

    assert reply["ok"] is False
    assert reply["status"] == "ack_rejected"
    assert reply["reason"] == "lease_mismatch"


def test_other_route_after_delivery_is_refused(tmp_path, monkeypatch):
    conn, claim = _claim_one(tmp_path)
    batch_id, lease_id = claim["batch_id"], claim["lease_id"]
    provider, thread = _route(conn, batch_id)
    _deliver_by_reference(conn, batch_id, lease_id, provider, thread)

    reply = _route_ack(monkeypatch, conn, provider, "nf02556-other-thread", batch_id, lease_id)

    assert reply["ok"] is False
    assert reply["status"] == "ack_rejected"
    assert reply["reason"] == "origin_thread_mismatch"


def test_unknown_batch_names_batch_not_found(tmp_path, monkeypatch):
    conn, claim = _claim_one(tmp_path)
    provider, thread = _route(conn, claim["batch_id"])

    reply = _route_ack(
        monkeypatch, conn, provider, thread, "nf02556-missing-batch", claim["lease_id"],
    )

    assert reply["ok"] is False
    assert reply["status"] == "ack_rejected"
    assert "batch_not_found" in reply["reason"]


def test_bool_ack_still_refuses_a_second_ack(tmp_path):
    conn, claim = _claim_one(tmp_path)
    batch_id, lease_id = claim["batch_id"], claim["lease_id"]
    provider, thread = _route(conn, batch_id)
    _deliver_by_reference(conn, batch_id, lease_id, provider, thread)

    assert callback_store.acknowledge_callback_batch(
        conn, batch_id, lease_id, provider=provider, origin_thread_id=thread,
    ) is False
