"""Production-bounded automatic Source Graph indexing lifecycle (0.6.30).

Mirrors ``callback_bridge.py``'s ``CallbackDispatcher``/registry pattern
(B857): exactly ONE background daemon per canonical repository, an
idempotent ``ensure_started``, an explicit ``stop``, and a health surface
that never fabricates a running/ready daemon. The daemon's job is narrower
than the callback dispatcher's: keep ``source_graph.build_index`` for the
active repository converged in the background so ``InitRepo``/repository
reload never block the caller on a full index build.

Lifecycle:
  * First run for a repository with no ``last_build`` meta row (fresh
    ``.aiworkhub/source_graph`` database, or none yet) does ONE full build
    (``incremental=False``). Every run after that is incremental.
  * A periodic loop refreshes on a conservative, configurable interval
    (``DEFAULT_REFRESH_INTERVAL_SECONDS``, floored at
    ``MIN_REFRESH_INTERVAL_SECONDS``) via ``threading.Event.wait`` so
    ``stop()`` interrupts the wait immediately instead of blocking on a
    plain ``time.sleep``.
  * A single ``threading.Lock`` per daemon (``_build_lock``) serializes
    the periodic loop and an explicit ``refresh_now()`` call: they never
    overlap against the same repository's database.
  * A failed build is caught, recorded (``degraded`` status + bounded
    ``last_error``), and never re-raised -- one bad build must not crash
    the daemon thread, let alone the parent MCP process.

Registry keyed by the resolved repository root (identical convention to
``callback_bridge._dispatcher_registry_key``) so two repositories attached
to this tool never share or interfere with each other's daemon.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import source_graph
from . import source_graph_ext3 as sgext3
from . import source_graph_verified as sgverified
from . import source_graph_writer
from . import platform_io

DEFAULT_REFRESH_INTERVAL_SECONDS = 300.0
MIN_REFRESH_INTERVAL_SECONDS = 30.0
DEFAULT_STALE_MULTIPLIER = 3.0
MIN_STALE_AFTER_SECONDS = 120.0
BUILD_EXECUTION_ENV = "AIWORKHUB_SOURCE_GRAPH_BUILD_EXECUTION"
BUILD_EXECUTION_SUBPROCESS = "subprocess"
BUILD_EXECUTION_THREAD = "thread"
BUILD_OWNER_ENV = "AIWORKHUB_SOURCE_GRAPH_BUILD_OWNER"
BUILD_RESULT_ENV = "AIWORKHUB_SOURCE_GRAPH_BUILD_RESULT"
BUILD_IDENTITY_FILE = "build-process.json"
BUILD_IDENTITY_LOCK_FILE = "build-process.lock"

STATUS_STOPPED = "stopped"
STATUS_INDEXING = "indexing"
STATUS_READY = "ready"
STATUS_EMPTY = "empty"
STATUS_STANDBY = "standby"
STATUS_DEGRADED = "degraded"
STATUS_STALE = "stale"
STATUS_RECOVERY = "recovery"
# A malformed index answers some reads and fails every write, so it is a hard
# failure of its own rather than a flavour of degraded/stale (NF-2026-01017).
STATUS_CORRUPT = "corrupt"
_UNHEALTHY_STATUSES = frozenset(
    {STATUS_STOPPED, STATUS_DEGRADED, STATUS_STALE, STATUS_RECOVERY}
)

_RECOVERY_PHASE_DETECT = "journal_detect"
_RECOVERY_PHASE_OPEN = "writable_open_recover"
_RECOVERY_PHASE_INTEGRITY = "integrity_check"
_RECOVERY_PHASE_COMMIT = "commit"

# Transient recovery contention (another writer holds the lease, a busy
# publish, a racing snapshot, or a coalesced in-flight recovery) is retried on
# a short bounded backoff instead of failing the refresh job (NF-2026-01218).
_RECOVERY_RETRY_BASE_SECONDS = 2.0
_RECOVERY_RETRY_MAX_SECONDS = 60.0
_RECOVERY_RETRY_JOB_ATTEMPTS = 6

# A build child that exited or wrote its result record has answered. Output
# pipes an outliving descendant still holds are drained for at most this long
# afterwards, never waited on while the loop -- and every refresh job queued
# behind it -- stalls (NF-2026-01565). A child still working is never timed out.
_BUILD_OUTPUT_DRAIN_SECONDS = 5.0

# How long stop_daemon waits for the daemon thread to really exit
# (NF-2026-01987). Once stop is set, the thread's own bounded stop path is
# observed every 0.25 s by the build wait, then runs the tree termination
# (<= 2 s graceful + 2 s forced + the descendant reap) and the output drain
# (<= 2 s + 2 s): about 8-10 s of bounded waits on an idle host, so the old
# 5 s join expired inside it under worker/xdist load. 30 s keeps ~3x headroom
# for a loaded host. A thread still alive after this wait is never reported
# stopped and stays registered.
_STOP_DAEMON_WAIT_SECONDS = 30.0

# NF-2026-02081: a refresh that lands in STANDBY (another process holds the
# writer lease) hands its request to the holder and waits at most this long for
# a generation that finished after the request, taking the lease over whenever
# it is free. It never reports ``succeeded`` on an older generation; past the
# bound it fails as ``standby_holder_did_not_refresh`` naming the holder.
DEFAULT_STANDBY_REFRESH_WAIT_SECONDS = 120.0
_STANDBY_POLL_SECONDS = 0.5
# The idle writer loop waits in slices of this length and checks the handoff
# record between them, so a lease holder sees a standby request within about
# one slice instead of after a whole refresh interval.
_REFRESH_HANDOFF_POLL_SECONDS = 1.0
STANDBY_HOLDER_DID_NOT_REFRESH = "standby_holder_did_not_refresh"
REFRESH_HANDOFF_FILE = "refresh-handoff.json"

# Writer-loop phases that explain who consumes a queued refresh job.
_LOOP_PHASE_WAITING = "waiting"
_LOOP_PHASE_BUILDING = "building"
_LOOP_PHASE_STOPPED = "stopped"


def _is_transient_recovery(result: dict[str, Any]) -> bool:
    return result.get("retryable") is True or result.get("recovered") is None


def _recovery_retry_timeout(interval: float, attempt: int) -> float:
    """Wait before the ``attempt``-th (from 1) consecutive transient retry."""
    return min(
        interval,
        _RECOVERY_RETRY_MAX_SECONDS,
        _RECOVERY_RETRY_BASE_SECONDS * 2 ** (attempt - 1),
    )


def _build_once_payload(repo_root: Path | str, *, incremental: bool) -> dict[str, Any]:
    """Run one index build and return a JSON-safe outcome.

    This function is also the entry point used by the dedicated indexing
    subprocess. Keeping CPU-heavy parsing outside the MCP stdio process is a
    correctness requirement: a large repository build must never starve MCP
    health, dashboard snapshot or callback requests behind the Python GIL.
    """
    try:
        report = source_graph.build_index(Path(repo_root), incremental=incremental)
        return {"kind": "success", "report": report.to_json()}
    except source_graph.SourceGraphBuildInProgressError:
        return {"kind": "standby"}
    except Exception as exc:  # noqa: BLE001 -- serialized for daemon health
        return {"kind": "error", "error": f"{type(exc).__name__}:{exc}"[:500]}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _registry_key(repo_root: Path | str) -> str:
    return str(Path(repo_root).resolve())


def _build_identity_path(repo_root: Path | str) -> Path:
    return source_graph.resolve_db_path(Path(repo_root).resolve()).parent / BUILD_IDENTITY_FILE


def _build_result_path(repo_root: Path | str, owner_token: str) -> Path:
    """Private per-build result record beside the durable build identity."""
    return _build_identity_path(repo_root).with_name(f".build-result.{owner_token}.json")


def _discard_build_result(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _parse_build_outcome(text: str | None) -> dict[str, Any]:
    """Validate one build child's JSON outcome, from stdout or its record."""
    try:
        payload = json.loads(text if text is not None else "")
    except json.JSONDecodeError:
        return {"kind": "error", "error": "index_subprocess:invalid_result"}
    if not isinstance(payload, dict) or payload.get("kind") not in {
        "success", "standby", "error"
    }:
        return {"kind": "error", "error": "index_subprocess:invalid_contract"}
    return payload


def _windows_taskkill_path() -> str | None:
    return platform_io.windows_system_taskkill_path()


@contextmanager
def _build_identity_lock(repo_root: Path | str):
    """Serialize identity publication/CAS deletion across daemon processes."""
    path = _build_identity_path(repo_root).with_name(BUILD_IDENTITY_LOCK_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        platform_io.lock_fd(handle.fileno(), blocking=True)
        yield
    finally:
        platform_io.unlock_fd(handle.fileno())
        handle.close()


def _read_build_identity(repo_root: Path | str) -> dict[str, Any] | None:
    try:
        value = json.loads(_build_identity_path(repo_root).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, source_graph.SourceGraphError):
        return None
    return value if isinstance(value, dict) else None


def _replace_build_identity_file(path: Path, value: dict[str, Any]) -> None:
    """Atomically publish private owner identity with mode 0600."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    payload = json.dumps(value, sort_keys=True) + "\n"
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


def _write_build_identity(repo_root: Path | str, value: dict[str, Any]) -> None:
    path = _build_identity_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _build_identity_lock(repo_root):
        _replace_build_identity_file(path, value)


def _publish_build_identity_if_unowned(
    repo_root: Path | str, value: dict[str, Any]
) -> bool:
    """Claim an empty durable slot without replacing another build owner."""
    path = _build_identity_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _build_identity_lock(repo_root):
        current = _read_build_identity(repo_root)
        if current is not None:
            required = {
                "pid", "pgid", "session_id", "start_ticks", "owner_token", "repo_root"
            }
            if (
                not required.issubset(current)
                or current.get("repo_root") != _registry_key(repo_root)
            ):
                return False
            if not _cross_instance_identity_supported():
                # Windows cannot authenticate a retained PID as the same
                # process across instances.  It can, however, prove that no
                # process currently owns that PID without signalling it.  A
                # live/reused or unprovable PID remains fenced; only a
                # definitively absent PID may be replaced under this lock.
                if not platform_io.is_windows() or _retained_tree_alive(current):
                    return False
            elif _retained_tree_alive(current):
                return False
            try:
                pid = int(current["pid"])
            except (KeyError, TypeError, ValueError):
                return False
            # A mismatching live PID may be recycled. Its presence is not
            # death proof, so preserve the stale fence and fail closed.
            if _proc_identity(pid) is not None:
                return False
        _replace_build_identity_file(path, value)
        return True


def _compare_and_write_build_identity(
    repo_root: Path | str,
    expected: dict[str, Any],
    value: dict[str, Any],
) -> bool:
    """Publish ``value`` only while the exact process still owns the slot."""
    path = _build_identity_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _build_identity_lock(repo_root):
        current = _read_build_identity(repo_root)
        identity_fields = ("pid", "start_ticks", "owner_token")
        if current is None or any(
            current.get(field) != expected.get(field) for field in identity_fields
        ):
            return False
        _replace_build_identity_file(path, value)
        return True


def _proc_identity(pid: int) -> dict[str, Any] | None:
    """Read platform identity without granting cross-instance signal authority."""
    return platform_io.process_creation_identity(pid)


def _cross_instance_identity_supported() -> bool:
    """Whether this platform can authenticate retained process identities."""
    # The retained v1 identity is authenticated with Linux procfs start time,
    # process-group/session identity, and the private owner token in environ.
    # Other POSIX platforms still have a safe owning ``Popen`` handle, but do
    # not necessarily expose equivalent cross-instance evidence.
    return platform_io.cross_instance_process_identity_supported()


def _identity_matches(retained: dict[str, Any]) -> bool:
    try:
        current = _proc_identity(int(retained["pid"]))
        return bool(
            current
            and current["start_ticks"] == int(retained["start_ticks"])
            and current["pgid"] == int(retained["pgid"])
            and current["session_id"] == int(retained["session_id"])
        )
    except (KeyError, TypeError, ValueError):
        return False


def _leader_owner_matches(retained: dict[str, Any]) -> bool:
    """Authenticate the exact retained leader through its process environment."""
    if not _cross_instance_identity_supported():
        return False
    try:
        pid = int(retained["pid"])
        token = str(retained["owner_token"])
    except (KeyError, TypeError, ValueError):
        return False
    if not token or not _identity_matches(retained):
        return False
    marker = f"{BUILD_OWNER_ENV}={token}".encode()
    # Recheck after reading: the PID must not have been recycled while the
    # environment authority was consulted.
    return platform_io.process_environment_contains(pid, marker) and _identity_matches(retained)


def _owned_group_members(retained: dict[str, Any]) -> list[dict[str, Any]]:
    """Find exact token-bearing descendants; PID/start pairs prevent reuse."""
    if platform_io.is_windows():
        return []
    token = str(retained.get("owner_token") or "")
    if not token:
        return []
    marker = f"{BUILD_OWNER_ENV}={token}".encode()
    return platform_io.owned_process_group_members(marker)


def _retained_tree_alive(retained: dict[str, Any]) -> bool:
    if platform_io.is_windows():
        # Windows retained identities deliberately have no Linux start-tick
        # authentication.  The safe cross-instance operation is therefore
        # limited to a non-signalling absence proof.  Every malformed or
        # indeterminate probe fails closed to alive so PID reuse can never
        # authorize clearing or signalling an unrelated process.
        try:
            pid = int(retained["pid"])
            owner_token = str(retained["owner_token"])
            if pid <= 0 or not owner_token:
                return True
            return bool(platform_io.windows_pid_is_alive(pid))
        except (KeyError, TypeError, ValueError, OSError):
            return True
    if _identity_matches(retained):
        return True
    try:
        pgid = int(retained["pgid"])
        session_id = int(retained["session_id"])
    except (KeyError, TypeError, ValueError):
        return False
    return any(
        member["pgid"] == pgid and member["session_id"] == session_id
        for member in _owned_group_members(retained)
    )


def _recover_dead_windows_build_identity(
    repo_root: Path | str, retained: dict[str, Any]
) -> bool:
    """Clear one exact Windows identity only after a non-signalling death proof.

    The final clear reacquires the durable identity lock, matches the owner
    token and repeats liveness, so a concurrent replacement or PID becoming
    live between the preliminary probe and deletion remains fenced.
    """

    required = {"pid", "pgid", "session_id", "start_ticks", "owner_token", "repo_root"}
    if (
        not platform_io.is_windows()
        or not required.issubset(retained)
        or retained.get("repo_root") != _registry_key(repo_root)
        or _retained_tree_alive(retained)
    ):
        return False
    return _clear_build_identity_if_dead(
        repo_root, str(retained["owner_token"])
    )


def _clear_build_identity_if_dead(repo_root: Path | str, owner_token: str) -> bool:
    with _build_identity_lock(repo_root):
        retained = _read_build_identity(repo_root)
        if retained is None or retained.get("owner_token") != owner_token:
            return retained is None
        if _retained_tree_alive(retained):
            return False
        try:
            _build_identity_path(repo_root).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return True


def _restore_build_identity_after_failed_stop(
    repo_root: Path | str,
    stopping: dict[str, Any],
    prior: dict[str, Any],
) -> None:
    """Undo only this stop's provisional fence, preserving a newer owner."""
    path = _build_identity_path(repo_root)
    try:
        with _build_identity_lock(repo_root):
            if _read_build_identity(repo_root) != stopping:
                return
            _replace_build_identity_file(path, prior)
    except OSError:
        # The stop still fails closed. A later authority may recover the
        # retained identity without this attempt clobbering concurrent state.
        return


def _stop_retained_build(repo_root: Path | str, *, timeout: float = 5.0) -> bool:
    """Fence and terminate a durably retained build tree across instances."""
    retained = _read_build_identity(repo_root)
    if retained is None:
        return True
    required = {"pid", "pgid", "session_id", "start_ticks", "owner_token", "repo_root"}
    if not required.issubset(retained) or retained.get("repo_root") != _registry_key(repo_root):
        return False
    if not _cross_instance_identity_supported():
        # This identity format is currently authenticated through /proc start
        # identity and environment ownership. Windows provides neither through
        # these primitives, so absence of evidence must never become death
        # proof or permit clearing the durable cross-instance fence.
        if platform_io.is_windows():
            return _recover_dead_windows_build_identity(repo_root, retained)
        return False
    if _identity_matches(retained) and not _leader_owner_matches(retained):
        # Public kernel identity fields are forgeable. Never persist a stop
        # transition or signal a live leader until its private launch token is
        # proven by the platform process-environment authority.
        return False
    prior = retained
    retained = {**prior, "state": "stopping", "stop_requested_at": _utcnow()}
    try:
        if not _compare_and_write_build_identity(repo_root, prior, retained):
            return False
    except OSError:
        return False
    deadline = time.monotonic() + max(0.0, timeout)
    for graceful in (True, False):
        leader_matches = _identity_matches(retained)
        if leader_matches and not _leader_owner_matches(retained):
            _restore_build_identity_after_failed_stop(repo_root, retained, prior)
            return False
        members = _owned_group_members(retained)
        try:
            pgid = int(retained["pgid"])
            session_id = int(retained["session_id"])
        except (TypeError, ValueError):
            _restore_build_identity_after_failed_stop(repo_root, retained, prior)
            return False
        owned_members = [
            member for member in members
            if member["pgid"] == pgid and member["session_id"] == session_id
        ]
        if not leader_matches and not owned_members:
            try:
                current_pid_identity = _proc_identity(int(retained["pid"]))
            except (KeyError, TypeError, ValueError):
                _restore_build_identity_after_failed_stop(repo_root, retained, prior)
                return False
            if current_pid_identity is not None:
                # PID exists but its kernel start/group identity differs: it
                # has been recycled. Preserve the fence and never signal it.
                _restore_build_identity_after_failed_stop(repo_root, retained, prior)
                return False
            cleared = _clear_build_identity_if_dead(
                repo_root, str(retained["owner_token"])
            )
            if not cleared:
                _restore_build_identity_after_failed_stop(repo_root, retained, prior)
            return cleared
        if pgid <= 0:
            _restore_build_identity_after_failed_stop(repo_root, retained, prior)
            return False

        # The snapshot above may become stale while stop decides what to do.
        # Reauthenticate the exact retained leader when it remains alive and
        # freshly rediscover at least one token-bearing member of the retained
        # group immediately before every signal. Once the leader has exited,
        # the authenticated surviving member keeps that group reserved and is
        # the authority for identity-safe escalation of the same owned tree.
        signal_leader_matches = _identity_matches(retained)
        if signal_leader_matches and not _leader_owner_matches(retained):
            _restore_build_identity_after_failed_stop(repo_root, retained, prior)
            return False
        signal_members = [
            member for member in _owned_group_members(retained)
            if member["pgid"] == pgid and member["session_id"] == session_id
        ]
        if not signal_members:
            _restore_build_identity_after_failed_stop(repo_root, retained, prior)
            return False
        if not signal_leader_matches:
            try:
                current_pid_identity = _proc_identity(int(retained["pid"]))
            except (KeyError, TypeError, ValueError):
                _restore_build_identity_after_failed_stop(repo_root, retained, prior)
                return False
            if current_pid_identity is not None:
                # The retained leader PID was recycled while its old owned
                # descendants survived. Never let that unrelated process
                # authorize a signal; the durable stopping fence remains.
                _restore_build_identity_after_failed_stop(repo_root, retained, prior)
                return False
        try:
            platform_io.signal_process_group(pgid, graceful=graceful)
        except ProcessLookupError:
            pass
        except OSError:
            _restore_build_identity_after_failed_stop(repo_root, retained, prior)
            return False
        phase_deadline = min(deadline, time.monotonic() + 2.0)
        while time.monotonic() < phase_deadline:
            if not _retained_tree_alive(retained):
                return _clear_build_identity_if_dead(
                    repo_root, str(retained["owner_token"])
                )
            time.sleep(0.02)
    _restore_build_identity_after_failed_stop(repo_root, retained, prior)
    return False


def _repo_has_readable_generation(repo_root: Path | str) -> bool:
    """True iff the canonical generation passes representative retrieval."""
    try:
        root = Path(repo_root).resolve()
        db_path = source_graph.resolve_db_path(root)
        if not db_path.exists():
            return False
        source_graph.probe_generation(db_path)
        return True
    except (
        OSError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
        sqlite3.Error,
        source_graph.SourceGraphError,
    ):
        return False


def _parse_utc(text: str) -> datetime | None:
    """Parse an ISO timestamp as an aware UTC datetime; None when unusable."""
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _generation_finished_after(repo_root: Path | str, requested_at: str) -> str:
    """``finished_at`` of the committed generation iff it finished after the request.

    Empty when there is no generation, it is a recorded failed build, it is
    unreadable, or it is not newer than ``requested_at`` -- each of which a
    refresh must never report as ``succeeded`` (NF-2026-02081).
    """
    requested = _parse_utc(requested_at)
    if requested is None:
        return ""
    try:
        db_path = source_graph.resolve_db_path(Path(repo_root).resolve())
        if not db_path.exists():
            return ""
        rows = _read_canonical_meta_readonly(repo_root, db_path)
        payload = json.loads(rows.get("last_build") or "{}")
    except (
        OSError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
        sqlite3.Error,
        source_graph.SourceGraphError,
    ):
        return ""
    if not isinstance(payload, dict) or payload.get("status") == "failed":
        return ""
    finished_at = str(payload.get("finished_at") or "")
    # NF-2026-03213: a reused refresh that started after the request vouches
    # for the unchanged generation through its verified_at receipt.
    finished = _parse_utc(_freshest(finished_at, str(rows.get("verified_at") or "")))
    if _parse_utc(finished_at) is None or finished is None or finished <= requested:
        return ""
    return finished_at


def _pid_liveness(pid: Any) -> str:
    """``alive``/``dead``/``unknown`` for one pid, never signalling it."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return "unknown"
    if pid == os.getpid():
        return "alive"
    if platform_io.is_windows():
        try:
            return "alive" if platform_io.windows_pid_is_alive(pid) else "dead"
        except (OSError, ValueError, TypeError):
            return "unknown"
    try:
        # Signal 0 performs only the existence/permission check on POSIX.
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "alive"
    except OSError:
        return "unknown"
    return "alive"


def _standby_lease_holder(repo_root: Path | str) -> dict[str, Any]:
    """Whether the writer lease is held right now, and by which pid.

    ``held`` is None when the lock backend cannot answer; the caller then
    neither builds nor reports success.
    """
    root = Path(repo_root).resolve()
    held: bool | None
    probe_error = ""
    try:
        with source_graph.index_write_lease(root) as acquired:
            held = not acquired
    except source_graph.SourceGraphError as exc:
        held = None
        probe_error = f"{type(exc).__name__}:{exc}"[:200]
    record = source_graph.read_index_write_lease_holder(root) if held else {}
    pid = record.get("pid")
    holder: dict[str, Any] = {
        "held": held,
        "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
        "liveness": _pid_liveness(pid) if held else "",
        "acquired_at": str(record.get("acquired_at") or ""),
    }
    if held and holder["pid"] is None:
        holder["liveness"] = "unknown"
    if probe_error:
        holder["probe_error"] = probe_error
    return holder


def _refresh_handoff_path(repo_root: Path | str) -> Path:
    return source_graph.resolve_db_path(Path(repo_root).resolve()).parent / REFRESH_HANDOFF_FILE


def _publish_refresh_handoff(
    repo_root: Path | str, requested_at: str, *, job_id: str = ""
) -> bool:
    """Durably hand one refresh request to whichever process holds the lease."""
    try:
        path = _refresh_handoff_path(repo_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        current = _read_refresh_handoff(repo_root)
        current_at = _parse_utc(str(current.get("requested_at") or ""))
        requested = _parse_utc(requested_at)
        if current_at is not None and requested is not None and current_at >= requested:
            return True  # an equal-or-newer request is already handed off
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        payload = json.dumps(
            {
                "schema_id": "aiworkhub.source_graph.refresh_handoff.v1",
                "repo_root": str(Path(repo_root).resolve()),
                "requested_at": requested_at,
                "requester_pid": os.getpid(),
                "job_id": job_id,
            },
            sort_keys=True,
        )
        try:
            tmp.write_text(payload + "\n", encoding="utf-8")
            platform_io.atomic_replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return True
    except (OSError, source_graph.SourceGraphError):
        return False


def _read_refresh_handoff(repo_root: Path | str) -> dict[str, Any]:
    try:
        value = json.loads(_refresh_handoff_path(repo_root).read_text(encoding="utf-8"))
    except (OSError, ValueError, source_graph.SourceGraphError):
        return {}
    return value if isinstance(value, dict) else {}


_STALE_QUERY_CONNECTION_MARKERS = (
    "database schema has changed",
    "attempt to write a readonly database",
)
_STALE_QUERY_CONNECTION_CODES = frozenset(
    code
    for code in (
        getattr(sqlite3, "SQLITE_READONLY", None),
        getattr(sqlite3, "SQLITE_SCHEMA", None),
    )
    if code is not None
)


def _close_query_connection(conn: sqlite3.Connection | None) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except sqlite3.Error:
        pass


def _is_stale_query_connection_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.Error):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None and code in _STALE_QUERY_CONNECTION_CODES:
        return True
    text = str(exc).casefold()
    return any(marker in text for marker in _STALE_QUERY_CONNECTION_MARKERS)


# Primary result codes SQLITE_BUSY / SQLITE_LOCKED (literals: Python 3.10 has
# no sqlite3 constants for them).
_SQLITE_BUSY_PRIMARY_CODES = frozenset({5, 6})
_SQLITE_BUSY_MARKERS = ("database is locked", "database table is locked", "database is busy")
_RECOVERY_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")


def _is_sqlite_busy_error(exc: BaseException) -> bool:
    """Whether ``exc`` (or the error it carries) is SQLite busy/locked contention."""
    for candidate in (exc, exc.__cause__, exc.__context__):
        if not isinstance(candidate, sqlite3.Error):
            continue
        code = getattr(candidate, "sqlite_errorcode", None)
        if code is not None:
            if (code & 0xFF) in _SQLITE_BUSY_PRIMARY_CODES:
                return True
            continue
        text = str(candidate).casefold()
        if any(marker in text for marker in _SQLITE_BUSY_MARKERS):
            return True
    return False


def _is_publish_contention(exc: BaseException) -> bool:
    if _is_sqlite_busy_error(exc):
        return True
    # Only Windows denies the atomic replace while a reader holds the file;
    # elsewhere a PermissionError is a real failure, not contention.
    if not platform_io.is_windows():
        return False
    return any(
        isinstance(candidate, PermissionError)
        for candidate in (exc, exc.__cause__, exc.__context__)
    )


def _recovery_snapshot(db_path: Path) -> tuple[tuple[int, int] | None, ...]:
    """(st_size, st_mtime_ns) of canonical and each sidecar, None when missing."""
    snapshot: list[tuple[int, int] | None] = []
    for path in (db_path, *(Path(f"{db_path}{s}") for s in _RECOVERY_SIDECAR_SUFFIXES)):
        try:
            stat = path.stat()
        except FileNotFoundError:
            snapshot.append(None)
            continue
        snapshot.append((stat.st_size, stat.st_mtime_ns))
    return tuple(snapshot)


def _recovery_error_text(label: str, exc: BaseException, *, limit: int = 300) -> str:
    """Render ``exc`` for health, never leaking raw SQLite contention text."""
    if _is_sqlite_busy_error(exc):
        return f"{label or type(exc).__name__}:sqlite_busy"
    text = f"{type(exc).__name__}:{exc}"
    return (f"{label}:{text}" if label else text)[:limit]


def _copy_recovery_sidecars(canonical: Path, staging: Path) -> None:
    """Copy non-empty canonical sidecars beside ``staging`` under matching names."""
    copied_wal = False
    for suffix in _RECOVERY_SIDECAR_SUFFIXES:
        if suffix == "-shm" and not copied_wal:
            continue
        source = Path(f"{canonical}{suffix}")
        try:
            if source.stat().st_size <= 0:
                continue
        except FileNotFoundError:
            continue
        shutil.copyfile(source, f"{staging}{suffix}")
        copied_wal = copied_wal or suffix == "-wal"


def _remove_recovery_sidecars(staging: Path) -> None:
    for suffix in _RECOVERY_SIDECAR_SUFFIXES:
        try:
            Path(f"{staging}{suffix}").unlink(missing_ok=True)
        except OSError:
            pass


def _recovered_generation(conn: sqlite3.Connection) -> tuple[str, str, int]:
    """Validate and return the recovered ``meta.last_build`` identity."""
    row = conn.execute("SELECT value FROM meta WHERE key='last_build'").fetchone()
    if row is None:
        # A recovered database must carry a generation identity; an absent
        # row is not an acceptable recovered state.
        raise KeyError("last_build")
    payload = json.loads(str(row["value"]))
    if not isinstance(payload, dict):
        raise TypeError("last_build payload is not a JSON object")
    build_revision = payload.get("build_revision")
    finished_at = payload.get("finished_at")
    files_seen = payload.get("files_seen")
    if (
        not isinstance(build_revision, str)
        or not build_revision
        or not isinstance(finished_at, str)
        or not finished_at
    ):
        raise ValueError("missing or empty generation metadata")
    if not isinstance(files_seen, int) or isinstance(files_seen, bool) or files_seen < 0:
        raise ValueError("files_seen must be a nonnegative integer")
    return build_revision, finished_at, files_seen


def _live_index_holder_evidence(repo_root: Path | str) -> str:
    daemon = get_daemon(repo_root)
    if daemon is not None and daemon.is_running():
        with daemon._state_lock:
            status = daemon._status
            build_process = daemon._build_process
        if status in {STATUS_INDEXING, STATUS_RECOVERY} or build_process is not None:
            return f"live_holder:daemon:{status}"
    try:
        with source_graph.index_write_lease(Path(repo_root).resolve()) as acquired:
            if not acquired:
                return "live_holder:index_write_lease"
    except source_graph.SourceGraphError as exc:
        return f"live_holder:{type(exc).__name__}:{exc}"[:300]
    return ""


def _with_verified(db_path: Path, rows: dict[str, str]) -> dict[str, str]:
    """Add the ``verified_at`` row a reused refresh left for this generation.

    NF-2026-03213: a no-op refresh rewrites no byte of the database, only the
    small receipt beside it. A missing, unreadable or foreign receipt is no
    row, never an error.
    """

    record = sgverified.read_verified(db_path, rows.get("last_build"))
    if record is not None:
        rows["verified_at"] = record["verified_at"]
    return rows


def _freshest(finished_at: str, verified_at: str) -> str:
    """The later of a generation's ``finished_at`` and its ``verified_at``."""

    finished = _parse_utc(finished_at)
    verified = _parse_utc(verified_at)
    if verified is not None and (finished is None or verified > finished):
        return verified_at
    return finished_at


def _verdict_for_generation(verdict: Any, report: dict[str, Any]) -> bool:
    """Whether ``verdict`` is an ok round-trip proven for ``report``'s generation."""

    finished_at = str(report.get("finished_at") or "")
    build_revision = str(report.get("build_revision") or source_graph.BUILD_REVISION)
    return bool(
        isinstance(verdict, dict)
        and verdict.get("ok") is True
        and finished_at
        and verdict.get("finished_at") == finished_at
        and verdict.get("build_revision") == build_revision
    )


def _persisted_verdict(repo_root: Path, report: dict[str, Any]) -> dict[str, Any] | None:
    """The live ``recommendation_roundtrip`` row when it proves this generation.

    A missing, unreadable, failed or other-generation row is no verdict, and
    the caller probes as before.
    """

    try:
        db_path = source_graph.resolve_db_path(Path(repo_root).resolve())
        rows = _read_canonical_meta_readonly(repo_root, db_path)
        verdict = json.loads(rows.get("recommendation_roundtrip") or "null")
    except (OSError, ValueError, TypeError, sqlite3.Error, source_graph.SourceGraphError):
        return None
    return dict(verdict) if _verdict_for_generation(verdict, report) else None


def _execute_canonical_meta_query(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        str(row["key"]): str(row["value"])
        for row in conn.execute(
            "SELECT key, value FROM meta WHERE key IN "
            "('last_build','index_quality','recommendation_roundtrip')"
        )
    }


def _read_canonical_meta_readonly(
    repo_root: Path | str, db_path: Path
) -> dict[str, str]:
    """Read generation meta on a read-only connection.

    A stale unheld query connection is closed, reopened read-only, and retried
    exactly once. A live holder or any non-stale SQLite error fails closed
    without opening writable.
    """
    conn: sqlite3.Connection | None = None
    try:
        conn = source_graph.connect(db_path, read_only=True)
        # NF-2026-03244: the self-check is a sidecar; a stale or damaged one yields
        # the older generation's meta row, never an error.
        return sgext3.with_roundtrip(
            db_path, _with_verified(db_path, _execute_canonical_meta_query(conn))
        )
    except sqlite3.Error as exc:
        _close_query_connection(conn)
        conn = None
        if not _is_stale_query_connection_error(exc):
            raise
        holder = _live_index_holder_evidence(repo_root)
        if holder:
            raise sqlite3.OperationalError(holder) from exc
        conn = source_graph.connect(db_path, read_only=True)
        return _with_verified(db_path, _execute_canonical_meta_query(conn))
    finally:
        _close_query_connection(conn)


class SourceGraphDaemon:
    """Owns exactly one background Source Graph indexing thread for one
    repository. Never constructed directly by callers outside this
    module's registry functions (``ensure_started``/``stop_daemon``)."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        refresh_interval_seconds: float = DEFAULT_REFRESH_INTERVAL_SECONDS,
        stale_after_seconds: float | None = None,
        standby_wait_seconds: float | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        # Writer-loop handoff polling state (NF-2026-02081): the idle wait's
        # slice length, the start of this process's last build and the
        # last-seen handoff record identity.
        self._handoff_poll_seconds = _REFRESH_HANDOFF_POLL_SECONDS
        self._last_build_started_at = ""
        # (end monotonic, wall-clock seconds) of the last build this daemon ran.
        self._last_build_wall: tuple[float, float] | None = None
        self._handoff_path: Path | None = None
        self._handoff_seen_key: tuple[int, int, int] | None = None
        # Bound on how long a STANDBY refresh waits for the lease holder's
        # newer generation before failing by name (NF-2026-02081).
        self.standby_wait_seconds = max(
            0.0,
            float(
                DEFAULT_STANDBY_REFRESH_WAIT_SECONDS
                if standby_wait_seconds is None
                else standby_wait_seconds
            ),
        )
        self.refresh_interval_seconds = max(
            MIN_REFRESH_INTERVAL_SECONDS, float(refresh_interval_seconds)
        )
        default_stale_after = max(
            MIN_STALE_AFTER_SECONDS,
            self.refresh_interval_seconds * DEFAULT_STALE_MULTIPLIER,
        )
        self.stale_after_seconds = max(
            self.refresh_interval_seconds,
            (
                float(stale_after_seconds)
                if stale_after_seconds is not None
                else default_stale_after
            ),
        )
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._refresh_event = threading.Event()
        # Non-overlapping guard: the periodic loop and an explicit
        # refresh_now() never build this repository's database concurrently.
        self._build_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._status = STATUS_STOPPED
        self._last_report: dict[str, Any] | None = None
        self._last_error: str = ""
        self._last_slot_contention_at: str = ""
        self._last_run_at: str = ""
        self._last_success_at: str = ""
        self._started_at: str = ""
        self._build_completed = threading.Event()
        configured_execution = os.environ.get(
            BUILD_EXECUTION_ENV, BUILD_EXECUTION_SUBPROCESS
        ).strip().lower()
        self._build_execution = (
            BUILD_EXECUTION_THREAD
            if configured_execution == BUILD_EXECUTION_THREAD
            else BUILD_EXECUTION_SUBPROCESS
        )
        self._process_lock = threading.Lock()
        self._build_process: subprocess.Popen[str] | None = None
        self._build_owner_token = uuid.uuid4().hex
        # Exact owned process-group identity of ``_build_process`` (its
        # session/group-leader pid on POSIX; ``None`` on Windows, where the
        # tree is reaped by PID via ``taskkill /T``). Captured while the child
        # is un-reaped so a later PID reuse can never target an unrelated
        # process or group. See ``_terminate_build_process``.
        self._build_pgid: int | None = None
        # Power-loss recovery: single-flight writable recovery before any
        # readonly probe when a non-empty SQLite journal/WAL exists.
        self._recovery_lock = threading.Lock()
        self._recovery_phase: str = ""
        self._recovery_elapsed: float = 0.0
        self._recovery_error: str = ""
        # True while _recovery_error came from a retryable (contention) result.
        self._recovery_error_retryable: bool = False
        self._last_known_good_generation: dict[str, Any] = {}
        self._recovery_started_at: float = 0.0
        # One durable refresh job per coalesced request wave. The daemon thread
        # is the sole consumer; callers only reserve/observe jobs.
        self._pending_refresh_job: dict[str, Any] | None = None
        self._active_refresh_job: dict[str, Any] | None = None
        self._last_refresh_job: dict[str, Any] | None = None
        # What the loop thread is doing and when it next ticks, so a queued
        # refresh job always names who will consume it (NF-2026-01565).
        self._loop_phase: str = ""
        self._loop_phase_since: str = ""
        self._next_tick_at: str = ""
        # B953: this daemon's claim on the repository's single cross-process
        # writer owner (source_graph_writer) and the last claim outcome.
        self._writer_claimant = f"daemon:{uuid.uuid4().hex}"
        self._writer_state: dict[str, Any] = {}

    def _refresh_job_path(self) -> Path:
        return source_graph.resolve_db_path(self.repo_root).parent / "refresh-job.json"

    def _persist_refresh_job(self, job: dict[str, Any]) -> tuple[bool, str]:
        """Atomically persist one bounded refresh outcome beside the index."""

        try:
            path = self._refresh_job_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            payload = json.dumps(job, sort_keys=True, separators=(",", ":")) + "\n"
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
            return True, ""
        except (OSError, source_graph.SourceGraphError) as exc:
            return False, f"refresh_job_persist:{type(exc).__name__}:{exc}"[:300]

    def _begin_refresh_job(self) -> dict[str, Any] | None:
        with self._state_lock:
            if self._pending_refresh_job is None:
                return None
            job = dict(self._pending_refresh_job)
            self._pending_refresh_job = None
            job.update({"state": "running", "started_at": _utcnow()})
            self._active_refresh_job = job
            self._last_refresh_job = job
        ok, error = self._persist_refresh_job(job)
        if not ok:
            self._finish_refresh_job(job, state="failed", error=error)
            return None
        return job

    def _finish_refresh_job(
        self,
        job: dict[str, Any],
        *,
        state: str,
        error: str = "",
        standby: dict[str, Any] | None = None,
    ) -> None:
        with self._state_lock:
            finished = {
                **job,
                "state": state,
                "finished_at": _utcnow(),
                "error": str(error or "")[:500],
                "report": dict(self._last_report) if self._last_report else None,
            }
            if standby is not None:
                # How a STANDBY refresh was resolved, or which holder did not
                # answer it (NF-2026-02081).
                finished["standby"] = dict(standby)
            if (
                self._active_refresh_job is not None
                and self._active_refresh_job.get("job_id") == job.get("job_id")
            ):
                self._active_refresh_job = None
            self._last_refresh_job = finished
        persisted, persist_error = self._persist_refresh_job(finished)
        if not persisted:
            with self._state_lock:
                self._last_refresh_job = {
                    **finished,
                    "state": "failed",
                    "error": persist_error,
                }

    def _reserve_refresh_job(self) -> tuple[dict[str, Any], bool]:
        """Create (or coalesce into) one pending/active durable refresh job.

        Shared by ``request_refresh()`` and ``refresh_now()`` so both entry
        points expose the same job identity/coalescing contract.
        """
        with self._state_lock:
            existing = self._pending_refresh_job or self._active_refresh_job
            if existing is not None:
                return dict(existing), True
            job = {
                "schema_id": "aiworkhub.source_graph.refresh_job.v1",
                "job_id": uuid.uuid4().hex,
                "repo_root": str(self.repo_root),
                "state": "queued",
                "requested_at": _utcnow(),
                "started_at": "",
                "finished_at": "",
                "error": "",
                "report": None,
            }
            self._pending_refresh_job = job
            self._last_refresh_job = job
            return job, False

    def _refresh_terminal_state(self, status: str, error: str) -> tuple[str, str]:
        """Map a post-build daemon status to a truthful refresh-job state.

        NF-2026-02081: STANDBY is never ``succeeded`` by itself -- a readable
        generation older than the request is not the refresh that was asked
        for. ``_settle_refresh_job`` resolves STANDBY through the lease holder
        and only reaches this mapping for a STANDBY it could not resolve.
        """
        if status in {STATUS_READY, STATUS_EMPTY}:
            return "succeeded", ""
        if status == STATUS_STANDBY:
            return "failed", error or STANDBY_HOLDER_DID_NOT_REFRESH
        return "failed", error or f"refresh_terminal_status:{status}"

    def _settle_refresh_job(self, job: dict[str, Any]) -> None:
        """Finish one refresh job after a build attempt that actually ran."""
        with self._state_lock:
            status = self._status
            error = self._last_error
        if status != STATUS_STANDBY:
            state, terminal_error = self._refresh_terminal_state(status, error)
            self._finish_refresh_job(job, state=state, error=terminal_error)
            return
        requested_at = str(job.get("requested_at") or "") or _utcnow()
        state, terminal_error, standby = self._resolve_standby_refresh(
            requested_at, job_id=str(job.get("job_id") or "")
        )
        self._finish_refresh_job(job, state=state, error=terminal_error, standby=standby)

    def _claim_writer(self) -> dict[str, Any]:
        """Claim (or keep) the repository's cross-process writer owner (B953).

        Never raises: a lock backend that cannot answer is reported as
        ``writer_owner_unavailable`` so the caller fails closed by name.
        """
        try:
            claim = source_graph_writer.claim(self.repo_root, self._writer_claimant)
        except (OSError, source_graph_writer.WriterOwnerError) as exc:
            claim = {
                "owner": False,
                "reason": f"{source_graph_writer.REASON_UNAVAILABLE}:{exc}"[:300],
                "holder": {},
            }
        state = {
            "owner": bool(claim.get("owner")),
            "reason": str(claim.get("reason") or ""),
            "holder": dict(claim.get("holder") or {}),
            "took_over_from": claim.get("took_over_from"),
            "checked_at": _utcnow(),
        }
        with self._state_lock:
            previous = self._writer_state
            if state["owner"] and state["took_over_from"] is None and previous.get("owner"):
                state["took_over_from"] = previous.get("took_over_from")
            self._writer_state = state
        return state

    def _release_writer(self) -> None:
        try:
            released = source_graph_writer.release(self.repo_root, self._writer_claimant)
        except OSError as exc:
            self._note_writer_error("release", exc)
            return
        if released:
            with self._state_lock:
                self._writer_state = {
                    **self._writer_state,
                    "owner": False,
                    "reason": "released",
                    "released_at": _utcnow(),
                }

    def _note_writer_error(self, operation: str, exc: BaseException) -> None:
        with self._state_lock:
            self._writer_state = {
                **self._writer_state,
                "error": f"{operation}:{type(exc).__name__}:{exc}"[:300],
            }

    def _claim_writer_requests(self) -> list[str]:
        """As owner, bind every queued cross-process request to this build."""
        try:
            return source_graph_writer.claim_requests(self.repo_root)
        except (OSError, source_graph_writer.WriterOwnerError) as exc:
            self._note_writer_error("claim_requests", exc)
            return []

    def _later_version_waits(self) -> bool:
        """Whether a live process of a later build revision queued a refresh."""
        try:
            return any(
                sgverified.earlier(
                    source_graph.BUILD_REVISION, str(record.get("build_revision") or "")
                )
                and source_graph_writer.identity_liveness(record.get("requester"))
                == source_graph_writer.LIVENESS_ALIVE
                for record in source_graph_writer.pending_requests(self.repo_root)
            )
        except (OSError, source_graph_writer.WriterOwnerError) as exc:
            self._note_writer_error("pending_requests", exc)
            return False

    def _settle_writer_requests(self, request_ids: list[str]) -> None:
        """Publish this build's outcome to the requests it claimed.

        A build that never produced a terminal outcome (standby behind a
        legacy lease holder, stopped) hands its requests back to the inbox.
        """
        if not request_ids:
            return
        with self._state_lock:
            status = self._status
            error = self._last_error
            report = dict(self._last_report or {})
        outcome: dict[str, Any] = {"status": status, "owner_pid": os.getpid()}
        if status in {STATUS_READY, STATUS_EMPTY}:
            state = source_graph_writer.STATE_SUCCEEDED
            error = ""
            outcome.update(
                {
                    "build_revision": str(report.get("build_revision") or ""),
                    "finished_at": str(report.get("finished_at") or ""),
                    "files_seen": int(report.get("files_seen") or 0),
                }
            )
        elif status in {STATUS_DEGRADED, STATUS_CORRUPT}:
            state = source_graph_writer.STATE_FAILED
            error = error or f"refresh_terminal_status:{status}"
        else:
            state = source_graph_writer.STATE_QUEUED
        try:
            source_graph_writer.finish_requests(
                self.repo_root, request_ids, state=state, error=error, outcome=outcome
            )
        except (OSError, source_graph_writer.WriterOwnerError) as exc:
            self._note_writer_error("finish_requests", exc)

    def _writer_inbox_has_work(self) -> bool:
        """Route queued cross-process requests into this daemon's job queue.

        Only the writer owner (or a process that takes a dead owner's stale
        lock over right now) consumes them, through the same
        ``_reserve_refresh_job`` every local refresh uses.
        """
        try:
            if not source_graph_writer.has_pending_requests(self.repo_root):
                return False
        except (OSError, source_graph_writer.WriterOwnerError):
            return False
        if not self._claim_writer().get("owner"):
            return False
        job, coalesced = self._reserve_refresh_job()
        if not coalesced:
            persisted, persist_error = self._persist_refresh_job(job)
            if not persisted:
                with self._state_lock:
                    if self._pending_refresh_job is job:
                        self._pending_refresh_job = None
                self._finish_refresh_job(job, state="failed", error=persist_error)
        return True

    def _resolve_standby_refresh(
        self, requested_at: str, *, job_id: str = ""
    ) -> tuple[str, str, dict[str, Any]]:
        """Resolve a STANDBY refresh truthfully (NF-2026-02081, B953).

        The request is queued durably to the repository's writer owner and
        also published as the legacy handoff record, then this waits --
        bounded by ``standby_wait_seconds`` -- until the owner reports that
        exact request done. Whenever this process is or becomes the writer
        owner (the owner exited, or its stale lock is taken over) it answers
        the request itself: from a canonical generation a legacy lease holder
        finished after ``requested_at``, or by building; a never-built
        repository therefore gets its first generation here. Otherwise the
        refresh fails as ``standby_holder_did_not_refresh`` with the holder's
        pid and liveness -- never ``succeeded`` on an older generation.
        """
        request_id = ""
        request_error = ""
        try:
            request_id = str(
                source_graph_writer.submit_request(
                    self.repo_root,
                    requested_at=requested_at,
                    job_id=job_id,
                    origin="standby_refresh",
                    build_revision=source_graph.BUILD_REVISION,
                )["request_id"]
            )
        except (OSError, source_graph_writer.WriterOwnerError) as exc:
            request_error = f"{type(exc).__name__}:{exc}"[:300]
        _publish_refresh_handoff(self.repo_root, requested_at, job_id=job_id)
        try:
            return self._await_standby_refresh(requested_at, request_id, request_error)
        finally:
            if not self.is_running():
                # Without a live loop nothing would serve the inbox: never
                # keep the durable ownership past this call.
                self._release_writer()

    def _await_standby_refresh(
        self, requested_at: str, request_id: str, request_error: str
    ) -> tuple[str, str, dict[str, Any]]:
        deadline = time.monotonic() + self.standby_wait_seconds
        attempts = 0
        holder: dict[str, Any] = {}
        writer = {"requested_at": requested_at, "writer_request_id": request_id}
        if request_error:
            writer["writer_request_error"] = request_error
        while True:
            if request_id:
                record = source_graph_writer.read_request(self.repo_root, request_id)
                state = record.get("state")
                if state in source_graph_writer.TERMINAL_STATES:
                    served_by = record.get("claimed_by") or {}
                    resolution = {
                        **writer,
                        "resolved_by": "writer_owner_request",
                        "served_by_pid": served_by.get("pid"),
                        "generation_finished_at": str(
                            (record.get("outcome") or {}).get("finished_at") or ""
                        ),
                        "takeover_attempts": attempts,
                    }
                    if state == source_graph_writer.STATE_SUCCEEDED:
                        return "succeeded", "", resolution
                    error = f"writer_owner_request_failed:{record.get('error') or 'unknown'}"
                    return "failed", error[:500], resolution
            claim = self._claim_writer()
            if claim["owner"]:
                finished_at = _generation_finished_after(self.repo_root, requested_at)
                if finished_at:
                    if request_id:
                        source_graph_writer.withdraw_request(self.repo_root, request_id)
                    return "succeeded", "", {
                        "requested_at": requested_at,
                        "resolved_by": "lease_holder_generation",
                        "generation_finished_at": finished_at,
                        "takeover_attempts": attempts,
                    }
                holder = _standby_lease_holder(self.repo_root)
                if holder.get("held") is False and self._run_one_build():
                    attempts += 1
                    with self._state_lock:
                        status = self._status
                        error = self._last_error
                    if status in {STATUS_READY, STATUS_EMPTY}:
                        return "succeeded", "", {
                            "requested_at": requested_at,
                            "resolved_by": "lease_takeover_build",
                            "generation_finished_at": _generation_finished_after(
                                self.repo_root, requested_at
                            ),
                            "takeover_attempts": attempts,
                        }
                    if status != STATUS_STANDBY:
                        state, terminal_error = self._refresh_terminal_state(status, error)
                        return state, terminal_error, {
                            "requested_at": requested_at,
                            "resolved_by": "lease_takeover_build_failed",
                            "takeover_attempts": attempts,
                        }
                    # Lost the lease race to another writer: keep waiting on it.
            else:
                owner = claim["holder"]
                unavailable = claim["reason"].startswith(
                    source_graph_writer.REASON_UNAVAILABLE
                )
                holder = {
                    "held": None if unavailable else True,
                    "kind": "writer_owner",
                    "pid": owner.get("pid"),
                    "liveness": owner.get("liveness") or "unknown",
                    "acquired_at": str(owner.get("acquired_at") or ""),
                    "reason": claim["reason"],
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if self._stop_event.wait(min(_STANDBY_POLL_SECONDS, remaining)):
                return "failed", "standby_wait_stopped", {
                    "requested_at": requested_at,
                    "resolved_by": "",
                    "holder": holder,
                    "takeover_attempts": attempts,
                }
        error = (
            f"{STANDBY_HOLDER_DID_NOT_REFRESH}:holder_pid={holder.get('pid')}"
            f":holder_liveness={holder.get('liveness') or 'unknown'}"
            f":waited_seconds={self.standby_wait_seconds:g}"
        )
        return "failed", error[:500], {
            "requested_at": requested_at,
            "resolved_by": "",
            "holder": holder,
            "takeover_attempts": attempts,
            "waited_seconds": self.standby_wait_seconds,
        }

    def _honor_refresh_handoff(self, build_started_at: str) -> None:
        """As lease holder, schedule one follow-up build for a newer handoff.

        A standby requester's handoff recorded after this build started is
        not covered by it, so the loop builds once more right away instead of
        leaving the requester to wait out a whole interval.
        """
        if self._stop_event.is_set():
            return
        with self._state_lock:
            status = self._status
        if status not in {STATUS_READY, STATUS_EMPTY}:
            return
        handoff = _read_refresh_handoff(self.repo_root)
        requested = _parse_utc(str(handoff.get("requested_at") or ""))
        started = _parse_utc(build_started_at)
        if requested is not None and started is not None and requested > started:
            self._refresh_event.set()

    @staticmethod
    def _new_process_group_popen_kwargs() -> dict[str, Any]:
        """Platform-appropriate ``Popen`` kwargs that make the build subprocess
        the leader of a fresh, owned process group/session.

        A dedicated group/session is what lets ``stop()`` reap the ENTIRE build
        tree -- including ``ProcessPoolExecutor`` workers that inherit this
        daemon's stdout/stderr pipes -- as a single unit. Without it, killing
        only the parent leaves those grandchildren holding the pipe write-ends
        open, which would deadlock any subsequent ``communicate()``.
        """
        return dict(platform_io.process_group_launch_kwargs())

    def _signal_process_tree(
        self,
        process: subprocess.Popen[str],
        pgid: int | None,
        *,
        graceful: bool,
    ) -> None:
        """Signal the entire owned build tree, never an unrelated process/group.

        Callers guarantee ``process`` is still live and un-reaped (its PID
        therefore cannot have been reused), so signalling the exact captured
        group is safe. If the owned identity is unknown, this fails closed to
        the single child handle rather than guessing another group.
        """
        if platform_io.is_windows():
            taskkill = _windows_taskkill_path()
            if taskkill is None:
                # Never search PATH for a privileged process-control executable.
                self._signal_single_child(process, graceful=graceful)
                return
            args = [taskkill, "/T", "/PID", str(process.pid)]
            if not graceful:
                args.insert(1, "/F")
            try:
                subprocess.run(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    check=False,
                )
                return
            except (OSError, subprocess.SubprocessError):
                # taskkill unavailable -- fall back to the exact child handle.
                self._signal_single_child(process, graceful=graceful)
                return
        if pgid is None or pgid <= 0:
            # Unknown owned identity: fail closed to the exact child only.
            self._signal_single_child(process, graceful=graceful)
            return
        try:
            platform_io.signal_process_group(pgid, graceful=graceful)
        except ProcessLookupError:
            pass
        except OSError:
            # The group is gone or not ours to signal -- never widen the blast
            # radius; fall back to the exact child handle we still own.
            self._signal_single_child(process, graceful=graceful)

    @staticmethod
    def _signal_single_child(
        process: subprocess.Popen[str], *, graceful: bool
    ) -> None:
        try:
            if graceful:
                process.terminate()
            else:
                process.kill()
        except (ProcessLookupError, OSError):
            pass

    @staticmethod
    def _wait_bounded(process: subprocess.Popen[str], *, timeout: float) -> bool:
        try:
            process.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False

    @staticmethod
    def _pipe_write_end_still_open(process: subprocess.Popen[str]) -> bool:
        """True iff a live process still holds the write-end of an inherited
        stdout/stderr pipe -- i.e. a same-group descendant we spawned is alive.

        This daemon's build pipes are private: only the build subprocess and
        the descendants that inherited its file descriptors can hold their
        write-ends. Once the group leader has exited, a still-open write-end is
        therefore race-free proof that an owned grandchild survives and keeps
        the owned process group non-empty (which reserves the leader's
        PID/PGID against reuse). ``select.poll`` reports ``POLLHUP`` on the
        read-end exactly when every write-end is closed, so this is
        non-destructive (no bytes are consumed) and never blocks. Windows lacks
        ``select.poll``; there we cannot make this determination and
        conservatively report "open" so no separate reuse guard weakens.
        """
        return platform_io.pipe_write_end_still_open(
            (getattr(process, "stdout", None), getattr(process, "stderr", None))
        )

    def _wait_owned_group_pipes_closed(
        self, process: subprocess.Popen[str], *, timeout: float
    ) -> bool:
        """Bounded wait until no owned descendant holds an inherited pipe open.

        Used only after the group has been signalled: the SIGKILL closes the
        surviving grandchild's inherited write-ends promptly, so this converges
        near-instantly and is capped by ``timeout`` regardless.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        while self._pipe_write_end_still_open(process):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        return True

    def _reap_owned_group_descendants(
        self,
        process: subprocess.Popen[str],
        pgid: int | None,
        *,
        grace_first: bool,
    ) -> None:
        """Reap any owned descendant that outlived the exited group leader.

        The leader's exit is NOT proof the whole tree died: a same-group
        descendant that inherited this daemon's stdout/stderr pipes may still
        be alive. A still-open inherited pipe write-end is race-free proof that
        such a descendant survives, which keeps the owned process group
        non-empty and therefore reserves the leader's PID/PGID against reuse --
        so signalling the exact captured group is still safe. Fails closed
        (signals nothing) when no such descendant survives, the owned identity
        is unknown, or on Windows (no reserved-group guarantee). ``grace_first``
        gives a descendant that has not yet received a group SIGTERM a graceful
        chance before the group SIGKILL; when the group was already SIGTERM'd it
        is ``False`` so a signal-ignoring descendant is escalated immediately.
        """
        if platform_io.is_windows() or pgid is None or pgid <= 0:
            return
        if not self._pipe_write_end_still_open(process):
            return
        if grace_first:
            self._signal_process_tree(process, pgid, graceful=True)
            if self._wait_owned_group_pipes_closed(process, timeout=2.0):
                return
        self._signal_process_tree(process, pgid, graceful=False)
        self._wait_owned_group_pipes_closed(process, timeout=2.0)

    def _terminate_build_process(self) -> None:
        """Terminate and reap the ENTIRE owned build process tree with bounded
        waits.

        The build subprocess leads its own process group/session (see
        ``_run_build_subprocess``), so a graceful group SIGTERM followed, only
        if needed, by a group SIGKILL kills its ``ProcessPoolExecutor`` workers
        too. Fails closed when no owned identity survives so a reused PID/PGID
        is never targeted.
        """
        with self._process_lock:
            process = self._build_process
            pgid = self._build_pgid
        if process is None:
            return
        if process.poll() is None:
            # The leader is still live and un-reaped, so its PID (== the owned
            # pgid) cannot have been recycled: signal the exact owned group and
            # bound each wait on the leader itself.
            self._signal_process_tree(process, pgid, graceful=True)
            if self._wait_bounded(process, timeout=2.0):
                # The leader exited, but that is not proof the whole tree died:
                # a pipe-inheriting grandchild can ignore the group SIGTERM and
                # outlive it. It already received that group SIGTERM, so escalate
                # any survivor straight to a group SIGKILL and bound the wait on
                # inherited-pipe closure.
                self._reap_owned_group_descendants(process, pgid, grace_first=False)
                return
            self._signal_process_tree(process, pgid, graceful=False)
            self._wait_bounded(process, timeout=2.0)
            # The group SIGKILL should have taken the whole tree, but confirm no
            # pipe-holding descendant outlived it before returning.
            self._reap_owned_group_descendants(process, pgid, grace_first=False)
            return
        # The leader has already exited/been reaped, so its PID -- and thus the
        # owned pgid -- is now eligible for reuse; a blind ``killpg`` could hit
        # an unrelated group. But a same-group descendant that inherited this
        # daemon's stdout/stderr pipes may still be alive, holding the drain
        # open and keeping the owned group non-empty. A non-empty owned group
        # reserves the leader PID/PGID against reuse for exactly as long as
        # that descendant lives, and a still-open inherited pipe write-end is
        # race-free proof that the descendant -- and therefore the exact owned
        # group -- is still ours. The leader never received our group SIGTERM,
        # so give a survivor a graceful chance first; otherwise (no such
        # descendant, unknown identity, or Windows, which has no reserved-group
        # guarantee) fail closed and signal nothing.
        self._reap_owned_group_descendants(process, pgid, grace_first=True)

    def _drain_after_stop(
        self,
        process: subprocess.Popen[str],
        pgid: int | None,
        *,
        timeout: float = 2.0,
    ) -> None:
        """Reap residual stdout/stderr after the tree is terminated, bounded.

        The owned tree is already dead, so its inherited pipe write-ends are
        closed and ``communicate`` reaches EOF promptly. If a writer somehow
        lingers past the timeout, force one final tree kill -- but ONLY while
        the original leader is still exact live and un-reaped, so its PID (==
        the owned pgid) is provably still reserved and the group signal cannot
        land on a recycled PID/PGID. Once the leader has been reaped that
        identity is eligible for reuse, so we never issue a second, stale group
        signal; we fail closed, close the pipes, and give up bounded rather
        than block the daemon thread forever.
        """
        try:
            process.communicate(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            pass
        # Establish exact live/un-reaped leader identity before force-signalling:
        # a since-reaped leader's PID (== the owned pgid) may already have been
        # recycled onto an unrelated process/group, so signalling it would widen
        # the blast radius. Fail closed and only drain when it cannot be proven
        # live and un-reaped.
        if process.poll() is None:
            self._signal_process_tree(process, pgid, graceful=False)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        self._wait_bounded(process, timeout=timeout)

    def _build_subprocess_command(self, *, incremental: bool) -> list[str]:
        return [
            sys.executable,
            "-m",
            "aiworkhub.source_graph_daemon",
            "--build-once",
            str(self.repo_root),
            "--incremental" if incremental else "--full",
        ]

    def _has_pending_journal(self) -> bool:
        """True when a non-empty SQLite journal or WAL sidecar exists for the
        canonical Source Graph database, signalling an interrupted write that
        must be recovered before any readonly probe.

        ``journal_mode=DELETE`` leaves ``<db>.sqlite-journal`` when a
        transaction was mid-flight at process exit.  A pre-existing WAL
        file (``-wal``) may also survive a crash.  A standalone ``-shm``
        shared-memory index is not a hot journal and does not trigger
        recovery.
        """
        try:
            db_path = source_graph.resolve_db_path(self.repo_root)
        except (source_graph.SourceGraphError, OSError):
            return False
        for suffix in ("-journal", "-wal"):
            candidate = Path(str(db_path) + suffix)
            try:
                if candidate.exists() and candidate.stat().st_size > 0:
                    return True
            except OSError:
                continue
        return False

    def _recover_database(self) -> dict[str, Any]:
        """Single-flight writable recovery of a potentially interrupted SQLite
        database.  Only one caller per daemon acquires the recovery lock;
        subsequent callers receive the coalesced result immediately.

        Returns a JSON-safe dict with ``recovered``: bool | None, ``error``: str,
        and ``phase``: str describing the terminal recovery stage.
        """
        if not self._recovery_lock.acquire(blocking=False):
            # Another thread already owns recovery -- coalesce.
            return {
                "recovered": None,
                "phase": self._recovery_phase,
                "error": self._recovery_error,
                "coalesced": True,
            }
        writer_lease = source_graph.index_write_lease(self.repo_root)
        try:
            writer_acquired = writer_lease.__enter__()
        except (source_graph.SourceGraphError, OSError) as exc:
            self._recovery_lock.release()
            with self._state_lock:
                self._recovery_error = (
                    f"resolve_path:{type(exc).__name__}:{exc}"[:300]
                )
                self._recovery_error_retryable = False
                self._recovery_phase = _RECOVERY_PHASE_DETECT
            return {
                "recovered": False,
                "phase": self._recovery_phase,
                "error": self._recovery_error,
            }
        if not writer_acquired:
            writer_lease.__exit__(None, None, None)
            self._recovery_lock.release()
            with self._state_lock:
                self._status = STATUS_STANDBY
                self._recovery_phase = _RECOVERY_PHASE_DETECT
                self._recovery_error = "writer_lease_held_by_other_process"
                self._recovery_error_retryable = True
            return {
                "recovered": False,
                "phase": self._recovery_phase,
                "error": self._recovery_error,
                "retryable": True,
            }
        try:
            self._recovery_started_at = time.monotonic()
            with self._state_lock:
                self._status = STATUS_RECOVERY
                self._recovery_phase = _RECOVERY_PHASE_DETECT
                self._recovery_elapsed = 0.0
                self._recovery_error = ""
                self._recovery_error_retryable = False
                # Snapshot the last-known-good canonical generation *before*
                # recovery mutates the database, so failed recovery can
                # preserve and re-expose this identity.
                if self._last_report:
                    self._last_known_good_generation = {
                        "build_revision": str(self._last_report.get("build_revision") or ""),
                        "finished_at": str(self._last_report.get("finished_at") or ""),
                        "files_seen": int(self._last_report.get("files_seen") or 0),
                    }
            try:
                db_path = source_graph.resolve_db_path(self.repo_root)
            except (source_graph.SourceGraphError, OSError) as exc:
                with self._state_lock:
                    self._recovery_error = f"resolve_path:{type(exc).__name__}:{exc}"[:300]
                    self._recovery_phase = _RECOVERY_PHASE_DETECT
                    self._recovery_elapsed = time.monotonic() - self._recovery_started_at
                    self._recovery_started_at = 0.0
                return {"recovered": False, "phase": self._recovery_phase, "error": self._recovery_error}

            if not db_path.exists():
                # No canonical database present.  A non-empty journal/WAL
                # sidecar surviving alongside a missing canonical DB means
                # the generation was removed mid-write: that is an explicit
                # degraded failure, NOT a clean "nothing to recover"
                # success.  Preserve the last-known-good generation and
                # freeze the elapsed diagnostic; never auto-delete or
                # fabricate readiness.
                if self._has_pending_journal():
                    with self._state_lock:
                        self._recovery_error = "missing_database_with_pending_journal"
                        self._recovery_phase = _RECOVERY_PHASE_DETECT
                        self._recovery_elapsed = (
                            time.monotonic() - self._recovery_started_at
                        )
                        self._recovery_started_at = 0.0
                        self._status = STATUS_DEGRADED
                    return {
                        "recovered": False,
                        "phase": self._recovery_phase,
                        "error": self._recovery_error,
                    }
                # No database yet and no pending journal -- genuinely
                # nothing to recover; this is a normal first-run state.
                with self._state_lock:
                    self._recovery_phase = ""
                    self._recovery_elapsed = (
                        time.monotonic() - self._recovery_started_at
                    )
                    self._recovery_started_at = 0.0
                    self._recovery_error = ""
                    self._status = STATUS_STOPPED
                return {"recovered": True, "phase": "", "error": ""}

            return self._recover_staged(db_path)
        finally:
            writer_lease.__exit__(None, None, None)
            self._recovery_lock.release()

    def _recovery_failure(
        self,
        error: str,
        phase: str,
        *,
        status: str | None = None,
        retryable: bool = False,
    ) -> dict[str, Any]:
        """Record a terminal recovery failure with a frozen elapsed time."""
        with self._state_lock:
            self._recovery_error = error[:300]
            self._recovery_error_retryable = retryable
            self._recovery_phase = phase
            if status is not None:
                self._status = status
            self._recovery_elapsed = time.monotonic() - self._recovery_started_at
            self._recovery_started_at = 0.0
        result: dict[str, Any] = {
            "recovered": False,
            "phase": phase,
            "error": self._recovery_error,
        }
        if retryable:
            result["retryable"] = True
        return result

    def _recover_staged(self, db_path: Path) -> dict[str, Any]:
        """Roll a hot journal / WAL back on a private copy, then publish it.

        Rolling back in place needs an EXCLUSIVE lock on the canonical file,
        which any reader holding SHARED denies (NF-2026-01186). The canonical
        database is therefore never opened writable: its sidecars are copied
        beside a staged copy, SQLite replays them there, and only a verified
        candidate replaces canonical in one atomic rename. Every failure
        leaves the canonical database and its sidecars byte-identical, with
        one exception: ``source_graph_generation_publication_durability_uncertain:
        published=true`` means canonical already is the recovered generation,
        and its sidecars are deliberately kept so the next tick replays them
        idempotently.
        """
        self._recovery_phase = _RECOVERY_PHASE_OPEN
        self._recovery_elapsed = time.monotonic() - self._recovery_started_at
        with ExitStack() as stack:
            try:
                before = _recovery_snapshot(db_path)
                staging_path = stack.enter_context(
                    source_graph._staged_generation(db_path, copy_existing=True)
                )
                stack.callback(_remove_recovery_sidecars, staging_path)
                _copy_recovery_sidecars(db_path, staging_path)
                changed = _recovery_snapshot(db_path) != before
            except (OSError, source_graph.SourceGraphError) as exc:
                return self._recovery_failure(
                    _recovery_error_text("connect", exc), _RECOVERY_PHASE_OPEN
                )
            if changed:
                # Another opener rolled canonical back between the database
                # copy and the sidecar copy: the staged pair is inconsistent.
                return self._recovery_failure(
                    "connect:snapshot_changed",
                    _RECOVERY_PHASE_OPEN,
                    status=STATUS_STANDBY,
                    retryable=True,
                )
            return self._recover_staging_copy(db_path, staging_path)

    def _recover_staging_copy(self, db_path: Path, staging_path: Path) -> dict[str, Any]:
        # Phase: writable open of the PRIVATE copy -- SQLite auto-recovers the
        # copied journal/WAL on first connect, per its hot-journal protocol.
        try:
            conn = source_graph.connect(staging_path, read_only=False)
        except source_graph.SourceGraphBuildInProgressError:
            return self._recovery_failure("wal_held_by_other_process", _RECOVERY_PHASE_OPEN)
        except (OSError, sqlite3.Error) as exc:
            busy = _is_sqlite_busy_error(exc)
            return self._recovery_failure(
                _recovery_error_text("connect", exc),
                _RECOVERY_PHASE_OPEN,
                status=STATUS_STANDBY if busy else None,
                retryable=busy,
            )
        try:
            self._recovery_phase = _RECOVERY_PHASE_INTEGRITY
            self._recovery_elapsed = time.monotonic() - self._recovery_started_at
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()
                if integrity and str(integrity[0]).lower() != "ok":
                    raise sqlite3.DatabaseError(f"integrity_check:{integrity[0]}"[:300])
            except sqlite3.Error as exc:
                # Integrity failure -- the staged copy is discarded and the
                # canonical index is preserved untouched so a human or later
                # retry can salvage what remains.
                return self._recovery_failure(
                    _recovery_error_text("integrity", exc),
                    _RECOVERY_PHASE_INTEGRITY,
                    status=STATUS_DEGRADED,
                )

            # Phase: commit recovery by forcing DELETE mode and persisting the
            # recovered state. The pragma also checkpoints and removes the
            # staged sidecars so the published file is self-contained.
            self._recovery_phase = _RECOVERY_PHASE_COMMIT
            self._recovery_elapsed = time.monotonic() - self._recovery_started_at
            try:
                conn.execute("PRAGMA journal_mode=DELETE").fetchone()
                conn.commit()
            except sqlite3.Error as exc:
                return self._recovery_failure(
                    _recovery_error_text("commit", exc),
                    _RECOVERY_PHASE_COMMIT,
                    status=STATUS_DEGRADED,
                    retryable=True,
                )

            try:
                build_revision, finished_at, files_seen = _recovered_generation(conn)
            except (
                json.JSONDecodeError,
                TypeError,
                KeyError,
                ValueError,
                AttributeError,
            ) as exc:
                # Missing or malformed generation metadata is an explicit
                # bounded degraded failure at commit phase.  Preserve LKG
                # and frozen elapsed; never auto-delete the canonical DB.
                return self._recovery_failure(
                    f"generation_meta:{type(exc).__name__}:{exc}",
                    _RECOVERY_PHASE_COMMIT,
                    status=STATUS_DEGRADED,
                )
            except sqlite3.Error as exc:
                return self._recovery_failure(
                    _recovery_error_text("meta_query", exc),
                    _RECOVERY_PHASE_COMMIT,
                    status=STATUS_DEGRADED,
                )
        finally:
            conn.close()

        try:
            source_graph._publish_staged_generation(staging_path, db_path)
        except (OSError, sqlite3.Error, source_graph.SourceGraphError) as exc:
            # A canonical file held open by a reader (Windows denies the
            # replace) is contention, not damage: stand by and retry.
            busy = _is_publish_contention(exc)
            return self._recovery_failure(
                "publish:sqlite_busy" if busy else _recovery_error_text("publish", exc),
                _RECOVERY_PHASE_COMMIT,
                status=STATUS_STANDBY if busy else STATUS_DEGRADED,
                retryable=True,
            )
        with self._state_lock:
            if not self._last_report:
                self._last_report = {}
            self._last_report["build_revision"] = build_revision
            self._last_report["finished_at"] = finished_at
            self._last_report["files_seen"] = files_seen
            self._last_success_at = finished_at

        # The canonical sidecars describe the replaced generation. Remove them
        # only after a successful publish, before readers resume.
        for suffix in _RECOVERY_SIDECAR_SUFFIXES:
            try:
                Path(f"{db_path}{suffix}").unlink(missing_ok=True)
            except OSError as exc:
                return self._recovery_failure(
                    f"journal_cleanup:{type(exc).__name__}:{exc}",
                    _RECOVERY_PHASE_COMMIT,
                    status=STATUS_DEGRADED,
                    retryable=True,
                )
        with self._state_lock:
            self._recovery_phase = ""
            self._recovery_elapsed = time.monotonic() - self._recovery_started_at
            self._recovery_started_at = 0.0
            self._recovery_error = ""
            self._status = STATUS_STOPPED
        return {"recovered": True, "phase": _RECOVERY_PHASE_COMMIT, "error": ""}

    def _run_build_subprocess(self, *, incremental: bool) -> dict[str, Any]:
        command = self._build_subprocess_command(incremental=incremental)
        child_env = os.environ.copy()
        # A source checkout may be imported by pytest/editor tooling without
        # being installed into ``sys.executable``. Preserve the exact package
        # root for the dedicated child; packaged/venv installs simply receive
        # their already-importable site-packages path again. This also keeps
        # the daemon independent of the caller's current working directory.
        package_root = str(Path(__file__).resolve().parent.parent)
        child_env["PYTHONPATH"] = os.pathsep.join(
            value for value in (package_root, child_env.get("PYTHONPATH", "")) if value
        )
        owner_token = uuid.uuid4().hex
        child_env[BUILD_OWNER_ENV] = owner_token
        # The build child acts for this process's writer ownership (B953);
        # its own ``build_index`` owner gate recognises the inherited token.
        writer_token = source_graph_writer.owner_token(self.repo_root)
        if writer_token:
            child_env[source_graph_writer.OWNER_TOKEN_ENV] = writer_token
        else:
            child_env.pop(source_graph_writer.OWNER_TOKEN_ENV, None)
        result_path = _build_result_path(self.repo_root, owner_token)
        result_path.parent.mkdir(parents=True, exist_ok=True)
        child_env[BUILD_RESULT_ENV] = str(result_path)
        launch_command = command
        popen_kwargs = self._new_process_group_popen_kwargs()
        gate_read: int | None = None
        gate_write: int | None = None
        if _cross_instance_identity_supported():
            gate_read, gate_write = os.pipe()
            launch_command = [
                sys.executable,
                "-c",
                (
                    "import os,sys\n"
                    "fd=int(sys.argv[1]); token=os.read(fd,1); os.close(fd)\n"
                    "if token != b'1': raise SystemExit(75)\n"
                    "os.execvpe(sys.argv[2],sys.argv[2:],os.environ)\n"
                ),
                str(gate_read),
                *command,
            ]
            popen_kwargs["pass_fds"] = (gate_read,)
        try:
            process = subprocess.Popen(
                launch_command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=child_env,
                **popen_kwargs,
            )
        except BaseException:
            if gate_write is not None:
                os.close(gate_write)
            raise
        finally:
            if gate_read is not None:
                os.close(gate_read)
        # A session/group-leader's pgid equals its pid. Capture that exact
        # owned identity now, while the child is un-reaped, so termination can
        # never target a recycled PID's unrelated process group.
        pgid = None if platform_io.is_windows() else process.pid
        kernel_identity = _proc_identity(process.pid)
        identity_kind = (
            ("windows_creation" if platform_io.is_windows() else "cross_instance")
            if kernel_identity is not None else "owner_handle"
        )
        retained = {
            "schema_id": "aiworkhub.source_graph.build_process.v1",
            "repo_root": str(self.repo_root),
            "owner_token": owner_token,
            "owner_pid": os.getpid(),
            "started_at": _utcnow(),
            "identity_kind": identity_kind,
            **(kernel_identity or {"pid": process.pid, "pgid": 0, "session_id": 0, "start_ticks": 0}),
            # The kernel's one-letter process state is not our build state.
            "state": "running",
        }
        # Retain the owning handle before durable publication. If publication
        # fails, this is the only strong authority available for safely
        # terminating and reaping the just-spawned process tree.
        with self._process_lock:
            self._build_process = process
            self._build_pgid = pgid
            self._build_owner_token = owner_token
        published_identity = False
        try:
            published_identity = _publish_build_identity_if_unowned(
                self.repo_root, retained
            )
        except OSError as exc:
            if gate_write is not None:
                os.close(gate_write)
            self._terminate_build_process()
            self._drain_after_stop(process, pgid)
            with self._process_lock:
                if self._build_process is process:
                    self._build_process = None
                    self._build_pgid = None
                    self._build_owner_token = None
            _discard_build_result(result_path)
            return {"kind": "error", "error": f"index_subprocess:identity_persist:{exc}"[:500]}
        if not published_identity:
            if gate_write is not None:
                os.close(gate_write)
            self._terminate_build_process()
            self._drain_after_stop(process, pgid)
            with self._process_lock:
                if self._build_process is process:
                    self._build_process = None
                    self._build_pgid = None
                self._build_owner_token = None
            _discard_build_result(result_path)
            retained = _read_build_identity(self.repo_root)
            # A creation-stamped Windows writer may be observed as standby;
            # termination still requires the owning Popen, never this evidence.
            if (
                retained is not None
                and retained.get("repo_root") == _registry_key(self.repo_root)
                and retained.get("state") == "running"
                and (not platform_io.is_windows() or (
                    retained.get("identity_kind") == "windows_creation"
                    and isinstance(retained.get("owner_token"), str)
                    and bool(retained["owner_token"])
                ))
                and _identity_matches(retained)
            ):
                return {"kind": "standby"}
            return {
                "kind": "error",
                "error": "index_subprocess:identity_slot_owned",
                "slot_contention": True,
            }
        if gate_write is not None:
            try:
                os.write(gate_write, b"1")
            except OSError as exc:
                self._terminate_build_process()
                self._drain_after_stop(process, pgid)
                _clear_build_identity_if_dead(self.repo_root, owner_token)
                with self._process_lock:
                    if self._build_process is process:
                        self._build_process = None
                        self._build_pgid = None
                        self._build_owner_token = None
                return {
                    "kind": "error",
                    "error": f"index_subprocess:start_gate:{exc}"[:500],
                }
            finally:
                os.close(gate_write)
        try:
            responded_at: float | None = None
            while True:
                try:
                    stdout, stderr = process.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    if self._stop_event.is_set():
                        # Reap the WHOLE owned tree first so no inherited-pipe
                        # grandchild keeps the drain open, then drain residual
                        # output with bounded waits -- never an unbounded
                        # communicate().
                        self._terminate_build_process()
                        self._drain_after_stop(process, pgid)
                        return {"kind": "stopped"}
                    if responded_at is None:
                        # A working child is never timed out: only its exit or
                        # its result record starts the bounded output drain.
                        if process.poll() is None and not result_path.exists():
                            continue
                        responded_at = time.monotonic()
                    if time.monotonic() - responded_at >= _BUILD_OUTPUT_DRAIN_SECONDS:
                        return self._collect_held_build_outcome(process, result_path)
            if process.returncode != 0:
                detail = (stderr or stdout or f"exit_{process.returncode}").strip()
                return {"kind": "error", "error": f"index_subprocess:{detail}"[:500]}
            return _parse_build_outcome(stdout)
        finally:
            if published_identity:
                _clear_build_identity_if_dead(self.repo_root, owner_token)
            with self._process_lock:
                if self._build_process is process:
                    self._build_process = None
                    self._build_pgid = None
            _discard_build_result(result_path)

    def _collect_held_build_outcome(
        self, process: subprocess.Popen[str], result_path: Path
    ) -> dict[str, Any]:
        """Finish a build whose child answered but never closed its output.

        NF-2026-01565: a child that exited or wrote its result record has
        answered, yet an outliving descendant -- or a teardown that never
        ends -- can hold its stdout/stderr open for good. Waiting on that EOF
        held the daemon loop, and every refresh job queued behind it,
        indefinitely. Reap the owned tree with ``stop()``'s bounded waits, then
        take the outcome from the result record instead of the pipes.
        """
        self._terminate_build_process()
        try:
            process.communicate(timeout=0.25)
        except subprocess.TimeoutExpired:
            # A holder outside the owned tree keeps the pipes open. Closing
            # them here could block behind the reader awaiting their EOF, so
            # they stay with that holder -- the daemon loop does not.
            pass
        try:
            record = result_path.read_text(encoding="utf-8")
        except OSError:
            return {
                "kind": "error",
                "error": f"index_subprocess:output_held_after_exit:exit_{process.returncode}",
            }
        return _parse_build_outcome(record)

    def _execute_build(self, *, incremental: bool) -> dict[str, Any]:
        if self._build_execution == BUILD_EXECUTION_THREAD:
            return _build_once_payload(self.repo_root, incremental=incremental)
        try:
            return self._run_build_subprocess(incremental=incremental)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"kind": "error", "error": f"index_subprocess:{type(exc).__name__}:{exc}"[:500]}

    def is_running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def _has_prior_build(self) -> bool:
        """True iff this repository's database already recorded a build.

        A fresh repository (no database file yet, or a database with an
        empty ``meta`` table) triggers exactly one full build; every build
        after that is incremental. Resolution and SQLite read/open failures
        are treated as "no prior build" -- the probe fails toward a safe,
        potentially redundant full build. The build's writer lease remains
        authoritative and can still truthfully yield standby.
        """
        try:
            db_path = source_graph.resolve_db_path(self.repo_root)
            if not db_path.exists():
                return False
            if source_graph.generation_marked_corrupt(db_path):
                # A generation known corrupt must be REPLACED, not extended.
                # Reporting no prior build routes the next run through the
                # existing full rebuild and atomic publication.
                return False
            conn = source_graph.connect(db_path, read_only=True)
            try:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key='last_build'"
                ).fetchone()
                return row is not None
            finally:
                conn.close()
        except (source_graph.SourceGraphError, sqlite3.Error):
            return False

    def _run_one_build(self) -> bool:
        """Attempt one bounded, non-overlapping build.

        Returns ``True`` iff this call actually acquired the build lock
        and ran (whether the build itself succeeded or failed); returns
        ``False`` when another build (periodic tick or a concurrent
        ``refresh_now()``) already held the lock, in which case this call
        does nothing and reports no state change.
        """
        if self._stop_event.is_set():
            return False
        if not self._build_lock.acquire(blocking=False):
            return False
        claimed_requests: list[str] = []
        build_wall_started: float | None = None
        try:
            if self._stop_event.is_set():
                with self._state_lock:
                    self._status = STATUS_STOPPED
                    self._last_error = "build_start_fenced"
                return True
            retained = _read_build_identity(self.repo_root)
            if (
                retained is not None
                and _recover_dead_windows_build_identity(self.repo_root, retained)
            ):
                # Re-read after the lock-protected clear.  A concurrent owner
                # may have claimed the slot immediately; that owner remains
                # authoritative and publication will fail closed below.
                retained = _read_build_identity(self.repo_root)
            if retained is not None and retained.get("state") == "stopping":
                with self._state_lock:
                    self._status = STATUS_STOPPED
                    self._last_error = "build_start_fenced"
                return True
            if self._later_version_waits():
                # Its index holds all of this one's: let it take the writer over.
                self._release_writer()
                with self._state_lock:
                    self._status = STATUS_STANDBY
                    self._last_error = ""
                    self._last_run_at = _utcnow()
                return True
            # B953: only the repository's single cross-process writer owner
            # builds. Any other process stays a healthy standby reader and
            # hands its refreshes to the owner's queue instead.
            writer = self._claim_writer()
            if not writer["owner"]:
                with self._state_lock:
                    if writer["reason"].startswith(source_graph_writer.REASON_UNAVAILABLE):
                        # An unanswerable lock backend never builds unlocked.
                        self._status = STATUS_DEGRADED
                        self._last_error = writer["reason"]
                    else:
                        self._status = STATUS_STANDBY
                        self._last_error = ""
                    self._last_run_at = _utcnow()
                return True
            claimed_requests = self._claim_writer_requests()
            self._last_build_started_at = _utcnow()
            build_wall_started = time.monotonic()
            with self._state_lock:
                self._status = STATUS_INDEXING
            try:
                # Prior-build probing is part of the fallible indexing
                # operation. A transient SQLite/read failure must be recorded
                # as degraded and retried, never escape the daemon thread and
                # strand health at ``indexing`` with ``running=false``.
                incremental = self._has_prior_build()
                outcome = self._execute_build(incremental=incremental)
                kind = outcome.get("kind")
                if kind == "standby":
                    build_wall_started = None  # no build ran in this process
                    with self._state_lock:
                        self._status = STATUS_STANDBY
                        self._last_error = ""
                        self._last_run_at = _utcnow()
                    return True
                if kind == "stopped":
                    with self._state_lock:
                        self._status = STATUS_STOPPED
                        self._last_error = ""
                        self._last_run_at = _utcnow()
                    return True
                if kind != "success" and outcome.get("slot_contention") is True:
                    # NF-2026-01175: a lost identity-slot race is contention, not a new index fault.
                    with self._state_lock:
                        self._last_slot_contention_at = _utcnow()
                        if self._last_error and self._last_error != "build_start_fenced":
                            self._status = STATUS_DEGRADED
                            self._last_run_at = self._last_slot_contention_at
                            return True
                if kind != "success":
                    raise RuntimeError(str(outcome.get("error") or "index_build_failed"))
                report = dict(outcome["report"])
                if self._stop_event.is_set():
                    # NF-2026-01987: a stop requested while the build ran must
                    # not wait for the in-process recommendation self-check (a
                    # heavy import plus sampled queries that never observe the
                    # stop event). The generation is committed; publish it and
                    # let the thread exit within the stop wait.
                    with self._state_lock:
                        self._status = STATUS_STOPPED
                        self._last_report = report
                        self._last_error = ""
                        self._last_run_at = _utcnow()
                        self._last_success_at = self._last_run_at
                    return True
                files_changed = int(report.get("files_changed") or 0)
                files_removed = int(report.get("files_removed") or 0)
                with self._state_lock:
                    previous_report = self._last_report
                previous_recommendation = (
                    previous_report.get("recommendation_resolvability")
                    if isinstance(previous_report, dict) else None
                )
                reuse_recommendation = bool(
                    files_changed == 0 and files_removed == 0
                    and isinstance(previous_recommendation, dict)
                    and previous_recommendation.get("ok")
                )
                stored_recommendation: dict[str, Any] | None = None
                if report.get("generation_reused"):
                    # NF-2026-03213: the refresh kept the live generation byte
                    # for byte. A verdict already proven for exactly that
                    # generation -- this daemon's own, or the one persisted in
                    # it (after a restart) -- needs neither a new probe nor a
                    # republish of the whole database just to rewrite it.
                    stored_recommendation = (
                        dict(previous_recommendation)
                        if _verdict_for_generation(previous_recommendation, report)
                        else _persisted_verdict(self.repo_root, report)
                    )
                if stored_recommendation is not None:
                    recommendation = stored_recommendation
                    recommendation["reused_from_previous_generation"] = True
                elif reuse_recommendation:
                    # A true no-op generation (nothing changed or removed)
                    # leaves the graph identical to the prior generation --
                    # the recommendation round-trip gate already proved
                    # resolvability against that unchanged graph, so
                    # re-running the whole sampled-symbol probe would spend
                    # real work reconfirming a fact that cannot have
                    # changed. Reuse the prior probe's verdict verbatim.
                    recommendation = dict(previous_recommendation)
                    recommendation["reused_from_previous_generation"] = True
                else:
                    # The query engine and MCP wrapper have different failure
                    # surfaces.  Exercise the exact shared manager/worker
                    # wrapper once per committed generation so health can
                    # distinguish an emission/index fault from a wrapper
                    # regression instead of discovering it after a worker
                    # wastes a follow-up call.
                    try:
                        from . import worker_ai_tools_mcp

                        selfcheck_context = worker_ai_tools_mcp.WorkerToolContext(
                            task_id="source-graph:selfcheck",
                            runner="source_graph_daemon",
                            topic="source_graph_health",
                            request_id=f"source-graph:{report.get('finished_at') or _utcnow()}",
                            repo=self.repo_root,
                            authority_repo=self.repo_root,
                            source_graph_targets=(),
                            session_topic="source_graph_health",
                            audit_ledger_path=None,
                            audit_hmac_key_path=None,
                            repository_read_authority=True,
                        )
                        recommendation = (
                            worker_ai_tools_mcp.source_graph_recommendation_roundtrip_gate(
                                selfcheck_context,
                            )
                        )
                    except Exception as exc:  # noqa: BLE001 -- telemetry cannot erase a good index
                        recommendation = {
                            "schema_id": "aiworkhub.source_graph.recommendation_roundtrip.v1",
                            "ok": False,
                            "status": "probe_failed",
                            "error": f"{type(exc).__name__}:{exc}"[:300],
                            "sampled_symbols": 0,
                            "emitted": 0,
                            "resolved": 0,
                            "resolvability_ratio": None,
                            "failures": [],
                        }
                    recommendation["reused_from_previous_generation"] = False
                recommendation["build_revision"] = str(
                    report.get("build_revision") or source_graph.BUILD_REVISION
                )
                recommendation["finished_at"] = str(report.get("finished_at") or "")
                if stored_recommendation is None:
                    try:
                        source_graph.record_recommendation_roundtrip(
                            self.repo_root, recommendation,
                        )
                    except (
                        OSError, ValueError, TypeError, sqlite3.Error,
                        source_graph.SourceGraphError,
                    ) as exc:
                        recommendation["persistence_error"] = (
                            f"{type(exc).__name__}:{exc}"[:300]
                        )
                report["recommendation_resolvability"] = recommendation
                with self._state_lock:
                    # A successful SQLite transaction is not the same thing
                    # as a usable Source Graph.  Keep empty repositories
                    # truthful so code-task gates cannot mistake a zero-row
                    # database for an indexed project.
                    self._status = (
                        STATUS_READY if int(report.get("files_seen", 0)) > 0 else STATUS_EMPTY
                    )
                    self._last_report = report
                    self._last_error = ""
                    self._last_run_at = _utcnow()
                    self._last_success_at = self._last_run_at
            except source_graph.SourceGraphBuildInProgressError:
                # Another VS Code/MCP child owns this repository's writer
                # lease. This process remains a healthy reader/standby and
                # retries on the next tick; contention is not degradation.
                with self._state_lock:
                    self._status = STATUS_STANDBY
                    self._last_error = ""
                    self._last_run_at = _utcnow()
            except Exception as exc:  # noqa: BLE001 -- a failed index must never crash the MCP process
                with self._state_lock:
                    self._status = STATUS_DEGRADED
                    self._last_error = _recovery_error_text("", exc, limit=500)
                    self._last_run_at = _utcnow()
            return True
        finally:
            # Cross-process requests this build claimed learn its outcome
            # before the non-overlap guard opens for the next build (B953).
            self._settle_writer_requests(claimed_requests)
            if build_wall_started is not None:
                # NF-2026-03199: the nudge pace follows this build's duration,
                # counted from its end; one tuple so readers see a pair.
                build_ended = time.monotonic()
                self._last_build_wall = (build_ended, build_ended - build_wall_started)
            self._build_lock.release()
            # Completion is an acquire-ready handoff, not merely a report
            # that parsing stopped.  Wake waiters only after releasing the
            # non-overlap guard so an immediate refresh_now() can perform the
            # requested follow-up build instead of observing a false
            # build_in_progress result and returning the previous generation.
            self._build_completed.set()
            if not self.is_running():
                # A build outside a live writer loop (refresh_now on a stopped
                # daemon) owns only for its own duration: nothing would serve
                # the queue afterwards.
                self._release_writer()

    def _recovery_gate(self) -> dict[str, Any] | None:
        """Recover a pending journal before any build.

        Returns ``None`` when a build may proceed, else the non-recovered
        ``_recover_database()`` result. With no pending journal a recovery
        error left by a retryable result (another process recovered) is stale
        and is cleared.
        """
        if not self._has_pending_journal():
            with self._state_lock:
                if self._recovery_error_retryable:
                    self._recovery_error = ""
                    self._recovery_phase = ""
                    self._recovery_error_retryable = False
            return None
        result = self._recover_database()
        if result.get("recovered") is True:
            return None
        return result

    def _requeue_refresh_job(self, job: dict[str, Any]) -> None:
        """Put a started refresh job back as the pending job (same job_id)."""
        queued = {**job, "state": "queued", "started_at": ""}
        with self._state_lock:
            if (
                self._active_refresh_job is not None
                and self._active_refresh_job.get("job_id") == job.get("job_id")
            ):
                self._active_refresh_job = None
            self._pending_refresh_job = queued
            self._last_refresh_job = queued
        ok, error = self._persist_refresh_job(queued)
        if not ok:
            with self._state_lock:
                if self._pending_refresh_job is queued:
                    self._pending_refresh_job = None
            self._finish_refresh_job(queued, state="failed", error=error)

    def _enter_loop_phase(self, phase: str, wait_seconds: float | None = None) -> None:
        """Publish what the loop thread does now and, when waiting, its next tick."""
        now = datetime.now(timezone.utc)
        with self._state_lock:
            self._loop_phase = phase
            self._loop_phase_since = now.isoformat()
            self._next_tick_at = (
                (now + timedelta(seconds=wait_seconds)).isoformat()
                if wait_seconds is not None
                else ""
            )

    def _record_tick_failure(
        self, exc: Exception, refresh_job: dict[str, Any] | None
    ) -> None:
        """Contain one failed loop tick: degraded, named, its job finished.

        An exception escaping ``_loop`` used to end the writer thread, after
        which nothing ticked and no queued refresh job was ever consumed
        (NF-2026-01565). The loop records the cause and keeps its interval.
        """
        error = _recovery_error_text("daemon_tick", exc, limit=500)
        with self._state_lock:
            self._status = STATUS_DEGRADED
            self._last_error = error
            self._last_run_at = _utcnow()
        if refresh_job is not None:
            self._finish_refresh_job(refresh_job, state="failed", error=error)

    def _refresh_handoff_is_newer(self) -> bool:
        """Whether a standby requester handed off a refresh newer than our last build.

        Cheap per poll: one ``stat`` of the handoff record; the record is read
        only when its identity (mtime, inode, size) changed since the last
        poll. A missing or unreadable record means no handoff, never an error.
        """
        try:
            if self._handoff_path is None:
                self._handoff_path = _refresh_handoff_path(self.repo_root)
            st = os.stat(self._handoff_path)
        except (OSError, source_graph.SourceGraphError):
            return False
        key = (st.st_mtime_ns, st.st_ino, st.st_size)
        if key == self._handoff_seen_key:
            return False
        self._handoff_seen_key = key
        handoff = _read_refresh_handoff(self.repo_root)
        requested = _parse_utc(str(handoff.get("requested_at") or ""))
        if requested is None:
            return False
        started = _parse_utc(self._last_build_started_at)
        return started is None or requested > started

    def _wait_for_tick(self, timeout: float) -> None:
        """Wait up to ``timeout`` for the next tick, in handoff-poll slices.

        An idle lease holder must see a standby requester's handoff within
        about one ``_REFRESH_HANDOFF_POLL_SECONDS`` slice, not after a whole
        refresh interval (NF-2026-02081); a newer handoff ends the wait as a
        triggered refresh. ``stop()`` ends the wait within one slice.
        """
        remaining = max(0.0, float(timeout))
        deadline = time.monotonic() + remaining
        while not self._stop_event.is_set():
            slice_timeout = min(self._handoff_poll_seconds, remaining)
            if self._refresh_event.wait(slice_timeout):
                return
            if self._stop_event.is_set():
                return
            if self._refresh_handoff_is_newer():
                self._refresh_event.set()
                return
            # B953: a request another process queued to the writer owner
            # (or one a dead owner left claimed) is a triggered refresh here
            # once this process owns -- taking a stale lock over if needed.
            if self._writer_inbox_has_work():
                self._refresh_event.set()
                return
            if slice_timeout >= remaining:
                return  # the last slice covered the rest of the interval
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return

    def _loop(self) -> None:
        # Power-loss recovery: writable single-flight recovery must precede
        # any readonly probe when a non-empty journal/WAL exists.
        wait_timeout = self.refresh_interval_seconds
        transient_attempts = 0
        # Only a handoff newer than this lifecycle's builds triggers one.
        self._last_build_started_at = _utcnow()
        try:
            result = self._recovery_gate()
            if result is not None:
                # Recovery failed or is still in-progress under another owner.
                # Retain diagnostics and last-known-good generation; retry
                # recovery on the next cycle before any readonly probe.
                if _is_transient_recovery(result):
                    # Contention: retry on a short bounded backoff, not degraded.
                    transient_attempts = 1
                    wait_timeout = _recovery_retry_timeout(
                        self.refresh_interval_seconds, transient_attempts
                    )
                else:
                    # Explicit failure: ensure degraded.
                    with self._state_lock:
                        if self._status == STATUS_RECOVERY:
                            self._status = STATUS_DEGRADED
                        if not self._recovery_error:
                            self._recovery_error = (
                                result.get("error") or "recovery_failed"
                            )[:300]
                            self._recovery_error_retryable = False
                # Signal lifecycle completion so callers do not block
                # indefinitely.  build_count stays at zero (health is degraded
                # on explicit failure); callers MUST inspect health after the
                # wait.
                self._build_completed.set()
            else:
                self._run_one_build()
        except Exception as exc:  # noqa: BLE001 -- a failed tick must never end the writer
            self._record_tick_failure(exc, None)
            self._build_completed.set()
        held_job: dict[str, Any] | None = None
        job_attempts = 0
        job_attempts_id = ""
        while not self._stop_event.is_set():
            # Every finished tick -- a successful build included -- schedules
            # the next one and publishes what a queued job waits on.
            self._enter_loop_phase(_LOOP_PHASE_WAITING, wait_timeout)
            self._wait_for_tick(wait_timeout)
            self._refresh_event.clear()
            if self._stop_event.is_set():
                break
            self._enter_loop_phase(_LOOP_PHASE_BUILDING)
            refresh_job: dict[str, Any] | None = None
            try:
                # A job kept running across transient recovery ticks is reused.
                refresh_job = held_job if held_job is not None else self._begin_refresh_job()
                held_job = None
                # Retry recovery before any probe when journal/WAL persists.
                result = self._recovery_gate()
                if result is not None:
                    error = str(result.get("error") or "recovery_failed")
                    if _is_transient_recovery(result):
                        transient_attempts += 1
                        wait_timeout = _recovery_retry_timeout(
                            self.refresh_interval_seconds, transient_attempts
                        )
                        if refresh_job is not None:
                            # Job budget is per job_id; backoff stays per episode.
                            if refresh_job.get("job_id") != job_attempts_id:
                                job_attempts_id = str(refresh_job.get("job_id") or "")
                                job_attempts = 0
                            job_attempts += 1
                            if job_attempts >= _RECOVERY_RETRY_JOB_ATTEMPTS:
                                self._finish_refresh_job(
                                    refresh_job, state="failed", error=error
                                )
                            else:
                                held_job = refresh_job
                        continue
                    transient_attempts = 0
                    wait_timeout = self.refresh_interval_seconds
                    if refresh_job is not None:
                        self._finish_refresh_job(refresh_job, state="failed", error=error)
                    continue
                transient_attempts = 0
                wait_timeout = self.refresh_interval_seconds
                build_started_at = _utcnow()
                self._last_build_started_at = build_started_at
                triggered = self._run_one_build()
                if triggered:
                    self._honor_refresh_handoff(build_started_at)
                if refresh_job is None:
                    continue
                if not triggered:
                    self._finish_refresh_job(
                        refresh_job, state="failed", error="build_in_progress"
                    )
                    continue
                self._settle_refresh_job(refresh_job)
            except Exception as exc:  # noqa: BLE001 -- a failed tick must never end the writer
                held_job = None
                self._record_tick_failure(exc, refresh_job)
                transient_attempts = 0
                wait_timeout = self.refresh_interval_seconds
        # The writer loop is the durable owner's consumer: once it exits the
        # repository's writer lock is released for the next owner (B953).
        self._release_writer()

    def start(self) -> None:
        """Idempotent: a second call while already running is a no-op.

        Returns immediately -- the (possibly full) first build runs on the
        background thread, never blocking this call's caller.
        """
        with self._state_lock:
            if self.is_running():
                return
            self._stop_event.clear()
            self._refresh_event.clear()
            self._started_at = _utcnow()
            # Publication precedes Thread.start(): health must never expose
            # the contradictory transient ``running=true/status=stopped``
            # while the scheduler has accepted a new indexing lifecycle.
            self._status = STATUS_INDEXING
            self._last_error = ""
            # The first tick (recovery gate, then the initial build) runs at once.
            self._loop_phase = _LOOP_PHASE_BUILDING
            self._loop_phase_since = self._started_at
            self._next_tick_at = ""
            if self._pending_refresh_job is not None:
                # A job queued before this lifecycle is taken at the loop's
                # first wake-up, not after a whole interval (NF-2026-01565).
                self._refresh_event.set()
            thread = threading.Thread(
                target=self._loop,
                name=f"aiworkhub-source-graph-daemon:{self.repo_root.name}",
                daemon=True,
            )
            self._thread = thread
        thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._refresh_event.set()
        retained = _read_build_identity(self.repo_root)
        with self._process_lock:
            local_process = self._build_process
            local_owner_token = self._build_owner_token
        owns_retained = bool(
            retained is not None
            and local_process is not None
            and retained.get("owner_token") == local_owner_token
            and retained.get("pid") == getattr(local_process, "pid", None)
        )
        if retained is not None and owns_retained:
            stopping = {**retained, "state": "stopping"}
            try:
                _compare_and_write_build_identity(
                    self.repo_root, retained, stopping
                )
            except OSError:
                # A failed durable transition cannot authorize any retained
                # cross-instance action.  The exact local Popen handle still
                # authorizes termination of this instance's own child below.
                pass
        # A foreign retained identity is never rewritten here.  Termination
        # is limited to the exact Popen handle owned by this daemon instance.
        self._terminate_build_process()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        with self._state_lock:
            # Never pretend a timed-out build thread has stopped. Keeping the
            # live thread registered prevents a second daemon from starting
            # against the same repository database.
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
                self._status = STATUS_STOPPED

    def refresh_now(self) -> dict[str, Any]:
        """Force one bounded build synchronously, respecting the same
        non-overlap lock the periodic loop uses. If a build is already in
        flight (periodic tick or another ``refresh_now()``), this arms the
        binary refresh event so the loop consumes exactly one follow-up
        build after the current build completes. Multiple concurrent
        ``refresh_now()`` calls while one build is in flight coalesce into
        exactly one follow-up build, with no duplicate overlap.

        Also reserves and completes one durable refresh job so callers
        observe the same job identity / terminal-status contract as
        ``request_refresh()``.
        """
        job, coalesced = self._reserve_refresh_job()
        if not coalesced:
            persisted, persist_error = self._persist_refresh_job(job)
            if not persisted:
                with self._state_lock:
                    self._pending_refresh_job = None
                    self._last_refresh_job = {
                        **job,
                        "state": "failed",
                        "finished_at": _utcnow(),
                        "error": persist_error,
                    }
                return {
                    **self._projected_health(),
                    "ok": False,
                    "triggered": False,
                    "job_id": job["job_id"],
                    "refresh_job": dict(self._last_refresh_job),
                    "reason": "refresh_job_persist_failed",
                }
        active_job = self._begin_refresh_job()
        # A pending journal must be recovered before any build (NF-2026-01218).
        gate = self._recovery_gate()
        if gate is not None:
            transient = _is_transient_recovery(gate)
            if active_job is not None:
                if transient:
                    self._requeue_refresh_job(active_job)
                else:
                    self._finish_refresh_job(
                        active_job,
                        state="failed",
                        error=str(gate.get("error") or "recovery_failed"),
                    )
            if transient:
                self._refresh_event.set()
            return {
                **self._projected_health(),
                "ok": False,
                "triggered": False,
                "reason": "recovery_pending",
            }
        triggered = self._run_one_build()
        if not triggered:
            self._refresh_event.set()
            if active_job is not None:
                self._finish_refresh_job(
                    active_job, state="failed", error="build_in_progress"
                )
            health = self._projected_health()
            return {**health, "ok": True, "triggered": False, "reason": "build_in_progress"}
        if active_job is not None:
            self._settle_refresh_job(active_job)
        return {**self._projected_health(), "triggered": True}

    def request_refresh(self) -> dict[str, Any]:
        """Queue an immediate refresh without running indexing on the caller.

        MCP stdio request handling must stay responsive while a large source
        tree is parsed. Multiple requests coalesce into one wake-up and the
        existing build lock still guarantees that periodic and requested
        builds never overlap.
        """

        if not self.is_running():
            self.start()
        job, coalesced = self._reserve_refresh_job()
        if not coalesced:
            persisted, persist_error = self._persist_refresh_job(job)
            if not persisted:
                with self._state_lock:
                    self._pending_refresh_job = None
                    self._last_refresh_job = {
                        **job,
                        "state": "failed",
                        "finished_at": _utcnow(),
                        "error": persist_error,
                    }
                return {
                    **self._projected_health(),
                    "ok": False,
                    "triggered": False,
                    "queued": False,
                    "coalesced": False,
                    "job_id": job["job_id"],
                    "refresh_job": dict(self._last_refresh_job),
                    "reason": "refresh_job_persist_failed",
                }
        self._refresh_event.set()
        health = self._projected_health()
        # A job no live writer will consume is refused by name, its owner pid
        # in ``refresh_consumer``, never reported as accepted (NF-2026-01565).
        live = bool((health.get("refresh_consumer") or {}).get("live"))
        return {
            **health,
            "ok": live,
            "triggered": live,
            "queued": True,
            "coalesced": coalesced,
            "job_id": job["job_id"],
            "refresh_job": job,
            "reason": "refresh_queued" if live else "refresh_queued_without_live_writer",
        }

    def wait_for_first_build(self, *, timeout: float = 10.0) -> bool:
        """Wait for the first build attempt without polling or sleeping.

        This is primarily a deterministic lifecycle synchronization surface
        for release qualification. It is also useful to callers that choose
        to wait for initial indexing after the intentionally non-blocking
        InitRepo call. Repeated calls remain idempotent once the event is set.
        """

        return self._build_completed.wait(timeout=max(0.0, float(timeout)))

    def _refresh_consumer_locked(self, running: bool, job_state: str) -> dict[str, Any]:
        """Describe the writer loop that consumes this daemon's refresh jobs.

        Caller holds ``_state_lock``. A queued job always names why it is
        still queued -- behind the build in progress, or until the live loop
        wakes -- or that no live writer of ``owner_pid`` will take it, instead
        of staying queued silently (NF-2026-01565).
        """
        live = running and not self._stop_event.is_set()
        reason = ""
        if job_state == "queued":
            if not running:
                reason = "no_live_writer:daemon_thread_not_running"
            elif not live:
                reason = "no_live_writer:daemon_stopping"
            elif self._loop_phase == _LOOP_PHASE_BUILDING:
                reason = "queued_behind_running_build"
            else:
                reason = "queued_until_loop_wakes"
        return {
            "owner_pid": os.getpid(),
            "live": live,
            "reason": reason,
            "loop_phase": self._loop_phase if running else _LOOP_PHASE_STOPPED,
            "loop_phase_since": self._loop_phase_since,
            "next_tick_at": self._next_tick_at if live else "",
            "build_pid": getattr(self._build_process, "pid", None),
        }

    def _projected_health(self) -> dict[str, Any]:
        """``health()`` as ``daemon_health`` projects it, for refresh replies."""
        return _project_canonical_generation(
            self.health(),
            self,
            self.repo_root,
            registered=get_daemon(self.repo_root) is self,
        )

    def health(self) -> dict[str, Any]:
        with self._state_lock:
            running = self.is_running()
            status = self._status
            if not running and self._thread is not None:
                status = STATUS_STOPPED
            index_age_seconds: float | None = None
            freshness_anchor = self._last_success_at or self._started_at
            if freshness_anchor:
                try:
                    anchor = datetime.fromisoformat(freshness_anchor)
                    index_age_seconds = max(
                        0.0,
                        (datetime.now(timezone.utc) - anchor).total_seconds(),
                    )
                except ValueError:
                    index_age_seconds = None
            stale = bool(
                running
                and status not in {STATUS_STOPPED, STATUS_DEGRADED, STATUS_RECOVERY}
                and index_age_seconds is not None
                and index_age_seconds > self.stale_after_seconds
            )
            reported_status = STATUS_STALE if stale else status
            last_report = self._last_report or {}
            # Recovery surface: always expose phase, elapsed_seconds, and
            # error so callers receive a stable schema in every state
            # (stopped, healthy, recovery, degraded).  Terminal phase/elapsed
            # and actionable error are retained on failure instead of being
            # dropped when status transitions away from RECOVERY.
            recovery_info: dict[str, Any] = {
                "error": self._recovery_error,
                "phase": self._recovery_phase,
                "elapsed_seconds": (
                    round(time.monotonic() - self._recovery_started_at, 3)
                    if self._recovery_started_at > 0
                    else round(self._recovery_elapsed, 3)
                ),
            }
            lkg = dict(self._last_known_good_generation) if self._last_known_good_generation else {}
            refresh_job = dict(
                self._active_refresh_job
                or self._pending_refresh_job
                or self._last_refresh_job
                or {}
            )
            consumer = self._refresh_consumer_locked(
                running, str(refresh_job.get("state") or "")
            )
            writer_state = (
                "standby"
                if status == STATUS_STANDBY
                else ("stopped" if status == STATUS_STOPPED else "active")
            )
            out: dict[str, Any] = {
                "ok": reported_status not in _UNHEALTHY_STATUSES,
                "status": reported_status,
                "running": running,
                "repo_root": str(self.repo_root),
                "refresh_interval_seconds": self.refresh_interval_seconds,
                "stale_after_seconds": self.stale_after_seconds,
                "started_at": self._started_at,
                "last_run_at": self._last_run_at,
                "last_success_at": self._last_success_at,
                "build_revision": str(last_report.get("build_revision") or ""),
                "files_seen": int(last_report.get("files_seen") or 0),
                "hash_workers": int(last_report.get("hash_workers") or 0),
                "hash_candidates": int(last_report.get("hash_candidates") or 0),
                "hash_reused": int(last_report.get("hash_reused") or 0),
                "quality_reused": bool(last_report.get("quality_reused") or False),
                "recommendation_reused": bool(
                    (last_report.get("recommendation_resolvability") or {}).get(
                        "reused_from_previous_generation"
                    )
                    or False
                ),
                "index_age_seconds": index_age_seconds,
                "stale_reason": "last_success_exceeded_threshold" if stale else "",
                "last_report": self._last_report,
                "last_error": self._last_error,
                "last_slot_contention_at": self._last_slot_contention_at,
                "writer_state": writer_state,
                "language_capabilities": dict(source_graph.LANGUAGE_CAPABILITIES),
                "indexed_extensions": list(source_graph.INDEXED_EXTENSIONS),
                "indexed_filenames": list(source_graph.INDEXED_FILENAMES),
                "recovery": recovery_info,
                "last_known_good_generation": lkg,
                "refresh_job_id": str(refresh_job.get("job_id") or ""),
                "refresh_job": refresh_job or None,
                "refresh_consumer": consumer,
                # B953: whether this process is the repository's single
                # cross-process writer owner, or which process is.
                "writer_owner": dict(self._writer_state),
            }
            out["refreshable"] = _is_refreshable(out)
            return out


_REGISTRY: dict[str, SourceGraphDaemon] = {}
_REGISTRY_LOCK = threading.Lock()


def ensure_started(
    repo_root: Path | str,
    *,
    refresh_interval_seconds: float = DEFAULT_REFRESH_INTERVAL_SECONDS,
) -> SourceGraphDaemon:
    """Idempotently start (or return) the ONE daemon for ``repo_root``.

    Safe to call repeatedly from ``InitRepo``, activation, tab-
    deserialization, and reload alike -- an already-registered daemon for
    this repository is returned unchanged (``refresh_interval_seconds`` on
    a repeat call is ignored, exactly like ``callback_bridge.ensure_dispatcher``
    ignoring a repeat provider-matching call's kwargs).
    """
    key = _registry_key(repo_root)
    with _REGISTRY_LOCK:
        daemon = _REGISTRY.get(key)
        if daemon is None:
            daemon = SourceGraphDaemon(repo_root, refresh_interval_seconds=refresh_interval_seconds)
            _REGISTRY[key] = daemon
    daemon.start()  # no-op if already running
    return daemon


def get_daemon(repo_root: Path | str) -> SourceGraphDaemon | None:
    with _REGISTRY_LOCK:
        return _REGISTRY.get(_registry_key(repo_root))


def stop_daemon(repo_root: Path | str) -> bool:
    """Stop and unregister the daemon for ``repo_root``, if any.

    Returns ``True`` iff a daemon was actually registered (and is now
    stopped/unregistered).
    """
    key = _registry_key(repo_root)
    with _REGISTRY_LOCK:
        daemon = _REGISTRY.get(key)
        retained_was_present = _read_build_identity(repo_root) is not None
        if daemon is not None:
            daemon.stop(timeout=_STOP_DAEMON_WAIT_SECONDS)
            if daemon.is_running():
                return False
        if not _stop_retained_build(repo_root):
            return False
        if daemon is not None and _REGISTRY.get(key) is daemon:
            _REGISTRY.pop(key, None)
        return daemon is not None or retained_was_present


def stop_all_daemons() -> int:
    """Stop every registered daemon. Used by full-process teardown/tests."""
    with _REGISTRY_LOCK:
        roots = [daemon.repo_root for daemon in _REGISTRY.values()]
    return sum(1 for root in roots if stop_daemon(root))


# NF-2026-02081: a query that serves a file ahead of the index (stale /
# stale_served_from_disk, never indexed, or deleted) nudges this repository's
# live writer through ``request_refresh`` instead of waiting a whole interval.
# Coalesced twice: one nudge per repository per window, and one per distinct
# (file, state, fingerprint) so a file the indexer cannot converge on (an
# extractor refusal, say) never drives a rebuild loop. Both maps are bounded.
STALE_READ_NUDGE_COALESCE_SECONDS = 1.0
_STALE_READ_NUDGE_SEEN_MAX = 1024
_STALE_READ_NUDGE_LOCK = threading.Lock()
_STALE_READ_NUDGE_LAST: dict[str, float] = {}
_STALE_READ_NUDGE_SEEN: OrderedDict[tuple[str, str, str, str], None] = OrderedDict()


def _nudge_refresh_on_stale_read(
    repo_root: Path, file_path: str, state: str, fingerprint: str
) -> bool:
    """Queue one coalesced incremental refresh; True iff a request was made."""
    daemon = get_daemon(repo_root)
    if daemon is None or not daemon.is_running() or daemon._stop_event.is_set():
        return False
    key = _registry_key(repo_root)
    seen_key = (key, str(file_path), str(state), str(fingerprint))
    now = time.monotonic()
    with _STALE_READ_NUDGE_LOCK:
        if seen_key in _STALE_READ_NUDGE_SEEN:
            _STALE_READ_NUDGE_SEEN.move_to_end(seen_key)
            return False
        last = _STALE_READ_NUDGE_LAST.get(key)
        if last is not None and now - last < STALE_READ_NUDGE_COALESCE_SECONDS:
            # Not recorded as seen: a read after the window nudges again.
            return False
        # NF-2026-03199: the window follows the last finished build (3 x its
        # wall-clock duration, counted from its END) so a slow index gets
        # idle time between automatic refreshes. Explicit requests are not
        # paced here. ``(end_monotonic, duration)`` is read as one pair.
        last_build = getattr(daemon, "_last_build_wall", None)
        if isinstance(last_build, tuple) and now - last_build[0] < max(
            STALE_READ_NUDGE_COALESCE_SECONDS, 3.0 * last_build[1]
        ):
            return False
        _STALE_READ_NUDGE_SEEN[seen_key] = None
        while len(_STALE_READ_NUDGE_SEEN) > _STALE_READ_NUDGE_SEEN_MAX:
            _STALE_READ_NUDGE_SEEN.popitem(last=False)
        _STALE_READ_NUDGE_LAST[key] = now
        if len(_STALE_READ_NUDGE_LAST) > _STALE_READ_NUDGE_SEEN_MAX:
            oldest = min(_STALE_READ_NUDGE_LAST, key=_STALE_READ_NUDGE_LAST.__getitem__)
            _STALE_READ_NUDGE_LAST.pop(oldest, None)
    daemon.request_refresh()
    return True


def _stale_read_listener(
    repo_root: Path, file_path: str, state: str, fingerprint: str
) -> None:
    _nudge_refresh_on_stale_read(repo_root, file_path, state, fingerprint)


source_graph.register_stale_read_listener(_stale_read_listener)


def _apply_index_integrity(out: dict[str, Any], repo_root: Path | str) -> None:
    """Fold the writer's recorded integrity verdict into a health payload.

    A malformed index still answers targeted symbol reads while every refresh
    dies, which used to surface as ``ready`` or merely ``stale`` -- the state
    NF-2026-01017 was filed against. Corruption is a HARD failure here, and a
    successful in-place FTS5 rebuild is reported as its own repair event so an
    index that healed itself is not indistinguishable from one that was never
    damaged.
    """

    try:
        db_path = source_graph.resolve_db_path(Path(repo_root).resolve())
        state = source_graph.read_integrity_state(db_path)
    except (OSError, source_graph.SourceGraphError):
        out["integrity"] = None
        out["last_repair"] = None
        return
    out["integrity"] = state or None
    out["last_repair"] = state.get("last_repair") or None
    if state.get("status") != source_graph.INTEGRITY_STATUS_CORRUPT:
        return
    out["ok"] = False
    out["status"] = STATUS_CORRUPT
    out["refreshable"] = False
    out["readable_generation"] = False
    out["last_error"] = (
        f"source_graph_index_corrupt:{state.get('operation') or 'unknown'}"
    )


def daemon_health(repo_root: Path | str) -> dict[str, Any]:
    """Read-only daemon and canonical-generation health for a repository.

    An unregistered daemon is a normal, not-degraded process state.  It does
    not mean that a generation produced by a one-shot or external builder is
    unavailable, so the canonical database is still probed below.
    """
    daemon = get_daemon(repo_root)
    registered = daemon is not None
    if daemon is None:
        out = {
            "ok": True,
            "status": STATUS_STOPPED,
            "running": False,
            "repo_root": str(Path(repo_root).resolve()),
            "refresh_interval_seconds": None,
            "stale_after_seconds": None,
            "started_at": "",
            "last_run_at": "",
            "last_success_at": "",
            "build_revision": "",
            "files_seen": 0,
            "index_age_seconds": None,
            "stale_reason": "",
            "last_report": None,
            "last_error": "",
            "last_slot_contention_at": "",
            "writer_state": "stopped",
            "refreshable": False,
            "language_capabilities": dict(source_graph.LANGUAGE_CAPABILITIES),
            "indexed_extensions": list(source_graph.INDEXED_EXTENSIONS),
            "indexed_filenames": list(source_graph.INDEXED_FILENAMES),
            "index_quality": None,
            "recommendation_resolvability": None,
            "guidance_degraded": False,
            "registered": False,
            "recovery": {"error": "", "phase": "", "elapsed_seconds": 0.0},
            "last_known_good_generation": {},
        }
        retained = _read_build_identity(repo_root)
        if retained is not None and _retained_tree_alive(retained):
            out.update(
                {
                    "ok": False,
                    "status": STATUS_INDEXING,
                    "running": True,
                    "last_error": "unregistered_live_builder",
                    "writer_state": "active",
                    "refreshable": False,
                    "retained_build": {
                        "pid": retained.get("pid"),
                        "state": retained.get("state", "running"),
                        "started_at": retained.get("started_at", ""),
                    },
                }
            )
    else:
        out = daemon.health()
    return _project_canonical_generation(out, daemon, repo_root, registered=registered)


def _is_refreshable(out: dict[str, Any]) -> bool:
    """Whether a refresh asked of this process now would be served."""

    return bool(
        (out.get("refresh_consumer") or {}).get("live")
        and out.get("status") not in _UNHEALTHY_STATUSES
        and out.get("last_error") != "build_start_fenced"
        and (out.get("refresh_job") or {}).get("state") != "failed"
    )


def _refresh_unavailable_reason(out: dict[str, Any]) -> str:
    """Name why ``refreshable`` is false, from the gates that made it false.

    Empty when the payload is refreshable. Otherwise the first failing gate of
    ``health()``'s ``refreshable`` decision (or of the corrupt / unregistered
    projections that force it false) is named, so a manager reading a stale
    reply learns whether the writer is busy, stopped, fenced or failed instead
    of a bare ``refreshable: false``. Never empty for a non-refreshable reply.
    """

    if out.get("refreshable") is not False:
        return ""
    status = str(out.get("status") or "")
    last_error = str(out.get("last_error") or "")
    if status == STATUS_CORRUPT:
        return f"index_corrupt:{last_error or 'unknown'}"
    if last_error == "unregistered_live_builder":
        return "writer_active:unregistered_live_builder"
    if out.get("registered") is False and not out.get("running"):
        return "daemon_not_registered"
    consumer = out.get("refresh_consumer")
    if isinstance(consumer, dict) and not consumer.get("live"):
        detail = str(consumer.get("reason") or "")
        return detail or "no_live_writer:daemon_thread_not_running"
    if status == STATUS_STOPPED:
        return "daemon_stopped"
    if status == STATUS_RECOVERY:
        phase = str((out.get("recovery") or {}).get("phase") or "")
        return f"recovery_in_progress:{phase or 'unknown'}"
    if status == STATUS_DEGRADED:
        return f"daemon_degraded:{last_error or 'unknown'}"
    if status == STATUS_STALE:
        writer = str(out.get("writer_state") or "unknown")
        return f"writer_behind:index_age_exceeds_stale_after:writer_{writer}"
    if last_error == "build_start_fenced":
        return "build_start_fenced"
    job = out.get("refresh_job")
    if isinstance(job, dict) and job.get("state") == "failed":
        return f"last_refresh_job_failed:{str(job.get('error') or 'unknown')[:160]}"
    return f"refresh_unavailable:status_{status or 'unknown'}"


def _revision_problem(out: dict[str, Any]) -> str:
    """Name an index another build revision wrote, and the process that keeps it.

    Its age and status can both look healthy while an older version still open
    in another window holds the writer and rebuilds it (NF-2026-03232).
    """

    recorded = out["build_revision"]
    if source_graph.revision_is_current(recorded):
        return ""
    writer = out.get("writer_owner") or {}
    pid = None if writer.get("owner") else (writer.get("holder") or {}).get("pid")
    held = f"; writer pid {pid} may run an older version: reload its window" if pid else ""
    return f"index is {recorded}, this version builds {source_graph.BUILD_REVISION}{held}"


def _project_canonical_generation(
    out: dict[str, Any],
    daemon: SourceGraphDaemon | None,
    repo_root: Path | str,
    *,
    registered: bool,
) -> dict[str, Any]:
    """Reconcile one process health payload with the canonical generation.

    ``daemon_health`` and every refresh reply share this projection, so a
    refresh reply can never blank a committed generation that health reports
    merely because this process did not build it (NF-2026-01565).
    """
    # Writable single-flight recovery MUST precede every readonly probe
    # when the daemon is actively recovering or a non-empty journal/WAL
    # sidecar still exists.  During recovery, return the bounded process
    # diagnostics (phase/elapsed/error/LKG) without opening any readonly
    # database connection.
    if daemon is not None and (
        out.get("status") == STATUS_RECOVERY or daemon._has_pending_journal()
    ):
        out["registered"] = registered
        # Corruption is recorded in a sidecar, so reporting it needs no
        # database connection and stays available in this branch too.
        _apply_index_integrity(out, repo_root)
        out["refresh_unavailable_reason"] = _refresh_unavailable_reason(out)
        return out
    # The canonical committed generation remains readable while another
    # process is INDEXING, while this daemon is STANDBY, and after a daemon
    # restart before its first successful refresh.  Health used to hydrate
    # metadata only in one STANDBY branch, producing the split-brain state
    # where live MCP queries succeeded but preflight reported files_seen=0.
    # Reconcile immutable generation identity on every health read.  Writer
    # activity/status remains independently visible in ``status``.
    out["readable_generation"] = bool(
        out.get("last_success_at")
        and out.get("build_revision")
        and int(out.get("files_seen") or 0) > 0
    )
    out["revision_problem"] = ""
    out["generation_read_error"] = ""
    out["index_quality"] = None
    out["recommendation_resolvability"] = None
    out["guidance_degraded"] = False
    try:
        db_path = source_graph.resolve_db_path(Path(repo_root).resolve())
        if db_path.exists():
            rows = _read_canonical_meta_readonly(repo_root, db_path)
            payload = json.loads(rows.get("last_build", "{}"))
            finished_at = str(payload.get("finished_at") or "")
            build_revision = str(payload.get("build_revision") or "")
            files_seen = int(payload.get("files_seen") or 0)
            if finished_at and build_revision and files_seen > 0:
                # NF-2026-03213: a reused refresh re-verified this generation
                # without rewriting it; its verified_at is the success time.
                freshest = _freshest(finished_at, str(rows.get("verified_at") or ""))
                out["last_success_at"] = freshest
                out["build_revision"] = build_revision
                out["revision_problem"] = _revision_problem(out)
                out["files_seen"] = files_seen
                out["readable_generation"] = True
                try:
                    anchor = datetime.fromisoformat(freshest)
                    age = max(
                        0.0,
                        (datetime.now(timezone.utc) - anchor).total_seconds(),
                    )
                except ValueError:
                    age = None
                out["index_age_seconds"] = age
                stale_after = out.get("stale_after_seconds")
                if age is not None and stale_after is not None:
                    if age > float(stale_after):
                        out["ok"] = False
                        out["stale_reason"] = "last_success_exceeded_threshold"
                    elif daemon is not None and out.get("status") == STATUS_STALE:
                        # The stale label came from this process's own last
                        # success. The canonical generation, usually built by
                        # the writer in another process, is the freshness
                        # authority for every field a caller gates on: a
                        # launch preflight reads ``status`` and
                        # ``refreshable``, not only ``ok``.
                        out["status"] = daemon._status
                        out["ok"] = daemon._status not in _UNHEALTHY_STATUSES
                        out["stale_reason"] = ""
                        out["refreshable"] = _is_refreshable(out)
            for meta_key, health_key in (
                ("index_quality", "index_quality"),
                ("recommendation_roundtrip", "recommendation_resolvability"),
            ):
                raw = rows.get(meta_key)
                metric = json.loads(raw) if raw else None
                if not isinstance(metric, dict):
                    out[health_key] = None
                    continue
                same_generation = (
                    str(metric.get("build_revision") or "") == build_revision
                    and str(metric.get("finished_at") or "") == finished_at
                )
                out[health_key] = {
                    **metric,
                    "current_generation": same_generation,
                }
            recommendation = out.get("recommendation_resolvability")
            out["guidance_degraded"] = bool(
                isinstance(recommendation, dict)
                and recommendation.get("current_generation")
                and recommendation.get("status") != "ready"
            )
    except (
        OSError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
        sqlite3.Error,
        source_graph.SourceGraphError,
    ) as exc:
        # Preserve a previously known readable generation. A transient health
        # probe failure must not erase valid local identity or contradict a
        # live query; expose the bounded diagnostic separately.
        out["generation_read_error"] = f"{type(exc).__name__}:{exc}"[:300]
    _apply_index_integrity(out, repo_root)
    out["registered"] = registered
    out["refresh_unavailable_reason"] = _refresh_unavailable_reason(out)
    return out


def refresh_now(repo_root: Path | str) -> dict[str, Any]:
    """Force one bounded build for an already-registered daemon.

    Returns ``ok: False`` (never raises, never starts a daemon implicitly)
    when no daemon is registered for this repository yet -- callers that
    want auto-start-then-refresh call ``ensure_started`` first.
    """
    daemon = get_daemon(repo_root)
    if daemon is None:
        return {
            "ok": False,
            "error": "not_registered",
            "refreshable": False,
            "refresh_unavailable_reason": "daemon_not_registered",
            "repo_root": str(Path(repo_root).resolve()),
        }
    return daemon.refresh_now()


__all__ = [
    "DEFAULT_REFRESH_INTERVAL_SECONDS",
    "DEFAULT_STALE_MULTIPLIER",
    "MIN_REFRESH_INTERVAL_SECONDS",
    "MIN_STALE_AFTER_SECONDS",
    "STATUS_DEGRADED",
    "STATUS_EMPTY",
    "STATUS_INDEXING",
    "STATUS_READY",
    "STATUS_RECOVERY",
    "STATUS_STANDBY",
    "STATUS_STALE",
    "STATUS_STOPPED",
    "SourceGraphDaemon",
    "daemon_health",
    "ensure_started",
    "get_daemon",
    "refresh_now",
    "stop_all_daemons",
    "stop_daemon",
]


def _main() -> int:
    if len(sys.argv) != 4 or sys.argv[1] != "--build-once" or sys.argv[3] not in {
        "--incremental", "--full"
    }:
        return 2
    payload = _build_once_payload(
        Path(sys.argv[2]), incremental=sys.argv[3] == "--incremental"
    )
    result_path = os.environ.get(BUILD_RESULT_ENV, "")
    if result_path:
        # Recorded before stdout: the parent reads this record when an
        # outliving descendant keeps the output pipes open (NF-2026-01565).
        try:
            _replace_build_identity_file(Path(result_path), payload)
        except OSError as exc:
            sys.stderr.write(f"build_result_record:{type(exc).__name__}:{exc}\n")
    sys.stdout.write(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
