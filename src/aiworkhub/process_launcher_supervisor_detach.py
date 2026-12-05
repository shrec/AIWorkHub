"""NF-2026-02484: a worker supervisor that outlives the MCP server's process tree.

Reloading the VS Code window (or an MCP reconnect) makes the client run a
process-*tree* kill on the MCP server -- ``taskkill /T`` walks parent pids.
``CREATE_BREAKAWAY_FROM_JOB`` (NF-2026-01094) escapes a Job object but not that
walk, so every supervisor spawned as a direct child of the server died with it
and its request was finalized as ``supervisor_incomplete:state=running``.

On Windows the supervisor is therefore started through a short-lived
trampoline -- this file, run by path.  The trampoline spawns the real
supervisor (breakaway + the launcher's own process-group flags), hands it the
stdin payload, prints ``{pid, start_ticks, delivered_bytes}`` as one JSON line
and exits, so the supervisor's parent pid is dead and no tree walk that starts
at the server reaches it.  The launcher then tracks the real supervisor through
:class:`DetachedSupervisor`: pid + start ticks for liveness, the supervisor's
own status file for the exit code.

POSIX needs no trampoline: the supervisor is already a session leader
(``start_new_session=True`` from ``process_group_launch_kwargs``), so a
process-group kill of the server does not reach it.

After a server restart :func:`adopt_persisted_supervisor` re-enters a still
running supervisor into ``ProcessManager._live`` for the existing persisted
watcher, which finalizes it normally once its identity stops matching.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

# Bounds the whole hand-off after the payload is on the trampoline's pipe (the
# pipe write itself is bounded by ``spawn_with_stdin_payload``): interpreter
# start, the supervisor spawn and one bounded payload copy.
TRAMPOLINE_HANDOFF_TIMEOUT_SECONDS = 60.0
DETACHED_POLL_SECONDS = 0.2
# A dead supervisor whose status file names no terminal exit code.  Never 0:
# an exit nothing recorded is not a success (fail closed).
UNKNOWN_EXIT_RETURNCODE = -1
_NON_TERMINAL_SUPERVISOR_STATES = frozenset({"starting", "running"})
_TRAMPOLINE_STDIN_MODES = ("pipe", "devnull")
# Captured at import, before any test can patch ``subprocess.Popen``: the
# trampoline protocol needs a real OS process with a real stdout pipe.
_REAL_POPEN = subprocess.Popen


class DetachedSupervisor:
    """``Popen``-shaped view of a supervisor this process did not parent.

    Exposes exactly the surface ``_LiveProcess`` users read -- ``pid``,
    ``returncode``, ``poll()`` and ``wait(timeout)`` -- so the monitor, the
    launch probe and admission counting treat it like the ``Popen`` it
    replaces.  Liveness is the pid + start-ticks identity (PID reuse cannot
    pass for the supervisor); the exit code is the one the supervisor itself
    recorded in its status file.
    """

    def __init__(
        self,
        pid: int,
        start_ticks: int,
        status_path: Path | str,
        args: list[str],
    ) -> None:
        self.pid = int(pid)
        self.pid_start_ticks = int(start_ticks)
        self.status_path = Path(status_path)
        self.args = list(args)
        self.returncode: int | None = None
        self.stdin = None
        self.stdout = None
        self.stderr = None

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        from . import process_launcher as _pl

        verdict = _pl._pid_identity_evidence(self.pid, self.pid_start_ticks).verdict
        if verdict is not _pl.PidIdentityVerdict.MISMATCH:
            # UNKNOWN cannot prove an exit; the finalizer owns that ambiguity.
            return None
        self.returncode = supervisor_exit_code(self.status_path)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        while True:
            code = self.poll()
            if code is not None:
                return code
            if deadline is None:
                time.sleep(DETACHED_POLL_SECONDS)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(self.args, timeout)
            time.sleep(min(DETACHED_POLL_SECONDS, remaining))


def supervisor_exit_code(status_path: Path | str) -> int:
    """The exit code a dead supervisor recorded, else ``UNKNOWN_EXIT_RETURNCODE``."""
    try:
        status = json.loads(Path(status_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return UNKNOWN_EXIT_RETURNCODE
    if not isinstance(status, dict):
        return UNKNOWN_EXIT_RETURNCODE
    if str(status.get("state") or "") in _NON_TERMINAL_SUPERVISOR_STATES:
        return UNKNOWN_EXIT_RETURNCODE
    code = status.get("exit_code")
    return code if type(code) is int else UNKNOWN_EXIT_RETURNCODE


def detaches(popen: Callable[..., Any]) -> bool:
    """Whether a supervisor spawn through ``popen`` goes through the trampoline.

    Windows only (POSIX already detaches through ``start_new_session``), and
    only for the real ``subprocess.Popen``: an injected double has no process
    to hand off, so it keeps the direct spawn it was written against.
    """
    from . import process_launcher_launch_isolated as _li

    return _li._is_windows_host() and popen is _REAL_POPEN


def _handoff_reply(stdout: bytes | str | None) -> dict[str, Any] | None:
    text = stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else (stdout or "")
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        reply = json.loads(lines[-1])
    except ValueError:
        return None
    if not isinstance(reply, dict):
        return None
    if isinstance(reply.get("error"), str):
        return {"error": reply["error"][:200]}
    pid, ticks, delivered = reply.get("pid"), reply.get("start_ticks"), reply.get("delivered_bytes")
    if type(pid) is not int or pid <= 0 or type(ticks) is not int or type(delivered) is not int:
        return None
    return {"pid": pid, "start_ticks": ticks, "delivered_bytes": delivered}


def spawn_detached_supervisor(
    popen: Callable[..., Any],
    argv: list[str],
    *,
    stdin_payload: bytes | None,
    status_path: Path | str,
    **popen_kwargs: Any,
) -> DetachedSupervisor:
    """Start ``argv`` through the trampoline and return a handle on the real pid.

    The trampoline itself is spawned by ``spawn_with_stdin_payload`` (job
    breakaway and the NF-2026-01159 delivery check stay in one place); the
    supervisor's creation flags and stdin mode travel as trampoline arguments,
    so "no prompt" stays ``DEVNULL`` instead of becoming an empty pipe.
    """
    from . import process_launcher as _pl
    from . import process_launcher_launch_isolated as _li

    creationflags = int(popen_kwargs.get("creationflags") or 0)
    popen_kwargs.pop("stdout", None)
    popen_kwargs.pop("stderr", None)
    trampoline_argv = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--creationflags",
        str(creationflags),
        "--stdin",
        "devnull" if stdin_payload is None else "pipe",
        "--",
        *argv,
    ]
    trampoline = _li.spawn_with_stdin_payload(
        popen,
        trampoline_argv,
        stdin_payload=stdin_payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        **popen_kwargs,
    )
    try:
        stdout, _stderr = trampoline.communicate(timeout=TRAMPOLINE_HANDOFF_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        # Still alive, so its tree also holds a supervisor it never reported.
        _pl._terminate_process_group(trampoline.pid, grace_seconds=5.0)
        raise _pl.LaunchRejected("supervisor_detach_failed:handoff_timeout") from None
    reply = _handoff_reply(stdout)
    if trampoline.returncode != 0 or reply is None or "error" in reply:
        reason = (reply or {}).get("error") or f"trampoline_returncode={trampoline.returncode}"
        raise _pl.LaunchRejected(f"supervisor_detach_failed:{reason}"[:300])
    expected = 0 if stdin_payload is None else len(stdin_payload)
    if reply["delivered_bytes"] != expected:
        if (
            _pl._pid_identity_evidence(reply["pid"], reply["start_ticks"]).verdict
            is _pl.PidIdentityVerdict.MATCH
        ):
            _pl._terminate_process_group(reply["pid"], grace_seconds=5.0)
        raise _pl.LaunchRejected(
            "worker_prompt_not_delivered:launcher:trampoline_short_delivery"
        )
    return DetachedSupervisor(reply["pid"], reply["start_ticks"], status_path, argv)


def adopt_persisted_supervisor(
    manager: Any, request_id: str, pid: int, start_ticks: Any
) -> Any | None:
    """Re-enter a still-running isolated supervisor into ``manager._live``.

    Built only from the request's own durable events, and only when they name
    this exact pid + start ticks and an isolated supervisor (metadata and
    status paths).  Returns the inserted ``_LiveProcess`` -- the caller drops
    it again once its watcher has finalized the request -- or ``None`` when the
    request is already live or cannot be adopted; the watcher then still
    finalizes it, exactly as before.
    """
    from . import process_launcher as _pl

    events = manager._request_events(request_id)
    if not events:
        return None
    latest = _pl.split_lifecycle_tail(events)[0]
    if latest.get("state") not in _pl.ACTIVE_PROCESS_STATES:
        return None
    identity = manager._event_identity(events)
    running = next((e for e in reversed(events) if e.get("state") == "running"), {})
    metadata_path = str(identity.get("metadata_path") or "")
    status_path = str(identity.get("supervisor_status_path") or "")
    if (
        int(identity.get("pid") or 0) != int(pid)
        or identity.get("pid_start_ticks") != start_ticks
        or type(start_ticks) is not int
        or not metadata_path
        or not status_path
        or not identity.get("task_id")
    ):
        return None
    claim_epoch = None
    try:
        metadata = json.loads(Path(metadata_path).read_text(encoding="utf-8"))
        if isinstance(metadata, dict) and type(metadata.get("claim_epoch")) is int:
            claim_epoch = metadata["claim_epoch"]
    except (OSError, ValueError):
        pass
    try:
        timeout_seconds = int(running.get("timeout_seconds") or 0)
    except (TypeError, ValueError):
        timeout_seconds = 0
    live = _pl._LiveProcess(
        request_id=request_id,
        task_id=str(identity["task_id"]),
        runner=str(identity.get("runner") or ""),
        topic=str(identity.get("topic") or ""),
        adapter_id=str(identity.get("adapter_id") or ""),
        model=identity.get("model"),
        process=DetachedSupervisor(pid, start_ticks, status_path, []),  # type: ignore[arg-type]
        stdout_path=Path(str(identity.get("stdout_path") or "")),
        stderr_path=Path(str(identity.get("stderr_path") or "")),
        started_at=str(running.get("started_at") or ""),
        timeout_seconds=timeout_seconds,
        isolated=True,
        metadata_path=Path(metadata_path),
        supervisor_status_path=Path(status_path),
        pid_start_ticks=start_ticks,
        claim_epoch=claim_epoch,
    )
    with manager._lock:
        if request_id in manager._live:
            return None
        manager._live[request_id] = live
    return live


def _report(payload: dict[str, Any], code: int) -> int:
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
    sys.stdout.flush()
    return code


def trampoline_main(argv: list[str]) -> int:
    """Spawn the real supervisor, hand it the payload, report it and exit."""
    try:
        split = argv.index("--")
    except ValueError:
        return _report({"error": "trampoline_argv_separator_missing"}, 2)
    parser = argparse.ArgumentParser(prog="aiworkhub-supervisor-trampoline")
    parser.add_argument("--creationflags", type=int, default=0)
    parser.add_argument("--stdin", choices=_TRAMPOLINE_STDIN_MODES, required=True)
    try:
        options = parser.parse_args(argv[:split])
    except SystemExit:
        return _report({"error": "trampoline_options_invalid"}, 2)
    supervisor_argv = argv[split + 1:]
    if not supervisor_argv:
        return _report({"error": "trampoline_supervisor_argv_empty"}, 2)

    from .process_launcher_launch_isolated import popen_breaking_away
    from .runtime_temp import process_start_ticks

    payload = sys.stdin.buffer.read() if options.stdin == "pipe" else None
    flags = {"creationflags": options.creationflags} if options.creationflags else {}
    try:
        supervisor = popen_breaking_away(
            subprocess.Popen,
            supervisor_argv,
            stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            # The supervisor must not hold this trampoline's stdout pipe open:
            # the launcher reads it to EOF.
            close_fds=True,
            shell=False,
            **flags,
        )
    except (OSError, ValueError) as exc:
        return _report({"error": f"supervisor_spawn_failed:{type(exc).__name__}"}, 3)
    try:
        delivered = 0
        if payload is not None:
            try:
                # The supervisor drains its whole stdin before anything else,
                # so this blocking write cannot deadlock.
                supervisor.stdin.write(payload)
                supervisor.stdin.flush()
                delivered = len(payload)
            except OSError as exc:
                supervisor.kill()
                return _report(
                    {"error": f"worker_prompt_not_delivered:trampoline:{type(exc).__name__}"}, 4
                )
            finally:
                try:
                    supervisor.stdin.close()
                except OSError:
                    pass
        # Read while this process still holds the supervisor's handle, so even
        # a supervisor that already exited keeps a readable identity.
        ticks = process_start_ticks(supervisor.pid)
        if ticks is None:
            supervisor.kill()
            return _report({"error": "supervisor_pid_identity_unavailable"}, 5)
        return _report(
            {"pid": supervisor.pid, "start_ticks": ticks, "delivered_bytes": delivered}, 0
        )
    except BaseException:
        # An unreported supervisor would have no owner at all: never orphan it.
        supervisor.kill()
        raise


if __name__ == "__main__":
    # Run by path, never ``-m``: ``-m`` would put the worker cwd on sys.path.
    _import_root = str(Path(__file__).resolve().parents[1])
    if _import_root not in sys.path:
        sys.path.insert(0, _import_root)
    from aiworkhub.process_launcher_supervisor_detach import trampoline_main as _main

    raise SystemExit(_main(sys.argv[1:]))
