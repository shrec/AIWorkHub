"""NF-2026-02484: worker supervisors survive a tree kill of the MCP server.

A VS Code window reload terminates the MCP server's whole process tree.  The
supervisor must not be part of that tree (Windows: started through a
trampoline that exits; POSIX: its own session), the launcher must keep
tracking the *real* supervisor by pid + start ticks, and a restarted server
must re-adopt a supervisor that is still running instead of finalizing it as
``supervisor_incomplete``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import platform_io  # noqa: E402
from aiworkhub import process_launcher  # noqa: E402
from aiworkhub import process_launcher_launch_isolated as launch_mod  # noqa: E402
from aiworkhub import process_launcher_supervisor_detach as detach  # noqa: E402

_IS_WINDOWS = os.name == "nt"
_DETACH_SCRIPT = Path(detach.__file__).resolve()
_MATCH = process_launcher.PidIdentityVerdict.MATCH
_MISMATCH = process_launcher.PidIdentityVerdict.MISMATCH
_PAYLOAD = b"prompt-bytes-for-the-supervisor"

_STUB_SOURCE = """\
import json, os, sys, time
data = sys.stdin.buffer.read()
with open(sys.argv[1] + ".tmp", "w", encoding="utf-8") as fh:
    fh.write(json.dumps({"pid": os.getpid(), "stdin_bytes": len(data)}))
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(120)
"""

# A stand-in for the MCP server: it spawns the supervisor through the real
# launcher spawn path, reports the supervisor identity, then idles.
_FAKE_SERVER_SOURCE = """\
import json, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from aiworkhub import process_launcher
from aiworkhub.platform_io import process_group_launch_kwargs
from aiworkhub.process_launcher_launch_isolated import spawn_with_stdin_payload
proc = spawn_with_stdin_payload(
    subprocess.Popen,
    json.loads(sys.argv[2]),
    stdin_payload=PAYLOAD,
    detach_status_path=sys.argv[3],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    shell=False,
    **process_group_launch_kwargs(),
)
ticks = getattr(proc, "pid_start_ticks", None)
if type(ticks) is not int:
    ticks = process_launcher._pid_start_ticks(proc.pid)
print(json.dumps({"pid": proc.pid, "ticks": ticks, "handle": type(proc).__name__}), flush=True)
time.sleep(120)
""".replace("PAYLOAD", repr(_PAYLOAD))


def _verdict(pid: int, ticks: Any) -> Any:
    return process_launcher._pid_identity_evidence(pid, ticks).verdict


def _wait_for(predicate: Any, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    pytest.fail(f"timed out after {timeout}s waiting for {what}")


def _kill_by_pid(pid: int, ticks: Any) -> None:
    """Terminate exactly this process (never a group) and wait until it is gone."""
    if _verdict(pid, ticks) is _MATCH:
        try:
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except OSError:
            pass
    _wait_for(lambda: _verdict(pid, ticks) is _MISMATCH, 30.0, f"pid {pid} to exit")


def _stub_script(tmp_path: Path) -> Path:
    script = tmp_path / "stub_supervisor.py"
    if not script.exists():
        script.write_text(_STUB_SOURCE, encoding="utf-8")
    return script


def _read_pid_file(path: Path) -> dict[str, Any]:
    _wait_for(path.exists, 30.0, f"{path.name} to be written")
    return json.loads(path.read_text(encoding="utf-8"))


def _run_trampoline(tmp_path: Path, name: str, payload: bytes) -> tuple[dict[str, Any], Path]:
    """Start a stub through the real trampoline; this test holds no handle on it."""
    pid_file = tmp_path / f"{name}.pid.json"
    argv = [
        sys.executable, str(_DETACH_SCRIPT), "--creationflags", "0", "--stdin", "pipe",
        "--", sys.executable, str(_stub_script(tmp_path)), str(pid_file),
    ]
    done = subprocess.run(argv, input=payload, capture_output=True, timeout=120)
    assert done.returncode == 0, (done.stdout, done.stderr)
    reply = json.loads(done.stdout.decode("utf-8").strip().splitlines()[-1])
    return reply, pid_file


def _detached_stub(tmp_path: Path, name: str = "stub") -> tuple[int, int]:
    reply, _pid_file = _run_trampoline(tmp_path, name, b"")
    return reply["pid"], reply["start_ticks"]


def _spawn_fake_server(tmp_path: Path, **popen_kwargs: Any) -> tuple[subprocess.Popen[bytes], dict[str, Any], Path]:
    server_script = tmp_path / "fake_mcp_server.py"
    server_script.write_text(_FAKE_SERVER_SOURCE, encoding="utf-8")
    pid_file = tmp_path / "supervisor.pid.json"
    stub_argv = [sys.executable, str(_stub_script(tmp_path)), str(pid_file)]
    stderr_log = (tmp_path / "fake_server.stderr").open("wb")
    server = subprocess.Popen(
        [sys.executable, str(server_script), str(_SRC), json.dumps(stub_argv),
         str(tmp_path / "supervisor.status.json")],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=stderr_log,
        **popen_kwargs,
    )
    stderr_log.close()
    lines: list[bytes] = []
    reader = threading.Thread(target=lambda: lines.append(server.stdout.readline()), daemon=True)
    reader.start()
    reader.join(timeout=120)
    if not lines or not lines[0].strip():
        server.kill()
        pytest.fail(
            "fake server reported no supervisor: "
            + (tmp_path / "fake_server.stderr").read_text(encoding="utf-8", errors="replace")
        )
    return server, json.loads(lines[0]), pid_file


@pytest.mark.skipif(not _IS_WINDOWS, reason="Windows tree kill (taskkill /T)")
def test_windows_tree_kill_of_the_server_spares_the_detached_supervisor(tmp_path: Path) -> None:
    server, reported, pid_file = _spawn_fake_server(tmp_path)
    pid, ticks = reported["pid"], reported["ticks"]
    try:
        assert reported["handle"] == "DetachedSupervisor"
        # The stub's own pid is not compared: a Windows venv python.exe is a
        # redirector whose interpreter runs as its child.
        assert _read_pid_file(pid_file)["stdin_bytes"] == len(_PAYLOAD)
        assert _verdict(pid, ticks) is _MATCH

        killed = subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(server.pid)],
            capture_output=True, check=False, timeout=60,
        )
        if killed.returncode != 0:
            # A sandbox that denies taskkill its RPC (an AppContainer answers
            # "user name or password is incorrect") gets the same PID-ancestry
            # tree kill natively: root and every descendant, descendants first.
            assert platform_io.terminate_process_tree(server.pid, timeout=10.0), killed.stderr
        server.wait(timeout=30)
        time.sleep(1.0)

        assert _verdict(pid, ticks) is _MATCH, "tree kill of the server reached the supervisor"
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(timeout=30)
        _kill_by_pid(pid, ticks)
    assert _verdict(pid, ticks) is _MISMATCH


@pytest.mark.skipif(_IS_WINDOWS, reason="POSIX process-group kill")
def test_posix_group_kill_of_the_server_spares_the_supervisor(tmp_path: Path) -> None:
    server, reported, pid_file = _spawn_fake_server(tmp_path, start_new_session=True)
    pid, ticks = reported["pid"], reported["ticks"]
    try:
        assert _read_pid_file(pid_file)["stdin_bytes"] == len(_PAYLOAD)
        assert os.getpgid(pid) != os.getpgid(server.pid)

        os.killpg(server.pid, signal.SIGKILL)
        server.wait(timeout=30)
        time.sleep(0.5)

        assert _verdict(pid, ticks) is _MATCH, "group kill of the server reached the supervisor"
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(timeout=30)
        _kill_by_pid(pid, ticks)


def test_trampoline_hands_the_payload_over_and_reports_the_real_pid(tmp_path: Path) -> None:
    payload = b"hello-supervisor"
    reply, pid_file = _run_trampoline(tmp_path, "handoff", payload)
    pid, ticks = reply["pid"], reply["start_ticks"]
    try:
        assert reply["delivered_bytes"] == len(payload)
        # Delivery, not the stub's own pid: a Windows venv python.exe runs the
        # interpreter as a child of the pid the trampoline reports.
        assert _read_pid_file(pid_file)["stdin_bytes"] == len(payload)
        assert _verdict(pid, ticks) is _MATCH
    finally:
        _kill_by_pid(pid, ticks)


class _Stdin:
    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _FakeTrampoline:
    def __init__(self, reply: dict[str, Any], returncode: int = 0) -> None:
        self.pid = 4242
        self.stdin = _Stdin()
        self.returncode = returncode
        self._stdout = (json.dumps(reply) + "\n").encode("utf-8")

    def communicate(self, timeout: float | None = None) -> tuple[bytes, None]:
        return self._stdout, None


class _FakePopen:
    def __init__(self, trampoline: _FakeTrampoline) -> None:
        self.trampoline = trampoline
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> _FakeTrampoline:
        self.calls.append((list(argv), kwargs))
        return self.trampoline


def test_handle_tracks_the_real_supervisor_and_reports_exit_via_status_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launch_mod, "_is_windows_host", lambda: False)
    pid, ticks = _detached_stub(tmp_path)
    try:
        status_path = tmp_path / "supervisor.status.json"
        status_path.write_text(json.dumps({"state": "running"}), encoding="utf-8")
        trampoline = _FakeTrampoline(
            {"pid": pid, "start_ticks": ticks, "delivered_bytes": len(b"prompt")}
        )
        assert trampoline.pid != pid
        popen = _FakePopen(trampoline)

        handle = detach.spawn_detached_supervisor(
            popen, ["sup", "--spec", "s.json"], stdin_payload=b"prompt",
            status_path=status_path, cwd="x", creationflags=0x200,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

        assert isinstance(handle, detach.DetachedSupervisor)
        assert (handle.pid, handle.pid_start_ticks) == (pid, ticks)
        assert len(popen.calls) == 1
        argv, kwargs = popen.calls[0]
        assert argv[0] == sys.executable
        assert Path(argv[1]) == _DETACH_SCRIPT
        assert argv[2:] == ["--creationflags", "512", "--stdin", "pipe", "--", "sup", "--spec", "s.json"]
        assert kwargs["stdout"] is subprocess.PIPE
        assert kwargs["stdin"] is subprocess.PIPE
        assert kwargs["cwd"] == "x"
        assert trampoline.stdin.written == [b"prompt"] and trampoline.stdin.closed

        assert handle.poll() is None
        with pytest.raises(subprocess.TimeoutExpired):
            handle.wait(timeout=0.3)

        status_path.write_text(json.dumps({"state": "exited", "exit_code": 7}), encoding="utf-8")
        _kill_by_pid(pid, ticks)
        assert handle.wait(timeout=30) == 7
        assert handle.returncode == 7
        assert handle.poll() == 7
    finally:
        _kill_by_pid(pid, ticks)


def test_unrecorded_supervisor_exit_is_never_success(tmp_path: Path) -> None:
    assert detach.supervisor_exit_code(tmp_path / "missing.json") == detach.UNKNOWN_EXIT_RETURNCODE
    running = tmp_path / "running.json"
    running.write_text(json.dumps({"state": "running", "exit_code": 0}), encoding="utf-8")
    assert detach.supervisor_exit_code(running) == detach.UNKNOWN_EXIT_RETURNCODE
    assert detach.UNKNOWN_EXIT_RETURNCODE != 0


def test_trampoline_refusals_reject_the_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launch_mod, "_is_windows_host", lambda: False)
    status_path = tmp_path / "supervisor.status.json"
    failing = _FakePopen(_FakeTrampoline({"error": "supervisor_spawn_failed:OSError"}, returncode=3))
    with pytest.raises(process_launcher.LaunchRejected, match="supervisor_detach_failed:supervisor_spawn_failed"):
        detach.spawn_detached_supervisor(failing, ["sup"], stdin_payload=None, status_path=status_path)
    garbage = _FakeTrampoline({"pid": "x"})
    with pytest.raises(process_launcher.LaunchRejected, match="supervisor_detach_failed"):
        detach.spawn_detached_supervisor(_FakePopen(garbage), ["sup"], stdin_payload=None, status_path=status_path)

    pid, ticks = _detached_stub(tmp_path)
    terminated: list[int] = []
    monkeypatch.setattr(
        process_launcher, "_terminate_process_group", lambda p, **_k: terminated.append(p)
    )
    try:
        short = _FakeTrampoline({"pid": pid, "start_ticks": ticks, "delivered_bytes": 1})
        with pytest.raises(process_launcher.LaunchRejected, match="worker_prompt_not_delivered"):
            detach.spawn_detached_supervisor(
                _FakePopen(short), ["sup"], stdin_payload=b"prompt", status_path=status_path
            )
        assert terminated == [pid]
    finally:
        _kill_by_pid(pid, ticks)


def test_only_a_real_popen_on_windows_takes_the_trampoline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launch_mod, "_is_windows_host", lambda: True)
    assert detach.detaches(subprocess.Popen) is True
    # The production launcher spawns through ``ProcessManager._popen``: it must
    # be exactly what the gate recognises, or Windows launches never detach.
    assert detach.detaches(_manager(tmp_path)._popen) is True
    double = _FakePopen(_FakeTrampoline({}))
    assert detach.detaches(double) is False
    # An injected double keeps the direct spawn it was written against.
    proc = launch_mod.spawn_with_stdin_payload(
        double, ["sup"], stdin_payload=None, detach_status_path="status.json"
    )
    assert proc is double.trampoline
    assert [argv for argv, _kwargs in double.calls] == [["sup"]]
    monkeypatch.setattr(launch_mod, "_is_windows_host", lambda: False)
    assert detach.detaches(subprocess.Popen) is False


def _show(_task_id: str) -> dict[str, Any]:
    card = {
        "task_id": "TASK_B1", "runner": "claude_worker_b1", "topic": "task_mcp",
        "status": "processing", "worker_status": "unclaimed", "claimed_by": "",
        "allowed_writes": ["out/result.json"], "priority": "high",
    }
    return {"returncode": 0, "stdout": json.dumps(card), "stderr": ""}


def _manager(tmp_path: Path) -> process_launcher.ProcessManager:
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "processes").mkdir()
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show,
        isolation_enabled=False,
    )


def _stage_running(manager: process_launcher.ProcessManager, tmp_path: Path, *, pid: int, ticks: Any) -> str:
    request_id = "a" * 32
    status_path = manager.process_dir / f"{request_id}.supervisor.json"
    metadata_path = manager.process_dir / f"{request_id}.request.json"
    stdout_path = tmp_path / f"{request_id}.stdout.log"
    stderr_path = tmp_path / f"{request_id}.stderr.log"
    status_path.write_text(
        json.dumps({"state": "running", "heartbeat_at_epoch": time.time()}), encoding="utf-8"
    )
    metadata_path.write_text(json.dumps({
        "request_id": request_id, "task_id": "TASK_B1", "adapter_id": "claude_cli",
        "supervisor_status_path": str(status_path),
        "cancel_path": str(tmp_path / f"{request_id}.cancel.json"),
        "claim_epoch": 3,
    }), encoding="utf-8")
    manager._append_event({
        "request_id": request_id, "task_id": "TASK_B1", "runner": "claude_worker_b1",
        "topic": "task_mcp", "adapter_id": "claude_cli", "model": "claude_cli",
        "state": "running", "pid": pid, "pid_start_ticks": ticks,
        "started_at": "2026-12-05T00:00:00+00:00", "timeout_seconds": 3600,
        "metadata_path": str(metadata_path), "supervisor_status_path": str(status_path),
        "stdout_path": str(stdout_path), "stderr_path": str(stderr_path),
    })
    return request_id


def _record_finalizations(
    manager: process_launcher.ProcessManager, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, bool]]:
    calls: list[tuple[str, bool]] = []

    def _record(request_id: str, *_args: Any, **kwargs: Any) -> None:
        calls.append((request_id, bool(kwargs.get("lock_blocking", True))))
        return None

    monkeypatch.setattr(manager, "_finalize_after_process_exit", _record)
    return calls


def _adopt(manager: process_launcher.ProcessManager, request_id: str) -> Any:
    assert manager._reconcile_persisted_requests()["watched"] == 1
    _wait_for(lambda: request_id in manager._live, 15.0, "re-adoption into _live")
    return manager._live[request_id]


def test_restarted_manager_readopts_a_live_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid, ticks = _detached_stub(tmp_path)
    try:
        manager = _manager(tmp_path)
        request_id = _stage_running(manager, tmp_path, pid=pid, ticks=ticks)
        finalized = _record_finalizations(manager, monkeypatch)

        live = _adopt(manager, request_id)

        assert isinstance(live.process, detach.DetachedSupervisor)
        assert (live.process.pid, live.pid_start_ticks) == (pid, ticks)
        assert live.isolated and live.task_id == "TASK_B1" and live.claim_epoch == 3
        assert live.process.poll() is None
        # Only the non-blocking escalation probe ran; nothing was finalized.
        assert finalized == [(request_id, False)]
        assert manager._request_events(request_id)[-1]["state"] == "running"

        _kill_by_pid(pid, ticks)
        _wait_for(lambda: (request_id, True) in finalized, 15.0, "normal finalization on exit")
        _wait_for(lambda: request_id not in manager._live, 15.0, "the adopted entry to be dropped")
    finally:
        _kill_by_pid(pid, ticks)


@pytest.mark.parametrize("case", ["dead", "start_ticks_mismatch"])
def test_dead_or_reused_supervisor_is_still_finalized_not_adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    pid, ticks = _detached_stub(tmp_path)
    try:
        if case == "dead":
            _kill_by_pid(pid, ticks)
            staged_ticks = ticks
        else:
            staged_ticks = ticks + 1
        manager = _manager(tmp_path)
        request_id = _stage_running(manager, tmp_path, pid=pid, ticks=staged_ticks)
        finalized = _record_finalizations(manager, monkeypatch)

        assert manager._reconcile_persisted_requests()["watched"] == 0

        assert finalized == [(request_id, True)]
        assert request_id not in manager._live
        assert request_id not in manager._watching
    finally:
        _kill_by_pid(pid, ticks)


def test_cancel_still_terminates_an_adopted_detached_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid, ticks = _detached_stub(tmp_path)
    try:
        manager = _manager(tmp_path)
        request_id = _stage_running(manager, tmp_path, pid=pid, ticks=ticks)
        _record_finalizations(manager, monkeypatch)
        _adopt(manager, request_id)

        reply = manager.cancel(request_id, reason="owner_cancelled")

        assert reply.get("ok") is True, reply
        _wait_for(lambda: _verdict(pid, ticks) is _MISMATCH, 30.0, "the cancelled supervisor to exit")
        _wait_for(lambda: request_id not in manager._live, 15.0, "the adopted entry to be dropped")
    finally:
        _kill_by_pid(pid, ticks)


# NF-2026-03202: a supervisor that exited while a handle to it is still open.
# Windows keeps the process object alive for as long as any handle exists, and
# a POSIX child nobody reaped is a zombie; both used to read as running forever.


def _held_child() -> tuple[subprocess.Popen[bytes], int]:
    """A real child; the returned ``Popen`` is the held handle (never reaped early)."""
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ticks = process_launcher._pid_start_ticks(child.pid)
    assert type(ticks) is int
    return child, ticks


def _release_child(child: subprocess.Popen[bytes]) -> None:
    child.kill()
    child.wait(timeout=30)


def test_poll_returns_the_recorded_exit_code_while_a_handle_to_the_exited_supervisor_is_open(
    tmp_path: Path,
) -> None:
    child, ticks = _held_child()
    try:
        status_path = tmp_path / "held.supervisor.json"
        status_path.write_text(json.dumps({"state": "exited", "exit_code": 7}), encoding="utf-8")
        supervisor = detach.DetachedSupervisor(child.pid, ticks, status_path, ["sup"])
        assert supervisor.poll() is None
        assert supervisor.returncode is None

        child.kill()  # exited; `child` still holds the handle / has not been reaped
        _wait_for(lambda: supervisor.poll() is not None, 30.0, "the exited supervisor to be seen")

        assert supervisor.poll() == 7
        assert supervisor.returncode == 7
    finally:
        _release_child(child)


def test_process_manager_counts_an_exited_supervisor_with_a_held_handle_as_gone(
    tmp_path: Path,
) -> None:
    child, ticks = _held_child()
    try:
        manager = _manager(tmp_path)
        status_path = tmp_path / "held.supervisor.json"
        status_path.write_text(json.dumps({"state": "exited", "exit_code": 0}), encoding="utf-8")
        request_id = "b" * 32
        manager._live[request_id] = process_launcher._LiveProcess(
            request_id=request_id,
            task_id="TASK_B1",
            runner="claude_worker_b1",
            topic="task_mcp",
            adapter_id="claude_cli",
            model=None,
            process=detach.DetachedSupervisor(child.pid, ticks, status_path, ["sup"]),
            stdout_path=tmp_path / "held.stdout.log",
            stderr_path=tmp_path / "held.stderr.log",
            started_at="2026-12-26T00:00:00+00:00",
            timeout_seconds=3600,
            isolated=True,
            supervisor_status_path=status_path,
            pid_start_ticks=ticks,
        )
        assert request_id in manager._active_request_ids(latest={})
        assert request_id in manager._live

        child.kill()
        _wait_for(
            lambda: request_id not in manager._active_request_ids(latest={}),
            30.0,
            "the exited supervisor to stop counting as active",
        )

        assert request_id not in manager._live
    finally:
        _release_child(child)


def test_a_process_that_exits_between_two_polls_leaves_the_live_table(tmp_path: Path) -> None:
    """The exit is seen by one poll, so the table never keeps a request it stopped counting."""

    class ExitsAfterFirstPoll:
        polls = 0

        def poll(self) -> int | None:
            self.polls += 1
            return None if self.polls == 1 else 0

    manager = _manager(tmp_path)
    manager._live["c" * 32] = SimpleNamespace(process=ExitsAfterFirstPoll())

    for _ in range(2):
        assert manager._active_request_ids(latest={}) == set(manager._live)
    assert not manager._live
