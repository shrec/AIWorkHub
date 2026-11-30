"""NF-2026-01064: legacy-UNIQUE-safe route rebind; ensure survives reconcile failure.

A legacy ``callback_outbox`` still carries the table-level
UNIQUE(task_id, transition, origin_thread_id, episode_id, request_id). The old
bulk ``UPDATE ... SET origin_thread_id=?`` then raised IntegrityError as soon as
one pending row collided with a row the target route already held, aborting
the whole rebind -- and dispatcher_ensure_started with it, so no dispatcher ran.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import callback_bridge, callback_store, core, task_store  # noqa: E402

_LEGACY_OUTBOX_DDL = """
CREATE TABLE callback_outbox (
  outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  provider TEXT NOT NULL DEFAULT '',
  origin_thread_id TEXT NOT NULL DEFAULT '',
  transition TEXT NOT NULL DEFAULT '',
  episode_id TEXT NOT NULL DEFAULT '0',
  event_id TEXT NOT NULL DEFAULT '',
  request_id TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  recovery_count INTEGER NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  lease_id TEXT NOT NULL DEFAULT '',
  lease_expires_at TEXT NOT NULL DEFAULT '',
  batch_id TEXT NOT NULL DEFAULT '',
  UNIQUE(task_id, transition, origin_thread_id, episode_id, request_id)
)
"""


def _db(tmp_path: Path, *, legacy_unique: bool) -> sqlite3.Connection:
    conn = callback_store.open_db(tmp_path / "task_queue.sqlite")
    if legacy_unique:
        conn.execute(_LEGACY_OUTBOX_DDL)
        conn.commit()
    callback_store.init_db(conn)
    return conn


def _review_task(conn: sqlite3.Connection, task_id: str, origin: str) -> None:
    now = callback_store.utc_now()
    card = {
        "task_id": task_id, "status": "review", "worker_status": "review",
        "runner": "r", "topic": "task_mcp", "objective": "nf01064",
        "origin_thread_id": origin, "claim_epoch": 0,
    }
    conn.execute(
        "INSERT INTO tasks(task_id, runner, topic, status, worker_status, objective, "
        "card_json, created_at, updated_at, origin_thread_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (task_id, "r", "task_mcp", "review", "review", "nf01064",
         json.dumps(card, sort_keys=True), now, now, origin),
    )
    conn.commit()


def _outbox(conn, task_id: str, origin: str, state: str, request_id: str = "req-1") -> int:
    now = callback_store.utc_now()
    cursor = conn.execute(
        "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
        "episode_id, request_id, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (task_id, "codex", origin, "review_ready", "0", request_id, state, now, now),
    )
    conn.commit()
    return int(cursor.lastrowid)


def _row(conn, outbox_id: int) -> sqlite3.Row:
    return conn.execute(
        "SELECT state, origin_thread_id, last_error FROM callback_outbox WHERE outbox_id=?",
        (outbox_id,),
    ).fetchone()


def _superseded_events(conn, task_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT payload_json FROM task_events WHERE task_id=? AND event='callback_superseded'",
        (task_id,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def test_legacy_unique_collision_supersedes_instead_of_aborting_rebind(tmp_path):
    conn = _db(tmp_path, legacy_unique=True)
    route_a, route_b = str(uuid.uuid4()), str(uuid.uuid4())
    colliding, other = "TASK_NF01064_COLLIDE", "TASK_NF01064_OTHER"
    _review_task(conn, colliding, route_a)
    _review_task(conn, other, route_a)
    delivered_b = _outbox(conn, colliding, route_b, "delivered")
    pending_a = _outbox(conn, colliding, route_a, "pending")
    other_a = _outbox(conn, other, route_a, "pending")
    # The legacy table-level UNIQUE is really in force on this fixture.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "UPDATE callback_outbox SET origin_thread_id=? WHERE outbox_id=?",
            (route_b, pending_a),
        )
    conn.rollback()

    moved = callback_store.rebind_pending_callbacks(conn, provider="codex", origin_thread_id=route_b)

    assert moved == 1
    assert _row(conn, delivered_b)["state"] == "delivered"
    collided = _row(conn, pending_a)
    assert collided["state"] == "superseded"
    assert collided["origin_thread_id"] == route_a
    assert collided["last_error"] == callback_store.ROUTE_DUPLICATE_REASON
    assert {"transition": "review_ready", "reason": callback_store.ROUTE_DUPLICATE_REASON} in (
        _superseded_events(conn, colliding)
    )
    rebound = _row(conn, other_a)
    assert rebound["state"] == "pending"
    assert rebound["origin_thread_id"] == route_b
    conn.close()


def test_legacy_unique_superseded_twin_integrity_error_supersedes_candidate(tmp_path):
    """A non-live twin passes the pre-check, so only the UNIQUE refuses the
    move: the IntegrityError supersedes that one row, never the rebind."""
    conn = _db(tmp_path, legacy_unique=True)
    route_a, route_b = str(uuid.uuid4()), str(uuid.uuid4())
    task_id, other = "TASK_NF01064_TWIN", "TASK_NF01064_TWIN_OTHER"
    _review_task(conn, task_id, route_a)
    _review_task(conn, other, route_a)
    _outbox(conn, task_id, route_b, "superseded")
    pending_a = _outbox(conn, task_id, route_a, "pending")
    other_a = _outbox(conn, other, route_a, "pending")

    moved = callback_store.rebind_pending_callbacks(conn, provider="codex", origin_thread_id=route_b)

    assert moved == 1
    refused = _row(conn, pending_a)
    assert refused["state"] == "superseded"
    assert refused["last_error"] == callback_store.ROUTE_DUPLICATE_REASON
    assert _row(conn, other_a)["origin_thread_id"] == route_b
    conn.close()


def test_fresh_schema_superseded_twin_does_not_drop_the_live_wake(tmp_path):
    conn = _db(tmp_path, legacy_unique=False)
    route_a, route_b = str(uuid.uuid4()), str(uuid.uuid4())
    task_id = "TASK_NF01064_FRESH"
    _review_task(conn, task_id, route_a)
    _outbox(conn, task_id, route_b, "superseded")
    pending_a = _outbox(conn, task_id, route_a, "pending")

    moved = callback_store.rebind_pending_callbacks(conn, provider="codex", origin_thread_id=route_b)

    assert moved == 1
    row = _row(conn, pending_a)
    assert row["state"] == "pending"
    assert row["origin_thread_id"] == route_b
    conn.close()


_ROUTE_THREAD = "019f5097-6dbe-7172-870a-945afc5f3bfa"


def _codex_route_env(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_WINDOW_ID", "window_nf01064")
    monkeypatch.delenv("AIWORKHUB_CALLBACK_TRANSPORT", raising=False)
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: None)
    monkeypatch.setattr(
        core,
        "read_selected_coordinator_target",
        lambda _root=None: {
            "selected_provider": "codex",
            "targets": {"codex": {"route": {"thread_id": _ROUTE_THREAD}}},
        },
    )
    return root


def test_ensure_starts_dispatcher_and_reports_reconcile_failure(tmp_path, monkeypatch):
    root = _codex_route_env(tmp_path, monkeypatch)
    repo_id = task_store.storage_readiness(root).repo_id
    calls: list[str] = []

    class _FakeDispatcher:
        def health(self):
            return {"dispatcher_running": True, "provider": "codex"}

    def fake_ensure(*_args, **_kwargs):
        calls.append("ensure_dispatcher")
        return _FakeDispatcher()

    def failing_rebind(_conn, **_kwargs):
        raise sqlite3.IntegrityError(
            "UNIQUE constraint failed: callback_outbox.task_id in "
            "D:\\secret\\tasking\\task_queue.sqlite and /srv/secret/task_queue.sqlite"
        )

    monkeypatch.setattr(callback_bridge, "ensure_dispatcher", fake_ensure)
    monkeypatch.setattr(
        callback_bridge,
        "dispatcher_health",
        lambda _root: {"registered": True, "dispatcher_running": True, "repo_id": repo_id},
    )
    monkeypatch.setattr(core, "_callback_bridge_module", lambda: callback_bridge)
    monkeypatch.setattr(callback_store, "rebind_pending_callbacks", failing_rebind)

    result = core.dispatcher_ensure_started()

    assert calls == ["ensure_dispatcher"]
    assert result["dispatcher_started"] is True
    assert result["reconcile_error"].startswith("IntegrityError:UNIQUE constraint failed")
    assert "callback_reconcile_failed:IntegrityError" in result["problems"]
    for absolute in ("D:\\secret", "/srv/secret", str(root), str(tmp_path)):
        assert absolute not in result["reconcile_error"]

    health = core.dispatcher_health()
    assert "callback_reconcile_failed:IntegrityError" in health["problems"]
    assert health["reconcile_error"] == result["reconcile_error"]
    assert health["healthy"] is False

    # A clean reconcile clears the record: ensure and health agree again.
    monkeypatch.setattr(callback_store, "rebind_pending_callbacks", lambda _conn, **_kwargs: 0)
    clean = core.dispatcher_ensure_started()
    assert "reconcile_error" not in clean
    healed = core.dispatcher_health()
    assert not any(p.startswith("callback_reconcile_failed") for p in healed["problems"])
    assert "reconcile_error" not in healed


def test_reconcile_error_redacts_windows_path_with_spaces():
    exc = sqlite3.OperationalError(
        "unable to open database file D:\\Shared Data\\repo dir\\task_queue.sqlite"
    )
    text = callback_store.callback_reconcile_error_text(exc)
    assert text == "OperationalError:unable to open database file <path>"
    for fragment in ("D:\\", "Shared", "Data", "repo dir", "task_queue.sqlite"):
        assert fragment not in text
