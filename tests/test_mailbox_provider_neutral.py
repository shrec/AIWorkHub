"""NF-2026-00240 / NF-2026-00805: the provider-neutral manager callback mailbox.

Locks:

* ``aiworkhub_manager_callback_wait``/``_ack`` take no provider argument and,
  on a Claude route, return the same batch, lease and ack results as the
  Claude-named aliases (one implementation, ``route_callback_wait``);
* a verified OpenCode route bootstraps, receives and acks callbacks on the
  ``opencode`` lane; every unverified OpenCode claim is refused, naming the
  refusing step; ``callback_store`` accepts ``opencode`` like ``claude``;
* ``manager_bootstrap`` returns ``mailbox.watch_argv`` and that argv starts the
  watcher unchanged;
* health is ``subscribed`` only while a live watcher lease exists for the
  route and ``passive_mailbox`` once the watcher has exited;
* metadata and the guard hook classify the new tools like the Claude ones.

Run: python -m pytest -q tests/test_mailbox_provider_neutral.py
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import (  # noqa: E402
    callback_store,
    core,
    manager_callback_wait,
    manager_callback_watch,
    manager_mailbox,
    manager_route_probe,
    mcp_tool_metadata,
    route_identity,
    runtime_temp,
    task_store,
    tool_guard_hook,
)

_SES = "ses_" + "a1b2c3" * 4
_OTHER_SES = "ses_" + "f9e8d7" * 4
_CLAUDE_SESSION = "9ea55703-f15e-4c35-8253-4e0c96516781"
_OPENCODE_PID = 424242
_TICKS_BASE = 7_000_000  # fake owner start ticks: base + pid (pinned per test)
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T")


def _init_repo(root: Path, monkeypatch) -> Path:
    root.mkdir(parents=True)
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setattr(core, "repo_root", lambda: root)
    return root


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = _init_repo(tmp_path / "repo", monkeypatch)
    monkeypatch.setattr(core, "CALLBACK_WAIT_WATCH_POLL_SECONDS", 0.05)
    monkeypatch.delenv(core.CALLBACK_WAIT_HOST_TIMEOUT_MS_ENV, raising=False)
    monkeypatch.delenv(core.CALLBACK_WAIT_MAX_SECONDS_ENV, raising=False)
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: None)
    monkeypatch.setattr(core, "_codex_manager_identity", lambda: None)
    # The OpenCode owner is "an ancestor" only when it is the published pid;
    # the real process walk is the platform probe, not what this file pins.
    monkeypatch.setattr(
        core, "_pid_in_same_uid_ancestor_chain", lambda pid, *, max_depth: pid == _OPENCODE_PID
    )
    monkeypatch.setattr(manager_route_probe, "claude_ancestry_present", lambda: False)
    # The owner's start ticks: deterministic per fake pid (the platform read is
    # runtime_temp's contract, not this file's).
    monkeypatch.setattr(manager_mailbox, "process_start_ticks", lambda pid: _TICKS_BASE + pid)
    return root


def _repo_id(root: Path) -> str:
    return str(task_store.storage_readiness(root).repo_id)


def _publish_opencode(root: Path, *, pid: int = _OPENCODE_PID, session_id: str = _SES) -> Path:
    return manager_mailbox.write_opencode_route_descriptor(
        root, pid=pid, session_id=session_id, repo_id=_repo_id(root)
    )


def _raw_descriptor(root: Path, name: str, record: dict) -> None:
    directory = manager_mailbox.opencode_route_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(json.dumps(record), encoding="utf-8")


def _review_task(task_id: str, provider: str, origin: str) -> None:
    """A card in review_ready for ``provider``'s route; the wait seeds its wake."""
    now = callback_store.utc_now()
    card = {
        "task_id": task_id, "coordinator_provider": provider, "terminal_substatus": "review_ready",
        "claim_epoch": 1, "origin_thread_id": origin,
    }
    conn = core._canonical_connect()
    try:
        callback_store.init_db(conn)
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, objective, "
            "card_json, created_at, updated_at, origin_thread_id, archived_at) "
            "VALUES (?, 'r', 't', 'review', 'review', 'high', 'o', ?, ?, ?, ?, '')",
            (task_id, json.dumps(card), now, now, origin),
        )
        conn.commit()
    finally:
        conn.close()


def _outbox() -> list[tuple]:
    conn = core._canonical_connect()
    try:
        callback_store.init_db(conn)
        return [
            tuple(row) for row in conn.execute(
                "SELECT task_id, provider, origin_thread_id, state FROM callback_outbox "
                "ORDER BY task_id, outbox_id"
            )
        ]
    finally:
        conn.close()


def _mask(value, ids):
    if isinstance(value, dict):
        return {key: _mask(item, ids) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask(item, ids) for item in value]
    if isinstance(value, str):
        if value in ids:
            return ids[value]
        return "<ts>" if _ISO.match(value) else value
    return value


def _drive_loop(wait, ack, provider: str, origin: str) -> dict:
    """bootstrap-free loop: wait -> wait(ack ids) -> ack -> ack again -> idle wait."""
    _review_task("T-1", provider, origin)
    first = wait(timeout_seconds=1)
    _review_task("T-2", provider, origin)
    second = wait(timeout_seconds=1, ack_batch_id=first["batch_id"], ack_lease_id=first["lease_id"])
    acked = ack(second["batch_id"], second["lease_id"])
    again = ack(second["batch_id"], second["lease_id"])
    idle = wait(timeout_seconds=1)
    ids = {
        first["batch_id"]: "<batch1>", first["lease_id"]: "<lease1>",
        second["batch_id"]: "<batch2>", second["lease_id"]: "<lease2>",
    }
    keep = ("ok", "status", "provider", "origin_thread_id", "members", "ack")
    return {
        "first": _mask({key: first.get(key) for key in keep}, ids),
        "second": _mask({key: second.get(key) for key in keep}, ids),
        "acked": _mask(acked, ids),
        "again": _mask(again, ids),
        "idle": (idle["ok"], idle["status"], idle["provider"], idle["ack"]),
        "outbox": _outbox(),
    }


# --- 1. provider-neutral tools ----------------------------------------------------


def test_the_neutral_tools_take_no_provider_argument():
    for fn in (manager_mailbox.manager_callback_wait, manager_mailbox.manager_callback_ack):
        assert "provider" not in inspect.signature(fn).parameters
    pytest.importorskip("mcp")
    from aiworkhub import server

    for neutral, alias in (
        (server.aiworkhub_manager_callback_wait, server.aiworkhub_claude_callback_wait),
        (server.aiworkhub_manager_callback_ack, server.aiworkhub_claude_callback_ack),
    ):
        assert list(inspect.signature(neutral).parameters) == list(inspect.signature(alias).parameters)
        assert "provider" not in inspect.signature(neutral).parameters


def test_on_a_claude_route_the_neutral_tools_match_the_claude_aliases(tmp_path, monkeypatch, repo):
    identity = {"provider": "claude", "session_id": _CLAUDE_SESSION, "window_id": "claude_vscode_1"}
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: dict(identity))

    via_alias = _drive_loop(core.claude_callback_wait, core.claude_callback_ack, "claude", _CLAUDE_SESSION)
    _init_repo(tmp_path / "second", monkeypatch)
    via_neutral = _drive_loop(
        manager_mailbox.manager_callback_wait, manager_mailbox.manager_callback_ack,
        "claude", _CLAUDE_SESSION,
    )

    assert via_neutral == via_alias
    assert via_alias["first"]["status"] == "callback_ready"
    assert [m["task_id"] for m in via_alias["first"]["members"]] == ["T-1"]
    assert [m["task_id"] for m in via_alias["second"]["members"]] == ["T-2"]
    assert via_alias["second"]["ack"]  # the first batch rode on the second wait
    assert (via_alias["acked"]["ok"], via_alias["acked"]["status"]) == (True, "delivered")
    # NF-2026-02556: a re-ack by the same lease after delivery is idempotent.
    assert (via_alias["again"]["ok"], via_alias["again"]["status"]) == (True, "already_delivered")
    assert via_alias["idle"][:2] == (True, "timeout_no_callback")
    assert {row[3] for row in via_alias["outbox"]} == {"delivered"}
    assert {row[1] for row in via_alias["outbox"]} == {"claude"}


def test_the_ack_hint_names_the_tool_family_that_was_called(repo, monkeypatch):
    identity = {"provider": "claude", "session_id": _CLAUDE_SESSION}
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: dict(identity))
    _review_task("T-HINT", "claude", _CLAUDE_SESSION)
    neutral = manager_mailbox.manager_callback_wait(timeout_seconds=1)
    assert "aiworkhub_manager_callback_wait" in neutral["ack_hint"]
    assert "aiworkhub_manager_callback_ack" in neutral["ack_hint"]
    manager_mailbox.manager_callback_ack(neutral["batch_id"], neutral["lease_id"])
    _review_task("T-HINT-2", "claude", _CLAUDE_SESSION)
    alias = core.claude_callback_wait(timeout_seconds=1)
    assert "aiworkhub_claude_callback_wait" in alias["ack_hint"]


def test_the_claude_alias_still_owns_its_refusal_vocabulary(repo):
    assert core.claude_callback_wait(1) == {"ok": False, "reason": "verified_claude_manager_required"}
    assert core.claude_callback_ack("b", "l") == {"ok": False, "reason": "verified_claude_manager_required"}


# --- 2. OpenCode route ------------------------------------------------------------


def _quiet_bootstrap(monkeypatch) -> None:
    monkeypatch.setattr(core, "_schedule_task_hygiene", lambda **_k: {"status": "skipped"})
    monkeypatch.setattr(core, "_bootstrap_task_health", lambda *_a: {"status": "skipped"})
    monkeypatch.setattr(core.repo_git_exclude, "bootstrap_receipt", lambda _root: {"status": "skipped"})


def test_a_verified_opencode_route_bootstraps_receives_and_acks(repo, monkeypatch):
    _publish_opencode(repo)
    identity = manager_mailbox.opencode_manager_identity()
    assert identity == {
        "provider": "opencode", "session_id": _SES, "thread_id": _SES,
        "window_id": f"opencode_{_OPENCODE_PID}", "route_state": "ready", "callback_supported": "true",
    }
    _quiet_bootstrap(monkeypatch)

    reply = core.manager_bootstrap(bootstrap_call=True)

    assert (reply["role"], reply["provider"], reply["manager_verified"]) == ("manager", "opencode", True)
    assert reply["manager_route"]["session_id"] == _SES
    mailbox = reply["mailbox"]
    assert mailbox["available"] is True
    assert (mailbox["provider"], mailbox["origin_thread_id"]) == ("opencode", _SES)
    assert (mailbox["wait_tool"], mailbox["ack_tool"]) == (
        "aiworkhub_manager_callback_wait", "aiworkhub_manager_callback_ack",
    )
    assert mailbox["delivery_mode"] == "passive_mailbox"
    argv = mailbox["watch_argv"]
    assert argv[argv.index("--provider") + 1] == "opencode"
    assert argv[argv.index("--origin-thread-id") + 1] == _SES
    assert "alias_tools" not in mailbox

    _review_task("T-OC", "opencode", _SES)
    first = manager_mailbox.manager_callback_wait(timeout_seconds=1)
    assert (first["ok"], first["status"], first["provider"]) == (True, "callback_ready", "opencode")
    assert first["origin_thread_id"] == _SES
    assert [m["task_id"] for m in first["members"]] == ["T-OC"]
    acked = manager_mailbox.manager_callback_ack(first["batch_id"], first["lease_id"])
    assert acked == {"ok": True, "status": "delivered", "provider": "opencode", "batch_id": first["batch_id"]}
    again = manager_mailbox.manager_callback_ack(first["batch_id"], first["lease_id"])
    assert (again["ok"], again["status"], again["reason"]) == (True, "already_delivered", "already_delivered")
    assert _outbox() == [("T-OC", "opencode", _SES, "delivered")]
    # The Claude-named alias never serves an OpenCode route.
    assert core.claude_callback_wait(1)["reason"] == "verified_claude_manager_required"


def test_an_opencode_wait_never_claims_another_providers_wake(repo):
    _publish_opencode(repo)
    _review_task("T-CLAUDE", "claude", _CLAUDE_SESSION)

    reply = manager_mailbox.manager_callback_wait(timeout_seconds=1)

    assert reply["status"] == "timeout_no_callback" and reply["provider"] == "opencode"
    assert all(row[1] != "opencode" and row[3] != "inflight" for row in _outbox())


def _not_an_ancestor(root):
    _publish_opencode(root, pid=31337)


def _foreign_repo_id(root):
    manager_mailbox.write_opencode_route_descriptor(
        root, pid=_OPENCODE_PID, session_id=_SES, repo_id="repo_" + "f" * 32
    )


def _foreign_root(root):
    record = manager_mailbox.opencode_route_descriptor(
        root.parent / "elsewhere", pid=_OPENCODE_PID, session_id=_SES, repo_id=_repo_id(root)
    )
    _raw_descriptor(root, f"{_OPENCODE_PID}.json", record)


def _bad_session(root):
    record = manager_mailbox.opencode_route_descriptor(
        root, pid=_OPENCODE_PID, session_id=_SES, repo_id=_repo_id(root)
    )
    _raw_descriptor(root, f"{_OPENCODE_PID}.json", {**record, "session_id": "not-a-session"})


def _renamed(root):
    record = manager_mailbox.opencode_route_descriptor(
        root, pid=_OPENCODE_PID, session_id=_SES, repo_id=_repo_id(root)
    )
    _raw_descriptor(root, "7.json", record)


def _env_only(root):
    os.environ["OPENCODE_SESSION_ID"] = _SES
    os.environ["AIWORKHUB_MANAGER_PROVIDER"] = "opencode"


_REFUSALS = {
    "no_descriptor": (lambda root: None, "opencode_route_descriptor_absent"),
    "env_claim_only": (_env_only, "opencode_route_descriptor_absent"),
    "owner_not_ancestor": (_not_an_ancestor, "opencode_route_owner_not_ancestor"),
    "foreign_repo_id": (_foreign_repo_id, "opencode_route_repo_id_mismatch"),
    "foreign_repo_root": (_foreign_root, "opencode_route_repo_root_mismatch"),
    "malformed_session": (_bad_session, "opencode_session_id_invalid"),
    "pid_not_the_file_name": (_renamed, "opencode_route_pid_invalid"),
}


@pytest.mark.parametrize("case", sorted(_REFUSALS))
def test_an_unverified_opencode_claim_is_refused(repo, monkeypatch, case):
    monkeypatch.delenv("OPENCODE_SESSION_ID", raising=False)
    monkeypatch.delenv("AIWORKHUB_MANAGER_PROVIDER", raising=False)
    arrange, reason = _REFUSALS[case]
    arrange(repo)
    try:
        _review_task("T-CLAIM", "opencode", _SES)

        assert manager_mailbox.opencode_manager_identity() is None
        assert manager_mailbox.probe_opencode_route().reason == reason
        refusal = {"ok": False, "reason": "verified_mailbox_manager_required", "opencode_route_probe": reason}
        assert manager_mailbox.manager_callback_wait(timeout_seconds=1) == refusal
        assert manager_mailbox.manager_callback_ack("b", "l") == refusal
        assert manager_mailbox.resolve_mailbox_route() is None
        assert all(row[3] != "inflight" for row in _outbox())
    finally:
        os.environ.pop("OPENCODE_SESSION_ID", None)
        os.environ.pop("AIWORKHUB_MANAGER_PROVIDER", None)


def test_two_owner_descriptors_are_ambiguous_and_refused(repo, monkeypatch):
    monkeypatch.setattr(
        core, "_pid_in_same_uid_ancestor_chain",
        lambda pid, *, max_depth: pid in {_OPENCODE_PID, _OPENCODE_PID + 1},
    )
    _publish_opencode(repo)
    _publish_opencode(repo, pid=_OPENCODE_PID + 1, session_id=_OTHER_SES)
    assert manager_mailbox.probe_opencode_route().reason == "opencode_route_ambiguous"
    assert manager_mailbox.opencode_manager_identity() is None


def test_a_claude_chat_is_never_an_opencode_manager(repo, monkeypatch):
    _publish_opencode(repo)
    monkeypatch.setattr(manager_route_probe, "claude_ancestry_present", lambda: True)
    assert manager_mailbox.probe_opencode_route().reason == "claude_ancestry_present"


def test_descriptor_builder_refuses_bad_input(repo):
    for kwargs in (
        {"pid": 1, "session_id": _SES, "repo_id": _repo_id(repo)},
        {"pid": True, "session_id": _SES, "repo_id": _repo_id(repo)},
        {"pid": _OPENCODE_PID, "session_id": "ses_", "repo_id": _repo_id(repo)},
        {"pid": _OPENCODE_PID, "session_id": _SES, "repo_id": "repo_x"},
    ):
        with pytest.raises(ValueError):
            manager_mailbox.opencode_route_descriptor(repo, **kwargs)


# --- owner start-ticks fencing (pid reuse / forged descriptors) ------------------------


def test_owner_ticks_come_from_the_single_process_identity_primitive():
    assert manager_mailbox.process_start_ticks is runtime_temp.process_start_ticks


def test_the_descriptor_records_the_owner_start_ticks(repo):
    path = _publish_opencode(repo)
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["start_ticks"] == _TICKS_BASE + _OPENCODE_PID


def test_an_unreadable_owner_identity_is_never_published(repo, monkeypatch):
    monkeypatch.setattr(manager_mailbox, "process_start_ticks", lambda pid: None)
    with pytest.raises(ValueError, match="opencode_route_owner_start_ticks_unavailable"):
        _publish_opencode(repo)


def test_a_descriptor_whose_start_ticks_do_not_match_the_live_ancestor_is_refused(repo, monkeypatch):
    _publish_opencode(repo)
    # The pid was reused: same number, a different (live) process.
    monkeypatch.setattr(manager_mailbox, "process_start_ticks", lambda pid: _TICKS_BASE + pid + 1)
    assert manager_mailbox.probe_opencode_route().reason == "opencode_route_owner_start_ticks_mismatch"
    assert manager_mailbox.opencode_manager_identity() is None
    assert manager_mailbox.resolve_mailbox_route() is None


def test_unreadable_live_ancestor_ticks_are_refused(repo, monkeypatch):
    _publish_opencode(repo)
    monkeypatch.setattr(manager_mailbox, "process_start_ticks", lambda pid: None)
    assert manager_mailbox.probe_opencode_route().reason == "opencode_route_owner_start_ticks_unavailable"
    assert manager_mailbox.opencode_manager_identity() is None


@pytest.mark.parametrize("ticks", ["absent", None, "123", True, -1])
def test_a_descriptor_missing_the_start_ticks_field_is_refused(repo, ticks):
    record = manager_mailbox.opencode_route_descriptor(
        repo, pid=_OPENCODE_PID, session_id=_SES, repo_id=_repo_id(repo)
    )
    if ticks == "absent":
        record.pop("start_ticks")
    else:
        record["start_ticks"] = ticks
    _raw_descriptor(repo, f"{_OPENCODE_PID}.json", record)
    assert manager_mailbox.probe_opencode_route().reason == "opencode_route_start_ticks_missing"
    assert manager_mailbox.opencode_manager_identity() is None


_CODEX = {"provider": "codex", "session_id": "thr_codex_1", "thread_id": "thr_codex_1",
          "route_state": "ready", "callback_supported": "true"}


@pytest.mark.parametrize("descriptor", ["stale", "forged_missing_ticks", "verified"])
def test_an_opencode_descriptor_never_displaces_the_codex_identity(repo, monkeypatch, descriptor):
    monkeypatch.setattr(core, "_manager_chat_seat_identity", lambda: None)
    monkeypatch.setattr(core, "_codex_manager_identity", lambda: dict(_CODEX))
    if descriptor == "forged_missing_ticks":
        record = manager_mailbox.opencode_route_descriptor(
            repo, pid=_OPENCODE_PID, session_id=_SES, repo_id=_repo_id(repo)
        )
        record.pop("start_ticks")
        _raw_descriptor(repo, f"{_OPENCODE_PID}.json", record)
    else:
        _publish_opencode(repo)
        if descriptor == "stale":
            monkeypatch.setattr(manager_mailbox, "process_start_ticks", lambda pid: _TICKS_BASE + pid + 9)

    assert core._live_manager_identity() == _CODEX
    assert core.stamped_manager_identity()["provider"] == "codex"
    # A Codex-hosted server never becomes an OpenCode mailbox consumer.
    assert manager_mailbox.resolve_mailbox_route() is None


def test_no_opencode_descriptor_never_runs_the_costly_codex_probe(repo, monkeypatch):
    # Every manager reply resolves this route; the Codex probe reads the whole store.
    def costly():
        raise AssertionError("codex probe ran without an OpenCode route to displace")

    monkeypatch.setattr(core, "_codex_manager_identity", costly)
    assert manager_mailbox.resolve_mailbox_route() is None


# --- callback_store parity ----------------------------------------------------------


def test_callback_store_provider_sets_extend_the_one_registry():
    assert callback_store.OPENCODE_PROVIDER == "opencode"
    assert "opencode" not in route_identity.MANAGER_PROVIDERS
    assert callback_store.CALLBACK_MANAGER_PROVIDERS == route_identity.MANAGER_PROVIDERS | {"opencode"}
    # RM-2026-00082 pins this set; OpenCode joins through the extension, not it.
    assert callback_store._CALLBACK_PROVIDERS == route_identity.MANAGER_PROVIDERS | {""}
    assert "opencode" in callback_store._LANE_PROVIDERS
    assert "manager_chat" not in callback_store._LANE_PROVIDERS
    assert manager_mailbox.OPENCODE_PROVIDER is callback_store.OPENCODE_PROVIDER


@pytest.mark.parametrize("provider,origin", [("claude", _CLAUDE_SESSION), ("opencode", _SES)])
def test_callback_store_enqueues_claims_and_acks_opencode_like_claude(repo, provider, origin):
    task_id = f"T-STORE-{provider}"
    _review_task(task_id, provider, origin)
    conn = core._canonical_connect()
    try:
        assert callback_store.enqueue_callback(
            conn, task_id, origin, "review_ready", provider=provider, episode_id="1"
        )
        assert not callback_store.enqueue_callback(
            conn, task_id, origin, "review_ready", provider=provider, episode_id="1"
        )  # idempotent: one row per route, transition and episode
        assert not callback_store.enqueue_callback(
            conn, "T-BOGUS", origin, "review_ready", provider="bogus", episode_id="1"
        )
        conn.commit()
        batch = callback_store.claim_pending_callback_batch(
            conn, lease_seconds=120, provider=provider, origin_thread_id=origin,
        )
        assert batch is not None and [m["task_id"] for m in batch["members"]] == [task_id]
        args = (conn, str(batch["batch_id"]), str(batch["lease_id"]))
        assert callback_store.acknowledge_callback_batch(*args, provider=provider, origin_thread_id=origin)
        assert not callback_store.acknowledge_callback_batch(*args, provider=provider, origin_thread_id=origin)
    finally:
        conn.close()
    assert _outbox() == [(task_id, provider, origin, "delivered")]


def test_the_seed_and_peek_serve_the_opencode_lane(repo):
    _review_task("T-SEED", "opencode", _SES)
    conn = core._canonical_connect()
    try:
        peek = callback_store.peek_claimable_callback(conn, provider="opencode", origin_thread_id=_SES)
        assert peek is not None and [m["task_id"] for m in peek["members"]] == ["T-SEED"]
        assert callback_store.seed_missing_review_callbacks(
            conn, provider="opencode", origin_thread_id=_SES
        ) == 1
        conn.commit()
    finally:
        conn.close()
    assert _outbox() == [("T-SEED", "opencode", _SES, "pending")]


# --- 3. watcher argv, lease and honest health ----------------------------------------


def test_a_lease_counts_only_for_its_own_live_route(repo):
    path = tool_guard_hook.manager_watch_heartbeat_path(repo.resolve(), _SES)
    assert not manager_mailbox.watcher_lease_live(repo, "opencode", _SES)
    manager_callback_watch._write_heartbeat(path, 2.0, "opencode")
    assert manager_mailbox.watcher_lease_live(repo, "opencode", _SES)
    assert not manager_mailbox.watcher_lease_live(repo, "claude", _SES)
    assert not manager_mailbox.watcher_lease_live(repo, "opencode", _OTHER_SES)
    manager_callback_watch._write_heartbeat(path, 2.0)  # an older watcher: no provider
    assert not manager_mailbox.watcher_lease_live(repo, "opencode", _SES)
    stale = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    path.write_text(json.dumps(
        {"pid": os.getpid(), "poll_interval": 2.0, "provider": "opencode", "updated_at": stale}
    ), encoding="utf-8")
    assert not manager_mailbox.watcher_lease_live(repo, "opencode", _SES)
    path.write_text("{not json", encoding="utf-8")
    assert not manager_mailbox.watcher_lease_live(repo, "opencode", _SES)
    manager_callback_watch._write_heartbeat(path, 2.0, "opencode")
    manager_callback_watch._remove_heartbeat(path)
    assert not manager_mailbox.watcher_lease_live(repo, "opencode", _SES)
    # The Stop guard's provider-less read is unchanged.
    manager_callback_watch._write_heartbeat(path, 2.0)
    assert tool_guard_hook._heartbeat_live(path, datetime.now(timezone.utc))


def test_a_non_mailbox_route_gets_no_watch_argv(repo):
    codex = {"provider": "codex", "session_id": "11111111-1111-4111-8111-111111111111"}
    for route, reason in ((codex, "not_a_mailbox_route:codex"), ({}, "manager_route_unverified"), (None, "manager_route_unverified")):
        block = manager_mailbox.mailbox_block(route, repo)
        assert block["available"] is False and block["reason"] == reason
        assert "watch_argv" not in block


def test_the_claude_mailbox_block_names_the_aliases(repo):
    block = manager_mailbox.mailbox_block({"provider": "claude", "session_id": _CLAUDE_SESSION}, repo)
    assert block["available"] is True
    assert block["alias_tools"] == ["aiworkhub_claude_callback_wait", "aiworkhub_claude_callback_ack"]
    assert block["watch_argv"][3:] == [
        "--repo", repo.as_posix(), "--provider", "claude",
        "--origin-thread-id", _CLAUDE_SESSION, "--timeout", "86400",
    ]


def test_the_stable_entry_command_is_reported_as_importable(repo, monkeypatch):
    """An installed extension starts the watcher without a PYTHONPATH; that is no defect."""
    route = {"provider": "claude", "session_id": _CLAUDE_SESSION}
    prefixes = {
        "stable": (["python", "C:/x/aiworkhub-runtime-entry.py", "aiworkhub.manager_callback_watch"], {}),
        "bare": (["python", "-m", "aiworkhub.manager_callback_watch"], {}),
    }
    seen = {}
    for name, launcher in prefixes.items():
        monkeypatch.setattr(tool_guard_hook, "watcher_launcher", lambda root=None, found=launcher: found)
        seen[name] = manager_mailbox.mailbox_block(route, repo)["watch_importable"]
    assert seen == {"stable": True, "bare": False}


def _health(monkeypatch) -> dict:
    fake = type("Bridge", (), {"dispatcher_health": staticmethod(lambda root: {
        "dispatcher_running": False, "registered": False, "repo_id": "", "last_start_error": "",
    })})
    monkeypatch.setattr(core, "_callback_bridge_module", lambda: fake)
    monkeypatch.setattr(core, "read_selected_coordinator_target", lambda root=None: {"selected_provider": ""})
    monkeypatch.setattr(core, "_passive_codex_manager_context", lambda root, target: {})
    monkeypatch.setenv("AIWORKHUB_WINDOW_ID", "")
    monkeypatch.setenv("AIWORKHUB_CALLBACK_TRANSPORT", "")
    return core.dispatcher_health()


def test_watch_argv_starts_the_watcher_unchanged_and_health_follows_its_lease(repo, monkeypatch, capsys):
    _publish_opencode(repo)
    block = manager_mailbox.mailbox_block(manager_mailbox.opencode_manager_identity(), repo)
    argv, env = block["watch_argv"], block["watch_env"]
    assert block["watch_importable"] is True
    assert argv[:3] == tool_guard_hook.watcher_launcher(repo)[0]
    assert argv[3:] == [
        "--repo", repo.as_posix(), "--provider", "opencode",
        "--origin-thread-id", _SES, "--timeout", "86400",
    ]
    before = _health(monkeypatch)
    assert before["mailbox_subscription"] == "passive_mailbox"
    assert before["mailbox_subscription_reason"] == "watcher_lease_absent"
    assert before["mailbox_route"] == {"provider": "opencode", "origin_thread_id": _SES}

    # The watcher module runs with exactly the published arguments; it runs
    # in-process because the test's storage registry is process-local.
    result: dict = {}
    watcher = threading.Thread(
        target=lambda: result.update(code=manager_callback_watch.main(argv[3:])), daemon=True,
    )
    watcher.start()
    deadline = time.monotonic() + 60
    while not manager_mailbox.watcher_lease_live(repo, "opencode", _SES):
        assert watcher.is_alive(), result
        assert time.monotonic() < deadline, "the watcher never took its lease"
        time.sleep(0.1)
    assert _health(monkeypatch)["mailbox_subscription"] == "subscribed"
    assert manager_mailbox.mailbox_block(
        manager_mailbox.opencode_manager_identity(), repo
    )["delivery_mode"] == "subscribed"
    _review_task("T-WAKE", "opencode", _SES)
    conn = core._canonical_connect()
    try:
        assert callback_store.enqueue_callback(
            conn, "T-WAKE", _SES, "review_ready", provider="opencode", episode_id="1"
        )
        conn.commit()
    finally:
        conn.close()
    watcher.join(timeout=60)

    assert not watcher.is_alive(), "a pending callback did not end the watcher"
    assert result["code"] == manager_callback_watch.EXIT_PENDING
    out = capsys.readouterr().out
    assert json.loads(out.strip().splitlines()[-1])["status"] == "callback_pending"
    after = _health(monkeypatch)
    assert after["mailbox_subscription"] == "passive_mailbox"
    assert after["mailbox_subscription_reason"] == "watcher_lease_absent"
    # The watcher only peeked: the wake is still claimable by the wait.
    assert _outbox() == [("T-WAKE", "opencode", _SES, "pending")]


def test_health_without_a_mailbox_route_is_never_green(repo, monkeypatch):
    health = _health(monkeypatch)
    assert health["mailbox_subscription"] == "passive_mailbox"
    assert health["mailbox_subscription_reason"] == "mailbox_route_unverified"
    assert health["mailbox_route"] == {}
    assert health["wake_path"] == {"state": "unknown", "reason": "mailbox_route_unverified"}
    assert "blockers" not in health


def test_a_missing_wake_path_is_a_blocker_only_on_a_claude_route(repo, monkeypatch):
    # NF-2026-02905: an OpenCode route reports the gap but never the Claude blocker.
    _publish_opencode(repo)
    _review_task("T-OC-WAIT", "opencode", _SES)
    health = _health(monkeypatch)
    assert health["wake_path"]["state"] == "missing"
    assert health["wake_path"]["waiting_cards"] == 1
    assert "blockers" not in health


# --- 4. metadata and guard classification --------------------------------------------


def test_metadata_and_guard_classify_the_neutral_tools_like_the_claude_ones():
    profiles = mcp_tool_metadata.MCP_TOOL_PROFILES
    assert profiles["aiworkhub_manager_callback_wait"] == profiles["aiworkhub_claude_callback_wait"]
    assert profiles["aiworkhub_manager_callback_ack"] == profiles["aiworkhub_claude_callback_ack"]
    derive = mcp_tool_metadata.derive_annotations
    assert derive("aiworkhub_manager_callback_ack", "WRITE: ack.") == derive(
        "aiworkhub_claude_callback_ack", "WRITE: ack."
    )
    assert derive("aiworkhub_manager_callback_wait", "BLOCKING READ/CLAIM: wait.") == derive(
        "aiworkhub_claude_callback_wait", "BLOCKING READ/CLAIM: wait."
    )
    # The Claude callback tools are always loaded (NF-2026-03227), so the guard's
    # ToolSearch line, which lists only deferred everyday tools, never names them.
    names = tool_guard_hook.MANAGER_TOOLSEARCH_SELECT_NAMES
    always_loaded = mcp_tool_metadata.MCP_ALWAYS_LOAD_HOT_SET[mcp_tool_metadata.MCP_HOT_SURFACE_MANAGER]
    for name in manager_callback_wait.CLAUDE_CALLBACK_TOOLS:
        assert name not in names
    assert not set(names) & always_loaded
    assert core.MANAGER_TOOLSEARCH_SELECT_NAMES is names


def test_the_server_publishes_the_neutral_tools_with_the_alias_hints():
    pytest.importorskip("mcp")
    import asyncio

    from aiworkhub import server

    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    for neutral, alias in zip(manager_callback_wait.MANAGER_CALLBACK_TOOLS, manager_callback_wait.CLAUDE_CALLBACK_TOOLS):
        assert neutral in tools and alias in tools
        assert tools[neutral].annotations == tools[alias].annotations
        for key in ("properties", "required"):
            assert tools[neutral].inputSchema.get(key) == tools[alias].inputSchema.get(key), key
