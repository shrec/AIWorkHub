"""NF-2026-02594: a starting reservation whose owner process died is retired.

A worker launch reserves a pid-null ``starting`` row before its child exists.
When the owning MCP server died in between, that row blocked the card's
relaunch until its lease expired.  The reservation now records its owner, and
the next reconcile retires a row whose owner is proven gone.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from aiworkhub import launch_preflight, process_launcher, process_launcher_ext2

TASK_ID = "NF02594_WORKER_TASK"
REQUEST_ID = "worker-req-nf02594"
ORPHANED = "orphaned_reservation"


class _Reserved(Exception):
    """Stops a launch right after its reservation row was written."""


@pytest.fixture
def manager(tmp_path, monkeypatch):
    """A real manager whose reconcile pass runs only the reservation half."""

    made = process_launcher.ProcessManager(repo=tmp_path)
    monkeypatch.setattr(
        made, "_reconcile_persisted_requests", lambda: {"watched": 0, "finalized": 0}
    )
    monkeypatch.setattr(
        made,
        "_gc_finalized_workspaces",
        lambda: {"gc_scanned": 0, "gc_cleaned": 0, "gc_skipped": 0},
    )
    monkeypatch.setattr(
        process_launcher.review_orchestrator, "canonical_review_db", lambda _manager: None
    )
    return made


def _reservation(**extra: object) -> dict[str, object]:
    """The row a worker launch reserves, with an unexpired lease."""

    return {
        "request_id": REQUEST_ID,
        "task_id": TASK_ID,
        "runner": "codex",
        "topic": "aiworkhub",
        "adapter_id": "codex_cli",
        "model": None,
        "timeout_seconds": 600,
        "state": "starting",
        "reservation_expires_at_epoch": time.time() + 600.0,
        **extra,
    }


def _own_ticks() -> int:
    ticks = process_launcher._pid_start_ticks(os.getpid())
    assert ticks is not None
    return ticks


def _live_owner() -> dict[str, object]:
    return {"owner_pid": os.getpid(), "owner_pid_start_ticks": _own_ticks()}


def _reused_owner() -> dict[str, object]:
    return {"owner_pid": os.getpid(), "owner_pid_start_ticks": _own_ticks() + 1}


def _dead_owner() -> dict[str, object]:
    """The exact identity of a process that really ran and really exited."""

    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    ) as child:
        owner = {
            "owner_pid": child.pid,
            "owner_pid_start_ticks": process_launcher._pid_start_ticks(child.pid),
        }
    assert owner["owner_pid_start_ticks"] is not None
    return owner


def _latest(manager) -> dict:
    return manager._latest_by_request()[REQUEST_ID]


def _forbid_signals(monkeypatch) -> None:
    """Fail on any real signal; ``kill(pid, 0)`` is the POSIX liveness probe."""

    real_kill = os.kill

    def _probe_only(pid, sig):
        # On win32 signal 0 is CTRL_C_EVENT, not a liveness probe: forbid every kill there.
        assert sig == 0 and sys.platform != "win32", f"reconcile signaled pid {pid} with {sig}"
        return real_kill(pid, sig)

    def _no_terminate(*_args, **_kwargs):
        raise AssertionError("reconcile terminated a process group")

    monkeypatch.setattr(os, "kill", _probe_only)
    monkeypatch.setattr(process_launcher, "_terminate_process_group", _no_terminate)


@pytest.mark.parametrize("owner", [_dead_owner, _reused_owner])
def test_orphaned_reservation_is_retired_before_expiry(manager, monkeypatch, owner):
    manager._append_event(_reservation(**owner()))
    with pytest.raises(process_launcher.LaunchRejected, match="duplicate_reserved_task"):
        manager._assert_no_duplicate_task(TASK_ID)
    _forbid_signals(monkeypatch)

    first = manager.reconcile(include_gc=False)
    second = manager.reconcile(include_gc=False)

    latest = _latest(manager)
    assert first["reservations_retired"] == 1
    assert second["reservations_retired"] == 0
    assert latest["state"] == "blocked"
    assert latest["blocked_reason"] == ORPHANED
    assert latest["reservation_expires_at_epoch"] > time.time()
    # No replay flag is invented for a row that never carried one.
    assert "provider_launched" not in latest
    manager._assert_no_duplicate_task(TASK_ID)


def test_relaunch_of_an_orphaned_card_is_admitted_at_once(manager):
    manager._append_event(_reservation(**_reused_owner()))
    relaunch = {**_reservation(**_live_owner()), "request_id": "relaunch-nf02594"}

    with manager._launch_reservation(relaunch):
        rows = manager._latest_by_request()

    assert rows[REQUEST_ID]["blocked_reason"] == ORPHANED
    assert rows["relaunch-nf02594"]["state"] == "starting"


def test_live_owner_is_left_untouched(manager):
    manager._append_event(_reservation(**_live_owner()))

    assert manager.reconcile(include_gc=False)["reservations_retired"] == 0
    assert _latest(manager)["state"] == "starting"


@pytest.mark.parametrize(
    "extra",
    [
        {"owner_pid": "not-a-pid", "owner_pid_start_ticks": 1},
        {"owner_pid": 999_999_999, "owner_pid_start_ticks": None},
        {"owner_pid": 999_999_999, "owner_pid_start_ticks": 1, "pid": "not-a-pid"},
    ],
    ids=["ambiguous_owner", "unknown_owner_ticks", "ambiguous_pid"],
)
def test_ambiguous_identity_is_never_orphaned(manager, extra):
    manager._append_event(_reservation(**extra))

    assert manager.reconcile(include_gc=False)["reservations_retired"] == 0
    assert _latest(manager)["state"] == "starting"


def test_legacy_reservation_is_retired_only_by_expiry(manager):
    replay = {"execution_mode": "validation_only_replay", "provider_launched": False}
    manager._append_event(_reservation(**replay))
    assert manager.reconcile(include_gc=False)["reservations_retired"] == 0
    assert _latest(manager)["state"] == "starting"

    past = time.time() - process_launcher.lost_recovery_grace_seconds() - 60.0
    manager._append_event(_reservation(**replay, reservation_expires_at_epoch=past))
    assert manager.reconcile(include_gc=False)["reservations_retired"] == 1
    assert _latest(manager)["blocked_reason"] == process_launcher_ext2.EXPIRED_RESERVATION_REASON


@pytest.mark.parametrize("case", ["quality_review", "unproven_snapshot"])
def test_rule_scope(manager, case):
    # A reviewer row keeps its intent-backed ``reservation_owner_dead`` path,
    # and a snapshot that may hide a concurrent append retires nothing.
    event = _reservation(**_reused_owner())
    generation: object = ("generation",)
    if case == "quality_review":
        event["topic"] = "quality_review"
    else:
        generation = None
    latest = {REQUEST_ID: event}

    retired = process_launcher_ext2.retire_orphaned_starting_reservations(
        manager,
        (latest, generation),
        parse_durable_pid=process_launcher._parse_durable_pid,
        pid_identity_evidence=process_launcher._pid_identity_evidence,
        identity_mismatch=process_launcher.PidIdentityVerdict.MISMATCH,
    )

    assert retired == 0
    assert latest[REQUEST_ID]["state"] == "starting"


def _capture_reservation(manager, monkeypatch) -> list[dict]:
    """Let the launch write its real ledger row, then stop it there."""

    rows: list[dict] = []
    reserve = manager._launch_reservation

    def _reserve(event):
        with reserve(event):
            rows.append(dict(manager._latest_by_request()[str(event["request_id"])]))
        raise _Reserved

    monkeypatch.setattr(manager, "_launch_reservation", _reserve)
    monkeypatch.setattr(
        process_launcher.task_engine, "record_launch_blocker", lambda *_a, **_k: {"ok": True}
    )
    return rows


def _assert_stamped(rows: list[dict]) -> None:
    assert len(rows) == 1
    assert rows[0]["state"] == "starting"
    assert {key: rows[0].get(key) for key in _live_owner()} == _live_owner()


def test_worker_launch_stamps_its_owner(manager, monkeypatch, tmp_path):
    rows = _capture_reservation(manager, monkeypatch)
    card = {"request_id": REQUEST_ID, "task_id": TASK_ID, "status": "pending"}
    monkeypatch.setattr(manager, "_preflight_card", lambda *_a, **_k: dict(card))
    monkeypatch.setattr(manager, "_with_dependency_inputs", dict)
    monkeypatch.setattr(manager, "_resolve_provider_env", lambda _adapter, model: (None, model))
    for name, value in {
        "launch_gates_open": lambda: True,
        "_validate_adapter_identity": lambda *_a, **_k: None,
        "_validation_only_replay_authorization": lambda *_a, **_k: None,
        "validate_workforce_identity": lambda _runner, _adapter, model, **_k: model,
        "_external_readonly_dirs": lambda *_a, **_k: [],
        "_task_authority_repo": lambda *_a, **_k: tmp_path,
        "_launch_project_context": lambda *_a, **_k: None,
        "_sandbox_backend_for_adapter": lambda _adapter: "landlock",
    }.items():
        monkeypatch.setattr(process_launcher, name, value)
    monkeypatch.setattr(
        process_launcher.launch_admission,
        "await_memory_admission",
        lambda **_k: {"admit": True},
    )
    monkeypatch.setattr(launch_preflight, "refuse_unwinnable_launch", lambda *_a, **_k: None)

    try:
        outcome = manager._launch_isolated(
            task_id=TASK_ID,
            runner="codex",
            topic="aiworkhub",
            adapter_id="codex_cli",
            model=None,
            owner_prompt="prompt",
            timeout_seconds=600,
        )
    except _Reserved:
        outcome = None

    assert rows, outcome
    _assert_stamped(rows)


def test_validation_replay_stamps_its_owner(manager, monkeypatch):
    rows = _capture_reservation(manager, monkeypatch)
    monkeypatch.setattr(
        manager, "_validation_replay_predecessor_mcp_receipt", lambda *_a, **_k: None
    )

    try:
        outcome = manager._launch_validation_only_replay(
            task_id=TASK_ID,
            runner="codex",
            topic="aiworkhub",
            adapter_id="codex_cli",
            model=None,
            timeout_seconds=600,
            card={"request_id": REQUEST_ID, "task_id": TASK_ID},
            authorization={},
        )
    except _Reserved:
        outcome = None

    assert rows, outcome
    _assert_stamped(rows)
