"""Widen a card's write scope to the tracked files that pin a written file's sha256.

NF-2026-02837: when tracked file B (a manifest or a lock) stores ``sha256(A)``, a
card that edits A cannot win unless it may also write B. Task creation appends
each such B here, next to the policy-derived writes (NF-2026-01946) and the module
destination grants (NF-2026-02683).

The scan reads tracked files only. Binaries are skipped. Anything else that could
not be looked at (a bound, an unreadable file, no tracked-file list) is named in
``truncation_causes``, so an incomplete scan never reads as "no dependents".
"""

from __future__ import annotations

import math
import os
import re
import stat
import threading
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, NamedTuple

from . import parallelism, task_templates
from .card_contract_advice import _covers
from .task_store import sha256_file
from .toolchain_authority import repository_tracked_paths

DEPENDENTS_KEY = "digest_pin_dependents"
SCAN_TRUNCATED_KEY = "digest_pin_scan_truncated"

BINARY_PROBE_BYTES = 8 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_CACHE_ENTRIES = 65_536

CAUSE_FILE_BYTES = "file_over_byte_bound"
CAUSE_TOTAL_BYTES = "total_byte_bound_reached"
CAUSE_UNREADABLE = "file_unreadable"
CAUSE_NO_TRACKED_PATHS = "tracked_paths_unavailable"

_DIGEST_HEX_LENGTH = 64
_HEX_RUN = re.compile(rb"[0-9a-fA-F]{64,}")
# Every hex digit becomes "h" and every other byte a space, so one substring
# search rules out almost every file before the regex runs.
_HEX_MASK = bytes(
    ord("h") if byte in b"0123456789abcdefABCDEF" else ord(" ") for byte in range(256)
)
_MASKED_DIGEST = b"h" * _DIGEST_HEX_LENGTH


class _Candidate(NamedTuple):
    """One tracked file; ``(path, size, mtime_ns)`` is its cache key."""

    path: str
    size: int
    mtime_ns: int


class _Tokens(NamedTuple):
    digests: frozenset[str]
    cause: str  # "" when the file was looked at completely


class CacheInfo(NamedTuple):
    hits: int
    misses: int  # each miss is one file scan
    entries: int


class _TokenCache:
    """Bounded LRU from a file's ``(path, size, mtime_ns)`` to its 64-hex tokens."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[_Candidate, _Tokens] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def get(self, key: _Candidate) -> _Tokens | None:
        with self._lock:
            found = self._entries.get(key)
            if found is None:
                self._misses += 1
            else:
                self._hits += 1
                self._entries.move_to_end(key)
            return found

    def put(self, key: _Candidate, value: _Tokens) -> None:
        with self._lock:
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > MAX_CACHE_ENTRIES:
                self._entries.popitem(last=False)

    def info(self) -> CacheInfo:
        with self._lock:
            return CacheInfo(self._hits, self._misses, len(self._entries))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._hits = self._misses = 0


_CACHE = _TokenCache()
cache_info = _CACHE.info
cache_clear = _CACHE.clear


class DigestPinDependents(dict[str, list[str]]):
    """``{written_path: [dependent_paths]}`` plus why the scan was incomplete, if it was."""

    def __init__(
        self, found: Mapping[str, list[str]] | None = None, causes: Iterable[str] = ()
    ) -> None:
        super().__init__(found or {})
        self.truncation_causes: list[str] = sorted(set(causes))

    @property
    def scan_truncated(self) -> bool:
        return bool(self.truncation_causes)


def _stat_regular(path: str) -> _Candidate | str | None:
    """The file's cache key, None when there is no regular file, or a truncation cause."""
    try:
        status = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return CAUSE_UNREADABLE
    if not stat.S_ISREG(status.st_mode):
        return None
    return _Candidate(path, status.st_size, status.st_mtime_ns)


def _scan_file(candidate: _Candidate) -> _Tokens:
    """Read one file and return its 64-hex tokens, lowercased."""
    with open(candidate.path, "rb") as handle:
        data = handle.read(BINARY_PROBE_BYTES)
        if b"\0" in data:
            return _Tokens(frozenset(), "")
        if candidate.size <= MAX_FILE_BYTES:
            # One byte past the bound shows a file that grew after its stat.
            data += handle.read(MAX_FILE_BYTES + 1 - len(data))
    if candidate.size > MAX_FILE_BYTES or len(data) > MAX_FILE_BYTES:
        return _Tokens(frozenset(), CAUSE_FILE_BYTES)
    if _MASKED_DIGEST not in data.translate(_HEX_MASK):
        return _Tokens(frozenset(), "")
    return _Tokens(
        frozenset(
            run.decode("ascii").lower()
            for run in _HEX_RUN.findall(data)
            if len(run) == _DIGEST_HEX_LENGTH
        ),
        "",
    )


def _tokens(candidate: _Candidate) -> _Tokens:
    cached = _CACHE.get(candidate)
    if cached is not None:
        return cached
    try:
        tokens = _scan_file(candidate)
    except OSError:
        return _Tokens(frozenset(), CAUSE_UNREADABLE)  # never cached: retried next time
    if _stat_regular(candidate.path) == candidate:  # unchanged while it was read
        _CACHE.put(candidate, tokens)
    return tokens


def _written_file(root: Path, path: str) -> str | None:
    """The file a concrete repo-relative entry names; None for a glob or an escaping path."""
    pure = PureWindowsPath(path)
    if any(char in path for char in "*?[") or pure.anchor or ".." in pure.parts:
        return None
    return os.path.join(root, path)


def find_dependents(repo_root: Path | str, paths: Sequence[str]) -> DigestPinDependents:
    """Tracked files, other than ``paths`` themselves, that store a path's sha256.

    Only an existing, non-empty regular file in ``paths`` is hashed, never a
    directory or a glob. The sha256 of empty input is a well-known constant, so a
    file that stores it pins no particular empty file. Keys keep the order of
    ``paths``; each dependent list is sorted. The total byte bound counts stat
    sizes in path order, cached or not, so a repeat over unchanged files gives
    the identical result.
    """
    root = Path(repo_root)
    causes: set[str] = set()
    written_by_digest: dict[str, list[str]] = {}
    for path in dict.fromkeys(paths):
        location = _written_file(root, path)
        status = _stat_regular(location) if location is not None else None
        if isinstance(status, str):
            causes.add(status)
            continue
        if location is None or status is None or status.size == 0:
            continue
        try:
            digest = sha256_file(Path(location))
        except (OSError, ValueError):
            causes.add(CAUSE_UNREADABLE)
            continue
        written_by_digest.setdefault(digest, []).append(path)
    if not written_by_digest:
        return DigestPinDependents(causes=causes)

    tracked = repository_tracked_paths(root)
    if not tracked:
        return DigestPinDependents(causes={*causes, CAUSE_NO_TRACKED_PATHS})
    written = {PurePosixPath(path).as_posix() for path in paths}
    names = sorted(tracked - written)
    found: dict[str, list[str]] = {}
    for name, tokens in _scan_tracked(root, names, causes):
        for digest in tokens & written_by_digest.keys():
            for path in written_by_digest[digest]:
                found.setdefault(path, []).append(name)
    ordered = {path: found[path] for path in dict.fromkeys(paths) if path in found}
    return DigestPinDependents(ordered, causes)


def _scan_tracked(
    root: Path, names: Sequence[str], causes: set[str]
) -> list[tuple[str, frozenset[str]]]:
    """Each scanned name with its tokens, in order; adds what was missed to ``causes``."""
    # A quarter of the CPUs stays free for the rest of the host.
    reserve = max(1, math.ceil(parallelism.get_cpu_capacity() / 4))
    workers, _ = parallelism.compute_worker_count(candidate_count=len(names), reserve=reserve)
    with (
        parallelism.worker_pool_scope(),
        ThreadPoolExecutor(max_workers=workers, thread_name_prefix="digest-pin") as pool,
    ):
        selected: list[tuple[str, _Candidate]] = []
        total = 0
        locations = [os.path.join(root, name) for name in names]
        for name, status in zip(names, pool.map(_stat_regular, locations), strict=True):
            if status is None:
                continue
            if isinstance(status, str):
                causes.add(status)
                continue
            # An oversized file only costs its binary probe.
            total += status.size if status.size <= MAX_FILE_BYTES else BINARY_PROBE_BYTES
            if total > MAX_TOTAL_BYTES:
                causes.add(CAUSE_TOTAL_BYTES)
                break
            selected.append((name, status))
        scanned = list(pool.map(_tokens, [candidate for _, candidate in selected]))
    causes.update(tokens.cause for tokens in scanned if tokens.cause)
    return [
        (name, tokens.digests) for (name, _), tokens in zip(selected, scanned, strict=True)
    ]


@dataclass(frozen=True)
class ScopeWidening:
    """What create does with the dependents: the new scope, or the one it must refuse."""

    allowed_writes: list[str]
    # Only the dependents appended here, never one the caller declared, so that
    # ``without_appended_dependents`` restores exactly the declared scope.
    appended: dict[str, list[str]] = field(default_factory=dict)
    truncation_causes: list[str] = field(default_factory=list)
    refused_path: str | None = None
    refusal_fields: dict[str, Any] = field(default_factory=dict)


def widen_allowed_writes(
    repo_root: Path | str, allowed_writes: Sequence[str], forbidden: Sequence[str]
) -> ScopeWidening:
    """Append every digest-pin dependent of ``allowed_writes`` (add-only, deduplicated).

    A dependent that a declared path, directory or glob covers is already in scope.
    The first other one that ``forbidden`` covers, or that does not fit within
    ``task_templates.MAX_PATHS_PER_FIELD``, is returned as ``refused_path``.
    """
    declared = list(allowed_writes)
    dependents = find_dependents(repo_root, declared)
    limit = task_templates.MAX_PATHS_PER_FIELD
    writes = list(declared)
    appended: dict[str, list[str]] = {}
    for written_path, names in dependents.items():
        for name in names:
            if _covers(declared, name):
                continue
            if name not in writes:
                reason = ""
                if _covers(forbidden, name):
                    reason = "forbidden"
                elif len(writes) >= limit:
                    reason = "allowed_writes_path_limit"
                if reason:
                    return ScopeWidening(
                        allowed_writes=declared,
                        refused_path=name,
                        refusal_fields={
                            "reason": reason,
                            "pinned_path": written_path,
                            "allowed_writes_limit": limit,
                            DEPENDENTS_KEY: dict(dependents),
                        },
                    )
                writes.append(name)
            appended.setdefault(written_path, []).append(name)
    return ScopeWidening(writes, appended, dependents.truncation_causes)


def _recorded_dependents(card: Mapping[str, Any]) -> dict[str, list[str]]:
    """The dependents create recorded on ``card`` as appended."""
    recorded = card.get(DEPENDENTS_KEY)
    if not isinstance(recorded, dict):
        return {}
    return {path: names for path, names in recorded.items() if isinstance(names, list)}


def stored_widening(card: Mapping[str, Any], allowed_writes: Sequence[str]) -> ScopeWidening:
    """The widening an existing ``card`` already got, re-applied without a scan.

    A create retry must rebuild the scope that was stored, whatever pins the
    written files now; an existing card is never widened again.
    """
    recorded = _recorded_dependents(card)
    names = [name for group in recorded.values() for name in group]
    return ScopeWidening(list(dict.fromkeys([*allowed_writes, *names])), recorded)


def without_appended_dependents(writes: Any, card: Mapping[str, Any]) -> Any:
    """``writes`` without the dependents create recorded on ``card`` as appended."""
    if not isinstance(writes, list):
        return writes
    appended = {name for names in _recorded_dependents(card).values() for name in names}
    return [path for path in writes if path not in appended]
