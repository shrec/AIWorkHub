"""Automatic whole-suite test-impact map refresh (NF-2026-02742).

A commit to a global invalidator (``test_impact_select.GLOBAL_INVALIDATORS``: conftest.py,
pyproject.toml, the recorder or the selector, ...) moves a dependency every recorded test
shares, and the per-request merge (``test_impact_recorder.merge_rows``) never advances a
digest other rows still hold. Every accept's neighbour stage then answered
``impact_map_stale_dependency:*`` and fell back to whole test files (437.8 s and 185.6 s
measured) until a release cut's whole-suite run rebuilt the map, typically days later.
AIWorkHub now rebuilds it itself:

* :func:`request_refresh` takes an accept's or finalization's impact-lane reason. Only
  ``impact_map_stale_dependency:*`` and ``impact_map_unavailable:*`` (``TRIGGER_PREFIXES``)
  enqueue, keyed by the digest of every tracked global invalidator's content plus ``HEAD``
  (:func:`refresh_key`). The key's marker is created exclusively, so one stale state
  enqueues one refresh however many accepts see it.
* :func:`drain` runs one job at a time per repository (a process-local set plus an OS
  lock), the newest queued key first; older queued keys are superseded. A run starts only
  while the host has no heavy-slot holder and no waiter of any class -- accept, rerun,
  finalization, the post-accept sweep's neighbour stages: it never queues ahead of anyone,
  so it is served below all of them -- and then holds one fixed slot (never elastic).
* :func:`run_refresh` runs ``python -m pytest -p aiworkhub.test_impact_recorder -n W tests``
  with ``W`` from ``os.cpu_count()`` less ``validation_runner.XDIST_HEADROOM_FRACTION`` of
  it (:func:`worker_count`, never every core) and a basetemp under the git-ignored
  ``.scratch/`` it removes afterwards. The recorder merges through
  ``test_impact_recorder.merge_shards`` and writes nothing from a partial session, so a
  partial or failed run leaves ``map.json`` byte-identical; the outcome is read back from
  the recorder's own output lines (``MAP_NOT_WRITTEN_PREFIX``, ``SHARD_REPORT_PREFIX``). A
  merged map gets ``recorded_head`` when the recorded tree is a commit
  (``test_impact_recorder.stamp_recorded_head``). Every run writes ``receipt.json``:
  started/finished, exit code, outcome (``merged``/``partial``/``failed``) and reason.

The operator recipe ``aiworkhub.operator.test_impact_refresh`` runs ``python -m
aiworkhub.test_impact_refresh --action start``: it enqueues the current key and prints the
status at once, and the hub's recipe tool starts the same :func:`drain` on its own thread
(``manager_recipe_tools.run``). ``--action status`` only reads.

Inside a pytest session (``PYTEST_CURRENT_TEST``) nothing is enqueued unless the caller
injects ``start``: the refresh's own whole-suite run executes tests that drive the accept
and finalization paths, and a refresh started from inside it would recurse.
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import test_impact_select as _select

RECEIPT_SCHEMA_ID = "aiworkhub.test_impact.refresh_receipt.v1"
STATUS_SCHEMA_ID = "aiworkhub.test_impact.refresh_status.v1"
MARKER_SCHEMA_ID = "aiworkhub.test_impact.refresh_key.v1"
TRIGGER_PREFIXES = ("impact_map_stale_dependency:", "impact_map_unavailable:")
OPERATOR_REASON = "operator_recipe"
REFRESH_DIRECTORY_NAME = "refresh"
KEYS_DIRECTORY_NAME = "keys"
RECEIPT_FILE_NAME = "receipt.json"
LOG_FILE_NAME = "run.log"
JOB_LOCK_NAME = "job.lock"
# Key markers kept at once; the oldest finished ones beyond it are evicted on every enqueue.
MAX_KEY_MARKERS = 64
# The run's basetemp parent: under the git-ignored top-level .scratch/, which the recorder
# and the selector never record (test_impact_select.is_scratch).
BASETEMP_PARENT_PARTS = (_select.SCRATCH_DIRECTORY, "test_impact_refresh")
RECORDER_PLUGIN = "aiworkhub.test_impact_recorder"
TESTS_TARGET = "tests"
# The per-test limit a release cut's whole-suite run passes, so a stuck test fails with its
# stack instead of holding the refresh forever; the run itself is never killed on wall time.
PYTEST_TIMEOUT_SECONDS = 600
IDLE_POLL_SECONDS = 30.0
# How long a queued refresh waits for an idle host before its key is released (a later
# stale answer may then enqueue it again); the receipt names the holder it waited behind.
MAX_IDLE_WAIT_SECONDS = 6 * 3600.0
OUTPUT_TAIL_BYTES = 256 * 1024
RECEIPT_TAIL_CHARS = 2000
MAX_STATUS_PENDING = 8

STATE_QUEUED = "queued"
STATE_WAITING = "waiting_for_idle_host"
STATE_RUNNING = "running"
STATE_SUPERSEDED = "superseded"
OUTCOME_MERGED = "merged"
OUTCOME_PARTIAL = "partial"
OUTCOME_FAILED = "failed"
_PENDING_STATES = frozenset({STATE_QUEUED, STATE_WAITING, STATE_RUNNING})

Runner = Callable[[Sequence[str], Path, Path], "tuple[int | None, str]"]
Starter = Callable[[Callable[[], Any]], Any]

_LOCK = threading.Lock()
_DRAINING: set[str] = set()  # resolved roots this process drains now
_ACTIVE: dict[int, subprocess.Popen[bytes]] = {}  # pid -> the refresh run it owns


def refresh_directory(root: Path) -> Path:
    """``<map dir>/refresh``: key markers, the job lock, the receipt and the run log."""
    return _select.map_directory(Path(root)) / REFRESH_DIRECTORY_NAME


def is_trigger(lane_reason: object) -> bool:
    """Whether an impact-lane reason asks for a whole-suite refresh (``TRIGGER_PREFIXES``)."""
    return isinstance(lane_reason, str) and lane_reason.startswith(TRIGGER_PREFIXES)


def worker_count(cpu_count: int | None = None) -> int:
    """The refresh's pytest-xdist width: ``cores - ceil(cores * XDIST_HEADROOM_FRACTION)``.

    ``cores`` defaults to ``os.cpu_count()``; at least one core always stays free, so the
    run never takes every core. An unknown or single-core count runs one worker.
    """
    from . import validation_runner

    cores = os.cpu_count() if cpu_count is None else cpu_count
    if not isinstance(cores, int) or cores < 2:
        return 1
    headroom = max(1, math.ceil(cores * validation_runner.XDIST_HEADROOM_FRACTION))
    return max(1, cores - headroom)


def refresh_argv(basetemp: Path, workers: int, *, python: str | None = None) -> list[str]:
    """The whole-suite recorded run: the release cut's recorder command, sized by ``workers``."""
    return [
        python or sys.executable,
        "-m",
        "pytest",
        "-q",
        "-rfE",
        f"--timeout={PYTEST_TIMEOUT_SECONDS}",
        "-p",
        RECORDER_PLUGIN,
        "-n",
        str(max(1, int(workers))),
        f"--basetemp={basetemp}",
        TESTS_TARGET,
    ]


def invalidator_digest(root: Path) -> str:
    """sha256 over every tracked global invalidator's path and content digest, path order.

    Raises ``test_impact_select.SelectionError`` on a git error and ``OSError`` on an
    unreadable file: an unknown state is never a key.
    """
    names = sorted(
        name
        for name in _select._git_names(Path(root), ["ls-files", "-z", "--cached"])
        if _select.is_global_invalidator(name) and not _select.is_ignored(name)
    )
    digest = hashlib.sha256()
    for name in names:
        path = Path(root) / name
        content = path.read_bytes() if path.is_file() else None
        digest.update(f"{name}\0{_select.content_digest(content)}\n".encode())
    return digest.hexdigest()


def refresh_key(root: Path) -> tuple[str, str, str]:
    """``(key, head, invalidator digest)``: one key per (global invalidators, HEAD) state."""
    head = _select.head_commit(Path(root))
    if head is None:
        raise _select.SelectionError("refresh_key_head_unavailable")
    invalidators = invalidator_digest(root)
    key = hashlib.sha256(f"{invalidators}:{head}".encode()).hexdigest()[:32]
    return key, head, invalidators


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _encode(payload: Mapping[str, Any]) -> bytes:
    return (json.dumps(payload, sort_keys=True, indent=1) + "\n").encode("utf-8")


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Stage beside ``path``, then replace it: readers see the old or the new bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        staged.write_bytes(_encode(payload))
        os.replace(staged, path)
    except BaseException:
        with contextlib.suppress(OSError):
            staged.unlink()
        raise


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


# -- key markers -------------------------------------------------------------------------


def _marker_path(root: Path, key: str) -> Path:
    return refresh_directory(root) / KEYS_DIRECTORY_NAME / f"{key}.json"


def _create_marker(path: Path, payload: Mapping[str, Any], *, replace_finished: bool) -> str:
    """``created``, ``pending`` (already queued or running) or ``finished`` (kept as it was).

    Created exclusively (``O_EXCL``), so concurrent accepts of one stale state enqueue once.
    ``replace_finished`` (the operator recipe) queues a finished key again.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o644)
    except FileExistsError:
        current = _read_json(path) or {}
        if current.get("state") in _PENDING_STATES:
            return "pending"
        if not replace_finished:
            return "finished"
        _write_json(path, payload)
        return "created"
    with os.fdopen(fd, "wb") as handle:
        handle.write(_encode(payload))
    return "created"


def _markers(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    folder = refresh_directory(root) / KEYS_DIRECTORY_NAME
    try:
        paths = sorted(folder.glob("*.json"))
    except OSError:
        return []
    found = []
    for path in paths[: MAX_KEY_MARKERS * 2]:
        payload = _read_json(path)
        if payload is not None:
            found.append((path, payload))
    return found


def _pending(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Queued, waiting or running markers, newest queued first."""
    rows = [row for row in _markers(root) if row[1].get("state") in _PENDING_STATES]
    rows.sort(key=lambda row: (-int(row[1].get("queued_ns") or 0), row[0].name))
    return rows


def _evict(root: Path) -> None:
    """Remove the oldest finished markers beyond ``MAX_KEY_MARKERS``."""
    rows = _markers(root)
    finished = sorted(
        (row for row in rows if row[1].get("state") not in _PENDING_STATES),
        key=lambda row: (int(row[1].get("queued_ns") or 0), row[0].name),
    )
    for path, _payload in finished[: max(0, len(rows) - MAX_KEY_MARKERS)]:
        with contextlib.suppress(OSError):
            path.unlink()


def _update_marker(path: Path, marker: dict[str, Any], **fields: Any) -> None:
    marker.update(fields, updated_at=_now())
    with contextlib.suppress(OSError):
        _write_json(path, marker)


# -- enqueue -----------------------------------------------------------------------------


def request_refresh(
    root: Path | str,
    lane_reason: object,
    *,
    start: Starter | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Enqueue one whole-suite refresh for a stale or unavailable impact lane; never raises.

    ``enqueued`` is True only when this call created the key's marker; a pending key is
    not enqueued again but its drain is scheduled (``start``, default a daemon thread), so
    a marker a finishing drain missed still runs. ``force`` (the operator recipe) skips the
    trigger check and queues a finished key again. Every refusal is named in ``reason``.
    """
    try:
        return _request(Path(root), lane_reason, start=start, force=force)
    except Exception as exc:  # noqa: BLE001 -- a neighbour stage never fails on its refresh
        return {"enqueued": False, "reason": f"refresh_request_failed:{type(exc).__name__}"}


def _request(root: Path, lane_reason: object, *, start: Starter | None, force: bool) -> dict[str, Any]:
    if not force and not is_trigger(lane_reason):
        return {"enqueued": False, "reason": "not_a_refresh_trigger"}
    if start is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return {"enqueued": False, "reason": "inside_pytest_session"}
    if not (root / TESTS_TARGET).is_dir():
        return {"enqueued": False, "reason": f"no_{TESTS_TARGET}_directory"}
    key, head, invalidators = refresh_key(root)
    marker = {
        "schema_id": MARKER_SCHEMA_ID,
        "key": key,
        "head": head,
        "invalidator_digest": invalidators,
        "trigger": str(lane_reason)[:300],
        "state": STATE_QUEUED,
        "queued_at": _now(),
        "queued_ns": time.time_ns(),
    }
    created = _create_marker(_marker_path(root, key), marker, replace_finished=force)
    reply: dict[str, Any] = {"enqueued": created == "created", "key": key, "head": head}
    if created == "finished":
        reply["reason"] = "already_refreshed_for_key"
        return reply
    if created == "pending":
        reply["reason"] = "already_enqueued"
    else:
        _evict(root)
    reply.update(schedule_drain(root, start=start))
    return reply


def schedule_drain(root: Path | str, *, start: Starter | None = None) -> dict[str, Any]:
    """Start one :func:`drain` of ``root`` on ``start`` (default: an owned daemon thread)."""
    target = Path(root)
    try:
        (start or _start_thread)(lambda: drain(target))
    except Exception as exc:  # noqa: BLE001 -- the marker stays queued for the next trigger
        return {"drain_scheduled": False, "drain_reason": f"start_failed:{type(exc).__name__}"}
    return {"drain_scheduled": True}


def _start_thread(target: Callable[[], Any]) -> None:
    def guarded() -> None:
        with contextlib.suppress(Exception):
            target()

    threading.Thread(target=guarded, name="aiworkhub-test-impact-refresh", daemon=True).start()


# -- the drain ---------------------------------------------------------------------------


@contextlib.contextmanager
def _job_lock(root: Path) -> Iterator[bool]:
    """Yield True while this thread alone drains ``root`` on this host, else False."""
    from . import platform_io

    name = str(root)
    with _LOCK:
        mine = name not in _DRAINING
        if mine:
            _DRAINING.add(name)
    if not mine:
        yield False
        return
    fd: int | None = None
    try:
        directory = refresh_directory(root)
        directory.mkdir(parents=True, exist_ok=True)
        fd = platform_io.open_lock_file(directory / JOB_LOCK_NAME)
        try:
            platform_io.lock_fd(fd, blocking=False)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            with contextlib.suppress(OSError):
                platform_io.unlock_fd(fd)
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with _LOCK:
            _DRAINING.discard(name)


def host_busy_reason(slots_dir: Path | None = None, *, exclude: str = "") -> str:
    """Why a refresh must not run now: a live heavy-slot holder or waiter; ``""`` when idle.

    Any class counts -- accept, rerun, finalization (the post-accept sweep's neighbour
    stages wait at it too). An unreadable ticket directory is busy: unknown is never idle.
    """
    from . import host_heavy_slots

    try:
        tickets = host_heavy_slots.live_tickets(slots_dir, exclude=exclude)
    except OSError as exc:
        return f"host_slots_unreadable:{type(exc).__name__}"
    if tickets:
        first = tickets[0]
        return f"host_slot_{first.kind}:{first.priority}:pid_{first.pid}:of_{len(tickets)}"
    return ""


def _acquire_when_idle(
    slots_dir: Path | None,
    *,
    sleep: Callable[[float], object],
    clock: Callable[[], float],
    max_wait: float,
    poll: float,
) -> tuple[Any, str, float]:
    """``(slot, last busy reason, waited)``: one fixed slot taken while no one else holds or waits.

    The refresh never opens a wait ticket, so every waiter of any class is served first.
    ``slot`` is None when the host stayed busy for ``max_wait`` seconds.
    """
    from . import host_heavy_slots

    started = clock()
    busy = ""
    while True:
        busy = host_busy_reason(slots_dir)
        if not busy:
            try:
                slot = host_heavy_slots.try_acquire(slots_dir)
            except OSError as exc:
                slot, busy = None, f"host_slots_unusable:{type(exc).__name__}"
            if slot is not None:
                # Re-checked with the slot held: a holder that started in between wins.
                busy = host_busy_reason(slots_dir, exclude=slot.ticket_name)
                if not busy:
                    return slot, "", max(0.0, clock() - started)
                slot.release()
            elif not busy:
                busy = "host_slots_all_held"
        waited = max(0.0, clock() - started)
        if waited >= max_wait:
            return None, busy, waited
        sleep(min(poll, max_wait - waited))


def drain(
    root: Path | str,
    *,
    runner: Runner | None = None,
    slots_dir: Path | None = None,
    sleep: Callable[[float], object] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    max_idle_wait: float = MAX_IDLE_WAIT_SECONDS,
    poll: float = IDLE_POLL_SECONDS,
) -> dict[str, Any] | None:
    """Run the newest pending refresh of ``root``, then any queued meanwhile.

    Returns the last receipt, or None when nothing was pending or another drain holds the
    job (it picks the new marker up after its run).
    """
    target = Path(root).resolve()
    with _job_lock(target) as held:
        if not held:
            return None
        last: dict[str, Any] | None = None
        done: set[str] = set()
        for _round in range(MAX_KEY_MARKERS):
            pending = [row for row in _pending(target) if row[0].name not in done]
            if not pending:
                break
            (path, marker), older = pending[0], pending[1:]
            done.add(path.name)
            for old_path, old in older:
                if old.get("state") == STATE_QUEUED:
                    _update_marker(old_path, old, state=STATE_SUPERSEDED, superseded_by=marker.get("key"))
                    done.add(old_path.name)
            last = _run_marker(
                target, path, marker, runner=runner, slots_dir=slots_dir, sleep=sleep,
                clock=clock, max_idle_wait=max_idle_wait, poll=poll,
            )
        return last


def _run_marker(
    root: Path,
    path: Path,
    marker: dict[str, Any],
    *,
    runner: Runner | None,
    slots_dir: Path | None,
    sleep: Callable[[float], object],
    clock: Callable[[], float],
    max_idle_wait: float,
    poll: float,
) -> dict[str, Any]:
    key = str(marker.get("key") or "")
    trigger = str(marker.get("trigger") or "")
    _update_marker(path, marker, state=STATE_WAITING)
    slot, busy, waited = _acquire_when_idle(
        slots_dir, sleep=sleep, clock=clock, max_wait=max_idle_wait, poll=poll
    )
    if slot is None:
        receipt = {
            "schema_id": RECEIPT_SCHEMA_ID, "key": key, "trigger": trigger,
            "started_at": None, "finished_at": _now(), "exit_code": None,
            "outcome": OUTCOME_FAILED, "reason": f"host_never_idle:{busy}",
            "host_wait_seconds": round(waited, 3),
        }
        with contextlib.suppress(OSError):
            _write_json(refresh_directory(root) / RECEIPT_FILE_NAME, receipt)
        with contextlib.suppress(OSError):
            path.unlink()  # released: a later stale answer may enqueue this key again
        return receipt
    try:
        _update_marker(path, marker, state=STATE_RUNNING, started_at=_now())
        receipt = run_refresh(
            root, key=key, trigger=trigger, runner=runner,
            extra={"host_wait_seconds": round(waited, 3)},
        )
    finally:
        slot.release()
    _update_marker(
        path, marker, state=receipt["outcome"], finished_at=receipt["finished_at"],
        reason=receipt["reason"],
    )
    return receipt


# -- one run -----------------------------------------------------------------------------


def classify_run(returncode: int | None, output: str) -> tuple[str, str]:
    """``(outcome, reason)`` of one recorded run from the recorder's own output lines.

    ``merged`` needs the controller's ``SHARD_REPORT_PREFIX`` line and no map-not-written
    line; a not-written reason of a partial session is ``partial``, any other ``failed``;
    no exit code or no report is ``failed`` too: an unconfirmed merge is never a pass.
    """
    if returncode is None:
        return OUTCOME_FAILED, "no_exit_code"
    prefix, suffix = _select.MAP_NOT_WRITTEN_PREFIX, _select.MAP_NOT_WRITTEN_SUFFIX
    not_written = ""
    reported = False
    for line in output.splitlines():
        text = line.strip()
        if text.startswith(prefix) and text.endswith(suffix):
            not_written = text[len(prefix) : len(text) - len(suffix)] or "unnamed"
        elif text.startswith(_select.SHARD_REPORT_PREFIX.strip()):
            reported = True
    if not_written:
        if not_written.startswith(_select.PARTIAL_SESSION_REASON):
            return OUTCOME_PARTIAL, not_written
        return OUTCOME_FAILED, not_written
    if not reported:
        return OUTCOME_FAILED, f"merge_unconfirmed:exit_code:{returncode}"
    return OUTCOME_MERGED, f"exit_code:{returncode}"


def _tail(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - OUTPUT_TAIL_BYTES))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _run_pytest(argv: Sequence[str], cwd: Path, log_path: Path) -> tuple[int | None, str]:
    """Run ``argv`` in its own process group, output to ``log_path``; ``(exit code, tail)``.

    The run is awaited, never killed on wall time (pytest's per-test ``--timeout`` ends a
    stuck test); an interrupted wait and interpreter exit end its whole process tree.
    """
    from . import platform_io

    log_path.parent.mkdir(parents=True, exist_ok=True)
    group: dict[str, Any] = (
        {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        if platform_io.is_windows()
        else {"start_new_session": True}
    )
    with log_path.open("wb") as log, subprocess.Popen(
        list(argv), cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=log,
        stderr=subprocess.STDOUT, **group,
    ) as process:
        with _LOCK:
            _ACTIVE[process.pid] = process
        try:
            returncode = process.wait()
        except BaseException:
            with contextlib.suppress(Exception):
                platform_io.terminate_process_tree(process.pid)
            raise
        finally:
            with _LOCK:
                _ACTIVE.pop(process.pid, None)
    return returncode, _tail(log_path)


def _terminate_active() -> None:
    """At interpreter exit: end every refresh run this process still owns (no orphan)."""
    from . import platform_io

    with _LOCK:
        pids = list(_ACTIVE)
    for pid in pids:
        with contextlib.suppress(Exception):
            platform_io.terminate_process_tree(pid)


atexit.register(_terminate_active)


def _recorded_tests(map_path: Path) -> int | None:
    payload, _problem = _select.load_map(map_path)
    tests = payload.get("tests") if payload is not None else None
    return len(tests) if isinstance(tests, Mapping) else None


def run_refresh(
    root: Path | str,
    *,
    key: str = "",
    trigger: str = "",
    runner: Runner | None = None,
    workers: int | None = None,
    python: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One whole-suite recorded run of ``root``; returns and writes its receipt.

    The caller holds the host slot. The basetemp is removed afterwards whatever happened.
    """
    target = Path(root).resolve()
    directory = refresh_directory(target)
    directory.mkdir(parents=True, exist_ok=True)
    map_path = _select.map_directory(target) / _select.MAP_FILE_NAME
    started_at = _now()
    head_at_start = _select.head_commit(target)
    map_before = _file_sha256(map_path)
    basetemp = target.joinpath(*BASETEMP_PARENT_PARTS, key or "operator")
    width = worker_count() if workers is None else max(1, int(workers))
    if python is None:
        # The repository's own interpreter, as every recipe resolves ``python``
        # (recipe_runner.resolve_executable; it falls back to this interpreter itself).
        from . import recipe_runner

        python = str(recipe_runner.resolve_executable(target, "python"))
    argv = refresh_argv(basetemp, width, python=python)
    returncode: int | None = None
    output = ""
    error = ""
    try:
        returncode, output = (runner or _run_pytest)(argv, target, directory / LOG_FILE_NAME)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        error = f"run_failed:{type(exc).__name__}"
    finally:
        shutil.rmtree(basetemp, ignore_errors=True)
    outcome, reason = (OUTCOME_FAILED, error) if error else classify_run(returncode, output)
    stamped: str | None = None
    stamp_error = ""
    if outcome == OUTCOME_MERGED:
        try:
            from . import test_impact_recorder

            stamped = test_impact_recorder.stamp_recorded_head(target)
        except Exception as exc:  # noqa: BLE001 -- the merged map stands; the receipt names it
            stamp_error = f"recorded_head_failed:{type(exc).__name__}"
    receipt: dict[str, Any] = {
        "schema_id": RECEIPT_SCHEMA_ID,
        "key": key,
        "trigger": trigger,
        "started_at": started_at,
        "finished_at": _now(),
        "exit_code": returncode,
        "outcome": outcome,
        "reason": reason,
        "workers": width,
        "argv": list(argv),
        "head_at_start": head_at_start,
        "head_at_end": _select.head_commit(target),
        "map_sha256_before": map_before,
        "map_sha256_after": _file_sha256(map_path),
        "tests": _recorded_tests(map_path) if outcome == OUTCOME_MERGED else None,
        "recorded_head": stamped,
        "basetemp": str(basetemp),
        "basetemp_removed": not basetemp.exists(),
        "log": str(directory / LOG_FILE_NAME),
        "output_tail": output[-RECEIPT_TAIL_CHARS:],
        **dict(extra or {}),
    }
    if stamp_error:
        receipt["recorded_head_error"] = stamp_error
    _write_json(directory / RECEIPT_FILE_NAME, receipt)
    return receipt


# -- status and the operator recipe's CLI ------------------------------------------------


def status(root: Path | str) -> dict[str, Any]:
    """The current key, pending markers (newest first) and the last receipt; read-only."""
    target = Path(root)
    current: dict[str, Any]
    try:
        key, head, invalidators = refresh_key(target)
        current = {"key": key, "head": head, "invalidator_digest": invalidators}
    except (_select.SelectionError, OSError) as exc:
        current = {"error": f"refresh_key_unavailable:{type(exc).__name__}"}
    receipt = _read_json(refresh_directory(target) / RECEIPT_FILE_NAME)
    if receipt is not None:
        receipt.pop("output_tail", None)
        receipt.pop("argv", None)
    pending = [marker for _path, marker in _pending(target)]
    return {
        "schema_id": STATUS_SCHEMA_ID,
        "current": current,
        "pending": pending[:MAX_STATUS_PENDING],
        "pending_count": len(pending),
        "running": any(marker.get("state") == STATE_RUNNING for marker in pending),
        "last_receipt": receipt,
    }


def _repo_top(path: Path) -> Path:
    try:
        text = _select._git(path, ["rev-parse", "--show-toplevel"]).decode("utf-8", "replace")
    except _select.SelectionError:
        return path.resolve()
    return Path(text.strip() or path).resolve()


def _hub_starts(_target: Callable[[], Any]) -> None:
    """The recipe process ends at once; the hub's recipe tool starts the drain itself."""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aiworkhub.test_impact_refresh",
        description="Enqueue (start) or read (status) the whole-suite test-impact map refresh.",
    )
    parser.add_argument("--action", choices=("start", "status"), default="status")
    parser.add_argument("--repo", default=".")
    args = parser.parse_args(argv)
    root = _repo_top(Path(args.repo))
    reply: dict[str, Any] = {"action": args.action, "repo": str(root)}
    code = 0
    if args.action == "start":
        request = request_refresh(root, OPERATOR_REASON, start=_hub_starts, force=True)
        request.pop("drain_scheduled", None)
        reply["request"] = request
        if not request.get("enqueued") and request.get("reason") != "already_enqueued":
            code = 2
    reply["status"] = status(root)
    sys.stdout.write(json.dumps(reply, sort_keys=True) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
