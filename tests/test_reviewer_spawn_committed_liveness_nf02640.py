"""NF-2026-02640: a provider-less spawn commit no longer pins its lens or slot.

A reviewer whose launch failed after ``provider_spawn_committed`` was written
(card ``launch_failed``, no provider ever spawned) used to stay live for as
long as its owner -- the long-lived MCP server -- lived: the lens stayed
reserved and the row counted against the process limit.  Both call sites now
share :meth:`ProcessManager._reviewer_event_live`, which keeps such a row live
only while its owner is not a mismatch AND its lease or preparation heartbeat
is fresh (the NF-2026-01763 / NF-2026-01899 rule).  A live provider pid stays
live without any time limit.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from aiworkhub import process_launcher
from aiworkhub.process_launcher_launch_isolated import settle_owned_unspawned_commit

RUNNER = "deepseek_v4-pro"
TOPIC = "quality_review"
ADAPTER = "vscode_lm"
TARGET_TASK = "TARGET_TASK_02640"
TARGET_REQUEST = "target-req-02640"
LENS = "correctness"
REVIEWER_TASK = "REVIEWER_02640"
REQUEST = "review-02640"


def _manager(tmp_path: Path) -> process_launcher.ProcessManager:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "proc" / "process_events.jsonl",
        process_dir=tmp_path / "proc",
        isolation_enabled=False,
        collision_guard=lambda **_kwargs: {"returncode": 0},
    )


def _own_ticks() -> object:
    return process_launcher._pid_start_ticks(os.getpid())


def _committed(
    *,
    expires_at: float,
    owner_ticks: object = None,
    provider_pid: int | None = None,
    heartbeat: float | None = None,
) -> dict[str, object]:
    """A committed reviewer row whose owner is THIS live process by default."""

    event: dict[str, object] = {
        "request_id": REQUEST,
        "task_id": REVIEWER_TASK,
        "runner": RUNNER,
        "topic": TOPIC,
        "adapter_id": ADAPTER,
        "state": "provider_spawn_committed",
        "reservation_expires_at_epoch": expires_at,
        "owner_pid": os.getpid(),
        "owner_pid_start_ticks": _own_ticks() if owner_ticks is None else owner_ticks,
        "reviewer_claim_epoch": 3,
        "quality_review_attempt": {
            "target_request_id": TARGET_REQUEST,
            "target_task_id": TARGET_TASK,
            "lens": LENS,
        },
        "lens": LENS,
        "target_request_id": TARGET_REQUEST,
        "target_task_id": TARGET_TASK,
    }
    if provider_pid is not None:
        event["provider_pid"] = provider_pid
        event["provider_pid_start_ticks"] = _own_ticks()
    if heartbeat is not None:
        event["preparation_heartbeat_epoch"] = heartbeat
    return event


def _latest(manager: process_launcher.ProcessManager) -> dict:
    return manager._latest_by_request().get(REQUEST) or {}


def _lens_held(manager: process_launcher.ProcessManager) -> bool:
    return manager.live_reviewer_for_lens(TARGET_TASK, TARGET_REQUEST, LENS) is not None


def test_expired_provider_less_commit_frees_lens_and_slot(tmp_path):
    # Live owner (this MCP server), no provider pid, lease lapsed: the
    # launch_failed shape measured on 2026-12-12/13.
    manager = _manager(tmp_path)
    manager._append_event(_committed(expires_at=time.time() - 60.0))

    assert manager._reviewer_event_live(_latest(manager)) is False
    assert REQUEST not in manager._active_request_ids()
    assert not _lens_held(manager)
    assert manager._live_reviewer_receipt(REVIEWER_TASK) is None


def test_live_provider_pid_stays_live_past_its_lease(tmp_path):
    manager = _manager(tmp_path)
    manager._append_event(
        _committed(expires_at=time.time() - 60.0, provider_pid=os.getpid())
    )

    assert manager._reviewer_event_live(_latest(manager)) is True
    assert REQUEST in manager._active_request_ids()
    assert _lens_held(manager)


def test_provider_less_commit_inside_its_lease_stays_live(tmp_path):
    manager = _manager(tmp_path)
    manager._append_event(_committed(expires_at=time.time() + 600.0))

    assert manager._reviewer_event_live(_latest(manager)) is True
    assert REQUEST in manager._active_request_ids()
    assert _lens_held(manager)


def test_fresh_heartbeat_keeps_an_expired_commit_live(tmp_path):
    manager = _manager(tmp_path)
    manager._append_event(
        _committed(expires_at=time.time() - 60.0, heartbeat=time.time())
    )

    assert manager._reviewer_event_live(_latest(manager)) is True
    assert REQUEST in manager._active_request_ids()


def test_proven_dead_owner_is_not_kept_live_by_its_lease(tmp_path):
    # NF-2026-01763 reused: a mismatched owner identity is dead evidence.
    manager = _manager(tmp_path)
    manager._append_event(
        _committed(expires_at=time.time() + 600.0, owner_ticks=1)
    )

    assert manager._reviewer_event_live(_latest(manager)) is False
    assert REQUEST not in manager._active_request_ids()
    assert not _lens_held(manager)


def test_slot_count_uses_the_shared_reviewer_predicate(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    manager._append_event(_committed(expires_at=time.time() + 600.0))
    seen: list[str] = []

    def _verdict(event):
        seen.append(str(event.get("request_id")))
        return False

    monkeypatch.setattr(manager, "_reviewer_event_live", _verdict)

    assert REQUEST not in manager._active_request_ids()
    assert seen == [REQUEST]


def test_spawn_commit_stamps_a_fresh_heartbeat(tmp_path):
    # A preparation kept live by its heartbeat past the lease must not read
    # dead in the commit-to-attach window.
    manager = _manager(tmp_path)
    manager._append_event({
        "request_id": REQUEST,
        "task_id": REVIEWER_TASK,
        "runner": RUNNER,
        "topic": TOPIC,
        "adapter_id": ADAPTER,
        "state": "starting",
        "pid": 0,
        "reservation_expires_at_epoch": time.time() - 60.0,
        "owner_pid": os.getpid(),
        "owner_pid_start_ticks": _own_ticks(),
        "preparation_heartbeat_epoch": time.time(),
    })

    before = time.time()
    assert manager._reviewer_spawn_transition(REQUEST) is True
    committed = _latest(manager)
    assert committed["state"] == "provider_spawn_committed"
    # Stamped by the transition itself, not carried over from the starting event.
    assert float(committed["preparation_heartbeat_epoch"]) >= before
    assert manager._reviewer_event_live(committed) is True


def test_failed_launch_settles_its_own_provider_less_commit(tmp_path):
    manager = _manager(tmp_path)
    manager._append_event(_committed(expires_at=time.time() + 600.0))

    assert settle_owned_unspawned_commit(
        manager, REQUEST, REVIEWER_TASK, RUNNER, ADAPTER
    ) is True
    latest = _latest(manager)
    assert latest["state"] == "blocked"
    assert latest["blocked_reason"] == "quality_review_launch_failed_before_provider"
    assert latest["reviewer_claim_epoch"] == 3
    assert REQUEST not in manager._active_request_ids()
    assert not _lens_held(manager)
    # Exactly once: the settled row is no longer a commit to settle.
    assert settle_owned_unspawned_commit(
        manager, REQUEST, REVIEWER_TASK, RUNNER, ADAPTER
    ) is False


def test_settle_never_touches_an_attached_provider(tmp_path):
    manager = _manager(tmp_path)
    manager._append_event(
        _committed(expires_at=time.time() + 600.0, provider_pid=os.getpid())
    )

    assert settle_owned_unspawned_commit(
        manager, REQUEST, REVIEWER_TASK, RUNNER, ADAPTER
    ) is False
    assert _latest(manager)["state"] == "provider_spawn_committed"


def test_settle_never_touches_another_owners_commit(tmp_path):
    manager = _manager(tmp_path)
    manager._append_event(
        _committed(expires_at=time.time() + 600.0, owner_ticks=1)
    )

    assert settle_owned_unspawned_commit(
        manager, REQUEST, REVIEWER_TASK, RUNNER, ADAPTER
    ) is False
    assert _latest(manager)["state"] == "provider_spawn_committed"
