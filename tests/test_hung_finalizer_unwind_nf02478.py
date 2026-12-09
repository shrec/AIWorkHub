"""NF-2026-02478: a finalizer fenced as validation_hung unwinds cooperatively.

Field case (generation 0.13.30): ``end_if_finalizer_dead`` recorded
``validation_failed:validation_hung`` but the finalizer thread -- inside the MCP
server, whose pid must never be killed -- kept waiting on its validation child,
holding the request lock and its dispatch ``_IN_FLIGHT`` entry, so every retry
answered ``already_in_flight=true`` until a window reload.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    finalize_retry_dispatch as frd,
    process_launcher,
    validation_stall,
    worker_workspace,
)
from aiworkhub.worker_workspace import MAX_VALIDATION_SECONDS  # noqa: E402
from conftest import wall_clock_scale  # noqa: E402

SUPERVISOR = (4201, 21)
CHILD = (4202, 22)
# The finalizer is THIS process -- exactly like the MCP server in the field.
FINALIZER = (os.getpid(), 23)
RID, TID, RUNNER = "5d0c2e7a9b1f4c66a8e3d2b1c0f9e8d7", "hung-finalizer-unwind", "claude_a"
HUNG_COMMAND = [sys.executable, "-c", "import time; time.sleep(600)"]
# NF-2026-02548: real time IS the property here -- a fenced finalizer unwinds
# within a deadline -- so the idle-serial 20 s bound is scaled for host load
# instead of charging that load to the test: wall_clock_scale() is exactly 1.0
# serially and grows with xdist workers per core (or AIWORKHUB_TEST_TIME_SCALE).
# Every use below is such a deadline, _wait_for's default timeout included;
# the tests that rely on it carry @pytest.mark.wall_clock_bound.
UNWIND_SECONDS = 20.0 * wall_clock_scale()
EPOCH = 7  # the finalizer claim epoch of the attempt under test


def _hung_command(pid_file: Path) -> list[str]:
    """The blocking validation command; it records its own pid for the test."""
    code = (
        "import os, time\n"
        f"with open({str(pid_file)!r}, 'w') as handle:\n"
        "    handle.write(str(os.getpid()))\n"
        "time.sleep(600)\n"
    )
    return [sys.executable, "-c", code]


def _read_pid(pid_file: Path) -> int | None:
    try:
        text = pid_file.read_text(encoding="ascii").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def _manager(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "process_log.jsonl",
        process_dir=tmp_path / "proc",
        isolation_enabled=False,
    )


def _seed(mgr, tmp_path: Path) -> None:
    status_path = tmp_path / "supervisor_status.json"
    process_launcher.write_json_0600(status_path, {
        "state": "exited",
        "exit_code": 0,
        "child_pid": CHILD[0],
        "child_pid_start_ticks": CHILD[1],
        "heartbeat_at_epoch": time.time() - 2000,
        process_launcher.FINALIZER_STATUS_SECTION: {
            "pid": FINALIZER[0],
            "pid_start_ticks": FINALIZER[1],
            "heartbeat_at_epoch": time.time(),  # fresh: the hung thread still beats
            "phase": process_launcher.FINALIZER_VALIDATING_PHASE,
            "total": 2,
            "elapsed_seconds": 10.0,
        },
    })
    mgr._append_event({
        "request_id": RID,
        "task_id": TID,
        "runner": RUNNER,
        "topic": "finalization",
        "state": "running",
        "pid": SUPERVISOR[0],
        "pid_start_ticks": SUPERVISOR[1],
        "supervisor_status_path": str(status_path),
    })
    mgr._append_event({
        "request_id": RID, "task_id": TID, "runner": RUNNER, "state": "finalizing",
        "finalizer_claim_epoch": EPOCH,  # the attempt identity the verdict judges
    })


_STILL_ACTIVE = 259


def _windows_process_gone(pid: int) -> bool:
    """Exited, not merely unopenable: a still-referenced Popen keeps the handle valid."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return True
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False  # unknown is never "gone"
        return code.value != _STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def _process_gone(pid: int) -> bool:
    io = validation_stall.platform_io
    if io.is_windows():
        return _windows_process_gone(pid)
    if io.is_linux():
        return validation_stall._creation_stamp(pid) is None
    try:
        os.kill(pid, 0)  # POSIX probe only: signal 0 delivers nothing
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _wait_for(predicate, timeout: float = UNWIND_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def _run_validation(argv, cwd: Path, *, timeout: int = 600):
    """The exact call ``run_validations`` makes for a plain-backend command."""
    return worker_workspace._run_validation_command(
        list(argv),
        cwd=str(cwd),
        env=dict(os.environ),
        text=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
        shell=False,
        pass_fds=(),
    )


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    yield
    # Never leak a sleeping child or an entry into another test.
    with frd._GUARD:
        for retry in frd._IN_FLIGHT.values():
            retry.fence_reason = retry.fence_reason or "test_teardown"
            retry.cancel.set()
    _wait_for(lambda: not frd._IN_FLIGHT, 10.0)
    with frd._GUARD:
        frd._IN_FLIGHT.clear()


@pytest.fixture()
def terminal_calls(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake(repo, task_id, runner, substatus, *, evidence=None, request_id=""):
        calls.append((substatus, dict(evidence or {})))
        return {"ok": True, "callback_enqueued": True}

    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_failure", fake)
    return calls


@pytest.mark.wall_clock_bound
def test_hung_finalizer_is_cancelled_unwinds_and_a_fresh_retry_starts(
    tmp_path, monkeypatch, terminal_calls
):
    mgr = _manager(tmp_path)
    _seed(mgr, tmp_path)
    monkeypatch.setattr(
        process_launcher, "_pid_matches", lambda pid, ticks: (pid, ticks) == FINALIZER
    )
    # Shortened deadline: the validating phase (10 s old) is already past it.
    monkeypatch.setattr(
        frd, "VALIDATION_DEADLINE_GRACE_SECONDS", -(2 * MAX_VALIDATION_SECONDS + 60.0)
    )
    unwind_gate = threading.Event()
    seen: dict = {}

    pid_file = tmp_path / "child.pid"

    def hung_finalize(request_id, supervisor_returncode=None, **_kwargs):
        with mgr._request_lock(request_id):
            seen["thread"] = threading.current_thread()
            frd.mark_admitted(request_id, EPOCH)
            try:
                _run_validation(_hung_command(pid_file), tmp_path)
            except frd.FinalizationCancelled as exc:
                seen["cancelled"] = (time.monotonic(), exc.reason)
                unwind_gate.wait(UNWIND_SECONDS)  # still unwinding, lock still held
                raise
        raise AssertionError("the hung validation command must never complete")

    monkeypatch.setattr(mgr, "_finalize_isolated_request", hung_finalize)

    first = frd.dispatch(RID, TID, lambda: frd.settle_admitted(mgr, RID, TID))
    assert first["state"] == "finalizing" and first["already_in_flight"] is False
    with frd._GUARD:
        retry = frd._IN_FLIGHT[RID]
    assert retry.claim_epoch == EPOCH
    assert _wait_for(lambda: _read_pid(pid_file) is not None)
    child_pid = _read_pid(pid_file)
    assert child_pid is not None and child_pid != os.getpid()
    assert not _process_gone(child_pid)

    # The live-but-hung finalizer is fenced as validation_hung.
    fenced_at = time.monotonic()
    ended = frd.end_if_finalizer_dead(mgr, RID)
    assert ended is not None and ended["state"] == "finalize_failed"
    assert ended["finalization_end_reason"] == frd.VALIDATION_HUNG_REASON
    ledger_rows = len(mgr._request_events(RID))

    # Within seconds the validation child -- and only it -- is terminated.
    assert _wait_for(lambda: "cancelled" in seen)
    cancelled_at, reason = seen["cancelled"]
    assert reason == frd.VALIDATION_HUNG_REASON
    assert cancelled_at - fenced_at < UNWIND_SECONDS
    assert _process_gone(child_pid)
    assert not _process_gone(os.getpid())  # the finalizer pid (MCP server) lives on

    # While the fenced thread unwinds, a retry is told so -- not a bare in-flight.
    must_not_run = lambda: pytest.fail("a duplicate must never start")  # noqa: E731
    cancelling = frd.dispatch(RID, TID, must_not_run)
    assert cancelling["already_in_flight"] is True
    assert cancelling["state"] == "cancelling"
    assert cancelling["cancelling"] is True
    assert cancelling["finalization_end_reason"] == frd.VALIDATION_HUNG_REASON
    assert cancelling["ok"] is False

    unwind_gate.set()
    seen["thread"].join(UNWIND_SECONDS)
    assert not seen["thread"].is_alive()
    assert retry.done.is_set()
    assert not frd.in_flight(RID)
    with mgr._request_lock(RID, blocking=False):  # the request lock is free
        pass
    assert retry.result is not None and retry.result["finalization_cancelled"] is True

    # The recorded terminal outcome stays validation_hung: nothing was appended.
    assert len(mgr._request_events(RID)) == ledger_rows
    latest = mgr._latest_by_request()[RID]
    assert latest["state"] == "finalize_failed"
    assert latest["finalization_end_reason"] == frd.VALIDATION_HUNG_REASON
    assert [call[0] for call in terminal_calls] == ["finalize_failed"]
    assert terminal_calls[0][1]["error"] == frd.VALIDATION_HUNG_REASON

    # A retry after the unwind starts a fresh finalization.
    fresh = frd.dispatch(RID, TID, lambda: {
        "ok": True, "request_id": RID, "task_id": TID, "state": "review_ready",
    })
    assert fresh.get("already_in_flight") is not True
    assert fresh == {"ok": True, "request_id": RID, "task_id": TID, "state": "review_ready"}


def test_cancel_with_nothing_in_flight_is_a_no_op():
    assert frd.cancel_in_flight(RID, frd.VALIDATION_HUNG_REASON, claim_epoch=EPOCH) is False
    assert frd.current_cancel_event() is None
    frd.raise_if_cancelled()  # no dispatched retry on this thread: nothing to raise


def test_validation_outside_a_dispatched_finalization_runs_unchanged(tmp_path):
    result = _run_validation([sys.executable, "-c", "print('plain')"], tmp_path, timeout=120)
    assert result.returncode == 0
    assert result.stdout.strip() == "plain"


def test_cancellable_validation_completes_normally_when_never_cancelled(tmp_path):
    def body():
        result = _run_validation(
            [sys.executable, "-c", "import sys; print('ok'); sys.exit(3)"], tmp_path, timeout=120
        )
        return {"ok": True, "returncode": result.returncode, "stdout": result.stdout}

    outcome = frd.dispatch(RID, TID, body)
    assert outcome == {"ok": True, "returncode": 3, "stdout": "ok\n"}
    assert not frd.in_flight(RID)


@pytest.mark.wall_clock_bound
def test_cancellable_validation_keeps_the_wall_deadline(tmp_path):
    def body():
        try:
            _run_validation(HUNG_COMMAND, tmp_path, timeout=1)
        except subprocess.TimeoutExpired as exc:
            return {"ok": True, "timed_out": True, "stalled": isinstance(
                exc, validation_stall.ValidationStalled)}
        return {"ok": False}

    started = time.monotonic()
    outcome = frd.dispatch(RID, TID, body)
    if outcome.get("deferred"):  # settled past the grace window: wait for it
        assert _wait_for(lambda: not frd.in_flight(RID))
    else:
        assert outcome == {"ok": True, "timed_out": True, "stalled": False}
    assert time.monotonic() - started < UNWIND_SECONDS


@pytest.mark.wall_clock_bound
def test_appcontainer_watchdog_fires_on_a_fenced_cancel():
    """The AppContainer backend's watchdog fires on cancel, so its job is terminated."""
    assert type(worker_workspace._validation_watchdog()) is validation_stall.StallWatchdog
    gate = threading.Event()
    seen: dict = {}

    def body():
        watchdog = worker_workspace._validation_watchdog()
        seen["before"] = watchdog.check()
        seen["poll"] = watchdog.poll_seconds
        frd.mark_admitted(RID, EPOCH)
        gate.wait(UNWIND_SECONDS)
        seen["after"] = watchdog.check()
        return {"ok": True}

    frd.dispatch(RID, TID, body)
    assert frd.cancel_in_flight(RID, frd.VALIDATION_HUNG_REASON, claim_epoch=EPOCH) is True
    gate.set()
    assert _wait_for(lambda: not frd.in_flight(RID))
    assert seen["before"] is False
    assert seen["poll"] <= validation_stall.CANCEL_POLL_SECONDS
    assert seen["after"] is True


def test_cancel_binds_to_the_attempt_the_verdict_judged():
    """A verdict on one attempt never cancels a different (later) dispatch."""
    reason = frd.VALIDATION_HUNG_REASON
    pending = frd._Retry(RID, TID)  # dispatched, not yet admitted: no epoch
    with frd._GUARD:
        frd._IN_FLIGHT[RID] = pending
    assert frd.cancel_in_flight(RID, reason, claim_epoch=EPOCH) is False
    assert not pending.cancel.is_set()

    newer = frd._Retry(RID, TID)
    newer.claim_epoch = EPOCH + 1  # admitted after the verdict on EPOCH
    with frd._GUARD:
        frd._IN_FLIGHT[RID] = newer
    assert frd.cancel_in_flight(RID, reason, claim_epoch=EPOCH) is False
    assert frd.cancel_in_flight(RID, reason, claim_epoch=None) is False
    assert not newer.cancel.is_set()

    assert frd.cancel_in_flight(RID, reason, claim_epoch=EPOCH + 1) is True
    assert newer.cancel.is_set() and newer.fence_reason == reason
    with frd._GUARD:
        frd._IN_FLIGHT.pop(RID, None)


def test_a_retry_admitted_records_the_epoch_it_runs_under():
    seen: dict = {}

    def body():
        frd.mark_admitted(RID, EPOCH)
        with frd._GUARD:
            seen["epoch"] = frd._IN_FLIGHT[RID].claim_epoch
        return {"ok": True}

    assert frd.dispatch(RID, TID, body) == {"ok": True}
    assert seen["epoch"] == EPOCH


_SLOW_DECLARED = "python3 -c '__import__(\"time\").sleep(3600)'"


@pytest.fixture
def real_workspace(monkeypatch, tmp_path: Path):
    """A workspace whose validation runs through the real ``run_validations`` loop.

    Only the OS sandbox wrapper, the environment and the scratch provisioning
    are stubbed (as in ``test_validation_timeout_nf02096``); the command really
    runs. No git: the validation loop reads only the workspace's own paths.
    """
    repo = tmp_path / "repo"
    path = tmp_path / "worktree"
    home = tmp_path / "home"
    for directory in (repo, path, home):
        directory.mkdir()
    workspace = worker_workspace.WorkerWorkspace(
        request_id=RID, repo=repo, path=path, home=home, allowed_writes=("out/result.txt",),
        parent_baseline={}, workspace_baseline={},
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    pid_file = tmp_path / "child.pid"
    monkeypatch.setattr(
        worker_workspace, "provision_validation_exec_scratch", lambda _workspace, **_: scratch
    )
    monkeypatch.setattr(worker_workspace, "cleanup_validation_exec_scratch", lambda _path: None)
    # The OS sandbox is the one stub: its wrapper hands back the real hung
    # command, and the sandbox root ``/`` it runs under maps to the worktree
    # (a host test process may not chdir to the drive root).
    monkeypatch.setattr(
        worker_workspace, "sandbox_argv",
        lambda _workspace, _adapter, _argv, **_kwargs: _hung_command(pid_file),
    )
    real_run = worker_workspace._run_validation_command

    def run_in_worktree(argv, **kwargs):
        return real_run(argv, **{**kwargs, "cwd": str(path)})

    monkeypatch.setattr(worker_workspace, "_run_validation_command", run_in_worktree)
    monkeypatch.setattr(
        worker_workspace, "sanitized_env", lambda *_args, **_kwargs: dict(os.environ)
    )
    return workspace, pid_file


@pytest.mark.wall_clock_bound
def test_cancel_crosses_the_real_run_validations_path(real_workspace):
    """FinalizationCancelled reaches the caller of ``run_validations``; no handler eats it."""
    workspace, pid_file = real_workspace
    seen: dict = {}

    def body():
        frd.mark_admitted(RID, EPOCH)
        try:
            rows = worker_workspace.run_validations(
                workspace, [_SLOW_DECLARED], backend="bubblewrap"
            )
        except frd.FinalizationCancelled as exc:
            seen["cancelled"] = exc.reason
            return {"ok": True, "cancelled": True}
        except BaseException as exc:  # noqa: BLE001 -- any other outcome fails the test
            seen["other"] = repr(exc)[:500]
            return {"ok": False}
        seen["rows"] = rows
        return {"ok": False}

    frd.dispatch(RID, TID, body)
    # Setup (not the unwind under test) may be slow on a loaded runner.
    assert _wait_for(lambda: _read_pid(pid_file) is not None or not frd.in_flight(RID), 90.0)
    assert "other" not in seen and "rows" not in seen, seen
    child_pid = _read_pid(pid_file)
    assert child_pid is not None and child_pid != os.getpid()
    assert not _process_gone(child_pid)

    assert frd.cancel_in_flight(RID, frd.VALIDATION_HUNG_REASON, claim_epoch=EPOCH) is True
    assert _wait_for(lambda: not frd.in_flight(RID))
    assert seen.get("cancelled") == frd.VALIDATION_HUNG_REASON, seen
    assert _wait_for(lambda: _process_gone(child_pid))
    assert not _process_gone(os.getpid())
