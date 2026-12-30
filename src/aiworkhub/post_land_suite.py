"""Background run of the project's whole test suite on HEAD (NF-2026-03186).

Accepted cards run only the tests selected for them, so a test nobody selected
can stay red on main. A repository that opts in (``.aiworkhub/config/
post_land_suite.json``) gets its configured commands run over the tracked files
of HEAD, in idle time, as ONE host job (``host_job``) on a detached tree of the
pinned commit:

* ``tick(root)`` is the reconciler's phase. It reads the config first (one stat
  when absent), then either advances the active run (resume a yielded or dead
  one, clean up a finished one) or starts a run when HEAD's tree id has no
  recorded finished run, HEAD's commit is older than ``settle_seconds`` and the
  repository is idle. It never raises into the scan.
* ``run(root, state)`` is the job's one ``run`` step. It executes the chunk plan
  chunk after chunk, appends one progress line per chunk, asks ``busy(root)``
  before every chunk and stops with status ``yielded`` when work arrived. The
  tick resumes the same host job later; chunks with a progress line are skipped.
  The record (``last.json``, the previous one kept as ``previous.json``) is
  written by the runner; the tick discards the tree once the job is terminal,
  because a job cannot discard the tree it is still running in.

Files under ``.aiworkhub/runtime/post_land_suite/``: ``run.json`` (tick-owned run
description, written before the job starts), ``progress.json`` (runner-owned
plan and per-chunk results), ``progress.jsonl``, ``logs/``, ``last.json``,
``previous.json``. The reconciler is one process per repository, so one in-process
lock is what keeps two ticks from starting two runs (ceiling: a second reconciler
process on the same repository; the upgrade is an exclusive-create marker).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import host_job, hub_resource_queue, platform_io, recipe_runner

SCHEMA_ID = "aiworkhub.post_land_suite.v1"
CONFIG_PARTS = (".aiworkhub", "config", "post_land_suite.json")
RUNTIME_PARTS = (".aiworkhub", "runtime", "post_land_suite")
CONFIG_MAX_BYTES = 64 * 1024
RUN_FILE = "run.json"
PROGRESS_FILE = "progress.json"
PROGRESS_LINES_FILE = "progress.jsonl"
LAST_FILE = "last.json"
PREVIOUS_FILE = "previous.json"
LOG_DIR = "logs"
STEP_NAME = "run"
# A host job gives its steps no path to this package: the step brings its own (NF-2026-03305).
_PACKAGE_PARENT = Path(__file__).resolve().parents[1]
_STEP_CODE = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module('aiworkhub.post_land_suite', run_name='__main__', alter_sys=True)"
)
READ_RETRIES = 5

DEFAULT_SETTLE_SECONDS = 300
DEFAULT_CHUNK_FILES = 40
MAX_CHUNK_FILES = 500
MAX_COMMANDS = 16
MAX_GLOBS = 32
MAX_FAILED_IDS = 200
MAX_RECORD_FILES = 200
MAX_ATTEMPTS = 5
BISECT_TIMEOUT_SECONDS = 1800.0
LOG_TAIL_BYTES = 512 * 1024
# A run.json without a job id this long after it was written lost its starter.
START_ORPHAN_SECONDS = 300.0
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

STATE_PASSED = "passed"
STATE_FAILED = "failed"
STATE_UNAVAILABLE = "unavailable"

_TICK_LOCK = threading.Lock()


# --- paths and small I/O ---------------------------------------------------------


def config_path(root: str | os.PathLike[str]) -> Path:
    return Path(root).joinpath(*CONFIG_PARTS)


def run_dir(root: str | os.PathLike[str]) -> Path:
    return Path(root).joinpath(*RUNTIME_PARTS)


def _write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    recipe_runner._write_status(path, data)


def _read_json(path: Path) -> dict[str, Any] | None:
    """The stored object; None when absent; ValueError when present but unreadable."""
    for attempt in range(READ_RETRIES):
        try:
            text = path.read_text(encoding="utf-8")
            break
        except FileNotFoundError:
            return None
        except OSError as exc:
            # Windows refuses a read while the writer's os.replace is in flight.
            if attempt == READ_RETRIES - 1:
                raise ValueError(f"post_land_suite_unreadable:{path.name}:{type(exc).__name__}") from exc
            time.sleep(0.05)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"post_land_suite_not_an_object:{path.name}")
    return data


def _read_json_or_none(path: Path) -> dict[str, Any] | None:
    try:
        return _read_json(path)
    except ValueError:
        return None


# --- configuration ---------------------------------------------------------------


def load_config(root: str | os.PathLike[str]) -> tuple[dict[str, Any] | None, str]:
    """``(config, "")`` or ``(None, reason)``: unreadable or invalid means off, with the cause.

    A missing file costs one ``stat``. The shape is the one module-level
    docstring names; every refusal carries a stable ``cause[:detail]`` reason.
    """
    path = config_path(root)
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return None, "config_absent"
    except OSError:
        return None, "config_unreadable"
    if size > CONFIG_MAX_BYTES:
        return None, "config_too_large"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "config_unreadable"
    if not isinstance(data, Mapping):
        return None, "config_unreadable"
    return _parse_config(data)


def _number(value: object, default: float, low: float, high: float, label: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ValueError(f"config_invalid:{label}")
    return value


def _parse_config(data: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str]:
    raw = data.get("commands")
    if raw is None or raw == []:
        return None, "no_commands"
    try:
        if not isinstance(raw, list) or len(raw) > MAX_COMMANDS:
            raise ValueError("config_invalid:commands")
        commands: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, Mapping):
                raise ValueError("config_invalid:command_not_an_object")
            name = item.get("name")
            if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
                raise ValueError(f"config_invalid:command_name:{str(name)[:64]}")
            if any(entry["name"] == name for entry in commands):
                raise ValueError(f"config_invalid:command_duplicate:{name}")
            command: dict[str, Any] = {"name": name, "argv": host_job.validate_argv(item.get("argv"), step=name)}
            if item.get("files") is not None:
                globs = item["files"]
                if (not isinstance(globs, list) or not globs or len(globs) > MAX_GLOBS
                        or not all(isinstance(g, str) and g.strip() for g in globs)):
                    raise ValueError(f"config_invalid:files:{name}")
                command["files"] = list(globs)
            if item.get("resources") is not None:
                try:
                    command["resources"] = hub_resource_queue.resource_request(item["resources"]).as_record()
                except hub_resource_queue.ResourceQueueError as exc:
                    raise ValueError(f"config_invalid:resources:{name}:{exc}"[:200]) from exc
            commands.append(command)
        settle = _number(data.get("settle_seconds"), DEFAULT_SETTLE_SECONDS, 0, 7 * 86400, "settle_seconds")
        chunk = int(_number(data.get("chunk_files"), DEFAULT_CHUNK_FILES, 1, MAX_CHUNK_FILES, "chunk_files"))
    except host_job.HostJobError as exc:  # the argv check's own stable code, under this module's prefix
        return None, f"config_invalid:{exc}"[:200]
    except ValueError as exc:
        return None, str(exc)[:200]
    return {"commands": commands, "settle_seconds": settle, "chunk_files": chunk}, ""


def _job_resources(commands: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The largest declaration of each key, only when every command declared one."""
    declared = [c["resources"] for c in commands if "resources" in c]
    if not declared or len(declared) != len(commands):
        return None  # an undeclared command holds cpu_heavy exclusively
    return {key: max(item[key] for item in declared) for key in hub_resource_queue.REQUEST_KEYS}


# --- idleness --------------------------------------------------------------------


def busy_reason(root: str | os.PathLike[str]) -> str | None:
    """Why the repository is not idle, or None. Unknown is busy, never idle.

    Reads the task store read-only and the accept job directories; never
    ``ProcessManager.status()`` (it finalizes workers inline and stalls a scan).
    """
    from . import accept_job, sqlite_readonly, task_store

    base = Path(root)
    try:
        for job_file in sorted((base / accept_job.JOB_ROOT).glob(f"*/{accept_job.JOB_FILE}")):
            if accept_job.job_in_flight(job_file.parent):
                return "accept_in_flight"
        readiness = task_store.storage_readiness(base, integrity_check=False)
        if not readiness.ready:
            return f"task_store_not_ready:{readiness.reason}"[:120]
        conn = sqlite_readonly.connect_readonly(Path(readiness.canonical_db))
        try:
            rows = conn.execute(
                "SELECT task_id, runner, topic, status, worker_status, card_json, archived_at FROM tasks"
            ).fetchall()
        finally:
            conn.close()
        keys = ("task_id", "runner", "topic", "status", "worker_status", "card_json", "archived_at")
        for row in rows:
            if task_store.canonical_status(dict(zip(keys, tuple(row)))) == "processing":
                return "card_processing"
    except Exception as exc:  # noqa: BLE001 -- an unreadable store is busy, never idle
        return f"idle_unknown:{type(exc).__name__}"
    return None


def busy(root: str | os.PathLike[str]) -> bool:
    """True while a card is in processing, an accept job is in flight, or idleness is unknown."""
    return busy_reason(root) is not None


# --- git -------------------------------------------------------------------------


def _git_text(cwd: Path, args: Sequence[str], phase: str) -> str:
    result = host_job._git(["git", *args], cwd, phase=f"post_land_suite_{phase}")
    if result.returncode != 0:
        raise RuntimeError(f"post_land_suite_git_failed:{phase}:{result.returncode}")
    return str(result.stdout or "")


def _tracked_files(tree: Path, globs: Sequence[str]) -> list[str]:
    """The tracked files of ``tree`` matching any glob (``fnmatch`` semantics), sorted.

    A name that starts with ``-`` gets a ``./`` prefix: the command must read a path, not an option.
    """
    names = [n for n in _git_text(tree, ["ls-files", "-z"], "ls_files").split("\0") if n]
    matched = (n for n in names if any(fnmatch.fnmatchcase(n, g) for g in globs))
    return sorted(f"./{n}" if n.startswith("-") else n for n in matched)


# --- the runner (the host job's one step) ----------------------------------------


def _new_command_state() -> dict[str, Any]:
    return {"state": None, "reason": "", "chunks": None, "done": 0, "files_total": 0,
            "failed_chunks": 0, "failed_ids": [], "failed_ids_omitted": 0,
            "files": [], "files_omitted": 0, "seconds": 0.0}


def _extend_bounded(cstate: dict[str, Any], key: str, items: Sequence[str], cap: int) -> None:
    held: list[str] = cstate[key]
    for item in items:
        if item in held:
            continue
        if len(held) < cap:
            held.append(item)
        else:
            cstate[f"{key}_omitted"] += 1


def _tail_text(path: Path) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - LOG_TAIL_BYTES))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _spawn_chunk(argv: Sequence[str], tree: Path, log_path: Path) -> int | None:
    """Run one argv in the tree, shell-free, output to ``log_path``; None when it cannot spawn."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = list(argv)
    command[0] = host_job._step_argv0(command[0], tree, tree)
    with open(log_path, "wb") as log:
        try:
            proc = subprocess.Popen(  # noqa: S603 - validated argv list, shell=False
                command, cwd=str(tree), shell=False, stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, close_fds=True, **platform_io.background_process_launch_kwargs(),
            )
        except OSError as exc:
            log.write(f"spawn_failed:{type(exc).__name__}:{exc}\n".encode("utf-8", errors="replace"))
            return None
    with proc:
        try:
            return int(proc.wait())
        except BaseException:
            platform_io.terminate_process_tree(proc.pid)
            proc.wait()
            raise


def _run_chunk(
    cmd: Mapping[str, Any], cstate: dict[str, Any], index: int, files: Sequence[str],
    tree: Path, directory: Path,
) -> None:
    from .validation_base_triage import failed_node_ids

    log_path = directory / LOG_DIR / f"{cmd['name']}-{index}.log"
    began = time.monotonic()
    rc = _spawn_chunk([*cmd["argv"], *files], tree, log_path)
    seconds = time.monotonic() - began
    ids: frozenset[str] | None = None
    if rc is not None and rc != 0:
        row = {"returncode": rc, "stdout_tail": _tail_text(log_path), "stderr_tail": "",
               "stdout_truncated": False}
        ids = failed_node_ids(row)
    if rc == 0:
        log_path.unlink(missing_ok=True)
    else:
        cstate["failed_chunks"] += 1
        if ids:
            _extend_bounded(cstate, "failed_ids", sorted(ids), MAX_FAILED_IDS)
        else:  # never a pass: the chunk's own files (or the command) are named
            cstate["reason"] = f"chunk_failed_without_ids:rc={rc}"
            _extend_bounded(cstate, "files", list(files), MAX_RECORD_FILES)
    cstate["seconds"] += seconds
    line = {"command": cmd["name"], "chunk": index, "files": list(files), "returncode": rc,
            "failed_ids": sorted(ids)[:MAX_FAILED_IDS] if ids else [], "seconds": round(seconds, 3)}
    with open(directory / PROGRESS_LINES_FILE, "a", encoding="utf-8") as lines:
        lines.write(json.dumps(line, sort_keys=True) + "\n")


def _record_entry(cstate: Mapping[str, Any]) -> dict[str, Any]:
    return {"state": cstate["state"] or STATE_UNAVAILABLE, "reason": cstate["reason"],
            "failed_ids": list(cstate["failed_ids"]), "failed_ids_omitted": cstate["failed_ids_omitted"],
            "files": list(cstate["files"]), "files_omitted": cstate["files_omitted"],
            "files_total": cstate["files_total"], "chunks": len(cstate["chunks"] or []),
            "seconds": round(float(cstate["seconds"]), 3)}


def _finalize(
    root: Path, run_rec: Mapping[str, Any], progress: Mapping[str, Any],
    on_new_failures: Callable[[Path, Any, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Write ``last.json`` (the old one becomes ``previous.json``); idempotent per tree id."""
    directory = run_dir(root)
    existing = _read_json_or_none(directory / LAST_FILE)
    if (existing is not None and existing.get("tree_id") == run_rec["tree_id"]
            and existing.get("commit") == run_rec["commit"]):
        return existing
    entries = {c["name"]: _record_entry(progress.get("commands", {}).get(c["name"]) or _new_command_state())
               for c in run_rec["commands"]}
    states = [e["state"] for e in entries.values()]
    overall = (STATE_FAILED if STATE_FAILED in states
               else STATE_UNAVAILABLE if STATE_UNAVAILABLE in states else STATE_PASSED)
    record = {
        "schema_id": SCHEMA_ID, "state": overall, "commit": run_rec["commit"],
        "tree_id": run_rec["tree_id"],
        "previous_commit": (existing or {}).get("commit") or run_rec.get("previous_commit"),
        "started_at": run_rec.get("started_at"),
        "finished_at": host_job._utcnow_iso(),
        "seconds": round(sum(e["seconds"] for e in entries.values()), 3),
        "commands": entries,
    }
    if existing is not None:
        _write_json(directory / PREVIOUS_FILE, existing)
    _write_json(directory / LAST_FILE, record)
    if on_new_failures is not None and any(e["failed_ids"] for e in entries.values()):
        try:
            on_new_failures(root, existing, record)
        except Exception:  # noqa: BLE001 -- the seam of the next card never fails a finished run
            pass
    return record


def run(
    root: str | os.PathLike[str], state_path: str | os.PathLike[str], *,
    tree: str | os.PathLike[str] | None = None,
    busy_fn: Callable[[Path], bool] | None = None,
    on_new_failures: Callable[[Path, Any, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Execute the remaining chunks in ``tree`` (default cwd); returns the progress.

    Sequential by design: a suite's tests share the tree and the job holds the
    hub's cpu_heavy lease, so chunks run one after another. Stops with status
    ``yielded`` when ``busy_fn(root)`` holds before a chunk; ``finished`` when
    every command has a state and the record is written.
    """
    base = Path(root).resolve()
    state_file = Path(state_path)
    run_rec = _read_json(state_file)
    if run_rec is None:
        raise ValueError("post_land_suite_run_record_missing")
    directory = state_file.parent
    progress_file = directory / PROGRESS_FILE
    work_tree = Path(tree) if tree is not None else Path.cwd()
    progress = _read_json(progress_file) or {"commands": {}}
    progress.update(status="running", tree=str(work_tree))
    is_busy = busy_fn if busy_fn is not None else busy
    chunk_size = int(run_rec.get("chunk_files") or DEFAULT_CHUNK_FILES)
    for cmd in run_rec["commands"]:
        cstate = progress["commands"].setdefault(cmd["name"], _new_command_state())
        if cstate["state"] is not None:
            continue
        if cstate["chunks"] is None:  # the plan is computed once and survives a resume
            if "files" in cmd:
                files = _tracked_files(work_tree, cmd["files"])
                cstate["chunks"] = [files[i:i + chunk_size] for i in range(0, len(files), chunk_size)]
                cstate["files_total"] = len(files)
                if not files:  # an empty match is never a pass
                    cstate.update(state=STATE_UNAVAILABLE, reason="no_files_matched")
            else:
                cstate["chunks"] = [[]]
            _write_json(progress_file, progress)
            if cstate["state"] is not None:
                continue
        while cstate["done"] < len(cstate["chunks"]):
            if is_busy(base):
                progress["status"] = "yielded"
                _write_json(progress_file, progress)
                return progress
            index = cstate["done"]
            _run_chunk(cmd, cstate, index, cstate["chunks"][index], work_tree, directory)
            cstate["done"] = index + 1
            _write_json(progress_file, progress)
        cstate["state"] = STATE_FAILED if cstate["failed_chunks"] else STATE_PASSED
        _write_json(progress_file, progress)
    _finalize(base, run_rec, progress, on_new_failures)
    progress["status"] = "finished"
    _write_json(progress_file, progress)
    return progress


# --- the tick (the reconciler's phase) -------------------------------------------


def tick(root: str | os.PathLike[str], *, now: float | None = None) -> dict[str, Any]:
    """One reconciler phase: advance or start the post-land run. Never raises."""
    try:
        base = Path(root).resolve()
        config, reason = load_config(base)
        if config is None:
            return {"state": "off", "reason": reason}
        if not _TICK_LOCK.acquire(blocking=False):
            return {"state": "busy", "reason": "tick_in_progress"}
        try:
            when = time.time() if now is None else float(now)
            run_rec = _read_json(run_dir(base) / RUN_FILE)
            if run_rec is not None:
                return _advance(base, run_rec, when)
            return _maybe_start(base, config, when)
        finally:
            _TICK_LOCK.release()
    except Exception as exc:  # noqa: BLE001 -- a scan must never fail on this phase
        return {"state": "error", "reason": f"{type(exc).__name__}:{exc}"[:200]}


def _step(run_rec: Mapping[str, Any]) -> dict[str, Any]:
    step: dict[str, Any] = {"name": STEP_NAME, "argv": list(run_rec["step_argv"])}
    if run_rec.get("resources") is not None:
        step["resources"] = run_rec["resources"]
    return step


def _maybe_start(root: Path, config: Mapping[str, Any], now: float) -> dict[str, Any]:
    oid = host_job.resolve_commit(root, "HEAD")
    tree_id = _git_text(root, ["rev-parse", "--verify", "--quiet", f"{oid}^{{tree}}"], "tree_id").strip()
    directory = run_dir(root)
    last = _read_json(directory / LAST_FILE)
    if last is not None and last.get("tree_id") == tree_id:
        return {"state": "idle", "reason": "tree_already_run", "tree_id": tree_id}
    committed = int(_git_text(root, ["show", "-s", "--format=%ct", oid], "commit_time").strip())
    if now - committed < float(config["settle_seconds"]):
        return {"state": "settling", "reason": "head_commit_too_recent", "commit": oid}
    why = busy_reason(root)
    if why is not None:
        return {"state": "busy", "reason": why}
    run_path = directory / RUN_FILE
    run_rec: dict[str, Any] = {
        "schema_id": SCHEMA_ID, "commit": oid, "tree_id": tree_id,
        "previous_commit": (last or {}).get("commit"), "started_at": host_job._utcnow_iso(),
        "started_epoch": now, "attempts": 1, "job_id": None,
        "commands": config["commands"], "chunk_files": config["chunk_files"],
        "resources": _job_resources(config["commands"]),
        "step_argv": [sys.executable, "-P", "-c", _STEP_CODE, str(_PACKAGE_PARENT), "run",
                      "--repo", str(root), "--state", str(run_path)],
    }
    for stale in (PROGRESS_FILE, PROGRESS_LINES_FILE):
        (directory / stale).unlink(missing_ok=True)
    shutil.rmtree(directory / LOG_DIR, ignore_errors=True)
    _write_json(run_path, run_rec)  # before the job starts: the runner reads it
    try:
        reply = host_job.start(root, [_step(run_rec)], commit=oid)
    except Exception:
        run_path.unlink(missing_ok=True)  # nothing started: the next tick tries again
        raise
    run_rec["job_id"] = reply["job_id"]
    _write_json(run_path, run_rec)
    return {"state": "started", "job_id": reply["job_id"], "commit": oid, "tree_id": tree_id}


def _advance(root: Path, run_rec: dict[str, Any], now: float) -> dict[str, Any]:
    directory = run_dir(root)
    job_id = run_rec.get("job_id")
    if not job_id:
        if now - float(run_rec.get("started_epoch") or 0) < START_ORPHAN_SECONDS:
            return {"state": "active", "reason": "starting"}
        (directory / RUN_FILE).unlink(missing_ok=True)  # its starter died before naming a job
        return {"state": "abandoned", "reason": "run_without_job"}
    try:
        job_state = str(host_job.status(root, job_id).get("state") or "")
    except host_job.HostJobError:
        job_state = host_job.STATE_LOST
    if job_state not in host_job.TERMINAL_STATES:
        return {"state": "active", "job_id": job_id, "job_state": job_state}
    progress = _read_json_or_none(directory / PROGRESS_FILE) or {"commands": {}}
    if progress.get("status") == "finished":
        return _complete(root, run_rec)
    if busy(root):  # yielded or died: wait for idle, then resume
        return {"state": "yielded", "job_id": job_id, "reason": "busy"}
    # Only a run that died uses up an attempt; one that stepped aside for work does not.
    yielded = progress.get("status") == "yielded"
    if not yielded and int(run_rec.get("attempts") or 1) >= MAX_ATTEMPTS:
        for cmd in run_rec["commands"]:  # never an endless resume loop, never a pass
            cstate = progress["commands"].setdefault(cmd["name"], _new_command_state())
            if cstate["state"] is None:
                cstate.update(state=STATE_UNAVAILABLE, reason="run_attempts_exhausted")
        _finalize(root, run_rec, progress)
        return _complete(root, run_rec)
    if yielded:  # a resumed runner that dies before its first write must count as a death
        _write_json(directory / PROGRESS_FILE, {**progress, "status": "resuming"})
    return _resume(root, run_rec, died=not yielded)


def _resume(root: Path, run_rec: dict[str, Any], *, died: bool) -> dict[str, Any]:
    path = run_dir(root) / RUN_FILE
    fresh = False
    try:
        reply = host_job.start(root, resume_job_id=run_rec["job_id"], resume_from=STEP_NAME)
    except host_job.HostJobError as exc:
        if exc.reason != "host_job_tree_missing":
            raise
        # The tree is gone: a new job on the SAME pinned commit; the plan and progress stay.
        reply = host_job.start(root, [_step(run_rec)], commit=run_rec["commit"])
        fresh = True
    run_rec["job_id"] = reply["job_id"]
    run_rec["attempts"] = int(run_rec.get("attempts") or 1) + int(died)
    _write_json(path, run_rec)
    return {"state": "resumed", "job_id": reply["job_id"], "fresh_tree": fresh,
            "commit": run_rec["commit"]}


def _complete(root: Path, run_rec: Mapping[str, Any]) -> dict[str, Any]:
    """The job is terminal and the record is written: discard the tree, end the run."""
    directory = run_dir(root)
    discard = "discarded"
    try:
        host_job.discard_tree(root, str(run_rec["job_id"]))
    except Exception as exc:  # noqa: BLE001 -- named, never a reason to keep the run open
        discard = f"discard_failed:{type(exc).__name__}"[:80]
    (directory / RUN_FILE).unlink(missing_ok=True)
    (directory / PROGRESS_FILE).unlink(missing_ok=True)
    return {"state": "finished", "commit": run_rec["commit"], "tree_id": run_rec["tree_id"],
            "tree": discard}


# --- naming the guilty commit ------------------------------------------------------


WAKE_SOURCE = "post_land_suite"
# The class posix_card_replay wakes with: a failure the manager has to look at.
WAKE_SUBSTATUS = "blocked"
WAKE_MAX_IDS = 20
WAKE_SCAN_COMMITS = 50
_SHORT_SHA = 12


def _fresh_ids(previous: Any, record: Mapping[str, Any]) -> dict[str, list[str]]:
    """Per command, the red ids that were not red in the previous run."""
    before = (previous or {}).get("commands") or {}
    fresh: dict[str, list[str]] = {}
    for name, entry in record["commands"].items():
        known = set((before.get(name) or {}).get("failed_ids") or ())
        new = [node for node in entry["failed_ids"] if node not in known]
        if new:
            fresh[name] = new
    return fresh


def _bisect_fresh(
    root: Path, run_rec: Mapping[str, Any], fresh: Mapping[str, Sequence[str]], record: Mapping[str, Any]
) -> dict[str, Any]:
    from . import post_land_bisect

    reports: dict[str, Any] = {}
    for cmd in run_rec["commands"]:
        ids = fresh.get(cmd["name"])
        if not ids or "files" not in cmd:  # only a command with files takes test ids as arguments
            continue

        def run_ids(commit: str, nodes: Sequence[str], argv: Sequence[str] = cmd["argv"]) -> dict[str, str]:
            return post_land_bisect.run_ids_in_tree(root, commit, nodes, argv, BISECT_TIMEOUT_SECONDS)

        reports[cmd["name"]] = post_land_bisect.attribute(
            root, good_commit=str(record["previous_commit"]), bad_commit=record["commit"],
            failed_ids=ids, run_ids=run_ids,
        )
    return reports


def _guilty_entries(reports: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    entries: list[Mapping[str, Any]] = []
    for report in reports.values():
        guilty = report.get("guilty") if isinstance(report, Mapping) else None
        entries.extend(e for e in (guilty if isinstance(guilty, list) else ()) if isinstance(e, Mapping))
    return entries


def _file_first_run_needfix(root: Path, record: Mapping[str, Any], ids: Sequence[str]) -> dict[str, Any]:
    """The first run has no earlier run to blame: one NeedFix lists its red tests."""
    from . import post_land_bisect

    commit = str(record["commit"])
    return post_land_bisect._file_needfix(root, {
        "repo": str(root), "sha": commit, "subject": "", "task_id": None, "request_id": None,
        "failing_ids": list(ids),
        "title": f"post-land suite: first run is red, {len(ids)} test(s)",
        "description": (
            f"The first whole-suite run (commit {commit}) found these tests red; no earlier run"
            " exists to say which commit broke them:\n\n" + "\n".join(f"- {node}" for node in ids)
        ),
    })


def _wake_subject(
    root: Path, record: Mapping[str, Any], guilty: Sequence[Mapping[str, Any]]
) -> tuple[str, Mapping[str, Any]] | None:
    """The card to wake the manager on: a guilty commit's, the tested commit's, the newest in range."""
    from . import post_land_bisect, task_store

    def card_of(task_id: str) -> Mapping[str, Any] | None:
        if not task_id:
            return None
        card = task_store.get_task(root, task_id)
        return card if isinstance(card, Mapping) else None

    for entry in guilty:
        task_id = str(entry.get("task_id") or "").strip()
        card = card_of(task_id)
        if card is not None:
            return task_id, card
    commit, previous = str(record["commit"]), record.get("previous_commit")
    listing = post_land_bisect._git(
        ["git", "rev-list", "--first-parent", f"--max-count={WAKE_SCAN_COMMITS}",
         f"{previous}..{commit}" if previous else commit],
        root, phase="post_land_suite_wake",
    )
    shas = [commit]  # the tested commit first, then the newest of the range
    if listing is not None and listing.returncode == 0:
        shas += [s for s in (line.strip() for line in (listing.stdout or "").splitlines()) if s and s != commit]
    for sha in shas:
        task_id = str(post_land_bisect._commit_info(root, sha).get("task_id") or "").strip()
        card = card_of(task_id)
        if card is not None:
            return task_id, card
    return None


def _wake_facts(
    record: Mapping[str, Any], ids: Sequence[str], guilty: Sequence[Mapping[str, Any]], needfix_id: Any
) -> str:
    """What the manager reads in the wait reply (the wake's ``event_id``): the run, not a search."""
    shown = list(ids[:WAKE_MAX_IDS])
    prev = str(record.get("previous_commit") or "")
    parts = [
        f"post_land_suite {record.get('state')}: range {prev[:_SHORT_SHA] or 'first-run'}.."
        f"{str(record['commit'])[:_SHORT_SHA]}",
        f"new failing tests ({len(ids)}): " + "; ".join(shown)
        + (f"; +{len(ids) - len(shown)} not shown" if len(ids) > len(shown) else ""),
    ]
    if guilty:
        parts.append("guilty: " + ", ".join(
            f"{str(g.get('sha') or '')[:_SHORT_SHA]} {g.get('needfix_id') or 'no-needfix'}" for g in guilty))
    if needfix_id:
        parts.append(f"needfix: {needfix_id}")
    parts.append("all failing ids: " + "/".join((*RUNTIME_PARTS, LAST_FILE)))
    return " | ".join(parts).replace("\x00", "")


def _wake_connection(root: Path) -> Any:
    """A writer on the canonical store; the repository root is explicit, no AIWORKHUB_* needed."""
    from . import task_store

    return task_store._connect(task_store.canonical_db_path(root))


def _enqueue_red_run_wake(root: Path, task_id: str, card: Mapping[str, Any], record: Mapping[str, Any],
                          facts: str) -> bool:
    """One manager callback per run (commit + tree id), in its own decision-outcome episode.

    That episode keeps it apart from the card's review wakes: neither deduplicates or
    supersedes the other, and it stays deliverable after the card is finished.
    """
    from . import callback_store

    run_key = f"{record['commit']}:{record['tree_id']}"
    conn = _wake_connection(root)
    try:
        callback_store.init_db(conn)
        thread = str(callback_store.read_origin_thread(conn, task_id) or card.get("origin_thread_id") or "").strip()
        return bool(callback_store.enqueue_callback(
            conn, task_id, thread, callback_store.resolve_callback_transition(WAKE_SUBSTATUS),
            provider=str(card.get("coordinator_provider") or "").strip().lower(),
            episode_id=callback_store.decision_outcome_episode(WAKE_SOURCE, run_key),
            event_id=facts, request_id=run_key,
        ))
    finally:
        conn.close()


def _wake_manager(
    root: Path, previous: Any, record: Mapping[str, Any],
    fresh: Mapping[str, Sequence[str]], reports: Mapping[str, Any],
) -> dict[str, Any]:
    """Tell the manager about a red run; the outcome is ``last.json``'s ``wake``. Never raises."""
    outcome: dict[str, Any] = {"sent": False, "task_id": None, "reason": ""}
    try:
        ids = sorted({node for nodes in fresh.values() for node in nodes})
        if record.get("state") != STATE_FAILED:
            outcome["reason"] = "not_red"
        elif not ids:
            outcome["reason"] = "no_new_failures"  # a green run, or only the previous run's failures
        else:
            guilty = _guilty_entries(reports)
            needfix_id = None
            if previous is None:
                filed = _file_first_run_needfix(root, record, ids)
                needfix_id = filed.get("id") if filed.get("ok") else None
                outcome["needfix_id"] = needfix_id
                if not filed.get("ok"):
                    outcome["needfix_error"] = str(filed.get("error") or "")
            subject = _wake_subject(root, record, guilty)
            if subject is None:
                outcome["reason"] = "no_subject_card"
            else:
                task_id, card = subject
                outcome["task_id"] = task_id
                sent = _enqueue_red_run_wake(root, task_id, card, record,
                                             _wake_facts(record, ids, guilty, needfix_id))
                outcome.update(sent=sent, reason="enqueued" if sent else "not_enqueued")
    except Exception as exc:  # noqa: BLE001 -- the finished run stays finished; the cause is recorded
        outcome["sent"] = False
        outcome["reason"] = "wake_failed"
        outcome["error"] = type(exc).__name__
    return outcome


def _name_guilty(root: Path, previous: Any, record: dict[str, Any]) -> None:
    """Bisect each newly red test to the landed commit that broke it, then wake the manager.

    NF-2026-03293 files one NeedFix per guilty commit (``post_land_bisect``); NF-2026-03381
    sends the one manager callback of the run. Only a command with ``files`` takes test ids
    as arguments. ``last.json`` keeps the bisect report under ``bisect`` and the wake under
    ``wake``; a failing bisect never prevents the wake.
    """
    fresh = _fresh_ids(previous, record)
    reports: dict[str, Any] = {}
    bisect_error = ""
    try:
        run_rec = _read_json(run_dir(root) / RUN_FILE)
        if record.get("previous_commit") and run_rec is not None:  # the first run has nothing to compare with
            reports = _bisect_fresh(root, run_rec, fresh, record)
    except Exception as exc:  # noqa: BLE001 -- the wake still goes out
        bisect_error = type(exc).__name__
    wake = _wake_manager(root, previous, record, fresh, reports)
    if bisect_error:
        wake["bisect_error"] = bisect_error
    _write_json(run_dir(root) / LAST_FILE, {**record, **({"bisect": reports} if reports else {}), "wake": wake})


# --- command line (the host job's step) ------------------------------------------


def _leave_server_environment() -> None:
    """Drop what the MCP server was started with, so the project's tests run as in a terminal.

    ``AIWORKHUB_REPO_ROOT`` and its siblings made hundreds of tests fail that are green for
    the owner (NF-2026-03305). This process exists only for the run, so its own environment
    is the one place that reaches the chunks and the bisect alike.
    """
    for name in [n for n in os.environ if n.upper().startswith("AIWORKHUB_")]:
        del os.environ[name]
    kept = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p and Path(p) != _PACKAGE_PARENT]
    os.environ.pop("PYTHONPATH", None)
    if kept:
        os.environ["PYTHONPATH"] = os.pathsep.join(kept)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aiworkhub.post_land_suite")
    sub = parser.add_subparsers(dest="command", required=True)
    runner = sub.add_parser("run", help="run the remaining chunks of the active run")
    runner.add_argument("--repo", required=True)
    runner.add_argument("--state", required=True)
    args = parser.parse_args(argv)
    _leave_server_environment()
    try:
        progress = run(args.repo, args.state, on_new_failures=_name_guilty)
    except Exception as exc:  # noqa: BLE001 -- a non-zero exit is the host job's failure signal
        print(f"post_land_suite_run_failed:{type(exc).__name__}:{exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": progress.get("status")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
