"""Bounded, non-secret preflight for the first-party Claude subscription CLI.

Claude Code's subscription session is distinct from Copilot/VS Code Language
Model authorization.  AIWorkHub never copies either credential.  It asks the
installed CLI for its redacted status, caches the result briefly, and blocks a
launch before task claim when the subscription session is not usable.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any


# Only a launchable result is cached (a negative one never is). It is served
# without re-probing for CACHE_REFRESH_SECONDS, and until CACHE_TTL_SECONDS it
# may still vouch for a launch whose re-probe merely timed out.
CACHE_TTL_SECONDS = 300.0
CACHE_REFRESH_SECONDS = 120.0
RUNTIME_AUTH_FAILURE_TTL_SECONDS = 300.0
# `claude auth status` was measured at 8.7 s wall (0.18 s CPU) on a loaded
# 16-core host while reporting loggedIn=true. Probe bounds are derived from
# recently measured latency and never drop below a floor with headroom over it.
MEASURED_LOADED_STATUS_LATENCY_SECONDS = 8.7
STATUS_LATENCY_HEADROOM = 2.0
STATUS_TIMEOUT_FLOOR_SECONDS = 20.0
STATUS_TIMEOUT_CEILING_SECONDS = 90.0
STATUS_LATENCY_SAMPLES = 8
MAX_PROBE_LATENCY_PATHS = 16
STATUS_RETRY_BACKOFF_SECONDS = 1.0
STATUS_TRANSIENT_RETRY_AFTER_SECONDS = 30.0
MAX_STATUS_BYTES = 16 * 1024
MAX_FAILURE_STATE_BYTES = 4 * 1024
MAX_SESSION_ID_HASH_BYTES = 64
RUNTIME_AUTH_FAILURE_REASON = "claude_subscription_session_refresh_required"

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_runtime_failures: dict[str, tuple[float, int, str]] = {}
_probe_latencies: dict[str, deque[float]] = {}
_EDITOR_LAUNCHER_NAMES = frozenset(
    {
        "code",
        "code-insiders",
        "codium",
        "vscodium",
    }
)


def _failure_state_path() -> Path:
    override = os.environ.get("AIWORKHUB_CLAUDE_AUTH_STATE_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".aiworkhub" / "runtime" / "claude_auth_failure.json"


def _executable_identity(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8", errors="surrogatepass")).hexdigest()


def _session_identity(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8", errors="surrogatepass")).hexdigest()


def _classify_runtime_auth_failure(
    *, http_status: object, error_code: object, session_id: object
) -> tuple[int, str] | None:
    if type(http_status) is not int:
        return None
    # Status 0 is "the provider reported no HTTP status": a mid-run OAuth expiry
    # arrives as a structured authentication_failed with api_error_status null.
    if http_status not in (0, 401):
        return None
    if error_code != "authentication_failed":
        return None
    if not isinstance(session_id, str) or not session_id:
        return None
    return http_status, _session_identity(session_id)[:MAX_SESSION_ID_HASH_BYTES]


def classify_runtime_auth_failure(
    *, http_status: object, error_code: object, session_id: object
) -> dict[str, Any] | None:
    classified = _classify_runtime_auth_failure(
        http_status=http_status,
        error_code=error_code,
        session_id=session_id,
    )
    if classified is None:
        return None
    status, session_hash = classified
    return {
        "http_status": status,
        "session_id_sha256": session_hash,
    }


def runtime_auth_failure_inputs(failure: Mapping[str, Any]) -> dict[str, object]:
    """The ONE projection of a provider launch failure onto the auth predicate.

    NF-2026-01113: the finalizer labels a terminal
    ``RUNTIME_AUTH_FAILURE_REASON`` only when ``record_runtime_auth_failure``
    accepts these inputs, and the automatic refresh retry classifies with
    ``classify_runtime_auth_failure`` on these same inputs.  Both functions run
    ``_classify_runtime_auth_failure``, so every shape that can be labelled
    ``claude_subscription_session_refresh_required`` is a shape the retry
    recognises -- one predicate, fed one projection, never two lists.
    """

    return {
        "http_status": failure.get("http_status"),
        "error_code": failure.get("error_code"),
        "session_id": failure.get("session_id"),
    }


# NF-2026-01113: the closed vocabulary of reasons the one automatic Claude
# subscription-session refresh declines to run.  Each is recorded as
# ``claude_auth_retry_skipped=<reason>`` on the request metadata and the
# terminal event, so a card that still needs a manual retry says why.
RETRY_SKIPPED_KEY = "claude_auth_retry_skipped"
RETRY_SKIP_PERSIST_ERROR_KEY = "claude_auth_retry_skip_persist_error"
RETRY_SKIP_ADAPTER = "adapter_not_claude_cli"
RETRY_SKIP_BUDGET = "retry_budget_exhausted"
RETRY_SKIP_NOT_AUTH = "not_subscription_session_failure"
RETRY_SKIP_ARGV = "worker_argv_missing"
RETRY_SKIP_CWD = "worker_cwd_missing"
RETRY_SKIP_HOST_AUTH = "host_auth_not_launchable"
_RETRY_SKIP_DETAIL_MAX = 80


def host_not_launchable_skip_reason(host_auth: Mapping[str, Any]) -> str:
    """``host_auth_not_launchable:<cause>`` with a bounded machine-token cause.

    The cause is the refresh probe's own blocker/status token (for example
    ``claude_auth_status_transient:TimeoutExpired``); anything that is not a
    bounded ``[A-Za-z0-9_:]`` token is never copied and reads ``unknown``.
    """

    detail = str(
        host_auth.get("blocker_reason")
        or ("transient" if host_auth.get("transient") is True else "")
        or host_auth.get("status")
        or ""
    ).strip()
    if (
        not detail
        or len(detail) > _RETRY_SKIP_DETAIL_MAX
        or any(not (char.isascii() and (char.isalnum() or char in "_:")) for char in detail)
    ):
        detail = "unknown"
    return f"{RETRY_SKIP_HOST_AUTH}:{detail}"


def retry_preconditions(
    metadata: Mapping[str, Any], failure: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, str]:
    """``(classified, "")`` when the one automatic refresh may run, else ``(None, reason)``.

    The budget is ONE automatic refresh per request, never a loop.  The failure
    is classified through ``runtime_auth_failure_inputs`` -- the same projection
    the finalizer labels with -- so a labelled terminal is never ``not_auth``.
    """

    if str(metadata.get("adapter_id") or "") != "claude_cli":
        return None, RETRY_SKIP_ADAPTER
    if int(metadata.get("claude_auth_retry_count") or 0) >= 1:
        return None, RETRY_SKIP_BUDGET
    classified = classify_runtime_auth_failure(**runtime_auth_failure_inputs(failure))
    if classified is None:
        return None, RETRY_SKIP_NOT_AUTH
    argv = metadata.get("worker_argv")
    if not isinstance(argv, list) or not all(isinstance(v, str) and v for v in argv):
        return None, RETRY_SKIP_ARGV
    if not str(metadata.get("worker_cwd") or "").strip():
        return None, RETRY_SKIP_CWD
    return classified, ""


def record_retry_skip(
    metadata_path: Path,
    metadata: dict[str, Any],
    reason: str,
    write_json: Any,
) -> None:
    """Name why the automatic auth refresh did not run, on disk and in memory.

    The in-memory ``metadata`` is the finalizer's own dict, so the terminal
    event it builds carries the same reason (``retry_skip_stamp``).  The caller
    passes its own owner-only JSON writer; a write that fails is named beside
    the reason, never swallowed.
    """

    metadata[RETRY_SKIPPED_KEY] = reason
    try:
        write_json(metadata_path, metadata)
    except OSError as exc:
        metadata[RETRY_SKIP_PERSIST_ERROR_KEY] = type(exc).__name__


def retry_skip_stamp(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """The terminal-event fields naming a declined auth refresh, else nothing."""

    reason = metadata.get(RETRY_SKIPPED_KEY)
    if not isinstance(reason, str) or not reason:
        return {}
    stamp: dict[str, Any] = {RETRY_SKIPPED_KEY: reason}
    persist_error = metadata.get(RETRY_SKIP_PERSIST_ERROR_KEY)
    if isinstance(persist_error, str) and persist_error:
        stamp[RETRY_SKIP_PERSIST_ERROR_KEY] = persist_error
    return stamp


def _clear_persisted_runtime_failure(path: str) -> None:
    state_path = _failure_state_path()
    try:
        raw = state_path.read_bytes()
    except OSError:
        return
    if len(raw) > MAX_FAILURE_STATE_BYTES:
        return
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return
    if payload.get("executable_sha256") != _executable_identity(path):
        return
    try:
        state_path.unlink(missing_ok=True)
    except OSError:
        pass


def _persist_runtime_failure(path: str, http_status: int, session_hash: str) -> None:
    """Persist only non-secret circuit metadata across MCP/runtime reloads."""

    state_path = _failure_state_path()
    temporary = state_path.with_name(
        f".{state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    payload = {
        "schema_id": "aiworkhub.claude_auth_failure.v1",
        "executable_sha256": _executable_identity(path),
        "observed_at": time.time(),
        "http_status": http_status,
        "session_id_sha256": session_hash,
    }
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            state_path.parent.chmod(0o700)
        except OSError:
            pass
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, state_path)
        try:
            state_path.chmod(0o600)
        except OSError:
            pass
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _persisted_runtime_failure(path: str) -> tuple[int, float, str] | None:
    state_path = _failure_state_path()
    try:
        raw = state_path.read_bytes()
    except OSError:
        return None
    if len(raw) > MAX_FAILURE_STATE_BYTES:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
        observed_at = float(payload["observed_at"])
        http_status = payload["http_status"]
        session_hash = payload["session_id_sha256"]
    except (KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if payload.get("schema_id") != "aiworkhub.claude_auth_failure.v1":
        return None
    if payload.get("executable_sha256") != _executable_identity(path):
        return None
    age = time.time() - observed_at
    if age < 0 or age >= RUNTIME_AUTH_FAILURE_TTL_SECONDS:
        try:
            state_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    if type(http_status) is not int or http_status != 401:
        return None
    if not isinstance(session_hash, str) or not session_hash:
        return None
    if (
        len(session_hash.encode("utf-8", errors="surrogatepass"))
        > MAX_SESSION_ID_HASH_BYTES
    ):
        return None
    return http_status, age, session_hash


def _is_editor_launcher(path: str) -> bool:
    """Reject editor CLIs before appending Claude-specific subcommands.

    Running ``code auth status --json`` makes VS Code interpret ``auth`` and
    ``status`` as files.  A stale override or host PATH collision must fail
    closed instead of repeatedly opening empty editor buffers.
    """

    name = Path(path).name.casefold()
    for suffix in (".exe", ".cmd", ".bat", ".ps1", ".sh"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name in _EDITOR_LAUNCHER_NAMES


def _status_probe_unavailable(
    path: str, failure: str, attempts: list[dict[str, Any]]
) -> dict[str, Any]:
    """The probe could not run at all: fail closed and never cache it."""

    return {
        "ok": False,
        "authenticated": False,
        "launchable": False,
        "status": "auth_status_unavailable",
        "blocker_reason": f"claude_auth_status_failed:{failure}",
        "cache_hit": False,
        "executable_path": path,
        "probe_attempts": attempts,
    }


def _status_probe_transient(path: str, attempts: list[dict[str, Any]]) -> dict[str, Any]:
    """Every bounded attempt timed out: the login state is unknown, not absent.

    Unknown never maps to launchable, but it is reported as a transient probe
    condition with a retry hint instead of an authentication failure.
    """

    return {
        "ok": False,
        "authenticated": False,
        "launchable": False,
        "status": "auth_status_transient",
        "transient": True,
        "blocker_reason": "claude_auth_status_transient:TimeoutExpired",
        "retry_after_seconds": STATUS_TRANSIENT_RETRY_AFTER_SECONDS,
        "cache_hit": False,
        "executable_path": path,
        "probe_attempts": attempts,
    }


def _record_probe_latency(path: str, seconds: float) -> None:
    with _lock:
        samples = _probe_latencies.pop(path, None)
        if samples is None:
            samples = deque(maxlen=STATUS_LATENCY_SAMPLES)
        samples.append(max(0.0, float(seconds)))
        # Re-insert as most recent; evict the least recently probed executable.
        _probe_latencies[path] = samples
        while len(_probe_latencies) > MAX_PROBE_LATENCY_PATHS:
            _probe_latencies.pop(next(iter(_probe_latencies)))


def status_probe_timeouts(path: str) -> tuple[float, float]:
    """Return the (first, retry) probe bounds derived from measured latency.

    The first bound is ``STATUS_LATENCY_HEADROOM`` times the slowest recently
    completed probe, never below ``STATUS_TIMEOUT_FLOOR_SECONDS`` and never
    above ``STATUS_TIMEOUT_CEILING_SECONDS``; the retry doubles it within the
    same ceiling.
    """

    with _lock:
        samples = tuple(_probe_latencies.get(path, ()))
    observed = max(samples, default=0.0)
    first = min(
        STATUS_TIMEOUT_CEILING_SECONDS,
        max(STATUS_TIMEOUT_FLOOR_SECONDS, STATUS_LATENCY_HEADROOM * observed),
    )
    return first, min(STATUS_TIMEOUT_CEILING_SECONDS, 2.0 * first)


def _probe_auth_status(
    path: str, timeouts: tuple[float, float] | None = None
) -> dict[str, Any]:
    """Run Claude's bounded local status probe without changing failure circuits.

    The CLI's status call is I/O and scheduler bound: on a loaded host it was
    measured at 8.7 s wall for 0.18 s CPU. The bounds therefore come from
    ``status_probe_timeouts``; a timeout is retried once after a short backoff
    with a longer bound, and if every attempt times out the result is
    *transient*, never an authentication failure. Each attempt's timeout and
    elapsed wall time are reported so a remaining failure is measurable.
    """

    attempts: list[dict[str, Any]] = []
    completed = None
    bounds = status_probe_timeouts(path) if timeouts is None else timeouts
    for index, timeout in enumerate(bounds):
        if index:
            time.sleep(STATUS_RETRY_BACKOFF_SECONDS)
        started = time.monotonic()
        try:
            completed = subprocess.run(
                [path, "auth", "status", "--json"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            failure = type(exc).__name__
            attempts.append(
                {
                    "timeout_seconds": timeout,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "outcome": failure,
                }
            )
            if isinstance(exc, subprocess.TimeoutExpired):
                continue
            return _status_probe_unavailable(path, failure, attempts)
        _record_probe_latency(path, time.monotonic() - started)
        break
    if completed is None:
        return _status_probe_transient(path, attempts)
    stdout = bytes(completed.stdout or b"")[:MAX_STATUS_BYTES]
    try:
        payload = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = {}
    logged_in = bool(isinstance(payload, dict) and payload.get("loggedIn"))
    method = (
        str(payload.get("authMethod") or "")[:80]
        if isinstance(payload, dict)
        else ""
    )
    subscription = (
        str(payload.get("subscriptionType") or "")[:80]
        if isinstance(payload, dict)
        else ""
    )
    launchable = completed.returncode == 0 and logged_in
    return {
        "ok": completed.returncode == 0,
        "authenticated": logged_in,
        "launchable": launchable,
        "status": "ready" if launchable else "authentication_required",
        "auth_method": method,
        "subscription_type": subscription,
        "blocker_reason": "" if launchable else "claude_authentication_required",
        "cache_hit": False,
    }


def _status_without_probe(
    executable: str | None, *, force: bool = False
) -> tuple[str, float, dict[str, Any] | None]:
    """Return (path, checked at, the status when it needs no CLI process)."""

    resolved = executable or shutil.which("claude") or ""
    if not resolved:
        return "", 0.0, {
            "ok": False,
            "authenticated": False,
            "launchable": False,
            "status": "not_installed",
            "blocker_reason": "claude_executable_not_found",
        }
    try:
        path = str(Path(resolved).resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return "", 0.0, {
            "ok": False,
            "authenticated": False,
            "launchable": False,
            "status": "not_installed",
            "blocker_reason": "claude_executable_invalid",
        }
    if _is_editor_launcher(str(resolved)) or _is_editor_launcher(path):
        return path, 0.0, {
            "ok": False,
            "authenticated": False,
            "launchable": False,
            "status": "not_installed",
            "blocker_reason": "claude_executable_is_editor_launcher",
        }
    now = time.monotonic()
    with _lock:
        runtime_failure = _runtime_failures.get(path)
        if runtime_failure is not None:
            observed_at, http_status, _session_hash = runtime_failure
            if now - observed_at < RUNTIME_AUTH_FAILURE_TTL_SECONDS:
                return path, now, {
                    "ok": False,
                    "authenticated": False,
                    "launchable": False,
                    "status": "authentication_expired",
                    "blocker_reason": RUNTIME_AUTH_FAILURE_REASON,
                    "http_status": http_status,
                    "runtime_observed": True,
                    "cache_hit": True,
                }
            _runtime_failures.pop(path, None)
        persisted_failure = None if force else _persisted_runtime_failure(path)
        if persisted_failure is not None:
            http_status, _age, _session_hash = persisted_failure
            return path, now, {
                "ok": False,
                "authenticated": False,
                "launchable": False,
                "status": "authentication_expired",
                "blocker_reason": RUNTIME_AUTH_FAILURE_REASON,
                "http_status": http_status,
                "runtime_observed": True,
                "cache_hit": True,
                "persisted_runtime_observation": True,
            }
        # Only a launchable result is ever cached; within the refresh window it
        # is served without re-probing.
        cached = _cache.get(path)
        if (
            not force
            and cached is not None
            and 0 <= now - cached[0] < CACHE_REFRESH_SECONDS
        ):
            return path, now, {**cached[1], "cache_hit": True}
    return path, now, None


def _publish_status(
    path: str, result: dict[str, Any], started: float, finished: float
) -> dict[str, Any]:
    """Apply the cache, circuit and transient-grace rules to a finished probe."""

    with _lock:
        if result.get("launchable") is True:
            _runtime_failures.pop(path, None)
            _clear_persisted_runtime_failure(path)
            _cache[path] = (started, dict(result))
            return result
        cached = _cache.get(path)
        if result.get("transient") is True and cached is not None:
            # A probe that merely timed out says nothing new about the login: a
            # positive observed within the bounded TTL still vouches for it.
            # The cache entry keeps its original timestamp so the TTL bounds
            # how long the fallback can be used.
            age = finished - cached[0]
            if 0 <= age < CACHE_TTL_SECONDS:
                return {
                    **cached[1],
                    "cache_hit": True,
                    "probe_transient": True,
                    "cached_age_seconds": round(age, 3),
                    "probe_attempts": list(result.get("probe_attempts") or []),
                }
        # A negative or expired result is never cached and evicts any positive.
        _cache.pop(path, None)
    return result


def auth_status(executable: str | None = None, *, force: bool = False) -> dict[str, Any]:
    path, now, known = _status_without_probe(executable, force=force)
    if known is not None:
        return known
    result = _probe_auth_status(path)
    return _publish_status(path, result, now, time.monotonic())


class PolledProbe:
    """``auth_status`` split around a child process (dashboard reader only).

    The reader resolves the no-process checks and the cache itself; the child
    (this module run with ``-m``) only runs :func:`_probe_auth_status`.
    """

    module = "aiworkhub.claude_auth"

    def __init__(self, executable: str | None) -> None:
        self.key, _checked_at, self.known = _status_without_probe(executable)
        self._timeouts: tuple[float, float] = (0.0, 0.0)

    def child_arguments(self) -> tuple[list[str], float]:
        """The child's arguments, and the longest its own bounds let it run."""

        self._timeouts = status_probe_timeouts(self.key)
        return (
            [self.key, *(repr(bound) for bound in self._timeouts)],
            sum(self._timeouts) + STATUS_RETRY_BACKOFF_SECONDS,
        )

    def publish(
        self, payload: object, failure: str | None, started: float
    ) -> tuple[dict[str, Any], float]:
        """Publish a finished child; return (status, how long it may be shown)."""

        finished = time.monotonic()
        reported = payload.get("result") if isinstance(payload, dict) else None
        if failure == "timeout":
            attempt = {
                "timeout_seconds": sum(self._timeouts),
                "elapsed_seconds": round(finished - started, 3),
                "outcome": "TimeoutExpired",
            }
            result = _status_probe_transient(self.key, [attempt])
        elif (
            failure is None
            and isinstance(reported, dict)
            and isinstance(reported.get("launchable"), bool)
        ):
            result = reported
            elapsed = payload.get("elapsed_seconds") if isinstance(payload, dict) else None
            if isinstance(elapsed, (int, float)) and 0 <= elapsed < float("inf"):
                _record_probe_latency(self.key, elapsed)
        else:
            result = _status_probe_unavailable(
                self.key, f"probe_child_{failure or 'malformed'}", []
            )
        # A non-positive answer known now is newer than whatever the child reports,
        # and publishing a positive would clear a 401 circuit from memory and disk,
        # also while the executable is briefly unresolvable during an update.
        _path, _checked_at, known = _status_without_probe(self.key)
        if known is not None and known.get("launchable") is not True:
            return known, float("inf")
        status = _publish_status(self.key, result, started, finished)
        if status.get("launchable") is True:
            # A positive, or the grace of one, vouches only within its own TTL.
            return status, _cache[self.key][0] + CACHE_TTL_SECONDS
        return status, float("inf")


def refresh_subscription_session_for_retry(
    executable: str | None = None,
) -> dict[str, Any]:
    """Ask the host CLI to refresh OAuth before copying credentials to a worker.

    This deliberately bypasses cached/persisted failure circuits, but it does
    not clear them. Only a successful retried provider request may do that.
    """

    resolved = executable or shutil.which("claude") or ""
    if not resolved:
        return {
            "ok": False,
            "authenticated": False,
            "launchable": False,
            "status": "not_installed",
            "blocker_reason": "claude_executable_not_found",
        }
    try:
        path = str(Path(resolved).resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return {
            "ok": False,
            "authenticated": False,
            "launchable": False,
            "status": "not_installed",
            "blocker_reason": "claude_executable_invalid",
        }
    if _is_editor_launcher(str(resolved)) or _is_editor_launcher(path):
        return {
            "ok": False,
            "authenticated": False,
            "launchable": False,
            "status": "not_installed",
            "blocker_reason": "claude_executable_is_editor_launcher",
        }
    return _probe_auth_status(path)


def record_runtime_auth_failure(
    executable: str | None = None,
    *,
    http_status: object = 401,
    error_code: object = "authentication_failed",
    session_id: object = "",
) -> bool:
    """Temporarily trip Claude readiness after an authoritative live 401.

    ``claude auth status`` reports the presence of a local login, not whether
    its OAuth access token can still complete a provider request.  The worker
    result stream is the stronger authority when it supplies the exact bounded
    non-secret failure receipt. Keep the circuit time-bounded and persist only
    hashes, timestamp, and HTTP status so runtime reloads do not erase live
    evidence. AIWorkHub never copies, refreshes, or persists provider
    credentials.
    """

    classified = _classify_runtime_auth_failure(
        http_status=http_status,
        error_code=error_code,
        session_id=session_id,
    )
    if classified is None:
        return False

    resolved = executable or shutil.which("claude") or ""
    if not resolved:
        return False
    try:
        path = str(Path(resolved).resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return False
    status, session_hash = classified
    with _lock:
        _cache.pop(path, None)
        _runtime_failures[path] = (time.monotonic(), status, session_hash)
    _persist_runtime_failure(path, status, session_hash)
    return True


def clear_runtime_auth_failure(executable: str | None = None) -> bool:
    resolved = executable or shutil.which("claude") or ""
    if not resolved:
        return False
    try:
        path = str(Path(resolved).resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return False
    with _lock:
        _runtime_failures.pop(path, None)
        _cache.pop(path, None)
    _clear_persisted_runtime_failure(path)
    return True


def invalidate() -> None:
    with _lock:
        _cache.clear()
        _runtime_failures.clear()
        _probe_latencies.clear()


__all__ = [
    "auth_status",
    "classify_runtime_auth_failure",
    "clear_runtime_auth_failure",
    "invalidate",
    "refresh_subscription_session_for_retry",
    "record_runtime_auth_failure",
    "status_probe_timeouts",
]


def _probe_child_main(argv: list[str]) -> int:
    """The dashboard reader's probe child: ``<cwd> <path> <first> <retry>``.

    Writes only the sanitized probe result and how long a completed probe
    took; the parent owns every cache, circuit and latency sample.
    """

    try:
        cwd, path, first, retry = argv
        timeouts = (float(first), float(retry))
        os.chdir(cwd)
    except (OSError, ValueError):
        return 2
    if not all(0 < bound <= STATUS_TIMEOUT_CEILING_SECONDS for bound in timeouts):
        return 2
    result = _probe_auth_status(path, timeouts)
    samples = _probe_latencies.get(path)
    elapsed = samples[-1] if samples else None
    sys.stdout.write(json.dumps({"result": result, "elapsed_seconds": elapsed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(_probe_child_main(sys.argv[1:]))
