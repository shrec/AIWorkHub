"""NF-2026-03258: a manual launch of a card that is already launching or running.

The launcher's ``duplicate_*`` refusal of an unclaimed launch records no launch
blocker and names the live request; the manager's launch entry answers it with
``ok: true, attached: true`` for that run, after proving the run is a live
launch of the same task.  Background and reviewer callers keep the refusal.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    core,
    dependency_autolaunch,
    process_launcher,
    process_launcher_launch_isolated,
    server,
    server_ext4,
    task_store,
)

TASK_ID = "NF03258_TASK"
OTHER_TASK_ID = "NF03258_OTHER"
LIVE_ID = "a" * 32
RESERVED_ID = "c" * 32
NOW = "2026-12-20T00:00:00+00:00"


def _insert_pending(root: Path, task_id: str) -> None:
    card = {"task_id": task_id, "runner": "claude_coding", "topic": "task_mcp"}
    conn = sqlite3.connect(task_store.canonical_db_path(root))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, status, worker_status, "
            "claimed_by, card_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, "claude_coding", "task_mcp", "pending", "unclaimed", None,
             json.dumps(card), NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def manager(tmp_path, monkeypatch) -> process_launcher.ProcessManager:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    _insert_pending(root, TASK_ID)
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    ledger_dir = root / "process_ledger"
    ledger_dir.mkdir()
    real = process_launcher.ProcessManager(
        repo=root,
        process_log_path=ledger_dir / "processes.jsonl",
        process_dir=ledger_dir / "requests",
    )
    monkeypatch.setattr(process_launcher, "default_manager", lambda: real)
    monkeypatch.setattr(core, "scrub_coordinator_capability_from_environment", lambda: None)
    return real


def _refusal(reason: str, task_id: str = TASK_ID) -> dict[str, Any]:
    live_id = process_launcher_launch_isolated.duplicate_live_request_id(reason)
    return process_launcher_launch_isolated.duplicate_launch_reply(
        task_id, "claude_coding", "task_mcp", "claude_cli", reason, live_id,
        launch_implemented=True,
    )


def _launch_returns(manager, monkeypatch, reply: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def launch(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return dict(reply)

    monkeypatch.setattr(manager, "launch", launch)
    return calls


def _row(request_id: str, task_id: str, state: str, **extra: Any) -> dict[str, Any]:
    return {
        "request_id": request_id, "task_id": task_id, "runner": "claude_coding",
        "topic": "task_mcp", "adapter_id": "claude_cli", "state": state, **extra,
    }


def _live_reservation(manager, request_id: str = LIVE_ID) -> None:
    ticks = process_launcher._pid_start_ticks(os.getpid())
    manager._append_event(_row(
        request_id, TASK_ID, "starting",
        reservation_expires_at_epoch=time.time() + 600.0,
        owner_pid=os.getpid(), owner_pid_start_ticks=ticks,
    ))


def _running_row(manager, request_id: str = LIVE_ID, task_id: str = TASK_ID) -> None:
    manager._append_event(_row(
        request_id, task_id, "running",
        pid=os.getpid(), pid_start_ticks=process_launcher._pid_start_ticks(os.getpid()),
    ))


def _live_requests(manager) -> set[str]:
    return {
        request_id
        for request_id, event in manager._latest_by_request().items()
        if event.get("state") in process_launcher.ACTIVE_PROCESS_STATES
    }


def test_attach_to_a_live_reservation(manager, monkeypatch):
    _live_reservation(manager)
    with pytest.raises(process_launcher.LaunchRejected) as refused:
        manager._assert_no_duplicate_task(TASK_ID)
    assert str(refused.value) == f"duplicate_reserved_task:{LIVE_ID}"
    calls = _launch_returns(manager, monkeypatch, _refusal(str(refused.value)))

    reply = server._launch_task_internal(task_id=TASK_ID)

    assert len(calls) == 1
    assert reply["ok"] is True
    assert reply["attached"] is True
    assert reply["request_id"] == LIVE_ID
    assert reply["state"] == "starting"
    assert reply["task_id"] == TASK_ID
    assert reply["next_action"] == f"aiworkhub_agent_task_status(request_id={LIVE_ID})"
    assert "not_applied" not in reply
    assert "blocked_reason" not in reply
    assert _live_requests(manager) == {LIVE_ID}


def test_attach_to_a_running_persisted_launch_with_a_live_pid(manager, monkeypatch):
    _running_row(manager)
    with pytest.raises(process_launcher.LaunchRejected, match="duplicate_persisted_task"):
        manager._assert_no_duplicate_task(TASK_ID)
    _launch_returns(manager, monkeypatch, _refusal(f"duplicate_persisted_task:{LIVE_ID}"))

    reply = server._launch_task_internal(task_id=TASK_ID)

    assert (reply["ok"], reply["attached"], reply["request_id"]) == (True, True, LIVE_ID)
    assert reply["state"] == "running"
    assert _live_requests(manager) == {LIVE_ID}


def test_attach_to_a_launch_tracked_in_live(manager, monkeypatch):
    manager._live[LIVE_ID] = SimpleNamespace(
        task_id=TASK_ID, request_id=LIVE_ID, process=SimpleNamespace(poll=lambda: None)
    )
    with pytest.raises(process_launcher.LaunchRejected, match=f"duplicate_live_task:{LIVE_ID}"):
        manager._assert_no_duplicate_task(TASK_ID)
    _launch_returns(manager, monkeypatch, _refusal(f"duplicate_live_task:{LIVE_ID}"))

    reply = server._launch_task_internal(task_id=TASK_ID)

    assert (reply["ok"], reply["attached"], reply["request_id"]) == (True, True, LIVE_ID)
    assert reply["state"] == "running"


def test_attach_points_the_reserved_request_at_the_live_run(manager, monkeypatch):
    _live_reservation(manager)
    reserved = manager.reserve_launch_request(task_id=TASK_ID)
    _launch_returns(manager, monkeypatch, _refusal(f"duplicate_reserved_task:{LIVE_ID}"))

    reply = server._launch_task_internal(task_id=TASK_ID, request_id=reserved)

    assert reply["ok"] is True and reply["request_id"] == LIVE_ID
    pointer = manager._latest_by_request()[reserved]
    assert pointer["state"] == "dispatch_attached"
    assert pointer["successor_request_id"] == LIVE_ID
    assert _live_requests(manager) == {LIVE_ID}


def test_attach_lists_the_arguments_it_did_not_apply(manager, monkeypatch):
    _live_reservation(manager)
    _launch_returns(manager, monkeypatch, _refusal(f"duplicate_reserved_task:{LIVE_ID}"))

    reply = server._launch_task_internal(
        task_id=TASK_ID, owner_prompt="do it differently", adapter_id="claude_cli", model="m"
    )
    assert reply["attached"] is True
    assert reply["not_applied"] == ["owner_prompt", "adapter_id", "model"]

    only_prompt = server._launch_task_internal(task_id=TASK_ID, owner_prompt="p")
    assert only_prompt["not_applied"] == ["owner_prompt"]


def test_a_duplicate_of_another_tasks_request_is_not_an_attach(manager, monkeypatch):
    _running_row(manager, LIVE_ID, OTHER_TASK_ID)
    _launch_returns(manager, monkeypatch, _refusal(f"duplicate_persisted_task:{LIVE_ID}"))

    reply = server._launch_task_internal(task_id=TASK_ID)

    assert reply["ok"] is False
    assert "attached" not in reply
    assert reply["blocked_reason"] == f"duplicate_persisted_task:{LIVE_ID}"


def test_a_duplicate_naming_an_unknown_or_finished_request_is_not_an_attach(
    manager, monkeypatch
):
    manager._append_event(_row(LIVE_ID, TASK_ID, "blocked", blocked_reason="done"))
    _launch_returns(manager, monkeypatch, _refusal(f"duplicate_persisted_task:{LIVE_ID}"))
    assert server._launch_task_internal(task_id=TASK_ID)["ok"] is False

    _launch_returns(manager, monkeypatch, _refusal(f"duplicate_persisted_task:{'b' * 32}"))
    assert server._launch_task_internal(task_id=TASK_ID)["ok"] is False


def test_a_live_entry_that_has_exited_is_not_an_attach(manager, monkeypatch):
    manager._live[LIVE_ID] = SimpleNamespace(
        task_id=TASK_ID, request_id=LIVE_ID, process=SimpleNamespace(poll=lambda: 1)
    )
    _launch_returns(manager, monkeypatch, _refusal(f"duplicate_live_task:{LIVE_ID}"))
    assert server._launch_task_internal(task_id=TASK_ID)["ok"] is False


def test_other_refusals_and_successes_pass_through_unchanged(manager):
    refused = {"ok": False, "state": "blocked", "blocked_reason": "concurrency_limit_reached"}
    assert server_ext4.attach_live_duplicate(manager, TASK_ID, refused, request_id=None) is refused
    started = {"ok": True, "state": "running", "request_id": LIVE_ID}
    assert server_ext4.attach_live_duplicate(manager, TASK_ID, started, request_id=None) is started


@pytest.mark.parametrize(
    "reason",
    [f"duplicate_live_task:{LIVE_ID}", f"duplicate_persisted_task:{LIVE_ID}",
     f"duplicate_reserved_task:{LIVE_ID}"],
)
def test_the_launcher_refusal_records_no_blocker_and_names_the_live_request(
    manager, monkeypatch, tmp_path, reason
):
    class _TaskEngine:
        @staticmethod
        def record_launch_blocker(*_a: object, **_k: object) -> dict[str, object]:
            raise AssertionError("a duplicate launch must not record a launch blocker")

        @staticmethod
        def mark_launch_failed(*_a: object, **_k: object) -> dict[str, object]:
            raise AssertionError("a duplicate launch must not fail the card")

    def _duplicate(*_a: object, **_k: object) -> dict[str, object]:
        raise process_launcher.LaunchRejected(reason)

    monkeypatch.setattr(manager, "_preflight_card", _duplicate)
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)
    monkeypatch.setattr(process_launcher, "task_engine", _TaskEngine)
    monkeypatch.setattr(process_launcher, "_validate_adapter_identity", lambda *_a, **_k: None)

    result = manager._launch_isolated(
        task_id=TASK_ID, runner="claude_coding", topic="task_mcp", adapter_id="claude_cli",
        model=None, owner_prompt="p", timeout_seconds=60,
    )

    assert result["ok"] is False
    assert result["blocked_reason"] == reason
    assert result["duplicate_of_request_id"] == LIVE_ID
    assert result["request_id"] == LIVE_ID
    assert manager._latest_by_request() == {}


def test_background_callers_keep_the_refusal_text():
    reason = f"duplicate_reserved_task:{LIVE_ID}"
    assert dependency_autolaunch.spawn_receipt(_refusal(reason)) == {
        "ok": False, "stderr": reason,
    }
    for code in ("duplicate_live_task", "duplicate_persisted_task", "duplicate_reserved_task"):
        assert f"{code}:" in process_launcher_launch_isolated.DUPLICATE_LAUNCH_PREFIXES
    assert process_launcher_launch_isolated.duplicate_live_request_id("concurrency_limit") == ""


def _mutating_process(manager, victim: str):
    def poll() -> None:
        manager._live.pop(victim, None)  # another thread finishing a launch
        return None

    return SimpleNamespace(poll=poll)


def test_duplicate_check_iterates_a_snapshot_of_live(manager):
    manager._live["r1"] = SimpleNamespace(
        task_id=TASK_ID, request_id="r1", process=_mutating_process(manager, "r2")
    )
    manager._live["r2"] = SimpleNamespace(
        task_id=TASK_ID, request_id="r2", process=SimpleNamespace(poll=lambda: None)
    )

    with pytest.raises(process_launcher.LaunchRejected, match="duplicate_live_task:r1"):
        manager._assert_no_duplicate_task(TASK_ID)


def test_active_request_scan_iterates_a_snapshot_of_live(manager):
    manager._live["r1"] = SimpleNamespace(
        task_id=TASK_ID, request_id="r1", process=_mutating_process(manager, "r2")
    )
    manager._live["r2"] = SimpleNamespace(
        task_id=TASK_ID, request_id="r2", process=SimpleNamespace(poll=lambda: None)
    )

    assert "r1" in manager._active_request_ids()
