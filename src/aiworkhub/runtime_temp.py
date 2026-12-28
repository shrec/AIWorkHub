"""Repository-owned request-scoped temp authority under ``.aiworkhub/temp``.

This module is the single authority for *disposable* per-request state:
validation exec scratch, per-request HOME/TMPDIR/mypy cache and stdio spools.
Every directory it creates is rooted at ``<repo>/.aiworkhub/temp`` and
namespaced by request identity plus a compact owner manifest carrying the
creating process's PID and Linux start-time, so two repositories and
concurrent instances never share mutable temp state.

Cleanup policy (acceptance boundaries):

* Accepted/promoted and explicitly discarded attempts call
  :func:`dispose_request_temp` immediately.
* Review/rework/validation-failed candidates remain pinned until explicit
  disposition; nothing here deletes them.
* Startup/periodic GC is performed *only* by ``terminal_log_retention`` (the
  sole cleanup authority).  It consumes :func:`identify_dead_owner_dirs`,
  which returns exact dead-owner directories identified by PID/start identity
  and never a live or unknown owner.  This module performs no background GC.

Linux abstract ``AF_UNIX`` sockets remain transport-only; registry/capability/
metadata always live under the repository-local authority, never in shared
system temp.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

# ``worker_supervisor`` runs as a DIRECT SCRIPT, not as a package module, and it
# imports this module through the same fallback below.  In that mode this module
# is itself top-level, so a relative import here fails and takes the supervisor
# down with it - the one process whose job is to stop workers being orphaned.
# Mirror the supervisor's own pattern rather than assuming package context.
try:
    from .platform_io import atomic_replace, is_macos, is_windows, process_is_alive
    from .windows_file_structures import (
        FILETIME,
        FILE_BASIC_INFO,
        FILE_ID_INFO,
        FILE_STANDARD_INFO,
    )
except ImportError:  # direct-script entrypoint (see worker_supervisor)
    from platform_io import (  # type: ignore[no-redef]
        atomic_replace,
        is_macos,
        is_windows,
        process_is_alive,
    )
    from windows_file_structures import (  # type: ignore[no-redef]
        FILETIME,
        FILE_BASIC_INFO,
        FILE_ID_INFO,
        FILE_STANDARD_INFO,
    )

TEMP_RELATIVE_PATH = Path(".aiworkhub/temp")
TEMP_ROOT_ENV = "AIWORKHUB_TEMP_ROOT"
SCHEMA_ID = "aiworkhub.runtime_temp.v1"
OWNER_SCHEMA_ID = "aiworkhub.runtime_temp_owner.v1"
OWNER_MANIFEST_NAME = "owner.json"

WORKER_NAMESPACE = "worker"
VALIDATION_NAMESPACE = "validation"
STDIO_NAMESPACE = "stdio"
_ALLOWED_NAMESPACES = frozenset({WORKER_NAMESPACE, VALIDATION_NAMESPACE, STDIO_NAMESPACE})

# Bounded per-repo retention/quota.  Long-term state is compact manifests and
# hashes; these ceilings are a backstop, not a daily driver.
DEFAULT_MAX_DIRS_PER_REPO = 4096
DEFAULT_MAX_BYTES_PER_REPO = 4 * 1024 * 1024 * 1024  # 4 GiB
MAX_MANIFEST_BYTES = 16 * 1024

_NAMESPACE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
# Request ids are coordinator-chosen and include "needfix-NF-...", "union_...",
# and 32-hex terminal ids; keep the contract permissive but bounded.
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,191}$")

# Deterministic request-scoped subdirectories provisioned by this authority.
HOME_SUBDIR = "home"
TMP_SUBDIR = "tmp"
MYPY_CACHE_SUBDIR = "mypy_cache"
STDIO_SUBDIR = "stdio"
_DEFAULT_SUBDIRS = (HOME_SUBDIR, TMP_SUBDIR, MYPY_CACHE_SUBDIR, STDIO_SUBDIR)


class RuntimeTempError(RuntimeError):
    pass


def _default_now_utc() -> datetime:
    return datetime.now(timezone.utc)


# Injectable reference clock. Tests monkeypatch ``now_utc`` (or reassign
# ``_now_func``) to make manifest/retention timestamps deterministic without
# mutating filesystem mtimes. Production uses the real UTC clock.
_now_func: Callable[[], datetime] = _default_now_utc


def now_utc() -> datetime:
    """Current UTC time via the injectable clock."""
    return _now_func()


@dataclass(frozen=True)
class RequestTemp:
    """The request-scoped directory layout owned by this authority."""

    root: Path
    home: Path
    tmp: Path
    mypy_cache: Path
    stdio: Path
    request_id: str
    namespace: str
    repo: Path


def _path_is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _validate_namespace(namespace: str) -> str:
    if namespace not in _ALLOWED_NAMESPACES and not _NAMESPACE_RE.fullmatch(namespace):
        raise RuntimeTempError(f"runtime_temp_namespace_invalid:{namespace}")
    return namespace


def _validate_request_id(request_id: str) -> str:
    if not _REQUEST_ID_RE.fullmatch(request_id):
        raise RuntimeTempError(f"runtime_temp_request_id_invalid:{request_id!r}")
    return request_id


def temp_root(repo: Path | None = None) -> Path:
    """Resolve ``<repo>/.aiworkhub/temp``, symlink/escape fail-closed.

    An explicit ``AIWORKHUB_TEMP_ROOT`` override is authoritative for operator
    pinning; otherwise the repository-owned path is used.  Never returns a
    shared system temp location and never follows a symlink.
    """
    override = os.environ.get(TEMP_ROOT_ENV, "").strip()
    if override:
        root = Path(override).expanduser()
        if root.is_symlink():
            raise RuntimeTempError(f"runtime_temp_root_symlink_forbidden:{root}")
        return root.resolve(strict=False)
    if repo is None:
        raise RuntimeTempError("runtime_temp_root_requires_repository_identity")
    repo = Path(repo).resolve()
    hub = repo / ".aiworkhub"
    raw = hub / "temp"
    if hub.is_symlink() or raw.is_symlink():
        raise RuntimeTempError(f"runtime_temp_root_symlink_forbidden:{raw}")
    return raw


def namespace_root(repo: Path, namespace: str) -> Path:
    return temp_root(repo) / _validate_namespace(namespace)


def request_dir(repo: Path, request_id: str, namespace: str) -> Path:
    return namespace_root(repo, namespace) / _validate_request_id(request_id)


# ── NF-2026-02004: nothing outside the repository once one is known ─────────
# Every production path below resolves under ``<repo>/.aiworkhub`` -- runtime,
# cache or temp -- whenever a repository is known.  A fallback outside it is
# used only when no repository is known, and each one is spelled NO_REPO_* so
# the guard test (tests/test_repo_contained_runtime_nf02004.py) can allow-list
# exactly those.
RUNTIME_RELATIVE_PATH = Path(".aiworkhub/runtime")
CACHE_RELATIVE_PATH = Path(".aiworkhub/cache")
# Short, owner-stamped directories (``<temp>/s/<8 hex>``) for callers whose
# nested paths would otherwise outgrow a path limit.
SHORT_NAMESPACE = "s"
# git refuses a worktree whose ``$GIT_DIR`` path is too long.  Measured on the
# Windows AppContainer validation lane: a 223-char path failed, 189 passed.
GIT_DIR_PATH_LIMIT = 189
PYTEST_BASETEMP_PREFIX = "b"
_MAX_PYTEST_BASETEMPS = 64
# The no-repository exec-scratch candidates (B753); with a repository known,
# ``worker_workspace.provision_validation_exec_scratch`` never probes them.
NO_REPO_EXEC_SCRATCH_ROOTS: tuple[Path, ...] = (
    Path("/dev/shm"),
    Path(tempfile.gettempdir()),
)


def known_repository(repo: Path | str | None = None) -> Path | None:
    """The repository this process serves, or None when none is known.

    An explicit ``repo`` wins; otherwise ``AIWORKHUB_REPO_ROOT`` /
    ``AIWORKHUB_REPO`` or the working directory, each only when it carries
    ``.aiworkhub/project.json``.  Never guesses beyond that.
    """
    if repo is not None:
        return Path(repo).resolve()
    env_repo = (
        os.environ.get("AIWORKHUB_REPO_ROOT", "").strip()
        or os.environ.get("AIWORKHUB_REPO", "").strip()
    )
    candidate = Path(env_repo).expanduser().resolve() if env_repo else Path.cwd().resolve()
    if (candidate / ".aiworkhub" / "project.json").is_file():
        return candidate
    return None


def _repo_owned_dir(repo: Path, relative: Path, parts: tuple[str, ...]) -> Path:
    root = Path(repo).resolve()
    base = root / relative
    for link in (root / ".aiworkhub", base):
        if link.is_symlink():
            raise RuntimeTempError(f"runtime_temp_root_symlink_forbidden:{link}")
    for part in parts:
        if (
            not part
            or part in {".", ".."}
            or any(sep in part for sep in ("/", "\\", ":"))
        ):
            raise RuntimeTempError(f"runtime_temp_component_invalid:{part!r}")
    result = base.joinpath(*parts)
    if os.path.commonpath([str(result), str(base)]) != str(base):
        raise RuntimeTempError(f"runtime_temp_component_invalid:{result}")
    return result


def repo_runtime_dir(repo: Path, *parts: str) -> Path:
    """``<repo>/.aiworkhub/runtime/<parts>``: host runtime state (leases, sideband)."""
    return _repo_owned_dir(repo, RUNTIME_RELATIVE_PATH, parts)


def repo_cache_dir(repo: Path, *parts: str) -> Path:
    """``<repo>/.aiworkhub/cache/<parts>``: rebuildable caches (build scratch)."""
    return _repo_owned_dir(repo, CACHE_RELATIVE_PATH, parts)


def short_temp_dir(repo: Path, request_id: str | None = None) -> Path:
    """Create one fresh, owner-stamped ``<temp>/s/<8 hex>`` directory.

    Exclusive creation: two callers never share one.  The owner manifest lets
    ``terminal_log_retention`` reclaim an orphan once its owner is gone
    (:func:`identify_dead_owner_dirs`); the caller disposes it at its terminal
    state with :func:`dispose_request_temp`.
    """
    parent = namespace_root(repo, SHORT_NAMESPACE)
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if parent.is_symlink() or not parent.resolve().is_dir():
        raise RuntimeTempError(f"runtime_temp_short_root_invalid:{parent}")
    for _attempt in range(8):
        directory = parent.resolve() / secrets.token_hex(4)
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            continue
        write_owner_manifest(directory, request_id or directory.name, Path(repo))
        return directory
    raise RuntimeTempError(f"runtime_temp_short_dir_exhausted:{parent}")


def pytest_basetemp_argv(argv: list[str], scratch: Path | None) -> list[str]:
    """``argv`` plus its own short ``--basetemp`` beneath ``scratch``.

    pytest's default basetemp adds ``pytest-of-<user>/pytest-<N>`` under the
    temp dir; a union-named git worktree a test builds there then passes
    :data:`GIT_DIR_PATH_LIMIT`.  Each command gets the first unused
    ``<scratch>/b``, ``b1`` ...: never a shared basetemp, and the scratch's own
    terminal cleanup removes it.  An argv that already names one, or no
    scratch, is returned unchanged.  Set on argv, not ``PYTEST_ADDOPTS``, so a
    nested pytest never inherits -- and wipes -- its parent's basetemp.
    """
    if scratch is None or any(
        token == "--basetemp" or token.startswith("--basetemp=") for token in argv
    ):
        return list(argv)
    for index in range(_MAX_PYTEST_BASETEMPS):
        leaf = PYTEST_BASETEMP_PREFIX + (str(index) if index else "")
        candidate = Path(scratch) / leaf
        if not os.path.lexists(candidate):
            option = f"--basetemp={candidate}"
            if "--" in argv:
                # Before the first "--": an option after it is a positional.
                split = argv.index("--")
                return [*argv[:split], option, *argv[split:]]
            return [*argv, option]
    return list(argv)


PYTEST_NO_CACHEPROVIDER = "no:cacheprovider"
# Options the cache plugin registers; pytest refuses them when it is disabled.
PYTEST_CACHE_PLUGIN_OPTIONS = frozenset({
    "--lf", "--last-failed", "--lfnf", "--last-failed-no-failures", "--ff", "--failed-first", "--nf",
    "--new-first", "--cache-clear", "--cache-show", "--sw", "--stepwise", "--sw-skip", "--stepwise-skip",
})


def pytest_no_cacheprovider_argv(argv: list[str]) -> list[str]:
    """``argv`` plus ``-p no:cacheprovider`` unless it already disables the plugin.

    The AppContainer lane runs pytest in a tree whose root the container may
    not write; the cache plugin's session-finish ``mkdtemp`` there retried a
    denied directory until ``tempfile.TMP_MAX``.  Only the sandbox lane calls
    this: host argv stays as the card declared it.  The option goes before the
    first ``--`` (after it, it would be a positional) and exactly once.
    """
    split = argv.index("--") if "--" in argv else len(argv)
    head = argv[:split]
    for index, token in enumerate(head):
        if token.split("=", 1)[0] in PYTEST_CACHE_PLUGIN_OPTIONS:
            return list(argv)
        if token == "-p" and index + 1 < len(head) and head[index + 1] == PYTEST_NO_CACHEPROVIDER:
            return list(argv)
        if token == "-p" + PYTEST_NO_CACHEPROVIDER:
            return list(argv)
    return [*head, "-p", PYTEST_NO_CACHEPROVIDER, *argv[split:]]


# NF-2026-02577: pytest reads ``@file`` (one argument per line) since 8.2.
PYTEST_ARGFILE_MIN_VERSION = (8, 2)
PYTEST_ARGFILE_PREFIX = "a"  # distinct from PYTEST_BASETEMP_PREFIX: pytest wipes basetemp
# Spill once the Windows command line passes the CreateProcessW limit minus
# this headroom, and only keep a spilled argv that is back under it.
PYTEST_ARGFILE_HEADROOM = 1024
_MAX_PYTEST_ARGFILES = 64
# pytest options whose value is the NEXT token; it stays in argv beside them.
# Every other ``-``-token is a flag or carries its value (``--x=y``, ``-n4``).
PYTEST_SEPARATE_VALUE_OPTIONS = frozenset({
    "-n", "-p", "-k", "-m", "-c", "-o", "-W", "-r",
    "--basetemp", "--rootdir", "--config-file", "--deselect", "--ignore",
    "--ignore-glob", "--tb", "--maxfail", "--confcutdir", "--durations",
    "--junitxml", "--junit-xml", "--log-level", "--override-ini", "--import-mode",
    "--capture", "--dist", "--numprocesses", "--maxprocesses", "--pythonwarnings",
    "--color", "--cov", "--timeout",
})
_PYTEST_VERSION_RE = re.compile(r"(\d+)\.(\d+)")


def pytest_supports_argfile(version: str) -> bool:
    """True only for a pytest version string at or above 8.2.

    Accepts ``9.1.1`` or a ``pytest 9.1.1`` banner; empty or unparseable input
    is unknown and therefore False (fail closed).
    """
    match = _PYTEST_VERSION_RE.search(str(version or ""))
    if match is None:
        return False
    return (int(match.group(1)), int(match.group(2))) >= PYTEST_ARGFILE_MIN_VERSION


def _pytest_args_start(argv: list[str]) -> int | None:
    """Index of pytest's first own argument: after ``-m pytest`` or a pytest head."""
    for index in range(1, len(argv) - 1):
        if argv[index] == "-m" and argv[index + 1] == "pytest":
            return index + 2
    if argv and Path(argv[0]).stem.lower() in {"pytest", "py.test"}:
        return 1
    return None


def _pytest_positional_indexes(argv: list[str], start: int) -> list[int]:
    """Indexes of the positional pytest args before any ``--``, in order."""
    positional: list[int] = []
    index = start
    while index < len(argv):
        token = argv[index]
        if token == "--":
            break  # everything after it stays where it is
        if token.startswith("-") and token != "-":
            index += 2 if token in PYTEST_SEPARATE_VALUE_OPTIONS else 1
            continue
        positional.append(index)
        index += 1
    return positional


def _windows_command_line_length(argv: list[str]) -> int | None:
    """Length of the CreateProcessW command line for ``argv``; None if unbuildable."""
    try:
        from .windows_appcontainer import build_command_line
    except ImportError:  # direct-script entrypoint (see worker_supervisor)
        from windows_appcontainer import build_command_line  # type: ignore[no-redef]
    try:
        return len(build_command_line(argv))
    except ValueError as exc:
        reason = str(exc)
        if reason.startswith("command_line_too_long:"):
            return int(reason.rsplit(":", 1)[1])
        return None


def _windows_command_line_limit() -> int:
    try:
        from .windows_appcontainer import _MAX_COMMAND_LINE_LENGTH
    except ImportError:  # direct-script entrypoint (see worker_supervisor)
        from windows_appcontainer import _MAX_COMMAND_LINE_LENGTH  # type: ignore[no-redef]
    return int(_MAX_COMMAND_LINE_LENGTH)


def pytest_argfile_argv(
    argv: list[str],
    scratch: Path | None,
    *,
    pytest_version: str | Callable[[], str] = "",
) -> list[str]:
    """``argv`` with its positional pytest args spilled to ``@<scratch>/a.args``.

    Only when the Windows command line for ``argv`` exceeds the CreateProcessW
    limit minus :data:`PYTEST_ARGFILE_HEADROOM`.  The positional (non-option)
    pytest args before any ``--`` are written one per line, in order, to the
    first unused ``<scratch>/a.args``, ``a1.args`` ... and replaced by one
    ``@<absolute path>`` at the first one's position; options and their values
    (:data:`PYTEST_SEPARATE_VALUE_OPTIONS`) stay in argv, in order.

    Unchanged -- no file written -- when the row is under the limit, there is no
    scratch, the pytest version (a string or a lazy callable, evaluated only for
    an over-limit row) is below 8.2 or unknown, a moved arg cannot be one line
    (newline/NUL) or begins with ``@``, or the spilled argv is still over the
    limit: the downstream ``command_line_too_long`` refusal then stands.
    """
    original = list(argv)
    if scratch is None:
        return original
    limit = _windows_command_line_limit() - PYTEST_ARGFILE_HEADROOM
    length = _windows_command_line_length(original)
    if length is None or length <= limit:
        return original
    start = _pytest_args_start(original)
    if start is None:
        return original
    positional = _pytest_positional_indexes(original, start)
    moved = [original[index] for index in positional]
    if not moved or any(
        "\n" in token or "\r" in token or "\x00" in token or token.startswith("@")
        for token in moved
    ):
        return original
    version = pytest_version() if callable(pytest_version) else pytest_version
    if not pytest_supports_argfile(version):
        return original
    root = Path(os.path.abspath(scratch))
    moved_set = set(positional)
    for attempt in range(_MAX_PYTEST_ARGFILES):
        path = root / f"{PYTEST_ARGFILE_PREFIX}{attempt if attempt else ''}.args"
        if os.path.lexists(path):
            continue
        spilled = [
            token
            for index, token in enumerate(original)
            if index not in moved_set or index == positional[0]
        ]
        spilled[positional[0]] = f"@{path}"
        spilled_length = _windows_command_line_length(spilled)
        if spilled_length is None or spilled_length > limit:
            return original
        try:
            with open(path, "x", encoding="utf-8", newline="\n") as handle:
                handle.write("".join(f"{token}\n" for token in moved))
        except FileExistsError:
            continue
        except OSError:
            return original
        return spilled
    return original


def unhomed_child_temp(repo: Path | None) -> Path:
    """TMPDIR for a child given no private HOME (``sanitized_env``'s bubblewrap
    branch).  POSIX: the sandbox's own private ``/tmp``, never a host path.
    Windows: the repository temp root when a repository is known; the system
    temp only in the no-repository case."""
    if not is_windows():
        return Path("/tmp")
    known = known_repository(repo)
    if known is None:
        return Path(tempfile.gettempdir())  # NO_REPO: no repository is known
    root = temp_root(known)
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        pass
    return root


def _proc_stat_starttime(pid: int) -> int | None:
    """Return the Linux ``/proc/<pid>/stat`` starttime (clock ticks), or None."""
    try:
        data = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except OSError:
        return None
    close = data.rfind(")")
    if close < 0:
        return None
    fields = data[close + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        # Field 22 (1-indexed) is starttime; after the parenthesised comm it
        # lands at index 19 of the remaining whitespace-split fields.
        return int(fields[19])
    except (ValueError, IndexError):
        return None


def _libc_with_sysctl() -> Any | None:
    """Return a libc handle exposing ``sysctl``, or None when unavailable."""
    for name in ("libc.dylib", "libSystem.dylib", None):
        try:
            lib = ctypes.CDLL(name, use_errno=True)
        except (OSError, TypeError):
            continue
        if hasattr(lib, "sysctl"):
            return lib
    return None


def _darwin_start_ticks_from_kinfo(raw: bytes) -> int | None:
    """Parse ``kp_proc.p_starttime`` from the head of a ``kinfo_proc`` record.

    ``p_starttime`` is a ``struct timeval`` at offset 0 of ``kinfo_proc`` on
    64-bit Darwin -- it is the leading union member of ``struct extern_proc``:
    an 8-byte little-endian ``tv_sec`` followed by a 4-byte ``tv_usec``.  Only
    this 12-byte prefix is read, so the full, version-sensitive struct layout
    is never depended upon.  Returns microseconds since the epoch, or None when
    the bytes are too short or not a plausible wall-clock time.  Kept as a pure
    function so the byte parsing is testable on any platform.
    """
    if len(raw) < 12:
        return None
    tv_sec = int.from_bytes(raw[0:8], "little", signed=True)
    tv_usec = int.from_bytes(raw[8:12], "little", signed=True)
    if tv_sec <= 0 or not (0 <= tv_usec < 1_000_000):
        return None
    return tv_sec * 1_000_000 + tv_usec


def _darwin_start_ticks(pid: int) -> int | None:
    """Darwin process creation time via ``sysctl kern.proc.pid`` (no /proc).

    Dependency-free: reads ``kp_proc.p_starttime`` straight from the kernel
    through libc's ``sysctl`` with mib ``[CTL_KERN, KERN_PROC, KERN_PROC_PID,
    pid]``.  No third-party module and no subprocess.  Returns None for an
    unknown/dead pid or when the syscall is unavailable, so callers fail
    closed rather than treating an absence as a match.
    """
    libc = _libc_with_sysctl()
    if libc is None:
        return None
    libc.sysctl.restype = ctypes.c_int
    libc.sysctl.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    ctl_kern, kern_proc, kern_proc_pid = 1, 14, 1
    mib = (ctypes.c_int * 4)(ctl_kern, kern_proc, kern_proc_pid, int(pid))
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, 4, None, ctypes.byref(size), None, 0) != 0:
        return None
    if size.value < 12:
        return None
    buf = (ctypes.c_char * size.value)()
    if libc.sysctl(mib, 4, buf, ctypes.byref(size), None, 0) != 0:
        return None
    if size.value < 12:
        return None  # process vanished; the kernel returned an empty record
    return _darwin_start_ticks_from_kinfo(bytes(buf.raw[:12]))


def _windows_start_ticks(pid: int) -> int | None:
    """Windows process creation ``FILETIME`` via ``GetProcessTimes``."""
    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    kernel32.GetProcessTimes.restype = ctypes.c_int
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    creation = FILETIME()
    exit_time = FILETIME()
    kernel = FILETIME()
    user = FILETIME()
    try:
        ok = kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
        if not ok:
            return None
        return (int(creation.high) << 32) | int(creation.low)
    finally:
        kernel32.CloseHandle(handle)


def process_start_ticks(pid: int) -> int | None:
    """Stable per-process creation stamp, or None when unavailable.

    This is the single cross-platform process-identity primitive shared by the
    launcher, the standalone supervisor, and this module's temp-owner GC, so
    those paths can never drift.  The value is an opaque integer compared only
    for equality against another value read the same way on the same host; its
    units differ by platform and must never be interpreted across platforms or
    used in arithmetic:

    * Linux   -- field 22 of ``/proc/<pid>/stat`` (clock ticks since boot).
    * Darwin  -- ``kp_proc.p_starttime`` via ``sysctl kern.proc.pid``
      (microseconds since the epoch); Darwin has no ``/proc``.
    * Windows -- process creation ``FILETIME`` via ``GetProcessTimes``.

    Returns None only where the host genuinely cannot supply a creation time
    (an unknown/dead pid, or a future platform with no supported source).
    Callers must treat None as "identity unknown", fail closed, and never as a
    match -- a bare pid is not an identity because the OS recycles pids.
    """
    if pid <= 0:
        return None
    if is_windows():
        try:
            return _windows_start_ticks(pid)
        except OSError:
            return None
    if is_macos():
        return _darwin_start_ticks(pid)
    return _proc_stat_starttime(pid)


def _self_starttime() -> int:
    value = process_start_ticks(os.getpid())
    return value if value is not None else 0


def _atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = (json.dumps(dict(value), sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(payload) > MAX_MANIFEST_BYTES:
        raise RuntimeTempError("runtime_temp_manifest_too_large")
    fd, name = tempfile.mkstemp(prefix=".runtime-temp-", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        # mkstemp already opens 0600; the explicit chmod is best-effort
        # defense-in-depth and must not fail on chmod-restricted filesystems.
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(temp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        temp.unlink(missing_ok=True)


def _repo_fingerprint(repo: Path) -> str:
    return hashlib.sha256(str(repo).encode("utf-8")).hexdigest()[:16]


def write_owner_manifest(root: Path, request_id: str, repo: Path) -> dict[str, Any]:
    """Write the compact PID/start-time owner stamp for one request dir."""
    manifest = {
        "schema_id": OWNER_SCHEMA_ID,
        "request_id": _validate_request_id(request_id),
        "repo_id": _repo_fingerprint(Path(repo).resolve()),
        "pid": os.getpid(),
        "starttime": _self_starttime(),
        "created_at": now_utc().isoformat(),
        "namespace": root.parent.name if root.parent else "",
    }
    _atomic_json(root / OWNER_MANIFEST_NAME, manifest)
    return manifest


SEAT_MANIFEST_KIND = "manager_seat"
SCRATCH_DIR_NAME = ".scratch"
_SEAT_SESSION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def write_seat_stamp(repo: Path, session_id: str) -> dict[str, Any] | None:
    """Stamp ``<repo>/.scratch/<session_id>`` with this seat process's owner identity.

    NF-2026-02029: the janitor reclaims a dead seat's scratch dir after a
    short grace instead of 48h.  Returns None and writes nothing for a session
    id that is not one safe path component, or when ``.scratch`` or the
    session dir is a symlink/junction or not a directory.
    """
    sid = str(session_id or "")
    if not _SEAT_SESSION_ID_RE.fullmatch(sid) or sid in {".", ".."}:
        return None
    repo_path = Path(repo).resolve()
    scratch = repo_path / SCRATCH_DIR_NAME
    seat_dir = scratch / sid
    for path in (scratch, seat_dir):
        if _is_link_or_junction(path):
            return None
        if not path.exists():
            path.mkdir(exist_ok=True)
            if _is_link_or_junction(path):
                return None
        if not path.is_dir():
            return None
    manifest = {
        "schema_id": OWNER_SCHEMA_ID,
        "kind": SEAT_MANIFEST_KIND,
        "session_id": sid,
        "repo_id": _repo_fingerprint(repo_path),
        "pid": os.getpid(),
        "starttime": _self_starttime(),
        "created_at": now_utc().isoformat(),
    }
    _atomic_json(seat_dir / OWNER_MANIFEST_NAME, manifest)
    return manifest


def _manifest_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        int(info.st_dev),
        int(info.st_ino),
        int(info.st_mode),
        int(info.st_nlink),
        int(info.st_uid),
        int(info.st_gid),
        int(info.st_size),
        int(info.st_mtime_ns),
        int(info.st_ctime_ns),
    )


def _windows_kernel32() -> Any:
    return getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)


def _windows_invalid_handle_value() -> int:
    return int(ctypes.c_void_p(-1).value)


_WINDOWS_FILE_SHARE_READ = 0x00000001


class _ByHandleFileInformation(ctypes.Structure):
    _fields_ = [
        ("file_attributes", ctypes.c_uint32),
        ("creation_time_low", ctypes.c_uint32),
        ("creation_time_high", ctypes.c_uint32),
        ("last_access_time_low", ctypes.c_uint32),
        ("last_access_time_high", ctypes.c_uint32),
        ("last_write_time_low", ctypes.c_uint32),
        ("last_write_time_high", ctypes.c_uint32),
        ("volume_serial_number", ctypes.c_uint32),
        ("file_size_high", ctypes.c_uint32),
        ("file_size_low", ctypes.c_uint32),
        ("number_of_links", ctypes.c_uint32),
        ("file_index_high", ctypes.c_uint32),
        ("file_index_low", ctypes.c_uint32),
    ]


def _windows_handle_attributes(handle: int) -> int | None:
    kernel32 = _windows_kernel32()
    kernel32.GetFileInformationByHandle.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_ByHandleFileInformation),
    ]
    kernel32.GetFileInformationByHandle.restype = ctypes.c_int
    info = _ByHandleFileInformation()
    if not kernel32.GetFileInformationByHandle(
        ctypes.c_void_p(handle), ctypes.byref(info)
    ):
        return None
    return int(info.file_attributes)


def _valid_windows_identity(identity: tuple[int, ...] | None) -> tuple[int, int] | None:
    if identity is None or len(identity) != 2:
        return None
    volume_serial = int(identity[0])
    file_id = int(identity[1])
    if volume_serial <= 0 or file_id <= 0:
        return None
    return (volume_serial, file_id)


@dataclass(frozen=True)
class _WindowsHandleMetadata:
    file_attributes: int
    last_write_time: int
    change_time: int
    end_of_file: int


def _valid_windows_metadata(
    metadata: _WindowsHandleMetadata | None,
) -> _WindowsHandleMetadata | None:
    file_attribute_reparse_point = 0x400
    if (
        metadata is None
        or metadata.file_attributes <= 0
        or metadata.file_attributes & file_attribute_reparse_point
        or metadata.last_write_time <= 0
        or metadata.end_of_file <= 0
    ):
        return None
    return metadata


def _windows_handle_metadata(handle: int) -> _WindowsHandleMetadata | None:
    file_basic_info = 0
    file_standard_info = 1

    kernel32 = _windows_kernel32()
    kernel32.GetFileInformationByHandleEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    kernel32.GetFileInformationByHandleEx.restype = ctypes.c_int
    basic = FILE_BASIC_INFO()
    if not kernel32.GetFileInformationByHandleEx(
        ctypes.c_void_p(handle),
        ctypes.c_int(file_basic_info),
        ctypes.byref(basic),
        ctypes.c_uint32(ctypes.sizeof(basic)),
    ):
        return None
    standard = FILE_STANDARD_INFO()
    if not kernel32.GetFileInformationByHandleEx(
        ctypes.c_void_p(handle),
        ctypes.c_int(file_standard_info),
        ctypes.byref(standard),
        ctypes.c_uint32(ctypes.sizeof(standard)),
    ):
        return None

    attrs = int(basic.file_attributes)
    last_write_time = int(basic.last_write_time)
    change_time = int(basic.change_time)
    end_of_file = int(standard.end_of_file)
    if int(standard.directory) or int(standard.delete_pending):
        return None
    return _valid_windows_metadata(
        _WindowsHandleMetadata(
            file_attributes=attrs,
            last_write_time=last_write_time,
            change_time=change_time,
            end_of_file=end_of_file,
        )
    )


def _windows_handle_identity(handle: int) -> tuple[int, int] | None:
    file_attribute_reparse_point = 0x400
    file_id_info = 18
    attrs = _windows_handle_attributes(handle)
    if attrs is None or attrs & file_attribute_reparse_point:
        return None

    kernel32 = _windows_kernel32()
    kernel32.GetFileInformationByHandleEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    kernel32.GetFileInformationByHandleEx.restype = ctypes.c_int
    info = FILE_ID_INFO()
    if not kernel32.GetFileInformationByHandleEx(
        ctypes.c_void_p(handle),
        ctypes.c_int(file_id_info),
        ctypes.byref(info),
        ctypes.c_uint32(ctypes.sizeof(info)),
    ):
        return None
    return _valid_windows_identity(
        (int(info.volume_serial_number), int.from_bytes(bytes(info.file_id), "little"))
    )


def _windows_open_manifest_handle(path: Path) -> int | None:
    file_flag_open_reparse_point = 0x00200000
    generic_read = 0x80000000
    open_existing = 3
    file_attribute_normal = 0x80

    kernel32 = _windows_kernel32()
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        str(path),
        generic_read,
        _WINDOWS_FILE_SHARE_READ,
        None,
        open_existing,
        file_attribute_normal | file_flag_open_reparse_point,
        None,
    )
    if not handle or handle == _windows_invalid_handle_value():
        return None
    return int(handle)


def _windows_close_handle(handle: int) -> None:
    kernel32 = _windows_kernel32()
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle(ctypes.c_void_p(handle))


def _windows_read_handle(handle: int, size: int) -> bytes | None:
    kernel32 = _windows_kernel32()
    kernel32.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(size)
    read = ctypes.c_uint32(0)
    if not kernel32.ReadFile(
        ctypes.c_void_p(handle),
        buffer,
        ctypes.c_uint32(size),
        ctypes.byref(read),
        None,
    ):
        return None
    return bytes(buffer.raw[: int(read.value)])


def _windows_fd_identity(fd: int) -> tuple[int, int] | None:
    import msvcrt  # type: ignore[import-not-found]

    handle = msvcrt.get_osfhandle(fd)
    if handle == -1:
        return None
    return _windows_handle_identity(int(handle))


def _windows_path_identity(path: Path) -> tuple[int, int] | None:
    file_attribute_reparse_point = 0x400
    invalid_file_attributes = 0xFFFFFFFF

    kernel32 = _windows_kernel32()
    kernel32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
    kernel32.GetFileAttributesW.restype = ctypes.c_uint32
    attrs = int(kernel32.GetFileAttributesW(str(path)))
    if attrs == invalid_file_attributes or attrs & file_attribute_reparse_point:
        return None

    handle = _windows_open_manifest_handle(path)
    if handle is None:
        return None
    try:
        return _windows_handle_identity(handle)
    finally:
        _windows_close_handle(handle)


def _is_windows() -> bool:
    return is_windows()


@dataclass(frozen=True)
class _WindowsOpenedManifest:
    handle: int
    identity: tuple[int, int]


def _windows_open_manifest_read_handle(path: Path) -> _WindowsOpenedManifest | None:
    handle = _windows_open_manifest_handle(path)
    if handle is None:
        return None
    identity = _valid_windows_identity(_windows_handle_identity(handle))
    if identity is None:
        _windows_close_handle(handle)
        return None
    return _WindowsOpenedManifest(handle=handle, identity=identity)


def _manifest_fd_identity(fd: int, info: os.stat_result) -> tuple[int, ...] | None:
    if _is_windows():
        return _valid_windows_identity(_windows_fd_identity(fd))
    return _manifest_identity(info)


def _manifest_path_identity(path: Path, info: os.stat_result) -> tuple[int, ...] | None:
    if _is_windows():
        return _valid_windows_identity(_windows_path_identity(path))
    return _manifest_identity(info)


def _read_owner_manifest_windows(path: Path, info: os.stat_result) -> bytes | None:
    pre_identity = _valid_windows_identity(_manifest_path_identity(path, info))
    if pre_identity is None:
        return None

    opened = _windows_open_manifest_read_handle(path)
    if opened is None:
        return None
    handle = opened.handle
    identity = opened.identity
    try:
        after = path.lstat()
        after_identity = _valid_windows_identity(_manifest_path_identity(path, after))
        if (
            not stat.S_ISREG(after.st_mode)
            or identity != pre_identity
            or after_identity != pre_identity
            or after.st_size > MAX_MANIFEST_BYTES
        ):
            return None

        before_read = _valid_windows_metadata(_windows_handle_metadata(handle))
        if before_read is None or before_read.end_of_file > MAX_MANIFEST_BYTES:
            return None

        raw = _windows_read_handle(handle, MAX_MANIFEST_BYTES + 1)
        if (
            raw is None
            or len(raw) > MAX_MANIFEST_BYTES
            or len(raw) != before_read.end_of_file
        ):
            return None

        after_read = _valid_windows_metadata(_windows_handle_metadata(handle))
        reread_opened_identity = _valid_windows_identity(_windows_handle_identity(handle))
        reread_path = path.lstat()
        reread_path_identity = _valid_windows_identity(
            _manifest_path_identity(path, reread_path)
        )
        if (
            after_read is None
            or after_read != before_read
            or not stat.S_ISREG(reread_path.st_mode)
            or reread_opened_identity != identity
            or reread_path_identity != identity
            or reread_path.st_size > MAX_MANIFEST_BYTES
        ):
            return None
        return raw
    finally:
        _windows_close_handle(handle)


def _read_owner_manifest_posix(path: Path, info: os.stat_result) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd: int | None = None
    try:
        pre_identity = _manifest_path_identity(path, info)
        if pre_identity is None:
            return None
        fd = os.open(path, flags)
        opened = os.fstat(fd)
        after = path.lstat()
        opened_identity = _manifest_fd_identity(fd, opened)
        after_identity = _manifest_path_identity(path, after)
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(after.st_mode)
            or opened_identity != pre_identity
            or after_identity != pre_identity
            or opened.st_nlink != info.st_nlink
            or after.st_nlink != info.st_nlink
            or opened.st_size != info.st_size
            or after.st_size != info.st_size
            or opened.st_size > MAX_MANIFEST_BYTES
        ):
            return None

        raw = os.read(fd, MAX_MANIFEST_BYTES + 1)
        if len(raw) > MAX_MANIFEST_BYTES:
            return None

        reread_opened = os.fstat(fd)
        reread_path = path.lstat()
        reread_opened_identity = _manifest_fd_identity(fd, reread_opened)
        reread_path_identity = _manifest_path_identity(path, reread_path)
        if (
            not stat.S_ISREG(reread_opened.st_mode)
            or not stat.S_ISREG(reread_path.st_mode)
            or reread_opened_identity != pre_identity
            or reread_path_identity != pre_identity
            or reread_opened.st_nlink != info.st_nlink
            or reread_path.st_nlink != info.st_nlink
            or reread_opened.st_size != info.st_size
            or reread_path.st_size != info.st_size
            or reread_opened.st_size > MAX_MANIFEST_BYTES
        ):
            return None
        return raw
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def read_owner_manifest(directory: Path) -> dict[str, Any] | None:
    """Return a valid owner manifest, or None for an unknown/invalid owner."""
    path = Path(directory) / OWNER_MANIFEST_NAME
    try:
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_size > MAX_MANIFEST_BYTES
        ):
            return None

        if _is_windows():
            raw = _read_owner_manifest_windows(path, info)
        else:
            raw = _read_owner_manifest_posix(path, info)
        if raw is None:
            return None
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        # ValueError also covers JSONDecodeError and the int-digit limit; crafted
        # deep nesting raises RecursionError.  Both mean an invalid owner.
        return None
    if not isinstance(value, dict) or value.get("schema_id") != OWNER_SCHEMA_ID:
        return None
    return value


# Liveness is one function, imported -- never a private copy. This module used
# to keep its own probe that answered ``None`` for PID 1 (a third answer to the
# one question). ``platform_io.process_is_alive`` is the shared implementation
# (EPERM == alive). Bound to ``_pid_alive`` so ``owner_alive`` and the tests
# that monkeypatch this name resolve to the shared function.
_pid_alive = process_is_alive


def owner_alive(manifest: Mapping[str, Any]) -> bool:
    """True unless the recorded owner process is provably dead.

    Fail-closed on any absence of identity.  An owner we cannot identify --
    no usable PID at all -- must never have its runtime directory reclaimed,
    so it answers *alive*; absence of identity is not evidence of death.  A
    live PID (or an undeterminable one) also fails closed to *alive*.  Only a
    PID that is provably dead reclaims, and even then we guard against PID
    reuse by comparing the recorded start-time identity with the current
    owner's -- a mismatch means the PID was recycled and the directory is
    foreign, so it stays.
    """
    try:
        pid = int(manifest.get("pid") or 0)
        starttime = int(manifest.get("starttime") or 0)
    except (TypeError, ValueError, OverflowError):
        return True
    if pid <= 0:
        return True  # no identifiable owner -> fail closed, never delete
    # Only a definitive ``False`` (provably dead) may reclaim; alive and every
    # undeterminable answer fail closed to alive so a live or unknown owner is
    # never deleted. (A monkeypatched probe may still return None.)
    if _pid_alive(pid) is not False:
        return True
    # The PID is currently dead.  If we can still read a start-time for a
    # recycled PID that differs from ours, treat the directory as foreign.
    current = process_start_ticks(pid)
    if current is not None and current != starttime:
        return True
    return False


# Mirrors process_launcher.py:3875 (PROCESS_DIR_ENV / PROCESS_DIR_DEFAULT_REL);
# process_launcher is not importable from here without an import cycle.
_PROCESS_DIR_ENV = "AIWORKHUB_PROCESS_DIR"
_PROCESS_DIR_DEFAULT_REL = Path(".aiworkhub/runtime/process_logs/processes")
_MAX_SUPERVISOR_STATUS_BYTES = 1024 * 1024
# Mirrors the ``spec_path`` name process_launcher_launch_isolated.py writes
# before spawning the supervisor and unlinks when a launch never goes live.
_SUPERVISOR_SPEC_SUFFIX = ".supervisor-spec.json"


def _recorded_process_alive(pid_value: Any, ticks_value: Any) -> bool:
    """True unless a recorded pid is absent or provably dead / recycled."""
    if pid_value is None:
        return False
    try:
        pid = int(pid_value)
    except (TypeError, ValueError, OverflowError):
        return True
    if pid <= 0:
        return False
    if _pid_alive(pid) is False:
        return False
    try:
        recorded = int(ticks_value or 0)
    except (TypeError, ValueError, OverflowError):
        recorded = 0
    if recorded > 0:
        current = process_start_ticks(pid)
        if current is not None and current != recorded:
            return False
    return True


def _recorded_pid_absent(pid_value: Any) -> bool:
    """True when a status field names no process at all (missing or <= 0)."""
    if pid_value is None:
        return True
    try:
        return int(pid_value) <= 0
    except (TypeError, ValueError, OverflowError):
        return False


def _supervisor_pending(process_dir: Path, request_id: str) -> bool:
    """True while the supervisor spec exists but no status file was written yet."""
    try:
        os.lstat(process_dir / f"{request_id}{_SUPERVISOR_SPEC_SUFFIX}")
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def request_alive(repo: Path, manifest: Mapping[str, Any]) -> bool:
    """True when the owner, or the request's supervisor/child, is not provably dead.

    The owner stamp can name a short-lived process (an auth-retry relaunch
    re-provisions from the finalizing process; a deferred launch provisions
    from a process that exits before its supervisor reports), so the request's
    own ``<request_id>.supervisor.json`` is consulted too.  A missing status
    file protects the dir only while ``<request_id>.supervisor-spec.json`` shows
    a supervisor is still pending; a status naming no process (pid absent or 0)
    is not evidence of death.  Only recorded processes that are provably dead or
    recycled reclaim; an unreadable or malformed status fails closed to alive.
    """
    if owner_alive(manifest):
        return True
    request_id = manifest.get("request_id")
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        return False
    process_dir = Path(
        os.environ.get(
            _PROCESS_DIR_ENV, str(Path(repo) / _PROCESS_DIR_DEFAULT_REL)
        )
    )
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        fd = os.open(process_dir / f"{request_id}.supervisor.json", flags)
    except (FileNotFoundError, NotADirectoryError):
        return _supervisor_pending(process_dir, request_id)
    except OSError:
        return True
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return True
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(_MAX_SUPERVISOR_STATUS_BYTES + 1)
    except OSError:
        return True
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_SUPERVISOR_STATUS_BYTES:
        return True
    try:
        status = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return True
    if not isinstance(status, dict):
        return True
    recorded = (
        (status.get("supervisor_pid"), status.get("supervisor_pid_start_ticks")),
        (status.get("child_pid"), status.get("child_pid_start_ticks")),
    )
    if all(_recorded_pid_absent(pid) for pid, _ in recorded):
        return True
    return any(_recorded_process_alive(pid, ticks) for pid, ticks in recorded)


def _iter_request_dirs(root: Path) -> list[Path]:
    """Enumerate request dirs under ``<root>/<namespace>/<request>``, symlink-free."""
    result: list[Path] = []
    if not root.is_dir() or root.is_symlink():
        return result
    try:
        namespace_entries = sorted(root.iterdir())
    except OSError:
        return result
    for namespace_dir in namespace_entries:
        if namespace_dir.is_symlink() or not namespace_dir.is_dir():
            continue
        if not _NAMESPACE_RE.fullmatch(namespace_dir.name):
            continue
        try:
            request_entries = sorted(namespace_dir.iterdir())
        except OSError:
            continue
        for request_dir in request_entries:
            if request_dir.is_symlink() or not request_dir.is_dir():
                continue
            result.append(request_dir)
    return result


def identify_dead_owner_dirs(
    repo: Path, *, namespace: str | None = None
) -> list[dict[str, Any]]:
    """Return exact dead-owner request directories (read-only identification).

    A directory without a valid owner manifest is an *unknown* owner and is
    never returned.  A live (or undeterminable) owner is never returned.
    """
    root = temp_root(repo)
    result: list[dict[str, Any]] = []
    for request_dir in _iter_request_dirs(root):
        if namespace is not None and request_dir.parent.name != namespace:
            continue
        manifest = read_owner_manifest(request_dir)
        if manifest is None:
            continue
        if request_alive(repo, manifest):
            continue
        result.append({
            "path": request_dir,
            "request_id": str(manifest.get("request_id") or request_dir.name),
            "namespace": str(manifest.get("namespace") or request_dir.parent.name),
            "pid": int(manifest.get("pid") or 0),
            "starttime": int(manifest.get("starttime") or 0),
            "bytes": _dir_size(request_dir),
        })
    return result


def _dir_size(directory: Path) -> int:
    total = 0
    try:
        for parent, dirnames, filenames in os.walk(directory, followlinks=False):
            parent_path = Path(parent)
            dirnames[:] = [
                name for name in dirnames if not (parent_path / name).is_symlink()
            ]
            for name in filenames:
                path = parent_path / name
                try:
                    info = path.lstat()
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                    continue
                total += int(info.st_size)
    except OSError:
        return 0
    return total


def _make_writable(target: str) -> None:
    """Best-effort: clear the read-only bit on ``target`` and its parent dir."""
    for candidate in (target, os.path.dirname(target)):
        if not candidate:
            continue
        try:
            os.chmod(candidate, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        except OSError:
            pass


def _rmtree_repair_and_retry(function: Callable[[str], Any], target: str, exc: Any) -> None:
    """rmtree error handler: repair permissions once, retry, else re-raise.

    ``exc`` is the exception (onexc, Python >= 3.12) or an ``exc_info`` tuple
    (onerror, older Pythons).  Anything that is not an ``OSError`` is re-raised
    unchanged; a retry that fails again propagates its own error.
    """
    error = exc[1] if isinstance(exc, tuple) else exc
    if not isinstance(error, OSError):
        raise error
    _make_writable(target)
    function(target)


def _rmtree_clearing_readonly(target: Path) -> None:
    from .dependency_trees import unlink as unlink_dependency_trees

    # NF-2026-03088: recorded dependency links first, never followed; one that
    # cannot be removed raises (an OSError), so the tree stays.
    unlink_dependency_trees(target)
    try:
        shutil.rmtree(target, onexc=_rmtree_repair_and_retry)
    except TypeError:  # pragma: no cover - Python <3.12 compatibility
        shutil.rmtree(target, onerror=_rmtree_repair_and_retry)


def dispose_request_temp(
    path: Path,
    *,
    repo: Path | None = None,
    expected_request_id: str | None = None,
) -> bool:
    """Immediate cleanup for accepted/discarded attempts.  Fail-closed.

    Never follows a symlink and never deletes outside the repository-owned
    temp authority.  Returns True only when the exact request directory was
    removed.  Read-only files (git object files, notably on Windows) are made
    writable and retried once instead of aborting the removal.
    """
    if path is None:
        return False
    path = Path(path)
    if path.is_symlink():
        return False
    resolved = path.resolve(strict=False)
    if repo is not None:
        root = temp_root(repo)
        if not _path_is_relative_to(resolved, root):
            raise RuntimeTempError(f"runtime_temp_dispose_escape:{path}")
    if expected_request_id is not None:
        manifest = read_owner_manifest(path)
        recorded = (manifest or {}).get("request_id") or path.name
        if recorded != expected_request_id:
            raise RuntimeTempError(
                f"runtime_temp_dispose_identity_mismatch:{recorded}"
            )
    if not resolved.is_dir():
        return False
    _rmtree_clearing_readonly(resolved)
    return True


def provision_request_temp(
    repo: Path,
    request_id: str,
    *,
    namespace: str = WORKER_NAMESPACE,
    subdirs: tuple[str, ...] = _DEFAULT_SUBDIRS,
) -> RequestTemp:
    """Provision (or reuse) one request-scoped temp layout under the authority.

    Fail-closed on symlink/escape, namespaced by request identity, and stamped
    with a compact PID/start-time owner manifest for the sole GC authority.
    """
    repo = Path(repo).resolve()
    request_id = _validate_request_id(request_id)
    namespace = _validate_namespace(namespace)
    root = request_dir(repo, request_id, namespace)
    if root.is_symlink():
        raise RuntimeTempError(f"runtime_temp_request_dir_symlink_forbidden:{root}")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    resolved = root.resolve()
    if resolved.is_symlink() or not resolved.is_dir():
        raise RuntimeTempError(f"runtime_temp_request_dir_invalid:{root}")
    paths: dict[str, Path] = {}
    for sub in subdirs:
        if not _NAMESPACE_RE.fullmatch(sub):
            raise RuntimeTempError(f"runtime_temp_subdir_invalid:{sub}")
        sub_path = resolved / sub
        if sub_path.is_symlink():
            raise RuntimeTempError(f"runtime_temp_subdir_symlink_forbidden:{sub_path}")
        sub_path.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(sub_path, 0o700)
        except OSError:
            pass
        paths[sub] = sub_path
    existing_owner = read_owner_manifest(resolved)
    if existing_owner is None or not owner_alive(existing_owner):
        write_owner_manifest(resolved, request_id, repo)
    return RequestTemp(
        root=resolved,
        home=paths.get(HOME_SUBDIR, resolved),
        tmp=paths.get(TMP_SUBDIR, resolved),
        mypy_cache=paths.get(MYPY_CACHE_SUBDIR, resolved),
        stdio=paths.get(STDIO_SUBDIR, resolved),
        request_id=request_id,
        namespace=namespace,
        repo=repo,
    )


def quota(repo: Path) -> dict[str, Any]:
    """Bounded per-repo accounting: compact counts and byte totals only."""
    root = temp_root(repo)
    request_dirs = _iter_request_dirs(root)
    dirs = len(request_dirs)
    total_bytes = sum(_dir_size(directory) for directory in request_dirs)
    return {
        "schema_id": SCHEMA_ID,
        "dirs": dirs,
        "bytes": total_bytes,
        "max_dirs": DEFAULT_MAX_DIRS_PER_REPO,
        "max_bytes": DEFAULT_MAX_BYTES_PER_REPO,
        "within_quota": (
            dirs <= DEFAULT_MAX_DIRS_PER_REPO
            and total_bytes <= DEFAULT_MAX_BYTES_PER_REPO
        ),
    }


_WINDOWS_FILE_SHARE_WRITE = 0x00000002
_WINDOWS_FILE_LIST_DIRECTORY = 0x0001
_WINDOWS_FILE_READ_ATTRIBUTES = 0x0080
_WINDOWS_OPEN_EXISTING = 3
_WINDOWS_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WINDOWS_FILE_BASIC_INFO = 0
_WINDOWS_FILE_STANDARD_INFO = 1
_WINDOWS_FILE_ID_BOTH_DIRECTORY_INFO = 10
_WINDOWS_FILE_ID_BOTH_DIRECTORY_RESTART_INFO = 11
_WINDOWS_FILE_ID_INFO = 18
_WINDOWS_ERROR_NO_MORE_FILES = 18
_WINDOWS_FILE_ATTRIBUTE_DIRECTORY = 0x10
_WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_WINDOWS_VOLUME_NAME_DOS = 0
_WINDOWS_DIR_ENUM_BUFFER_BYTES = 64 * 1024
_FILE_ID_BOTH_DIR_INFO_FILE_ATTRIBUTES = 56
_FILE_ID_BOTH_DIR_INFO_FILE_NAME_LENGTH = 60
_FILE_ID_BOTH_DIR_INFO_FILE_ID = 96
_FILE_ID_BOTH_DIR_INFO_FILE_NAME = 104


@dataclass(frozen=True)
class WindowsDirectoryEntry:
    name: str
    file_id: int
    file_attributes: int
    is_directory: bool


def _u32le(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 4], "little", signed=False)


def _u64le(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 8], "little", signed=False)


def _parse_file_id_both_dir_info(
    data: bytes,
) -> tuple[WindowsDirectoryEntry, ...] | None:
    if len(data) < _FILE_ID_BOTH_DIR_INFO_FILE_NAME:
        return None
    entries: list[WindowsDirectoryEntry] = []
    offset = 0
    length = len(data)
    while True:
        remaining = length - offset
        if remaining < _FILE_ID_BOTH_DIR_INFO_FILE_NAME:
            return None
        next_entry_offset = _u32le(data, offset)
        file_attributes = _u32le(data, offset + _FILE_ID_BOTH_DIR_INFO_FILE_ATTRIBUTES)
        name_length = _u32le(data, offset + _FILE_ID_BOTH_DIR_INFO_FILE_NAME_LENGTH)
        file_id = _u64le(data, offset + _FILE_ID_BOTH_DIR_INFO_FILE_ID)
        name_start = offset + _FILE_ID_BOTH_DIR_INFO_FILE_NAME
        name_end = name_start + name_length
        if name_length % 2 != 0 or name_end > length:
            return None
        if file_id <= 0:
            return None
        try:
            name = data[name_start:name_end].decode("utf-16-le")
        except UnicodeDecodeError:
            return None
        if "\x00" in name:
            return None
        if name not in (".", ".."):
            if not name:
                return None
            entries.append(
                WindowsDirectoryEntry(
                    name=name,
                    file_id=file_id,
                    file_attributes=file_attributes,
                    is_directory=bool(
                        file_attributes & _WINDOWS_FILE_ATTRIBUTE_DIRECTORY
                    ),
                )
            )
        if next_entry_offset == 0:
            return tuple(entries)
        if (
            next_entry_offset % 8 != 0
            or next_entry_offset < _FILE_ID_BOTH_DIR_INFO_FILE_NAME
            or next_entry_offset > remaining
            or next_entry_offset < _FILE_ID_BOTH_DIR_INFO_FILE_NAME + name_length
        ):
            return None
        offset += next_entry_offset


def _windows_normalize_extended_path(path: str) -> str | None:
    if not path:
        return None
    text = path.replace("/", "\\")
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    if (
        text.startswith("\\\\?\\")
        or text.startswith("\\??\\")
        or text.startswith("\\\\.\\")
    ):
        return None
    is_drive = (
        len(text) >= 3
        and text[1] == ":"
        and text[0].isalpha()
        and text[2] == "\\"
    )
    is_unc = text.startswith("\\\\") and len(text) > 2
    if not is_drive and not is_unc:
        return None
    if is_drive and len(text) > 3:
        text = text.rstrip("\\")
    elif is_unc:
        stripped = text.rstrip("\\")
        if stripped.startswith("\\\\") and stripped != "\\\\":
            text = stripped
    return text


def _windows_path_is_contained(path: str, root: str) -> bool:
    child = _windows_normalize_extended_path(path)
    parent = _windows_normalize_extended_path(root)
    if child is None or parent is None:
        return False
    child_key = child.casefold()
    parent_key = parent.casefold()
    if child_key == parent_key:
        return True
    prefix = parent_key if parent_key.endswith("\\") else parent_key + "\\"
    return child_key.startswith(prefix)


class WindowsDirectoryAuthority:
    def __init__(self, path: Path) -> None:
        raw = str(path).replace("/", "\\")
        requested = _windows_normalize_extended_path(raw)
        if requested is None:
            requested = _windows_normalize_extended_path(os.path.abspath(str(path)))
        if requested is None:
            raise RuntimeTempError("windows directory path invalid")
        handle = self._open_directory_handle(str(path))
        try:
            self._reject_unavailable_non_directory_reparse(handle)
            volume_serial, file_id = self._file_id_info(handle)
            final_path = self._final_path(handle)
            if not _windows_path_is_contained(final_path, requested):
                raise RuntimeTempError("windows directory final path escapes root")
        except Exception:
            _windows_close_handle(handle)
            raise
        self._handle = handle
        self._closed = False
        self._volume_serial = volume_serial
        self._file_id = file_id
        self._root = requested

    @property
    def handle(self) -> int:
        return self._handle

    @property
    def volume_serial(self) -> int:
        return self._volume_serial

    @property
    def file_id(self) -> int:
        return self._file_id

    @property
    def closed(self) -> bool:
        return self._closed

    def enumerate_entries(self) -> tuple[WindowsDirectoryEntry, ...]:
        if self._closed:
            raise RuntimeTempError("windows directory handle is closed")
        kernel32 = _windows_kernel32()
        kernel32.GetFileInformationByHandleEx.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        kernel32.GetFileInformationByHandleEx.restype = ctypes.c_int
        collected: list[WindowsDirectoryEntry] = []
        restart = True
        while True:
            buf = (ctypes.c_ubyte * _WINDOWS_DIR_ENUM_BUFFER_BYTES)()
            info_class = (
                _WINDOWS_FILE_ID_BOTH_DIRECTORY_RESTART_INFO
                if restart
                else _WINDOWS_FILE_ID_BOTH_DIRECTORY_INFO
            )
            restart = False
            ok = kernel32.GetFileInformationByHandleEx(
                ctypes.c_void_p(self._handle),
                ctypes.c_int(info_class),
                buf,
                ctypes.c_uint32(_WINDOWS_DIR_ENUM_BUFFER_BYTES),
            )
            if ok:
                parsed = _parse_file_id_both_dir_info(bytes(buf))
                if parsed is None:
                    raise RuntimeTempError("malformed FILE_ID_BOTH_DIR_INFO batch")
                collected.extend(parsed)
                continue
            if int(getattr(ctypes, "get_last_error")()) == _WINDOWS_ERROR_NO_MORE_FILES:
                return tuple(collected)
            raise RuntimeTempError("windows directory enumeration failed")

    def close(self) -> None:
        if self._closed:
            return
        kernel32 = _windows_kernel32()
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        if not kernel32.CloseHandle(ctypes.c_void_p(self._handle)):
            raise RuntimeTempError("windows directory handle close failed")
        self._closed = True

    def __enter__(self) -> WindowsDirectoryAuthority:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.close()

    @staticmethod
    def _open_directory_handle(path: str) -> int:
        kernel32 = _windows_kernel32()
        kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel32.CreateFileW.restype = ctypes.c_void_p
        handle = kernel32.CreateFileW(
            path,
            _WINDOWS_FILE_LIST_DIRECTORY | _WINDOWS_FILE_READ_ATTRIBUTES,
            _WINDOWS_FILE_SHARE_READ | _WINDOWS_FILE_SHARE_WRITE,
            None,
            _WINDOWS_OPEN_EXISTING,
            (
                _WINDOWS_FILE_FLAG_BACKUP_SEMANTICS
                | _WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT
            ),
            None,
        )
        if not handle or int(handle) == _windows_invalid_handle_value():
            # Never include the path in the message: it can carry a home directory.
            winerror = int(getattr(ctypes, "get_last_error")())
            raise RuntimeTempError(
                f"windows directory handle open failed: winerror={winerror}"
            )
        return int(handle)

    @staticmethod
    def _reject_unavailable_non_directory_reparse(handle: int) -> None:
        kernel32 = _windows_kernel32()
        kernel32.GetFileInformationByHandleEx.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        kernel32.GetFileInformationByHandleEx.restype = ctypes.c_int
        basic = FILE_BASIC_INFO()
        if not kernel32.GetFileInformationByHandleEx(
            ctypes.c_void_p(handle),
            ctypes.c_int(_WINDOWS_FILE_BASIC_INFO),
            ctypes.byref(basic),
            ctypes.c_uint32(ctypes.sizeof(basic)),
        ):
            raise RuntimeTempError("windows directory handle metadata unavailable")
        standard = FILE_STANDARD_INFO()
        if not kernel32.GetFileInformationByHandleEx(
            ctypes.c_void_p(handle),
            ctypes.c_int(_WINDOWS_FILE_STANDARD_INFO),
            ctypes.byref(standard),
            ctypes.c_uint32(ctypes.sizeof(standard)),
        ):
            raise RuntimeTempError("windows directory handle metadata unavailable")
        if not int(standard.directory):
            raise RuntimeTempError("windows directory handle is not a directory")
        if int(basic.file_attributes) & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
            raise RuntimeTempError("windows directory handle is a reparse point")

    @staticmethod
    def _file_id_info(handle: int) -> tuple[int, int]:
        kernel32 = _windows_kernel32()
        kernel32.GetFileInformationByHandleEx.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        kernel32.GetFileInformationByHandleEx.restype = ctypes.c_int
        info = FILE_ID_INFO()
        if not kernel32.GetFileInformationByHandleEx(
            ctypes.c_void_p(handle),
            ctypes.c_int(_WINDOWS_FILE_ID_INFO),
            ctypes.byref(info),
            ctypes.c_uint32(ctypes.sizeof(info)),
        ):
            raise RuntimeTempError("windows directory FILE_ID_INFO unavailable")
        volume_serial = int(info.volume_serial_number)
        file_id = int.from_bytes(bytes(info.file_id), "little")
        if volume_serial <= 0 or file_id <= 0:
            raise RuntimeTempError("windows directory FILE_ID_INFO invalid")
        return (volume_serial, file_id)

    @staticmethod
    def _final_path(handle: int) -> str:
        kernel32 = _windows_kernel32()
        kernel32.GetFinalPathNameByHandleW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
        ]
        kernel32.GetFinalPathNameByHandleW.restype = ctypes.c_uint32
        needed = int(
            kernel32.GetFinalPathNameByHandleW(
                ctypes.c_void_p(handle),
                None,
                0,
                _WINDOWS_VOLUME_NAME_DOS,
            )
        )
        if needed <= 1:
            # Never include the path in the message: it can carry a home directory.
            winerror = int(getattr(ctypes, "get_last_error")())
            raise RuntimeTempError(
                f"windows directory final path unavailable: winerror={winerror}"
            )
        buf = (ctypes.c_uint16 * needed)()
        written = int(
            kernel32.GetFinalPathNameByHandleW(
                ctypes.c_void_p(handle),
                ctypes.cast(buf, ctypes.c_void_p),
                ctypes.c_uint32(needed),
                _WINDOWS_VOLUME_NAME_DOS,
            )
        )
        if written <= 0:
            winerror = int(getattr(ctypes, "get_last_error")())
            raise RuntimeTempError(
                f"windows directory final path unavailable: winerror={winerror}"
            )
        if written >= needed:
            raise RuntimeTempError("windows directory final path truncated")
        encoded = ctypes.string_at(buf, written * 2)
        try:
            raw = encoded.decode("utf-16-le")
        except UnicodeDecodeError:
            raise RuntimeTempError("windows directory final path invalid") from None
        if (
            not raw
            or "\x00" in raw
            or any(0xD800 <= ord(ch) <= 0xDFFF for ch in raw)
            or _windows_normalize_extended_path(raw) is None
        ):
            raise RuntimeTempError("windows directory final path invalid")
        return raw


__all__ = [
    "HOME_SUBDIR",
    "MYPY_CACHE_SUBDIR",
    "OWNER_MANIFEST_NAME",
    "OWNER_SCHEMA_ID",
    "RequestTemp",
    "RuntimeTempError",
    "SCHEMA_ID",
    "STDIO_NAMESPACE",
    "STDIO_SUBDIR",
    "TEMP_RELATIVE_PATH",
    "TEMP_ROOT_ENV",
    "TMP_SUBDIR",
    "VALIDATION_NAMESPACE",
    "WORKER_NAMESPACE",
    "dispose_request_temp",
    "identify_dead_owner_dirs",
    "namespace_root",
    "now_utc",
    "owner_alive",
    "process_start_ticks",
    "provision_request_temp",
    "quota",
    "read_owner_manifest",
    "request_alive",
    "request_dir",
    "temp_root",
    "write_owner_manifest",
]
