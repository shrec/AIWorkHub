"""NF-2026-02719: an expired never-launched reservation reaches a terminal row.

A ``validation_only_replay`` reservation (``provider_launched=False``) whose
process died before it wrote a pid used to sit in ``starting`` forever: every
retirement path required a reviewer claim epoch it never carries, and a live
MCP-server owner kept it preserved.  One reconciler pass now terminalizes it
once its lease plus the existing grace has passed, and archiving or
superseding the card closes it at once.  Live reservations stay untouched.
"""

from __future__ import annotations

import os
import time

import pytest

from aiworkhub import core, manager_callback_wait, needfix_store, process_launcher
from aiworkhub import process_launcher_ext2, task_store


def _manager_for_periodic_scan(tmp_path, monkeypatch):
    """A real manager whose reconcile pass runs only the reservation half."""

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
    return manager


def _seed_pending_card(tmp_path, task_id: str, topic: str) -> None:
    task_store.initialize_repository(tmp_path)
    with pytest.MonkeyPatch.context() as seed_patch:
        seed_patch.setattr(core, "repo_root", lambda: tmp_path)
        seed_patch.setattr(
            core, "_claude_manager_identity",
            lambda: {"thread_id": "nf02719-session", "provider": "claude"},
        )
        seed_patch.setattr(core, "_canonical_write_gate", lambda *_args: None)
        seed_patch.setattr(core, "_verify_coordinator_capability", lambda *_args: (True, ""))
        seed_patch.setattr(core, "CODEX_RUNNER", "test-manager")
        created = core.create_task(
            task_id=task_id,
            title="Expired replay reservation fixture",
            runner="codex",
            topic=topic,
            objective="Exercise never-launched reservation retirement.",
            acceptance=["never-launched reservations reach a terminal row"],
            allowed_writes=[],
            callback_required=False,
            read_only=True,
        )
    assert created["ok"] is True, created

TASK_ID = "NF02719_REPLAY_TASK"
REQUEST_ID = "replay-req-nf02719"


def _replay_reservation(deadline: float, **extra: object) -> dict[str, object]:
    """The exact row ``_launch_validation_only_replay`` reserves (no pid)."""

    return {
        "request_id": REQUEST_ID,
        "task_id": TASK_ID,
        "runner": "codex",
        "topic": "needfix_conversion",
        "adapter_id": "codex_cli",
        "model": None,
        "timeout_seconds": 7200,
        "authority": "coordinator_validation_only_replay",
        "sandbox_backend": "deterministic_validation",
        "execution_mode": "validation_only_replay",
        "provider_launched": False,
        "state": "starting",
        "reservation_expires_at_epoch": deadline,
        **extra,
    }


def _live_owner() -> dict[str, object]:
    return {
        "owner_pid": os.getpid(),
        "owner_pid_start_ticks": process_launcher._pid_start_ticks(os.getpid()),
    }


def _past_grace() -> float:
    return time.time() - process_launcher.lost_recovery_grace_seconds() - 60.0


def _session_for_seeded_card(tmp_path, monkeypatch) -> str:
    _seed_pending_card(tmp_path, TASK_ID, topic="needfix_conversion")
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    session = "nf02719-session"
    # The callback liveness block lists a request through its card's origin
    # session; bind the fixture card to one so the listing is observable.
    conn = core._canonical_connect()
    try:
        with conn:
            conn.execute(
                "UPDATE tasks SET origin_thread_id = ? WHERE task_id = ?", (session, TASK_ID)
            )
        row = conn.execute(
            "SELECT origin_thread_id FROM tasks WHERE task_id = ?", (TASK_ID,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and str(row["origin_thread_id"] or "") == session
    return session


def _liveness_ids(session: str) -> list[str]:
    # An empty watch list: watched ids are listed whatever their state.
    rows = manager_callback_wait._claude_session_process_rows(session, [])
    return [str(row.get("request_id") or "") for row in rows]


def _latest(manager) -> dict:
    return manager._latest_by_request()[REQUEST_ID]


@pytest.mark.parametrize("owner", ["mcp_server_owner", "no_owner"])
def test_reconcile_terminalizes_expired_replay_reservation(tmp_path, monkeypatch, owner):
    session = _session_for_seeded_card(tmp_path, monkeypatch)
    manager = _manager_for_periodic_scan(tmp_path, monkeypatch)
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(manager.process_log_path))
    extra = _live_owner() if owner == "mcp_server_owner" else {}
    manager._append_event(_replay_reservation(_past_grace(), **extra))
    assert REQUEST_ID in _liveness_ids(session)

    first = manager.reconcile(include_gc=False)
    second = manager.reconcile(include_gc=False)

    latest = _latest(manager)
    assert first["reservations_retired"] == 1
    assert second["reservations_retired"] == 0
    assert latest["state"] == "blocked"
    assert latest["state"] in process_launcher.TERMINAL_PROCESS_STATES
    assert latest["blocked_reason"] == process_launcher_ext2.EXPIRED_RESERVATION_REASON
    assert latest["blocked_reason"] == "expired_reservation"
    assert latest["provider_launched"] is False
    assert REQUEST_ID not in _liveness_ids(session)
    status = manager.status(REQUEST_ID)
    assert status["state"] == "blocked"
    assert status.get("task_card_read") != "deferred_pid_null_starting_reservation"


def _archive_gates(monkeypatch) -> None:
    monkeypatch.setattr(core, "_verified_manager_actor", lambda: "test-manager")
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *_a, **_k: None)
    monkeypatch.setattr(core, "_reconcile_retained_workspaces", lambda result: result)
    monkeypatch.setattr(
        core, "settle_callbacks_after_decision", lambda *_a, **_k: {"callback_settled": []}
    )
    monkeypatch.setattr(needfix_store, "open_needfix_ids_by_task", lambda *_a, **_k: {})
    monkeypatch.setattr(core, "_full_cards_for_plan", lambda: [])
    monkeypatch.setattr(core.task_plan, "supersede_blocker", lambda *_a, **_k: None)


@pytest.mark.parametrize("decision", ["archive", "supersede"])
def test_archive_and_supersede_close_never_launched_request(tmp_path, monkeypatch, decision):
    session = _session_for_seeded_card(tmp_path, monkeypatch)
    manager = _manager_for_periodic_scan(tmp_path, monkeypatch)
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(manager.process_log_path))
    monkeypatch.setenv(process_launcher.PROCESS_DIR_ENV, str(manager.process_dir))
    _archive_gates(monkeypatch)
    # Expired, but still inside the grace: the reconciler alone keeps it.
    manager._append_event(_replay_reservation(time.time() - 1.0, **_live_owner()))
    assert manager.reconcile(include_gc=False)["reservations_retired"] == 0
    assert _latest(manager)["state"] == "starting"
    assert REQUEST_ID in _liveness_ids(session)

    decide = core.archive_task if decision == "archive" else core.supersede_task
    result = decide(TASK_ID, reason="nf02719 regression")

    assert result["ok"] is True, result
    assert result["never_launched_closed"] == [REQUEST_ID], result
    latest = _latest(manager)
    assert latest["state"] == "blocked"
    assert latest["blocked_reason"] == process_launcher_ext2.DECIDED_NEVER_LAUNCHED_REASON
    assert task_store.get_task(tmp_path, TASK_ID).get("archived_at")
    assert REQUEST_ID not in _liveness_ids(session)


@pytest.mark.parametrize("decision", ["archive", "supersede"])
@pytest.mark.parametrize("liveness", ["unexpired_lease", "fresh_heartbeat"])
def test_archive_and_supersede_leave_a_live_reservation(
    tmp_path, monkeypatch, decision, liveness
):
    _session_for_seeded_card(tmp_path, monkeypatch)
    manager = _manager_for_periodic_scan(tmp_path, monkeypatch)
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(manager.process_log_path))
    monkeypatch.setenv(process_launcher.PROCESS_DIR_ENV, str(manager.process_dir))
    _archive_gates(monkeypatch)
    now = time.time()
    if liveness == "unexpired_lease":
        event = _replay_reservation(now + 120.0, **_live_owner())
    else:
        event = _replay_reservation(
            _past_grace(), preparation_phase="worktree",
            preparation_heartbeat_epoch=now - 5.0, **_live_owner(),
        )
    manager._append_event(event)

    decide = core.archive_task if decision == "archive" else core.supersede_task
    result = decide(TASK_ID, reason="nf02719 live reservation")

    assert result["ok"] is True, result
    assert result["never_launched_closed"] == [], result
    assert _latest(manager)["state"] == "starting"


@pytest.mark.parametrize(
    "case", ["unexpired_lease", "expired_within_grace", "fresh_heartbeat", "ambiguous_pid"]
)
def test_live_or_ambiguous_reservation_is_never_terminalized(tmp_path, monkeypatch, case):
    manager = _manager_for_periodic_scan(tmp_path, monkeypatch)
    now = time.time()
    if case == "unexpired_lease":
        event = _replay_reservation(now + 120.0, **_live_owner())
    elif case == "expired_within_grace":
        event = _replay_reservation(now - 1.0, **_live_owner())
    elif case == "fresh_heartbeat":
        event = _replay_reservation(
            _past_grace(), preparation_phase="worktree",
            preparation_heartbeat_epoch=now - 5.0, **_live_owner(),
        )
    else:
        event = _replay_reservation(_past_grace(), pid="not-a-pid")
    manager._append_event(event)

    result = manager.reconcile(include_gc=False)

    assert result["reservations_retired"] == 0
    assert _latest(manager)["state"] == "starting"


def test_rule_ignores_rows_that_may_launch_a_provider(tmp_path, monkeypatch):
    # The reconciler rule is scoped to explicit provider_launched=False rows;
    # a reviewer/worker reservation keeps its own intent-backed retirement.
    manager = _manager_for_periodic_scan(tmp_path, monkeypatch)
    event = _replay_reservation(_past_grace())
    event.pop("provider_launched")
    latest = {REQUEST_ID: event}
    retired = process_launcher_ext2.retire_expired_never_launched_reservations(
        manager, (latest, ("generation",)),
        now_epoch=time.time,
        grace_seconds=process_launcher.lost_recovery_grace_seconds,
        parse_durable_pid=process_launcher._parse_durable_pid,
    )
    assert retired == 0
    assert latest[REQUEST_ID]["state"] == "starting"


def test_decision_close_ignores_rows_that_may_launch_a_provider(tmp_path, monkeypatch):
    # The archive/supersede rule has the reconciler rule's scope: a pid-null
    # row without provider_launched=False keeps its intent-backed retirement.
    manager = _manager_for_periodic_scan(tmp_path, monkeypatch)
    event = _replay_reservation(_past_grace())
    event.pop("provider_launched")
    manager._append_event(event)

    outcome = process_launcher_ext2.close_never_launched_requests(
        manager, TASK_ID, parse_durable_pid=process_launcher._parse_durable_pid
    )

    assert outcome == {"state": "closed", "closed": []}, outcome
    assert _latest(manager)["state"] == "starting"


def test_unproven_snapshot_retires_nothing(tmp_path, monkeypatch):
    manager = _manager_for_periodic_scan(tmp_path, monkeypatch)
    latest = {REQUEST_ID: _replay_reservation(_past_grace())}
    retired = process_launcher_ext2.retire_expired_never_launched_reservations(
        manager, (latest, None),
        now_epoch=time.time,
        grace_seconds=process_launcher.lost_recovery_grace_seconds,
        parse_durable_pid=process_launcher._parse_durable_pid,
    )
    assert retired == 0
    assert latest[REQUEST_ID]["state"] == "starting"
