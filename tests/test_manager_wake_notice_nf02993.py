"""NF-2026-02993: a manager's own tool replies carry its missing wake path.

Locks:

* a pending callback on the route and no watcher lease -> ``mailbox_notice``
  with the counts, the oldest instant and the exact bootstrap watcher argv;
* a live lease, an empty backlog or an unresolved route -> ``None``; any
  failure -> ``None`` (and an error is rechecked, never cached);
* two notices inside ``MAILBOX_NOTICE_TTL_S`` open the store once;
* tools/call attaches it only for a manager-profile session, never for a
  worker session, a fail-closed reply or a raising tool.

Run: python -m pytest -q tests/test_manager_wake_notice_nf02993.py
"""

from __future__ import annotations

import importlib
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import (  # noqa: E402
    callback_store,
    core,
    manager_callback_watch,
    manager_mailbox,
    server_ext2,
    task_store,
    tool_guard_hook,
)

_SESSION = "5d3f8a61-2b7c-4e1a-9f0d-6c2e4b8a1d93"
_ROUTE = {"provider": "claude", "session_id": _SESSION, "window_id": "claude_vscode_1"}
_NOTICE_KEYS = {"waiting_callbacks", "waiting_cards", "oldest_waiting_at", "next"}


@pytest.fixture(autouse=True)
def _fresh_notice_cache():
    manager_mailbox.clear_mailbox_notice_cache()
    yield
    manager_mailbox.clear_mailbox_notice_cache()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: dict(_ROUTE))
    monkeypatch.setattr(core, "_codex_manager_identity", lambda: None)
    return root


def _pending_callback(task_id: str = "T-WAKE") -> None:
    conn = core._canonical_connect()
    try:
        callback_store.init_db(conn)
        assert callback_store.enqueue_callback(
            conn, task_id, _SESSION, "review_ready", provider="claude", episode_id="1"
        )
        conn.commit()
    finally:
        conn.close()


def _count_store_opens(monkeypatch) -> list[int]:
    opens = [0]
    real = core._canonical_connect

    def counting(*args, **kwargs):
        opens[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(core, "_canonical_connect", counting)
    return opens


# --- mailbox_notice -----------------------------------------------------------


def test_a_pending_callback_without_a_lease_is_a_notice_naming_the_wait_tool(repo):
    _pending_callback()

    notice = manager_mailbox.mailbox_notice(repo, _ROUTE)

    assert notice is not None and set(notice) == _NOTICE_KEYS
    assert notice["waiting_callbacks"] >= 1
    assert callback_store.parse_utc_timestamp(notice["oldest_waiting_at"]) is not None
    block = manager_mailbox.mailbox_block(_ROUTE, repo)
    assert "\n" not in notice["next"] and len(notice["next"]) < 120
    assert block["wait_tool"] in notice["next"]
    assert "watch_argv" not in notice
    # the argv is repeated nowhere in the notice; bootstrap's mailbox block keeps it
    assert block["watch_argv"] == manager_mailbox.watch_argv(repo, "claude", _SESSION)[0]
    assert block["watch_env"]


def test_a_live_watcher_lease_is_no_notice(repo):
    _pending_callback()
    path = tool_guard_hook.manager_watch_heartbeat_path(repo.resolve(), _SESSION)
    manager_callback_watch._write_heartbeat(path, 60.0, "claude")
    assert manager_mailbox.watcher_lease_live(repo, "claude", _SESSION)

    assert manager_mailbox.mailbox_notice(repo, _ROUTE) is None


def test_an_empty_backlog_is_no_notice(repo):
    assert manager_mailbox.mailbox_notice(repo, _ROUTE) is None


@pytest.mark.parametrize("route", [None, {}, {"provider": "codex", "session_id": _SESSION}, {"provider": "claude"}])
def test_an_unresolved_route_is_no_notice(repo, route):
    _pending_callback()
    assert manager_mailbox.mailbox_notice(repo, route) is None


def test_two_notices_inside_the_ttl_open_the_store_once(repo, monkeypatch):
    _pending_callback()
    now = [1000.0]
    monkeypatch.setattr(manager_mailbox, "_notice_clock", lambda: now[0])
    opens = _count_store_opens(monkeypatch)

    first = manager_mailbox.mailbox_notice(repo, _ROUTE)
    now[0] += manager_mailbox.MAILBOX_NOTICE_TTL_S - 1
    second = manager_mailbox.mailbox_notice(repo, _ROUTE)

    assert first is not None and second == first
    assert opens[0] == 1
    assert manager_mailbox.NOTICE_CACHE_STATS == {"hits": 1, "misses": 1}
    second["next"] = "mutated"  # a caller's copy never leaks into the cache
    second["waiting_callbacks"] = -1
    assert manager_mailbox.mailbox_notice(repo, _ROUTE) == first

    now[0] += manager_mailbox.MAILBOX_NOTICE_TTL_S
    assert manager_mailbox.mailbox_notice(repo, _ROUTE) == first
    assert opens[0] == 2


def test_the_ttl_is_the_named_thirty_second_window():
    assert manager_mailbox.MAILBOX_NOTICE_TTL_S == 30.0


def test_the_notice_cache_is_an_lru_bounded_by_its_max_entries_constant(tmp_path, monkeypatch):
    # The declared-invariants bound name (MAX_*_ENTRIES) plus real eviction.
    limit = manager_mailbox.MAX_MAILBOX_NOTICE_CACHE_ENTRIES
    monkeypatch.setattr(manager_mailbox, "_subscription", lambda *_a: {"delivery_mode": "passive", "reason": "x"})
    monkeypatch.setattr(manager_mailbox, "_notice_from_store", lambda *_a: (True, None))
    sessions = [str(uuid.UUID(int=index + 1)) for index in range(limit + 5)]

    for session in sessions:
        assert manager_mailbox.mailbox_notice(tmp_path, {"provider": "claude", "session_id": session}) is None

    cached = manager_mailbox._NOTICE_CACHE
    assert len(cached) == limit
    assert [key[2] for key in cached] == sessions[-limit:]


def test_a_failure_is_no_notice_and_is_rechecked_not_cached(repo, monkeypatch):
    _pending_callback()

    def broken(*_args, **_kwargs):
        raise RuntimeError("store exploded")

    owner = manager_mailbox._notice_from_store
    monkeypatch.setattr(manager_mailbox, "_notice_from_store", broken)
    assert manager_mailbox.mailbox_notice(repo, _ROUTE) is None
    monkeypatch.setattr(manager_mailbox, "_notice_from_store", owner)
    assert manager_mailbox.mailbox_notice(repo, _ROUTE) is not None


def test_an_unreadable_store_is_no_notice_and_is_not_cached(repo, tmp_path):
    absent = tmp_path / "not_initialized"
    assert manager_mailbox.mailbox_notice(absent, _ROUTE) is None
    assert manager_mailbox.mailbox_notice(absent, _ROUTE) is None
    assert manager_mailbox.NOTICE_CACHE_STATS == {"hits": 0, "misses": 2}
    assert not absent.exists()


# --- tools/call attachment ----------------------------------------------------


def test_a_manager_reply_carries_the_notice_without_mutating_the_tool_result(repo):
    _pending_callback()
    result = {"ok": True, "value": 1}

    reply = server_ext2.with_mailbox_notice(result, manager_profile=True)

    assert reply[server_ext2.MAILBOX_NOTICE_KEY] == manager_mailbox.mailbox_notice(repo, _ROUTE)
    assert result == {"ok": True, "value": 1}


@pytest.mark.parametrize(
    "result",
    [{"ok": False, "error": "write_gate_closed"}, ["not", "a", "dict"], "text", None],
)
def test_fail_closed_and_non_dict_replies_are_unchanged(repo, result):
    _pending_callback()
    assert server_ext2.with_mailbox_notice(result, manager_profile=True) == result


def test_a_worker_session_reply_carries_no_notice(repo):
    _pending_callback()
    result = {"ok": True}
    assert server_ext2.with_mailbox_notice(result, manager_profile=False) is result


def test_an_unverified_process_reply_carries_no_notice(repo, monkeypatch):
    _pending_callback()
    monkeypatch.setattr(manager_mailbox, "resolve_mailbox_route", lambda: None)
    result = {"ok": True}
    assert server_ext2.with_mailbox_notice(result, manager_profile=True) is result


def test_tools_call_attaches_the_notice_for_the_manager_profile_only(repo, monkeypatch):
    server = importlib.import_module("aiworkhub.server")
    _pending_callback()

    def tool() -> dict:
        return {"ok": True}

    monkeypatch.setenv(server.MCP_SURFACE_ENV, "worker")
    assert "mailbox_notice" not in server._heap_managed_sdk_call("t", tool, (), {})

    monkeypatch.setenv(server.MCP_SURFACE_ENV, "manager")
    reply = server._heap_managed_sdk_call("t", tool, (), {})
    assert reply["mailbox_notice"]["waiting_callbacks"] >= 1

    def raising() -> dict:
        raise ValueError("tool failed")

    with pytest.raises(ValueError):
        server._heap_managed_sdk_call("t", raising, (), {})
