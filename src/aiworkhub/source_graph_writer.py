"""One durable, cross-process Source Graph writer owner per repository (B953).

``source_graph.index_write_lease`` is a nonblocking *per-operation* lease: it
serializes two builds that overlap in time, but it never decides WHICH process
builds. Several editor hosts (separate MCP server processes) attached to one
repository therefore each ran their own periodic and requested builds as soon
as the previous lease holder let go (NF-2026-01012).

This module makes exactly one process the repository's writer owner:

* The owner holds an OS-level exclusive lock (``flock`` on POSIX, an
  ``msvcrt`` byte-range lock on Windows) on ``owner.lock`` for as long as it
  owns, and publishes ``owner.json`` naming itself by pid plus process start
  time. Both live under ``<repo>/.aiworkhub/runtime/source_graph_writer`` and
  never outside the repository.
* The lock is released on owner exit: explicitly by :func:`release`, and by
  the kernel when the process dies. A dead owner's record stays behind as a
  stale lock; the next claimant that obtains the OS lock takes it over only
  after the recorded pid plus start time is proven dead, and records which
  owner it replaced. A record whose owner is still alive (or cannot be proven
  dead) is never taken over.
* Every other process queues its refresh/build request durably in
  ``requests/``; the owner claims queued requests when a build starts and
  moves each to ``done/`` with its terminal state, so the requester observes
  the request done. Requests the dead owner had claimed are re-claimed by the
  next owner. The owner feeds these requests into its daemon's existing
  refresh-job queue -- this module schedules nothing itself.

Readers never touch any of this: Source Graph queries stay lock-free.
Stdlib only; ``platform_io`` supplies the shared lock primitive.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import platform_io

OWNER_SCHEMA_ID = "aiworkhub.source_graph.writer_owner.v1"
REQUEST_SCHEMA_ID = "aiworkhub.source_graph.writer_request.v1"
RUNTIME_RELATIVE_PARTS = (".aiworkhub", "runtime", "source_graph_writer")
OWNER_LOCK_FILE = "owner.lock"
OWNER_RECORD_FILE = "owner.json"
REQUESTS_DIR = "requests"
DONE_DIR = "done"
# A build child spawned by the owner inherits the owner's token so the
# ``build_index`` owner gate recognises it as the owner's delegate.
OWNER_TOKEN_ENV = "AIWORKHUB_SOURCE_GRAPH_WRITER_OWNER_TOKEN"

# Bounded durable state: a full inbox refuses by name, never grows unbounded.
MAX_QUEUED_REQUESTS = 256
MAX_DONE_REQUESTS = 256

STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_SUCCEEDED = "succeeded"
STATE_FAILED = "failed"
TERMINAL_STATES = frozenset({STATE_SUCCEEDED, STATE_FAILED})

LIVENESS_ALIVE = "alive"
LIVENESS_DEAD = "dead"
LIVENESS_UNKNOWN = "unknown"

REASON_ACQUIRED = "acquired"
REASON_ALREADY_OWNER = "already_owner"
REASON_TOOK_OVER = "took_over_stale_owner"
REASON_HELD = "held_by_other_process"
REASON_UNAVAILABLE = "writer_owner_unavailable"

_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class WriterOwnerError(RuntimeError):
    """The writer-owner backend cannot answer; callers fail closed."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = str(detail)[:300]
        super().__init__(f"{reason}:{self.detail}" if self.detail else reason)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Repository-local runtime directory
# ---------------------------------------------------------------------------


def runtime_dir(repo_root: Path | str, *, create: bool = False) -> Path:
    """``<repo>/.aiworkhub/runtime/source_graph_writer``, proven inside the repo."""

    root = Path(repo_root).resolve()
    path = root.joinpath(*RUNTIME_RELATIVE_PARTS)
    if create:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WriterOwnerError(
                "writer_runtime_unavailable", f"{type(exc).__name__}:{exc}"
            ) from exc
    # A symlink/junction must never move writer state outside the repository.
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise WriterOwnerError("writer_runtime_outside_repository", str(resolved))
    return resolved


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(platform_io.retrying_read_bytes(path))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: dict[str, Any]) -> None:
    """Atomically publish one private JSON record (temp + fsync + replace)."""

    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        platform_io.atomic_replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------
# Process identity: pid plus start time
# ---------------------------------------------------------------------------


def _start_ticks(pid: int) -> int | None:
    # The single shared cross-platform creation-stamp primitive.
    from .runtime_temp import process_start_ticks

    try:
        value = process_start_ticks(pid)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, int) and value > 0 else None


_SELF_IDENTITY: dict[str, Any] = {}
_SELF_IDENTITY_LOCK = threading.Lock()


def current_identity() -> dict[str, Any]:
    """This process's ``{"pid", "start_ticks"}``; recomputed after a fork."""

    pid = os.getpid()
    with _SELF_IDENTITY_LOCK:
        if _SELF_IDENTITY.get("pid") != pid:
            _SELF_IDENTITY.clear()
            _SELF_IDENTITY.update({"pid": pid, "start_ticks": _start_ticks(pid)})
        return dict(_SELF_IDENTITY)


def _pid_exists(pid: int) -> bool | None:
    """Whether ``pid`` names a running process; None when undeterminable.

    Routed through the runtime's single liveness answer,
    :func:`platform_io.process_is_alive`, which never signals the target on
    Windows and fails closed to alive on every ambiguity. Death is therefore
    only ever an explicit "no such process"; pid reuse is decided separately
    by the recorded start time.
    """

    if pid == os.getpid():
        return True
    try:
        return bool(platform_io.process_is_alive(pid))
    except (OSError, ValueError, TypeError):
        return None


def identity_liveness(identity: dict[str, Any] | None) -> str:
    """``alive``/``dead``/``unknown`` for a recorded pid plus start time.

    ``dead`` requires proof: the pid is gone, or it now belongs to a process
    with a different start time (pid reuse). A live pid whose start time
    cannot be read or compared is ``unknown`` and is never treated as dead.
    """

    if not isinstance(identity, dict):
        return LIVENESS_UNKNOWN
    pid = identity.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return LIVENESS_UNKNOWN
    recorded = identity.get("start_ticks")
    recorded_ticks = recorded if isinstance(recorded, int) and not isinstance(recorded, bool) else None
    if pid == os.getpid():
        mine = current_identity().get("start_ticks")
        if recorded_ticks is not None and mine is not None and recorded_ticks != mine:
            return LIVENESS_DEAD
        return LIVENESS_ALIVE
    exists = _pid_exists(pid)
    if exists is False:
        return LIVENESS_DEAD
    if exists is None:
        return LIVENESS_UNKNOWN
    current = _start_ticks(pid)
    if recorded_ticks is None or current is None:
        return LIVENESS_UNKNOWN
    return LIVENESS_ALIVE if current == recorded_ticks else LIVENESS_DEAD


def _same_identity(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return left.get("pid") == right.get("pid") and left.get("start_ticks") == right.get(
        "start_ticks"
    )


def _identity_view(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "pid": record.get("pid"),
        "start_ticks": record.get("start_ticks"),
        "token": str(record.get("token") or ""),
        "acquired_at": str(record.get("acquired_at") or ""),
    }


# ---------------------------------------------------------------------------
# The owner lock
# ---------------------------------------------------------------------------


class _ProcessOwner:
    """This process's single hold on one repository's writer lock.

    Several in-process daemons may claim the same repository; the OS lock is
    released only when the last claimant releases (in-process overlap stays
    serialized by each daemon's build lock and ``index_write_lease``).
    """

    __slots__ = ("handle", "token", "record", "claimants")

    def __init__(self, handle: Any, record: dict[str, Any]) -> None:
        self.handle = handle
        self.token = str(record["token"])
        self.record = record
        self.claimants: set[str] = set()


_OWNERS: dict[str, _ProcessOwner] = {}
_OWNERS_LOCK = threading.Lock()


def _key(repo_root: Path | str) -> str:
    return str(Path(repo_root).resolve())


def _try_os_lock(handle: Any) -> bool:
    from .source_graph import _is_lock_contention

    try:
        platform_io.lock_fd(handle.fileno(), blocking=False)
    except OSError as exc:
        if _is_lock_contention(exc):
            return False
        raise WriterOwnerError(
            "writer_owner_lock_unavailable",
            f"{type(exc).__name__}:errno={getattr(exc, 'errno', None)}",
        ) from exc
    return True


def _os_unlock(handle: Any) -> None:
    try:
        platform_io.unlock_fd(handle.fileno())
    except (OSError, ValueError):
        pass


def _result(owner: bool, reason: str, holder: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"owner": owner, "reason": reason, "holder": holder, **extra}


def claim(repo_root: Path | str, claimant: str) -> dict[str, Any]:
    """Try (never block) to make this process the repository's writer owner.

    Returns ``{"owner": bool, "reason": str, "holder": {...}}``. A contended
    lock is ``held_by_other_process`` with the holder's recorded identity. An
    acquired lock over a stale record is ``took_over_stale_owner`` with
    ``took_over_from``. A lock backend that cannot answer raises
    :class:`WriterOwnerError`; it never proceeds unlocked.
    """

    key = _key(repo_root)
    with _OWNERS_LOCK:
        existing = _OWNERS.get(key)
        if existing is not None:
            existing.claimants.add(claimant)
            return _result(True, REASON_ALREADY_OWNER, _identity_view(existing.record))
        directory = runtime_dir(key, create=True)
        lock_path = directory / OWNER_LOCK_FILE
        record_path = directory / OWNER_RECORD_FILE
        try:
            handle = lock_path.open("a+b")
        except OSError as exc:
            raise WriterOwnerError(
                "writer_owner_lock_unavailable", f"{type(exc).__name__}:{exc}"
            ) from exc
        acquired = False
        try:
            acquired = _try_os_lock(handle)
            if not acquired:
                handle.close()
                return _result(False, REASON_HELD, _describe_owner(key, None))
            prior = _read_json(record_path) or {}
            me = current_identity()
            took_over: dict[str, Any] | None = None
            if prior and not _same_identity(prior, me):
                liveness = identity_liveness(prior)
                if liveness != LIVENESS_DEAD:
                    # The OS lock is free, yet the recorded owner is alive or
                    # unprovable: fail closed rather than run a second writer.
                    _os_unlock(handle)
                    acquired = False
                    handle.close()
                    return _result(
                        False,
                        f"owner_record_{liveness}_without_lock",
                        {**_identity_view(prior), "liveness": liveness},
                    )
                took_over = {**_identity_view(prior), "liveness": liveness}
            record = {
                "schema_id": OWNER_SCHEMA_ID,
                "repo_root": key,
                "pid": me["pid"],
                "start_ticks": me["start_ticks"],
                "token": secrets.token_hex(16),
                "acquired_at": _utcnow(),
                "took_over_from": took_over,
            }
            _write_json(record_path, record)
        except OSError as exc:
            if acquired:
                _os_unlock(handle)
            handle.close()
            raise WriterOwnerError(
                "writer_owner_record_unavailable", f"{type(exc).__name__}:{exc}"
            ) from exc
        except BaseException:
            if acquired:
                _os_unlock(handle)
            handle.close()
            raise
        owner = _ProcessOwner(handle, record)
        owner.claimants.add(claimant)
        _OWNERS[key] = owner
        return _result(
            True,
            REASON_TOOK_OVER if took_over else REASON_ACQUIRED,
            _identity_view(record),
            took_over_from=took_over,
        )


def release(repo_root: Path | str, claimant: str) -> bool:
    """Drop ``claimant``; the last one clears the record and the OS lock."""

    key = _key(repo_root)
    with _OWNERS_LOCK:
        owner = _OWNERS.get(key)
        if owner is None or claimant not in owner.claimants:
            return False
        owner.claimants.discard(claimant)
        if owner.claimants:
            return True
        _OWNERS.pop(key, None)
        try:
            record_path = runtime_dir(key) / OWNER_RECORD_FILE
            current = _read_json(record_path) or {}
            # Cleared while the lock is still held, so a successor's record
            # can never be removed by this releasing owner.
            if current.get("token") == owner.token:
                record_path.unlink(missing_ok=True)
        except (OSError, WriterOwnerError):
            pass
        _os_unlock(owner.handle)
        owner.handle.close()
        return True


def is_owner(repo_root: Path | str) -> bool:
    with _OWNERS_LOCK:
        return _key(repo_root) in _OWNERS


def owner_token(repo_root: Path | str) -> str:
    """This process's owner token for ``repo_root``; empty when not owner."""

    with _OWNERS_LOCK:
        owner = _OWNERS.get(_key(repo_root))
        return owner.token if owner is not None else ""


def describe_owner(repo_root: Path | str) -> dict[str, Any]:
    """The recorded owner and its liveness, read without touching the lock."""

    key = _key(repo_root)
    with _OWNERS_LOCK:
        local = _OWNERS.get(key)
    return _describe_owner(key, local)


def _describe_owner(key: str, local: _ProcessOwner | None) -> dict[str, Any]:
    try:
        record = _read_json(runtime_dir(key) / OWNER_RECORD_FILE) or {}
    except WriterOwnerError:
        record = {}
    if not record:
        return {"pid": None, "liveness": "", "held_by_this_process": local is not None}
    return {
        **_identity_view(record),
        "liveness": identity_liveness(record),
        "held_by_this_process": bool(
            local is not None and record.get("token") == local.token
        ),
        "took_over_from": record.get("took_over_from"),
    }


def foreign_owner(repo_root: Path | str) -> dict[str, Any] | None:
    """The live owner record of ANOTHER process, or None when building is ours.

    Read-only (no lock probe, no directory creation). None when there is no
    record, this process owns, the caller is the owner's build child (it
    inherits :data:`OWNER_TOKEN_ENV`), or the recorded owner is proven dead.
    An alive or unprovable foreign owner is returned so the caller defers.
    """

    try:
        record = _read_json(runtime_dir(repo_root) / OWNER_RECORD_FILE)
    except WriterOwnerError:
        return None
    if not record:
        return None
    token = str(record.get("token") or "")
    if token and (token == owner_token(repo_root) or token == os.environ.get(OWNER_TOKEN_ENV)):
        return None
    if record.get("pid") == os.getpid() and _same_identity(record, current_identity()):
        return None
    liveness = identity_liveness(record)
    if liveness == LIVENESS_DEAD:
        return None
    return {**_identity_view(record), "liveness": liveness}


# ---------------------------------------------------------------------------
# Durable request inbox
# ---------------------------------------------------------------------------


def _requests_dir(repo_root: Path | str, *, create: bool = False) -> Path:
    path = runtime_dir(repo_root, create=create) / REQUESTS_DIR
    if create:
        (path / DONE_DIR).mkdir(parents=True, exist_ok=True)
    return path


def _valid_request_id(request_id: str) -> bool:
    return bool(_REQUEST_ID_RE.match(str(request_id or "")))


def _pending_names(directory: Path) -> list[str]:
    try:
        with os.scandir(directory) as entries:
            return sorted(
                entry.name
                for entry in entries
                if entry.name.endswith(".json")
                and not entry.name.startswith(".")
                and entry.is_file()
            )
    except FileNotFoundError:
        return []


def submit_request(
    repo_root: Path | str,
    *,
    requested_at: str = "",
    job_id: str = "",
    origin: str = "",
    build_revision: str = "",
) -> dict[str, Any]:
    """Durably queue one refresh/build request for the writer owner.

    An owner of an earlier ``build_revision`` hands the writer over instead.
    """

    try:
        directory = _requests_dir(repo_root, create=True)
        if len(_pending_names(directory)) >= MAX_QUEUED_REQUESTS:
            raise WriterOwnerError(
                "writer_request_queue_full", f"limit={MAX_QUEUED_REQUESTS}"
            )
        record = {
            "schema_id": REQUEST_SCHEMA_ID,
            "request_id": uuid.uuid4().hex,
            "repo_root": _key(repo_root),
            "state": STATE_QUEUED,
            "requested_at": requested_at or _utcnow(),
            "requester": current_identity(),
            "job_id": str(job_id or ""),
            "origin": str(origin or "")[:120],
            "build_revision": str(build_revision or "")[:96],
            "claimed_by": None,
            "claimed_at": "",
            "finished_at": "",
            "error": "",
            "outcome": {},
        }
        _write_json(directory / f"{record['request_id']}.json", record)
    except OSError as exc:
        raise WriterOwnerError(
            "writer_request_unavailable", f"{type(exc).__name__}:{exc}"
        ) from exc
    return record


def read_request(repo_root: Path | str, request_id: str) -> dict[str, Any]:
    """The current record of one request; ``{}`` when unknown."""

    if not _valid_request_id(request_id):
        return {}
    try:
        directory = _requests_dir(repo_root)
    except WriterOwnerError:
        return {}
    done = directory / DONE_DIR / f"{request_id}.json"
    # done -> pending -> done: a completion moving the record between the two
    # reads is still observed.
    for path in (done, directory / f"{request_id}.json", done):
        record = _read_json(path)
        if record is not None:
            return record
    return {}


def withdraw_request(repo_root: Path | str, request_id: str) -> bool:
    """Drop this process's own still-queued request once answered otherwise."""

    if not _valid_request_id(request_id):
        return False
    try:
        path = _requests_dir(repo_root) / f"{request_id}.json"
    except WriterOwnerError:
        return False
    record = _read_json(path)
    if not record or record.get("state") != STATE_QUEUED:
        return False
    if not _same_identity(record.get("requester") or {}, current_identity()):
        return False
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def pending_requests(repo_root: Path | str) -> list[dict[str, Any]]:
    """Requests an owner must serve: queued, or claimed by a dead owner."""

    try:
        directory = _requests_dir(repo_root)
    except WriterOwnerError:
        return []
    mine = owner_token(repo_root)
    pending: list[dict[str, Any]] = []
    for name in _pending_names(directory):
        record = _read_json(directory / name)
        if record is None or not _valid_request_id(str(record.get("request_id") or "")):
            continue
        state = record.get("state")
        if state == STATE_QUEUED:
            pending.append(record)
        elif state == STATE_RUNNING:
            claimer = record.get("claimed_by")
            if not isinstance(claimer, dict):
                pending.append(record)
            elif mine and claimer.get("token") == mine:
                continue  # being served by this process right now
            elif identity_liveness(claimer) == LIVENESS_DEAD:
                pending.append(record)  # orphaned by a dead owner
    pending.sort(key=lambda item: str(item.get("requested_at") or ""))
    return pending


def has_pending_requests(repo_root: Path | str) -> bool:
    return bool(pending_requests(repo_root))


def _require_owner(repo_root: Path | str) -> _ProcessOwner:
    with _OWNERS_LOCK:
        owner = _OWNERS.get(_key(repo_root))
    if owner is None:
        raise WriterOwnerError("writer_owner_not_held", _key(repo_root))
    return owner


def claim_requests(repo_root: Path | str) -> list[str]:
    """As owner, bind every pending request to the build starting now."""

    owner = _require_owner(repo_root)
    directory = _requests_dir(repo_root)
    claimer = {**current_identity(), "token": owner.token}
    claimed: list[str] = []
    for record in pending_requests(repo_root):
        request_id = str(record["request_id"])
        updated = {
            **record,
            "state": STATE_RUNNING,
            "claimed_by": claimer,
            "claimed_at": _utcnow(),
        }
        try:
            _write_json(directory / f"{request_id}.json", updated)
        except OSError:
            continue  # left pending; the next build claims it
        claimed.append(request_id)
    return claimed


def finish_requests(
    repo_root: Path | str,
    request_ids: list[str],
    *,
    state: str,
    error: str = "",
    outcome: dict[str, Any] | None = None,
) -> int:
    """As owner, settle claimed requests: terminal ones move to ``done/``.

    ``state`` ``queued`` hands them back to the inbox for the next build.
    Returns how many records were settled.
    """

    if state not in TERMINAL_STATES and state != STATE_QUEUED:
        raise WriterOwnerError("writer_request_state_unknown", state)
    owner = _require_owner(repo_root)
    directory = _requests_dir(repo_root, create=True)
    settled = 0
    # One unwritable record never strands the rest of this owner's claimed
    # requests in RUNNING: settle every one, then re-raise the first failure.
    first_error: OSError | None = None
    for request_id in request_ids:
        if not _valid_request_id(request_id):
            continue
        pending_path = directory / f"{request_id}.json"
        try:
            record = _read_json(pending_path)
            if record is None:
                continue
            claimer = record.get("claimed_by")
            if not isinstance(claimer, dict) or claimer.get("token") != owner.token:
                continue  # never settle a request this owner did not claim
            if state == STATE_QUEUED:
                _write_json(
                    pending_path,
                    {**record, "state": STATE_QUEUED, "claimed_by": None, "claimed_at": ""},
                )
                settled += 1
                continue
            finished = {
                **record,
                "state": state,
                "finished_at": _utcnow(),
                "error": str(error or "")[:500],
                "outcome": dict(outcome or {}),
            }
            _write_json(directory / DONE_DIR / f"{request_id}.json", finished)
            platform_io.retrying_unlink(pending_path, missing_ok=True)
            settled += 1
        except OSError as exc:
            if first_error is None:
                first_error = exc
    _prune_done(directory / DONE_DIR)
    if first_error is not None:
        raise first_error
    return settled


def _prune_done(done_dir: Path) -> None:
    names = _pending_names(done_dir)
    if len(names) <= MAX_DONE_REQUESTS:
        return
    aged: list[tuple[int, str]] = []
    for name in names:
        try:
            aged.append((os.stat(done_dir / name).st_mtime_ns, name))
        except OSError:
            continue
    aged.sort()
    for _mtime, name in aged[: max(0, len(aged) - MAX_DONE_REQUESTS)]:
        try:
            (done_dir / name).unlink(missing_ok=True)
        except OSError:
            pass
