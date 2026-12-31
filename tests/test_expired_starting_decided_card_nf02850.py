"""NF-2026-02850: an expired pid-null starting row on a decided card is retired.

A legacy worker reservation (no ``provider_launched``, no ``owner_pid``) whose
lease expired stayed in ``starting`` -- and in callback liveness -- when its
card was archived, superseded, finished, or already owned by another request.
The reconciler and the archive/supersede hook now terminalize it with an
append-only row and never touch the card.  Live rows are kept exactly as before.
"""

from __future__ import annotations

import contextlib
import copy
import os
import threading
import time

import pytest

from aiworkhub import process_launcher, process_launcher_ext2, task_store

TASK_ID = "NF02850_DECIDED_TASK"
REQUEST_ID = "worker-req-nf02850"
OTHER_REQUEST_ID = "worker-req-nf02850-other"
REASON = "expired_starting_reservation_decided_card"


def _manager(tmp_path, monkeypatch):
    manager = process_launcher.ProcessManager(repo=tmp_path)
    monkeypatch.setattr(
        manager, "_reconcile_persisted_requests", lambda: {"watched": 0, "finalized": 0}
    )
    monkeypatch.setattr(
        manager,
        "_gc_finalized_workspaces",
        lambda: {"gc_scanned": 0, "gc_cleaned": 0, "gc_skipped": 0},
    )
    monkeypatch.setattr(
        process_launcher.review_orchestrator, "canonical_review_db", lambda _manager: None
    )
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(manager.process_log_path))
    monkeypatch.setenv(process_launcher.PROCESS_DIR_ENV, str(manager.process_dir))
    return manager


def _legacy_row(deadline: float, **extra: object) -> dict[str, object]:
    """A worker reservation: no pid, no owner, no ``provider_launched``."""

    return {
        "request_id": REQUEST_ID,
        "task_id": TASK_ID,
        "runner": "codex",
        "topic": "needfix_conversion",
        "adapter_id": "codex_cli",
        "state": "starting",
        "reservation_expires_at_epoch": deadline,
        **extra,
    }


def _past_grace() -> float:
    return time.time() - process_launcher.lost_recovery_grace_seconds() - 60.0


CARDS = {
    "archived": {"status": "archived", "archived_at": "2026-01-01T00:00:00Z"},
    "superseded": {"status": "superseded", "launch_request_id": REQUEST_ID},
    "finished": {"status": "finished", "worker_status": "done"},
    "other_request": {
        "status": "processing", "worker_status": "claimed", "launch_request_id": OTHER_REQUEST_ID,
    },
    "last_request": {"status": "pending", "request_id": OTHER_REQUEST_ID},
}
LIVE_CARDS = {
    "pending_same_request": {"status": "pending", "launch_request_id": REQUEST_ID},
    "processing_same_request": {
        "status": "processing", "worker_status": "claimed", "launch_request_id": REQUEST_ID,
    },
    "pending_same_request_stale_worker_status": {
        "status": "pending", "worker_status": "done", "launch_request_id": REQUEST_ID,
    },
    "no_request_named": {"status": "pending", "worker_status": "unclaimed"},
    "no_request_named_stale_worker_status": {"status": "pending", "worker_status": "done"},
}

_WRITER_PREFIXES = (
    "accept", "add", "append", "archive", "block", "cancel", "claim", "complete",
    "create", "delete", "finish", "mark", "record", "recover", "reject", "release",
    "reopen", "requeue", "set", "supersede", "transition", "update", "write",
)


def _serve(monkeypatch, card):
    """Serve ``card`` from the store; return the list of write/update calls."""

    served = None if card is None else copy.deepcopy(card)
    monkeypatch.setattr(task_store, "get_task", lambda _repo, _task_id: served)
    writes: list[str] = []
    caller = threading.get_ident()

    def record(name: str) -> None:
        # A background thread left by an earlier test is not this reconciler.
        if threading.get_ident() == caller:
            writes.append(name)

    writers = [
        name
        for name, value in vars(task_store).items()
        if callable(value) and name.lstrip("_").split("_")[0] in _WRITER_PREFIXES
    ]
    assert "archive_task" in writers  # the recorder is not vacuous
    for name in writers:
        monkeypatch.setattr(
            task_store, name, lambda *_a, _name=name, **_k: record(_name)
        )
    return writes


def _latest(manager) -> dict:
    return manager._latest_by_request()[REQUEST_ID]


def _reconcile(manager) -> int:
    return manager.reconcile(include_gc=False)["reservations_retired"]


@pytest.mark.parametrize("kind", sorted(CARDS))
def test_reconciler_retires_expired_legacy_row_on_decided_card(tmp_path, monkeypatch, kind):
    manager = _manager(tmp_path, monkeypatch)
    writes = _serve(monkeypatch, CARDS[kind])
    manager._append_event(_legacy_row(_past_grace()))

    first = _reconcile(manager)
    second = _reconcile(manager)

    latest = _latest(manager)
    assert first == 1 and second == 0
    assert latest["state"] == "blocked"
    assert latest["state"] in process_launcher.TERMINAL_PROCESS_STATES
    assert latest["blocked_reason"] == process_launcher_ext2.EXPIRED_DECIDED_CARD_REASON == REASON
    assert "provider_launched" not in latest
    assert writes == []  # only the reservation row changes
    assert task_store.get_task(tmp_path, TASK_ID) == CARDS[kind]  # nor in place


@pytest.mark.parametrize("kind", sorted(LIVE_CARDS))
def test_reconciler_keeps_expired_legacy_row_on_undecided_card(tmp_path, monkeypatch, kind):
    manager = _manager(tmp_path, monkeypatch)
    _serve(monkeypatch, LIVE_CARDS[kind])
    manager._append_event(_legacy_row(_past_grace()))

    assert _reconcile(manager) == 0
    assert _latest(manager)["state"] == "starting"


@pytest.mark.parametrize(
    "case",
    ["unexpired_lease", "expired_within_grace", "fresh_heartbeat", "unreadable_card",
     "provider_launched", "ambiguous_pid", "reviewer_topic"],
)
def test_reconciler_keeps_live_or_ambiguous_legacy_row(tmp_path, monkeypatch, case):
    manager = _manager(tmp_path, monkeypatch)
    _serve(monkeypatch, None if case == "unreadable_card" else CARDS["archived"])
    now = time.time()
    extra: dict[str, object] = {}
    deadline = _past_grace()
    if case == "unexpired_lease":
        deadline = now + 120.0
    elif case == "expired_within_grace":
        deadline = now - 1.0
    elif case == "fresh_heartbeat":
        extra = {"preparation_phase": "worktree", "preparation_heartbeat_epoch": now - 5.0}
    elif case == "provider_launched":
        extra = {"provider_launched": True}
    elif case == "ambiguous_pid":
        extra = {"pid": "not-a-pid"}
    elif case == "reviewer_topic":
        extra = {"topic": "quality_review"}
    manager._append_event(_legacy_row(deadline, **extra))
    # The set names the row, so the re-check under the lock is what keeps it;
    # an unreadable card is instead the pre-lock helper's own refusal.
    decided = frozenset({REQUEST_ID})
    if case == "unreadable_card":
        decided = process_launcher_ext2.decided_starting_requests(
            manager, manager._latest_by_request_stable()[0],
            parse_durable_pid=process_launcher._parse_durable_pid,
        )
        assert decided == frozenset()

    process_launcher_ext2.retire_expired_never_launched_reservations(
        manager, manager._resolved_reservation_snapshot(manager._latest_by_request_stable()),
        now_epoch=time.time,
        grace_seconds=process_launcher.lost_recovery_grace_seconds,
        parse_durable_pid=process_launcher._parse_durable_pid,
        decided_requests=decided,
    )

    assert _latest(manager)["state"] == "starting"


def test_row_with_a_live_owner_is_left_to_the_owner_rules(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    _serve(monkeypatch, CARDS["archived"])
    owner = {
        "owner_pid": os.getpid(),
        "owner_pid_start_ticks": process_launcher._pid_start_ticks(os.getpid()),
    }
    manager._append_event(_legacy_row(_past_grace(), **owner))

    retired = process_launcher_ext2.retire_expired_never_launched_reservations(
        manager, manager._resolved_reservation_snapshot(manager._latest_by_request_stable()),
        now_epoch=time.time,
        grace_seconds=process_launcher.lost_recovery_grace_seconds,
        parse_durable_pid=process_launcher._parse_durable_pid,
        decided_requests=frozenset({REQUEST_ID}),
    )

    assert retired == 0
    assert _latest(manager)["state"] == "starting"


def test_unproven_snapshot_retires_nothing(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    _serve(monkeypatch, CARDS["archived"])
    latest = {REQUEST_ID: _legacy_row(_past_grace())}

    retired = process_launcher_ext2.retire_expired_never_launched_reservations(
        manager, (latest, None),
        now_epoch=time.time,
        grace_seconds=process_launcher.lost_recovery_grace_seconds,
        parse_durable_pid=process_launcher._parse_durable_pid,
        decided_requests=frozenset({REQUEST_ID}),
    )

    assert retired == 0
    assert latest[REQUEST_ID]["state"] == "starting"


def _close(manager) -> dict:
    return process_launcher_ext2.close_never_launched_requests(
        manager, TASK_ID, parse_durable_pid=process_launcher._parse_durable_pid
    )


@pytest.mark.parametrize("kind", ["archived", "superseded", "finished"])
def test_decision_hook_closes_expired_legacy_row_without_grace(tmp_path, monkeypatch, kind):
    manager = _manager(tmp_path, monkeypatch)
    writes = _serve(monkeypatch, CARDS[kind])
    manager._append_event(_legacy_row(time.time() - 1.0))  # expired, inside the grace

    outcome = _close(manager)

    assert outcome == {"state": "closed", "closed": [REQUEST_ID]}, outcome
    assert _latest(manager)["state"] == "blocked"
    assert _latest(manager)["blocked_reason"] == REASON
    assert writes == []
    assert task_store.get_task(tmp_path, TASK_ID) == CARDS[kind]


def test_decision_hook_reads_the_card_outside_the_registry_lock(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    _serve(monkeypatch, CARDS["archived"])
    manager._append_event(_legacy_row(time.time() - 1.0))
    held: list[bool] = []
    reads_under_lock: list[bool] = []
    registry_lock = manager._registry_lock

    @contextlib.contextmanager
    def tracked_lock():
        with registry_lock():
            held.append(True)
            try:
                yield
            finally:
                held.pop()

    def get_task(_repo, _task_id):
        reads_under_lock.append(bool(held))
        return CARDS["archived"]

    monkeypatch.setattr(manager, "_registry_lock", tracked_lock)
    monkeypatch.setattr(task_store, "get_task", get_task)

    assert _close(manager)["closed"] == [REQUEST_ID]
    assert reads_under_lock == [False]

@pytest.mark.parametrize("case", ["unexpired_lease", "fresh_heartbeat", "pending_same_request"])
def test_decision_hook_keeps_live_legacy_row(tmp_path, monkeypatch, case):
    manager = _manager(tmp_path, monkeypatch)
    now = time.time()
    if case == "pending_same_request":
        _serve(monkeypatch, LIVE_CARDS[case])
        event = _legacy_row(_past_grace())
    else:
        _serve(monkeypatch, CARDS["archived"])
        if case == "unexpired_lease":
            event = _legacy_row(now + 120.0)
        else:
            event = _legacy_row(
                _past_grace(), preparation_phase="worktree",
                preparation_heartbeat_epoch=now - 5.0,
            )
    manager._append_event(event)

    assert _close(manager) == {"state": "closed", "closed": []}
    assert _latest(manager)["state"] == "starting"


def _admit(manager) -> None:
    with manager._launch_reservation(
        {
            "request_id": OTHER_REQUEST_ID,
            "task_id": "NF02850_OTHER_TASK",
            "runner": "codex",
            "topic": "needfix_conversion",
            "adapter_id": "codex_cli",
            "provider_launched": False,
        }
    ):
        pass


def _reserve_reviewer(manager) -> None:
    manager._reserve_quality_reviewer_attempt(
        reviewer_task_id="NF02850_REVIEWER_TASK",
        runner="codex",
        adapter_id="codex_cli",
        target_request_id=OTHER_REQUEST_ID,
        target_task_id="NF02850_OTHER_TASK",
        lens="correctness",
        model=None,
        timeout_seconds=60,
    )


@pytest.mark.parametrize("retire_via", [_reconcile, _admit, _reserve_reviewer])
def test_no_caller_reads_the_decided_card_under_the_registry_lock(
    tmp_path, monkeypatch, retire_via
):
    manager = _manager(tmp_path, monkeypatch)
    _serve(monkeypatch, CARDS["archived"])
    manager._append_event(_legacy_row(_past_grace()))
    held: list[bool] = []
    acquired: list[bool] = []
    reads_under_lock: list[bool] = []
    registry_lock = manager._registry_lock

    @contextlib.contextmanager
    def tracked_lock():
        with registry_lock():
            held.append(True)
            acquired.append(True)
            try:
                yield
            finally:
                held.pop()

    def get_task(_repo, task_id):
        if task_id != TASK_ID:
            return None
        reads_under_lock.append(bool(held))
        return CARDS["archived"]

    monkeypatch.setattr(manager, "_registry_lock", tracked_lock)
    monkeypatch.setattr(task_store, "get_task", get_task)

    retire_via(manager)

    assert _latest(manager)["state"] == "blocked"
    assert _latest(manager)["blocked_reason"] == REASON
    assert acquired and reads_under_lock and not any(reads_under_lock)


def test_retire_without_a_decided_set_reads_no_card(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    manager._append_event(_legacy_row(_past_grace()))
    reads: list[str] = []
    monkeypatch.setattr(task_store, "get_task", lambda _repo, task_id: reads.append(task_id))

    retired = process_launcher_ext2.retire_expired_never_launched_reservations(
        manager, manager._resolved_reservation_snapshot(manager._latest_by_request_stable()),
        now_epoch=time.time,
        grace_seconds=process_launcher.lost_recovery_grace_seconds,
        parse_durable_pid=process_launcher._parse_durable_pid,
    )

    assert retired == 0 and reads == []
    assert _latest(manager)["state"] == "starting"
