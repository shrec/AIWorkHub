"""NF-2026-02562: _heartbeat_live retries a transient PermissionError on open."""

from __future__ import annotations

import builtins
import json
import os
from datetime import datetime, timezone

import pytest

from aiworkhub import tool_guard_hook


@pytest.fixture()
def heartbeat(tmp_path):
    path = tmp_path / "heartbeat.json"
    now = datetime.now(timezone.utc)
    path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "poll_interval": 5.0,
                "updated_at": now.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    return path, now


@pytest.fixture()
def sleeps(monkeypatch):
    calls: list[float] = []
    monkeypatch.setattr(tool_guard_hook.time, "sleep", lambda seconds: calls.append(seconds))
    return calls


def _patch_open(monkeypatch, error_factory, failures):
    """Make the hook's ``open`` raise ``error_factory()`` ``failures`` times."""

    real_open = builtins.open
    state = {"calls": 0}

    def fake_open(*args, **kwargs):
        state["calls"] += 1
        if failures is None or state["calls"] <= failures:
            raise error_factory()
        return real_open(*args, **kwargs)

    monkeypatch.setattr(tool_guard_hook, "open", fake_open, raising=False)
    return state


def test_permission_error_once_then_live_heartbeat_is_live(monkeypatch, heartbeat, sleeps):
    path, now = heartbeat
    state = _patch_open(monkeypatch, lambda: PermissionError(13, "sharing violation"), 1)

    assert tool_guard_hook._heartbeat_live(path, now) is True
    assert state["calls"] == 2
    assert len(sleeps) == 1


def test_permission_error_always_returns_false_within_bound(monkeypatch, heartbeat, sleeps):
    path, now = heartbeat
    state = _patch_open(monkeypatch, lambda: PermissionError(13, "sharing violation"), None)

    assert tool_guard_hook._heartbeat_live(path, now) is False
    assert state["calls"] == tool_guard_hook._HEARTBEAT_OPEN_ATTEMPTS
    assert len(sleeps) == tool_guard_hook._HEARTBEAT_OPEN_ATTEMPTS - 1
    assert sum(sleeps) < 1.0


def test_file_not_found_is_immediate_false_without_sleep(monkeypatch, heartbeat, sleeps):
    path, now = heartbeat
    state = _patch_open(monkeypatch, lambda: FileNotFoundError(2, "missing"), None)

    assert tool_guard_hook._heartbeat_live(path, now) is False
    assert state["calls"] == 1
    assert sleeps == []


def test_other_oserror_is_immediate_false_without_sleep(monkeypatch, heartbeat, sleeps):
    path, now = heartbeat
    state = _patch_open(monkeypatch, lambda: OSError(5, "io error"), None)

    assert tool_guard_hook._heartbeat_live(path, now) is False
    assert state["calls"] == 1
    assert sleeps == []
