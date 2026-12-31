"""NF-2026-03409: an idle dispatcher_ensure_started takes no write lease.

The VS Code panel calls ``dispatcher_ensure_started`` about every 35 s in every
window. Each call used to open the write connection (and wait up to 30 s for the
lease) in the manager_inbox branch, the Claude manager branch and
``callback_store.reconcile_dispatcher_callbacks``. Now the reconcile asks the
read-only ``callback_poll_write_reason`` first, waits at most
``RECONCILE_LEASE_TIMEOUT_S`` for the lease, and reports a busy store instead of
raising.

Run: python -m pytest -q tests/test_dispatcher_ensure_idle_nf03409.py
"""

from __future__ import annotations

import inspect
import json
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import callback_bridge, callback_store, core, db_writer, task_store  # noqa: E402

ROUTE = "019f5097-6dbe-7172-870a-945afc5f3bfa"
OTHER = "019f5097-6dbe-7172-870a-945afc5f3bfb"
CLAUDE_SESSION = str(uuid.uuid4())


class _FakeDispatcher:
    def health(self):
        return {"dispatcher_running": True, "provider": "codex"}


class _FakeBridge:
    def stop_dispatcher(self, _root):
        return None

    def ensure_dispatcher(self, *_args, **_kwargs):
        return _FakeDispatcher()

    def dispatcher_health(self, _root):
        return {"registered": True, "dispatcher_running": True}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_WINDOW_ID", "window_nf03409")
    monkeypatch.delenv("AIWORKHUB_CALLBACK_TRANSPORT", raising=False)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: None)
    monkeypatch.setattr(core, "_codex_manager_identity", lambda: None)
    monkeypatch.setattr(
        core,
        "read_selected_coordinator_target",
        lambda _root=None: {
            "selected_provider": "codex",
            "targets": {"codex": {"route": {"thread_id": ROUTE}}},
        },
    )
    monkeypatch.setattr(core, "_callback_bridge_module", lambda: _FakeBridge())
    monkeypatch.setattr(callback_bridge, "dispatcher_health", lambda _root: _FakeBridge().dispatcher_health(_root))
    conn = core._canonical_connect()
    try:
        callback_store._ensure_tasks_origin_thread_column(conn)
        callback_store.init_db(conn)
    finally:
        conn.close()
    return root


@pytest.fixture
def writes(monkeypatch):
    """Record every write connection ``core._canonical_connect`` opens."""
    real = core._canonical_connect
    opened: list[dict] = []

    def spy(**kwargs):
        if not kwargs.get("readonly"):
            opened.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(core, "_canonical_connect", spy)
    return opened


def _insert_task(task_id: str, origin: str, provider: str = "codex") -> None:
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


def _use_inbox(monkeypatch) -> None:
    monkeypatch.setenv("AIWORKHUB_CALLBACK_TRANSPORT", "manager_inbox")


def _use_claude(monkeypatch) -> None:
    monkeypatch.setattr(
        core, "_claude_manager_identity",
        lambda: {"session_id": CLAUDE_SESSION, "window_id": "window_claude"},
    )


BRANCHES = {
    "codex_dispatcher": (lambda mp: None, "codex", ROUTE),
    "codex_inbox": (_use_inbox, "codex", ROUTE),
    "claude_inbox": (_use_claude, "claude", CLAUDE_SESSION),
}


@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_idle_call_opens_no_write_connection(repo, writes, monkeypatch, branch):
    setup, provider, origin = BRANCHES[branch]
    setup(monkeypatch)
    _stamp(provider, origin)
    writes.clear()
    callback_store.record_callback_reconcile_error(repo, "OperationalError:stale")

    result = core.dispatcher_ensure_started()

    assert writes == []
    assert result["ok"] is True
    assert result["rebound_callback_count"] == 0
    assert result["seeded_review_callback_count"] == 0
    assert "reconcile_error" not in result
    assert callback_store.last_callback_reconcile_error(repo) == ""
    if branch == "claude_inbox":
        assert result["expired_backlog_count"] == 0
    if branch != "codex_dispatcher":
        assert result["status"] == "manager_inbox"


@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_missing_or_old_stamp_still_runs_the_write_path(repo, writes, monkeypatch, branch):
    setup, provider, origin = BRANCHES[branch]
    setup(monkeypatch)
    writes.clear()
    core.dispatcher_ensure_started()  # no stamp yet
    assert len(writes) == 1
    assert writes[0] == {"lease_timeout_s": callback_store.RECONCILE_LEASE_TIMEOUT_S}

    _stamp(provider, origin, age=callback_store.ROUTE_LIVE_WINDOW)
    writes.clear()
    core.dispatcher_ensure_started()
    assert len(writes) == 1


def test_pending_row_on_another_origin_is_rebound(repo, writes, monkeypatch):
    _stamp("codex", ROUTE)
    _insert_task("TASK_NF03409_A", OTHER)
    _insert_row("TASK_NF03409_A", "codex", OTHER)
    writes.clear()

    result = core.dispatcher_ensure_started()

    assert len(writes) == 1
    assert result["rebound_callback_count"] == 1
    assert result["dispatcher_started"] is True


def test_review_card_without_a_row_is_seeded(repo, writes, monkeypatch):
    _stamp("codex", ROUTE)
    _insert_task("TASK_NF03409_B", ROUTE)
    writes.clear()

    result = core.dispatcher_ensure_started()

    assert len(writes) == 1
    assert result["seeded_review_callback_count"] == 1


def test_no_origin_runs_the_write_path_as_before(repo, writes, monkeypatch):
    monkeypatch.setattr(
        core, "read_selected_coordinator_target",
        lambda _root=None: {"selected_provider": "codex", "targets": {}},
    )
    writes.clear()
    result = core.dispatcher_ensure_started()
    assert len(writes) == 1
    assert result["rebound_callback_count"] == 0


def _hold_lease(path: Path):
    """Hold the write lease in another thread; returns (release, thread)."""
    held, release = threading.Event(), threading.Event()

    def holder():
        with db_writer.write_lease(path):
            held.set()
            release.wait(30)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(10)
    return release, thread


def test_lease_held_elsewhere_is_reported_and_dispatcher_still_starts(repo, monkeypatch):
    monkeypatch.setattr(callback_store, "RECONCILE_LEASE_TIMEOUT_S", 0.3)
    _insert_task("TASK_NF03409_C", OTHER)
    _insert_row("TASK_NF03409_C", "codex", OTHER)
    release, thread = _hold_lease(core._canonical_db_path())
    try:
        result = core.dispatcher_ensure_started()
    finally:
        release.set()
        thread.join(10)

    # The wait was bounded by the (patched) reconcile bound, not the 30 s default.
    assert "timeout_ms=300" in result["reconcile_error"]
    assert result["dispatcher_started"] is True
    assert result["reconcile_error"].startswith("WriteLeaseTimeout:")
    assert "callback_reconcile_failed:WriteLeaseTimeout" in result["problems"]
    health = core.dispatcher_health()
    assert health["reconcile_error"] == result["reconcile_error"]
    assert health["healthy"] is False

    clean = core.dispatcher_ensure_started()
    assert "reconcile_error" not in clean
    assert clean["rebound_callback_count"] == 1
    assert "reconcile_error" not in core.dispatcher_health()


@pytest.mark.parametrize("branch", ["codex_inbox", "claude_inbox"])
def test_inbox_branches_report_a_busy_store(repo, monkeypatch, branch):
    setup, provider, origin = BRANCHES[branch]
    setup(monkeypatch)
    monkeypatch.setattr(callback_store, "RECONCILE_LEASE_TIMEOUT_S", 0.3)
    _insert_task("TASK_NF03409_D", OTHER, provider)
    _insert_row("TASK_NF03409_D", provider, OTHER)
    release, thread = _hold_lease(core._canonical_db_path())
    try:
        result = core.dispatcher_ensure_started()
    finally:
        release.set()
        thread.join(10)

    assert result["ok"] is True
    assert result["status"] == "manager_inbox"
    assert result["reconcile_error"].startswith("WriteLeaseTimeout:")
    assert "callback_reconcile_failed:WriteLeaseTimeout" in result["problems"]
    assert result.get("healthy", False) is False
    assert callback_store.last_callback_reconcile_error(repo).startswith("WriteLeaseTimeout:")

    clean = core.dispatcher_ensure_started()
    assert "reconcile_error" not in clean
    assert clean["rebound_callback_count"] == 1


def test_lease_bound_is_named_and_default_is_unchanged():
    assert callback_store.RECONCILE_LEASE_TIMEOUT_S == 5.0
    param = inspect.signature(core._canonical_connect).parameters["lease_timeout_s"]
    assert param.default is None
