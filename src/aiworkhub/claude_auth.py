"""Bounded, non-secret preflight for the first-party Claude subscription CLI.

Claude Code's subscription session is distinct from Copilot/VS Code Language
Model authorization.  AIWorkHub never copies either credential.  It asks the
installed CLI for its redacted status, caches the result briefly, and blocks a
launch before task claim when the subscription session is not usable.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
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
# NF-2026-01183: a CLAUDE_CODE_OAUTH_TOKEN in the host environment is passed
# through to the claude_cli worker.  When the provider rejects THAT token (for
# example 403 oauth_not_allowed_for_organization) while the host's own login is
# valid, the failure is the env token's, not the session's.  It is typed
# separately, retried once with the passthrough dropped, and remembered only by
# a sha256 prefix of the token -- never its value -- until the token changes.
ENV_OAUTH_TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
ENV_OAUTH_TOKEN_REJECTED_REASON = "claude_env_oauth_token_rejected"
ENV_OAUTH_TOKEN_DROPPED_KEY = "env_oauth_token_dropped"
ENV_OAUTH_TOKEN_DIGEST_KEY = "env_oauth_token_sha256_prefix"
ENV_OAUTH_TOKEN_DIGEST_CHARS = 16
ENV_OAUTH_REJECTION_SCHEMA_ID = "aiworkhub.claude_env_oauth_rejection.v1"
_ENV_OAUTH_REJECTION_STATUSES = frozenset({401, 403})
_ENV_OAUTH_REJECTION_CODES = frozenset(
    {
        "oauth_not_allowed_for_organization",
        "authentication_failed",
        "unauthorized",
        "invalid_api_key",
    }
)

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_runtime_failures: dict[str, tuple[float, int, str]] = {}
# At most one entry: the digest prefix of the last rejected env token -> status.
_env_oauth_rejections: dict[str, int] = {}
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


def env_oauth_token_digest(token: object) -> str:
    """The bounded sha256 prefix that names an env token -- never its value."""

    if not isinstance(token, str) or not token.strip():
        return ""
    digest = hashlib.sha256(token.encode("utf-8", errors="surrogatepass")).hexdigest()
    return digest[:ENV_OAUTH_TOKEN_DIGEST_CHARS]


def classify_env_oauth_token_rejection(
    *,
    http_status: object,
    error_code: object,
    session_id: object,
    env_token: object = None,
) -> dict[str, Any] | None:
    """Type a 401/403 auth rejection while the env OAuth token was passed through.

    ``env_token`` defaults to the coordinator's own ``CLAUDE_CODE_OAUTH_TOKEN``
    -- the exact value ``sanitized_env`` passes to a ``claude_cli`` worker.  No
    token, a non-auth status or an unrecognised code is never this class.
    """

    digest = env_oauth_token_digest(
        os.environ.get(ENV_OAUTH_TOKEN_VAR) if env_token is None else env_token
    )
    if not digest:
        return None
    if type(http_status) is not int or http_status not in _ENV_OAUTH_REJECTION_STATUSES:
        return None
    code = error_code.strip().lower() if isinstance(error_code, str) else ""
    if code not in _ENV_OAUTH_REJECTION_CODES:
        return None
    session_hash = (
        _session_identity(session_id)[:MAX_SESSION_ID_HASH_BYTES]
        if isinstance(session_id, str) and session_id
        else ""
    )
    return {
        "reason": ENV_OAUTH_TOKEN_REJECTED_REASON,
        "http_status": http_status,
        "error_code": code,
        "session_id_sha256": session_hash,
        ENV_OAUTH_TOKEN_DIGEST_KEY: digest,
    }


def _env_oauth_state_path() -> Path:
    return _failure_state_path().with_name("claude_env_oauth_rejected.json")


def _env_oauth_rejection_locked(token: object) -> tuple[int, str] | None:
    """``(http_status, digest)`` when the CURRENT env token is the rejected one.

    The caller holds ``_lock``.  A record naming a different digest means the
    token changed, so it is dropped from memory and disk.
    """

    digest = env_oauth_token_digest(token)
    if not digest:
        return None
    known = _env_oauth_rejections.get(digest)
    if known is not None:
        return known, digest
    state_path = _env_oauth_state_path()
    try:
        raw = state_path.read_bytes()
    except OSError:
        return None
    if len(raw) > MAX_FAILURE_STATE_BYTES:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_id") != ENV_OAUTH_REJECTION_SCHEMA_ID:
        return None
    if payload.get(ENV_OAUTH_TOKEN_DIGEST_KEY) != digest:
        _env_oauth_rejections.clear()
        try:
            state_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    status = payload.get("http_status")
    if type(status) is not int or status not in _ENV_OAUTH_REJECTION_STATUSES:
        return None
    _env_oauth_rejections.clear()
    _env_oauth_rejections[digest] = status
    return status, digest


def record_env_oauth_token_rejection(classified: Mapping[str, Any]) -> bool:
    """Close the env-token lane for this token digest, in memory and on disk.

    Only the digest prefix, status and time are stored -- never the token.
    """

    digest = classified.get(ENV_OAUTH_TOKEN_DIGEST_KEY)
    status = classified.get("http_status")
    if (
        classified.get("reason") != ENV_OAUTH_TOKEN_REJECTED_REASON
        or not isinstance(digest, str)
        or len(digest) != ENV_OAUTH_TOKEN_DIGEST_CHARS
        or type(status) is not int
        or status not in _ENV_OAUTH_REJECTION_STATUSES
    ):
        return False
    with _lock:
        _cache.clear()
        _env_oauth_rejections.clear()
        _env_oauth_rejections[digest] = status
    _write_owner_only_state(
        _env_oauth_state_path(),
        {
            "schema_id": ENV_OAUTH_REJECTION_SCHEMA_ID,
            "observed_at": time.time(),
            "http_status": status,
            ENV_OAUTH_TOKEN_DIGEST_KEY: digest,
        },
    )
    return True


def env_oauth_rejection_active(env_token: object = None) -> bool:
    """Whether the current env token (or ``env_token``) is a recorded rejection."""

    token = os.environ.get(ENV_OAUTH_TOKEN_VAR) if env_token is None else env_token
    with _lock:
        return _env_oauth_rejection_locked(token) is not None


def env_oauth_retry_evidence(classified: Mapping[str, Any]) -> dict[str, Any]:
    """The retry-evidence fields naming a dropped env-token passthrough, else ``{}``."""

    if classified.get("reason") != ENV_OAUTH_TOKEN_REJECTED_REASON:
        return {}
    return {
        ENV_OAUTH_TOKEN_DROPPED_KEY: True,
        ENV_OAUTH_TOKEN_DIGEST_KEY: str(classified.get(ENV_OAUTH_TOKEN_DIGEST_KEY) or ""),
    }


def env_oauth_token_terminal(
    metadata: Mapping[str, Any],
    failure: Mapping[str, Any],
    *,
    env_token: object = None,
) -> dict[str, Any] | None:
    """The typed, recorded env-token terminal for this failure, else ``None``.

    A first rejection whose one retry did not run, and a 401/403 failure of
    the retry that already dropped the passthrough, both end here: terminal
    with ``claude_env_oauth_token_rejected``, never another relaunch.
    """

    if str(metadata.get("adapter_id") or "") != "claude_cli":
        return None
    classified = classify_env_oauth_token_rejection(
        **runtime_auth_failure_inputs(failure), env_token=env_token
    )
    if classified is not None:
        record_env_oauth_token_rejection(classified)
        return classified
    retry = metadata.get("claude_auth_retry")
    if (
        isinstance(retry, Mapping)
        and retry.get(ENV_OAUTH_TOKEN_DROPPED_KEY) is True
        # Only an auth-shaped failure of the token-less retry is this class: a
        # 429 or a model rejection keeps its own, non-credential reason.
        and failure.get("http_status") in _ENV_OAUTH_REJECTION_STATUSES
    ):
        return {
            "reason": ENV_OAUTH_TOKEN_REJECTED_REASON,
            "http_status": failure.get("http_status"),
            ENV_OAUTH_TOKEN_DIGEST_KEY: str(retry.get(ENV_OAUTH_TOKEN_DIGEST_KEY) or ""),
            "retry_exhausted": True,
        }
    return None


# The typed auth terminals the finalizer keeps as the blocker reason instead of
# the provider's raw refusal text: the session-refresh circuit's verdict and the
# NF-2026-01183 env-token rejection (a refused passthrough, or the one retry
# that dropped it failing too -- terminal, and the lane closed by digest).
TYPED_AUTH_FAILURE_REASONS = frozenset(
    {RUNTIME_AUTH_FAILURE_REASON, ENV_OAUTH_TOKEN_REJECTED_REASON}
)


def drop_rejected_env_token(
    launch_env: dict[str, str], retry_evidence: Mapping[str, Any]
) -> None:
    """Drop the env OAuth passthrough from the one relaunch that retries without it.

    NF-2026-01183: when the retry evidence names a rejected env token, that
    single relaunch runs on the host login, so ``CLAUDE_CODE_OAUTH_TOKEN`` is
    removed from its environment.  Any other retry keeps the env unchanged.
    """

    if retry_evidence.get(ENV_OAUTH_TOKEN_DROPPED_KEY) is True:
        launch_env.pop(ENV_OAUTH_TOKEN_VAR, None)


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
    # NF-2026-01183: with the env token passed through, an auth rejection is
    # the token's -- the one retry then drops the passthrough instead.
    classified = classify_env_oauth_token_rejection(
        **runtime_auth_failure_inputs(failure)
    ) or classify_runtime_auth_failure(**runtime_auth_failure_inputs(failure))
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

    _write_owner_only_state(
        _failure_state_path(),
        {
            "schema_id": "aiworkhub.claude_auth_failure.v1",
            "executable_sha256": _executable_identity(path),
            "observed_at": time.time(),
            "http_status": http_status,
            "session_id_sha256": session_hash,
        },
    )


def _write_owner_only_state(state_path: Path, payload: dict[str, Any]) -> None:
    """Atomically replace one small owner-only JSON state file; OSError is absorbed."""

    from .platform_io import atomic_replace  # lazy: stdlib-only at import time

    temporary = state_path.with_name(
        f".{state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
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
        atomic_replace(temporary, state_path)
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


def _resolved_executable(executable: str | None) -> tuple[str, dict[str, Any] | None]:
    """Return (resolved CLI path, the status refusing it when it is unusable)."""

    resolved = executable or shutil.which("claude") or ""
    if not resolved:
        return "", {
            "ok": False,
            "authenticated": False,
            "launchable": False,
            "status": "not_installed",
            "blocker_reason": "claude_executable_not_found",
        }
    try:
        path = str(Path(resolved).resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return "", {
            "ok": False,
            "authenticated": False,
            "launchable": False,
            "status": "not_installed",
            "blocker_reason": "claude_executable_invalid",
        }
    if _is_editor_launcher(str(resolved)) or _is_editor_launcher(path):
        return path, {
            "ok": False,
            "authenticated": False,
            "launchable": False,
            "status": "not_installed",
            "blocker_reason": "claude_executable_is_editor_launcher",
        }
    return path, None


def _status_without_probe(
    executable: str | None, *, force: bool = False
) -> tuple[str, float, dict[str, Any] | None]:
    """Return (path, checked at, the status when it needs no CLI process)."""

    path, refusal = _resolved_executable(executable)
    if refusal is not None:
        return path, 0.0, refusal
    now = time.monotonic()
    with _lock:
        # NF-2026-01183: a rejected env token keeps the lane closed until the
        # token changes; no TTL, keyed by the token digest only.
        env_rejection = _env_oauth_rejection_locked(os.environ.get(ENV_OAUTH_TOKEN_VAR))
        if env_rejection is not None:
            env_status, env_digest = env_rejection
            return path, now, {
                "ok": False,
                "authenticated": False,
                "launchable": False,
                "status": "authentication_rejected",
                "blocker_reason": ENV_OAUTH_TOKEN_REJECTED_REASON,
                "http_status": env_status,
                ENV_OAUTH_TOKEN_DIGEST_KEY: env_digest,
                "runtime_observed": True,
                "cache_hit": True,
            }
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


# NF-2026-02622: a host probe a minute after a failed launch succeeded, so one
# not-launchable answer is not yet a verdict.  The refresh re-probes with a
# bounded backoff (at most REFRESH_REPROBE_MAX_PROBES probes, none started once
# the next wait would pass REFRESH_REPROBE_DEADLINE_SECONDS) and concurrent
# refreshes take turns on one lock file under ``<repo>/.aiworkhub/runtime`` so
# parallel launches never race the same refresh token.
REFRESH_REPROBE_MAX_PROBES = 3
REFRESH_REPROBE_BACKOFF_SECONDS = (5.0, 15.0)
REFRESH_REPROBE_DEADLINE_SECONDS = 60.0
REFRESH_LOCK_FILENAME = "claude_auth_refresh.lock"
REFRESH_LOCK_TIMEOUT_REASON = "claude_auth_refresh_lock_timeout"
REFRESH_LOCK_UNAVAILABLE_REASON = "claude_auth_refresh_lock_unavailable"
# No repository known: only this process can be serialized; named, never silent.
REFRESH_LOCK_PROCESS_LOCAL = "process_local_no_repo"
REFRESH_LOCK_REPO = "repo_runtime_lock"
_refresh_thread_lock = threading.Lock()


class _RefreshLockDeclined(Exception):
    """The refresh lock could not be taken; ``reason`` is the named cause."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@contextlib.contextmanager
def _refresh_serialized(repo: Path | None) -> Iterator[str]:
    """Serialize one refresh against every other launch of this repository.

    With a repository known the lock is ``<repo>/.aiworkhub/runtime/
    claude_auth_refresh.lock`` (never outside the repository); without one only
    threads of this process take turns.  A lock that cannot be taken in the
    shared bounded wait declines with a named reason instead of refreshing
    unserialized.
    """

    if repo is None:
        with _refresh_thread_lock:
            yield REFRESH_LOCK_PROCESS_LOCAL
        return
    from . import platform_io, runtime_temp

    fd: int | None = None
    try:
        lock_dir = runtime_temp.repo_runtime_dir(repo)
        lock_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(
            str(lock_dir / REFRESH_LOCK_FILENAME),
            os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0),
            0o600,
        )
        platform_io.lock_fd(fd, blocking=True)
    except platform_io.AdvisoryLockTimeout as exc:
        if fd is not None:
            os.close(fd)
        raise _RefreshLockDeclined(REFRESH_LOCK_TIMEOUT_REASON) from exc
    except (OSError, runtime_temp.RuntimeTempError) as exc:
        if fd is not None:
            os.close(fd)
        raise _RefreshLockDeclined(
            f"{REFRESH_LOCK_UNAVAILABLE_REASON}:{type(exc).__name__}"
        ) from exc
    try:
        yield REFRESH_LOCK_REPO
    finally:
        try:
            platform_io.unlock_fd(fd)
        finally:
            os.close(fd)


def _reprobe_until_launchable(
    path: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict[str, Any]:
    """Probe, and re-probe a not-launchable answer within the bounded budget."""

    started = clock()
    attempts = 0
    while True:
        result = _probe_auth_status(path)
        attempts += 1
        if result.get("launchable") is True or attempts >= REFRESH_REPROBE_MAX_PROBES:
            break
        wait = REFRESH_REPROBE_BACKOFF_SECONDS[
            min(attempts - 1, len(REFRESH_REPROBE_BACKOFF_SECONDS) - 1)
        ]
        if clock() - started + wait >= REFRESH_REPROBE_DEADLINE_SECONDS:
            break
        sleep(wait)
    return {**result, "probe_attempts": attempts}


def refresh_subscription_session_for_retry(
    executable: str | None = None,
    *,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Ask the host CLI to refresh OAuth before copying credentials to a worker.

    This deliberately bypasses cached/persisted failure circuits, but it does
    not clear them. Only a successful retried provider request may do that.
    A not-launchable probe is re-probed with a bounded backoff (``sleep`` and
    ``clock`` are injectable and resolved at call time), and the whole refresh
    holds one in-repo lock so concurrent launches serialize.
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
    # Lazy: this module stays stdlib-only at import time.
    from . import runtime_temp

    try:
        with _refresh_serialized(runtime_temp.known_repository()) as lock_state:
            result = _reprobe_until_launchable(
                path,
                sleep if sleep is not None else time.sleep,
                clock if clock is not None else time.monotonic,
            )
    except _RefreshLockDeclined as declined:
        return {
            "ok": False,
            "authenticated": False,
            "launchable": False,
            "status": "refresh_lock_declined",
            "blocker_reason": declined.reason,
        }
    return {**result, "refresh_lock": lock_state}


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


# NF-2026-03205: a worker holds a login copy WITHOUT the refresh token and
# re-reads it after a 401, so the host login is renewed before it lapses --
# once per host, by whichever hub takes the lock -- instead of by each worker
# from its own copy.  ``claude auth status --json`` renews a login with less
# than about 5 minutes left and leaves one with hours left alone (measured
# with CLI 2.1.352).
RENEWAL_LEAD_SECONDS = 300.0
RENEWAL_RETRY_SECONDS = 60.0
RENEWAL_LOCK_FILENAME = "claude_login_renewal.lock"
# Byte 0 of the lock file is the Windows lock byte; the host-wide "no attempt
# before" epoch that an unchanged attempt leaves for every hub follows it.
_RENEWAL_STAMP_OFFSET = 1
_RENEWAL_STAMP_MAX_BYTES = 64
# At most one entry: the lock path -> this process's "no attempt before" epoch.
_renewal_retry_at: dict[str, float] = {}


def _host_login_expiry(login_path: Path) -> tuple[str, float | None]:
    """(reason, epoch seconds) of the host login's ``expiresAt``; never content."""

    from .claude_login_projection import expires_at_epoch, read_host_login

    try:
        raw = read_host_login(login_path)
    except FileNotFoundError:
        return "no_login", None
    except OSError as exc:
        return f"login_unreadable:{type(exc).__name__}", None
    expires = expires_at_epoch(raw)
    return ("", expires) if expires is not None else ("expiry_unknown", None)


def _read_renewal_stamp(fd: int) -> float:
    """The host-wide back-off epoch kept in the held lock file, or 0.0."""

    try:
        os.lseek(fd, _RENEWAL_STAMP_OFFSET, os.SEEK_SET)
        raw = os.read(fd, _RENEWAL_STAMP_MAX_BYTES)
        value = float(raw.strip(b"\x00 \t\r\n").decode("ascii") or "0")
    except (OSError, UnicodeDecodeError, ValueError):
        return 0.0
    # NaN, an infinity or an absurd value reads as no stamp at all.
    return value if 0.0 <= value < 1e12 else 0.0


def _write_renewal_stamp(fd: int, retry_at: float) -> None:
    """Best effort: a stamp that cannot be written only allows an earlier retry."""

    payload = repr(float(retry_at)).encode("ascii")
    with contextlib.suppress(OSError):
        os.lseek(fd, _RENEWAL_STAMP_OFFSET, os.SEEK_SET)
        os.write(fd, payload)
        os.ftruncate(fd, _RENEWAL_STAMP_OFFSET + len(payload))


def _backing_off(retry_at: float, now: float) -> bool:
    """False past ``retry_at``, or when it lies further ahead than one back-off.

    A clock set back leaves such a stamp; believing it would stop every hub's
    renewal until the clock catches up.
    """

    return now < retry_at <= now + RENEWAL_RETRY_SECONDS


def _renew_under_lock(
    fd: int,
    login_path: Path,
    probe: Callable[[str], object],
    clock: Callable[[], float],
    executable: str | None,
) -> tuple[dict[str, str], float]:
    """One pass with the host lock held: (outcome, this hub's back-off epoch)."""

    stamp = _read_renewal_stamp(fd)
    if _backing_off(stamp, clock()):
        # Another hub's attempt changed nothing; its back-off holds here too.
        return {"state": "skipped", "reason": "renewal_backoff"}, stamp
    reason, before = _host_login_expiry(login_path)
    if before is None:
        return {"state": "skipped", "reason": reason}, 0.0
    if before - clock() > RENEWAL_LEAD_SECONDS:
        # Renewed meanwhile, by another hub or by a CLI.
        return {"state": "skipped", "reason": "not_due"}, 0.0
    path, refusal = _resolved_executable(executable)
    if refusal is not None:
        # Not an attempt: only this hub waits, the stamp stays for the others.
        blocker = str(refusal.get("blocker_reason") or "")
        return (
            {"state": "skipped", "reason": f"probe_not_run:{blocker}"},
            clock() + RENEWAL_RETRY_SECONDS,
        )
    outcome = {"state": "attempted", "reason": "expiry_unchanged"}
    try:
        probe(path)
    except Exception as exc:  # noqa: BLE001 - retried after the back-off
        outcome = {"state": "attempted", "reason": f"probe_failed:{type(exc).__name__}"}
    _after_reason, after = _host_login_expiry(login_path)
    if after is not None and after > before:
        return {"state": "renewed", "reason": "expiry_extended"}, 0.0
    retry_at = clock() + RENEWAL_RETRY_SECONDS
    _write_renewal_stamp(fd, retry_at)
    return outcome, retry_at


def _renew_host_login(
    login_path: Path,
    lock_path: Path | None,
    probe: Callable[[str], object],
    clock: Callable[[], float],
    executable: str | None,
) -> dict[str, str]:
    lock = (
        Path(lock_path)
        if lock_path is not None
        else _failure_state_path().with_name(RENEWAL_LOCK_FILENAME)
    )
    key = str(lock)
    with _lock:
        retry_at = _renewal_retry_at.get(key, 0.0)
    if _backing_off(retry_at, clock()):
        return {"state": "skipped", "reason": "renewal_backoff"}
    reason, expires = _host_login_expiry(login_path)
    if expires is None:
        return {"state": "skipped", "reason": reason}
    if expires - clock() > RENEWAL_LEAD_SECONDS:
        return {"state": "skipped", "reason": "not_due"}
    from . import platform_io

    try:
        fd = platform_io.open_lock_file(lock)
    except OSError as exc:
        return {"state": "skipped", "reason": f"lock_unavailable:{type(exc).__name__}"}
    try:
        try:
            platform_io.lock_fd(fd, blocking=False)
        except OSError as exc:
            # The contended spellings are platform_io's own, per platform.
            contended = (
                platform_io._WINDOWS_LOCK_CONTENDED_ERRNOS
                if platform_io.is_windows()
                else platform_io._POSIX_LOCK_CONTENDED_ERRNOS
            )
            if exc.errno in contended:
                return {"state": "skipped", "reason": "lock_busy"}
            return {"state": "skipped", "reason": f"lock_unavailable:{type(exc).__name__}"}
        try:
            outcome, retry_at = _renew_under_lock(fd, login_path, probe, clock, executable)
        finally:
            platform_io.unlock_fd(fd)
    finally:
        os.close(fd)
    if retry_at:
        with _lock:
            _renewal_retry_at.clear()
            _renewal_retry_at[key] = retry_at
    return outcome


def renew_host_login_if_due(
    login_path: Path,
    *,
    lock_path: Path | None = None,
    probe: Callable[[str], object] | None = None,
    clock: Callable[[], float] = time.time,
    executable: str | None = None,
) -> dict[str, str]:
    """NF-2026-03205: renew the host Claude login once when it is about to lapse.

    Due means ``expiresAt`` is less than ``RENEWAL_LEAD_SECONDS`` away or
    already past.  A due login takes the host-wide NON-blocking lock beside
    the failure state file, re-reads ``expiresAt`` and, when still due, runs
    the bounded status probe exactly once; the CLI renews the login itself.
    An attempt that did not move ``expiresAt`` holds every hub on this host
    off for ``RENEWAL_RETRY_SECONDS``.  No login, a login not due, a busy lock
    or a back-off costs at most one read of the login and starts no process.

    Returns only ``state`` and a short ``reason``.  Never raises, never marks
    the login rejected and never touches the launch cache or its circuit.
    """

    try:
        return _renew_host_login(
            login_path, lock_path, probe or _probe_auth_status, clock, executable
        )
    except Exception as exc:  # noqa: BLE001 - the reconciler scan never sees it
        return {"state": "skipped", "reason": f"renewal_failed:{type(exc).__name__}"}


def invalidate() -> None:
    with _lock:
        _cache.clear()
        _runtime_failures.clear()
        _probe_latencies.clear()
        _env_oauth_rejections.clear()
        _renewal_retry_at.clear()


__all__ = [
    "auth_status",
    "classify_env_oauth_token_rejection",
    "classify_runtime_auth_failure",
    "env_oauth_rejection_active",
    "env_oauth_token_digest",
    "env_oauth_token_terminal",
    "record_env_oauth_token_rejection",
    "clear_runtime_auth_failure",
    "invalidate",
    "refresh_subscription_session_for_retry",
    "record_runtime_auth_failure",
    "renew_host_login_if_due",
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
