"""Audit of the manager's wake path: proven defects as strict xfail tests.

Every ``xfail`` below names the exact exception it expects and asserts the
CORRECT behaviour through a function production calls; the test beside it is a
plain passing control with the same setup and a neighbouring input that already
works.  Production code is unchanged by this file.

Run: python -m pytest -q -rxX tests/test_audit_callback_wake.py
"""

from __future__ import annotations

import builtins
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import (  # noqa: E402
    core,
    manager_callback_wait,
    manager_callback_watch,
    manager_loop_wake,
    manager_mailbox,
    task_store,
    tool_guard_hook,
)

SESSION = "SESSION-AUDIT-CALLBACK-WAKE"


class _ManualClock:
    """A ``time`` module whose ``sleep`` advances a fake ``monotonic``."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def __getattr__(self, name):
        import time

        return getattr(time, name)


# --- 1. manager_callback_watch: a re-delivered batch is never announced again ----


def _batch(batch_id: str) -> dict:
    """A peeked batch; ``batch_id`` '' is the peek of still-unassigned outbox rows."""
    return {
        "batch_id": batch_id,
        "members": [{"task_id": "T-1", "request_id": "req-1", "state": "review_ready"}],
    }


def _follow_announcements(monkeypatch, tmp_path, capsys, script: list) -> list:
    """``batch_id`` of every ``callback_pending`` line one ``--follow`` run prints.

    ``script`` is what each poll's peek returns (the last entry repeats), the
    way ``tests/test_manager_callback_watch_follow_nf01020.py`` drives it.
    """

    monkeypatch.setattr(manager_callback_watch, "time", _ManualClock())
    monkeypatch.setattr(manager_callback_watch.callback_store, "resolve_db_path", lambda *_a: tmp_path / "x.db")
    monkeypatch.setattr(manager_callback_watch.runtime_generation, "successor_runtime", lambda: None)
    monkeypatch.setattr(manager_callback_watch, "_write_heartbeat", lambda *_a, **_k: None)
    monkeypatch.setattr(manager_callback_watch, "_remove_heartbeat", lambda *_a, **_k: None)
    polls = {"n": 0}

    def peek(_db_path, _args, _include_seed):
        result = script[min(polls["n"], len(script) - 1)]
        polls["n"] += 1
        return result

    monkeypatch.setattr(manager_callback_watch, "_peek_once", peek)
    argv = [
        "--repo", str(tmp_path), "--provider", "claude", "--origin-thread-id", SESSION,
        "--timeout", "1", "--poll-interval", "0.1", "--follow",
    ]
    assert manager_callback_watch.main(argv) == manager_callback_watch.EXIT_TIMEOUT
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    return [line.get("batch_id") for line in lines if line["status"] == "callback_pending"]


def test_control_follow_announces_a_batch_again_after_its_first_lease_expired(monkeypatch, tmp_path, capsys):
    # poll 1: unassigned rows (batch_id '', identity is their JSON); poll 2: claimed, leased (peek sees
    # nothing); poll 3: the lease expired and the batch is pending again under its new id B1 -- a new identity.
    script = [_batch(""), None, _batch("B1"), None]
    assert _follow_announcements(monkeypatch, tmp_path, capsys, script) == ["", "B1"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/manager_callback_watch.py:360-366 a --follow watcher keeps every announced "
        "identity in `seen` for good, yet callback_store._reclaim_expired_batches hands each expired lease back "
        "as the SAME batch_id (peek_claimable_callback treats it as pending); the first expiry is announced "
        "(the identity changes from the unassigned rows' JSON to batch_id:B1) but a second lost reply for "
        "B1 is silent, so a manager that waits on the watcher never sees the finished card; the NF-2026-01020 "
        "rule 'the same batch peeked on later polls is not re-emitted' concerns consecutive polls, here the "
        "batch left the peek in between "
        "(caller: tool_guard_hook.manager_watch_command renders --follow for the manager's background watcher)"
    ),
)
def test_follow_announces_a_batch_again_after_its_second_lease_expiry(monkeypatch, tmp_path, capsys):
    # As the control, then B1 is claimed again (reply lost again), its lease expires again: pending again.
    script = [_batch(""), None, _batch("B1"), None, _batch("B1"), None]
    assert _follow_announcements(monkeypatch, tmp_path, capsys, script) == ["", "B1", "B1"]


# --- 2. manager_callback_wait: an unreadable ledger read is reported as a change -----

_WATCH = "req_audit_0001"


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
        core, "_claude_manager_identity", lambda: {"provider": "claude", "session_id": SESSION}
    )
    return root


def _running_row() -> dict:
    return {
        "request_id": _WATCH, "task_id": "T-AUDIT", "state": "running",
        "preparation_phase": None, "exit_code": None, "timestamp": "2026-12-29T10:00:00+00:00",
    }


def _ledger_reads(monkeypatch, outcomes: list) -> dict:
    """Each ledger read yields the next outcome (a row list, or an exception to raise)."""

    calls = {"n": 0}

    def rows(_session_id, _watch):
        outcome = outcomes[min(calls["n"], len(outcomes) - 1)]
        calls["n"] += 1
        if isinstance(outcome, BaseException):
            raise outcome
        return [dict(row) for row in outcome]

    monkeypatch.setattr(core, "_claude_session_process_rows", rows)
    return calls


def test_control_unchanged_watched_request_times_out_without_a_wake(repo, monkeypatch):
    calls = _ledger_reads(monkeypatch, [[_running_row()], [_running_row()]])

    reply = core.claude_callback_wait(timeout_seconds=1, watch_request_ids=[_WATCH])

    assert calls["n"] >= 3
    assert reply["status"] == "timeout_no_callback"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/manager_callback_wait.py:919-923 route_callback_wait._watch_rows turns an "
        "unreadable ledger read (locked database, Windows sharing violation) into [], which "
        "_watch_signature reads as every request being 'absent', so the wait returns watch_changed "
        "running->absent and wakes the manager for a paid turn about nothing; callback_watch._watched_rows "
        "(the read-only branch, test_an_unreadable_ledger_read_is_never_reported_as_a_change) already returns "
        "None for this (caller: aiworkhub_claude_callback_wait with watch_request_ids)"
    ),
)
def test_one_unreadable_ledger_read_is_not_reported_as_a_watch_change(repo, monkeypatch):
    _ledger_reads(monkeypatch, [[_running_row()], OSError("database is locked"), [_running_row()]])

    reply = core.claude_callback_wait(timeout_seconds=1, watch_request_ids=[_WATCH])

    assert reply["status"] == "timeout_no_callback", reply.get("changes")


# --- 3. manager_loop_wake: a queued wake behind the hourly cap is polled every 0.2 s ---


def _queued_consumer(*, cap: int, turn_starts: bool) -> manager_loop_wake.WakeConsumer:
    """A consumer that claimed one batch of two wakes and tried to start the first turn."""

    def dispatch(_member, done):
        if not turn_starts:
            return False  # the manager's turn lock was busy
        done(True, ())
        return True

    consumer = manager_loop_wake.WakeConsumer(
        claim=lambda: None,
        ack=lambda _batch_id, _lease_id: True,
        dispatch=dispatch,
        cap_per_hour=cap,
        idle_poll_seconds=1.0,
        retry_poll_seconds=0.2,
        clock=lambda: 100.0,
    )
    members = [
        {"outbox_id": 1, "task_id": "T-1", "transition": "review_ready", "state": "review_ready"},
        {"outbox_id": 2, "task_id": "T-2", "transition": "review_ready", "state": "review_ready"},
    ]
    consumer._enqueue_batch({"batch_id": "B1", "lease_id": "L1", "members": members})
    consumer._drain_queue()
    return consumer


def test_control_a_busy_turn_lock_is_retried_at_the_fast_poll_and_the_cap_setup_is_right():
    busy = _queued_consumer(cap=5, turn_starts=False)
    assert busy.status()["queued"] == 2
    assert busy._next_wait_seconds() == 0.2  # a busy lock frees in seconds: the fast retry is right

    capped = _queued_consumer(cap=1, turn_starts=True)
    status = capped.status()
    assert (status["queued"], status["turns_this_hour"], status["in_flight"]) == (1, 1, 0)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/manager_loop_wake.py:301-303 once the hourly cap is spent with a wake still "
        "queued, _next_wait_seconds returns the 0.2 s retry poll although nothing can start for up to an hour; "
        "_run calls the real claim (a write connection, seed scan and rebind) five times a second for that "
        "hour, where a failed-turn park already waits the idle poll "
        "(caller: manager_loop_service.py:1498 builds WakeConsumer with retry_poll_seconds=0.2)"
    ),
)
def test_a_wake_queued_behind_the_hourly_cap_is_not_polled_at_the_fast_retry():
    capped = _queued_consumer(cap=1, turn_starts=True)

    assert capped._next_wait_seconds() >= 1.0


# --- 4. manager_mailbox: a heartbeat read racing the watcher's replace -----------


def _live_heartbeat(tmp_path: Path) -> Path:
    root = tmp_path / "heartbeat_repo"
    root.mkdir()
    path = tool_guard_hook.manager_watch_heartbeat_path(root.resolve(), SESSION)
    assert path is not None
    tool_guard_hook.write_manager_watch_heartbeat(path, 2.0, "claude")
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == os.getpid()
    return root


def _one_sharing_violation(monkeypatch) -> None:
    """The first ``open`` inside manager_mailbox fails like a Windows open racing ``os.replace``."""

    real_open = builtins.open
    calls = {"n": 0}

    def flaky_open(file, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(13, "The process cannot access the file (sharing violation)")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(manager_mailbox, "open", flaky_open, raising=False)


def test_control_a_fresh_watcher_heartbeat_is_a_live_lease(tmp_path):
    root = _live_heartbeat(tmp_path)

    assert manager_mailbox.watcher_lease_live(root, "claude", SESSION) is True
    assert manager_mailbox.watcher_lease_live(root, "opencode", SESSION) is False


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/manager_mailbox.py:383-390 _heartbeat_provider reads the watcher heartbeat "
        "without the PermissionError retry that tool_guard_hook._heartbeat_live has for the same file, so one "
        "Windows sharing violation during the watcher's 2 s os.replace makes a live watcher look absent: "
        "health reports wake_path_missing and mailbox_notice tells the manager to poll "
        "(caller: manager_mailbox._subscription from server_ext2.with_mailbox_notice on every manager reply)"
    ),
)
def test_one_sharing_violation_does_not_make_a_live_watcher_lease_absent(tmp_path, monkeypatch):
    root = _live_heartbeat(tmp_path)
    _one_sharing_violation(monkeypatch)

    assert manager_mailbox.watcher_lease_live(root, "claude", SESSION) is True


# --- 5. manager_mailbox: the wake-path notice is sent once per change (control only) ---


class _NoticeWorld:
    """A fake clock and a fake store behind ``mailbox_notice_once`` (as in the NF-2026-03273 test)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.now = 1000.0
        self.store: tuple[bool, dict | None] = (True, self.missing())
        self.route = manager_mailbox.mailbox_route_from({"provider": "claude", "session_id": SESSION})

    @staticmethod
    def missing() -> dict:
        return {
            "waiting_callbacks": 2, "waiting_cards": 1,
            "oldest_waiting_at": "2026-12-29T00:00:00+00:00", "next": "call aiworkhub_manager_callback_wait",
        }

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def notice(self):
        return manager_mailbox.mailbox_notice_once(self.root, self.route)


@pytest.fixture
def notice_world(tmp_path, monkeypatch):
    world = _NoticeWorld(tmp_path / "notice_repo")
    monkeypatch.setattr(manager_mailbox, "_notice_clock", lambda: world.now)
    monkeypatch.setattr(
        manager_mailbox, "_subscription", lambda *_a: {"delivery_mode": "passive", "reason": "watcher_lease_absent"}
    )
    monkeypatch.setattr(manager_mailbox, "_notice_from_store", lambda *_a: world.store)
    manager_mailbox.clear_mailbox_notice_cache()
    yield world
    manager_mailbox.clear_mailbox_notice_cache()


def test_control_the_same_missing_wake_path_is_announced_once(notice_world):
    assert notice_world.notice() is not None
    notice_world.advance(31)  # past the store cache, well inside the 300 s resend window
    assert notice_world.notice() is None
    notice_world.advance(31)
    assert notice_world.notice() is None


# --- 6. manager_callback_wait: an idle wait opens a write transaction every 0.5 s ---


def _idle_wait_write_connections(repo, monkeypatch, timeout_seconds: int):
    """``(reply, write connections opened)`` by one idle wait on a fake clock."""

    monkeypatch.setattr(manager_callback_wait, "time", _ManualClock())
    monkeypatch.setattr(core, "CALLBACK_WAIT_WATCH_POLL_SECONDS", 2.0)
    real_connect = core._canonical_connect
    writes: list[int] = []

    def counting_connect(*args, **kwargs):
        if not kwargs.get("readonly"):
            writes.append(1)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(core, "_canonical_connect", counting_connect)
    reply = core.claude_callback_wait(timeout_seconds=timeout_seconds)
    return reply, len(writes)


def test_control_an_idle_wait_runs_the_seed_and_claim_write_and_times_out(repo, monkeypatch):
    reply, writes = _idle_wait_write_connections(repo, monkeypatch, 1)

    assert reply["status"] == "timeout_no_callback"
    assert writes >= 1


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/manager_callback_wait.py:983-986 route_callback_wait runs _seed_and_claim "
        "(write connection, seed scan, rebind, claim) on every 0.5 s loop turn of an idle wait: 21 write "
        "connections for a 10 s wait (the test allows 6), against the 30 s seed throttle and the read-only peek "
        "of manager_callback_watch; every open manager window contends for the single writer lease "
        "(caller: aiworkhub_claude_callback_wait, 747 waits in six days)"
    ),
)
def test_an_idle_wait_opens_at_most_one_write_connection_per_watch_poll(repo, monkeypatch):
    reply, writes = _idle_wait_write_connections(repo, monkeypatch, 10)

    assert reply["status"] == "timeout_no_callback"
    assert writes <= 1 + 10 // 2  # one per CALLBACK_WAIT_WATCH_POLL_SECONDS, plus the first attempt
