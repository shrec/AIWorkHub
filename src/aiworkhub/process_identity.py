"""Exact process identity: is THIS pid still the process we launched?

Extracted from ``process_launcher`` under the module-size ratchet, which is
descending by design: a 14,675-line module cannot absorb another fix, and this
region is one whole subject rather than a convenient slice. PID reuse is the
question it answers -- a live pid whose recorded start ticks differ is a
DIFFERENT process, and saying so is what keeps a reconciler from declaring a
stranger dead.

Every verdict is fail-closed: UNKNOWN when identity cannot be decided, never a
guess. Callers defer on UNKNOWN, so a wrong MATCH strands work and a wrong
MISMATCH kills a live worker -- both worse than waiting. An exited process
whose kernel object a handle still holds (a Windows exit code other than
STILL_ACTIVE, a Linux zombie) is MISMATCH only when that is positively read.

``process_launcher`` re-exports these names, so existing callers and tests that
reach for ``process_launcher._pid_identity_evidence`` keep resolving here.
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

from . import runtime_temp
from .platform_io import process_is_alive


# Liveness is one function, imported -- never a private copy. A POSIX branch
# that read EPERM as DEAD declared a worker under another uid dead and
# terminalized it, while the Windows branch read access-denied as ALIVE.
# ``platform_io.process_is_alive`` gives every entry point the same honest
# answer (EPERM means alive).
_pid_alive = process_is_alive


def _pid_start_ticks(pid: int) -> int | None:
    """Read the canonical creation timestamp; ``None`` means unknown."""
    return runtime_temp.process_start_ticks(pid)


def _pid_matches(pid: int, expected_start_ticks: Any) -> bool:
    if not _pid_alive(pid):
        return False
    if expected_start_ticks in (None, ""):
        return True
    try:
        expected = int(expected_start_ticks)
    except (TypeError, ValueError):
        return False
    return _pid_start_ticks(pid) == expected


class PidIdentityVerdict(Enum):
    """Truthful result of an exact PID plus creation-time identity probe."""

    MATCH = "match"
    MISMATCH = "mismatch"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class PidIdentityEvidence:
    """Immutable evidence captured at the process-identity boundary."""

    verdict: PidIdentityVerdict
    pid: int | None
    expected_start_ticks: int | None
    observed_start_ticks: int | None
    attempts: int
    operation: str
    winerror: int | None = None
    exception: str = ""


_PID_IDENTITY_MAX_ATTEMPTS = 3
_PID_IDENTITY_RETRY_DELAY_SECONDS = 0.01
_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WINDOWS_ERROR_INVALID_PARAMETER = 87
# GetExitCodeProcess reports this code for a process that has not exited.
_WINDOWS_STILL_ACTIVE = 259
# /proc/<pid>/stat states of a process that is over: zombie and dead.
_PROC_EXITED_STATES = frozenset({"Z", "X"})
# NF-2026-02455: one configured kernel32 per ``ctypes.WinDLL`` loader. Every
# identity probe used to reload the library and re-declare its prototypes, and
# the persisted-request watcher probes each live worker repeatedly. Keyed on
# the loader object itself, so a replaced loader (a test fake, a reloaded
# ctypes) is never answered with the previous one's library. Bounded to
# _KERNEL32_CACHE_MAX_ENTRIES: a store evicts every older entry first.
_KERNEL32_CACHE_MAX_ENTRIES = 1
_KERNEL32_CACHE_LOCK = threading.Lock()
_KERNEL32_CACHE: dict[str, tuple[Any, Any]] = {}
KERNEL32_CACHE_STATS: dict[str, int] = {"loads": 0, "hits": 0}


def _kernel32() -> Any:
    """kernel32 with the prototypes this module calls; raises ``OSError`` as WinDLL does."""
    loader = getattr(ctypes, "WinDLL")
    with _KERNEL32_CACHE_LOCK:
        cached = _KERNEL32_CACHE.get("kernel32")
        if cached is not None and cached[0] is loader:
            KERNEL32_CACHE_STATS["hits"] += 1
            return cached[1]
    kernel32 = loader("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    with _KERNEL32_CACHE_LOCK:
        while len(_KERNEL32_CACHE) >= _KERNEL32_CACHE_MAX_ENTRIES:
            _KERNEL32_CACHE.popitem()
        _KERNEL32_CACHE["kernel32"] = (loader, kernel32)
        KERNEL32_CACHE_STATS["loads"] += 1
    return kernel32


def _proc_stat_text(pid: int) -> str | None:
    """``/proc/<pid>/stat`` as text; ``None`` when it cannot be read (no procfs, gone)."""
    try:
        # The command name is arbitrary bytes, cut at 15; the fields after it are ASCII.
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as handle:
            return handle.read()
    except (OSError, ValueError):
        return None


def _proc_stat_state_exited(stat_text: str) -> bool:
    """True only when the state field after the last ``)`` positively reads Z or X."""
    _head, separator, tail = stat_text.rpartition(")")
    if not separator:
        return False
    fields = tail.split()
    return bool(fields) and fields[0] in _PROC_EXITED_STATES


def _windows_pid_identity_once(
    pid: int,
    expected_start_ticks: int,
    *,
    attempt: int,
) -> PidIdentityEvidence:
    """Perform one Windows identity probe and capture failure provenance."""

    try:
        kernel32 = _kernel32()
        getattr(ctypes, "set_last_error")(0)
        handle = kernel32.OpenProcess(
            _WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            pid,
        )
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        if winerror is None:
            winerror = int(getattr(ctypes, "get_last_error")()) or None
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.UNKNOWN,
            pid=pid,
            expected_start_ticks=expected_start_ticks,
            observed_start_ticks=None,
            attempts=attempt,
            operation="OpenProcess",
            winerror=winerror,
            exception=type(exc).__name__,
        )

    if not handle:
        winerror = int(getattr(ctypes, "get_last_error")()) or None
        absent = winerror == _WINDOWS_ERROR_INVALID_PARAMETER
        return PidIdentityEvidence(
            verdict=(
                PidIdentityVerdict.MISMATCH
                if absent
                else PidIdentityVerdict.UNKNOWN
            ),
            pid=pid,
            expected_start_ticks=expected_start_ticks,
            observed_start_ticks=None,
            attempts=attempt,
            operation="OpenProcess",
            winerror=winerror,
            exception="ProcessAbsent" if absent else "OpenProcessFailed",
        )

    # A process object outlives its exit while ANY program holds a handle to
    # it, so an open handle alone does not prove the process is running:
    # OpenProcess and the creation time still succeed for a worker that ended
    # days ago. Ask GetExitCodeProcess on this handle before releasing it; a
    # successful call whose code is not STILL_ACTIVE is an exited process.
    # A failed (or raising) call and code 259 continue on the path below
    # unchanged: a process that really exited with 259 stays as it was.
    # The handle is released on every path, then the creation time is read
    # through the shared, mockable ``runtime_temp.process_start_ticks`` -- the
    # same primitive every other platform's identity check goes through --
    # instead of a second, independent GetProcessTimes wired directly into
    # this function. A caller (or a test) that disables the shared primitive
    # to simulate "identity cannot be read anywhere" must reach the Windows
    # path too; duplicating the syscall here made that signal invisible on
    # this one platform. The absence check above (this exact OpenProcess call
    # and its winerror) keeps its own, more specific "genuinely absent"
    # signal, since process_start_ticks' pid-only contract collapses every
    # failure -- absent process included -- to a bare ``None`` and cannot
    # express that distinction on its own.
    exit_code = ctypes.c_uint32()
    try:
        try:
            called = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        except (OSError, ctypes.ArgumentError):
            called = 0
        exited = bool(called) and exit_code.value != _WINDOWS_STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)
    if exited:
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.MISMATCH,
            pid=pid,
            expected_start_ticks=expected_start_ticks,
            observed_start_ticks=None,
            attempts=attempt,
            operation="GetExitCodeProcess",
            exception="ProcessExited",
        )
    observed = runtime_temp.process_start_ticks(pid)
    if observed is None:
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.UNKNOWN,
            pid=pid,
            expected_start_ticks=expected_start_ticks,
            observed_start_ticks=None,
            attempts=attempt,
            operation="_pid_start_ticks",
            exception="StartTicksUnavailable",
        )
    return PidIdentityEvidence(
        verdict=(
            PidIdentityVerdict.MATCH
            if observed == expected_start_ticks
            else PidIdentityVerdict.MISMATCH
        ),
        pid=pid,
        expected_start_ticks=expected_start_ticks,
        observed_start_ticks=observed,
        attempts=attempt,
        operation="_pid_start_ticks",
    )


def _pid_identity_evidence(pid: Any, expected_start_ticks: Any) -> PidIdentityEvidence:
    """Return bounded, fail-closed PID identity evidence on every platform."""

    try:
        numeric_pid = int(pid or 0)
    except (TypeError, ValueError) as exc:
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.UNKNOWN,
            pid=None,
            expected_start_ticks=None,
            observed_start_ticks=None,
            attempts=0,
            operation="parse_pid",
            exception=type(exc).__name__,
        )
    if numeric_pid <= 0:
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.MISMATCH,
            pid=numeric_pid,
            expected_start_ticks=None,
            observed_start_ticks=None,
            attempts=0,
            operation="pid_absent",
            exception="NonPositivePid",
        )
    if expected_start_ticks in (None, ""):
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.UNKNOWN,
            pid=numeric_pid,
            expected_start_ticks=None,
            observed_start_ticks=None,
            attempts=0,
            operation="parse_expected_start_ticks",
            exception="ExpectedStartTicksMissing",
        )
    try:
        expected = int(expected_start_ticks)
    except (TypeError, ValueError) as exc:
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.UNKNOWN,
            pid=numeric_pid,
            expected_start_ticks=None,
            observed_start_ticks=None,
            attempts=0,
            operation="parse_expected_start_ticks",
            exception=type(exc).__name__,
        )

    if os.name == "nt":
        evidence: PidIdentityEvidence | None = None
        for attempt in range(1, _PID_IDENTITY_MAX_ATTEMPTS + 1):
            evidence = _windows_pid_identity_once(
                numeric_pid,
                expected,
                attempt=attempt,
            )
            if evidence.verdict is not PidIdentityVerdict.UNKNOWN:
                return evidence
            if attempt < _PID_IDENTITY_MAX_ATTEMPTS:
                time.sleep(_PID_IDENTITY_RETRY_DELAY_SECONDS)
        assert evidence is not None
        return evidence

    try:
        os.kill(numeric_pid, 0)
    except ProcessLookupError as exc:
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.MISMATCH,
            pid=numeric_pid,
            expected_start_ticks=expected,
            observed_start_ticks=None,
            attempts=1,
            operation="kill_zero",
            exception=type(exc).__name__,
        )
    except PermissionError as exc:
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.UNKNOWN,
            pid=numeric_pid,
            expected_start_ticks=expected,
            observed_start_ticks=None,
            attempts=1,
            operation="kill_zero",
            exception=type(exc).__name__,
        )
    # A zombie passes ``kill(pid, 0)`` and keeps its start ticks until reaped,
    # so only a positively read state Z or X proves the process is over. An
    # unreadable or absent /proc (macOS included) continues unchanged.
    stat_text = _proc_stat_text(numeric_pid)
    if stat_text is not None and _proc_stat_state_exited(stat_text):
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.MISMATCH,
            pid=numeric_pid,
            expected_start_ticks=expected,
            observed_start_ticks=None,
            attempts=1,
            operation="proc_stat",
            exception="ProcessExited",
        )
    observed = _pid_start_ticks(numeric_pid)
    if observed is None:
        return PidIdentityEvidence(
            verdict=PidIdentityVerdict.UNKNOWN,
            pid=numeric_pid,
            expected_start_ticks=expected,
            observed_start_ticks=None,
            attempts=1,
            operation="_pid_start_ticks",
            exception="StartTicksUnavailable",
        )
    return PidIdentityEvidence(
        verdict=(
            PidIdentityVerdict.MATCH
            if observed == expected
            else PidIdentityVerdict.MISMATCH
        ),
        pid=numeric_pid,
        expected_start_ticks=expected,
        observed_start_ticks=observed,
        attempts=1,
        operation="_pid_start_ticks",
    )


def _identity_verified_pid(pid: Any, ticks: Any) -> int:
    """Return ``pid`` only when its creation timestamp still matches.

    Termination requires full identity because a recycled Windows PID could
    otherwise destroy an unrelated process tree.
    """

    evidence = _pid_identity_evidence(pid, ticks)
    return (
        int(evidence.pid)
        if evidence.verdict is PidIdentityVerdict.MATCH
        and evidence.pid is not None
        else 0
    )


def _process_proven_dead(pid: int, ticks: Any) -> bool:
    """Fail closed: a live PID with unknown start ticks is not proven dead."""
    evidence = _pid_identity_evidence(pid, ticks)
    return evidence.verdict is PidIdentityVerdict.MISMATCH
