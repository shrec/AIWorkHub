"""NF-2026-02750: callback_wait shows a cleanly exited supervisor as awaiting finalization.

``derive_liveness_state`` still says ``lost`` (finalizer takeover depends on
it); only the callback_wait display entry is reworded.
"""
from __future__ import annotations

import pytest

from aiworkhub import core, manager_callback_wait, process_launcher


def _entry(monkeypatch: pytest.MonkeyPatch, liveness: dict) -> dict:
    row = {
        "request_id": "req-1",
        "task_id": "task-1",
        "state": "running",
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    monkeypatch.setattr(core, "_claude_session_process_rows", lambda *_a, **_k: [dict(row)])
    monkeypatch.setattr(
        process_launcher.ProcessManager,
        "_liveness_snapshot",
        staticmethod(lambda _latest: dict(liveness)),
    )
    snapshot = manager_callback_wait._claude_session_liveness_snapshot(
        {"session_id": "s-1"}, ["req-1"]
    )
    assert len(snapshot["requests"]) == 1
    return snapshot["requests"][0]


@pytest.mark.parametrize("exit_code", [0, 1])
def test_exited_supervisor_reports_awaiting_finalization(monkeypatch, exit_code):
    entry = _entry(
        monkeypatch,
        {"liveness_state": "lost", "supervisor_state": "exited", "exit_code": exit_code},
    )
    assert entry["liveness_state"] == "exited_awaiting_finalization"
    assert entry["exit_code"] == exit_code


def test_dead_pid_without_exited_record_stays_lost(monkeypatch):
    entry = _entry(
        monkeypatch,
        {"liveness_state": "lost", "supervisor_state": "running", "exit_code": None},
    )
    assert entry["liveness_state"] == "lost"
    assert "exit_code" not in entry


def test_bool_exit_code_stays_lost(monkeypatch):
    entry = _entry(
        monkeypatch,
        {"liveness_state": "lost", "supervisor_state": "exited", "exit_code": False},
    )
    assert entry["liveness_state"] == "lost"
    assert "exit_code" not in entry


def test_non_lost_state_is_unchanged(monkeypatch):
    entry = _entry(
        monkeypatch,
        {"liveness_state": "alive", "supervisor_state": "exited", "exit_code": 0},
    )
    assert entry["liveness_state"] == "alive"


def test_liveness_snapshot_exposes_supervisor_exit_fields(monkeypatch):
    status = {"state": "exited", "exit_code": 0, "finished_at_epoch": 123.5}
    monkeypatch.setattr(process_launcher, "read_supervisor_status", lambda _p: dict(status))
    state = sorted(process_launcher.ACTIVE_PROCESS_STATES)[0]
    snap = process_launcher.ProcessManager._liveness_snapshot(
        {"state": state, "supervisor_status_path": "status.json", "pid": 0}
    )
    assert snap["supervisor_state"] == "exited"
    assert snap["exit_code"] == 0
    assert snap["finished_at_epoch"] == 123.5
