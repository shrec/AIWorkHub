"""NF-2026-03005: repository timeout settings and one load-aware extension.

The reviewer-launch owner ceiling (300 s) and the declared-check validation
timeout (300 s) used to be fixed constants that killed paid work while the host
was starved for IO.  They are now per-repository settings stored in
``.aiworkhub/config/timeouts.json`` (the dashboard Settings panel writes it,
like ``claude_advisor.json``); the current values stay the defaults.

A timeout that fires while the host load exceeds the logical core count is
extended exactly once, and the extension is recorded in the event/receipt the
caller publishes.  Load is psutil-free: ``os.getloadavg`` when the platform has
it, else CPU time measured from the kernel (Windows ``GetSystemTimes``).  An
unknown load is never an extension (fail closed to the original timeout).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import platform_io

SETTING_SCHEMA_ID = "aiworkhub.timeout_settings.v1"
SETTING_PATH: tuple[str, ...] = (".aiworkhub", "config", "timeouts.json")
SETTING_MAX_BYTES = 4096

REVIEWER_LAUNCH_KEY = "reviewer_launch_seconds"
VALIDATION_KEY = "validation_seconds"
# The current fixed values: ProcessManager._QUALITY_REVIEW_LAUNCH_OWNER_SECONDS
# and quality_evidence.DEFAULT_COMMAND_TIMEOUT_SECONDS (both asserted equal in
# tests/test_timeout_settings_nf03005.py).
DEFAULT_REVIEWER_LAUNCH_SECONDS = 300
DEFAULT_VALIDATION_SECONDS = 300
DEFAULTS: Mapping[str, int] = {
    REVIEWER_LAUNCH_KEY: DEFAULT_REVIEWER_LAUNCH_SECONDS,
    VALIDATION_KEY: DEFAULT_VALIDATION_SECONDS,
}
MIN_TIMEOUT_SECONDS = 10
MAX_TIMEOUT_SECONDS = 86400

# Measured CPU cannot report a run queue; a host this busy is saturated, which
# is the measured equivalent of a load average above the core count.
SATURATED_CPU_FRACTION = 0.95
CPU_SAMPLE_SECONDS = 0.25

# The stdlib runner at import time; ``run_load_aware`` defers to a replaced one.
_STDLIB_RUN = subprocess.run


def _valid_seconds(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and MIN_TIMEOUT_SECONDS <= value <= MAX_TIMEOUT_SECONDS
    )


def stored_timeout_settings(
    canonical_repo: str | os.PathLike[str] | None,
) -> dict[str, int]:
    """The valid keys the repository's timeouts.json sets; anything else is absent.

    Read from the verified canonical repository root only, one bounded read,
    like ``runtime_adapters.read_claude_advisor_setting``.  A missing,
    unreadable, oversized or malformed file, a foreign schema and an invalid
    value all read as "not set".
    """

    if canonical_repo is None:
        return {}
    try:
        path = Path(canonical_repo).joinpath(*SETTING_PATH)
        with path.open("rb") as handle:
            raw = handle.read(SETTING_MAX_BYTES + 1)
        if len(raw) > SETTING_MAX_BYTES:
            return {}
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, RecursionError, TypeError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("schema_id") != SETTING_SCHEMA_ID:
        return {}
    return {key: payload[key] for key in DEFAULTS if _valid_seconds(payload.get(key))}


def read_timeout_settings(canonical_repo: str | os.PathLike[str] | None) -> dict[str, int]:
    """Every timeout key: the stored value, else its default."""

    return {**DEFAULTS, **stored_timeout_settings(canonical_repo)}


def setting_seconds(
    canonical_repo: str | os.PathLike[str] | None, key: str, default: float
) -> float:
    """One key's stored seconds, else ``default`` (the caller's current value)."""

    if key not in DEFAULTS:
        return default
    return stored_timeout_settings(canonical_repo).get(key, default)


def _windows_cpu_busy_fraction(sample_seconds: float) -> float | None:
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None
    kernel32 = getattr(getattr(ctypes, "windll", None), "kernel32", None)
    if kernel32 is None:
        return None

    def _read() -> tuple[int, int, int] | None:
        idle, kernel, user = (wintypes.FILETIME() for _ in range(3))
        if not kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        ):
            return None
        parts = [(p.dwHighDateTime << 32) | p.dwLowDateTime for p in (idle, kernel, user)]
        return parts[0], parts[1], parts[2]

    first = _read()
    time.sleep(sample_seconds)
    second = _read()
    if first is None or second is None:
        return None
    idle = second[0] - first[0]
    total = (second[1] - first[1]) + (second[2] - first[2])  # kernel includes idle
    if total <= 0:
        return None
    return min(1.0, max(0.0, 1.0 - idle / total))


def host_load() -> dict[str, Any]:
    """Measure host load: ``{source, load, cores, exceeded}``; unknown never exceeds."""

    cores = os.cpu_count() or 1
    getloadavg = getattr(os, "getloadavg", None)
    if getloadavg is not None:
        try:
            load = float(getloadavg()[0])
            return {
                "source": "loadavg", "load": round(load, 2), "cores": cores,
                "exceeded": load > cores,
            }
        except OSError:
            pass
    busy = (
        _windows_cpu_busy_fraction(CPU_SAMPLE_SECONDS) if platform_io.is_windows() else None
    )
    if busy is None:
        return {"source": "unavailable", "load": None, "cores": cores, "exceeded": False}
    return {
        "source": "cpu_times", "load": round(busy * cores, 2), "cores": cores,
        "exceeded": busy > SATURATED_CPU_FRACTION,
    }


class TimeoutExtension:
    """Grants at most one load-aware extension to one timeout."""

    def __init__(self, probe: Callable[[], Mapping[str, Any]] | None = None) -> None:
        self._probe = probe
        self.granted: dict[str, Any] | None = None

    def extend(self, base_seconds: float) -> dict[str, Any] | None:
        """The extension record when granted now, else ``None`` (kill/expire)."""

        if self.granted is not None:
            return None
        try:
            load = dict((self._probe or host_load)())
        except Exception:  # noqa: BLE001 - an unmeasurable host is not an extension
            return None
        if load.get("exceeded") is not True:
            return None
        self.granted = {
            "timeout_extended": True,
            "extension_seconds": base_seconds,
            "load_source": load.get("source"),
            "load": load.get("load"),
            "cores": load.get("cores"),
        }
        return self.granted


def _expire(
    proc: subprocess.Popen[str], argv: Sequence[str], limit: float, cause: BaseException
) -> None:
    proc.kill()
    stdout, stderr = proc.communicate()
    raise subprocess.TimeoutExpired(list(argv), limit, output=stdout, stderr=stderr) from cause


def run_load_aware(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str],
    env: Mapping[str, str],
    timeout_seconds: float,
    receipt: dict[str, Any] | None = None,
    probe: Callable[[], Mapping[str, Any]] | None = None,
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run(capture_output, text)`` whose timeout extends once under load.

    On the first expiry the child is still alive: when the host load exceeds the
    core count the same window is granted once (recorded in ``receipt`` as
    ``timeout_extension``); otherwise, and on the second expiry, the child is
    killed and ``subprocess.TimeoutExpired`` is raised with its output.

    A replaced ``subprocess.run`` (an injected runner, as the declared-check
    tests install) is honored: it is called with the original ``run`` keywords
    and owns its own timeout, so no extension is attempted.
    """

    if subprocess.run is not _STDLIB_RUN:
        return subprocess.run(
            list(argv), cwd=cwd, env=dict(env), shell=False,
            capture_output=True, text=True, timeout=timeout_seconds,
        )
    extension = TimeoutExtension(probe)  # None reads ``host_load`` at call time
    with subprocess.Popen(
        list(argv), cwd=str(cwd), env=dict(env), shell=False,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as proc:
        limit = timeout_seconds
        try:
            try:
                stdout, stderr = proc.communicate(timeout=timeout_seconds)
            except subprocess.TimeoutExpired as first:
                record = extension.extend(timeout_seconds)
                if record is None:
                    _expire(proc, argv, limit, first)
                if receipt is not None:
                    receipt["timeout_extension"] = record
                limit = timeout_seconds * 2
                try:
                    stdout, stderr = proc.communicate(timeout=timeout_seconds)
                except subprocess.TimeoutExpired as second:
                    _expire(proc, argv, limit, second)
        except BaseException:
            proc.kill()
            raise
        return subprocess.CompletedProcess(list(argv), proc.returncode, stdout, stderr)
