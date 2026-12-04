"""NF-2026-01184: the launch reply never says 'running' for a dead child.

``launch_isolated`` hands its reply to ``probe_launch_early_exit`` after the
supervisor is spawned and its monitor thread (which runs the existing
finalizer) is started.  These tests drive that probe with real children and a
monitor stand-in that appends the finalizer's terminal event exactly like
``ProcessManager._monitor`` does, so the reply is shown to reuse the recorded
classification rather than invent one.
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_launcher_launch_isolated as launch_mod

_PROVIDER_403 = json.dumps({
    "type": "result",
    "subtype": "error",
    "is_error": True,
    "result": "API Error: 403 oauth_not_allowed_for_organization",
})


class _FakeManager:
    """The two ProcessManager surfaces the probe and the monitor touch."""

    def __init__(self, request_id: str) -> None:
        self.request_id = request_id
        self.events: list[dict[str, Any]] = [
            {"request_id": request_id, "state": "running"},
        ]
        self._lock = threading.Lock()

    def _append_event(self, event: dict[str, Any]) -> None:
        with self._lock:
            self.events.append(dict(event))

    def _request_events(self, request_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [e for e in self.events if e.get("request_id") == request_id]


def _finalizer_monitor(
    manager: _FakeManager,
    process: subprocess.Popen,
    stdout_path: Path,
    release: threading.Event | None = None,
) -> threading.Thread:
    """Monitor stand-in: wait for exit, then append one typed terminal event."""

    def run() -> None:
        code = process.wait()
        if release is not None:
            release.wait(30)
        text = stdout_path.read_text(encoding="utf-8", errors="replace")
        failure = (
            {"kind": "provider_auth_denied", "detail": "oauth_not_allowed_for_organization"}
            if "oauth_not_allowed_for_organization" in text
            else None
        )
        manager._append_event({
            "request_id": manager.request_id,
            "state": "failed" if code else "completed",
            "exit_code": code,
            "terminal_failure": failure,
        })

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _reply(pid: int) -> dict[str, Any]:
    return {"ok": True, "request_id": "r" * 32, "state": "running", "pid": pid}


def _spawn(code: str, stdout_path: Path) -> subprocess.Popen:
    with stdout_path.open("wb") as stdout:
        return subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=stdout,
            stderr=subprocess.DEVNULL,
            shell=False,
        )


def test_launch_isolated_routes_its_reply_through_the_probe() -> None:
    source = inspect.getsource(launch_mod.launch_isolated)
    assert "probe_launch_early_exit(self, request_id, process, thread, reply)" in source


def test_default_probe_window_is_three_seconds() -> None:
    # conftest disables the probe for every other launcher test, so read the
    # shipped default from the module source rather than the patched global.
    source = inspect.getsource(launch_mod)
    assert "\nLAUNCH_EARLY_EXIT_PROBE_SECONDS: float = 3.0\n" in source


def test_immediate_provider_error_exit_reports_the_finalized_terminal_state(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(launch_mod, "LAUNCH_EARLY_EXIT_PROBE_SECONDS", 10.0)
    stdout_path = tmp_path / "stdout.jsonl"
    code = f"import sys; sys.stdout.write({_PROVIDER_403!r} + '\\n'); sys.exit(1)"
    manager = _FakeManager("r" * 32)
    with _spawn(code, stdout_path) as process:
        monitor = _finalizer_monitor(manager, process, stdout_path)
        started = time.monotonic()
        reply = launch_mod.probe_launch_early_exit(
            manager, "r" * 32, process, monitor, _reply(process.pid)
        )
        elapsed = time.monotonic() - started

    assert reply["state"] != "running"
    assert reply["state"] == "failed"
    assert reply["exit_code"] == 1
    assert reply["pid"] == process.pid
    assert reply["terminal_event"]["terminal_failure"] == {
        "kind": "provider_auth_denied",
        "detail": "oauth_not_allowed_for_organization",
    }
    assert "agent_task_status" in reply["status_hint"]
    # The probe returned as soon as the finalizer finished, not at the window.
    assert elapsed < 10.0
    # The running event keeps its place; the finalizer's event follows it.
    assert [e["state"] for e in manager.events] == ["running", "failed"]


def test_exit_without_finished_finalization_reports_exited_with_a_pointer(
    monkeypatch, tmp_path
) -> None:
    window = 0.5
    monkeypatch.setattr(launch_mod, "LAUNCH_EARLY_EXIT_PROBE_SECONDS", window)
    stdout_path = tmp_path / "stdout.jsonl"
    code = f"import sys; sys.stdout.write({_PROVIDER_403!r} + '\\n'); sys.exit(1)"
    manager = _FakeManager("r" * 32)
    release = threading.Event()
    with _spawn(code, stdout_path) as process:
        monitor = _finalizer_monitor(manager, process, stdout_path, release)
        try:
            # The child has exited inside the window; only the finalizer is
            # held.  Wait for that exit first so a slow interpreter start-up on
            # a loaded host cannot outlast the short window and flake the test.
            assert process.wait(30) == 1
            started = time.monotonic()
            reply = launch_mod.probe_launch_early_exit(
                manager, "r" * 32, process, monitor, _reply(process.pid)
            )
            elapsed = time.monotonic() - started
        finally:
            release.set()
            monitor.join(30)

    assert reply["state"] == "exited"
    assert reply["exit_code"] == 1
    assert "terminal_event" not in reply
    assert "agent_task_status" in reply["status_hint"]
    assert elapsed < window + 2.0
    # The finalizer still records the terminal event after 'running', as today.
    assert [e["state"] for e in manager.events] == ["running", "failed"]


def test_long_running_child_stays_running_within_the_bounded_window(
    monkeypatch, tmp_path
) -> None:
    window = 0.5
    monkeypatch.setattr(launch_mod, "LAUNCH_EARLY_EXIT_PROBE_SECONDS", window)
    stdout_path = tmp_path / "stdout.jsonl"
    manager = _FakeManager("r" * 32)
    with _spawn("import time; time.sleep(60)", stdout_path) as process:
        monitor = _finalizer_monitor(manager, process, stdout_path)
        try:
            reply_in = _reply(process.pid)
            started = time.monotonic()
            reply = launch_mod.probe_launch_early_exit(
                manager, "r" * 32, process, monitor, reply_in
            )
            elapsed = time.monotonic() - started
            # The probe never kills the child.
            assert process.poll() is None
        finally:
            process.kill()
            monitor.join(30)

    assert reply == reply_in
    assert reply["state"] == "running"
    assert window * 0.8 <= elapsed < window + 2.0


class _Exploding:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"probe touched {name} with the window disabled")


@pytest.mark.parametrize("disabled", [0, 0.0, -1.0])
def test_zero_window_restores_the_immediate_running_reply(monkeypatch, disabled) -> None:
    monkeypatch.setattr(launch_mod, "LAUNCH_EARLY_EXIT_PROBE_SECONDS", disabled)
    reply_in = _reply(4242)
    started = time.monotonic()
    reply = launch_mod.probe_launch_early_exit(
        _Exploding(), "r" * 32, _Exploding(), _Exploding(), reply_in
    )
    assert reply is reply_in
    assert reply["state"] == "running"
    assert time.monotonic() - started < 0.5


def test_probe_failure_keeps_the_reply_and_names_the_cause(monkeypatch) -> None:
    monkeypatch.setattr(launch_mod, "LAUNCH_EARLY_EXIT_PROBE_SECONDS", 0.2)

    class _BrokenMonitor:
        def is_alive(self) -> bool:
            raise RuntimeError("monitor unavailable")

    reply_in = _reply(4242)
    reply = launch_mod.probe_launch_early_exit(
        _FakeManager("r" * 32), "r" * 32, _Exploding(), _BrokenMonitor(), reply_in
    )
    assert reply["state"] == "running"
    assert reply["early_exit_probe_error"].startswith("RuntimeError: monitor unavailable")


def test_an_observed_exit_survives_a_later_probe_error(monkeypatch) -> None:
    monkeypatch.setattr(launch_mod, "LAUNCH_EARLY_EXIT_PROBE_SECONDS", 0.2)

    class _Exited:
        def poll(self) -> int:
            return 1

    class _Finished:
        def is_alive(self) -> bool:
            return False

    class _BrokenLedger:
        def _request_events(self, request_id: str) -> list[dict[str, Any]]:
            raise OSError("ledger unreadable")

    reply = launch_mod.probe_launch_early_exit(
        _BrokenLedger(), "r" * 32, _Exited(), _Finished(), _reply(4242)
    )
    assert reply["state"] == "exited"
    assert reply["exit_code"] == 1
    assert reply["early_exit_probe_error"].startswith("OSError: ledger unreadable")
