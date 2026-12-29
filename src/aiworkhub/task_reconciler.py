"""Idempotent, provider-neutral durable worker reconciler (B412).

Closes the measured B411 launcher-loss gap: isolated worker request
``d6b6e8ee4080420fb555692e741452bf`` exited successfully at
2026-07-15T14:21:41Z but stayed ``processing`` until a coordinator manually
invoked reconciliation an hour later. The gap was structural, not a logic
bug: ``process_launcher.py::ProcessManager`` only re-scans persisted
requests when a NEW ``ProcessManager`` happens to be constructed (MCP
server start, or an explicit ``status``/``list_processes``/``reconcile``
call) -- if nothing calls it, an exited worker sits unfinalized forever.

This module adds no second task queue and no duplicate promotion logic. It
only repeatedly drives the EXISTING
``ProcessManager._reconcile_persisted_requests`` / ``_finalize_isolated_request``
path (scope validation, validation commands, promotion, ``taskctl review``
for a clean exit; review/blocked routing with a normalized outcome for
lost/timed-out/cancelled/failed work -- never pending, never automatic
retry/relaunch, with two named exceptions: a card still inside its own
finite ``task_store.mark_transient_retry`` budget is relaunched by
``dependency_autolaunch.reconcile_transient_due`` once its backoff elapses,
and a blocked work card with a purely operational, unclassified failure is
retried and relaunched inside its own durable per-task budget by
``_scan_operational_retry_relaunch``, NF-2026-01926)
on a bounded scan interval, from a process that survives
every MCP/VS Code/launcher restart. A single-instance advisory lock keeps
one reconciler running per repo; the reconciliation work itself is already
interprocess-safe via ``ProcessManager._registry_lock`` (flock), so a
duplicate scan -- from two lock holders racing, or the same holder scanning
twice -- is always a no-op: an already-terminal request is left alone, and
a still actively-supervised request is left alone.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import os
import signal
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import claude_auth
from . import core
from . import dependency_autolaunch
from . import process_launcher
from . import review_lifecycle
from . import review_orchestrator
from . import repository_state
from . import roadmap_store
from . import runtime_generation
from . import sdlc_sync
from . import stale_recovery
from . import task_store
from ._version import __version__ as SERVER_VERSION
from .platform_io import (
    AdvisoryLockTimeout,
    DIRECTORY_DESCRIPTOR_BACKEND_NONE,
    atomic_replace,
    chmod_fd,
    close_directory_descriptor,
    directory_descriptor_backend,
    is_windows,
    lock_fd,
    lock_file_open_flags,
    nofollow_open_flag,
    open_directory_descriptor,
    process_memory_bytes,
    stat_owned_by_current_user,
    trim_heap_after,
    windows_descriptor_secret_trust,
    windows_harden_owner_only_key_dacl,
    unlock_fd,
)


DEFAULT_SCAN_INTERVAL_SECONDS = 30.0
MIN_SCAN_INTERVAL_SECONDS = 5.0
# Ceiling on one sdlc_sync pass, the scan's last phase (NF-2026-02019). Measured
# 2026-11-03: a 4250 s pass stalled every later scan's retries, orphan-claim
# release and review recovery. 120 s bounds that stall; the pass defers between
# tasks and the next scan resumes it, so nothing recorded is lost.
SDLC_SYNC_PASS_BUDGET_S = 120.0
# NF-2026-03265: bound of the reason text a deferred reconcile phase reports.
RECONCILE_DEFERRED_MAX_CHARS = 300
MAX_SCAN_INTERVAL_SECONDS = 3600.0
SCAN_INTERVAL_ENV = "AIWORKHUB_RECONCILER_SCAN_INTERVAL_SECONDS"
# Repository-local, non-durable runtime tree (never the historical
# any package-install/monorepo lock path): .aiworkhub/runtime/locks/.
LOCK_REL_PATH = Path(".aiworkhub/runtime/locks/task_reconciler.lock")
# The reconciler is the only thing that finalizes an exited worker, and its
# health used to live in one process's memory: if the thread never started or
# died, every surface still answered "fine" and cards sat in `processing`
# forever. The scan record is written to disk so any process -- a manager chat,
# the dashboard, a later server -- can ask when the loop last closed and get an
# answer that outlives the process that produced it.
STATUS_REL_PATH = Path(".aiworkhub/runtime/task_reconciler_status.json")
# A heartbeat is only evidence while it is recent. Past this many missed
# intervals the record is reported stale rather than healthy, because a scan
# that last ran hours ago is indistinguishable from no reconciler at all.
STALE_SCAN_INTERVALS = 4.0
MIN_STALE_SCAN_SECONDS = 300.0
# Finalizing exited workers is correctness and runs every pass (0.01 s
# measured). Sweeping retained workspaces is housekeeping whose cost is
# dominated by re-proving that pinned rework predecessors are still pinned --
# ~100 of them at ~3 s each on this repository. Running both on one cadence
# made a finished card's time-to-review hostage to garbage collection, so the
# sweep runs on every Nth pass instead.
GC_SCAN_EVERY_N_PASSES = 20
# NF-2026-02382, measurement only: which scan phase owns the RSS peak. One
# sampler thread reads RSS this often; the history keeps the last N scans.
MEMORY_SAMPLE_INTERVAL_SECONDS = 1.0
PHASE_MEMORY_HISTORY_MAX = 120
IDLE_PHASE = "idle"
AUTHORITY_RETRY_SECONDS = 0.25
# A cause that cannot change without the environment changing must not be
# retried at full speed.  A Windows host reported the acquisition counter
# climbing 88 -> 230 within seconds against a lock it could never open: the
# loop spun a core, wrote nothing durable, and buried the one fact that
# mattered (the same reason, every single time) under the attempt count.
#
# Classification rule -- read the code that RAISES the reason, never its name,
# exactly as ``dependency_autolaunch.DETERMINISTIC_DENIAL_REASONS`` does:
#   deterministic: every operand is a property of the lock path's own
#                  filesystem objects, so an identical retry can only
#                  reproduce the identical failure; only an environment change
#                  -- ownership, mode, the directory itself, the host's own
#                  primitives -- can clear it.
#   transient:     at least one operand lives outside this process's view.
#                  ``reconciler_lock_held`` is the whole of that set: another
#                  live owner, which may exit at any moment.
# Fail closed: a failure that cannot be PROVEN deterministic stays transient
# and keeps the fast retry.  Backing off a transient failure delays a
# legitimate takeover; leaving a deterministic one out costs only the retries
# it would have saved.
DETERMINISTIC_LOCK_FAILURE_REASONS = frozenset({"reconciler_lock_unsafe"})
AUTHORITY_BACKOFF_FACTOR = 2.0
AUTHORITY_BACKOFF_MAX_SECONDS = 60.0
# Held-lock standby retries back off to this cap instead of spinning at the fast retry rate.
AUTHORITY_STANDBY_MAX_SECONDS = 5.0
# A server whose installed runtime generation is superseded retakes a free lock
# only after this many scan intervals, so a fresh server always wins the race.
SUPERSEDED_FREE_INTERVALS = 3


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _scan_interval_seconds() -> float:
    try:
        value = float(os.environ.get(SCAN_INTERVAL_ENV, str(DEFAULT_SCAN_INTERVAL_SECONDS)))
    except (TypeError, ValueError):
        value = DEFAULT_SCAN_INTERVAL_SECONDS
    return max(MIN_SCAN_INTERVAL_SECONDS, min(value, MAX_SCAN_INTERVAL_SECONDS))


def _process_identity() -> dict[str, Any]:
    """Return the strongest process identity this platform can prove."""

    return {
        "owner_pid": os.getpid(),
        "owner_pid_start_ticks": process_launcher._pid_start_ticks(os.getpid()),
    }


class ReconcilerLockHeld(RuntimeError):
    """Another reconciler instance already holds the single-instance lock."""


class ReconcilerLockUnsafe(RuntimeError):
    """The authority path cannot safely identify an ordinary lock file."""


def lock_failure_reason(error: BaseException) -> str:
    """The stable token of one acquisition failure, without its path operand.

    Both acquisition exceptions carry ``<reason>:<path>``; the path is evidence
    for a human and noise for a classifier, so only the token is matched.
    """

    return str(error).split(":", 1)[0]


def classify_lock_failure(error: BaseException) -> str:
    """Classify one acquisition failure as ``deterministic`` or ``transient``.

    Fail closed.  Only a reason proven to depend solely on the lock path's own
    filesystem objects is deterministic; everything else -- including a reason
    nobody has classified yet -- keeps the fast retry.
    """

    if lock_failure_reason(error) in DETERMINISTIC_LOCK_FAILURE_REASONS:
        return "deterministic"
    return "transient"


def _lock_metadata_unsafe(metadata: os.stat_result) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or bool(getattr(metadata, "st_file_attributes", 0) & reparse_flag)
        or not stat_owned_by_current_user(metadata)
    )


def _lock_path_metadata(lock_path: Path) -> os.stat_result | None:
    try:
        return os.stat(lock_path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ReconcilerLockUnsafe(f"reconciler_lock_unsafe:{lock_path}") from exc


def _directory_identity(path: Path) -> tuple[int, int]:
    try:
        metadata = os.stat(path, follow_symlinks=False)
    except OSError as exc:
        raise ReconcilerLockUnsafe(f"reconciler_lock_unsafe:{path}") from exc
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or bool(getattr(metadata, "st_file_attributes", 0) & reparse_flag)
        or not stat_owned_by_current_user(metadata)
    ):
        raise ReconcilerLockUnsafe(f"reconciler_lock_unsafe:{path}")
    return metadata.st_dev, metadata.st_ino


@contextlib.contextmanager
def single_instance_lock(lock_path: Path):
    """Bounded, non-blocking advisory single-instance lock.

    The repository descriptor is a stable guard for the canonical lock-parent
    chain on POSIX.  The lock itself is opened relative to a bound parent
    descriptor, whose pathname identity is revalidated after acquisition.

    Where the host cannot hold a descriptor on a directory at all -- Windows,
    which defines neither ``O_DIRECTORY`` nor ``O_NOFOLLOW`` and rejects
    ``os.open`` on a directory outright -- the parent is NOT pinned, and its
    identity is proven by re-``stat``ing the pathname instead.  That is a
    genuinely weaker guarantee, so it is named in the yielded identity
    (``parent_authority_backend`` and ``reduced_guarantees``) and carried into
    the durable status record: this lock never reports the same authority on
    two hosts while actually holding different guarantees.

    What is NOT reduced on either host: single-instance exclusion, and the
    proof that the file locked is the file validated.  Both rest on the
    ``before``/``after``/``locked_path`` device+inode chain below, and
    ``os.stat`` supplies a real volume serial and file index on Windows too.
    """
    lock_path = Path(lock_path)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise ReconcilerLockUnsafe(
            f"reconciler_lock_unsafe:{lock_path.parent}:{exc}"
        ) from exc
    parent_identity = _directory_identity(lock_path.parent)
    parent_backend = directory_descriptor_backend()
    parent_pinned = parent_backend != DIRECTORY_DESCRIPTOR_BACKEND_NONE
    reduced_guarantees = (
        [] if parent_pinned else ["lock_parent_not_pinned_to_a_descriptor"]
    )

    repo_fd: int | None = None
    repo_locked = False
    rel_parts = LOCK_REL_PATH.parts
    is_canonical_path = (
        len(lock_path.parts) > len(rel_parts)
        and lock_path.parts[-len(rel_parts):] == rel_parts
    )
    # The repository descriptor is a directory descriptor like any other, so it
    # is gated on the same capability rather than on a second platform test.
    if parent_pinned and is_canonical_path:
        repo_path = lock_path.parents[len(rel_parts) - 1]
        try:
            repo_fd = open_directory_descriptor(repo_path)
            if repo_fd is None:
                # Unreachable while ``parent_pinned`` holds; kept so the
                # descriptor stays typed as an int for the lock call.
                raise OSError("reconciler_repo_descriptor_unavailable")
            lock_fd(repo_fd, blocking=False)
            repo_locked = True
        except OSError as exc:
            if repo_fd is not None:
                os.close(repo_fd)
            raise ReconcilerLockHeld(f"reconciler_lock_held:{lock_path}") from exc

    parent_fd: int | None = None
    try:
        parent_fd = open_directory_descriptor(lock_path.parent)
    except OSError as exc:
        if repo_locked and repo_fd is not None:
            with contextlib.suppress(OSError):
                unlock_fd(repo_fd)
            os.close(repo_fd)
        raise ReconcilerLockUnsafe(f"reconciler_lock_unsafe:{lock_path.parent}") from exc
    fd: int | None = None
    try:
        if parent_fd is not None:
            parent_metadata = os.fstat(parent_fd)
            observed_parent = (parent_metadata.st_dev, parent_metadata.st_ino)
        else:
            # No descriptor to fstat, so re-prove the pathname instead.  This
            # is the reduced guarantee named in the docstring: the directory is
            # not pinned, so a swap between this check and the open below is
            # detected afterwards rather than excluded outright.
            observed_parent = _directory_identity(lock_path.parent)
        if observed_parent != parent_identity:
            raise ReconcilerLockUnsafe(f"reconciler_lock_unsafe:{lock_path.parent}")
        before = _lock_path_metadata(lock_path)
        if before is not None and _lock_metadata_unsafe(before):
            raise ReconcilerLockUnsafe(f"reconciler_lock_unsafe:{lock_path}")
        flags = lock_file_open_flags(nofollow=True)
        try:
            if parent_fd is not None and os.open in os.supports_dir_fd:
                fd = os.open(lock_path.name, flags, 0o600, dir_fd=parent_fd)
            else:
                fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise ReconcilerLockUnsafe(f"reconciler_lock_unsafe:{lock_path}") from exc
        metadata = os.fstat(fd)
        after = _lock_path_metadata(lock_path)
        identity = (metadata.st_dev, metadata.st_ino)
        unsafe = (
            _lock_metadata_unsafe(metadata)
            or after is None
            or _lock_metadata_unsafe(after)
            or (after.st_dev, after.st_ino) != identity
            or (before is not None and (before.st_dev, before.st_ino) != identity)
        )
        if unsafe:
            raise ReconcilerLockUnsafe(f"reconciler_lock_unsafe:{lock_path}")
        with contextlib.suppress(OSError):
            chmod_fd(fd, 0o600)
        try:
            lock_fd(fd, blocking=False)
        except OSError as exc:
            raise ReconcilerLockHeld(f"reconciler_lock_held:{lock_path}") from exc
        locked_path = _lock_path_metadata(lock_path)
        if (
            _directory_identity(lock_path.parent) != parent_identity
            or locked_path is None
            or _lock_metadata_unsafe(locked_path)
            or (locked_path.st_dev, locked_path.st_ino) != identity
        ):
            raise ReconcilerLockUnsafe(f"reconciler_lock_unsafe:{lock_path}")
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()} {_utcnow()}\n".encode("utf-8"))
        except OSError:
            pass
        yield {
            **_process_identity(),
            "parent_authority_backend": parent_backend,
            "reduced_guarantees": list(reduced_guarantees),
        }
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                unlock_fd(fd)
            os.close(fd)
        close_directory_descriptor(parent_fd)
        if repo_locked and repo_fd is not None:
            with contextlib.suppress(OSError):
                unlock_fd(repo_fd)
            os.close(repo_fd)


def status_path(repo: Path | str) -> Path:
    return Path(repo).resolve() / STATUS_REL_PATH


def write_status(repo: Path | str, payload: dict[str, Any]) -> None:
    """Record the scan outcome durably; never let bookkeeping break the loop."""

    target = status_path(repo)
    record = {
        "schema_id": "aiworkhub.task_reconciler_status.v1",
        "runtime_generation": runtime_generation.own_generation(),
        "server_version": SERVER_VERSION,
        **payload,
    }
    tmp: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
        )
        try:
            fd_stat = os.fstat(fd)
            path_stat = os.stat(tmp, follow_symlinks=False)
            if (
                not stat.S_ISREG(fd_stat.st_mode)
                or fd_stat.st_nlink != 1
                or (fd_stat.st_dev, fd_stat.st_ino)
                != (path_stat.st_dev, path_stat.st_ino)
            ):
                raise OSError("unsafe reconciler status temporary file")
            if is_windows() and not windows_descriptor_secret_trust(fd)[0]:
                hardened, reason = windows_harden_owner_only_key_dacl(tmp)
                if not hardened:
                    raise OSError(reason)
            with contextlib.suppress(OSError):
                chmod_fd(fd, 0o600)
            os.write(fd, json.dumps(record, ensure_ascii=True, sort_keys=True).encode("utf-8"))
        finally:
            os.close(fd)
        atomic_replace(tmp, target)
        tmp = None
    except (OSError, ValueError, TypeError):  # ValueError: an unencodable text is a failed write too
        # A reconciler that cannot write its own heartbeat must still
        # reconcile; the missing record is itself reported as unknown health.
        return
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _status_privacy_unsafe(metadata: os.stat_result, fd: int) -> bool:
    """Is this heartbeat readable beyond its owner, in the host's own terms?

    NF-2026-00012: POSIX answers with the mode bits, but Windows synthesises
    ``0o666`` for every writable file, so ``mode & 0o077`` was ALWAYS true there
    and ``read_status`` discarded a heartbeat the reconciler had just written --
    which is why ``durable_status_present`` read false on a healthy Windows host.
    Windows answers the same question against the open descriptor's security
    descriptor instead, and still fails closed when it cannot be read.
    """

    if is_windows():
        trusted, _reason = windows_descriptor_secret_trust(fd)
        return not trusted
    return bool(stat.S_IMODE(metadata.st_mode) & 0o077)


def read_status(repo: Path | str) -> dict[str, Any]:
    target = status_path(repo)
    try:
        before = _lock_path_metadata(target)
    except ReconcilerLockUnsafe:
        return {}
    if before is None or _lock_metadata_unsafe(before):
        return {}
    flags = os.O_RDONLY | nofollow_open_flag()
    try:
        fd = os.open(target, flags)
    except OSError:
        return {}
    try:
        metadata = os.fstat(fd)
        after = _lock_path_metadata(target)
        identity = (metadata.st_dev, metadata.st_ino)
        if (
            _lock_metadata_unsafe(metadata)
            or after is None
            or _lock_metadata_unsafe(after)
            or (after.st_dev, after.st_ino) != identity
            or (before.st_dev, before.st_ino) != identity
            or _status_privacy_unsafe(metadata, fd)
        ):
            return {}
        with os.fdopen(fd, encoding="utf-8") as stream:
            fd = -1
            record = json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError, ReconcilerLockUnsafe):
        return {}
    finally:
        if fd >= 0:
            os.close(fd)
    return record if isinstance(record, dict) else {}


def lock_is_held(lock_path: Path) -> bool:
    """Probe an existing authority lock without creating any path."""

    flags = os.O_RDWR | nofollow_open_flag()
    try:
        fd = os.open(lock_path, flags)
    except OSError:
        return False
    try:
        try:
            lock_fd(fd, blocking=False)
        except OSError:
            return True
        unlock_fd(fd)
        return False
    finally:
        os.close(fd)


def _stale_budget_seconds(record: dict[str, Any]) -> float:
    """Age in seconds after which a durable scan record counts as stale."""
    interval = record.get("scan_interval_seconds")
    interval = (
        float(interval)
        if isinstance(interval, (int, float)) and not isinstance(interval, bool)
        else DEFAULT_SCAN_INTERVAL_SECONDS
    )
    return max(MIN_STALE_SCAN_SECONDS, interval * STALE_SCAN_INTERVALS)


def _staleness(record: dict[str, Any]) -> tuple[bool, float | None]:
    """Return (stale, age_seconds) for a durable scan record.

    A pass that is still running is measured from when it STARTED: it is
    evidence of a live reconciler, and calling it stale the moment it begins
    would report every long sweep as a dead loop.
    """

    at = record.get("scan_finished_epoch")
    if record.get("scan_in_progress") and not isinstance(at, (int, float)):
        at = record.get("scan_started_epoch")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return True, None
    age = max(0.0, time.time() - float(at))
    budget = _stale_budget_seconds(record)
    return age > budget, age


def _renew_claude_login(mgr: Any) -> dict[str, Any]:
    """NF-2026-03205: one bounded renewal step for the host Claude login.

    Only a repository with a live claude_cli request takes part.  The check is
    the in-memory ledger projection the reconcile pass just used, so a hub
    without one reads no file and starts no process.  Never raises.
    """

    latest = getattr(mgr, "_latest_by_request", None)
    if not callable(latest):
        return {"state": "skipped", "reason": "no_process_ledger"}
    try:
        live = any(
            isinstance(event, Mapping)
            and event.get("adapter_id") == "claude_cli"
            and event.get("state") in process_launcher.ACTIVE_PROCESS_STATES
            for event in latest().values()
        )
        if not live:
            return {"state": "skipped", "reason": "no_live_claude_request"}
        from .worker_workspace import host_claude_login_path

        return claude_auth.renew_host_login_if_due(host_claude_login_path())
    except Exception as exc:  # noqa: BLE001 -- a scan must never fail on login renewal
        return {"state": "skipped", "reason": f"{type(exc).__name__}"[:80]}


@trim_heap_after
def run_scan(
    manager: process_launcher.ProcessManager | None = None,
    *,
    repo: Path | None = None,
    include_gc: bool = True,
    on_phase: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run one idempotent, bounded reconciliation scan.

    Reuses ProcessManager.reconcile() for both correctness paths: expired
    pid-null reviewer reservations are terminalized and their durable intents
    settled through the canonical task-store API, then exited workers follow
    the existing finalize path. Exact PID/start-tick and spawn-commit evidence
    keeps live or ambiguous reservations untouched. Repeated scans see the
    terminal event and perform no second retirement transition. Never touches
    AITools/taskdb.py directly and never invokes a model/chat endpoint.

    The GC pass also prunes stale pending callback rows. Measured 2026-09-08:
    84 pending Claude outbox rows (age p50 124 h) whose tasks were long
    superseded or archived fenced task hygiene with ``callback_live`` on every
    run, and were pruned only inside the route rebind of an OPTIONAL manager
    call -- so a repository nobody bootstrapped kept the fence forever. The
    rule stays the store's own ``_task_still_in_matching_terminal_state``:
    a wake for a task still in review is left pending. Shares
    ``core._prune_stale_callbacks`` with the hygiene pass rather than opening
    a second copy of the same three lines.
    """
    mgr = manager or process_launcher.ProcessManager(repo=repo)
    phase_ms: dict[str, int] = {}

    @contextlib.contextmanager
    def _phase(name: str) -> Iterator[None]:
        if on_phase is not None:
            try:
                on_phase(name)
            except Exception:  # noqa: BLE001 -- observability must never fail a scan
                pass
        began = time.monotonic()
        try:
            yield
        finally:
            phase_ms[name] = int((time.monotonic() - began) * 1000)

    # NF-2026-03265: only a busy advisory lock defers this phase; the scan keeps
    # an empty result with the keys its callers read and runs every later phase.
    # Any other exception still fails the scan as before.
    reconcile_deferred = ""
    with _phase("reconcile"):
        try:
            result = mgr.reconcile(include_gc=include_gc)
        except AdvisoryLockTimeout as exc:
            result = {"ok": True, "finalized": 0, "watched": 0, "gc_cleaned": 0}
            reconcile_deferred = (
                f"reconcile deferred, lock busy: {type(exc).__name__}: {exc}"
            )[:RECONCILE_DEFERRED_MAX_CHARS]
    # NF-2026-03205: renew the host Claude login before it lapses while this
    # repository runs a Claude worker.  Bounded and never raising; outside the
    # timed phases because an idle hub spends no I/O on it.
    claude_login_renewal = _renew_claude_login(mgr)
    callback_prune: dict[str, Any] = {"state": "skipped", "reason": "gc_not_included"}
    task_hygiene: dict[str, Any] = {"state": "skipped", "reason": "gc_not_included"}
    review_chain_audit: dict[str, Any] = {"state": "skipped", "reason": "gc_not_included"}
    if include_gc:
        with _phase("callback_prune"):
            try:
                callback_prune = core._prune_stale_callbacks(Path(mgr.repo).resolve())
            except Exception as exc:  # noqa: BLE001 -- a scan must never fail on hygiene
                callback_prune = {"state": "skipped", "reason": f"{type(exc).__name__}"[:80]}
        with _phase("task_hygiene"):
            try:
                # The durable owner of the archive sweep. Bootstrap offers to run
                # it only on an explicit tool call, so a repository nobody
                # bootstraps -- or one whose manager only ever touches the route
                # gate -- would otherwise never be swept. The throttle is the same
                # one bootstrap consults, so this cannot double-run it.
                task_hygiene = core._schedule_task_hygiene(run_when_due=True)
            except Exception as exc:  # noqa: BLE001 -- see above
                task_hygiene = {"state": "skipped", "reason": f"{type(exc).__name__}"[:80]}
        # Whole-store review chain authentication: the 30 s drain projection
        # verifies only chains that can still act, so terminal history is
        # audited here, on the GC cadence.
        with _phase("review_chain_audit"):
            review_chain_audit = _audit_review_chains(mgr)
    with _phase("review_recovery"):
        review_recovery = _scan_review_ready_recovery(mgr)
    # Bounded to cards whose durable exact binding has no verdict yet; a pass
    # with nothing pending reads one index range and writes nothing.
    with _phase("wave_goal_bindings"):
        wave_goal_bindings = _scan_wave_goal_bindings(Path(mgr.repo).resolve())
    # After binding repair, so completion is decided on current goal pointers.
    with _phase("wave_completion"):
        wave_completion = _scan_wave_completion(Path(mgr.repo).resolve())
    # The one named exception to "never automatic retry/relaunch": a card
    # still inside its own finite transient_retry budget, relaunched through
    # mgr.launch, which performs the same claim_start_exact compare-and-update
    # internally before spawning the worker.
    with _phase("transient_retry_relaunch"):
        transient_retry_relaunch = _scan_transient_retry_relaunch(mgr)
    # NF-2026-02990: an auto-rework relaunch a gate-closed process owed; a
    # no-op unless this reconciler's own launch gates are open.
    with _phase("owed_relaunch_drain"):
        owed_relaunch_drain = _scan_owed_relaunches(mgr)
    # NF-2026-03233: a planned return whose finalizer died; one directory check
    # when idle, and the run itself happens on its own thread.
    with _phase("planned_return_drain"):
        planned_return_drain = _scan_planned_returns(mgr)
    # NF-2026-03186: the repository's whole suite on HEAD in idle time; one stat
    # when the repository has no post_land_suite config.
    with _phase("post_land_suite"):
        post_land_suite = _scan_post_land_suite(mgr)
    # NF-2026-01926, the second named exception: a blocked work card whose
    # failure is purely operational, inside its own finite durable budget.
    with _phase("operational_retry_relaunch"):
        operational_retry_relaunch = _scan_operational_retry_relaunch(mgr)
    # Releases only claims whose launch left no process record at all, after their grace.
    with _phase("orphan_claim_release"):
        orphan_claim_release = _scan_orphan_claims(mgr)
    # Sequential by design, not fanned out across cores: the SDLC case store is
    # a single-writer SQLite file and the pass is bounded per scan, so parallel
    # writers would only contend for the same write lock.
    with _phase("sdlc_sync"):
        try:
            repo_root = Path(mgr.repo).resolve()
            # The same repository identity the SDLC case store binds every case to.
            repository_id = repository_state.inspect_repository(repo_root).manifest.repo_id
            def _on_stage(part: str) -> None:
                # Names the running sub-stage, so scan_phase_age_s restarts per
                # sub-stage; phase_durations_ms keeps the single sdlc_sync total.
                if on_phase is not None:
                    try:
                        on_phase(f"sdlc_sync:{part}")
                    except Exception:  # noqa: BLE001 -- observability must never fail a scan
                        pass

            sync_kwargs: dict[str, Any] = {
                "on_stage": _on_stage,
                "deadline": time.monotonic() + SDLC_SYNC_PASS_BUDGET_S,
            }
            # The canonical sync_once takes both; only a substituted callable
            # without them (a test seam) is called with what it declares.
            try:
                params = inspect.signature(sdlc_sync.sync_once).parameters
            except (TypeError, ValueError):
                params = {}  # type: ignore[assignment]
            open_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
            sdlc = sdlc_sync.sync_once(repo_root, repository_id, **{
                name: value for name, value in sync_kwargs.items() if open_kwargs or name in params
            })
        except Exception as exc:  # noqa: BLE001 -- a scan must never fail on SDLC sync
            sdlc = {"state": "skipped", "reason": f"{type(exc).__name__}"[:80]}
    return {
        "ok": True,
        "scanned_at": _utcnow(),
        "gc_included": bool(include_gc),
        "callback_prune": callback_prune,
        "task_hygiene": task_hygiene,
        "review_chain_audit": review_chain_audit,
        **result,
        "reconcile_deferred": reconcile_deferred,
        "review_recovery": review_recovery,
        "wave_goal_bindings": wave_goal_bindings,
        "wave_completion": wave_completion,
        "transient_retry_relaunch": transient_retry_relaunch,
        "owed_relaunch_drain": owed_relaunch_drain,
        "planned_return_drain": planned_return_drain,
        "post_land_suite": post_land_suite,
        "operational_retry_relaunch": operational_retry_relaunch,
        "orphan_claim_release": orphan_claim_release,
        "sdlc_sync": sdlc,
        "claude_login_renewal": claude_login_renewal,
        "phase_durations_ms": phase_ms,
    }


def _read_rss_bytes() -> int | None:
    """Current RSS from the platform owner, or ``None`` on any failure."""

    try:
        value = process_memory_bytes().get("rss_bytes")
    except Exception:  # noqa: BLE001 -- measurement must never fail a scan
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


class _PhaseMemorySampler:
    """RSS high-water per scan phase. MEASUREMENT ONLY: never changes a scan.

    One daemon thread reads RSS every ``interval`` seconds and keeps the max
    per current label. The label is the running phase (``sdlc_sync:<part>``
    folds into ``sdlc_sync``) and ``idle`` between scans. Sequential by
    design: it is one cheap read per second, so fanning it out would only add
    threads. VmHWM is never reset, so ``peak_rss_bytes`` keeps lifetime
    semantics elsewhere. ``reader`` returns an int or ``None`` and may raise;
    ``sample()`` is public so a test drives samples without a thread.
    """

    def __init__(
        self,
        reader: Callable[[], int | None] | None = None,
        interval: float = MEMORY_SAMPLE_INTERVAL_SECONDS,
    ) -> None:
        self._reader = reader if reader is not None else _read_rss_bytes
        self._interval = interval
        self._lock = threading.Lock()
        self._label = IDLE_PHASE
        self._peaks: dict[str, int] = {}
        self._scan_start: int | None = None
        self._last: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def sample(self) -> int | None:
        """One read attributed to the current label; ``None`` and no change on failure."""

        # Read under the lock so the label is the phase the read was taken in:
        # set_phase/end_scan cannot slip between the read and the record. The
        # read is one cheap call (/proc/self/status or K32GetProcessMemoryInfo),
        # so the scan thread never waits on it measurably.
        with self._lock:
            try:
                value = self._reader()
            except Exception:  # noqa: BLE001 -- a raising reader leaves no trace
                return None
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return None
            self._last = value
            if value > self._peaks.get(self._label, -1):
                self._peaks[self._label] = value
        return value

    def set_phase(self, name: str) -> None:
        with self._lock:
            self._label = str(name).partition(":")[0] or IDLE_PHASE

    def begin_scan(self) -> None:
        """Closes the idle window with one read and records the scan's start RSS."""

        value = self.sample()
        with self._lock:
            self._scan_start = value
            self._label = IDLE_PHASE

    def end_scan(self) -> dict[str, Any]:
        """Closes the scan, returns its memory fields, and opens the next idle window."""

        end = self.sample()
        with self._lock:
            peaks = dict(self._peaks)
            start = self._scan_start
            self._peaks = {}
            self._label = IDLE_PHASE
            self._scan_start = None
        return {
            "phase_rss_peak_bytes": peaks or None,
            "scan_rss_start_bytes": start,
            "scan_rss_end_bytes": end,
        }

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(self._interval):
            self.sample()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive() and not self._stop.is_set():
            return
        # Each cycle owns its stop event: a thread that a timed-out stop() left
        # alive keeps the old, already-set event and exits after its current
        # read, while this cycle samples on a fresh thread instead of none.
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            args=(self._stop,),
            name="aiworkhub-reconciler-rss-sampler",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            if not thread.is_alive():
                self._thread = None


# 0.11.37 measured what a fixed one-action policy costs: a 143.496 s
# recovery pass advanced exactly one durable effect and returned with 35
# actions still pending, so NF865 -- a current target seeded behind that
# backlog -- faced 35 further passes before its own first lens could run.
# The capability was never missing; ``ReviewOrchestrator.drain`` has always
# taken ``max_actions`` and this scan asked for one.
#
# A batch is the repair because a pass is dominated by what drain pays once
# per pass rather than per action: one routing-catalog build (the
# orchestrator's own note measures +1.49 s per launch if it were rebuilt per
# action), one route/dead-chain reconcile, one manager-ready publish and one
# counts verification. Each additional action in the same pass adds only its
# own reservation and effect, so throughput rises while the fixed cost does
# not.
#
# The ceiling is headroom, not a throughput target: it stays at half the
# orchestrator's own per-pass bound (``DEFAULT_DRAIN_MAX_ACTIONS`` = 12) so a
# recovery pass can never claim the whole outbox window, and so the loop
# still returns to worker finalization -- the correctness path this daemon
# exists for -- and to unrelated Task MCP callers inside the scan cadence.
# The floor guarantees the property the incident lacked: whenever there is
# work at all a pass advances strictly more than one action, so a backlog
# costs passes proportional to backlog/REVIEW_DRAIN_MAX_ACTIONS instead of
# one pass per action. Neither bound grows with the backlog, and drain
# remains the only thing that decides WHICH action runs.
REVIEW_DRAIN_MIN_ACTIONS = 2
REVIEW_DRAIN_MAX_ACTIONS = 6


def _review_drain_budget(ready: int) -> int:
    """Size one pass's action batch from the observed ready workload."""
    if ready <= 0:
        return 0
    return max(REVIEW_DRAIN_MIN_ACTIONS, min(REVIEW_DRAIN_MAX_ACTIONS, ready))


# NF-2026-02676: what lens settlement may relaunch on each pass, on top of the
# drain batch and whether or not a drain ran. Inside the drain it only had the
# batch's leftover, which a backlog of REVIEW_DRAIN_MIN_ACTIONS or more spent
# entirely, and a pass with no backlog never drained, so a required lens with
# no reviewer was launched by nobody. Bounded like the drain floor.
REVIEW_SETTLE_RELAUNCHES = REVIEW_DRAIN_MIN_ACTIONS


def _settle_required_review_lenses(manager: Any, review_db: Path) -> dict[str, Any]:
    """One bounded settlement pass; its failure is recorded, never raised."""
    try:
        driver = review_orchestrator.ReviewOrchestrator(manager, db_path=review_db)
        settle = getattr(driver, "settle_required_lenses", None)
        if not callable(settle):
            return {"state": "skipped", "reason": "settlement_unavailable"}
        receipt = settle(max_relaunches=REVIEW_SETTLE_RELAUNCHES)
    except Exception as exc:  # noqa: BLE001 -- never block worker reconcile
        return {"state": "skipped", "reason": f"{type(exc).__name__}"[:80]}
    return {"state": "ok", "budget": REVIEW_SETTLE_RELAUNCHES, **dict(receipt)}


def _review_drain_projection(review_db: Path) -> review_lifecycle.DrainProjection:
    """Read this pass's outbox depth and drain targets under one authentication.

    The projection authenticates the chains holding open actions only, so its
    cost follows open work, not review history; ``_audit_review_chains`` keeps
    the whole-store verification on the slower GC cadence.

    ``REVIEW_DRAIN_MAX_ACTIONS`` bounds the prediction because no pass may
    reserve more than that; the batch actually primed is sliced back to the
    budget this pass computes, and a prefix of the drain's own reservation
    order is exactly what a smaller budget consumes.
    """
    return review_lifecycle.drain_projection(
        review_db, max_actions=REVIEW_DRAIN_MAX_ACTIONS
    )


def _audit_review_chains(manager: Any) -> dict[str, Any]:
    """Authenticate the WHOLE review store, on the reconciler's GC cadence.

    The 30 s drain projection verifies only chains that can still act, so a
    tampered terminal chain is invisible to it. This pass runs
    ``review_lifecycle.lifecycle_counts`` -- every chain, whole chain each --
    once every ``GC_SCAN_EVERY_N_PASSES`` scans (``run_scan`` with
    ``include_gc``), so terminal history is still audited even when no drain
    ever runs. A tampered chain is reported as ``state: tamper`` with the
    lifecycle's own error, never swallowed as a skip; any other failure is
    ``state: error`` with its type, never ``ok``.
    """
    try:
        review_db = review_orchestrator.canonical_review_db(manager)
        if review_db is None:
            return {"state": "skipped", "reason": "review_db_unavailable"}
        counts = review_lifecycle.lifecycle_counts(review_db)
    except review_lifecycle.ReviewLifecycleError as exc:
        return {"state": "tamper", "reason": str(exc)[:200]}
    except Exception as exc:  # noqa: BLE001 -- a scan must never fail on the audit
        return {"state": "error", "reason": f"{type(exc).__name__}"[:80]}
    return {"state": "ok", "counts": dict(counts)}


def _review_backlog(counts: Mapping[str, int]) -> dict[str, int]:
    """Observed outbox depth, from the lifecycle's own truthful counts.

    ``pending_reservable`` and never ``pending``: an action parked behind a
    failed action in its own chain can never be reserved, so counting it
    would size a batch against work this pass cannot possibly do.
    """
    return {
        "pending": int(counts.get("pending") or 0),
        "pending_parked": int(counts.get("pending_parked") or 0),
        "pending_reservable": int(counts.get("pending_reservable") or 0),
    }


def _prime_drain_process_events(
    manager: Any, projection: review_lifecycle.DrainProjection, budget: int
) -> int:
    """Project this drain's process-event truth from one bounded ledger pass.

    Recovery asks the process manager for a status per action, and every
    reviewer launch appends to the same ledger.  Read cold and action by
    action that was O(full ledger x action): the measured 22-action backlog
    replayed the whole ledger once per action.  Naming the drain's request ids
    first folds them all in a single pass, after which the projection absorbs
    each append incrementally instead of being rebuilt.

    The ids come from the drain's own reservation ordering, capped at the
    actions this budget can reserve -- not from a fixed requests-per-action
    guess over the lowest chain ids, which primed rows the rotating cursor had
    already passed and left the ones it was about to reserve cold.

    Best effort by construction.  It reserves nothing and decides nothing, so
    a failure here costs only the old per-action read -- never a launch, a
    skipped action or a success claimed from missing event data.  Returns how
    many request ids the projection now answers for.
    """

    prime = getattr(manager, "prime_request_events", None)
    if not callable(prime):
        return 0
    try:
        targets = projection.request_ids(max(0, int(budget)))
        if not targets:
            return 0
        return int(prime(targets))
    except Exception:  # noqa: BLE001 -- a warm projection is never a precondition
        return 0


_REVIEW_RECOVERY_LOCK = threading.Lock()
_last_review_recovery_monotonic = 0.0


def _review_recovery_empty(reason: str) -> dict[str, Any]:
    """The review-recovery result shape with every counter at zero."""
    return {
        "state": "skipped",
        "reason": reason,
        "review_recovery_scanned": 0,
        "review_recovery_ensured": 0,
        "review_recovery_skipped": 0,
        "review_recovery_failed": 0,
        "review_recovery_reasons": {},
        "review_recovery_failures": [],
        "review_recovery_drain": {
            "state": "skipped", "reason": "no_work", "budget": 0,
        },
    }


def _scan_review_ready_recovery(manager: Any) -> dict[str, Any]:
    """Single-flight review recovery shared by the scan phase and drain thread.

    A caller that finds a pass in flight returns at once as ``skipped`` /
    ``in_flight``. The running pass or the next one does the work, and the
    last-pass time is not touched, so a skip never resets the drain cadence.
    """
    global _last_review_recovery_monotonic
    if not _REVIEW_RECOVERY_LOCK.acquire(blocking=False):
        return _review_recovery_empty("in_flight")
    try:
        return _scan_review_ready_recovery_unlocked(manager)
    finally:
        _last_review_recovery_monotonic = time.monotonic()
        _REVIEW_RECOVERY_LOCK.release()


def _scan_review_ready_recovery_unlocked(manager: Any) -> dict[str, Any]:
    """Ensure missing review chains, then let the orchestrator launch."""
    empty = _review_recovery_empty("no_work")
    try:
        review_db = review_orchestrator.canonical_review_db(manager)
        if review_db is None:
            empty["reason"] = "review_db_unavailable"
            return empty
        recovery = review_orchestrator.recover_review_ready_targets(
            manager, db_path=review_db,
        )
        # Launch delegation belongs to the system-owned orchestrator alone;
        # the scan only hands it work and a budget. Draining on every pass
        # with ready work -- not only on a pass that ensured something -- is
        # safe because an action is a durable, leased, exactly-once outbox
        # row: a repeated pass re-reserves nothing an earlier pass completed
        # and can never create duplicate chains, children, requests or
        # provider launches. Gating on ``ensured`` alone was the other half
        # of the starvation, because a backlog nobody added to was never
        # worked off at all.
        # ONE authenticated read of the outbox for the whole pass. The same
        # projection sizes the batch and names the process requests that batch
        # will read. It authenticates only the chains that can still act; the
        # whole-store audit of terminal history runs on the GC cadence
        # (``_audit_review_chains``), never on this 30 s path.
        projection = _review_drain_projection(review_db)
        backlog = _review_backlog(projection.counts)
        ensured = int(recovery.get("review_recovery_ensured") or 0)
        # Chains ensured just above have already written their pending
        # actions, so the reservable count already includes them; ``max``
        # keeps an ensure visible without counting it twice.
        ready = max(int(backlog["pending_reservable"]), ensured)
        budget = _review_drain_budget(ready)
        if budget:
            projected = _prime_drain_process_events(manager, projection, budget)
            drain = review_orchestrator.ReviewOrchestrator(
                manager, db_path=review_db,
            ).drain(max_actions=budget)
            # attempted/completed/failed/pending come from drain itself and
            # ``review_actions`` is the post-pass ledger, so one receipt
            # answers both what this budget bought and what is left.
            receipt = dict(drain.as_dict())
            receipt.update({
                "state": "ok",
                "budget": budget,
                "ready": ready,
                "backlog": backlog,
                # How many request ids this drain's process-event truth was
                # projected from, in one pass, before any action ran.
                "process_events_projected": projected,
            })
            recovery["review_recovery_drain"] = receipt
        else:
            recovery.setdefault(
                "review_recovery_drain",
                {
                    "state": "skipped",
                    "reason": "no_work",
                    "budget": 0,
                    "ready": ready,
                    "backlog": backlog,
                },
            )
        recovery["review_recovery_settlement"] = _settle_required_review_lenses(
            manager, review_db,
        )
        recovery.setdefault("state", "ok")
        return recovery
    except Exception as exc:  # noqa: BLE001 -- never block worker reconcile
        empty["reason"] = f"{type(exc).__name__}"[:80]
        return empty


# A card's own create normally applies its wave-goal binding in the same call,
# so this pass only ever sees bindings whose Roadmap write was interrupted. The
# bound is headroom for a burst of those, not a throughput target.
WAVE_GOAL_BINDING_REPAIR_LIMIT = 16


def _write_gated_repair(
    candidates: Any,
    repair: Any,
    *,
    id_key: str,
    count_key: str,
    failure_state: str,
    gate: Callable[[], bool] | None = None,
    gate_reason: str = "writes_disabled",
) -> dict[str, Any]:
    """One bounded, write-gated Roadmap repair pass; the single owner of its shape.

    ``candidates()`` is a bounded read returning ``{"<id_key>s": [...],
    "truncated": bool}``; ``repair(id)`` decides one candidate. Nothing is
    repaired unless ``AIWORKHUB_ALLOW_WRITES=1``: with writes disabled the
    candidates are reported and left untouched. A failure to list skips the
    pass and a failure on one candidate is recorded as ``failure_state``, so
    neither ever blocks worker reconcile or the other candidates. ``gate``
    replaces the write gate for a pass that needs a stricter one (NF-2026-02990:
    the owed-relaunch drain needs this process's own launch gates).
    """

    try:
        found = candidates()
    except Exception as exc:  # noqa: BLE001 -- never block worker reconcile
        return {"state": "skipped", "reason": f"{type(exc).__name__}"[:80], count_key: 0}
    ids = [str(value) for value in found.get(f"{id_key}s") or []]
    receipt: dict[str, Any] = {
        count_key: len(ids),
        "truncated": bool(found.get("truncated")),
    }
    if not ids:
        return {"state": "skipped", "reason": "no_work", **receipt}
    if not (gate or core.writes_allowed)():
        return {
            "state": "skipped",
            "reason": gate_reason,
            **receipt,
            f"{id_key}s": ids,
        }
    outcomes: list[dict[str, str]] = []
    for value in ids:
        try:
            outcome = repair(value)
        except Exception as exc:  # noqa: BLE001 -- one candidate never blocks the rest
            outcome = {"state": failure_state, "reason": f"{type(exc).__name__}"[:80]}
        outcomes.append({
            id_key: value,
            "state": str(outcome.get("state") or ""),
            "reason": str(outcome.get("reason") or ""),
        })
    return {"state": "ok", **receipt, "outcomes": outcomes}


def _scan_wave_goal_bindings(repo: Path) -> dict[str, Any]:
    """Converge only cards whose durable exact wave-goal binding has no verdict.

    Candidates come from ``core.pending_wave_goal_bindings``, an index-bounded
    read of unresolved binding events, so no unrelated historical card is ever
    loaded. A repeated or concurrent pass converges on the Roadmap's
    ``already_applied`` and adds no second event.
    """

    return _write_gated_repair(
        lambda: core.pending_wave_goal_bindings(
            repo, limit=WAVE_GOAL_BINDING_REPAIR_LIMIT
        ),
        lambda task_id: core.apply_wave_goal_binding(repo, task_id),
        id_key="task_id",
        count_key="pending",
        failure_state="pending",
    )


# Only in-progress outcomes that declare wave goals are candidates; normally
# exactly one is active, so the bound is headroom rather than throughput.
WAVE_COMPLETION_SCAN_LIMIT = 8


def _scan_wave_completion(repo: Path) -> dict[str, Any]:
    """Close active waves whose every mapped goal has accepted exact evidence.

    Candidates come from ``roadmap_store.active_wave_ids``, a read-only bounded
    read that never creates a Roadmap store. Each verdict is
    ``roadmap_store.reconcile_wave_completion``: pending or unknown evidence
    leaves the wave in progress, and a repeated or concurrent pass finds a
    completed wave no longer active and writes no second event.
    """

    return _write_gated_repair(
        lambda: roadmap_store.active_wave_ids(repo, limit=WAVE_COMPLETION_SCAN_LIMIT),
        lambda wave_id: roadmap_store.reconcile_wave_completion(repo, wave_id),
        id_key="wave_id",
        count_key="active",
        failure_state="unknown",
    )


# A relaunch competes with worker finalization for the same scan pass, so the
# budget stays well under the review drain's own ceiling (REVIEW_DRAIN_MAX_
# ACTIONS=6): this is the rare path -- a provider failed transiently inside
# its own card's finite budget -- not the common one.
TRANSIENT_RETRY_RELAUNCH_CAPACITY = 4
# NF-2026-02990: owed auto-rework relaunches share that per-pass ceiling and rationale.
OWED_RELAUNCH_DRAIN_CAPACITY = TRANSIENT_RETRY_RELAUNCH_CAPACITY


def _scan_owed_relaunches(mgr: process_launcher.ProcessManager) -> dict[str, Any]:
    """Drain auto-rework relaunches a gate-closed process recorded as owed.

    Only a process whose own launch gates are open launches anything: with
    them closed the markers are reported and left untouched, so this pass
    never opens a gate and never forwards one. Each marker is settled by
    ``validation_auto_rework.drain_owed_relaunch`` through ``mgr.launch``.
    """
    from . import validation_auto_rework

    return _write_gated_repair(
        lambda: validation_auto_rework.owed_relaunch_candidates(
            Path(mgr.repo).resolve(), limit=OWED_RELAUNCH_DRAIN_CAPACITY
        ),
        lambda marker: validation_auto_rework.drain_owed_relaunch(mgr, marker),
        id_key="marker",
        count_key="owed",
        failure_state="kept",
        gate=process_launcher.launch_gates_open,
        gate_reason="launch_gates_closed",
    )


# NF-2026-03233: a planned automatic return whose finalizer process died. Its
# base triage takes minutes, so the run goes to one owned daemon thread, at most
# one planned return at a time per process; the scan thread never waits on it.
PLANNED_RETURN_DRAIN_CAPACITY = TRANSIENT_RETRY_RELAUNCH_CAPACITY
_PLANNED_RETURN_LOCK = threading.Lock()
_PLANNED_RETURN_THREAD: threading.Thread | None = None


def _start_planned_return(run: Callable[[], None]) -> bool:
    """Run ``run`` on the one planned-return thread; False while that thread is busy."""
    global _PLANNED_RETURN_THREAD

    def guarded() -> None:
        try:
            run()
        except Exception:  # noqa: BLE001 -- the marker stays; a later pass retries or fails it
            pass

    with _PLANNED_RETURN_LOCK:
        busy = _PLANNED_RETURN_THREAD
        if busy is not None and busy.is_alive():
            return False
        _PLANNED_RETURN_THREAD = threading.Thread(
            target=guarded, name="planned-return-drain", daemon=True
        )
        _PLANNED_RETURN_THREAD.start()
        return True


def _scan_planned_returns(mgr: process_launcher.ProcessManager) -> dict[str, Any]:
    """Carry out planned returns whose finalizer process is provably dead.

    With no ``planned_returns`` directory this reads no store and creates no
    directory. The default write gate applies: a gate-closed process already
    owes the relaunch itself. Not ``finalize_retry_dispatch``: its
    ``_replay_load_flake`` retries the same request and would be answered
    ``already_in_flight``. The reconciler is one process per repository, so
    the markers need no cross-process lock.
    """
    from . import validation_auto_rework

    return _write_gated_repair(
        lambda: validation_auto_rework.planned_return_candidates(
            Path(mgr.repo).resolve(), limit=PLANNED_RETURN_DRAIN_CAPACITY
        ),
        lambda marker: validation_auto_rework.drain_planned_return(
            mgr, marker, start=_start_planned_return
        ),
        id_key="marker",
        count_key="planned",
        failure_state="kept",
    )


def _scan_post_land_suite(mgr: process_launcher.ProcessManager) -> dict[str, Any]:
    """One ``post_land_suite.tick`` for the repository; never raises into the scan."""
    try:
        from . import post_land_suite

        return post_land_suite.tick(Path(mgr.repo).resolve())
    except Exception as exc:  # noqa: BLE001 -- a scan must never fail on this phase
        return {"state": "error", "reason": f"{type(exc).__name__}:{exc}"[:200]}


def _positive_seconds(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _failed_attempt_timeout(
    mgr: process_launcher.ProcessManager, task_id: str, failed_request_id: str = ""
) -> tuple[int | None, str]:
    """(timeout_seconds, "") from the failed request's ProcessManager record, else (None, reason).

    ``failed_request_id`` names the failed request directly; without it the
    card's ``transient_retry.request_id`` does.
    """
    try:
        request_id = failed_request_id
        if not request_id:
            card = task_store.get_tasks(Path(mgr.repo).resolve(), [task_id]).get(task_id) or {}
            transient = card.get("transient_retry")
            request_id = str(transient.get("request_id") or "") if isinstance(transient, Mapping) else ""
        if not request_id:
            return None, "no_failed_request_id"
        status = mgr.status(request_id)
        if not status.get("ok"):
            return None, f"failed_request_{status.get('state') or 'unreadable'}"
        event = status.get("latest_event")
        event = event if isinstance(event, Mapping) else {}
        timeout = _positive_seconds(event.get("timeout_seconds"))
        if timeout is None and event.get("metadata_path"):
            metadata_file = Path(str(event["metadata_path"]))
            if not stat.S_ISREG(metadata_file.lstat().st_mode):
                return None, "timeout_unreadable:not_a_regular_file"
            metadata = json.loads(metadata_file.read_text(encoding="utf-8"))
            if isinstance(metadata, Mapping):
                timeout = _positive_seconds(metadata.get("timeout_seconds"))
    except Exception as exc:  # noqa: BLE001 -- an unreadable record must not block the relaunch
        return None, f"timeout_unreadable:{type(exc).__name__}"
    return (timeout, "") if timeout is not None else (None, "timeout_not_recorded")


def _queued_admission_request_id(mgr: process_launcher.ProcessManager, task_id: str) -> str:
    """The queued request id on an ``admission_deferred`` card, else ``""``.

    NF-2026-02411: only the ``admission_deferred`` kind names a queued request;
    any other ``transient_retry.request_id`` is a failed attempt and is never
    pointed at a successor. An unreadable card yields ``""`` (no link), never
    an exception: the relaunch itself must not depend on this bookkeeping.
    """
    try:
        card = task_store.get_tasks(Path(mgr.repo).resolve(), [task_id]).get(task_id) or {}
        transient = card.get("transient_retry")
        if not isinstance(transient, Mapping) or transient.get("kind") != "admission_deferred":
            return ""
        return str(transient.get("request_id") or "")
    except Exception:  # noqa: BLE001 -- bookkeeping read must not block the relaunch
        return ""


def _link_admission_successor(
    mgr: process_launcher.ProcessManager, queued_request_id: str, successor_request_id: str
) -> None:
    """Append ``admission_relaunched`` to the queued request after a successful relaunch."""
    if not queued_request_id or not successor_request_id:
        return
    try:
        mgr.record_admission_relaunch(queued_request_id, successor_request_id)
    except Exception:  # noqa: BLE001 -- the worker is already launched; linking is best-effort
        return


_REVIEWER_BINDING_FIELDS = ("target_request_id", "target_task_id", "lens", "adapter_id", "runner")


def _transient_reviewer_binding(
    mgr: process_launcher.ProcessManager, task_id: str
) -> tuple[dict[str, str] | None, str]:
    """NF-2026-02676: the dead reviewer attempt's own binding, or (None, reason).

    The lens and target come from the attempt's sealed ``quality_review_attempt``
    reservation seal (lifecycle rows omit it), the runner, adapter and model
    from the attempt's own ProcessManager record. A missing field is named;
    nothing is guessed, so an unbound card is never relaunched.
    """
    from . import process_event_ledger

    try:
        card = task_store.get_tasks(Path(mgr.repo).resolve(), [task_id]).get(task_id) or {}
        transient = card.get("transient_retry")
        failed = str(transient.get("request_id") or "") if isinstance(transient, Mapping) else ""
        if not failed:
            return None, "quality_review_binding_unreadable:no_failed_request_id"
        seals = process_event_ledger.sealed_request_field(
            Path(mgr.process_log_path), "quality_review_attempt"
        )
        status = mgr.status(failed)
    except Exception as exc:  # noqa: BLE001 -- unreadable is unbound, never relaunched
        return None, f"quality_review_binding_unreadable:{type(exc).__name__}"[:120]
    sealed = seals.get(failed) if isinstance(seals.get(failed), Mapping) else {}
    status = status if isinstance(status, Mapping) else {}
    event = status.get("latest_event") if isinstance(status.get("latest_event"), Mapping) else {}
    binding = {
        "target_request_id": str(sealed.get("target_request_id") or ""),
        "target_task_id": str(sealed.get("target_task_id") or ""),
        "lens": str(sealed.get("lens") or ""),
        "target_claim_epoch": str(sealed.get("target_claim_epoch") or ""),
        "failed_request_id": failed,
        **{
            name: str(status.get(name) or event.get(name) or "")
            for name in ("adapter_id", "runner", "model")
        },
    }
    missing = [name for name in _REVIEWER_BINDING_FIELDS if not binding[name]]
    if missing:
        return None, "quality_review_binding_unreadable:" + ",".join(missing)
    return binding, ""


def _scan_transient_retry_relaunch(mgr: process_launcher.ProcessManager) -> dict[str, Any]:
    """Relaunch pending/unclaimed cards whose transient-retry backoff elapsed.

    The named exception to "never automatic retry/relaunch" in the module
    docstring: a card ``task_store.mark_transient_retry`` returned to pending
    inside its own finite budget is relaunched here, through ``mgr.launch`` on
    the same ``ProcessManager`` this scan already holds. ``ProcessManager.launch``
    performs the identical ``claim_start_exact`` compare-and-update internally
    before it spawns the worker, so a concurrent duplicate attempt still loses
    the race -- but unlike a bare claim, a due card now always ends up with a
    real worker process, never before ``retry_not_before`` and never past its
    budget. A failure here is isolated exactly like every other pass:
    recorded, and never blocking worker finalization.

    NF-2026-01663: the relaunch keeps the failed attempt's ``timeout_seconds``
    instead of the 7200 s launch default, and a due card waits while
    ``dependency_autolaunch.network_reachable`` finds no provider reachable.
    """

    def _launch(task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        timeout_seconds, reason = _failed_attempt_timeout(mgr, task_id)
        inherited = {} if timeout_seconds is None else {"timeout_seconds": timeout_seconds}
        queued_request_id = _queued_admission_request_id(mgr, task_id)
        try:
            result = mgr.launch(task_id=task_id, runner=runner, topic=topic, **inherited)
        except Exception as exc:  # noqa: BLE001 -- one bad spawn must not abort the whole relaunch pass
            return {"ok": False, "stderr": f"launch_raised:{type(exc).__name__}"}
        if result.get("ok"):
            _link_admission_successor(mgr, queued_request_id, str(result.get("request_id") or ""))
            if timeout_seconds is None:
                return {"ok": True, "timeout_inherited": False, "timeout_inherit_reason": reason}
            return {"ok": True, "timeout_inherited": True, "timeout_seconds": timeout_seconds}
        return {
            "ok": False,
            "stderr": str(result.get("blocked_reason") or result.get("error") or ""),
        }

    def _relaunch_reviewer(
        task_id: str, runner: str, _topic: str, _request_id: str
    ) -> dict[str, Any]:
        # NF-2026-02676: a hand-launched reviewer that died on a transient
        # provider error is relaunched through the SAME bound reviewer path
        # that started it -- same lens, target request, runner and adapter,
        # refusing a second live reviewer on that target and lens.
        binding, reason = _transient_reviewer_binding(mgr, task_id)
        if binding is None:
            return {"ok": False, "stderr": reason}
        if binding["runner"] != runner:
            return {"ok": False, "stderr": "quality_review_binding_runner_mismatch"}
        timeout_seconds, _reason = _failed_attempt_timeout(
            mgr, task_id, binding["failed_request_id"]
        )
        try:
            result = mgr.launch_quality_reviewer(
                target_request_id=binding["target_request_id"],
                target_task_id=binding["target_task_id"],
                reviewer_task_id=task_id,
                runner=runner,
                adapter_id=binding["adapter_id"],
                lens=binding["lens"],
                model=binding["model"] or None,
                refuse_live_lens=True,
                target_claim_epoch=binding["target_claim_epoch"],
                **({} if timeout_seconds is None else {"timeout_seconds": timeout_seconds}),
            )
        except Exception as exc:  # noqa: BLE001 -- one bad spawn must not abort the pass
            return {"ok": False, "stderr": f"launch_raised:{type(exc).__name__}"}
        if isinstance(result, Mapping) and result.get("ok"):
            return {"ok": True}
        detail = result if isinstance(result, Mapping) else {}
        return {"ok": False, "stderr": str(detail.get("error") or "reviewer_launch_refused")}

    reconcile_kwargs: dict[str, Any] = {
        "launch": _launch,
        "capacity": TRANSIENT_RETRY_RELAUNCH_CAPACITY,
        "online": dependency_autolaunch.network_reachable,
        "reviewer_launch": _relaunch_reviewer,
        # NF-2026-03249: the ledger the quota-lane release reads served evidence from.
        "process_log_path": getattr(mgr, "process_log_path", None),
    }
    # Keyword arguments a substituted callable (a test seam) may not declare.
    optional_kwargs = {"reviewer_launch", "process_log_path"}
    try:
        # The canonical pass takes every argument; only a substituted callable
        # (a test seam) is called with what it declares, as for sdlc_sync.
        try:
            params = inspect.signature(dependency_autolaunch.reconcile_transient_due).parameters
        except (TypeError, ValueError):
            params = {}  # type: ignore[assignment]
        return dependency_autolaunch.reconcile_transient_due(
            Path(mgr.repo).resolve(),
            **{name: value for name, value in reconcile_kwargs.items()
               if name not in optional_kwargs or name in params},
        )
    except Exception as exc:  # noqa: BLE001 -- never block worker reconcile
        return {"ok": False, "state": "skipped", "reason": f"{type(exc).__name__}"[:80]}


# NF-2026-01926: the second named exception to "never automatic retry/relaunch".
# Measured 2026-10-18..11-01: 314 friction events across 473 work cards, most of
# the idle gap a blocked card waiting for a manager to call retry_terminal on a
# purely operational failure.  The automatic subset is deliberately narrower
# than ``stale_recovery.RELAUNCH_SUBSTATUSES``: ``cancelled`` is somebody's
# decision and ``timed_out`` repeats itself, so both still wait for a manager.
# ``process_lost`` is added here (it is operational in
# ``core._RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES``) without widening the
# manager triage's own pinned set.  ``worker_failed`` qualifies only for a
# supervisor that vanished mid-run; the never-started ``dead_process_reconciled``
# episode qualifies through ``stale_recovery.never_started_request_id``.
OPERATIONAL_RETRY_SUBSTATUSES: frozenset[str] = frozenset(
    {"process_lost", "liveness_lost", "launch_failed", "worker_failed"}
)
_SUPERVISOR_INCOMPLETE_MARKER = "supervisor_incomplete"
OPERATIONAL_RETRY_ACTOR = "reconciler:auto"
# At most this many unattended operational retries per task inside the window,
# counted from durable retry_terminal events so a restart cannot reset it.
OPERATIONAL_RETRY_BUDGET = 2
OPERATIONAL_RETRY_WINDOW_SECONDS = 24 * 3600
# Shares the transient relaunch's per-pass ceiling and rationale: a relaunch
# competes with worker finalization for the same pass.
OPERATIONAL_RETRY_RELAUNCH_CAPACITY = TRANSIENT_RETRY_RELAUNCH_CAPACITY
# Cards classified per pass, most recently updated first.
OPERATIONAL_RETRY_CLASSIFY_LIMIT = 16 * OPERATIONAL_RETRY_RELAUNCH_CAPACITY
# Informational task event; never a callback-outbox wake, so no manager acts on it.
OPERATIONAL_RETRY_EVENT = "operational_auto_retry"
# A launch refused with ``claude_auth.RUNTIME_AUTH_FAILURE_REASON`` (the Claude
# session is renewing itself) leaves the already-retried card pending and is
# tried again on a later pass: at most this many refusals, inside this window
# measured from the first one, before the card ends blocked with that reason.
OPERATIONAL_LAUNCH_DEFER_BOUND = 20
OPERATIONAL_LAUNCH_DEFER_WINDOW_SECONDS = 10 * 60
_QUALITY_REVIEW_TASK_PREFIX = "QUALITY_REVIEW_"


def _is_quality_reviewer_card(card: Mapping[str, Any]) -> bool:
    """Reviewer cards belong to reviewer_reservation_recovery, never to this phase."""
    return (
        str(card.get("task_id") or "").startswith(_QUALITY_REVIEW_TASK_PREFIX)
        or str(card.get("topic") or "") == "quality_review"
    )


def _terminal_evidence(card: Mapping[str, Any]) -> Mapping[str, Any]:
    terminal_failure = card.get("terminal_failure")
    evidence = terminal_failure.get("evidence") if isinstance(terminal_failure, Mapping) else None
    return evidence if isinstance(evidence, Mapping) else {}


def _blocked_request_id(card: Mapping[str, Any]) -> str:
    """The request the blocked episode names, in ``core.retry_terminal_task``'s own order."""
    return str(
        _terminal_evidence(card).get("request_id")
        or card.get("launch_request_id")
        or stale_recovery.never_started_request_id(card)
        or ""
    ).strip()


def _supervisor_incomplete(card: Mapping[str, Any]) -> bool:
    texts = (
        card.get("blocker_reason"),
        card.get("terminal_reason"),
        _terminal_evidence(card).get("error"),
    )
    return any(_SUPERVISOR_INCOMPLETE_MARKER in str(text or "") for text in texts)


@contextlib.contextmanager
def _core_bound_to(mgr: process_launcher.ProcessManager) -> Iterator[None]:
    """Bind core's canonical store to this manager's repository, as the reaper does."""
    with core._REPOSITORY_SWITCH_LOCK:
        prior_repo_override = core._PROCESS_REPO_ROOT_OVERRIDE
        core._PROCESS_REPO_ROOT_OVERRIDE = mgr.repo
        try:
            yield
        finally:
            core._PROCESS_REPO_ROOT_OVERRIDE = prior_repo_override


def _operational_launch(
    mgr: process_launcher.ProcessManager, task_id: str, runner: str, topic: str, failed_request_id: str
) -> dict[str, Any]:
    timeout_seconds, _reason = _failed_attempt_timeout(mgr, task_id, failed_request_id)
    inherited = {} if timeout_seconds is None else {"timeout_seconds": timeout_seconds}
    try:
        result = mgr.launch(task_id=task_id, runner=runner, topic=topic, **inherited)
    except Exception as exc:  # noqa: BLE001 -- one bad spawn must not abort the pass
        return {"ok": False, "error": f"launch_raised:{type(exc).__name__}"}
    if result.get("ok"):
        return {"ok": True, "request_id": str(result.get("request_id") or "")}
    return {"ok": False, "error": str(result.get("blocked_reason") or result.get("error") or "launch_refused")[:200]}


def _reblock_unlaunched(
    mgr: process_launcher.ProcessManager, task_id: str, runner: str, topic: str, error: str
) -> str:
    """Return a requeued card the launch never claimed to ``blocked/launch_failed``.

    A launch refused before its claim leaves the card ``pending/unclaimed``,
    where nothing would ever look at it again.  Claiming it under a fresh
    request id and recording the launch failure puts it back where the manager
    callback and the next pass both see it; a card the launch did claim is left
    to the launch's own terminal path.
    """
    from . import task_engine

    repo = Path(mgr.repo).resolve()
    card = task_store.get_task(repo, task_id) or {}
    status = task_store.canonical_status(card) if card else "missing"
    if status != "pending" or str(card.get("worker_status") or "") != "unclaimed":
        return f"left_{status}"
    request_id = uuid.uuid4().hex
    claim = task_engine.claim_start_exact(repo, task_id, runner, topic, request_id)
    if not claim.get("ok"):
        return "reblock_claim_failed"
    failed = task_engine.mark_launch_failed(
        repo, task_id, runner,
        reason=f"operational_auto_retry_launch_failed:{error}"[:200],
        request_id=request_id,
    )
    return "reblocked" if failed.get("ok") else "reblock_mark_failed"


def _launch_deferral_open(deferrals: int, first_deferred_at: str) -> bool:
    """True while one more session-refresh deferral is still inside both bounds.

    ``deferrals`` is how many were already recorded; an unreadable first
    timestamp closes the window rather than extending it.
    """
    if deferrals + 1 >= OPERATIONAL_LAUNCH_DEFER_BOUND:
        return False
    if not first_deferred_at:
        return True
    try:
        first = datetime.fromisoformat(first_deferred_at)
    except ValueError:
        return False
    if first.tzinfo is None:
        first = first.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - first).total_seconds() <= OPERATIONAL_LAUNCH_DEFER_WINDOW_SECONDS


def _pending_unclaimed(mgr: process_launcher.ProcessManager, task_id: str) -> bool:
    card = task_store.get_task(Path(mgr.repo).resolve(), task_id) or {}
    return (
        bool(card)
        and task_store.canonical_status(card) == "pending"
        and str(card.get("worker_status") or "") == "unclaimed"
    )


def _settle_failed_launch(
    mgr: process_launcher.ProcessManager,
    task_id: str,
    runner: str,
    topic: str,
    error: str,
    *,
    prior_deferrals: int = 0,
    first_deferred_at: str = "",
) -> dict[str, Any]:
    """Defer a launch the Claude session-refresh circuit refused, else re-block it.

    ``claude_auth.RUNTIME_AUTH_FAILURE_REASON`` is a transient provider
    credential: the session renews itself shortly after.  While the card is
    still pending/unclaimed and the deferral bounds are open it stays that way
    for ``_resume_deferred_launches``; past them, or for any other launch error,
    it is re-blocked with the error exactly as before.
    """
    if (
        claude_auth.RUNTIME_AUTH_FAILURE_REASON in error
        and _launch_deferral_open(prior_deferrals, first_deferred_at)
        and _pending_unclaimed(mgr, task_id)
    ):
        return {"state": "launch_deferred", "error": error, "deferrals": prior_deferrals + 1}
    try:
        reblock = _reblock_unlaunched(mgr, task_id, runner, topic, error)
    except Exception as exc:  # noqa: BLE001 -- report, never raise
        reblock = f"reblock_raised:{type(exc).__name__}"
    return {"state": "launch_failed", "error": error, "reblock": reblock}


def _record_launch_outcome(mgr: process_launcher.ProcessManager, outcome: Mapping[str, Any], retry_of: str) -> bool:
    return _record_operational_retry(
        Path(mgr.repo).resolve(),
        str(outcome.get("task_id") or ""),
        {
            "schema_id": "aiworkhub.operational_auto_retry.v1",
            "actor": OPERATIONAL_RETRY_ACTOR,
            "retry_of": retry_of,
            "terminal_substatus": outcome.get("terminal_substatus"),
            "failure_class": outcome.get("failure_class"),
            "state": outcome["state"],
            "request_id": outcome.get("request_id") or "",
            "error": outcome.get("error") or "",
            "informational": True,
        },
    )


def _deferred_launch_history(repo: Path, task_id: str) -> dict[str, Any]:
    """The unbroken run of ``launch_deferred`` events that ends this task's history.

    Walks the newest ``retry_terminal``/operational events back to the retry
    that began the episode; empty (``count`` 0) when the newest one is anything
    but a deferral, so a card another path owns is never resumed.
    """
    _readiness, db_path = task_store._require_ready(repo)
    conn = task_store._connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT event, payload_json, created_at FROM task_events "
            "WHERE task_id=? AND event IN (?,?) ORDER BY event_id DESC LIMIT ?",
            (task_id, "retry_terminal", OPERATIONAL_RETRY_EVENT, OPERATIONAL_LAUNCH_DEFER_BOUND + 2),
        ).fetchall()
    finally:
        conn.close()
    history: dict[str, Any] = {"count": 0, "first_at": "", "retry_of": "", "payload": {}}
    for row in rows:
        if row[0] != OPERATIONAL_RETRY_EVENT:
            break
        try:
            payload = json.loads(row[1] or "{}")
        except (TypeError, json.JSONDecodeError):
            break
        if not isinstance(payload, dict) or payload.get("state") != "launch_deferred":
            break
        if not history["count"]:
            history["payload"] = payload
        history["count"] += 1
        history["first_at"] = str(row[2] or "")
        history["retry_of"] = str(payload.get("retry_of") or "")
    return history


def _deferred_launch_task_ids(repo: Path) -> list[str]:
    """Tasks whose newest operational retry event is ``launch_deferred``, most recent first, bounded."""
    _readiness, db_path = task_store._require_ready(repo)
    conn = task_store._connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT newest.task_id FROM task_events AS newest "
            "WHERE newest.event = ? AND newest.event_id = ("
            "SELECT MAX(latest.event_id) FROM task_events AS latest "
            "WHERE latest.task_id = newest.task_id AND latest.event = ?) "
            "AND newest.payload_json LIKE ? "
            "ORDER BY newest.event_id DESC LIMIT ?",
            (
                OPERATIONAL_RETRY_EVENT,
                OPERATIONAL_RETRY_EVENT,
                '%"launch_deferred"%',
                OPERATIONAL_RETRY_CLASSIFY_LIMIT * 4,
            ),
        ).fetchall()
    finally:
        conn.close()
    return [str(row[0]) for row in rows if row[0]]


def _resume_deferred_launches(
    mgr: process_launcher.ProcessManager, *, capacity: int, skip: frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    """Relaunch pending/unclaimed cards whose last operational launch was deferred.

    The card was already retried (its budget spent) and only its launch was
    refused by the session-refresh circuit, so no second retry is recorded.  A
    launch that succeeds ends the episode; one refused again for the same reason
    defers again until a bound closes, then the card ends blocked with that
    reason; any other error re-blocks it at once.  ``skip`` holds cards this
    pass already launched.  Never raises.
    """
    repo = Path(mgr.repo).resolve()
    outcomes: list[dict[str, Any]] = []
    try:
        task_ids = _deferred_launch_task_ids(repo)
    except Exception:  # noqa: BLE001 -- never block worker reconcile
        return outcomes
    for task_id in task_ids:
        if len(outcomes) >= capacity:
            break
        if task_id in skip:
            continue
        try:
            if not _pending_unclaimed(mgr, task_id):
                continue
        except Exception:  # noqa: BLE001 -- isolate one card
            continue
        try:
            history = _deferred_launch_history(repo, task_id)
            if not history["count"] or not history["retry_of"]:
                continue
            card = task_store.get_task(repo, task_id) or {}
            runner, topic = str(card.get("runner") or ""), str(card.get("topic") or "")
            if not runner or not topic or _is_quality_reviewer_card(card):
                continue
            payload = history["payload"]
            outcome: dict[str, Any] = {
                "task_id": task_id,
                "terminal_substatus": payload.get("terminal_substatus"),
                "failure_class": payload.get("failure_class"),
                "attempted": True,
                "resumed": True,
            }
            launch = _operational_launch(mgr, task_id, runner, topic, history["retry_of"])
            if launch["ok"]:
                outcome.update(state="relaunched", request_id=launch["request_id"])
            else:
                outcome.update(
                    _settle_failed_launch(
                        mgr, task_id, runner, topic, launch["error"],
                        prior_deferrals=history["count"], first_deferred_at=history["first_at"],
                    )
                )
            outcome["event_recorded"] = _record_launch_outcome(mgr, outcome, history["retry_of"])
        except Exception as exc:  # noqa: BLE001 -- isolate one card
            outcome = {"task_id": task_id, "state": "error", "error": type(exc).__name__[:80], "attempted": True}
        outcomes.append(outcome)
    return outcomes


def _record_operational_retry(repo: Path, task_id: str, payload: Mapping[str, Any]) -> bool:
    """Append the one informational event an automatic retry emits."""
    try:
        _readiness, db_path = task_store._require_ready(repo)
        with task_store._write_connection(db_path) as conn:
            task_store._begin_immediate(conn)
            conn.execute(
                "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) "
                "VALUES (?,?,?,?,?)",
                (
                    task_id,
                    OPERATIONAL_RETRY_EVENT,
                    OPERATIONAL_RETRY_ACTOR,
                    json.dumps(dict(payload), ensure_ascii=False, sort_keys=True),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.commit()
    except Exception:  # noqa: BLE001 -- the retry already happened; report, never raise
        return False
    return True


def _operational_retry_one(
    mgr: process_launcher.ProcessManager,
    card: Mapping[str, Any],
    row: Mapping[str, Any],
    since: str,
) -> dict[str, Any]:
    task_id = str(row.get("task_id") or "")
    substatus = str(row.get("terminal_substatus") or "")
    failure_class = row.get("failure_class")
    topic = str(card.get("topic") or "")
    runner = str(card.get("runner") or "")
    outcome: dict[str, Any] = {
        "task_id": task_id, "terminal_substatus": substatus, "failure_class": failure_class,
    }
    if _is_quality_reviewer_card(card):
        return {**outcome, "state": "skipped", "reason": "quality_reviewer_card"}
    never_started = substatus == stale_recovery.NEVER_STARTED_SUBSTATUS
    if not never_started and substatus not in OPERATIONAL_RETRY_SUBSTATUSES:
        return {**outcome, "state": "skipped", "reason": "substatus_not_automatic"}
    if substatus == "worker_failed" and not _supervisor_incomplete(card):
        return {**outcome, "state": "skipped", "reason": "worker_failed_not_supervisor_incomplete"}
    refusal = core.automatic_terminal_retry_refusal(card)
    if refusal:
        return {**outcome, "state": "refused", "reason": refusal}
    request_id = _blocked_request_id(card)
    if not request_id or not topic or not runner:
        return {**outcome, "state": "skipped", "reason": "episode_identity_incomplete"}
    try:
        with _core_bound_to(mgr):
            used = core.automatic_retries_since(task_id, actor=OPERATIONAL_RETRY_ACTOR, since=since)
    except Exception as exc:  # noqa: BLE001 -- an unreadable budget is an exhausted one
        return {**outcome, "state": "budget_unreadable", "error": type(exc).__name__[:80]}
    if used >= OPERATIONAL_RETRY_BUDGET:
        return {**outcome, "state": "budget_exhausted", "used": used, "budget": OPERATIONAL_RETRY_BUDGET}
    outcome["attempted"] = True
    try:
        with _core_bound_to(mgr):
            retry = core.retry_terminal_task(
                task_id,
                request_id,
                substatus,
                reason=f"operational_auto_retry:{substatus}",
                topic=topic,
                automatic=True,
                provenance={
                    "actor": OPERATIONAL_RETRY_ACTOR,
                    "retry_of": request_id,
                    "failure_class": failure_class,
                },
            )
    except Exception as exc:  # noqa: BLE001 -- one card must not abort the pass
        retry = {"ok": False, "stderr": f"retry_raised:{type(exc).__name__}"}
    if not retry.get("ok"):
        error = str(retry.get("stderr") or retry.get("error") or "retry_refused")[:200]
        return {**outcome, "state": "retry_failed", "error": error}
    launch = _operational_launch(mgr, task_id, runner, topic, request_id)
    if launch["ok"]:
        outcome.update(state="relaunched", request_id=launch["request_id"])
    else:
        outcome.update(_settle_failed_launch(mgr, task_id, runner, topic, launch["error"]))
    outcome["event_recorded"] = _record_launch_outcome(mgr, outcome, request_id)
    return outcome


def _scan_operational_retry_relaunch(mgr: process_launcher.ProcessManager) -> dict[str, Any]:
    """Retry and relaunch blocked work cards whose failure is purely operational.

    A blocked card qualifies only when ``stale_recovery._classify_blocked``
    recommends ``relaunch`` for it, its substatus is in the automatic subset,
    it is not a quality-reviewer card, ``core.automatic_terminal_retry_refusal``
    is empty, and fewer than ``OPERATIONAL_RETRY_BUDGET`` automatic retries of
    it were recorded inside the window.  Everything else stays blocked and its
    existing manager callback is untouched.  Each card's failure is isolated
    and reported; the pass itself never raises.
    """
    repo = Path(mgr.repo).resolve()
    try:
        candidates, bounds = stale_recovery.relaunch_candidates(
            root=repo,
            substatuses=OPERATIONAL_RETRY_SUBSTATUSES,
            limit=OPERATIONAL_RETRY_CLASSIFY_LIMIT,
        )
    except Exception as exc:  # noqa: BLE001 -- never block worker reconcile
        return {"ok": False, "state": "skipped", "reason": f"{type(exc).__name__}"[:80]}
    since = datetime.fromtimestamp(
        time.time() - OPERATIONAL_RETRY_WINDOW_SECONDS, timezone.utc
    ).isoformat()
    results: list[dict[str, Any]] = []
    attempted = 0
    deferred = 0
    for card, row in candidates:
        if attempted >= OPERATIONAL_RETRY_RELAUNCH_CAPACITY:
            deferred += 1
            continue
        try:
            outcome = _operational_retry_one(mgr, card, row, since)
        except Exception as exc:  # noqa: BLE001 -- isolate one card
            outcome = {"task_id": str(row.get("task_id") or ""), "state": "error",
                       "error": type(exc).__name__[:80]}
        if outcome.get("attempted"):
            attempted += 1
        results.append(outcome)
    # A card whose launch the session-refresh circuit refused is pending and
    # unclaimed, so the candidate scan above no longer sees it: resume it here.
    for outcome in _resume_deferred_launches(
        mgr,
        capacity=max(0, OPERATIONAL_RETRY_RELAUNCH_CAPACITY - attempted),
        skip=frozenset(str(o.get("task_id") or "") for o in results),
    ):
        attempted += 1
        results.append(outcome)
    by_state: dict[str, int] = {}
    for outcome in results:
        by_state[outcome["state"]] = by_state.get(outcome["state"], 0) + 1
    return {
        "ok": True,
        "state": "ran",
        "candidates": len(candidates),
        "attempted": attempted,
        "relaunched": by_state.get("relaunched", 0),
        "deferred": deferred,
        "capacity": OPERATIONAL_RETRY_RELAUNCH_CAPACITY,
        "by_state": dict(sorted(by_state.items())),
        "errors": [
            {"task_id": o["task_id"], "state": o["state"], "error": o.get("error", "")}
            for o in results if o["state"] in {"retry_failed", "launch_failed", "budget_unreadable", "error"}
        ],
        "results": results,
        "bounds": bounds,
    }


def _scan_orphan_claims(mgr: process_launcher.ProcessManager) -> dict[str, Any]:
    """Release processing claims whose launch never produced a process record.

    Only a request the launcher reports ``not_found`` is offered to
    ``stale_recovery``, which refuses a claim still inside its grace window and
    otherwise releases it through the claim_epoch/launch_request_id
    compare-and-swap in ``task_store``. A card with a live or terminal process
    record is never touched. A failure here is isolated like every other pass:
    recorded, and never blocking worker finalization.
    """
    try:
        root = Path(mgr.repo).resolve()
        claimed = [
            row["task_id"]
            for row in task_store.list_tasks(root, status="processing")
            if row.get("worker_status") == "claimed"
        ]
        cards = task_store.get_tasks(root, claimed)
        released: list[str] = []
        within_grace: list[str] = []
        for task_id in sorted(cards):
            card = cards[task_id]
            request_id = str(card.get("launch_request_id") or "")
            if not request_id:
                continue
            # status() finalizes an exited worker inline (host validations): never call it here.
            if mgr._request_events(request_id):
                continue
            ok, state = stale_recovery.reconcile_dead_processing_claim(
                root=str(root), task_id=task_id, request_id=request_id,
                claim_epoch=card.get("claim_epoch"),
                process_status={"ok": False, "request_id": request_id, "state": "not_found"},
                actor="task_reconciler", claimed_at=str(card.get("claimed_at") or ""),
            )
            if ok:
                released.append(task_id)
            elif state == "orphan_claim_within_grace":
                within_grace.append(task_id)
        return {"released": released, "within_grace": within_grace}
    except Exception as exc:  # noqa: BLE001 -- never block worker reconcile
        return {"ok": False, "state": "skipped", "reason": f"{type(exc).__name__}"[:80]}


class ReconcilerService:
    """Repo-bound in-process reconciler lifecycle for an MCP child."""

    # Class-level default so the counter exists on any instance, including one
    # built for a test without running __init__.
    _pass_index = 0
    # Module path whose installed generation is compared with current.json;
    # None means this module's own location. Tests point it at a fake tree.
    _runtime_path: Path | None = None
    _lock_free_since: float | None = None

    def __init__(self, repo: Path, *, scan_interval_seconds: float | None = None) -> None:
        self.repo = repo.resolve()
        raw_interval = scan_interval_seconds if scan_interval_seconds is not None else _scan_interval_seconds()
        self.scan_interval_seconds = max(
            MIN_SCAN_INTERVAL_SECONDS, min(float(raw_interval), MAX_SCAN_INTERVAL_SECONDS)
        )
        self._manager = process_launcher.ProcessManager(repo=self.repo)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._last_scan: dict[str, Any] = {}
        self._last_error = ""
        self._pass_index = 0
        self._authority_state = "acquiring"
        self._authority_identity: dict[str, Any] = {}
        self._acquisition_attempts = 0
        self._last_acquisition_error = ""
        self._acquisition_backoff_seconds = 0.0

    def is_running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def _memory_state(self) -> tuple[_PhaseMemorySampler, deque[dict[str, Any]]]:
        """The loop's RSS sampler and its bounded scan history, created once.

        Created lazily (``getattr``) so a service built without ``__init__``
        still works; ``_memory_reader`` is the seam a test injects.
        """

        sampler = getattr(self, "_memory_sampler", None)
        if sampler is None:
            sampler = _PhaseMemorySampler(reader=getattr(self, "_memory_reader", None))
            self._memory_sampler = sampler
        history = getattr(self, "_phase_memory_history", None)
        if history is None:
            history = deque(maxlen=PHASE_MEMORY_HISTORY_MAX)
            self._phase_memory_history = history
        return sampler, history

    def _superseded_reason(self) -> str:
        """Non-empty only when this server's installed generation is not current."""

        own, current = runtime_generation.generation_pair(self._runtime_path)
        if own is None or current is None or own == current:
            return ""
        return f"superseded_runtime_generation:{own}->{current}"

    def _superseded_hold(self, lock_path: Path) -> bool:
        """Keep a superseded server off the lock unless it has been free a while.

        A newer server takes the lock as soon as it is free; a superseded one
        only after SUPERSEDED_FREE_INTERVALS scan intervals of observed
        freedom, so the reconciler never goes dark when nothing newer runs.
        """

        reason = self._superseded_reason()
        if not reason:
            self._lock_free_since = None
            return False
        now = time.monotonic()
        if lock_is_held(lock_path):
            self._lock_free_since = None
        elif self._lock_free_since is None:
            self._lock_free_since = now
        elif now - self._lock_free_since >= SUPERSEDED_FREE_INTERVALS * self.scan_interval_seconds:
            self._lock_free_since = None
            return False
        wait_seconds = max(
            AUTHORITY_RETRY_SECONDS,
            min(self.scan_interval_seconds / 4.0, AUTHORITY_STANDBY_MAX_SECONDS),
        )
        with self._state_lock:
            self._authority_state = "standby"
            self._authority_identity = {}
            self._last_acquisition_error = reason
            self._acquisition_backoff_seconds = wait_seconds
        self._stop_event.wait(wait_seconds)
        return True

    def _loop(self) -> None:
        lock_path = self.repo / LOCK_REL_PATH
        # Grows only while the SAME deterministic cause keeps repeating, and is
        # reset by acquisition or by any transient outcome, so a real takeover
        # is never delayed by a stale penalty.
        backoff_seconds = AUTHORITY_RETRY_SECONDS
        standby_seconds = AUTHORITY_RETRY_SECONDS
        while not self._stop_event.is_set():
            if self._superseded_hold(lock_path):
                continue
            with self._state_lock:
                self._authority_state = "acquiring"
                self._acquisition_attempts = getattr(self, "_acquisition_attempts", 0) + 1
            try:
                authority = single_instance_lock(lock_path)
                with authority as identity:
                    backoff_seconds = AUTHORITY_RETRY_SECONDS
                    standby_seconds = AUTHORITY_RETRY_SECONDS
                    with self._state_lock:
                        self._authority_state = "active_owner"
                        self._authority_identity = dict(identity)
                        self._last_acquisition_error = ""
                        self._acquisition_backoff_seconds = 0.0
                    self._run_as_owner()
            except ReconcilerLockHeld as exc:
                # Another live owner is the one transient cause: it may exit at
                # any moment, so a takeover attempt must stay fast.
                backoff_seconds = AUTHORITY_RETRY_SECONDS
                wait_seconds = standby_seconds
                with self._state_lock:
                    self._authority_state = "standby"
                    self._authority_identity = {}
                    self._last_acquisition_error = str(exc)
                    self._acquisition_backoff_seconds = wait_seconds
                self._stop_event.wait(wait_seconds)
                standby_seconds = min(
                    standby_seconds * AUTHORITY_BACKOFF_FACTOR, AUTHORITY_STANDBY_MAX_SECONDS
                )
            except ReconcilerLockUnsafe as exc:
                standby_seconds = AUTHORITY_RETRY_SECONDS
                deterministic = classify_lock_failure(exc) == "deterministic"
                wait_seconds = backoff_seconds if deterministic else AUTHORITY_RETRY_SECONDS
                backoff_seconds = (
                    min(wait_seconds * AUTHORITY_BACKOFF_FACTOR, AUTHORITY_BACKOFF_MAX_SECONDS)
                    if deterministic
                    else AUTHORITY_RETRY_SECONDS
                )
                with self._state_lock:
                    self._authority_state = "acquisition_failed"
                    self._authority_identity = {}
                    self._last_acquisition_error = str(exc)
                    self._acquisition_backoff_seconds = wait_seconds
                self._stop_event.wait(wait_seconds)
            except Exception as exc:  # noqa: BLE001 -- the authority thread must never die
                # Any other failure (a status write, a lock folder, an encoding) is
                # recorded and retried on the same growing backoff; stop still ends the wait.
                wait_seconds = backoff_seconds
                backoff_seconds = min(
                    wait_seconds * AUTHORITY_BACKOFF_FACTOR, AUTHORITY_BACKOFF_MAX_SECONDS
                )
                with self._state_lock:
                    self._authority_state = "acquisition_failed"
                    self._authority_identity = {}
                    self._last_acquisition_error = f"{type(exc).__name__}:{exc}"[:500]
                    self._acquisition_backoff_seconds = wait_seconds
                self._stop_event.wait(wait_seconds)
            finally:
                with self._state_lock:
                    if self._authority_state == "active_owner":
                        self._authority_state = "released"
                        self._authority_identity = {}

    def _review_drain_loop(self, drain_stop: threading.Event) -> None:
        while not drain_stop.wait(self.scan_interval_seconds) and not self._stop_event.is_set():
            if time.monotonic() - _last_review_recovery_monotonic < self.scan_interval_seconds:
                continue
            try:
                _scan_review_ready_recovery(self._manager)
            except Exception:  # noqa: BLE001 -- the drain thread must never die
                pass

    def _run_as_owner(
        self,
        *,
        max_iterations: int | None = None,
        on_scan: Any = None,
        stop_requested: Any = None,
    ) -> None:
        # A scan can run for minutes and the next one starts only after it
        # returns, so reviewer launch must not wait on scan length: review
        # recovery also runs on its own thread while this owner holds
        # authority. Results are identical (same function, same leased
        # outbox); only when it runs changes.
        drain_stop = threading.Event()
        drain_thread = threading.Thread(
            target=self._review_drain_loop,
            args=(drain_stop,),
            name=f"aiworkhub-review-drain:{self.repo.name}",
            daemon=True,
        )
        drain_thread.start()
        # Measurement only: started and joined with the owner loop, so two
        # start/stop cycles leave no sampler thread behind.
        sampler, _history = self._memory_state()
        sampler.start()
        try:
            self._owner_scan_loop(
                max_iterations=max_iterations,
                on_scan=on_scan,
                stop_requested=stop_requested,
            )
        finally:
            sampler.stop()
            drain_stop.set()
            drain_thread.join(timeout=self.scan_interval_seconds)

    def _owner_scan_loop(
        self,
        *,
        max_iterations: int | None = None,
        on_scan: Any = None,
        stop_requested: Any = None,
    ) -> None:
        iterations = 0
        sampler, history = self._memory_state()
        while not self._stop_event.is_set():
            if stop_requested is not None and stop_requested():
                break
            started = time.time()
            # The first pass sweeps, so a freshly started reconciler still
            # reclaims immediately; after that housekeeping is periodic.
            include_gc = self._pass_index % GC_SCAN_EVERY_N_PASSES == 0
            self._pass_index += 1
            sampler.begin_scan()
            # Announce the pass BEFORE running it. The record is the only way to
            # tell "no reconciler" from "a reconciler mid-pass", and a sweep can
            # run for minutes -- writing only on completion left the loop
            # invisible for exactly as long as it was busiest.
            previous = read_status(self.repo)
            owner = _process_identity()
            # The authority the lock actually granted travels into the durable
            # record: a reader in another process must be able to tell that a
            # scan ran under a REDUCED guarantee, not merely that it ran.
            with self._state_lock:
                granted = dict(self._authority_identity)
            authority_evidence = {
                "parent_authority_backend": str(
                    granted.get("parent_authority_backend", "")
                ),
                "reduced_guarantees": list(granted.get("reduced_guarantees", [])),
                "runtime_generation": runtime_generation.own_generation(self._runtime_path),
            }
            in_progress = {
                "pid": owner["owner_pid"],
                **owner,
                "repo": str(self.repo),
                "authority_state": "active_owner",
                "acquisition_state": "held",
                **authority_evidence,
                "scan_started_epoch": started,
                "scan_finished_epoch": None,
                "scan_in_progress": True,
                "scan_phase": "",
                "scan_phase_started_epoch": None,
                "scan_interval_seconds": self.scan_interval_seconds,
                "gc_included": include_gc,
                # Carried over from the previous record: readers see the last
                # known verdict while this scan runs.
                "last_error": str(previous.get("last_error") or ""),
                "reconcile_deferred": str(previous.get("reconcile_deferred") or ""),
                "reconcile_deferred_streak": previous.get("reconcile_deferred_streak", 0),
                # In memory only: a scan can run for a minute, and the history
                # must stay visible while it does.
                "phase_memory_history": list(history),
                "last_completed_scan": previous.get("last_completed_scan", previous if previous.get("scan_finished_epoch") else {}),
            }
            write_status(self.repo, in_progress)

            def _publish_phase(name: str, record: dict[str, Any] = in_progress) -> None:
                # Label first: the status write below is the slow part, and the
                # sampler must already attribute RSS to the phase that is starting.
                sampler.set_phase(name)
                write_status(self.repo, {
                    **record, "scan_phase": name, "scan_phase_started_epoch": time.time(),
                })

            try:
                result = run_scan(
                    self._manager, repo=self.repo, include_gc=include_gc,
                    on_phase=_publish_phase,
                )
                with self._state_lock:
                    self._last_scan = result
                    self._last_error = ""
                error = ""
            except Exception as exc:  # noqa: BLE001 -- lifecycle safety net
                result = {}
                error = f"{type(exc).__name__}:{exc}"[:500]
                with self._state_lock:
                    self._last_error = error
            # Written on success AND on failure: a loop that is running but
            # failing every scan must not look the same as one that is working.
            # Measurement only: closes the scan's RSS window. Never raises and
            # carries no scan input, so a failed read leaves null fields.
            memory = sampler.end_scan()
            scan_duration = round(time.time() - started, 3)
            scanned_at = result.get("scanned_at", "")
            history.append({
                "scanned_at": scanned_at,
                "gc_included": include_gc,
                "scan_duration_seconds": scan_duration,
                "phase_rss_peak_bytes": memory["phase_rss_peak_bytes"],
            })
            # NF-2026-03265: a busy lock in the reconcile phase is a deferral,
            # not an error. The streak counts consecutive deferred scans and
            # a successful reconcile resets it; a failed scan reached no
            # verdict on the lock, so it leaves both as they stood.
            prior_streak = previous.get("reconcile_deferred_streak")
            prior_streak = prior_streak if type(prior_streak) is int and prior_streak > 0 else 0
            deferred = str(result.get("reconcile_deferred") or "")[:RECONCILE_DEFERRED_MAX_CHARS]
            if error:
                deferred = str(previous.get("reconcile_deferred") or "")[:RECONCILE_DEFERRED_MAX_CHARS]
                deferred_streak = prior_streak
            else:
                deferred_streak = prior_streak + 1 if deferred else 0
            completed = {
                "scan_finished_epoch": time.time(),
                "scan_duration_seconds": scan_duration,
                "last_error": error,
                "reconcile_deferred": deferred,
                "reconcile_deferred_streak": deferred_streak,
                "finalized": result.get("finalized", 0),
                "watched": result.get("watched", 0),
                "gc_included": include_gc,
                "gc_cleaned": result.get("gc_cleaned", 0),
                "scanned_at": scanned_at,
                "phase_durations_ms": result.get("phase_durations_ms", {}),
                "phase_rss_peak_bytes": memory["phase_rss_peak_bytes"],
                "scan_rss_start_bytes": memory["scan_rss_start_bytes"],
                "scan_rss_end_bytes": memory["scan_rss_end_bytes"],
                "phase_memory_history": list(history),
            }
            write_status(self.repo, {
                "pid": owner["owner_pid"],
                **owner,
                "repo": str(self.repo),
                "authority_state": "active_owner",
                "acquisition_state": "held",
                **authority_evidence,
                "scan_started_epoch": started,
                "scan_in_progress": False,
                "scan_phase": "",
                "scan_interval_seconds": self.scan_interval_seconds,
                **completed,
                "last_completed_scan": completed,
            })
            if on_scan is not None:
                on_scan(result)
            # Scan boundary: an owner whose installed generation is no longer
            # current releases the lock so the newer server's fixes run.
            yielded = self._superseded_reason()
            if yielded:
                with self._state_lock:
                    self._last_acquisition_error = yielded
                break
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            if self._stop_event.wait(self.scan_interval_seconds):
                break

    def start(self) -> None:
        with self._state_lock:
            if self.is_running():
                return
            self._stop_event.clear()
            self._started_epoch = time.time()
            self._thread = threading.Thread(
                target=self._loop,
                name=f"aiworkhub-task-reconciler:{self.repo.name}",
                daemon=True,
            )
            thread = self._thread
        thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        with self._state_lock:
            if self._thread is thread and not thread.is_alive():
                self._thread = None

    def health(self) -> dict[str, Any]:
        with self._state_lock:
            authority_state = getattr(self, "_authority_state", "unknown")
            return {
                "ok": (
                    self.is_running()
                    and not self._last_error
                    and authority_state != "acquisition_failed"
                ),
                "running": self.is_running(),
                "repo": str(self.repo),
                "authority_state": authority_state,
                "active_owner": authority_state == "active_owner",
                "standby": authority_state in {"acquiring", "standby"},
                "authority_identity": dict(getattr(self, "_authority_identity", {})),
                "acquisition_attempts": getattr(self, "_acquisition_attempts", 0),
                "last_acquisition_error": getattr(self, "_last_acquisition_error", ""),
                # Named so a caller can tell "retrying hard" from "backed off
                # against a cause that cannot change" without counting attempts.
                "acquisition_backoff_seconds": float(
                    getattr(self, "_acquisition_backoff_seconds", 0.0)
                ),
                # The guarantees this host could actually supply for the lock.
                # An authority that reports the same state while holding less
                # must say so here, not silently.
                "parent_authority_backend": str(
                    getattr(self, "_authority_identity", {}).get(
                        "parent_authority_backend", ""
                    )
                ),
                "reduced_guarantees": list(
                    getattr(self, "_authority_identity", {}).get(
                        "reduced_guarantees", []
                    )
                ),
                "scan_interval_seconds": self.scan_interval_seconds,
                "last_scan": dict(self._last_scan),
                "last_error": self._last_error,
            }


_SERVICES: dict[str, ReconcilerService] = {}
_SERVICES_LOCK = threading.Lock()


def ensure_started(repo: Path | str) -> ReconcilerService:
    """Start exactly one reconciliation service per canonical repository."""

    root = Path(repo).resolve()
    key = str(root)
    with _SERVICES_LOCK:
        service = _SERVICES.get(key)
        if service is None:
            service = ReconcilerService(root)
            _SERVICES[key] = service
        service.start()
        return service


def stop_reconciler(repo: Path | str) -> bool:
    key = str(Path(repo).resolve())
    with _SERVICES_LOCK:
        service = _SERVICES.pop(key, None)
    if service is None:
        return False
    service.stop()
    return True


def reconciler_health(repo: Path | str) -> dict[str, Any]:
    """Report reconciler health, in-process first and durably otherwise.

    "This process has no reconciler registered" is not the same claim as "no
    reconciler has run against this repository". A manager chat asking whether
    exited workers are being finalized needs the second answer, so the durable
    record answers when the in-process service is absent -- and a record too old
    to still be evidence is reported stale rather than healthy.
    """

    key = str(Path(repo).resolve())
    with _SERVICES_LOCK:
        service = _SERVICES.get(key)
    record = read_status(key)
    stale, age = _staleness(record) if record else (True, None)
    recorded_error = str(record.get("last_error") or "")
    claims_owner = (
        record.get("authority_state") == "active_owner"
        or record.get("acquisition_state") == "held"
    )
    owner_pid = record.get("owner_pid")
    owner_ticks = record.get("owner_pid_start_ticks")
    owner_identity_live = (
        isinstance(owner_pid, int)
        and not isinstance(owner_pid, bool)
        and (owner_ticks is None or isinstance(owner_ticks, int))
        and lock_is_held(Path(key) / LOCK_REL_PATH)
        and process_launcher._pid_matches(owner_pid, owner_ticks)
    )
    durable_authority_live = not claims_owner or owner_identity_live
    durable = {
        "durable_status_present": bool(record),
        "durable_scan_stale": stale,
        "durable_scan_age_seconds": round(age, 1) if age is not None else None,
        "durable_authority_live": durable_authority_live,
        "durable_last_scan": record,
        # NF-2026-01124: an owner from an older installed generation keeps
        # running old code; naming both generations makes that visible.
        "owner_runtime_generation": record.get("runtime_generation"),
        "own_runtime_generation": runtime_generation.own_generation(
            getattr(service, "_runtime_path", None)
        ),
    }
    if service is None:
        healthy = (
            bool(record)
            and not stale
            and durable_authority_live
            and not recorded_error
        )
        return {
            "ok": healthy,
            "running": False,
            "repo": key,
            "last_scan": record,
            "last_error": (
                ""
                if healthy
                else (
                    recorded_error
                    or (
                        "reconciler_recorded_owner_not_live"
                        if record and not stale and claims_owner
                        else "reconciler_unregistered_and_no_recent_scan"
                    )
                )
            ),
            "startup_error": str(record.get("startup_error") or ""),
            **durable,
        }
    health = service.health()
    # A registered service whose durable scan is stale while the service itself has
    # run past the window is not ok: its thread can be alive while a scan hangs.
    # A service with no recorded start time is treated as long-running (fail closed).
    started = getattr(service, "_started_epoch", None)
    running_for = time.time() - started if isinstance(started, (int, float)) else None
    if record and stale and (running_for is None or running_for > _stale_budget_seconds(record)):
        health["ok"] = False
        health["last_error"] = health["last_error"] or "reconciler_durable_scan_stale"
    return {**health, **durable}


def _install_stop_handler(
    stop_flag: dict[str, bool], wake_event: threading.Event | None = None
) -> dict[int, Any]:
    def _stop(_signum: int, _frame: Any) -> None:
        stop_flag["stop"] = True
        if wake_event is not None:
            wake_event.set()

    previous = {
        signal.SIGTERM: signal.getsignal(signal.SIGTERM),
        signal.SIGINT: signal.getsignal(signal.SIGINT),
    }
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    return previous


def run_daemon(
    *,
    repo: Path | None = None,
    scan_interval_seconds: float | None = None,
    max_iterations: int | None = None,
    on_scan: Any = None,
) -> int:
    """Continuous bounded reconciliation loop with passive lock failover.

    Builds exactly ONE ``ProcessManager`` for the whole daemon lifetime (not
    one per iteration). A contended daemon remains alive in standby and retries
    the non-blocking repository authority until the owner releases it or this
    process receives a stop signal.
    """
    interval = scan_interval_seconds if scan_interval_seconds is not None else _scan_interval_seconds()
    interval = max(MIN_SCAN_INTERVAL_SECONDS, min(interval, MAX_SCAN_INTERVAL_SECONDS))
    stop_flag = {"stop": False}

    root = Path(repo).resolve() if repo is not None else core.repo_root()
    service = ReconcilerService(root, scan_interval_seconds=interval)
    previous_handlers = _install_stop_handler(stop_flag, service._stop_event)
    emit = on_scan or (
        lambda result: print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
    )
    lock_path = root / LOCK_REL_PATH
    # Held-lock standby retries grow to AUTHORITY_STANDBY_MAX_SECONDS, as in _loop.
    standby_seconds = AUTHORITY_RETRY_SECONDS
    try:
        while not service._stop_event.is_set():
            with service._state_lock:
                service._authority_state = "acquiring"
                service._acquisition_attempts += 1
            try:
                with single_instance_lock(lock_path) as identity:
                    with service._state_lock:
                        service._authority_state = "active_owner"
                        service._authority_identity = dict(identity)
                        service._last_acquisition_error = ""
                    service._run_as_owner(
                        max_iterations=max_iterations,
                        on_scan=emit,
                        stop_requested=lambda: stop_flag["stop"],
                    )
                    return 0
            except ReconcilerLockHeld as exc:
                with service._state_lock:
                    service._authority_state = "standby"
                    service._authority_identity = {}
                    service._last_acquisition_error = str(exc)
                with service._state_lock:
                    service._acquisition_backoff_seconds = standby_seconds
                service._stop_event.wait(standby_seconds)
                standby_seconds = min(
                    standby_seconds * AUTHORITY_BACKOFF_FACTOR, AUTHORITY_STANDBY_MAX_SECONDS
                )
            except ReconcilerLockUnsafe as exc:
                error = str(exc)
                with service._state_lock:
                    service._authority_state = "acquisition_failed"
                    service._authority_identity = {}
                    service._last_acquisition_error = error
                write_status(root, {
                    "authority_state": "acquisition_failed",
                    "acquisition_state": "failed",
                    "acquisition_error": error,
                    "owner_pid": None,
                    "owner_pid_start_ticks": None,
                    "scan_in_progress": False,
                    "scan_started_epoch": None,
                    "scan_finished_epoch": None,
                    "scan_interval_seconds": interval,
                    "last_error": error,
                })
                return 4
        return 0
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aiworkhub-reconciler",
        description=(
            "Idempotent durable reconciler for AIWorkHub MCP isolated "
            "workers -- token-free, filesystem/process/SQLite lifecycle "
            "checks only; never calls Claude, Codex, DeepSeek, or any chat "
            "endpoint."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_once = sub.add_parser("run-once", help="Run exactly one bounded reconciliation scan")
    run_once.add_argument("--repo", default=None)

    daemon = sub.add_parser("daemon", help="Run continuous bounded reconciliation scans")
    daemon.add_argument("--repo", default=None)
    daemon.add_argument("--scan-interval-seconds", type=float, default=None)
    daemon.add_argument("--max-iterations", type=int, default=None)

    status = sub.add_parser("status", help="Report single-instance lock presence (read-only)")
    status.add_argument("--repo", default=None)

    args = parser.parse_args(argv)
    repo = Path(args.repo).expanduser().resolve() if args.repo else core.repo_root()
    lock_path = repo / LOCK_REL_PATH

    if args.command == "status":
        lock_present = lock_path.is_file()
        lock_held = lock_is_held(lock_path) if lock_present else False
        record = read_status(repo) if lock_held else {}
        print(json.dumps({
            "ok": True,
            "lock_path": str(lock_path),
            "lock_present": lock_present,
            "lock_held": lock_held,
            "owner_pid": record.get("owner_pid"),
            "owner_pid_start_ticks": record.get("owner_pid_start_ticks"),
        }, sort_keys=True))
        return 0

    try:
        if args.command == "run-once":
            with single_instance_lock(lock_path):
                result = run_scan(repo=repo)
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
                return 0
        return run_daemon(
            repo=repo,
            scan_interval_seconds=args.scan_interval_seconds,
            max_iterations=args.max_iterations,
        )
    except ReconcilerLockHeld as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
