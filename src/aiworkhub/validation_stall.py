"""Progress-based stall watchdog shared by every validation backend (NF-2026-02269).

A validation command has a large fixed backstop (``max_row_seconds``, default
``worker_workspace.MAX_VALIDATION_SECONDS``), but a command that sits on a lock
with no output and no CPU use would hold finalization for that whole backstop.
:class:`StallWatchdog` observes
progress -- bytes the child wrote to stdout/stderr and, where the platform
exposes it without extra dependencies, the process-tree CPU time -- and fires
only when *neither* advanced for one stall window.  The window restarts on
every advance, so a slow command that keeps printing or burning CPU is never
killed; only a silent, idle one is.

On fire the backend kills the process tree and raises :class:`ValidationStalled`
(a :class:`subprocess.TimeoutExpired`, so every existing timeout handler still
catches it); ``run_validations`` finishes the row with
``validation_hung:<command>:<stall seconds>`` and the captured output tail.  A
row that reaches the backstop instead raises :class:`ValidationBackstop` and
finishes ``validation_backstop:<command>:<seconds>`` (NF-2026-02486).

NF-2026-02486: both limits resolve per repository (:func:`resolve_limits`), and
the last progress epoch of every running watchdog is published in-process
(:func:`last_progress_epoch`) so the finalizer heartbeat can carry it to the
reconciler, which then decides "hung" from progress rather than the clock.
"""

from __future__ import annotations

import contextlib
import functools
import importlib
import importlib.util
import locale
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import IO, Any, TypeVar

_Carrier = TypeVar("_Carrier")  # NF-2026-02931: a result or exception carrying starvation


class _PlatformIO:
    """``aiworkhub.platform_io``, the sanctioned OS boundary, resolved on first use.

    worker_workspace imports this module before it loads its own platform
    support closure (also as a direct script, where this module is top-level),
    so an import-time ``from . import platform_io`` would bypass that loader.
    """

    def __init__(self) -> None:
        self._module: Any = None

    def _resolve(self) -> Any:
        if self._module is not None:
            return self._module
        if __package__:
            module = importlib.import_module(".platform_io", __package__)
        else:
            # Script mode: bind the SIBLING file, never whatever
            # ``aiworkhub.platform_io`` sys.path happens to resolve first.
            sibling = Path(__file__).resolve().with_name("platform_io.py")
            module = sys.modules.get("platform_io")
            loaded = getattr(module, "__file__", None) if module is not None else None
            if not loaded or Path(loaded).resolve() != sibling:
                spec = importlib.util.spec_from_file_location("platform_io", sibling)
                if spec is None or spec.loader is None:
                    raise ImportError(f"platform_io_unloadable:{sibling}")
                module = importlib.util.module_from_spec(spec)
                sys.modules["platform_io"] = module
                try:
                    spec.loader.exec_module(module)
                except BaseException:
                    sys.modules.pop("platform_io", None)
                    raise
        self._module = module
        return module

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or name == "_module":
            raise AttributeError(name)
        return getattr(self._resolve(), name)


platform_io = _PlatformIO()

# NF-2026-01195: CPU-heavy background children (validation runs, release host_tests,
# sandboxed validation) start below normal priority so the interactive MCP server and
# the dashboard reader keep their CPU share. Priority changes scheduling only, never
# results or exit codes, and children inherit it (xdist workers, nested pytest).
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
# POSIX: niceness added to a background child after spawn, capped at the POSIX maximum.
BACKGROUND_NICE_INCREMENT = 10
_MAX_NICENESS = 19


def background_creationflags() -> int:
    """The ``creationflags`` bit that starts a child below normal priority on
    Windows; ``0`` elsewhere, which ``subprocess.Popen`` accepts on POSIX."""

    return BELOW_NORMAL_PRIORITY_CLASS if platform_io.is_windows() else 0


def lower_background_priority(pid: int | None) -> None:
    """Best effort on POSIX: raise child ``pid``'s niceness by
    BACKGROUND_NICE_INCREMENT after spawn (no ``preexec_fn`` in a threaded server).

    Never touches this process (pid 0 or our own pid), never fails the run: an
    OSError (child already gone, no permission) leaves the child as it is. A no-op
    on Windows, where background_creationflags already set the priority class.
    """

    if platform_io.is_windows() or not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return
    setpriority = getattr(os, "setpriority", None)
    getpriority = getattr(os, "getpriority", None)
    which = getattr(os, "PRIO_PROCESS", None)
    if setpriority is None or getpriority is None or which is None:
        return
    with contextlib.suppress(OSError):
        current = int(getpriority(which, pid))
        setpriority(which, pid, min(_MAX_NICENESS, current + BACKGROUND_NICE_INCREMENT))


# NF-2026-02931: a BELOW_NORMAL validation row can be starved (~57x observed) by an
# external NORMAL-priority CPU job, so rows take far longer and wall-clock tests fail
# spuriously.  Starvation is judged from measurement only -- the row's process-tree CPU
# time against wall time and the host's busy fraction over the same interval -- and
# every trigger below is a ratio: no absolute duration decides.  While starved the
# row's tree is raised to NORMAL (BELOW_NORMAL stays the default); a failed row that
# stayed starved anyway is classified as environment-starved, never as a candidate
# failure (and never as a pass).
NORMAL_PRIORITY_CLASS = 0x00000020
_PROCESS_SET_INFORMATION = 0x0200
# The host counts as saturated when this fraction of all its CPU time was busy.
STARVED_HOST_BUSY_FRACTION = 0.9
# A runnable tree that got less than this share of one core on a saturated host is starved.
STARVED_TREE_CORE_SHARE = 0.25
# A row is starved when starved samples cover at least this fraction of its sampled time.
STARVED_ROW_FRACTION = 0.5
# Boosted: the load outside the tree below this fraction of the host means relief.
STARVATION_RELIEF_FRACTION = 0.25
STARVATION_BOOST_SAMPLES = 2
STARVATION_RESTORE_SAMPLES = 2
STARVATION_ATTRIBUTE = "cpu_starvation"
STARVED_RECORD_FLAG = "environment_starved"
STARVATION_SCHEMA_ID = "aiworkhub.validation_cpu_starvation.v1"


def _windows_system_times() -> tuple[float, float] | None:
    import ctypes
    from ctypes import wintypes

    idle, kernel, user = (wintypes.FILETIME() for _ in range(3))
    if not _kernel32().GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    idle_t, kernel_t, user_t = (
        (item.dwHighDateTime << 32) | item.dwLowDateTime for item in (idle, kernel, user)
    )
    total = kernel_t + user_t  # kernel time already includes idle time
    return float(total - idle_t), float(total)


def _linux_system_times() -> tuple[float, float] | None:
    with Path("/proc/stat").open(encoding="ascii", errors="replace") as handle:
        first = handle.readline(4_096).split()
    if len(first) < 5 or first[0] != "cpu":
        return None
    values = [int(value) for value in first[1:9]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)  # idle + iowait
    total = sum(values)
    return float(total - idle), float(total)


def host_cpu_counters() -> tuple[float, float] | None:
    """Cumulative ``(busy, total)`` CPU time of the whole host, in one platform unit.

    ``None`` when the platform exposes no reading without extra dependencies;
    a starvation sample without a host reading is never starved.
    """

    try:
        if platform_io.is_windows():
            return _windows_system_times()
        if platform_io.is_linux():
            return _linux_system_times()
    except (OSError, ValueError, AttributeError):
        return None
    return None


def _windows_set_tree_priority(pid: int, priority_class: int) -> bool:
    k32 = _kernel32()
    changed = False
    for child, _cpu, created in _windows_tree(pid):
        handle = k32.OpenProcess(
            _PROCESS_SET_INFORMATION | _PROCESS_QUERY_LIMITED_INFORMATION, False, int(child)
        )
        if not handle:
            continue
        try:
            times = _handle_times(handle)
            if times is None or times[0] != created:
                continue  # the pid was reused since the tree was listed
            if k32.SetPriorityClass(handle, priority_class):
                changed = True
        finally:
            k32.CloseHandle(handle)
    return changed


def _posix_set_tree_priority(pid: int, boost: bool) -> bool:
    setpriority = getattr(os, "setpriority", None)
    getpriority = getattr(os, "getpriority", None)
    which = getattr(os, "PRIO_PROCESS", None)
    if setpriority is None or getpriority is None or which is None:
        return False
    pids = [child for child, _fields in _linux_tree(pid)] if platform_io.is_linux() else [pid]
    changed = False
    for target in pids[:_MAX_TREE_PIDS]:
        # An unprivileged process may not lower niceness (EPERM): the row then
        # stays where it is and starvation is classified instead.
        with contextlib.suppress(OSError):
            current = int(getpriority(which, target))
            if boost:
                wanted = max(0, current - BACKGROUND_NICE_INCREMENT)
            else:
                wanted = min(_MAX_NICENESS, current + BACKGROUND_NICE_INCREMENT)
            if wanted != current:
                setpriority(which, target, wanted)
                changed = True
    return changed


def set_tree_priority(pid: int | None, *, boost: bool) -> bool:
    """Raise ``pid``'s live process tree to NORMAL (``boost``) or return it to the
    background priority; ``True`` when at least one process changed.

    Best effort and never raises: never touches this process, fences every
    Windows pid by its creation time, and answers ``False`` when refused.
    """

    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    try:
        if platform_io.is_windows():
            target = NORMAL_PRIORITY_CLASS if boost else BELOW_NORMAL_PRIORITY_CLASS
            return _windows_set_tree_priority(pid, target)
        return _posix_set_tree_priority(pid, boost)
    except (OSError, ValueError, AttributeError):
        return False


class StarvationMeter:
    """Judges from measurement whether a validation row is CPU-starved (NF-2026-02931).

    Each sample compares the tree's CPU time with the wall time since the
    previous sample (its core share) and the host's busy fraction over the
    same interval.  A sample is starved when the host is saturated
    (``STARVED_HOST_BUSY_FRACTION``) and the tree is runnable (its CPU rose)
    yet got less than ``STARVED_TREE_CORE_SHARE`` of one core.  A busy host
    with an idle tree, or an idle host with a slow tree, is not starvation;
    a sample missing either reading is never starved.

    After ``STARVATION_BOOST_SAMPLES`` consecutive starved samples
    ``set_priority(True)`` raises the tree to NORMAL; after
    ``STARVATION_RESTORE_SAMPLES`` consecutive relieved samples (host no
    longer saturated, or the load outside the tree below
    ``STARVATION_RELIEF_FRACTION``) ``set_priority(False)`` restores it.
    """

    def __init__(
        self,
        *,
        host_load_probe: Callable[[], tuple[float, float] | None] | None = None,
        set_priority: Callable[[bool], bool] | None = None,
        cpu_count: int | None = None,
    ) -> None:
        self._host_probe = host_load_probe
        self._set_priority = set_priority
        self._cpus = max(1, int(cpu_count or os.cpu_count() or 1))
        self._lock = threading.Lock()
        self._previous: tuple[float, float, float, float] | None = None
        self._starved_streak = 0
        self._relief_streak = 0
        self.boosted = False
        self.boosts = 0
        self.boost_refused = 0
        self.restores = 0
        self.restore_refused = 0
        self.samples = 0
        self.starved_samples = 0
        self.sampled_seconds = 0.0
        self.starved_seconds = 0.0
        self.min_core_share: float | None = None
        self.max_host_busy: float | None = None

    def attach(
        self,
        host_load_probe: Callable[[], tuple[float, float] | None],
        set_priority: Callable[[bool], bool] | None,
    ) -> None:
        with self._lock:
            self._host_probe = host_load_probe
            self._set_priority = set_priority
            self._previous = None

    def rebase(self) -> None:
        """Forget the previous sample: time before this call is never measured."""

        with self._lock:
            self._previous = None
            self._starved_streak = 0
            self._relief_streak = 0

    def sample(self, now: float, cpu: float | None) -> bool:
        """Record one sample of the tree's cumulative ``cpu`` seconds; ``True`` when starved."""

        host = self._host_probe() if self._host_probe is not None and cpu is not None else None
        with self._lock:
            previous = self._previous
            current = (
                None if cpu is None or host is None
                else (float(now), float(cpu), float(host[0]), float(host[1]))
            )
            self._previous = current
            if previous is None or current is None:
                self._starved_streak = self._relief_streak = 0
                return False
            wall = current[0] - previous[0]
            cpu_delta = current[1] - previous[1]
            busy = current[2] - previous[2]
            total = current[3] - previous[3]
            if wall <= 0 or total <= 0 or cpu_delta < 0 or busy < 0:
                # A child exited (tree total dropped) or a counter is unusable.
                self._starved_streak = self._relief_streak = 0
                return False
            share = cpu_delta / wall
            host_busy = min(1.0, busy / total)
            starved = (
                cpu_delta > _CPU_EPSILON_SECONDS
                and host_busy >= STARVED_HOST_BUSY_FRACTION
                and share < STARVED_TREE_CORE_SHARE
            )
            self.samples += 1
            self.sampled_seconds += wall
            if starved:
                self.starved_samples += 1
                self.starved_seconds += wall
            self.min_core_share = share if self.min_core_share is None else min(self.min_core_share, share)
            self.max_host_busy = host_busy if self.max_host_busy is None else max(self.max_host_busy, host_busy)
            action = self._transition(starved, share, host_busy)
        if action is not None:
            self._apply(action)
        return starved

    def _transition(self, starved: bool, share: float, host_busy: float) -> bool | None:
        if self._set_priority is None:
            return None
        if not self.boosted:
            self._starved_streak = self._starved_streak + 1 if starved else 0
            if self._starved_streak >= STARVATION_BOOST_SAMPLES:
                self._starved_streak = 0
                return True
            return None
        outside = max(0.0, host_busy - share / self._cpus)
        relieved = host_busy < STARVED_HOST_BUSY_FRACTION or outside < STARVATION_RELIEF_FRACTION
        self._relief_streak = self._relief_streak + 1 if relieved else 0
        if self._relief_streak >= STARVATION_RESTORE_SAMPLES:
            self._relief_streak = 0
            return False
        return None

    def _apply(self, boost: bool) -> None:
        setter = self._set_priority
        changed = False
        if setter is not None:
            try:
                changed = bool(setter(boost))
            except Exception:  # best effort: a refused change is counted, never raised
                changed = False
        with self._lock:
            if boost and changed:
                self.boosted = True
                self.boosts += 1
            elif boost:
                self.boost_refused += 1
            elif changed:
                self.boosted = False
                self.restores += 1
            else:
                self.restore_refused += 1

    def summary(self) -> dict[str, Any]:
        """The row's starvation evidence; ``cpu_starved`` only from measured samples."""

        with self._lock:
            sampled = self.sampled_seconds
            fraction = self.starved_seconds / sampled if sampled > 0 else 0.0
            return {
                "schema_id": STARVATION_SCHEMA_ID,
                "cpu_starved": sampled > 0 and fraction >= STARVED_ROW_FRACTION,
                "starved_fraction": round(fraction, 6),
                "samples": self.samples,
                "starved_samples": self.starved_samples,
                "sampled_seconds": round(sampled, 3),
                "starved_seconds": round(self.starved_seconds, 3),
                "min_tree_core_share": (
                    None if self.min_core_share is None else round(self.min_core_share, 6)
                ),
                "max_host_busy_fraction": (
                    None if self.max_host_busy is None else round(self.max_host_busy, 6)
                ),
                "host_cpus": self._cpus,
                "priority_boosts": self.boosts,
                "priority_boost_refused": self.boost_refused,
                "priority_restores": self.restores,
                "priority_restore_refused": self.restore_refused,
                "boosted_at_exit": self.boosted,
            }


def attach_starvation(target: _Carrier, meter: StarvationMeter) -> _Carrier:
    """Carry ``meter``'s summary on a result or timeout exception; returns ``target``."""

    setattr(target, STARVATION_ATTRIBUTE, meter.summary())
    return target


def annotate_starvation(record: dict[str, Any], source: Any) -> None:
    """Copy ``source``'s starvation summary onto a validation ``record``.

    Only a FAILED row (timed out or nonzero exit) whose summary says
    ``cpu_starved`` is flagged ``environment_starved``; a passing row stays a
    pass and a row without a summary is left exactly as it was.
    """

    summary = getattr(source, STARVATION_ATTRIBUTE, None)
    if not isinstance(summary, Mapping):
        return
    record[STARVATION_ATTRIBUTE] = dict(summary)
    failed = record.get("timed_out") is True or record.get("returncode") != 0
    if failed and summary.get("cpu_starved") is True:
        record[STARVED_RECORD_FLAG] = True


def row_cpu_starved(record: Mapping[str, Any]) -> bool:
    """Whether a validation row failed only while CPU-starved (NF-2026-02931)."""

    return record.get(STARVED_RECORD_FLAG) is True


STALL_SECONDS = 600.0
STALL_SECONDS_ENV = "AIWORKHUB_VALIDATION_STALL_SECONDS"
# NF-2026-02660: CPU-only progress is credited for at most this many stall
# windows of output silence (env overrides, in seconds).
OUTPUT_SILENCE_SECONDS_ENV = "AIWORKHUB_VALIDATION_OUTPUT_SILENCE_SECONDS"
OUTPUT_SILENCE_FACTOR = 3.0
STALL_REASON_NO_PROGRESS = "no_progress"
STALL_REASON_CPU_BUSY = "output_silent_cpu_busy"
HUNG_REASON_PREFIX = "validation_hung"
BACKSTOP_REASON_PREFIX = "validation_backstop"
# NF-2026-02486: the policy bound for ``validation.stall_seconds`` and
# ``validation.max_row_seconds`` (one day); repo_policy refuses anything above.
LIMIT_CEILING_SECONDS = 86_400
_MAX_POLL_SECONDS = 5.0
_MIN_POLL_SECONDS = 0.05
_CPU_EPSILON_SECONDS = 0.01
_DRAIN_GRACE_SECONDS = 5.0
# NF-2026-02478: the longest a cancellable run waits before re-checking its cancel.
CANCEL_POLL_SECONDS = 0.25
_MAX_TREE_PIDS = 4_096
_MAX_SNAPSHOT_ENTRIES = 65_536
_READ_CHUNK = 65_536
# NF-2026-03043: a killed or timed-out row names its blocker.  Before a stall or
# backstop kill the live process tree (pid + command line) is appended to the
# row's stderr as one bounded block.  A row keeps only the last 4 096 stderr
# characters and the batch reason only the last 1 000, so the block stays small.
PROCESS_TREE_MARKER = "aiworkhub_live_process_tree"
PROCESS_TREE_UNAVAILABLE = "unavailable"
PROCESS_TREE_CAPTURE_SECONDS = 5.0
_PROCESS_TREE_MAX_PROCESSES = 32
_PROCESS_TREE_MAX_GROUP_PIDS = 8
_PROCESS_TREE_MAX_LINE_CHARS = 200
_PROCESS_TREE_MAX_CHARS = 2_048
_PROCESS_TREE_OMITTED_RESERVE = 64
# NtQueryInformationProcess(ProcessCommandLineInformation): one buffer holds the
# UNICODE_STRING header plus the longest (32 767-character) command line.
_PROCESS_COMMAND_LINE_INFORMATION = 60
_COMMAND_LINE_BUFFER_BYTES = 65_600
_IMAGE_PATH_CHARS = 32_768
_LINUX_CMDLINE_READ_BYTES = 4_096
_SUPPORTED_RUN_KWARGS = frozenset(
    {
        "cwd", "env", "stdin", "stdout", "stderr", "capture_output", "text",
        "encoding", "errors", "timeout", "check", "shell", "pass_fds",
    }
)

# NF-2026-02486: in-process liveness registry.  ``_BOUND_LIMITS`` holds the
# limits a running ``run_validations`` bound for its own thread (one entry per
# validating thread, removed when the run ends); ``_PROGRESS_EPOCHS`` holds the
# wall-clock epoch of each running watchdog's last progress (one entry per
# monitored watchdog, removed when its monitor exits).  Both are bounded by the
# number of concurrently validating threads.
_LIVENESS_LOCK = threading.Lock()
_BOUND_LIMITS: dict[int, tuple[float, int]] = {}
_PROGRESS_EPOCHS: dict[int, float] = {}


def _env_stall_seconds() -> float | None:
    """The env stall override when it names a positive number, else ``None``."""

    raw = os.environ.get(STALL_SECONDS_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return None
        if value > 0:
            return value
    return None


def _bound_limits() -> tuple[float, int] | None:
    with _LIVENESS_LOCK:
        return _BOUND_LIMITS.get(threading.get_ident())


def stall_seconds() -> float:
    """The stall window: the limits bound for this thread's validation run,
    else the env override, else ``STALL_SECONDS``."""

    bound = _bound_limits()
    if bound is not None:
        return bound[0]
    override = _env_stall_seconds()
    return STALL_SECONDS if override is None else override


def output_silence_cap_seconds(window: float) -> float:
    """The output-silence cap (NF-2026-02660): the env override when it names a
    positive number, else ``OUTPUT_SILENCE_FACTOR`` stall windows."""

    raw = os.environ.get(OUTPUT_SILENCE_SECONDS_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    return float(window) * OUTPUT_SILENCE_FACTOR


def resolve_limits(repo_root: Path | str) -> tuple[float, int]:
    """``(stall_seconds, max_row_seconds)`` for validation rows of ``repo_root``.

    NF-2026-02486: the env ``AIWORKHUB_VALIDATION_STALL_SECONDS`` still wins
    for the stall window; otherwise both come from the repository policy's
    ``validation`` section, whose absent keys answer the defaults.  The policy
    is validated fail closed: a malformed one raises ``RepoPolicyError`` and no
    row runs on a guessed limit.
    """

    if not __package__:
        raise RuntimeError("validation_limits_require_the_aiworkhub_package")
    repo_policy = importlib.import_module(".repo_policy", __package__)
    section = repo_policy.load_policy(repo_root)["validation"]
    override = _env_stall_seconds()
    if override is not None and override > LIMIT_CEILING_SECONDS:
        # Fail closed: a window the reconciler would refuse as malformed must
        # never reach the heartbeat, where it would disable the backstop too.
        raise ValueError(f"{STALL_SECONDS_ENV}_above_ceiling:{LIMIT_CEILING_SECONDS}")
    stall = override if override is not None else float(section["stall_seconds"])
    return stall, int(section["max_row_seconds"])


def bind_row_limits(
    repo_root: Path | str, timeout_seconds: int | None
) -> tuple[int, dict[str, Any]]:
    """Bind this thread's row limits; ``(row backstop seconds, row limit fields)``.

    The backstop is ``max_row_seconds``, lowered only by an explicit smaller
    ``timeout_seconds``.  Every :class:`StallWatchdog` built on this thread
    until :func:`clear_row_limits` uses the bound stall window.
    """

    stall, max_row = resolve_limits(repo_root)
    with _LIVENESS_LOCK:
        _BOUND_LIMITS[threading.get_ident()] = (stall, max_row)
    bounded = max_row if timeout_seconds is None else max(1, min(timeout_seconds, max_row))
    return bounded, {"stall_seconds": stall, "max_row_seconds": max_row}


def clear_row_limits() -> None:
    with _LIVENESS_LOCK:
        _BOUND_LIMITS.pop(threading.get_ident(), None)


def last_progress_epoch() -> float | None:
    """Wall-clock epoch of the latest progress of any running watchdog, else ``None``."""

    with _LIVENESS_LOCK:
        return max(_PROGRESS_EPOCHS.values(), default=None)


def liveness_fields() -> dict[str, Any]:
    """The finalizer-heartbeat liveness fields while validating (NF-2026-02486).

    ``progress_at_epoch`` is omitted while no running watchdog has progressed;
    ``stall_seconds``/``max_row_seconds`` are omitted while no run is bound.
    Concurrent runs in one process answer the widest limits, so a stamp is
    never read against a window narrower than the one its row runs under.
    """

    progress = last_progress_epoch()
    with _LIVENESS_LOCK:
        limits = list(_BOUND_LIMITS.values())
    fields: dict[str, Any] = {}
    if progress is not None:
        fields["progress_at_epoch"] = progress
    if limits:
        fields["stall_seconds"] = max(stall for stall, _row in limits)
        fields["max_row_seconds"] = max(row for _stall, row in limits)
    return fields


def format_stall_seconds(value: float) -> str:
    return f"{value:g}"


def hung_reason(command: str, window: float, reason: str = STALL_REASON_NO_PROGRESS) -> str:
    base = f"{HUNG_REASON_PREFIX}:{command}:{format_stall_seconds(window)}"
    # NF-2026-02660: the no-progress form is unchanged; the CPU-busy one is suffixed.
    return base if reason == STALL_REASON_NO_PROGRESS else f"{base}:{reason}"


def backstop_reason(command: str, seconds: float) -> str:
    return f"{BACKSTOP_REASON_PREFIX}:{command}:{format_stall_seconds(seconds)}"


class ValidationStalled(subprocess.TimeoutExpired):
    """A validation command made no output or CPU progress for ``stall_seconds``.

    NF-2026-02660: ``reason`` is ``output_silent_cpu_busy`` when only CPU
    advanced and ``stall_seconds`` is then the output-silence cap that fired.
    """

    def __init__(
        self,
        cmd: Any,
        stall_seconds: float,
        output: str | bytes | None = None,
        stderr: str | bytes | None = None,
        reason: str = STALL_REASON_NO_PROGRESS,
    ) -> None:
        super().__init__(cmd, stall_seconds, output=output, stderr=stderr)
        self.stall_seconds = float(stall_seconds)
        self.reason = reason

    def __str__(self) -> str:
        if self.reason == STALL_REASON_CPU_BUSY:
            return (
                f"{HUNG_REASON_PREFIX}: command {self.cmd!r} wrote no output for "
                f"{format_stall_seconds(self.stall_seconds)} seconds while only CPU "
                f"advanced ({STALL_REASON_CPU_BUSY})"
            )
        return (
            f"{HUNG_REASON_PREFIX}: command {self.cmd!r} made no output or CPU "
            f"progress for {format_stall_seconds(self.stall_seconds)} seconds"
        )


class ValidationBackstop(subprocess.TimeoutExpired):
    """A validation row reached its ``max_row_seconds`` backstop (NF-2026-02486).

    Raised by the watched backends at the row deadline; unlike
    :class:`ValidationStalled` the row may still have been progressing.
    """


class ValidationCancelled(Exception):
    """The run's ``cancel`` event was set and its process tree killed (NF-2026-02478).

    Deliberately neither :class:`subprocess.TimeoutExpired` nor ``OSError``:
    the validation loop turns those into rows and continues, a cancel must not.
    """

    def __init__(self, cmd: Any, output: str | None = None, stderr: str | None = None) -> None:
        super().__init__(f"validation_cancelled: command {cmd!r}")
        self.cmd = cmd
        self.output = output
        self.stderr = stderr


def _linux_tree(pid: int) -> Iterator[tuple[int, list[str]]]:
    """``(pid, stat fields after comm)`` for ``pid`` and its live descendants."""

    seen: set[int] = set()
    stack = [pid]
    while stack and len(seen) < _MAX_TREE_PIDS:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        proc = Path("/proc") / str(current)
        try:
            raw = (proc / "stat").read_text(encoding="ascii", errors="replace")
        except OSError:
            continue
        yield current, raw[raw.rfind(")") + 2:].split()
        try:
            tasks = os.listdir(proc / "task")
        except OSError:
            continue
        for task in tasks:
            try:
                children = (proc / "task" / task / "children").read_text(encoding="ascii")
            except OSError:
                continue
            stack.extend(int(child) for child in children.split() if child.isdigit())


def _linux_tree_cpu_seconds(pid: int) -> float | None:
    try:
        ticks = float(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, OSError, ValueError):
        return None
    total = 0
    found = False
    for _pid, fields in _linux_tree(pid):
        try:
            # utime, stime, cutime, cstime: stat fields 14-17.
            total += sum(int(value) for value in fields[11:15])
        except ValueError:
            continue
        found = True
    return total / ticks if found and ticks > 0 else None


_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002


@functools.lru_cache(maxsize=1)
def _kernel32() -> Any:
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    filetime_p = ctypes.POINTER(wintypes.FILETIME)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE, filetime_p, filetime_p, filetime_p, filetime_p]
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    # NF-2026-02931: host load and the starved row's priority.
    k32.GetSystemTimes.argtypes = [filetime_p, filetime_p, filetime_p]
    k32.GetSystemTimes.restype = wintypes.BOOL
    k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.SetPriorityClass.restype = wintypes.BOOL
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    entry_p = ctypes.POINTER(PROCESSENTRY32W)
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, entry_p]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, entry_p]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    k32.aiworkhub_entry_type = PROCESSENTRY32W
    return k32


@functools.lru_cache(maxsize=1)
def _ntdll() -> Any:
    """``ntdll`` bound for ``NtQueryInformationProcess`` (NF-2026-03043 command lines)."""

    import ctypes
    from ctypes import wintypes

    class UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    ntdll = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]
    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long
    ntdll.aiworkhub_unicode_string = UNICODE_STRING
    return ntdll


def _handle_times(handle: Any) -> tuple[int, int] | None:
    """``(creation, kernel+user)`` in 100 ns units of an open process ``handle``."""

    import ctypes
    from ctypes import wintypes

    times = [wintypes.FILETIME() for _ in range(4)]
    if not _kernel32().GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
        return None
    creation, _exit, kernel, user = (
        (item.dwHighDateTime << 32) | item.dwLowDateTime for item in times
    )
    return creation, kernel + user


def _windows_times(pid: int) -> tuple[int, int] | None:
    """``(creation, kernel+user)`` in 100 ns units, or ``None`` when unreadable."""

    k32 = _kernel32()
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        return _handle_times(handle)
    finally:
        k32.CloseHandle(handle)


def _windows_tree(pid: int) -> list[tuple[int, int, int]]:
    """``(pid, cpu_100ns, creation_100ns)`` for ``pid`` and its live descendants, root first.

    A parent id can be stale after the parent exited and its id was reused, so
    a process counts as a child only when it was created after its parent.
    """

    import ctypes

    k32 = _kernel32()
    children: dict[int, list[int]] = {}
    snapshot = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snapshot and snapshot != ctypes.c_void_p(-1).value:
        try:
            entry = k32.aiworkhub_entry_type()
            entry.dwSize = ctypes.sizeof(entry)
            ok = k32.Process32FirstW(snapshot, ctypes.byref(entry))
            listed = 0
            while ok and listed < _MAX_SNAPSHOT_ENTRIES:
                listed += 1
                children.setdefault(int(entry.th32ParentProcessID), []).append(
                    int(entry.th32ProcessID)
                )
                ok = k32.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snapshot)
    root = _windows_times(pid)
    if root is None:
        return []
    tree = [(pid, root[1], root[0])]
    stack = [(pid, root[0])]
    seen = {pid}
    while stack and len(seen) < _MAX_TREE_PIDS:
        parent, parent_created = stack.pop()
        for child in children.get(parent, ()):
            if child in seen or child == 0:
                continue
            times = _windows_times(child)
            if times is None or times[0] < parent_created:
                continue
            seen.add(child)
            tree.append((child, times[1], times[0]))
            stack.append((child, times[0]))
    return tree


def process_tree_cpu_seconds(pid: int | None) -> float | None:
    """CPU seconds of ``pid`` and its live descendants, or ``None``.

    ``None`` means the platform exposes no CPU probe without extra
    dependencies; the watchdog then judges progress by output bytes alone.
    """

    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        if platform_io.is_linux():
            return _linux_tree_cpu_seconds(pid)
        if platform_io.is_windows():
            tree = _windows_tree(pid)
            return sum(cpu for _pid, cpu, _created in tree) / 10_000_000 if tree else None
    except (OSError, ValueError, AttributeError):
        return None
    return None


class StallWatchdog:
    """Fires when neither output bytes nor CPU time advanced for ``window`` seconds.

    NF-2026-02660: CPU-only progress is credited only while output silence is
    below ``silence_cap`` (default ``OUTPUT_SILENCE_FACTOR`` windows).  Past
    it, a tree whose CPU still rises but that wrote nothing fires with
    ``stall_reason == STALL_REASON_CPU_BUSY`` (a leaked busy-polling thread
    must not hold a finished command until the backstop).
    """

    def __init__(
        self,
        window: float | None = None,
        *,
        cpu_probe: Callable[[], float | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        silence_cap: float | None = None,
        host_load_probe: Callable[[], tuple[float, float] | None] | None = None,
        set_priority: Callable[[bool], bool] | None = None,
    ) -> None:
        self.window = float(window if window is not None else stall_seconds())
        if self.window <= 0:
            raise ValueError(f"stall_window_not_positive:{self.window}")
        self.silence_cap = float(
            silence_cap if silence_cap is not None else output_silence_cap_seconds(self.window)
        )
        if self.silence_cap <= 0:
            raise ValueError(f"output_silence_cap_not_positive:{self.silence_cap}")
        self._cpu_probe = cpu_probe
        self._clock = clock
        self._wall_clock = wall_clock
        # NF-2026-02931: every CPU sample also feeds the starvation meter.
        self.starvation = StarvationMeter(
            host_load_probe=host_load_probe, set_priority=set_priority
        )
        # Progress is published only while :meth:`monitor` runs, so every
        # registry entry has an owner that withdraws it.
        self._monitored = False
        self._lock = threading.Lock()
        self._bytes = 0
        self._seen_bytes = 0
        self._seen_cpu: float | None = None
        self._last_progress = clock()
        self._last_output = self._last_progress
        self._cpu_rose_since_output = False
        self.stall_reason: str = STALL_REASON_NO_PROGRESS
        self.fired = False

    @property
    def poll_seconds(self) -> float:
        return max(_MIN_POLL_SECONDS, min(_MAX_POLL_SECONDS, self.window / 10))

    @property
    def fired_seconds(self) -> float:
        """The limit that fired: the silence cap for ``output_silent_cpu_busy``, else the window."""

        return self.silence_cap if self.stall_reason == STALL_REASON_CPU_BUSY else self.window

    @property
    def output_bytes(self) -> int:
        with self._lock:
            return self._bytes

    def note_output(self, count: int) -> None:
        if count > 0:
            with self._lock:
                self._bytes += count

    def track_pid(self, pid: int | None) -> None:
        """Judge CPU progress by ``pid``'s process tree (set before :meth:`monitor`).

        NF-2026-02931: the same tree is measured for starvation and is the
        one raised to NORMAL while starved.
        """

        self._cpu_probe = lambda: process_tree_cpu_seconds(pid)
        self.starvation.attach(host_cpu_counters, lambda boost: set_tree_priority(pid, boost=boost))

    def restart(self) -> None:
        """Restart the stall window now: time before this call is not no-progress.

        A watchdog built before its command launched (the AppContainer path
        constructs it ahead of setup) restarts here, so launch/setup time never
        counts toward the window or the output-silence cap.  Output already
        counted is the new baseline.
        """

        with self._lock:
            self._seen_bytes = self._bytes
            self._seen_cpu = None
            self._last_progress = self._clock()
            self._last_output = self._last_progress
            self._cpu_rose_since_output = False
            self.stall_reason = STALL_REASON_NO_PROGRESS
            self.fired = False
        self.starvation.rebase()

    def check(self) -> bool:
        """Sample progress once; ``True`` when the stall window or silence cap has elapsed.

        While :meth:`monitor` runs, every credited advance is also published as
        this watchdog's wall-clock progress epoch (:func:`last_progress_epoch`,
        NF-2026-02486).  On ``True``, :attr:`stall_reason` names which limit fired.
        """

        now = self._clock()
        progressed = False
        cpu_rose = False
        with self._lock:
            observed = self._bytes
        output_seen = observed != self._seen_bytes
        if output_seen:
            self._seen_bytes = observed
            progressed = True
            self._last_output = now
            self._cpu_rose_since_output = False
        cpu = self._cpu_probe() if self._cpu_probe is not None else None
        self.starvation.sample(now, cpu)  # NF-2026-02931: ratio-only, never fires the watchdog
        if cpu is not None:
            # Compare with the PREVIOUS sample, never a peak: when a CPU-heavy
            # child exits the tree total drops, and a new busy child must be
            # credited from that lower baseline.  A drop itself is not progress.
            cpu_rose = self._seen_cpu is not None and cpu > self._seen_cpu + _CPU_EPSILON_SECONDS
            if cpu_rose or self._seen_cpu is None:
                # NF-2026-02660: CPU alone keeps the watchdog alive only while
                # the output silence is below the cap.
                if output_seen or now - self._last_output < self.silence_cap:
                    progressed = True
            if cpu_rose and not output_seen:
                self._cpu_rose_since_output = True
            self._seen_cpu = cpu
        if progressed:
            self._last_progress = now
            with _LIVENESS_LOCK:
                if self._monitored:
                    _PROGRESS_EPOCHS[id(self)] = self._wall_clock()
        silent_busy = self._cpu_rose_since_output and now - self._last_output >= self.silence_cap
        if silent_busy and cpu_rose:
            self.stall_reason = STALL_REASON_CPU_BUSY
            return True
        if now - self._last_progress >= self.window:
            self.stall_reason = STALL_REASON_NO_PROGRESS
            return True
        return False

    def forget_progress(self) -> None:
        """Stop publishing and withdraw this watchdog's progress epoch."""

        with _LIVENESS_LOCK:
            self._monitored = False
            _PROGRESS_EPOCHS.pop(id(self), None)

    @contextlib.contextmanager
    def monitor(self, on_stall: Callable[[], None]) -> Iterator[StallWatchdog]:
        """Run :meth:`check` on a thread; call ``on_stall`` once when it fires.

        Progress is published while the monitor runs and withdrawn on exit.
        """

        stop = threading.Event()

        def _loop() -> None:
            while not stop.wait(self.poll_seconds):
                if self.check():
                    self.fired = True
                    with contextlib.suppress(Exception):
                        on_stall()
                    return

        with _LIVENESS_LOCK:
            self._monitored = True
        thread = threading.Thread(target=_loop, name="validation-stall-watchdog", daemon=True)
        try:
            thread.start()
            yield self
        finally:
            stop.set()
            if thread.ident is not None:
                thread.join(self.poll_seconds + _DRAIN_GRACE_SECONDS)
            self.forget_progress()


_LINUX_STARTTIME_INDEX = 19  # stat field 22 (starttime), counted from field 3


def _linux_start_ticks(fields: Sequence[str]) -> int | None:
    try:
        return int(fields[_LINUX_STARTTIME_INDEX])
    except (IndexError, ValueError):
        return None


def _tree_identities(pid: int) -> list[tuple[int, int]]:
    """``(pid, creation stamp)`` for ``pid`` and its live descendants, root first."""

    if platform_io.is_windows():
        return [(child, created) for child, _cpu, created in _windows_tree(pid)]
    if platform_io.is_linux():
        listed = ((child, _linux_start_ticks(fields)) for child, fields in _linux_tree(pid))
        return [(child, stamp) for child, stamp in listed if stamp is not None]
    return []


def _creation_stamp(pid: int) -> int | None:
    """``pid``'s creation stamp from the same source :func:`_tree_identities` uses."""

    if platform_io.is_windows():
        times = _windows_times(pid)
        return times[0] if times is not None else None
    if platform_io.is_linux():
        try:
            raw = (Path("/proc") / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
        except OSError:
            return None
        return _linux_start_ticks(raw[raw.rfind(")") + 2:].split())
    return None


def _terminate_pid(pid: int, stamp: int) -> None:
    """Kill ``pid`` only while it is still the process created at ``stamp``."""

    if not platform_io.is_windows():
        pidfd_open = getattr(os, "pidfd_open", None)
        pidfd_send = getattr(signal, "pidfd_send_signal", None)
        if platform_io.is_linux() and pidfd_open is not None and pidfd_send is not None:
            try:
                fd = pidfd_open(int(pid))
            except ProcessLookupError:
                return
            except OSError:
                fd = -1  # ENOSYS/seccomp: no pidfd support, fall back to os.kill
            if fd >= 0:
                try:
                    # The held pidfd pins the identity: re-check the stamp on it.
                    if _creation_stamp(pid) == stamp:
                        pidfd_send(fd, signal.SIGKILL)
                finally:
                    os.close(fd)
                return
        os.kill(pid, signal.SIGKILL)
        return

    k32 = _kernel32()
    handle = k32.OpenProcess(
        _PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
    )
    if not handle:
        return
    try:
        # Re-verify on the very handle that terminates: no reuse window remains.
        times = _handle_times(handle)
        if times is not None and times[0] == stamp:
            k32.TerminateProcess(handle, 1)
    finally:
        k32.CloseHandle(handle)


def _root_listable(proc: Any) -> bool:
    """Whether ``proc``'s tree may be listed by its pid.

    A reaped POSIX root's pid may be reused, so its tree is listed only while
    unreaped; on Windows the owned Popen handle pins the pid.
    """

    return platform_io.is_windows() or proc.returncode is None


def kill_process_tree(proc: subprocess.Popen[bytes], *, wait_seconds: float = 0.0) -> None:
    """Kill ``proc`` and every live descendant; never raises.

    The tree is listed before anything dies (a dead parent orphans its
    children), with each descendant's creation stamp.  Each one is re-checked
    immediately before it is killed: a vanished process or a reused pid (a
    different creation stamp) is skipped.  The root is killed last through its
    owned :class:`subprocess.Popen` handle.

    NF-2026-02526: with ``wait_seconds > 0`` the call also waits, at most that
    long, until every listed descendant is gone (termination is asynchronous
    on Windows, so a descendant can still hold an inherited handle after the
    root exited).  The default ``0`` keeps the call exactly as before.
    """

    descendants: list[tuple[int, int]] = []
    with contextlib.suppress(Exception):
        windows = platform_io.is_windows()
        listable = _root_listable(proc)
        descendants = [
            (pid, stamp) for pid, stamp in _tree_identities(proc.pid) if pid != proc.pid
        ] if listable else []
        if not windows:
            # start_new_session made proc.pid the group id; a surviving member
            # (the hung grandchild) keeps that id from being reused.
            with contextlib.suppress(OSError):
                platform_io.signal_process_group(proc.pid, graceful=False)
        for pid, stamp in reversed(descendants):
            if _creation_stamp(pid) != stamp:
                continue
            with contextlib.suppress(OSError):
                _terminate_pid(pid, stamp)
    with contextlib.suppress(OSError):
        proc.kill()
    if wait_seconds > 0:
        _await_gone(descendants, float(wait_seconds), root=proc)


def _await_gone(
    identities: Sequence[tuple[int, int]],
    wait_seconds: float,
    *,
    root: subprocess.Popen[bytes] | None = None,
) -> None:
    """Poll until no ``(pid, stamp)`` in ``identities`` is still that process, or the bound passes.

    NF-2026-02526: with ``root`` on Windows each poll also re-lists the tree
    under the root's pid (pinned by its owned Popen handle even after it
    died) and kills any descendant the first listing missed -- a launcher
    whose real interpreter was spawned while the tree was being killed -- so
    it cannot outlive the kill holding the row's inherited output handles.
    """

    deadline = time.monotonic() + wait_seconds
    pending = list(identities)
    resweep = root is not None and platform_io.is_windows()
    with contextlib.suppress(Exception):
        while True:
            if resweep and root is not None:
                known = set(pending)
                for pid, stamp in _tree_identities(root.pid):
                    if pid == root.pid or (pid, stamp) in known:
                        continue
                    with contextlib.suppress(OSError):
                        _terminate_pid(pid, stamp)
                    pending.append((pid, stamp))
            pending = [(pid, stamp) for pid, stamp in pending if _creation_stamp(pid) == stamp]
            if not pending or time.monotonic() >= deadline:
                return
            time.sleep(_MIN_POLL_SECONDS)


def _one_line(text: str, limit: int) -> str:
    """``text`` as one printable line of at most ``limit`` characters (a cut ends ``...``)."""

    flat = text.replace("\r", "\\r").replace("\n", "\\n")
    flat = flat.encode("utf-8", errors="replace").decode("utf-8")  # no lone surrogates
    return flat if len(flat) <= limit else flat[: max(0, limit - 3)] + "..."


def _windows_process_label(pid: int, stamp: int) -> str | None:
    """``cmd=<command line>``, else ``exe=<image path>``, of ``pid`` while it is
    still the process created at ``stamp``; ``None`` when neither is readable."""

    import ctypes
    from ctypes import wintypes

    k32 = _kernel32()
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        # Read through the very handle whose identity is verified: no reuse window.
        times = _handle_times(handle)
        if times is None or times[0] != stamp:
            return None
        ntdll = _ntdll()
        buffer = ctypes.create_string_buffer(_COMMAND_LINE_BUFFER_BYTES)
        status = ntdll.NtQueryInformationProcess(
            handle, _PROCESS_COMMAND_LINE_INFORMATION, buffer, ctypes.sizeof(buffer), None
        )
        if status >= 0:  # NT_SUCCESS
            text = ntdll.aiworkhub_unicode_string.from_buffer(buffer)
            start, size = int(text.Buffer or 0), int(text.Length)
            base = ctypes.addressof(buffer)
            # The string is read only where it lies inside this buffer.
            if size and base <= start and start + size <= base + ctypes.sizeof(buffer):
                return "cmd=" + ctypes.wstring_at(start, size // 2)
        image = ctypes.create_unicode_buffer(_IMAGE_PATH_CHARS)
        length = wintypes.DWORD(len(image))
        if k32.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length)):
            return "exe=" + image.value
        return None
    finally:
        k32.CloseHandle(handle)


def _linux_process_label(pid: int, stamp: int) -> str | None:
    """``cmd=<argv>``, else ``comm=<name>``, of ``pid`` while it is still the
    process started at ``stamp``; ``None`` when neither is readable."""

    proc = Path("/proc") / str(pid)
    try:
        with open(proc / "cmdline", "rb") as handle:
            raw = handle.read(_LINUX_CMDLINE_READ_BYTES)
        argv = [part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part]
        if argv:
            label = "cmd=" + " ".join(argv)
        else:  # a zombie or a kernel thread has no argv
            comm = (proc / "comm").read_text(encoding="utf-8", errors="replace")
            label = "comm=" + comm.strip()
    except OSError:
        return None
    # Judged after the read: a pid reused meanwhile names another process.
    return label if _creation_stamp(pid) == stamp else None


def _process_label(pid: int, stamp: int) -> str:
    """The tree block's label for one process; never raises."""

    try:
        if platform_io.is_windows():
            label = _windows_process_label(pid, stamp)
        elif platform_io.is_linux():
            label = _linux_process_label(pid, stamp)
        else:
            label = None
    except Exception as exc:  # noqa: BLE001 - one unreadable process must not hide the rest
        return f"cmd={PROCESS_TREE_UNAVAILABLE}:{type(exc).__name__}"
    return label or f"cmd={PROCESS_TREE_UNAVAILABLE}"


def _redacted(label: str) -> str:
    """``label`` with credentials masked. The block lands in persisted row
    stderr, so a label that cannot be masked is withheld, never written raw."""

    try:
        # Lazy and package-only, for the reason _PlatformIO is lazy.
        redaction = importlib.import_module(".vscode_lm_activity", __package__ or None)
        return str(redaction.redact_text(label, parse_json=False))
    except Exception:  # noqa: BLE001 - a diagnostic never fails the row
        return f"cmd={PROCESS_TREE_UNAVAILABLE}:unredactable"


def _process_tree_head(pid: int | None, before: str) -> str:
    root = pid if isinstance(pid, int) and pid > 0 else "none"
    return f"{PROCESS_TREE_MARKER}:before={before}:root={root}"


def _process_tree_unavailable(head: str, reason: str) -> str:
    return _one_line(f"{head}:{PROCESS_TREE_UNAVAILABLE}:{reason}", _PROCESS_TREE_MAX_LINE_CHARS)


def _render_process_tree(pid: int | None, before: str, listable: bool) -> str:
    """The block :func:`capture_process_tree` returns; may raise."""

    head = _process_tree_head(pid, before)
    if not isinstance(pid, int) or pid <= 0:
        return _process_tree_unavailable(head, "no_pid")
    if not (platform_io.is_windows() or platform_io.is_linux()):
        platform = "macos" if platform_io.is_macos() else "unknown"
        return _process_tree_unavailable(head, f"platform_unsupported:{platform}")
    if not listable:
        return _process_tree_unavailable(head, "root_exited")
    tree = _tree_identities(pid)
    if not tree:
        return _process_tree_unavailable(head, "root_gone")
    # Identical command lines (the xdist workers) share one line, in tree order.
    groups: dict[str, list[int]] = {}
    for child, stamp in tree[:_PROCESS_TREE_MAX_PROCESSES]:
        groups.setdefault(_process_label(child, stamp), []).append(child)
    lines = [f"{head}:processes={len(tree)}"]
    room = _PROCESS_TREE_MAX_CHARS - _PROCESS_TREE_OMITTED_RESERVE - len(lines[0])
    shown = 0
    for label, pids in groups.items():
        listed = ",".join(str(item) for item in pids[:_PROCESS_TREE_MAX_GROUP_PIDS])
        if len(pids) > _PROCESS_TREE_MAX_GROUP_PIDS:
            listed += f",+{len(pids) - _PROCESS_TREE_MAX_GROUP_PIDS}"
        line = "  " + _one_line(f"pid={listed} {_redacted(label)}", _PROCESS_TREE_MAX_LINE_CHARS)
        if len(line) + 1 > room:
            break
        lines.append(line)
        room -= len(line) + 1
        shown += len(pids)
    if shown < len(tree):
        lines.append(f"{PROCESS_TREE_MARKER}:omitted={len(tree) - shown}")
    return "\n".join(lines)


def capture_process_tree(pid: int | None, before: str, *, listable: bool = True) -> str:
    """The live process tree of ``pid`` as one bounded block, captured before a kill.

    NF-2026-03043: ``before`` names the verdict about to kill the tree
    (``validation_hung`` or ``validation_backstop``).  The block opens with
    ``aiworkhub_live_process_tree:before=<verdict>:root=<pid>:processes=<n>``,
    then one ``pid=<pids> cmd=<command line>`` line per distinct command
    (``exe=``/``comm=`` where the command line is unreadable), at most
    ``_PROCESS_TREE_MAX_CHARS`` characters with an ``omitted=<n>`` tail.
    ``listable=False`` (a reaped POSIX root, whose pid may be reused) lists
    nothing.  The capture runs on its own daemon thread for at most
    :data:`PROCESS_TREE_CAPTURE_SECONDS`; a probe that fails or blocks is
    named in an ``...:unavailable:<reason>`` line and never delays the kill
    or changes the verdict.  Never raises.
    """

    head = _process_tree_head(pid, before)
    result: list[str] = []

    def _capture() -> None:
        try:
            result.append(_render_process_tree(pid, before, listable))
        except Exception as exc:  # noqa: BLE001 - diagnostics only, named in the block
            result.append(
                _process_tree_unavailable(head, f"capture_failed:{type(exc).__name__}:{exc}")
            )

    try:
        thread = threading.Thread(
            target=_capture, name="validation-process-tree-capture", daemon=True
        )
        thread.start()
        thread.join(PROCESS_TREE_CAPTURE_SECONDS)
    except Exception as exc:  # noqa: BLE001 - e.g. no thread could be started
        return _process_tree_unavailable(head, f"capture_failed:{type(exc).__name__}:{exc}")
    if result:
        return result[0]
    seconds = format_stall_seconds(PROCESS_TREE_CAPTURE_SECONDS)
    return _process_tree_unavailable(head, f"capture_timed_out:{seconds}s")


def _with_process_trees(stderr: str, trees: Sequence[str]) -> str:
    """``stderr`` followed by each captured process-tree block on lines of its own."""

    text = stderr
    for tree in list(trees):
        text += ("" if not text or text.endswith("\n") else "\n") + tree + "\n"
    return text


def _drain(stream: IO[bytes], sink: list[bytes], watchdog: StallWatchdog) -> None:
    fd = stream.fileno()
    with contextlib.suppress(OSError, ValueError):
        while True:
            chunk = os.read(fd, _READ_CHUNK)
            if not chunk:
                return
            sink.append(chunk)
            watchdog.note_output(len(chunk))


def _decode(chunks: list[bytes], encoding: str, errors: str) -> str:
    text = b"".join(chunks).decode(encoding, errors=errors)
    # ``text=True`` reads through universal newlines; keep that exact shape.
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_stdlib_run() -> bool:
    run = subprocess.run
    return getattr(run, "__module__", None) == "subprocess" and getattr(
        run, "__qualname__", None
    ) == "run"


def run_watched(
    argv: Sequence[str], *, cancel: threading.Event | None = None, **kwargs: Any
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` for one validation command, plus the stall watchdog.

    Accepts the subset of ``subprocess.run`` keywords validation uses and
    answers in its exact shapes: a text :class:`subprocess.CompletedProcess`,
    :class:`subprocess.TimeoutExpired` at the wall deadline, or
    :class:`ValidationStalled` when the command made no progress for the stall
    window.  When ``subprocess.run`` has been substituted (a test double), the
    substitute owns execution and receives the identical arguments.

    NF-2026-02478: ``cancel`` is consumed here and never passed on.  While it
    is unset the run is unchanged; once set, the command's process tree is
    killed and :class:`ValidationCancelled` is raised.
    """

    unsupported = sorted(set(kwargs) - _SUPPORTED_RUN_KWARGS)
    if unsupported:
        raise TypeError(f"run_watched_unsupported_arguments:{','.join(unsupported)}")
    if not _is_stdlib_run():
        return subprocess.run(list(argv), **kwargs)
    if kwargs.get("shell") or kwargs.get("check"):
        raise ValueError("run_watched_requires_shell_false_and_check_false")
    timeout = kwargs.get("timeout")
    if timeout is None or float(timeout) <= 0:
        raise ValueError("run_watched_requires_a_positive_timeout")
    encoding = str(kwargs.get("encoding") or locale.getpreferredencoding(False))
    errors = str(kwargs.get("errors") or "replace")
    pass_fds = tuple(kwargs.get("pass_fds") or ())
    popen_kwargs: dict[str, Any] = {
        "cwd": kwargs.get("cwd"),
        "env": kwargs.get("env"),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "shell": False,
    }
    if pass_fds:
        popen_kwargs["pass_fds"] = pass_fds
    if platform_io.is_windows():
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
            | background_creationflags()
        )
    else:
        popen_kwargs["start_new_session"] = True
    args = (list(argv), popen_kwargs, float(timeout), encoding, errors)
    # Without a cancel the call is exactly the pre-NF-2026-02478 one.
    return _run_popen(*args) if cancel is None else _run_popen(*args, cancel=cancel)


def _sliced_wait(
    wait: Callable[[float], bool], deadline: float, cancel: threading.Event
) -> bool:
    """``True`` once ``wait(seconds)`` reports done; ``False`` at ``deadline`` or on cancel.

    Each ``wait`` lasts at most ``CANCEL_POLL_SECONDS``, so a set ``cancel``
    is noticed within one slice (NF-2026-02478).
    """

    while not cancel.is_set():
        remaining = max(0.0, deadline - time.monotonic())
        if wait(min(remaining, CANCEL_POLL_SECONDS)):
            return True
        if remaining <= 0:
            return False
    return False


def _process_exit_wait(proc: subprocess.Popen[bytes]) -> Callable[[float], bool]:
    def wait(seconds: float) -> bool:
        try:
            proc.wait(seconds)
        except subprocess.TimeoutExpired:
            return False
        return True

    return wait


def _drain_wait(thread: threading.Thread) -> Callable[[float], bool]:
    def wait(seconds: float) -> bool:
        thread.join(seconds)
        return not thread.is_alive()

    return wait


def _kill_and_drain(proc: subprocess.Popen[bytes], drains: Sequence[threading.Thread]) -> None:
    """Kill ``proc``'s tree; each started drain gets ``_DRAIN_GRACE_SECONDS`` for the tail."""

    kill_process_tree(proc)
    for thread in drains:
        if thread.ident is not None:  # joining a never-started thread raises
            thread.join(_DRAIN_GRACE_SECONDS)


def _run_popen(
    argv: list[str],
    popen_kwargs: Mapping[str, Any],
    timeout: float,
    encoding: str,
    errors: str,
    cancel: threading.Event | None = None,
) -> subprocess.CompletedProcess[str]:
    if cancel is not None and cancel.is_set():
        raise ValidationCancelled(argv)  # NF-2026-02478: nothing is spawned once cancelled
    out: list[bytes] = []
    err: list[bytes] = []
    # NF-2026-03043: the live process tree, captured before a stall or backstop kill.
    trees: list[str] = []
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, **popen_kwargs) as proc:
        drains: list[threading.Thread] = []

        def _kill_stalled() -> None:
            try:
                trees.append(
                    capture_process_tree(
                        proc.pid, HUNG_REASON_PREFIX, listable=_root_listable(proc)
                    )
                )
            finally:
                kill_process_tree(proc)

        try:
            lower_background_priority(proc.pid)
            assert proc.stdout is not None and proc.stderr is not None
            watchdog = StallWatchdog(
                cpu_probe=lambda: process_tree_cpu_seconds(proc.pid),
                # NF-2026-02931: raise this row's tree to NORMAL only while starved.
                host_load_probe=host_cpu_counters,
                set_priority=lambda boost: set_tree_priority(proc.pid, boost=boost),
            )
            drains = [
                threading.Thread(target=_drain, args=(proc.stdout, out, watchdog), daemon=True),
                threading.Thread(target=_drain, args=(proc.stderr, err, watchdog), daemon=True),
            ]
            for thread in drains:
                thread.start()
            timed_out = False
            with watchdog.monitor(_kill_stalled):
                if cancel is None:
                    try:
                        proc.wait(max(0.0, deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        timed_out = True
                    # A grandchild may still hold the pipes after the child exits; the
                    # watchdog stays armed while they drain, up to the same deadline.
                    for thread in drains:
                        thread.join(max(0.0, deadline - time.monotonic()))
                else:
                    # NF-2026-02478: the same waits, in slices that notice a cancel.
                    timed_out = not _sliced_wait(_process_exit_wait(proc), deadline, cancel)
                    for thread in drains:
                        _sliced_wait(_drain_wait(thread), deadline, cancel)
                if any(thread.is_alive() for thread in drains):
                    timed_out = True
            cancelled = timed_out and cancel is not None and cancel.is_set()
            if timed_out and not cancelled and not watchdog.fired:
                trees.append(
                    capture_process_tree(
                        proc.pid, BACKSTOP_REASON_PREFIX, listable=_root_listable(proc)
                    )
                )
            if timed_out or watchdog.fired:
                _kill_and_drain(proc, drains)
        except BaseException:
            # NF-2026-02478: an error never leaves the child running behind it
            # (``Popen.__exit__`` would block on it); the original error, never
            # one from this cleanup, is what propagates.
            with contextlib.suppress(Exception):
                _kill_and_drain(proc, drains)
            raise
        stdout = _decode(out, encoding, errors)
        stderr = _decode(err, encoding, errors)
        if cancelled:
            raise ValidationCancelled(argv, output=stdout, stderr=stderr)
        if watchdog.fired:
            raise attach_starvation(
                ValidationStalled(
                    argv,
                    watchdog.fired_seconds,
                    output=stdout,
                    stderr=_with_process_trees(stderr, trees),
                    reason=watchdog.stall_reason,
                ),
                watchdog.starvation,
            )
        if timed_out:
            raise attach_starvation(
                ValidationBackstop(
                    argv, timeout, output=stdout, stderr=_with_process_trees(stderr, trees)
                ),
                watchdog.starvation,
            )
        returncode = proc.wait()
    completed = subprocess.CompletedProcess(argv, returncode, stdout, stderr)
    return attach_starvation(completed, watchdog.starvation)  # NF-2026-02931


def _is_timeout_outcome(outcome: Any) -> bool:
    """Whether ``outcome`` is a launch's TIMEOUT lifecycle result (NF-2026-03043).

    Judged by the outcome state's own enum member (``type(state).TIMEOUT``):
    the launcher's vocabulary decides without this module importing it, also
    where script mode loaded that enum under another module name.
    """

    state = getattr(outcome, "state", None)
    timeout = getattr(type(state), "TIMEOUT", None) if state is not None else None
    return timeout is not None and state is timeout


def wait_appcontainer_watched(
    launch: Any,
    timeout_ms: int,
    drains: Sequence[threading.Thread],
    captured: MutableMapping[str, bytes],
    argv: Sequence[str],
    *,
    watchdog: StallWatchdog,
    error_type: type[BaseException],
    join_seconds: float,
) -> Any:
    """``launch.wait(timeout_ms)`` for an AppContainer validation, under ``watchdog``.

    NF-2026-02269: the drains feed ``watchdog.note_output``; the launch's pid
    (where exposed) feeds the CPU probe.  On a stall the job is terminated,
    the drains get ``join_seconds`` to deliver the tail, and
    :class:`ValidationStalled` is raised.  Any other ``error_type`` from the
    wait is re-raised as ``OSError("windows_appcontainer_validation_wait_failed:...")``.

    NF-2026-03043: the live process tree is captured before each kill and
    appended to the row's stderr.  A stall carries it on the raised
    :class:`ValidationStalled`.  A TIMEOUT outcome is terminated by the caller
    only after this returns, and each drain stores its bytes in ``captured``
    when it ends (overwriting any earlier append), so here the tree is
    captured, the job terminated (``error_type`` suppressed, as the caller
    does) and the drains joined before the block is appended to
    ``captured["stderr"]``; the caller's own terminate then finds the launch
    already terminated.
    """

    pid = getattr(launch, "pid", None)
    watchdog.track_pid(pid)
    # The caller built the watchdog before setup/launch; the window starts now.
    watchdog.restart()
    trees: list[str] = []

    def _terminate() -> None:
        try:
            trees.append(capture_process_tree(pid, HUNG_REASON_PREFIX))
        finally:
            with contextlib.suppress(error_type):
                launch.terminate()

    outcome = None
    with watchdog.monitor(_terminate):
        try:
            outcome = launch.wait(timeout_ms)
        except error_type as exc:
            if not watchdog.fired:
                raise OSError(f"windows_appcontainer_validation_wait_failed:{exc}") from exc
    if watchdog.fired:
        for thread in drains:
            thread.join(join_seconds)
        stalled = ValidationStalled(
            list(argv),
            watchdog.fired_seconds,
            output=captured["stdout"].decode("utf-8", errors="replace"),
            stderr=_with_process_trees(
                captured["stderr"].decode("utf-8", errors="replace"), trees
            ),
            reason=watchdog.stall_reason,
        )
        raise attach_starvation(stalled, watchdog.starvation)  # NF-2026-02931
    if _is_timeout_outcome(outcome):
        tree = capture_process_tree(pid, BACKSTOP_REASON_PREFIX)
        with contextlib.suppress(error_type):
            launch.terminate()
        for thread in drains:
            thread.join(join_seconds)
        stderr = bytes(captured.get("stderr") or b"").decode("utf-8", errors="replace")
        captured["stderr"] = _with_process_trees(stderr, [tree]).encode(
            "utf-8", errors="replace"
        )
    return outcome


def annotate_stalled(record: dict[str, Any], exc: BaseException, command: str) -> None:
    """Mark a timeout ``record`` as hung when ``exc`` is :class:`ValidationStalled`
    (NF-2026-02269), or as backstopped when it is :class:`ValidationBackstop`
    (NF-2026-02486); any other timeout keeps its plain ``validation_timeout``."""

    if isinstance(exc, ValidationStalled):
        record["stalled"] = True
        record["stall_seconds"] = exc.stall_seconds
        record["stall_reason"] = exc.reason
        record["failure_reason"] = hung_reason(command, exc.stall_seconds, exc.reason)
    elif isinstance(exc, ValidationBackstop):
        record["backstop"] = True
        record["failure_reason"] = backstop_reason(command, float(exc.timeout))


def _escaped_tail(value: Any) -> str:
    return str(value or "")[-1_000:].replace("\n", "\\n")


def hung_reason_detail(row: Mapping[str, Any]) -> str:
    """``validation_hung:<command>:<stall seconds>`` plus the hung row's last output."""

    return (
        f"{row.get('failure_reason')}:"
        f"stdout={_escaped_tail(row.get('stdout_tail'))}:stderr={_escaped_tail(row.get('stderr_tail'))}"
    )


def timeout_reason_detail(row: Mapping[str, Any], timeout_seconds: float) -> str:
    """The batch reason for a timed-out first failing ``row`` (NF-2026-02486).

    A hung or backstopped row answers its ``failure_reason`` plus its output
    tail; any other timeout answers ``validation_timeout:<command>:timeout_seconds=N``.
    """

    if row.get("failure_reason"):
        return hung_reason_detail(row)
    return f"validation_timeout:{row.get('command')}:timeout_seconds={timeout_seconds}"
