"""Replay an accepted card's validation tests on POSIX, in the background.

Cards are validated and accepted on the Windows host; a POSIX-only failure then
stays invisible until the release cut's ``wsl_tests`` step. After an accept
commit lands, :func:`schedule` queues one replay of that commit through the
operator recipe ``recipes.posix_replay.replay`` (WSL on Windows, native on a
POSIX host) with the card's own pytest validation files.

* Never blocks the accept: ``schedule`` only appends to a bounded per-repository
  queue and, when none is running, starts that repository's single worker
  thread. Replays of one repository run one at a time, in arrival order.
* Every replay leaves one record at
  ``.aiworkhub/runtime/posix_replay/<task_id>.json`` whose ``state`` is
  ``passed`` | ``failed`` (with failing ids) | ``unavailable`` (with a reason) |
  ``error``. ``unavailable`` is explicit, never a silent pass. While pending
  the record says ``queued``/``running`` with the owning pid; one whose process
  has exited reads back as ``interrupted`` (``replay_process_exited``).
* ``failed`` files one NeedFix through ``needfix_store.add_needfix`` with
  ``caused_by`` = the accepted outcome identity
  (``aiworkhub.accepted_outcome_identity.v1``) and enqueues a manager callback.
* The interpreter comes from the environment (``AIWORKHUB_POSIX_REPLAY_PYTHON``)
  or the repository config (``.aiworkhub/config/posix_replay.json`` key
  ``interpreter``), never from a hardcoded path; without one the record says
  ``unavailable``/``interpreter_not_configured`` and nothing is spawned.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .platform_io import atomic_replace
from .recipes import _common, posix_replay

SCHEMA_ID = "aiworkhub.posix_card_replay.v1"
RECORD_DIR_PARTS = (".aiworkhub", "runtime", "posix_replay")
CONFIG_PARTS = (".aiworkhub", "config", "posix_replay.json")
ENV_INTERPRETER = "AIWORKHUB_POSIX_REPLAY_PYTHON"
ENV_WSL_USER = "AIWORKHUB_POSIX_REPLAY_WSL_USER"
CONFIG_MAX_BYTES = 16384
# Bounded queue per repository: an accept burst beyond it is recorded as an
# explicit ``unavailable``/``replay_queue_full``, never silently dropped.
MAX_QUEUED_PER_REPO = 32
MAX_TESTS = 200
STATES = frozenset({"passed", "failed", "unavailable", "error"})
# Written by this process while a replay waits or runs; the queue is in memory
# only, so a record left pending by an exited process reads as interrupted.
PENDING_STATES = frozenset({"queued", "running"})
INTERRUPTED_STATE = "interrupted"
INTERRUPTED_REASON = "replay_process_exited"
CALLBACK_SUBSTATUS = "blocked"
NEEDFIX_TAG = "posix_card_replay"
_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$")
_COMMIT = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_EVENT_LIMIT = 100

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReplayRequest:
    repo: Path
    task_id: str
    request_id: str
    commit: str
    tests: tuple[str, ...]


_lock = threading.Lock()
_queues: dict[str, deque[ReplayRequest]] = {}
_workers: dict[str, threading.Thread] = {}


def _repo_key(repo: Path) -> str:
    return os.path.normcase(str(repo))


def record_path(repo: str | Path, task_id: str) -> Path:
    """``.aiworkhub/runtime/posix_replay/<task_id>.json`` under ``repo``."""
    if not _TASK_ID.fullmatch(str(task_id or "")):
        raise ValueError(f"invalid task_id for a replay record: {str(task_id)[:80]!r}")
    return Path(repo).joinpath(*RECORD_DIR_PARTS, f"{task_id}.json")


def read_record(repo: str | Path, task_id: str) -> dict[str, Any] | None:
    """The stored record; a pending one whose writer process is gone reads ``interrupted``.

    Read-only: the file is never rewritten here. A ``queued``/``running``
    record whose ``pid`` is measured dead returns as ``interrupted`` with
    reason ``replay_process_exited``; unknown liveness (``None``) leaves it as is.
    """
    try:
        data = json.loads(record_path(repo, task_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("state") in PENDING_STATES and _common.pid_is_alive(data.get("pid")) is False:
        return {**data, "state": INTERRUPTED_STATE, "reason": INTERRUPTED_REASON}
    return data


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_record(request: ReplayRequest, outcome: Mapping[str, Any]) -> Path:
    path = record_path(request.repo, request.task_id)
    record = {
        "schema_id": SCHEMA_ID,
        "task_id": request.task_id,
        "request_id": request.request_id,
        "commit": request.commit,
        "tests": list(request.tests),
        "recorded_at": _now(),
        **dict(outcome),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        atomic_replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return path


def validation_test_files(card: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The test paths the card's plain ``[python -m] pytest`` validation rows name."""
    from .process_launcher_validation import semantic_row_targets

    rows = card.get("validation") if isinstance(card, Mapping) else None
    if isinstance(rows, str):
        rows = [rows]
    found: list[str] = []
    for row in rows if isinstance(rows, Iterable) else ():
        for target in semantic_row_targets(row) or ():
            if target not in found:
                found.append(target)
    return tuple(found[:MAX_TESTS])


def resolve_interpreter(repo: str | Path) -> tuple[str | None, str, str]:
    """``(interpreter, wsl_user, source_or_reason)`` from environment, then repo config.

    ``interpreter`` is ``None`` when none is configured or the config is
    unreadable; the third item then names the reason.
    """
    env_python = os.environ.get(ENV_INTERPRETER, "").strip()
    env_user = os.environ.get(ENV_WSL_USER, "").strip()
    if env_python:
        return env_python, env_user or posix_replay.NO_VALUE, "environment"
    path = Path(repo).joinpath(*CONFIG_PARTS)
    if not path.exists():
        return None, posix_replay.NO_VALUE, "interpreter_not_configured"
    try:
        if path.stat().st_size > CONFIG_MAX_BYTES:
            return None, posix_replay.NO_VALUE, "config_too_large"
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, posix_replay.NO_VALUE, "config_unreadable"
    if not isinstance(config, Mapping):
        return None, posix_replay.NO_VALUE, "config_unreadable"
    interpreter = str(config.get("interpreter") or "").strip()
    user = env_user or str(config.get("wsl_user") or "").strip() or posix_replay.NO_VALUE
    if not interpreter:
        return None, user, "interpreter_not_configured"
    return interpreter, user, "repository_config"


def schedule(
    repo: str | Path,
    task_id: str,
    request_id: str,
    commit: str,
    tests: Iterable[str],
) -> dict[str, Any]:
    """Queue one background replay of ``commit``; never waits for it.

    Replays of one repository run one at a time in arrival order. A request
    that cannot run (no test file, queue full) is recorded at once as
    ``unavailable`` with its reason.
    """
    root = Path(repo).resolve()
    sha = str(commit or "").strip().lower()
    if not _TASK_ID.fullmatch(str(task_id or "")):
        return {"scheduled": False, "reason": "invalid_task_id"}
    if not _COMMIT.fullmatch(sha):
        return {"scheduled": False, "reason": "invalid_commit"}
    request = ReplayRequest(root, str(task_id), str(request_id or ""), sha, tuple(tests)[:MAX_TESTS])
    if not request.tests:
        _write_record(request, {"state": "unavailable", "reason": "no_validation_test_files"})
        return {"scheduled": False, "reason": "no_validation_test_files"}
    key = _repo_key(root)
    with _lock:
        queue = _queues.setdefault(key, deque())
        if len(queue) >= MAX_QUEUED_PER_REPO:
            full = True
        else:
            full = False
            # Recorded before the append so the worker's "running" can never
            # be overwritten by this "queued".
            _write_record(request, {"state": "queued", "pid": os.getpid()})
            queue.append(request)
            if key not in _workers:
                worker = threading.Thread(
                    target=_drain_queue,
                    args=(key,),
                    name=f"aiworkhub-posix-replay-{root.name}",
                    # Deliberately a daemon: a non-daemon replay would hold MCP
                    # server exit for minutes; a lost one reads as "interrupted".
                    daemon=True,
                )
                # Registered only once started: a failed start() must not leave
                # a dead worker that blocks every later replay of this repo.
                worker.start()
                _workers[key] = worker
        depth = len(queue)
    if full:
        _write_record(request, {"state": "unavailable", "reason": "replay_queue_full"})
        return {"scheduled": False, "reason": "replay_queue_full"}
    return {"scheduled": True, "queued": depth}


def schedule_after_accept(
    repo: str | Path,
    task_id: str,
    request_id: str,
    commit: Mapping[str, Any] | None,
    card: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Schedule the replay of an accept's own commit; a no-op without one.

    Only a ``committed`` commit reply with a ``sha`` names an accept commit;
    a skipped, failed or hand-promotion commit schedules nothing.
    """
    if not isinstance(commit, Mapping) or commit.get("state") != "committed":
        return {"scheduled": False, "reason": "no_accept_commit"}
    sha = str(commit.get("sha") or "")
    if not sha:
        return {"scheduled": False, "reason": "no_accept_commit"}
    return schedule(repo, task_id, request_id, sha, validation_test_files(card))


def schedule_accept_commit(
    task_id: str,
    request_id: str,
    commit: Any,
    card: Any,
    *,
    repo: str | Path | None = None,
) -> dict[str, Any]:
    """:func:`schedule_after_accept` for an accept reply: never waits, never raises.

    The accept already landed and its reply is not changed. ``repo`` binds the
    replay to that repository; ``None`` keeps the process repo.
    """
    try:
        if repo is None:
            from . import core

            repo = core.repo_root()
        return schedule_after_accept(
            Path(repo), str(task_id or ""), str(request_id or ""), commit, card
        )
    except Exception as exc:  # noqa: BLE001 -- a replay is a courtesy, never a gate
        return {"scheduled": False, "reason": f"schedule_failed:{type(exc).__name__}"}


def wait_idle(repo: str | Path | None = None, timeout: float = 60.0) -> bool:
    """Join the worker of ``repo`` (every repository when ``None``); ``True`` when idle."""
    with _lock:
        if repo is None:
            workers = list(_workers.values())
        else:
            worker = _workers.get(_repo_key(Path(repo).resolve()))
            workers = [worker] if worker is not None else []
    for worker in workers:
        worker.join(timeout)
    return not any(worker.is_alive() for worker in workers)


def _drain_queue(key: str) -> None:
    while True:
        with _lock:
            queue = _queues.get(key)
            if not queue:
                _queues.pop(key, None)
                _workers.pop(key, None)
                return
            request = queue.popleft()
        try:
            _run_one(request)
        except Exception:  # noqa: BLE001 -- one bad replay never stops the queue
            _log.exception("posix replay of %s failed to record", request.task_id)


def _run_one(request: ReplayRequest) -> dict[str, Any]:
    # Written before the replay starts; the terminal record below overwrites it.
    # Only a progress marker, so a failed write never drops the replay itself.
    try:
        _write_record(request, {"state": "running", "pid": os.getpid()})
    except OSError:
        _log.exception("posix replay of %s could not record running", request.task_id)
    interpreter, user, source = resolve_interpreter(request.repo)
    if interpreter is None:
        return _finish(request, {"state": "unavailable", "reason": source})
    try:
        result = posix_replay.replay(
            request.commit, " ".join(request.tests), interpreter, user, repo=request.repo
        )
    except Exception as exc:  # noqa: BLE001 -- recorded as an error, never a pass
        result = {"state": "error", "reason": f"replay_raised:{type(exc).__name__}"}
    if not isinstance(result, Mapping):
        result = {"state": "error", "reason": "replay_invalid_reply"}
    state = str(result.get("state") or "")
    outcome: dict[str, Any] = {
        "state": state if state in STATES else "error",
        "interpreter": interpreter,
        "interpreter_source": source,
        "platform": result.get("platform"),
        "failing_tests": list(result.get("failing_tests") or [])[: posix_replay.MAX_FAILING_TESTS],
        "counts": {
            key: result.get(key, 0) for key in ("passed", "failed", "skipped", "errors")
        },
        "tail": str(result.get("tail") or "")[-posix_replay.TAIL_CHARS :],
        "duration_seconds": result.get("duration_seconds"),
    }
    if state not in STATES:
        outcome["reason"] = f"unknown_replay_state:{state[:40]}"
    elif result.get("reason"):
        outcome["reason"] = str(result["reason"])[:200]
    if outcome["state"] == "failed":
        outcome["needfix"] = _file_needfix(request, outcome)
        outcome["callback_enqueued"] = _wake_manager(request)
    return _finish(request, outcome)


def _finish(request: ReplayRequest, outcome: dict[str, Any]) -> dict[str, Any]:
    _write_record(request, outcome)
    return outcome


def _accepted_identity(repo: Path, repo_id: str, task_id: str, request_id: str) -> dict[str, Any] | None:
    """The canonical accepted-outcome identity of ``(task_id, request_id)``, else ``None``."""
    from . import sdlc_outcome_metrics, task_store

    found: dict[str, Any] | None = None
    for event in task_store.get_task_events(repo, task_id, limit=_EVENT_LIMIT) or ():
        if not isinstance(event, Mapping):
            continue
        identity = sdlc_outcome_metrics.accepted_outcome_identity(
            {**event, "task_id": task_id}, repo_id
        )
        if identity is not None and identity.get("request_id") == request_id:
            found = identity
    return found


def _file_needfix(request: ReplayRequest, outcome: Mapping[str, Any]) -> dict[str, Any]:
    """One NeedFix caused by the accepted outcome; a filing failure is reported, never raised."""
    from . import needfix_store, task_store

    try:
        readiness = task_store.storage_readiness(request.repo)
        if not readiness.ready:
            return {"ok": False, "error": "task_store_not_ready"}
        repo_id = str(readiness.repo_id)
        identity = _accepted_identity(request.repo, repo_id, request.task_id, request.request_id)
        if identity is None:
            return {"ok": False, "error": "accepted_outcome_identity_unavailable"}

        def verify(candidate: Mapping[str, Any]) -> Mapping[str, Any] | None:
            current = _accepted_identity(
                request.repo, repo_id, str(candidate.get("task_id") or ""),
                str(candidate.get("request_id") or ""),
            )
            if current is None or current != dict(candidate):
                return None
            return {**current, "outcome": "accepted"}

        failing = list(outcome.get("failing_tests") or [])
        row = needfix_store.add_needfix(
            request.repo,
            title=f"POSIX replay failed after accepting {request.task_id}",
            description=(
                f"The validation tests of {request.task_id} were green on the accepting host"
                f" but fail on POSIX at accept commit {request.commit}.\n\nFailing tests:\n"
                + ("\n".join(f"- {node}" for node in failing) or "- (no node id reported)")
            ),
            scope=NEEDFIX_TAG,
            evidence={
                "posix_card_replay": {
                    "commit": request.commit,
                    "request_id": request.request_id,
                    "tests": list(request.tests),
                    "failing_tests": failing,
                    "platform": outcome.get("platform"),
                    "tail": str(outcome.get("tail") or ""),
                }
            },
            kind="bug",
            severity="high",
            tags=[NEEDFIX_TAG],
            scope_files=list(request.tests),
            caused_by=identity,
            repository_id=repo_id,
            verify_accepted_outcome=verify,
        )
    except Exception as exc:  # noqa: BLE001 -- the failed record stands regardless
        return {"ok": False, "error": f"needfix_add_failed:{type(exc).__name__}"}
    row = row if isinstance(row, Mapping) else {}
    return {"ok": True, "id": row.get("id"), "deduped": bool(row.get("deduped"))}


def _wake_manager(request: ReplayRequest) -> bool:
    """Enqueue one manager callback for the card; ``False`` when none was enqueued."""
    from . import task_store, validation_auto_rework

    try:
        card = task_store.get_task(request.repo, request.task_id)
        if not isinstance(card, Mapping):
            return False
        return bool(
            validation_auto_rework._enqueue_wake(
                request.repo, request.task_id, card, CALLBACK_SUBSTATUS, request.request_id
            )
        )
    except Exception:  # noqa: BLE001 -- the record names the missing wake
        _log.exception("posix replay wake for %s failed", request.task_id)
        return False
