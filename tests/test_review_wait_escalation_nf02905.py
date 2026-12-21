"""NF-2026-02905: a Claude manager's missing wake path and the owner escalation.

Locks:

* no watcher lease while something waits -> ``blockers: ["wake_path_missing"]``
  with the counts, in health and in the mailbox block, while ``ok`` and
  ``problems`` stay as they are; a live lease or an idle route -> no blocker;
  an unreadable store -> ``unknown``, never ``idle``;
* a card undecided for longer than the threshold -> exactly one record per
  ``(task_id, state, request_id)``, however often it is checked; a decided card
  -> none.

Run: python -m pytest -q tests/test_review_wait_escalation_nf02905.py
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import (  # noqa: E402
    callback_store,
    core,
    manager_callback_watch,
    manager_mailbox,
    review_wait_escalation,
    task_store,
    tool_guard_hook,
)

_SESSION = "9ea55703-f15e-4c35-8253-4e0c96516781"
_OTHER_SESSION = "1c0b7a52-6a0e-4b55-9d0b-2f0c5d1e7a11"
_ROUTE = {"provider": "claude", "session_id": _SESSION, "window_id": "claude_vscode_1"}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.delenv(review_wait_escalation.THRESHOLD_ENV, raising=False)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: dict(_ROUTE))
    monkeypatch.setattr(core, "_codex_manager_identity", lambda: None)
    return root


def _ago(minutes: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _card(
    task_id: str, *, minutes: float, substatus: str = "review_ready", status: str = "review",
    request_id: str = "req-1", origin: str = _SESSION, provider: str = "claude",
) -> None:
    """A card that entered its state ``minutes`` ago; ``updated_at`` is always now."""

    entered, now = _ago(minutes), callback_store.utc_now()
    card = {
        "task_id": task_id, "coordinator_provider": provider, "terminal_substatus": substatus,
        "claim_epoch": 1, "origin_thread_id": origin, "launch_request_id": request_id,
        "terminal_review": {"recorded_at": entered, "request_id": request_id},
    }
    conn = core._canonical_connect()
    try:
        callback_store.init_db(conn)
        conn.execute(
            "INSERT OR REPLACE INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, completed_at, origin_thread_id, archived_at) "
            "VALUES (?, 'r', 't', ?, ?, 'high', 'o', ?, ?, ?, ?, ?, '')",
            (task_id, status, status, json.dumps(card), entered, now, entered, origin),
        )
        conn.commit()
    finally:
        conn.close()


def _enqueue(task_id: str) -> None:
    conn = core._canonical_connect()
    try:
        assert callback_store.enqueue_callback(
            conn, task_id, _SESSION, "review_ready", provider="claude", episode_id="1"
        )
        conn.commit()
    finally:
        conn.close()


def _decide(task_id: str, status: str = "finished", worker_status: str = "done") -> None:
    conn = core._canonical_connect()
    try:
        conn.execute(
            "UPDATE tasks SET status=?, worker_status=? WHERE task_id=?", (status, worker_status, task_id)
        )
        conn.commit()
    finally:
        conn.close()


def _take_lease(root: Path) -> None:
    path = tool_guard_hook.manager_watch_heartbeat_path(root.resolve(), _SESSION)
    manager_callback_watch._write_heartbeat(path, 60.0, "claude")
    assert manager_mailbox.watcher_lease_live(root, "claude", _SESSION)


def _health(monkeypatch) -> dict:
    fake = type("Bridge", (), {"dispatcher_health": staticmethod(lambda root: {
        "dispatcher_running": False, "registered": False, "repo_id": "", "last_start_error": "",
    })})
    monkeypatch.setattr(core, "_callback_bridge_module", lambda: fake)
    monkeypatch.setattr(core, "read_selected_coordinator_target", lambda root=None: {"selected_provider": "claude"})
    monkeypatch.setattr(core, "_passive_codex_manager_context", lambda root, target: {})
    monkeypatch.setenv("AIWORKHUB_WINDOW_ID", "")
    monkeypatch.setenv("AIWORKHUB_CALLBACK_TRANSPORT", "")
    return core.dispatcher_health()


def _escalated(root: Path) -> list[tuple[str, str, str]]:
    reply = review_wait_escalation.check_escalations(root)
    assert "owner_escalations_error" not in reply
    return [(r["task_id"], r["state"], r["request_id"]) for r in reply["owner_escalations"]]


def _stored(root: Path) -> list[dict]:
    path = review_wait_escalation.escalations_path(root)
    return json.loads(path.read_text(encoding="utf-8"))["records"]


# --- wake path ----------------------------------------------------------------


def test_an_absent_lease_with_a_waiting_callback_is_a_named_blocker(repo, monkeypatch):
    _card("T-WAIT", minutes=5)
    _enqueue("T-WAIT")

    health = _health(monkeypatch)

    assert health["blockers"] == ["wake_path_missing"]
    wake = health["wake_path"]
    assert (wake["state"], wake["waiting_callbacks"], wake["waiting_cards"]) == ("missing", 1, 1)
    oldest = callback_store.parse_utc_timestamp(wake["oldest_waiting_at"])
    assert oldest is not None and oldest < datetime.now(timezone.utc) - timedelta(minutes=4)
    # A young poll backlog stays healthy (NF-2026-01962) and the old keys keep their values.
    assert (health["ok"], health["problems"]) == (True, [])
    assert health["mailbox_subscription"] == "passive_mailbox"
    assert health["mailbox_subscription_reason"] == "watcher_lease_absent"

    block = manager_mailbox.mailbox_block(_ROUTE, repo)
    assert (block["blockers"], block["wake_path"]) == (health["blockers"], wake)


def test_a_live_lease_is_no_blocker(repo, monkeypatch):
    _card("T-WAIT", minutes=5)
    _enqueue("T-WAIT")
    _take_lease(repo)
    for reply in (_health(monkeypatch), manager_mailbox.mailbox_block(_ROUTE, repo)):
        assert reply["wake_path"] == {"state": "live"}
        assert "blockers" not in reply


def test_an_unreadable_lease_is_no_lease_and_keeps_the_blocker(repo, monkeypatch):
    def _unreadable(*_args):
        raise PermissionError("sharing violation")

    monkeypatch.setattr(manager_mailbox, "watcher_lease_live", _unreadable)
    reason = "watcher_lease_unreadable:PermissionError"
    assert manager_mailbox.mailbox_block(_ROUTE, repo)["wake_path"] == {"state": "idle"}
    _card("T-WAIT", minutes=5)
    _enqueue("T-WAIT")
    for reply in (_health(monkeypatch), manager_mailbox.mailbox_block(_ROUTE, repo)):
        wake = reply["wake_path"]
        assert reply["blockers"] == ["wake_path_missing"]
        assert (wake["state"], wake["waiting_callbacks"], wake["waiting_cards"]) == ("missing", 1, 1)
        assert wake["reason"] == reason


def test_an_absent_lease_with_nothing_waiting_on_this_route_is_idle(repo, monkeypatch):
    _card("T-FOREIGN", minutes=5, origin=_OTHER_SESSION)
    _card("QUALITY_REVIEW_T", minutes=5)
    _card("T-DONE", minutes=5)
    _decide("T-DONE")
    health = _health(monkeypatch)
    assert health["wake_path"] == {"state": "idle"}
    assert "blockers" not in health


def test_an_unreadable_store_is_unknown_never_idle(repo, tmp_path):
    absent = tmp_path / "not_initialized"
    block = manager_mailbox.mailbox_block(_ROUTE, absent)
    assert block["wake_path"] == {"state": "unknown", "reason": "StorageNotReadyError"}
    assert "blockers" not in block
    assert block["owner_escalations"] == []
    assert block["owner_escalations_error"] == "unavailable:StorageNotReadyError"
    assert not absent.exists()  # a read never creates a store


# --- owner escalation ---------------------------------------------------------


def test_an_old_undecided_card_escalates_once_however_often_it_is_checked(repo):
    _card("T-OLD", minutes=31)
    _card("T-YOUNG", minutes=5)

    first = manager_mailbox.mailbox_block(_ROUTE, repo)["owner_escalations"]
    assert [r["task_id"] for r in first] == ["T-OLD"]
    assert (first[0]["state"], first[0]["request_id"]) == ("review_ready", "req-1")
    assert first[0]["origin_thread_id"] == _SESSION
    path = review_wait_escalation.escalations_path(repo)
    before = path.read_bytes()

    for _ in range(3):
        assert manager_mailbox.mailbox_block(_ROUTE, repo)["owner_escalations"] == first
    assert path.read_bytes() == before
    assert _stored(repo) == first
    assert not list(path.parent.glob("*.tmp"))


@pytest.mark.parametrize("status,worker_status", [("finished", "done"), ("pending", "unclaimed")])
def test_a_decided_card_has_no_escalation(repo, status, worker_status):
    _card("T-IN-TIME", minutes=31)
    _decide("T-IN-TIME", status, worker_status)
    assert _escalated(repo) == []

    _card("T-LATE", minutes=31)
    assert _escalated(repo) == [("T-LATE", "review_ready", "req-1")]
    _decide("T-LATE", status, worker_status)
    assert _escalated(repo) == []
    assert _stored(repo) == []


def test_each_waiting_state_escalates_and_a_new_request_is_a_new_record(repo):
    _card("T-A", minutes=90)
    _card("T-B", minutes=80, substatus="validation_failed")
    _card("T-C", minutes=70, substatus="worker_failed", status="blocked")
    _card("T-D", minutes=60, substatus="scope_rejected")
    _card("T-CANCELLED", minutes=60, substatus="cancelled", status="blocked")
    _card("QUALITY_REVIEW_T-A", minutes=60)
    expected = [
        ("T-A", "review_ready", "req-1"),
        ("T-B", "validation_failed", "req-1"),
        ("T-C", "blocked", "req-1"),
        ("T-D", "blocked", "req-1"),
    ]
    assert _escalated(repo) == expected

    _card("T-A", minutes=45, request_id="req-2")
    assert _escalated(repo) == [*expected[1:], ("T-A", "review_ready", "req-2")]
    assert len({r["escalation_id"] for r in _stored(repo)}) == 4


def test_a_card_of_a_dead_session_still_reaches_the_owner(repo):
    _card("T-ORPHAN", minutes=31, origin=_OTHER_SESSION)
    record, = manager_mailbox.mailbox_block(_ROUTE, repo)["owner_escalations"]
    assert (record["task_id"], record["origin_thread_id"]) == ("T-ORPHAN", _OTHER_SESSION)


def test_the_threshold_is_one_environment_knob(repo, monkeypatch):
    _card("T-FIVE", minutes=5)
    assert review_wait_escalation.escalation_threshold() == {"minutes": 30, "source": "default"}
    assert _escalated(repo) == []
    monkeypatch.setenv(review_wait_escalation.THRESHOLD_ENV, "not-a-number")
    threshold = review_wait_escalation.escalation_threshold()
    assert threshold["minutes"] == 30 and threshold["source"].startswith("default:invalid_")
    assert _escalated(repo) == []
    monkeypatch.setenv(review_wait_escalation.THRESHOLD_ENV, "4")
    assert _escalated(repo) == [("T-FIVE", "review_ready", "req-1")]


def test_record_file_problems_are_named_and_never_hide_an_escalation(repo, monkeypatch):
    _card("T-OLD", minutes=31)
    assert len(_escalated(repo)) == 1
    path = review_wait_escalation.escalations_path(repo)
    before = path.read_bytes()

    def _denied(_path):
        raise PermissionError("sharing violation")

    with monkeypatch.context() as patch:
        patch.setattr(review_wait_escalation, "_load_records", _denied)
        reply = review_wait_escalation.check_escalations(repo)
    assert reply["owner_escalations_error"] == "records_unreadable:PermissionError"
    assert [r["task_id"] for r in reply["owner_escalations"]] == ["T-OLD"]
    assert path.read_bytes() == before  # unreadable records are never overwritten

    path.write_text("{not json", encoding="utf-8")
    reply = review_wait_escalation.check_escalations(repo)
    assert reply["owner_escalations_error"] == "records_malformed_rebuilt"
    assert len(_escalated(repo)) == 1


def test_every_undecided_card_is_counted_and_only_the_listing_is_bounded(repo):
    """More cards than the former 2000-card window: the count stays exact and a decided
    card loses its record, whatever was written last."""

    total = 2005
    entered = _ago(40)
    card = json.dumps({
        "terminal_substatus": "review_ready", "launch_request_id": "req-1",
        "terminal_review": {"recorded_at": entered, "request_id": "req-1"},
    })
    _card("T-OLDEST", minutes=50)  # the newest updated_at after the rows below
    conn = core._canonical_connect()
    try:
        conn.executemany(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, objective, "
            "card_json, created_at, updated_at, completed_at, origin_thread_id, archived_at) "
            "VALUES (?, 'r', 't', 'review', 'review', 'high', 'o', ?, ?, ?, ?, ?, '')",
            [(f"T-{i:04}", card, entered, entered, entered, _SESSION) for i in range(total - 1)],
        )
        conn.commit()
        assert len(review_wait_escalation.read_waiting_cards(conn)) == total
    finally:
        conn.close()

    reply = review_wait_escalation.check_escalations(repo)
    assert len(reply["owner_escalations"]) == review_wait_escalation.LISTED_LIMIT
    assert reply["owner_escalations"][0]["task_id"] == "T-OLDEST"
    assert reply["owner_escalations_hidden"] == total - review_wait_escalation.LISTED_LIMIT
    _decide("T-OLDEST")
    assert len(_escalated(repo)) == review_wait_escalation.LISTED_LIMIT
    assert len(_stored(repo)) == total - 1
    assert "T-OLDEST" not in {r["task_id"] for r in _stored(repo)}


# --- owner escalations in health (NF-2026-02910) -------------------------------


def test_health_carries_the_same_owner_escalations_as_the_mailbox_block(repo, monkeypatch):
    _card("T-OLD", minutes=31)
    _card("T-YOUNG", minutes=5)

    health = _health(monkeypatch)

    assert [r["task_id"] for r in health["owner_escalations"]] == ["T-OLD"]
    assert health["owner_escalations"] == manager_mailbox.mailbox_block(_ROUTE, repo)["owner_escalations"]
    assert health["owner_escalation_threshold"] == {"minutes": 30, "source": "default"}
    assert "owner_escalations_error" not in health

    _decide("T-OLD")
    assert _health(monkeypatch)["owner_escalations"] == []


def test_health_never_raises_when_the_escalation_check_fails(repo, monkeypatch):
    def _broken(_root):
        raise RuntimeError("store down")

    monkeypatch.setattr(review_wait_escalation, "check_escalations", _broken)
    health = _health(monkeypatch)
    assert health["owner_escalations"] == []
    assert health["owner_escalations_error"] == "unavailable:RuntimeError"
    assert "wake_path" in health


def test_subscription_health_on_an_unreadable_store_names_the_cause(tmp_path):
    absent = tmp_path / "not_initialized"
    health = manager_mailbox.subscription_health(absent, _ROUTE)
    assert health["owner_escalations"] == []
    assert health["owner_escalations_error"] == "unavailable:StorageNotReadyError"
    assert health["wake_path"] == {"state": "unknown", "reason": "StorageNotReadyError"}
    assert not absent.exists()  # a read never creates a store
