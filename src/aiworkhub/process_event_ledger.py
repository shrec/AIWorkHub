"""Bounded active-file lifecycle for the process event ledger.

The process ledger is append-only evidence.  The active file is rotated before
it can reach the retention reader's historical 64 MiB fail-closed boundary;
rotated files remain immutable and readers stream them in chronological order.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import stat
import threading
import time
import uuid
from array import array
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field as _dataclass_field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .platform_io import (
    AdvisoryLockTimeout,
    atomic_replace,
    chmod_fd,
    clear_lock_holder,
    describe_lock_holder,
    lock_fd,
    record_lock_holder,
    unlock_fd,
)


ACTIVE_LEDGER_MAX_BYTES = 48 * 1024 * 1024
# Rotated archives beyond the newest this-many bytes are compacted
# (NF-2026-02443): eight active-file generations of history stay verbatim.
ARCHIVE_LEDGER_MAX_BYTES = 8 * ACTIVE_LEDGER_MAX_BYTES
_LATEST_EVENT_CACHE_MAX_ENTRIES = 32
# Estimated retained bytes across every cached latest-event projection; the
# entry cap alone let 32 projections of a 48 MiB ledger stay resident.
_LATEST_EVENT_CACHE_MAX_BYTES = 64 * 1024 * 1024
_FileSignature = tuple[str, int, int, int, int, int]


@dataclass(frozen=True)
class _LatestEventProjection:
    signatures: tuple[_FileSignature, ...]
    complete_active_offset: int
    latest: dict[str, dict[str, Any]]
    estimated_bytes: int = 0
    # False when spill rows were folded after the active file's last row or
    # by the heap-merge replay: appended bytes are then not the whole delta.
    appendable: bool = True


# A projection's identity is the ledger plus every fold option that changes
# what it produces. The key was once the path and key field alone, so widening
# the fold with skip/replace would have served one projection's answer to a
# different projection's question. ``drop_fields`` joined the identity for the
# same reason: a caller that never reads a large field (e.g. ``packet``) must
# never be served -- or seed the cache for -- a projection that retained it.
# A keep-fields projection appends one ``("keep", *fields)`` element; every
# other projection keeps the five-element identity unchanged.
_ProjectionKey = tuple[Any, ...]

_LATEST_EVENT_CACHE_LOCK = threading.RLock()
_LATEST_EVENT_CACHE: OrderedDict[
    _ProjectionKey, _LatestEventProjection
] = OrderedDict()
# Projections ``_cache_projection`` refused for exceeding the byte bound
# (guarded by ``_LATEST_EVENT_CACHE_LOCK``; NF-2026-02915).
_LATEST_EVENT_CACHE_REFUSALS: dict[str, int] = {"refused_oversize": 0}


def _archive_pattern(path: Path) -> str:
    return f"{path.stem}.*{path.suffix}"


def _spill_marker(path: Path) -> str:
    return f"{path.stem}.spill."


def _is_spill(path: Path, candidate: Path) -> bool:
    return candidate.name.startswith(_spill_marker(path))


def ledger_paths(path: Path) -> list[Path]:
    """Return immutable rotations oldest-first, followed by the active file.

    The older members of a published-but-unretired archive merge are left
    out (``_pending_merge_members``): their rows already live in the merge
    target, so listing them would show each of those rows twice."""

    archives: list[Path] = []
    if path.parent.is_dir():
        for candidate in path.parent.glob(_archive_pattern(path)):
            try:
                info = candidate.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                archives.append(candidate)
    if archives:
        hidden = _pending_merge_members(path)
        if hidden:
            archives = [item for item in archives if item.name not in hidden]
    archives.sort(key=lambda item: item.name)
    try:
        active_info = path.lstat()
    except OSError:
        active_info = None
    if (
        active_info is not None
        and stat.S_ISREG(active_info.st_mode)
        and not stat.S_ISLNK(active_info.st_mode)
    ):
        archives.append(path)
    return archives


@contextmanager
def _append_lock(path: Path) -> Iterator[None]:
    """Single-writer lock of one ledger file.

    NF-2026-03265: a timed-out wait names this lock and the recorded holder.
    A holder sidecar costs a write and an unlink, and this lock is taken for
    every event, so a plain append records nothing and leaves no sidecar
    behind; only the long holder (``enforce_archive_retention``, the archive
    merge/compaction) records itself, and a timeout otherwise reports
    ``holder=unknown``.
    """

    lock_path = Path(f"{path}.append.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_APPEND | os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(lock_path, flags, 0o600)
    chmod_fd(fd, 0o600)
    with os.fdopen(fd, "a+", encoding="utf-8") as handle:
        try:
            lock_fd(handle.fileno(), blocking=True)
        except TimeoutError as exc:
            raise AdvisoryLockTimeout(
                f"process_event_append_lock {lock_path.name}: {exc} "
                f"{describe_lock_holder(lock_path)}",
                errno=getattr(exc, "errno", None),
            ) from exc
        try:
            yield
        finally:
            unlock_fd(handle.fileno())


def _rotate(path: Path) -> Path:
    moment = datetime.now(timezone.utc)
    # Readers order archives by name: a wall clock that stepped back (NTP, a
    # resumed VM) must not file these newest rows before an older archive.
    rotated = (_archive_rotated_at(item.name) for item in path.parent.glob(_archive_pattern(path)))
    newest = max((at for at in rotated if at is not None), default=None)
    if newest is not None:
        after = datetime.fromtimestamp(newest, timezone.utc) + timedelta(microseconds=1)
        moment = max(moment, after)
    stamp = moment.strftime("%Y%m%dT%H%M%S.%fZ")
    archive = path.with_name(
        f"{path.stem}.{stamp}.{os.getpid()}.{uuid.uuid4().hex[:8]}{path.suffix}"
    )
    # Use cross-platform atomic_replace instead of bare os.replace: on Windows,
    # a concurrent dashboard/reader holding the active ledger open can briefly
    # make os.replace fail with WinError 32 (sharing violation). The bounded
    # retry in atomic_replace tolerates the transient without weakening the
    # lock-held exclusion of other writers.
    atomic_replace(path, archive)
    os.chmod(archive, 0o600)
    return archive


def _write_immutable_spill(path: Path, payload: bytes) -> Path:
    """Persist one event without the shared append lock.

    A Windows process can retain the advisory append lock after its provider
    and supervisor have already exited.  Status, cancellation, finalization
    recovery and unrelated launches must not all become unavailable behind
    that one stale owner.  A uniquely named, atomically published immutable
    segment preserves the event without stealing or deleting the lock.

    Readers merge spill segments by the event's canonical timestamp, so an
    older row in the active file cannot overwrite a newer recovery event.
    """

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    identity = f"{os.getpid()}.{uuid.uuid4().hex}"
    spill = path.with_name(f"{path.stem}.spill.{stamp}.{identity}{path.suffix}")
    temporary = path.with_name(f".{spill.name}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(temporary, flags, 0o600)
    published = False
    try:
        chmod_fd(fd, 0o600)
        written = os.write(fd, payload)
        if written != len(payload):
            raise OSError("short_process_event_spill_write")
        os.fsync(fd)
        os.close(fd)
        fd = -1
        atomic_replace(temporary, spill)
        os.chmod(spill, 0o600)
        published = True
        return spill
    finally:
        if fd >= 0:
            os.close(fd)
        if not published:
            try:
                temporary.unlink()
            except OSError:
                pass


_FAILURE_TERMINAL_STATES = frozenset(
    {
        "validation_failed",
        "worker_failed",
        "launch_failed",
        "finalize_failed",
        "blocked",
        "cancelled",
        "timed_out",
        "process_lost",
        "liveness_lost",
        "scope_rejected",
        "output_budget_exceeded",
    }
)
_TERMINAL_REASON_MESSAGE_MAX_CHARS = 512
_TERMINAL_REASON_RAW_MAX_CHARS = 512
_TERMINAL_REASON_RAW_MAX_KEYS = 16
_TERMINAL_REASON_RAW_MAX_INT = 2**63
# Exact named prefixes that mean the validation environment itself cannot
# support the run (sandbox incapacity), never that the candidate is wrong.
_ENVIRONMENT_UNSUPPORTED_PREFIXES: tuple[str, ...] = (
    "validation_unsupported_in_sandbox:",
    "unsupported_sandbox_backend:",
    "validation_exec_scratch_unavailable:",
    "validation_executable_unavailable:",
    "validation_pytest_runtime_unavailable:",
    "validation_pytest_runtime_missing_pytest:",
)


def _bounded_cause(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    message = value.strip()
    if not message:
        return None
    return message[:_TERMINAL_REASON_MESSAGE_MAX_CHARS]


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (bool, int, float, str))


def _bounded_scalar(value: Any) -> Any:
    if isinstance(value, str):
        return value[:_TERMINAL_REASON_RAW_MAX_CHARS]
    # json.dumps raises ValueError above the interpreter's int-to-str digit
    # limit (and str() would too), so a huge caller integer must be replaced,
    # never serialized or stringified, or append_event itself fails and the
    # failure event is lost.
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and not -_TERMINAL_REASON_RAW_MAX_INT <= value <= _TERMINAL_REASON_RAW_MAX_INT
    ):
        return "int_out_of_bounds"
    return value


def _bounded_raw_reason(value: Any) -> Any:
    """Preserve a caller-supplied ``terminal_reason`` bounded, never mutated.

    A mapping becomes a shallow copy of at most ``_TERMINAL_REASON_RAW_MAX_KEYS``
    entries whose keys are already ``str`` (length-bounded) and whose values are
    scalar; a non-``str`` key is dropped outright without ever invoking its
    ``__str__``/``repr`` (a hostile key must never be able to crash or stall
    ``append_event``), and nested or non-scalar values are dropped, so no
    unbounded caller payload is persisted. A non-mapping scalar is
    length-bounded; any other value collapses to None. There is no recursion or
    stringification of arbitrary objects.
    """

    if isinstance(value, dict):
        bounded: dict[str, Any] = {}
        for key in list(value)[:_TERMINAL_REASON_RAW_MAX_KEYS]:
            if not isinstance(key, str):
                continue
            item = value[key]
            if _is_scalar(item):
                bounded[key[:_TERMINAL_REASON_RAW_MAX_CHARS]] = _bounded_scalar(item)
        return bounded
    if _is_scalar(value):
        return _bounded_scalar(value)
    return None


def _canonical_terminal_reason(event: dict[str, Any], state: str) -> dict[str, Any]:
    """Build the bounded fixed-key terminal_reason for a failure-terminal event.

    ``code``/``taxonomy``/``source`` are drawn only from server-side allowlisted
    constants (never caller values) and ``message`` is hard length-bounded, so
    no arbitrary or non-scalar caller payload flows into the canonical schema.

    Cause selection is deterministic with this documented priority; the first
    bounded scalar cause wins:

    1. caller ``terminal_reason.message`` then ``terminal_reason.reason``
    2. top-level ``error``
    3. top-level ``blocked_reason`` then ``blocker_reason``
    4. ``evidence.message`` then ``evidence.summary`` then ``evidence.reason``
    5. top-level ``message``

    When no supported scalar cause exists the record is forced to the
    observability-missing-cause schema, regardless of any conflicting
    caller-supplied ``code``/``taxonomy``. A typed ``terminal_failure``
    category of ``credential`` classifies as retryable ``credential_expired``
    whether or not a scalar cause also exists; beside a scalar cause the
    validation-environment prefix and the ``sandbox_spawn_failed`` code hint
    are checked first and outrank it.
    """

    supplied = event.get("terminal_reason")
    reason = supplied if isinstance(supplied, dict) else {}
    candidates: list[tuple[str, Any]] = [
        ("terminal_reason", reason.get("message")),
        ("terminal_reason", reason.get("reason")),
        ("error", event.get("error")),
        ("blocked_reason", event.get("blocked_reason")),
        ("blocker_reason", event.get("blocker_reason")),
    ]
    evidence = event.get("evidence")
    if isinstance(evidence, dict):
        candidates.extend(
            ("evidence", evidence.get(key)) for key in ("message", "summary", "reason")
        )
    candidates.append(("message", event.get("message")))

    for source, value in candidates:
        message = _bounded_cause(value)
        if message is not None:
            alertable_value = reason.get("alertable")
            alertable = alertable_value if isinstance(alertable_value, bool) else True
            code = state
            taxonomy = "lifecycle_terminal_failure"
            # NF-548/M7: strictly named validation-environment impossibility
            # prefixes classify as environment-unsupported so sandbox
            # incapacity is machine-separable from real candidate failures.
            # Generic chmod/landlock/PermissionError prose is deliberately NOT
            # promoted: such text may come from tests that assert chmod
            # authority on purpose, so only these exact named prefixes count.
            if message.startswith(_ENVIRONMENT_UNSUPPORTED_PREFIXES):
                code = "validation_unsupported_in_sandbox"
                taxonomy = "validation_environment_unsupported"
            # NF-2026-01136: spawn_failed means the worker never ran, so the
            # supervisor's own bounded error is control-plane evidence about
            # the sandbox, not untrusted work output -- the caller names it
            # via this closed-vocabulary code hint rather than message text.
            elif reason.get("code") == "sandbox_spawn_failed":
                code = "sandbox_spawn_failed"
                taxonomy = "sandbox_spawn_failure"
            # NF-2026-01174: a typed credential category is the cause's class
            # even when a scalar cause (e.g. the exit text) is also present.
            elif (
                isinstance(failure := event.get("terminal_failure"), dict)
                and _bounded_cause(failure.get("category")) == "credential"
            ):
                code = "credential_expired"
                taxonomy = "provider_credential"
            scalar: dict[str, Any] = {
                "code": code,
                "taxonomy": taxonomy,
                "source": source,
                "message": message,
                "missing_cause": False,
                "alertable": alertable,
            }
            if code == "credential_expired":
                scalar["retryable"] = True
            return scalar
    # NF-2026-01126: with no scalar cause, a typed terminal_failure category
    # (e.g. an expired OAuth credential) is still a known cause, not a missing one.
    failure = event.get("terminal_failure")
    category = _bounded_cause(failure.get("category")) if isinstance(failure, dict) else None
    if isinstance(failure, dict) and category is not None:
        failure_message = next(
            (
                bounded
                for key in ("reason", "detail", "message")
                if (bounded := _bounded_cause(failure.get(key))) is not None
            ),
            category,
        )
        alertable_value = reason.get("alertable")
        typed: dict[str, Any] = {
            "code": state,
            "taxonomy": "lifecycle_terminal_failure",
            "source": "terminal_failure",
            "message": failure_message,
            "missing_cause": False,
            "alertable": alertable_value if isinstance(alertable_value, bool) else True,
        }
        if category == "credential":
            typed.update(
                code="credential_expired", taxonomy="provider_credential", retryable=True
            )
        return typed
    return {
        "code": "terminal_reason_missing",
        "taxonomy": "observability_missing_cause",
        "source": "append_event",
        "message": "terminal failure has no supported scalar cause",
        "missing_cause": True,
        "alertable": True,
    }


def carried_reason(latest: Mapping[str, Any]) -> dict[str, Any]:
    """The recorded terminal reason, for a reclaim row that restates ``latest``.

    The launcher's view replaces the row per request, so a reclaim row without
    it left a failed request with no reason at all (NF-2026-03238).
    """

    reason = latest.get("terminal_reason")
    return {"terminal_reason": reason} if isinstance(reason, dict) else {}


def append_event(
    path: Path,
    event: dict[str, Any],
    *,
    max_active_bytes: int = ACTIVE_LEDGER_MAX_BYTES,
    max_archive_bytes: int = ARCHIVE_LEDGER_MAX_BYTES,
    skip_unchanged: bool = False,
) -> dict[str, Any]:
    """Append one JSON row, rotating the active file before the size bound.

    Returns the row as it was actually persisted. A failure-terminal event is
    canonicalised here -- ``terminal_reason`` is built from server-side
    constants -- so the caller's own dict and the durable record are not the
    same object. Handing the persisted row back keeps one event with one
    representation: a caller that finalizes and a caller that replays the
    ledger afterwards must not disagree about what happened.
    The one exception is a causeless workspace-GC row (NF-2026-01174): it is
    persisted without ``terminal_reason`` so the merge fold of
    ``latest_events`` keeps the reason already recorded for the request.

    ``skip_unchanged`` (NF-2026-02443) writes nothing when the row, minus
    ``timestamp``, equals the request's latest persisted row. The comparison
    uses a process-local per-request digest kept in step with the active file
    by reading only the bytes appended since this process last looked -- never
    a ledger scan -- so an unknown digest (cold process, evicted key, a spill
    present) always appends. The row is returned either way.

    Each rotation enforces ``max_archive_bytes`` of rotated history
    (``_enforce_archive_retention``): pure-duplicate rows are removed, and
    archives whose requests are all terminal are summarized when a
    terminal-request oracle is registered (``register_archive_summary``).
    """

    if max_active_bytes < 1024:
        raise ValueError("process_ledger_max_bytes_too_small")
    persisted_event = event.copy()
    # Reserved for archive compaction (NF-2026-02443): a caller-supplied value
    # would inflate the request's persisted row count.
    persisted_event.pop(COLLAPSED_COUNT_FIELD, None)
    # The seal is set once as a Mapping on the reservation row (NF-2026-01131);
    # a non-Mapping value is never a seal and must not overlay it in the merge fold.
    if not isinstance(persisted_event.get("quality_review_attempt"), Mapping):
        persisted_event.pop("quality_review_attempt", None)
    state_value = persisted_event.get("state")
    if isinstance(state_value, str):
        state = state_value.strip().lower()
        if state in _FAILURE_TERMINAL_STATES:
            persisted_event["state"] = state
            had_supplied_reason = "terminal_reason" in persisted_event
            supplied_reason = persisted_event.get("terminal_reason")
            canonical_reason = _canonical_terminal_reason(persisted_event, state)
            # NF-2026-01174: a causeless workspace-GC row only restates the
            # state; stamping it missing_cause would overlay the recorded
            # terminal reason in the default merge fold of latest_events.
            causeless_gc_row = (
                persisted_event.get("workspace_gc") is True
                and not had_supplied_reason
                and canonical_reason["missing_cause"] is True
            )
            # NF-2026-03238: a reclaim row that carries the reason this ledger
            # already recorded (``carried_reason``) keeps it as it stands.
            carried_gc_row = (
                "workspace_gc" in persisted_event
                and isinstance(supplied_reason, dict)
                and isinstance(supplied_reason.get("missing_cause"), bool)
            )
            if not (causeless_gc_row or carried_gc_row):
                persisted_event["terminal_reason"] = canonical_reason
            if had_supplied_reason and not carried_gc_row:
                # Never discard what the caller sent: the canonical fixed-key
                # schema above is authoritative, but the raw caller value is
                # preserved bounded in a side field so conflicting or non-dict
                # inputs stay auditable without unbounded passthrough.
                persisted_event["terminal_reason_raw"] = _bounded_raw_reason(
                    supplied_reason
                )
    payload = (
        json.dumps(persisted_event, ensure_ascii=False, sort_keys=True) + "\n"
    ).encode("utf-8")
    if len(payload) > max_active_bytes:
        raise ValueError("process_event_exceeds_active_ledger_bound")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    request_value = persisted_event.get("request_id")
    request_key = request_value if isinstance(request_value, str) and request_value else None
    try:
        with _append_lock(path):
            try:
                info = path.lstat()
            except FileNotFoundError:
                info = None
            if info is not None and (
                stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
            ):
                raise OSError("process_event_ledger_invalid")
            if (
                skip_unchanged
                and request_key is not None
                and _append_repeats_latest(path, info, request_key, persisted_event)
            ):
                return persisted_event
            starting_key = _starting_identity_key(persisted_event)
            if starting_key is not None and _starting_already_recorded(
                path, info, starting_key
            ):
                return persisted_event
            rotated = bool(
                info is not None
                and info.st_size
                and info.st_size + len(payload) > max_active_bytes
            )
            if rotated:
                _rotate(path)
            flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(path, flags, 0o600)
            try:
                chmod_fd(fd, 0o600)
                written = os.write(fd, payload)
                if written != len(payload):
                    raise OSError("short_process_event_write")
                written_info = os.fstat(fd)
            finally:
                os.close(fd)
            _record_append(
                path,
                previous=info,
                written=written_info,
                request_key=request_key,
                row=persisted_event,
                payload_bytes=len(payload),
                create=skip_unchanged,
            )
            if rotated:
                _enforce_archive_retention(
                    path, max_archive_bytes=max_archive_bytes, merge_bytes=max_active_bytes
                )
    except TimeoutError:
        _write_immutable_spill(path, payload)
    return persisted_event


# --- Identical-snapshot append guard (NF-2026-02443) -------------------------
#
# A reconciler re-appended an unchanged status snapshot on every pass: one
# review_ready request wrote 2,808 rows differing only in ``timestamp``,
# another 71k. ``append_event(skip_unchanged=True)`` drops such a row. The
# latest persisted digest per request is process-local and kept exact by
# folding only the bytes other writers appended since this process last
# looked (a rotation is followed into the archive that kept the inode). Any
# state it cannot follow exactly resets it to empty, which only means the next
# repeat is written once more -- never that a changed row is dropped.

_APPEND_DIGEST_MAX_KEYS = 16_384
_APPEND_DIGEST_MAX_LEDGERS = 8


def _snapshot_digest(row: Mapping[str, Any]) -> bytes:
    """Digest of ``row`` minus ``timestamp`` (and compaction's
    ``collapsed_count``): the one definition of "the same snapshot" shared by
    the append guard and archive compaction."""

    body = {
        key: value
        for key, value in row.items()
        if key != "timestamp" and key != COLLAPSED_COUNT_FIELD
    }
    text = json.dumps(body, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).digest()


def _skippable_snapshot(row: Mapping[str, Any]) -> bool:
    """A plain status snapshot: no non-empty ``error`` and no failure-terminal
    ``state``. Only such a row may be dropped as an unchanged repeat."""

    if row.get("error") not in (None, "", [], {}):
        return False
    state = row.get("state")
    return not (
        isinstance(state, str) and state.strip().lower() in _FAILURE_TERMINAL_STATES
    )


def _row_request_key(row: Mapping[str, Any]) -> str | None:
    value = row.get("request_id")
    return value if isinstance(value, str) and value else None


@dataclass
class _AppendDigests:
    """Latest persisted snapshot digest per request for one ledger, valid for
    exactly the first ``offset`` bytes of the file with ``identity``.

    ``starting_keys`` holds the ``starting``-row identities (NF-2026-00855) in
    their own bounded set, so no request key can ever collide with one."""

    identity: tuple[int, int] | None
    offset: int
    digests: OrderedDict[str, bytes]
    starting_keys: OrderedDict[str, None] = _dataclass_field(
        default_factory=OrderedDict
    )


_APPEND_DIGEST_LOCK = threading.Lock()
_APPEND_DIGESTS: OrderedDict[str, _AppendDigests] = OrderedDict()


def reset_append_digest_cache() -> None:
    """Forget every append digest (the next repeat per request is written)."""

    with _APPEND_DIGEST_LOCK:
        _APPEND_DIGESTS.clear()


def _remember_digest(index: _AppendDigests, key: str, digest: bytes) -> None:
    index.digests[key] = digest
    index.digests.move_to_end(key)
    while len(index.digests) > _APPEND_DIGEST_MAX_KEYS:
        index.digests.popitem(last=False)


def _remember_starting(index: _AppendDigests, key: str) -> None:
    index.starting_keys[key] = None
    index.starting_keys.move_to_end(key)
    while len(index.starting_keys) > _APPEND_DIGEST_MAX_KEYS:
        index.starting_keys.popitem(last=False)


def _fold_digest_bytes(
    index: _AppendDigests, ledger: Path, start: int, end: int
) -> int:
    """Fold the complete rows of ``ledger[start:end]``; returns bytes consumed."""

    if end <= start:
        return 0
    with ledger.open("rb") as handle:
        handle.seek(start)
        payload = handle.read(end - start)
    complete = payload.rfind(b"\n") + 1
    for row in _parse_complete_jsonl(payload[:complete]):
        key = _row_request_key(row)
        if key is not None:
            _remember_digest(index, key, _snapshot_digest(row))
        starting = _starting_identity_key(row)
        if starting is not None:
            _remember_starting(index, starting)
    return complete


def _identity_of(info: os.stat_result | None) -> tuple[int, int] | None:
    return None if info is None else (int(info.st_dev), int(info.st_ino))


def _catch_up_digests(
    path: Path, index: _AppendDigests, info: os.stat_result | None
) -> bool:
    """Bring ``index`` up to the current active file; ``False`` when that
    cannot be done exactly (the caller then resets it)."""

    current = _identity_of(info)
    size = int(info.st_size) if info is not None else 0
    if index.identity is not None and index.identity == current:
        if size < index.offset:
            return False
        index.offset += _fold_digest_bytes(index, path, index.offset, size)
        return True
    if index.identity is None:
        return False
    # The file this index followed was rotated: finish it in the archive that
    # kept its inode, fold every newer archive whole, then the new active.
    archives = [item for item in ledger_paths(path) if item != path]
    if any(_is_spill(path, item) for item in archives):
        return False
    start = None
    for position, archive in enumerate(archives):
        archive_info = archive.lstat()
        if _identity_of(archive_info) == index.identity:
            if archive_info.st_size < index.offset:
                return False
            start = position
            break
    if start is None:
        return False
    for position, archive in enumerate(archives[start:]):
        begin = index.offset if position == 0 else 0
        _fold_digest_bytes(index, archive, begin, int(archive.lstat().st_size))
    index.identity = current
    index.offset = _fold_digest_bytes(index, path, 0, size) if info is not None else 0
    return True


def _spill_present(path: Path) -> bool:
    if not path.parent.is_dir():
        return False
    return any(path.parent.glob(f"{_spill_marker(path)}*{path.suffix}"))


def _append_repeats_latest(
    path: Path,
    info: os.stat_result | None,
    request_key: str,
    row: Mapping[str, Any],
) -> bool:
    """True when ``row`` minus timestamp equals ``request_key``'s latest
    persisted row. Called under the append lock; reads appended bytes only.

    Only a plain status snapshot is ever skippable: a row carrying a
    non-empty ``error`` or a failure-terminal ``state`` is always written,
    because a repeat of it is itself evidence (the launcher's lineage fold
    reads a repeated sparse error row as ``retention_error``)."""

    if not _skippable_snapshot(row):
        return False
    resolved = str(path.resolve(strict=False))
    with _APPEND_DIGEST_LOCK:
        index = _APPEND_DIGESTS.get(resolved)
        if index is not None:
            _APPEND_DIGESTS.move_to_end(resolved)
        try:
            synced = index is not None and _catch_up_digests(path, index, info)
        except (OSError, ValueError, RecursionError):
            synced = False
        if not synced:
            # Cold: nothing is known about rows before this point.
            index = _AppendDigests(
                identity=_identity_of(info),
                offset=int(info.st_size) if info is not None else 0,
                digests=OrderedDict(),
            )
            _APPEND_DIGESTS[resolved] = index
            while len(_APPEND_DIGESTS) > _APPEND_DIGEST_MAX_LEDGERS:
                _APPEND_DIGESTS.popitem(last=False)
            latest = None
        else:
            assert index is not None
            latest = index.digests.get(request_key)
    # A spill is merged by timestamp and never seen by the index, so its row
    # may be the request's real latest one: never skip while one exists.
    if _spill_present(path):
        return False
    digest = _snapshot_digest(row)
    if latest is not None:
        return latest == digest
    return _replays_archived_latest(path, request_key, row, digest)


# Bound on the active file's first line read to date it (NF-2026-02926); a
# longer first row leaves the active file undated, so the guard appends.
_ACTIVE_FIRST_ROW_MAX_BYTES = 1024 * 1024


def _active_first_order_key(path: Path) -> str | None:
    """The merge key (``timestamp``) of the active file's first complete row,
    or ``None`` when it has none or cannot be read within the bound."""

    try:
        with path.open("rb") as handle:
            line = handle.readline(_ACTIVE_FIRST_ROW_MAX_BYTES)
    except OSError:
        return None
    row = _parse_ledger_line(line) if line.endswith(b"\n") else None
    return (_merge_order_key(row) or None) if row is not None else None


def _replays_archived_latest(
    path: Path, request_key: str, row: Mapping[str, Any], digest: bytes
) -> bool:
    """True when ``row`` re-records the request's latest persisted row from
    rotated history (NF-2026-02926).

    The digest index only knows rows this process saw appended, so a fresh
    process -- or one whose followed inode retention rewrote -- knew nothing
    about a request whose rows were all rotated away, and a reconciler
    re-recording that request's weeks-old terminal snapshot wrote it to the
    live log again on every pass. Only a row dated before the active file's
    first row can be such a replay, so only that row pays one exact
    single-key lookup (``latest_event``, through the key indexes); every
    ordinary append, dated now, never does. Anything unknown appends."""

    stamp = row.get("timestamp")
    if not isinstance(stamp, str) or not stamp:
        return False
    first = _active_first_order_key(path)
    if first is None or not stamp < first:
        return False
    try:
        persisted = latest_event(path, request_key, replace=True)
    except (OSError, ValueError, RecursionError):
        return False
    if persisted is None or _snapshot_digest(persisted) != digest:
        return False
    _count_retention("replay_skipped")
    return True


def _record_append(
    path: Path,
    *,
    previous: os.stat_result | None,
    written: os.stat_result,
    request_key: str | None,
    row: Mapping[str, Any],
    payload_bytes: int,
    create: bool,
) -> None:
    """Advance the digest index past this process's own append. The index
    stays exact only when it covered every byte before the append; otherwise
    it is reset to start exactly after it."""

    resolved = str(path.resolve(strict=False))
    with _APPEND_DIGEST_LOCK:
        index = _APPEND_DIGESTS.get(resolved)
        if index is None and not create:
            return
        start = int(written.st_size) - payload_bytes
        same_file = _identity_of(previous) == _identity_of(written)
        synced = (
            index is not None
            and previous is not None
            and index.identity == _identity_of(previous)
            and index.offset == int(previous.st_size)
            # Either a plain append right after the folded bytes, or the first
            # row of the file this call just rotated to.
            and (start == int(previous.st_size) if same_file else start == 0)
        )
        if not synced or index is None:
            index = _AppendDigests(
                identity=None, offset=0, digests=OrderedDict()
            )
            _APPEND_DIGESTS[resolved] = index
            while len(_APPEND_DIGESTS) > _APPEND_DIGEST_MAX_LEDGERS:
                _APPEND_DIGESTS.popitem(last=False)
        index.identity = _identity_of(written)
        index.offset = int(written.st_size)
        if request_key is not None:
            _remember_digest(index, request_key, _snapshot_digest(row))
        starting = _starting_identity_key(row)
        if starting is not None:
            _remember_starting(index, starting)


# --- Idempotent ``starting`` append (NF-2026-00855) ---------------------------
#
# A supervisor that re-announced one spawn wrote one ``starting`` row per
# announcement, and every lifecycle audit replayed each of them. A ``starting``
# row is keyed on request_id + claim_epoch + spawn identity: once that key is
# in the ledger, a later row with the same key is a repeat of the same spawn
# and is not written again. A row without a typed claim_epoch or without any
# spawn-identity field has no identity and is always written (unknown identity
# never suppresses evidence). Keys live in ``_AppendDigests.starting_keys``,
# apart from the per-request snapshot digests, so the two can never collide.
# Exactly the process-identity fields the real ``starting`` writers emit:
# ``owner_pid``/``owner_pid_start_ticks`` (process_launcher reservations),
# ``pid`` (process_launcher_quality_reviewer deferred receipt) and
# ``supervisor_pid``/``supervisor_pid_start_ticks`` (worker_supervisor status).
_SPAWN_IDENTITY_FIELDS = (
    "owner_pid",
    "owner_pid_start_ticks",
    "pid",
    "supervisor_pid",
    "supervisor_pid_start_ticks",
)


def _is_real_spawn_value(value: Any) -> bool:
    """A spawn-identity value that actually identifies a process: a non-bool
    int other than 0, a float other than 0, or a non-blank str. ``None``,
    ``""`` and ``0`` are placeholders, never identity (NF-2026-00855)."""

    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (int, float)):
        return value != 0
    return False


def _starting_identity_key(row: Mapping[str, Any]) -> str | None:
    """The idempotency key of a ``starting`` row, or ``None`` when it has none."""

    state = row.get("state")
    if not (isinstance(state, str) and state.strip().lower() == "starting"):
        return None
    request_key = _row_request_key(row)
    epoch = row.get("claim_epoch")
    if request_key is None or isinstance(epoch, bool) or not isinstance(epoch, int):
        return None
    spawn = {
        name: row[name]
        for name in _SPAWN_IDENTITY_FIELDS
        if _is_real_spawn_value(row.get(name))
    }
    if not spawn:
        # Unknown spawn identity never suppresses evidence: two such rows may
        # be two different spawns, so the row is always written. A present
        # but None/""/0 field is not identity (every spawn field is a pid or
        # a start tick, and 0 is neither).
        return None
    text = json.dumps(
        [request_key, epoch, spawn], ensure_ascii=False, sort_keys=True
    )
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def _starting_already_recorded(
    path: Path, info: os.stat_result | None, key: str
) -> bool:
    """True when the active ledger already holds a ``starting`` row with ``key``.

    Called under the append lock. A cold or unfollowable index is rebuilt from
    the whole active file (bounded by its rotation size), so a fresh process
    still sees a spawn announced by an earlier one."""

    resolved = str(path.resolve(strict=False))
    with _APPEND_DIGEST_LOCK:
        cached = _APPEND_DIGESTS.get(resolved)
        synced = False
        if cached is not None:
            try:
                synced = _catch_up_digests(path, cached, info)
            except (OSError, ValueError, RecursionError):
                synced = False
        if cached is not None and synced:
            index = cached
        else:
            index = _AppendDigests(
                identity=_identity_of(info), offset=0, digests=OrderedDict()
            )
            if info is not None:
                try:
                    index.offset = _fold_digest_bytes(
                        index, path, 0, int(info.st_size)
                    )
                except (OSError, ValueError, RecursionError):
                    return False
            _APPEND_DIGESTS[resolved] = index
            while len(_APPEND_DIGESTS) > _APPEND_DIGEST_MAX_LEDGERS:
                _APPEND_DIGESTS.popitem(last=False)
        _APPEND_DIGESTS.move_to_end(resolved)
        return key in index.starting_keys


# --- Bounded archive retention (NF-2026-02443) -------------------------------
#
# Rotated segments were never pruned (measured: 49 segments, 2.3 GB, most of
# it rows repeating the previous row of the same request). After a rotation,
# archives older than the newest ``max_archive_bytes`` are compacted: a run of
# rows of one request identical except ``timestamp`` keeps only its last
# ``_COMPACTION_KEEP_RUN`` rows, which is the only removal ever made. The first
# survivor records how many rows it absorbed in ``collapsed_count``
# (``persisted_row_count`` adds them back, so the launcher's ``event_count`` is
# unchanged) and every latest-row fold strips that field. Every later row of a
# run carries every field the dropped row carried, so the merge and replace
# folds under every key field, skip set and field filter -- and therefore
# ``latest_events`` and the launcher's ``status`` -- are unchanged; two rows
# (not one) are kept because the launcher's lineage fold records a repeated
# sparse ``error`` a second time as ``retention_error``. History that is not a
# pure duplicate is never dropped by compaction, so a ledger whose old rows are
# all distinct stays over budget (counted as ``over_budget``) unless its
# archives' requests are terminal and summarized (NF-2026-02749, below).
#
# Each archive is compacted once (a manifest beside the checkpoints remembers
# which), merged into its older compacted neighbour in the same step when the
# result fits one active file, and adjacent compacted archives are merged
# while they fit -- which is how the oldest archives disappear. A merge
# publishes into the NEWEST member's name, records the older members as
# pending, then truncates and unlinks them. While that pending record names a
# target whose mark matches, ``ledger_paths`` hides the members, so neither a
# crash nor a failed retire ever shows a row twice; the next rotation finishes
# the retire. Retention only ever opens, truncates or rewrites regular files
# (``lstat``-checked, ``O_NOFOLLOW`` where available): a symlink or other
# non-regular entry named like an archive is at most unlinked, never followed.
#
# Work per call is bounded: at most ``_RETENTION_STEPS_PER_CALL`` steps, one
# step being one archive compaction or one merge (each reads and writes at
# most a few active-file sizes), so an append never pays a legacy backlog
# under its lock. One step per rotation keeps pace with the archive that
# rotation adds; the second drains a backlog over later rotations.
#
# Spills: readers merge spill rows by timestamp (``iter_events``). Removing a
# row from, or concatenating adjacent, archives whose rows are already in
# timestamp order leaves that merge's output unchanged, so a spill never
# disables retention: while one exists a step only touches archives known to
# be ordered (``order`` in the manifest); any other archive waits for a later,
# spill-free rotation.
#
# Parallelism: retention runs inside the single-writer append lock, so it is
# one sequential IO-bound pass by construction (not separately measured);
# concurrent workers would only contend for the same lock and disk.

COLLAPSED_COUNT_FIELD = "collapsed_count"
_COMPACTION_KEEP_RUN = 2
_RETENTION_STEPS_PER_CALL = 2
# Upper bound on the bytes a rewritten survivor grows by (the added
# ``collapsed_count`` member), used only to estimate a merge's output size.
_COLLAPSED_FIELD_MAX_BYTES = 40
_RETENTION_SCHEMA_ID = "aiworkhub.process_event_retention.v1"
_RETENTION_MANIFEST_MAX_BYTES = 1024 * 1024
_RETENTION_ORDER_KEY_MAX_CHARS = 64
_RETENTION_ORPHAN_SECONDS = 3600
_RETENTION_STATS_LOCK = threading.Lock()
_RETENTION_STATS: dict[str, int] = {
    "compacted": 0,
    "merged": 0,
    "rows_dropped": 0,
    "archives_removed": 0,
    "skipped_spill": 0,
    "over_budget": 0,
    "failed": 0,
    "summarized": 0,
    "summary_held": 0,
    # Archives the forced fold rewrote (NF-2026-02791).
    "folded": 0,
    # Whole rotated segments deleted past the history bound (NF-2026-02921).
    "archives_deleted": 0,
    # Unchanged snapshots of archived history the append guard did not
    # re-append to the active file (NF-2026-02926).
    "replay_skipped": 0,
}


def _collapsed_count(row: Mapping[str, Any]) -> int:
    value = row.get(COLLAPSED_COUNT_FIELD)
    return value if type(value) is int and value > 0 else 0


def persisted_row_count(rows: Iterable[Mapping[str, Any]]) -> int:
    """How many rows were persisted for ``rows``' history: each row plus the
    pure duplicates archive compaction collapsed into it."""

    return sum(1 + _collapsed_count(row) for row in rows)


def _merge_order_key(row: Mapping[str, Any]) -> str:
    """The key ``iter_events`` merges spill and ledger streams by."""

    return str(row.get("timestamp") or "")


def _count_retention(outcome: str, amount: int = 1) -> None:
    with _RETENTION_STATS_LOCK:
        _RETENTION_STATS[outcome] = _RETENTION_STATS.get(outcome, 0) + amount


def ledger_retention_stats() -> dict[str, int]:
    """Process-local counts of archive compactions, merges and removals."""

    with _RETENTION_STATS_LOCK:
        return dict(_RETENTION_STATS)


def _retention_manifest_path(path: Path) -> Path:
    return checkpoint_dir(path) / "retention.json"


def _archive_mark(archive: Path) -> list[int]:
    info = archive.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("process_event_archive_not_regular")
    return [int(info.st_size), int(info.st_mtime_ns)]


def _is_mark(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and all(type(item) is int for item in value)
    )


def _is_order_bounds(value: Any) -> bool:
    """``[]`` (an ordered archive without rows) or ``[first, last]`` merge keys."""

    return (
        isinstance(value, list)
        and len(value) in (0, 2)
        and all(
            isinstance(item, str) and len(item) <= _RETENTION_ORDER_KEY_MAX_CHARS
            for item in value
        )
        and (not value or value[0] <= value[1])
    )


def _is_archive_name(path: Path, name: Any) -> bool:
    return (
        isinstance(name, str)
        and Path(name).name == name
        and name != path.name
        and name.startswith(f"{path.stem}.")
        and name.endswith(path.suffix)
        and not name.startswith(_spill_marker(path))
    )


def _load_retention_manifest(path: Path) -> dict[str, Any]:
    """The compaction manifest, or an empty one when it is absent or invalid
    (that costs one re-read of the dropped archives, never a different
    answer: compaction is idempotent)."""

    manifest: dict[str, Any] = {
        "compacted": {},
        "pending": None,
        "order": {},
        "deferred": {},
        "summarized": {},
        "held": {},
    }
    target = _retention_manifest_path(path)
    try:
        info = target.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_size > _RETENTION_MANIFEST_MAX_BYTES
        ):
            return manifest
        data = json.loads(target.read_bytes())
    except (OSError, ValueError, RecursionError):
        return manifest
    if not isinstance(data, dict) or data.get("schema_id") != _RETENTION_SCHEMA_ID:
        return manifest
    for table in ("compacted", "deferred", "summarized"):
        marks = data.get(table)
        if isinstance(marks, dict):
            manifest[table] = {
                name: mark
                for name, mark in marks.items()
                if _is_archive_name(path, name) and _is_mark(mark)
            }
    held = data.get("held")
    if isinstance(held, dict):
        # [size, mtime_ns, checked at (unix seconds)] (NF-2026-02749)
        manifest["held"] = {
            name: entry
            for name, entry in held.items()
            if _is_archive_name(path, name)
            and isinstance(entry, list)
            and len(entry) == 3
            and all(type(item) is int for item in entry)
        }
    order = data.get("order")
    if isinstance(order, dict):
        manifest["order"] = {
            name: list(bounds)
            for name, bounds in order.items()
            if _is_archive_name(path, name) and _is_order_bounds(bounds)
        }
    pending = data.get("pending")
    if (
        isinstance(pending, dict)
        and _is_archive_name(path, pending.get("target"))
        and _is_mark(pending.get("mark"))
        and isinstance(pending.get("members"), list)
        and all(_is_archive_name(path, name) for name in pending["members"])
    ):
        manifest["pending"] = {
            "target": pending["target"],
            "mark": pending["mark"],
            "members": list(pending["members"]),
        }
    return manifest


def _save_retention_manifest(path: Path, manifest: Mapping[str, Any]) -> None:
    directory = checkpoint_dir(path)
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise OSError("process_event_checkpoint_dir_invalid")
    payload = json.dumps(
        {
            "schema_id": _RETENTION_SCHEMA_ID,
            "compacted": manifest["compacted"],
            "pending": manifest["pending"],
            "order": manifest.get("order", {}),
            "deferred": manifest.get("deferred", {}),
            "summarized": manifest.get("summarized", {}),
            "held": manifest.get("held", {}),
        },
        ensure_ascii=True,
        sort_keys=True,
    ).encode("ascii")
    if len(payload) > _RETENTION_MANIFEST_MAX_BYTES:
        raise ValueError("process_event_retention_manifest_too_large")
    temporary = directory / f".retention.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    published = False
    try:
        with os.fdopen(os.open(temporary, flags, 0o600), "wb") as handle:
            chmod_fd(handle.fileno(), 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(temporary, _retention_manifest_path(path))
        published = True
    finally:
        if not published:
            try:
                temporary.unlink()
            except OSError:
                pass


_PENDING_MEMBERS_LOCK = threading.Lock()
_PENDING_MEMBERS_MAX_LEDGERS = 8
# manifest path -> (manifest stat signature, (target, mark, members) | None)
_PENDING_MEMBERS: OrderedDict[
    str,
    tuple[tuple[int, int, int, int], tuple[str, tuple[int, int], frozenset[str]] | None],
] = OrderedDict()


def _pending_merge_members(path: Path) -> frozenset[str]:
    """Archive names whose rows already live in a published merge target.

    A merge publishes its target before it retires the older members; until
    the retire finishes (a crash, or a member that cannot be truncated yet)
    those members would show every row twice. Readers skip them exactly while
    the manifest's pending target still carries the published mark. The
    parsed pending record is cached per manifest stat, so the common call
    costs one ``lstat`` (two while a merge is pending)."""

    manifest_path = _retention_manifest_path(path)
    try:
        info = manifest_path.lstat()
    except OSError:
        return frozenset()
    signature = (
        int(info.st_dev),
        int(info.st_ino),
        int(info.st_size),
        int(info.st_mtime_ns),
    )
    key = str(manifest_path)
    with _PENDING_MEMBERS_LOCK:
        cached = _PENDING_MEMBERS.get(key)
        if cached is not None:
            _PENDING_MEMBERS.move_to_end(key)
    if cached is not None and cached[0] == signature:
        entry = cached[1]
    else:
        pending = _load_retention_manifest(path)["pending"]
        entry = (
            None
            if pending is None
            else (
                pending["target"],
                (pending["mark"][0], pending["mark"][1]),
                frozenset(pending["members"]),
            )
        )
        with _PENDING_MEMBERS_LOCK:
            _PENDING_MEMBERS[key] = (signature, entry)
            _PENDING_MEMBERS.move_to_end(key)
            while len(_PENDING_MEMBERS) > _PENDING_MEMBERS_MAX_LEDGERS:
                _PENDING_MEMBERS.popitem(last=False)
    if entry is None:
        return frozenset()
    target, mark, members = entry
    try:
        current = _archive_mark(path.with_name(target))
    except OSError:
        return frozenset()
    return members if (current[0], current[1]) == mark else frozenset()


def _parse_ledger_line(raw: bytes) -> dict[str, Any] | None:
    try:
        row = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    return row if isinstance(row, dict) else None


def _open_archive(source: Path) -> Any:
    """Open one archive for reading, refusing anything but the regular file
    ``lstat`` saw (no symlink is ever followed, no device or FIFO opened)."""

    info = source.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("process_event_archive_not_regular")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(source, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or _identity_of(opened) != _identity_of(info):
            raise OSError("process_event_archive_changed")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


@dataclass
class _CompactionPlan:
    """What compacting ``sources``, read in order as one stream, does."""

    drop: set[tuple[int, int]]
    # Survivor position -> the ``collapsed_count`` it must carry.
    collapsed: dict[tuple[int, int], int]
    kept_bytes: int
    # Rows in non-decreasing ``_merge_order_key`` order, and its first/last key.
    ordered: bool
    bounds: list[str]


def _duplicate_lines(sources: Sequence[Path]) -> _CompactionPlan:
    """Plan the compaction of ``sources`` read in order: drop all but the
    last ``_COMPACTION_KEEP_RUN`` rows of each run of one request's
    consecutive rows that are identical except ``timestamp`` (and
    ``collapsed_count``), moving each dropped row's weight onto the next row
    of its run. Rows without a request id, and unparsable lines, are kept."""

    # request -> (snapshot digest, live run members as
    #             [position, line bytes, collapsed_count read, weight])
    runs: dict[str, tuple[bytes, list[list[Any]]]] = {}
    plan = _CompactionPlan(drop=set(), collapsed={}, kept_bytes=0, ordered=True, bounds=[])
    first: str | None = None
    last: str | None = None

    def settle(members: list[list[Any]]) -> None:
        for position, _length, original, weight in members:
            if weight != original:
                plan.collapsed[position] = weight
                plan.kept_bytes += _COLLAPSED_FIELD_MAX_BYTES

    for source_index, source in enumerate(sources):
        with _open_archive(source) as handle:
            for line_index, raw in enumerate(handle):
                length = len(raw) if raw.endswith(b"\n") else len(raw) + 1
                plan.kept_bytes += length
                row = _parse_ledger_line(raw)
                if row is None:
                    continue
                order_key = _merge_order_key(row)
                if last is not None and order_key < last:
                    plan.ordered = False
                first = order_key if first is None else first
                last = order_key
                key = _row_request_key(row)
                if key is None:
                    continue
                own = _collapsed_count(row)
                member = [(source_index, line_index), length, own, own]
                digest = _snapshot_digest(row)
                run = runs.get(key)
                if run is not None and run[0] == digest:
                    members = run[1]
                    members.append(member)
                    if len(members) > _COMPACTION_KEEP_RUN:
                        position, dropped_length, _original, weight = members.pop(0)
                        plan.drop.add(position)
                        plan.kept_bytes -= dropped_length
                        members[0][3] += 1 + weight
                else:
                    if run is not None:
                        settle(run[1])
                    runs[key] = (digest, [member])
    for _digest, members in runs.values():
        settle(members)
    _set_order_bounds(plan, first, last)
    return plan


def _set_order_bounds(plan: _CompactionPlan, first: str | None, last: str | None) -> None:
    """Record the first/last merge keys a plan keeps (an order key longer than
    the manifest records makes the order unknown)."""

    if first is not None and last is not None:
        if (
            len(first) > _RETENTION_ORDER_KEY_MAX_CHARS
            or len(last) > _RETENTION_ORDER_KEY_MAX_CHARS
        ):
            plan.ordered = False  # unrecordable: treated as unknown order
        plan.bounds = [first, last]


def _write_compacted(
    path: Path,
    sources: Sequence[Path],
    drop: set[tuple[int, int]],
    collapsed: Mapping[tuple[int, int], int] | None = None,
) -> Path:
    """Write ``sources`` in order, minus ``drop`` and with each ``collapsed``
    survivor's count recorded, to a new 0600 temporary beside the ledger (its
    leading dot keeps it out of ``ledger_paths``)."""

    collapsed = collapsed or {}
    temporary = path.with_name(
        f".{path.name}.compact.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        with os.fdopen(os.open(temporary, flags, 0o600), "wb") as handle:
            chmod_fd(handle.fileno(), 0o600)
            for source_index, source in enumerate(sources):
                with _open_archive(source) as reader:
                    for line_index, raw in enumerate(reader):
                        position = (source_index, line_index)
                        if position in drop:
                            continue
                        count = collapsed.get(position)
                        row = None if count is None else _parse_ledger_line(raw)
                        if row is not None and count is not None:
                            row[COLLAPSED_COUNT_FIELD] = count
                            raw = (
                                json.dumps(row, ensure_ascii=False, sort_keys=True)
                                + "\n"
                            ).encode("utf-8")
                        # A member's unterminated tail must not swallow the
                        # next member's first row once they are concatenated.
                        handle.write(raw if raw.endswith(b"\n") else raw + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    return temporary


def _publish_compacted(temporary: Path, target: Path) -> None:
    try:
        atomic_replace(temporary, target)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _retire_member(member: Path) -> bool:
    """Empty, then unlink, one merged-away archive. Truncation is what removes
    its rows (it works while a reader holds the file open); an empty archive
    whose unlink failed holds no rows and is merged away by a later pass.

    Only the regular file itself is ever truncated: a symlink (or any other
    non-regular entry) under an archive name is unlinked, never followed.
    Readers never list a non-regular entry, so it holds no ledger rows and
    counts as retired even when its name cannot be removed (a directory)."""

    try:
        info = os.lstat(member)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        try:
            member.unlink()
        except OSError:
            pass
        return True
    flags = os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(member, flags)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or _identity_of(opened) != _identity_of(info):
            return False
        os.ftruncate(fd, 0)
    except OSError:
        return False
    finally:
        os.close(fd)
    try:
        member.unlink()
    except OSError:
        pass
    return True


def _finish_pending_merge(path: Path, manifest: dict[str, Any]) -> bool:
    """Complete a merge whose publish happened; ``False`` while a member
    still cannot be retired (no further retention work runs until it is,
    and readers keep skipping the members meanwhile)."""

    pending = manifest["pending"]
    if pending is None:
        return True
    try:
        mark: list[int] | None = _archive_mark(path.with_name(pending["target"]))
    except OSError:
        mark = None
    if mark != pending["mark"]:
        # The publish never happened, so the members are still the only copy.
        manifest["pending"] = None
        return True
    retired = True
    for name in pending["members"]:
        member = path.with_name(name)
        try:
            member.lstat()
        except FileNotFoundError:
            manifest["compacted"].pop(name, None)
            manifest["order"].pop(name, None)
            continue
        except OSError:
            retired = False
            continue
        if _retire_member(member):
            _count_retention("archives_removed")
            manifest["compacted"].pop(name, None)
            manifest["order"].pop(name, None)
        else:
            retired = False
    if retired:
        manifest["pending"] = None
    return retired


def _remove_orphan_compactions(path: Path) -> None:
    horizon = time.time() - _RETENTION_ORPHAN_SECONDS
    for orphan in path.parent.glob(f".{path.name}.compact.*.tmp"):
        try:
            info = orphan.lstat()
            if info.st_mtime < horizon:
                orphan.unlink()
        except OSError:
            pass


def _enforce_archive_retention(
    path: Path, *, max_archive_bytes: int, merge_bytes: int
) -> None:
    """Apply archive retention after a rotation; never fails the append that
    triggered it (a failure is counted and retried by the next rotation)."""

    try:
        _apply_archive_retention(
            path, max_archive_bytes=max_archive_bytes, merge_bytes=merge_bytes
        )
    except (OSError, ValueError, RecursionError):
        _count_retention("failed")


def enforce_archive_retention(
    path: Path,
    *,
    max_archive_bytes: int = ARCHIVE_LEDGER_MAX_BYTES,
    merge_bytes: int = ACTIVE_LEDGER_MAX_BYTES,
    max_history_bytes: int | None = None,
    max_age_seconds: float | None = None,
) -> bool:
    """One bounded retention pass outside a rotation, under the single-writer
    append lock: a periodic janitor drains a backlog (and summarizes archives
    with the registered policy) even in a process that never rotates.
    ``max_history_bytes`` / ``max_age_seconds`` additionally delete whole
    rotated segments, oldest first, while the rotated history is over that
    many bytes or a segment is older than that (NF-2026-02921); an invalid
    bound raises ``ValueError`` naming it.
    ``False`` when there is no rotated history or no step was due; a failure
    is counted, never raised (a held append lock raises ``TimeoutError``)."""

    if max_history_bytes is not None and (
        type(max_history_bytes) is not int or max_history_bytes < 0
    ):
        raise ValueError("process_event_history_bytes_invalid")
    if max_age_seconds is not None and not (
        isinstance(max_age_seconds, (int, float))
        and not isinstance(max_age_seconds, bool)
        and max_age_seconds > 0
    ):
        raise ValueError("process_event_history_age_invalid")
    if not any(item != path for item in ledger_paths(path)):
        return False
    with _append_lock(path):
        # NF-2026-03265: the merge/compaction is a long holder, so it alone
        # records itself; a waiter's timeout then names it.
        holder_lock = Path(f"{path}.append.lock")
        record_lock_holder(holder_lock, caller_function="enforce_archive_retention")
        try:
            return _apply_archive_retention(
                path,
                max_archive_bytes=max_archive_bytes,
                merge_bytes=merge_bytes,
                max_history_bytes=max_history_bytes,
                max_age_seconds=max_age_seconds,
            )
        except (OSError, ValueError, RecursionError):
            _count_retention("failed")
            return False
        finally:
            clear_lock_holder(holder_lock)


def _ordered_chain(order: Mapping[str, list[str]], group: Sequence[Path]) -> bool:
    """True when every member's rows are known to be in merge-key order and
    each member's last key precedes the next member's first."""

    previous: str | None = None
    for member in group:
        bounds = order.get(member.name)
        if bounds is None:
            return False
        if not bounds:
            continue
        if previous is not None and bounds[0] < previous:
            return False
        previous = bounds[1]
    return True


def _record_order(manifest: dict[str, Any], name: str, plan: _CompactionPlan) -> None:
    if plan.ordered:
        manifest["order"][name] = list(plan.bounds)
    else:
        manifest["order"].pop(name, None)


def _merge_archives(
    path: Path,
    manifest: dict[str, Any],
    group: Sequence[Path],
    *,
    spill: bool,
    summarized: bool = False,
) -> bool:
    """Merge ``group`` (adjacent, oldest first) into its newest member's name;
    ``False`` when a spill makes the merge unsafe (nothing was written).
    ``summarized``: every member is a summary (NF-2026-02749); the target is
    summarized again as a whole by a later step (a request's rows that were
    each the last of their own archive collapse there), and the retired and
    rewritten names' indexes go once the retire finishes."""

    plan = _duplicate_lines(group)
    if spill and not plan.ordered:
        return False
    temporary = _write_compacted(path, group, plan.drop, plan.collapsed)
    try:
        manifest["pending"] = {
            "target": group[-1].name,
            "mark": _archive_mark(temporary),
            "members": [member.name for member in group[:-1]],
        }
        _save_retention_manifest(path, manifest)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    _publish_compacted(temporary, group[-1])
    _count_retention("merged")
    _count_retention("rows_dropped", len(plan.drop))
    manifest["compacted"][group[-1].name] = _archive_mark(group[-1])
    for member in group:
        manifest.setdefault("deferred", {}).pop(member.name, None)
        manifest.setdefault("summarized", {}).pop(member.name, None)
        manifest.setdefault("held", {}).pop(member.name, None)
    _record_order(manifest, group[-1].name, plan)
    finished = _finish_pending_merge(path, manifest)
    _save_retention_manifest(path, manifest)
    if summarized and finished:
        _retire_archive_indexes(path, {member.name for member in group})
    return True


def _compact_archive(
    path: Path,
    manifest: dict[str, Any],
    archive: Path,
    older: Path | None,
    *,
    spill: bool,
    merge_bytes: int,
) -> None:
    """One step for an archive not compacted yet: merge it into its older
    compacted neighbour when the result fits one active file, otherwise
    compact it in place. While a spill exists an archive not in merge-key
    order is only recorded, never rewritten."""

    plan = _duplicate_lines([archive])
    _record_order(manifest, archive.name, plan)
    if (
        older is not None
        and _archive_mark(older)[0] + plan.kept_bytes <= merge_bytes
        and (not spill or _ordered_chain(manifest["order"], [older, archive]))
        and _merge_archives(path, manifest, [older, archive], spill=spill)
    ):
        return
    deferred = manifest.setdefault("deferred", {})
    if spill and not plan.ordered:
        _count_retention("skipped_spill")
        # Deferred, not compacted: retried once the spill is gone.
        deferred[archive.name] = _archive_mark(archive)
        return
    if plan.drop:
        _publish_compacted(
            _write_compacted(path, [archive], plan.drop, plan.collapsed), archive
        )
        _count_retention("compacted")
        _count_retention("rows_dropped", len(plan.drop))
    deferred.pop(archive.name, None)
    manifest["compacted"][archive.name] = _archive_mark(archive)


# --- Terminal-request archive summaries (NF-2026-02749) ----------------------
#
# Compaction drops pure duplicates only, so a ledger whose old rows are
# distinct stayed over budget (measured: 42 archives / 2.1 GB, plus 430 MB of
# checkpoints). With a terminal-request oracle registered for the ledger
# (``register_archive_summary``; the task store's is
# ``task_retention.register_process_ledger_summary``), a compacted archive
# beyond the budget, older than the window and whose every request is terminal
# is summarized in place. Only rows are removed, never rewritten (except a
# ``collapsed_count``): per partition (request_id, task_id, event_kind,
# event_type), the last row carrying each top-level field stays, and so does
# every closure row (``CLOSURE_EVENT_STATES``), every row that is not a plain
# snapshot (``_skippable_snapshot``: errors and failure states) and every row
# without a request id.
#
# Why every fold is unchanged: a merge or replace fold keyed by request_id or
# task_id, under any skip set and any keep/drop fields, takes each field of a
# key from the LAST folded row of that key that carries it (replace: the last
# folded row, which carries some field). That row is the last carrier of the
# field in its partition, because a later one would share its key and kind
# and be folded later, so it is kept. Dropped rows add their weight to a kept
# row of their request that is neither a closure row nor the last of its
# partition (``_summary_plan``), so ``persisted_row_count`` (the launcher's
# ``event_count``), its status and ``closure_events`` are unchanged and no
# row a reader shows verbatim gains ``collapsed_count``. A summary of an
# ordered archive stays ordered, so a spill
# never changes ``iter_events``' merge (an unordered one waits, as above).
#
# Fail closed: a request whose rows name no task id, an oracle error, or any
# request the oracle does not report terminal holds the archive byte-
# unchanged and out of every merge; it is rechecked after
# ``_SUMMARY_RECHECK_SECONDS``. Age is read from the rotation stamp in the
# archive's name (a rewrite resets mtime); an unparsable name is never old
# enough. Summarized neighbours are then merged by the pending /
# ``_retire_member`` protocol above, and once a rewrite or retire is published
# the key indexes and checkpoints naming that archive are unlinked (they
# could only be rejected and rebuilt).
#
# The forced fold (NF-2026-02791). Held archives were kept verbatim forever:
# one request stuck in ``starting`` (or any request the oracle cannot call
# terminal, or a process that never registered an oracle) kept a whole
# archive, so history grew past ``max_archive_bytes`` without limit (measured:
# 1076 MiB against a 384 MiB bound) and every reader fallback that streams
# all archives paid for it. The summary's exactness argument above never used
# terminality: a row appended later folds after every archived row, so
# keeping the last carrier of each field per partition is exact for live
# requests too. So once no ordinary step is due and the rotated history is
# still over ``max_archive_bytes`` (``_fold_step``), the OLDEST archive not
# folded at its current mark is summarized without oracle, task or age gate;
# when the two oldest are both folded they are merged (beyond ``merge_bytes``
# if need be: one step still reads two archives) and the merged target is
# folded again, which collapses a request's rows spread over both. The fold
# is recorded in the manifest's ``summarized`` table at the archive's mark,
# so a pass over an unchanged, folded set reads and rewrites nothing (an
# archive already folded at its mark is never rewritten again) and every
# untouched archive keeps its checkpoint and key index. What a fold cannot
# drop -- one latest row per partition and field, closure, error and
# failure rows, rows without a request id -- is the floor: a single folded
# archive still above the bound stops the fold and is counted ``over_budget``.
# Beside a spill only archives known to be ordered are folded, as above.
# Every reader fallback (``iter_events``, ``_iter_events_containing``)
# streams the rotated archives, so once retention drains it reads at most
# ``max_archive_bytes`` of them (plus that floor) instead of all history.

ARCHIVE_SUMMARY_MIN_AGE_SECONDS = 24 * 60 * 60
_SUMMARY_RECHECK_SECONDS = 60 * 60
# The fold key fields a summary is exact for: rows are partitioned by their
# values (stringified as the folds key them) plus event_kind/event_type.
_SUMMARY_KEY_FIELDS = ("request_id", "task_id")
_SUMMARY_POLICY_MAX_LEDGERS = 8
_ARCHIVE_STAMP = re.compile(r"\.(\d{8}T\d{6}\.\d{6})Z\.")
_CHECKPOINT_FILE_NAME = re.compile(r"[0-9a-f]{32}\.json")

# ``{request_id: task ids its rows name}`` -> the terminal request ids, or
# ``None`` when that cannot be decided.
TerminalRequestOracle = Callable[
    [Mapping[str, frozenset[str]]], "frozenset[str] | None"
]


@dataclass(frozen=True)
class ArchiveSummaryPolicy:
    """Who decides that a request is terminal, and how old an archive must
    be (by its rotation stamp) before it may be summarized."""

    oracle: TerminalRequestOracle
    min_age_seconds: float = ARCHIVE_SUMMARY_MIN_AGE_SECONDS


_SUMMARY_POLICY_LOCK = threading.Lock()
_SUMMARY_POLICIES: OrderedDict[str, ArchiveSummaryPolicy] = OrderedDict()


def register_archive_summary(
    path: Path,
    oracle: TerminalRequestOracle,
    *,
    min_age_seconds: float = ARCHIVE_SUMMARY_MIN_AGE_SECONDS,
) -> None:
    """Let this process's rotations of ``path`` summarize archives whose
    every request ``oracle`` reports terminal. Process-local, bounded to the
    ``_SUMMARY_POLICY_MAX_LEDGERS`` most recently registered ledgers."""

    if not min_age_seconds >= 0:
        raise ValueError("process_event_summary_min_age_invalid")
    key = str(path.resolve(strict=False))
    with _SUMMARY_POLICY_LOCK:
        _SUMMARY_POLICIES[key] = ArchiveSummaryPolicy(oracle, float(min_age_seconds))
        _SUMMARY_POLICIES.move_to_end(key)
        while len(_SUMMARY_POLICIES) > _SUMMARY_POLICY_MAX_LEDGERS:
            _SUMMARY_POLICIES.popitem(last=False)


def unregister_archive_summary(path: Path) -> None:
    """Stop summarizing ``path``'s archives in this process."""

    with _SUMMARY_POLICY_LOCK:
        _SUMMARY_POLICIES.pop(str(path.resolve(strict=False)), None)


def _summary_policy(path: Path) -> ArchiveSummaryPolicy | None:
    with _SUMMARY_POLICY_LOCK:
        return _SUMMARY_POLICIES.get(str(path.resolve(strict=False)))


def _archive_rotated_at(name: str) -> float | None:
    """The rotation time ``_rotate`` stamped into an archive name, or ``None``."""

    match = _ARCHIVE_STAMP.search(name)
    if match is None:
        return None
    try:
        stamp = datetime.strptime(match.group(1), "%Y%m%dT%H%M%S.%f")
    except ValueError:
        return None
    return stamp.replace(tzinfo=timezone.utc).timestamp()


def _is_closure_row(row: Mapping[str, Any]) -> bool:
    state = row.get("state")
    return isinstance(state, str) and state in CLOSURE_EVENT_STATES


def _summary_partition(row: Mapping[str, Any]) -> tuple[str, ...]:
    return (
        *(str(row.get(name) or "") for name in _SUMMARY_KEY_FIELDS),
        str(row.get("event_kind") or ""),
        str(row.get("event_type") or ""),
    )


def _summary_keep(
    archive: Path, policy: ArchiveSummaryPolicy | None
) -> set[int] | None:
    """Line indexes of ``archive``'s request rows a summary keeps, or ``None``
    when the archive must be held (see the section comment). ``policy=None``
    is the forced fold (NF-2026-02791): the same rows are kept whatever the
    requests' states, so it is never held."""

    carriers: dict[tuple[str, ...], dict[str, int]] = {}
    keep: set[int] = set()
    tasks: dict[str, set[str]] = {}
    with _open_archive(archive) as handle:
        for line_index, raw in enumerate(handle):
            row = _parse_ledger_line(raw)
            if row is None:
                continue
            request = _row_request_key(row)
            if request is None:
                continue
            task = row.get("task_id")
            named = tasks.setdefault(request, set())
            if isinstance(task, str) and task:
                named.add(task)
            if not _skippable_snapshot(row) or _is_closure_row(row):
                keep.add(line_index)
            last = carriers.setdefault(_summary_partition(row), {})
            for name in row:
                if name != COLLAPSED_COUNT_FIELD:
                    last[name] = line_index
    if policy is None:
        for last in carriers.values():
            keep.update(last.values())
        return keep
    # No request at all is no evidence of terminality: held, never vacuous.
    if not tasks or not all(tasks.values()):
        return None
    try:
        terminal = policy.oracle(
            {request: frozenset(named) for request, named in tasks.items()}
        )
    except Exception:  # noqa: BLE001 -- any oracle failure holds the archive
        return None
    if terminal is None or any(request not in terminal for request in tasks):
        return None
    for last in carriers.values():
        keep.update(last.values())
    return keep


def _summary_plan(archive: Path, keep: set[int]) -> _CompactionPlan:
    """Drop every request row of ``archive`` outside ``keep``.

    A request's dropped weight lands on its first kept row that is neither a
    closure row nor the last row of its partition: readers that show a row
    verbatim show the latest one of a kind (the status tail, the latest
    ``runtime_notice``, ``closure_events``), so none of those ever carries
    ``collapsed_count`` (compaction keeps two rows of a run for the same
    reason). When no such row is kept, the request's latest dropped row --
    never the last of its partition -- is kept to carry it: one more original
    row, in ledger order, before the kept last carriers of every field it
    holds, so it changes no fold. The merge-order bounds cover every row (any
    subset of them is as ordered)."""

    plan = _CompactionPlan(drop=set(), collapsed={}, kept_bytes=0, ordered=True, bounds=[])
    weights: dict[str, int] = {}
    partition_last: dict[tuple[str, ...], int] = {}
    # request -> [(line, own count, partition)] of its kept non-closure rows
    candidates: dict[str, list[tuple[int, int, tuple[str, ...]]]] = {}
    # request -> (line, own count, length) of its latest dropped row
    latest_dropped: dict[str, tuple[int, int, int]] = {}
    first: str | None = None
    last: str | None = None
    with _open_archive(archive) as handle:
        for line_index, raw in enumerate(handle):
            length = len(raw) if raw.endswith(b"\n") else len(raw) + 1
            row = _parse_ledger_line(raw)
            if row is not None:
                order_key = _merge_order_key(row)
                if last is not None and order_key < last:
                    plan.ordered = False
                first = order_key if first is None else first
                last = order_key
            request = None if row is None else _row_request_key(row)
            if row is None or request is None:
                plan.kept_bytes += length
                continue
            own = _collapsed_count(row)
            partition = _summary_partition(row)
            partition_last[partition] = line_index
            if line_index not in keep:
                plan.drop.add((0, line_index))
                weights[request] = weights.get(request, 0) + 1 + own
                latest_dropped[request] = (line_index, own, length)
                continue
            plan.kept_bytes += length
            if not _is_closure_row(row):
                candidates.setdefault(request, []).append((line_index, own, partition))
    for request, weight in weights.items():
        anchor = next(
            (
                (line_index, own)
                for line_index, own, partition in candidates.get(request, ())
                if partition_last[partition] != line_index
            ),
            None,
        )
        if anchor is None:
            line_index, own, length = latest_dropped[request]
            plan.drop.discard((0, line_index))
            plan.kept_bytes += length
            weight -= 1 + own
            anchor = (line_index, own)
        if weight:
            plan.collapsed[(0, anchor[0])] = anchor[1] + weight
            plan.kept_bytes += _COLLAPSED_FIELD_MAX_BYTES
    _set_order_bounds(plan, first, last)
    return plan


def _checkpoint_names_any(target: Path, names: set[str]) -> bool:
    """True when checkpoint ``target``'s header covers one of ``names``."""

    try:
        if not stat.S_ISREG(target.lstat().st_mode):
            return False
        with target.open("rb") as handle:
            header = json.loads(handle.readline(_CHECKPOINT_HEADER_MAX_BYTES + 1))
    except (OSError, ValueError, RecursionError):
        return False
    covers = header.get("covers") if isinstance(header, dict) else None
    return isinstance(covers, list) and any(
        isinstance(entry, list)
        and bool(entry)
        and isinstance(entry[0], str)
        and entry[0] in names
        for entry in covers
    )


def _retire_archive_indexes(path: Path, names: Iterable[str]) -> None:
    """Unlink the key indexes and archive checkpoints naming any of ``names``
    (archives just rewritten or retired). Best effort: a file left behind is
    still rejected by its own coverage check, never served."""

    retired = set(names)
    try:
        candidates = list(checkpoint_dir(path).iterdir())
    except OSError:
        return
    for candidate in candidates:
        name = candidate.name
        if name.endswith(_KEY_INDEX_SUFFIX):
            stale = name.rsplit(".", 2)[0] in retired
        elif _CHECKPOINT_FILE_NAME.fullmatch(name):
            stale = _checkpoint_names_any(candidate, retired)
        else:
            continue
        if stale:
            try:
                candidate.unlink()
            except OSError:
                pass


def _summary_due(
    manifest: dict[str, Any],
    archive: Path,
    mark: list[int],
    policy: ArchiveSummaryPolicy,
    *,
    spill: bool,
) -> bool:
    if spill and archive.name not in manifest["order"]:
        return False  # not known to be ordered: waits for a spill-free rotation
    rotated = _archive_rotated_at(archive.name)
    now = time.time()
    if rotated is None or now - rotated < policy.min_age_seconds:
        return False
    held = manifest.setdefault("held", {}).get(archive.name)
    return not (
        held is not None
        and held[:2] == mark
        and now - held[2] < _SUMMARY_RECHECK_SECONDS
    )


def _summarize_archive(
    path: Path,
    manifest: dict[str, Any],
    archive: Path,
    policy: ArchiveSummaryPolicy | None,
) -> None:
    """One step: summarize ``archive`` in place, or record it as held.
    ``policy=None`` is the forced fold (NF-2026-02791): never held."""

    held: dict[str, list[int]] = manifest.setdefault("held", {})
    keep = _summary_keep(archive, policy)
    if keep is None:
        held[archive.name] = [*_archive_mark(archive), int(time.time())]
        _count_retention("summary_held")
        return
    plan = _summary_plan(archive, keep)
    if plan.drop:
        _publish_compacted(
            _write_compacted(path, [archive], plan.drop, plan.collapsed), archive
        )
        _count_retention("summarized" if policy is not None else "folded")
        _count_retention("rows_dropped", len(plan.drop))
    mark = _archive_mark(archive)
    held.pop(archive.name, None)
    manifest["compacted"][archive.name] = mark
    manifest.setdefault("summarized", {})[archive.name] = mark
    _record_order(manifest, archive.name, plan)
    if plan.drop:
        _retire_archive_indexes(path, {archive.name})


def _retention_step(
    path: Path,
    manifest: dict[str, Any],
    *,
    max_archive_bytes: int,
    merge_bytes: int,
    policy: ArchiveSummaryPolicy | None = None,
) -> bool:
    """Run the oldest pending retention step; ``False`` when none is due.

    With a summary ``policy`` an archive merges only once summarized (a held
    archive is never rewritten) and compaction never merges on its own. When
    no such step is due and the history is still over ``max_archive_bytes``,
    the oldest archives are folded whatever their requests' states
    (``_fold_step``, NF-2026-02791)."""

    segments = [item for item in ledger_paths(path) if item != path]
    archives = [item for item in segments if not _is_spill(path, item)]
    spill = len(archives) != len(segments)
    all_marks = [_archive_mark(item) for item in archives]
    sizes = [mark[0] for mark in all_marks]
    kept_bytes = 0
    split = len(archives)
    while split and kept_bytes + sizes[split - 1] <= max_archive_bytes:
        split -= 1
        kept_bytes += sizes[split]
    dropped = archives[:split]
    compacted: dict[str, list[int]] = manifest["compacted"]
    deferred: dict[str, list[int]] = manifest.setdefault("deferred", {})
    summarized: dict[str, list[int]] = manifest.setdefault("summarized", {})
    marks = all_marks[:split]
    done = [
        compacted.get(item.name) == mark for item, mark in zip(dropped, marks)
    ]
    mergeable = [
        policy is None or summarized.get(item.name) == mark
        for item, mark in zip(dropped, marks)
    ]
    for position, archive in enumerate(dropped):
        if not done[position]:
            if spill and deferred.get(archive.name) == marks[position]:
                # Recorded beside a spill and left byte-identical; it is
                # compacted once the spill is gone. Never a merge member.
                continue
            older = (
                dropped[position - 1]
                if position and done[position - 1] and policy is None
                else None
            )
            _compact_archive(
                path, manifest, archive, older, spill=spill, merge_bytes=merge_bytes
            )
            return True
        if not mergeable[position]:
            assert policy is not None
            if _summary_due(manifest, archive, marks[position], policy, spill=spill):
                _summarize_archive(path, manifest, archive, policy)
                return True
            continue
        # Greedy: the oldest run of adjacent compacted archives that fits one
        # active file is merged; a lone one moves the window on.
        group = [archive]
        group_bytes = sizes[position]
        for offset in range(position + 1, len(dropped)):
            if (
                not done[offset]
                or not mergeable[offset]
                or group_bytes + sizes[offset] > merge_bytes
            ):
                break
            group.append(dropped[offset])
            group_bytes += sizes[offset]
        if len(group) < 2:
            continue
        if spill and not _ordered_chain(manifest["order"], group):
            continue
        if _merge_archives(
            path,
            manifest,
            group,
            spill=spill,
            summarized=policy is not None
            or all(summarized.get(item.name) is not None for item in group),
        ):
            return True
    return _fold_step(path, manifest, archives, all_marks, spill=spill,
                      max_archive_bytes=max_archive_bytes, merge_bytes=merge_bytes)


def _fold_step(
    path: Path,
    manifest: dict[str, Any],
    archives: Sequence[Path],
    marks: Sequence[list[int]],
    *,
    spill: bool,
    max_archive_bytes: int,
    merge_bytes: int,
) -> bool:
    """The last-resort step (NF-2026-02791): ``True`` when it folded or
    merged one archive. See the section comment above. A merge never grows
    past ``merge_bytes``, so one step rewrites at most one active file's
    worth even when the folded history alone stays over the bound."""

    if sum(mark[0] for mark in marks) <= max_archive_bytes:
        return False
    summarized: dict[str, list[int]] = manifest.setdefault("summarized", {})
    for position, archive in enumerate(archives):
        if spill and archive.name not in manifest["order"]:
            return False  # not known to be ordered: waits for a spill-free rotation
        if summarized.get(archive.name) != marks[position]:
            _summarize_archive(path, manifest, archive, None)
            return True
        following = position + 1
        if (
            following < len(archives)
            and summarized.get(archives[following].name) == marks[following]
            and marks[position][0] + marks[following][0] <= merge_bytes
        ):
            group = [archive, archives[following]]
            if spill and not _ordered_chain(manifest["order"], group):
                return False
            return _merge_archives(path, manifest, group, spill=spill, summarized=True)
    return False


# --- Whole-segment deletion (NF-2026-02921) ----------------------------------
#
# Compaction, summaries and the forced fold only ever remove rows, so a
# history of distinct rows stayed over budget for good (measured: 28 rotated
# segments, 940 MB against a 384 MiB bound; on another install a 950 MB
# history made launch and status block the MCP server for minutes). A janitor
# pass (``enforce_archive_retention`` given ``max_history_bytes`` and/or
# ``max_age_seconds``; task hygiene passes ``ARCHIVE_LEDGER_MAX_BYTES`` and
# the repository's ``logs_days``) therefore deletes whole rotated segments,
# oldest first, while the rotated history is over ``max_history_bytes`` or
# the segment is older than ``max_age_seconds``. A segment's age is its
# rotation stamp (``_archive_rotated_at``): it was rotated after its newest
# row was appended and a merge keeps its newest member's name, so the stamp
# bounds the newest row from above; an unparsable name is never old enough.
#
# Deletion only removes an oldest prefix (history stays one contiguous suffix
# ending at the active file), never touches a spill or the active file, and
# never runs while a merge is pending: the pending target holds its hidden
# members' rows, and deleting it would make ``_finish_pending_merge`` read
# the members as the only copy and show them again. Each segment is emptied,
# then unlinked (``_retire_member``); a crash between two segments leaves a
# shorter prefix the next pass continues, a segment whose retire fails stops
# the pass, and an emptied segment whose unlink failed holds no rows and is
# removed by a later pass. Nothing is ever written to the active file: a
# deleted row is gone, never replayed. Rotations never delete, so their
# status parity with the unbounded history (NF-2026-02443/02791) holds.


def _delete_rotated_history(
    path: Path,
    manifest: dict[str, Any],
    *,
    max_history_bytes: int | None,
    max_age_seconds: float | None,
) -> list[str]:
    """Delete the oldest whole rotated segments (see the section comment);
    returns the deleted names, oldest first."""

    if (max_history_bytes is None and max_age_seconds is None) or manifest[
        "pending"
    ] is not None:
        return []
    archives = [
        item for item in ledger_paths(path) if item != path and not _is_spill(path, item)
    ]
    sizes = [_archive_mark(item)[0] for item in archives]
    remaining = sum(sizes)
    cutoff = None if max_age_seconds is None else time.time() - max_age_seconds
    deleted: list[str] = []
    for archive, size in zip(archives, sizes):
        rotated = _archive_rotated_at(archive.name)
        expired = cutoff is not None and rotated is not None and rotated < cutoff
        over = max_history_bytes is not None and remaining > max_history_bytes
        if not (expired or over or size == 0):
            break
        if not _retire_member(archive):
            break
        remaining -= size
        deleted.append(archive.name)
        for table in ("compacted", "order", "deferred", "summarized", "held"):
            manifest.setdefault(table, {}).pop(archive.name, None)
    if deleted:
        _count_retention("archives_deleted", len(deleted))
        _retire_archive_indexes(path, deleted)
    return deleted


def _apply_archive_retention(
    path: Path,
    *,
    max_archive_bytes: int,
    merge_bytes: int,
    policy: ArchiveSummaryPolicy | None = None,
    max_history_bytes: int | None = None,
    max_age_seconds: float | None = None,
) -> bool:
    """Run at most ``_RETENTION_STEPS_PER_CALL`` retention steps; ``True``
    when one ran or a segment was deleted (more may be due: the next
    rotation continues). ``policy`` defaults to the one registered for
    ``path`` (``register_archive_summary``); without one no archive is
    summarized (NF-2026-02749). ``max_history_bytes`` / ``max_age_seconds``
    first delete whole rotated segments (``_delete_rotated_history``,
    NF-2026-02921); both ``None`` (every rotation) deletes nothing."""

    if policy is None:
        policy = _summary_policy(path)
    manifest = _load_retention_manifest(path)
    before = json.dumps(manifest, sort_keys=True)
    if manifest["pending"] is not None:
        retiring = {manifest["pending"]["target"], *manifest["pending"]["members"]}
        finished = _finish_pending_merge(path, manifest)
        _save_retention_manifest(path, manifest)
        if not finished:
            return False
        # A finished merge rewrote its target and retired its members, with
        # or without a summary policy (a forced fold, NF-2026-02791, has none):
        # their indexes and checkpoints could only be rejected and rebuilt.
        _retire_archive_indexes(path, retiring)
    _remove_orphan_compactions(path)
    deleted = _delete_rotated_history(
        path,
        manifest,
        max_history_bytes=max_history_bytes,
        max_age_seconds=max_age_seconds,
    )
    steps = 0
    while steps < _RETENTION_STEPS_PER_CALL and _retention_step(
        path,
        manifest,
        max_archive_bytes=max_archive_bytes,
        merge_bytes=merge_bytes,
        policy=policy,
    ):
        steps += 1
        if manifest["pending"] is not None:
            break  # a member could not be retired; the next rotation retries
    present = {item.name for item in ledger_paths(path)}
    for table in (
        manifest["compacted"],
        manifest["order"],
        manifest.setdefault("deferred", {}),
        manifest.setdefault("summarized", {}),
        manifest.setdefault("held", {}),
    ):
        for name in [name for name in table if name not in present]:
            del table[name]
    if json.dumps(manifest, sort_keys=True) != before:
        _save_retention_manifest(path, manifest)
    # Counted per call that ends above the budget: either work is still due
    # or the history beyond the budget is all distinct rows (or held).
    remaining = sum(
        _archive_mark(item)[0] for item in ledger_paths(path) if item != path
    )
    if remaining > max_archive_bytes:
        _count_retention("over_budget")
    return bool(steps or deleted)


def _iter_ledger_file(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    yield row
    except OSError:
        return


def _json_token(value: str) -> bytes | None:
    """``value`` as the JSON-quoted bytes a ledger line carries for it, or
    ``None`` when JSON would escape it (the raw line then need not contain it)."""

    token = json.dumps(value)
    return token.encode("ascii") if token == f'"{value}"' else None


def _key_token(key: Any) -> bytes | None:
    """The bytes every raw line folded under ``key`` contains, or ``None``.

    The latest-row fold keys a row by ``str(row[key_field])``, so a key a
    number, boolean or container could stringify to has no exact raw token.
    """

    if not isinstance(key, str) or not key or key in ("True", "False") or key[0] in "[{":
        return None
    try:
        float(key)
    except ValueError:
        return _json_token(key)
    return None


# Above this many tokens a per-token substring test costs tokens x line bytes
# per line (a 4096-key request projection would be thousands of scans per
# row), so the line's JSON string literals are matched against a set instead.
_MANY_TOKENS = 16
# One complete JSON string literal. Scanning a valid JSON line left to right
# meets only real openers (nothing outside a string contains a quote), so the
# literals found are exactly the line's strings and an exact token -- a string
# JSON writes without escapes -- is in the line iff it is one of them.
_JSON_STRING_LITERAL = re.compile(rb'"(?:[^"\\]|\\.)*"', re.DOTALL)


def _token_matcher(tokens: list[bytes]) -> Callable[[bytes], bool]:
    """The one raw-line predicate "holds one of ``tokens``"."""

    if len(tokens) > _MANY_TOKENS:
        wanted = frozenset(tokens)
        return lambda raw_line: any(
            match.group(0) in wanted
            for match in _JSON_STRING_LITERAL.finditer(raw_line)
        )
    return lambda raw_line: any(token in raw_line for token in tokens)


def _rows_containing(lines: Iterable[bytes], tokens: list[bytes]) -> Iterator[dict[str, Any]]:
    """Parse only the raw lines that contain one of ``tokens``."""

    matches = _token_matcher(tokens)
    for raw_line in lines:
        if not matches(raw_line):
            continue
        try:
            row = json.loads(raw_line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            yield row


def _stream_rows_containing(
    ledgers: list[Path], tokens: list[bytes]
) -> Iterator[dict[str, Any]]:
    for ledger in ledgers:
        try:
            with ledger.open("rb") as handle:
                yield from _rows_containing(handle, tokens)
        except OSError:
            continue


def _exact_tokens(tokens: list[bytes | None]) -> list[bytes] | None:
    """``tokens`` when every one is an exact raw token, else ``None``."""

    exact = [token for token in tokens if token is not None]
    return exact if exact and len(exact) == len(tokens) else None


def _iter_events_containing(
    path: Path, tokens: list[bytes | None]
) -> Iterator[dict[str, Any]] | None:
    """``iter_events`` restricted to raw lines containing one of ``tokens``.

    Skipping ``json.loads`` for a line without any token is exact whenever a
    row the caller folds must carry one; a line that merely mentions a token
    inside a string is parsed and judged exactly as before. ``None`` -- no
    tokens, a value JSON would escape, or a spill whose timestamp merge
    reorders lines -- means the caller must use the full ``iter_events``.
    """

    exact = _exact_tokens(tokens)
    ledgers = ledger_paths(path)
    if exact is None or any(_is_spill(path, ledger) for ledger in ledgers):
        return None
    return _stream_rows_containing(ledgers, exact)


def _iter_events_naming(
    path: Path, fields: tuple[str, ...], key_field: str
) -> Iterator[dict[str, Any]]:
    """``iter_events`` restricted to rows whose raw line names a non-key field.

    For a keep-fields merge fold a row that names none of those fields is never
    folded, so the quoted field names are exact tokens (``_iter_events_containing``).
    """

    tokens = [_json_token(name) for name in fields if name != key_field]
    rows = _iter_events_containing(path, tokens)
    return iter_events(path) if rows is None else rows


def iter_events(path: Path) -> Iterator[dict[str, Any]]:
    """Stream valid object rows across rotations without whole-file reads."""

    ledgers = ledger_paths(path)
    if not any(_is_spill(path, ledger) for ledger in ledgers):
        for ledger in ledgers:
            yield from _iter_ledger_file(ledger)
        return

    # Each ordinary ledger is append-ordered and every spill contains one
    # atomically published row. Merge their heads instead of loading the
    # bounded-but-potentially-large ledger history into memory.
    streams = [iter(_iter_ledger_file(ledger)) for ledger in ledgers]
    heap: list[tuple[str, int, int, dict[str, Any]]] = []
    ordinals = [0] * len(streams)
    for index, stream in enumerate(streams):
        try:
            row = next(stream)
        except StopIteration:
            continue
        heapq.heappush(
            heap,
            (_merge_order_key(row), index, 0, row),
        )
    while heap:
        _timestamp, index, _ordinal, row = heapq.heappop(heap)
        yield row
        try:
            following = next(streams[index])
        except StopIteration:
            continue
        ordinals[index] += 1
        heapq.heappush(
            heap,
            (
                _merge_order_key(following),
                index,
                ordinals[index],
                following,
            ),
        )


def _ledger_signatures(path: Path) -> tuple[_FileSignature, ...] | None:
    signatures: list[_FileSignature] = []
    ledgers = ledger_paths(path)
    for ledger in ledgers:
        try:
            info = ledger.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return None
        signatures.append(
            (
                str(ledger.resolve(strict=False)),
                int(info.st_dev),
                int(info.st_ino),
                int(info.st_size),
                int(info.st_mtime_ns),
                int(info.st_ctime_ns),
            )
        )
    return tuple(signatures)


def _active_complete_offset(path: Path, *, size: int) -> int:
    """Return the end of the final complete JSONL row in the active file."""

    if size <= 0:
        return 0
    try:
        with path.open("rb") as handle:
            position = size
            while position > 0:
                start = max(0, position - 64 * 1024)
                handle.seek(start)
                chunk = handle.read(position - start)
                newline = chunk.rfind(b"\n")
                if newline >= 0:
                    return start + newline + 1
                position = start
    except OSError:
        return 0
    return 0


def _merge_latest_row(
    latest: dict[str, dict[str, Any]],
    row: dict[str, Any],
    key_field: str,
    *,
    skip_event_kinds: tuple[str, ...] = (),
    replace: bool = False,
    drop_fields: tuple[str, ...] = (),
    keep_fields: tuple[str, ...] = (),
) -> tuple[str, dict[str, Any] | None] | None:
    """Fold one row into the latest-per-key map.

    ``replace`` selects the launcher's semantics, where the newest row for a
    request IS the state rather than an overlay on the previous one, and
    ``skip_event_kinds`` drops observation rows that are appended alongside the
    lifecycle rows and must never overwrite them. Both are parameters rather
    than a second copy of this projection: the launcher previously reimplemented
    the fold over an uncached full ledger pass, which is how it ended up paying
    1.87 s where the cached projection costs 21 ms.

    ``drop_fields`` removes named keys from the row before it is folded, so a
    field a consumer never reads (e.g. ``packet``) never enters the retained
    projection -- it is stripped before retention, not merely from a returned
    copy.

    ``keep_fields`` is the inverse: only those keys are retained, and a row
    that carries none of them besides ``key_field`` is not folded at all, so
    the projection holds only keys that ever carried a kept field. Every kept
    field still ends with exactly the value the unfiltered fold would hold.
    """

    # A named kind matches ``event_kind`` or ``event_type``: the stateless
    # review-orchestrator rows carry only the latter (NF-2026-02063).
    if skip_event_kinds and (
        str(row.get("event_kind") or "") in skip_event_kinds
        or str(row.get("event_type") or "") in skip_event_kinds
    ):
        return None
    key = str(row.get(key_field) or "")
    if not key:
        return None
    if COLLAPSED_COUNT_FIELD in row:
        # Retention bookkeeping, never event data: no fold may expose it, so
        # a compacted ledger folds exactly as its uncompacted history did.
        row = {k: v for k, v in row.items() if k != COLLAPSED_COUNT_FIELD}
    if keep_fields:
        row = {k: v for k, v in row.items() if k in keep_fields}
        if not any(k != key_field for k in row):
            return None
    if drop_fields:
        row = {k: v for k, v in row.items() if k not in drop_fields}
    previous = latest.get(key)
    latest[key] = dict(row) if replace else {**(previous or {}), **row}
    return key, previous


def _parse_jsonl_lines(lines: Iterable[bytes]) -> Iterator[dict[str, Any]]:
    """Every JSON object among raw ledger ``lines``; any other line is skipped."""

    for raw_line in lines:
        try:
            row = json.loads(raw_line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            yield row


def _parse_complete_jsonl(payload: bytes) -> Iterator[dict[str, Any]]:
    return _parse_jsonl_lines(payload.split(b"\n")[:-1])


class _BoundedActiveRead:
    """The active segment's raw lines from ``start`` up to the size one
    signature observed, from that signature's inode only (NF-2026-02736).

    Bytes appended after the signature are never read, so the fold over these
    lines is the projection AS OF the signature however busy the writers are.
    ``verified`` turns true only once every byte up to the bound came from the
    signed inode (a replaced, rotated-away or truncated file leaves it false);
    ``complete_offset`` is the end of the last newline-terminated line read
    (``start`` when none). ``placements`` -- ``(offset, spill line)`` in merge
    order -- are yielded before the line starting at their offset, exactly
    where ``iter_events``' merge yields them (NF-2026-02748); they never count
    toward ``complete_offset``."""

    def __init__(
        self,
        path: Path,
        signature: _FileSignature,
        *,
        start: int = 0,
        placements: Sequence[tuple[int, bytes]] = (),
    ) -> None:
        self.path = path
        self.signature = signature
        self.start = start
        self.placements = placements
        self.complete_offset = start
        self.verified = False

    def lines(self) -> Iterator[bytes]:
        size = int(self.signature[3])
        placements = self.placements
        spills = 0
        try:
            with self.path.open("rb") as handle:
                opened = os.fstat(handle.fileno())
                if (
                    (int(opened.st_dev), int(opened.st_ino)) != tuple(self.signature[1:3])
                    or int(opened.st_size) < size
                ):
                    return
                consumed = self.start
                if consumed:
                    handle.seek(consumed)
                while consumed < size:
                    line = handle.readline(size - consumed)
                    if not line:
                        return
                    while spills < len(placements) and placements[spills][0] <= consumed:
                        yield placements[spills][1]
                        spills += 1
                    consumed += len(line)
                    if line.endswith(b"\n"):
                        self.complete_offset = consumed
                    yield line
                for _offset, spill_line in placements[spills:]:
                    yield spill_line
                self.verified = True
        except OSError:
            return


def _projection_weight(projection: Any) -> int:
    return int(getattr(projection, "estimated_bytes", 0) or 0)


def _cache_bounded_projection(
    cache: OrderedDict[Any, Any],
    lock: Any,
    cache_key: Any,
    projection: Any,
    max_entries: int,
    *,
    max_bytes: int | None = None,
    on_evict: Callable[[Any, Any], None] | None = None,
) -> bool:
    """Store ``projection`` and evict least-recently-used entries until the
    cache is within ``max_entries`` and, when given, ``max_bytes`` of retained
    ``estimated_bytes``. A single projection heavier than ``max_bytes`` is not
    retained at all (and displaces any stale entry for its key). ``on_evict``,
    when given, is called under ``lock`` with each ``(key, projection)`` the
    cache lets go of, the unretained heavy projection included. Returns
    whether ``projection`` was retained (``False`` only for that oversize
    refusal), so a caller can make refusals visible."""

    with lock:
        if max_bytes is not None and _projection_weight(projection) > max_bytes:
            cache.pop(cache_key, None)
            if on_evict is not None:
                on_evict(cache_key, projection)
            return False
        cache[cache_key] = projection
        cache.move_to_end(cache_key)
        while len(cache) > max_entries or (
            max_bytes is not None
            and len(cache) > 1
            and sum(_projection_weight(item) for item in cache.values()) > max_bytes
        ):
            evicted_key, evicted = cache.popitem(last=False)
            if on_evict is not None:
                on_evict(evicted_key, evicted)
        return True


def _cache_projection(
    cache_key: _ProjectionKey, projection: _LatestEventProjection
) -> None:
    retained = _cache_bounded_projection(
        _LATEST_EVENT_CACHE,
        _LATEST_EVENT_CACHE_LOCK,
        cache_key,
        projection,
        _LATEST_EVENT_CACHE_MAX_ENTRIES,
        max_bytes=_LATEST_EVENT_CACHE_MAX_BYTES,
    )
    if not retained:
        # NF-2026-02915: a refused projection used to leave no trace, so a hot
        # projection over the bound cold-rebuilt on every call unnoticed.
        with _LATEST_EVENT_CACHE_LOCK:
            _LATEST_EVENT_CACHE_REFUSALS["refused_oversize"] += 1


def _estimate_value_bytes(value: Any) -> int:
    """Approximate in-memory footprint of a JSON-shaped value (an estimate, not
    an exact ``sys.getsizeof`` walk). Iterative, so a row nested deeper than
    the interpreter stack cannot raise ``RecursionError``."""

    total = 0
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            total += 56 + len(item)
        elif isinstance(item, dict):
            total += 64 + 24 * len(item)
            for k, v in item.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(item, (list, tuple)):
            total += 56 + 8 * len(item)
            stack.extend(item)
        else:
            total += 32
    return total


def _estimate_row_bytes(key: str, row: Mapping[str, Any]) -> int:
    return _estimate_value_bytes(key) + _estimate_value_bytes(row)


def _copy_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a retained row so a caller can never mutate the cached projection,
    including through nested dicts and lists. Iterative for the same reason as
    ``_estimate_value_bytes``."""

    copied: dict[str, Any] = {}
    pending: list[tuple[Any, Any]] = [(row, copied)]
    while pending:
        source, target = pending.pop()
        items: Iterable[tuple[Any, Any]] = (
            enumerate(source) if isinstance(source, list) else source.items()
        )
        for k, v in items:
            if isinstance(v, dict):
                child: Any = {}
            elif isinstance(v, list):
                child = [None] * len(v)
            else:
                target[k] = v
                continue
            target[k] = child
            pending.append((v, child))
    return copied


# --- Persisted archive checkpoints (NF-2026-02116) ---------------------------
#
# A projection heavier than ``_LATEST_EVENT_CACHE_MAX_BYTES`` is never cached
# in memory -- the launcher's request projection never fit -- so every cold
# read json-decoded the WHOLE rotated history, and that history only grows
# (measured: 23 archives, 912 MB, decoded twice per janitor sweep). Rotated
# archives are immutable, so the fold over them is a pure function of their
# bytes: it is persisted once per fold identity and a later cold read decodes
# that checkpoint plus only the segments newer than it.
#
# The checkpoint is never an authority. One that is missing, truncated or
# corrupt (length + sha256 of the payload), from another schema or rule
# version, for another fold identity, older than an archive it covers, or
# whose covered archives no longer match the current oldest-first archives
# exactly by (name, size, mtime_ns) is ignored and the read replays fully --
# the same answer, only slower. Spills reorder rows by timestamp across
# segments, so a ledger holding one is never checkpointed nor served from one.

_CHECKPOINT_SCHEMA_ID = "aiworkhub.process_event_checkpoint.v1"
_CHECKPOINT_RULE_VERSION = 1
_CHECKPOINT_HEADER_MAX_BYTES = 256 * 1024
# A checkpoint is bounded by the projection, not by history; one larger than
# this is neither written nor decoded (that projection keeps the full replay).
_CHECKPOINT_PAYLOAD_MAX_BYTES = 256 * 1024 * 1024
_ArchiveCoverage = tuple[str, int, int]

_CHECKPOINT_STATS_LOCK = threading.Lock()
_CHECKPOINT_STATS: dict[str, int] = {
    "loaded": 0,
    "absent": 0,
    "rejected": 0,
    "written": 0,
    "write_failed": 0,
    "write_skipped_oversize": 0,
}


def _count_checkpoint(outcome: str) -> None:
    with _CHECKPOINT_STATS_LOCK:
        _CHECKPOINT_STATS[outcome] = _CHECKPOINT_STATS.get(outcome, 0) + 1


def latest_event_checkpoint_stats() -> dict[str, int]:
    """Process-local counts of checkpoint loads, misses, rejections and writes."""

    with _CHECKPOINT_STATS_LOCK:
        return dict(_CHECKPOINT_STATS)


def checkpoint_dir(path: Path) -> Path:
    """The directory holding ``path``'s archive checkpoints (never a ledger
    segment: ``ledger_paths`` only matches ``<stem>.*<suffix>`` regular files)."""

    return path.with_name(f"{path.stem}.checkpoints")


def _checkpoint_identity(path: Path, cache_key: _ProjectionKey) -> str:
    # The resolved path (cache_key[0]) is left out so a relocated repository
    # keeps its checkpoint; the ledger name and every fold option stay in.
    return json.dumps([path.name, *cache_key[1:]], ensure_ascii=True)


def _checkpoint_path(path: Path, identity: str) -> Path:
    digest = hashlib.sha256(identity.encode("ascii")).hexdigest()[:32]
    return checkpoint_dir(path) / f"{digest}.json"


def _archive_coverage(archives: tuple[_FileSignature, ...]) -> list[_ArchiveCoverage]:
    return [(Path(item[0]).name, int(item[3]), int(item[4])) for item in archives]


def _checkpoint_segments(
    path: Path, signatures: tuple[_FileSignature, ...] | None
) -> tuple[tuple[_FileSignature, ...], _FileSignature | None] | None:
    """Split ``signatures`` into (archives, active), or ``None`` when the
    ledger cannot be checkpointed (undescribable, or a spill is present)."""

    if signatures is None or any(_is_spill(path, Path(item[0])) for item in signatures):
        return None
    if signatures and signatures[-1][0] == str(path.resolve(strict=False)):
        return signatures[:-1], signatures[-1]
    return signatures, None


def _valid_coverage(value: Any, expected: list[_ArchiveCoverage]) -> int:
    """How many leading archives ``value`` covers exactly, or 0."""

    if not isinstance(value, list) or not 0 < len(value) <= len(expected):
        return 0
    for entry, wanted in zip(value, expected):
        if (
            not isinstance(entry, list)
            or len(entry) != 3
            or not isinstance(entry[0], str)
            or any(type(item) is not int for item in entry[1:])
            or tuple(entry) != wanted
        ):
            return 0
    return len(value)


def _load_checkpoint(
    path: Path,
    cache_key: _ProjectionKey,
    archives: tuple[_FileSignature, ...],
    spills: Sequence[tuple[int, int, str, int, int]] = (),
) -> tuple[int, dict[str, dict[str, Any]]] | None:
    """(covered archive count, fold over exactly those archives), or ``None``.

    ``spills`` are the merge plan's placements (NF-2026-02748): a checkpoint
    is valid only when it folded exactly the placed spills inside the
    archives it covers -- none, for one written without a spill."""

    if not archives:
        return None
    identity = _checkpoint_identity(path, cache_key)
    target = _checkpoint_path(path, identity)
    try:
        info = target.lstat()
    except FileNotFoundError:
        _count_checkpoint("absent")
        return None
    except OSError:
        _count_checkpoint("rejected")
        return None
    loaded = None
    if (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and info.st_size
        <= _CHECKPOINT_PAYLOAD_MAX_BYTES + 2 * _CHECKPOINT_HEADER_MAX_BYTES
    ):
        loaded = _decode_checkpoint(
            target, identity, archives, info.st_mtime_ns, spills
        )
    _count_checkpoint("rejected" if loaded is None else "loaded")
    return loaded


def _fold_checkpoint_line(latest: dict[str, dict[str, Any]], line: bytes) -> bool:
    """Add one ``[key, row]`` payload line; ``False`` when it is malformed or
    repeats a key (a checkpoint holds each key exactly once)."""

    if not line.endswith(b"\n"):
        return False
    entry = json.loads(line)
    if (
        not isinstance(entry, list)
        or len(entry) != 2
        or not isinstance(entry[0], str)
        or not isinstance(entry[1], dict)
        or entry[0] in latest
    ):
        return False
    latest[entry[0]] = entry[1]
    return True


def _decode_checkpoint(
    target: Path,
    identity: str,
    archives: tuple[_FileSignature, ...],
    checkpoint_mtime_ns: int,
    spills: Sequence[tuple[int, int, str, int, int]] = (),
) -> tuple[int, dict[str, dict[str, Any]]] | None:
    """Stream-decode one checkpoint: a header line naming its identity,
    covered archives and the spills placed inside them, one ``[key, row]``
    line per key, and a trailer line with the row count, payload length and
    payload sha256. The payload is decoded one line at a time, so a load
    never holds its text and its rows at once; any mismatch discards
    everything decoded."""

    coverage = _archive_coverage(archives)
    latest: dict[str, dict[str, Any]] = {}
    try:
        with target.open("rb") as handle:
            header_line = handle.readline(_CHECKPOINT_HEADER_MAX_BYTES + 1)
            if not header_line.endswith(b"\n"):
                return None
            header = json.loads(header_line)
            if not isinstance(header, dict):
                return None
            covered = _valid_coverage(header.get("covers"), coverage)
            if (
                header.get("schema_id") != _CHECKPOINT_SCHEMA_ID
                or header.get("rule_version") != _CHECKPOINT_RULE_VERSION
                or header.get("identity") != identity
                or not covered
                # Stale: written before an archive it claims to cover.
                or checkpoint_mtime_ns < max(item[2] for item in coverage[:covered])
                or header.get("spills", [])
                != [list(item) for item in spills if item[0] < covered]
            ):
                return None
            if not _verified_payload(
                handle, lambda line: _fold_checkpoint_line(latest, line)
            ):
                return None
    # RecursionError: json's answer to a deeply nested line is not a ValueError.
    except (OSError, ValueError, RecursionError):
        return None
    return covered, latest


class _CheckpointOversize(Exception):
    """The checkpoint would exceed ``_CHECKPOINT_PAYLOAD_MAX_BYTES``."""


def _publish_keyed_file(
    target: Path, header: bytes, entries: Iterable[Any], *, max_payload_bytes: int
) -> str:
    """Atomically publish ``header``, one compact JSON line per entry and a
    trailer with the entry count, payload length and payload sha256 -- the
    one file format of archive checkpoints and key indexes. Returns the
    outcome (``written``, ``write_skipped_oversize`` or ``write_failed``); a
    failure never leaves its temporary behind."""

    temporary = target.with_name(f".{target.stem}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    published = False
    outcome = "write_failed"
    try:
        target.parent.mkdir(mode=0o700, exist_ok=True)
        info = target.parent.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise OSError("process_event_checkpoint_dir_invalid")
        # A writer killed mid-write never reaches the ``finally`` below, so its
        # temporary would stay forever; a live write takes seconds, so any
        # temporary older than an hour is such an orphan and is removed first.
        horizon = time.time() - 3600
        for orphan in target.parent.glob(".*.tmp"):
            try:
                if orphan.lstat().st_mtime < horizon:
                    orphan.unlink()
            except OSError:
                pass
        digest = hashlib.sha256()
        payload_bytes = 0
        rows = 0
        with os.fdopen(os.open(temporary, flags, 0o600), "wb") as handle:
            handle.write(header)
            for entry in entries:
                line = (
                    json.dumps(entry, ensure_ascii=True, separators=(",", ":")) + "\n"
                ).encode("ascii")
                payload_bytes += len(line)
                if payload_bytes > max_payload_bytes:
                    raise _CheckpointOversize
                digest.update(line)
                handle.write(line)
                rows += 1
            trailer = {
                "rows": rows,
                "payload_bytes": payload_bytes,
                "payload_sha256": digest.hexdigest(),
            }
            handle.write(
                (json.dumps(trailer, ensure_ascii=True, sort_keys=True) + "\n").encode(
                    "ascii"
                )
            )
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(temporary, target)
        published = True
        outcome = "written"
    except _CheckpointOversize:
        outcome = "write_skipped_oversize"
    except (OSError, TypeError, ValueError):
        outcome = "write_failed"
    finally:
        if not published:
            try:
                temporary.unlink()
            except OSError:
                pass
    return outcome


def _verified_payload(handle: Iterable[bytes], add: Callable[[bytes], bool]) -> bool:
    """Feed every payload line after an already-read header to ``add`` and
    check the trailer ``_publish_keyed_file`` wrote. ``False`` on any
    rejected line or trailer mismatch; json errors propagate to the caller."""

    digest = hashlib.sha256()
    payload_bytes = 0
    rows = 0
    pending: bytes | None = None
    for line in handle:
        if pending is not None:
            if not add(pending):
                return False
            digest.update(pending)
            payload_bytes += len(pending)
            rows += 1
        pending = line
    if pending is None or not pending.endswith(b"\n"):
        return False
    trailer = json.loads(pending)
    return (
        isinstance(trailer, dict)
        and trailer.get("rows") == rows
        and trailer.get("payload_bytes") == payload_bytes
        and trailer.get("payload_sha256") == digest.hexdigest()
    )


def _write_checkpoint(
    path: Path,
    cache_key: _ProjectionKey,
    archives: tuple[_FileSignature, ...],
    latest: Mapping[str, Mapping[str, Any]],
    spills: Sequence[tuple[int, int, str, int, int]] = (),
) -> None:
    """Atomically publish the fold over exactly ``archives`` -- with the
    ``spills`` a merge plan placed inside them (NF-2026-02748) -- streamed one
    row at a time (best effort: a failure is counted and costs the next cold
    read a full replay, never a different answer)."""

    identity = _checkpoint_identity(path, cache_key)
    fields: dict[str, Any] = {
        "schema_id": _CHECKPOINT_SCHEMA_ID,
        "rule_version": _CHECKPOINT_RULE_VERSION,
        "identity": identity,
        "covers": _archive_coverage(archives),
    }
    if spills:
        fields["spills"] = [list(item) for item in spills]
    header = json.dumps(fields, ensure_ascii=True, sort_keys=True).encode("ascii") + b"\n"
    if len(header) > _CHECKPOINT_HEADER_MAX_BYTES:
        _count_checkpoint("write_skipped_oversize")
        return
    target = _checkpoint_path(path, identity)
    outcome = _publish_keyed_file(
        target,
        header,
        ([key, row] for key, row in latest.items()),
        max_payload_bytes=_CHECKPOINT_PAYLOAD_MAX_BYTES,
    )
    _count_checkpoint(outcome)


def _segment_rows(segment: Path, tokens: list[bytes] | None) -> Iterator[dict[str, Any]]:
    if tokens is None:
        return _iter_ledger_file(segment)
    return _stream_rows_containing([segment], tokens)


def _rebuild_latest_events(
    path: Path,
    *,
    key_field: str,
    cache_key: _ProjectionKey,
    skip_event_kinds: tuple[str, ...] = (),
    replace: bool = False,
    drop_fields: tuple[str, ...] = (),
    keep_fields: tuple[str, ...] = (),
) -> dict[str, dict[str, Any]]:
    """Cold replay. Returns the projection itself, uncopied: callers must copy
    only the rows they hand out.

    Without a spill the replay folds segment by segment, oldest first --
    exactly ``iter_events``' order -- starting from a valid archive
    checkpoint when one exists, and publishes a new checkpoint when it folded
    archives the old one did not cover and the read was stable.

    The active segment is read only up to the size ``before`` observed, from
    the inode ``before`` named (NF-2026-02736): live workers append
    continuously, so a fold that demanded identical before/after signatures
    almost never cached anything and every scan replayed the whole ledger
    again. The bounded fold IS the projection as of ``before``; it is cached
    with that signature and its complete-line offset, and the next call folds
    the growth incrementally. A rotation, archive change or truncation still
    leaves it uncached."""

    before = _ledger_signatures(path)
    latest: dict[str, dict[str, Any]] = {}
    naming = bool(keep_fields and not skip_event_kinds and not replace)

    def fold(rows: Iterable[dict[str, Any]]) -> None:
        for row in rows:
            _merge_latest_row(
                latest,
                row,
                key_field,
                skip_event_kinds=skip_event_kinds,
                replace=replace,
                drop_fields=drop_fields,
                keep_fields=keep_fields,
            )

    def full_replay() -> None:
        latest.clear()
        fold(
            _iter_events_naming(path, keep_fields, key_field)
            if naming
            else iter_events(path)
        )

    segments = _checkpoint_segments(path, before)
    plan: _MergePlan | None = None
    if segments is None and before is not None:
        # A spill no longer forces the heap-merge replay (NF-2026-02748): a
        # settled merge plan places its rows, and the archives keep their
        # checkpoint.
        plan = _merge_plan(path, before)
        if plan is not None:
            segments = (plan.archives, plan.active)
    archives: tuple[_FileSignature, ...] = ()
    coverage: tuple[tuple[int, int, str, int, int], ...] = ()
    archive_fold: dict[str, dict[str, Any]] | None = None
    active_read: _BoundedActiveRead | None = None
    has_spill = before is not None and any(
        _is_spill(path, Path(item[0])) for item in before
    )
    appendable = not has_spill
    if segments is None:
        full_replay()
    else:
        archives, active = segments
        placed = plan.placed if plan is not None else {}
        coverage = plan.coverage if plan is not None else ()
        tokens = (
            _exact_tokens([_json_token(name) for name in keep_fields if name != key_field])
            if naming
            else None
        )
        covered = 0
        loaded = _load_checkpoint(path, cache_key, archives, coverage)
        if loaded is not None:
            covered, checkpoint_latest = loaded
            latest.update(checkpoint_latest)
        for position in range(covered, len(archives)):
            item = archives[position]
            if position not in placed:
                fold(_segment_rows(Path(item[0]), tokens))
                continue
            archive_read = _BoundedActiveRead(Path(item[0]), item, placements=placed[position])
            lines = archive_read.lines()
            fold(
                _parse_jsonl_lines(lines)
                if tokens is None
                else _rows_containing(lines, tokens)
            )
            if not archive_read.verified:
                full_replay()
                return latest
        if covered < len(archives):
            # The fold never mutates a retained row (it builds a new dict per
            # touched key), so a shallow copy freezes the archive-only state.
            archive_fold = dict(latest)
        if active is not None:
            active_read = _BoundedActiveRead(
                Path(active[0]),
                active,
                placements=plan.active_placed if plan is not None else (),
            )
            lines = active_read.lines()
            fold(
                _parse_jsonl_lines(lines)
                if tokens is None
                else _rows_containing(lines, tokens)
            )
            if not active_read.verified:
                # Replaced or truncated between the signature and the read:
                # the bounded bytes are not ``before``'s, so answer with an
                # uncached replay of what is on disk now.
                full_replay()
                return latest
        if plan is not None:
            # Spill rows ordering after every active row so far come last; a
            # later active row may order before them, so this projection is
            # rebuilt rather than extended by appended bytes.
            fold(_parse_jsonl_lines(plan.pending))
            appendable = not plan.pending
    after = _ledger_signatures(path)

    # Cache only a read that describes one coherent ledger state. For the
    # bounded active read that is: archives and spills untouched and the
    # active file the same inode, grown or not. Otherwise (no active file, or
    # a heap-merge replay) the whole read must have been unchanged. A
    # concurrent rotation/archive change seeds no stale state -- neither in
    # memory nor as a persisted checkpoint.
    complete_offset = 0
    if active_read is not None:
        stable = before is not None and _segments_grew_only(path, before, after)
        complete_offset = active_read.complete_offset
    else:
        stable = before is not None and before == after
    if not stable or before is None:
        return latest
    if archive_fold is not None:
        _write_checkpoint(path, cache_key, archives, archive_fold, coverage)
    if active_read is None and after and after[-1][0] == str(path.resolve(strict=False)):
        complete_offset = _active_complete_offset(path, size=after[-1][3])
        if _ledger_signatures(path) != after:
            return latest
    _cache_projection(
        cache_key,
        _LatestEventProjection(
            signatures=before,
            complete_active_offset=complete_offset,
            latest=latest,
            estimated_bytes=sum(
                _estimate_row_bytes(key, value) for key, value in latest.items()
            ),
            appendable=appendable,
        ),
    )
    return latest


def _projection_key(
    path: Path,
    *,
    key_field: str,
    skip_event_kinds: tuple[str, ...],
    replace: bool,
    drop_fields: tuple[str, ...],
    keep_fields: tuple[str, ...] = (),
) -> _ProjectionKey:
    """The normalized cache identity of one latest-per-key fold.

    The fold options are part of the identity: a replace-fold that drops
    notices is a different projection from a merge-fold that keeps them, and
    serving one for the other would be a silent wrong answer. drop_fields
    joins the same identity so two different discard sets never share a
    cached projection. keep_fields extends the key only when given, so every
    existing projection keeps its exact identity.
    """

    cache_key: _ProjectionKey = (
        str(path.resolve(strict=False)),
        key_field,
        tuple(sorted(skip_event_kinds)),
        bool(replace),
        tuple(sorted(drop_fields)),
    )
    keep = tuple(sorted(set(keep_fields)))
    return (*cache_key, ("keep", *keep)) if keep else cache_key


def _latest_view(
    path: Path,
    *,
    key_field: str,
    skip_event_kinds: tuple[str, ...],
    replace: bool,
    drop_fields: tuple[str, ...],
    keep_fields: tuple[str, ...] = (),
) -> dict[str, dict[str, Any]]:
    """The shared latest-per-key projection, never copied. Read-only: callers
    must not mutate it and must copy any row they return."""

    resolved_path = str(path.resolve(strict=False))
    skip_event_kinds = tuple(sorted(skip_event_kinds))
    drop_fields = tuple(sorted(drop_fields))
    keep_fields = tuple(sorted(set(keep_fields)))
    cache_key = _projection_key(
        path,
        key_field=key_field,
        skip_event_kinds=skip_event_kinds,
        replace=replace,
        drop_fields=drop_fields,
        keep_fields=keep_fields,
    )

    def rebuild() -> dict[str, dict[str, Any]]:
        return _rebuild_latest_events(
            path,
            key_field=key_field,
            cache_key=cache_key,
            skip_event_kinds=skip_event_kinds,
            replace=replace,
            drop_fields=drop_fields,
            keep_fields=keep_fields,
        )
    current = _ledger_signatures(path)
    with _LATEST_EVENT_CACHE_LOCK:
        cached = _LATEST_EVENT_CACHE.get(cache_key)
        if cached is not None:
            _LATEST_EVENT_CACHE.move_to_end(cache_key)

    if cached is not None and current is not None:
        if current == cached.signatures:
            return cached.latest

        # Incremental replay is safe only for growth of the same active file,
        # with every immutable segment unchanged and no spill merge involved.
        old = cached.signatures
        active_is_last = bool(
            old
            and current
            and old[-1][0] == resolved_path
            and current[-1][0] == resolved_path
        )
        # A projection whose spill rows all sit before the active file's last
        # row (a settled merge plan) grows by appended bytes like a spill-free
        # one (NF-2026-02748); any other spill projection is rebuilt.
        no_spills = not any(_is_spill(path, Path(item[0])) for item in current)
        immutable_unchanged = (
            len(old) == len(current) and old[:-1] == current[:-1]
        )
        same_active = active_is_last and old[-1][1:3] == current[-1][1:3]
        active_grew = same_active and current[-1][3] > old[-1][3]
        if (no_spills or cached.appendable) and immutable_unchanged and active_grew:
            # Exactly the bytes ``current`` observed, of exactly its inode: an
            # append landing during this read neither widens it nor forces a
            # cold replay (NF-2026-02736); only a replaced/truncated active
            # file (``verified`` false) falls back to ``rebuild``.
            reader = _BoundedActiveRead(
                path, current[-1], start=cached.complete_active_offset
            )
            # Rows are never mutated in place (the fold builds a new dict per
            # touched key), so a shallow copy of the mapping is enough to keep
            # the previously cached projection immutable.
            latest = dict(cached.latest)
            estimated_bytes = cached.estimated_bytes
            for row in _parse_jsonl_lines(
                line for line in reader.lines() if line.endswith(b"\n")
            ):
                merged = _merge_latest_row(
                    latest,
                    row,
                    key_field,
                    skip_event_kinds=skip_event_kinds,
                    replace=replace,
                    drop_fields=drop_fields,
                    keep_fields=keep_fields,
                )
                if merged is None:
                    continue
                key, previous = merged
                estimated_bytes += _estimate_row_bytes(key, latest[key])
                if previous is not None:
                    estimated_bytes -= _estimate_row_bytes(key, previous)
            if reader.verified:
                _cache_projection(
                    cache_key,
                    _LatestEventProjection(
                        signatures=current,
                        complete_active_offset=reader.complete_offset,
                        latest=latest,
                        estimated_bytes=estimated_bytes,
                    ),
                )
                return latest

    return rebuild()


def copy_projection(
    view: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """A deep copy of a latest-per-key projection: no returned row, nested
    dict or list is shared with ``view``."""

    return {key: _copy_row(value) for key, value in view.items()}


def latest_events(
    path: Path,
    *,
    key_field: str = "request_id",
    skip_event_kinds: tuple[str, ...] = (),
    replace: bool = False,
    drop_fields: tuple[str, ...] = (),
    keep_fields: Sequence[str] = (),
) -> dict[str, dict[str, Any]]:
    """Return the latest merged row per key using an append-aware projection.

    The append-only common path parses only complete bytes added since the
    preceding call. Rotations, spills, replacements, truncations, deletions or
    any immutable-segment change invalidate the projection and replay the
    canonical ``iter_events`` ordering. The cache is process-local, bounded by
    entry count and by estimated retained bytes, and never an authority: a
    restart merely pays one cold replay -- of a persisted archive checkpoint
    plus the newer segments when one is valid (NF-2026-02116).

    ``drop_fields`` names keys a caller never reads (e.g. ``packet``) that are
    removed from every row before it is retained in the cached projection --
    during both a cold rebuild and an incremental append replay -- not merely
    from the dict handed back to the caller. Omitting it preserves the exact
    default projection byte-for-byte.

    ``keep_fields`` is the inverse (NF-2026-02014): only those keys are folded
    and retained, so a caller that reads a handful of fields avoids
    materialising every full row. Each kept field ends with the value the
    unfiltered fold would hold; keys that never carried a kept field are
    absent. It combines with every other option exactly as ``_latest_view``
    folds them (the keep filter runs first, then ``drop_fields``). A bare
    string is refused rather than split into characters. An empty value keeps
    the default projection byte-for-byte.

    This returns a copy of the WHOLE projection; a caller that needs one key
    or a filtered subset should use ``latest_event`` / ``latest_events_where``.
    """

    if isinstance(keep_fields, (str, bytes)):
        raise ValueError("keep_fields must be a sequence of field names, not a string")
    view = _latest_view(
        path,
        key_field=key_field,
        skip_event_kinds=skip_event_kinds,
        replace=replace,
        drop_fields=drop_fields,
        keep_fields=tuple(keep_fields),
    )
    return copy_projection(view)


# --- Persisted per-archive key index (NF-2026-00966) -------------------------
#
# ``latest_event``'s exact single-key scan (NF-2026-02013) still read every
# byte of every rotated archive for each key, and retention asks once per
# card: the dashboard server streamed 50 archives / 2.4 GB over and over at
# ~1.2 cores. Rotated archives are immutable, so the lines a key's rows sit on
# are a pure function of an archive's bytes: they are indexed once per
# (archive, key field), persisted beside the checkpoints, and a lookup then
# reads only that key's own lines. The active file keeps an in-memory index
# that each lookup extends by the appended bytes only.
#
# An index records a line iff the exact scan would fold it: the line parses
# to an object whose ``str(row[key_field])`` has an exact raw token
# (``_key_token``) that the raw line contains. It is never an authority: one
# that is missing, corrupt (length + sha256), from another schema, rule
# version or key field, written before its archive, or naming an archive whose
# (name, size, mtime_ns) differs is rebuilt from the archive; a line that does
# not re-verify on read discards the index and the lookup falls back to the
# exact scan. Spills keep the full projection, as before.

_KEY_INDEX_SCHEMA_ID = "aiworkhub.process_event_key_index.v1"
_KEY_INDEX_RULE_VERSION = 1
_KEY_INDEX_SUFFIX = ".keyidx"
# A persisted index larger than this is neither written nor decoded.
_KEY_INDEX_PAYLOAD_MAX_BYTES = 64 * 1024 * 1024
_KEY_INDEX_CACHE_MAX_ENTRIES = 512
_KEY_INDEX_CACHE_MAX_BYTES = 64 * 1024 * 1024
# Estimated retained bytes per indexed key beyond its text and packed offsets:
# the str header, the bytes header and one dict slot.
_KEY_INDEX_ENTRY_OVERHEAD = 56 + 33 + 24
# The active file's first bytes are kept so an index is never extended over a
# file that was replaced in place.
_KEY_INDEX_HEAD_BYTES = 256


@dataclass(frozen=True)
class _KeyIndex:
    signature: _FileSignature
    # Bytes indexed from the segment start: an archive's whole size, or the
    # end of the active file's last complete row.
    complete_offset: int
    # key -> packed native uint64 line starts, ascending.
    offsets: Mapping[str, bytes]
    head: bytes = b""
    estimated_bytes: int = 0


_KEY_INDEX_CACHE_LOCK = threading.RLock()
_KEY_INDEX_CACHE: OrderedDict[tuple[str, str], _KeyIndex] = OrderedDict()
_KEY_INDEX_STATS_LOCK = threading.Lock()
_KEY_INDEX_STATS: dict[str, int] = {
    "built": 0,
    "extended": 0,
    "loaded": 0,
    "absent": 0,
    "rejected": 0,
    "written": 0,
    "write_failed": 0,
    "write_skipped_oversize": 0,
    "verify_failed": 0,
    "fallback": 0,
}


def _count_key_index(outcome: str) -> None:
    with _KEY_INDEX_STATS_LOCK:
        _KEY_INDEX_STATS[outcome] = _KEY_INDEX_STATS.get(outcome, 0) + 1


def _stats_snapshot(
    stats_lock: Any,
    stats: Mapping[str, int],
    cache_lock: Any,
    cache: Mapping[Any, Any],
    budget_bytes: int,
) -> dict[str, int]:
    """One counter table plus the footprint of the bounded memo it describes."""

    with stats_lock:
        snapshot = dict(stats)
    with cache_lock:
        snapshot["entries"] = len(cache)
        snapshot["estimated_bytes"] = sum(
            _projection_weight(item) for item in cache.values()
        )
    snapshot["budget_bytes"] = budget_bytes
    return snapshot


def latest_event_key_index_stats() -> dict[str, int]:
    """Process-local key-index outcomes plus the in-memory index footprint."""

    return _stats_snapshot(
        _KEY_INDEX_STATS_LOCK, _KEY_INDEX_STATS, _KEY_INDEX_CACHE_LOCK,
        _KEY_INDEX_CACHE, _KEY_INDEX_CACHE_MAX_BYTES,
    )


def reset_key_index_cache() -> None:
    """Drop every in-memory key index (persisted indexes stay valid)."""

    with _KEY_INDEX_CACHE_LOCK:
        _KEY_INDEX_CACHE.clear()


def _cache_key_index(cache_key: tuple[str, str], index: _KeyIndex) -> None:
    _cache_bounded_projection(
        _KEY_INDEX_CACHE,
        _KEY_INDEX_CACHE_LOCK,
        cache_key,
        index,
        _KEY_INDEX_CACHE_MAX_ENTRIES,
        max_bytes=_KEY_INDEX_CACHE_MAX_BYTES,
    )


def _key_index_path(path: Path, archive_name: str, key_field: str) -> Path:
    return _sidecar_path(path, archive_name, key_field, _KEY_INDEX_SUFFIX)


def _indexed_row(raw_line: bytes, key_field: str) -> tuple[str, dict[str, Any]] | None:
    """(key, row) when the exact single-key scan would fold ``raw_line`` under
    ``key`` -- the line holds that key's exact raw token -- else ``None``.
    json errors other than a decode failure propagate (the scan's own)."""

    try:
        row = json.loads(raw_line.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    if not isinstance(row, dict):
        return None
    key = str(row.get(key_field) or "")
    token = _key_token(key) if key else None
    if token is None or token not in raw_line:
        return None
    return key, row


def _key_index_weight(offsets: Mapping[str, bytes], head: bytes) -> int:
    return len(head) + sum(
        _KEY_INDEX_ENTRY_OVERHEAD + len(key) + len(value)
        for key, value in offsets.items()
    )


def _build_key_index(
    segment: Path,
    signature: _FileSignature,
    key_field: str,
    *,
    base: _KeyIndex | None,
    archive: bool,
) -> _KeyIndex | None:
    """Index ``segment`` from ``base``'s end (or its start) up to the size in
    ``signature``. An archive is indexed to its last byte, as the scan reads
    it; the active file only through its last complete row. ``None`` when the
    segment is not the one described, was replaced under ``base``, or holds a
    line json cannot judge."""

    start = base.complete_offset if base is not None else 0
    limit = signature[3]
    found: dict[str, list[int]] = {}
    position = start
    try:
        with segment.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            size = int(opened.st_size)
            if (
                (int(opened.st_dev), int(opened.st_ino)) != signature[1:3]
                or size < limit
                or (archive and size != limit)
            ):
                return None
            head = handle.read(_KEY_INDEX_HEAD_BYTES)
            if base is not None and head[: len(base.head)] != base.head:
                return None
            handle.seek(start)
            for raw_line in handle:
                end = position + len(raw_line)
                if end > limit or (not archive and not raw_line.endswith(b"\n")):
                    break
                indexed = _indexed_row(raw_line, key_field)
                if indexed is not None:
                    found.setdefault(indexed[0], []).append(position)
                position = end
    except (OSError, ValueError, RecursionError):
        return None
    offsets: dict[str, bytes] = dict(base.offsets) if base is not None else {}
    for key, starts in found.items():
        offsets[key] = offsets.get(key, b"") + array("Q", starts).tobytes()
    return _KeyIndex(
        signature=signature,
        complete_offset=position,
        offsets=offsets,
        head=head,
        estimated_bytes=_key_index_weight(offsets, head),
    )


def _decode_key_index(
    target: Path, signature: _FileSignature, key_field: str
) -> _KeyIndex | None:
    size = signature[3]
    offsets: dict[str, bytes] = {}

    def add(line: bytes) -> bool:
        if not line.endswith(b"\n"):
            return False
        entry = json.loads(line)
        if (
            not isinstance(entry, list)
            or len(entry) != 2
            or not isinstance(entry[0], str)
            or entry[0] in offsets
            or not isinstance(entry[1], list)
            or not entry[1]
        ):
            return False
        previous = -1
        for start in entry[1]:
            if type(start) is not int or not previous < start < size:
                return False
            previous = start
        offsets[entry[0]] = array("Q", entry[1]).tobytes()
        return True

    try:
        with target.open("rb") as handle:
            header_line = handle.readline(_CHECKPOINT_HEADER_MAX_BYTES + 1)
            if not header_line.endswith(b"\n"):
                return None
            header = json.loads(header_line)
            if (
                not isinstance(header, dict)
                or header.get("schema_id") != _KEY_INDEX_SCHEMA_ID
                or header.get("rule_version") != _KEY_INDEX_RULE_VERSION
                or header.get("key_field") != key_field
                or _valid_coverage([header.get("archive")], _archive_coverage((signature,)))
                != 1
            ):
                return None
            if not _verified_payload(handle, add):
                return None
    except (OSError, ValueError, RecursionError):
        return None
    return _KeyIndex(
        signature=signature,
        complete_offset=size,
        offsets=offsets,
        estimated_bytes=_key_index_weight(offsets, b""),
    )


def _load_key_index(
    target: Path, signature: _FileSignature, key_field: str
) -> _KeyIndex | None:
    try:
        info = target.lstat()
    except FileNotFoundError:
        _count_key_index("absent")
        return None
    except OSError:
        _count_key_index("rejected")
        return None
    loaded = None
    if (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and info.st_size <= _KEY_INDEX_PAYLOAD_MAX_BYTES + 2 * _CHECKPOINT_HEADER_MAX_BYTES
        # Stale: written before the archive it names.
        and info.st_mtime_ns >= signature[4]
    ):
        loaded = _decode_key_index(target, signature, key_field)
    _count_key_index("rejected" if loaded is None else "loaded")
    return loaded


def _prune_key_indexes(path: Path) -> None:
    """Remove persisted per-segment sidecars -- key indexes, merge profiles,
    spill placements and state rows (NF-2026-02748) -- whose segment left the
    ledger (retention compaction or a merge retired it), so the directory
    tracks live history."""

    present = {item.name for item in ledger_paths(path)}
    try:
        candidates = list(checkpoint_dir(path).glob(f"{path.stem}.*"))
    except OSError:
        return
    for candidate in candidates:
        if not candidate.name.endswith(_SEGMENT_SIDECAR_SUFFIXES):
            continue
        if candidate.name.rsplit(".", 2)[0] not in present:
            try:
                candidate.unlink()
            except OSError:
                pass


def _write_key_index(path: Path, index: _KeyIndex, key_field: str) -> None:
    header = (
        json.dumps(
            {
                "schema_id": _KEY_INDEX_SCHEMA_ID,
                "rule_version": _KEY_INDEX_RULE_VERSION,
                "key_field": key_field,
                "archive": _archive_coverage((index.signature,))[0],
            },
            ensure_ascii=True,
            sort_keys=True,
        ).encode("ascii")
        + b"\n"
    )
    if len(header) > _CHECKPOINT_HEADER_MAX_BYTES:
        _count_key_index("write_skipped_oversize")
        return
    target = _key_index_path(path, Path(index.signature[0]).name, key_field)
    outcome = _publish_keyed_file(
        target,
        header,
        ([key, array("Q", packed).tolist()] for key, packed in index.offsets.items()),
        max_payload_bytes=_KEY_INDEX_PAYLOAD_MAX_BYTES,
    )
    _count_key_index(outcome)
    if outcome == "written":
        _prune_key_indexes(path)


def _archive_key_index(
    path: Path, signature: _FileSignature, key_field: str
) -> _KeyIndex | None:
    cache_key = (signature[0], key_field)
    with _KEY_INDEX_CACHE_LOCK:
        cached = _KEY_INDEX_CACHE.get(cache_key)
        if cached is not None and cached.signature == signature:
            _KEY_INDEX_CACHE.move_to_end(cache_key)
            return cached
    archive = Path(signature[0])
    index = _load_key_index(
        _key_index_path(path, archive.name, key_field), signature, key_field
    )
    if index is None:
        index = _build_key_index(archive, signature, key_field, base=None, archive=True)
        if index is None:
            return None
        _count_key_index("built")
        _write_key_index(path, index, key_field)
    _cache_key_index(cache_key, index)
    return index


def _active_key_index(
    signature: _FileSignature, key_field: str
) -> _KeyIndex | None:
    cache_key = (signature[0], key_field)
    with _KEY_INDEX_CACHE_LOCK:
        cached = _KEY_INDEX_CACHE.get(cache_key)
        if cached is not None:
            _KEY_INDEX_CACHE.move_to_end(cache_key)
    base = (
        cached
        if cached is not None
        and cached.signature[1:3] == signature[1:3]
        and cached.complete_offset <= signature[3]
        else None
    )
    if base is not None and base.signature == signature:
        return base
    segment = Path(signature[0])
    index = _build_key_index(segment, signature, key_field, base=base, archive=False)
    if index is None and base is not None:
        base = None
        index = _build_key_index(segment, signature, key_field, base=None, archive=False)
    if index is None:
        return None
    _count_key_index("extended" if base is not None else "built")
    _cache_key_index(cache_key, index)
    return index


def _discard_key_index(path: Path, index: _KeyIndex, key_field: str) -> None:
    _count_key_index("verify_failed")
    with _KEY_INDEX_CACHE_LOCK:
        if _KEY_INDEX_CACHE.get((index.signature[0], key_field)) is index:
            del _KEY_INDEX_CACHE[(index.signature[0], key_field)]
    try:
        _key_index_path(path, Path(index.signature[0]).name, key_field).unlink()
    except OSError:
        pass


def _read_indexed_rows(
    path: Path,
    index: _KeyIndex,
    keys: Sequence[str],
    tokens: list[bytes],
    key_field: str,
    rows: list[dict[str, Any]],
    *,
    active: bool,
    placements: Sequence[tuple[int, bytes]] = (),
) -> bool:
    """Append ``keys``' indexed rows of one segment to ``rows`` in file order
    -- with each placed spill line (one holding a token) inserted before the
    row it was placed at -- and, for the active file, every token-holding row
    past the index, to EOF, as the scan reads it. ``False`` when the segment
    or an indexed line does not verify."""

    starts = sorted(
        (start, key)
        for key in keys
        for start in array("Q", index.offsets.get(key) or b"")
    )
    if not starts and not active and not placements:
        return True
    matches = _token_matcher(tokens)
    signature = index.signature
    spills = 0
    try:
        with Path(signature[0]).open("rb") as handle:
            opened = os.fstat(handle.fileno())
            size = int(opened.st_size)
            if (
                (int(opened.st_dev), int(opened.st_ino)) != signature[1:3]
                or size < signature[3]
                or (not active and size != signature[3])
            ):
                return False
            for start, key in starts:
                while spills < len(placements) and placements[spills][0] <= start:
                    if matches(placements[spills][1]):
                        rows.extend(_parse_jsonl_lines((placements[spills][1],)))
                    spills += 1
                handle.seek(start)
                indexed = _indexed_row(handle.readline(), key_field)
                if indexed is None or indexed[0] != key:
                    _discard_key_index(path, index, key_field)
                    return False
                rows.append(indexed[1])
            for _offset, line in placements[spills:]:
                if matches(line):
                    rows.extend(_parse_jsonl_lines((line,)))
            if active:
                handle.seek(index.complete_offset)
                rows.extend(_rows_containing(handle, tokens))
    except (OSError, ValueError, RecursionError):
        return False
    return True


def _indexed_key_rows(
    path: Path, key: str, key_field: str
) -> list[dict[str, Any]] | None:
    """The rows the exact single-key scan yields for ``key``, oldest first,
    read through the key indexes; ``None`` when they cannot answer exactly
    (no exact raw token, a spill without a settled merge plan, or a segment
    that does not verify). Placed spill rows are inserted where
    ``iter_events``' merge yields them (NF-2026-02748)."""

    token = _key_token(key)
    if token is None:
        return None
    signatures = _ledger_signatures(path)
    segments = _checkpoint_segments(path, signatures)
    placed: Mapping[int, tuple[tuple[int, bytes], ...]] = {}
    if segments is None:
        plan = _merge_plan(path, signatures)
        if plan is None or plan.active_placed or plan.pending:
            return None
        segments = (plan.archives, plan.active)
        placed = plan.placed
    archives, active = segments
    rows: list[dict[str, Any]] = []
    for position, signature in enumerate(archives):
        index = _archive_key_index(path, signature, key_field)
        if index is None or not _read_indexed_rows(
            path,
            index,
            (key,),
            [token],
            key_field,
            rows,
            active=False,
            placements=placed.get(position, ()),
        ):
            _count_key_index("fallback")
            return None
    if active is not None:
        index = _active_key_index(active, key_field)
        if index is None or not _read_indexed_rows(
            path, index, (key,), [token], key_field, rows, active=True
        ):
            _count_key_index("fallback")
            return None
    return rows


def latest_event(
    path: Path,
    key: str,
    *,
    key_field: str = "request_id",
    skip_event_kinds: tuple[str, ...] = (),
    replace: bool = False,
    drop_fields: tuple[str, ...] = (),
    keep_fields: Sequence[str] = (),
) -> dict[str, Any] | None:
    """The latest merged row for ``key`` (a copy), or ``None``.

    A cached projection for these exact fold options is served, with its
    incremental replay, as ``latest_events`` would. Otherwise one exact
    single-key fold (NF-2026-02013) of only the rows whose raw line holds the
    key's JSON-quoted value: under merge, replace, skip_event_kinds,
    drop_fields and keep_fields a row for another key cannot change this
    key's row, so the answer equals ``latest_events(...).get(key)`` while the
    full-projection cache is neither filled nor evicted. Those rows are read
    through the per-archive key index (NF-2026-00966), so a lookup costs the
    key's own lines plus the active file's unindexed tail, not the history;
    the raw scan answers whenever the index cannot. Spills and keys without
    an exact raw token (``_key_token``) use the full projection.
    """

    if isinstance(keep_fields, (str, bytes)):
        raise ValueError("keep_fields must be a sequence of field names, not a string")
    keep = tuple(sorted(set(keep_fields)))
    options: dict[str, Any] = {
        "key_field": key_field,
        "skip_event_kinds": skip_event_kinds,
        "replace": replace,
        "drop_fields": drop_fields,
        "keep_fields": keep,
    }
    with _LATEST_EVENT_CACHE_LOCK:
        cached = _projection_key(path, **options) in _LATEST_EVENT_CACHE
    rows: Iterable[dict[str, Any]] | None = None
    if not cached:
        rows = _indexed_key_rows(path, key, key_field)
        if rows is None:
            rows = _iter_events_containing(path, [_key_token(key)])
    if rows is None:
        row = _latest_view(path, **options).get(key)
        return None if row is None else _copy_row(row)
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if str(row.get(key_field) or "") == key:
            _merge_latest_row(
                latest,
                row,
                key_field,
                skip_event_kinds=skip_event_kinds,
                replace=replace,
                drop_fields=drop_fields,
                keep_fields=keep,
            )
    # Every retained value came from this fold's own parse: nothing is shared.
    return latest.get(key)


def latest_events_where(
    path: Path,
    predicate: Callable[[str, Mapping[str, Any]], bool],
    *,
    key_field: str = "request_id",
    skip_event_kinds: tuple[str, ...] = (),
    replace: bool = False,
    drop_fields: tuple[str, ...] = (),
) -> dict[str, dict[str, Any]]:
    """Latest merged rows for which ``predicate(key, row)`` is true, copying
    only those rows. ``predicate`` sees the retained row and must neither
    mutate nor keep a reference to it."""

    view = _latest_view(
        path,
        key_field=key_field,
        skip_event_kinds=skip_event_kinds,
        replace=replace,
        drop_fields=drop_fields,
    )
    return {
        key: _copy_row(value) for key, value in view.items() if predicate(key, value)
    }


def latest_event_cache_stats() -> dict[str, int]:
    """Entry count, estimated retained bytes and the configured bounds of the
    latest-event projection cache, plus ``refused_oversize``: how many built
    projections the cache refused to retain because a single one exceeded
    ``budget_bytes`` (each such refusal means the next read is a cold rebuild,
    NF-2026-02915)."""

    with _LATEST_EVENT_CACHE_LOCK:
        return {
            "entries": len(_LATEST_EVENT_CACHE),
            "estimated_bytes": sum(
                _projection_weight(item) for item in _LATEST_EVENT_CACHE.values()
            ),
            "budget_bytes": _LATEST_EVENT_CACHE_MAX_BYTES,
            "max_entries": _LATEST_EVENT_CACHE_MAX_ENTRIES,
            "refused_oversize": _LATEST_EVENT_CACHE_REFUSALS["refused_oversize"],
        }


def reset_latest_event_cache() -> None:
    """Drop every retained latest-event projection, in-memory key index and
    merge-plan memo, and zero the refusal counter (costs one cold replay;
    persisted checkpoints, key indexes and segment sidecars stay)."""

    reset_key_index_cache()
    reset_merge_plan_cache()
    with _LATEST_EVENT_CACHE_LOCK:
        _LATEST_EVENT_CACHE.clear()
        _LATEST_EVENT_CACHE_REFUSALS["refused_oversize"] = 0


# --- Spill-aware merge plan and per-archive memos (NF-2026-02748) ----------
#
# Measured on a hosted Linux project (0.13.35/0.13.36): an idle MCP server
# opened all 42 rotated archives (~2.1 GB) at once and read each from byte 0
# about every 10 s (fds 66 -> 12 -> 66, ~290 MB/s, one core pinned), and the
# same pass ran inside review calls (16-47 minutes). Only ``iter_events``'
# spill heap merge opens every segment at once, and one spill segment -- they
# are never removed -- switched every incremental reader off: checkpoints, key
# indexes, the request and state projections and the warm append replay all
# refused it, so every read replayed the whole history.
#
# The heap merge is reproducible segment by segment. A spill holds one row,
# so popping it never changes another stream's head: the merge is the ledger
# streams' own merge with each spill row inserted before the first row that
# orders after it ((timestamp, segment index) order; archives sort before
# spills, the active file after). When every archive's largest merge key is
# at most the first key of every later non-empty ledger stream, the ledger
# streams' merge IS their concatenation. Each spill then lands at one
# (segment, byte offset) -- a pure function of immutable bytes, persisted like
# the key indexes -- and every reader folds segments sequentially with those
# rows inserted: archives through checkpoints, key indexes and per-archive
# state rows (each read once per (archive, rule)), the active file through its
# appended tail. A ledger that does not satisfy that order, a spill holding
# more than one row, or a segment that does not verify yields no plan, and the
# caller keeps the full heap-merge replay: the same answer, only slower.

_SIDECAR_SCHEMA_ID = "aiworkhub.process_event_segment_sidecar.v1"
_SIDECAR_RULE_VERSION = 1
_PROFILE_SUFFIX = ".mergekey"
_PLACEMENT_SUFFIX = ".spillpos"
_STATE_ROWS_SUFFIX = ".staterows"
_SEGMENT_SIDECAR_SUFFIXES = (
    _KEY_INDEX_SUFFIX,
    _PROFILE_SUFFIX,
    _PLACEMENT_SUFFIX,
    _STATE_ROWS_SUFFIX,
)
_SIDECAR_SMALL_PAYLOAD_MAX_BYTES = 1024 * 1024
_STATE_ROWS_PAYLOAD_MAX_BYTES = 64 * 1024 * 1024
_MERGE_MEMO_MAX_ENTRIES = 4096
_MERGE_MEMO_MAX_BYTES = 64 * 1024 * 1024
_ACTIVE_SCAN_MAX_ENTRIES = 32


@dataclass(frozen=True)
class _MemoEntry:
    value: Any
    estimated_bytes: int = 0


_MERGE_MEMO_LOCK = threading.RLock()
_MERGE_MEMO: OrderedDict[tuple[Any, ...], _MemoEntry] = OrderedDict()
_MERGE_STATS_LOCK = threading.Lock()
_MERGE_STATS: dict[str, int] = {}


def _count_merge(outcome: str) -> None:
    with _MERGE_STATS_LOCK:
        _MERGE_STATS[outcome] = _MERGE_STATS.get(outcome, 0) + 1


def merge_plan_stats() -> dict[str, int]:
    """Process-local merge-plan, sidecar and per-archive memo outcomes plus
    the memo footprint (``planned`` / ``refused:<cause>`` per plan request)."""

    return _stats_snapshot(
        _MERGE_STATS_LOCK, _MERGE_STATS, _MERGE_MEMO_LOCK, _MERGE_MEMO,
        _MERGE_MEMO_MAX_BYTES,
    )


def reset_merge_plan_cache() -> None:
    """Drop every in-memory archive profile, spill row, placement, state-row
    memo and active-file scan (persisted sidecars stay valid)."""

    with _MERGE_MEMO_LOCK:
        _MERGE_MEMO.clear()
    with _ACTIVE_SCAN_LOCK:
        _ACTIVE_SCANS.clear()


def _memo_get(key: tuple[Any, ...]) -> _MemoEntry | None:
    with _MERGE_MEMO_LOCK:
        entry = _MERGE_MEMO.get(key)
        if entry is not None:
            _MERGE_MEMO.move_to_end(key)
        return entry


def _memo_put(key: tuple[Any, ...], value: Any, estimated_bytes: int) -> None:
    _cache_bounded_projection(
        _MERGE_MEMO,
        _MERGE_MEMO_LOCK,
        key,
        _MemoEntry(value, estimated_bytes),
        _MERGE_MEMO_MAX_ENTRIES,
        max_bytes=_MERGE_MEMO_MAX_BYTES,
    )


def _parse_row(raw_line: bytes) -> dict[str, Any] | None:
    """The JSON object on one raw ledger line, or ``None`` (any other line)."""

    try:
        row = json.loads(raw_line.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    return row if isinstance(row, dict) else None


def _splits_differently(raw_line: bytes) -> bool:
    """True when text-mode reading (``iter_events``' merge) would split this
    binary line in two: an inner CR. A CRLF or CR line end parses the same."""

    return b"\r" in raw_line.rstrip(b"\r\n")


def _segment_coverage(signature: _FileSignature) -> list[Any]:
    return [Path(signature[0]).name, int(signature[3]), int(signature[4])]


def _sidecar_path(path: Path, segment_name: str, rule: str, suffix: str) -> Path:
    digest = hashlib.sha256(rule.encode("utf-8")).hexdigest()[:16]
    return checkpoint_dir(path) / f"{segment_name}.{digest}{suffix}"


def _write_sidecar(
    path: Path,
    target: Path,
    fields: Mapping[str, Any],
    entries: Iterable[Any],
    *,
    max_payload_bytes: int,
) -> None:
    """Publish one segment sidecar in the keyed-file format (best effort: a
    failure costs the next cold read one rescan of that segment)."""

    header = (
        json.dumps(
            {
                "schema_id": _SIDECAR_SCHEMA_ID,
                "rule_version": _SIDECAR_RULE_VERSION,
                **fields,
            },
            ensure_ascii=True,
            sort_keys=True,
        ).encode("ascii")
        + b"\n"
    )
    if len(header) > _CHECKPOINT_HEADER_MAX_BYTES:
        _count_merge("sidecar_write_skipped_oversize")
        return
    outcome = _publish_keyed_file(
        target, header, entries, max_payload_bytes=max_payload_bytes
    )
    _count_merge(f"sidecar_{outcome}")
    if outcome == "written":
        _prune_key_indexes(path)


def _read_sidecar(
    target: Path,
    fields: Mapping[str, Any],
    newest_mtime_ns: int,
    *,
    max_payload_bytes: int,
) -> list[Any] | None:
    """The verified payload entries of one sidecar whose header names exactly
    ``fields``, or ``None`` (missing, stale, corrupt, other schema or rule)."""

    try:
        info = target.lstat()
    except FileNotFoundError:
        _count_merge("sidecar_absent")
        return None
    except OSError:
        _count_merge("sidecar_rejected")
        return None
    entries: list[Any] | None = None
    if (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and info.st_size <= max_payload_bytes + 2 * _CHECKPOINT_HEADER_MAX_BYTES
        # Stale: written before a segment it describes.
        and info.st_mtime_ns >= newest_mtime_ns
    ):
        entries = _decode_sidecar(target, fields)
    _count_merge("sidecar_rejected" if entries is None else "sidecar_loaded")
    return entries


def _decode_sidecar(target: Path, fields: Mapping[str, Any]) -> list[Any] | None:
    entries: list[Any] = []

    def add(line: bytes) -> bool:
        if not line.endswith(b"\n"):
            return False
        entries.append(json.loads(line))
        return True

    try:
        with target.open("rb") as handle:
            header_line = handle.readline(_CHECKPOINT_HEADER_MAX_BYTES + 1)
            if not header_line.endswith(b"\n"):
                return None
            header = json.loads(header_line)
            if (
                not isinstance(header, dict)
                or header.get("schema_id") != _SIDECAR_SCHEMA_ID
                or header.get("rule_version") != _SIDECAR_RULE_VERSION
                or any(header.get(name) != value for name, value in fields.items())
            ):
                return None
            if not _verified_payload(handle, add):
                return None
    except (OSError, ValueError, RecursionError):
        return None
    return entries


def _single_entry(entries: list[Any] | None) -> Any:
    return entries[0] if entries is not None and len(entries) == 1 else None


@dataclass(frozen=True)
class _ArchiveProfile:
    """The merge keys of one archive's first and largest row (both ``None``
    for an archive without a row)."""

    first: str | None
    largest: str | None


def _scan_archive_profile(signature: _FileSignature) -> _ArchiveProfile | None:
    reader = _BoundedActiveRead(Path(signature[0]), signature)
    first: str | None = None
    largest: str | None = None
    try:
        for raw_line in reader.lines():
            # The heap merge reads in text mode, which also splits a line on
            # an inner bare CR; such an archive keeps the full replay.
            if _splits_differently(raw_line):
                return None
            row = _parse_row(raw_line)
            if row is None:
                continue
            key = _merge_order_key(row)
            if first is None or largest is None:
                first = largest = key
            elif key > largest:
                largest = key
    except RecursionError:
        return None
    return _ArchiveProfile(first, largest) if reader.verified else None


def _archive_profile(path: Path, signature: _FileSignature) -> _ArchiveProfile | None:
    """One archive's merge keys: memo, then its persisted sidecar, then one
    scan (persisted for every later process)."""

    memo_key = ("profile", signature)
    entry = _memo_get(memo_key)
    if entry is not None:
        return entry.value
    coverage = _segment_coverage(signature)
    target = _sidecar_path(path, coverage[0], "merge_profile", _PROFILE_SUFFIX)
    fields = {"kind": "merge_profile", "segment": coverage}
    stored = _single_entry(
        _read_sidecar(
            target,
            fields,
            int(signature[4]),
            max_payload_bytes=_SIDECAR_SMALL_PAYLOAD_MAX_BYTES,
        )
    )
    profile: _ArchiveProfile | None = None
    if stored == [None, None]:
        profile = _ArchiveProfile(None, None)
    elif (
        isinstance(stored, list)
        and len(stored) == 2
        and all(isinstance(item, str) for item in stored)
        and stored[0] <= stored[1]
    ):
        profile = _ArchiveProfile(stored[0], stored[1])
    if profile is None:
        profile = _scan_archive_profile(signature)
        if profile is None:
            _count_merge("profile_unusable")
            return None
        _count_merge("profile_built")
        _write_sidecar(
            path,
            target,
            fields,
            [[profile.first, profile.largest]],
            max_payload_bytes=_SIDECAR_SMALL_PAYLOAD_MAX_BYTES,
        )
    _memo_put(memo_key, profile, 256)
    return profile


@dataclass(frozen=True)
class _SpillRow:
    signature: _FileSignature
    name: str
    # The heap index order among segments (ledger_paths order).
    order: int
    key: str
    # The raw row line, newline-terminated.
    line: bytes


def _read_spill(signature: _FileSignature) -> tuple[bool, tuple[str, bytes] | None]:
    """(usable, (merge key, line)) of one spill; a usable spill without a
    valid row is an empty merge stream (``(True, None)``)."""

    reader = _BoundedActiveRead(Path(signature[0]), signature)
    found: tuple[str, bytes] | None = None
    try:
        for raw_line in reader.lines():
            if _splits_differently(raw_line):
                return False, None
            row = _parse_row(raw_line)
            if row is None:
                continue
            if found is not None:
                # More than one row: popping it would change its own stream.
                return False, None
            line = raw_line if raw_line.endswith(b"\n") else raw_line + b"\n"
            found = (_merge_order_key(row), line)
    except RecursionError:
        return False, None
    return reader.verified, found


def _spill_entry(signature: _FileSignature) -> tuple[bool, tuple[str, bytes] | None]:
    memo_key = ("spill", signature)
    entry = _memo_get(memo_key)
    if entry is not None:
        return True, entry.value
    usable, found = _read_spill(signature)
    if usable:
        _memo_put(memo_key, found, 256 + (len(found[1]) if found else 0))
    return usable, found


def _scan_placement(signature: _FileSignature, key: str) -> int | None:
    """Byte offset of the archive's first row whose merge key exceeds ``key``."""

    reader = _BoundedActiveRead(Path(signature[0]), signature)
    position = 0
    try:
        for raw_line in reader.lines():
            start = position
            position += len(raw_line)
            row = _parse_row(raw_line)
            if row is not None and _merge_order_key(row) > key:
                return start
    except RecursionError:
        return None
    return None


def _archive_placement(
    path: Path, archive: _FileSignature, spill: _SpillRow
) -> int | None:
    """Where ``spill``'s row lands inside ``archive``: memo, persisted sidecar,
    then one scan of that archive (persisted)."""

    memo_key = ("place", archive, spill.signature)
    entry = _memo_get(memo_key)
    if entry is not None:
        return entry.value
    fields = {
        "kind": "spill_placement",
        "segment": _segment_coverage(spill.signature),
        "archive": _segment_coverage(archive),
        "key": spill.key,
    }
    target = _sidecar_path(path, spill.name, "spill_placement", _PLACEMENT_SUFFIX)
    stored = _single_entry(
        _read_sidecar(
            target,
            fields,
            max(int(archive[4]), int(spill.signature[4])),
            max_payload_bytes=_SIDECAR_SMALL_PAYLOAD_MAX_BYTES,
        )
    )
    offset = stored if type(stored) is int and 0 <= stored < int(archive[3]) else None
    if offset is None:
        offset = _scan_placement(archive, spill.key)
        if offset is None:
            _count_merge("placement_unusable")
            return None
        _count_merge("placement_built")
        _write_sidecar(
            path,
            target,
            fields,
            [offset],
            max_payload_bytes=_SIDECAR_SMALL_PAYLOAD_MAX_BYTES,
        )
    _memo_put(memo_key, offset, 128)
    return offset


@dataclass(frozen=True)
class _ActiveScan:
    identity: tuple[int, int]
    scanned: int
    first: str | None
    largest: str | None
    placed: Mapping[str, int]


_ACTIVE_SCAN_LOCK = threading.Lock()
_ACTIVE_SCANS: OrderedDict[str, _ActiveScan] = OrderedDict()


def _active_scan(
    active: _FileSignature, tail: Sequence[_SpillRow]
) -> tuple[str | None, tuple[tuple[int, bytes], ...], tuple[bytes, ...]] | None:
    """The active file's first merge key, the places of the ``tail`` spills
    inside it (before its first row ordering at or after each) and the spill
    lines that order after every row so far. Only the bytes appended since
    the previous call are parsed. ``None`` when that cannot be told exactly
    (a bare CR, a changed file, or a row still being written that decides the
    head or a spill's place)."""

    identity = (int(active[1]), int(active[2]))
    with _ACTIVE_SCAN_LOCK:
        memo = _ACTIVE_SCANS.get(active[0])
    fresh = _ActiveScan(identity, 0, None, None, {})
    if memo is None or memo.identity != identity or memo.scanned > int(active[3]):
        memo = fresh
    unplaced = [spill for spill in tail if spill.name not in memo.placed]
    if memo.largest is not None and any(spill.key <= memo.largest for spill in unplaced):
        # A new spill orders before a row already scanned: place from the start.
        memo = fresh
        unplaced = list(tail)
    placed = dict(memo.placed)
    first, largest = memo.first, memo.largest
    reader = _BoundedActiveRead(Path(active[0]), active, start=memo.scanned)
    position = memo.scanned
    try:
        for raw_line in reader.lines():
            start = position
            position += len(raw_line)
            if not raw_line.endswith(b"\n"):
                continue
            if _splits_differently(raw_line):
                return None
            row = _parse_row(raw_line)
            if row is None:
                continue
            key = _merge_order_key(row)
            if first is None or largest is None:
                first = largest = key
            elif key > largest:
                largest = key
            while unplaced and unplaced[0].key <= key:
                placed[unplaced.pop(0).name] = start
    except RecursionError:
        return None
    if not reader.verified:
        return None
    scanned = reader.complete_offset
    if scanned < int(active[3]) and (unplaced or first is None):
        return None
    with _ACTIVE_SCAN_LOCK:
        _ACTIVE_SCANS[active[0]] = _ActiveScan(identity, scanned, first, largest, placed)
        _ACTIVE_SCANS.move_to_end(active[0])
        while len(_ACTIVE_SCANS) > _ACTIVE_SCAN_MAX_ENTRIES:
            _ACTIVE_SCANS.popitem(last=False)
    # Stable: spills sharing a place keep their (key, order) merge order.
    placements = tuple(
        sorted(
            ((placed[spill.name], spill.line) for spill in tail if spill.name in placed),
            key=lambda item: item[0],
        )
    )
    return first, placements, tuple(spill.line for spill in unplaced)


@dataclass(frozen=True)
class _MergePlan:
    archives: tuple[_FileSignature, ...]
    active: _FileSignature | None
    # archive index -> ((byte offset, spill line), ...) in merge order
    placed: Mapping[int, tuple[tuple[int, bytes], ...]]
    active_placed: tuple[tuple[int, bytes], ...]
    # Spill lines ordering after every active row so far (folded last).
    pending: tuple[bytes, ...]
    # (archive index, offset, spill name, size, mtime_ns) per placed spill.
    coverage: tuple[tuple[int, int, str, int, int], ...]


def _split_active(
    path: Path, signatures: tuple[_FileSignature, ...]
) -> tuple[tuple[_FileSignature, ...], _FileSignature | None]:
    """(immutable segments, active file signature or ``None``)."""

    if signatures and signatures[-1][0] == str(path.resolve(strict=False)):
        return signatures[:-1], signatures[-1]
    return signatures, None


def _merge_plan(
    path: Path, signatures: tuple[_FileSignature, ...] | None
) -> _MergePlan | None:
    """The exact segment-by-segment equivalent of ``iter_events``' heap merge
    over ``signatures``, or ``None`` when there is none (counted by cause)."""

    plan, outcome = _build_merge_plan(path, signatures)
    _count_merge(outcome)
    return plan


def _build_merge_plan(
    path: Path, signatures: tuple[_FileSignature, ...] | None
) -> tuple[_MergePlan | None, str]:
    if signatures is None:
        return None, "refused:undescribable"
    immutable, active = _split_active(path, signatures)
    archives: list[_FileSignature] = []
    spills: list[_SpillRow] = []
    for order, item in enumerate(immutable):
        if not _is_spill(path, Path(item[0])):
            if spills:
                return None, "refused:segment_order"
            archives.append(item)
            continue
        usable, found = _spill_entry(item)
        if not usable:
            return None, "refused:spill"
        if found is not None:
            spills.append(_SpillRow(item, Path(item[0]).name, order, found[0], found[1]))
    profiles: list[_ArchiveProfile] = []
    for item in archives:
        profile = _archive_profile(path, item)
        if profile is None:
            return None, "refused:archive_profile"
        profiles.append(profile)
    spills.sort(key=lambda spill: (spill.key, spill.order))
    placed: dict[int, list[tuple[int, bytes]]] = {}
    coverage: list[tuple[int, int, str, int, int]] = []
    tail: list[_SpillRow] = []
    for spill in spills:
        target = next(
            (
                position
                for position, profile in enumerate(profiles)
                if profile.largest is not None and profile.largest > spill.key
            ),
            None,
        )
        if target is None:
            tail.append(spill)
            continue
        offset = _archive_placement(path, archives[target], spill)
        if offset is None:
            return None, "refused:placement"
        placed.setdefault(target, []).append((offset, spill.line))
        coverage.append(
            (target, offset, spill.name, int(spill.signature[3]), int(spill.signature[4]))
        )
    first: str | None = None
    active_placed: tuple[tuple[int, bytes], ...] = ()
    pending = tuple(spill.line for spill in tail)
    if active is not None:
        scanned = _active_scan(active, tail)
        if scanned is None:
            return None, "refused:active_unsettled"
        first, active_placed, pending = scanned
    # The ledger streams' merge is their concatenation only when no archive
    # holds a key above a later stream's head.
    floor = first
    for profile in reversed(profiles):
        if profile.first is None or profile.largest is None:
            continue
        if floor is not None and profile.largest > floor:
            return None, "refused:unordered"
        if floor is None or profile.first < floor:
            floor = profile.first
    return (
        _MergePlan(
            archives=tuple(archives),
            active=active,
            placed={position: tuple(items) for position, items in placed.items()},
            active_placed=active_placed,
            pending=pending,
            coverage=tuple(coverage),
        ),
        "planned",
    )


def _interleave_state_rows(
    archive_rows: Sequence[tuple[int, dict[str, Any]]],
    placements: Sequence[tuple[int, bytes]],
    wanted_set: frozenset[str],
) -> Iterator[dict[str, Any]]:
    """One archive's state rows with its placed spill rows (those in a wanted
    state) inserted before the row each was placed at."""

    spills = 0
    for offset, row in archive_rows:
        while spills < len(placements) and placements[spills][0] <= offset:
            spill = _parse_row(placements[spills][1])
            spills += 1
            if spill is not None and _row_has_state(spill, wanted_set):
                yield spill
        yield row
    for _offset, line in placements[spills:]:
        spill = _parse_row(line)
        if spill is not None and _row_has_state(spill, wanted_set):
            yield spill


def _scan_state_rows(
    signature: _FileSignature, tokens: list[bytes], wanted_set: frozenset[str]
) -> tuple[tuple[int, dict[str, Any]], ...] | None:
    reader = _BoundedActiveRead(Path(signature[0]), signature)
    matches = _token_matcher(tokens)
    position = 0
    rows: list[tuple[int, dict[str, Any]]] = []
    try:
        for raw_line in reader.lines():
            start = position
            position += len(raw_line)
            if not matches(raw_line):
                continue
            row = _parse_row(raw_line)
            if row is not None and _row_has_state(row, wanted_set):
                rows.append((start, row))
    except RecursionError:
        return None
    return tuple(rows) if reader.verified else None


def _stored_state_rows(
    entries: list[Any] | None, size: int, wanted_set: frozenset[str]
) -> tuple[tuple[int, dict[str, Any]], ...] | None:
    if entries is None:
        return None
    rows: list[tuple[int, dict[str, Any]]] = []
    previous = -1
    for entry in entries:
        if not (
            isinstance(entry, list)
            and len(entry) == 2
            and type(entry[0]) is int
            and previous < entry[0] < size
            and isinstance(entry[1], dict)
            and _row_has_state(entry[1], wanted_set)
        ):
            return None
        previous = entry[0]
        rows.append((entry[0], entry[1]))
    return tuple(rows)


def _archive_state_rows(
    path: Path,
    signature: _FileSignature,
    wanted: tuple[str, ...],
    tokens: list[bytes],
) -> tuple[tuple[int, dict[str, Any]], ...] | None:
    """(offset, row) of every row of one archive whose ``state`` is wanted:
    memo, persisted sidecar, then one token-prefiltered scan (persisted), so
    an archive is read once per (archive, state set)."""

    memo_key = ("state_rows", signature, wanted)
    entry = _memo_get(memo_key)
    if entry is not None:
        return entry.value
    wanted_set = frozenset(wanted)
    coverage = _segment_coverage(signature)
    fields = {"kind": "state_rows", "segment": coverage, "states": list(wanted)}
    target = _sidecar_path(
        path, coverage[0], json.dumps(["state_rows", *wanted]), _STATE_ROWS_SUFFIX
    )
    rows = _stored_state_rows(
        _read_sidecar(
            target,
            fields,
            int(signature[4]),
            max_payload_bytes=_STATE_ROWS_PAYLOAD_MAX_BYTES,
        ),
        int(signature[3]),
        wanted_set,
    )
    if rows is None:
        rows = _scan_state_rows(signature, tokens, wanted_set)
        if rows is None:
            _count_merge("state_rows_unusable")
            return None
        _count_merge("state_rows_built")
        _write_sidecar(
            path,
            target,
            fields,
            ([offset, row] for offset, row in rows),
            max_payload_bytes=_STATE_ROWS_PAYLOAD_MAX_BYTES,
        )
    _memo_put(
        memo_key, rows, 64 + sum(_estimate_value_bytes(row) for _offset, row in rows)
    )
    return rows


def sealed_request_field(path: Path, field: str) -> dict[str, Any]:
    """``{request_id: value}`` of a field sealed once per request and never rewritten.

    A seal such as ``quality_review_attempt`` is written on a request's
    reservation row, and later lifecycle rows (the supervisor's ``running``
    row, terminal rows) omit it, so the launcher's REPLACE projection loses it
    for the rest of the attempt's life (NF-2026-01131). The cached MERGE fold of
    the same ledger keeps the last value any row carried, which for an
    immutable seal is the reservation's own. Lifecycle state is never read
    from here: that stays the replace projection's latest row.

    The fold is its own small cached projection (NF-2026-02009): it retains
    only ``request_id`` and ``field``, so it fits the cache bound and a warm
    call replays only appended bytes, where the full merge fold (~347 MB on
    the live ledger) was never cached and cold-replayed under the launcher's
    registry lock. Only the returned seal mappings are copied.
    """

    view = _latest_view(
        path,
        key_field="request_id",
        skip_event_kinds=(),
        replace=False,
        drop_fields=(),
        keep_fields=("request_id", field),
    )
    return {
        key: _copy_row(row[field])
        for key, row in view.items()
        if isinstance(row.get(field), Mapping)
    }


# --- Bounded multi-request event projection ---------------------------------
#
# ``latest_events`` answers "what is the newest row per key".  A review drain
# asks a different question of the same bytes: "what is the FULL history of
# these particular request ids".  Answering it by filtering a fresh
# ``iter_events`` pass per request made recovery O(ledger x action): every
# reviewer launch appends, the launcher's request projection was invalidated
# wholesale by any append, and so the measured 22-action backlog replayed the
# whole ledger once per action.
#
# This projection folds ONE canonical pass into a bounded set of tracked keys,
# and a subsequent append parses only the bytes added after the last complete
# row -- it never discards the rows already folded for unrelated requests.

# NF-2026-02443: a cap of 64 keys let a reconciler that tracks more launched
# requests evict its own keys every pass, so every status call was a cold miss
# re-reading all history. The key cap is now generous and memory is bounded by
# estimated retained bytes through ``_cache_bounded_projection``'s weight:
# keys the current call did not ask for are trimmed first.
#
# NF-2026-02700: one reconciler owner drains every hosted project, and each
# project ledger is its own projection. An 8-entry cap made more than 8 ledgers
# evict each other in round-robin, so every drain re-collected every launched
# attempt cold, one full-ledger pass per status call (measured: 10 ledgers x
# 24 attempts = 240 passes per drain). Memory stays bounded by the shared byte
# budget; the entry cap only bounds per-entry bookkeeping.
_REQUEST_EVENT_PROJECTION_MAX_KEYS = 4096
_REQUEST_EVENT_CACHE_MAX_ENTRIES = 256
_REQUEST_EVENT_CACHE_MAX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class _RequestEventProjection:
    signatures: tuple[_FileSignature, ...]
    complete_active_offset: int
    events: dict[str, list[dict[str, Any]]]
    # Estimated retained bytes per tracked key, and their sum (the weight).
    key_bytes: Mapping[str, int] = _dataclass_field(default_factory=dict)
    estimated_bytes: int = 0
    # False when spill rows were folded after the active file's last row (a
    # later active row may order before them) or the fold was a heap merge.
    appendable: bool = True


# (resolved ledger path, key field).  The key field joins the identity for the
# same reason it does for ``latest_events``: a projection bucketed by
# ``request_id`` must never answer a question asked about ``task_id``.
_RequestProjectionKey = tuple[str, str]

_REQUEST_EVENT_CACHE_LOCK = threading.RLock()
_REQUEST_EVENT_CACHE: OrderedDict[
    _RequestProjectionKey, _RequestEventProjection
] = OrderedDict()

# NF-2026-02700: the key NAMES (never rows) of a projection the cache let go
# of. When the byte budget makes ledgers evict each other, the next cold call
# for that ledger re-collects every remembered key in one pass instead of one
# pass per later single-key ``status`` call. Bounded by entries and total keys;
# consumed by that cold call.
_REQUEST_EVENT_KEY_MEMORY_MAX_KEYS = 65536
_REQUEST_EVENT_KEY_MEMORY: OrderedDict[
    _RequestProjectionKey, tuple[str, ...]
] = OrderedDict()


def _remember_request_keys(
    cache_key: _RequestProjectionKey, projection: _RequestEventProjection
) -> None:
    """``on_evict`` hook; runs under ``_REQUEST_EVENT_CACHE_LOCK``."""

    keys = tuple(projection.events)
    if not keys:
        return
    memory = _REQUEST_EVENT_KEY_MEMORY
    memory[cache_key] = keys
    memory.move_to_end(cache_key)
    total = sum(len(item) for item in memory.values())
    while len(memory) > 1 and (
        total > _REQUEST_EVENT_KEY_MEMORY_MAX_KEYS
        or len(memory) > _REQUEST_EVENT_CACHE_MAX_ENTRIES
    ):
        total -= len(memory.popitem(last=False)[1])


def reset_request_event_cache() -> None:
    """Drop every retained request projection.

    The cache is never an authority, so this costs at most one cold replay. It
    exists so a caller -- or a test asserting cold-path behaviour -- can pin
    the projection to a known empty state. The hit/miss counters restart too.
    """

    with _REQUEST_EVENT_CACHE_LOCK:
        _REQUEST_EVENT_CACHE.clear()
        _REQUEST_EVENT_KEY_MEMORY.clear()
        _REQUEST_EVENT_STATS.clear()


# NF-2026-02700: measured hit/miss/reason counters for ``events_for_requests``.
# ``full_scan`` counts every pass over the ledger bytes a call paid for; the
# other names say which path answered (``signature_hit``, ``replay_hit``) or
# why a call fell through (``replay_refused:<cause>``, ``key_miss``, ``cold``,
# ``keys_trimmed``, ``entry_evicted``, ``projection_dropped``).
_REQUEST_EVENT_STATS: dict[str, int] = {}


def _note_request_event(reason: str, amount: int = 1) -> None:
    with _REQUEST_EVENT_CACHE_LOCK:
        _REQUEST_EVENT_STATS[reason] = _REQUEST_EVENT_STATS.get(reason, 0) + amount


def request_event_cache_stats() -> dict[str, int]:
    """A copy of the request-projection counters plus the current residency."""

    with _REQUEST_EVENT_CACHE_LOCK:
        stats = dict(_REQUEST_EVENT_STATS)
        stats["entries"] = len(_REQUEST_EVENT_CACHE)
        stats["estimated_bytes"] = sum(
            _projection_weight(item) for item in _REQUEST_EVENT_CACHE.values()
        )
    return stats


def _distinct_request_keys(request_ids: Iterable[Any]) -> list[str]:
    """Order-preserving unique keys, by exact string identity only.

    A non-string id is dropped rather than coerced: ``str(123)`` would let a
    row whose ``request_id`` is the integer 123 answer for the request id
    ``"123"``, which is exactly the identity confusion this projection must
    not introduce.
    """

    keys: list[str] = []
    seen: set[str] = set()
    for value in request_ids:
        if not isinstance(value, str) or value in seen:
            continue
        seen.add(value)
        keys.append(value)
    return keys


def _fold_request_rows(
    events: dict[str, list[dict[str, Any]]],
    rows: Iterable[dict[str, Any]],
    key_field: str,
    key_bytes: dict[str, int] | None = None,
) -> None:
    """Append each row to its tracked bucket, by exact key identity.

    A row whose key is untracked is skipped, never created: a key that was
    never asked for must not silently start being retained, and a key that was
    asked for always has a bucket already. ``key_bytes``, when given, gains
    each appended row's estimated retained bytes under its key.
    """

    for row in rows:
        value = row.get(key_field)
        if not isinstance(value, str):
            continue
        bucket = events.get(value)
        if bucket is not None:
            bucket.append(row)
            if key_bytes is not None:
                key_bytes[value] = key_bytes.get(value, 0) + _estimate_value_bytes(row)


def _bucket_bytes(key: str, rows: Iterable[Mapping[str, Any]]) -> int:
    return _estimate_value_bytes(key) + sum(_estimate_value_bytes(row) for row in rows)


def _complete_lines(
    lines: Iterable[bytes], limit: int, consumed: list[int]
) -> Iterator[bytes]:
    """The newline-terminated lines wholly inside the first ``limit`` bytes;
    ``consumed[0]`` accumulates their length (the complete-row offset)."""

    for raw_line in lines:
        if not raw_line.endswith(b"\n") or consumed[0] + len(raw_line) > limit:
            return
        consumed[0] += len(raw_line)
        yield raw_line


def _indexed_snapshot_fold(
    path: Path,
    keys: list[str],
    snapshot: tuple[_FileSignature, ...],
    key_field: str,
) -> tuple[dict[str, list[dict[str, Any]]], int, bool] | None:
    """``keys``' histories of exactly ``snapshot`` through the key indexes.

    Every archive answers from its persisted per-archive key index
    (NF-2026-00966), so only the requested keys' own lines are read and an
    archive is scanned once per (archive, key field) ever, not once per cold
    call (NF-2026-02748). Spill rows land at their merge-plan places. Returns
    (events, active complete offset, appendable), or ``None`` when the index
    cannot answer exactly (a key without an exact raw token, no merge plan,
    a segment or indexed line that does not verify).
    """

    tokens = _exact_tokens([_key_token(key) for key in keys])
    if tokens is None:
        return None
    immutable, active = _split_active(path, snapshot)
    archives = immutable
    plan: _MergePlan | None = None
    if any(_is_spill(path, Path(item[0])) for item in immutable):
        plan = _merge_plan(path, snapshot)
        if plan is None:
            return None
        archives = plan.archives
    rows: list[dict[str, Any]] = []
    for position, signature in enumerate(archives):
        index = _archive_key_index(path, signature, key_field)
        if index is None or not _read_indexed_rows(
            path,
            index,
            keys,
            tokens,
            key_field,
            rows,
            active=False,
            placements=plan.placed.get(position, ()) if plan is not None else (),
        ):
            _count_key_index("fallback")
            return None
    events: dict[str, list[dict[str, Any]]] = {key: [] for key in keys}
    _fold_request_rows(events, rows, key_field)
    offset = 0
    if active is not None:
        reader = _BoundedActiveRead(
            Path(active[0]),
            active,
            placements=plan.active_placed if plan is not None else (),
        )
        complete = (line for line in reader.lines() if line.endswith(b"\n"))
        _fold_request_rows(events, _rows_containing(complete, tokens), key_field)
        if not reader.verified:
            return None
        offset = reader.complete_offset
    pending = plan.pending if plan is not None else ()
    _fold_request_rows(events, _rows_containing(pending, tokens), key_field)
    return events, offset, not pending


def _fold_request_snapshot(
    path: Path,
    events: dict[str, list[dict[str, Any]]],
    snapshot: tuple[_FileSignature, ...],
    tokens: list[bytes],
    key_field: str,
) -> tuple[int, bool] | None:
    """Fold exactly the bytes ``snapshot`` describes into ``events``.

    Archives answer through their key indexes when they can
    (``_indexed_snapshot_fold``); otherwise each segment is checked by device,
    inode and length when opened and scanned. The active file is read only up
    to its snapshot length, so appends made while the scan runs never enter it
    and the result is the projection of ``snapshot`` itself. Returns the
    active complete-row offset and whether appended bytes may extend the
    projection, or ``None`` when that is not exact (a spill without a merge
    plan, or a segment replaced or unreadable).
    """

    indexed = _indexed_snapshot_fold(path, list(events), snapshot, key_field)
    if indexed is not None:
        folded, active_offset, appendable = indexed
        for key, rows in folded.items():
            events[key].extend(rows)
        _note_request_event("indexed_pass")
        return active_offset, appendable
    if any(_is_spill(path, Path(item[0])) for item in snapshot):
        return None
    resolved_path = str(path.resolve(strict=False))
    offset = [0]
    try:
        for index, item in enumerate(snapshot):
            active = index == len(snapshot) - 1 and item[0] == resolved_path
            with Path(item[0]).open("rb") as handle:
                opened = os.fstat(handle.fileno())
                size = int(opened.st_size)
                if (int(opened.st_dev), int(opened.st_ino)) != item[1:3] or (
                    size != item[3] and not (active and size > item[3])
                ):
                    return None
                lines: Iterable[bytes] = handle
                if active:
                    lines = _complete_lines(handle, item[3], offset)
                _fold_request_rows(events, _rows_containing(lines, tokens), key_field)
    except OSError:
        return None
    return offset[0], True


def _scan_request_events(
    path: Path,
    keys: list[str],
    *,
    key_field: str,
    snapshot: tuple[_FileSignature, ...] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], int | None, bool]:
    """One ledger pass collecting exactly ``keys``, plus the active offset.

    Only raw lines holding a key's JSON-quoted value are parsed: the fold
    buckets a row by exact string identity, so no other line can land in a
    bucket. With ``snapshot`` the pass reads exactly those bytes and returns
    their complete-row offset and whether appends may extend it; otherwise --
    or when that is not exact -- it is the canonical ``iter_events`` pass and
    the offset is ``None``.
    """

    _note_request_event("full_scan")
    _note_request_event("full_scan_keys", len(keys))
    tokens = [_json_token(key) for key in keys]
    exact = [token for token in tokens if token is not None]
    if snapshot is not None and len(exact) == len(tokens):
        events: dict[str, list[dict[str, Any]]] = {key: [] for key in keys}
        folded = _fold_request_snapshot(path, events, snapshot, exact, key_field)
        if folded is not None:
            return events, folded[0], folded[1]
        # The snapshot fold refused (spill, replaced segment): it read part of
        # the ledger and the canonical pass below reads it again.
        _note_request_event("full_scan")
        _note_request_event("snapshot_fold_refused")
    _note_request_event("canonical_pass")
    events = {key: [] for key in keys}
    rows = _iter_events_containing(path, tokens)
    _fold_request_rows(events, iter_events(path) if rows is None else rows, key_field)
    return events, None, False


def _copy_event_value(value: Any) -> Any:
    """Deep-copy one JSON ledger value so cached rows cannot be mutated."""

    return deepcopy(value)


def _request_slice(
    events: dict[str, list[dict[str, Any]]], requested: list[str]
) -> dict[str, list[dict[str, Any]]]:
    """Copy out the requested buckets so no caller can mutate the cache.

    ``dict(row)`` alone is a shallow copy: the new row still points at the
    cached nested values, so a caller mutating ``row["payload"]["x"]`` would
    edit retained state every later reader of this projection sees, and the
    cache would serve that edit back as ledger truth.  Rows are copied all the
    way down, which is what this function's isolation has always claimed.
    """

    return {
        key: [_copy_event_value(row) for row in events.get(key, ())]
        for key in requested
    }


def _cache_request_projection(
    cache_key: _RequestProjectionKey, projection: _RequestEventProjection
) -> None:
    with _REQUEST_EVENT_CACHE_LOCK:
        # Counted from lengths, so an insert allocates nothing extra.
        expected = len(_REQUEST_EVENT_CACHE) + (cache_key not in _REQUEST_EVENT_CACHE)
        _cache_bounded_projection(
            _REQUEST_EVENT_CACHE,
            _REQUEST_EVENT_CACHE_LOCK,
            cache_key,
            projection,
            _REQUEST_EVENT_CACHE_MAX_ENTRIES,
            max_bytes=_REQUEST_EVENT_CACHE_MAX_BYTES,
            on_evict=_remember_request_keys,
        )
        retained = cache_key in _REQUEST_EVENT_CACHE
        evicted = expected - len(_REQUEST_EVENT_CACHE) - (not retained)
        if evicted:
            _note_request_event("entry_evicted", evicted)
        if not retained:
            _note_request_event("projection_dropped")


def _retained_request_keys(
    requested: list[str], tracked: Iterable[str]
) -> list[str]:
    """Bound the tracked key set, keeping this call's own keys first.

    Eviction can only cost a later cold replay for the evicted key, never a
    wrong answer: an untracked key is rebuilt from the canonical ordering
    rather than reported empty.
    """

    keys = list(requested)
    seen = set(keys)
    for key in tracked:
        if len(keys) >= _REQUEST_EVENT_PROJECTION_MAX_KEYS:
            break
        if key in seen:
            continue
        seen.add(key)
        keys.append(key)
    return keys


def _rebuild_request_events(
    path: Path,
    *,
    keys: list[str],
    key_field: str,
    cache_key: _RequestProjectionKey,
    base: _RequestEventProjection | None = None,
    requested: Sequence[str] = (),
) -> dict[str, list[dict[str, Any]]]:
    """Collect ``keys`` and cache them as one projection.

    Keys ``base`` already tracks keep their folded rows and only the others are
    scanned, against exactly the bytes ``base`` describes, so a key miss no
    longer re-reads every tracked key (NF-2026-02013). An exact snapshot scan
    is cacheable even while the active file grows, so the next call replays
    only the appended bytes.
    """

    snapshot = base.signatures if base is not None else _ledger_signatures(path)
    tracked = base.events if base is not None else {}
    missing = [key for key in keys if key not in tracked]
    found, offset, appendable = _scan_request_events(
        path, missing, key_field=key_field, snapshot=snapshot
    )
    events = {key: tracked[key] if key in tracked else found[key] for key in keys}

    # The canonical-pass fallback caches only a stable read.  A rotation or
    # append concurrent with it still yields iter_events' own bounded semantics
    # to this caller, but must never seed a projection that later incremental
    # replays would extend; nor is it merged into ``base``'s snapshot.
    if offset is None and base is None and snapshot is not None:
        if snapshot == _ledger_signatures(path):
            offset = 0
            # A heap-merged spill replay cannot be extended by appended bytes.
            appendable = not any(_is_spill(path, Path(item[0])) for item in snapshot)
            if snapshot and snapshot[-1][0] == str(path.resolve(strict=False)):
                offset = _active_complete_offset(path, size=snapshot[-1][3])
                if _ledger_signatures(path) != snapshot:
                    offset = None
    if offset is None or snapshot is None:
        _note_request_event("uncached_answer")
        return events
    appendable = appendable and (base.appendable if base is not None else True)
    known = base.key_bytes if base is not None else {}
    key_bytes = {
        key: known[key] if key in known and key in tracked else _bucket_bytes(key, rows)
        for key, rows in events.items()
    }
    # Memory bound: the keys this call did not ask for are dropped, last
    # tracked first, until the projection fits its byte budget. A projection
    # whose requested keys alone exceed it is answered but not retained.
    asked = set(requested)
    total = sum(key_bytes.values())
    retained = dict(events)
    for key in reversed(keys):
        if total <= _REQUEST_EVENT_CACHE_MAX_BYTES:
            break
        if key in asked:
            continue
        total -= key_bytes.pop(key)
        retained.pop(key)
        _note_request_event("keys_trimmed")
    _cache_request_projection(
        cache_key,
        _RequestEventProjection(
            signatures=snapshot,
            complete_active_offset=offset,
            events=retained,
            key_bytes=key_bytes,
            estimated_bytes=total,
            appendable=appendable,
        ),
    )
    return events


def _replay_appended_request_events(
    path: Path,
    *,
    cached: _RequestEventProjection,
    current: tuple[_FileSignature, ...],
    resolved_path: str,
    key_field: str,
    cache_key: _RequestProjectionKey,
) -> _RequestEventProjection | None:
    """Fold only the bytes appended since ``cached`` (and cache the resulting
    projection, which is returned), or return ``None``.

    ``None`` means the change was not pure growth of the same active file --
    a rotation, spill, truncation, replacement or any immutable-segment change
    -- and the caller must replay the canonical ordering instead.  Every one of
    those is fail-closed: an unrecognised change never reuses folded rows.
    """

    old = cached.signatures
    if not cached.appendable:
        # Spill rows were folded after the active file's last row, and a
        # later active row may order before them: appended bytes are not the
        # whole delta. A plan that placed every spill stays appendable.
        _note_request_event("replay_refused:spill")
        return None
    if len(old) != len(current) or old[:-1] != current[:-1]:
        _note_request_event("replay_refused:segments_changed")
        return None
    if not (old and current):
        _note_request_event("replay_refused:no_segments")
        return None
    if old[-1][0] != resolved_path or current[-1][0] != resolved_path:
        _note_request_event("replay_refused:no_active_file")
        return None
    if old[-1][1:3] != current[-1][1:3]:
        # Same path, different device/inode: the active file was replaced.
        _note_request_event("replay_refused:active_replaced")
        return None
    observed_size = current[-1][3]
    if observed_size <= old[-1][3]:
        # Truncated or rewritten in place at the same length.
        _note_request_event("replay_refused:not_grown")
        return None

    # Exactly the bytes ``current`` observed, of exactly its inode
    # (NF-2026-02748, as NF-2026-02736 did for latest_events): a concurrent
    # append neither widens the read nor sends a busy ledger to a cold scan.
    start = cached.complete_active_offset
    try:
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if (int(opened.st_dev), int(opened.st_ino)) != (
                current[-1][1],
                current[-1][2],
            ) or int(opened.st_size) < observed_size:
                raise OSError("process_event_ledger_changed_during_read")
            handle.seek(start)
            payload = handle.read(observed_size - start)
        if len(payload) != observed_size - start:
            raise OSError("process_event_ledger_short_read")
    except OSError:
        _note_request_event("replay_refused:read_identity")
        return None

    complete_length = payload.rfind(b"\n") + 1
    events = {key: list(rows) for key, rows in cached.events.items()}
    key_bytes = {
        key: cached.key_bytes[key] if key in cached.key_bytes else _bucket_bytes(key, rows)
        for key, rows in events.items()
    }
    if complete_length:
        _fold_request_rows(
            events,
            _parse_complete_jsonl(payload[:complete_length]),
            key_field,
            key_bytes,
        )
    projection = _RequestEventProjection(
        signatures=current,
        complete_active_offset=start + complete_length,
        events=events,
        key_bytes=key_bytes,
        estimated_bytes=sum(key_bytes.values()),
    )
    _cache_request_projection(cache_key, projection)
    return projection


def events_for_requests(
    path: Path,
    request_ids: Iterable[Any],
    *,
    key_field: str = "request_id",
) -> dict[str, list[dict[str, Any]]]:
    """Return several keys' full ledger-ordered histories from one pass.

    Every requested key appears in the result, mapped to an empty list when
    the ledger holds nothing for it, so a caller can never mistake "not
    tracked" for "no events".  Rows are returned in canonical ``iter_events``
    order and are copies, so the retained projection is unreachable.

    The common path is append-aware: rows appended since the previous call are
    parsed once and folded into the buckets they belong to.  Appending events
    for one request therefore does not discard the rows already projected for
    the others -- which is precisely what made a review drain replay the whole
    ledger once per action.  The cache is process-local, bounded and never an
    authority: a restart, an eviction or any non-append change merely pays one
    cold replay.
    """

    requested = _distinct_request_keys(request_ids)
    if not requested:
        return {}

    resolved_path = str(path.resolve(strict=False))
    cache_key = (resolved_path, key_field)
    _note_request_event("calls")
    if len(requested) > _REQUEST_EVENT_PROJECTION_MAX_KEYS:
        # More keys than the projection is allowed to retain.  Answer them in
        # one uncached pass rather than truncating the request or degrading
        # back to one pass per key, and leave the retained projection alone.
        _note_request_event("over_key_cap")
        return _scan_request_events(path, requested, key_field=key_field)[0]

    current = _ledger_signatures(path)
    with _REQUEST_EVENT_CACHE_LOCK:
        cached = _REQUEST_EVENT_CACHE.get(cache_key)
        if cached is not None:
            _REQUEST_EVENT_CACHE.move_to_end(cache_key)
            remembered: tuple[str, ...] = ()
        else:
            remembered = _REQUEST_EVENT_KEY_MEMORY.pop(cache_key, ())

    projection: _RequestEventProjection | None = None
    if cached is not None and current is not None:
        exact = current == cached.signatures
        projection = (
            cached
            if exact
            else _replay_appended_request_events(
                path,
                cached=cached,
                current=current,
                resolved_path=resolved_path,
                key_field=key_field,
                cache_key=cache_key,
            )
        )
        if projection is not None and all(key in projection.events for key in requested):
            _note_request_event("signature_hit" if exact else "replay_hit")
            return _request_slice(projection.events, requested)
        if projection is None:
            _note_request_event("replay_refused")
    _note_request_event("key_miss" if projection is not None else "cold")
    if remembered:
        _note_request_event("cold_remembered_keys", len(remembered))

    # A key miss: the up-to-date projection keeps its folded keys and only
    # the missing ones are scanned (NF-2026-02013). A cold call re-collects the
    # keys an evicted projection held in the same pass (NF-2026-02700).
    retained = projection or cached
    keys = _retained_request_keys(
        requested, retained.events.keys() if retained is not None else remembered
    )
    rebuilt = _rebuild_request_events(
        path,
        keys=keys,
        key_field=key_field,
        cache_key=cache_key,
        base=projection,
        requested=requested,
    )
    return _request_slice(rebuilt, requested)


# --- Append-aware state-filtered event projection ---------------------------
#
# The reconciler's idle pass only needs the rows of a couple of rare lifecycle
# states, yet it used to replay every ledger segment on every pass.  This
# projection retains just those rows and, on pure growth of the active
# segment, parses only the appended bytes.

CLOSURE_EVENT_STATES = ("needfix_closure_pending", "needfix_closure_reconciled")
_STATE_EVENT_CACHE_MAX_ENTRIES = 8
_STATE_EVENT_CACHE_MAX_ROWS = 20_000


@dataclass(frozen=True)
class _StateEventProjection:
    signatures: tuple[_FileSignature, ...]
    complete_active_offset: int
    rows: tuple[dict[str, Any], ...]
    # False when spill rows were appended after the active file's last row:
    # a later active row may order before them, so growth is not a pure tail.
    appendable: bool = True


_StateProjectionKey = tuple[str, tuple[str, ...]]

_STATE_EVENT_CACHE_LOCK = threading.RLock()
_STATE_EVENT_CACHE: OrderedDict[
    _StateProjectionKey, _StateEventProjection
] = OrderedDict()


def reset_state_event_cache() -> None:
    """Drop every retained state projection; costs at most one cold replay."""

    with _STATE_EVENT_CACHE_LOCK:
        _STATE_EVENT_CACHE.clear()


def _cache_state_projection(
    cache_key: _StateProjectionKey, projection: _StateEventProjection
) -> None:
    if len(projection.rows) > _STATE_EVENT_CACHE_MAX_ROWS:
        with _STATE_EVENT_CACHE_LOCK:
            _STATE_EVENT_CACHE.pop(cache_key, None)
        return
    _cache_bounded_projection(
        _STATE_EVENT_CACHE,
        _STATE_EVENT_CACHE_LOCK,
        cache_key,
        projection,
        _STATE_EVENT_CACHE_MAX_ENTRIES,
    )


def _row_has_state(row: dict[str, Any], states: frozenset[str]) -> bool:
    state = row.get("state")
    return isinstance(state, str) and state in states


def _copy_state_rows(
    rows: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [_copy_event_value(row) for row in rows]


def _read_appended_rows(
    path: Path,
    *,
    cached: _StateEventProjection,
    current: tuple[_FileSignature, ...],
    resolved_path: str,
    states: frozenset[str],
) -> tuple[list[dict[str, Any]], int] | None:
    """Matching rows appended since ``cached`` and the new complete offset.

    ``None`` means the change was not pure growth of the same active file, so
    the caller must replay the canonical ordering instead. Only the bytes
    ``current`` observed are read, from its inode (NF-2026-02748): an append
    landing during the read neither widens it nor forces a cold replay, so a
    busy ledger stays incremental.
    """

    old = cached.signatures
    if not (old and current) or not cached.appendable:
        return None
    if len(old) != len(current) or old[:-1] != current[:-1]:
        return None
    if old[-1][0] != resolved_path or current[-1][0] != resolved_path:
        return None
    if old[-1][1:3] != current[-1][1:3]:
        return None
    observed_size = current[-1][3]
    if observed_size <= old[-1][3]:
        return None
    start = cached.complete_active_offset
    try:
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if (int(opened.st_dev), int(opened.st_ino)) != (
                current[-1][1],
                current[-1][2],
            ) or int(opened.st_size) < observed_size:
                return None
            handle.seek(start)
            payload = handle.read(observed_size - start)
    except OSError:
        return None
    if len(payload) != observed_size - start:
        return None
    complete_length = payload.rfind(b"\n") + 1
    rows: list[dict[str, Any]] = []
    if complete_length:
        rows = [
            row
            for row in _parse_complete_jsonl(payload[:complete_length])
            if _row_has_state(row, states)
        ]
    return rows, start + complete_length


def _segments_grew_only(
    path: Path,
    before: tuple[_FileSignature, ...],
    after: tuple[_FileSignature, ...] | None,
) -> bool:
    """``after`` is ``before`` with, at most, the same active file grown."""

    if after is None:
        return False
    immutable, active = _split_active(path, before)
    after_immutable, after_active = _split_active(path, after)
    if after_immutable != immutable:
        return False
    if active is None or after_active is None:
        return active is None and after_active is None
    return after_active[1:3] == active[1:3] and after_active[3] >= active[3]


def _state_projection(
    path: Path,
    signatures: tuple[_FileSignature, ...] | None,
    cache_key: _StateProjectionKey,
    wanted: tuple[str, ...],
    wanted_set: frozenset[str],
) -> tuple[dict[str, Any], ...] | None:
    """The state rows of exactly ``signatures``, read without the history.

    Each archive contributes its memoised (and persisted) state rows -- an
    archive is scanned once per (archive, state set) -- spill rows land at
    their merge-plan places, and only the active file is read, up to the size
    ``signatures`` observed (NF-2026-02748). ``None`` when that cannot answer
    exactly (unquotable state, no merge plan, a segment that does not verify);
    the caller then keeps the canonical replay.
    """

    exact = _exact_tokens([_json_token(state) for state in wanted])
    if signatures is None or exact is None:
        return None
    immutable, active = _split_active(path, signatures)
    archives = immutable
    plan: _MergePlan | None = None
    if any(_is_spill(path, Path(item[0])) for item in immutable):
        plan = _merge_plan(path, signatures)
        if plan is None:
            return None
        archives = plan.archives
    rows: list[dict[str, Any]] = []
    for position, item in enumerate(archives):
        archive_rows = _archive_state_rows(path, item, wanted, exact)
        if archive_rows is None:
            return None
        placements = plan.placed.get(position, ()) if plan is not None else ()
        rows.extend(_interleave_state_rows(archive_rows, placements, wanted_set))
    offset = 0
    complete = True
    if active is not None:
        reader = _BoundedActiveRead(
            Path(active[0]),
            active,
            placements=plan.active_placed if plan is not None else (),
        )
        rows.extend(
            row
            for row in _rows_containing(reader.lines(), exact)
            if _row_has_state(row, wanted_set)
        )
        if not reader.verified:
            return None
        offset = reader.complete_offset
        complete = offset == active[3]
    pending = plan.pending if plan is not None else ()
    rows.extend(
        row for row in _parse_jsonl_lines(pending) if _row_has_state(row, wanted_set)
    )
    result = tuple(rows)
    # A projection whose active tail is not newline-terminated is answered but
    # not retained: the next read must parse that row exactly once.
    if complete and _segments_grew_only(path, signatures, _ledger_signatures(path)):
        _cache_state_projection(
            cache_key,
            _StateEventProjection(
                signatures=signatures,
                complete_active_offset=offset,
                rows=result,
                appendable=not pending,
            ),
        )
    return result


def closure_events(
    path: Path, states: Iterable[str] = CLOSURE_EVENT_STATES
) -> list[dict[str, Any]]:
    """Return the rows whose ``state`` is in ``states`` in ``iter_events`` order.

    Equivalent to filtering a fresh ``iter_events`` replay, but append-aware:
    an unchanged ledger parses nothing and pure growth of the active segment
    parses only the appended complete rows. A cold read takes every archive's
    state rows from a per-archive memo (persisted beside the checkpoints) and
    reads only the active file, spills included (NF-2026-02748). Rows are
    copies; the cache is process-local, bounded and never an authority.
    """

    wanted = tuple(sorted(set(states)))
    wanted_set = frozenset(wanted)
    resolved_path = str(path.resolve(strict=False))
    cache_key = (resolved_path, wanted)
    current = _ledger_signatures(path)
    with _STATE_EVENT_CACHE_LOCK:
        cached = _STATE_EVENT_CACHE.get(cache_key)
        if cached is not None:
            _STATE_EVENT_CACHE.move_to_end(cache_key)

    if cached is not None and current is not None:
        if current == cached.signatures:
            return _copy_state_rows(cached.rows)
        appended = _read_appended_rows(
            path,
            cached=cached,
            current=current,
            resolved_path=resolved_path,
            states=wanted_set,
        )
        if appended is not None:
            new_rows, offset = appended
            rows = cached.rows + tuple(new_rows)
            _cache_state_projection(
                cache_key,
                _StateEventProjection(
                    signatures=current,
                    complete_active_offset=offset,
                    rows=rows,
                ),
            )
            return _copy_state_rows(rows)

    projected = _state_projection(path, current, cache_key, wanted, wanted_set)
    if projected is not None:
        return _copy_state_rows(projected)

    before = _ledger_signatures(path)
    # Canonical path: a wanted row's raw line carries the JSON-quoted state, so
    # lines without any such token are skipped before json.loads. ``None``
    # (spill merge or a state JSON would escape) means the full replay.
    candidates = _iter_events_containing(path, [_json_token(s) for s in wanted])
    if candidates is None:
        candidates = iter_events(path)
    rows = tuple(row for row in candidates if _row_has_state(row, wanted_set))
    after = _ledger_signatures(path)
    if before is not None and before == after:
        active_offset = 0
        complete = True
        if after and after[-1][0] == resolved_path:
            active_offset = _active_complete_offset(path, size=after[-1][3])
            complete = active_offset == after[-1][3]
        if complete and _ledger_signatures(path) == after:
            _cache_state_projection(
                cache_key,
                _StateEventProjection(
                    signatures=after,
                    complete_active_offset=active_offset,
                    rows=rows,
                    appendable=not any(_is_spill(path, Path(item[0])) for item in after),
                ),
            )
    return _copy_state_rows(rows)
