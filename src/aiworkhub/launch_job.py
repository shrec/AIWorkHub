"""Detached owner of a reserved launch's provisioning (NF-2026-02916).

``server._bounded_launch`` reserves a request id (NF-2026-02711) and used to run
the whole launch -- preflight, admission, worktree provisioning, packet build,
claim, spawn -- on a daemon thread of the MCP server.  A client that killed the
server mid-launch killed that provisioning with it; the reconciliation then
settled the reservation ``dispatch_abandoned``/``owner_dead`` and the card stayed
pending.

With the owner registered (``enable``, called once by ``server.main``), the
launch runs in one detached process per reservation instead, started the way
the host validation stage starts its child
(``process_launcher_launch_isolated.spawn_with_stdin_payload`` with a detach
status file: outside the server's job and tree on Windows, its own session on
POSIX).  The server re-stamps the ``dispatching`` row with that process's pid
and start ticks (``launch_owner: detached_adopted``) and only then lets it run
(``adopted.json``); the process re-stamps the row under its own identity with a
fresh lease (``detached_running``) and runs the very same launch body from the
stored spec (``server._launch_task_once`` or ``server._relaunch_after_reject``)
under the reserved id, registered in flight and settled exactly like the
server's thread did.  Its outcome is one ``result.json``.  The server's request
thread waits for that result up to the reply bound and answers with it, or
``dispatching`` past the bound; a watcher thread keeps the card's in-process
launch claim (NF-2026-02861) and the in-flight registration until the process
is gone, then settles a row it left ``dispatching`` and removes the job
directory.  A server killed at any point after the hand-off leaves the launch
running to its real outcome.

The admission (NF-2026-02861, cross-process registry lock) and the reserved-id
checks (``launch_request_reservation.launch_pinned``) decide the detached launch
as they decide every other one.  Without registration -- tests calling the tools
in-process -- nothing is spawned and ``_bounded_launch`` runs the launch on its
thread exactly as before; so does a card whose launch this server already
claims, and a hand-off that fails (named in the reply).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import host_validation_stage as hvs
from . import process_identity

SPEC_SCHEMA_ID = "aiworkhub.launch_job_spec.v2"
RESULT_SCHEMA_ID = "aiworkhub.launch_job_result.v1"
JOB_ROOT = Path(".aiworkhub") / "runtime" / "launch_jobs"
SPEC_FILE = "spec.json"
ADOPTED_FILE = "adopted.json"
RESULT_FILE = "result.json"
STATUS_FILE = "owner_status.json"
LOG_FILE = "owner.log"
KIND_LAUNCH_TASK = "launch_task"
KIND_RELAUNCH_AFTER_REJECT = "relaunch_after_reject"
KINDS = frozenset({KIND_LAUNCH_TASK, KIND_RELAUNCH_AFTER_REJECT})
# ``run_detached`` modes: answer with the reply, answer ``dispatching``, or run
# the launch on the server's thread as before.
MODE_REPLY = "reply"
MODE_DISPATCHING = "dispatching"
MODE_THREAD = "thread"
# The ``launch_owner`` field of the rows the hand-off and the detached run append.
OWNER_ADOPTED = "detached_adopted"
OWNER_RUNNING = "detached_running"
HAND_OFF_FAILED = "launch_owner_hand_off_failed"
NOT_RUN = "launch_owner_not_run"
LEDGER_MISMATCH = "launch_owner_ledger_mismatch"
SPEC_UNREADABLE = "launch_owner_spec_unreadable"
RESULT_UNREADABLE = "launch_owner_result_unreadable"
OWNER_EXITED = "launch_owner_exited_without_result"
OWNER_RAISED = "launch_owner_raised"
MAX_ERROR_CHARS = 200
# How often a waiter looks for the result, the adoption marker or a process's
# end: a stat and a liveness probe, never a ledger read.
POLL_SECONDS = 0.1

_ENABLED = threading.Event()


def enable(on: bool = True) -> None:
    """Register (or, ``on=False``, withdraw) the detached owner for this process."""
    if on:
        _ENABLED.set()
    else:
        _ENABLED.clear()


def enabled() -> bool:
    return _ENABLED.is_set()


def job_dir(repo_root: str | Path, request_id: str) -> Path:
    return Path(repo_root) / JOB_ROOT / str(request_id)


def _owner_argv(directory: Path) -> list[str]:
    """Argv of the detached owner; imports this very source tree.

    fd 2 points at the job log before any aiworkhub import, so an import
    failure still lands there; ``-P`` keeps the cwd off ``sys.path``.
    """
    code = (
        "import os, sys; "
        "fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600); "
        "os.dup2(fd, 2); os.close(fd); "
        "sys.stderr = open(2, 'w', encoding='utf-8', errors='replace', buffering=1, "
        "closefd=False); "
        "sys.path.insert(0, sys.argv[1]); "
        "from aiworkhub.launch_job import owner_main; "
        "raise SystemExit(owner_main(sys.argv[3:]))"
    )
    root = str(Path(__file__).resolve().parents[1])
    return [sys.executable, "-P", "-c", code, root, str(directory / LOG_FILE), str(directory)]


def _spawn(directory: Path) -> int:
    """Start the owner outside this process's tree; its real pid."""
    from . import platform_io
    from . import process_launcher_launch_isolated as isolated

    process = isolated.spawn_with_stdin_payload(
        subprocess.Popen,
        _owner_argv(directory),
        stdin_payload=None,
        detach_status_path=directory / STATUS_FILE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # Never the job directory itself: a Windows venv redirector (the pid
        # adopted here, alive exactly as long as the interpreter it starts)
        # would keep it from removal.
        cwd=str(directory.parent),
        env=hvs._stage_child_env(),
        close_fds=True,
        **platform_io.process_group_launch_kwargs(),
    )
    if isinstance(process, subprocess.Popen):
        # POSIX direct child: reaped here while this process lives, never a zombie.
        threading.Thread(target=process.wait, name="launch-owner-reaper", daemon=True).start()
    return int(process.pid)


def _latest_row(manager: Any, request_id: str) -> dict[str, Any]:
    events = manager._request_events(request_id)
    return dict(events[-1]) if events else {}


def _restamp(
    manager: Any, latest: Mapping[str, Any], pid: int, owner: str, **extra: Any
) -> dict[str, Any]:
    """Append the ``dispatching`` row again, now owned by ``pid``; the owner identity."""
    from . import process_launcher as pl

    identity = {"pid": pid, "pid_start_ticks": pl._pid_start_ticks(pid)}
    row = manager._append_event({
        **latest,
        "owner_pid": pid,
        "owner_pid_start_ticks": identity["pid_start_ticks"],
        "launch_owner": owner,
        **extra,
    })
    if not isinstance(row, Mapping) or row.get("recorded") is False:
        raise OSError("launch_owner_row_not_recorded")
    return identity


def _hand_off(
    manager: Any, request_id: str, task_id: str, spec: Mapping[str, Any]
) -> tuple[Path, dict[str, Any]]:
    """Store the spec, start the owner, adopt the reservation for it, let it run."""
    from . import launch_request_reservation as lrr
    from . import process_launcher as pl

    kind = str(spec.get("kind") or "")
    if kind not in KINDS:
        raise ValueError(f"launch_owner_kind_unknown:{kind}")
    directory = job_dir(manager.repo, request_id)
    server_pid = os.getpid()
    hvs._write_json(directory / SPEC_FILE, {
        "schema_id": SPEC_SCHEMA_ID,
        "request_id": request_id,
        "task_id": str(task_id),
        "kind": kind,
        "kwargs": dict(spec.get("kwargs") or {}),
        "server": {
            "pid": server_pid,
            "pid_start_ticks": process_identity._pid_start_ticks(server_pid),
        },
        "process_log_path": str(Path(manager.process_log_path).resolve()),
        "written_at": hvs._now(),
    })
    latest = _latest_row(manager, request_id)
    if latest.get("state") != lrr.DISPATCH_RESERVATION_STATE:
        raise RuntimeError("reservation_not_dispatching")
    owner_pid = _spawn(directory)
    owner: dict[str, Any] | None = None
    try:
        owner = _restamp(manager, latest, owner_pid, OWNER_ADOPTED)
        hvs._write_json(directory / ADOPTED_FILE, {"owner": owner, "adopted_at": hvs._now()})
    except BaseException:
        # Never an owner nobody adopted: it is still waiting for ``adopted.json``.
        pl._terminate_process_group(owner_pid, grace_seconds=5.0)
        if owner is not None:
            # The row names the owner just stopped while the server's thread
            # runs the launch now: give the row back to the one it replaced.
            try:
                manager._append_event(dict(latest))
            except Exception:  # noqa: BLE001 -- the hand-off failure is what is raised
                pass
        raise
    return directory, owner


def run_detached(
    manager: Any,
    request_id: Any,
    task_id: str,
    spec: Mapping[str, Any] | None,
    *,
    bound_seconds: float,
    finish: Callable[[str, dict[str, Any]], Any] | None = None,
) -> tuple[str, Any]:
    """Run a reserved launch in its detached owner; ``(mode, detail)``.

    ``MODE_REPLY`` with the launch's reply when its result arrived within
    ``bound_seconds``; ``MODE_DISPATCHING`` with the owner fields past it;
    ``MODE_THREAD`` with the fields to add to the thread path's reply (none, or
    the named hand-off failure) when the launch must run on the server's thread:
    no owner registered, no spec, an id that is not a reservation, or a card
    whose launch this server already claims -- that path answers it
    ``launch_in_progress`` (NF-2026-02861).  ``finish(request_id, reply)`` runs
    once on this server with the detached reply: on the request thread for a
    reply within the bound, else in the background once the owner is gone.
    Never raises.
    """
    from . import launch_request_reservation as lrr
    from . import process_launcher_ext8 as ext8

    if not enabled() or spec is None or not lrr.valid_request_id(request_id):
        return MODE_THREAD, {}
    rid = str(request_id)
    claim = ext8.task_launch_claim(task_id, rid)
    if claim.__enter__() is not None:
        claim.__exit__(None, None, None)
        return MODE_THREAD, {}
    try:
        directory, owner = _hand_off(manager, rid, task_id, spec)
    except Exception as exc:  # noqa: BLE001 -- named in the reply; the thread runs it
        claim.__exit__(None, None, None)
        return MODE_THREAD, {
            "launch_owner_error": f"{HAND_OFF_FAILED}:{type(exc).__name__}"[:MAX_ERROR_CHARS]
        }
    watched: dict[str, Any] = {}
    ready = threading.Event()
    # Who runs ``finish``: decided under the guard, by the request thread only.
    taker: dict[str, str] = {}
    guard = threading.Lock()

    def watch() -> None:
        try:
            _watch_owner(manager, rid, directory, owner, watched, ready)
            with guard:
                late = taker.get("by") == "background"
            if late and finish is not None:
                finish(rid, _reply_of(watched.get("result"), task_id, rid))
        finally:
            ready.set()
            claim.__exit__(None, None, None)

    threading.Thread(target=watch, name=f"aiworkhub-launch-owner-{rid}", daemon=True).start()
    ready.wait(bound_seconds)
    with guard:
        # A result read before the watcher looked here is always taken here.
        taken = ready.is_set()
        taker["by"] = "request" if taken else "background"
    if not taken:
        return MODE_DISPATCHING, {"launch_owner": OWNER_ADOPTED, "launch_owner_pid": owner["pid"]}
    reply = _reply_of(watched.get("result"), task_id, rid)
    return MODE_REPLY, finish(rid, reply) if finish is not None else reply


def _watch_owner(
    manager: Any,
    request_id: str,
    directory: Path,
    owner: Mapping[str, Any],
    watched: dict[str, Any],
    ready: threading.Event,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Hold the launch in flight here until its owner is gone; settle and clean up.

    Bounded by the owner's life: it exits right after writing its result.
    """
    from . import accept_job
    from . import launch_request_reservation as lrr
    from . import process_launcher_ext8 as ext8

    result = directory / RESULT_FILE
    with ext8.reservation_in_flight(request_id):
        while not result.exists() and not accept_job._owner_gone(owner):
            sleep_fn(POLL_SECONDS)
        # Read once more after a gone owner: it may have written just before exiting.
        watched["result"] = hvs._read_json(result)
        ready.set()
        while not accept_job._owner_gone(owner):
            sleep_fn(POLL_SECONDS)
        record = watched["result"]
        outcome = _outcome_of(record)
        reason = "" if outcome is not None else _failure_of(record)
        # A no-op once the launch recorded its own row; the id never stays dispatching.
        lrr.settle_unrecorded(manager, request_id, outcome, reason)
    shutil.rmtree(directory, ignore_errors=True)


def _outcome_of(record: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(record, Mapping) or record.get("schema_id") != RESULT_SCHEMA_ID:
        return None
    outcome = record.get("outcome")
    return dict(outcome) if isinstance(outcome, Mapping) else None


def _failure_of(record: Mapping[str, Any] | None) -> str:
    if record is None:
        return OWNER_EXITED
    if record.get("schema_id") != RESULT_SCHEMA_ID:
        return f"{RESULT_UNREADABLE}:{record.get('reason') or 'schema'}"[:MAX_ERROR_CHARS]
    return str(record.get("error") or "dispatch_reply_invalid")[:MAX_ERROR_CHARS]


def _reply_of(record: Mapping[str, Any] | None, task_id: str, request_id: str) -> dict[str, Any]:
    """The launch's own reply, or its named failure; never a pass on no evidence."""
    outcome = _outcome_of(record)
    if outcome is not None:
        return outcome
    return {
        "ok": False,
        "task_id": task_id,
        "request_id": request_id,
        "state": "blocked",
        "error": _failure_of(record),
    }


def _spec_valid(spec: Mapping[str, Any] | None) -> bool:
    from . import launch_request_reservation as lrr

    if not isinstance(spec, Mapping) or spec.get("schema_id") != SPEC_SCHEMA_ID:
        return False
    server = spec.get("server")
    return (
        lrr.valid_request_id(spec.get("request_id"))
        and spec.get("kind") in KINDS
        and isinstance(spec.get("kwargs"), Mapping)
        and isinstance(server, Mapping)
        and type(server.get("pid")) is int
    )


def _write_result(directory: Path, request_id: str, payload: Mapping[str, Any]) -> None:
    hvs._write_json(directory / RESULT_FILE, {
        "schema_id": RESULT_SCHEMA_ID,
        "request_id": request_id,
        "finished_at": hvs._now(),
        **payload,
    })


def owner_main(argv: list[str]) -> int:
    """The detached owner's entry point: ``argv[0]`` is its job directory."""
    directory = Path(argv[0])
    spec = hvs._read_json(directory / SPEC_FILE)
    if spec is None or not _spec_valid(spec):
        _write_result(directory, "", {"ok": False, "error": SPEC_UNREADABLE})
        return 2
    try:
        _await_adoption(directory, spec["server"])
        return run_job(directory, spec)
    except Exception as exc:  # noqa: BLE001 -- recorded by name, traceback in the log
        traceback.print_exc()
        _write_result(directory, str(spec["request_id"]), {
            "ok": False, "error": f"{OWNER_RAISED}:{type(exc).__name__}"[:MAX_ERROR_CHARS],
        })
        return 1


def _await_adoption(
    directory: Path,
    server: Mapping[str, Any],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Wait until the server adopted the row for this process; bounded by its life.

    A server gone before ``adopted.json`` died between the spawn and the
    adoption (an owner it could not adopt is terminated by its hand-off): the
    row then names the dead server, and ``run_job`` re-stamps it for this
    process if it is still dispatching.
    """
    from . import accept_job

    while not (directory / ADOPTED_FILE).exists() and not accept_job._owner_gone(server):
        sleep_fn(POLL_SECONDS)


def run_job(directory: Path, spec: Mapping[str, Any]) -> int:
    """Run the reserved launch here, under its reserved id; record its outcome."""
    from . import launch_request_reservation as lrr
    from . import process_launcher as pl
    from . import process_launcher_ext8

    request_id = str(spec["request_id"])
    manager = pl.default_manager()
    if str(Path(manager.process_log_path).resolve()) != spec.get("process_log_path"):
        # Another ledger than the one the reservation lives in: touch nothing.
        _write_result(directory, request_id, {"ok": False, "error": LEDGER_MISMATCH})
        return 3
    latest = _latest_row(manager, request_id)
    if latest.get("state") != lrr.DISPATCH_RESERVATION_STATE:
        # Settled before this process ran it: never launched twice.
        state = str(latest.get("state") or "no_row")
        _write_result(directory, request_id, {"ok": False, "error": f"{NOT_RUN}:{state}"})
        return 0
    _restamp(
        manager, latest, os.getpid(), OWNER_RUNNING,
        reservation_expires_at_epoch=time.time() + lrr.DISPATCH_RESERVATION_SECONDS,
    )
    reply: Any = None
    raised = ""
    with process_launcher_ext8.reservation_in_flight(request_id):
        try:
            reply = _run_spec(spec, request_id)
        except Exception as exc:  # noqa: BLE001 -- settled by name below
            traceback.print_exc()
            raised = f"dispatch_raised:{type(exc).__name__}"
        finally:
            lrr.settle_unrecorded(manager, request_id, reply, raised)
    outcome = reply if isinstance(reply, Mapping) else None
    _write_result(directory, request_id, {
        "ok": bool(outcome and outcome.get("ok") is True),
        "outcome": json.loads(json.dumps(outcome, default=str)) if outcome else None,
        "error": raised or ("" if outcome is not None else "dispatch_reply_invalid"),
    })
    return 0


def _run_spec(spec: Mapping[str, Any], request_id: str) -> Any:
    """The server's own launch body for the stored spec, never a copy of it.

    A reject's retry runs only its launch here; the capped continuation is
    written on the server's verified manager route (its ``finish``).
    """
    from . import server

    task_id = str(spec["task_id"])
    kwargs = dict(spec["kwargs"])
    if spec["kind"] == KIND_LAUNCH_TASK:
        return server._launch_task_once(task_id=task_id, request_id=request_id, **kwargs)
    adapter = str(kwargs.get("adapter_id") or "").strip() or None
    return server._relaunch_launch_reply(task_id, adapter, request_id=request_id)
