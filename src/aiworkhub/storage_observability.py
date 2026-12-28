"""Non-blocking disk usage telemetry for the AIWorkHub dashboard.

Directory sizing can take minutes when hundreds of retained worker worktrees
exist.  Dashboard refreshes must therefore never perform that walk inline.
This module returns filesystem capacity immediately and refreshes managed-data
sizes in one daemon thread per repository, with a short cache lifetime.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import (
    platform_io,
    repo_policy,
    storage_retention,
    task_retention,
    task_store,
    terminal_log_retention,
    worktree_storage,
)

SCAN_TTL_SECONDS = 300.0
PERSISTED_CACHE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
PERSISTED_CACHE_MAX_BYTES = 8 * 1024 * 1024
PERSISTED_CACHE_SCHEMA = "aiworkhub.storage-observability-cache.v1"
PERSISTED_CACHE_RELATIVE_PATH = Path(
    ".aiworkhub/runtime/cache/storage-observability-v1.json"
)
# Cross-process single-flight for _measure (NF-2026-02060): one MCP server
# process per repository walks the store; the others adopt its persisted result.
MEASURE_LOCK_RELATIVE_PATH = Path(
    ".aiworkhub/runtime/cache/storage-observability-v1.lock"
)
MEASURE_LOCK_STALE_SECONDS = 15 * 60.0
MEASURE_LOCK_MAX_BYTES = 4096
MEASURE_LOCK_ATTEMPTS = 3
MEASURE_RETRY_SECONDS = 15.0
# NF-2026-03131 adaptive age: a measurement that took D seconds is due again
# at max(SCAN_TTL_SECONDS, SCAN_AGE_DURATION_FACTOR x D), capped (see _stale_after).
SCAN_AGE_DURATION_FACTOR = 20.0
SCAN_MAX_AGE_SECONDS = 3600.0
# NF-2026-03131: the fenced reader's measure child (see _MeasureChild).
MEASURE_CHILD_RUNTIME_PARTS: tuple[str, ...] = ("storage_measure",)
MEASURE_CHILD_STATUSES = frozenset({"ready", "busy", "error"})
MEASURE_CHILD_STATUS_MAX_BYTES = 1024
MEASURE_CHILD_REMOVE_WAIT_SECONDS = 0.5
MAX_ERROR_CHARS = 160
PERSISTED_PAYLOAD_KEYS = frozenset({
    "scan_status", "scanned_at", "repo_data_bytes", "repo_data_files",
    "worker_tree_bytes", "worker_tree_count", "safe_reclaimable_bytes",
    "quarantine_bytes", "managed_total_bytes", "components",
    "review_workspace_quarantine_bytes", "review_workspace_quarantine_entries",
    "retention_preview", "quarantine_batches", "terminal_log_retention",
    "terminal_log_quarantine_batches", "task_retention",
    "task_retention_batches", "storage_bounds", "errors",
})

_lock = threading.Lock()
_cache: dict[str, dict[str, Any]] = {}
_running: set[str] = set()
_loaded: set[str] = set()
_invalidated: set[str] = set()
# Monotonic instant before which a refresh that lost the measure lock may not retry.
_deferred_until: dict[str, float] = {}


def _repo_binding(repo_root: Path) -> str:
    return hashlib.sha256(os.fsencode(str(repo_root))).hexdigest()


def _compact_terminal_log_retention(value: Any) -> dict[str, Any]:
    """Keep dashboard aggregates, never transport per-request retention rows."""
    if not isinstance(value, dict):
        return {}
    return {
        key: item
        for key, item in value.items()
        if key not in {"candidates", "protected"}
    }


def _load_persisted(repo_root: Path) -> dict[str, Any]:
    """Load a bounded, repository-bound last-known-good measurement.

    The cache is advisory telemetry, never authority.  Any malformed, oversized,
    symlinked, foreign-repository, or expired file is ignored fail-closed.
    """
    path = repo_root / PERSISTED_CACHE_RELATIVE_PATH
    try:
        if path.is_symlink():
            return {}
        stat = path.stat()
        if stat.st_size <= 0 or stat.st_size > PERSISTED_CACHE_MAX_BYTES:
            return {}
        raw = path.read_bytes()
        envelope = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return {}
    if not isinstance(envelope, dict):
        return {}
    if envelope.get("schema_id") != PERSISTED_CACHE_SCHEMA:
        return {}
    if envelope.get("repo_binding") != _repo_binding(repo_root):
        return {}
    completed_at = envelope.get("completed_at_epoch")
    payload = envelope.get("payload")
    if not isinstance(completed_at, (int, float)) or isinstance(completed_at, bool):
        return {}
    completed_at = float(completed_at)
    if not math.isfinite(completed_at):
        return {}
    age = max(0.0, time.time() - completed_at)
    if age > PERSISTED_CACHE_MAX_AGE_SECONDS or not isinstance(payload, dict):
        return {}
    if payload.get("scan_status") != "ready" or not isinstance(payload.get("errors"), list):
        return {}
    # Persisted telemetry can never override current disk capacity, readonly,
    # schema, or other response authority fields.
    loaded = {key: value for key, value in payload.items() if key in PERSISTED_PAYLOAD_KEYS}
    loaded["terminal_log_retention"] = _compact_terminal_log_retention(
        loaded.get("terminal_log_retention")
    )
    loaded["_completed_monotonic"] = time.monotonic() - age
    duration = _valid_duration(envelope.get("measure_seconds"))
    if duration is not None:
        # A file written before NF-2026-03131 has none and ages as before.
        loaded["_measure_seconds"] = duration
    return loaded


def _valid_duration(value: Any) -> float | None:
    """A measurement duration in seconds, or None when absent or malformed."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    duration = float(value)
    return duration if math.isfinite(duration) and duration >= 0.0 else None


def _stale_after(entry: Mapping[str, Any]) -> float:
    """Age at which a cached or persisted measurement is due again (NF-2026-03131).

    A measurement that took D seconds is reused until max(SCAN_TTL_SECONDS,
    SCAN_AGE_DURATION_FACTOR x D), never past SCAN_MAX_AGE_SECONDS; one without
    a duration (an error, an older file) keeps SCAN_TTL_SECONDS. Invalidation
    forces a new measurement whatever the age.
    """
    duration = _valid_duration(entry.get("_measure_seconds"))
    if duration is None:
        return SCAN_TTL_SECONDS
    return min(SCAN_MAX_AGE_SECONDS, max(SCAN_TTL_SECONDS, SCAN_AGE_DURATION_FACTOR * duration))


def _is_fresh(entry: Mapping[str, Any]) -> bool:
    completed = float(entry.get("_completed_monotonic") or 0.0)
    return bool(completed) and time.monotonic() - completed < _stale_after(entry)


def _fresh_persisted(repo_root: Path) -> dict[str, Any]:
    """The persisted measurement when it is younger than its age, else empty."""
    adopted = _load_persisted(repo_root)
    return adopted if adopted and _is_fresh(adopted) else {}


def _persist(repo_root: Path, measured: dict[str, Any]) -> None:
    """Atomically persist a successful scan without exposing a partial cache."""
    if _canonical_cache_dir(repo_root) is None:
        return
    path = repo_root / PERSISTED_CACHE_RELATIVE_PATH
    parent = path.parent
    temp: Path | None = None
    try:
        payload = {
            key: value for key, value in measured.items() if not key.startswith("_")
        }
        envelope = {
            "schema_id": PERSISTED_CACHE_SCHEMA,
            "repo_binding": _repo_binding(repo_root),
            "completed_at_epoch": time.time(),
            "payload": payload,
        }
        duration = _valid_duration(measured.get("_measure_seconds"))
        if duration is not None:
            # Outside the payload: it sets the adaptive age, it is never shown.
            envelope["measure_seconds"] = duration
        encoded = json.dumps(
            envelope, ensure_ascii=True, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        if len(encoded) > PERSISTED_CACHE_MAX_BYTES:
            return
        parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
        temp = Path(name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        platform_io.atomic_replace(temp, path)
        os.chmod(path, 0o600)
        temp = None
    except (OSError, TypeError, ValueError, OverflowError):
        return
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def _canonical_cache_dir(repo_root: Path) -> Path | None:
    """Return the in-repo runtime cache directory, or None when none may be written.

    Uninitialised paths used by diagnostics/tests must remain observationally
    read-only.  Canonical repositories always have this manifest.
    """
    hub = repo_root / ".aiworkhub"
    runtime = hub / "runtime"
    cache_dir = runtime / "cache"
    if hub.is_symlink() or runtime.is_symlink() or cache_dir.is_symlink():
        return None
    if not (hub / "project.json").is_file():
        return None
    return cache_dir


def _lock_holder(path: Path) -> tuple[bytes, int | None, float] | None:
    """Return ``(raw, pid, age_seconds)`` of a measure lock, None when unreadable.

    A torn or malformed lock (a holder that died between create and write) has
    no pid and is aged from its mtime, so it is still taken over once stale.
    """
    try:
        with path.open("rb") as handle:
            raw = handle.read(MEASURE_LOCK_MAX_BYTES + 1)
            acquired_at = float(os.fstat(handle.fileno()).st_mtime)
    except OSError:
        return None
    pid: int | None = None
    record: Any = None
    if len(raw) <= MEASURE_LOCK_MAX_BYTES:
        try:
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            record = None
    if isinstance(record, dict):
        holder_pid = record.get("pid")
        if isinstance(holder_pid, int) and not isinstance(holder_pid, bool) and holder_pid > 0:
            pid = holder_pid
        stamp = record.get("acquired_at_epoch")
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
            try:
                stamp_value = float(stamp)
            except (OverflowError, ValueError, TypeError):
                stamp_value = math.nan  # unrepresentable stamp: keep the mtime age
            if math.isfinite(stamp_value):
                acquired_at = stamp_value
    return raw, pid, time.time() - acquired_at


def _lock_is_stale(pid: int | None, age: float) -> bool:
    if pid == os.getpid():
        # Only one refresh per repository runs in this process (``_running``),
        # so a lock naming this pid is a leftover of an earlier failed release.
        return True
    if age < 0 or age > MEASURE_LOCK_STALE_SECONDS:
        # A future stamp is untrustworthy, and a measure outliving the bound is
        # itself the defect (e.g. a live holder whose release unlink failed).
        return True
    return pid is not None and not platform_io.process_is_alive(pid)


def _acquire_measure_lock(repo_root: Path) -> tuple[bool, bytes | None]:
    """Single-flight the managed-size walk across every process bound to the repo.

    Returns ``(may_measure, token)``; ``token`` is the exact lock content this
    process wrote and must be passed to :func:`_release_measure_lock`.  A
    repository without a canonical cache directory shares nothing across
    processes and may not be written, so it measures unlocked as before.
    """
    cache_dir = _canonical_cache_dir(repo_root)
    if cache_dir is None:
        return True, None
    path = repo_root / MEASURE_LOCK_RELATIVE_PATH
    token = json.dumps(
        {
            "pid": os.getpid(),
            "acquired_at_epoch": time.time(),
            "nonce": os.urandom(8).hex(),
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return True, None
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    for _attempt in range(MEASURE_LOCK_ATTEMPTS):
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            holder = _lock_holder(path)
            if holder is None:
                continue  # released between our create and our read
            raw, pid, age = holder
            if not _lock_is_stale(pid, age):
                return False, None
            # Narrow the takeover race: only remove the exact stale bytes judged.
            current = _lock_holder(path)
            if current is None or current[0] != raw:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return False, None
            continue
        except OSError:
            # The lock cannot be created at all (read-only or denied cache
            # directory): measuring unlocked keeps telemetry live, as before.
            return True, None
        try:
            written = os.write(fd, token)
        except OSError:
            written = -1
        finally:
            os.close(fd)
        if written != len(token):
            try:
                path.unlink()
            except OSError:
                pass
            return True, None
        return True, token
    return False, None


def _release_measure_lock(repo_root: Path, token: bytes | None) -> None:
    """Remove this process's measure lock; never another owner's takeover."""
    if token is None:
        return
    path = repo_root / MEASURE_LOCK_RELATIVE_PATH
    holder = _lock_holder(path)
    if holder is None or holder[0] != token:
        return
    for attempt in range(MEASURE_LOCK_ATTEMPTS):
        try:
            path.unlink()
            return
        except PermissionError:
            # Windows: a peer briefly holds the file open in _lock_holder.
            if attempt + 1 < MEASURE_LOCK_ATTEMPTS:
                time.sleep(0.05)
        except OSError:
            return


def _tree_size(path: Path, *, exclude: tuple[Path, ...] = ()) -> tuple[int, int]:
    """Return apparent bytes and file count without following symlinks.

    Exact excluded directories are pruned before descent.  The managed
    worktree root lives below ``.aiworkhub/runtime`` and is inventoried by the
    retention scanner, so pruning it here prevents both a second multi-GB walk
    and double-counting its bytes as repository data and worker data.
    """
    total = 0
    files = 0
    if not path.is_dir():
        return total, files
    excluded = {
        os.path.normcase(os.path.abspath(str(item)))
        for item in exclude
    }
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if os.path.normcase(os.path.abspath(entry.path)) in excluded:
                                continue
                            stack.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                            files += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total, files


def _review_workspace_quarantine_size(repo_root: Path) -> tuple[Path, int, int, int]:
    """``(root, bytes, files, top-level entries)`` of the review-workspace quarantine."""
    from . import process_launcher_ext5  # local import: cycle-safe

    root = process_launcher_ext5.repo_quarantine_root(repo_root)
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        return root, 0, 0, 0
    try:
        entries = sum(1 for _entry in root.iterdir())
    except OSError:
        entries = 0
    size, files = _tree_size(root)
    return root, size, files, entries


def _storage_bounds(
    *,
    pinned_predecessor_bytes: int,
    worktree_current_bytes: int,
    terminal_unclaimed_count: int,
    terminal_unclaimed_bytes: int,
    terminal_empty_eligible_count: int,
) -> dict[str, Any]:
    """The report every accumulating store must answer: what bounds it, what
    happens when the bound is reached, and what an operator does when the
    automatic path cannot act. A store that cannot answer all three is
    unbounded -- and unbounded is what put 31 GB on this disk.
    """
    return {
        "worktrees": {
            "bounds": "retention age (terminal_runs_days) and the worktree_max_bytes cap",
            "at_bound": (
                "aged, unprotected, provably-owned worktrees enter reversible "
                "quarantine; over the cap, the oldest superseded ones are forced first"
            ),
            "operator_action": (
                "storage_retention.recover_stranded_worktrees() -- exposed as the "
                "aiworkhub_storage_recover_stranded_worktrees MCP tool -- re-registers "
                "or reclaims stranded worktrees the automatic path cannot attribute"
            ),
            # In-flight rework lineage (NF-2026-00286 owns the 989 half-archived
            # rows) is pinned and never evicted; once those pins release the pinned
            # bytes become reclaimable, so the worktree footprint falls to this.
            "pinned_predecessor_bytes": int(pinned_predecessor_bytes),
            "projected_bytes_after_pins_release": max(
                0, int(worktree_current_bytes) - int(pinned_predecessor_bytes)
            ),
        },
        "terminal_log_quarantine": {
            "bounds": "7-day undo window per batch, then purge",
            "at_bound": (
                "an expired batch is purged by enforce; an empty batch is surfaced "
                "purge_eligible for the operator; a record-empty batch still holding "
                "bytes is flagged unclaimed and keeps its window"
            ),
            "operator_action": (
                "terminal_log_retention.purge_empty_batches() collects the empty "
                "batches; terminal_log_retention.reconcile_unclaimed() adopts "
                "directories no record claims into a bounded batch"
            ),
            "unclaimed_batch_count": int(terminal_unclaimed_count),
            "unclaimed_bytes": int(terminal_unclaimed_bytes),
            "empty_purge_eligible_count": int(terminal_empty_eligible_count),
        },
        "process_logs": {
            "bounds": (
                f"{terminal_log_retention.MAX_PROCESS_LOG_FILE_BYTES} bytes per worker "
                "log file, plus age-based quarantine of the per-request set"
            ),
            "at_bound": (
                "a terminal run's oversized log is tail-capped (head released, "
                "diagnostic tail kept); a live run is never touched"
            ),
            "operator_action": (
                "terminal_log_retention.enforce_process_log_bounds() runs the bound "
                "on demand; a still-live oversized log clears once its run ends"
            ),
        },
        "attempt_artifacts": {
            "bounds": "retention age (logs_days) once the owning run is terminal",
            "at_bound": "the aged bundle is moved into a reversible quarantine batch",
            "operator_action": (
                "terminal_log_retention.enforce_process_log_bounds(); a bundle whose "
                "run is not terminal is protected until the run ends"
            ),
        },
        "runtime_generations": {
            # globalStorage-scoped (outside this repository's .aiworkhub), so it is
            # bounded by the VS Code extension's operator-invoked action, not here.
            "bounds": "current + latest three generations kept; older ones are obsolete",
            "at_bound": "obsolete lease-free generations become quarantine-eligible",
            "operator_action": (
                "the dashboard 'Quarantine Runtimes' action (runRuntimeCleanup) moves "
                "them into 7-day quarantine; it is operator-invoked because a live "
                "window lease can still pin a generation and consent proves it is free"
            ),
        },
    }


def _measure_components(
    repo_root: Path,
    worktree_base: Path,
    *,
    measured: dict[Path, tuple[int, int]] | None = None,
) -> tuple[int, int, list[dict[str, Any]]]:
    """Per-``.aiworkhub`` child bytes/files.

    ``measured`` maps a subtree already walked by the caller to its
    ``(bytes, files)``: it is pruned from this walk and its figures are added
    back to the component containing it, so the totals are unchanged and the
    subtree is walked exactly once.
    """
    repo_bytes = 0
    repo_files = 0
    components: list[dict[str, Any]] = []
    hub = repo_root / ".aiworkhub"
    if not hub.is_dir():
        return repo_bytes, repo_files, components
    measured = dict(measured or {})
    exclude = (worktree_base, *measured)
    for entry in sorted(hub.iterdir(), key=lambda item: item.name):
        if entry.is_symlink():
            continue
        if entry.is_dir():
            size, files = _tree_size(entry, exclude=exclude)
            prefix = os.path.normcase(os.path.abspath(entry)) + os.sep
            for path, (extra_bytes, extra_files) in measured.items():
                if os.path.normcase(os.path.abspath(path)).startswith(prefix):
                    size += extra_bytes
                    files += extra_files
        elif entry.is_file():
            try:
                size, files = entry.stat().st_size, 1
            except OSError:
                continue
        else:
            continue
        repo_bytes += size
        repo_files += files
        components.append({"id": entry.name, "bytes": size, "files": files})
    return repo_bytes, repo_files, components


# How many of the largest trees the status measures by composition; each is
# one bounded walk (``storage_retention._BASE_PIN_SCAN_MAX_ENTRIES`` per part).
TREE_COMPOSITION_LIMIT = 3


def _orphan_and_composition(
    repo_root: Path,
    worktrees: dict[str, Any],
    cleanup: dict[str, Any],
    *,
    lineage: tuple[Any, ...] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The orphan-tree report and the largest trees' composition (NF-2026-02727).

    Tree totals come from the footprint scan already taken, so no tree is
    walked twice for its size. ``reclaimable_unplanned_bytes`` excludes trees
    the reclaim plan already counts as removable-safe, so adding it to the
    safe total never counts a tree twice. ``lineage`` is the card-lineage scan
    :func:`_measure` already took (NF-2026-03131); None reads it afresh.
    """
    rows = [wt for wt in worktrees.get("worktrees") or [] if isinstance(wt, dict)]
    sizes = {
        str(wt.get("id") or ""): int(wt.get("size_bytes") or 0)
        for wt in rows
        if wt.get("size_bytes") is not None
    }
    planned = {
        str(wt.get("id") or "")
        for wt in cleanup.get("would_remove") or []
        if wt.get("class") == worktree_storage.CLASS_REMOVABLE_SAFE
    }
    report = storage_retention._orphan_tree_report_or_error(
        repo_root, None, sizes=sizes, planned_ids=planned, lineage=lineage
    )
    largest = sorted(
        rows, key=lambda wt: (-int(wt.get("size_bytes") or 0), str(wt.get("id") or ""))
    )[:TREE_COMPOSITION_LIMIT]
    measured = [
        {
            "id": str(wt.get("id") or ""),
            "size_bytes": int(wt.get("size_bytes") or 0),
            **storage_retention.tree_composition(Path(str(wt.get("path") or ""))),
        }
        for wt in largest
        if wt.get("path")
    ]
    return report, {
        "explanation": storage_retention.TREE_COMPOSITION_EXPLANATION,
        "largest": measured,
    }


def _measure(repo_root: Path) -> dict[str, Any]:
    worktree_base = storage_retention.configured_worktree_root(repo_root).resolve()
    # These walks share one physical filesystem. A bounded thread pool was
    # measured on the live 19.9 GB store and regressed 4.63 s -> 5.89 s from
    # metadata-queue/GIL contention, so this path is deliberately sequential.
    # NF-2026-02726: the review-workspace quarantine is walked once, here, and
    # handed to the component walk so it is neither re-walked nor double-counted.
    (
        review_quarantine_root,
        review_quarantine_bytes,
        review_quarantine_files,
        review_quarantine_entries,
    ) = _review_workspace_quarantine_size(repo_root)
    repo_bytes, repo_files, components = _measure_components(
        repo_root,
        worktree_base,
        measured={review_quarantine_root: (review_quarantine_bytes, review_quarantine_files)},
    )
    footprint = storage_retention.repo_storage_footprint(repo_root)
    registrations = worktree_storage.scan_worktree_registrations(repo_root)
    try:
        quarantine = storage_retention.list_batches(repo_root)
        quarantine_batches = quarantine.get("batches") or []
    except storage_retention.StorageRetentionError:
        quarantine_batches = []
    try:
        terminal_logs = terminal_log_retention.preview(repo_root, include_candidates=False)
        terminal_logs = _compact_terminal_log_retention(terminal_logs)
        terminal_log_batches = terminal_log_retention.list_batches(repo_root).get("batches") or []
    except terminal_log_retention.TerminalLogRetentionError as exc:
        terminal_logs = {
            "ok": False,
            "error": str(exc)[:160],
            "current_bytes": 0,
            "candidate_count": 0,
            "candidate_bytes": 0,
            "protected_count": 0,
            "projected_bytes": 0,
        }
        terminal_log_batches = []
    try:
        archived_tasks = task_retention.preview(repo_root)
        task_retention_batches = task_retention.list_batches(repo_root).get("batches") or []
    except (task_retention.TaskRetentionError, task_store.TaskStoreError) as exc:
        archived_tasks = {
            "ok": False,
            "error": str(exc)[:160],
            "candidate_count": 0,
            "candidate_total": 0,
            "archived_total": 0,
            "protected_callback_count": 0,
        }
        task_retention_batches = []

    worktrees = footprint["scan"]
    observed_total_bytes = int(footprint["observed_total_bytes"])
    summary = worktrees.get("summary") or {}
    worker_bytes = int(summary.get("total_bytes") or 0)
    try:
        policy = repo_policy.load_policy(repo_root)
        min_age_days = int(policy["retention"]["terminal_runs_days"])
        worktree_max_bytes = int(policy["retention"]["worktree_max_bytes"])
    except (KeyError, TypeError, ValueError, repo_policy.RepoPolicyError):
        min_age_days = int(repo_policy.DEFAULT_POLICY["retention"]["terminal_runs_days"])
        worktree_max_bytes = int(repo_policy.DEFAULT_POLICY["retention"]["worktree_max_bytes"])
    # NF-2026-03131: the card-lineage scan (~26 s of SQL on the live store)
    # runs once here and feeds both read-only consumers below; neither deletes.
    lineage = storage_retention._protected_attempt_ids(Path(repo_root).resolve())
    if isinstance(worktrees.get("worktrees"), list) and worktrees.get("base"):
        cleanup = storage_retention.plan_worktree_reclaim(
            repo_root,
            worktrees,
            min_age_days=min_age_days,
            max_bytes=worktree_max_bytes,
            current_bytes=observed_total_bytes,
            lineage=lineage,
        )
        # "Safe" is the clean-and-fully-pushed planned removals plus (below,
        # NF-2026-02727) the orphan trees the janitor reclaims whole; the newer,
        # broader lineage-verified reclaim total (which may include dirty/
        # unpushed superseded attempts) is reported separately as eligible_bytes.
        safe_reclaim_bytes = sum(
            int(wt.get("size_bytes") or 0)
            for wt in cleanup.get("would_remove") or []
            if wt.get("class") == worktree_storage.CLASS_REMOVABLE_SAFE
        )
    else:
        cleanup = {
            "would_remove": [],
            "would_keep": [],
            "reclaim_bytes": int(summary.get("removable_safe_bytes") or 0),
        }
        safe_reclaim_bytes = int(summary.get("removable_safe_bytes") or 0)
    quarantine_bytes = sum(int(item.get("bytes") or 0) for item in quarantine_batches)
    pinned_predecessor_bytes = int(cleanup.get("pinned_predecessor_bytes") or 0)
    orphan_trees, tree_composition = _orphan_and_composition(
        repo_root, worktrees, cleanup, lineage=lineage
    )
    # NF-2026-02727: orphan trees the janitor's orphan_trees step reclaims are
    # reclaimable bytes too, so "safe reclaimable 0 B" can no longer hide them.
    safe_reclaim_bytes += int(orphan_trees.get("reclaimable_unplanned_bytes") or 0)
    return {
        "scan_status": "ready",
        "scanned_at": datetime.now(timezone.utc).isoformat(),
        "repo_data_bytes": repo_bytes,
        "repo_data_files": repo_files,
        "worker_tree_bytes": worker_bytes,
        "worker_tree_count": int(summary.get("count") or 0),
        "safe_reclaimable_bytes": safe_reclaim_bytes,
        "quarantine_bytes": quarantine_bytes,
        # NF-2026-02726: integrity-failed review workspaces under
        # process_logs/review_workspace_quarantine.  Already inside
        # repo_data_bytes (the .aiworkhub/runtime walk), so it is reported on
        # its own and never added to managed_total_bytes a second time.
        "review_workspace_quarantine_bytes": review_quarantine_bytes,
        "review_workspace_quarantine_entries": review_quarantine_entries,
        # The worktree base is physically nested under ``.aiworkhub/runtime``.
        # ``repo_bytes`` deliberately prunes it, then the global worktree total
        # is added exactly once.  ``worker_tree_bytes`` remains repository-scoped
        # for ownership reporting, while managed bytes truthfully cover the full
        # on-disk tree (including unattributed/foreign retained worktrees).
        "managed_total_bytes": (
            repo_bytes
            + int(footprint.get("global_worktree_bytes") or worker_bytes)
            + quarantine_bytes
        ),
        "components": components,
        "retention_preview": {
            "policy_days": min_age_days,
            "max_bytes": worktree_max_bytes,
            "current_bytes": observed_total_bytes,
            "current_bytes_definition": "observed_total_bytes",
            "projected_bytes": max(0, observed_total_bytes - int(cleanup.get("reclaim_bytes") or 0)),
            "over_limit_bytes": max(0, observed_total_bytes - worktree_max_bytes),
            "eligible_count": len(cleanup.get("would_remove") or []),
            "protected_count": len(cleanup.get("would_keep") or []),
            "eligible_bytes": int(cleanup.get("reclaim_bytes") or 0),
            # Why bytes are kept (NF-2026-02725): per protection reason and the
            # largest kept trees, so "safe reclaimable 0 B" names its cause.
            **storage_retention.summarize_kept_bytes(cleanup),
            "dry_run": True,
            "repository_scoped": True,
            "orphaned_excluded": True,
            "registrations": registrations,
            "footprint": {
                key: value for key, value in footprint.items() if key not in ("base", "scan")
            },
            # Surface a material unattributed/foreign footprint prominently so the
            # dashboard cannot read as clean while gigabytes sit stranded outside
            # every reclamation path (see storage_retention.recover_stranded_worktrees).
            "unattributed_alert": storage_retention._unattributed_alert(footprint),
            # NF-2026-02727: orphan trees (record gone) and delta-carried blocked
            # candidates, counted with their bytes and per-reason keeps.
            "orphan_trees": orphan_trees,
            # Why a reviewer tree is ~2x a worker tree, measured on the largest.
            "tree_composition": tree_composition,
        },
        "quarantine_batches": quarantine_batches,
        "terminal_log_retention": terminal_logs,
        "terminal_log_quarantine_batches": terminal_log_batches,
        "task_retention": archived_tasks,
        "task_retention_batches": task_retention_batches,
        # Every accumulating store's bound, what happens at the bound, and the
        # operator action when the automatic path cannot act (see _storage_bounds).
        "storage_bounds": _storage_bounds(
            pinned_predecessor_bytes=pinned_predecessor_bytes,
            worktree_current_bytes=worker_bytes,
            terminal_unclaimed_count=sum(
                1 for item in terminal_log_batches if item.get("unclaimed")
            ),
            terminal_unclaimed_bytes=sum(
                int(item.get("on_disk_bytes") or 0)
                for item in terminal_log_batches
                if item.get("unclaimed")
            ),
            # Count exactly what ``purge_empty_batches`` -- the trigger named
            # beside this figure -- will actually reap: batches empty in BOTH
            # record and on disk (``reapable_empty``). Summing ``purge_eligible``
            # instead would also count expired-but-still-full batches that the
            # named collector never takes, promising an operator more than it
            # drains -- the false-clean shape this release has been removing.
            terminal_empty_eligible_count=sum(
                1 for item in terminal_log_batches if item.get("reapable_empty")
            ),
        ),
        "errors": [],
    }


def _publish(key: str, measured: dict[str, Any]) -> None:
    with _lock:
        _cache[key] = measured
        _running.discard(key)
        _invalidated.discard(key)
        _deferred_until.pop(key, None)


def _refresh(key: str, repo_root: Path) -> _MeasureChild | None:
    """Refresh one repository's telemetry, measuring at most once per age per repo.

    Every MCP server process bound to the repository shares the persisted cache
    and an in-repo measure lock, so the full walk in :func:`_measure` runs once
    per :func:`_stale_after` age for the repository rather than once per process.
    An invalidation (a local retention write) never adopts an older persisted
    result: it must measure, or retry after the current holder finishes.

    Inside the fenced dashboard reader (NF-2026-03131) the walk runs in a child
    process instead: the returned :class:`_MeasureChild` is polled between
    replies, and the key stays in ``_running`` until it ends.
    """
    with _lock:
        forced = key in _invalidated
    if repo_policy._reader_fence_active() and _canonical_cache_dir(repo_root) is not None:
        runtime_dir = repo_policy._reader_probe_dir(MEASURE_CHILD_RUNTIME_PARTS)
        if runtime_dir is not None:
            return _start_measure_child(key, repo_root, runtime_dir, forced=forced)
    try:
        try:
            may_measure, token = _acquire_measure_lock(repo_root)
        except Exception as exc:  # noqa: BLE001 -- telemetry must never break the dashboard
            failed = _scan_error(exc)
            failed["_completed_monotonic"] = time.monotonic()
            _publish(key, failed)
            return None
        try:
            if not forced:
                adopted = _fresh_persisted(repo_root)
                if adopted:
                    _publish(key, adopted)
                    return None
            if not may_measure:
                # Another live process is measuring: keep serving the in-process
                # snapshot and retry (adopting its persisted result) after a backoff.
                with _lock:
                    _running.discard(key)
                    _deferred_until[key] = time.monotonic() + MEASURE_RETRY_SECONDS
                return None
            started = time.monotonic()
            try:
                measured = _measure(repo_root)
            except Exception as exc:  # noqa: BLE001 -- telemetry must never break the dashboard
                measured = _scan_error(exc)
            measured["_completed_monotonic"] = time.monotonic()
            if measured.get("scan_status") == "ready":
                measured["_measure_seconds"] = measured["_completed_monotonic"] - started
                _persist(repo_root, measured)
            _publish(key, measured)
        finally:
            _release_measure_lock(repo_root, token)
    finally:
        # No exception path may strand the key and block every later refresh.
        with _lock:
            _running.discard(key)
    return None


def _scan_failure(reason: str) -> dict[str, Any]:
    """The error entry every failed refresh publishes, naming ``reason``."""
    return {
        "scan_status": "error",
        "scanned_at": datetime.now(timezone.utc).isoformat(),
        "errors": [f"storage_scan_failed:{reason}"],
    }


def _scan_error(exc: BaseException) -> dict[str, Any]:
    return _scan_failure(type(exc).__name__)


def snapshot(repo_root: Path | str, *, schedule_refresh: bool = True) -> dict[str, Any]:
    """Return bounded disk telemetry and schedule stale managed-size scans.

    The returned object contains no absolute paths. ``disk_*`` capacity is
    current; managed byte counts are cached for at most
    :data:`SCAN_TTL_SECONDS`. A repository-bound last-known-good telemetry cache
    survives runtime reloads, while its refresh remains off the request thread.
    """
    root = Path(repo_root).resolve()
    key = str(root)
    with _lock:
        should_load = key not in _loaded
        if should_load:
            _loaded.add(key)
    if should_load:
        persisted = _load_persisted(root)
        if persisted:
            with _lock:
                # A refresh that completed while the cache was being read is newer.
                _cache.setdefault(key, persisted)
    disk: dict[str, Any]
    try:
        usage = shutil.disk_usage(root)
        disk = {
            "disk_total_bytes": int(usage.total),
            "disk_used_bytes": int(usage.used),
            "disk_free_bytes": int(usage.free),
            "disk_used_percent": round((usage.used / usage.total) * 100, 1) if usage.total else 0.0,
        }
    except OSError as exc:
        disk = {
            "disk_total_bytes": 0,
            "disk_used_bytes": 0,
            "disk_free_bytes": 0,
            "disk_used_percent": 0.0,
            "disk_error": f"disk_usage_failed:{type(exc).__name__}",
        }

    now = time.monotonic()
    with _lock:
        cached = dict(_cache.get(key) or {})
        completed = float(cached.get("_completed_monotonic") or 0.0)
        stale = (
            not completed
            or now - completed >= _stale_after(cached)
            or key in _invalidated
        )
        # A refresh that lost the cross-process measure lock backs off briefly
        # instead of re-polling the lock on every dashboard request.
        deferred = now < _deferred_until.get(key, 0.0)
        if stale and key not in _running and not deferred and schedule_refresh:
            _running.add(key)
            threading.Thread(
                target=_refresh,
                args=(key, root),
                name=f"aiworkhub-storage-{abs(hash(key)) & 0xffff:x}",
                daemon=True,
            ).start()
        running = key in _running

    cached.pop("_completed_monotonic", None)
    cached.pop("_measure_seconds", None)
    if not cached:
        cached = {
            "scan_status": "scanning" if running else "unavailable",
            "scanned_at": "",
            "repo_data_bytes": 0,
            "repo_data_files": 0,
            "worker_tree_bytes": 0,
            "worker_tree_count": 0,
            "quarantine_bytes": 0,
            "review_workspace_quarantine_bytes": 0,
            "review_workspace_quarantine_entries": 0,
            "safe_reclaimable_bytes": 0,
            "managed_total_bytes": 0,
            "components": [],
            "retention_preview": {
                "policy_days": 0,
                "max_bytes": 0,
                "current_bytes": 0,
                "projected_bytes": 0,
                "over_limit_bytes": 0,
                "eligible_count": 0,
                "protected_count": 0,
                "eligible_bytes": 0,
                "dry_run": True,
                "repository_scoped": True,
                "orphaned_excluded": True,
            },
            "quarantine_batches": [],
            "terminal_log_retention": {
                "ok": True,
                "dry_run": True,
                "current_bytes": 0,
                "candidate_count": 0,
                "candidate_bytes": 0,
                "protected_count": 0,
                "projected_bytes": 0,
            },
            "terminal_log_quarantine_batches": [],
            "task_retention": {
                "ok": True,
                "dry_run": True,
                "candidate_count": 0,
                "candidate_total": 0,
                "archived_total": 0,
                "protected_callback_count": 0,
            },
            "task_retention_batches": [],
            "errors": [],
        }
    elif running:
        cached["scan_status"] = "refreshing"
    return {"schema_version": 1, "readonly": True, **disk, **cached}


def _reset_cache_for_tests() -> None:
    with _lock:
        _cache.clear()
        _running.clear()
        _loaded.clear()
        _invalidated.clear()
        _deferred_until.clear()


def invalidate(repo_root: Path | str) -> None:
    """Refresh one repository after a retention write without blanking the UI."""
    key = str(Path(repo_root).resolve())
    with _lock:
        _invalidated.add(key)
        _loaded.discard(key)


# NF-2026-03131: the dashboard reader is single-threaded (NF-2026-02287) and
# runs queued refreshers inline after each reply, so the ~100 s ``_measure``
# froze every request it overlapped. Inside the fenced reader the measurement
# runs in a polled CHILD PROCESS (``main`` below, the same lock/measure/persist
# path); the reader adopts its persisted result. The threaded MCP server and a
# repository without the canonical cache directory keep the in-process path.
class _MeasureChild(repo_policy._PolledChild):
    """One ``--measure`` child of the fenced reader: polled, never waited on.

    Every way the job ends -- published, busy, failed, timed out, cancelled --
    clears the key from ``_running``, so the next due refresh can start. The
    previous numbers stay in ``_cache`` while the child runs.
    """

    def __init__(self, key: str, repo_root: Path, runtime_dir: Path, *, forced: bool) -> None:
        super().__init__(runtime_dir)
        self._key = key
        self._root = repo_root
        self._forced = forced
        self._started = time.monotonic()
        self._done = False

    def start(self) -> str | None:
        """Start the child; None while it runs, else the spawn failure reason."""
        self._started = time.monotonic()
        return self._spawn(
            _measure_child_argv(self._root, self._forced),
            MEASURE_LOCK_STALE_SECONDS,
            prefix="storage-measure-",
            suffixes=(".out",),
            # ``-m`` imports from the working directory first: start beside this
            # package, so the child runs this code and never a shadowing module.
            cwd=Path(__file__).resolve().parent.parent,
            **repo_policy._probe_child_session_kwargs(),
        )

    def poll(self) -> bool:
        if self._done:
            return True
        try:
            process = self._process
            if process is None:
                self._finish(_scan_failure("measure_child_missing"))
                return True
            returncode = process.poll()
            if returncode is None and time.monotonic() < self._deadline:
                return False
            if returncode is None:
                # Past MEASURE_LOCK_STALE_SECONDS the measure lock is stale
                # anyway: stop the child and name the cause.
                self._stop_child()
                self._finish(_scan_failure("measure_child_timeout"))
            else:
                self._finish(self._collect(returncode))
        except Exception as exc:  # noqa: BLE001 -- a raising poll would orphan the child
            try:
                self._stop_child()
            finally:
                self._finish(_scan_failure(f"measure_child_{type(exc).__name__}"))
        return True

    def cancel(self) -> None:
        """Kill a still-running child (the reader is ending); publishes nothing."""
        try:
            super().cancel()
        finally:
            self._done = True
            with _lock:
                _running.discard(self._key)

    def _collect(self, returncode: int) -> dict[str, Any] | None:
        """The entry to publish; None when another process holds the measure lock."""
        if returncode != 0:
            # A crashed root may leave its group behind: stop it while still owned.
            self._stop_child()
            return _scan_failure(f"measure_child_exit_{returncode}")
        outputs = self._take_outputs()
        try:
            raw = repo_policy._read_probe_output(outputs[0], MEASURE_CHILD_STATUS_MAX_BYTES)
        except (OSError, IndexError):
            return _scan_failure("measure_child_output_unreadable")
        finally:
            repo_policy._remove_probe_outputs(outputs, MEASURE_CHILD_REMOVE_WAIT_SECONDS)
        return self._result(raw)

    def _result(self, raw: bytes) -> dict[str, Any] | None:
        """What the child's one-line report publishes; None for a busy lock."""
        status, detail = _child_status(raw)
        if status == "busy":
            return None
        if status == "error":
            return {**_scan_failure("measure_child_error"), "errors": [detail]}
        if status != "ready":
            return _scan_failure(detail)
        adopted = _load_persisted(self._root)
        if adopted and float(adopted["_completed_monotonic"]) >= self._started:
            return adopted
        if adopted and not self._forced and _is_fresh(adopted):
            return adopted  # the child adopted a peer's fresh result
        return _scan_failure("measure_child_result_missing")

    def _finish(self, measured: dict[str, Any] | None) -> None:
        self._done = True
        if measured is None:
            # Another live process is measuring: back off, then adopt its result.
            with _lock:
                _running.discard(self._key)
                _deferred_until[self._key] = time.monotonic() + MEASURE_RETRY_SECONDS
            return
        measured.setdefault("_completed_monotonic", time.monotonic())
        _publish(self._key, measured)


def _measure_child_argv(repo_root: Path, forced: bool) -> list[str]:
    argv = [sys.executable, "-m", "aiworkhub.storage_observability", "--measure", str(repo_root)]
    if forced:
        argv.append("--force")
    return argv


def _child_status(raw: bytes) -> tuple[str, str]:
    """``(status, detail)`` of the child's one-line report; status "" when unusable."""
    if len(raw) > MEASURE_CHILD_STATUS_MAX_BYTES:
        return "", "measure_child_output_oversized"
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "", "measure_child_output_malformed"
    status = record.get("status") if isinstance(record, dict) else None
    if status not in MEASURE_CHILD_STATUSES:
        return "", "measure_child_output_unrecognized"
    detail = record.get("error")
    if status == "error" and not (isinstance(detail, str) and detail):
        detail = "storage_scan_failed:measure_child_error"
    return str(status), str(detail or "")[:MAX_ERROR_CHARS]


def _start_measure_child(
    key: str, repo_root: Path, runtime_dir: Path, *, forced: bool
) -> _MeasureChild | None:
    """Adopt a fresh persisted result, else start the child; None when nothing polls."""
    job: _MeasureChild | None = None
    candidate: _MeasureChild | None = None
    try:
        if not forced:
            adopted = _fresh_persisted(repo_root)
            if adopted:
                _publish(key, adopted)
                return None
        candidate = _MeasureChild(key, repo_root, runtime_dir, forced=forced)
        reason = candidate.start()
        if reason is not None:
            failed = _scan_failure(f"measure_child_spawn_{reason}")
            failed["_completed_monotonic"] = time.monotonic()
            _publish(key, failed)
            return None
        job = candidate
        return job
    except Exception as exc:  # noqa: BLE001 -- telemetry must never break the dashboard
        if candidate is not None:
            candidate.cancel()
        failed = _scan_error(exc)
        failed["_completed_monotonic"] = time.monotonic()
        _publish(key, failed)
        return None
    finally:
        if job is None:
            with _lock:
                _running.discard(key)


def main(argv: Sequence[str] | None = None) -> int:
    """``--measure <repo> [--force]``: the fenced reader's measure child.

    Runs the in-process refresh (measure lock, ``_measure``, persist) and
    prints one JSON line: ``ready``, ``busy`` (another process holds the
    measure lock) or ``error`` with the named failure.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    forced = "--force" in args
    rest = [arg for arg in args if arg != "--force"]
    if len(rest) != 2 or rest[0] != "--measure":
        sys.stderr.write(
            "usage: python -m aiworkhub.storage_observability --measure <repo> [--force]\n"
        )
        return 2
    root = Path(rest[1]).resolve()
    key = str(root)
    with _lock:
        _running.add(key)
        if forced:
            _invalidated.add(key)
    _refresh(key, root)
    with _lock:
        busy = key in _deferred_until
        entry = dict(_cache.get(key) or {})
    record: dict[str, str]
    if busy:
        record = {"status": "busy"}
    elif entry.get("scan_status") == "ready":
        record = {"status": "ready"}
    else:
        errors = entry.get("errors") or ["storage_scan_failed:unknown"]
        record = {"status": "error", "error": str(errors[0])[:MAX_ERROR_CHARS]}
    sys.stdout.write(json.dumps(record, sort_keys=True) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
