"""NF-2026-02710: a terminal reviewer never holds a provider launch slot.

A reviewer whose ``provider_spawn_committed`` row is judged live (live MCP owner
with progress, no provider pid) kept its opencode-go slot after the attempt
ended blocked, so the next reviewer retry was deferred with
``provider_launch_limit_reached:opencode-go:1``.  The slot count has one shared
place -- ``ProcessManager._active_request_ids`` -- and these tests drive it
through ``_provider_active_count`` and ``_provider_launch_refusal``.
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher  # noqa: E402

_MODEL = "opencode-go/grok-4.6"
_KEY = "opencode-go"
_LIMIT_REASON = "provider_launch_limit_reached:opencode-go:1"
_TASK = "REVIEW_TASK_NF02710"
_SPAWN_AT = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _isolated_launch_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        process_launcher.storage_retention,
        "schedule_repository_cleanup",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setenv(
        "AIWORKHUB_AUDIT_LOG_PATH",
        str(tmp_path / "isolated-runtime" / "process_logs" / "audit.jsonl"),
    )
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + ("5a" * 32))
    monkeypatch.setenv(process_launcher.PROVIDER_LAUNCH_LIMITS_ENV, "opencode-go=1")


@pytest.fixture
def manager(tmp_path: Path) -> process_launcher.ProcessManager:
    repo = tmp_path / "repo"
    repo.mkdir()
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=lambda _task_id: {"returncode": 1, "stdout": "", "stderr": "task_not_found"},
        collision_guard=lambda **_: {"returncode": 0, "stdout": "{}", "stderr": ""},
        adapter_builder=lambda **_: SimpleNamespace(
            argv=[sys.executable, "-c", "pass"], cwd=str(repo), launchable=True, reason=""
        ),
        popen_factory=lambda *_a, **_k: (_ for _ in ()).throw(OSError("never spawned")),
        isolation_enabled=False,
    )


def _spawn_row(request_id: str, *, task_id: str = _TASK, at: datetime = _SPAWN_AT) -> dict[str, Any]:
    """A committed spawn whose provider never attached; the MCP owner is alive."""
    return {
        "request_id": request_id,
        "task_id": task_id,
        "runner": "opencode_reviewer",
        "topic": "quality_review",
        "adapter_id": "opencode_cli",
        "model": _MODEL,
        "state": "provider_spawn_committed",
        "reservation_expires_at_epoch": time.time() + 600,
        "owner_pid": os.getpid(),
        "owner_pid_start_ticks": process_launcher._pid_start_ticks(os.getpid()),
        "preparation_heartbeat_epoch": time.time(),
        "timestamp": at.isoformat(),
    }


def _terminal_row(
    request_id: str,
    *,
    task_id: str = _TASK,
    state: str = "blocked",
    at: datetime = _SPAWN_AT + timedelta(seconds=30),
    **extra: Any,
) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "task_id": task_id,
        "runner": "opencode_reviewer",
        "topic": "quality_review",
        "adapter_id": "opencode_cli",
        "state": state,
        "blocked_reason": "reviewer_attempt_ended",
        "timestamp": at.isoformat(),
        **extra,
    }


def _seed_live_spawn(manager: process_launcher.ProcessManager, request_id: str, **kwargs: Any) -> None:
    spawn = _spawn_row(request_id, **kwargs)
    manager._append_event(spawn)
    # The premise of the report: this row alone is judged live.
    assert manager._reviewer_event_live(spawn) is True


def _assert_slot_free(manager: process_launcher.ProcessManager) -> None:
    assert manager._provider_active_count(_KEY) == 0
    assert manager._provider_launch_refusal(_MODEL) == ""


def _assert_slot_held(manager: process_launcher.ProcessManager) -> None:
    assert manager._provider_active_count(_KEY) == 1
    assert manager._provider_launch_refusal(_MODEL) == _LIMIT_REASON


def test_same_request_terminal_row_releases_the_slot(manager: process_launcher.ProcessManager) -> None:
    _seed_live_spawn(manager, "rev-1")
    _assert_slot_held(manager)
    manager._append_event(_terminal_row("rev-1"))
    _assert_slot_free(manager)


def test_terminal_row_under_another_request_id_releases_the_spawn_slot(
    manager: process_launcher.ProcessManager,
) -> None:
    # ``_blocked`` mints a fresh request id when none is passed, so the terminal
    # row of the attempt can sit beside, not over, the spawn row.
    _seed_live_spawn(manager, "rev-1")
    manager._append_event(_terminal_row("rev-1-terminal"))
    _assert_slot_free(manager)


def test_following_launch_on_the_same_provider_key_is_admitted(
    manager: process_launcher.ProcessManager,
) -> None:
    _seed_live_spawn(manager, "rev-1")
    manager._append_event(_terminal_row("rev-1-terminal"))
    manager._append_event({**_spawn_row("rev-2", at=_SPAWN_AT + timedelta(minutes=1))})
    # The retry itself now holds the one slot; the dead attempt does not.
    assert manager._provider_active_count(_KEY) == 1
    assert manager._provider_launch_refusal(_MODEL) == _LIMIT_REASON
    latest = manager._latest_by_request()
    assert manager._active_request_ids(latest) == {"rev-2"}


@pytest.mark.parametrize("state", ["blocked", "worker_failed", "launch_failed", "cancelled"])
def test_lingering_provider_of_a_terminal_request_is_not_counted(
    manager: process_launcher.ProcessManager, state: str
) -> None:
    manager._append_event({**_spawn_row("rev-1"), "provider_pid": os.getpid()})
    manager._append_event(_terminal_row("rev-1", state=state, model=_MODEL))
    manager._live["rev-1"] = SimpleNamespace(process=SimpleNamespace(poll=lambda: None))
    _assert_slot_free(manager)


def test_review_ready_reviewer_releases_the_slot(manager: process_launcher.ProcessManager) -> None:
    _seed_live_spawn(manager, "rev-1")
    manager._append_event(_terminal_row("rev-1-terminal", state="review_ready"))
    _assert_slot_free(manager)


def test_running_reviewer_is_still_counted(manager: process_launcher.ProcessManager) -> None:
    manager._append_event({
        **_terminal_row("rev-run", state="running"),
        "model": _MODEL,
        "pid": os.getpid(),
        "pid_start_ticks": process_launcher._pid_start_ticks(os.getpid()),
    })
    _assert_slot_held(manager)


def test_live_spawn_without_terminal_row_is_still_counted(
    manager: process_launcher.ProcessManager,
) -> None:
    _seed_live_spawn(manager, "rev-1")
    _assert_slot_held(manager)


def test_terminal_row_of_an_earlier_attempt_does_not_free_a_newer_spawn(
    manager: process_launcher.ProcessManager,
) -> None:
    manager._append_event(_terminal_row("rev-old-terminal", at=_SPAWN_AT - timedelta(minutes=10)))
    _seed_live_spawn(manager, "rev-new")
    _assert_slot_held(manager)


def test_terminal_row_of_another_task_does_not_free_the_slot(
    manager: process_launcher.ProcessManager,
) -> None:
    _seed_live_spawn(manager, "rev-1")
    manager._append_event(_terminal_row("other-terminal", task_id="OTHER_TASK"))
    _assert_slot_held(manager)


def test_unreadable_terminal_timestamp_fails_closed(manager: process_launcher.ProcessManager) -> None:
    _seed_live_spawn(manager, "rev-1")
    manager._append_event({**_terminal_row("rev-1-terminal"), "timestamp": "not-a-time"})
    _assert_slot_held(manager)


def test_spawn_row_without_a_topic_is_never_released_by_task_time(
    manager: process_launcher.ProcessManager,
) -> None:
    # A spawn row that does not say it is a reviewer must not be freed by a
    # reviewer terminal row of the same task_id (fail closed, not open).
    spawn = _spawn_row("rev-1")
    spawn.pop("topic")
    manager._append_event(spawn)
    manager._append_event(_terminal_row("rev-1-terminal"))
    assert "rev-1" in manager._active_request_ids(manager._latest_by_request())
