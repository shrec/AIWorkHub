"""RM-2026-00040: an inflight callback batch with no usable lease is not lost.

``_expired_batch_ids`` only sees inflight batches with a non-empty, comparable
``lease_expires_at``; a batch with an empty or unparseable lease used to stay
inflight forever (members never delivered, manager never woken).  This locks:

* ``stranded_inflight_batches`` reports them read-only with a reason;
* the claim-path reclaim releases empty/unparseable-lease batches idle past
  ``STRANDED_INFLIGHT_GRACE_SECONDS`` and leaves younger ones and valid leases;
* ``callback_bridge_health`` carries ``batches.stranded_inflight_count``.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import callback_store, task_store  # noqa: E402

_GRACE = callback_store.STRANDED_INFLIGHT_GRACE_SECONDS
_ORIGIN = "origin-1"


def _insert_batch(conn, batch_id: str, created: datetime, lease: str, *, state: str = "inflight") -> None:
    stamp = created.isoformat()
    conn.execute(
        "INSERT INTO callback_batches(batch_id, provider, origin_thread_id, state, created_at, "
        "updated_at, member_count, lease_expires_at) VALUES (?, 'claude', ?, ?, ?, ?, 1, ?)",
        (batch_id, _ORIGIN, state, stamp, stamp, lease),
    )
    conn.execute(
        "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, batch_id, transition, "
        "state, created_at, updated_at) VALUES (?, 'claude', ?, ?, 'review_ready', ?, ?, ?)",
        ("T_" + batch_id, _ORIGIN, batch_id, state, stamp, stamp),
    )


def _open(tmp_path):
    conn = callback_store.open_db(tmp_path / "task_queue.sqlite")
    callback_store.init_db(conn)
    return conn


def _batch_state(conn, batch_id: str) -> tuple[str, str]:
    batch = conn.execute("SELECT state FROM callback_batches WHERE batch_id=?", (batch_id,)).fetchone()
    member = conn.execute(
        "SELECT state FROM callback_outbox WHERE batch_id=?", (batch_id,)
    ).fetchone()
    return batch["state"], member["state"]


def _report(conn, now: datetime) -> dict[str, dict]:
    rows = callback_store.stranded_inflight_batches(conn, now=now, grace_seconds=_GRACE)
    return {row["batch_id"]: row for row in rows}


def test_empty_lease_is_reported_and_reclaimed_after_grace(tmp_path):
    conn = _open(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        old = now - timedelta(seconds=_GRACE + 600)
        _insert_batch(conn, "b_empty_old", old, "")
        conn.commit()

        found = _report(conn, now)
        assert set(found) == {"b_empty_old"}
        row = found["b_empty_old"]
        assert row["reason"] == "lease_empty"
        assert row["provider"] == "claude" and row["member_count"] == 1
        assert row["updated_at"] == old.isoformat()
        assert row["age_seconds"] > _GRACE
        # The detector never mutates.
        assert _batch_state(conn, "b_empty_old") == ("inflight", "inflight")

        callback_store._reclaim_expired_batches(conn, now.isoformat())
        assert _batch_state(conn, "b_empty_old") == ("pending", "pending")
        assert _report(conn, now) == {}
    finally:
        conn.close()


def test_empty_lease_younger_than_grace_is_reported_but_not_reclaimed(tmp_path):
    conn = _open(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        _insert_batch(conn, "b_empty_young", now - timedelta(seconds=_GRACE - 600), "")
        conn.commit()

        found = _report(conn, now)
        assert found["b_empty_young"]["reason"] == "lease_empty"
        assert found["b_empty_young"]["age_seconds"] < _GRACE

        callback_store._reclaim_expired_batches(conn, now.isoformat())
        assert _batch_state(conn, "b_empty_young") == ("inflight", "inflight")
    finally:
        conn.close()


def test_unparseable_lease_is_reported_and_reclaimed_after_grace(tmp_path):
    conn = _open(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        old = now - timedelta(seconds=_GRACE + 600)
        _insert_batch(conn, "b_garbled_old", old, "not-a-time")
        _insert_batch(conn, "b_garbled_young", now - timedelta(seconds=60), "not-a-time")
        conn.commit()

        found = _report(conn, now)
        assert {k: v["reason"] for k, v in found.items()} == {
            "b_garbled_old": "lease_unparseable",
            "b_garbled_young": "lease_unparseable",
        }

        callback_store._reclaim_expired_batches(conn, now.isoformat())
        assert _batch_state(conn, "b_garbled_old") == ("pending", "pending")
        assert _batch_state(conn, "b_garbled_young") == ("inflight", "inflight")
    finally:
        conn.close()


def test_valid_unexpired_lease_is_neither_reported_nor_touched(tmp_path):
    conn = _open(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        old = now - timedelta(seconds=_GRACE + 600)
        _insert_batch(conn, "b_live", old, (now + timedelta(minutes=5)).isoformat())
        conn.commit()

        assert _report(conn, now) == {}
        callback_store._reclaim_expired_batches(conn, now.isoformat())
        assert _batch_state(conn, "b_live") == ("inflight", "inflight")
    finally:
        conn.close()


def test_lease_expired_past_grace_is_reported(tmp_path):
    conn = _open(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        _insert_batch(conn, "b_stale", now - timedelta(hours=2),
                      (now - timedelta(seconds=_GRACE + 60)).isoformat())
        _insert_batch(conn, "b_just_expired", now - timedelta(hours=2),
                      (now - timedelta(seconds=30)).isoformat())
        conn.commit()

        assert {k: v["reason"] for k, v in _report(conn, now).items()} == {
            "b_stale": "lease_expired_past_grace",
        }
    finally:
        conn.close()


def test_health_payload_carries_stranded_inflight_count(tmp_path, monkeypatch):
    db_path = tmp_path / "task_queue.sqlite"
    conn = _open(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        conn.execute("CREATE TABLE IF NOT EXISTS tasks(task_id TEXT)")
        _insert_batch(conn, "b_empty", now - timedelta(hours=1), "")
        _insert_batch(conn, "b_garbled", now - timedelta(hours=1), "garbage")
        _insert_batch(conn, "b_live", now - timedelta(hours=1), (now + timedelta(minutes=5)).isoformat())
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(task_store, "_require_ready", lambda root: (None, db_path))

    def connect(path, *, readonly=False):
        assert readonly is True, "health must read through the read-only connection"
        return callback_store.open_db(path)

    monkeypatch.setattr(task_store, "_connect", connect)
    health = task_store.callback_bridge_health(tmp_path)
    assert health["batches"]["stranded_inflight_count"] == 2
    assert health["batches"]["by_state"]["inflight"] == 3
