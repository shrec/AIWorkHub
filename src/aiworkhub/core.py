from __future__ import annotations

import ctypes
from ctypes import wintypes

import fnmatch
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Mapping, Sequence


from . import (
    COORDINATOR_TOKEN_ENV,
    COORDINATOR_TOKEN_FILE_ENV,
    coordinator_config,
    refresh_coordinator_config,
)
from . import accept_failure_cause
from . import base_drift_proof as base_drift_proof_module
from . import manager_console_identity, manager_mailbox, manager_reroute_identity, manager_route_probe
from . import platform_io, repo_git_exclude, repository_state, reviewer_launch_refusal as _rlr
from . import runtime_generation
from . import shared_router
from . import sqlite_readonly
from . import db_writer
from . import task_store
from . import task_create_warnings as _task_create_warnings
from . import task_retention
from . import callback_store
from . import tool_guard_hook
from . import task_plan
from . import dependency_autolaunch
from . import learning_commit
from . import terminal_failure_classification
from . import tree_baseline_projection
from .manager_operator_recipes import OPERATOR_RECIPES_CONTRACT
from .learning_commit import FailureCategory, classify_failure_category
from .route_identity import MANAGER_PROVIDERS


DEFAULT_TIMEOUT_SECONDS = int(os.environ.get("AIWORKHUB_TIMEOUT", "60"))
# Repository-local runtime tree (never durable, never shared across repos):
# .aiworkhub/runtime/process_logs/audit.jsonl -- see repository_state.py's
# RepositoryManifest runtime layout ("process_logs" is one of its declared
# contents). Never a fixed path relative to this package's own install
# location or to a historical monorepo layout.
AUDIT_LOG_DEFAULT_REL = (
    Path(repository_state.HUB_DIRNAME)
    / repository_state.RUNTIME_DIRNAME
    / "process_logs"
    / "audit.jsonl"
)


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]


class TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", SID_AND_ATTRIBUTES)]

_SECRET_ENV_PATTERNS = (
    "SECRET", "TOKEN", "PASSWORD", "PASSWD", "KEY", "API_KEY",
    "CREDENTIAL", "AUTH", "PRIVATE", "CERT",
)


WRITE_COMMANDS = {
    "add-card",
    "archive",
    "auto-pickup",
    "claim-start",
    "done",
    "export-jsonl",
    "import-jsonl",
    "init-db",
    "owner-review-recover",
    "pickup",
    "recover-stale",
    "restore",
    "review",
    "reject-review",
    "release-launch",
    "stage",
    "start",
    "unstick-pending",
    "usage",
}

COORDINATOR_COMMANDS = frozenset(
    {"done", "reject-review", "release-launch", "archive", "restore", "recover-stale"}
)
# COORDINATOR_TOKEN_ENV / COORDINATOR_TOKEN_FILE_ENV are re-exported from the
# package __init__ (imported above) so existing callers keep working against
# core.COORDINATOR_TOKEN_ENV unchanged.
DEFAULT_COORDINATOR_TOKEN_FILE = Path.home() / ".config/aiworkhub/taskctl_coordinator.token"
_TASK_HYGIENE_LOCK = threading.Lock()
_TASK_HYGIENE_LAST_RUNS: dict[str, float] = {}
_TASK_HYGIENE_REPOSITORY_LIMIT = 128
# RFC 9562 defines UUID versions 6, 7 and 8 in addition to the historical
# 1-5 set.  Current Codex thread ids are UUIDv7, so rejecting the version
# nibble above 5 discards a genuine mux-owned origin thread.
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
_TASK_IDENTITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_REPO_ID_RE = re.compile(r"^repo_[a-f0-9]{32}$")
_PROCESS_REPO_ROOT_OVERRIDE: Path | None = None
# NF-2026-01352: one cap, owned by task_store, which also refuses over it.
_MAX_REWORK_FEEDBACK_BYTES = task_store.MAX_REWORK_FEEDBACK_BYTES


def _bounded_utf8_prefix(value: str, max_bytes: int) -> tuple[str, bool]:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True
_REPOSITORY_SWITCH_LOCK = threading.RLock()

# ---------------------------------------------------------------------------
# B852: canonical, repo-local task-store write layer.
#
# Every function below this block talks directly to the per-repo canonical
# ``.aiworkhub/tasking/task_queue.sqlite`` via ``task_store.py``. None of them
# ever imports or shells out to ``AITools/taskctl.py`` / ``AITools/taskdb.py``:
# a repository with no ``AITools/`` directory at all gets a fully working
# AIWorkHub task lifecycle. Two repos with the same task_id stay isolated
# because ``repo_root()`` (and therefore the canonical DB path each of these
# helpers resolves) is per-process/per-config, never a shared fixed path.
# ---------------------------------------------------------------------------


def _canonical_db_path() -> Path:
    readiness = task_store.storage_readiness(repo_root())
    if not readiness.ready:
        raise task_store.StorageNotReadyError(readiness.reason)
    return Path(readiness.canonical_db)


def _canonical_connect(*, readonly: bool = False) -> sqlite3.Connection:
    path = _canonical_db_path()
    if readonly:
        # A raw ``file:{path}?mode=ro`` f-string is not a read-only open: a path
        # containing ``#`` starts a URI fragment that swallows ``?mode=ro`` and
        # silently opens a DIFFERENT file read-write.  Route every read-only
        # open through the fail-closed helper, which percent-encodes the path
        # and also issues ``PRAGMA query_only=ON``.
        conn = sqlite_readonly.connect_readonly(path)
        conn.row_factory = sqlite3.Row
        return conn
    stack = ExitStack()
    stack.enter_context(db_writer.write_lease(path))
    try:
        conn = sqlite3.connect(str(path), factory=db_writer._LeasedConnection)
        conn.row_factory = sqlite3.Row
        conn._lease_stack = stack  # type: ignore[attr-defined]
        return conn
    except Exception:
        stack.close()
        raise


def _canonical_result(
    *,
    ok: bool,
    stdout: str = "",
    stderr: str = "",
    returncode: int | None = None,
    command: list[str] | None = None,
) -> dict[str, Any]:
    """Build a ``TaskCtlResult.as_dict()``-shaped envelope without ever
    launching a subprocess. Keeps every existing caller (server.py tool
    wrappers, ``_live_card``, ``_parse_show_task_card``,
    ``_extract_collision_report``, ``_parse_jsonl``) working unchanged."""
    return {
        "ok": ok,
        "returncode": returncode if returncode is not None else (0 if ok else 1),
        "command": command or [],
        "stdout": stdout,
        "stderr": stderr,
    }


def _claude_manager_identity() -> dict[str, str] | None:
    """Verify that this MCP server is the direct child of an interactive
    Claude Code VS Code session bound to the same repository.

    The parent process and Claude's per-PID session descriptor are both
    same-uid local runtime state. No credential is read or exposed. The walk,
    and the reason it refused, live in :mod:`manager_route_probe` (RM-2026-00082).
    """
    if os.name == "nt":
        # Windows has no /proc: confirm the owning Claude process through a
        # native Toolhelp snapshot plus process-token SIDs before trusting
        # Claude's per-PID session descriptor.
        return _claude_windows_manager_identity()
    return manager_route_probe.probe_claude_route().identity


_claude_descriptor_identity = manager_route_probe.claude_descriptor_identity


def _claude_windows_manager_identity() -> dict[str, str] | None:
    """Windows-native Claude Code VS Code manager verification: the bounded
    same-user Toolhelp walk of :func:`manager_route_probe.probe_claude_windows_route`."""
    return manager_route_probe.probe_claude_windows_route().identity


def _codex_manager_identity() -> dict[str, str] | None:
    """Verify the bounded local process chain for this Codex chat MCP.

    Codex spawns MCP servers below its App Server process, so the server's
    *direct* parent is not named ``codex``.  Requiring a direct parent made a
    genuine manager look like a headless worker and forced users to shuttle a
    mutable host-global token.  Accept only a same-uid, short ancestor chain
    containing BOTH the Codex App Server and the installed AIWorkHub mux.
    """
    if os.name == "nt":
        # Windows has no /proc.  The extension-owned route verifier below uses
        # a native Toolhelp process snapshot plus process-token SIDs, retaining
        # the same bounded-ancestry and same-user authority boundary.
        return (
            _codex_vscode_env_manager_identity()
            or _codex_extension_route_manager_identity()
            or _codex_shared_repo_route_manager_identity()
            or _codex_route_manager_identity_from_parent_chain()
        )

    pid = os.getppid()
    saw_codex_app_server = False
    mux_pid = 0
    for _ in range(6):
        if pid <= 1:
            break
        proc = Path(f"/proc/{pid}")
        try:
            if proc.stat().st_uid != os.geteuid():
                return None
            cmdline = proc.joinpath("cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8")
            status = proc.joinpath("status").read_text(encoding="utf-8")
            parent_pid = int(next(line.split()[1] for line in status.splitlines() if line.startswith("PPid:")))
        except (OSError, UnicodeDecodeError, StopIteration, ValueError):
            return None
        lowered = cmdline.lower()
        if "codex" in lowered and "app-server" in lowered:
            saw_codex_app_server = True
        if "aiworkhub-app-server-mux" in lowered:
            mux_pid = pid
            break
        pid = parent_pid
    if not saw_codex_app_server or not mux_pid:
        return (
            _codex_vscode_env_manager_identity()
            or _codex_extension_route_manager_identity()
            or _codex_shared_repo_route_manager_identity()
            or _codex_route_manager_identity_from_parent_chain()
        )
    # VS Code extension hosts normally start Codex from a neutral cwd, so cwd
    # cannot identify the owning repository.  Bind the mux to the exact
    # extension-host PID persisted by this repository's AIWorkHub extension.
    # This prevents a globally visible MCP from accepting repo-B writes from
    # repo-A's chat and then returning repo-B callbacks to repo A.
    resolved = _repo_bound_codex_mux(mux_pid)
    if resolved is None:
        return None
    mux_instance, target = resolved
    identity = {
        "provider": "codex",
        "session_id": f"codex_mux_{mux_pid}",
        "window_id": str(target.get("window_id") or f"codex_vscode_{mux_pid}"),
    }
    if mux_instance.owned_thread_ids:
        thread_id = mux_instance.owned_thread_ids[-1]
        if _UUID_RE.fullmatch(thread_id):
            identity["thread_id"] = thread_id
            identity["session_id"] = thread_id
    return identity


def _codex_shared_repo_route_manager_identity() -> dict[str, str] | None:
    """Verify a repo-bound manager MCP through the shared VS Code registry.

    A Codex MCP tool process can be bound to this repository without inheriting
    ``AIWORKHUB_WINDOW_ID`` from the VS Code extension host.  If the extension
    has exactly one live, non-stale shared route record for the same
    repo_id/root, that process is a repo-local manager.  This is polling-only
    unless the route also carries a real Codex thread UUID.
    """

    try:
        root = repo_root()
        # NF-2026-02195: identity needs a present, openable DB, not quick_check.
        readiness = task_store.storage_readiness(root, integrity_check=False)
        if not readiness.ready or not readiness.repo_id:
            return None
        registry = shared_router.list_known_repositories(current_root=root, limit=32)
    except (OSError, RuntimeError, task_store.TaskStoreError, KeyError, TypeError, ValueError):
        return None
    if not isinstance(registry, dict) or not registry.get("ok"):
        return None
    matches = [
        record for record in registry.get("repositories", [])
        if isinstance(record, dict)
        and record.get("current_repo") is True
        and str(record.get("repo_id") or "") == str(readiness.repo_id)
        and bool(record.get("extension_host_alive"))
        and not bool(record.get("stale"))
        and str(record.get("selected_provider") or "").strip().lower() == "codex"
    ]
    if len(matches) != 1:
        return None
    # RM-2026-00082: the registry says which provider the WINDOW selected, not
    # which chat owns this process. A Claude chat's MCP is never granted Codex.
    if manager_route_probe.claude_ancestry_present():
        return None
    record = matches[0]
    targets = record.get("targets", {})
    codex_target = targets.get("codex", {}) if isinstance(targets, dict) else {}
    route = codex_target.get("route", {}) if isinstance(codex_target, dict) else {}
    if not isinstance(route, dict):
        route = {}
    thread_id = str(route.get("thread_id") or "").strip()
    session_id = str(route.get("session_id") or record.get("window_id") or "").strip()
    window_id = str(record.get("window_id") or "")
    ownership = record.get("manager_route_ownership")
    # A transfer projects the original verified owner onto a different window's
    # repo record. Only its coherent ledger projection can carry that authority.
    if (
        isinstance(ownership, dict)
        and str(ownership.get("provider") or "").strip().lower() == "codex"
        and _UUID_RE.fullmatch(thread_id)
        and str(ownership.get("thread_id") or "").strip().lower() == thread_id.lower()
        and str(ownership.get("repo_id") or "") == str(readiness.repo_id)
        and str(route.get("repo_id") or "") == str(readiness.repo_id)
        and type(ownership.get("epoch")) is int
        and ownership["epoch"] >= 1
        and type(route.get("ownership_epoch")) is int
        and route["ownership_epoch"] == ownership["epoch"]
        and str(ownership.get("window_id") or "").strip()
        and str(route.get("owner_window_id") or "").strip()
        == str(ownership["window_id"]).strip()
    ):
        window_id = str(ownership["window_id"]).strip()
    return {
        "provider": "codex",
        "session_id": thread_id if _UUID_RE.fullmatch(thread_id) else session_id,
        "thread_id": thread_id if _UUID_RE.fullmatch(thread_id) else "",
        "window_id": window_id,
        "callback_supported": "true" if _UUID_RE.fullmatch(thread_id) else "false",
        "route_state": str(codex_target.get("capability_state") or "route_pending"),
    }


def _codex_extension_route_manager_identity() -> dict[str, str] | None:
    """Verify the VS Code extension-owned MCP child as the Codex manager.

    The MCP server exposed by the AIWorkHub VS Code extension is intentionally
    spawned by the extension host, not by Codex. That child will never inherit
    ``CODEX_THREAD_ID``. It is still a verified repo-local manager endpoint
    when the selected provider is Codex and the route record is bound to this
    same repo/window/extension-host PID. A real Codex thread UUID is a
    callback capability, not the only manager authority. Keep those states
    separate: route_pending may manage repo-local tasks, but cannot create
    callback-required tasks until a real thread UUID is persisted.
    """

    bound = manager_console_identity.bound_window_route("codex")  # NF-2026-02393: one binding owner
    if bound is None:
        return None
    window_id, repo_id, target = bound
    codex_target = target.get("targets", {}).get("codex", {})
    if not isinstance(codex_target, dict):
        return None
    capability_state = str(codex_target.get("capability_state") or "").strip().lower()
    if capability_state not in ("available", "ready", "route_pending"):
        return None
    route = codex_target.get("route", {})
    if not isinstance(route, dict):
        return None
    thread_id = str(route.get("thread_id") or "").strip()
    session_id = str(route.get("session_id") or target.get("claim_episode") or window_id).strip()
    if str(route.get("repo_id") or repo_id).strip() != repo_id:
        return None
    if str(route.get("window_id") or window_id).strip() != window_id:
        return None
    if manager_route_probe.claude_ancestry_present():  # RM-2026-00082: a Claude chat is never Codex
        return None
    return {
        "provider": "codex",
        "session_id": thread_id if _UUID_RE.fullmatch(thread_id) else session_id,
        "thread_id": thread_id if _UUID_RE.fullmatch(thread_id) else "",
        "window_id": window_id,
        "callback_supported": "true" if _UUID_RE.fullmatch(thread_id) else "false",
        "route_state": capability_state or "route_pending",
    }


def _codex_vscode_env_manager_identity() -> dict[str, str] | None:
    """Verify a Codex VS Code manager route from injected local environment.

    Some Codex MCP launches do not expose the expected App Server -> AIWorkHub
    mux process chain to the child process, even though the chat is still a
    VS Code-originated Codex manager and carries the exact thread UUID in the
    environment.  Accept this route only when all cheap local signals agree:

    * Codex explicitly marks the origin as VS Code.
    * ``CODEX_THREAD_ID`` is a valid UUID.
    * The current repository is initialized and currently selects Codex.

    The route file may still be ``route_pending`` while the extension is
    learning/persisting the app-server mux binding.  A real
    ``CODEX_THREAD_ID`` plus VS Code provenance is already stronger callback
    identity than a synthetic ``codex:window_*`` route alias, so do not reject
    it merely because the route file has not caught up yet.
    """

    if os.environ.get("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "").strip() != "codex_vscode":
        return None
    thread_id = os.environ.get("CODEX_THREAD_ID", "").strip()
    if not _UUID_RE.fullmatch(thread_id):
        return None
    if not (
        os.environ.get("VSCODE_IPC_HOOK_CLI")
        or os.environ.get("VSCODE_ESM_ENTRYPOINT")
        or os.environ.get("VSCODE_AGENT_FOLDER")
    ):
        return None
    try:
        root = repo_root()
        readiness = task_store.storage_readiness(root)
        if not readiness.ready:
            return None
        target = read_selected_coordinator_target(root)
    except (OSError, RuntimeError, task_store.TaskStoreError, KeyError, TypeError, ValueError):
        return None
    if str(target.get("selected_provider") or "").strip().lower() != "codex":
        return None
    codex_target = target.get("targets", {}).get("codex", {})
    route = codex_target.get("route", {}) if isinstance(codex_target, dict) else {}
    extension_host_pid = int(target.get("extension_host_pid") or 0)
    if extension_host_pid <= 1 or not _pid_in_same_uid_ancestor_chain(extension_host_pid, max_depth=12):
        return None
    if manager_route_probe.claude_ancestry_present():  # RM-2026-00082: a Claude chat is never Codex
        return None
    window_id = str(route.get("window_id") or target.get("window_id") or f"codex_vscode_{thread_id[:8]}")
    return {
        "provider": "codex",
        "session_id": thread_id,
        "thread_id": thread_id,
        "window_id": window_id,
    }


def _codex_route_manager_identity_from_parent_chain() -> dict[str, str] | None:
    """Verify a Codex VS Code manager from the local parent chain + route file.

    The Codex MCP host does not always pass ``CODEX_THREAD_ID`` or other VS
    Code environment markers into stdio MCP servers.  In that launch shape the
    process tree still carries the authority boundary:

    ``aiworkhub.server`` -> ``codex`` -> VS Code extension host.

    Accept the manager only when a same-uid ancestor is named Codex and this
    repository's current route record names the same extension-host PID as an
    ancestor.  The route supplies the stable window/session identifiers.  This
    is repo-local and fails closed for cross-repository or headless launches.
    """

    saw_codex = False
    try:
        root = repo_root()
        readiness = task_store.storage_readiness(root)
        if not readiness.ready:
            return None
        target = read_selected_coordinator_target(root)
    except (OSError, RuntimeError, task_store.TaskStoreError, KeyError, TypeError, ValueError):
        return None
    if str(target.get("selected_provider") or "").strip().lower() != "codex":
        return None
    codex_target = target.get("targets", {}).get("codex", {})
    if not isinstance(codex_target, dict):
        return None
    if str(codex_target.get("capability_state") or "").strip().lower() not in ("available", "ready"):
        return None
    extension_host_pid = int(target.get("extension_host_pid") or 0)
    if extension_host_pid <= 1:
        return None
    pid = os.getppid()
    for _ in range(12):
        if pid <= 1:
            return None
        proc = Path(f"/proc/{pid}")
        try:
            if proc.stat().st_uid != os.geteuid():
                return None
            cmdline = proc.joinpath("cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8")
            if "codex" in cmdline.lower():
                saw_codex = True
            if pid == extension_host_pid:
                if not saw_codex:
                    return None
                route = codex_target.get("route", {})
                if not isinstance(route, dict):
                    route = {}
                session_id = str(route.get("session_id") or target.get("claim_episode") or "").strip()
                thread_id = str(route.get("thread_id") or "").strip()
                window_id = str(route.get("window_id") or target.get("window_id") or f"codex_vscode_{extension_host_pid}")
                if not _UUID_RE.fullmatch(thread_id):
                    return None
                identity = {
                    "provider": "codex",
                    "session_id": thread_id,
                    "window_id": window_id,
                    "thread_id": thread_id,
                }
                return identity
            status = proc.joinpath("status").read_text(encoding="utf-8")
            pid = int(next(line.split()[1] for line in status.splitlines() if line.startswith("PPid:")))
        except (OSError, UnicodeDecodeError, StopIteration, ValueError):
            return None
    return None


def _pid_in_same_uid_ancestor_chain(target_pid: int, *, max_depth: int) -> bool:
    if os.name == "nt":
        return _pid_in_same_windows_user_ancestor_chain(target_pid, max_depth=max_depth)

    pid = os.getppid()
    for _ in range(max_depth):
        if pid <= 1:
            return False
        proc = Path(f"/proc/{pid}")
        try:
            if proc.stat().st_uid != os.geteuid():
                return False
            if pid == target_pid:
                return True
            status = proc.joinpath("status").read_text(encoding="utf-8")
            pid = int(next(line.split()[1] for line in status.splitlines() if line.startswith("PPid:")))
        except (OSError, StopIteration, ValueError):
            return False
    return False


def _windows_process_parent_map() -> dict[int, int] | None:
    """Return a native Windows PID -> parent PID snapshot.

    Derived from the one uncached ``platform_io.windows_process_tree`` walk, so
    the Toolhelp snapshot is defined in exactly one place.
    """

    tree = platform_io.windows_process_tree()
    if tree is None:
        return None
    return {pid: parent_pid for pid, (parent_pid, _image) in tree.items()}


# Several manager identity probes run within the same second of one tool call;
# each used to rebuild a full Toolhelp32 snapshot (NF-2026-02058, ~20% CPU on a
# busy MCP server). One bounded entry, evicted by age. Only the core read seam
# is cached: platform_io.windows_process_tree stays uncached so that
# terminate_process_tree always sees just-spawned children.
WINDOWS_PROCESS_TREE_TTL_SECONDS = 2.0
_WINDOWS_PROCESS_TREE_CACHE_LOCK = threading.Lock()
# (monotonic taken-at, snapshot); None when empty. A failed snapshot is never
# stored, so an error state is always re-checked.
_windows_process_tree_cache: tuple[float, dict[int, tuple[int, str]]] | None = None


def reset_windows_process_tree_cache() -> None:
    """Drop the cached Windows process snapshot (test and diagnostic helper)."""

    global _windows_process_tree_cache
    with _WINDOWS_PROCESS_TREE_CACHE_LOCK:
        _windows_process_tree_cache = None


def _windows_process_tree() -> dict[int, tuple[int, str]] | None:
    """Windows PID -> (parent PID, image name), through the platform facade.

    The Toolhelp snapshot itself belongs to ``platform_io``: that module owns
    every "how does this host answer it" difference, and keeping the ctypes
    here would put a second native implementation beside the one that already
    enumerates and terminates process trees.

    A successful snapshot is reused for ``WINDOWS_PROCESS_TREE_TTL_SECONDS``
    (by ``time.monotonic``); every caller receives its own copy, so mutating
    the result never alters the cached snapshot. Identity decisions still
    compare exact pid plus creation time downstream; this only bounds how
    often the enumeration itself runs.
    """

    global _windows_process_tree_cache
    with _WINDOWS_PROCESS_TREE_CACHE_LOCK:
        now = time.monotonic()
        cached = _windows_process_tree_cache
        if cached is not None:
            taken_at, snapshot = cached
            age = now - taken_at
            if 0.0 <= age < WINDOWS_PROCESS_TREE_TTL_SECONDS:
                return dict(snapshot)
        fresh = platform_io.windows_process_tree()
        if fresh is None:
            _windows_process_tree_cache = None
            return None
        stored = dict(fresh)
        _windows_process_tree_cache = (now, stored)
        return dict(stored)


def _windows_process_image_names() -> dict[int, str] | None:
    """Return a native Windows PID -> executable image name snapshot."""

    tree = _windows_process_tree()
    if tree is None:
        return None
    return {pid: image for pid, (_parent, image) in tree.items()}


def _windows_process_owner_sid(pid: int) -> str | None:
    """Return a process token's user SID, failing closed on access errors."""

    if os.name != "nt" or pid <= 0:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL
        local_free = kernel32.LocalFree
        local_free.argtypes = (wintypes.HLOCAL,)
        local_free.restype = wintypes.HLOCAL
        open_token = advapi32.OpenProcessToken
        open_token.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
        open_token.restype = wintypes.BOOL
        get_token_info = advapi32.GetTokenInformation
        get_token_info.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        )
        get_token_info.restype = wintypes.BOOL
        sid_to_string = advapi32.ConvertSidToStringSidW
        sid_to_string.argtypes = (wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR))
        sid_to_string.restype = wintypes.BOOL

        process = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return None
        token = wintypes.HANDLE()
        try:
            if not open_token(process, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
                return None
            required = wintypes.DWORD()
            get_token_info(token, 1, None, 0, ctypes.byref(required))  # TokenUser
            if not required.value:
                return None
            buffer = ctypes.create_string_buffer(required.value)
            if not get_token_info(token, 1, buffer, required.value, ctypes.byref(required)):
                return None
            token_user = ctypes.cast(buffer, ctypes.POINTER(TOKEN_USER)).contents
            sid_text = wintypes.LPWSTR()
            if not sid_to_string(token_user.User.Sid, ctypes.byref(sid_text)):
                return None
            try:
                return str(sid_text.value or "") or None
            finally:
                local_free(sid_text)
        finally:
            if token:
                close_handle(token)
            close_handle(process)
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def _pid_in_same_windows_user_ancestor_chain(
    target_pid: int,
    *,
    max_depth: int,
    start_pid: int | None = None,
    parents: dict[int, int] | None = None,
    current_sid: str | None = None,
) -> bool:
    """Windows equivalent of the same-uid bounded ``/proc`` ancestry check.

    ``parents``/``current_sid`` let a caller checking many candidate PIDs in
    one pass (see ``_implicit_windows_codex_repository_root``) take one
    Toolhelp snapshot and one owner-SID lookup for every candidate instead of
    this function repeating both, in full, per call -- a full process-table
    walk is the same cost whether one PID or two hundred are being checked.
    """

    if target_pid <= 1 or max_depth <= 0:
        return False
    if current_sid is None:
        current_sid = _windows_process_owner_sid(os.getpid())
    if parents is None:
        parents = _windows_process_parent_map()
    if current_sid is None or parents is None:
        return False
    pid = os.getppid() if start_pid is None else start_pid
    for _ in range(max_depth):
        if pid <= 1 or _windows_process_owner_sid(pid) != current_sid:
            return False
        if pid == target_pid:
            return True
        pid = parents.get(pid, 0)
    return False


def _valid_origin_thread_id(value: str) -> bool:
    """Accept only callback-capable canonical chat/session UUIDs.

    Window aliases (``codex:window_*`` / ``claude:window_*``) are UI routing
    labels, not App Server or Claude session ids.  Treating them as callback
    origins creates durable outbox rows that no live transport can own, which
    leaves the manager asleep while review tasks accumulate.
    """

    return bool(_UUID_RE.fullmatch(value))


_MANAGER_CHAT_SESSION_RE = re.compile(r"^mls-[0-9a-f]{32}$", re.I)


def _active_manager_chat_record() -> dict[str, str] | None:
    """The selected Manager Chat session, when it holds the manager seat.

    Window ids and episode ids are not sessions. A closed session is not the
    seat, even if its file is still on disk, and neither is a passive one (no
    backend or model) or one nobody has used within the seat lease. That rule
    is :func:`callback_store.manager_chat_record_holds_seat`, shared with the
    callback origin and the wake consumer.
    """

    try:
        root = repo_root()
        selected_path = root / ".aiworkhub" / "runtime" / "manager_loop" / "selected.json"
        payload = json.loads(selected_path.read_text(encoding="utf-8"))
        session_id = str(payload.get("session_id") or "").strip() if isinstance(payload, dict) else ""
        if not _MANAGER_CHAT_SESSION_RE.fullmatch(session_id):
            return None
        record = json.loads((selected_path.parent / "sessions" / f"{session_id}.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    if str(record.get("session_id") or "") != session_id:
        return None
    if not callback_store.manager_chat_record_holds_seat(record, state_dir=selected_path.parent):
        return None
    return {
        "session_id": session_id,
        "backend_id": str(record.get("backend_id") or "").strip(),
        "model": str(record.get("model") or "").strip(),
        "status": "active",
    }


def _manager_chat_session_origin() -> str:
    """The active Manager Chat session, when that seat can own callbacks.

    A Codex or Claude UUID is still the origin when one has been observed.
    This is only the fallback for the owner seat: an ``mls-`` conversation
    that is selected, still active, bound to a route and used within the
    seat lease. Window ids and episode ids stay refused.
    """

    record = _active_manager_chat_record()
    return str(record.get("session_id") or "") if record else ""


_MANAGER_SEAT_BACKEND_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _manager_chat_seat_identity() -> dict[str, str] | None:
    """The Manager Chat seat this MCP server was provisioned for (NF-2026-01383).

    ``provision_manager_seat_env`` gives the seat server its backend and a
    per-backend 0600 token. Both must match the token file and the selected,
    still-active Manager Chat record; anything else fails closed. The seat
    inherits no Codex window route, so it is never route-pending.
    """

    backend = os.environ.get("AIWORKHUB_MANAGER_SEAT_BACKEND", "").strip()
    token = os.environ.get("AIWORKHUB_MANAGER_SEAT_TOKEN", "").strip()
    if not _MANAGER_SEAT_BACKEND_RE.fullmatch(backend) or len(token) != 64:
        return None
    token_path = repo_root() / ".aiworkhub" / "runtime" / "manager-seat" / f"seat-token-{backend}"
    try:
        expected = token_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        return None
    chat = _active_manager_chat_record()
    if not chat or chat.get("backend_id") != backend:
        return None
    session_id = chat["session_id"]
    return {
        "provider": "manager_chat",
        "session_id": session_id,
        "thread_id": session_id,
        "window_id": "",
        "route_state": "ready",
        "callback_supported": "true",
        "backend_id": backend,
        "model": chat.get("model", ""),
    }


def _live_manager_identity() -> dict[str, str] | None:
    """This process's own route, seat first (NF-2026-01383); the panel's console last (NF-2026-02393)."""
    return (_manager_chat_seat_identity() or _claude_manager_identity() or _codex_manager_identity()
            or manager_mailbox.opencode_manager_identity() or manager_reroute_identity.vscode_lm_manager_identity()
            or manager_console_identity.verified_identity())  # opencode after codex: never shadows it (NF-2026-00240)


def _manager_chat_route(chat: Mapping[str, str], previous: Mapping[str, Any] | None) -> dict[str, Any]:
    """The ``manager_route`` an open Manager Chat seat stamps on manager replies."""
    return {"provider": "manager_chat", "session_id": chat["session_id"], "thread_id": "",
            "window_id": str((previous or {}).get("window_id") or ""), "route_state": "ready",
            "callback_supported": "true", "model": chat["model"], "backend_id": chat["backend_id"],
            "manager_chat": dict(chat)}


def stamped_manager_identity() -> dict[str, Any]:
    """The ``manager_route`` every manager MCP reply stamps, ``{}`` when none is verified:
    ``manager_bootstrap``'s rule, an open seat unless a verified Claude route owns this chat."""
    identity = _live_manager_identity() or {}
    chat = _active_manager_chat_record()
    if chat and identity and str(identity.get("provider") or "") not in manager_mailbox.MAILBOX_PROVIDERS:
        return _manager_chat_route(chat, identity)
    return dict(identity)


def _review_target_callback_binding(
    target_task_id: str | None,
) -> tuple[str, str, str, str] | None:
    """NF-2026-01095: the callback route a system quality reviewer inherits.

    The review chain commissions the reviewer from a background reconciler
    whose own process ancestry is not the manager's, so the live route there
    can be a pending Codex route with no thread. The reviewer's callbacks
    belong to the manager that owns the target, so the card takes the
    target's recorded ``(origin, manager_chat_session, provider,
    route_state)``. None when there is no target or it has no
    callback-capable origin; the live route then applies unchanged.
    """
    task_id = str(target_task_id or "").strip()
    if not task_id:
        return None
    try:
        card = task_store.get_task(repo_root(), task_id)
    except (OSError, RuntimeError, sqlite3.Error, task_store.TaskStoreError):
        return None
    if not isinstance(card, dict):
        return None
    origin = str(card.get("origin_thread_id") or "").strip()
    if not (_valid_origin_thread_id(origin) or _MANAGER_CHAT_SESSION_RE.fullmatch(origin)):
        return None
    provider = str(card.get("coordinator_provider") or "").strip().lower()
    if provider not in MANAGER_PROVIDERS:
        return None
    chat = str(card.get("manager_chat_session_id") or "").strip()
    return (
        origin,
        chat if _MANAGER_CHAT_SESSION_RE.fullmatch(chat) else "",
        provider,
        str(card.get("manager_route_state") or ""),
    )


def release_review_wake(task_id: str, reason: str) -> bool:
    """NF-2026-01095: wake ``task_id``'s manager because its system review cannot start.

    :func:`callback_store.release_deferred_review_wake` on the canonical
    store. Never raises: the caller is already reporting a failure.
    """
    try:
        conn = _canonical_connect()
    except (OSError, RuntimeError, sqlite3.Error, task_store.TaskStoreError):
        return False
    try:
        return callback_store.release_deferred_review_wake(conn, task_id, reason=reason)
    except sqlite3.Error:
        return False
    finally:
        conn.close()


WINDOW_ROUTE_DIR_REL = Path("config") / "routing" / "windows"


def _window_route_dir(root: Path | None = None) -> Path:
    return (root or repo_root()) / ".aiworkhub" / WINDOW_ROUTE_DIR_REL


def _read_live_window_route_records(root: Path | None = None) -> list[dict[str, Any]]:
    """Enumerate non-expired per-window routing records for this repo.

    Each VS Code window persists its own routing authority at
    ``.aiworkhub/config/routing/windows/<window_id>.json`` instead of the
    single shared last-writer-wins ``coordinator-targets.json``, so opening a
    second window for the same repo can never silently steal a first
    window's active route. Expired leases and malformed records are skipped
    rather than treated as candidates.
    """
    directory = _window_route_dir(root)
    records: list[dict[str, Any]] = []
    try:
        entries = sorted(directory.glob("*.json"))
    except OSError:
        return records
    now = datetime.now(timezone.utc)
    for entry in entries:
        try:
            payload = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        lease_expires_at = str(payload.get("lease_expires_at") or "").strip()
        try:
            expires = datetime.fromisoformat(lease_expires_at.replace("Z", "+00:00"))
        except ValueError:
            continue
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= now:
            continue
        records.append(payload)
    return records


def _repo_bound_codex_mux(mux_pid: int) -> tuple[Any, dict[str, Any]] | None:
    """Resolve one mux only through a live, non-expired per-window route
    record bound to both this repo_id and the exact mux parent PID.

    Fails closed (returns ``None``) on zero matching window records and on
    ambiguity (more than one live window record claiming the same mux
    parent PID) -- it never falls back to guessing among candidates.
    """
    try:
        from . import app_server_mux

        root = repo_root()
        repo_id = task_store.storage_readiness(root).repo_id
        instances = app_server_mux.list_live_sideband_instances(app_server_mux.default_sideband_dir())
        matches: list[tuple[Any, dict[str, Any]]] = []
        for record in _read_live_window_route_records(root):
            if str(record.get("repo_id") or "") != repo_id:
                continue
            extension_host_pid = int(record.get("extension_host_pid") or 0)
            if extension_host_pid <= 1:
                continue
            mux_hits = [
                instance
                for instance in instances
                if instance.pid == mux_pid
                and instance.parent_pid == extension_host_pid
                and instance.is_owner_fresh
                and instance.ready
            ]
            if len(mux_hits) == 1:
                matches.append((mux_hits[0], record))
    except (OSError, RuntimeError, TypeError, ValueError, task_store.TaskStoreError):
        return None
    if len(matches) != 1:
        return None
    return matches[0]


def _current_chat_provider(card: dict[str, Any] | None = None) -> str:
    """Resolve callback ownership from the task/session, never a dashboard
    global toggle when a concrete chat identity is available. Card, Claude,
    Codex parent, selected route, Manager Chat seat; else ``""``, never a
    guessed ``"codex"`` (RM-2026-00082)."""
    explicit = str((card or {}).get("coordinator_provider") or "").strip().lower()
    if explicit in MANAGER_PROVIDERS:
        return explicit
    if _claude_manager_identity() is not None:
        return "claude"
    try:
        parent_cmd = Path(f"/proc/{os.getppid()}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8").lower()
    except (OSError, UnicodeDecodeError):
        parent_cmd = ""
    if "codex" in parent_cmd:
        return "codex"
    try:
        selected = read_selected_coordinator_target(repo_root()).get("selected_provider")
    except Exception:
        selected = ""
    if selected in MANAGER_PROVIDERS:
        return selected
    return callback_store.MANAGER_CHAT_PROVIDER if _active_manager_chat_record() else ""


_COORDINATOR_TOKEN_REL = Path(".aiworkhub") / "runtime" / "coordinator.token"


def _resolve_coordinator_token_path(configured_path: str) -> tuple[Path, bool]:
    """Resolve the coordinator token file (Issue 1).

    An explicitly-configured env path (``BITNN_TASKCTL_COORDINATOR_TOKEN_FILE``)
    is an intentional override and wins -- backward compatible with any
    deployment that already exports it. Otherwise the DEFAULT is the ACTIVE
    repository's own ``.aiworkhub/runtime/coordinator.token`` (a git-ignored,
    owner-only secret created at Init Repo), then the legacy global
    ``~/.config/aiworkhub/taskctl_coordinator.token`` fallback. Returns
    ``(path, is_repo_local)``. Portable: only ``Path`` joins, no host-specific
    assumptions, so it resolves identically on Linux, WSL, and Windows."""
    if configured_path:
        return Path(configured_path).expanduser().resolve(), False
    try:
        repo_local = repo_root() / _COORDINATOR_TOKEN_REL
        if repo_local.is_file():
            return repo_local.resolve(), True
    except OSError:
        pass
    return DEFAULT_COORDINATOR_TOKEN_FILE.resolve(), False


def _verify_coordinator_capability(runner: str | None) -> tuple[bool, str]:
    """In-process equivalent of ``AITools/taskctl.py::_require_coordinator``.

    Reuses the exact same trusted pieces core.py already had for this
    (``coordinator_config()``, ``DEFAULT_COORDINATOR_TOKEN_FILE``,
    ``scrub_coordinator_capability_from_environment``) instead of shelling
    out to taskctl.py and letting ITS ``_require_coordinator`` do the check
    inside a child process.
    """
    if _manager_chat_seat_identity() is not None:
        return True, "trusted_manager_chat_seat_route"
    claude_identity = _claude_manager_identity()
    if claude_identity is not None:
        return True, "trusted_claude_manager_route"
    if runner == CODEX_RUNNER and _codex_manager_identity() is not None:
        return True, "trusted_codex_manager_route"
    if runner != CODEX_RUNNER:
        return False, f"coordinator_runner_mismatch:expected={CODEX_RUNNER}:got={runner}"
    scrub_coordinator_capability_from_environment()
    supplied, configured_path = coordinator_config()
    token_path, is_repo_local = _resolve_coordinator_token_path(configured_path)
    try:
        fd = os.open(str(token_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False, "coordinator_capability_denied:token_file_unreadable"
    try:
        file_stat = os.fstat(fd)
        mode = stat.S_IMODE(file_stat.st_mode)
        # os.geteuid is POSIX-only; on Windows the git-ignored repo-local file's
        # ACL is the boundary, so skip the same-uid assertion there.
        owner_ok = (not hasattr(os, "geteuid")) or file_stat.st_uid == os.geteuid()
        if not stat.S_ISREG(file_stat.st_mode) or not owner_ok:
            return False, "coordinator_capability_denied:token_file_not_owner_regular"
        with os.fdopen(fd, encoding="utf-8") as fh:
            fd = -1
            expected = fh.read().strip()
    finally:
        if fd >= 0:
            os.close(fd)
    # POSIX 0600 permission gate (mode bits are not meaningful on Windows).
    if hasattr(os, "geteuid") and mode != 0o600:
        return False, "coordinator_capability_denied:token_file_permissions"
    # A correctly-owned repo-local coordinator token file IS the capability for
    # the repository owner -- no separately-exported env token is required (that
    # was the reported failure: `coordinator capability denied` unless the env
    # file was manually exported). An env-supplied token, when present, must
    # still match.
    if not supplied and is_repo_local and expected:
        supplied = expected
    if not supplied or not expected or not hmac.compare_digest(supplied, expected):
        return False, "coordinator_capability_denied:token_mismatch"
    return True, "ok"


def _canonical_write_gate(
    action: str,
    *,
    runner: str | None = None,
    topic: str | None = None,
    coordinator_capability: bool = False,
    task_id: str | None = None,
) -> dict[str, Any] | None:
    """Faithful in-process replica of ``run_taskctl``'s write-protection
    sequence (write gate -> runner/topic allowlist -> coordinator token),
    minus the subprocess launch. Returns a blocked ``TaskCtlResult``-shaped
    dict if the write is refused, else ``None``."""
    scrub_coordinator_capability_from_environment()

    if not writes_allowed():
        blocked_reason = (
            "write command blocked; set AIWORKHUB_ALLOW_WRITES=1 "
            "and pass allow_write=True"
        )
        write_audit_entry(tool_name=action, action="blocked_write", blocked_reason=blocked_reason)
        return _canonical_result(ok=False, returncode=126, stderr=blocked_reason, command=[action])

    if runner is not None or topic is not None:
        decision = check_runner_topic_allowlist(runner, topic, action)
        if not decision["allowed"]:
            card_decision: dict[str, Any] = {"allowed": False, "reason": "card_scoped_task_id_required"}
            if task_id is not None:
                card_decision = _check_card_scoped_write_authority([action, task_id], runner, topic)
            if card_decision.get("allowed"):
                decision = card_decision
            else:
                reason = card_decision.get("reason") or decision["reason"]
                audit_action = (
                    "blocked_malformed_runner_or_topic"
                    if str(reason).startswith("malformed_")
                    else "blocked_runner_topic_not_in_allowlist"
                )
                blocked_reason = f"runner/topic allowlist denied: {reason}"
                write_audit_entry(tool_name=action, action=audit_action, blocked_reason=blocked_reason)
                return _canonical_result(ok=False, returncode=126, stderr=blocked_reason, command=[action])

    if coordinator_capability:
        cap_ok, cap_reason = _verify_coordinator_capability(runner)
        if not cap_ok:
            write_audit_entry(
                tool_name=action, action="blocked_coordinator_capability", blocked_reason=cap_reason
            )
            return _canonical_result(ok=False, returncode=126, stderr=cap_reason, command=[action])

    return None

# The actual env-var pop happens at package-init time (see
# aiworkhub/__init__.py::refresh_coordinator_config) -- before this
# module or any sibling submodule executes any of its own top-level code.
# That closes the import-order race a module-local pop here could not
# guarantee: no matter which submodule a caller imports first, the package's
# __init__.py always runs first. This module never keeps its own separate
# copy of the secret; it always reads the late-bound cache below.


from .runner_topic_policy import (
    CODEX_ALLOWED_ACTIONS,
    CODEX_RUNNER,
    PER_WAVE_RUNNER_TOPIC_ALLOWLIST,
    RUNNER_TOPIC_ALLOWLIST,
    _is_malformed_identity_token,
    canonical_runner_id,
    check_runner_topic_allowlist,
)

# NF-2026-00244: a coordinator/manager action must be attributed to the
# verified manager route, never to a hardcoded ``codex`` runner name. Every
# archive/reject/supersede/recover/done/release/retry receipt historically
# stamped ``--runner codex`` and ``actor=codex`` even when the live, verified
# manager route was Claude, so the audit trail said codex did work a Claude
# manager actually did.
CLAUDE_MANAGER_RUNNER = "claude"
# The actors _verified_manager_actor can return. A grant minted by a verified
# coordinator action (for example validation-only replay) carries one of these,
# so every check of such a grant must accept either, not only ``codex``.
VERIFIED_MANAGER_ACTORS = (CODEX_RUNNER, CLAUDE_MANAGER_RUNNER)


def _verified_manager_actor() -> str:
    """Resolve the audit actor for a coordinator action from the manager route.

    A verified live Claude manager route attributes to ``claude``; a verified
    Codex manager route -- or the repo-owner coordinator-token seat, which is
    the Codex coordinator by construction -- attributes to ``codex``. Callers
    reach this only after ``_verify_coordinator_capability`` has already granted
    the action, so the result is always an attributable, verified route: an
    action with no verifiable capability fails earlier in the write gate rather
    than defaulting to a name here.
    """
    if _claude_manager_identity() is not None:
        return CLAUDE_MANAGER_RUNNER
    return CODEX_RUNNER


@dataclass(frozen=True)
class TaskCtlResult:
    command: list[str]
    returncode: int
    stdout: str
    stderr: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.returncode == 0,
            "returncode": self.returncode,
            "command": self.command,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


def _resolve_repo_root_env(raw: str) -> Path:
    return Path(raw).expanduser().resolve()


def _implicit_windows_codex_repository_root() -> Path | None:
    """Resolve a repo-neutral Windows MCP from its owning VS Code window.

    Codex does not consistently propagate ``CODEX_THREAD_ID`` to stdio MCP
    children on Windows.  The shared route registry still carries a stronger
    local binding: the live extension-host PID that owns the repository
    window.  Accept that route only when the host is in this process's
    same-user ancestor chain and exactly one coherent Codex window matches.
    """

    try:
        registry = shared_router.list_known_repositories(limit=256)
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        return None
    if not isinstance(registry, dict) or not registry.get("ok"):
        return None

    matches: dict[tuple[str, str, str], Path] = {}
    parents: dict[int, int] | None = None
    current_sid: str | None = None
    snapshot_taken = False
    for record in registry.get("repositories", []):
        if not isinstance(record, dict):
            continue
        if not bool(record.get("extension_host_alive")) or bool(record.get("stale")):
            continue
        if str(record.get("selected_provider") or "").strip().lower() != "codex":
            continue
        extension_host_pid = int(record.get("extension_host_pid") or 0)
        if extension_host_pid <= 1:
            continue
        if not snapshot_taken:
            # One Toolhelp snapshot and one owner-SID lookup serve every
            # candidate record below instead of each of up to 256 records
            # separately re-enumerating the entire machine's process table.
            parents = _windows_process_parent_map()
            current_sid = _windows_process_owner_sid(os.getpid())
            snapshot_taken = True
        if not _pid_in_same_windows_user_ancestor_chain(
            extension_host_pid,
            max_depth=16,
            parents=parents,
            current_sid=current_sid,
        ):
            continue
        repo_id = str(record.get("repo_id") or "").strip()
        window_id = str(record.get("window_id") or "").strip()
        root_raw = str(record.get("repo_root") or "").strip()
        targets = record.get("targets")
        codex_target = targets.get("codex") if isinstance(targets, dict) else None
        route = codex_target.get("route") if isinstance(codex_target, dict) else None
        if not repo_id or not window_id or not root_raw or not isinstance(route, dict):
            continue
        capability_state = str(codex_target.get("capability_state") or "").strip().lower()
        if capability_state not in {"available", "ready", "route_pending"}:
            continue
        if str(route.get("repo_id") or "").strip() != repo_id:
            continue
        if str(route.get("window_id") or "").strip() != window_id:
            continue
        try:
            root = Path(root_raw).resolve()
        except (OSError, RuntimeError):
            continue
        matches[(repo_id, window_id, str(root))] = root

    if len(matches) != 1:
        return None
    return next(iter(matches.values()))


def _implicit_codex_repository_root() -> Path | None:
    """Resolve a repo-neutral Codex MCP process from its live chat route.

    Application-global Codex MCP registration intentionally contains no
    repository path.  A long-lived chat can therefore outlive the cwd from
    which its MCP child was first spawned.  Prefer the exact live
    ``provider/thread/window`` route over that stale cwd, while keeping all
    explicitly repo-bound extension/worker children unchanged.
    """

    if os.name == "nt":
        routed = _implicit_windows_codex_repository_root()
        if routed is not None:
            return routed

    thread_id = ""
    extension_host_pid = 0
    if (
        os.environ.get("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "").strip() == "codex_vscode"
        and (
            os.environ.get("VSCODE_IPC_HOOK_CLI")
            or os.environ.get("VSCODE_ESM_ENTRYPOINT")
            or os.environ.get("VSCODE_AGENT_FOLDER")
        )
    ):
        candidate = os.environ.get("CODEX_THREAD_ID", "").strip()
        if _UUID_RE.fullmatch(candidate):
            thread_id = candidate
    if not thread_id:
        pid = os.getppid()
        mux_pid = 0
        for _ in range(8):
            if pid <= 1:
                break
            proc = Path(f"/proc/{pid}")
            try:
                if proc.stat().st_uid != os.geteuid():
                    return None
                cmdline = proc.joinpath("cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8")
                status = proc.joinpath("status").read_text(encoding="utf-8")
                parent_pid = int(next(line.split()[1] for line in status.splitlines() if line.startswith("PPid:")))
            except (OSError, UnicodeDecodeError, StopIteration, ValueError):
                break
            if "aiworkhub-app-server-mux" in cmdline.lower():
                mux_pid = pid
                break
            pid = parent_pid
        if mux_pid:
            try:
                from . import app_server_mux

                instances = [
                    item for item in app_server_mux.list_live_sideband_instances(
                        app_server_mux.default_sideband_dir()
                    )
                    if item.pid == mux_pid and item.ready and item.is_owner_fresh
                ]
            except (OSError, RuntimeError, TypeError, ValueError):
                instances = []
            if len(instances) == 1:
                instance = instances[0]
                candidate = instance.active_thread_id or (
                    instance.owned_thread_ids[-1] if instance.owned_thread_ids else ""
                )
                if _UUID_RE.fullmatch(candidate):
                    thread_id = candidate
                    extension_host_pid = int(instance.parent_pid or 0)
    if not thread_id:
        return None
    resolved = shared_router.resolve_repository_route(
        provider="codex",
        thread_id=thread_id,
        extension_host_pid=extension_host_pid,
    )
    if not resolved.get("ok"):
        return None
    try:
        return Path(str(resolved["repo_root"])).resolve()
    except (KeyError, OSError, RuntimeError):
        return None


def repo_root() -> Path:
    """Return the canonical repository binding for this MCP process.

    ``AIWORKHUB_REPO_ROOT`` is the installable extension's canonical binding.
    ``AIWORKHUB_REPO`` remains a legacy explicit binding for old children and
    tests, but it must never silently override the canonical root.  A manager
    switch override is process-local and takes precedence over that legacy
    starting point.  Live Codex route discovery is used only for a genuinely
    repo-neutral process; it must never steal an explicitly bound child.
    """
    canonical_raw = os.environ.get("AIWORKHUB_REPO_ROOT", "").strip()
    legacy_raw = os.environ.get("AIWORKHUB_REPO", "").strip()
    if canonical_raw:
        canonical = _resolve_repo_root_env(canonical_raw)
        if legacy_raw:
            legacy = _resolve_repo_root_env(legacy_raw)
            if legacy != canonical:
                raise RuntimeError(
                    "repo_root_env_mismatch:"
                    f"AIWORKHUB_REPO_ROOT={canonical}:"
                    f"AIWORKHUB_REPO={legacy}"
                )
        return canonical
    if _PROCESS_REPO_ROOT_OVERRIDE is not None:
        return _PROCESS_REPO_ROOT_OVERRIDE
    if legacy_raw:
        return _resolve_repo_root_env(legacy_raw)
    routed = _implicit_codex_repository_root()
    if routed is not None:
        return routed
    return repository_state.resolve_repository_root(require_manifest=False)


def taskctl_path(repo: Path | None = None) -> Path:
    """Compatibility-only legacy path helper.

    The installable AIWorkHub runtime does not require or execute this path.
    Kept only for old tests/docs that compare historical taskctl locations.
    """
    root = repo or repo_root()
    return root / "AITools/taskctl.py"


def writes_allowed() -> bool:
    return os.environ.get("AIWORKHUB_ALLOW_WRITES", "0") == "1"


def scrub_coordinator_capability_from_environment() -> None:
    """Move late-bound coordinator configuration out of the inherited env.

    Delegates to the package-level scrub (``aiworkhub.refresh_coordinator_config``)
    so there is exactly one place that ever pops these env vars.
    """
    refresh_coordinator_config()


def _coordinator_taskctl_env() -> dict[str, str]:
    """Build an env that grants capability to one trusted taskctl process."""
    scrub_coordinator_capability_from_environment()
    configured_token, configured_path = coordinator_config()

    token_path, _is_repo_local = _resolve_coordinator_token_path(configured_path)
    try:
        file_token = token_path.read_text(encoding="utf-8").strip()
    except OSError:
        file_token = ""

    child_env = os.environ.copy()
    child_env.pop(COORDINATOR_TOKEN_ENV, None)
    child_env.pop(COORDINATOR_TOKEN_FILE_ENV, None)
    child_env[COORDINATOR_TOKEN_FILE_ENV] = str(token_path)
    token = file_token or configured_token
    if token:
        child_env[COORDINATOR_TOKEN_ENV] = token
    return child_env


def require_repo() -> Path:
    """Return the bound repository root.

    Standalone VSIX/runtime installs must work in arbitrary repositories that
    have never contained ``AITools/``. Storage readiness is checked by the
    concrete operation via ``task_store``; this helper must not require a
    legacy parent-repo script.
    """
    return repo_root()


def _is_write_command(args: list[str]) -> bool:
    return bool(args) and args[0] in WRITE_COMMANDS


def _audit_log_path(repo: Path | None = None) -> Path:
    """Resolve audit log path from env or default, relative to repo root."""
    env_path = os.environ.get("AIWORKHUB_AUDIT_LOG_PATH", "")
    if env_path:
        return Path(env_path).expanduser().resolve()
    root = repo or repo_root()
    return root / AUDIT_LOG_DEFAULT_REL


def _sanitize_env_for_audit() -> dict[str, str]:
    """Return env var NAMES (not values) relevant to write-gate decisions."""
    relevant = ["AIWORKHUB_ALLOW_WRITES", "AIWORKHUB_AUDIT_LOG_PATH"]
    return {k: "<set>" if k in os.environ else "<unset>" for k in relevant}


def write_audit_entry(
    tool_name: str,
    action: str,
    blocked_reason: str,
    *,
    repo: Path | None = None,
) -> dict[str, Any]:
    """Append a single audit entry to the JSONL audit log.

    Never logs secret/env values — only env var NAMES and set/unset status.
    Returns the entry dict that was written (or would have been written).
    Does not raise on IO errors; writes a warning to stderr instead.
    """
    entry: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tool_name": tool_name,
        "action": action,
        "blocked_reason": blocked_reason,
        "caller_info": {
            "pid": os.getpid(),
            "env_vars_checked": _sanitize_env_for_audit(),
        },
    }

    log_path = _audit_log_path(repo)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(
            f"[aiworkhub] WARNING: audit log write failed: {exc}",
            file=sys.stderr,
        )

    return entry


def run_taskctl(
    args: list[str],
    *,
    allow_write: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    runner: str | None = None,
    topic: str | None = None,
    coordinator_capability: bool = False,
) -> TaskCtlResult:
    """Native taskctl-compat dispatcher with explicit write protection.

    Older in-package callers were written against ``core.run_taskctl([...])``.
    Keep that API, but execute against this package's canonical
    ``.aiworkhub/tasking/task_queue.sqlite`` task engine directly. This path
    never shells out and never requires a repository-local ``AITools/`` tree.
    """

    scrub_coordinator_capability_from_environment()
    if not args:
        raise ValueError("taskctl args must not be empty")
    if coordinator_capability and args[0] not in COORDINATOR_COMMANDS:
        raise ValueError(
            "coordinator capability may only be passed to done, reject-review, release-launch, "
            "archive, restore, or recover-stale"
        )

    command = list(args)
    cmd = args[0]

    def _as_result(result: dict[str, Any]) -> TaskCtlResult:
        return TaskCtlResult(
            command=list(result.get("command") or command),
            returncode=int(result.get("returncode") if result.get("returncode") is not None else (0 if result.get("ok") else 1)),
            stdout=str(result.get("stdout") or ""),
            stderr=str(result.get("stderr") or ""),
        )

    def _value(flag: str, default: str | None = None) -> str | None:
        try:
            idx = args.index(flag)
        except ValueError:
            return default
        if idx + 1 >= len(args):
            return default
        return args[idx + 1]

    def _int_value(flag: str, default: int) -> int:
        raw = _value(flag)
        if raw is None:
            return default
        try:
            return max(0, min(int(raw), 5000_000_000))
        except ValueError:
            return default

    try:
        if cmd == "verify":
            readiness = task_store.storage_readiness(require_repo())
            return TaskCtlResult(
                command=command,
                returncode=0 if readiness.ready else 1,
                stdout=json.dumps(readiness.as_dict(), ensure_ascii=False),
                stderr="" if readiness.ready else readiness.reason,
            )
        if cmd in {"init-db", "init-repo"}:
            blocked = _canonical_write_gate("init-db", runner=runner, topic=topic)
            if blocked is not None:
                return _as_result({**blocked, "command": command})
            return _as_result(_canonical_result(
                ok=True,
                stdout=json.dumps(task_store.initialize_repository(require_repo()), ensure_ascii=False),
                command=command,
            ))
        if cmd == "list":
            return _as_result(list_tasks(
                status=_value("--status", "pending") or "pending",
                topic=_value("--topic"),
                limit=_int_value("--limit", 80),
            ))
        if cmd == "review-queue":
            return _as_result(review_queue())
        if cmd == "show":
            if len(args) < 2:
                return TaskCtlResult(command, 2, "", "show requires task_id")
            return _as_result(show_task(args[1]))
        if cmd == "export":
            selected_runner = _value("--runner", runner)
            if not selected_runner:
                return TaskCtlResult(command, 2, "", "export requires --runner")
            return _as_result(pending_for_runner(selected_runner, topic=_value("--topic", topic)))
        if cmd == "auto-pickup":
            selected_runner = _value("--runner", runner)
            if not selected_runner:
                return TaskCtlResult(command, 2, "", "auto-pickup requires --runner")
            return _as_result(auto_pickup(selected_runner, _value("--topic", topic)))
        if cmd == "claim-start":
            if len(args) < 2:
                return TaskCtlResult(command, 2, "", "claim-start requires task_id")
            selected_runner = _value("--runner", runner)
            selected_topic = _value("--topic", topic)
            if not selected_runner or not selected_topic:
                return TaskCtlResult(command, 2, "", "claim-start requires --runner and --topic")
            return _as_result(claim_start_exact(args[1], selected_runner, selected_topic, _value("--request-id", "") or ""))
        if cmd == "review":
            if len(args) < 2:
                return TaskCtlResult(command, 2, "", "review requires task_id")
            return _as_result(mark_review(args[1], runner=_value("--runner", runner), topic=_value("--topic", topic)))
        if cmd == "done":
            if len(args) < 2:
                return TaskCtlResult(command, 2, "", "done requires task_id")
            return _as_result(mark_done(args[1], runner=_value("--runner", runner), topic=_value("--topic", topic)))
        if cmd == "reject-review":
            if len(args) < 2:
                return TaskCtlResult(command, 2, "", "reject-review requires task_id")
            return _as_result(reject_review(args[1], reason=_value("--reason", "") or "", topic=_value("--topic", topic)))
        if cmd == "release-launch":
            if len(args) < 2:
                return TaskCtlResult(command, 2, "", "release-launch requires task_id")
            return _as_result(release_launch(
                args[1],
                claimed_by=_value("--claimed-by", "") or "",
                reason=_value("--reason", "") or "",
                topic=_value("--topic", topic),
            ))
        if cmd == "archive":
            if len(args) < 2:
                return TaskCtlResult(command, 2, "", "archive requires task_id")
            blocked = _canonical_write_gate("archive", runner=_value("--runner", runner), topic=_value("--topic", topic), coordinator_capability=coordinator_capability)
            if blocked is not None:
                return _as_result({**blocked, "command": command})
            ok, reason = task_store.archive_task(require_repo(), args[1], actor=_value("--runner", runner) or "dashboard", reason=_value("--reason", "") or "")
            return TaskCtlResult(command, 0 if ok else 1, reason, "" if ok else reason)
        if cmd == "restore":
            if len(args) < 2:
                return TaskCtlResult(command, 2, "", "restore requires task_id")
            blocked = _canonical_write_gate("restore", runner=_value("--runner", runner), topic=_value("--topic", topic), coordinator_capability=coordinator_capability)
            if blocked is not None:
                return _as_result({**blocked, "command": command})
            ok, reason = task_store.restore_task(require_repo(), args[1], actor=_value("--runner", runner) or "dashboard", reason=_value("--reason", "") or "")
            return TaskCtlResult(command, 0 if ok else 1, reason, "" if ok else reason)
        if cmd == "collision-guard":
            return _as_result(collision_guard(print_json="--print" in args or "--json" in args))
        if cmd == "callback-outbox-status":
            return _as_result(callback_outbox_status())
        # NF-2026-00280: the half-archived reconciliation report and the
        # transactional repair were operator surfaces added by NF-2026-00276 but
        # never wired to any reachable path, so their coverage did not exist.
        # Route them through the taskctl-compat dispatcher (the report is a pure
        # read; the repair mutates and so runs behind the write gate).
        if cmd == "archive-reconciliation-report":
            return _as_result(archive_reconciliation_report(print_json=True))
        if cmd == "repair-archive-inconsistencies":
            # NF-2026-00280 wired this repair to the dispatcher; the NF-2026-00244
            # rework closes the door it left open. A repair mutates archive and
            # task-store state, so -- exactly like its mutating siblings (done,
            # reject-review, release-launch, archive, restore) -- it must clear
            # _verify_coordinator_capability, not merely the AIWORKHUB_ALLOW_WRITES
            # safety catch. The capability is required unconditionally
            # (coordinator_capability=True, not the caller-supplied flag the
            # sibling *dispatch* rows thread through): there is no legitimate
            # non-coordinator caller, so the environment switch alone can never
            # authorize the write.
            blocked = _canonical_write_gate(
                "repair-archive-inconsistencies",
                runner=_value("--runner", runner),
                topic=_value("--topic", topic),
                coordinator_capability=True,
            )
            if blocked is not None:
                return _as_result({**blocked, "command": command})
            return _as_result(repair_archive_inconsistencies(
                actor=_value("--actor", runner) or "operator", print_json=True
            ))
        if cmd == "usage-report":
            return _as_result(usage_report(runner=_value("--runner", runner), topic=_value("--topic", topic), status=_value("--status")))
        if cmd == "usage":
            if len(args) < 2:
                return TaskCtlResult(command, 2, "", "usage requires task_id")
            return _as_result(record_usage(
                args[1],
                runner=_value("--runner", runner) or "",
                topic=_value("--topic", topic),
                model=_value("--model", ""),
                requested_model=_value("--requested-model", ""),
                observed_model=_value("--observed-model", ""),
                model_observed="--model-observed" in args,
                role=_value("--role", "worker"),
                provider=_value("--provider", ""),
                source=_value("--source", ""),
                note=_value("--note", ""),
                input_tokens=_int_value("--input-tokens", 0),
                output_tokens=_int_value("--output-tokens", 0),
                visible_output_tokens=_int_value("--visible-output-tokens", 0),
                reasoning_output_tokens=_int_value("--reasoning-output-tokens", 0),
                total_tokens=_int_value("--total-tokens", 0),
                cached_input_tokens=_int_value("--cached-input-tokens", 0),
                cache_creation_input_tokens=_int_value("--cache-creation-input-tokens", 0),
                cache_write_input_tokens=_int_value("--cache-write-input-tokens", 0),
                usage_observed=True if "--usage-observed" in args else None,
                telemetry_reason=_value("--telemetry-reason", ""),
                cache_metrics_observed="--cache-metrics-observed" in args,
                cost_usd=float(_value("--cost-usd", "0") or 0),
                cost_observed="--cost-observed" in args,
            ))
        if cmd == "export-jsonl":
            return _as_result(export_jsonl(runner=_value("--runner", runner), topic=_value("--topic", topic)))
    except Exception as exc:
        return TaskCtlResult(command, 1, "", f"native_task_command_failed:{type(exc).__name__}:{str(exc)[:500]}")

    return TaskCtlResult(command, 127, "", f"unsupported_native_task_command:{cmd}")


# Card-scoped write actions an exact card owner may perform on its own card.
# ``launch-failed`` is the release half of the reserve->claim boundary: the
# owner that legally created a claim must be able to release it, otherwise a
# reconciled reservation strands its card in processing/claimed forever.
_CARD_SCOPED_ACTIONS = frozenset(
    {"claim-start", "launch-blocked", "launch-failed", "review", "usage"}
)


def _task_id_from_write_args(args: list[str]) -> str | None:
    if not args or args[0] not in _CARD_SCOPED_ACTIONS:
        return None
    if len(args) < 2:
        return None
    task_id = str(args[1])
    return task_id if task_id else None


def _check_card_scoped_write_authority(
    args: list[str],
    runner: str | None,
    topic: str | None,
) -> dict[str, Any]:
    """Allow exact one-off card owners without widening the static matrix."""
    action = args[0] if args else ""
    if action not in _CARD_SCOPED_ACTIONS:
        return {"allowed": False, "reason": f"card_scoped_action_not_allowed:{action}"}
    if runner == CODEX_RUNNER and action != "launch-blocked":
        return {"allowed": False, "reason": "card_scoped_codex_forbidden"}
    if runner is None or topic is None:
        return {"allowed": False, "reason": "runner_and_topic_required_for_card_scoped_authority"}
    runner_reason = _is_malformed_identity_token(runner)
    if runner_reason:
        return {"allowed": False, "reason": f"malformed_runner:{runner_reason}"}
    topic_reason = _is_malformed_identity_token(topic)
    if topic_reason:
        return {"allowed": False, "reason": f"malformed_topic:{topic_reason}"}
    task_id = _task_id_from_write_args(args)
    if task_id is None:
        return {"allowed": False, "reason": "card_scoped_task_id_required"}
    task_reason = _is_malformed_identity_token(task_id)
    if task_reason:
        return {"allowed": False, "reason": f"malformed_task_id:{task_reason}"}
    card, error = _live_card(task_id)
    lookup_failure = error.get("lookup_failure") if isinstance(error, dict) else None
    if isinstance(lookup_failure, str) and lookup_failure:
        # Task DB unreadable (e.g. canonical_db_unavailable:SQLITE_IOERR): storage, not a card-row fact.
        reason = f"card_scoped_task_lookup_failed:{lookup_failure}"
        return {"allowed": False, "reason": reason, "detail": lookup_failure}
    if error:
        # The card was read and is absent or carries a different task_id.
        return {"allowed": False, "reason": "card_scoped_task_unresolved"}
    assert card is not None
    card_runner = card.get("runner")
    runner_matches = (
        isinstance(card_runner, str)
        and canonical_runner_id(runner, (card_runner,)) == card_runner
    )
    if card.get("task_id") != task_id or not runner_matches or card.get("topic") != topic:
        return {"allowed": False, "reason": "card_scoped_identity_mismatch"}
    claimed_by = str(card.get("claimed_by") or "")
    lifecycle = _lifecycle_state(card)
    if action == "launch-blocked":
        worker_status = str(card.get("worker_status") or "unclaimed")
        if lifecycle == "pending" and worker_status == "unclaimed" and not claimed_by:
            return {"allowed": True, "reason": "card_scoped_launch_blocker_allowed"}
        return {
            "allowed": False,
            "reason": f"card_scoped_launch_blocker_ineligible:{lifecycle}",
        }
    if action == "claim-start":
        worker_status = str(card.get("worker_status") or "unclaimed")
        if lifecycle == "pending" and worker_status == "unclaimed" and not claimed_by:
            return {"allowed": True, "reason": "card_scoped_claim_start_allowed"}
        if (
            lifecycle == "processing"
            and worker_status == "claimed"
            and claimed_by == card_runner
            and not str(card.get("launch_request_id") or "")
        ):
            # ``auto-pickup`` owns the claim but has no process request yet.
            # Permit only the exact card owner to enter the narrower
            # claim-start path; task_engine then compare-and-swaps the concrete
            # launch_request_id and rejects concurrent/different requests.
            return {"allowed": True, "reason": "card_scoped_launch_attach_allowed"}
        if lifecycle == "blocked" and topic == "quality_review" and not _rlr.reviewer_auth_relaunch_refusal(card):
            return {"allowed": True, "reason": _rlr.REVIEWER_AUTH_RELAUNCH_ALLOWED_REASON}  # NF-2026-02622
        return {"allowed": False, "reason": f"card_scoped_claim_start_ineligible:{lifecycle}"}
    if claimed_by != card_runner:
        return {"allowed": False, "reason": f"card_scoped_claimed_by_mismatch:{claimed_by}"}
    if action == "review":
        if lifecycle == "processing":
            return {"allowed": True, "reason": "card_scoped_review_allowed"}
        return {"allowed": False, "reason": f"card_scoped_review_ineligible:{lifecycle}"}
    if lifecycle in {"processing", "review"}:
        return {"allowed": True, "reason": "card_scoped_usage_allowed"}
    return {"allowed": False, "reason": f"card_scoped_usage_ineligible:{lifecycle}"}


def health() -> dict[str, Any]:
    root = repo_root()
    readiness = task_store.storage_readiness(root)
    verify = _canonical_result(
        ok=readiness.ready,
        returncode=0 if readiness.ready else 1,
        stdout=json.dumps(readiness.as_dict(), ensure_ascii=False),
        stderr="" if readiness.ready else readiness.reason,
        command=["verify"],
    )
    return {
        "ok": readiness.ready,
        "repo": str(root),
        "task_engine": "native_aiworkhub",
        "runtime_storage": str(Path(repository_state.HUB_DIRNAME)),
        "writes_allowed": writes_allowed(),
        "verify": verify,
        "storage": readiness.as_dict(),
    }


def review_queue() -> dict[str, Any]:
    command = ["review-queue"]
    def _review_substatus(row: Mapping[str, Any]) -> str:
        terminal = row.get("terminal_review")
        return str(
            row.get("terminal_substatus")
            or (terminal.get("substatus") if isinstance(terminal, Mapping) else "")
            or ""
        )

    try:
        # NF-2026-02358: list every review card; one awaiting its receipt is marked waiting.
        rows = [
            row
            for row in task_store.list_review_queue_cards(repo_root(), limit=5000)
            if _review_substatus(row) != "finalize_failed"
        ][:500]
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)

    def _waiting_marker(row: Mapping[str, Any]) -> str:
        if _review_substatus(row) != "review_ready":
            return ""
        return "" if task_store.manager_ready_marker(row) is not None else " (waiting_reviewers)"

    lines = [f"=== {_review_queue_title()} ({len(rows)}) ==="]
    lines.extend(
        f"  [{r.get('topic') or '?'}] [{r.get('runner') or '?'}] {r.get('task_id') or ''}"
        f"{_waiting_marker(r)}"
        for r in rows
    )
    return _canonical_result(ok=True, returncode=0, stdout="\n".join(lines), command=command)


def _review_queue_title() -> str:
    """``<Provider> Review Queue`` for the current manager, else a neutral title."""
    try:
        provider = str(_current_chat_provider() or "").strip()
    except Exception:  # noqa: BLE001 - an unresolvable manager keeps the neutral title
        provider = ""
    return f"{provider.capitalize()} Review Queue" if provider else "Review Queue"


def list_tasks(status: str = "pending", topic: str | None = None, limit: int = 80) -> dict[str, Any]:
    """Stdout stays the exact ``taskctl.py cmd_list`` compact-line format
    (``[bucket] [topic] [runner] task_id``) -- ``dashboard.py::parse_task_list``
    and ``completion_inbox.py::_parse_list_task_ids`` both regex-parse this
    stdout and must keep working unchanged."""
    command = ["list", "--status", status]
    if topic:
        command.extend(["--topic", topic])
    command.extend(["--limit", str(limit)])
    try:
        rows = task_store.list_tasks(repo_root(), status=status, limit=5000)
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    if topic:
        rows = [r for r in rows if r.get("topic") == topic]
    rows = rows[: max(1, int(limit))]
    lines = [
        f"[{r.get('status') or 'pending'}] [{r.get('topic') or '?'}] [{r.get('runner') or '?'}] "
        f"{r.get('task_id') or ''}"
        for r in rows
    ]
    stdout = "\n".join(lines)
    return _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)


# Bottleneck audit T6 (2026-09-01): one two-file card rendered ~45-95KB because
# the retained rework workspace carries three per-file hash maps (tree,
# workspace and parent baselines, ~90 entries each).  A manager lookup needs
# the identity of those maps, not their bytes; the maps stay intact in the
# store and in every internal consumer, only the summary-first render folds
# them.
_BASELINE_MAP_KEYS = frozenset({"tree_baseline", "workspace_baseline", "parent_baseline"})
_BASELINE_SUMMARY_MIN_ENTRIES = 8


def summarize_card_baselines(value: Any, *, depth: int = 0) -> Any:
    """Return ``value`` with large baseline hash maps folded to count plus digest."""

    if depth > 24:
        return value
    if isinstance(value, dict):
        folded: dict[str, Any] = {}
        for key, item in value.items():
            if (
                str(key) in _BASELINE_MAP_KEYS
                and isinstance(item, dict)
                and len(item) >= _BASELINE_SUMMARY_MIN_ENTRIES
            ):
                folded[key] = tree_baseline_projection.baseline_stand_in(item)
                continue
            folded[key] = summarize_card_baselines(item, depth=depth + 1)
        return folded
    if isinstance(value, list):
        return [summarize_card_baselines(item, depth=depth + 1) for item in value]
    return value


# The baseline fold above covers the three hash maps only. Evidence blobs --
# raw validation stdout, quality-gate reports, worker-MCP-gate receipts -- are
# never folded and dominate a summary-mode card: over the 400 most recent
# terminal cards, terminal_review.evidence + accept_evidence are 58% (p50) /
# 65% (p90) of the summary render, evidence.validation alone 72% of that, and
# the manager extracts verdict, failing command and counts by eye or spills
# the reply to disk and dissects it with jq. Verdict, failed_count, the first
# failure and a content hash are derivable here; the full blob stays in the
# store and one ``detail="evidence"`` call away.
CARD_EVIDENCE_PATHS: tuple[tuple[str, ...], ...] = (
    ("terminal_review", "evidence", "validation"),
    ("terminal_review", "evidence", "quality_gate"),
    ("terminal_review", "evidence", "quality_review"),
    ("terminal_review", "evidence", "quality_review_receipt"),
    ("terminal_review", "evidence", "worker_mcp_gate"),
    ("terminal_review", "evidence", "workspace"),
    ("accept_evidence", "validation"),
    ("accept_evidence", "quality_gate"),
)
EVENT_EVIDENCE_PATHS: tuple[tuple[str, ...], ...] = (
    ("validation",),
    ("quality_gate",),
    ("worker_mcp_gate",),
    ("token_budget",),
    ("project_context",),
)
_EVIDENCE_ERROR_CHARS = 300
_EVIDENCE_LIST_PREVIEW = 8


def _evidence_identity(value: Any) -> tuple[int, str]:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    encoded = canonical.encode("utf-8")
    return len(encoded), hashlib.sha256(encoded).hexdigest()


def _evidence_text(*candidates: Any) -> str:
    for candidate in candidates:
        if isinstance(candidate, list):
            candidate = " ".join(str(part) for part in candidate)
        text = str(candidate or "").strip()
        if text:
            return text[:_EVIDENCE_ERROR_CHARS]
    return ""


def _fold_validation(entries: list[Any], folded: dict[str, Any]) -> None:
    rows = [entry for entry in entries if isinstance(entry, dict)]
    failed = [
        entry for entry in rows
        if entry.get("timed_out") or entry.get("stalled") or entry.get("returncode") not in (0, None)
    ]
    folded["verdict"] = "failed" if failed else ("passed" if rows else "empty")
    folded["command_count"] = len(rows)
    folded["failed_count"] = len(failed)
    if failed:
        first = failed[0]
        folded["first_failure"] = {
            "command": _evidence_text(first.get("command"), first.get("declared_command")),
            "rc": first.get("returncode"),
            "error": _evidence_text(
                first.get("failure_reason"),
                first.get("error"), first.get("stderr_tail"), first.get("stderr_head"),
                first.get("stdout_tail"),
            ),
        }


def _fold_quality_gate(value: dict[str, Any], folded: dict[str, Any]) -> None:
    passed = value.get("passed")
    if passed is True:
        folded["verdict"] = "passed"
    elif passed is False:
        folded["verdict"] = "failed"
    else:
        folded["verdict"] = str(value.get("quality_verdict") or value.get("reason") or "not_applicable")
    checks = [check for check in (value.get("checks") or []) if isinstance(check, dict)]
    failed = [
        check for check in checks
        if check.get("passed") is False
        or str(check.get("status") or "").lower() in {"failed", "error", "blocked", "timeout"}
    ]
    folded["check_count"] = len(checks)
    folded["failed_count"] = len(failed)
    folded["blocking_count"] = len(value.get("blocking_checks") or [])
    if value.get("reason"):
        folded["reason"] = _evidence_text(value.get("reason"))
    if failed:
        first = failed[0]
        folded["first_failure"] = {
            "command": _evidence_text(
                first.get("executed_command"), first.get("command"), first.get("check_id")
            ),
            "rc": first.get("returncode"),
            "error": _evidence_text(first.get("error"), first.get("summary")),
        }


def _fold_worker_mcp_gate(value: dict[str, Any], folded: dict[str, Any]) -> None:
    missing = list(value.get("missing_tools") or [])
    stale = list(value.get("stale_tools") or [])
    folded["status"] = "satisfied" if value.get("satisfied") else "unsatisfied"
    folded["gated"] = bool(value.get("gated"))
    folded["failed_count"] = len(missing) + len(stale)
    if missing:
        folded["missing_tools"] = [str(tool) for tool in missing[:_EVIDENCE_LIST_PREVIEW]]
    if stale:
        folded["stale_tools"] = [str(tool) for tool in stale[:_EVIDENCE_LIST_PREVIEW]]
    if value.get("reason"):
        folded["reason"] = _evidence_text(value.get("reason"))


def _fold_evidence(key: str, value: Any) -> Any:
    """Fold one evidence blob to identity plus the facts a review reads."""

    if not isinstance(value, (dict, list)):
        return value
    size, digest = _evidence_identity(value)
    folded: dict[str, Any] = {"summarized": True, "bytes": size, "sha256": digest}
    if key == "validation" and isinstance(value, list):
        _fold_validation(value, folded)
    elif key == "quality_gate" and isinstance(value, dict):
        _fold_quality_gate(value, folded)
    elif key == "worker_mcp_gate" and isinstance(value, dict):
        _fold_worker_mcp_gate(value, folded)
    elif key == "token_budget" and isinstance(value, dict):
        folded["status"] = "enforcing" if value.get("enforcing") else (
            "observed" if value.get("telemetry_observed") else "unobserved"
        )
        for field in ("accepted_total_tokens", "cap_tokens", "report_count"):
            folded[field] = value.get(field)
    elif key == "project_context" and isinstance(value, dict):
        folded["status"] = "delivered" if value.get("bundle_bytes") else "absent"
        folded["bundle_bytes"] = value.get("bundle_bytes")
        folded["bundle_sha256"] = value.get("bundle_sha256")
    elif key == "workspace" and isinstance(value, dict):
        folded["request_id"] = value.get("request_id")
        folded["path"] = value.get("path")
        folded["base_oid"] = value.get("base_oid")
        folded["allowed_writes_count"] = len(value.get("allowed_writes") or [])
        folded["inherited_rework_paths_count"] = len(value.get("inherited_rework_paths") or [])
    elif key == "quality_review" and isinstance(value, dict):
        for field in ("lens", "adapter_id", "packet_sha256", "target_request_id"):
            folded[field] = value.get(field)
    elif key == "quality_review_receipt" and isinstance(value, dict):
        report = value.get("report") if isinstance(value.get("report"), dict) else {}
        authority = value.get("authority") if isinstance(value.get("authority"), dict) else {}
        folded["status"] = authority.get("terminal_state")
        folded["lens"] = report.get("lens")
        folded["provider"] = report.get("provider")
        folded["findings_count"] = len(report.get("findings") or [])
        folded["submission_id"] = value.get("submission_id")
        folded["packet_sha256"] = value.get("packet_sha256")
    if isinstance(value, dict):
        folded["keys"] = sorted(str(item) for item in value)[:16]
    return folded


def summarize_evidence(
    value: Any, *, paths: tuple[tuple[str, ...], ...] = CARD_EVIDENCE_PATHS
) -> Any:
    """Return a copy of ``value`` with the named evidence blobs folded.

    ``paths`` defaults to the card paths (``terminal_review.evidence.*`` and
    ``accept_evidence.*``); pass ``EVENT_EVIDENCE_PATHS`` for a process
    event row. Only dicts along a path are copied, so the stored object is
    never mutated and unrelated fields are exact.
    """

    if not isinstance(value, dict):
        return value
    result = dict(value)
    for path in paths:
        *parents, leaf = path
        node = result
        for key in parents:
            child = node.get(key)
            if not isinstance(child, dict):
                node = None
                break
            child = dict(child)
            node[key] = child
            node = child
        if node is not None and isinstance(node.get(leaf), (dict, list)):
            node[leaf] = _fold_evidence(leaf, node[leaf])
    return result


def show_task(task_id: str, *, full: bool = True) -> dict[str, Any]:
    command = ["show", task_id]
    try:
        card = task_store.get_task(repo_root(), task_id)
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    except sqlite3.DatabaseError as exc:
        # NF-2026-02131: a storage error on the card read is named, never raised raw.
        detail = task_store._DB_UNAVAILABLE_PREFIX + task_store._sqlite_error_detail(exc)
        return _canonical_result(ok=False, returncode=1, stderr=detail, command=command)
    if card is None:
        return _canonical_result(ok=True, returncode=0, stdout=f"Task not found: {task_id}", command=command)
    rendered = card if full else summarize_card_baselines(card)
    stdout = json.dumps(rendered, indent=2, ensure_ascii=False, default=str)
    return _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)


def pending_for_runner(runner: str, topic: str | None = None) -> dict[str, Any]:
    """Matches ``AITools/taskctl.py::_cmd_export``: pending-only, JSONL rows."""
    command = ["export", "--runner", runner]
    if topic:
        command.extend(["--topic", topic])
    try:
        rows = task_store.list_tasks(repo_root(), status="pending", limit=5000)
    except task_store.TaskStoreError as exc:
        result = _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
        result["jsonl_rows"] = []
        return result
    filtered = [r for r in rows if r.get("runner") == runner and (topic is None or r.get("topic") == topic)]
    stdout = "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in filtered)
    result = _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    result["jsonl_rows"] = filtered
    return result


def auto_pickup(runner: str, topic: str | None = None) -> dict[str, Any]:
    command = ["auto-pickup", "--runner", runner]
    if topic:
        command.extend(["--topic", topic])
    blocked = _canonical_write_gate("auto-pickup", runner=runner, topic=topic)
    if blocked is not None:
        return blocked
    try:
        cards = _full_cards_for_plan()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    ready_ids = set(task_plan.build_snapshot(cards)["ready"])
    eligible = eligible_dryrun_candidates(cards, runner, topic, ready_ids=ready_ids)
    if not eligible:
        return _canonical_result(
            ok=False, returncode=1, stderr=f"no_eligible_task:runner={runner}:topic={topic}", command=command
        )
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    # One colliding candidate at the head of the queue must not starve the ready
    # cards behind it. Scan every eligible candidate in order, skipping any whose
    # atomic claim loses the unclaimed+pending guard (already claimed, blocked,
    # or retired since the snapshot was taken), and report what was shadowed so
    # the operator can see the queue was not empty -- it was shadowed.
    skipped: list[dict[str, Any]] = []
    claimed_task_id: str | None = None
    try:
        for candidate in eligible:
            task_id = str(candidate["task_id"])
            row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            try:
                stored_card = json.loads(row["card_json"] or "{}") if row is not None else {}
            except (TypeError, json.JSONDecodeError):
                stored_card = {}
            if not isinstance(stored_card, dict):
                stored_card = {}
            try:
                claim_epoch = int(stored_card.get("claim_epoch") or 0) + 1
            except (TypeError, ValueError):
                claim_epoch = 1
            prior_episode = task_store.begin_claim_episode(stored_card)
            stored_card.update(
                claim_epoch=claim_epoch,
                status="processing",
                worker_status="claimed",
                claimed_by=runner,
            )
            cur = conn.execute(
                "UPDATE tasks SET card_json=?, worker_status='claimed', status='processing', claimed_by=?, "
                "claimed_at=?, started_at=?, completed_at=NULL, updated_at=? "
                "WHERE task_id=? AND worker_status='unclaimed' AND status='pending'",
                (json.dumps(stored_card, ensure_ascii=False), runner, now, now, now, task_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                skipped.append({"task_id": task_id, "reason": "claim_conflict"})
                continue
            conn.execute(
                "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
                (
                    task_id,
                    "auto_pickup",
                    runner,
                    json.dumps(
                        {
                            "runner": runner,
                            "topic": topic,
                            "claim_epoch": claim_epoch,
                            "prior_episode": prior_episode,
                            "skipped_candidates": skipped,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            conn.commit()
            claimed_task_id = task_id
            break
    finally:
        conn.close()
    if claimed_task_id is None:
        result = _canonical_result(
            ok=False,
            returncode=1,
            stderr=f"no_claimable_task:runner={runner}:topic={topic}",
            command=command,
        )
        result["skipped_candidates"] = skipped
        return result
    card = task_store.get_task(repo_root(), claimed_task_id)
    stdout = json.dumps(card, ensure_ascii=False, default=str) if card else ""
    result = _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    result["skipped_candidates"] = skipped
    return result


def claim_start_exact(
    task_id: str, runner: str, topic: str, request_id: str = ""
) -> dict[str, Any]:
    """Atomic exact-task claim/start against the canonical task store."""
    command = ["claim-start", task_id, "--runner", runner, "--topic", topic]
    if request_id:
        command.extend(["--request-id", request_id])
    blocked = _canonical_write_gate("claim-start", runner=runner, topic=topic, task_id=task_id)
    if blocked is not None:
        return blocked
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        row = conn.execute(
            "SELECT runner, topic, card_json FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if row is None:
            conn.rollback()
            return _canonical_result(ok=False, returncode=1, stderr=f"task_not_found:{task_id}", command=command)
        try:
            stored_card = json.loads(row["card_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            stored_card = {}
        if not isinstance(stored_card, dict):
            stored_card = {}
        stored_runner = str(row["runner"] or stored_card.get("runner") or "")
        stored_topic = str(row["topic"] or stored_card.get("topic") or "")
        if stored_runner != runner or stored_topic != topic:
            conn.rollback()
            return _canonical_result(
                ok=False, returncode=1, stderr=f"identity_mismatch:task_id={task_id}", command=command
            )
        try:
            claim_epoch = int(stored_card.get("claim_epoch") or 0) + 1
        except (TypeError, ValueError):
            claim_epoch = 1
        prior_episode = task_store.begin_claim_episode(stored_card)
        stored_card.update(
            claim_epoch=claim_epoch,
            # A new episode owns its own launch request and inherits none.  A
            # stale id left on the card by a previous episode is compared against
            # the next launch's request by every check that guards the claim, so
            # inheriting one refuses the very launch this claim is for
            # (NF-2026-01192).  ``task_engine``'s claim already set this field
            # explicitly; this is the same rule on the CLI claim-start route.
            launch_request_id=request_id,
            status="processing",
            worker_status="claimed",
            claimed_by=runner,
        )
        cur = conn.execute(
            "UPDATE tasks SET card_json=?, runner=?, topic=?, worker_status='claimed', status='processing', claimed_by=?, "
            "claimed_at=?, started_at=?, completed_at=NULL, updated_at=? "
            "WHERE task_id=? AND worker_status='unclaimed' AND status='pending'",
            (json.dumps(stored_card, ensure_ascii=False), runner, topic, runner, now, now, now, task_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return _canonical_result(
                ok=False, returncode=1, stderr=f"claim_conflict:task_id={task_id}", command=command
            )
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (
                task_id,
                "claim_start",
                runner,
                json.dumps(
                    {
                        "runner": runner,
                        "topic": topic,
                        "request_id": request_id,
                        "claim_epoch": claim_epoch,
                        "prior_episode": prior_episode,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    card = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card, ensure_ascii=False, default=str) if card else ""
    return _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)


# ---------------------------------------------------------------------------
# B118: read-only auto-pickup DRY-RUN preview.
#
# Reports which task ``auto_pickup`` WOULD claim for a (runner, topic) WITHOUT
# mutating the parent queue and WITHOUT touching the write gate. It never
# invokes the write-gated ``auto-pickup`` taskctl command; it reuses only the
# read-only ``export`` command (see ``pending_for_runner``) and then replicates
# the exact candidate-selection predicate of ``taskctl.cmd_auto_pickup``
# (AITools/taskctl.py:953-1018): the first card that is unclaimed + pending +
# runner-matched + topic-matched. The real claim path (``auto_pickup``) stays
# behind the existing ``AIWORKHUB_ALLOW_WRITES`` gate; this preview offers
# no alternate write path and cannot bypass that gate.
# ---------------------------------------------------------------------------

def _lifecycle_state(card: dict[str, Any]) -> str:
    """Compact lifecycle state — faithful local replica of
    ``taskdb.canonical_status`` (AITools/taskdb.py:115-134).

    Kept as a local copy so this MCP module stays import-light (no parent
    ``AITools`` dependency). It MUST stay in sync with the helper it mirrors;
    it is a deterministic classifier, not a runtime cue router.
    """
    status = str(card.get("status") or "").strip().lower()
    worker_status = str(card.get("worker_status") or "").strip().lower()
    if status == "archived":
        return "archived"
    if status in {"finished", "completed", "stale_already_done"} or worker_status == "done":
        return "finished"
    if status.startswith("blocked") or worker_status.startswith(("blocked", "deferred")):
        return "blocked"
    if status in {"review", "ready_for_review", "codex_review", "awaiting_review"} or worker_status in {
        "review",
        "ready_for_review",
        "codex_review",
        "awaiting_review",
    }:
        return "review"
    if status in {"processing", "in_progress"} or worker_status in {"claimed", "in_progress"}:
        return "processing"
    # Mirror ``task_store.canonical_status`` (task_store.py:611): a reviewer-
    # declared ``superseded`` card is closed -- its successor carries the work --
    # not fresh pending work. Folding it into ``pending`` (the drift this fixes)
    # made a replaced card reappear on planning surfaces as work still waiting.
    if status == "superseded" or worker_status == "superseded":
        return "superseded"
    return "pending"


def _transient_retry_backoff_active(card: Mapping[str, Any], now: str) -> bool:
    """True while a transiently-retried card is still inside its backoff window.

    ``retry_not_before`` is written only by ``task_store.mark_transient_retry``,
    so no card that predates R4 carries one and nothing else changes. An
    unparsable or absent value is treated as elapsed: a malformed timestamp must
    never be able to park a card forever, and the retry budget on the card is
    what bounds the loop in any case.
    """
    raw = str(card.get("retry_not_before") or "").strip()
    if not raw:
        return False
    try:
        deadline = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    try:
        current = datetime.fromisoformat(now)
    except ValueError:
        return False
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current < deadline


def eligible_dryrun_candidates(
    rows: list[dict[str, Any]],
    runner: str,
    topic: str | None = None,
    *,
    ready_ids: set[str] | None = None,
    now: str | None = None,
) -> list[dict[str, Any]]:
    """Ordered list of cards ``auto_pickup`` would consider claimable, mirroring
    the ``taskctl.cmd_auto_pickup`` predicate. Pure: no IO, no mutation.

    A card is eligible iff, in order:
      * worker_status (default 'unclaimed') == 'unclaimed'
      * lifecycle state == 'pending'
      * runner matches exactly
      * topic matches (``topic is None`` -> any topic)
      * ``ready_ids is None`` (no Plan-DAG filtering requested) OR the card's
        task_id is in ``ready_ids`` -- i.e. every ``depends_on`` entry has
        reached the ``finished`` lifecycle state and its ``allowed_writes``
        does not overlap an in-place canonical writer's (no worktree), per
        ``task_plan.build_snapshot``; worktree overlap is advisory (NF-2026-01126).
        Cards with no ``depends_on`` and no such overlap are unaffected.
      * its transient-retry backoff has elapsed (R4/NF-2026-00646). A card
        returned to ``pending`` because the PROVIDER failed transiently is
        genuinely claimable, just not this instant; re-claiming it inside the
        window would spend its whole retry budget against the same 429.

    ``now`` is the instant the backoff is measured against, defaulting to the
    current UTC time. It is a parameter so this stays a pure function of its
    inputs and a test can state the instant instead of sleeping.

    Order is preserved; ``auto_pickup`` claims element ``[0]``.
    """
    current = now or datetime.now(timezone.utc).isoformat()
    out: list[dict[str, Any]] = []
    for c in rows:
        worker_status = str(c.get("worker_status", "unclaimed") or "unclaimed").strip().lower()
        if worker_status != "unclaimed":
            continue
        if _lifecycle_state(c) != "pending":
            continue
        if c.get("runner") != runner:
            continue
        if topic is not None and c.get("topic") != topic:
            continue
        if ready_ids is not None and str(c.get("task_id")) not in ready_ids:
            continue
        if _transient_retry_backoff_active(c, current):
            continue
        out.append(c)
    return out


def _full_cards_for_plan() -> list[dict[str, Any]]:
    """Every canonical card in this repo, merged with its ``card_json`` (so
    ``allowed_writes``/``depends_on`` are present) -- the input ``task_plan``
    needs to build a DAG snapshot."""
    # One bounded snapshot replaces the historical ``list_tasks`` + one
    # ``get_task`` connection/quick-check per row.  The batch decoder is the
    # same one used by ``get_task``, so this changes cost, not plan semantics.
    return task_store.list_task_cards(repo_root(), limit=5000)


def _summary_cards_for_plan() -> list[dict[str, Any]]:
    """The same bounded snapshot as :func:`_full_cards_for_plan`, reduced to
    the columns and card_json paths ``task_plan.build_snapshot`` reads
    (``task_store.TASK_SUMMARY_PROJECTION``), so the read-only plan snapshot
    never decodes each card's history/evidence (NF-2026-02114). Claim and
    supersede paths keep the full read."""
    return task_store.list_task_cards(
        repo_root(), limit=5000, projection=task_store.TASK_SUMMARY_PROJECTION
    )


def task_plan_snapshot() -> dict[str, Any]:
    """Read-only Plan-DAG snapshot: dependencies, blockers, write-scope
    overlaps, and the deterministic set of task_ids ready to be claimed."""
    # Local import: launch_dependency_gate imports core at module level.
    from . import launch_dependency_gate

    cards = _summary_cards_for_plan()
    # NF-2026-02550: a finished dependency blocks here exactly when the launch
    # gate would refuse it -- same predicate, same bound repository.
    snapshot = task_plan.build_snapshot(
        cards,
        dependency_refusal=launch_dependency_gate.dependency_refusal_for_plan(repo_root()),
    )
    return {
        "ok": True,
        "schema_id": "aiworkhub.task_plan_snapshot.v1",
        **snapshot,
    }


def _compact_card(
    card: dict[str, Any],
    *,
    depends_on: list[str] | None = None,
    blockers: list[str] | None = None,
) -> dict[str, Any]:
    """Token-bounded summary of a card for the dry-run report."""
    out = {
        "task_id": card.get("task_id"),
        "runner": card.get("runner"),
        "topic": card.get("topic"),
        "mode": card.get("mode"),
        "worker_status": card.get("worker_status", "unclaimed"),
        "priority": card.get("priority"),
        "objective": str(card.get("objective", ""))[:160],
        "depends_on": depends_on if depends_on is not None else (card.get("depends_on") or []),
    }
    if blockers:
        out["blockers"] = blockers
    return out


def auto_pickup_dryrun(runner: str, topic: str | None = None) -> dict[str, Any]:
    """READ-ONLY preview of ``auto_pickup``: report the task that WOULD be
    claimed for ``(runner, topic)`` without mutating the parent queue and
    without touching the write gate.

    Contract (all invariants asserted by the B118 smoke test):
      * Never invokes the write-gated ``auto-pickup`` command — the only
        subprocess is the read-only ``export`` command via ``pending_for_runner``.
      * Leaves the parent queue byte-identical (no card status change).
      * Respects the ``--runner``/``--topic`` filters and reports the filtering.
      * Does NOT bypass ``AIWORKHUB_ALLOW_WRITES``; the real claim path
        (``auto_pickup`` / ``aiworkhub_task_auto_pickup``) stays write-gated.
    """
    export_result = pending_for_runner(runner=runner, topic=topic)
    rows = export_result.get("jsonl_rows", []) or []

    dag_error: str | None = None
    snapshot: dict[str, Any] | None = None
    try:
        cards = _full_cards_for_plan()
        snapshot = task_plan.build_snapshot(cards)
        ready_ids = set(snapshot["ready"])
    except task_store.TaskStoreError as exc:
        # Fail closed: if the DAG snapshot cannot be built, report zero
        # ready tasks rather than falling back to an unfiltered (DAG-blind)
        # eligibility check.
        dag_error = str(exc)
        ready_ids: set[str] = set()

    eligible = eligible_dryrun_candidates(rows, runner, topic, ready_ids=ready_ids)
    candidate = eligible[0] if eligible else None
    candidate_blockers = None
    candidate_depends_on = None
    if candidate is not None and snapshot is not None:
        candidate_tid = str(candidate.get("task_id"))
        candidate_blockers = snapshot.get("blockers", {}).get(candidate_tid)
        candidate_depends_on = snapshot.get("dependencies", {}).get(candidate_tid)
    excluded_claimed = sum(
        1
        for c in rows
        if str(c.get("worker_status", "unclaimed") or "unclaimed").strip().lower() != "unclaimed"
    )

    return {
        "ok": bool(export_result.get("ok", False)),
        "dry_run": True,
        "tool": "aiworkhub_task_auto_pickup_dryrun",
        "contract": "B118_v1_autopickup_dryrun",
        "runner": runner,
        "topic": topic,
        "would_claim_task_id": candidate.get("task_id") if candidate else None,
        "candidate": (
            _compact_card(candidate, depends_on=candidate_depends_on, blockers=candidate_blockers)
            if candidate
            else None
        ),
        "filtering": {
            "runner_filter": runner,
            "topic_filter": topic,
            "pending_for_runner_topic": len(rows),
            "eligible_unclaimed": len(eligible),
            "excluded_already_claimed": excluded_claimed,
            "dag_snapshot_error": dag_error,
        },
        "mutation": {
            "queue_mutated": False,
            "write_gate_bypassed": False,
            "write_command_invoked": False,
            "real_auto_pickup_write_gated": True,
            "writes_allowed_env": writes_allowed(),
        },
        "source_command": export_result.get("command"),
        "export_returncode": export_result.get("returncode"),
    }


def _queue_request_authority_flags() -> dict[str, bool]:
    return {
        "runtime_authority": False,
        "support_authority": False,
        "apply_authority": False,
        "training_authority": False,
        "source_registry_live_mutation": False,
        "process_launch": False,
        "process_launch_authority": False,
        "agent_launch": False,
        "shell_invocation": False,
        "queue_write": writes_allowed(),
        "audit_write": writes_allowed(),
        "write_gate_enabled": writes_allowed(),
    }


def queue_request(
    *,
    task_id: str,
    runner: str,
    topic: str,
    adapter_id: str,
    model: str | None = None,
    owner_prompt: str = "",
    argv_template: list[str] | None = None,
    priority: str = "normal",
    stale_timeout_seconds: int = 7200,
    requested_at: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Write-gated Task MCP launch-queue request.

    This does not launch a process. With writes disabled, it returns a blocked
    response and appends nothing. With writes enabled, it appends one entry to
    the existing launch-queue audit JSONL unless the request is idempotent or
    a different runner already has an open entry for the same task_id.
    """
    from aiworkhub import completion_inbox, launch_queue_contract, launch_queue_persist

    now = datetime.now(timezone.utc)
    requested_at = requested_at or now.isoformat()
    request_id = request_id or launch_queue_contract.deterministic_request_id(task_id, runner, requested_at)
    authority_flags = _queue_request_authority_flags()
    base = {
        "tool": "aiworkhub_task_queue_request",
        "contract": "B286_v1_mvp_queue_request_extends_launch_queue_contract",
        "readonly": False,
        "task_id": task_id,
        "runner": runner,
        "topic": topic,
        "adapter_id": adapter_id,
        "request_id": request_id,
        "authority_flags": authority_flags,
        "server_tool": "aiworkhub_task_queue_request",
    }

    for label, value in (("runner", runner), ("topic", topic)):
        reason = _is_malformed_identity_token(value)
        if reason:
            return {
                **base,
                "ok": False,
                "blocked_reason": f"malformed_{label}:{reason}",
                "idempotent_noop": False,
                "duplicate_runner_blocked": False,
                "stale_recovery_requeue": False,
                "request": None,
                "decision": None,
                "persisted_entry": None,
            }

    if adapter_id not in launch_queue_contract.KNOWN_ADAPTERS:
        return {
            **base,
            "ok": False,
            "blocked_reason": f"unknown_adapter:{adapter_id}",
            "idempotent_noop": False,
            "duplicate_runner_blocked": False,
            "stale_recovery_requeue": False,
            "request": None,
            "decision": None,
            "persisted_entry": None,
        }

    request = launch_queue_contract.enqueue_intent(
        task_id=task_id,
        runner=runner,
        topic=topic,
        adapter_id=adapter_id,
        argv_template=argv_template,
        request_id=request_id,
        created_ts=now.timestamp(),
        priority=priority,
        model=model,
        owner_prompt=owner_prompt,
        requested_at=requested_at,
        stale_timeout_seconds=stale_timeout_seconds,
    )
    decision = launch_queue_contract.evaluate_launch(request)

    if not writes_allowed():
        return {
            **base,
            "ok": False,
            "blocked_reason": "write_gate_closed:AIWORKHUB_ALLOW_WRITES!=1",
            "idempotent_noop": False,
            "duplicate_runner_blocked": False,
            "stale_recovery_requeue": False,
            "request": request.as_dict(),
            "decision": decision.as_dict(),
            "persisted_entry": None,
        }

    open_requests = launch_queue_persist.find_open_requests(task_id)
    for entry in open_requests:
        if entry.get("request_id") == request_id:
            return {
                **base,
                "ok": True,
                "blocked_reason": "",
                "idempotent_noop": True,
                "duplicate_runner_blocked": False,
                "stale_recovery_requeue": False,
                "request": request.as_dict(),
                "decision": decision.as_dict(),
                "persisted_entry": None,
                "existing_entry": entry,
            }
    duplicate = next((e for e in open_requests if e.get("runner") != runner), None)
    if duplicate is not None:
        return {
            **base,
            "ok": False,
            "blocked_reason": f"duplicate_runner_open_request:{duplicate.get('runner')}",
            "idempotent_noop": False,
            "duplicate_runner_blocked": True,
            "stale_recovery_requeue": False,
            "request": request.as_dict(),
            "decision": decision.as_dict(),
            "persisted_entry": None,
            "existing_entry": duplicate,
        }

    stale_recovery_requeue = False
    try:
        inbox = completion_inbox.build_completion_inbox(topic=topic, limit=500)
        stale_recovery_requeue = any(
            row.get("task_id") == task_id for row in inbox.get("stale_processing", [])
        )
    except Exception:
        stale_recovery_requeue = False

    persisted_entry = launch_queue_persist.persist_transition(
        request,
        decision,
        ts=now.timestamp(),
    )
    return {
        **base,
        "ok": True,
        "blocked_reason": "",
        "idempotent_noop": False,
        "duplicate_runner_blocked": False,
        "stale_recovery_requeue": stale_recovery_requeue,
        "request": request.as_dict(),
        "decision": decision.as_dict(),
        "persisted_entry": persisted_entry,
    }


def _lifecycle_error(message: str, returncode: int = 126) -> dict[str, Any]:
    return {
        "ok": False,
        "returncode": returncode,
        "command": [],
        "stdout": "",
        "stderr": message,
    }


_LIVE_CARD_STDERR_MAX = 240


def _live_card(task_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Live card or error; a task-DB READ failure carries ``lookup_failure`` (NF-2026-02131)."""
    shown = show_task(task_id)
    stdout = shown.get("stdout", "")
    stderr = " ".join(str(shown.get("stderr") or "").split())[:_LIVE_CARD_STDERR_MAX]
    try:
        returncode = int(shown.get("returncode") or 0)
    except (TypeError, ValueError):
        returncode = 1
    failed = returncode != 0 or shown.get("ok") is False
    try:
        card = json.loads(stdout)
    except (TypeError, json.JSONDecodeError):
        card = None
        if stderr:
            failed = True
    if failed:
        detail = stderr or f"show_task_exit_{returncode}"
        error = _lifecycle_error(
            f"cannot resolve live task identity: {task_id}: {detail}",
            returncode or 1,
        )
        error["lookup_failure"] = detail
        return None, error
    if not isinstance(card, dict) or card.get("task_id") != task_id:
        return None, _lifecycle_error(f"cannot resolve live task identity: {task_id}", 1)
    return card, None


MCP_MANAGER_CONTRACT_BANNER = (
    "AIWORKHUB MANAGER CONTRACT (MANDATORY): call "
    "aiworkhub_manager_bootstrap first and trust only repository-bound MCP "
    "receipts. For every non-trivial code request, use "
    "aiworkhub_manager_source_graph_query before built-in filesystem discovery; "
    "start with focus/slice and re-query when the active boundary changes. If "
    "required Source Graph is unavailable, report it instead of silently "
    "bypassing AIWorkHub. Creating a task leaves it pending; only an exact claim plus "
    "launch may make it processing. Launch independent tasks in parallel only "
    "after dependency, write-scope, preflight and collision checks. Workers "
    "stop at review_ready; every review/terminal transition emits a callback, "
    "but only the current verified manager may inspect evidence and accept or "
    "reject it. Never invent task/status/callback IDs, infer state from prose, "
    "or recreate a task after a lost acknowledgement—reconcile the same ID. "
    "Tasks are uncapped by default; never infer or auto-assign a token cap unless the owner supplies "
    "an exact budget or repository policy pre-registers one. Workers have no network access and no "
    "arbitrary shell; vendor third-party files into the repo before launch."
)


# ---------------------------------------------------------------------------
# Manager bootstrap: an identity block on every call, the contract prose once.
#
# Measured 2026-09-08 over 53 bootstraps in 27 manager sessions: the p50 reply
# was 5,718 B, of which 5,538 B (97%) was byte-identical prose already resident
# in CLAUDE.md and in the FastMCP instructions banner; 31 of the 53 calls were
# repeat bootstraps that kept that prose resident for p50 183 further turns,
# and the only dynamic part -- role, provider, repo, route -- was 288 B.  The
# follow-up aiworkhub_repo_current / aiworkhub_task_health calls repeated the
# dynamic part (29 turns), and task hygiene ran on the request path (p50
# 2.77 s per bootstrap).
#
# The contract is now one module constant with one sha, delivered to a verified session once
# (or whenever it asks with include_contract=true); the identity block carries
# repository_current, task_health and the dispatcher state so the start sequence is one call;
# hygiene runs off the request path and its last result is readable here.
# ---------------------------------------------------------------------------
MANAGER_BOOTSTRAP_SCHEMA_ID = "aiworkhub.manager_bootstrap.v2"
MANAGER_CONTRACT_VERSION = "aiworkhub.manager_operating_contract.v2"
_CONTRACT_DELIVERY_LOCK = threading.Lock()
_CONTRACT_DELIVERIES: dict[str, str] = {}
_CONTRACT_DELIVERY_LIMIT = 256
_TASK_HYGIENE_LAST_RESULTS: dict[str, dict[str, Any]] = {}
_TASK_HYGIENE_INFLIGHT: set[str] = set()


def _run_off_request_path(target: Any, *, name: str) -> None:
    """Run ``target`` (a zero-argument callable) now, on this thread.

    This used to start a daemon thread, and that was a measured mistake.
    ``manager_bootstrap`` is the route gate for every manager tool, so a
    thread per bootstrap meant a long-lived manager process was almost never
    single-threaded -- and the validation sandbox's metadata broker forks. A
    fork from a multi-threaded process is the documented hazard, and it showed
    as the timestamp broker's child dying on SIGSEGV with no output on all
    three CI Python versions while passing on a 16-core developer machine.

    The name is kept because it is the seam the tests replace, and the caller's
    contract is unchanged: the work still happens, and the scheduling decision
    -- whether it happens at all -- belongs to :func:`_schedule_task_hygiene`.
    """
    target()


def _prune_stale_callbacks(canonical_root: Path) -> dict[str, Any]:
    """Supersede pending callback rows whose task left its terminal state.

    Measured 2026-09-08: 84 pending Claude outbox rows (age p50 124 h) whose
    tasks were long superseded/archived fenced task hygiene (``callback_live``
    x22 on every run) and were pruned only inside the route rebind of an
    optional manager call.  The rule is the store's own
    ``_task_still_in_matching_terminal_state``; a wake for a task still in
    review stays pending.  Also run by the reconciler GC pass.
    """
    try:
        conn = callback_store.open_db(callback_store.resolve_db_path(canonical_root))
    except Exception as exc:  # noqa: BLE001 -- hygiene is best effort, never a gate
        return {"state": "skipped", "reason": f"{type(exc).__name__}"[:80]}
    try:
        return {"state": "completed", **callback_store.prune_stale_pending_callbacks(conn)}
    except Exception as exc:  # noqa: BLE001 -- see above
        return {"state": "skipped", "reason": f"{type(exc).__name__}"[:80]}
    finally:
        conn.close()


def _task_hygiene_pass(canonical_root: Path) -> dict[str, Any]:
    """One hygiene pass for one repository: stale-callback prune, then the
    bounded archive sweep.  Runs off the request path; its result is kept for
    the next bootstrap to report."""
    key = str(canonical_root)
    result: dict[str, Any]
    try:
        prune = _prune_stale_callbacks(canonical_root)
        hygiene = task_retention.run_automatic_hygiene(canonical_root)
        result = {
            field: hygiene.get(field, 0)
            for field in ("scanned", "eligible", "archived", "skipped")
        }
        result["reasons"] = dict(list((hygiene.get("reasons") or {}).items())[:12])
        result["state"] = "completed" if hygiene.get("ok") else "skipped"
        result["callback_prune"] = prune
    except Exception as exc:  # noqa: BLE001 -- a hygiene fault is reported, never raised
        result = {"state": "skipped", "reasons": {type(exc).__name__: 1}}
    result["completed_at"] = datetime.now(timezone.utc).isoformat()
    with _TASK_HYGIENE_LOCK:
        if (
            key not in _TASK_HYGIENE_LAST_RESULTS
            and len(_TASK_HYGIENE_LAST_RESULTS) >= _TASK_HYGIENE_REPOSITORY_LIMIT
        ):
            del _TASK_HYGIENE_LAST_RESULTS[next(iter(_TASK_HYGIENE_LAST_RESULTS))]
        _TASK_HYGIENE_LAST_RESULTS[key] = result
        _TASK_HYGIENE_INFLIGHT.discard(key)
    return result


def _schedule_task_hygiene(*, run_when_due: bool = False) -> dict[str, Any]:
    """Throttled, per-repository hygiene scheduling.

    Returns the ``task_hygiene`` block: ``state`` is ran / owed / running /
    throttled / disabled / skipped, and ``last`` is the most recent completed
    pass for this repository (empty until one has finished).

    ``run_when_due`` is the whole decision. This function is reached from the
    route gate on every manager tool call and from the bootstrap tool itself,
    and only the latter asks for the work: measured 2026-09-08, a session made
    ~470 gate calls against 53 bootstraps, so running the sweep on the gate is
    where the 2.77s per call went. A due repository that nobody offers to
    sweep is reported ``owed`` and swept by the reconciler's GC pass, which
    already owns a durable loop for exactly this kind of periodic work.

    It runs on the CALLER'S thread. The earlier version started a daemon
    thread per bootstrap, which left a long-lived manager process almost never
    single-threaded while the validation sandbox's metadata broker forks -- and
    a fork from a multi-threaded process killed the broker's child on SIGSEGV
    on every CI Python version.
    """
    if os.environ.get("AIWORKHUB_ALLOW_WRITES") != "1":
        return {"state": "disabled"}
    try:
        config = task_retention.hygiene_config()
        canonical_root = repo_root().resolve()
        key = str(canonical_root)
        monotonic_now = time.monotonic()
        with _TASK_HYGIENE_LOCK:
            last_run = _TASK_HYGIENE_LAST_RUNS.get(key)
            inflight = key in _TASK_HYGIENE_INFLIGHT
            due = not inflight and (
                last_run is None or monotonic_now - last_run >= config["interval_seconds"]
            )
            if due and run_when_due:
                # Reserve this repository's interval before running. The
                # bounded map prevents route changes from suppressing other
                # repositories or growing process state without limit.
                if (
                    key not in _TASK_HYGIENE_LAST_RUNS
                    and len(_TASK_HYGIENE_LAST_RUNS) >= _TASK_HYGIENE_REPOSITORY_LIMIT
                ):
                    del _TASK_HYGIENE_LAST_RUNS[next(iter(_TASK_HYGIENE_LAST_RUNS))]
                _TASK_HYGIENE_LAST_RUNS[key] = monotonic_now
                _TASK_HYGIENE_INFLIGHT.add(key)
        if due and run_when_due:
            state = "ran"
            try:
                _run_off_request_path(
                    lambda: _task_hygiene_pass(canonical_root),
                    name=f"aiworkhub-task-hygiene:{canonical_root.name}",
                )
            except Exception:
                with _TASK_HYGIENE_LOCK:
                    _TASK_HYGIENE_INFLIGHT.discard(key)
                raise
        elif due:
            state = "owed"
        else:
            state = "running" if inflight else "throttled"
        with _TASK_HYGIENE_LOCK:
            last = dict(_TASK_HYGIENE_LAST_RESULTS.get(key) or {})
        return {"state": state, "off_request_path": False, "last": last}
    except Exception as exc:  # noqa: BLE001 -- bootstrap must remain available during hygiene faults
        return {"state": "skipped", "reasons": {type(exc).__name__: 1}}


def task_hygiene_status() -> dict[str, Any]:
    """Read-only: the last off-request-path hygiene result for this repository
    (what ``task_health`` can report without running anything)."""
    key = str(repo_root().resolve())
    with _TASK_HYGIENE_LOCK:
        return {
            "inflight": key in _TASK_HYGIENE_INFLIGHT,
            "last": dict(_TASK_HYGIENE_LAST_RESULTS.get(key) or {}),
        }


def _repository_binding_source() -> str:
    if os.environ.get("AIWORKHUB_REPO_ROOT", "").strip():
        return "explicit_repo_child"
    if _PROCESS_REPO_ROOT_OVERRIDE is not None:
        return "manager_switch"
    if os.environ.get("AIWORKHUB_REPO", "").strip():
        return "legacy_explicit"
    if _implicit_codex_repository_root() is not None:
        return "live_codex_route"
    return "process_cwd"


def _bootstrap_task_health(root: Path, readiness: Any) -> dict[str, Any]:
    """The ``aiworkhub_task_health`` facts, folded into the identity block."""
    ready = bool(getattr(readiness, "ready", False))
    health: dict[str, Any] = {
        "ok": ready,
        "writes_allowed": writes_allowed(),
        "storage_ready": ready,
        "storage_reason": str(getattr(readiness, "reason", "") or ""),
    }
    try:
        from . import task_reconciler  # local import: cycle-safe

        reconciler = task_reconciler.reconciler_health(root)
        health["reconciler"] = {
            key: reconciler.get(key)
            for key in (
                "ok", "running", "active_owner", "durable_status_present",
                "durable_scan_stale", "durable_scan_age_seconds", "last_error",
                "startup_error",
            )
            if key in reconciler
        }
    except Exception as exc:  # noqa: BLE001 -- health must never fail closed
        health["reconciler"] = {
            "ok": False,
            "last_error": f"reconciler_health_unavailable:{type(exc).__name__}",
        }
    try:
        from . import learning_commit_store  # local import: cycle-safe

        coverage = learning_commit_store.coverage(root)
        health["learning_coverage"] = {
            key: value
            for key, value in coverage.items()
            if value is None or isinstance(value, (str, int, float, bool))
        }
    except Exception as exc:  # noqa: BLE001 -- health must never fail closed
        health["learning_coverage"] = {
            "ok": False,
            "last_error": f"learning_coverage_unavailable:{type(exc).__name__}",
        }
    return health


def _bootstrap_dispatcher(identity: Mapping[str, str] | None, provider: str) -> dict[str, Any]:
    """Ensure the callback inbox for every callback-capable route from bootstrap
    itself, so no manager types aiworkhub_dispatcher_ensure_started (15 solo
    turns / 7.0M input tokens in the measured sample).  Claude and Codex run the
    shared ensure; a verified Manager Chat seat rebinds and seeds its own lane
    exactly like the Claude inbox does.  RM-2026-00082: the old "extension owns
    Codex dispatch" skip left every non-Claude route without an inbox."""
    session_id = str((identity or {}).get("session_id") or "").strip()
    if not identity or provider not in ("claude", "codex", "manager_chat", manager_mailbox.OPENCODE_PROVIDER) or (
        provider == "manager_chat" and not _MANAGER_CHAT_SESSION_RE.fullmatch(session_id)
    ):
        return {"ensured": False, "status": "not_applicable", "reason": "manager_route_unverified"}
    try:  # NF-2026-00240: an OpenCode route rebinds and seeds its own mailbox lane like the seat does
        if provider not in ("manager_chat", manager_mailbox.OPENCODE_PROVIDER):
            result = dispatcher_ensure_started()
        else:
            conn = _canonical_connect()
            try:
                result = {
                    "ok": True, "status": "manager_inbox", "provider": provider,
                    "dispatcher_started": False,
                    "rebound_callback_count": callback_store.rebind_pending_callbacks(
                        conn, provider=provider, origin_thread_id=session_id,
                    ),
                    "seeded_review_callback_count": callback_store.seed_missing_review_callbacks(
                        conn, provider=provider, origin_thread_id=session_id,
                    ),
                }
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001 -- bootstrap must remain available
        return {"ensured": False, "status": "error", "reason": f"{type(exc).__name__}:{exc}"[:200]}
    compact = {
        key: result.get(key)
        for key in (
            "ok", "status", "provider", "reason", "dispatcher_started",
            "rebound_callback_count", "seeded_review_callback_count",
        )
        if key in result
    }
    return {"ensured": True, **compact}


def _manager_contract() -> dict[str, Any]:
    """The static manager contract; built once into ``MANAGER_CONTRACT``.

    The banner is deliberately not repeated here: it is the FastMCP
    ``instructions`` text (``MCP_MANAGER_CONTRACT_BANNER``) the host already
    holds for the whole session.
    """
    return {
        "responsibility_matrix": {
            "schema_id": "aiworkhub.manager_responsibility_matrix.v1",
            "aiworkhub_system": {
                "owned_duties": [
                    "Observe lifecycle and liveness.",
                    "Retain exact identity/process, workspace, validation, and finalization state.",
                    "Fence cancellation and deliver durable callback wake-ups.",
                ],
                "supported_capabilities": [
                    "Canonical task lifecycle, receipts, and retained state.",
                    "Exact process identity and callback delivery attempts.",
                ],
                "fail_closed_limitations": [
                    "Does not infer acceptance, quality, unavailable provider state, or callback receipt.",
                    "Does not continue work past cancellation fencing.",
                ],
                "recovery_surfaces": [
                    "aiworkhub_task_health and same-task receipts",
                    "aiworkhub_repo_current and aiworkhub_manager_bootstrap",
                    "provider callback receipt and completion inbox",
                ],
            },
            "manager": {
                "owned_duties": [
                    "Verify the repository, preflight dependencies and write collisions.",
                    "Use Source Graph-first orientation and independently review evidence.",
                    "Accept or reject review with exact finalization.",
                ],
                "supported_capabilities": [
                    "Create, claim, launch, inspect, and finalize canonical cards.",
                    "Plan dependency waves only from repository evidence.",
                    "Make small hash-bound range edits with aiworkhub_manager_semantic_edit_prepare then aiworkhub_manager_semantic_edit_apply.",
                ],
                "fail_closed_limitations": [
                    "Does not act on mismatched repository or unverified route evidence.",
                    "Does not treat callbacks or worker claims as acceptance.",
                ],
                "recovery_surfaces": [
                    "aiworkhub_manager_bootstrap and aiworkhub_repo_current",
                    "aiworkhub_task_plan_snapshot and preflight/workforce receipts",
                    "aiworkhub_agent_accept_review or aiworkhub_task_reject_review",
                ],
            },
            "worker_model": {
                "owned_duties": [
                    "Follow the exact card scope and role-specific MCP contract.",
                    "Make bounded edits and validation, then submit durable write intents/evidence.",
                    "Stop at review without finalizing.",
                ],
                "supported_capabilities": [
                    "Use worker-scoped discovery, editing, validation, and evidence surfaces.",
                    "Report truthful terminal substatus for the assigned card.",
                ],
                "fail_closed_limitations": [
                    "Does not exceed allowed writes, broaden authority, or finalize review.",
                    "Stops when scope, receipt, tool, or validation authority is unavailable.",
                ],
                "recovery_surfaces": [
                    "same task_id, card receipts, and worker session state",
                    "role-specific Source Graph and bounded validation logs",
                    "stop at review_ready for manager review",
                ],
            },
        },
        "operating_contract": {
            "schema_id": "aiworkhub.manager_operating_contract.v1",
            "mandatory": True,
            "banner": MCP_MANAGER_CONTRACT_BANNER,
            "authority": [
                "Use only receipts whose repo and repo_id match the active repository.",
                "Proceed as manager only when role=manager and manager_route is verified.",
                "The verified bootstrap/repository_current repo and repo_id override host cwd, workspace_roots, environment_context and chat prose.",
                "On any repository mismatch, stop before filesystem access and switch/reload the route; never inspect the hinted repository as fallback.",
                "Repository tools and canonical stores are the state authority; chat prose and dashboard impressions are not.",
            ],
            "start_sequence": [
                "aiworkhub_manager_bootstrap",
                "aiworkhub_repo_current and aiworkhub_task_health",
                "aiworkhub_manager_source_graph_query with focus/slice and workflow_stage=orientation before built-in code discovery",
                "aiworkhub_manager_session_current_state, one task-specific AI Memory query, and KB only when relevant",
                "aiworkhub_task_plan_snapshot before creating or launching a dependency wave",
            ],
            "task_state_machine": {
                "create": "aiworkhub_task_create creates/reconciles one canonical pending card; it does not run the model",
                "token_budget": (
                    "Tasks are uncapped by default. Never infer, estimate, or "
                    "auto-assign max_live_tokens from task complexity, model, "
                    "historical usage, or cost. Set it only when the owner "
                    "explicitly supplies an exact cap or a repository policy "
                    "pre-registers one; optimize reads, context, edits, retries, "
                    "and validation instead of truncating useful work. When an "
                    "authorized cap exists, AIWorkHub enforces it only from "
                    "structured live provider usage and labels terminal-only "
                    "usage posthoc_only."
                ),
                "claim": "aiworkhub_task_auto_pickup is an optional explicit claim step for one dependency-ready non-colliding card",
                "launch": "aiworkhub_agent_launch_task is always required; it atomically claims a pending card or attaches the exact prior claim, then starts the worker; only then may runtime truth become processing",
                "worker_finish": "the worker submits evidence and stops at review_ready or another truthful terminal substatus",
                "manager_finish": "the current verified manager independently verifies evidence, then accepts or rejects review",
            },
            "parallelism": [
                "Parallel launch is encouraged for independent ready cards.",
                "Never parallelize unmet dependencies; worktree allowed_writes overlap is an advisory merge_risk gated by the accept-time three-way merge plus combined-tree revalidation (a hunk conflict reworks the later card); only an in-place canonical writer (no worktree) owns its writes exclusively.",
                "Use preflight/workforce evidence and the plan/collision receipts; do not assume a model or route is available.",
            ],
            "callbacks_and_review": [
                "Every transition into review or another terminal state is callback-eligible; task category does not suppress delivery.",
                "A callback is a wake-up notification, not acceptance or proof of quality.",
                "Inspect the completion inbox, diff, tests, logs, artifacts and tool-use receipts before finalization.",
                "The repository's current verified manager receives the callback; originating thread identity remains audit provenance.",
            ],
            "recovery": [
                "After Transport closed, query the same task_id before retrying.",
                "Retry an identical create payload with the same task_id; never create a replacement ID to guess around a lost response.",
                "On repository switch or runtime reload, call bootstrap/current-state again before acting.",
            ],
            "operator_recipes": OPERATOR_RECIPES_CONTRACT,
        },
        "workflow": [
            "aiworkhub_manager_source_graph_query / session_current_state / ai_memory_search / kb_*",
            "aiworkhub_task_create",
            "aiworkhub_task_auto_pickup (optional exact claim)",
            "aiworkhub_agent_launch_task (required worker start; may atomically claim pending)",
            "worker stops at review_ready (no manager call)",
            "provider callback receipt",
            "aiworkhub_review_packet, then aiworkhub_agent_accept_review or aiworkhub_task_reject_review",
        ],
        "callback": {
            "codex": (
                "delivers to the repository's current verified Codex manager; "
                "the originating thread remains immutable audit provenance"
            ),
            "claude": tool_guard_hook.claude_callback_contract(),
        },
        "rules": [
            "Managers use AIWorkHub manager AI tools before repository discovery, review, rebase, and planning.",
            "For non-trivial code work, Source Graph is the first discovery surface and must be re-queried as the working boundary changes.",
            "Create tasks through aiworkhub_task_create; never require repository-local AITools/taskctl.py.",
            "Use the returned task_id exactly and never fabricate callback batch/lease ids.",
            "Workers stop at review; a verified manager finalizes or rejects review.",
            "Each repository owns its own task database, callback lanes, and runtime capability.",
        ],
    }


# Built once at import: the contract is static, so its identity is a constant.
# Only the sha is taken from this object -- a delivery is a fresh
# ``_manager_contract()`` so no caller can mutate the module constant, and the
# sha is therefore stable for the life of the process.
MANAGER_CONTRACT: dict[str, Any] = _manager_contract()
MANAGER_CONTRACT_SHA256: str = hashlib.sha256(
    json.dumps(
        MANAGER_CONTRACT, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
).hexdigest()


def _remember_contract_delivery(session_id: str) -> None:
    """Record that ``session_id`` holds the current contract sha.

    Bounded exactly like the hygiene maps: a long-lived server must not grow
    one entry per session forever, so the oldest entry is evicted at
    ``_CONTRACT_DELIVERY_LIMIT``.  Evicting a session only re-delivers prose it
    already has; it can never suppress prose a session lacks.
    """
    with _CONTRACT_DELIVERY_LOCK:
        if (
            session_id not in _CONTRACT_DELIVERIES
            and len(_CONTRACT_DELIVERIES) >= _CONTRACT_DELIVERY_LIMIT
        ):
            del _CONTRACT_DELIVERIES[next(iter(_CONTRACT_DELIVERIES))]
        _CONTRACT_DELIVERIES[session_id] = MANAGER_CONTRACT_SHA256


def _contract_delivery_decision(
    session_id: str, known_contract_sha256: str, include_contract: bool
) -> tuple[bool, str]:
    """Decide whether this reply carries the contract prose, and say why.

    Deliver when the caller asks for it, when the sha it says it holds is not
    the current one, or when this session has not been sent the current sha
    yet.  A session that proves it already holds the current sha is recorded
    and suppressed from then on.  Without a session id there is nothing to
    remember, so prose is never suppressed -- an unverified client keeps the
    schema v1 reply shape exactly.

    KNOWN CONSEQUENCE, stated where it is decided: ``manager_bootstrap`` is
    also the route gate for every manager AI/recipe/skill tool, for the
    dashboard snapshot and for the launcher's write-intent surfaces, and those
    callers share this session id while discarding the prose.  Whichever of
    them calls first consumes the one delivery, so a model whose first action
    is not its own bootstrap can see a suppressed reply.  Recovery is one call
    (``include_contract=True``, named in ``contract_recall`` on every
    suppressed reply) -- but the MCP wrapper must expose that argument for the
    model to reach it.
    """
    known = str(known_contract_sha256 or "").strip().lower()
    if known and known != MANAGER_CONTRACT_SHA256:
        return True, "contract_sha_changed"
    if include_contract:
        return True, "requested"
    if not session_id:
        return True, "unverified_session"
    with _CONTRACT_DELIVERY_LOCK:
        held = _CONTRACT_DELIVERIES.get(session_id) == MANAGER_CONTRACT_SHA256
    if held:
        return False, "already_delivered_this_session"
    if known == MANAGER_CONTRACT_SHA256:
        _remember_contract_delivery(session_id)
        return False, "caller_holds_current_contract"
    return True, "first_delivery_this_session"


# Exact registered manager tool names the host defers live in the import-free leaf manager_toolsearch_names; re-exported here for manager_bootstrap.
from .manager_toolsearch_names import MANAGER_TOOLSEARCH_SELECT_NAMES  # noqa: E402

# NF-2026-02029: session ids whose .scratch/<session_id> this process already stamped.
_SEAT_SCRATCH_STAMPED: set[str] = set()


def _stamp_seat_scratch_once(root: Path, session_id: str) -> None:
    """Stamp the seat's scratch dir once per process; a failure never fails bootstrap."""
    if session_id in _SEAT_SCRATCH_STAMPED:
        return
    _SEAT_SCRATCH_STAMPED.add(session_id)
    try:
        from . import runtime_temp  # local import: cycle-safe

        runtime_temp.write_seat_stamp(root, session_id)
    except Exception:  # noqa: BLE001 -- the stamp is advisory, bootstrap must stay available
        pass


def manager_bootstrap(
    *,
    include_contract: bool = False,
    known_contract_sha256: str = "",
    bootstrap_call: bool = False,
) -> dict[str, Any]:
    """The manager start sequence in one call.

    Every reply carries the identity block: the route facts every caller gates
    on (``role``, ``provider``, ``repo``, ``manager_route``), the
    ``repository_current`` facts (``repo_id``, ``storage_ready``,
    ``storage_reason``, ``binding_source``, ``manager_verified``) through the
    shared :func:`_repository_binding_source`, the ``task_health`` facts, the
    last off-request-path hygiene result, the Claude-route dispatcher state,
    and the contract's version and sha.  ``repository_current`` and
    ``task_health`` therefore no longer need a call of their own.

    The contract prose (``responsibility_matrix``, ``operating_contract``,
    ``workflow``, ``callback``, ``rules``) is folded in only when it is due --
    see :func:`_contract_delivery_decision`.  ``contract_delivered`` says which
    reply this is and ``contract_sha256`` is what a caller passes back as
    ``known_contract_sha256`` to keep it suppressed.  The prose itself is
    byte-identical to schema v1; what v2 changes is which replies carry it.

    ``bootstrap_call`` is True only when the MCP bootstrap tool is the caller.
    This function is ALSO the route gate for every manager AI/recipe/skill
    tool, for the dashboard snapshot and for the launcher's write-intent
    surfaces, and those callers share one session id and discard the prose.
    If a gate call consumed the session's single delivery, the model whose own
    bootstrap came later would get a suppressed reply it never asked for; and
    the Claude-route dispatcher's real database work (rebind pending callbacks,
    seed review callbacks) would run on every gate check instead of once per
    bootstrap.  So a gate call keeps the schema v1 contract behaviour: full
    prose, no delivery ledger entry, no dispatcher side effect, and no
    task_health scan (it reports ``not_evaluated``).
    """

    # Only the bootstrap TOOL offers to sweep. A route-gate call reports what
    # the last sweep found and marks the repository owed, so the reconciler's
    # GC pass picks it up: measured ~470 gate calls against 53 bootstraps in a
    # session, which is where the 2.77s per call was going.
    hygiene = _schedule_task_hygiene(run_when_due=bootstrap_call)
    identity = _live_manager_identity()
    provider = str((identity or {}).get("provider") or _current_chat_provider())
    root = repo_root()
    try:
        readiness: Any = task_store.storage_readiness(root)
        storage_reason = str(getattr(readiness, "reason", "") or "")
    except Exception as exc:  # noqa: BLE001 -- bootstrap must remain available
        readiness = None
        storage_reason = f"storage_readiness_unavailable:{type(exc).__name__}"
    try:
        from ._version import __version__ as server_version
    except Exception:  # noqa: BLE001 -- the version is reported, never required
        server_version = ""
    session_id = str(
        (identity or {}).get("session_id") or (identity or {}).get("thread_id") or ""
    ).strip()
    if identity and session_id:
        _stamp_seat_scratch_once(root, session_id)
    if bootstrap_call:
        deliver, delivery_reason = _contract_delivery_decision(
            session_id, known_contract_sha256, include_contract
        )
        dispatcher: dict[str, Any] = {}  # ensured below, against the resolved route
    else:
        deliver, delivery_reason = True, "route_gate_call"
        dispatcher = {
            "ensured": False,
            "status": "not_evaluated",
            "reason": "route_gate_call:the_bootstrap_tool_ensures_the_dispatcher",
        }
    from . import repo_policy  # local import: cycle-safe

    workforce_cap = repo_policy.resolve_workforce_cap()
    reply: dict[str, Any] = {
        "ok": True,
        "schema_id": MANAGER_BOOTSTRAP_SCHEMA_ID,
        "role": "manager" if identity else "worker_or_unverified_client",
        "provider": provider,
        "repo": str(root),
        "repo_id": str(getattr(readiness, "repo_id", "") or ""),
        "storage_ready": bool(getattr(readiness, "ready", False)),
        "storage_reason": storage_reason,
        "binding_source": _repository_binding_source(),
        "manager_verified": bool(identity),
        "manager_route": identity or {},
        "capabilities": {
            "semantic_edit": {
                "available": bool(identity),
                "mandatory_for_existing_files": True,
                "prepare_tool": "aiworkhub_manager_semantic_edit_prepare",
                "apply_tool": "aiworkhub_manager_semantic_edit_apply",
                "write_gate_required_for_apply": True,
                "write_gate_open": writes_allowed(),
                "unavailable_reason": "" if identity else "manager_route_unverified",
            },
        },
        "server_version": str(server_version),
        "runtime_generation": runtime_generation.status(),
        # NF-2026-01359: the cap that admits this server's launches, with its source.
        "workforce_cap": workforce_cap,
        "task_hygiene": hygiene,
        "task_health": (
            _bootstrap_task_health(root, readiness)
            if bootstrap_call
            else {
                "status": "not_evaluated",
                "reason": "route_gate_call:the_bootstrap_tool_reports_task_health",
            }
        ),
        "dispatcher": dispatcher,
        "contract_version": MANAGER_CONTRACT_VERSION,
        "contract_sha256": MANAGER_CONTRACT_SHA256,
        "contract_delivered": deliver,
        "contract_delivery_reason": delivery_reason,
    }
    if deliver:
        reply.update(_manager_contract())
        if bootstrap_call and session_id:
            _remember_contract_delivery(session_id)
    else:
        reply["contract_recall"] = (
            "aiworkhub_manager_bootstrap(include_contract=true) re-delivers the "
            "contract prose; it is unchanged while contract_sha256 is unchanged."
        )
    chat = _active_manager_chat_record()
    if chat and str((identity or {}).get("provider") or "") in manager_mailbox.MAILBOX_PROVIDERS:
        # NF-2026-00972: a verified Claude route keeps its own callback lane
        # (claude_callback_wait accepts exactly this session). Reporting the
        # Manager Chat seat instead told this chat its wakes go elsewhere.
        reply["manager_chat_seat"] = chat
    elif chat and identity is None:
        # NF-2026-01817: an open Manager Chat record is not this process's
        # identity. The write gates refuse without one, so it must not read as verified.
        reply["provider"] = ""
        reply["manager_chat_seat_observed"] = chat
    elif chat:
        # The owner seat is the open Manager Chat session. Codex may still
        # deliver on its own thread, but this reply must not look route-pending
        # just because that thread was never observed.
        previous = reply.get("manager_route") if isinstance(reply.get("manager_route"), dict) else {}
        if previous and str(previous.get("provider") or "") == "codex":
            reply["codex_route"] = dict(previous)
        reply["provider"] = "manager_chat"
        reply["role"] = "manager"
        reply["manager_verified"] = True
        reply["manager_route"] = _manager_chat_route(chat, previous)
        reply["reason"] = ""
    if reply["runtime_generation"]["stale"]:
        reply["warning"] = reply["runtime_generation"]["warning"]
    if reply["provider"] != "claude":
        # RM-2026-00082: name the step that refused the Claude route, so a
        # Claude chat resolved to another provider is diagnosable from here.
        try:
            reply["claude_route_probe"] = manager_route_probe.probe_claude_route().report()
        except Exception as exc:  # noqa: BLE001 -- bootstrap must remain available
            reply["claude_route_probe"] = {"reason": f"probe_failed:{type(exc).__name__}", "observations": {}}
    if not reply["manager_verified"]:
        probe = reply.get("claude_route_probe")
        refused = str((probe or {}).get("reason") or "route_not_resolved") if isinstance(probe, dict) else "route_not_resolved"
        reply["remedy"] = (
            f"This process holds no manager identity (route step refused: {refused}), so task_create, "
            "sdlc_case and semantic edit refuse. Reload the VS Code window or reconnect the AIWorkHub MCP "
            "server, then call aiworkhub_manager_bootstrap again."
        )
    if bootstrap_call:
        # The inbox follows the RESOLVED route: an open Manager Chat seat owns its wakes.
        reply["dispatcher"] = _bootstrap_dispatcher(reply["manager_route"], reply["provider"])
        reply["callback_adoption"] = _adopt_callbacks_on_bootstrap(reply["manager_route"])
        # NF-2026-01921: the host re-defers MCP tool schemas after every compaction.
        reply["toolsearch_select"] = "select:" + ",".join(MANAGER_TOOLSEARCH_SELECT_NAMES)
        reply["toolsearch_hint"] = ("After a context compaction, run this ToolSearch select first to reload "
                                    "the manager tool schemas.")
        reply["mailbox"] = manager_mailbox.mailbox_block(reply["manager_route"], root)  # NF-2026-00240
        reply["host_local_git_exclude"] = repo_git_exclude.bootstrap_receipt(root)  # NF-2026-01013
    return reply


def _adopt_callbacks_on_bootstrap(route: Mapping[str, Any]) -> dict[str, Any]:
    """NF-2026-00843: a verified manager's own bootstrap adopts other providers' pending wakes.

    Only the bootstrap tool, never a watchdog: a manager starting is the act that
    makes it current, so two open seats cannot keep pulling wakes from each other.
    Only a callback-capable Claude/Codex route adopts; a pending route or the
    Manager Chat seat (which mirrors every provider already) adopts nothing.
    """
    provider = str(route.get("provider") or "").strip().lower()
    origin = str(route.get("thread_id") or route.get("session_id") or "").strip()
    refused = str(route.get("callback_supported") or "").strip().lower() == "false"
    if provider not in ("claude", "codex") or refused or not _valid_origin_thread_id(origin):
        return {"adopted": 0, "reason": "callback_capable_manager_route_required"}
    try:
        conn = _canonical_connect()
    except Exception as exc:  # noqa: BLE001 -- bootstrap must remain available
        return {"adopted": 0, "reason": f"store_unavailable:{type(exc).__name__}"}
    try:
        return callback_store.adopt_pending_callbacks(
            conn, provider=provider, origin_thread_id=origin,
        )
    except Exception as exc:  # noqa: BLE001 -- bootstrap must remain available
        return {"adopted": 0, "reason": f"adoption_failed:{type(exc).__name__}"}
    finally:
        conn.close()


def repository_current() -> dict[str, Any]:
    """Return the exact process/repository authority currently in effect."""

    root = repo_root()
    readiness = task_store.storage_readiness(root)
    identity = _manager_chat_seat_identity() or _claude_manager_identity() or _codex_manager_identity()
    return {
        "ok": bool(readiness.ready),
        "schema_id": "aiworkhub.repository_current.v1",
        "repo_id": str(readiness.repo_id or ""),
        "repo_root": str(root),
        "storage_ready": bool(readiness.ready),
        "storage_reason": str(readiness.reason or ""),
        "binding_source": _repository_binding_source(),
        "manager_verified": bool(identity),
        "manager_route": identity or {},
        "runtime_generation": runtime_generation.status(),
    }


def repository_switch(repo_id: str) -> dict[str, Any]:
    """Serialize one complete repository lifecycle handoff.

    The lock covers route validation, old-service shutdown, binding swap,
    target-service convergence and rollback.  Other switch requests therefore
    observe either the old repository or the fully-started target, never an
    interleaved half-switch.
    """

    with _REPOSITORY_SWITCH_LOCK:
        return _repository_switch_locked(repo_id)


def _repository_switch_locked(repo_id: str) -> dict[str, Any]:
    """Atomically bind a repo-neutral Codex manager MCP to one live repo.

    The caller supplies only a manifest ``repo_id``.  The path is resolved
    from a live shared-router record and must carry this exact verified
    manager thread/window.  Explicit extension/worker children remain
    immutable and require their owner to replace the child instead.
    """

    global _PROCESS_REPO_ROOT_OVERRIDE

    requested = str(repo_id or "").strip()
    if not _REPO_ID_RE.fullmatch(requested):
        return {"ok": False, "error": "repo_id_invalid"}
    if os.environ.get("AIWORKHUB_REPO_ROOT", "").strip():
        return {"ok": False, "error": "explicit_repo_child_binding_immutable"}
    identity = _claude_manager_identity() or _codex_manager_identity()
    if not isinstance(identity, dict):
        return {"ok": False, "error": "verified_manager_identity_required"}
    provider = str(identity.get("provider") or "").strip().lower()
    if provider != "codex":
        return {"ok": False, "error": "repository_switch_requires_codex_route"}
    thread_id = str(identity.get("thread_id") or identity.get("session_id") or "").strip()
    window_id = str(identity.get("window_id") or "").strip()
    if not _valid_origin_thread_id(thread_id) or not window_id:
        return {"ok": False, "error": "callback_capable_manager_route_required"}
    registry = shared_router.list_known_repositories(limit=256)
    matches = [
        record for record in registry.get("repositories", [])
        if isinstance(record, dict)
        and str(record.get("repo_id") or "") == requested
        and bool(record.get("extension_host_alive"))
        and not bool(record.get("stale"))
    ] if registry.get("ok") else []
    if len(matches) != 1:
        return {"ok": False, "error": "repository_route_not_live" if not matches else "repository_route_ambiguous"}
    record = matches[0]
    try:
        target_root = Path(str(record.get("repo_root") or "")).resolve()
        readiness = task_store.storage_readiness(target_root)
    except (OSError, RuntimeError, task_store.TaskStoreError):
        return {"ok": False, "error": "target_repository_unavailable"}
    if not readiness.ready or str(readiness.repo_id or "") != requested:
        return {"ok": False, "error": "target_repository_identity_mismatch"}
    current_root = repo_root()
    if current_root == target_root:
        return {**repository_current(), "switched": False}
    try:
        current_readiness = task_store.storage_readiness(current_root)
    except (OSError, RuntimeError, task_store.TaskStoreError):
        return {"ok": False, "error": "current_repository_unavailable"}
    current_repo_id = str(current_readiness.repo_id or "")
    if not current_readiness.ready or not _REPO_ID_RE.fullmatch(current_repo_id):
        return {"ok": False, "error": "current_repository_identity_mismatch"}
    route_transfer = shared_router.transfer_manager_route(
        provider=provider,
        thread_id=thread_id,
        window_id=window_id,
        source_repo_id=current_repo_id,
        target_repo_id=requested,
        repositories=[
            row for row in registry.get("repositories", []) if isinstance(row, dict)
        ],
    )
    if not route_transfer.get("ok"):
        return {
            "ok": False,
            "error": str(route_transfer.get("error") or "route_transfer_failed"),
            "route_transfer": route_transfer,
        }
    previous_override = _PROCESS_REPO_ROOT_OVERRIDE
    bridge = _callback_bridge_module()
    daemon = _source_graph_daemon_module()
    target_binding_active = False
    try:
        bridge.stop_dispatcher(current_root)
        daemon.stop_daemon(current_root)
        _PROCESS_REPO_ROOT_OVERRIDE = target_root
        target_binding_active = True
        rebound_identity = _codex_manager_identity()
        if (
            not isinstance(rebound_identity, dict)
            or str(rebound_identity.get("thread_id") or rebound_identity.get("session_id") or "") != thread_id
        ):
            raise RuntimeError("target_manager_identity_not_verified")
        source_graph = daemon.ensure_started(target_root)
        if isinstance(source_graph, dict) and not source_graph.get("ok", True):
            raise RuntimeError(
                str(source_graph.get("error") or source_graph.get("reason") or "source_graph_start_failed")
            )
        callback = dispatcher_ensure_started()
        if not callback.get("ok") and callback.get("status") not in {"manager_inbox", "started"}:
            raise RuntimeError(str(callback.get("reason") or callback.get("status") or "callback_start_failed"))
        return {
            **repository_current(),
            "switched": True,
            "previous_repo_root": str(current_root),
            "route_transfer": route_transfer,
            "source_graph": source_graph,
            "callback": callback,
        }
    except (OSError, RuntimeError, ValueError, task_store.TaskStoreError) as exc:
        # A failed target convergence must not leave target-owned background
        # services alive after authority returns to the old repository.
        if target_binding_active:
            try:
                bridge.stop_dispatcher(target_root)
            except (OSError, RuntimeError, ValueError, task_store.TaskStoreError):
                pass
            try:
                daemon.stop_daemon(target_root)
            except (OSError, RuntimeError, ValueError, task_store.TaskStoreError):
                pass
        _PROCESS_REPO_ROOT_OVERRIDE = previous_override
        rollback = shared_router.rollback_manager_route(
            provider=provider,
            thread_id=thread_id,
            window_id=window_id,
            failed_repo_id=requested,
            restore_repo_id=current_repo_id,
            expected_epoch=int(route_transfer["epoch"]),
        )
        try:
            daemon.ensure_started(current_root)
            dispatcher_ensure_started()
        except (OSError, RuntimeError, ValueError, task_store.TaskStoreError):
            pass
        if not rollback.get("ok"):
            return {
                "ok": False,
                "error": "repository_switch_rollback_failed",
                "switch_error": f"{type(exc).__name__}:{str(exc)[:160]}",
                "route_rollback": rollback,
            }
        return {
            "ok": False,
            "error": f"repository_switch_failed:{type(exc).__name__}:{str(exc)[:160]}",
            "route_rollback": rollback,
        }


def _task_contract_path(raw: Any) -> str:
    """Return a normalized path-like card value, or ``""`` for prose."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip().replace("\\", "/")
    if not value or "\x00" in value or any(ch.isspace() for ch in value):
        return ""
    leaf = value.rsplit("/", 1)[-1]
    if not (
        "/" in value
        or any(ch in value for ch in "*?[")
        or value.startswith(".")
        or "." in leaf
    ):
        return ""
    value = re.sub(r"^(?:\./|/)+", "", value)
    return value


def _paths_overlap(left: str, right: str, *, glob_aware: bool) -> bool:
    if left == right:
        return True

    has_glob = any(ch in left + right for ch in "*?[]")
    if not glob_aware:
        # Collision checks cannot prove two distinct globs overlap without
        # expanding the repository. Keep this branch cheap and deterministic.
        if has_glob:
            return False
        left_dir = left.endswith("/")
        right_dir = right.endswith("/")
        return (left_dir and right.startswith(left)) or (
            right_dir and left.startswith(right)
        )

    def _is_concrete(value: str) -> bool:
        return not any(ch in value for ch in "*?[") and not value.endswith("/")

    if _is_concrete(left) != _is_concrete(right):
        concrete, other = (left, right) if _is_concrete(left) else (right, left)
        if not other.endswith("/") and any(ch in other for ch in "*?["):
            from . import worker_workspace

            # A bare name may be a directory, so it still overlaps a glob beneath it.
            return worker_workspace._matches(concrete, [other]) or other.startswith(
                concrete + "/"
            )

    if fnmatch.fnmatchcase(left, right) or fnmatch.fnmatchcase(right, left):
        return True

    def static_prefix(value: str) -> str:
        indices = [value.find(ch) for ch in "*?[" if ch in value]
        stop = min(indices) if indices else len(value)
        return value[:stop].rstrip("/")

    left_prefix = static_prefix(left)
    right_prefix = static_prefix(right)
    if not left_prefix or not right_prefix:
        return False
    return (
        left_prefix == right_prefix
        or left_prefix.startswith(right_prefix + "/")
        or right_prefix.startswith(left_prefix + "/")
    )


def task_card_path_conflicts(card: dict[str, Any]) -> list[dict[str, str]]:
    """Bounded forbidden contradictions; the anchored grammar lives in task_scope_contract."""
    from . import task_scope_contract

    return task_scope_contract.task_card_path_conflicts(card)


def bounded_strings(value: list[str] | None, name: str, *, required: bool = False) -> list[str]:
    if not isinstance(value, list) or (required and not value) or len(value) > 128:
        raise ValueError(f"invalid_{name}")
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if not text or len(text) > 1000:
            raise ValueError(f"invalid_{name}")
        result.append(text)
    return result


def _invalid_allowed_write_path_error(item: str) -> dict[str, Any]:
    from . import project_context

    fields = project_context.allowed_write_error_fields(repo_root(), item)
    return {**_lifecycle_error("invalid_allowed_write_path", 2), **fields}


def _allowed_write_path_error(item: str) -> dict[str, Any] | None:
    path = Path(item)
    if path.is_absolute() or ".." in path.parts:
        return _invalid_allowed_write_path_error(item)
    # NF-2026-00266: a directory in allowed_writes passes creation but cannot
    # be promoted -- promotion materializes exact declared files, so a
    # directory scope silently discards the worker's work at the end. Reject
    # it at creation with the reason instead of carrying it to promotion.
    if item.endswith("/") or (repo_root() / path).is_dir():
        result = _lifecycle_error("allowed_write_is_directory", 2)
        result["allowed_write"] = item[:240]
        return result
    # NF-2026-01766/01198: refuse what launch refuses; globs are accepted.
    from . import project_context

    fields = project_context.allowed_write_error_fields(repo_root(), item)
    return {**_lifecycle_error("allowed_write_refused_by_development_rules", 2), **fields} if fields else None


_OBJECTIVE_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z0-9_]+")
# A ``scheme://host/a/b.py`` link in objective prose is never an in-repo path,
# yet its host+path tail (``host/a/b.py``) matches the path-token regex above and
# would surface as a bogus missing-scope warning. Strip whole URLs before token
# extraction so a referenced link can never masquerade as a repository path.
_OBJECTIVE_URL_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://\S+")


def card_scope_warnings(card: dict[str, Any]) -> list[str]:
    """Evidence-referenced paths that no ``allowed_writes`` entry covers.

    NF-2026-00258: a card whose ``allowed_writes`` omits the very file its own
    evidence (``scope_files`` and the repo-relative paths named in the
    ``objective``) says holds the bug is unwinnable, yet nothing warned at
    creation -- the manager only discovered it when the worker reported it could
    not write the file. Cross-check the declared scope against that evidence and
    return, by name, the referenced paths that are absent from ``allowed_writes``.
    Objective prose counts only for repo-relative paths that name an existing file
    and are not read-only evidence (see ``task_create_warnings``).

    This is advisory only. It is a WARNING the manager may override (a card may
    legitimately reference a read-only path), never a refusal.
    """
    writes = [
        path
        for path in (_task_contract_path(v) for v in card.get("allowed_writes") or [])
        if path
    ]
    # Paths the card explicitly declares as read-only evidence are meant to sit
    # outside allowed_writes, so they are never a missing-scope warning.
    read_only_evidence: set[str] = set()
    for field in ("read_first", "immutable_inputs", "forbidden"):
        for value in card.get(field) or []:
            declared = _task_contract_path(value)
            if declared:
                read_only_evidence.add(declared)
    referenced: list[str] = []
    for value in card.get("scope_files") or []:
        declared = _task_contract_path(value)
        if declared:
            referenced.append(declared)
    objective = str(card.get("objective") or "").replace("\\", "/")
    objective = _OBJECTIVE_URL_RE.sub(" ", objective)
    objective_root = repo_root()
    for token in _OBJECTIVE_PATH_TOKEN_RE.findall(objective):
        if "/" not in token:
            # Bare basenames in prose are too ambiguous to treat as a declared
            # scope path; only warn on genuine repo-relative references.
            continue
        declared = _task_contract_path(token)
        if declared and not _task_create_warnings.objective_path_is_scope_noise(
            declared, read_only_evidence, objective_root
        ):
            referenced.append(declared)
    warnings: list[str] = []
    seen: set[str] = set()
    for declared in referenced:
        if declared in seen:
            continue
        seen.add(declared)
        if declared in read_only_evidence:
            continue
        if any(_paths_overlap(declared, allowed, glob_aware=True) for allowed in writes):
            continue
        warnings.append(declared)
    return sorted(warnings)


# A ``.py`` token inside a validation command. Deliberately the same shape as
# ``_OBJECTIVE_PATH_TOKEN_RE`` narrowed to Python, because a validation command
# is already a validated single-space-split argv: every token is either a flag,
# a pytest node id, or a repo-relative path.
_VALIDATION_PY_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.py")
_PRODUCTION_ROOT = "src/"


def _looks_like_test_path(path: str) -> bool:
    posix = path.replace("\\", "/")
    if not posix.endswith(".py"):
        return False
    return posix.startswith("tests/") or posix.rsplit("/", 1)[-1].startswith("test_")


def card_test_scope_warnings(
    card: dict[str, Any], *, repo: Path | None = None
) -> dict[str, Any]:
    """Tests the card's own contract needs that ``allowed_writes`` cannot reach.

    ``card_scope_warnings`` cross-references only path tokens in the objective
    against ``scope_files``; it never looks at the card's tests. Measured over
    1,624 writable worker cards in this repository's task queue: 225 (13.9%)
    name a test file in a validation command that ``allowed_writes`` does not
    cover, and 571 (35.2%) declare a ``src/aiworkhub`` production path whose
    same-stem ``tests/test_<stem>.py`` exists on disk and is absent from
    ``allowed_writes``. Either shape makes correct work unwinnable: the worker
    must change the test that asserts the contract it was asked to change, and
    cannot write it.

    Two deterministic, filesystem-only sources, so this costs nothing at create
    and cannot vary between two calls on one card:

    * ``validation_command`` -- a test path named by a command the card itself
      declares. The strongest evidence there is: the card will be REJECTED on
      that command's result.
    * ``same_stem`` -- ``tests/test_<stem>.py`` exists on disk for a declared
      production path.

    A path the card explicitly declares read-only (``read_first``,
    ``immutable_inputs``, ``forbidden``) is a deliberate manager decision and is
    reported under ``suppressed_read_only`` instead of warned about; 132 of the
    357 naive validation-command matches in the corpus are exactly that.

    Richer evidence exists and is deliberately not consulted here: Source Graph
    ``testmap``/``impact`` and ``quality_review_scope`` know the callers and the
    indexed test-to-symbol edges, but both need an index that may be stale or
    absent, and a creation-time advisory may not depend on a surface that can
    fail. The manager can still run ``testmap`` before deciding.

    Advisory only. This NEVER widens ``allowed_writes``: it returns the paths
    and lets the manager decide.
    """
    repo_path = repo if repo is not None else repo_root()
    writes = [
        path
        for path in (_task_contract_path(v) for v in card.get("allowed_writes") or [])
        if path
    ]
    read_only_evidence: set[str] = set()
    for field in ("read_first", "immutable_inputs", "forbidden"):
        for value in card.get(field) or []:
            declared = _task_contract_path(value)
            if declared:
                read_only_evidence.add(declared)

    def covered(path: str) -> bool:
        return any(_paths_overlap(path, allowed, glob_aware=True) for allowed in writes)

    findings: dict[str, dict[str, Any]] = {}
    suppressed: list[str] = []

    def record(path: str, source: str, detail: str) -> None:
        if covered(path):
            return
        if path in read_only_evidence:
            if path not in suppressed:
                suppressed.append(path)
            return
        existing = findings.get(path)
        if existing is None:
            findings[path] = {"path": path, "source": source, "detail": detail}
        elif source == "validation_command" and existing["source"] != source:
            # The declared command is the stronger evidence; keep it.
            findings[path] = {"path": path, "source": source, "detail": detail}

    for command in card.get("validation") or []:
        text = str(command or "").replace("\\", "/")
        for token in _VALIDATION_PY_TOKEN_RE.findall(text):
            if not _looks_like_test_path(token):
                continue
            declared = _task_contract_path(token)
            if declared:
                record(
                    declared,
                    "validation_command",
                    f"named by declared validation command: {text[:160]}",
                )

    for raw in (*(card.get("allowed_writes") or []), *(card.get("scope_files") or [])):
        declared = _task_contract_path(raw)
        if not declared or not declared.endswith(".py"):
            continue
        if not declared.startswith(_PRODUCTION_ROOT) or _looks_like_test_path(declared):
            continue
        stem = declared.rsplit("/", 1)[-1][: -len(".py")]
        candidate = f"tests/test_{stem}.py"
        try:
            if not (repo_path / candidate).is_file():
                continue
        except OSError:
            continue
        record(
            candidate,
            "same_stem",
            f"exists on disk and asserts the contract of {declared}",
        )

    ordered = [findings[path] for path in sorted(findings)]
    return {
        "test_scope_warnings": ordered,
        "suggested_allowed_writes": sorted(findings),
        "suppressed_read_only": sorted(suppressed),
    }


_CONTEXT_QUERY_STOPWORDS = frozenset({
    "aiworkhub", "task", "worker", "review", "audit", "repair", "implement",
    "validate", "validation", "code", "source", "graph", "model", "manager",
    "claude", "codex", "deepseek", "glm", "vscode", "the", "and", "for",
    "with", "from", "into", "this", "that", "using",
})


def _task_context_query(
    *,
    title: str,
    topic: str,
    objective: str,
    acceptance: list[str],
    read_first: list[str],
    immutable_inputs: list[str],
    allowed_writes: list[str],
) -> str:
    """Derive a bounded task-entity query instead of a project-name token."""

    ranked: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        token = raw.strip(" ./\\,:;()[]{}<>`'\"")
        if len(token) < 3 or len(token) > 160:
            return
        identity = token.casefold()
        if (
            identity in _CONTEXT_QUERY_STOPWORDS
            or identity.startswith("aiworkhub_")
            or identity in seen
        ):
            return
        seen.add(identity)
        ranked.append(token)

    # Exact declared files/symbol-bearing paths are the strongest authority.
    for raw in (*read_first, *immutable_inputs, *allowed_writes):
        if any(ch in raw for ch in "*?["):
            continue
        normalized = raw.replace("\\", "/").strip()
        if normalized and not normalized.startswith(".git"):
            add(normalized)

    text = " ".join((title, objective, *acceptance, topic))
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_:.+/-]{2,}", text)
    # Prefer identifiers (CamelCase, snake_case, qualified names and paths)
    # over ordinary prose words, then retain a few meaningful fallbacks.
    identifiers = [
        token for token in tokens
        if "_" in token
        or "::" in token
        or "/" in token
        or "." in token
        or any(ch.isupper() for ch in token[1:])
    ]
    for token in (*identifiers, *tokens):
        add(token)
        if len(ranked) >= 8:
            break
    query = " ".join(ranked[:8]).encode("utf-8")[:512].decode(
        "utf-8", errors="ignore"
    ).strip()
    return query or "repository"


def resolve_create_time_runner(runner: str) -> tuple[str, dict[str, Any] | None]:
    """Fold a variant card runner spelling onto its registered route identity.

    NF-2026-00549: a spelling that differs from a registered route only in case
    or ``-``/``_`` separators (measured: ``claude_opus_5`` and ``claude_opus5``
    beside ``claude_opus-5``) would die later at a pinned-model launch with
    ``workforce_route_absent``; it folds onto the one registered spelling here.

    NF-2026-00655 widened the fold set.  It used to be the seven-row launcher
    table alone, which knows nothing about the repository's actual workforce,
    so ``deepseek_v4_pro`` and ``glm-5.2`` were stored as new spellings of
    routes the catalog already owned.  The catalog's own identities are added,
    read from configuration rather than from a built catalog: configuration is
    a fact about the repository, while a built catalog's rows appear and
    disappear with an editor window.

    Nothing is refused.  Measured against 11 days of this repository's
    launches, refusing an unfoldable runner here would have refused 804 of
    2,660 ``claim_start`` events, the great majority of them legitimate
    per-card reviewer identities (``codex_qr_nf492_correctness`` and its
    siblings) that name no model at all.  The second tuple member stays
    reserved for a named refusal and is always ``None`` today.
    """
    from . import process_launcher as _launcher_routes
    from . import workforce_catalog as _catalog

    registered_runners = {
        route_runner
        for route_runner, _adapter in _launcher_routes._CANONICAL_WORKFORCE
    }
    try:
        registered_runners |= set(_catalog.catalog_launch_identities(repo_root()))
    except Exception:  # noqa: BLE001 - an unreadable catalog narrows the fold set only
        pass
    folded_runner = canonical_runner_id(runner, registered_runners)
    if folded_runner is not None:
        return folded_runner, None
    return runner, None


def create_time_runner_route_warnings(runner: str) -> list[str]:
    """Advisory findings about a folded runner's launchability. Never refuses.

    ``resolve_create_time_runner`` folds a variant spelling onto a registered
    route and, by design, refuses nothing: 804 of 2,660 measured ``claim_start``
    events named a legitimate per-card reviewer identity that maps to no model
    at all, so a refusal there would have refused correct work. The consequence
    is that a runner with no route is accepted at create and dies a launch turn
    later -- measured launch_blocked reasons: workforce_route_absent 4,
    vscode_lm_model_required 3, model_rejected 6, adapter_denied_by_repo_policy
    8, glm_credential_missing 8, against 408 distinct runner strings in the task
    DB of which 10 fold-groups are spellings of one route.

    This names that gap at creation without inheriting the refusal risk. Two
    configuration-only facts, never a built catalog (whose rows appear and
    disappear with an editor window):

    * the folded runner resolves to no canonical workforce row and no catalog
      launch identity;
    * and launch's own derivation (``launch_adapter_candidates``) yields no adapter,
      i.e. launch would refuse it; the bare ``claude`` runner never warns (NF-2026-02360).
    """
    from . import process_launcher as _launcher_routes
    from . import workforce_catalog as _catalog

    identity = str(runner or "").strip()
    if not identity or identity == CODEX_RUNNER:
        return []
    table_runners = {
        route_runner for route_runner, _adapter in _launcher_routes._CANONICAL_WORKFORCE
    }
    catalog_runners: set[str] = set()
    try:
        catalog_runners = set(_catalog.catalog_launch_identities(repo_root()))
    except Exception:  # noqa: BLE001 - an unreadable catalog never invents a warning
        return []
    if identity in table_runners or identity in catalog_runners:
        return []
    # NF-2026-02360: warn only when launch's own adapter derivation would refuse.
    adapters, _from_catalog = _catalog.launch_adapter_candidates(repo_root(), identity)
    if adapters:
        return []
    warnings = [
        f"workforce_route_absent:runner={identity}:"
        "no canonical workforce row and no catalog launch identity"
    ]
    return warnings


def _create_payload_from_card(existing_card: Mapping[str, Any]) -> dict[str, Any]:
    """The create-time contract payload an existing card reads back as."""
    from . import host_validation_stage, manager_card_amend, quality_evidence
    existing_context = existing_card.get("project_context")
    if not isinstance(existing_context, dict):
        existing_context = {}
    return {
        "title": str(existing_card.get("title") or ""),
        "runner": str(existing_card.get("runner") or ""),
        "topic": str(existing_card.get("topic") or ""),
        "objective": str(existing_card.get("objective") or ""),
        "evidence": manager_card_amend.normalize_evidence(existing_card.get("evidence")),
        "acceptance": existing_card.get("acceptance") or [],
        "read_only": existing_card.get("read_only") is True,
        "allowed_writes": existing_card.get("allowed_writes") or [],
        "forbidden": existing_card.get("forbidden") or [],
        "required_outputs": existing_card.get("required_outputs") or [],
        "allow_empty_required_outputs": (
            existing_card.get("allow_empty_required_outputs") or []
        ),
        "allow_unchanged_required_outputs": (
            existing_card.get("allow_unchanged_required_outputs") or []
        ),
        "validation": existing_card.get("validation") or [],
        "validation_roles": existing_card.get("validation_roles") or [
            quality_evidence.VALIDATION_ROLE_GENERIC
            for _ in (existing_card.get("validation") or [])
        ],
        "work_kind": str(
            existing_card.get("work_kind")
            or quality_evidence.WORK_KIND_GENERIC
        ),
        # Read back the DECLARED tier, mirroring requested_payload. A card
        # whose tier this module derived carries origin "derived" and was
        # never declared, so it reads back as None; a card written before
        # create-time derivation carries no origin at all and keeps the
        # original behaviour exactly.
        "risk_tier": (
            None
            if str(existing_card.get("risk_tier_origin") or "").strip().lower()
            == "derived"
            else (
                str(existing_card.get("risk_tier") or "").strip().lower()
                or None
            )
        ),
        # Read back the DECLARED difficulty, mirroring requested_payload. A
        # card created without one, or written before the field existed,
        # carries none and reads back as None.
        "difficulty": (
            str(existing_card.get("difficulty") or "").strip().lower() or None
        ),
        "skill_task_family": str(
            existing_card.get("skill_task_family") or ""
        ),
        "skill_stage": str(existing_card.get("skill_stage") or ""),
        "skill_triggers": list(existing_card.get("skill_triggers") or []),
        "skill_applicability": list(
            existing_card.get("skill_applicability") or []
        ),
        "skill_path_scope": str(existing_card.get("skill_path_scope") or ""),
        "priority": str(existing_card.get("priority") or "normal"),
        "task_type": str(existing_context.get("task_type") or "code"),
        "depends_on": existing_card.get("depends_on") or [],
        "read_first": existing_card.get("read_first") or [],
        **{key: existing_card.get(key) or [] for key in ("read_roots", "deny_read")},
        "materialize": existing_card.get("materialize") or [],
        "checkout": existing_card.get("checkout") or "sparse",
        "immutable_inputs": existing_card.get("immutable_inputs") or [],
        "max_live_tokens": (
            (existing_card.get("token_budget") or {}).get("cap_tokens")
            if isinstance(existing_card.get("token_budget"), dict)
            else None
        ),
        **{key: existing_card.get(key) for key in (
            "template_provenance", "wave_goal_binding", *host_validation_stage.HOST_FIELDS)},
    }


def create_task(
    task_id: str,
    title: str,
    runner: str,
    topic: str,
    objective: str,
    acceptance: list[str],
    allowed_writes: list[str],
    forbidden: list[str] | None = None,
    required_outputs: list[str] | None = None,
    allow_empty_required_outputs: list[str] | None = None,
    allow_unchanged_required_outputs: list[str] | None = None,
    validation: list[str] | None = None,
    priority: str = "normal",
    callback_required: bool = True,
    task_type: str = "code",
    depends_on: list[str] | None = None,
    read_first: list[str] | None = None,
    immutable_inputs: list[str] | None = None,
    read_only: bool = False,
    max_live_tokens: int | None = None,
    work_kind: str = "generic",
    validation_roles: list[str] | None = None,
    risk_tier: str | None = None,
    difficulty: str | None = None,
    skill_task_family: str | None = None,
    skill_stage: str | None = None,
    skill_triggers: list[str] | None = None,
    skill_applicability: list[str] | None = None,
    skill_path_scope: str | None = None,
    template_provenance: Mapping[str, Any] | None = None,
    custom_template_escape: str | None = None,
    validation_exemption: str | None = None,
    apply_contract_patch: str | None = None,
    wave_goal_binding: Mapping[str, Any] | None = None,
    *,
    review_target_task_id: str | None = None,
    read_roots: list[str] | None = None,
    deny_read: list[str] | None = None,
    host_commands: list[list[str]] | None = None, host_sweep: Mapping[str, Any] | None = None,
    materialize: list[str] | None = None,
    checkout: str | None = None,
    evidence: str | None = None,
) -> dict[str, Any]:
    """Create one new canonical task card for the verified manager chat.

    Identity, callback provider, and origin thread are derived from the live
    manager route.  They are intentionally not caller-controlled parameters.
    Existing task ids are never overwritten.

    ``callback_required`` controls whether creation must fail closed until a
    callback-capable manager route is observed. Polling-only cards may be
    created while that route is pending. ``depends_on`` (optional) names other task_ids in the same repo that must
    reach the ``finished`` lifecycle state before this card is DAG-ready (see
    ``task_plan.py``). Omitting it (the default, ``None``) is identical to the
    pre-DAG behavior: an empty dependency list that never blocks readiness.

    ``apply_contract_patch`` (optional) is the sha256 digest of a contract
    patch a finalizer already published (``task_templates.build_contract_patch``
    / ``record_contract_patch``). It supplies
    ``allow_unchanged_required_outputs`` BY REFERENCE instead of asking the
    manager to retype paths that must match ``required_outputs`` and
    ``allowed_writes`` byte-for-byte. It is never applied automatically: the
    manager names the digest, and the resolved list then passes exactly the
    same ``validate_required_output_exceptions`` checks a typed list passes.
    Naming both a digest and an explicit list is refused rather than merged.

    ``wave_goal_binding`` (optional) is exactly ``{roadmap_id, goal_id,
    predecessor_task_id}``: this card replaces that predecessor as the named
    active wave goal's current task. It is stored on the card before the
    Roadmap is touched, is part of the idempotent create payload, and is
    never inferred when omitted. A foreign, missing or non-current predecessor
    refuses the create; the reply's ``wave_goal_binding.state`` is
    ``applied``, ``refused`` (a concurrent successor won) or ``pending`` (the
    reconciler repairs it from the durable card binding).

    ``difficulty`` (optional) is ``bounded``, ``standard`` or ``complex``: how
    much of the problem the objective already pins down. It is stored on the
    card as declared (``difficulty_origin`` ``declared``); omitting it stores
    ``None`` with origin ``undeclared`` and is never inferred. It only selects
    the worker's reasoning effort, never lowers the risk tier, and any other
    value is refused as ``invalid_difficulty``.

    ``review_target_task_id`` is internal (no MCP tool passes it): a system
    quality reviewer card names its target and inherits that target's
    callback route instead of the live one (NF-2026-01095). With no live
    manager identity, only a read-only, no-writes ``quality_review`` card
    whose target binding resolves runs under that route (NF-2026-02372);
    the write and capability gates still apply.
    """
    from .system_reviewer_identity import system_reviewer_identity
    identity = _live_manager_identity() or system_reviewer_identity(
        _review_target_callback_binding(review_target_task_id),
        review_target_task_id=review_target_task_id,
        topic=topic, read_only=read_only, allowed_writes=allowed_writes)
    if identity is None:
        return _lifecycle_error("manager_identity_required:task_create", 126)
    # Creation has no pre-existing card whose runner/topic could authorize the
    # write, so the normal card-scoped allowlist is inapplicable here.  Keep
    # the write gate, then require the verified manager capability directly.
    blocked = _canonical_write_gate("add-card")
    if blocked is not None:
        return blocked
    capability_ok, capability_reason = _verify_coordinator_capability(CODEX_RUNNER)
    if not capability_ok:
        return _lifecycle_error(capability_reason, 126)

    task_id = str(task_id or "").strip()
    runner = str(runner or "").strip()
    topic = str(topic or "").strip()
    title = str(title or "").strip()
    objective = str(objective or "").strip()
    priority = str(priority or "normal").strip().lower()
    task_type = str(task_type or "code").strip().lower()
    work_kind = str(work_kind or "generic").strip().lower()
    risk_tier = (
        str(risk_tier).strip().lower()
        if risk_tier is not None
        else None
    )
    difficulty = (
        str(difficulty).strip().lower()
        if difficulty is not None
        else None
    )
    if not _TASK_ID_RE.fullmatch(task_id):
        return _lifecycle_error("invalid_task_id", 2)
    if not _TASK_IDENTITY_RE.fullmatch(runner) or not _TASK_IDENTITY_RE.fullmatch(topic):
        return _lifecycle_error("invalid_runner_or_topic", 2)
    runner, route_error = resolve_create_time_runner(runner)
    if route_error is not None:
        return route_error
    coordinator_worker_runner = runner == CODEX_RUNNER
    # Validate-all-then-refuse over the closed vocabularies and limits the
    # server owns. Measured over 27 manager sessions: 66 of 221 creates were
    # refused, 39 of them on title/objective length, and the refusal was one
    # word for four causes ("invalid_title_or_objective") that named neither
    # the field nor the limit, so the manager found the boundary by re-sending
    # the whole ~5 KB card up to four times. Each check below is deterministic
    # on data already in hand; every violation is collected and returned in one
    # reply. ``stderr`` keeps the first violation's code (callers match on it)
    # and a length refusal names field, cause, length and limit exactly as
    # ``task_templates._bounded_text`` does.
    # ONE shared limit for both creation paths. These used to be two inline
    # numbers here (300/4000) beside ``task_templates.MAX_OBJECTIVE_LENGTH``'s
    # 2000, so 18 of the 66 measured refusals were an objective the raw create
    # accepted and the template create refused -- the same text, two answers,
    # neither of them stating that a second limit existed. The constants now
    # live in exactly one module and both paths read them.
    from . import manager_card_amend, task_templates

    title_limit = task_templates.MAX_TITLE_LENGTH
    objective_limit = task_templates.MAX_OBJECTIVE_LENGTH
    allowed_priorities = task_templates.ALLOWED_PRIORITIES
    allowed_risk_tiers = task_templates.ALLOWED_RISK_TIERS
    allowed_difficulties = task_templates.ALLOWED_DIFFICULTIES
    allowed_task_types = ("code", "data_classification", "research")
    violations: list[dict[str, Any]] = []
    violation_extra: dict[str, Any] = {}

    def text_violation(field: str, value: str, limit: int) -> None:
        if not value:
            reason = f"invalid_{field}:empty"
        elif len(value) > limit:
            reason = f"invalid_{field}:too_long:{len(value)}_chars_exceeds_limit_{limit}"
        else:
            return
        violations.append({
            "code": f"invalid_title_or_objective:{reason}",
            "field": field,
            "length": len(value),
            "limit": limit,
        })

    title_warnings: list[dict[str, Any]] = []
    full_title = title
    title, original_title_length = task_templates.clip_title(title)
    if original_title_length is not None:
        prefixed = f"Full title: {full_title}\n\n{objective}"
        objective = prefixed if len(prefixed) <= objective_limit else objective
        title_warnings.append({
            "code": "title_truncated",
            "original_length": original_title_length,
            "limit": title_limit,
        })
    text_violation("title", title, title_limit)
    text_violation("objective", objective, objective_limit)
    violations.extend(manager_card_amend.evidence_violations(evidence))
    if priority not in allowed_priorities:
        violations.append({
            "code": "invalid_priority",
            "field": "priority",
            "received": priority[:80],
            "allowed": list(allowed_priorities),
        })
        violation_extra["allowed_priorities"] = list(allowed_priorities)
        violation_extra["received_priority"] = priority[:80]
    if risk_tier is not None and risk_tier not in allowed_risk_tiers:
        violations.append({
            "code": "invalid_risk_tier",
            "field": "risk_tier",
            "received": risk_tier[:80],
            "allowed": list(allowed_risk_tiers),
        })
        violation_extra["allowed_risk_tiers"] = list(allowed_risk_tiers)
        violation_extra["received_risk_tier"] = risk_tier[:80]
    if difficulty is not None and difficulty not in allowed_difficulties:
        violations.append({
            "code": "invalid_difficulty",
            "field": "difficulty",
            "received": difficulty[:80],
            "allowed": list(allowed_difficulties),
        })
        violation_extra["allowed_difficulties"] = list(allowed_difficulties)
        violation_extra["received_difficulty"] = difficulty[:80]
    if task_type not in allowed_task_types:
        violations.append({
            "code": "invalid_task_type",
            "field": "task_type",
            "received": task_type[:80],
            "allowed": list(allowed_task_types),
        })
        violation_extra["allowed_task_types"] = list(allowed_task_types)
        violation_extra["received_task_type"] = task_type[:80]
    if not isinstance(read_only, bool):
        violations.append({"code": "read_only_invalid", "field": "read_only"})
    if (
        max_live_tokens is not None
        and (
            isinstance(max_live_tokens, bool)
            or not isinstance(max_live_tokens, int)
            or not 1 <= max_live_tokens <= 100_000_000
        )
    ):
        violations.append({
            "code": "max_live_tokens_out_of_range",
            "field": "max_live_tokens",
            "limit": 100_000_000,
        })
    wave_binding, wave_binding_error = _normalize_wave_goal_binding(
        wave_goal_binding, task_id
    )
    if wave_binding_error:
        violations.append({"code": wave_binding_error, "field": "wave_goal_binding"})
    if violations:
        result = _lifecycle_error(str(violations[0]["code"]), 2)
        result.update(violation_extra)
        result["violations"] = violations
        result["violation_count"] = len(violations)
        result["limits"] = {"title": title_limit, "objective": objective_limit}
        return result

    from . import task_templates

    if (
        isinstance(validation, (list, tuple))
        and len(validation) > task_templates.MAX_PATHS_PER_FIELD
    ):
        return _lifecycle_error("invalid_validation", 2)
    if (
        isinstance(validation_roles, (list, tuple))
        and len(validation_roles) > task_templates.MAX_PATHS_PER_FIELD
    ):
        return _lifecycle_error("invalid_validation_roles", 2)

    try:
        task_templates.validate_custom_validation_roles(
            validation if validation is not None else [],
            validation_roles if validation_roles is not None else [],
        )
    except task_templates.TaskTemplateError as exc:
        return _lifecycle_error(str(exc), 2)

    # Approve the unchanged-output exception BY REFERENCE. 243 tasks ended on
    # required_output_unchanged / residual_contract_file_unchanged /
    # required_output_mismatch / required_output_zero_bytes, and only 32 of
    # 4,681 cards ever declared the exception -- because declaring it meant
    # retyping paths that must match required_outputs AND allowed_writes
    # byte-for-byte. A digest names the exact list the finalizer already
    # measured. Nothing is auto-applied: the manager passes the digest, and the
    # resolved list then faces the identical validation a typed list faces.
    applied_contract_patch: dict[str, Any] | None = None
    patch_digest = str(apply_contract_patch or "").strip()
    if patch_digest:
        if allow_unchanged_required_outputs:
            result = _lifecycle_error(
                "contract_patch_conflicts_with_explicit_list", 2
            )
            result["apply_contract_patch"] = patch_digest[:80]
            result["contract_hint"] = (
                "pass apply_contract_patch OR allow_unchanged_required_outputs, "
                "never both; the digest already names the exact measured list"
            )
            return result
        try:
            patch = task_templates.load_contract_patch(repo_root(), patch_digest)
        except task_templates.TaskTemplateError as exc:
            result = _lifecycle_error(f"invalid_contract_patch:{exc}", 2)
            result["apply_contract_patch"] = patch_digest[:80]
            return result
        patch_task_id = str(patch.get("task_id") or "")
        if patch_task_id and patch_task_id != task_id:
            result = _lifecycle_error(
                f"contract_patch_task_mismatch:{patch_task_id}", 2
            )
            result["apply_contract_patch"] = patch_digest[:80]
            return result
        allow_unchanged_required_outputs = list(
            patch.get("allow_unchanged_required_outputs") or []
        )
        applied_contract_patch = {
            "digest": patch_digest,
            "task_id": patch_task_id,
            "allow_unchanged_required_outputs": list(
                allow_unchanged_required_outputs
            ),
        }

    try:
        acceptance2 = bounded_strings(acceptance, "acceptance", required=True)
        writes2 = bounded_strings(allowed_writes, "allowed_writes")
        forbidden2 = bounded_strings(forbidden or [], "forbidden")
        outputs2 = bounded_strings(required_outputs or [], "required_outputs")
        allow_empty_outputs2 = bounded_strings(
            allow_empty_required_outputs or [],
            "allow_empty_required_outputs",
        )
        allow_unchanged_outputs2 = bounded_strings(
            allow_unchanged_required_outputs or [],
            "allow_unchanged_required_outputs",
        )
        validation2 = bounded_strings(validation or [], "validation")
        validation_roles2 = bounded_strings(validation_roles or [], "validation_roles")
        read_first2 = bounded_strings(read_first or [], "read_first")
        immutable_inputs2 = bounded_strings(immutable_inputs or [], "immutable_inputs")
        # Lazy, like ``toolchain_authority`` below: creation must not widen
        # core's startup dependency surface.
        from .linux_read_roots import read_surface_fields, validate_read_surface
        read_roots2, deny_read2 = validate_read_surface(read_roots, deny_read, repo_root())
        from .worker_materialize import card_checkout_fields, validate_card_checkout
        materialize2, checkout2 = validate_card_checkout(materialize, checkout)
        from .host_validation_stage import HOST_FIELDS, card_host_fields  # NF-2026-02240, opt-in
        host_fields = card_host_fields(host_commands, host_sweep)
    except ValueError as exc:
        return {**_lifecycle_error(str(exc), 2), **getattr(exc, "fields", {})}
    if read_only:
        if writes2:
            return _lifecycle_error("read_only_allowed_writes_forbidden", 2)
        if outputs2:
            return _lifecycle_error("read_only_required_outputs_forbidden", 2)
        if allow_empty_outputs2 or allow_unchanged_outputs2:
            return _lifecycle_error("read_only_output_exceptions_forbidden", 2)
    elif not writes2 and not outputs2:
        return _lifecycle_error("read_only_declaration_required", 2)
    # NF-2026-01946: a card that writes the tool-use policy module also writes
    # every file rendered from it. Widened here, before any check reads
    # writes2, so preview, convert and direct create store one scope. A
    # template receipt hashes its exact expanded list, so it stays as bound.
    from .policy_derived_writes import expand_policy_derived_writes

    writes2, derived_writes2 = (
        expand_policy_derived_writes(writes2, read_only=read_only)
        if template_provenance is None
        else (writes2, [])
    )
    if task_type == "code" and (writes2 or outputs2) and not validation2:
        return _lifecycle_error("code_task_validation_required", 2)
    # The gate above is opt-in twice over: it fires only for task_type "code",
    # and only when the card has a write scope.  A "research" or
    # "data_classification" card with the same write scope declared zero
    # validation, ran zero tests, and still reached review_ready carrying
    # nothing_measured -- which the reviewer short-circuit deliberately does
    # not treat as a failure.  Close that by requiring every card to either
    # declare validation or carry one explicit named exemption.
    try:
        validation_exemption2 = task_templates.resolve_validation_exemption(
            validation=validation2,
            read_only=read_only,
            allowed_writes=writes2,
            required_outputs=outputs2,
            declared=validation_exemption,
        )
    except task_templates.TaskTemplateError as exc:
        result = _lifecycle_error(str(exc), 2)
        result["allowed_validation_exemptions"] = list(
            task_templates.VALIDATION_EXEMPTIONS
        )
        return result
    from . import quality_evidence

    try:
        work_kind, validation_roles2 = quality_evidence.normalize_behavioral_contract(
            work_kind,
            validation2,
            validation_roles2,
        )
    except ValueError as exc:
        result = _lifecycle_error(str(exc), 2)
        result["allowed_work_kinds"] = list(quality_evidence.WORK_KINDS)
        result["allowed_validation_roles"] = list(
            quality_evidence.VALIDATION_ROLES
        )
        return result

    # Risk tier at CREATE, not only at accept.
    #
    # The computation already existed but ran only in accept_review, against
    # the candidate diff: quality_evidence.derive_risk_signals over the changed
    # paths, folded by resolve_risk_profile into an effective tier. Every input
    # it needs is present here -- task_type, validation, and allowed_writes,
    # which IS the card's declared change set -- so the same two functions are
    # called on the same data, earlier. Nothing is re-implemented; a divergence
    # between the create-time and accept-time tier could only come from the
    # candidate touching paths outside its declared write scope, which the
    # write gate already refuses.
    #
    # A caller-declared tier is a floor, never a ceiling: resolve_risk_profile
    # is monotonic, so a declaration can raise the tier and can never lower the
    # floor the paths imply.
    declared_risk_tier = risk_tier
    try:
        risk_signals = quality_evidence.derive_risk_signals(
            {
                "task_type": task_type,
                "validation": validation2,
                "read_only": read_only,
            },
            writes2,
        )
        risk_tier = quality_evidence.resolve_risk_profile(
            declared_risk_tier or quality_evidence.RISK_LOW,
            signals=risk_signals,
        )["effective_tier"]
    except quality_evidence.MalformedConfigError as exc:
        return _lifecycle_error(f"invalid_risk_signals:{exc}", 2)
    risk_tier_origin = "declared" if declared_risk_tier is not None else "derived"
    # Difficulty is declared or absent, never derived: nothing at create time
    # can know how much of the problem the statement already pins down.
    difficulty_origin = "declared" if difficulty is not None else "undeclared"

    # Skill selection vocabulary. Closed sets shared with skill_registry; an
    # unknown token is refused here rather than silently matching nothing.
    from . import skill_registry as _skill_registry

    try:
        skill_task_family2 = (
            _skill_registry.validate_vocabulary_token(skill_task_family, "task_family")
            if skill_task_family is not None and str(skill_task_family).strip()
            else ""
        )
        skill_stage2 = (
            _skill_registry.validate_vocabulary_token(skill_stage, "stage")
            if skill_stage is not None and str(skill_stage).strip()
            else ""
        )
        skill_triggers2 = list(
            _skill_registry.validate_vocabulary_tokens(skill_triggers, "triggers")
        )
        skill_applicability2 = list(
            _skill_registry.validate_vocabulary_tokens(
                skill_applicability, "applicability"
            )
        )
    except _skill_registry.SkillRegistryError as exc:
        result = _lifecycle_error(f"invalid_skill_vocabulary:{exc.code}", 2)
        result["reason_detail"] = str(exc)[:200]
        result["allowed_skill_task_families"] = sorted(
            _skill_registry.SKILL_TASK_FAMILIES
        )
        result["allowed_skill_stages"] = sorted(_skill_registry.SKILL_STAGES)
        result["allowed_skill_triggers"] = sorted(_skill_registry.SKILL_TRIGGERS)
        result["allowed_skill_applicability"] = sorted(
            _skill_registry.SKILL_APPLICABILITY
        )
        return result
    skill_path_scope2 = str(skill_path_scope or "").strip()
    if skill_path_scope2:
        try:
            skill_path_scope2 = _skill_registry.validate_path_scope(skill_path_scope2)
        except _skill_registry.SkillRegistryError as exc:
            result = _lifecycle_error(f"invalid_skill_path_scope:{exc.code}", 2)
            result["reason_detail"] = str(exc)[:200]
            return result
    # Parse every validation command before persisting the card.  The worker
    # uses this exact fail-closed parser later, so accepting syntax here that
    # can never reach execution only burns a provider run before ending in
    # validation_failed.  Import lazily to keep core's startup dependency
    # surface unchanged.
    from . import worker_workspace

    for output_index, output_pattern in enumerate(outputs2):
        try:
            normalized_output = worker_workspace._relative_repo_path(output_pattern)
            output_allowed = worker_workspace._matches(normalized_output, writes2)
        except worker_workspace.WorkspaceError as exc:
            result = _lifecycle_error(
                f"invalid_required_output_path:{exc}",
                2,
            )
            result.update({
                "required_output_index": output_index,
                "required_output": output_pattern[:240],
            })
            return result
        if not output_allowed:
            result = _lifecycle_error(
                f"required_output_not_allowed:{normalized_output}",
                2,
            )
            result.update({
                "required_output_index": output_index,
                "required_output": output_pattern[:240],
                "contract_hint": (
                    "required_outputs accepts repo-relative file paths or glob patterns only; "
                    "put prose requirements in acceptance"
                ),
            })
            return result

    def validate_required_output_exceptions(
        values: list[str],
        *,
        field: str,
        allow_required_glob_match: bool,
        allow_write_glob_match: bool,
    ) -> dict[str, Any] | None:
        for index, raw_path in enumerate(values):
            try:
                normalized = worker_workspace._relative_repo_path(raw_path)
            except worker_workspace.WorkspaceError as exc:
                result = _lifecycle_error(f"invalid_{field}:{exc}", 2)
                result.update({f"{field}_index": index, field: raw_path[:240]})
                return result
            if any(ch in normalized for ch in "*?["):
                result = _lifecycle_error(f"invalid_{field}:glob_forbidden", 2)
                result.update({f"{field}_index": index, field: raw_path[:240]})
                return result
            output_match = any(
                normalized == required
                or (
                    allow_required_glob_match
                    and fnmatch.fnmatchcase(normalized, required)
                )
                for required in outputs2
            )
            if not output_match:
                result = _lifecycle_error(
                    f"{field.removesuffix('s')}_not_in_required_outputs:{normalized}",
                    2,
                )
                result.update({f"{field}_index": index, field: raw_path[:240]})
                return result
            write_match = any(
                normalized == allowed
                or (
                    allow_write_glob_match
                    and fnmatch.fnmatchcase(normalized, allowed)
                )
                for allowed in writes2
            )
            if not write_match:
                result = _lifecycle_error(
                    f"{field.removesuffix('s')}_not_in_allowed_writes:{normalized}",
                    2,
                )
                result.update({f"{field}_index": index, field: raw_path[:240]})
                return result
        return None

    exception_error = validate_required_output_exceptions(
        allow_empty_outputs2,
        field="allow_empty_required_outputs",
        allow_required_glob_match=True,
        allow_write_glob_match=True,
    )
    if exception_error is not None:
        return exception_error
    exception_error = validate_required_output_exceptions(
        allow_unchanged_outputs2,
        field="allow_unchanged_required_outputs",
        allow_required_glob_match=False,
        allow_write_glob_match=False,
    )
    if exception_error is not None:
        return exception_error

    for validation_index, validation_command in enumerate(validation2):
        try:
            worker_workspace.validation_argv(validation_command)
        except worker_workspace.WorkspaceError as exc:
            result = _lifecycle_error(
                f"invalid_validation_command:{exc}",
                2,
            )
            result.update({
                "validation_index": validation_index,
                "validation_command": validation_command[:240],
                "supported_validation_examples": [
                    "pytest -q tests/test_target.py",
                    "ruff check src/target.py tests/test_target.py",
                    "python3 -m pytest -q tests/test_target.py",
                    "python3 scripts/validate_target.py",
                ],
            })
            return result

    # Advisory canonical spelling for the declared command head.
    #
    # Measured: 5,793 declared validation commands use 12 first-token spellings
    # for three tools. The commands are NOT rewritten here, and that is
    # deliberate -- the declared command IS the acceptance evidence, and a card
    # expanded from a template carries a ``template_provenance`` whose
    # ``expanded_contract_digest`` hashes this exact validation list, so a
    # post-expansion rewrite would invalidate the card's own provenance at
    # launch. The canonical spelling is emitted at the point the command is
    # GENERATED (``task_templates`` now builds every command head from
    # ``CANONICAL_VALIDATION_PYTHON``), and reported here for a hand-written
    # command so the manager can see the divergence before it becomes 12
    # spellings of one route.
    #
    # NF-2026-01109: each entry also names ``executes_as``, the absolute
    # interpreter the lane will run (``validation_executes_as.executes_as_fields``).
    from . import validation_executes_as as executes_as_owner

    validation_normalization: list[dict[str, str]] = []
    validation_head_warnings: list[str] = []
    for validation_command in validation2:
        canonical = task_templates.canonical_validation_command(validation_command)
        if canonical != validation_command:
            validation_normalization.append({
                "declared": validation_command[:240],
                "canonical": canonical[:240],
                **executes_as_owner.executes_as_fields(validation_command, repo_root()),
            })
        validation_head_warnings.extend(
            task_templates.validation_command_head_warnings(validation_command)
        )
    for item in writes2:
        path_error = _allowed_write_path_error(item)
        if path_error is not None:
            return path_error
    from . import task_scope_contract

    scope_refusal = task_scope_contract.creation_scope_refusal(repo_root(), {
        "objective": objective,
        "validation": validation2,
        "allowed_writes": writes2,
        "required_outputs": outputs2,
        **(
            {"allow_empty_required_outputs": allow_empty_outputs2}
            if allow_empty_outputs2
            else {}
        ),
        **(
            {"allow_unchanged_required_outputs": allow_unchanged_outputs2}
            if allow_unchanged_outputs2
            else {}
        ),
        "read_first": read_first2,
        "immutable_inputs": immutable_inputs2,
        "forbidden": forbidden2,
    })
    if scope_refusal is not None:
        return scope_refusal

    # Name an unwinnable contract HERE, not one launch turn later.
    #
    # ``ProcessManager._preflight_card`` refuses these with
    # ``task_contract_unwinnable``; measured launch refusals it produced:
    # task_contract_unwinnable 16, workspace_required_input_missing 10,
    # required_outputs_invalid 7. Each was decidable from the card and the
    # repository at creation, and each first cost a claim, a launch turn and a
    # recovery decision.
    #
    # ``toolchain_authority.card_contract_missing_inputs`` is the CARD-PURE half
    # of the launcher's evaluation, split out so it can run here: the full
    # ``ToolchainAuthority.evaluate`` measured 15.0s per card on this repository
    # (13.5s of it resolving the sparse import closure), which no creation path
    # may spend; the split check is three filesystem stats (measured 0.003s).
    # Host capability (a missing ruff, an absent module, a sandbox lane) is
    # deliberately not consulted at all: it is repairable, the launcher repairs
    # it before judging, and the machine composing a card is not necessarily the
    # machine that will run it.
    #
    # ADVISORY, NOT A REFUSAL -- and that is a measured decision, not caution.
    # ``dependency_autolaunch`` classifies ``workspace_required_input_missing``
    # as TRANSIENT for a stated reason: "A sibling card's accept can promote the
    # file into the canonical tree, clearing it." A wave routinely declares a
    # card against a file an earlier card in the same wave produces, so refusing
    # at CREATE -- before any sibling has run -- would refuse cards that become
    # winnable, which is a strictly worse failure than the launch refusal it
    # replaces. Applied to this repository's 1,651 cards carrying validation, the
    # rule fires on 21 (1.3%); every one of them is named here at creation, and
    # the launcher keeps the authority to refuse.
    contract_warnings: list[str] = []
    contract_card_probe = {
        "task_type": task_type,
        "validation": validation2,
        "allowed_writes": writes2,
        "required_outputs": outputs2,
        "read_only": read_only,
        "read_first": read_first2,
        "immutable_inputs": immutable_inputs2,
    }
    try:
        # Lazy, like ``worker_workspace`` above: creation must not widen core's
        # startup dependency surface.
        from . import toolchain_authority as _toolchain_authority

        _missing_inputs = _toolchain_authority.card_contract_missing_inputs(
            repo_root(), contract_card_probe
        )
    except Exception:  # noqa: BLE001 - an unreadable repository never invents a warning
        _missing_inputs = ()
    contract_warnings = [f"{reason}:{token}" for token, reason in _missing_inputs]

    try:
        depends_on2 = task_plan.normalize_depends_on(depends_on)
    except task_plan.TaskPlanError as exc:
        return _lifecycle_error(str(exc), 2)

    # Codex routes expose ``thread_id`` while Claude's verified VS Code
    # manager descriptor exposes ``session_id``.  Both are exact originating
    # chat identities and must be persisted in the same canonical card field.
    # Requiring only thread_id made every valid Claude manager-created task
    # fail with the misleading Codex-specific route_pending error.
    candidate_origin_thread_id = str(
        identity.get("thread_id") or identity.get("session_id") or ""
    ).strip()
    uuid_origin = (
        candidate_origin_thread_id
        if _valid_origin_thread_id(candidate_origin_thread_id)
        else ""
    )
    chat_origin = "" if uuid_origin else _manager_chat_session_origin()
    # A Codex/Claude thread owns its card's callbacks; the seated Manager Chat
    # session is stamped only when no such thread was observed.
    origin_thread_id = uuid_origin or chat_origin
    provider = str(identity["provider"])
    route_state = str(identity.get("route_state") or "")
    inherited_route = _review_target_callback_binding(review_target_task_id)
    if inherited_route is not None:
        origin_thread_id, chat_origin, provider, route_state = inherited_route
    if callback_required and not origin_thread_id:
        provider_name = str(identity.get("provider") or "manager").strip().lower()
        missing_route = (
            "codex_thread_id_not_observed"
            if provider_name == "codex"
            else f"{provider_name}_origin_id_not_observed"
        )
        return _lifecycle_error(
            f"callback_route_pending:{missing_route}",
            126,
        )
    now = datetime.now(timezone.utc).isoformat()
    context_query = _task_context_query(
        title=title,
        topic=topic,
        objective=objective,
        acceptance=acceptance2,
        read_first=read_first2,
        immutable_inputs=immutable_inputs2,
        allowed_writes=writes2,
    )
    session_topic = title.encode("utf-8")[:128].decode("utf-8", errors="ignore").strip() or topic
    semantic_query = f"{title} {topic}".encode("utf-8")[:512].decode(
        "utf-8", errors="ignore"
    ).strip()
    card = {
        "schema_id": "aiworkhub.task_card.v1",
        "task_id": task_id,
        "title": title,
        "runner": runner,
        "topic": topic,
        "mode": "",
        "priority": priority,
        "status": "pending",
        "worker_status": "unclaimed",
        "objective": objective,
        **manager_card_amend.evidence_card_fields(evidence),
        "origin_thread_id": origin_thread_id,
        "manager_chat_session_id": chat_origin,
        "coordinator_provider": provider,
        "callback_required": bool(callback_required),
        "callback_supported": bool(origin_thread_id),
        "manager_route_state": route_state,
        "acceptance": acceptance2,
        "read_only": read_only,
        "allowed_writes": writes2,
        "forbidden": forbidden2,
        "required_outputs": outputs2,
        **(
            {"allow_empty_required_outputs": allow_empty_outputs2}
            if allow_empty_outputs2
            else {}
        ),
        **(
            {"allow_unchanged_required_outputs": allow_unchanged_outputs2}
            if allow_unchanged_outputs2
            else {}
        ),
        "read_first": read_first2,
        **read_surface_fields(read_roots2, deny_read2),
        **card_checkout_fields(materialize2, checkout2), **host_fields,
        "immutable_inputs": immutable_inputs2,
        "validation": validation2,
        "validation_roles": validation_roles2,
        # Why this card is allowed to reach review having measured nothing,
        # by name.  Absent whenever the card declares validation commands, so
        # a downstream reader can tell "exempt for a named reason" apart from
        # "nobody declared anything".  Deliberately NOT part of the
        # create-idempotency payload below: it is derived from read_only and
        # the write scope, which are already compared there, so stamping it
        # cannot turn a legitimate same-payload retry into a false conflict.
        **(
            {"validation_exemption": validation_exemption2}
            if validation_exemption2
            else {}
        ),
        "work_kind": work_kind,
        # Always present now: the tier is computed here from the declared write
        # scope rather than waiting for accept_review to discover it from the
        # candidate diff. ``risk_tier_origin`` says which of the two produced
        # the value, and ``risk_signals`` shows the exact observations behind
        # it, so a reader never has to guess whether a tier was declared.
        "risk_tier": risk_tier,
        "risk_tier_origin": risk_tier_origin,
        "risk_signals": list(risk_signals),
        # The caller-declared difficulty, or None. It is never derived here:
        # ``difficulty_origin`` says whether the value was declared, so a reader
        # (the reasoning-effort policy included) can tell an undeclared card
        # from one that declared "standard".
        "difficulty": difficulty,
        "difficulty_origin": difficulty_origin,
        **({"skill_task_family": skill_task_family2} if skill_task_family2 else {}),
        **({"skill_stage": skill_stage2} if skill_stage2 else {}),
        **({"skill_triggers": skill_triggers2} if skill_triggers2 else {}),
        **(
            {"skill_applicability": skill_applicability2}
            if skill_applicability2
            else {}
        ),
        **({"skill_path_scope": skill_path_scope2} if skill_path_scope2 else {}),
        "depends_on": depends_on2,
        # The exact successor binding, stored before any Roadmap write and
        # never derived from this card's own title, topic or prose.
        **({"wave_goal_binding": wave_binding} if wave_binding is not None else {}),
        "token_budget": (
            {
                "schema_id": "aiworkhub.task_token_budget.v1",
                "cap_tokens": max_live_tokens,
                "enforcement": "live_when_provider_reports_usage",
            }
            if max_live_tokens is not None
            else None
        ),
        "project_context": {
            "required": True,
            "task_type": task_type,
            "source_graph": {
                "mode": "focus",
                "query": context_query,
                "budget": 48,
                "bundle_type": "explore",
                "required": task_type == "code",
            },
            "session": {"topic": session_topic, "limit": 8},
            "ai_memory": {"query": semantic_query, "limit": 5},
            "kb": {"query": semantic_query, "limit": 5},
        },
    }

    # Only caller-controlled task semantics participate in idempotency.  The
    # manager route fields are runtime provenance and may legitimately change
    # after a transport restart, while the requested operation is still the
    # same create.  A same-id/different-payload retry remains a hard conflict.
    requested_payload = {
        "title": title,
        "runner": runner,
        "topic": topic,
        "objective": objective,
        "evidence": manager_card_amend.normalize_evidence(evidence),
        "acceptance": acceptance2,
        "read_only": read_only,
        "allowed_writes": writes2,
        "forbidden": forbidden2,
        "required_outputs": outputs2,
        "allow_empty_required_outputs": allow_empty_outputs2,
        "allow_unchanged_required_outputs": allow_unchanged_outputs2,
        "validation": validation2,
        "validation_roles": validation_roles2,
        "work_kind": work_kind,
        # The CALLER-declared tier, not the derived one. Idempotency compares
        # what was requested; a pre-existing card created before create-time
        # derivation carries no tier at all, and a same-payload retry of it must
        # still reconcile instead of failing as a payload conflict.
        "risk_tier": declared_risk_tier,
        # Declared difficulty as requested (None when the caller declared none),
        # compared against the readback of the stored card field.
        "difficulty": difficulty,
        "skill_task_family": skill_task_family2,
        "skill_stage": skill_stage2,
        "skill_triggers": skill_triggers2,
        "skill_applicability": skill_applicability2,
        "skill_path_scope": skill_path_scope2,
        "priority": priority,
        "task_type": task_type,
        "depends_on": depends_on2,
        "read_first": read_first2,
        **{"read_roots": read_roots2, "deny_read": deny_read2},
        **dict.fromkeys(HOST_FIELDS), **host_fields,
        "materialize": materialize2,
        "checkout": checkout2,
        "immutable_inputs": immutable_inputs2,
        "max_live_tokens": max_live_tokens,
        # None for every caller that declares no binding, exactly as a card
        # written before this field existed reads back.
        "wave_goal_binding": wave_binding,
    }

    try:
        task_templates.reject_unchanged_public_test_outputs(
            allow_unchanged_outputs2, outputs2
        )
        if template_provenance is None:
            bound_provenance = task_templates.classify_task_card(
                allowed_writes=writes2,
                required_outputs=outputs2,
                validation=validation2,
                validation_roles=validation_roles2,
                work_kind=work_kind,
                read_only=read_only,
                read_first=read_first2,
                allow_unchanged_required_outputs=allow_unchanged_outputs2,
                custom_escape=custom_template_escape, read_roots=read_roots2,
            )
        else:
            # A bound provenance object carries the exact source card it was
            # expanded from; a plain JSON receipt (persisted or re-supplied)
            # does not, so authenticate that one against the actual card fields
            # this request would create rather than a caller-chosen expansion.
            # A writable card's authoritative minimality contract is implicit in
            # its expansion, so add it here before the embedded-contract
            # comparison; without it a genuine plain JSON receipt for a writable
            # template is wrongly rejected as a contract mismatch.
            requested_card = (
                None
                if hasattr(template_provenance, "expanded_card")
                else {
                    "allowed_writes": writes2,
                    "read_first": read_first2,
                    "read_only": read_only,
                    "required_outputs": outputs2,
                    "validation": validation2,
                    "validation_roles": validation_roles2,
                    "work_kind": work_kind,
                    **(
                        {}
                        if read_only
                        else {
                            "minimality_contract": (
                                task_templates.CANONICAL_MINIMALITY_CONTRACT
                            )
                        }
                    ),
                }
            )
            bound_provenance = task_templates.validate_template_provenance(
                template_provenance,
                expanded_card=requested_card, read_roots=read_roots2,
            )
            expected_digest = task_templates.expanded_contract_digest(
                {
                    "allowed_writes": writes2,
                    "required_outputs": outputs2,
                    "validation": validation2,
                    "validation_roles": validation_roles2,
                    "work_kind": work_kind,
                    "read_only": read_only,
                    "read_first": read_first2,
                }
            )
            if bound_provenance["expanded_contract_digest"] != expected_digest:
                raise task_templates.TaskTemplateError(
                    "template_expanded_digest_mismatch"
                )
    except task_templates.TaskTemplateError as exc:
        return _lifecycle_error(str(exc), 2)
    # NF-2026-00806: a writable card's authoritative minimality contract is part
    # of the expansion the receipt above authenticates, so persist it as a real
    # card field. Launch re-binds that embedded contract to the PERSISTED fields,
    # and omitting it rejected a genuine empty-required-outputs writable card as
    # ``required_outputs_invalid``. Mirror what the receipt actually hashed
    # rather than asserting a canonical value it never carried; a read-only
    # expansion hashes none, so inventing one would change its own digest.
    embedded_contract = bound_provenance.get("expanded_contract")
    embedded_minimality = (
        embedded_contract.get("minimality_contract")
        if isinstance(embedded_contract, Mapping)
        else None
    )
    if not read_only and isinstance(embedded_minimality, str) and embedded_minimality:
        card["minimality_contract"] = embedded_minimality
    card["template_provenance"] = bound_provenance
    if derived_writes2:
        card["allowed_writes_derived"] = derived_writes2
    requested_payload["template_provenance"] = bound_provenance

    def reconcile_existing(existing_row: Any) -> dict[str, Any]:
        existing_raw = dict(existing_row)
        try:
            existing_card = json.loads(existing_raw["card_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            existing_card = {}
        if not isinstance(existing_card, dict):
            existing_card = {}
        # Preserve the stored columns before canonical_status projects the row
        # through card_json.  Those columns are authoritative when they name a
        # closed row, even if the embedded card still says pending.
        raw_status = str(existing_raw.get("status") or "").strip().lower()
        raw_worker_status = str(
            existing_raw.get("worker_status") or ""
        ).strip().lower()
        if (
            str(existing_raw.get("archived_at") or "").strip()
            or raw_status == "archived"
        ):
            raw_lifecycle = "archived"
        elif raw_status == "superseded" or raw_worker_status == "superseded":
            raw_lifecycle = "superseded"
        elif (
            raw_status in {"finished", "completed", "stale_already_done"}
            or raw_worker_status in {"done", "failed"}
        ):
            raw_lifecycle = "finished"
        else:
            projected = dict(existing_raw)
            projected["status"] = task_store.canonical_status(existing_raw)
            raw_lifecycle = _lifecycle_state(projected)
        existing_lifecycle = (
            raw_lifecycle
            if raw_lifecycle in {"finished", "archived", "superseded"}
            else _lifecycle_state(existing_card)
        )
        if existing_lifecycle in {"finished", "archived", "superseded"}:
            result = _canonical_result(
                ok=False,
                returncode=1,
                stderr=f"task_terminal:{existing_lifecycle}:{task_id}",
                command=["add-card", task_id],
            )
            result.update({
                "task_id": task_id,
                "created": False,
                "reconciled": False,
                "receipt_state": "existing_terminal",
                "terminal_state": existing_lifecycle,
            })
            return result
        existing_payload = _create_payload_from_card(existing_card)
        if existing_payload == requested_payload:
            result = _canonical_result(
                ok=True,
                stdout=json.dumps(existing_card, ensure_ascii=False),
                command=["add-card", task_id],
            )
            result.update({
                "task_id": task_id,
                "created": False,
                "reconciled": True,
                "receipt_state": "existing_identical",
            })
            if wave_binding is not None:
                # A retry after an interrupted cross-store write converges on
                # the same verdict; an applied binding is never applied twice.
                result["wave_goal_binding"] = apply_wave_goal_binding(
                    repo_root(), task_id
                )
            return result
        differing_fields = sorted(
            key for key, value in requested_payload.items()
            if existing_payload.get(key) != value
        )
        result = _canonical_result(
            ok=False,
            returncode=1,
            stderr=f"task_already_exists:{task_id}",
            command=["add-card", task_id],
        )
        result.update({
            "task_id": task_id,
            "created": False,
            "reconciled": False,
            "conflict_fields": differing_fields,
        })
        return result

    # Read-only and before any write: a binding that cannot apply refuses the
    # create instead of persisting a card whose goal pointer never moves.
    wave_binding_refusal = (
        _wave_goal_binding_preflight_refusal(wave_binding, task_id)
        if wave_binding is not None
        else None
    )
    command = ["add-card", task_id]
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        callback_store.init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        existing_row = conn.execute(
            "SELECT status, worker_status, archived_at, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if existing_row is not None:
            conn.rollback()
            return reconcile_existing(existing_row)
        if coordinator_worker_runner:
            conn.rollback()
            result = _lifecycle_error(
                "worker_runner_required:coordinator_codex_forbidden", 2
            )
            result.update({
                "received_runner": runner,
                "contract_hint": (
                    "Use the selected workforce decision's launch_contract.runner for both "
                    "task_create and agent_launch_task. The exact runner 'codex' is the "
                    "manager identity and cannot own or claim worker cards."
                ),
            })
            return result
        if wave_binding_refusal is not None:
            # Decided only for a NEW card: an identical retry of an existing
            # card reconciled above and reports its own recorded verdict.
            conn.rollback()
            return wave_binding_refusal
        if depends_on2:
            existing_cards: dict[str, dict[str, Any]] = {}
            for row in conn.execute(
                "SELECT task_id, card_json, archived_at, worker_status FROM tasks"
            ):
                try:
                    existing_card = json.loads(row["card_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    existing_card = {}
                if not isinstance(existing_card, dict):
                    existing_card = {}
                if str(row["archived_at"] or "").strip():
                    existing_card["archived_at"] = str(row["archived_at"])
                    existing_card["status"] = "archived"
                    # archive_task never rewrites worker_status, so the row
                    # column is the prior state that decides whether the
                    # archived card's work landed (task_plan owns the rule).
                    existing_card["worker_status"] = str(row["worker_status"] or "")
                existing_cards[row["task_id"]] = existing_card
            existing_edges, invalid_ids = task_plan.existing_edges_from_cards(existing_cards)
            try:
                task_plan.validate_new_dependency_edge(
                    task_id, depends_on2, existing_edges, invalid_ids=invalid_ids,
                    archived_unsatisfied=task_plan.archived_unsatisfied_ids(existing_cards),
                )
            except task_plan.TaskPlanError as exc:
                conn.rollback()
                return _canonical_result(ok=False, returncode=2, stderr=str(exc), command=command)
        conn.execute(
            "INSERT INTO tasks(task_id,runner,topic,mode,status,worker_status,priority,objective,card_json,created_at,updated_at,origin_thread_id,archived_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?, '')",
            (
                task_id, runner, topic, "", "pending", "unclaimed", priority,
                objective, json.dumps(card, ensure_ascii=False), now, now,
                origin_thread_id,
            ),
        )
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) VALUES(?,?,?,?,?)",
            (
                task_id, "created", CODEX_RUNNER,
                json.dumps({"provider": provider, "topic": topic}, ensure_ascii=False), now,
            ),
        )
        if wave_binding is not None:
            # Same transaction as the card: the durable, index-backed marker
            # the reconciler repairs from if the Roadmap projection fails.
            conn.execute(
                "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) VALUES(?,?,?,?,?)",
                (
                    task_id, _WAVE_GOAL_BINDING_PENDING_EVENT, CODEX_RUNNER,
                    json.dumps(wave_binding, ensure_ascii=False, sort_keys=True), now,
                ),
            )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        existing_row = conn.execute(
            "SELECT status, worker_status, archived_at, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if existing_row is not None:
            return reconcile_existing(existing_row)
        return _canonical_result(
            ok=False, returncode=1, stderr="task_create_integrity_error", command=command
        )
    finally:
        conn.close()
    result = _canonical_result(
        ok=True,
        stdout=json.dumps(card, ensure_ascii=False),
        command=command,
    )
    result.update({
        "task_id": task_id,
        "created": True,
        "reconciled": False,
        "receipt_state": "created",
        # NF-2026-00258: advisory-only; a non-empty list names evidence paths the
        # declared allowed_writes does not cover. Never blocks creation.
        "scope_warnings": card_scope_warnings(card),
    })
    # Advisory-only test-scope evidence. ``suggested_allowed_writes`` is a
    # SUGGESTION: the card was stored with the declared scope and nothing here
    # widened it. The manager decides whether to recreate with a wider scope.
    result.update(card_test_scope_warnings(card))
    # Advisory Source Graph/ratchet evidence; fails closed per part and never blocks creation.
    from . import card_contract_advice
    result["contract_advice"] = card_contract_advice.contract_advice(repo_root(), card)
    result.update(_task_create_warnings.objective_network_advisory_fields(objective, acceptance))  # NF-2026-02514
    if validation_normalization:
        result["validation_normalization"] = validation_normalization
    if validation_head_warnings:
        result["validation_head_warnings"] = sorted(set(validation_head_warnings))
    from .worker_materialize import checkout_create_warnings  # NF-2026-02553, advisory only

    if create_warnings := [*title_warnings, *checkout_create_warnings(checkout2, repo_root())]:
        result["warnings"] = create_warnings
    if contract_warnings:
        # Same vocabulary the launcher uses, so the manager reads one wording at
        # creation and at launch. Advisory: see the note at the check.
        result["contract_warnings"] = contract_warnings
        result["contract_hint"] = (
            "a declared validation command reads a repository path that neither "
            "exists nor is a declared output of this card; add it to "
            "allowed_writes/required_outputs if the worker must create it, "
            "declare depends_on if a sibling card produces it, or correct the "
            "path -- the launcher refuses this contract"
        )
    if applied_contract_patch is not None:
        result["applied_contract_patch"] = applied_contract_patch
    runner_route_warnings = _task_create_warnings.dedupe_runner_route_warnings(
        repo_root(), runner, create_time_runner_route_warnings(runner)
    )
    if runner_route_warnings:
        result["runner_route_warnings"] = runner_route_warnings
        result["runner_route_hint"] = manager_card_amend.runner_route_remedy_hint(runner)
    if wave_binding is not None:
        # The card and its pending binding are already durable, so this
        # projection can only ever be repaired later, never lost or guessed.
        result["wave_goal_binding"] = apply_wave_goal_binding(repo_root(), task_id)
    return result


def _sdlc_verified_repo() -> tuple[Any, str] | dict[str, Any]:
    root = repo_root()
    readiness = task_store.storage_readiness(root)
    if not readiness.ready:
        return _lifecycle_error(
            f"canonical_task_store_not_ready:{readiness.reason}", 126
        )
    return root, readiness.repo_id


def _sdlc_case_write_authority() -> dict[str, Any] | None:
    identity = _live_manager_identity()
    if identity is None:
        return _lifecycle_error("manager_identity_required:sdlc_case", 126)
    blocked = _canonical_write_gate("sdlc-case")
    if blocked is not None:
        return blocked
    capability_ok, capability_reason = _verify_coordinator_capability(CODEX_RUNNER)
    if not capability_ok:
        return _lifecycle_error(capability_reason, 126)
    return None


def _sdlc_case_refusal(
    exc: Exception,
    *,
    repo_id: str = "",
    case_id: str = "",
    stage: str = "",
    state: str = "",
) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "reason": str(exc)}
    if repo_id:
        result["repo_id"] = repo_id
    if case_id:
        result["case_id"] = case_id
    if stage:
        result["stage"] = stage
    if state:
        result["state"] = state
    return result


def sdlc_case_create(
    case_id: str, request_id: str, links: dict[str, str] | None = None
) -> dict[str, Any]:
    denied = _sdlc_case_write_authority()
    if denied is not None:
        return denied
    binding = _sdlc_verified_repo()
    if isinstance(binding, dict):
        return binding
    root, repo_id = binding
    from . import sdlc_case_store

    try:
        receipt = sdlc_case_store.create_case(
            root, repo_id, case_id, request_id, links or {}
        )
    except (
        sdlc_case_store.SdlcCaseConflict,
        sdlc_case_store.SdlcCaseValidationError,
    ) as exc:
        return _sdlc_case_refusal(exc, repo_id=repo_id, case_id=case_id)
    return {"ok": True, **receipt}


def sdlc_stage_record(
    case_id: str,
    stage: str,
    state: str,
    payload: dict[str, Any],
    request_id: str,
) -> dict[str, Any]:
    denied = _sdlc_case_write_authority()
    if denied is not None:
        return denied
    binding = _sdlc_verified_repo()
    if isinstance(binding, dict):
        return binding
    root, repo_id = binding
    from . import sdlc_case_store

    try:
        receipt = sdlc_case_store.append_stage(
            root, repo_id, case_id, stage, state, payload or {}, request_id
        )
    except (
        sdlc_case_store.SdlcCaseConflict,
        sdlc_case_store.SdlcCaseValidationError,
    ) as exc:
        return _sdlc_case_refusal(
            exc, repo_id=repo_id, case_id=case_id, stage=stage, state=state
        )
    return {"ok": True, **receipt}


def sdlc_case_get(case_id: str) -> dict[str, Any]:
    binding = _sdlc_verified_repo()
    if isinstance(binding, dict):
        return binding
    root, repo_id = binding
    from . import sdlc_case_store

    try:
        return sdlc_case_store.read_case(root, repo_id, case_id)
    except (
        sdlc_case_store.SdlcCaseConflict,
        sdlc_case_store.SdlcCaseValidationError,
    ) as exc:
        return _sdlc_case_refusal(exc, repo_id=repo_id, case_id=case_id)


def sdlc_stage_packet(case_id: str, stage: str) -> dict[str, Any]:
    binding = _sdlc_verified_repo()
    if isinstance(binding, dict):
        return binding
    root, repo_id = binding
    from . import sdlc_case_store

    try:
        return sdlc_case_store.stage_packet(root, repo_id, case_id, stage)
    except (
        sdlc_case_store.SdlcCaseConflict,
        sdlc_case_store.SdlcCaseValidationError,
    ) as exc:
        return _sdlc_case_refusal(exc, repo_id=repo_id, case_id=case_id, stage=stage)


def _sdlc_task_case_id(task_id: str) -> str:
    # Pure function of the task so a replay or a competing request for the same
    # task always resolves to the same case row.
    seed = json.dumps(["aiworkhub.sdlc.task_case.v1", task_id])
    return "case_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def sdlc_case_create_for_task(task_id: str, request_id: str) -> dict[str, Any]:
    from . import sdlc_case_store

    return sdlc_case_create(
        _sdlc_task_case_id(task_id),
        request_id,
        {sdlc_case_store.TASK_LINK_KEY: task_id},
    )


def sdlc_case_for_task(task_id: str) -> dict[str, Any]:
    binding = _sdlc_verified_repo()
    if isinstance(binding, dict):
        return binding
    root, repo_id = binding
    from . import sdlc_case_store

    try:
        return sdlc_case_store.case_for_task(root, repo_id, task_id)
    except (
        sdlc_case_store.SdlcCaseConflict,
        sdlc_case_store.SdlcCaseValidationError,
    ) as exc:
        return _sdlc_case_refusal(exc, repo_id=repo_id)


def mark_review(task_id: str, runner: str | None = None, topic: str | None = None) -> dict[str, Any]:
    """Request review for the exact task owner recorded on the live card.

    Older wiring omitted ``--runner`` and taskctl therefore substituted its
    legacy ``deepseek_flash`` default. Resolve the live identity when needed,
    require any caller-supplied identity to match it, then pass the exact
    runner/topic through to taskctl. The live card establishes the requested
    identity, which must then pass the MCP runner/topic policy allowlist.
    """
    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    live_runner = card.get("claimed_by") or card.get("runner")
    live_topic = card.get("topic")
    if runner is not None and runner != live_runner:
        return _lifecycle_error(f"runner mismatch expected={live_runner} got={runner}")
    if topic is not None and topic != live_topic:
        return _lifecycle_error(f"topic mismatch expected={live_topic} got={topic}")
    if not live_runner or not live_topic:
        return _lifecycle_error("task has no exact runner/topic identity")
    command = ["review", task_id, "--runner", str(live_runner), "--topic", str(live_topic)]
    blocked = _canonical_write_gate(
        "review", runner=str(live_runner), topic=str(live_topic), task_id=task_id
    )
    if blocked is not None:
        return blocked
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        callback_store.init_db(conn)
        cur = conn.execute(
            "UPDATE tasks SET worker_status='review', status='review', updated_at=? "
            "WHERE task_id=? AND worker_status IN ('claimed','in_progress')",
            (now, task_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return _canonical_result(
                ok=False, returncode=1, stderr=f"review_not_startable:task_id={task_id}", command=command
            )
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (
                task_id,
                "review",
                str(live_runner),
                json.dumps({"runner": live_runner, "topic": live_topic}, ensure_ascii=False),
                now,
            ),
        )
        # The task's persisted origin_thread_id is immutable: it identifies
        # the chat that authored/owns the task, never the chat that happens
        # to be reviewing it. Overwriting it with the reviewing manager's own
        # session let a second window/manager silently steal callback
        # ownership of a task it did not create.
        origin_thread_id = callback_store.read_origin_thread(conn, task_id)
        if not origin_thread_id:
            origin_thread_id = str(card.get("origin_thread_id") or "").strip()
        callback_provider = _current_chat_provider(card)
        callback_enqueued = callback_store.enqueue_callback(
            conn,
            task_id,
            origin_thread_id or "",
            "review_ready",
            provider=callback_provider,
        )
        conn.commit()
    finally:
        conn.close()
    card2 = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    result = _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    result["callback_enqueued"] = callback_enqueued
    return result


def mark_done(task_id: str, runner: str | None = None, topic: str | None = None) -> dict[str, Any]:
    """Finalize one exact reviewed card with server-held coordinator authority."""
    if runner not in (None, CODEX_RUNNER):
        return _lifecycle_error(
            f"coordinator runner mismatch expected={CODEX_RUNNER} got={runner}"
        )
    actor = _verified_manager_actor()
    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    live_topic = card.get("topic")
    if not live_topic:
        return _lifecycle_error("task has no exact topic identity")
    if topic is not None and topic != live_topic:
        return _lifecycle_error(f"topic mismatch expected={live_topic} got={topic}")
    if _lifecycle_state(card) == "finished":
        # ``agent_accept_review`` is the authoritative promotion + finish
        # operation for isolated candidates.  Clients commonly reconcile a
        # lost/late acknowledgement by issuing the generic done operation
        # afterwards.  Finished is an idempotent success, not another attempt
        # to bypass promotion, and must be recognized before the retained
        # terminal-review receipt triggers the candidate gate below.
        command = ["done", task_id, "--runner", actor, "--topic", str(live_topic)]
        result = _canonical_result(
            ok=True,
            returncode=0,
            stdout=json.dumps(card, ensure_ascii=False, default=str),
            command=command,
        )
        result["already_done"] = True
        result["reconciled"] = True
        return result
    terminal_review = card.get("terminal_review")
    if isinstance(terminal_review, dict) and terminal_review:
        terminal_substatus = str(terminal_review.get("substatus") or "")
        if terminal_substatus != "review_ready":
            refusal = "done_terminal_review_not_acceptable:" + (
                terminal_substatus or "missing_substatus"
            )
            # NF-2026-01971: a validation_environment terminal is no dead end --
            # name the recorded validation-only replay and hand back its plan.
            plan = (
                terminal_failure_classification.validation_environment_recovery_plan(
                    terminal_review.get("evidence")
                )
                if terminal_substatus == "validation_failed"
                else None
            )
            if plan is None:
                return _lifecycle_error(refusal)
            refused = _lifecycle_error(
                refusal
                + ";recovery="
                + terminal_failure_classification.VALIDATION_ENVIRONMENT_RECOVERY_NAME
            )
            refused["recovery_plan"] = plan
            return refused
        evidence = terminal_review.get("evidence")
        request_identity = (
            evidence.get("request_identity")
            if isinstance(evidence, dict)
            else None
        )
        if isinstance(request_identity, dict) and str(
            request_identity.get("request_id") or ""
        ).strip():
            # A review-first isolated candidate is not in the canonical tree
            # yet. Only ProcessManager.accept_review may revalidate hashes,
            # promote it, and atomically finish the exact request. The generic
            # mark-done surface must never bypass that phase (NF-2026-02524 hint).
            return _lifecycle_error(
                "agent_accept_review_required;hint=aiworkhub_agent_accept_review("
                "hand_promotion={commit_sha,reason}) finishes a candidate landed by hand"
            )
        verification = terminal_review.get("deterministic_verification")
        if not isinstance(verification, dict):
            verification = card.get("deterministic_verification")
        if isinstance(verification, dict) and verification.get("applicable"):
            if not verification.get("pass"):
                return _lifecycle_error("done_deterministic_verification_failed")
    command = ["done", task_id, "--runner", actor, "--topic", str(live_topic)]
    blocked = _canonical_write_gate(
        "done", runner=CODEX_RUNNER, topic=str(live_topic), coordinator_capability=True
    )
    if blocked is not None:
        return blocked
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        cur = conn.execute(
            "UPDATE tasks SET worker_status='done', status='finished', completed_at=?, updated_at=? "
            "WHERE task_id=? AND worker_status='review'",
            (now, now, task_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return _canonical_result(
                ok=False, returncode=1, stderr=f"done_not_reviewable:task_id={task_id}", command=command
            )
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (task_id, "done", actor, json.dumps({"topic": live_topic}, ensure_ascii=False), now),
        )
        conn.commit()
    finally:
        conn.close()
    card2 = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    result = _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    # Issue 5 (stale Source Graph false blocker): this task's outputs were
    # promoted into the canonical working tree (uncommitted) before this
    # finalize. Refresh the Source Graph index BEFORE launching any depends_on
    # dependents, so a child does not query a stale index and falsely report
    # this task's just-produced artifact missing (the measured B954->B955 false
    # blocker). Best-effort and non-overlapping: an index refresh must never
    # fail the finalization itself. Only refresh an ALREADY-running daemon (the
    # production case -- Init Repo starts one per repo); never START a daemon or
    # run a first-ever full build as a side effect of mark_done, which would
    # otherwise spawn an indexing thread on every finalize (e.g. across a whole
    # test suite, where no daemon is running).
    try:
        sg = _source_graph_daemon_module()
        if sg.get_daemon(repo_root()) is not None:
            result["source_graph_refresh"] = source_graph_refresh_now()
        else:
            result["source_graph_refresh"] = {"ok": True, "triggered": False, "reason": "no_running_daemon"}
    except Exception as exc:  # noqa: BLE001 -- refresh must never fail mark_done
        result["source_graph_refresh"] = {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200]}
    result["dependency_autolaunch"] = dependency_autolaunch.reconcile_after_accept(
        repo_root(), task_id, dependency_autolaunch.launch_registered
    )
    _reconcile_retained_workspaces(result)
    return result


def _reconcile_retained_workspaces(result: dict[str, Any]) -> dict[str, Any]:
    """Hand post-decision cleanup to the repository janitor.

    The janitor (``storage_retention.schedule_repository_cleanup``) is
    single-flight and repository-locked; a hint arriving while it runs is
    recorded as one rerun rather than dropped. Its step failures become
    deduplicated NeedFix items; a scheduling failure is reported in
    ``workspace_retention`` and never raised past the committed transition.
    """
    if not result.get("ok"):
        return result
    from . import storage_retention  # local import: keep core import-light

    try:
        queued = storage_retention.schedule_repository_cleanup(repo_root().resolve())
    # A post-commit hint must never fail a committed transition.
    except Exception as exc:  # noqa: BLE001
        result["workspace_retention"] = {
            "ok": False,
            "queued": False,
            "mode": "janitor",
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }
        return result
    result["workspace_retention"] = {"ok": True, "queued": queued, "mode": "janitor"}
    return result


# Bounded, coordinator-side re-derivation of "this retained review changed
# nothing".  Every cap below exists so one malformed card cannot turn a
# rejection into an unbounded filesystem walk.
_MAX_ZERO_DIFF_BASELINE_ENTRIES = 4096
_MAX_ZERO_DIFF_TREE_ENTRIES = 20_000
_MAX_ZERO_DIFF_TREE_BYTES = 512 * 1024 * 1024
_ZERO_DIFF_IGNORE_TIMEOUT_SECONDS = 30

# Distinct structured refusal reasons.  A rejection that fails closed must say
# *why*: an operator reading ``tree_drift`` knows the retained worktree really
# moved, ``unsealed_tree`` knows the evidence never carried a manifest, and
# ``scan_failed`` knows nothing was proven either way.  Collapsing all of them
# back into ``predecessor_request_id_missing_hashes`` is exactly what made the
# original Windows failure undiagnosable.
_ZERO_DIFF_PROVEN = ""
_ZERO_DIFF_CAPABILITY_DENIED = "predecessor_request_id_zero_diff_capability_denied"
_ZERO_DIFF_OUT_OF_ROOT = "predecessor_request_id_zero_diff_workspace_out_of_root"
_ZERO_DIFF_IDENTITY_MISMATCH = "predecessor_request_id_zero_diff_identity_mismatch"
_ZERO_DIFF_UNSEALED_BASELINE = "predecessor_request_id_zero_diff_unsealed_baseline"
_ZERO_DIFF_UNSEALED_TREE = "predecessor_request_id_zero_diff_unsealed_tree"
_ZERO_DIFF_BASELINE_DRIFT = "predecessor_request_id_zero_diff_baseline_drift"
_ZERO_DIFF_TREE_DRIFT = "predecessor_request_id_zero_diff_tree_drift"
_ZERO_DIFF_BUDGET_EXCEEDED = "predecessor_request_id_zero_diff_budget_exceeded"
_ZERO_DIFF_SCAN_FAILED = "predecessor_request_id_zero_diff_scan_failed"
_ZERO_DIFF_IGNORE_CHECK_FAILED = "predecessor_request_id_zero_diff_ignore_check_failed"


class _ZeroDiffBudgetExceeded(Exception):
    """The retained worktree exceeded the bounded zero-diff scan budget."""


def _zero_diff_relative_path(raw: str) -> str:
    """Normalize one repo-relative path the single Windows-safe way.

    Evidence sealed on Windows carries ``src\\audited.py`` while a fresh scan of
    that same file yields ``src/audited.py``.  Both sides of every comparison
    below go through ``worker_workspace._relative_repo_path`` -- the exact
    normalizer the manifest was sealed with -- so a separator difference can
    never read as drift and ``..`` can never escape the root.  Raises
    ``WorkspaceError`` on an unsafe or malformed path.
    """
    from . import worker_workspace

    return worker_workspace._relative_repo_path(raw)


def _bounded_worktree_manifest(root: Path) -> dict[str, str | None]:
    """Hash the complete retained worktree under explicit entry/byte caps.

    ``worker_workspace._worktree_manifest`` is deliberately unbounded: it runs
    against a worktree this process just provisioned.  Here the root arrives on
    a card, so the walk is capped and every failure raises -- a partial or
    truncated manifest must never be able to read as "unchanged".  ``.git`` is
    skipped for the same reason the provisioning manifest skips it: a linked
    worktree's pointer is Git-owned administrative metadata, not candidate
    content.
    """
    from . import worker_workspace

    manifest: dict[str, str | None] = {}
    total_bytes = 0
    stack = [root]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                relative = _zero_diff_relative_path(
                    path.relative_to(root).as_posix()
                )
                if relative == ".git":
                    continue
                if entry.is_symlink():
                    pass
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                    continue
                elif entry.is_file(follow_symlinks=False):
                    total_bytes += entry.stat(follow_symlinks=False).st_size
                else:
                    raise worker_workspace.WorkspaceError(
                        f"zero_diff_special_file:{relative}"
                    )
                if (
                    len(manifest) >= _MAX_ZERO_DIFF_TREE_ENTRIES
                    or total_bytes > _MAX_ZERO_DIFF_TREE_BYTES
                ):
                    raise _ZeroDiffBudgetExceeded(relative)
                manifest[relative] = worker_workspace._hash_path(path)
    return manifest


def _git_ignored_subset(root: Path, candidates: Sequence[str]) -> set[str]:
    """Ask git which of ``candidates`` its own ignore rules exclude.

    The ``changed_paths`` on the evidence were produced by git (``git diff``
    plus ``git ls-files --others --exclude-standard``), so an ignored, untracked
    validation artifact -- ``__pycache__/``, ``.pytest_cache/``, ``.ruff_cache/``,
    ``.coverage`` -- is absent from that list by construction.  A raw tree
    manifest has no such notion, so without this filter a rejection that merely
    ran the declared validation would report drift and fail closed.
    ``check-ignore`` consults the index by default, so a *tracked* path that
    also matches an ignore pattern is still correctly reported as not ignored.
    Raises ``OSError``/``subprocess.SubprocessError`` -- never a silent empty
    set, which would read as "nothing is ignored" and refuse a clean tree.
    """
    completed = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "-z", "--stdin"],
        input="\0".join(candidates).encode("utf-8"),
        capture_output=True,
        timeout=_ZERO_DIFF_IGNORE_TIMEOUT_SECONDS,
        check=False,
    )
    # 0 = at least one path is ignored, 1 = none are.  Anything else (128 = not
    # a repository, bad usage) is an error and must not read as "not ignored".
    if completed.returncode not in (0, 1):
        raise OSError(f"git_check_ignore_failed:{completed.returncode}")
    return {
        row.decode("utf-8", "surrogateescape")
        for row in completed.stdout.split(b"\0")
        if row
    }


def _verify_retained_zero_diff(
    *,
    request_id: str,
    task_id: str,
    authority_repo: Path,
    retained: Path,
    workspace: Mapping[str, Any],
    card_claim_epoch: Any,
    claim_epoch: Any,
) -> str:
    """Mechanically re-derive "this retained review changed nothing".

    Returns ``_ZERO_DIFF_PROVEN`` only when the empty diff is proven from the
    filesystem, else the exact structured refusal reason.  Nothing the card
    declares is authority here: an empty ``changed_paths`` only *selects* this
    path, it never satisfies it.
    """
    from . import worker_workspace

    # A card names the directory this walks and hashes.  Verify the coordinator
    # capability before touching it, so a caller without that capability can
    # neither trigger the scan nor observe a filesystem-derived verdict.
    capability_ok, _capability_reason = _verify_coordinator_capability(CODEX_RUNNER)
    if not capability_ok:
        return _ZERO_DIFF_CAPABILITY_DENIED

    # Identity binding before any hashing: the retained path must be the exact
    # repository-scoped runtime worktree this request/task/claim episode owns.
    if (
        type(card_claim_epoch) is not int
        or type(claim_epoch) is not int
        or claim_epoch < 1
        or claim_epoch != card_claim_epoch
    ):
        return _ZERO_DIFF_IDENTITY_MISMATCH
    if str(workspace.get("request_id") or "").strip() != request_id:
        return _ZERO_DIFF_IDENTITY_MISMATCH
    bound_task = workspace.get("task_id")
    if bound_task is not None and str(bound_task).strip() != task_id:
        return _ZERO_DIFF_IDENTITY_MISMATCH
    try:
        worktrees_root = (
            worker_workspace.configured_runtime_root(authority_repo) / "worktrees"
        ).resolve(strict=False)
        root = retained.resolve(strict=False)
        within_root = root.relative_to(worktrees_root)
    except (OSError, RuntimeError, ValueError, worker_workspace.WorkspaceError):
        return _ZERO_DIFF_OUT_OF_ROOT
    # Provisioning lays every isolated worktree out as
    # ``<runtime>/worktrees/<request_id>/worktree``, so the owning request id is
    # a path component, not a claim in the payload beside it.
    if not within_root.parts or within_root.parts[0] != request_id:
        return _ZERO_DIFF_IDENTITY_MISMATCH

    baseline = workspace.get("workspace_baseline")
    allowed = workspace.get("allowed_writes")
    if type(baseline) is not dict or type(allowed) is not list:
        return _ZERO_DIFF_UNSEALED_BASELINE
    if len(baseline) > _MAX_ZERO_DIFF_BASELINE_ENTRIES:
        return _ZERO_DIFF_BUDGET_EXCEEDED
    # NF-2026-02350: a card carries a tree_baseline stand-in; the full map is
    # this request's own on-disk metadata, accepted only when its digest
    # equals the stand-in.  A legacy inline map is used as stored.
    from .process_launcher import PROCESS_DIR_DEFAULT_REL, PROCESS_DIR_ENV

    process_dir = Path(
        os.environ.get(PROCESS_DIR_ENV) or str(Path(authority_repo) / PROCESS_DIR_DEFAULT_REL)
    )
    tree_baseline = tree_baseline_projection.resolve_tree_baseline(
        workspace,
        metadata_path=tree_baseline_projection.request_metadata_path(process_dir, request_id),
    )
    if type(tree_baseline) is not dict:
        return _ZERO_DIFF_UNSEALED_TREE

    # (1) Per-path authority: ``workspace_baseline`` is the digest map sealed at
    # provisioning for exactly the paths this worker was allowed to write.
    # Recomputing it with the same hasher keeps a declared exact write the
    # baseline never sealed unbindable, and a declared output is never excused
    # by an ignore rule.
    sealed: set[str] = set()
    for relative, expected in baseline.items():
        if type(relative) is not str or (
            expected is not None and type(expected) is not str
        ):
            return _ZERO_DIFF_UNSEALED_BASELINE
        try:
            normalized = _zero_diff_relative_path(relative)
            candidate = root / normalized
            candidate.resolve(strict=False).relative_to(root)
        except (OSError, RuntimeError, ValueError, worker_workspace.WorkspaceError):
            return _ZERO_DIFF_OUT_OF_ROOT
        try:
            observed = worker_workspace._hash_path(candidate)
        except (OSError, RuntimeError, ValueError, worker_workspace.WorkspaceError):
            return _ZERO_DIFF_SCAN_FAILED
        if observed != expected:
            return _ZERO_DIFF_BASELINE_DRIFT
        sealed.add(normalized)
    for declared in allowed:
        if type(declared) is not str or not declared.strip():
            return _ZERO_DIFF_UNSEALED_BASELINE
        if any(char in declared for char in "*?["):
            # A glob is expanded against the worktree at provisioning time, so
            # the per-path baseline cannot enumerate what it matched.  The tree
            # comparison below -- not this pattern -- is the authority that
            # nothing appeared under it.
            continue
        try:
            normalized = _zero_diff_relative_path(declared)
        except (ValueError, worker_workspace.WorkspaceError):
            return _ZERO_DIFF_UNSEALED_BASELINE
        if normalized not in sealed:
            return _ZERO_DIFF_UNSEALED_BASELINE

    # (2) Whole-tree authority: ``tree_baseline`` covers every file, so a path
    # no per-path entry could enumerate -- notably one created after
    # provisioning under a glob ``allowed_writes`` scope -- is still comparable.
    normalized_tree: dict[str, str | None] = {}
    for relative, expected in tree_baseline.items():
        if type(relative) is not str or (
            expected is not None and type(expected) is not str
        ):
            return _ZERO_DIFF_UNSEALED_TREE
        try:
            normalized_tree[_zero_diff_relative_path(relative)] = expected
        except (ValueError, worker_workspace.WorkspaceError):
            return _ZERO_DIFF_UNSEALED_TREE
    if len(normalized_tree) > _MAX_ZERO_DIFF_TREE_ENTRIES:
        return _ZERO_DIFF_BUDGET_EXCEEDED
    try:
        current = _bounded_worktree_manifest(root)
    except _ZeroDiffBudgetExceeded:
        return _ZERO_DIFF_BUDGET_EXCEEDED
    except (OSError, RuntimeError, ValueError, worker_workspace.WorkspaceError):
        return _ZERO_DIFF_SCAN_FAILED
    # This is tree-baseline drift and nothing else: the sealed provisioning
    # manifest against what is on disk now.  It deliberately does not fold in
    # the inherited-parent delta ``worker_workspace._manifest_changed_paths``
    # adds for finalization.  Inherited rework bytes are already present when
    # the tree manifest is sealed, so counting them again here would report an
    # untouched rework worktree as drifted.
    drifted = sorted(
        relative
        for relative in set(normalized_tree) | set(current)
        if normalized_tree.get(relative) != current.get(relative)
    )
    if not drifted:
        return _ZERO_DIFF_PROVEN
    try:
        ignored = _git_ignored_subset(root, drifted)
    except (OSError, ValueError, subprocess.SubprocessError):
        return _ZERO_DIFF_IGNORE_CHECK_FAILED
    if any(relative not in ignored for relative in drifted):
        return _ZERO_DIFF_TREE_DRIFT
    return _ZERO_DIFF_PROVEN


def _predecessor_request_id_from_evidence(evidence: Any) -> str:
    if not isinstance(evidence, dict):
        return ""
    identity = evidence.get("request_identity")
    if isinstance(identity, dict):
        request_id = str(identity.get("request_id") or "").strip()
        if request_id:
            return request_id
    workspace = evidence.get("workspace")
    if isinstance(workspace, dict):
        request_id = str(workspace.get("request_id") or "").strip()
        if request_id:
            return request_id
    return str(evidence.get("request_id") or "").strip()


def _bind_explicit_reject_review_predecessor(
    *,
    request_id: str,
    task_id: str,
    authority_repo: Path,
    card_claim_epoch: Any,
    workspace: Any,
    hashes: Any,
    changed_paths: Any,
    # Only a terminal review states its own diff.  A pinned rework_predecessor
    # derives changed_paths from its hash map, so an absent map there is still
    # missing evidence, never a verifiable empty diff.
    allow_verified_zero_diff: bool = False,
    identity: Any,
    claim_epoch: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(identity, dict):
        return None, "predecessor_request_id_missing_task_id"
    if "task_id" in identity:
        raw_bound_task = identity.get("task_id")
        if type(raw_bound_task) is not str or not raw_bound_task.strip():
            return None, (
                "predecessor_request_id_task_mismatch:"
                f"expected={task_id}:got={raw_bound_task!s}"
            )
        bound_task = raw_bound_task.strip()
        if bound_task != task_id:
            return None, (
                f"predecessor_request_id_task_mismatch:expected={task_id}:got={bound_task}"
            )
    raw_bound_request = identity.get("request_id")
    if type(raw_bound_request) is not str or not raw_bound_request.strip():
        return None, (
            f"predecessor_request_id {request_id} not found in retained review evidence"
        )
    if raw_bound_request.strip() != request_id:
        return None, (
            f"predecessor_request_id {request_id} not found in retained review evidence"
        )

    if not isinstance(workspace, dict):
        return None, "predecessor_request_id_workspace_unretained"
    raw_repo = workspace.get("repo")
    if type(raw_repo) is not str or not raw_repo.strip():
        return None, "predecessor_request_id_repo_mismatch"
    try:
        if Path(raw_repo).resolve(strict=False) != authority_repo.resolve(strict=False):
            return None, "predecessor_request_id_repo_mismatch"
    except (OSError, RuntimeError, ValueError):
        return None, "predecessor_request_id_repo_mismatch"

    workspace_request_id = workspace.get("request_id")
    if type(workspace_request_id) is not str or not workspace_request_id.strip():
        return None, (
            f"predecessor_request_id {request_id} not found in retained review evidence"
        )
    if workspace_request_id.strip() != request_id:
        return None, (
            f"predecessor_request_id {request_id} not found in retained review evidence"
        )

    if "task_id" in workspace:
        workspace_task = workspace.get("task_id")
        if type(workspace_task) is not str or not workspace_task.strip():
            return None, (
                "predecessor_request_id_task_mismatch:"
                f"expected={task_id}:got={workspace_task!s}"
            )
        if workspace_task.strip() != task_id:
            return None, (
                f"predecessor_request_id_task_mismatch:expected={task_id}:got={workspace_task.strip()}"
            )

    workspace_path = workspace.get("path")
    if type(workspace_path) is not str or not workspace_path.strip():
        return None, "predecessor_request_id_workspace_unretained"
    try:
        retained = Path(workspace_path.strip())
    except (OSError, RuntimeError, ValueError):
        return None, "predecessor_request_id_workspace_unretained"
    if retained.is_symlink() or not retained.is_dir():
        return None, "predecessor_request_id_workspace_unretained"

    if (
        allow_verified_zero_diff
        and hashes is None
        and type(changed_paths) is list
        and not changed_paths
    ):
        # A validation_failed terminal review is sealed by
        # ProcessManager._terminal_failure_exact, whose evidence carries
        # changed_paths/promoted_paths but never a changed_path_hashes map, so
        # an attempt that changed nothing arrives here with an absent map and
        # an empty declared diff.  That declaration only selects this path; the
        # empty map below is adopted solely because the verifier re-derived it
        # from the retained worktree on disk, and every way that can fail keeps
        # its own reason instead of collapsing into "missing hashes".
        zero_diff_error = _verify_retained_zero_diff(
            request_id=request_id,
            task_id=task_id,
            authority_repo=authority_repo,
            retained=retained,
            workspace=workspace,
            card_claim_epoch=card_claim_epoch,
            claim_epoch=claim_epoch,
        )
        if zero_diff_error:
            return None, zero_diff_error
        hashes = {}

    if type(hashes) is not dict:
        return None, "predecessor_request_id_missing_hashes"
    if type(changed_paths) is not list:
        return None, "predecessor_request_id_missing_hashes"
    paths: list[str] = []
    seen_paths: set[str] = set()
    for item in changed_paths:
        if type(item) is not str:
            return None, "predecessor_request_id_missing_hashes"
        normalized = item.strip().replace("\\", "/")
        if (
            not normalized
            or normalized.startswith("/")
            or "\x00" in normalized
            or (len(normalized) >= 2 and normalized[1] == ":")
        ):
            return None, "predecessor_request_id_missing_hashes"
        parts = normalized.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            return None, "predecessor_request_id_missing_hashes"
        if normalized in seen_paths:
            return None, "predecessor_request_id_missing_hashes"
        seen_paths.add(normalized)
        paths.append(normalized)
    hash_map: dict[str, str | None] = {}
    for path, digest in hashes.items():
        if type(path) is not str or not path.strip():
            return None, "predecessor_request_id_missing_hashes"
        if digest is not None and (
            type(digest) is not str
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
        ):
            return None, "predecessor_request_id_missing_hashes"
        hash_map[path.strip()] = digest
    if set(hash_map) != set(paths):
        return None, "predecessor_request_id_missing_hashes"

    if type(card_claim_epoch) is not int or card_claim_epoch < 1:
        return None, (
            "predecessor_request_id_claim_epoch_mismatch:"
            f"expected={card_claim_epoch!s}:got={claim_epoch!s}"
        )
    if type(claim_epoch) is not int or claim_epoch < 1:
        return None, (
            "predecessor_request_id_claim_epoch_mismatch:"
            f"expected={card_claim_epoch}:got={claim_epoch!s}"
        )
    if claim_epoch != card_claim_epoch:
        return None, (
            "predecessor_request_id_claim_epoch_mismatch:"
            f"expected={card_claim_epoch}:got={claim_epoch}"
        )

    return {
        "request_id": request_id,
        "workspace": workspace,
        "changed_path_hashes": hash_map,
        "rework_delta": None,
        "claim_epoch": claim_epoch,
    }, None


def _resolve_reject_review_predecessor(
    card: Mapping[str, Any],
    *,
    task_id: str,
    authority_repo: Path,
    predecessor_request_id: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    if predecessor_request_id is None:
        return None, None
    if not isinstance(predecessor_request_id, str):
        return None, "predecessor_request_id_malformed"
    stripped = predecessor_request_id.strip()
    if not stripped:
        return None, "predecessor_request_id must be a non-empty request id or omitted"
    if not _TASK_ID_RE.fullmatch(stripped):
        return None, f"predecessor_request_id_malformed:{stripped}"

    existing = card.get("rework_predecessor")
    terminal_review = card.get("terminal_review")
    evidence = (
        terminal_review.get("evidence")
        if isinstance(terminal_review, dict)
        else None
    )
    identity = evidence.get("request_identity") if isinstance(evidence, dict) else None
    terminal_request_id = _predecessor_request_id_from_evidence(evidence)
    card_epoch = card.get("claim_epoch")

    if isinstance(existing, dict) and str(existing.get("request_id") or "").strip() == stripped:
        existing_identity: dict[str, Any] = {"request_id": stripped}
        if "task_id" in existing:
            existing_identity["task_id"] = existing.get("task_id")
        return _bind_explicit_reject_review_predecessor(
            request_id=stripped,
            task_id=task_id,
            authority_repo=authority_repo,
            card_claim_epoch=card_epoch,
            workspace=existing.get("workspace"),
            hashes=existing.get("changed_path_hashes"),
            changed_paths=list(existing.get("changed_path_hashes") or {}),
            identity=existing_identity,
            claim_epoch=existing.get("claim_epoch"),
        )

    if terminal_request_id == stripped:
        terminal_epoch = (
            terminal_review.get("claim_epoch")
            if isinstance(terminal_review, dict)
            else None
        )
        return _bind_explicit_reject_review_predecessor(
            request_id=stripped,
            task_id=task_id,
            authority_repo=authority_repo,
            card_claim_epoch=card_epoch,
            workspace=evidence.get("workspace") if isinstance(evidence, dict) else None,
            hashes=(
                evidence.get("changed_path_hashes")
                if isinstance(evidence, dict)
                else None
            ),
            changed_paths=(
                evidence.get("changed_paths") if isinstance(evidence, dict) else None
            ),
            allow_verified_zero_diff=True,
            identity=identity if isinstance(identity, dict) else None,
            claim_epoch=terminal_epoch,
        )

    if terminal_request_id or (
        isinstance(existing, dict) and str(existing.get("request_id") or "").strip()
    ):
        return None, f"predecessor_request_id_stale:{stripped}"
    return None, f"predecessor_request_id {stripped} not found in retained review evidence"


def classify_terminal_disposition(card: Mapping[str, Any] | None) -> FailureCategory:
    """Classify one finalized task's failure from structured card evidence only.

    Consults the worker's own structured terminal substatus
    (``terminal_review``/``terminal_failure``/``terminal_substatus``) and any
    provider-sealed structured diagnostic already attached to that evidence.
    A manager's rejection ``reason``, a root-cause candidate, or any other
    free-form prose is never read here -- see
    :func:`aiworkhub.learning_commit.classify_failure_category`.
    """
    if not isinstance(card, Mapping):
        return FailureCategory.INCONCLUSIVE
    terminal_review = card.get("terminal_review")
    terminal_failure = card.get("terminal_failure")
    substatus = ""
    if isinstance(terminal_review, Mapping):
        substatus = str(terminal_review.get("substatus") or "")
    if not substatus and isinstance(terminal_failure, Mapping):
        substatus = str(terminal_failure.get("substatus") or "")
    if not substatus:
        substatus = str(card.get("terminal_substatus") or card.get("worker_status") or "")
    sealed_diagnostics = None
    for source in (terminal_review, terminal_failure):
        if isinstance(source, Mapping):
            evidence = source.get("evidence")
            if isinstance(evidence, Mapping):
                candidate = evidence.get("provider_error")
                if isinstance(candidate, Mapping):
                    sealed_diagnostics = candidate
                    break
    return classify_failure_category(
        terminal_substatus=substatus, sealed_diagnostics=sealed_diagnostics,
    )


def _validate_validation_amendment_commands(commands: list[str]) -> dict[str, Any] | None:
    """Validate amendment commands with task_create's own validation-command
    rules (task_create ~4205-4230 and ~4529-4547), reused rather than
    reimplemented, so a refused command carries the identical error code."""
    from . import quality_evidence, task_templates

    if len(commands) > task_templates.MAX_PATHS_PER_FIELD:
        return _lifecycle_error("invalid_validation", 2)
    try:
        task_templates.validate_custom_validation_roles(
            commands, [quality_evidence.VALIDATION_ROLE_GENERIC] * len(commands)
        )
    except task_templates.TaskTemplateError as exc:
        return _lifecycle_error(str(exc), 2)

    from . import worker_workspace

    for validation_index, validation_command in enumerate(commands):
        try:
            worker_workspace.validation_argv(validation_command)
        except worker_workspace.WorkspaceError as exc:
            result = _lifecycle_error(f"invalid_validation_command:{exc}", 2)
            result.update({
                "validation_index": validation_index,
                "validation_command": validation_command[:240],
                "supported_validation_examples": [
                    "pytest -q tests/test_target.py",
                    "ruff check src/target.py tests/test_target.py",
                    "python3 -m pytest -q tests/test_target.py",
                    "python3 scripts/validate_target.py",
                ],
            })
            return result
    unwinnable = worker_workspace.validation_commands_unwinnable_reason(repo_root, commands)
    if unwinnable is not None:  # NF-2026-01786: refuse before the append-only write
        result = _lifecycle_error(f"validation_amendment_unwinnable:{unwinnable[1]}", 2)
        return {**result, "validation_command": unwinnable[0][:240]}
    return None


def _validation_amendment_mode_error(
    card: Mapping[str, Any],
    commands: list[str],
    mode: str | None,
    roles: list[str] | None,
    *,
    disposition: str = "pending",
) -> tuple[str, dict[str, Any] | None]:
    """NF-2026-01984: resolve ``validation_amendment_mode`` and refuse a bad
    replace/remove before any write by dry-running task_store's own
    ``apply_validation_amendment_mode`` (roles, remove-unknown, empty result
    and the work_kind role gate) on a shallow copy of the live card; the same
    function re-runs on the locked card inside the transaction."""
    resolved = "append" if mode is None else str(mode)
    if resolved not in task_store.VALIDATION_AMENDMENT_MODES:
        return resolved, _lifecycle_error("validation_amendment_mode_invalid", 2)
    if resolved == "append":
        if roles:
            return resolved, _lifecycle_error("validation_amendment_roles_invalid", 2)
        return resolved, None
    if disposition != "pending":
        return resolved, _lifecycle_error("validation_amendment_mode_requires_pending")
    if not commands:
        return resolved, _lifecycle_error("validation_amendment_mode_requires_amendment", 2)
    try:
        task_store.apply_validation_amendment_mode(
            dict(card), commands, mode=resolved, roles=roles
        )
    except ValueError as exc:
        return resolved, _lifecycle_error(str(exc), 2)
    return resolved, None


def _report_validation_amendment_mode(
    result: dict[str, Any], mode: str, applied: list[str]
) -> None:
    """Name a non-append mode on the receipt; append receipts stay unchanged."""
    if mode == "append":
        return
    result["validation_amendment_mode"] = mode
    if mode == "remove":
        result["validation_removed"] = list(applied)


_AMENDMENT_RESERVED_WRITE_ROOTS = (".git", ".aiworkhub/runtime")


def _validate_allowed_writes_amendment_paths(
    card: dict[str, Any], paths: list[str]
) -> dict[str, Any] | None:
    """Refuse what task_create refuses, plus reserved roots and the card's forbidden matches."""
    try:
        writes = bounded_strings(paths, "allowed_writes", required=True)
    except ValueError as exc:
        return _lifecycle_error(str(exc), 2)
    for item in writes:
        # Path.is_absolute() depends on the host OS; the card outlives the host.
        portable = PurePosixPath(item.replace("\\", "/"))
        if (
            "\x00" in item
            or portable.is_absolute()
            or PureWindowsPath(item).drive
            or ".." in portable.parts
        ):
            return _invalid_allowed_write_path_error(item)
        probe = portable.as_posix().lower()
        # fnmatch's * crosses "/", so a glob whose literal prefix still leads
        # into a reserved root (".gi*/config") can match paths under it.
        cut = min((probe.find(ch) for ch in "*?[" if ch in probe), default=len(probe))
        for reserved in _AMENDMENT_RESERVED_WRITE_ROOTS:
            if _paths_overlap(probe, reserved, glob_aware=True) or (
                cut < len(probe) and f"{reserved}/".startswith(probe[:cut])
            ):
                result = _lifecycle_error("allowed_write_reserved_path", 2)
                result["allowed_write"] = item[:240]
                result["reserved_root"] = reserved
                return result
        path_error = _allowed_write_path_error(item)
        if path_error is not None:
            return path_error
    from . import task_scope_contract

    return task_scope_contract.creation_scope_refusal(
        repo_root(), {"forbidden": card.get("forbidden"), "allowed_writes": writes}
    )


def _validate_repo_file_amendment_paths(
    paths: list[str], field: str, *, range_suffix: bool
) -> tuple[list[str], dict[str, Any] | None]:
    """``<field>_amendment`` entries: each an existing repo-relative file (one policy owner)."""
    from . import reject_review_amendments

    return reject_review_amendments.validate_repo_file_amendment_paths(
        paths,
        field,
        range_suffix=range_suffix,
        root=repo_root(),
        reserved_roots=_AMENDMENT_RESERVED_WRITE_ROOTS,
        bound=bounded_strings,
        error=_lifecycle_error,
    )


def _validate_read_first_amendment_paths(
    paths: list[str],
) -> tuple[list[str], dict[str, Any] | None]:
    """Validate read_first entries (existing repo file, optional ``:N`` / ``:N-M`` suffix).

    Returns ``(validated_entries, None)`` or ``([], refusal)``; callers must store the returned entries.
    """
    return _validate_repo_file_amendment_paths(paths, "read_first", range_suffix=True)


_REJECT_CLOSABLE_FAILED_STATES = frozenset({"failed", "worker_failed"})
_REJECT_CLOSURE_TOOLS = (
    "aiworkhub_task_archive",
    "aiworkhub_task_supersede",
    "aiworkhub_task_retry_terminal",
)


def _reject_closable_terminal_card(card: Mapping[str, Any]) -> bool:
    """A non-review card reject_review may retire as archived/superseded.

    Only a blocked or failed card qualifies: its last attempt is terminal and
    no worker is live.  The canonical lifecycle (``task_store.canonical_status``)
    decides, so a processing/claimed card -- or anything unrecognised -- is
    never closable here (fail closed).  A held launch reservation is still
    refused by ``task_store.archive_task`` itself.
    """
    canonical = task_store.canonical_status(dict(card))
    if canonical == "blocked":
        return True
    if canonical != "pending":
        return False
    status = str(card.get("status") or "").strip().lower()
    worker_status = str(card.get("worker_status") or "").strip().lower()
    return (
        status in _REJECT_CLOSABLE_FAILED_STATES
        or worker_status in _REJECT_CLOSABLE_FAILED_STATES
    )


def _reject_not_reviewable(task_id: str, command: list[str]) -> dict[str, Any]:
    """The one reject_not_reviewable refusal, naming the closure tools."""
    return _canonical_result(
        ok=False,
        returncode=1,
        stderr=(
            f"reject_not_reviewable:task_id={task_id} -- the card is not in review "
            "(and not a blocked/failed card closable as archived/superseded); close "
            "or recover it with " + ", ".join(_REJECT_CLOSURE_TOOLS)
        ),
        command=command,
    )


def _review_identity_request_id(card: dict[str, Any]) -> str:
    """The request id the card's review_ready terminal record names, or ""."""
    review = card.get("terminal_review")
    evidence = review.get("evidence") if isinstance(review, dict) else None
    identity = evidence.get("request_identity") if isinstance(evidence, dict) else None
    if not isinstance(identity, dict):
        return ""
    return str(identity.get("request_id") or "").strip()


def _terminal_rejection_updates(
    *,
    disposition: str,
    request_id: str,
    reason: str,
    reason_identity: dict[str, Any],
    explicit_failure_category: str | None,
) -> dict[str, Any]:
    """Build the rejection pin an archived/superseded/blocked reject writes.

    The pin names the request and reason this reject judged, never the previous
    rework episode.  The category is only what the manager named.  It is applied
    by ``task_store.archive_task`` (``card_updates``) in the same preimage-guarded
    transaction as the archive, so no separate write can leave it stale.  A card
    that names no review request gets no pin.
    """
    if not request_id:
        return {}
    return {
        "rejection_disposition": {
            "schema_id": "aiworkhub.rejection_disposition.v1",
            "failure_category": explicit_failure_category or "",
            "failure_category_source": (
                "manager_explicit_infrastructure" if explicit_failure_category else ""
            ),
            "request_id": request_id,
            "changed_path_hashes": {},
            "to": disposition,
            "pinned_at": datetime.now(timezone.utc).isoformat(),
            "reason_identity": reason_identity,
            # No claim epoch or prior episode applies to a retired card's reject.
            "claim_epoch": None,
            "prior_episode": None,
        },
        "review_feedback": {
            "schema_id": "aiworkhub.rework_feedback_delta.v1",
            "instruction": reason,
            "reason_identity": reason_identity,
            "predecessor_request_id": request_id,
            "predecessor_changed_paths": [],
            "residual_identities": [],
        },
    }


def reject_review(
    task_id: str,
    reason: str,
    topic: str | None = None,
    to: str = "pending",
    residual_identities: list[dict[str, str]] | None = None,
    predecessor_request_id: str | None = None,
    failure_category: str | None = None,
    validation_amendment: list[str] | None = None,
    allowed_writes_amendment: list[str] | None = None,
    read_first_amendment: list[str] | None = None,
    validation_amendment_mode: str = "append",
    validation_roles_amendment: list[str] | None = None,
    validation_only: bool = False,
    immutable_inputs_amendment: list[str] | None = None,
    host_commands_amendment: list[list[str]] | None = None,
) -> dict[str, Any]:
    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    live_topic = card.get("topic")
    if not live_topic:
        return _lifecycle_error("task has no exact topic identity")
    if topic is not None and topic != live_topic:
        return _lifecycle_error(f"topic mismatch expected={live_topic} got={topic}")
    # Issue 4: reject-review supports an explicit target disposition. Default
    # "pending" (rework, unchanged). "blocked" parks the task as a coordinator-
    # blocked outcome; "archived"/"superseded" retire it through the atomic
    # archive backend instead of silently requeuing a task whose real next step
    # is dependency-gated replacement.
    disposition = str(to or "pending").strip().lower()
    if disposition not in ("pending", "blocked", "archived", "superseded"):
        return _lifecycle_error(f"invalid reject-review disposition: {disposition}")
    # NF-2026-01352: an over-cap reason is refused before any state change; it
    # used to be cut silently, so the worker lost the tail of the instruction.
    stored_reason_bytes = len(str(reason or "").strip().encode("utf-8"))
    if stored_reason_bytes > _MAX_REWORK_FEEDBACK_BYTES:
        return _lifecycle_error(
            f"reject_reason_too_large:{stored_reason_bytes}>{_MAX_REWORK_FEEDBACK_BYTES}"
        )
    amendment_commands = list(validation_amendment) if validation_amendment else []
    if amendment_commands:
        amendment_error = _validate_validation_amendment_commands(amendment_commands)
        if amendment_error is not None:
            return amendment_error
    amendment_roles = (
        list(validation_roles_amendment) if validation_roles_amendment is not None else None
    )
    amendment_mode, amendment_mode_error = _validation_amendment_mode_error(
        card,
        amendment_commands,
        validation_amendment_mode,
        amendment_roles,
        disposition=disposition,
    )
    if amendment_mode_error is not None:
        return amendment_mode_error
    amendment_paths = allowed_writes_amendment or []
    if amendment_paths:
        if disposition != "pending":
            return _lifecycle_error("allowed_writes_amendment_requires_pending")
        amendment_paths_error = _validate_allowed_writes_amendment_paths(
            card, amendment_paths
        )
        if amendment_paths_error is not None:
            return amendment_paths_error
    read_first_paths = read_first_amendment or []
    validated_read_first: list[str] = []
    if read_first_paths:
        if disposition != "pending":
            return _lifecycle_error("read_first_amendment_requires_pending")
        validated_read_first, read_first_error = _validate_read_first_amendment_paths(
            read_first_paths
        )
        if read_first_error is not None:
            return read_first_error
    # NF-2026-02528: inputs/host checks, not write scope, so validation_only may carry them.
    from . import reject_review_amendments

    validated_inputs, validated_host_commands, input_host_error = (
        reject_review_amendments.validate_input_host_amendments(
            card, disposition, immutable_inputs_amendment, host_commands_amendment,
            validate_paths=_validate_repo_file_amendment_paths, error=_lifecycle_error,
        )
    )
    if input_host_error is not None:
        return input_host_error
    actor = _verified_manager_actor()
    blocked = _canonical_write_gate(
        "reject-review", runner=CODEX_RUNNER, topic=str(live_topic), coordinator_capability=True
    )
    if blocked is not None:
        return blocked
    explicit_failure_category: str | None = None
    base_drift_proof: dict[str, Any] | None = None
    if failure_category is not None:
        # A verified manager may park a candidate because the review machinery
        # itself failed. Keep that signal out of candidate-code learning, but
        # expose no general-purpose taxonomy override: only blocked or pending tasks and
        # only the closed infrastructure vocabulary are accepted here.
        #
        # NF-2026-00847: that vocabulary is a PROJECTION of the canonical typed
        # disposition's manager-intent causes, not a second hand-maintained
        # list. An authenticated manager intent is one of the four evidence
        # authorities allowed to select an action, and this is where it enters.
        if disposition not in ("blocked", "pending"):
            return _lifecycle_error("failure_category_requires_blocked_disposition")
        try:
            requested_category = FailureCategory(str(failure_category).strip())
        except ValueError:
            return _lifecycle_error("invalid_rejection_failure_category")
        allowed_categories = {
            FailureCategory(value)
            for value in terminal_failure_classification.MANAGER_REJECTION_INTENT_CAUSES
        }
        if requested_category not in allowed_categories:
            return _lifecycle_error("rejection_failure_category_not_infrastructure")
        explicit_failure_category = requested_category.value
        if requested_category is FailureCategory.BASE_DRIFT:
            base_drift_proof, base_drift_error = base_drift_proof_module.base_drift_proof(card, repo_root)
            if base_drift_error is not None:
                return _lifecycle_error(f"base_drift_unproven:{base_drift_error}")
    # NF-2026-02171: absent a manager category, a failed accept's durable record decides.
    accept_failure_category, accept_failure_proof = (
        accept_failure_cause.classify_reject(card, task_id, _review_identity_request_id(card), repo_root)
        if explicit_failure_category is None
        else (None, None)
    )
    base_drift_proof = base_drift_proof or accept_failure_proof
    # Keep the exact SQL preimage while artifact I/O happens outside a writer
    # transaction. A later review episode must never receive this snapshot.
    snapshot_conn = _canonical_connect(readonly=True)
    try:
        review_preimage = snapshot_conn.execute(
            "SELECT * FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
    finally:
        snapshot_conn.close()
    if review_preimage is None or task_store._decode_task_card(review_preimage) != card:
        return _lifecycle_error("reject_review_episode_changed")
    review_preimage = dict(review_preimage)
    normalized_residuals: list[dict[str, str]] = []

    def residual_error(code: str, *, index: int | None = None) -> dict[str, Any]:
        result = _lifecycle_error(code, 2)
        result["residual_identities_schema"] = {
            "type": "array",
            "minItems": 1,
            "maxItems": 256,
            "items": {
                "type": "object",
                "required": ["path", "pointer"],
                "additionalProperties": False,
                "properties": {
                    "path": {"type": "string", "description": "repo-relative file path"},
                    "pointer": {"type": "string", "description": "JSON pointer beginning with /"},
                },
            },
            "example": [{"path": "data/residual.json", "pointer": "/rows/7"}],
        }
        if index is not None:
            result["invalid_index"] = index
        return result

    if residual_identities is not None:
        if disposition != "pending" or not isinstance(residual_identities, list):
            return residual_error("residual_identities_require_pending_rework")
        if not residual_identities or len(residual_identities) > 256:
            return residual_error("invalid_residual_identities")
        raw_allowed = card.get("allowed_writes")
        raw_allowed = raw_allowed if isinstance(raw_allowed, list) else []
        allowed_write_paths = [
            path
            for path in (_task_contract_path(v) for v in raw_allowed)
            if path
        ]

        def _residual_within_allowed_write(residual: str, allowed: str) -> bool:
            if residual == allowed:
                return True
            if any(ch in allowed for ch in "*?["):
                return fnmatch.fnmatchcase(residual, allowed)
            if not allowed.endswith("/"):
                return False
            return residual.startswith(allowed.rstrip("/") + "/")

        seen_residuals: set[tuple[str, str]] = set()
        for index, row in enumerate(residual_identities):
            if not isinstance(row, dict):
                return residual_error("invalid_residual_identities", index=index)
            path = _task_contract_path(row.get("path"))
            raw_path = str(row.get("path") or "").strip().replace("\\", "/")
            pointer = str(row.get("pointer") or "").strip()
            if (
                not path
                or not pointer.startswith("/")
                or len(pointer) > 1000
                or "\x00" in pointer
            ):
                return residual_error("invalid_residual_identities", index=index)
            has_unsafe_shape = (
                any(ch in path for ch in "*?[]")
                or any(seg in (".", "..") for seg in path.split("/"))
                or path.endswith("/")
                or re.match(r"^(?:\./)*/", raw_path) is not None
                or (len(path) > 1 and path[1] == ":")
            )
            if has_unsafe_shape or not any(
                _residual_within_allowed_write(path, allowed)
                for allowed in allowed_write_paths
            ):
                return residual_error("residual_artifact_outside_scope", index=index)
            key = (path, pointer)
            if key in seen_residuals:
                continue
            seen_residuals.add(key)
            normalized_residuals.append({"path": path, "pointer": pointer})

    # V2 predecessor selection: resolve the explicit predecessor_request_id
    # or default to the current review request identity.  None (omitted)
    # defaults to the current terminal_review request.  "" (empty string)
    # fails closed -- an explicit no-predecessor intent must be unambiguous.
    # A non-empty value is validated against durable card evidence
    # (rework_predecessor or terminal_review.evidence) and must pass
    # same-repo, same-task workspace containment plus changed-path hash
    # verification before any card state change or GC scheduling.
    def _validated_rework_delta(
        raw: Any,
        *,
        expected_request_id: str,
        expected_claim_epoch: int | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        # NF-2026-01655: one descriptor policy, shared with the validation-only
        # replay recovery of a predecessor whose worktree retention collected.
        from . import worker_workspace

        return worker_workspace.validated_rework_delta(
            raw,
            authority_repo=repo_root(),
            task_id=task_id,
            expected_request_id=expected_request_id,
            expected_claim_epoch=expected_claim_epoch,
        )

    def _resolve_predecessor(
        explicit: str | None,
        *,
        validate_delta: bool,
    ) -> tuple[dict[str, Any] | None, str | None]:
        resolved, error = _resolve_reject_review_predecessor(
            card,
            task_id=task_id,
            authority_repo=repo_root(),
            predecessor_request_id=explicit,
        )
        if error or resolved is None:
            return resolved, error
        if not validate_delta:
            return resolved, None
        hash_map = resolved.get("changed_path_hashes") or {}
        if not hash_map:
            resolved = dict(resolved)
            resolved["rework_delta"] = None
            return resolved, None
        existing = card.get("rework_predecessor")
        terminal_review = card.get("terminal_review")
        evidence = (
            terminal_review.get("evidence")
            if isinstance(terminal_review, dict)
            else None
        )
        expected_epoch = resolved.get("claim_epoch")
        if type(expected_epoch) is not int:
            expected_epoch = None
        if (
            isinstance(existing, dict)
            and str(existing.get("request_id") or "").strip() == resolved["request_id"]
        ):
            raw_delta = existing.get("rework_delta")
        else:
            raw_delta = evidence.get("rework_delta") if isinstance(evidence, dict) else None
        if raw_delta is None:
            # Successful candidates published before the full-payload seal was
            # introduced can be repaired only from their current, authenticated
            # artifact bundle and retained bytes.  This is intentionally after
            # the manager/write gate and before the task-state transaction.
            from .successful_rework_recovery import (
                SuccessfulReworkRecoveryError,
                recover_descriptor,
            )

            if not isinstance(evidence, dict):
                return None, "predecessor_request_id_missing_delta"
            try:
                raw_delta = recover_descriptor(
                    repo_root(),
                    task_id,
                    str(resolved["request_id"]),
                    expected_epoch or 0,
                    evidence,
                    terminal_episode=terminal_review,
                )
            except (OSError, SuccessfulReworkRecoveryError):
                return None, "predecessor_request_id_missing_delta"
        terminal_delta, delta_error = _validated_rework_delta(
            raw_delta,
            expected_request_id=str(resolved["request_id"]),
            expected_claim_epoch=expected_epoch,
        )
        if delta_error:
            if (isinstance(terminal_review, dict)
                    and terminal_review.get("substatus") == "review_ready"
                    and isinstance(evidence, dict)
                    and isinstance(evidence.get("attempt_artifact_manifest"), dict)):
                return None, "successful_rework_invalid_delta:" + delta_error
            return None, delta_error
        resolved = dict(resolved)
        resolved["rework_delta"] = terminal_delta
        return resolved, None

    rework_delta_reuse_error: str | None = None
    selected_predecessor = predecessor_request_id
    current_terminal = card.get("terminal_review")
    # NF-2026-02073: the review_ready request under judgement is the default
    # predecessor for every disposition, not only rework.  Without this a
    # terminal reject falls back to whatever identity the card carries, which
    # after an earlier rework episode names that episode's request.
    auto_selected = False
    if (selected_predecessor is None
            and isinstance(current_terminal, dict)
            and current_terminal.get("substatus") == "review_ready"
            and isinstance(current_terminal.get("evidence", {}).get("attempt_artifact_manifest"), dict)):
        selected_predecessor = str(current_terminal.get("request_id") or "")
        auto_selected = disposition != "pending"
    resolved_predecessor, pred_error = _resolve_predecessor(
        selected_predecessor, validate_delta=(disposition == "pending")
    )
    if auto_selected and pred_error:
        # Only an explicit predecessor may refuse a terminal reject.  The card's
        # own review identity, read at the rejected_request_id site, still names
        # the same request.
        resolved_predecessor, pred_error = None, None
    if (
        disposition == "pending"
        and pred_error is not None
        and pred_error.startswith("rework_delta_")
    ):
        # A malformed delta is not authority for candidate bytes, but it must
        # not trap the task in review forever.  Re-resolve only the immutable
        # predecessor identity so the rejection can complete, then discard
        # every workspace/hash/delta reuse field below.  The next launch starts
        # from canonical HEAD and receives the bounded review feedback only.
        resolved_predecessor, identity_error = _resolve_predecessor(
            predecessor_request_id, validate_delta=False
        )
        if identity_error:
            return _lifecycle_error(identity_error)
        rework_delta_reuse_error = pred_error
        pred_error = None
    if pred_error:
        return _lifecycle_error(pred_error)

    # NF-2026-00249: a rejection supersedes the request under review, so every
    # quality-review child bound to *that exact request* is now stranded.
    # accept_review already finalizes the reviewers it consumes; reject_review
    # historically did not, leaving them review_ready forever pointing at a
    # request id that no longer exists.  Resolve the exact rejected request now,
    # before begin_claim_episode() clears terminal_review, then reuse the shared
    # disposition_reviewer_children primitive to finalize only the reviewers
    # bound to it.  A rework relaunch carries a *different* request id, so its
    # reviewers never match this (task_id, request_id) filter and survive.
    if resolved_predecessor is not None:
        rejected_request_id = str(resolved_predecessor["request_id"] or "").strip()
    else:
        rejected_request_id = _review_identity_request_id(card)

    def _finalize_bound_reviewers() -> list[dict[str, Any]]:
        """Supersede every quality-review child bound to the rejected request.

        Returns rows matching accept_review's ``reviewer_finalization`` shape
        (``task_id`` / ``finished`` / ``cleanup_error``) so a manager reading
        either receipt sees the same thing.  An empty verified set is passed:
        on rejection no reviewer is accepted, so each bound child is superseded
        out of the review queue.  A reviewer still *running* when the rejection
        lands is superseded too, deliberately -- its verdict would target a
        candidate that has just been rejected, and leaving it ``review_ready``
        would recreate the exact queue noise this fix removes.
        """
        if not rejected_request_id:
            return []
        from . import task_engine  # local import: core <-> task_engine cycle-safe

        outcome = task_engine.disposition_reviewer_children(
            repo_root(),
            task_id,
            verified_reviewer_task_ids=[],
            parent_request_id=rejected_request_id,
            disposition="rejected",
        )
        try:
            payload = json.loads(str(outcome.get("stdout") or "{}"))
        except (TypeError, json.JSONDecodeError):
            payload = {}
        finalized = {str(tid) for tid in (payload.get("finalized") or [])}
        superseded = {str(tid) for tid in (payload.get("superseded") or [])}
        errored: dict[str, str] = {}
        for entry in payload.get("errors") or []:
            reviewer_id, _, message = str(entry).partition(":")
            errored[reviewer_id] = message
        rows: list[dict[str, Any]] = []
        # ``skipped`` includes reviewer cards owned by another parent.  They
        # were deliberately not disposed and therefore must never enter the
        # cleanup receipt consumed by ``cancel_disposed_reviewer_processes``.
        for reviewer_task_id in sorted(finalized | superseded | set(errored)):
            rows.append({
                "task_id": reviewer_task_id,
                "finished": reviewer_task_id in finalized
                or reviewer_task_id in superseded,
                "cleanup_error": errored.get(reviewer_task_id, ""),
            })
        return rows

    raw_reason = str(reason or "")
    reason_bytes = raw_reason.encode("utf-8")
    bounded_reason, reason_truncated = _bounded_utf8_prefix(
        raw_reason.strip(), _MAX_REWORK_FEEDBACK_BYTES
    )
    reason_identity = {
        "bytes": len(reason_bytes),
        "sha256": hashlib.sha256(reason_bytes).hexdigest(),
        "truncated": reason_truncated,
    }
    # Last point at which the rejection's structured cause is readable at all:
    # begin_claim_episode() below erases terminal_review/terminal_substatus from
    # the card, so classifying later -- which is when a learning commit runs --
    # can only ever answer "inconclusive". Classify now, pin the answer below.
    terminal_disposition = (
        explicit_failure_category
        or accept_failure_category
        or classify_terminal_disposition(card).value
    )
    failure_category_source = (
        "manager_explicit_infrastructure"
        if explicit_failure_category is not None
        else accept_failure_cause.FAILURE_CATEGORY_SOURCE
        if accept_failure_category is not None
        else "terminal_evidence"
    )
    # NF-2026-00638: the contract this rejection judged, pinned on the durable
    # event before any amendment below can change the card.  The reject depth
    # cap counts only rows whose pinned identity equals the relaunched card's.
    from . import launch_replay_guard, validation_replay_policy  # local: launch_replay_guard imports core
    if refusal := validation_replay_policy.repeated_replay_refusal(card, terminal_disposition, rejected_request_id, _review_identity_request_id(card), validation_only and disposition == "pending", _lifecycle_error):
        return refusal  # NF-2026-02491: refused before the first write

    judged_contract_identity = launch_replay_guard.task_contract_identity(card)
    command = [
        "reject-review", task_id, "--runner", actor, "--topic", str(live_topic),
        "--reason", bounded_reason, "--to", disposition,
    ]
    if explicit_failure_category is not None:
        command.extend(["--failure-category", explicit_failure_category])
    # archived / superseded retire the card atomically (archived_at + card_json
    # + task_events) via the shared archive backend. A card in review may be
    # retired; so may a blocked/failed card whose last attempt is terminal
    # (NF-2026-01999) -- it has no live worker, so closing it is the same
    # archive with the same audit event. A processing card never is.
    if disposition in ("archived", "superseded"):
        in_review = str(card.get("worker_status") or "").strip().lower() == "review"
        closable_terminal = not in_review and _reject_closable_terminal_card(card)
        if not in_review and not closable_terminal:
            return _reject_not_reviewable(task_id, command)
        ok, state = task_store.archive_task(
            repo_root(), task_id,
            actor=actor, reason=f"reject_review:{reason}"[:200],
            # A blocked/failed closure never overrides the live-launch guard.
            allow_processing=(disposition == "superseded" and in_review),
            operation=disposition,
            # NF-2026-02073: this terminal reject's own pin (request, reason and
            # explicit-only category) is written in the archive's transaction.
            card_updates=_terminal_rejection_updates(
                disposition=disposition,
                # No review record (a failed relaunch): the retired launch is the episode judged.
                request_id=rejected_request_id or str(card.get("launch_request_id") or "").strip(),
                reason=bounded_reason,
                reason_identity=reason_identity,
                explicit_failure_category=explicit_failure_category,
            ),
        )
        if not ok:
            return _canonical_result(
                ok=False, returncode=1, stderr=f"reject_{disposition}_failed:{state}", command=command
            )
        card2 = task_store.get_task(repo_root(), task_id)
        stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
        result = _reconcile_retained_workspaces(
            _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
        )
        result["reviewer_finalization"] = _finalize_bound_reviewers()
        return result

    now = datetime.now(timezone.utc).isoformat()
    # A pending disposition means "rework this exact candidate", not "throw
    # the candidate away and start again from Git HEAD".  Preserve a bounded,
    # hash-authenticated pointer to the retained review workspace before
    # begin_claim_episode() clears terminal_review.  ProcessManager's GC keeps
    # this exact request pinned while the task is pending, and the next
    # isolated launch materializes only these reviewed changed paths as its
    # initial baseline.  Legacy/malformed review evidence is left unpinned so
    # old cards remain rejectable; a new launch then follows the historical
    # clean-HEAD behavior rather than trusting incomplete evidence.
    predecessor_workspace_reused = False
    if disposition in ("pending", "blocked"):
        terminal_review = card.get("terminal_review")
        evidence = (
            terminal_review.get("evidence")
            if isinstance(terminal_review, dict)
            else None
        )
        identity = evidence.get("request_identity") if isinstance(evidence, dict) else None
        workspace = evidence.get("workspace") if isinstance(evidence, dict) else None
        changed_hashes = (
            evidence.get("changed_path_hashes") if isinstance(evidence, dict) else None
        )
        if resolved_predecessor is not None and rework_delta_reuse_error is None and not auto_selected:
            pred_request_id: str = resolved_predecessor["request_id"]
            pred_workspace: dict[str, Any] = resolved_predecessor["workspace"]
            pred_changed_hashes: dict[str, str] = resolved_predecessor["changed_path_hashes"]
            pred_rework_delta = resolved_predecessor.get("rework_delta")
        elif resolved_predecessor is not None and not auto_selected:
            pred_request_id = str(resolved_predecessor["request_id"] or "").strip()
            pred_workspace = {}
            pred_changed_hashes = {}
            pred_rework_delta = None
        else:
            pred_request_id = (
                str(identity.get("request_id") or "").strip()
                if isinstance(identity, dict)
                else ""
            )
            pred_workspace = workspace
            pred_changed_hashes = changed_hashes
            # NF-2026-01112: a blocked rejection pins the sealed delta exactly
            # as a pending one does.  Otherwise recover_blocked_rework of an
            # unedited candidate cannot see the delta and fails every
            # inherited path as required_output_unchanged.
            terminal_epoch = (
                terminal_review.get("claim_epoch")
                if isinstance(terminal_review, dict)
                else None
            )
            if type(terminal_epoch) is not int or terminal_epoch < 1:
                terminal_epoch = card.get("claim_epoch")
            raw_delta = (
                evidence.get("rework_delta")
                if isinstance(evidence, dict)
                else None
            )
            if (
                raw_delta is None
                and isinstance(terminal_review, dict)
                and terminal_review.get("substatus") == "validation_failed"
            ):
                # NF-2026-02564: a validation_failed candidate is sealed without a
                # descriptor.  Its retained worktree, when every changed path still
                # hashes to the sealed map, rebuilds the delta through the same
                # builder and validator a review_ready candidate uses; otherwise
                # the reset to HEAD below names this code instead of being silent.
                from .rework_retained_delta import rebuilt_retained_rework_delta

                rebuilt_delta = rebuilt_retained_rework_delta(
                    card,
                    task_id=task_id,
                    request_id=pred_request_id,
                    claim_epoch=terminal_epoch,
                    identity=identity,
                    workspace=pred_workspace,
                    changed_hashes=pred_changed_hashes,
                )
                if rebuilt_delta is None:
                    pred_rework_delta = None
                    delta_error = "rework_delta_descriptor_missing"
                else:
                    pred_rework_delta, delta_error = _validated_rework_delta(
                        rebuilt_delta,
                        expected_request_id=pred_request_id,
                        expected_claim_epoch=(
                            terminal_epoch if type(terminal_epoch) is int else None
                        ),
                    )
            else:
                pred_rework_delta, delta_error = _validated_rework_delta(
                    raw_delta,
                    expected_request_id=pred_request_id,
                    expected_claim_epoch=(
                        terminal_epoch if type(terminal_epoch) is int else None
                    ),
                )
            if delta_error:
                rework_delta_reuse_error = delta_error
                pred_workspace = {}
                pred_changed_hashes = {}
                pred_rework_delta = None
        if (
            pred_request_id
            and isinstance(pred_workspace, dict)
            and str(pred_workspace.get("request_id") or "").strip() == pred_request_id
            and isinstance(pred_changed_hashes, dict)
            and pred_changed_hashes
        ):
            # NF-2026-02293: task, epoch and contract identity go on every link so a
            # byte-identical replay can prove what its predecessor was reviewed
            # against; the digest is THIS card's, before any later amendment.
            from .review_orchestrator import contract_identity_digest

            pred_claim_epoch = (
                identity.get("claim_epoch")
                if isinstance(identity, dict)
                and str(identity.get("request_id") or "").strip() == pred_request_id
                else (resolved_predecessor or {}).get("claim_epoch")
            )
            predecessor_workspace_reused = True
            card["rework_predecessor"] = {
                "schema_id": "aiworkhub.rework_predecessor.v1",
                "request_id": pred_request_id,
                "task_id": task_id,
                "workspace": pred_workspace,
                "changed_path_hashes": pred_changed_hashes,
                "residual_identities": (
                    normalized_residuals if disposition == "pending" else []
                ),
                "pinned_at": now,
                "contract_identity_sha256": contract_identity_digest(card),
                **(
                    {"claim_epoch": pred_claim_epoch}
                    if type(pred_claim_epoch) is int and pred_claim_epoch >= 1
                    else {}
                ),
            }
            # NF-2026-01556: mirror task_store.recover_blocked_rework by pinning
            # terminal_substatus when the review's request matches pred_request_id.
            review_request_id = (
                str(identity.get("request_id") or "").strip()
                if isinstance(identity, dict)
                else ""
            )
            review_substatus = (
                str(terminal_review.get("substatus") or "").strip()
                if isinstance(terminal_review, dict)
                else ""
            )
            if review_substatus and review_request_id == pred_request_id:
                card["rework_predecessor"]["terminal_substatus"] = review_substatus
            if pred_rework_delta is not None:
                # Keep the authenticated descriptor for audit while projecting
                # the exact compact shape consumed by worker_workspace after
                # the retained predecessor worktree has been collected.
                card["rework_predecessor"].update({
                    "task_id": pred_rework_delta["task_id"],
                    "claim_epoch": pred_rework_delta["claim_epoch"],
                    "delta_artifact": {
                        "path": pred_rework_delta["artifact_path"],
                        "digest": pred_rework_delta["artifact_sha256"],
                    },
                    "rework_delta": pred_rework_delta,
                })
        elif disposition == "pending" and normalized_residuals:
            return residual_error("residual_contract_requires_review_predecessor")
    if disposition == "pending":
        # Rework prompts carry one compact delta, never the previous terminal
        # envelope or raw worker transcript.  The retained workspace is the
        # content authority; this object only tells the successor what failed
        # and which residual identities remain in scope.
        card["review_feedback"] = {
            "schema_id": "aiworkhub.rework_feedback_delta.v1",
            "instruction": bounded_reason,
            "reason_identity": reason_identity,
            "predecessor_request_id": pred_request_id,
            "predecessor_changed_paths": sorted(
                str(path) for path in (pred_changed_hashes or {})
            )[:256],
            "residual_identities": normalized_residuals,
            # NF-2026-02564: the predecessor-resolution outcome travels with the
            # count, so a reset to HEAD is never reported as an empty diff.
            "predecessor_workspace_reused": predecessor_workspace_reused,
            "rework_delta_reuse_error": rework_delta_reuse_error,
        }
        # The review feedback is now the latest instruction.
        card.pop("recovery_feedback", None)
    # begin_claim_episode() clears terminal_review/terminal_substatus from the
    # card in this same transition, and a learning commit runs long after it.
    # Re-deriving the failure taxonomy from the card at learning time therefore
    # always read a card whose only structured cause evidence had already been
    # erased, and answered "inconclusive" for every rework rejection. Pin the
    # classification computed above -- while that evidence was still on the
    # card -- under the exact request identity this rejection adjudicated, so a
    # later commit can bind it to the right episode instead of guessing.
    #
    # Deliberately NOT a task_store.CURRENT_EPISODE_CARD_FIELDS member: it
    # describes the episode that just ended, not the one about to start, so the
    # next genuine claim must not clear it. It is written here by the canonical
    # rejection path from structured evidence only, never by a worker or from
    # manager prose.
    card["rejection_disposition"] = {
        "schema_id": "aiworkhub.rejection_disposition.v1",
        "failure_category": terminal_disposition,
        "failure_category_source": failure_category_source,
        "request_id": pred_request_id,
        "changed_path_hashes": dict(pred_changed_hashes if isinstance(pred_changed_hashes, dict) else {}),
        "to": disposition, "pinned_at": now,
        # NF-2026-02073: the reason this episode judged, so no receipt for a
        # later terminal reject reads the reason of an older rework episode.
        "reason_identity": reason_identity,
    }
    if base_drift_proof is not None:
        card["rejection_disposition"]["base_drift_proof"] = base_drift_proof
    accept_failure_cause.mark_rejected_replay(card, terminal_disposition, rejected_request_id, _review_identity_request_id(card), validation_only=validation_only)
    # A validation-only replay grant is bound to the episode the manager just
    # adjudicated.  If that candidate is rejected, the successor must invoke a
    # provider to apply the feedback instead of replaying the rejected bytes.
    card.pop("validation_only_replay_authorization", None)
    prior_episode = task_store.begin_claim_episode(card)
    if disposition == "blocked":
        # NF-2026-00307 / audit A6: this was the path through the blocked-reason
        # requirement.  ``task_store``'s writers (``mark_launch_failed``,
        # ``mark_terminal_failure``) all route their reason through
        # ``blocker_reason_or_named_gap``, and
        # ``tests/test_blocked_reason_required.py`` pins them -- but a MANAGER
        # rejection reaches ``blocked`` here, through a hand-built card update
        # that never wrote ``blocker_reason`` at all.  Measured on this
        # repository: 14 of the 15 blocked cards carrying no reason whatsoever
        # over 30 days were rejections, and every one of them HAD a reason -- the
        # manager typed it, and it was recorded in ``review_feedback`` and in the
        # event payload while the field an operator actually reads stayed empty.
        # The same boundary function every other writer uses now fills it.
        card.update(
            status="blocked",
            worker_status="blocked",
            blocker_reason=task_store.blocker_reason_or_named_gap(
                bounded_reason,
                path="reject_review",
                # ``inconclusive`` is the classifier's own admission that it
                # established nothing, so it is exactly the "bare canonical
                # name that satisfies a non-empty check while informing no
                # one" this file's boundary test forbids.  Only a real
                # category is worth falling back to; otherwise the named gap
                # identifies this path, which is what an operator can act on.
                fallback=(
                    ""
                    if terminal_disposition == FailureCategory.INCONCLUSIVE.value
                    else terminal_disposition
                ),
            ),
            blocked_at=now,
            blocked_by=actor,
        )
        set_clause = "worker_status='blocked', status='blocked', card_json=?, updated_at=?"
    else:  # "pending" -- rework, requeue for a fresh claim
        card.update(status="pending", worker_status="unclaimed", claimed_by=None)
        set_clause = (
            "worker_status='unclaimed', status='pending', claimed_by=NULL, "
            "card_json=?, updated_at=?"
        )
    try:
        applied_validation_amendment = (
            task_store.apply_validation_amendment_mode(
                card, amendment_commands, mode=amendment_mode, roles=amendment_roles
            )
            if amendment_commands
            else []
        )
    except ValueError as exc:
        return _canonical_result(
            ok=False,
            returncode=1,
            stderr=f"invalid_validation_amendment:{exc}",
            command=command,
        )
    try:
        applied_allowed_writes_amendment = (
            task_store.apply_allowed_writes_amendment(
                card, amendment_paths, actor=actor, request_id=rejected_request_id
            )
            if amendment_paths
            else []
        )
    except ValueError as exc:
        return _canonical_result(
            ok=False,
            returncode=1,
            stderr=f"invalid_allowed_writes_amendment:{exc}",
            command=command,
        )
    try:
        applied_read_first_amendment = (
            task_store.apply_read_first_amendment(
                card, validated_read_first, actor=actor, request_id=rejected_request_id
            )
            if read_first_paths
            else []
        )
    except ValueError as exc:
        return _canonical_result(
            ok=False,
            returncode=1,
            stderr=f"invalid_read_first_amendment:{exc}",
            command=command,
        )
    # NF-2026-02528: immutable_inputs is replaced, host_commands appended (both audited).
    try:
        applied_immutable_inputs_amendment, applied_host_commands_amendment = (
            reject_review_amendments.apply_input_host_amendments(
                card, validated_inputs, validated_host_commands, actor=actor,
                request_id=rejected_request_id,
            )
        )
    except ValueError as exc:
        stderr = f"invalid_input_host_amendment:{exc}"
        return _canonical_result(ok=False, returncode=1, stderr=stderr, command=command)
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        reject_payload: dict[str, Any] = {
            "topic": live_topic,
            "reason": bounded_reason,
            "reason_identity": reason_identity,
            "terminal_disposition": terminal_disposition,
            # NF-2026-00638: the classification and the judged contract are
            # pinned on the durable row, because the card's own terminal record
            # is erased by this transition and the depth cap counts rows only.
            "failure_category": terminal_disposition,
            "failure_category_source": failure_category_source,
            "contract_identity": judged_contract_identity,
            "request_id": str(pred_request_id or rejected_request_id or ""),
            "to": disposition,
            "prior_episode": prior_episode,
            "rework_delta_reuse_error": rework_delta_reuse_error,
        }
        if base_drift_proof is not None:
            reject_payload["base_drift_proof"] = base_drift_proof
        if validation_only:
            # NF-2026-01142: no code change asked; the cap predicate skips it.
            reject_payload["validation_only"] = True
        # An amendment applied by this same rejection changes the contract the
        # next launch carries, so its counter starts fresh: no cap record then.
        rejection_depth: dict[str, Any] | None = None
        # Only a counted lap carries the record: a blocked or infrastructure
        # reject made after the cap must not claim one.
        current_is_counted = bool(
            launch_replay_guard.counted_candidate_code_rejects(
                [reject_payload], judged_contract_identity
            )
        )
        if current_is_counted and (
            launch_replay_guard.task_contract_identity(card) == judged_contract_identity
        ):
            try:
                prior_rejects = launch_replay_guard.reject_event_payloads(conn, task_id)
            except sqlite3.Error:
                # Unreadable history pins nothing: manager judgment, no record.
                prior_rejects = []
            rejection_depth = launch_replay_guard.rejection_depth_record(
                contract_identity=judged_contract_identity,
                rejected_request_ids=launch_replay_guard.counted_candidate_code_rejects(
                    [*prior_rejects, reject_payload], judged_contract_identity
                ),
                recorded_at=now,
                actor=actor,
            )
        if rejection_depth is None:
            card.pop("rejection_depth", None)
        else:
            card["rejection_depth"] = rejection_depth
            reject_payload["rejection_depth"] = rejection_depth
        cur = conn.execute(
            f"UPDATE tasks SET {set_clause} WHERE task_id=? AND worker_status='review' "
            "AND runner=? AND topic=? AND status=? AND claimed_by IS ? "
            "AND claimed_at IS ? AND card_json=?",
            (
                json.dumps(
                    task_store.persistable_card_payload(card),
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
                task_id,
                review_preimage["runner"], review_preimage["topic"],
                review_preimage["status"], review_preimage["claimed_by"],
                review_preimage["claimed_at"], review_preimage["card_json"],
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return _reject_not_reviewable(task_id, command)
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (
                task_id,
                "reject_review",
                actor,
                json.dumps(reject_payload, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    card2 = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    result = _reconcile_retained_workspaces(
        _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    )
    if amendment_commands:
        result["validation_amendment_applied"] = applied_validation_amendment
        _report_validation_amendment_mode(
            result, amendment_mode, applied_validation_amendment
        )
    if amendment_paths:
        result["allowed_writes_amendment_applied"] = applied_allowed_writes_amendment
    if applied_read_first_amendment:
        result["read_first_amendment_applied"] = applied_read_first_amendment
    if applied_immutable_inputs_amendment:
        result["immutable_inputs_amendment_applied"] = applied_immutable_inputs_amendment
    if applied_host_commands_amendment:
        result["host_commands_amendment_applied"] = applied_host_commands_amendment
    if rejection_depth is not None:
        # The next launch of this unchanged contract is refused by
        # launch_replay_guard.reject_depth_refusal; say so on the receipt now.
        result["rejection_depth"] = rejection_depth
    if rework_delta_reuse_error is not None:
        result["rework_delta_recovery"] = {
            "schema_id": "aiworkhub.rework_delta_recovery.v1",
            "state": "discarded_untrusted_delta",
            "reason": rework_delta_reuse_error,
            "predecessor_request_id": pred_request_id,
        }
    result["reviewer_finalization"] = _finalize_bound_reviewers()
    # A rejection teaches at least as much as an acceptance, and the duty is
    # cheapest here -- the findings that caused it are still in hand. Naming it
    # writes nothing: the lesson stays a manager judgement.
    result["learning_commit_owed"] = learning_commit.commit_owed(
        task_id=task_id,
        request_id=str(pred_request_id or ""),
        outcome="rejected",
        changed_paths=[
            str(entry.get("path") or "")
            for entry in (residual_identities or [])
            if isinstance(entry, dict)
        ],
    )
    # The rejection half of the same evidence loop as accept: one row per skill
    # this card received, actor derived from the card's own runner. Imported
    # locally because manager_skill_tools imports core. Never raises.
    from . import manager_skill_tools as _skill_tools

    _skill_tools.record_decision_evidence(
        repo_root(),
        task_id=task_id,
        request_id=str(pred_request_id or ""),
        outcome="rejected",
    )
    # Both of the following read the card as it stood WHEN THIS REJECTION WAS
    # ADJUDICATED. ``begin_claim_episode`` above cleared ``terminal_review``
    # from the live card, and the failing checks and reviewer findings live
    # only there; ``review_preimage`` is the exact SQL preimage this function
    # already proved equal to that card, so this is a decode, not a re-read.
    from . import learning_commit_store as _learning_store  # local: cycle-safe
    from . import needfix_store as _needfix_store  # local: cycle-safe

    try:
        judged_card = task_store._decode_task_card(review_preimage)
    except (TypeError, ValueError, KeyError):
        judged_card = {}
    # A reviewer card is archived once the parent finishes (1,796 so far),
    # taking every unconverted finding with it. Draft them here, while they are
    # still in hand -- mechanically, from the card's own evidence. The manager
    # files one with needfix_add; the DESCRIPTION stays the manager's.
    result["needfix_candidates"] = _needfix_store.fold_draft_for_receipt(
        _needfix_store.draft_from_review_evidence(
            judged_card, request_id=str(pred_request_id or "")
        )
    )
    # Measured 2026-09-08: 3,383 decisions produced 130 session documents and
    # the injected bundle's session section read evidence_count 0 in 743 of 743
    # requests, so the successor's mandated session query was empty by
    # construction. One event document per decision is what makes the
    # predecessor's rejection visible to the rework worker.
    result["session_decision_event"] = _learning_store.record_decision_event(
        repo_root(),
        task_id=task_id,
        request_id=str(pred_request_id or ""),
        decision="rejected",
        changed_path_hashes=pred_changed_hashes,
        review_feedback=card.get("review_feedback"),
        failure_category=terminal_disposition,
    )
    return result


def _validation_replay_predecessor_gate_missing(
    card: Mapping[str, Any], *, task_id: str
) -> bool:
    """Whether a validation-only replay of ``card`` can never find its predecessor gate.

    Mirrors where the launcher looks for the gate: a terminal process event of
    the predecessor, then that request packet's inherited replay gate.  This
    checks presence only; the launcher still authenticates the gate on launch.
    """
    context = card.get("project_context")
    context = context if isinstance(context, dict) else {}
    if str(context.get("task_type") or "") != "code" and context.get("required") is not True:
        return False
    predecessor = card.get("rework_predecessor")
    request_id = (
        str(predecessor.get("request_id") or "").strip()
        if isinstance(predecessor, dict)
        else ""
    )
    if not request_id:
        return False  # task_store refuses the missing predecessor itself
    from . import process_event_ledger, process_launcher

    process_log = Path(
        os.environ.get(
            process_launcher.PROCESS_LOG_ENV,
            str(repo_root() / process_launcher.PROCESS_LOG_DEFAULT_REL),
        )
    )
    try:
        for event in process_event_ledger.iter_events(process_log):
            if (
                event.get("request_id") == request_id
                and event.get("task_id") == task_id
                and event.get("state") in process_launcher.TERMINAL_PROCESS_STATES
                and isinstance(event.get("worker_mcp_gate"), dict)
            ):
                return False
    except Exception:  # noqa: BLE001 - unreadable process authority has no gate
        pass
    process_dir = Path(
        os.environ.get(
            process_launcher.PROCESS_DIR_ENV,
            str(repo_root() / process_launcher.PROCESS_DIR_DEFAULT_REL),
        )
    )
    try:
        metadata = json.loads(
            (process_dir / f"{request_id}.request.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return True
    worker_mcp = metadata.get("worker_mcp") if isinstance(metadata, dict) else None
    inherited = (
        worker_mcp.get("inherited_predecessor_gate")
        if isinstance(worker_mcp, dict)
        else None
    )
    return not (
        isinstance(inherited, dict)
        and isinstance(inherited.get("worker_mcp_gate"), dict)
    )


def recover_blocked_rework(
    task_id: str,
    *,
    feedback_reason: str = "",
    topic: str | None = None,
    validation_only_replay: bool = False,
    clean_root_if_predecessor_missing: bool = False,
    validation_amendment: list[str] | None = None,
    scope_rejection_resolved: bool = False,
    allowed_writes_amendment: list[str] | None = None,
    validation_amendment_mode: str = "append",
    validation_roles_amendment: list[str] | None = None,
    infra_reject_preimage_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recover one exact blocked task through the canonical task-store transaction."""
    amendment_paths = allowed_writes_amendment or []
    if amendment_paths and validation_only_replay:
        # NF-2026-01701: a replay keeps the exact sealed scope.
        return _lifecycle_error(
            "allowed_writes_amendment_conflicts_with_validation_only_replay"
        )
    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    live_topic = card.get("topic")
    if not live_topic:
        return _lifecycle_error("task has no exact topic identity")
    if topic is not None and topic != live_topic:
        return _lifecycle_error(f"topic mismatch expected={live_topic} got={topic}")

    amendment_commands = list(validation_amendment) if validation_amendment else []
    if amendment_commands:
        amendment_error = _validate_validation_amendment_commands(amendment_commands)
        if amendment_error is not None:
            return amendment_error
    amendment_roles = (
        list(validation_roles_amendment) if validation_roles_amendment is not None else None
    )
    amendment_mode, amendment_mode_error = _validation_amendment_mode_error(
        card, amendment_commands, validation_amendment_mode, amendment_roles
    )
    if amendment_mode_error is not None:
        return amendment_mode_error
    applied: list[str] = []
    if amendment_paths:
        amendment_paths_error = _validate_allowed_writes_amendment_paths(
            card, amendment_paths
        )
        if amendment_paths_error is not None:
            return amendment_paths_error
    applied_allowed_writes: list[str] = []

    # NF-2026-01352: refused whole, never truncated, before the write gate.
    bounded_feedback = str(feedback_reason or "").strip()
    feedback_bytes = len(bounded_feedback.encode("utf-8"))
    if feedback_bytes > _MAX_REWORK_FEEDBACK_BYTES:
        return _lifecycle_error(
            f"feedback_reason_too_large:{feedback_bytes}>{_MAX_REWORK_FEEDBACK_BYTES}"
        )
    actor = _verified_manager_actor()
    command = [
        "recover-blocked-rework",
        task_id,
        "--runner",
        actor,
        "--topic",
        str(live_topic),
    ]
    blocked = _canonical_write_gate(
        "recover-blocked-rework",
        runner=CODEX_RUNNER,
        topic=str(live_topic),
        coordinator_capability=True,
        task_id=task_id,
    )
    if blocked is not None:
        return blocked
    if (
        validation_only_replay
        and (infra_reject_preimage_out is not None or str(card.get("status") or "").strip().lower() == "blocked")
        and _validation_replay_predecessor_gate_missing(card, task_id=task_id)
    ):
        # NF-2026-01112: the launcher refuses such a replay on every launch.
        # Refuse here instead, so the card stays blocked and can still be
        # recovered without replay.
        reason = "validation_only_replay_predecessor_gate_missing"
        result = _canonical_result(
            ok=False,
            returncode=1,
            stderr=f"recover_blocked_rework_failed:{reason}",
            command=command,
        )
        result["reason"] = reason
        return result
    try:
        task_store_kwargs: dict[str, Any] = {
            "actor": actor,
            "feedback_reason": bounded_feedback,
            "validation_only_replay": bool(validation_only_replay),
            "clean_root_if_predecessor_missing": bool(
                clean_root_if_predecessor_missing
            ),
        }
        if infra_reject_preimage_out is not None:
            task_store_kwargs.update(infra_reject_replay=True, infra_reject_preimage_out=infra_reject_preimage_out)
        if scope_rejection_resolved:
            # NF-2026-01169: forwarded only when set, so the default call is
            # byte-for-byte the pre-existing transaction.
            task_store_kwargs["scope_rejection_resolved"] = True
        if amendment_commands:
            task_store_kwargs["validation_amendment"] = amendment_commands
            task_store_kwargs["applied_out"] = applied
            if amendment_mode != "append":
                # NF-2026-01984: forwarded only for a non-append mode, so the
                # append call stays byte-for-byte the pre-existing transaction.
                task_store_kwargs["validation_amendment_mode"] = amendment_mode
                if amendment_roles is not None:
                    task_store_kwargs["validation_roles_amendment"] = amendment_roles
        if amendment_paths:
            task_store_kwargs["allowed_writes_amendment"] = amendment_paths
            task_store_kwargs["allowed_writes_applied_out"] = applied_allowed_writes
        ok, state = task_store.recover_blocked_rework(
            repo_root(), task_id, **task_store_kwargs
        )
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    if not ok:
        failed = _canonical_result(
            ok=False,
            returncode=1,
            stderr=f"recover_blocked_rework_failed:{state}",
            command=command,
        )
        failed.update(task_store.replay_finalize_failed_next_action(state))
        return failed
    card2 = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    result = _reconcile_retained_workspaces(
        _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    )
    if amendment_commands:
        # ``applied`` is filled by task_store only from a branch that committed,
        # so an idempotent already-recovered success reports [] rather than
        # commands the stored card never received (NF-2026-01151).
        result["validation_amendment_applied"] = applied
        _report_validation_amendment_mode(result, amendment_mode, applied)
    if amendment_paths:
        result["allowed_writes_amendment_applied"] = applied_allowed_writes
    return result


_RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES: frozenset[str] = frozenset(
    {
        "cancelled",
        "timed_out",
        "output_budget_exceeded",
        "launch_failed",
        "worker_failed",
        "finalize_failed",
        "process_lost",
        "liveness_lost",
    }
)


# Audit item #5 / R4-NF-2026-00646.  Which terminal outcomes an UNATTENDED
# retry may re-run.
#
# ``terminal_failure_classification`` is this repository's single definition of
# what a terminal failure IS.  The table below reads the class that classifier
# ALREADY RECORDED on the card and never re-derives one, so an automatic retry
# and the finalizer can never disagree about the same outcome.  Every class it
# places has already been acted on by the mechanism that owns it:
#
#   * ``transient``  -- ``task_store.mark_transient_retry`` owns this class and
#     runs FIRST, keeping the workspace and returning the card to ``pending``
#     under a bounded budget.  A card that reached ``blocked`` still carrying
#     this class is one that mechanism REFUSED, so re-running it here would
#     spend exactly the budget it already declined.
#   * ``credential`` -- the lane needs the owner, not another attempt.
#   * ``defect``     -- this repository's own finding that the WORK is wrong.
#   * ``unknown``    -- the classifier ran and established nothing.
#
# An ABSENT class is not ``unknown``.  It means no classifier ran on this
# outcome at all, which is exactly the control-plane terminal event a
# reservation reaper mints before any provider was ever consulted.  Measured on
# this repository's canonical store: every reaper-minted terminal failure, and
# all 45 blocked ``review_protocol:*`` reviewer cards, carry no
# ``failure_class`` key at all.
_AUTOMATIC_RETRY_REFUSAL_BY_CLASS: dict[str, str] = {
    terminal_failure_classification.FAILURE_CLASS_TRANSIENT: (
        "budget_owned_by_mark_transient_retry"
    ),
    terminal_failure_classification.FAILURE_CLASS_CREDENTIAL: (
        "lane_needs_the_owner_not_another_attempt"
    ),
    terminal_failure_classification.FAILURE_CLASS_DEFECT: (
        "a_finding_about_the_work_itself"
    ),
    terminal_failure_classification.FAILURE_CLASS_UNKNOWN: (
        "classifier_established_nothing"
    ),
}


def recorded_failure_class(card: Mapping[str, Any]) -> str:
    """The class ``terminal_failure_classification`` recorded, or ``""``.

    Read from the card where ``process_launcher`` durably wrote it after
    calling that module; never recomputed here.  Two implementations of the
    same verdict would drift, and the drift would only ever show up as an
    automatic retry re-running work the finalizer had already judged.
    """

    terminal_failure = card.get("terminal_failure")
    evidence = (
        terminal_failure.get("evidence")
        if isinstance(terminal_failure, Mapping)
        else None
    )
    if not isinstance(evidence, Mapping):
        return ""
    return str(evidence.get("failure_class") or "")


def automatic_terminal_retry_refusal(card: Mapping[str, Any]) -> str:
    """Why an unattended retry must not re-run this card, else ``""``.

    A predicate rather than an inline expression because this is the rule that
    decides whether a machine may spend a provider turn with nobody watching,
    and it has to be provable without a store, a launcher or a provider.
    """

    recorded = recorded_failure_class(card)
    if not recorded:
        return ""
    named = _AUTOMATIC_RETRY_REFUSAL_BY_CLASS.get(recorded)
    if named is None:
        # A class this table does not name is a class nobody reasoned about.
        # Fail closed rather than treat an unrecognised verdict as permission.
        return f"failure_class_unplaced:{recorded[:60]}"
    return f"failure_class_{recorded}:{named}"


def _blocked_episode_launch_failed_request_id(task_id: str, *, blocked_at: str) -> str:
    """The request id this card's CURRENT blocked launch_failed episode names.

    Bound to the episode by recorded time.  ``task_store.mark_launch_failed``
    writes the card's ``blocked_at`` and its ``launch_failed`` event inside one
    transaction from one timestamp, so equality on that exact instant selects
    this episode's terminal events and can never reach an earlier episode's --
    which matters, because borrowing a historical id would let any request this
    card ever had unlock the one it is blocked on now.

    Returns ``""`` when no such event names a request.  That is the legacy
    0.12.13/0.12.14 shape this lookup exists to recognise, not an error: the
    caller fails closed on everything except that measured case.
    """

    if not blocked_at:
        return ""
    try:
        _readiness, db_path = task_store._require_ready(repo_root())
        conn = task_store._connect(db_path, readonly=True)
    except task_store.TaskStoreError:
        return ""
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? "
            "AND event='launch_failed' AND created_at=? ORDER BY event_id",
            (task_id, blocked_at),
        ).fetchall()
    finally:
        conn.close()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        named = str(payload.get("request_id") or "").strip()
        if named:
            return named
    return ""


def _automatic_retry_provenance(provenance: Mapping[str, Any] | None) -> dict[str, Any]:
    """Bounded ``actor``/``retry_of``/``failure_class`` of one unattended retry (NF-2026-01926)."""

    if not isinstance(provenance, Mapping):
        return {}
    recorded: dict[str, Any] = {"automatic": True}
    for key, cap in (("actor", 60), ("retry_of", 120), ("failure_class", 60)):
        recorded[key] = str(provenance.get(key) or "").strip()[:cap] or None
    return recorded


def automatic_retries_since(task_id: str, *, actor: str, since: str) -> int:
    """How many durable ``retry_terminal`` events ``actor`` wrote for ``task_id`` at or after ``since``.

    Read from the append-only ``task_events`` history, never process memory, so
    a reconciler restart cannot reset an unattended retry budget.  An unreadable
    store raises ``task_store.TaskStoreError``: the caller treats that as an
    exhausted budget rather than as permission.
    """

    _readiness, db_path = task_store._require_ready(repo_root())
    conn = task_store._connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? "
            "AND event='retry_terminal' AND created_at>=? ORDER BY event_id",
            (task_id, since),
        ).fetchall()
    finally:
        conn.close()
    count = 0
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and payload.get("automatic") is True and payload.get("actor") == actor:
            count += 1
    return count


def retry_terminal_task(
    task_id: str,
    request_id: str,
    terminal_substatus: str,
    reason: str = "",
    topic: str | None = None,
    *,
    automatic: bool = False,
    provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Requeue one exact operational terminal episode under the same task ID.

    This is deliberately narrower than review rejection.  It accepts only a
    blocked operational failure, requires the caller to name the exact launch
    request and terminal substatus, preserves durable review/rework context,
    and clears only current-episode claim/terminal fields.  Semantic failures
    (validation/scope/review outcomes), finished tasks and archived tasks must
    follow their existing coordinator workflows instead.

    ``topic`` is an assertion, not a filter: the caller states which topic it
    believes it is retrying and the call is refused when the live card
    disagrees.  It must therefore be read from the work -- the reservation or
    card being recovered -- never written as a literal, or the caller silently
    stops recovering every other kind of card.

    ``automatic`` marks a retry no human is watching.  Such a retry
    additionally consults the failure class ``terminal_failure_classification``
    recorded on the card (see ``automatic_terminal_retry_refusal``) and refuses
    every class some other mechanism already owns.  A manager calling this
    surface directly holds the evidence in hand and is not gated.

    ``provenance`` (NF-2026-01926) names who retried and what: ``actor``,
    ``retry_of`` (the prior request id) and the recorded ``failure_class``.
    It is honoured only together with ``automatic`` and is written into
    ``terminal_retry`` and the durable ``retry_terminal`` event, which is the
    history an unattended retry budget is counted from.
    """

    request_id = str(request_id or "").strip()
    terminal_substatus = str(terminal_substatus or "").strip()
    bounded_reason = str(reason or "").strip()[:500]
    retry_provenance = _automatic_retry_provenance(provenance) if automatic else {}
    if not request_id or len(request_id) > 120:
        return _lifecycle_error("terminal_retry_request_id_invalid")
    from . import stale_recovery

    if terminal_substatus not in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES and (
        terminal_substatus != stale_recovery.NEVER_STARTED_SUBSTATUS
    ):
        return _lifecycle_error(
            f"terminal_retry_substatus_not_operational:{terminal_substatus}"
        )
    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    live_topic = str(card.get("topic") or "")
    if not live_topic:
        return _lifecycle_error("task has no exact topic identity")
    if topic is not None and topic != live_topic:
        return _lifecycle_error(f"topic mismatch expected={live_topic} got={topic}")
    if automatic:
        refusal = automatic_terminal_retry_refusal(card)
        if refusal:
            return _lifecycle_error(f"terminal_retry_automatic_refused:{refusal}")

    prior_retry = card.get("terminal_retry")
    if (
        _lifecycle_state(card) == "pending"
        and str(card.get("worker_status") or "") == "unclaimed"
        and isinstance(prior_retry, dict)
        and str(prior_retry.get("request_id") or "") == request_id
        and str(prior_retry.get("terminal_substatus") or "") == terminal_substatus
    ):
        result = _canonical_result(
            ok=True,
            returncode=0,
            stdout=json.dumps(card, ensure_ascii=False, default=str),
            command=["retry-terminal", task_id],
        )
        result["idempotent"] = True
        result["retried_request_id"] = request_id
        result["terminal_substatus"] = terminal_substatus
        return result

    lifecycle = _lifecycle_state(card)
    worker_status = str(card.get("worker_status") or "")
    actual_substatus = str(card.get("terminal_substatus") or worker_status).strip()
    terminal_failure = card.get("terminal_failure")
    evidence = (
        terminal_failure.get("evidence")
        if isinstance(terminal_failure, dict)
        else None
    )
    # NF-2026-01777: dead_process_reconciled is operational only when its own
    # dead_process_reconciliation.evidence.reason is launch_never_started.
    never_started = stale_recovery.never_started_request_id(card)
    expected_worker_status = "blocked" if never_started else terminal_substatus
    actual_request_id = str(
        (evidence.get("request_id") if isinstance(evidence, dict) else "")
        or card.get("launch_request_id")
        or never_started
    ).strip()
    if lifecycle != "blocked":
        return _lifecycle_error(f"terminal_retry_not_blocked:current={lifecycle}")
    if terminal_substatus == stale_recovery.NEVER_STARTED_SUBSTATUS and not never_started:
        return _lifecycle_error(f"terminal_retry_substatus_not_operational:{terminal_substatus}")
    if worker_status != expected_worker_status or actual_substatus != terminal_substatus:
        return _lifecycle_error(
            "terminal_retry_substatus_mismatch:"
            f"expected={actual_substatus or worker_status}:got={terminal_substatus}"
        )
    # NF-2026-01192.  A launch rejected in preflight on 0.12.13/0.12.14 recorded
    # neither a card ``launch_request_id`` nor ``terminal_failure`` evidence, so
    # neither source above names a request and the blocked card could never be
    # retried -- ``expected=:got=<id>`` for every id a manager could supply.  The
    # remaining authority is this blocked episode's OWN ``launch_failed`` event:
    # where it names a request, that id still decides and a different supplied id
    # is still refused.  Only when nothing anywhere names one does task identity
    # plus the terminal substatus plus the card compare-and-swap below carry the
    # retry, and that weaker linkage is recorded as exactly what it is.
    request_linkage = ""
    if not actual_request_id and terminal_substatus == "launch_failed":
        actual_request_id = _blocked_episode_launch_failed_request_id(
            task_id, blocked_at=str(card.get("blocked_at") or "")
        )
        if not actual_request_id:
            request_linkage = "legacy_unlinked"
    if not request_linkage and actual_request_id != request_id:
        return _lifecycle_error(
            f"terminal_retry_request_mismatch:expected={actual_request_id}:got={request_id}"
        )

    command = [
        "retry-terminal",
        task_id,
        "--request-id",
        request_id,
        "--terminal-substatus",
        terminal_substatus,
    ]
    actor = _verified_manager_actor()
    gate = _canonical_write_gate(
        "retry-terminal",
        runner=CODEX_RUNNER,
        topic=live_topic,
        coordinator_capability=True,
        task_id=task_id,
    )
    if gate is not None:
        return gate

    # NF-2026-01662: the retry resumes from the failed attempt's retained,
    # in-scope, hash-verified changes instead of HEAD.  An attempt that left
    # none, or none that verify, keeps the card's predecessor exactly as it
    # was; the receipt names which of the two happened and why.
    carried_predecessor, predecessor_carry = task_store.terminal_retry_rework_carry(
        repo_root(), task_id, card
    )
    now = datetime.now(timezone.utc).isoformat()
    semantic_card = task_store.persistable_card_payload(card)
    prior_episode = task_store.begin_claim_episode(semantic_card)
    for key in (
        "launch_request_id",
        "terminal_failure",
        "blocked_at",
        "blocked_by",
        "completed_at",
        "claimed_at",
        "started_at",
        "dead_process_reconciliation",
    ):
        semantic_card.pop(key, None)
    if carried_predecessor is not None:
        semantic_card["rework_predecessor"] = carried_predecessor
    semantic_card.update(
        status="pending",
        worker_status="unclaimed",
        claimed_by=None,
        terminal_retry={
            "schema_id": "aiworkhub.terminal_retry.v1",
            "task_id": task_id,
            "request_id": request_id,
            "runner": str(card.get("runner") or ""),
            "claim_epoch": card.get("claim_epoch"),
            "terminal_substatus": terminal_substatus,
            "reason": bounded_reason,
            "retried_at": now,
            # Present only where it happened: a retry accepted because the
            # episode named no request at all is a weaker fact than one
            # authenticated against a named id, and the receipt has to say
            # which of the two this was (NF-2026-01192).
            **({"request_linkage": request_linkage} if request_linkage else {}),
            **predecessor_carry,
            **retry_provenance,
        },
    )
    encoded_card = json.dumps(semantic_card, ensure_ascii=False, sort_keys=True)
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        row = conn.execute(
            "SELECT status, worker_status, card_json FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if (
            row is None
            or str(row["status"] or "") != "blocked"
            or str(row["worker_status"] or "") != expected_worker_status
        ):
            conn.rollback()
            return _canonical_result(
                ok=False,
                returncode=1,
                stderr=f"terminal_retry_transition_conflict:task_id={task_id}",
                command=command,
            )
        raw_card_json = str(row["card_json"] or "{}")
        cur = conn.execute(
            "UPDATE tasks SET status='pending', worker_status='unclaimed', "
            "claimed_by=NULL, claimed_at=NULL, started_at=NULL, completed_at=NULL, "
            "card_json=?, updated_at=? "
            "WHERE task_id=? AND status='blocked' AND worker_status=? AND card_json=?",
            (
                encoded_card,
                now,
                task_id,
                expected_worker_status,
                raw_card_json,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return _canonical_result(
                ok=False,
                returncode=1,
                stderr=f"terminal_retry_transition_conflict:task_id={task_id}",
                command=command,
            )
        conn.execute(
            "INSERT INTO task_events "
            "(task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (
                task_id,
                "retry_terminal",
                actor,
                json.dumps(
                    {
                        "topic": live_topic,
                        "request_id": request_id,
                        "terminal_substatus": terminal_substatus,
                        "reason": bounded_reason,
                        "transition": "blocked->pending",
                        "prior_episode": prior_episode,
                        **predecessor_carry,
                        **retry_provenance,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    card2 = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    result = _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    result["retried_request_id"] = request_id
    result["terminal_substatus"] = terminal_substatus
    return _reconcile_retained_workspaces(result)


def _has_retained_candidate_delta(card: Mapping[str, Any]) -> bool:
    """A retained rework predecessor's changed paths, if any, are the exact
    candidate delta a reroute must never silently discard."""
    predecessor = card.get("rework_predecessor")
    if not isinstance(predecessor, dict):
        return False
    changed = predecessor.get("changed_path_hashes")
    return isinstance(changed, dict) and bool(changed)


def _latest_operational_recovery_projection(
    card: Mapping[str, Any], *, task_id: str
) -> dict[str, Any] | None:
    """Authenticate the latest operational terminal/recovery lineage.

    The live NF780 card does NOT retain ``terminal_failure`` after a second
    recover-blocked-rework: the projection is dropped while ``recovery_epoch``
    and ``recovery_predecessor`` remain.  The exact operational episode that
    advanced the claim epoch therefore has to be re-derived from canonical
    task events, bound to this exact task, the latest launch request and the
    recovery epoch.  Missing, stale, cross-task, cross-request, non-sequential
    or tampered evidence yields ``None`` and the caller fails closed.
    """
    recovery = card.get("recovery_predecessor")
    recovery_epoch = card.get("recovery_epoch")
    current_claim_epoch = card.get("claim_epoch")
    live_request_id = str(card.get("launch_request_id") or "").strip()
    inline = card.get("terminal_failure")
    # recover_blocked_rework intentionally removes launch_request_id.  The
    # retained inline terminal can identify the candidate event to check, but
    # is never authority by itself when the live reservation is absent.
    recovered_request_id = (
        str(inline.get("request_id") or "").strip()
        if isinstance(inline, dict)
        else ""
    )
    latest_request_id = live_request_id or recovered_request_id
    if (
        not isinstance(recovery, dict)
        or type(recovery_epoch) is not int
        or type(current_claim_epoch) is not int
        or recovery_epoch != current_claim_epoch
        or (live_request_id and re.fullmatch(r"[0-9a-f]{32}", live_request_id) is None)
        or re.fullmatch(r"[0-9a-f]{32}", latest_request_id) is None
        or str(recovery.get("task_id") or task_id) != task_id
    ):
        return None

    if isinstance(inline, dict):
        evidence = inline.get("evidence")
        inline_request_id = (
            str(evidence.get("request_id") or "").strip()
            if isinstance(evidence, dict)
            else ""
        )
        # A ``terminal_failure`` that declares its own top-level ``request_id``
        # must agree with its embedded ``evidence.request_id``: a mismatch is
        # tampered/self-inconsistent evidence and fails closed immediately,
        # rather than falling through to authenticate a DIFFERENT, otherwise
        # legitimate lineage from the canonical event pair below. Most real
        # terminal_failure projections never carry this top-level field at
        # all (only ``evidence.request_id``), so its absence is not itself a
        # tamper signal.
        inline_own_request_id = str(inline.get("request_id") or "").strip()
        inline_substatus = inline.get("substatus")
        if (
            str(inline.get("task_id") or task_id) == task_id
            and isinstance(inline_substatus, str)
            and inline_substatus in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
            and isinstance(evidence, dict)
            and (
                re.fullmatch(r"[0-9a-f]{32}", inline_request_id) is not None
                if live_request_id
                else re.fullmatch(r"[0-9a-f]{32}", inline_own_request_id)
                is not None
            )
            and type(inline.get("claim_epoch")) is int
            and (
                not inline_own_request_id
                or not inline_request_id
                or inline_own_request_id == inline_request_id
            )
        ):
            if live_request_id and inline_request_id == latest_request_id:
                return dict(inline)
            # A recovered card may retain an older valid terminal projection.
            # Authenticate the latest episode from the canonical event pair.
        else:
            return None

    persisted = card.get("recovery_terminal_projection")
    if isinstance(persisted, dict):
        evidence = persisted.get("evidence")
        if (
            persisted.get("schema_id")
            == "aiworkhub.recovery_terminal_projection.v1"
            and str(persisted.get("task_id") or "").strip() == task_id
            and isinstance(persisted.get("substatus"), str)
            and persisted["substatus"] in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
            and isinstance(evidence, dict)
            and str(evidence.get("request_id") or "").strip() == latest_request_id
            and type(persisted.get("claim_epoch")) is int
            and persisted.get("claim_epoch") == recovery_epoch - 1
        ):
            if live_request_id:
                return dict(persisted)
        return None

    # No projection is retained on the live card after a second
    # recover-blocked-rework, so authenticate the EXACT canonical event pair:
    # the latest operational terminal event for the latest launch request,
    # immediately followed by the blocked_rework_recovery event that names it
    # and the same recovery predecessor identity the card carries.  No field is
    # inferred: an absent, cross-task, cross-request, non-sequential or
    # tampered pair yields ``None`` and the caller fails closed.
    try:
        events = task_store.get_task_events(repo_root(), task_id, limit=200)
    except Exception:  # pragma: no cover - canonical store unavailable
        return None
    if not events:
        return None
    # get_task_events is a newest-first audit feed.  The matcher below is a
    # forward state machine (terminal episode, then its recovery), so make
    # that ordering explicit instead of relying on test fixture order.
    events = list(reversed(events))

    recovery_request_id = str(recovery.get("request_id") or "").strip()
    recovery_terminal_epoch = recovery.get("terminal_claim_epoch")
    if (
        re.fullmatch(r"[0-9a-f]{32}", recovery_request_id) is None
        or type(recovery_terminal_epoch) is not int
    ):
        return None

    pending_terminal: dict[str, Any] | None = None
    authenticated: dict[str, Any] | None = None
    for event in events:
        if not isinstance(event, dict):
            if not live_request_id:
                return None
            continue
        name = str(event.get("event") or "").strip()
        relevant = (
            name in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
            or name in {"terminal_failure", "terminal_review", "blocked_rework_recovery"}
        )
        raw_payload = event.get("payload")
        try:
            payload = (
                json.loads(raw_payload)
                if isinstance(raw_payload, str)
                else raw_payload
            )
        except json.JSONDecodeError:
            if not live_request_id and relevant:
                return None
            continue
        if not isinstance(payload, dict):
            if not live_request_id and relevant:
                return None
            continue
        if "task_id" in event and event["task_id"] != task_id:
            if not live_request_id and relevant:
                return None
            continue
        if "task_id" in payload and payload["task_id"] != task_id:
            if not live_request_id and relevant:
                return None
            continue
        if name == "terminal_failure":
            substatus = payload.get("substatus")
            if (
                not isinstance(substatus, str)
                or substatus not in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
                or type(payload.get("claim_epoch")) is not int
                or payload.get("claim_epoch") != recovery_epoch - 1
                or payload != inline
                or (
                    (not live_request_id and event.get("runner") is None)
                    or (
                        event.get("runner") is not None
                        and event.get("runner") != payload.get("runner")
                    )
                )
                or (
                    (not live_request_id and event.get("created_at") is None)
                    or (
                        event.get("created_at") is not None
                        and event.get("created_at") != payload.get("recorded_at")
                    )
                )
                or (
                    not live_request_id
                    and payload.get("runner") != card.get("runner")
                )
            ):
                if not live_request_id and (pending_terminal or authenticated):
                    return None
                pending_terminal = None
                continue
            pending_terminal = {
                "substatus": substatus,
                "request_id": str(payload.get("request_id") or "").strip(),
                "payload": payload,
            }
            continue
        if name in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES:
            # Without a live request, only the exact inline terminal_failure
            # row can begin the authenticated pair.  Older operational
            # events belong to other episodes; a newer one supersedes it.
            if not live_request_id:
                if pending_terminal or authenticated:
                    return None
                continue
            event_request_id = str(payload.get("request_id") or "").strip()
            if re.fullmatch(r"[0-9a-f]{32}", event_request_id) is None:
                if not live_request_id and (pending_terminal or authenticated):
                    return None
                pending_terminal = None
                continue
            pending_terminal = {
                "substatus": name,
                "request_id": event_request_id,
                "payload": payload,
            }
            continue
        if name == "terminal_review":
            if not live_request_id and (pending_terminal or authenticated):
                return None
            continue
        if name != "blocked_rework_recovery":
            continue
        prior_episode = payload.get("prior_episode")
        predecessor = payload.get("predecessor")
        event_epoch = payload.get("claim_epoch")
        authenticated = None
        if (
            pending_terminal is None
            or not isinstance(prior_episode, dict)
            or not isinstance(predecessor, dict)
            or type(event_epoch) is not int
            or event_epoch != recovery_epoch
            or str(prior_episode.get("terminal_substatus") or "").strip()
            != pending_terminal["substatus"]
            or pending_terminal["request_id"] != latest_request_id
            or str(predecessor.get("request_id") or "").strip()
            != recovery_request_id
            or predecessor.get("terminal_claim_epoch") != recovery_terminal_epoch
            or (
                not live_request_id
                and (
                    predecessor != recovery
                    or payload.get("transition") != "blocked->pending"
                    or payload.get("terminal_substatus")
                    != recovery.get("terminal_substatus")
                    or payload.get("claim_epoch") != current_claim_epoch
                    or payload.get("actor") != card.get("recovered_by")
                    or payload.get("recorded_at")
                    != card.get("recovered_from_blocked_at")
                    or (
                        event.get("runner") is None
                        or event.get("runner") != payload.get("actor")
                    )
                    or (
                        event.get("created_at") is None
                        or event.get("created_at") != payload.get("recorded_at")
                    )
                )
            )
        ):
            pending_terminal = None
            continue
        terminal_payload = pending_terminal["payload"]
        assert isinstance(terminal_payload, dict)
        authenticated = {
            "schema_id": "aiworkhub.recovery_terminal_projection.v1",
            "task_id": task_id,
            "request_id": latest_request_id,
            "claim_epoch": recovery_epoch - 1,
            "substatus": pending_terminal["substatus"],
            "evidence": {
                "request_id": latest_request_id,
                "reason": str(terminal_payload.get("reason") or ""),
                "recorded_at": str(terminal_payload.get("recorded_at") or ""),
                "runner": str(terminal_payload.get("runner") or ""),
                "transition": str(terminal_payload.get("transition") or ""),
                "worker_status": str(terminal_payload.get("worker_status") or ""),
            },
            "source": "canonical_task_event_pair",
        }
        pending_terminal = None
    if pending_terminal is not None:
        # A terminal episode after the latest recovery: the recovery lineage is
        # no longer the latest one on this card.
        return None
    return authenticated


def _canonical_receipt_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


def _verified_zero_delta_launch_failure_event(
    card: Mapping[str, Any], *, task_id: str, request_id: str, runner: str, reason: str
) -> dict[str, Any] | None:
    """Return the process-ledger identity of one exact zero-delta launch failure.

    The canonical process ledger, not the card, proves that ``request_id``
    ended ``launch_failed`` for this task and runner with exactly ``reason``
    and no changed paths, on the adapter and model a prior reroute selected.
    """
    from . import process_event_ledger, process_launcher

    process_log = Path(
        os.environ.get(
            process_launcher.PROCESS_LOG_ENV,
            str(repo_root() / process_launcher.PROCESS_LOG_DEFAULT_REL),
        )
    )
    try:
        event = process_event_ledger.latest_event(process_log, request_id)
    except Exception:  # noqa: BLE001 - unreadable process authority fails closed
        return None
    if not isinstance(event, dict):
        return None
    changed_paths = event.get("changed_paths")
    if (
        str(event.get("request_id") or "").strip() != request_id
        or str(event.get("task_id") or "").strip() != task_id
        or str(event.get("runner") or "").strip() != runner
        or str(event.get("state") or "").strip() != "launch_failed"
        or str(event.get("failure_kind") or "").strip() != "launch_failed"
        or str(event.get("error") or "").strip() != reason
        or changed_paths != []
    ):
        return None

    prior_reroute = card.get("identity_reroute")
    if isinstance(prior_reroute, dict) and (
        str(prior_reroute.get("to_runner") or "").strip() != runner
        or str(prior_reroute.get("to_adapter_id") or "").strip()
        != str(event.get("adapter_id") or "").strip()
        or str(prior_reroute.get("to_model") or "").strip()
        != str(event.get("model") or "").strip()
    ):
        return None

    return {
        key: event.get(key)
        for key in (
            "request_id",
            "task_id",
            "runner",
            "adapter_id",
            "model",
            "state",
            "failure_kind",
            "error",
            "exit_code",
            "changed_paths",
        )
    }


def _verified_pending_launch_failure_reroute_receipt(
    card: Mapping[str, Any], *, task_id: str
) -> dict[str, Any] | None:
    """Authenticate a zero-delta launch failure that intentionally stayed pending.

    Recoverable provider refusals use the transient retry scheduler and therefore
    do not pass through the blocked terminal-retry transition.  A manager must
    still be able to move the retained candidate off that exact failed route.
    The card projection alone is insufficient authority, so bind it to the
    canonical process-event ledger and fail closed on any identity or delta.
    """
    current_claim_epoch = card.get("claim_epoch")
    request_id = str(card.get("launch_request_id") or "").strip()
    runner = str(card.get("runner") or "").strip()
    transient_retry = card.get("transient_retry")
    if (
        type(current_claim_epoch) is not int
        or re.fullmatch(r"[0-9a-f]{32}", request_id) is None
        or not runner
        or not isinstance(transient_retry, dict)
        or transient_retry.get("schema_id") != "aiworkhub.transient_retry.v1"
        or str(transient_retry.get("request_id") or "").strip() != request_id
        or type(transient_retry.get("attempts")) is not int
        or type(transient_retry.get("budget")) is not int
        or not (1 <= transient_retry["attempts"] <= transient_retry["budget"])
        or not str(transient_retry.get("recorded_at") or "").strip()
    ):
        return None
    reason = str(transient_retry.get("reason") or "").strip()
    if not reason or len(reason.encode("utf-8")) > 500:
        return None

    event_identity = _verified_zero_delta_launch_failure_event(
        card, task_id=task_id, request_id=request_id, runner=runner, reason=reason
    )
    if event_identity is None:
        return None
    return {
        "schema_id": "aiworkhub.pending_launch_failure_reroute.v1",
        "task_id": task_id,
        "request_id": request_id,
        "runner": runner,
        "claim_epoch": current_claim_epoch,
        "transient_retry_sha256": _canonical_receipt_digest(transient_retry),
        "process_event_sha256": _canonical_receipt_digest(event_identity),
    }


# Task events that end or replace a ``claim_start -> launch_failed ->
# blocked_rework_recovery`` chain: any of them newer than the recovery, or
# interposed inside the chain, means it is not the card's latest episode.
# Bookkeeping rows (usage, callbacks, launch-guard refusals, reviewer notices)
# never move the claim, candidate or runner and are skipped.
_RECOVERED_LAUNCH_FAILURE_LINEAGE_EVENTS: frozenset[str] = (
    _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
    | frozenset(
        {
            "accept_review",
            "archive_inconsistency_repaired",
            "archived",
            "blocked_rework_clean_root_authorized",
            "blocked_rework_recovery",
            "blocked_rework_validation_replay_authorization_consumed",
            "blocked_rework_validation_replay_reauthorized",
            "claim_start",
            "dead_process_reconciled",
            "finalization_retry_started",
            "launch_attach",
            "reject_review",
            "reroute_launch_identity",
            "restored",
            "retry_terminal",
            "superseded",
            "terminal_failure",
            "terminal_review",
            "transient_retry",
        }
    )
)


def _verified_recovered_launch_failure_reroute_receipt(
    card: Mapping[str, Any], *, task_id: str
) -> dict[str, Any] | None:
    """Authenticate a zero-delta launch failure the manager recovered (NF778).

    Live NF551 shape: the manager rejected sealed candidate N, claim N+1
    failed at launch (Claude auth) before any model work, and
    ``recover_blocked_rework`` moved the card to pending at claim N+2.  That
    recovery drops ``launch_request_id`` and writes no ``transient_retry``;
    the ``launch_failed`` task event carries neither claim epoch nor
    substatus; the inline ``terminal_failure``/``terminal_retry`` describe
    older episodes; and the recovery predecessor still names candidate N.
    None of those card fields is authority.  Authority is the newest,
    task-bound canonical chain ``claim_start(N+1, R) -> launch_failed(R) ->
    blocked_rework_recovery(N+2)`` matched field for field against the card's
    recovery and retained-predecessor identity, plus the process ledger
    proving R ended ``launch_failed`` with zero changed paths on this runner.
    Any later lineage event -- including the reroute this receipt authorizes
    -- makes the chain stale, so the authorization is one-shot.
    """
    runner = str(card.get("runner") or "").strip()
    current_claim_epoch = card.get("claim_epoch")
    recovery = card.get("recovery_predecessor")
    predecessor = card.get("rework_predecessor")
    rejection = card.get("rejection_disposition")
    recovered_at = str(card.get("recovered_from_blocked_at") or "").strip()
    if (
        not runner
        or type(current_claim_epoch) is not int
        or type(card.get("recovery_epoch")) is not int
        or card.get("recovery_epoch") != current_claim_epoch
        # A live reservation is a later launch, never this recovered episode.
        or str(card.get("launch_request_id") or "").strip()
        or not isinstance(recovery, dict)
        or not isinstance(predecessor, dict)
        or not isinstance(rejection, dict)
        or not recovered_at
    ):
        return None
    manager = _verified_manager_actor()
    retained_request_id = str(predecessor.get("request_id") or "").strip()
    retained_epoch = predecessor.get("claim_epoch")
    retained_hashes = predecessor.get("changed_path_hashes")
    failed_epoch = current_claim_epoch - 1
    if (
        str(card.get("recovered_by") or "").strip() != manager
        or re.fullmatch(r"[0-9a-f]{32}", retained_request_id) is None
        or str(rejection.get("request_id") or "").strip() != retained_request_id
        or str(recovery.get("request_id") or "").strip() != retained_request_id
        or str(recovery.get("task_id") or task_id) != task_id
        or type(retained_epoch) is not int
        or type(recovery.get("terminal_claim_epoch")) is not int
        or recovery["terminal_claim_epoch"] != retained_epoch
        # Exactly: rejected candidate N, failed launch N+1, recovery N+2.
        or failed_epoch != retained_epoch + 1
        or not isinstance(retained_hashes, dict)
        or not retained_hashes
        or recovery.get("changed_path_hashes") != retained_hashes
        or not isinstance(recovery.get("terminal_substatus"), str)
        or not recovery["terminal_substatus"].strip()
    ):
        return None
    # Stale inline projections are history, never authority; one that claims
    # the failed or recovered episode contradicts the canonical chain.
    for stale in (card.get("terminal_failure"), card.get("terminal_retry")):
        if (
            isinstance(stale, dict)
            and type(stale.get("claim_epoch")) is int
            and stale["claim_epoch"] >= failed_epoch
        ):
            return None

    try:
        events = task_store.get_task_events(repo_root(), task_id, limit=200)
    except Exception:  # noqa: BLE001 - unreadable canonical history fails closed
        return None
    # get_task_events is newest-first: the recovery must be the newest lineage
    # event, then the launch failure it recovered, then the claim that
    # reserved exactly that launch request.
    expected = ("blocked_rework_recovery", "launch_failed", "claim_start")
    chain: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for event in events:
        if not isinstance(event, dict):
            return None
        name = str(event.get("event") or "").strip()
        if name not in _RECOVERED_LAUNCH_FAILURE_LINEAGE_EVENTS:
            continue
        raw_payload = event.get("payload")
        try:
            payload = (
                json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
            )
        except json.JSONDecodeError:
            return None
        if (
            name != expected[len(chain)]
            or not isinstance(payload, dict)
            or event.get("task_id", task_id) != task_id
            or payload.get("task_id", task_id) != task_id
        ):
            return None
        chain.append((event, payload))
        if len(chain) == len(expected):
            break
    if len(chain) != len(expected):
        return None
    (recovery_event, recovered), (failure_event, failed), (claim_event, claimed) = chain

    request_id = str(failed.get("request_id") or "").strip()
    reason = str(failed.get("reason") or "").strip()
    prior_episode = recovered.get("prior_episode")
    if (
        # The manager recovery exactly as recover_blocked_rework recorded it.
        recovered.get("transition") != "blocked->pending"
        or type(recovered.get("claim_epoch")) is not int
        or recovered["claim_epoch"] != current_claim_epoch
        or recovered.get("predecessor") != recovery
        or recovered.get("feedback") != card.get("recovery_feedback")
        or recovered.get("terminal_substatus") != recovery["terminal_substatus"]
        or recovered.get("validation_only_replay") is not False
        or "successful_rework_delta" in recovered
        or recovered.get("actor") != manager
        or recovered.get("recorded_at") != recovered_at
        or recovery_event.get("runner") != manager
        or recovery_event.get("created_at") != recovered_at
        or not isinstance(prior_episode, dict)
        or prior_episode.get("terminal_substatus") != "launch_failed"
        or str(prior_episode.get("launch_error") or "").strip() != reason
        # The launch failure of the latest reservation, on this runner.
        or re.fullmatch(r"[0-9a-f]{32}", request_id) is None
        or request_id == retained_request_id
        or not reason
        or len(reason.encode("utf-8")) > 500
        or failed.get("worker_status") != "launch_failed"
        or failed.get("transition") != "processing->blocked"
        or failed.get("runner") != runner
        or failure_event.get("runner") != runner
        or not str(failed.get("recorded_at") or "").strip()
        or failure_event.get("created_at") != failed.get("recorded_at")
        or (
            "claim_epoch" in failed
            and (
                type(failed["claim_epoch"]) is not int
                or failed["claim_epoch"] != failed_epoch
            )
        )
        # The claim that reserved exactly that request.
        or type(claimed.get("claim_epoch")) is not int
        or claimed["claim_epoch"] != failed_epoch
        or str(claimed.get("request_id") or "").strip() != request_id
        or claimed.get("runner") != runner
        or claim_event.get("runner") != runner
    ):
        return None

    process_identity = _verified_zero_delta_launch_failure_event(
        card, task_id=task_id, request_id=request_id, runner=runner, reason=reason
    )
    if process_identity is None:
        return None
    event_sha256 = [
        _canonical_receipt_digest(
            {
                "event": event.get("event"),
                "runner": event.get("runner"),
                "created_at": event.get("created_at"),
                "payload": payload,
            }
        )
        for event, payload in chain
    ]
    return {
        "schema_id": "aiworkhub.recovered_launch_failure_reroute.v1",
        "task_id": task_id,
        "request_id": request_id,
        "runner": runner,
        "failed_claim_epoch": failed_epoch,
        "recovery_epoch": current_claim_epoch,
        "retained_request_id": retained_request_id,
        "recovery_predecessor_sha256": _canonical_receipt_digest(recovery),
        "recovery_event_sha256": event_sha256[0],
        "launch_failed_event_sha256": event_sha256[1],
        "claim_event_sha256": event_sha256[2],
        "process_event_sha256": _canonical_receipt_digest(process_identity),
    }


# The exact object ``task_store.recover_blocked_rework`` seals, in its own
# transaction, for a recovery that kept the manager-rejected candidate.
_REJECTION_RECOVERY_REBIND_SCHEMA_ID = "aiworkhub.blocked_recovery_rejection_rebind.v1"


def _verified_rejection_recovery_rebind_receipt(
    card: Mapping[str, Any], *, task_id: str
) -> dict[str, Any] | None:
    """Authenticate the claim epoch a blocked-rework recovery produced (NF-2026-01196).

    Live NF-2026-00046 shape: the manager rejected sealed candidate N, the
    rework attempt claimed N+1 and terminalized, and ``recover_blocked_rework``
    moved the card to pending at N+2 WITHOUT replacing the sealed predecessor.
    Neither recovery rebind can explain that advance -- both require the
    recovered terminal episode to sit at the rejected candidate's own epoch,
    which the intervening attempt moved past -- and no zero-delta launch-failure
    receipt applies either, because an attempt that reached a terminal state is
    not a launch that never ran.

    Authority is the rebind the recovery transaction sealed, matched field for
    field against the card AND against the newest ``blocked_rework_recovery``
    task event that wrote it.  It proves exactly three things: (a) the manager
    rejection authorization is still current for the sealed predecessor, (b) this
    claim epoch is the one the recovery produced, from a strictly later blocked
    episode than the rejected candidate, and (c) the sealed predecessor's
    request id and changed paths are unchanged.  Any later lineage event --
    including the reroute this authorizes -- makes the recovery stale, so the
    authorization is one-shot.
    """
    rebind = card.get("blocked_recovery_rejection_rebind")
    rejection = card.get("rejection_disposition")
    predecessor = card.get("rework_predecessor")
    recovery = card.get("recovery_predecessor")
    if not all(
        isinstance(value, dict)
        for value in (rebind, rejection, predecessor, recovery)
    ):
        return None
    assert isinstance(rebind, dict)
    assert isinstance(rejection, dict)
    assert isinstance(predecessor, dict)
    assert isinstance(recovery, dict)
    manager = _verified_manager_actor()
    request_id = str(predecessor.get("request_id") or "").strip()
    pinned_at = str(predecessor.get("pinned_at") or "").strip()
    claim_epoch = predecessor.get("claim_epoch")
    hashes = predecessor.get("changed_path_hashes")
    current_claim_epoch = card.get("claim_epoch")
    recovered_at = str(card.get("recovered_from_blocked_at") or "").strip()
    blocked_epoch = rebind.get("recovered_from_claim_epoch")
    if (
        rebind.get("schema_id") != _REJECTION_RECOVERY_REBIND_SCHEMA_ID
        or str(rebind.get("task_id") or "") != task_id
        or str(rebind.get("actor") or "").strip() != manager
        or str(card.get("recovered_by") or "").strip() != manager
        # A live reservation is a later launch, never this recovered episode.
        or str(card.get("launch_request_id") or "").strip()
        or re.fullmatch(r"[0-9a-f]{32}", request_id) is None
        or not pinned_at
        or type(claim_epoch) is not int
        or claim_epoch < 1
        or not isinstance(hashes, dict)
        or not hashes
        or type(current_claim_epoch) is not int
        or card.get("recovery_epoch") != current_claim_epoch
        or not recovered_at
        # (a) the rejection authorization still current for that predecessor.
        or str(rebind.get("rejection_request_id") or "").strip() != request_id
        or str(rejection.get("request_id") or "").strip() != request_id
        or str(rebind.get("rejection_pinned_at") or "").strip() != pinned_at
        or str(rejection.get("pinned_at") or "").strip() != pinned_at
        # (b) the claim epoch this recovery produced, from a blocked episode
        # strictly later than the rejected candidate: that intervening attempt
        # is the whole reason the direct and sequential rebinds cannot apply.
        or rebind.get("recovered_claim_epoch") != current_claim_epoch
        or type(blocked_epoch) is not int
        or blocked_epoch != current_claim_epoch - 1
        or blocked_epoch <= claim_epoch
        or str(rebind.get("recorded_at") or "") != recovered_at
        # (c) the exact sealed predecessor, byte-identical on both objects.
        or str(rebind.get("predecessor_request_id") or "").strip() != request_id
        or rebind.get("predecessor_claim_epoch") != claim_epoch
        or rebind.get("changed_path_hashes") != hashes
        or str(recovery.get("task_id") or task_id) != task_id
        or str(recovery.get("request_id") or "").strip() != request_id
        or recovery.get("terminal_claim_epoch") != claim_epoch
        or recovery.get("changed_path_hashes") != hashes
    ):
        return None

    try:
        events = task_store.get_task_events(repo_root(), task_id, limit=200)
    except Exception:  # noqa: BLE001 - unreadable canonical history fails closed
        return None
    # get_task_events is newest-first: the recovery that sealed this rebind must
    # be the card's newest lineage event, so a later claim, terminal, recovery
    # or reroute spends the authorization rather than replaying it.
    recovery_event: dict[str, Any] | None = None
    recovered: dict[str, Any] | None = None
    for event in events:
        if not isinstance(event, dict):
            return None
        name = str(event.get("event") or "").strip()
        if name not in _RECOVERED_LAUNCH_FAILURE_LINEAGE_EVENTS:
            continue
        if name != "blocked_rework_recovery":
            return None
        raw_payload = event.get("payload")
        try:
            payload = (
                json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
            )
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict):
            return None
        recovery_event, recovered = event, payload
        break
    if recovery_event is None or recovered is None:
        return None
    if (
        recovery_event.get("task_id", task_id) != task_id
        or recovered.get("task_id", task_id) != task_id
        # The rebind as recover_blocked_rework published it, not as the card
        # carries it: a card-only edit cannot move this authorization.
        or recovered.get("rejection_rebind") != rebind
        or recovered.get("transition") != "blocked->pending"
        or recovered.get("claim_epoch") != current_claim_epoch
        or recovered.get("predecessor") != recovery
        or recovered.get("feedback") != card.get("recovery_feedback")
        or recovered.get("validation_only_replay") is not False
        or recovered.get("actor") != manager
        or recovered.get("recorded_at") != recovered_at
        or recovery_event.get("runner") != manager
        or recovery_event.get("created_at") != recovered_at
    ):
        return None
    return {
        "schema_id": "aiworkhub.rejection_recovery_reroute.v1",
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": claim_epoch,
        "blocked_claim_epoch": blocked_epoch,
        "recovery_epoch": current_claim_epoch,
        "rejection_rebind_sha256": _canonical_receipt_digest(rebind),
        "recovery_predecessor_sha256": _canonical_receipt_digest(recovery),
        "recovery_event_sha256": _canonical_receipt_digest(
            {
                "event": recovery_event.get("event"),
                "runner": recovery_event.get("runner"),
                "created_at": recovery_event.get("created_at"),
                "payload": recovered,
            }
        ),
    }


def _verified_manager_rejection_receipt(
    card: Mapping[str, Any], *, task_id: str, to_runner: str = ""
) -> tuple[dict[str, Any] | None, str | None]:
    """Bind an explicit manager rejection to the exact retained candidate.

    ``terminal_retry`` can outlive the operational episode that created it.
    Once a later candidate has been rejected, that stale receipt must not
    authorize a provider change by itself: all rejection and retained-delta
    identities have to agree before the manager can reroute the rework.
    """
    rejection = card.get("rejection_disposition")
    feedback = card.get("review_feedback")
    predecessor = card.get("rework_predecessor")
    if not all(isinstance(value, dict) for value in (rejection, feedback, predecessor)):
        return None, "reroute_manager_rejection_provenance_missing"
    assert isinstance(rejection, dict)
    assert isinstance(feedback, dict)
    assert isinstance(predecessor, dict)

    request_id = str(rejection.get("request_id") or "").strip()
    claim_epoch = predecessor.get("claim_epoch")
    pinned_at = str(rejection.get("pinned_at") or "").strip()
    current_claim_epoch = card.get("claim_epoch")
    recovery = card.get("recovery_predecessor")
    recovery_epoch = card.get("recovery_epoch")
    terminal_failure = _latest_operational_recovery_projection(card, task_id=task_id)
    terminal_evidence = (
        terminal_failure.get("evidence")
        if isinstance(terminal_failure, dict)
        else None
    )
    latest_request_id = str(card.get("launch_request_id") or "").strip()
    if (
        not latest_request_id
        and isinstance(terminal_failure, dict)
        and terminal_failure.get("source") == "canonical_task_event_pair"
        and isinstance(terminal_evidence, dict)
    ):
        latest_request_id = str(terminal_evidence.get("request_id") or "").strip()
    recovery_request_id = (
        str(recovery.get("request_id") or "").strip()
        if isinstance(recovery, dict)
        else ""
    )
    recovery_terminal_epoch = (
        recovery.get("terminal_claim_epoch")
        if isinstance(recovery, dict)
        else None
    )
    terminal_epoch = (
        terminal_failure.get("claim_epoch")
        if isinstance(terminal_failure, dict)
        else None
    )
    # The recovery lineage that may explain a claim epoch later than the sealed
    # rejection.  Every identity below is exact: the recovery must be the LATEST
    # one on the card, it must sit immediately after the recovered terminal
    # episode, that episode must be operational and bound to the latest launch
    # request, and the retained candidate delta must be preserved byte-identical.
    recovery_lineage_valid = (
        type(claim_epoch) is int
        and isinstance(recovery, dict)
        and type(recovery_epoch) is int
        and type(current_claim_epoch) is int
        and type(terminal_epoch) is int
        and type(recovery_terminal_epoch) is int
        and recovery_epoch == current_claim_epoch
        and recovery_epoch > claim_epoch
        and terminal_epoch == recovery_epoch - 1
        and terminal_epoch >= claim_epoch
        and str(card.get("recovered_by") or "").strip()
        == _verified_manager_actor()
        and bool(str(card.get("recovered_from_blocked_at") or "").strip())
        and isinstance(terminal_failure, dict)
        and str(terminal_failure.get("task_id") or task_id) == task_id
        and str(recovery.get("task_id") or task_id) == task_id
        and isinstance(terminal_failure.get("substatus"), str)
        and terminal_failure["substatus"]
        in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
        and isinstance(terminal_evidence, dict)
        and re.fullmatch(r"[0-9a-f]{32}", latest_request_id) is not None
        and str(terminal_evidence.get("request_id") or "").strip()
        == latest_request_id
    )
    # Direct rebind: the recovered episode IS the sealed rejected predecessor.
    direct_rebind = (
        recovery_lineage_valid
        and recovery_request_id == request_id
        and recovery_terminal_epoch == claim_epoch
        and recovery.get("changed_path_hashes")
        == predecessor.get("changed_path_hashes")
    )
    # Sequential rebind (NF780): a later operational failure of the latest launch
    # was itself recovered, advancing the claim epoch while the sealed
    # manager-rejected predecessor and its retained delta remain valid.  On the
    # live card the recovery predecessor still points at the sealed rejected
    # request at its own terminal epoch, so bind to that identity exactly.
    sequential_rebind = (
        recovery_lineage_valid
        and recovery_request_id == request_id
        and latest_request_id != request_id
        and type(recovery_terminal_epoch) is int
        and recovery_terminal_epoch == claim_epoch
        and terminal_epoch > recovery_terminal_epoch
        and str(terminal_failure.get("request_id") or latest_request_id)
        == latest_request_id
        and (
            recovery.get("changed_path_hashes") is None
            or recovery.get("changed_path_hashes")
            == predecessor.get("changed_path_hashes")
        )
    )
    recovery_rebind = direct_rebind or sequential_rebind
    terminal_retry = card.get("terminal_retry")
    terminal_retry_rebind = (
        type(claim_epoch) is int
        and type(current_claim_epoch) is int
        and current_claim_epoch > claim_epoch
        and isinstance(terminal_retry, dict)
        and terminal_retry.get("schema_id") == "aiworkhub.terminal_retry.v1"
        and str(terminal_retry.get("task_id") or "").strip() == task_id
        and str(terminal_retry.get("runner") or "").strip()
        == str(card.get("runner") or "").strip()
        and re.fullmatch(
            r"[0-9a-f]{32}", str(terminal_retry.get("request_id") or "").strip()
        )
        is not None
        and terminal_retry.get("terminal_substatus")
        in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
        and type(terminal_retry.get("claim_epoch")) is int
        and terminal_retry.get("claim_epoch") == current_claim_epoch
    )
    pending_launch_failure_rebind: dict[str, Any] | None = None
    recovered_launch_failure_rebind: dict[str, Any] | None = None
    rejection_recovery_rebind: dict[str, Any] | None = None
    if (
        type(claim_epoch) is int
        and type(current_claim_epoch) is int
        and current_claim_epoch > claim_epoch
        and not recovery_rebind
        and not terminal_retry_rebind
    ):
        pending_launch_failure_rebind = (
            _verified_pending_launch_failure_reroute_receipt(card, task_id=task_id)
        )
        if pending_launch_failure_rebind is None:
            # NF778: the same zero-delta launch failure, blocked and then
            # recovered by the manager instead of staying pending.
            recovered_launch_failure_rebind = (
                _verified_recovered_launch_failure_reroute_receipt(card, task_id=task_id)
            )
        if (
            pending_launch_failure_rebind is None
            and recovered_launch_failure_rebind is None
        ):
            # NF-2026-01196: the rework attempt itself terminalized, so the
            # recovered episode is neither the rejected candidate nor a
            # zero-delta launch failure, and the epoch advance is authenticated
            # from the recovery transaction's own sealed rebind instead.
            rejection_recovery_rebind = (
                _verified_rejection_recovery_rebind_receipt(card, task_id=task_id)
            )
    if (
        rejection.get("schema_id") != "aiworkhub.rejection_disposition.v1"
        or rejection.get("to") != "pending"  # NF-2026-02246: any category, pinned runner
        or (to_runner and str(rejection.get("runner") or to_runner).strip() != to_runner)
        or re.fullmatch(r"[0-9a-f]{32}", request_id) is None
        or not pinned_at
        or str(predecessor.get("pinned_at") or "").strip() != pinned_at
        or str(predecessor.get("task_id") or "").strip() != task_id
        or str(predecessor.get("request_id") or "").strip() != request_id
        or type(claim_epoch) is not int
        or claim_epoch < 1
        or (
            current_claim_epoch != claim_epoch
            and not recovery_rebind
            and not terminal_retry_rebind
            and pending_launch_failure_rebind is None
            and recovered_launch_failure_rebind is None
            and rejection_recovery_rebind is None
        )
    ):
        return None, "reroute_manager_rejection_identity_mismatch"

    changed_hashes = predecessor.get("changed_path_hashes")
    feedback_paths = feedback.get("predecessor_changed_paths")
    instruction = feedback.get("instruction")
    reason_identity = feedback.get("reason_identity")
    # NF-2026-00791: an empty map is admitted only once re-proven from disk below.
    if (
        feedback.get("schema_id") != "aiworkhub.rework_feedback_delta.v1"
        or str(feedback.get("predecessor_request_id") or "").strip() != request_id
        or not isinstance(changed_hashes, dict)
        or feedback_paths != sorted(str(path) for path in changed_hashes)
        or not isinstance(instruction, str)
        or len(instruction.encode("utf-8")) > _MAX_REWORK_FEEDBACK_BYTES
        or not isinstance(reason_identity, dict)
        or type(reason_identity.get("bytes")) is not int
        or reason_identity.get("bytes", -1) < 0
        or re.fullmatch(
            r"[0-9a-f]{64}", str(reason_identity.get("sha256") or "")
        )
        is None
        or type(reason_identity.get("truncated")) is not bool
    ):
        return None, "reroute_manager_rejection_feedback_invalid"

    retained, retained_error = (manager_reroute_identity.verified_zero_delta_predecessor_receipt
        if not changed_hashes else _verified_retained_predecessor_receipt)(card, task_id=task_id)
    if retained_error is not None or retained is None:
        return None, retained_error or "reroute_retained_candidate_unverified"

    receipt = {
        "schema_id": "aiworkhub.manager_rejection_reroute_authorization.v1",
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": claim_epoch,
        "authority_repo": str(repo_root().resolve(strict=False)),
        "rejection_sha256": _canonical_receipt_digest(rejection),
        "feedback_sha256": _canonical_receipt_digest(feedback),
        "allowed_writes_sha256": _canonical_receipt_digest(
            card.get("allowed_writes") or []
        ),
        "changed_path_hashes_sha256": _canonical_receipt_digest(changed_hashes),
        "retained_predecessor_sha256": retained["retained_predecessor_sha256"],
    }
    if recovery_rebind:
        receipt["recovery_rebind"] = {
            "schema_id": "aiworkhub.manager_rejection_recovery_rebind.v1",
            "recovery_epoch": recovery_epoch,
            "recovery_predecessor_sha256": _canonical_receipt_digest(recovery),
            "terminal_failure_sha256": _canonical_receipt_digest(terminal_failure),
        }
    if terminal_retry_rebind:
        receipt["terminal_retry_rebind"] = {
            "schema_id": "aiworkhub.manager_rejection_terminal_retry_rebind.v1",
            "claim_epoch": current_claim_epoch,
            "terminal_retry_sha256": _canonical_receipt_digest(terminal_retry),
        }
    if pending_launch_failure_rebind is not None:
        receipt["pending_launch_failure_rebind"] = pending_launch_failure_rebind
    if recovered_launch_failure_rebind is not None:
        receipt["recovered_launch_failure_rebind"] = recovered_launch_failure_rebind
    if rejection_recovery_rebind is not None:
        receipt["rejection_recovery_rebind"] = rejection_recovery_rebind
    return receipt, None


def _verified_validation_replay_reroute_receipt(
    card: Mapping[str, Any], *, task_id: str
) -> dict[str, Any] | None:
    """Bind an unsealed retained candidate to its canonical recovery episode.

    Recovery verifies the on-disk candidate before granting one validation-only
    replay. Reroute must recheck that grant against the append-only terminal and
    recovery events; card fields alone cannot authorize a provider change.
    """
    predecessor = card.get("rework_predecessor")
    recovery = card.get("recovery_predecessor")
    lineage = card.get("validation_only_replay_lineage")
    authorization = card.get("validation_only_replay_authorization")
    epoch = card.get("claim_epoch")
    if not all(isinstance(item, dict) for item in (
        predecessor, recovery, lineage, authorization,
    )):
        return None
    assert isinstance(predecessor, dict)
    assert isinstance(recovery, dict)
    assert isinstance(lineage, dict)
    assert isinstance(authorization, dict)
    request_id = str(predecessor.get("request_id") or "").strip()
    hashes = predecessor.get("changed_path_hashes")
    prior_epoch = predecessor.get("claim_epoch")
    actor = _verified_manager_actor()
    from .capped_continuation import consumable_predecessor_task_id

    if (
        predecessor.get("schema_id") != "aiworkhub.rework_predecessor.v1"
        or str(predecessor.get("task_id") or "")
        != consumable_predecessor_task_id(card, task_id)
        or re.fullmatch(r"[0-9a-f]{32}", request_id) is None
        or type(epoch) is not int
        or type(prior_epoch) is not int
        or epoch != prior_epoch + 1
        or type(card.get("recovery_epoch")) is not int
        or card.get("recovery_epoch") != epoch
        or str(card.get("recovered_by") or "") != actor
        or not str(card.get("recovered_from_blocked_at") or "").strip()
        or not isinstance(hashes, dict)
        or not hashes
        or predecessor.get("rework_delta") is not None
        or predecessor.get("delta_artifact") is not None
        or recovery.get("request_id") != request_id
        or type(recovery.get("terminal_claim_epoch")) is not int
        or recovery.get("terminal_claim_epoch") != prior_epoch
        or not isinstance(recovery.get("terminal_substatus"), str)
        or recovery.get("terminal_substatus")
        not in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
        or recovery.get("changed_path_hashes") != hashes
        or lineage.get("schema_id")
        != "aiworkhub.validation_only_replay_lineage.v1"
        or lineage.get("task_id") != task_id
        or lineage.get("repo") != str(repo_root().resolve())
        or lineage.get("predecessor_request_id") != request_id
        or type(lineage.get("predecessor_claim_epoch")) is not int
        or lineage.get("predecessor_claim_epoch") != epoch
        or lineage.get("changed_path_hashes") != hashes
        or authorization.get("task_id") != task_id
        or authorization.get("actor") != actor
        or authorization.get("predecessor_request_id") != request_id
        or authorization.get("changed_path_hashes") != hashes
        or type(authorization.get("next_claim_epoch")) is not int
        or authorization.get("next_claim_epoch") != epoch
        or authorization.get("one_episode_binding") is not True
    ):
        return None
    try:
        events = task_store.get_task_events(repo_root(), task_id, limit=200)
    except Exception:  # pragma: no cover - unreadable authority fails closed
        return None
    if not isinstance(events, list):
        return None
    recovery_event: dict[str, Any] | None = None
    terminal_event: dict[str, Any] | None = None
    for event in events:
        # get_task_events queries by task_id but does not project that column.
        # Synthetic or future explicit identities must still agree if present.
        if not isinstance(event, dict) or event.get("task_id", task_id) != task_id:
            continue
        name = event.get("event")
        payload = event.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                return None
        if not isinstance(payload, dict):
            continue
        if payload.get("task_id", task_id) != task_id:
            continue
        if recovery_event is None:
            if name in {"terminal_failure", "terminal_review"}:
                return None  # a later terminal episode superseded this recovery
            if name == "blocked_rework_recovery":
                if (
                    event.get("runner") != actor
                    or event.get("created_at") != payload.get("recorded_at")
                ):
                    return None
                recovery_event = payload
        elif name in {"terminal_failure", "terminal_review"}:
            if (
                event.get("runner") != card.get("runner")
                or event.get("created_at") != payload.get("recorded_at")
            ):
                return None
            terminal_event = payload if name == "terminal_failure" else None
            break
        elif name == "blocked_rework_recovery":
            return None
    if recovery_event is None or terminal_event is None:
        return None
    event_predecessor = recovery_event.get("predecessor")
    prior_episode = recovery_event.get("prior_episode")
    terminal_evidence = terminal_event.get("evidence")
    if (
        recovery_event.get("transition") != "blocked->pending"
        or recovery_event.get("terminal_substatus")
        != recovery.get("terminal_substatus")
        or type(recovery_event.get("claim_epoch")) is not int
        or recovery_event.get("claim_epoch") != epoch
        or recovery_event.get("actor") != actor
        or not str(recovery_event.get("recorded_at") or "").strip()
        or recovery_event.get("recorded_at")
        != card.get("recovered_from_blocked_at")
        or recovery_event.get("recorded_at")
        != authorization.get("authorized_at")
        or recovery_event.get("validation_only_replay") is not True
        or recovery_event.get("validation_only_replay_lineage") != lineage
        or not isinstance(event_predecessor, dict)
        or event_predecessor != recovery
        or not isinstance(prior_episode, dict)
        or prior_episode.get("terminal_substatus")
        != recovery.get("terminal_substatus")
        or terminal_event.get("substatus") != recovery.get("terminal_substatus")
        or type(terminal_event.get("claim_epoch")) is not int
        or terminal_event.get("claim_epoch") != prior_epoch
        or terminal_event.get("request_id") != request_id
        or terminal_event != card.get("terminal_failure")
        or not isinstance(terminal_evidence, dict)
        or terminal_evidence.get("request_id") not in (None, "", request_id)
        or terminal_event.get("runner") != card.get("runner")
        or terminal_event.get("runner") != recovery.get("terminal_runner")
        or terminal_event.get("recorded_at")
        != recovery.get("terminal_recorded_at")
    ):
        return None
    return {
        "schema_id": "aiworkhub.validation_replay_reroute_authorization.v1",
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": epoch,
        "recovery_event_sha256": _canonical_receipt_digest(recovery_event),
        "terminal_event_sha256": _canonical_receipt_digest(terminal_event),
        "authorization_sha256": _canonical_receipt_digest(authorization),
    }


def _verified_retained_predecessor_receipt(
    card: Mapping[str, Any], *, task_id: str,
    validation_replay_receipt: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Verify a retained candidate before changing its launch identity.

    Workspace materialization repeats these checks at launch.  Reroute must
    perform them *before* persisting a new provider identity as well, otherwise
    a malformed or tampered predecessor is made to look transferable in the
    canonical ledger even though the later launch will (correctly) reject it.
    """
    from . import worker_workspace
    from .capped_continuation import consumable_predecessor_task_id

    predecessor = card.get("rework_predecessor")
    if not isinstance(predecessor, dict):
        return None, "reroute_retained_candidate_invalid"
    request_id = str(predecessor.get("request_id") or "").strip()
    claim_epoch = predecessor.get("claim_epoch")
    workspace_payload = predecessor.get("workspace")
    hashes = predecessor.get("changed_path_hashes")
    if (
        predecessor.get("schema_id") != "aiworkhub.rework_predecessor.v1"
        or str(predecessor.get("task_id") or "")
        != consumable_predecessor_task_id(card, task_id)
        or re.fullmatch(r"[0-9a-f]{32}", request_id) is None
        or type(claim_epoch) is not int
        or claim_epoch < 1
        or not isinstance(workspace_payload, dict)
        or not isinstance(hashes, dict)
        or not hashes
        or len(hashes) > worker_workspace.MAX_REWORK_OVERLAY_FILES
    ):
        return None, "reroute_retained_candidate_identity_mismatch"
    try:
        workspace = worker_workspace.WorkerWorkspace.from_metadata(workspace_payload)
        authority_repo = repo_root().resolve(strict=False)
        if (
            workspace.repo.resolve(strict=False) != authority_repo
            or workspace.request_id != request_id
        ):
            return None, "reroute_retained_candidate_identity_mismatch"
        in_place = worker_workspace.rework_predecessor_in_shape(
            predecessor, workspace, repo=authority_repo
        )
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, worker_workspace.WorkspaceError):
        return None, "reroute_retained_candidate_workspace_invalid"

    base_oid = workspace.base_oid
    if not isinstance(base_oid, str) or not re.fullmatch(
        r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base_oid
    ):
        return None, "reroute_retained_candidate_base_oid_invalid"
    # NF-2026-01033: an add-only allowed_writes amendment (reject_review
    # --allowed-writes-amendment) appends after the predecessor's scope, so the
    # card scope is the predecessor scope plus appended entries. Accept exactly
    # that: the predecessor list must be an ordered, string-identical prefix.
    # Any removal, reorder, replacement or shorter list still refuses. The
    # retained paths are re-checked against the PREDECESSOR scope below.
    card_allowed = card.get("allowed_writes")
    if not isinstance(card_allowed, list):
        return None, "reroute_retained_candidate_scope_mismatch"
    card_scope = tuple(str(item) for item in card_allowed)
    predecessor_scope = tuple(workspace.allowed_writes)
    if (
        not predecessor_scope and card_scope
    ) or card_scope[: len(predecessor_scope)] != predecessor_scope:
        return None, "reroute_retained_candidate_scope_mismatch"
    scope_widened_by = list(card_scope[len(predecessor_scope):])
    if scope_widened_by and _validate_allowed_writes_amendment_paths(
        dict(card), scope_widened_by
    ) is not None:
        return None, "reroute_retained_candidate_scope_mismatch"
    sealed_delta = worker_workspace.has_verified_rework_delta(
        predecessor, authority_repo=authority_repo
    )
    if not sealed_delta and not validation_replay_receipt:
        return None, "reroute_retained_candidate_delta_unverified"

    normalized_hashes: dict[str, str | None] = {}
    try:
        for raw_relative, expected in hashes.items():
            if not isinstance(raw_relative, str):
                raise worker_workspace.WorkspaceError("invalid_path")
            relative = worker_workspace._relative_repo_path(raw_relative)
            if relative != raw_relative or not worker_workspace._matches(
                relative, workspace.allowed_writes
            ):
                return None, "reroute_retained_candidate_scope_mismatch"
            if expected is not None and (
                not isinstance(expected, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected)
            ):
                return None, "reroute_retained_candidate_hash_invalid"
            normalized_hashes[relative] = expected
    except (OSError, RuntimeError, ValueError, worker_workspace.WorkspaceError):
        return None, "reroute_retained_candidate_workspace_unverifiable"

    def verify_candidate(
        candidate_root: Path, observed_paths: Sequence[str],
    ) -> str | None:
        if set(observed_paths) != set(normalized_hashes):
            return "reroute_retained_candidate_changed_paths_mismatch"
        # Mirrors capture: a file that fits the remaining inline budget is an
        # inline entry, a larger one is blob-carried under its own cap; both
        # are hashed by streaming, never read whole (NF-2026-01739).
        inline_remaining = worker_workspace.MAX_REWORK_OVERLAY_CONTENT_BYTES
        carried_bytes = 0
        for relative, expected in sorted(normalized_hashes.items()):
            target = candidate_root / relative
            try:
                worker_workspace._require_beneath(candidate_root, target)
                if target.is_symlink():
                    return "reroute_retained_candidate_hash_mismatch"
                if expected is None:
                    if target.exists():
                        return "reroute_retained_candidate_hash_mismatch"
                    continue
                if not target.is_file():
                    return "reroute_retained_candidate_hash_mismatch"
                size = target.stat().st_size
                if size <= inline_remaining:
                    inline_remaining -= size
                else:
                    carried_bytes += size
                    if carried_bytes > worker_workspace.MAX_REWORK_CARRIED_BYTES:
                        return "reroute_retained_candidate_too_large"
                with target.open("rb") as handle:
                    observed, _size = worker_workspace.stream_sha256(handle)
            except (
                OSError,
                RuntimeError,
                ValueError,
                worker_workspace.WorkspaceError,
            ):
                return "reroute_retained_candidate_hash_mismatch"
            if not hmac.compare_digest(observed, expected):
                return "reroute_retained_candidate_hash_mismatch"
        return None

    if in_place and workspace.path.is_symlink():
        return None, "reroute_retained_candidate_workspace_invalid"
    # A husk holds no candidate bytes: treat it as absent so the sealed delta stands in.
    # A foreign-rooted tree is never read; its verified delta stands in (NF-2026-01765).
    husk = not in_place or worker_workspace.is_workspace_husk(workspace.path)
    if not husk and workspace.path.is_dir():
        try:
            observed_paths = worker_workspace.changed_paths(
                workspace, git_phase="reroute_retained_candidate"
            )
        except (
            OSError,
            RuntimeError,
            ValueError,
            worker_workspace.WorkspaceError,
        ):
            return None, "reroute_retained_candidate_workspace_unverifiable"
        verification_error = verify_candidate(workspace.path, observed_paths)
    elif not husk and workspace.path.exists():
        return None, "reroute_retained_candidate_workspace_invalid"
    elif sealed_delta:
        try:
            with tempfile.TemporaryDirectory(
                prefix="aiworkhub-reroute-delta-"
            ) as temporary:
                candidate_root = Path(temporary)
                observed_paths = worker_workspace.materialize_rework_delta_artifact(
                    artifact=predecessor["delta_artifact"],
                    authority_repo=authority_repo,
                    request_id=request_id,
                    task_id=task_id,
                    claim_epoch=claim_epoch,
                    worktree=candidate_root,
                    expected_path_hashes=normalized_hashes,
                    allowed_writes=workspace.allowed_writes,
                )
                verification_error = verify_candidate(
                    candidate_root, observed_paths
                )
        except (
            OSError,
            RuntimeError,
            ValueError,
            worker_workspace.WorkspaceError,
        ):
            return None, "reroute_retained_candidate_delta_unverified"
    else:
        # An unsealed recovery has no portable artifact. Never silently turn
        # a missing retained workspace into a clean-root launch.
        return None, "reroute_retained_candidate_workspace_invalid"
    if verification_error:
        return None, verification_error

    predecessor_digest = hashlib.sha256(
        json.dumps(
            predecessor,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {
        "retained_candidate_preserved": True,
        "retained_predecessor_request_id": request_id,
        "retained_predecessor_sha256": predecessor_digest,
        "retained_base_oid": base_oid,
        "retained_claim_epoch": claim_epoch,
        "retained_changed_path_count": len(normalized_hashes),
        "scope_widened_by": list(scope_widened_by),
    }, None


def _is_review_rejection_reroute(card: Mapping[str, Any]) -> bool:
    """True only for a review rejection that must keep its receipt.

    ``reject_review --to pending`` writes ``review_feedback``. A pending
    disposition, or a ``candidate_code`` rejection, is that path even when the
    feedback is missing: the receipt then fails closed. A blocked
    infrastructure rejection (``to=blocked``, ``validation_environment``) is
    not. Recovery writes ``recovery_feedback`` and never ``review_feedback``,
    so an earlier rejection's feedback outlives a later blocked rejection; once
    the manager recovered that one, it is the latest episode.
    """
    rejection = card.get("rejection_disposition")
    if (
        isinstance(rejection, dict)
        and rejection.get("schema_id") == "aiworkhub.rejection_disposition.v1"
        and rejection.get("to") == "blocked"
        and rejection.get("failure_category") != "candidate_code"
        and _manager_recovery_reroute_episode(card)
    ):
        return False
    # NF-2026-01747: an older reject-to-pending outlives the zero-change
    # operational death that followed it; that later episode decides.
    if _operational_zero_change_after_rejection(card) is not None:
        return False
    feedback = card.get("review_feedback")
    predecessor = card.get("rework_predecessor")
    if (
        isinstance(feedback, dict)
        and feedback.get("schema_id") == "aiworkhub.rework_feedback_delta.v1"
        and bool(str(feedback.get("predecessor_request_id") or "").strip())
        and isinstance(predecessor, dict)
        and _has_retained_candidate_delta(card)
    ):
        return True
    if (
        not isinstance(rejection, dict)
        or rejection.get("schema_id") != "aiworkhub.rejection_disposition.v1"
    ):
        return False
    # NF-2026-01600: a reject-to-pending pinned to an infrastructure category
    # with no retained candidate is an operational provider reroute.
    if _infrastructure_rejection_without_candidate(card):
        return False
    if rejection.get("to") == "pending":
        return True
    return rejection.get("failure_category") == "candidate_code"


def _infrastructure_rejection_without_candidate(
    card: Mapping[str, Any],
) -> bool:
    """True only for a manager reject-to-pending pinned to infrastructure.

    A zero-change candidate has no retained delta, so the review-rejection
    receipt can never be satisfied. Such a rejection reroutes in place as an
    operational provider reroute with its rejection disposition recorded as
    the audit receipt.
    """
    rejection = card.get("rejection_disposition")
    if (
        not isinstance(rejection, dict)
        or rejection.get("schema_id") != "aiworkhub.rejection_disposition.v1"
        or rejection.get("to") != "pending"
        or rejection.get("failure_category_source")
        != "manager_explicit_infrastructure"
    ):
        return False
    failure_category = rejection.get("failure_category")
    if failure_category not in (
        terminal_failure_classification.MANAGER_REJECTION_INTENT_CAUSES
    ):
        return False
    if _has_retained_candidate_delta(card):
        return False
    return True


def _operational_zero_change_after_rejection(
    card: Mapping[str, Any],
) -> dict[str, str] | None:
    """The terminal identity of a zero-change operational death that followed
    an older rejection, else ``None``.

    A reject-to-pending pins ``rejection_disposition`` to the request it
    adjudicated and survives every later claim. When the next run then died
    operationally and the manager retried that exact terminal, the latest
    episode is the operational one: it produced no candidate, so no
    review-rejection receipt can describe it. Every condition fails closed:
    a retained candidate delta, a semantic latest terminal (``validation_failed``
    or a recorded ``defect`` class), the rejection's own request, or a retry
    not provably newer than the rejection keeps the review-rejection path.
    """
    rejection = card.get("rejection_disposition")
    if (
        not isinstance(rejection, dict)
        or rejection.get("schema_id") != "aiworkhub.rejection_disposition.v1"
    ):
        return None
    if _has_retained_candidate_delta(card):
        return None
    if not _provider_runtime_or_cancellation_retry(card):
        return None
    if (
        recorded_failure_class(card)
        == terminal_failure_classification.FAILURE_CLASS_DEFECT
    ):
        return None
    for latest in (card.get("terminal_substatus"), card.get("terminal_review")):
        substatus = latest.get("substatus") if isinstance(latest, dict) else latest
        if substatus and substatus not in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES:
            return None
    retry = card["terminal_retry"]
    request_id = str(retry.get("request_id") or "").strip()
    if request_id == str(rejection.get("request_id") or "").strip():
        return None
    # The retry must belong to the card's current claim, the way
    # _manager_recovery_reroute_episode binds recovery_epoch to claim_epoch;
    # a retry left by an earlier claim cannot describe the latest episode.
    retry_epoch = retry.get("claim_epoch")
    claim_epoch = card.get("claim_epoch")
    if (
        type(retry_epoch) is not int
        or type(claim_epoch) is not int
        or retry_epoch != claim_epoch
    ):
        return None
    try:
        retried_at = datetime.fromisoformat(str(retry.get("retried_at") or ""))
        pinned_at = datetime.fromisoformat(str(rejection.get("pinned_at") or ""))
        if retried_at <= pinned_at:
            return None
    except (TypeError, ValueError):
        # Unparseable or naive/aware-mixed times cannot order the episodes.
        return None
    return {
        "request_id": request_id,
        "terminal_substatus": str(retry.get("terminal_substatus") or "").strip(),
    }


def _manager_recovery_reroute_episode(card: Mapping[str, Any]) -> bool:
    """The latest episode is a manager ``recover_blocked_rework``, not a stale one."""
    recovery = card.get("recovery_predecessor")
    feedback = card.get("recovery_feedback")
    recovered_by = str(card.get("recovered_by") or "").strip()
    recovered_at = str(card.get("recovered_from_blocked_at") or "").strip()
    recovery_epoch = card.get("recovery_epoch")
    claim_epoch = card.get("claim_epoch")
    return (
        isinstance(recovery, dict)
        and isinstance(feedback, str)
        and bool(feedback.strip())
        and recovered_by in VERIFIED_MANAGER_ACTORS
        and bool(recovered_at)
        and type(recovery_epoch) is int
        and type(claim_epoch) is int
        and recovery_epoch == claim_epoch
    )


def _provider_runtime_or_cancellation_retry(card: Mapping[str, Any]) -> bool:
    """A ``retry_terminal`` of a provider-runtime or cancellation outcome."""
    retry = card.get("terminal_retry")
    if not isinstance(retry, dict):
        return False
    request_id = str(retry.get("request_id") or "").strip()
    substatus = str(retry.get("terminal_substatus") or "").strip()
    return (
        retry.get("schema_id") == "aiworkhub.terminal_retry.v1"
        and bool(request_id)
        and len(request_id) <= 120
        and substatus in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
    )


def _quota_reroute_bound_circuits(
    repo: Path, card: Mapping[str, Any], *, now_epoch: float | None,
) -> tuple[list[dict[str, Any]], str]:
    """Circuits of the routes the launch path binds ``card`` to, or why none.

    Derivation is the launch path's own answer.  When it succeeds on a sibling
    adapter because the preferred one's circuit is open, the card is not
    stranded.  When it refuses outright, the candidates are the runner's
    canonical pinnable routes -- the set derivation walked -- and the caller
    decides whether every one of them is open.  No circuit is never "fine".
    """
    from . import process_launcher  # local import: cycle-safe (see _reconcile_retained_workspaces)
    from . import workforce_catalog  # local import: cycle-safe (it imports core)

    try:
        identity: Mapping[str, Any] | None = process_launcher.derive_launch_identity(repo, card)
    except process_launcher.LaunchRejected:
        identity = None
    if identity is not None:
        derived_from = identity.get("derived_from")
        if isinstance(derived_from, Mapping) and derived_from.get("adapter_circuit_skipped"):
            return [], "sibling_adapter_launchable"
        routes = [(str(identity.get("adapter_id") or ""), str(identity.get("model") or ""))]
    else:
        runner = str(card.get("runner") or "").strip()
        routes = []
        for adapter in process_launcher.adapter_identity_tuple(runner):
            pinned = process_launcher._CANONICAL_WORKFORCE.get((runner, adapter))
            if pinned is not None:
                routes.append((adapter, str(pinned["model"])))
    circuits = [
        workforce_catalog.route_circuit_for(repo, adapter, model)
        if now_epoch is None
        else workforce_catalog.route_circuit_for(repo, adapter, model, now_epoch=now_epoch)
        for adapter, model in routes
        if adapter and model
    ]
    return circuits, ("" if circuits else "route_unresolved")


def quota_circuit_reroute_verdict(
    repo: Path | str,
    card: Mapping[str, Any],
    *,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """May this pending card be moved off its route by an open failure circuit?

    NF-2026-01674.  One predicate, read by the dependency reconciler that
    proposes the move and re-derived by ``reroute_launch_identity`` that
    authorizes it, so the two cannot disagree.  Eligible only when every route
    the launch path would bind the card to is open with a
    ``workforce_catalog.QUOTA_REROUTE_FAILURE_KINDS`` failure and the card
    holds no automatic reroute whose episode is still open.  ``circuit``
    carries the bound route's evidence -- when the episode opened and when it
    ends -- whenever the circuit itself qualifies.
    """
    from . import workforce_catalog  # local import: cycle-safe (it imports core)

    observed_now = (
        float(now_epoch) if now_epoch is not None else datetime.now(timezone.utc).timestamp()
    )
    verdict: dict[str, Any] = {
        "schema_id": workforce_catalog.QUOTA_CIRCUIT_REROUTE_SCHEMA_ID,
        "eligible": False,
        "reason": "",
        "circuit": {},
    }
    try:
        circuits, unresolved = _quota_reroute_bound_circuits(
            Path(repo), card, now_epoch=observed_now
        )
    except Exception as exc:  # noqa: BLE001 - an unresolvable route is not a verdict
        verdict["reason"] = f"route_unresolved:{type(exc).__name__}"
        return verdict
    if not circuits:
        verdict["reason"] = unresolved
        return verdict
    states = sorted({str(circuit.get("state") or "") for circuit in circuits})
    if states != ["open"]:
        verdict["reason"] = "circuit_not_open:" + ",".join(states)
        return verdict
    kinds = sorted({str(circuit.get("failure_kind") or "") for circuit in circuits})
    if not set(kinds) <= workforce_catalog.QUOTA_REROUTE_FAILURE_KINDS:
        verdict["reason"] = "failure_kind_not_reroutable:" + ",".join(kinds)
        return verdict
    bound = circuits[0]
    opened = observed_now - float(bound.get("latest_failure_age_seconds") or 0.0)
    until = opened + float(bound.get("cooldown_seconds") or 0.0)
    # Whole seconds, rounded rather than floored: ``until`` lands on a
    # provider-named ``reset_at`` exactly despite the age arithmetic.
    verdict["circuit"] = {
        "adapter_id": str(bound.get("adapter_id") or ""),
        "model": str(bound.get("model") or ""),
        "state": "open",
        "failure_kind": str(bound.get("failure_kind") or ""),
        "consecutive_failures": bound.get("consecutive_failures"),
        "reset_at": str(bound.get("reset_at") or ""),
        "opened_at": datetime.fromtimestamp(round(opened), tz=timezone.utc).isoformat(),
        "open_until": datetime.fromtimestamp(round(until), tz=timezone.utc).isoformat(),
    }
    prior = card.get("quota_circuit_reroute")
    if prior is not None:
        # The episode an earlier automatic move ran in.  A record whose end
        # cannot be read still counts: a second move is never granted on unknown.
        prior_until = (
            workforce_catalog._process_event_epoch({"timestamp": prior.get("open_until")})
            if isinstance(prior, Mapping)
            else None
        )
        if prior_until is None or prior_until > observed_now:
            verdict["reason"] = "already_rerouted_this_episode"
            return verdict
    verdict["eligible"] = True
    verdict["reason"] = "eligible"
    return verdict


def _operational_provider_reroute_authorization(
    card: Mapping[str, Any],
    *,
    from_runner: str,
    to_runner: str,
    to_adapter_id: str,
    to_model: str,
    reason: str,
    quota_circuit: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Authorize a manager reroute that is not a review rejection.

    Consumed only by ``reroute_launch_identity``, which still requires the
    coordinator write gate. A worker cannot reroute itself through this
    receipt: the gate refuses the write, and a review rejection never reaches
    here. ``quota_circuit`` is circuit evidence that caller has already
    re-derived and verified; it is never read from the card.
    """
    if not all(
        str(value or "").strip()
        for value in (from_runner, to_runner, to_adapter_id, to_model, reason)
    ):
        return None
    if _is_review_rejection_reroute(card):
        return None
    # Validation-only replay has its own event-bound receipt. A reason must
    # not replace that check.
    if (
        card.get("validation_only_replay_lineage") is not None
        or card.get("validation_only_replay_authorization") is not None
    ):
        return None
    if quota_circuit is not None:
        # NF-2026-01674: the automatic move names the open circuit as its whole
        # authority; it never borrows a manager recovery, retry or rejection
        # receipt the card may also carry.
        return {
            "schema_id": "aiworkhub.operational_provider_reroute.v1",
            "authority": "quota_circuit",
            "reason": str(reason).strip()[:500],
            "from_runner": str(from_runner).strip(),
            "from_adapter_id": str(quota_circuit.get("adapter_id") or ""),
            "from_model": str(quota_circuit.get("model") or ""),
            "to_runner": str(to_runner).strip(),
            "to_adapter_id": str(to_adapter_id).strip(),
            "to_model": str(to_model).strip(),
            "failure_kind": str(quota_circuit.get("failure_kind") or ""),
            "reset_at": str(quota_circuit.get("reset_at") or ""),
            "circuit": dict(quota_circuit),
        }
    recovery = _manager_recovery_reroute_episode(card)
    retry = _provider_runtime_or_cancellation_retry(card)
    infrastructure_rejection = _infrastructure_rejection_without_candidate(card)
    if not recovery and not retry and not infrastructure_rejection:
        return None
    if recovery and retry:
        authority = "manager_recovery_and_operational_retry"
    elif recovery:
        authority = "manager_recovery"
    elif retry:
        authority = "provider_runtime_or_cancellation"
    else:
        authority = "manager_infrastructure_rejection"
    receipt: dict[str, Any] = {
        "schema_id": "aiworkhub.operational_provider_reroute.v1",
        "authority": authority,
        "reason": str(reason).strip()[:500],
        "from_runner": str(from_runner).strip(),
        "to_runner": str(to_runner).strip(),
        "to_adapter_id": str(to_adapter_id).strip(),
        "to_model": str(to_model).strip(),
    }
    if recovery:
        receipt["recovery_epoch"] = card.get("recovery_epoch")
        receipt["recovered_by"] = str(card.get("recovered_by") or "").strip()
    if retry:
        terminal_retry = card.get("terminal_retry")
        if isinstance(terminal_retry, dict):
            receipt["terminal_substatus"] = str(
                terminal_retry.get("terminal_substatus") or ""
            ).strip()
            receipt["retry_request_id"] = str(
                terminal_retry.get("request_id") or ""
            ).strip()
    if infrastructure_rejection:
        rejection_disposition = card.get("rejection_disposition")
        if isinstance(rejection_disposition, dict):
            receipt["rejection_request_id"] = str(
                rejection_disposition.get("request_id") or ""
            ).strip()
            receipt["failure_category"] = str(
                rejection_disposition.get("failure_category") or ""
            ).strip()
    zero_change = _operational_zero_change_after_rejection(card)
    if zero_change is not None:
        # NF-2026-01747: name the operational episode that superseded the
        # older rejection, so the audit shows why no rejection receipt applied.
        rejection_disposition = card.get("rejection_disposition")
        receipt["reroute_basis"] = "operational_zero_change"
        receipt["terminal_request_id"] = zero_change["request_id"]
        receipt["terminal_substatus"] = zero_change["terminal_substatus"]
        if isinstance(rejection_disposition, dict):
            receipt["superseded_rejection_request_id"] = str(
                rejection_disposition.get("request_id") or ""
            ).strip()
    return receipt


def reroute_launch_identity(
    task_id: str,
    *,
    from_runner: str,
    to_runner: str,
    to_adapter_id: str,
    to_model: str,
    reason: str = "",
    topic: str | None = None,
    quota_circuit: bool = False,
) -> dict[str, Any]:
    """Atomically reroute one pending/unclaimed card's invalid pinned runner
    to an enabled, available, risk-capable canonical workforce tuple.

    Permitted for an explicitly authorized pristine never-claimed pending card,
    an exact operational ``terminal_retry`` receipt, an
    authenticated manager review rejection bound to a verified sealed
    candidate, or — when the manager supplies ``from_runner``, ``to_runner``,
    ``to_adapter_id``, ``to_model`` and a reason — a pending card after a
    manager blocked-rework recovery or a provider-runtime/cancellation retry.
    A review rejection still requires that rejection receipt. A worker cannot
    reroute itself: this remains the coordinator write-gate path. Preserves
    task ID, topic, scope, template provenance, history and any hash-pinned
    retained candidate -- mutates only ``runner`` plus a bounded audited
    old/new identity receipt. Retained bytes are still reverified against
    their exact hashes and allowed-write scope by workspace materialization
    before the new provider can start. Fails closed for a claimed or
    non-pending task, an arbitrary/ambiguous target identity, a disabled,
    unavailable or risk-incapable canonical route, and a compare-and-swap
    race against a concurrent claim or mutation.

    ``quota_circuit`` is the dependency reconciler's automatic move
    (NF-2026-01674): it is authorized only by an open quota/auth failure
    circuit on the card's bound route, re-derived here, at most once per
    circuit episode, and never by any other receipt the card carries.
    """
    from . import process_launcher  # local import: cycle-safe (see _reconcile_retained_workspaces)
    from . import launch_replay_guard  # local import: cycle-safe (it imports core)

    from_runner = str(from_runner or "").strip()
    to_runner = str(to_runner or "").strip()
    to_adapter_id = str(to_adapter_id or "").strip()
    bounded_reason = str(reason or "").strip()[:500]

    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    expected_updated_at = str(card.get("updated_at") or "")
    live_topic = str(card.get("topic") or "")
    if not live_topic:
        return _lifecycle_error("task has no exact topic identity")
    if topic is not None and topic != live_topic:
        return _lifecycle_error(f"topic mismatch expected={live_topic} got={topic}")

    if (
        _lifecycle_state(card) != "pending"
        or str(card.get("worker_status") or "") != "unclaimed"
        or card.get("claimed_by")
    ):
        return _lifecycle_error("reroute_not_pending_unclaimed")

    quota_circuit_evidence: dict[str, Any] | None = None
    if quota_circuit:
        # NF-2026-01674: the reconciler asks, this re-derives.  The circuit is
        # read from the canonical evidence here, never taken from the caller,
        # and the once-per-episode bound is enforced here as well.
        from . import workforce_catalog

        verdict = quota_circuit_reroute_verdict(repo_root(), card)
        if not verdict.get("eligible"):
            return _lifecycle_error(
                f"reroute_quota_circuit_unverified:{verdict.get('reason') or 'unknown'}"
            )
        target_circuit = workforce_catalog.route_circuit_for(
            repo_root(), to_adapter_id, str(to_model or "").strip()
        )
        if target_circuit.get("state") == "open":
            return _lifecycle_error(
                "reroute_quota_circuit_target_open:"
                f"adapter={to_adapter_id}:model={to_model}:"
                f"failure_kind={target_circuit.get('failure_kind') or 'unknown'}"
            )
        quota_circuit_evidence = dict(verdict["circuit"])

    terminal_retry = card.get("terminal_retry")
    retry_request_id = (
        str(terminal_retry.get("request_id") or "").strip()
        if isinstance(terminal_retry, dict)
        else ""
    )
    retry_substatus = (
        str(terminal_retry.get("terminal_substatus") or "").strip()
        if isinstance(terminal_retry, dict)
        else ""
    )
    valid_terminal_retry = (
        isinstance(terminal_retry, dict)
        and terminal_retry.get("schema_id") == "aiworkhub.terminal_retry.v1"
        and bool(retry_request_id)
        and len(retry_request_id) <= 120
        and retry_substatus in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
    )
    predecessor = card.get("rework_predecessor")
    # A blocked infrastructure rejection is not a review rejection. Treating
    # every ``rejection_disposition`` as one demanded ``review_feedback`` that
    # recovery never writes, and stranded a cancelled or provider-failed card.
    review_rejection = _is_review_rejection_reroute(card)
    operational_authorization = (
        None
        if review_rejection
        else _operational_provider_reroute_authorization(
            card,
            from_runner=from_runner,
            to_runner=to_runner,
            to_adapter_id=to_adapter_id,
            to_model=to_model,
            reason=bounded_reason,
            quota_circuit=quota_circuit_evidence,
        )
    )
    if quota_circuit and (operational_authorization or {}).get("authority") != "quota_circuit":
        # The automatic move has no other authority to fall back on: a review
        # rejection or a validation-only replay still needs its own receipt.
        return _lifecycle_error("reroute_quota_circuit_unauthorized")
    pristine_authorization = bool(
        bounded_reason and from_runner and task_store.is_pristine_pending_card(card)
    )
    manager_rejection_receipt: dict[str, Any] = {}
    identical_outcome_receipt: dict[str, Any] = {}
    validation_replay_receipt: dict[str, Any] = {}
    if _has_retained_candidate_delta(card) and isinstance(predecessor, dict):
        # Only an unsealed, exact validation-only recovery takes this path.
        # A malformed sealed descriptor must not fall back to this authority.
        if "rework_delta" not in predecessor and "delta_artifact" not in predecessor:
            validation_replay_receipt = (
                _verified_validation_replay_reroute_receipt(card, task_id=task_id)
                or {}
            )
    if review_rejection:
        manager_rejection, manager_rejection_error = (
            _verified_manager_rejection_receipt(card, task_id=task_id, to_runner=to_runner)
        )
        if manager_rejection_error is not None or manager_rejection is None:
            return _lifecycle_error(
                manager_rejection_error
                or "reroute_manager_rejection_provenance_invalid"
            )
        manager_rejection_receipt = manager_rejection
    elif (
        not pristine_authorization
        and not valid_terminal_retry
        and not validation_replay_receipt
        and not operational_authorization
    ):
        # A semantic terminal (``validation_failed``) is not an operational
        # retry and never will be: an unattended retry must not re-run a
        # finding about the work.  But a card the launch guard has REFUSED on
        # its own runner has no legal move left here unless the manager can
        # change that runner in place.  Superseding into a new task id was the
        # only alternative, and that is what turned 462 rework families into
        # 1,967 task ids and lost their per-task retry accounting.
        #
        # The receipt is derived from the durable terminal history, not read
        # from the card, so it cannot be forged; and it stops being true the
        # moment this call changes the runner, which is the point.
        live_refusal = launch_replay_guard.identical_outcome_refusal_receipt(
            card, repo=repo_root()
        )
        if not live_refusal:
            return _lifecycle_error("reroute_requires_terminal_retry_provenance")
        identical_outcome_receipt = live_refusal

    retained_candidate_receipt: dict[str, Any] = {}
    # Recovery and cancellation retries often retain an unsealed predecessor
    # that never received task_id/claim_epoch. That missing review receipt is
    # not authority to discard the candidate, and it must not block the
    # coordinator move. Launch materialization still rechecks the bytes.
    # Review rejection and validation-only replay keep the sealed check.
    if _has_retained_candidate_delta(card) and not (
        operational_authorization and not validation_replay_receipt
    ):
        retained_candidate_receipt, retained_error = (
            _verified_retained_predecessor_receipt(
                card, task_id=task_id,
                validation_replay_receipt=validation_replay_receipt,
            )
        )
        if retained_error is not None or retained_candidate_receipt is None:
            return _lifecycle_error(
                retained_error or "reroute_retained_candidate_unverified"
            )

    card_runner = str(card.get("runner") or "")
    if card_runner != from_runner:
        return _lifecycle_error(
            f"reroute_from_identity_mismatch:expected={card_runner}:got={from_runner}"
        )

    static_route = process_launcher._CANONICAL_WORKFORCE.get(
        (to_runner, to_adapter_id)
    )
    if static_route is None:
        from . import workforce_catalog

        try:
            catalog = workforce_catalog.build_catalog(repo_root())
        except Exception as exc:  # noqa: BLE001 - unreadable authority fails closed
            return _lifecycle_error(
                "reroute_target_rejected:workforce_catalog_unreadable:"
                f"{type(exc).__name__}"
            )
        route_matches, to_runner = workforce_catalog.match_reroute_routes(
            catalog.get("workers") or [],
            to_runner,
            to_adapter_id,
            process_launcher.adapter_identity_tuple(to_runner),
        )
        if len(route_matches) != 1:
            reason = "workforce_route_absent" if not route_matches else "workforce_route_ambiguous"
            return _lifecycle_error(
                f"reroute_target_rejected:{reason}:"
                f"runner={to_runner}:adapter={to_adapter_id}"
            )
        catalog_route = route_matches[0]
        to_adapter_id = str(catalog_route.get("effective_adapter_id") or "")
        expected_model = str(catalog_route.get("model") or "").strip()
        if not expected_model or to_model != expected_model:
            return _lifecycle_error(
                "reroute_target_rejected:workforce_model_mismatch:"
                f"runner={to_runner}:adapter={to_adapter_id}:"
                f"expected={expected_model}:got={to_model}"
            )
        if not catalog_route.get("enabled"):
            return _lifecycle_error(
                "reroute_target_rejected:workforce_route_disabled:"
                f"runner={to_runner}:model={to_model}"
            )
        if not catalog_route.get("launch_eligible") or not catalog_route.get("available"):
            return _lifecycle_error(
                "reroute_target_rejected:workforce_route_unavailable:"
                f"runner={to_runner}:model={to_model}"
            )
        risk_order = {"low": 0, "medium": 1, "high": 2, "critical": 3}
        task_risk = str(card.get("risk_tier") or "").strip().lower()
        max_risk = str(catalog_route.get("max_risk") or "").strip().lower()
        if (
            task_risk not in risk_order
            or max_risk not in risk_order
            or risk_order[task_risk] > risk_order[max_risk]
        ):
            return _lifecycle_error(
                "reroute_target_rejected:workforce_route_risk_incapable:"
                f"runner={to_runner}:model={to_model}:risk_tier={task_risk}"
            )
        canonical_model = to_model
    else:
        try:
            canonical_model = process_launcher.validate_workforce_identity(
                to_runner, to_adapter_id, to_model, risk_tier=card.get("risk_tier")
            )
        except process_launcher.LaunchRejected as exc:
            return _lifecycle_error(f"reroute_target_rejected:{exc}")

    if pristine_authorization:
        from . import workforce_catalog
        from .reroute_route_match import match_reroute_route

        try:
            catalog = workforce_catalog.build_catalog(repo_root())
        except Exception as exc:  # noqa: BLE001 - unreadable authority fails closed
            return _lifecycle_error(
                f"reroute_target_rejected:workforce_catalog_unreadable:{type(exc).__name__}"
            )
        route, match_error = match_reroute_route(  # NF-2026-02303
            catalog.get("workers", []), to_runner=to_runner, to_adapter_id=to_adapter_id,
            canonical_model=canonical_model,
            normalize_model=process_launcher._normalize_workforce_model,
        )
        if route is None:
            return _lifecycle_error(match_error)
        # The card stores the launchable identity, never the worker_id alias.
        to_runner = str(route.get("execution_runner") or to_runner)
        if not all(route.get(key) for key in ("enabled", "available", "launch_eligible")):
            return _lifecycle_error("reroute_target_rejected:workforce_route_unavailable")

    if to_runner == card_runner:
        return _lifecycle_error("reroute_target_identical_to_source")

    command = ["reroute-launch-identity", task_id, "--to-runner", to_runner]
    gate = _canonical_write_gate(
        "retry-terminal",
        runner=CODEX_RUNNER,
        topic=live_topic,
        coordinator_capability=True,
        task_id=task_id,
    )
    if gate is not None:
        return gate

    now = datetime.now(timezone.utc).isoformat()
    semantic_card = task_store.persistable_card_payload(card)
    semantic_card["runner"] = to_runner
    semantic_card["identity_reroute"] = {
        "schema_id": "aiworkhub.identity_reroute.v1",
        "from_runner": card_runner,
        "to_runner": to_runner,
        "to_adapter_id": to_adapter_id,
        "to_model": canonical_model,
        "reason": bounded_reason,
        "rerouted_at": now,
        **retained_candidate_receipt,
    }
    if pristine_authorization:
        semantic_card["identity_reroute"]["pristine_pending_authorization"] = {
            "schema_id": "aiworkhub.pristine_pending_reroute.v1",
            "task_id": task_id,
            "actor": _verified_manager_actor(),
            "from_runner": card_runner,
            "expected_updated_at": expected_updated_at,
        }
    if identical_outcome_receipt:
        # What authorized this reroute, recorded where the next reader of the
        # card can see it: the task id, the retained candidate and the retry
        # accounting all stay, and the reason they were allowed to stay is on
        # the card rather than in a manager's head.
        semantic_card["identity_reroute"]["identical_outcome_refusal"] = (
            identical_outcome_receipt
        )
    if manager_rejection_receipt:
        semantic_card["identity_reroute"]["manager_rejection_authorization"] = (
            manager_rejection_receipt
        )
    if operational_authorization:
        semantic_card["identity_reroute"]["operational_provider_authorization"] = (
            operational_authorization
        )
    if quota_circuit_evidence is not None:
        # Kept beside, not inside, ``identity_reroute``: a later manual reroute
        # replaces that receipt, and this record must still bound the episode.
        semantic_card["quota_circuit_reroute"] = {
            "schema_id": workforce_catalog.QUOTA_CIRCUIT_REROUTE_SCHEMA_ID,
            "from_runner": card_runner,
            "from_adapter_id": quota_circuit_evidence["adapter_id"],
            "from_model": quota_circuit_evidence["model"],
            "to_runner": to_runner,
            "to_adapter_id": to_adapter_id,
            "to_model": canonical_model,
            "failure_kind": quota_circuit_evidence["failure_kind"],
            "reset_at": quota_circuit_evidence["reset_at"],
            "opened_at": quota_circuit_evidence["opened_at"],
            "open_until": quota_circuit_evidence["open_until"],
            "rerouted_at": now,
        }
    if validation_replay_receipt:
        semantic_card["identity_reroute"]["validation_replay_authorization"] = (
            validation_replay_receipt
        )
    encoded_card = json.dumps(semantic_card, ensure_ascii=False, sort_keys=True)
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if (
            row is None
            or str(row["status"] or "") != "pending"
            or str(row["worker_status"] or "") != "unclaimed"
            or str(row["runner"] or "") != card_runner
            or str(row["updated_at"] or "") != expected_updated_at
            or task_store._decode_task_card(row) != card
            or (pristine_authorization and not task_store.is_pristine_pending_card(
                {**json.loads(row["card_json"]), **dict(row)}
            ))
        ):
            conn.rollback()
            return _canonical_result(
                ok=False,
                returncode=1,
                stderr=f"reroute_transition_conflict:task_id={task_id}",
                command=command,
            )
        cur = conn.execute(
            "UPDATE tasks SET runner=?, card_json=?, updated_at=? "
            "WHERE task_id=? AND status='pending' AND worker_status='unclaimed' "
            "AND runner=? AND updated_at=? AND card_json=?",
            (to_runner, encoded_card, now, task_id, card_runner, expected_updated_at, row["card_json"]),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return _canonical_result(
                ok=False,
                returncode=1,
                stderr=f"reroute_transition_conflict:task_id={task_id}",
                command=command,
            )
        conn.execute(
            "INSERT INTO task_events "
            "(task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (
                task_id,
                "reroute_launch_identity",
                _verified_manager_actor(),
                json.dumps(
                    {
                        "topic": live_topic,
                        "from_runner": card_runner,
                        "to_runner": to_runner,
                        "to_adapter_id": to_adapter_id,
                        "to_model": canonical_model,
                        "reason": bounded_reason,
                        "identical_outcome_refusal": identical_outcome_receipt,
                        "manager_rejection_authorization": manager_rejection_receipt,
                        "operational_provider_authorization": operational_authorization or {},
                        "pristine_pending_authorization": semantic_card["identity_reroute"].get(
                            "pristine_pending_authorization", {}
                        ),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    card2 = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    result = _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    result["from_runner"] = card_runner
    result["to_runner"] = to_runner
    result["to_model"] = canonical_model
    if identical_outcome_receipt:
        result["identical_outcome_refusal"] = dict(identical_outcome_receipt)
    if manager_rejection_receipt:
        result["manager_rejection_authorization"] = dict(
            manager_rejection_receipt
        )
    if operational_authorization:
        result["operational_provider_authorization"] = dict(
            operational_authorization
        )
    return _reconcile_retained_workspaces(result)


def authorize_identical_outcome_relaunch(
    task_id: str,
    request_id: str,
    error_hash: str,
    reason: str = "",
    topic: str | None = None,
) -> dict[str, Any]:
    """Record the manager's explicit permission to relaunch a refused card.

    The launch guard refuses a relaunch whose recorded outcomes have already
    repeated on the same launch identity (see
    ``launch_replay_guard.identical_outcome_refusal``).  Two moves stay legal
    for such a card and the refusal names both: ``reroute_launch_identity``
    moves it to another provider in place, and this call says "run it again on
    the same one anyway, on my evidence".

    It is deliberately narrow.  The override names the exact predecessor
    request and the exact error identity it excuses, so it expires the moment
    the card produces a different outcome, and it authorizes nothing else: it
    accepts no work, changes no contract, and touches nothing acceptance
    measures.  It is refused unless that refusal is currently live, so it
    cannot be pre-armed against a future repeat.
    """

    from . import launch_replay_guard  # local import: cycle-safe (it imports core)

    request_id = str(request_id or "").strip()
    error_hash = str(error_hash or "").strip().lower()
    bounded_reason = str(reason or "").strip()[:500]
    if not request_id or len(request_id) > 120:
        return _lifecycle_error("identical_outcome_override_request_id_invalid")
    if not re.fullmatch(r"[a-f0-9]{4,64}", error_hash):
        return _lifecycle_error("identical_outcome_override_error_hash_invalid")
    if not bounded_reason:
        return _lifecycle_error("identical_outcome_override_requires_reason")

    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    expected_updated_at = str(card.get("updated_at") or "")
    live_topic = str(card.get("topic") or "")
    if not live_topic:
        return _lifecycle_error("task has no exact topic identity")
    if topic is not None and topic != live_topic:
        return _lifecycle_error(f"topic mismatch expected={live_topic} got={topic}")
    if (
        _lifecycle_state(card) != "pending"
        or str(card.get("worker_status") or "") != "unclaimed"
        or card.get("claimed_by")
    ):
        return _lifecycle_error("identical_outcome_override_not_pending_unclaimed")

    receipt = launch_replay_guard.identical_outcome_refusal_receipt(
        card, repo=repo_root()
    )
    if not receipt:
        return _lifecycle_error("identical_outcome_override_no_live_refusal")
    if str(receipt.get("request_id") or "") != request_id:
        return _lifecycle_error(
            "identical_outcome_override_request_mismatch:"
            f"expected={receipt.get('request_id')}:got={request_id}"
        )
    if str(receipt.get("error_hash") or "") != error_hash:
        return _lifecycle_error(
            "identical_outcome_override_error_hash_mismatch:"
            f"expected={receipt.get('error_hash')}:got={error_hash}"
        )

    command = ["authorize-identical-outcome-relaunch", task_id, "--request-id", request_id]
    actor = _verified_manager_actor()
    gate = _canonical_write_gate(
        "retry-terminal",
        runner=CODEX_RUNNER,
        topic=live_topic,
        coordinator_capability=True,
        task_id=task_id,
    )
    if gate is not None:
        return gate

    now = datetime.now(timezone.utc).isoformat()
    override = {
        "schema_id": launch_replay_guard.IDENTICAL_OUTCOME_OVERRIDE_SCHEMA_ID,
        "request_id": request_id,
        "error_hash": error_hash,
        "repeats": receipt.get("repeats"),
        "terminal_substatus": receipt.get("terminal_substatus"),
        "runner": receipt.get("runner"),
        "adapter_id": receipt.get("adapter_id"),
        "reason": bounded_reason,
        "actor": actor,
        "authorized_at": now,
    }
    semantic_card = task_store.persistable_card_payload(card)
    semantic_card["identical_outcome_override"] = override
    encoded_card = json.dumps(semantic_card, ensure_ascii=False, sort_keys=True)
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        cur = conn.execute(
            "UPDATE tasks SET card_json=?, updated_at=? WHERE task_id=? "
            "AND status='pending' AND worker_status='unclaimed' AND updated_at=?",
            (encoded_card, now, task_id, expected_updated_at),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return _canonical_result(
                ok=False,
                returncode=1,
                stderr=f"identical_outcome_override_conflict:task_id={task_id}",
                command=command,
            )
        conn.execute(
            "INSERT INTO task_events "
            "(task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (
                task_id,
                "identical_outcome_override",
                actor,
                json.dumps(
                    {"topic": live_topic, "override": override, "refusal": receipt},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    card2 = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    result = _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    result["identical_outcome_override"] = dict(override)
    return result


def archive_task(task_id: str, reason: str = "", topic: str | None = None) -> dict[str, Any]:
    """Coordinator-only: archive a stale task (Issue 3).

    Atomically sets ``archived_at`` + mirrors it into ``card_json`` and writes
    an ``archived`` ``task_events`` row through ``task_store.archive_task`` --
    no direct SQLite patching. Runs the FULL coordinator-capability write gate
    (unlike the bare ``writes_allowed()`` manager tool). A ``processing`` card
    is refused here (use ``supersede_task`` for an active/orphaned card)."""
    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    live_topic = str(card.get("topic") or "")
    if topic is not None and topic != live_topic:
        return _lifecycle_error(f"topic mismatch expected={live_topic} got={topic}")
    actor = _verified_manager_actor()
    command = ["archive", task_id, "--runner", actor, "--reason", reason]
    gate = _canonical_write_gate(
        "archive", runner=CODEX_RUNNER, topic=live_topic, coordinator_capability=True
    )
    if gate is not None:
        return gate
    # An open NeedFix that still holds this card would be orphaned (pointing at
    # a hidden card, never relaunched). Release = close/transition the NF first.
    from . import needfix_store  # local import: cycle-safe

    held_by = needfix_store.open_needfix_ids_by_task(repo_root(), [task_id]).get(task_id)
    if held_by:
        return _canonical_result(
            ok=False,
            returncode=1,
            stderr=f"archive_failed:needfix_held_open:{held_by}",
            command=command,
        )
    ok, state = task_store.archive_task(
        repo_root(), task_id, actor=actor, reason=str(reason)[:200], operation="archived"
    )
    if not ok:
        return _canonical_result(ok=False, returncode=1, stderr=f"archive_failed:{state}", command=command)
    card2 = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    return _reconcile_retained_workspaces(
        _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    )


def reconcile_dead_processing_task(
    task_id: str, request_id: str, claim_epoch: int,
) -> dict[str, Any]:
    """Manager-only repair for one authenticated dead blocked worker episode."""
    command = ["reconcile-dead-processing", task_id, request_id, str(claim_epoch)]
    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    live_topic = str(card.get("topic") or "")
    gate = _canonical_write_gate(
        "recover-stale", runner=CODEX_RUNNER, topic=live_topic,
        coordinator_capability=True, task_id=task_id,
    )
    if gate is not None:
        return gate
    if type(claim_epoch) is not int or claim_epoch < 1 or not str(request_id).strip():
        return _canonical_result(ok=False, returncode=2, stderr="reconcile_identity_invalid", command=command)
    from . import process_launcher, stale_recovery

    status = process_launcher.ProcessManager(
        repo=repo_root(), isolation_enabled=False
    ).status(request_id)
    liveness = status.get("liveness")
    if isinstance(liveness, dict) and liveness.get("liveness_state") == process_launcher.FINALIZING_LIVENESS_STATE:
        return _canonical_result(ok=False, returncode=1, stderr="reconcile_failed:process_finalizing", command=command)
    ok, state = stale_recovery.reconcile_dead_processing_claim(
        root=str(repo_root()), task_id=task_id, request_id=request_id,
        claim_epoch=claim_epoch, process_status=status,
        actor=_verified_manager_actor(), claimed_at=str(card.get("claimed_at") or ""),
    )
    if not ok:
        return _canonical_result(ok=False, returncode=1, stderr=f"reconcile_failed:{state}", command=command)
    card2 = task_store.get_task(repo_root(), task_id)
    result = _canonical_result(
        ok=True, returncode=0,
        stdout=json.dumps(card2, ensure_ascii=False, default=str) if card2 else "",
        command=command,
    )
    result["reconciliation"] = state
    return result


def supersede_task(
    task_id: str, reason: str = "", by: str = "", topic: str | None = None
) -> dict[str, Any]:
    """Coordinator-only: supersede a stale/active task with a replacement (Issue 3).

    Archives the card as ``superseded`` (allowed even from ``processing``, for a
    stale/orphaned card) and records the optional replacement ``--by`` task id
    in the audit reason. Same atomic archive backend + coordinator-capability
    gate as ``archive_task``; no direct SQLite patching."""
    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    live_topic = str(card.get("topic") or "")
    if topic is not None and topic != live_topic:
        return _lifecycle_error(f"topic mismatch expected={live_topic} got={topic}")
    by = str(by or "").strip()
    actor = _verified_manager_actor()
    command = ["supersede", task_id, "--runner", actor, "--reason", reason]
    if by:
        command += ["--by", by]
    try:
        cards = {str(item["task_id"]): item for item in _full_cards_for_plan()}
    except task_store.TaskStoreError as exc:
        return _lifecycle_error(str(exc), 1)
    blocker = task_plan.supersede_blocker(cards, task_id, card, by)
    if blocker:
        return _lifecycle_error(blocker, 2)
    gate = _canonical_write_gate(
        "archive", runner=CODEX_RUNNER, topic=live_topic, coordinator_capability=True
    )
    if gate is not None:
        return gate
    full_reason = (f"superseded_by:{by}; {reason}" if by else str(reason))[:200]
    ok, state = task_store.archive_task(
        repo_root(), task_id, actor=actor, reason=full_reason,
        allow_processing=True, operation="superseded", superseded_by=by,
    )
    if not ok:
        return _canonical_result(ok=False, returncode=1, stderr=f"supersede_failed:{state}", command=command)
    card2 = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    result = _reconcile_retained_workspaces(
        _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    )
    result["needfix_rebind"] = _rebind_superseded_needfix(
        task_id, by, actor=actor, reason=full_reason
    )
    return result


def continue_capped_task(task_id: str, reason: str = "", by: str = "") -> dict[str, Any]:
    """Supersede a reject-depth-capped card with a successor inheriting its sealed delta."""
    from . import capped_continuation

    return capped_continuation.continue_capped(task_id, reason=reason, by=by)


def _rebind_superseded_needfix(
    task_id: str, by: str, *, actor: str, reason: str
) -> dict[str, Any]:
    """Move the NeedFix linked to a superseded card onto its declared successor.

    Runs only after the supersede archive committed. The successor is the
    authenticated ``by`` and the join is the exact ``converted_task_id``; a
    failure is reported in the outcome and never undoes the supersede
    (NF-2026-00871).
    """
    if not by:
        return {"ok": True, "state": "skipped", "reason": "no_successor_declared"}
    try:
        return _needfix_store_module().rebind_superseded_task_link(
            repo_root(),
            task_id,
            by,
            actor=actor,
            reason=reason,
            get_task_fn=_canonical_task,
            canonical_status_fn=task_store.canonical_status,
        )
    # A post-commit rebind must never fail the committed supersede.
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "state": "error",
            "from_task_id": task_id,
            "to_task_id": by,
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }


def release_launch(
    task_id: str,
    claimed_by: str,
    reason: str,
    topic: str | None = None,
) -> dict[str, Any]:
    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    live_topic = card.get("topic")
    if not live_topic:
        return _lifecycle_error("task has no exact topic identity")
    if topic is not None and topic != live_topic:
        return _lifecycle_error(f"topic mismatch expected={live_topic} got={topic}")
    actor = _verified_manager_actor()
    command = [
        "release-launch", task_id, "--runner", actor, "--topic", str(live_topic),
        "--claimed-by", claimed_by, "--reason", reason,
    ]
    blocked = _canonical_write_gate(
        "release-launch", runner=CODEX_RUNNER, topic=str(live_topic), coordinator_capability=True
    )
    if blocked is not None:
        return blocked
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        callback_store.init_db(conn)
        persisted_card = task_store.persistable_card_payload(card)
        persisted_card.update(
            {
                "terminal_outcome": reason,
                "terminal_review_reason": reason,
                "terminal_worker": claimed_by,
            }
        )
        cur = conn.execute(
            "UPDATE tasks SET worker_status='review', status='review', card_json=?, updated_at=? "
            "WHERE task_id=? AND claimed_by=? AND worker_status IN ('claimed','in_progress')",
            (json.dumps(persisted_card, ensure_ascii=False, sort_keys=True), now, task_id, claimed_by),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return _canonical_result(
                ok=False,
                returncode=1,
                stderr=f"release_claimed_by_mismatch:task_id={task_id}",
                command=command,
            )
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (
                task_id,
                "terminal_review",
                actor,
                json.dumps(
                    {
                        "topic": live_topic,
                        "claimed_by": claimed_by,
                        "terminal_outcome": reason,
                    },
                    ensure_ascii=False,
                ),
                now,
            ),
        )
        # Immutable task origin -- see the matching comment in the review
        # transition above. The releasing manager's own session must never
        # overwrite the task's persisted callback owner.
        origin_thread_id = callback_store.read_origin_thread(conn, task_id)
        if not origin_thread_id:
            origin_thread_id = str(card.get("origin_thread_id") or "").strip()
        callback_provider = _current_chat_provider(card)
        callback_enqueued = callback_store.enqueue_callback(
            conn,
            task_id,
            origin_thread_id or "",
            "review_ready",
            provider=callback_provider,
        )
        conn.commit()
    finally:
        conn.close()
    card2 = task_store.get_task(repo_root(), task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    result = _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    result["callback_enqueued"] = callback_enqueued
    result["terminal_outcome"] = reason
    return result


def _active_cards_for_collision_guard() -> list[dict[str, Any]]:
    """Non-terminal cards that can still own or acquire write authority.

    Blocked cards have no live worker and no promotable candidate workspace,
    so retaining their historical ``allowed_writes`` as an active lock makes a
    dependency repair impossible.  Pending, processing, and review cards stay
    conservative here; only an explicit supersede/requeue/review transition
    releases those scopes.

    Cards are returned with ``card_json``
    merged in, sourced purely from a SQL scan of the canonical ``tasks``
    table -- no taskctl/taskdb subprocess."""
    conn = _canonical_connect(readonly=True)
    try:
        rows = conn.execute(
            "SELECT task_id, runner, topic, status, worker_status, card_json, archived_at FROM tasks"
        ).fetchall()
    finally:
        conn.close()
    active: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        bucket = task_store.canonical_status(item)
        if bucket not in {"pending", "processing", "review"}:
            continue
        try:
            card_json = json.loads(item.get("card_json") or "{}")
        except json.JSONDecodeError:
            card_json = {}
        card = {**card_json, **{k: v for k, v in item.items() if k != "card_json"}}
        card["status"] = bucket
        active.append(card)
    return active


def _normalize_allowed_write_path(path: str) -> str:
    return str(path or "").replace("\\", "/").lstrip("./")


def _card_dependencies_have_accepted_outcomes(
    card: dict[str, Any],
    by_id: dict[str, dict[str, Any]],
    *,
    root: Path | None = None,
) -> bool:
    """Return whether every dependency has a canonical accepted-outcome receipt.

    A bare lifecycle projection such as ``finished`` / ``done`` is not
    acceptance authority. Pending cards blocked by an unauthenticated
    predecessor do not own write scope yet and therefore must not create
    global collision noise. The launch preflight reuses this one predicate
    per dependency (``launch_dependency_gate``).

    ``root`` (NF-2026-02550) binds the repository whose store and receipts are
    judged; a hosted launch passes its own repo so nothing reads another one.
    Omitted, it is ``repo_root()`` exactly as before.
    """
    dependencies = card.get("depends_on") or []
    if not isinstance(dependencies, list):
        return False
    bound_root = repo_root() if root is None else root
    from . import task_engine

    for raw_dependency in dependencies:
        dependency_id = str(raw_dependency or "").strip()
        if not dependency_id:
            return False
        dependency = by_id.get(dependency_id)
        if dependency is None:
            try:
                dependency = task_store.get_task(bound_root, dependency_id)
            except task_store.TaskStoreError:
                return False
        # NF-2026-02569: one readiness predicate, judged on the dependency's own
        # sealed evidence (a later accept may rewrite its promoted bytes).
        if task_engine.dependency_acceptance_refusal(bound_root, dependency_id, dependency):
            return False
    return True


def _scan_aiworkhub_collisions(cards: list[dict[str, Any]]) -> dict[str, Any]:
    by_id = {str(card.get("task_id") or ""): card for card in cards}
    eligible = [
        card
        for card in cards
        if (
            task_store.canonical_status(card) in {"processing", "review"}
            or (
                task_store.canonical_status(card) == "pending"
                and _card_dependencies_have_accepted_outcomes(card, by_id)
            )
        )
    ]

    entries: list[tuple[str, str]] = []
    for card in eligible:
        task_id = str(card.get("task_id") or "?")
        for raw_path in card.get("allowed_writes") or []:
            normalized = _normalize_allowed_write_path(str(raw_path))
            if normalized:
                entries.append((normalized, task_id))

    collisions: dict[str, set[str]] = defaultdict(set)
    for idx, (path_a, task_a) in enumerate(entries):
        for path_b, task_b in entries[idx + 1 :]:
            if task_a == task_b:
                continue
            if _paths_overlap(path_a, path_b, glob_aware=False):
                key = path_a if path_a == path_b else f"{path_a} <-> {path_b}"
                collisions[key].update((task_a, task_b))

    file_collisions = [
        {"file": path, "conflicting_tasks": sorted(tasks)}
        for path, tasks in sorted(collisions.items())
    ]
    root = repo_root()
    storage = task_store.storage_readiness(root)
    return {
        "schema_id": "aiworkhub.task_collision_report.v1",
        "source": "canonical_task_store",
        "repo": str(root),
        "cards_source": storage.canonical_db,
        "collision_free": not file_collisions,
        "active_cards": len(eligible),
        "collision_count": len(file_collisions),
        "file_collisions": file_collisions,
        "coordination_commands": [],
    }


def collision_guard(print_json: bool = True) -> dict[str, Any]:
    command = ["collision-guard"]
    if print_json:
        command.append("--print")
    try:
        cards = _active_cards_for_collision_guard()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    if not cards:
        return _canonical_result(ok=True, returncode=0, stdout="No cards to scan.", command=command)

    result = _scan_aiworkhub_collisions(cards)
    lines: list[str] = []
    if result["collision_free"]:
        lines.append(
            f"collision_free=true — no overlapping allowed_writes ({result['active_cards']} active cards); worktree overlap is advisory"
        )
    else:
        lines.append(
            f"COLLISION: {result['collision_count']} file collision(s) among {result['active_cards']} active cards"
        )
        for fc in result.get("file_collisions", []) or []:
            lines.append(f"   {fc['file']}: {', '.join(fc['conflicting_tasks'])}")
        for cmd_line in result.get("coordination_commands", []) or []:
            lines.append(f"   {cmd_line}")
    if print_json:
        lines.append("")
        lines.append(json.dumps(result, indent=2, ensure_ascii=False))
    ok = bool(result["collision_free"])
    return _canonical_result(ok=ok, returncode=0 if ok else 1, stdout="\n".join(lines), command=command)


def launch_collision_guard(
    *, task_id: str, print_json: bool = True
) -> dict[str, Any]:
    """Check write-scope collisions that can block one exact launch.

    Every launched card runs in its own worktree and its promotion three-way
    merges a file that changed since launch (NF-2026-01381), so cards whose
    writes overlap run in parallel: neither a pending nor a launched card
    reserves scope here.  A processing/review card with no launch request
    edits the canonical tree in place (task_plan.writes_canonical_tree); it
    alone still owns its scope and blocks the launch, exactly as the plan
    snapshot reserves it.  The verdict is computed, digest-memoised, by
    ``launch_phase_timing.launch_collision_report`` (NF-2026-02570).
    """
    command = ["launch-collision-guard", task_id]
    if print_json:
        command.append("--print")
    try:
        cards = _active_cards_for_collision_guard()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    from . import launch_phase_timing

    return launch_phase_timing.launch_collision_report(
        cards, task_id=task_id, print_json=print_json, command=command
    )


def _reconcile_task_is_live(root: Path, task_id: str) -> bool:
    """Verified-liveness probe for archive reconciliation.

    A half-archived row is treated as live only when the repo's one live mux is
    still driving this task's origin thread -- the same PID-reuse-safe evidence
    the launch path trusts.  Absent that proof it returns ``False`` (the row is
    a candidate for repair), never a bare status guess.
    """
    try:
        card = task_store.get_task(root, task_id)
    except task_store.TaskStoreError:
        return False
    if not card:
        return False
    origin = str(card.get("origin_thread_id") or "").strip()
    if not origin:
        return False
    try:
        return _live_mux_active_thread(root, card) == origin
    except (OSError, RuntimeError, TypeError, ValueError, task_store.TaskStoreError):
        return False


def archive_reconciliation_report(print_json: bool = True) -> dict[str, Any]:
    """Read-only operator report of rows whose ``archived_at`` and ``status``
    disagree, with a count and the three reconciliation numbers.

    This is the operator-reachable surface that keeps the half-archived class of
    drift from ever again being invisible until someone queries SQLite by hand.
    Pure read; never mutates.
    """
    command = ["archive-reconciliation-report"]
    root = repo_root()
    try:
        report = task_store.archive_inconsistency_report(root)
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    stdout = json.dumps(report, ensure_ascii=False, sort_keys=True) if print_json else ""
    return _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)


def repair_archive_inconsistencies(
    *, actor: str = "operator", print_json: bool = True
) -> dict[str, Any]:
    """Operator-reachable, transactional repair of half-archived rows.

    Wraps :func:`task_store.repair_archive_inconsistencies` with the verified
    process-liveness probe, and reports the non-terminal count, collision-guard
    holder counts and pinned-worktree bytes before and after so the effect is
    auditable.  Rows excluded for liveness, rework-predecessor pins or a missing
    archive event are named, never touched.
    """
    command = ["repair-archive-inconsistencies", "--actor", actor]
    root = repo_root()
    try:
        result = task_store.repair_archive_inconsistencies(
            root,
            actor=actor,
            is_task_live=lambda task_id: _reconcile_task_is_live(root, task_id),
        )
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    stdout = json.dumps(result, ensure_ascii=False, sort_keys=True, default=str) if print_json else ""
    return _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)

def callback_outbox_status() -> dict[str, Any]:
    """Read-only, redacted-safe callback outbox health (bound/unbound task
    counts, pending/inflight/delivered/dead-letter counts). Sourced from
    ``task_store.callback_bridge_health`` -- never a full origin_thread_id,
    never taskctl/taskdb."""
    command = ["callback-outbox-status"]
    try:
        stats = task_store.callback_bridge_health(repo_root())
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    stdout = json.dumps(stats, ensure_ascii=False, sort_keys=True)
    return _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)


def record_usage(
    task_id: str,
    *,
    runner: str,
    topic: str | None = None,
    model: str | None = None,
    requested_model: str | None = None,
    observed_model: str | None = None,
    model_observed: bool = False,
    role: str = "worker",
    provider: str | None = None,
    source: str | None = None,
    note: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    visible_output_tokens: int = 0,
    reasoning_output_tokens: int = 0,
    total_tokens: int = 0,
    cached_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_write_input_tokens: int = 0,
    usage_observed: bool | None = None,
    telemetry_reason: str | None = None,
    cache_metrics_observed: bool = False,
    cost_usd: float = 0.0,
    cost_observed: bool = False,
) -> dict[str, Any]:
    """Append one native usage event to the canonical task store.

    This is the standalone replacement for the historical
    ``taskctl.py usage`` subprocess path used by the launcher. It preserves
    the same event shape consumed by ``usage_report`` while staying fully
    repo-local under ``.aiworkhub``.
    """
    command = ["usage", task_id]
    if runner:
        command.extend(["--runner", runner])
    if topic:
        command.extend(["--topic", topic])
    blocked = _canonical_write_gate("usage", runner=runner or None, topic=topic, task_id=task_id)
    if blocked is not None:
        return {**blocked, "command": command}
    card, error = _live_card(task_id)
    if error:
        return error
    assert card is not None
    live_topic = str(card.get("topic") or topic or "")
    measured_usage = (
        bool(usage_observed)
        if usage_observed is not None
        else bool(
            input_tokens
            or output_tokens
            or reasoning_output_tokens
            or total_tokens
            or cached_input_tokens
            or cache_creation_input_tokens
            or cache_write_input_tokens
            or cache_metrics_observed
            or cost_observed
        )
    )
    normalized_role = str(role or "worker").strip().lower()
    if normalized_role not in {"worker", "reviewer"}:
        return _canonical_result(
            ok=False,
            returncode=2,
            stderr="usage_role_invalid",
            command=command,
        )
    payload = {
        "runner": runner,
        "topic": live_topic,
        "status": card.get("status"),
        "worker_status": card.get("worker_status"),
        "model": model or "",
        "requested_model": requested_model or model or "",
        "observed_model": observed_model or "",
        "model_observed": bool(model_observed and observed_model),
        "role": normalized_role,
        "provider": provider or "",
        "source": source or "",
        "note": note or "",
        "records": 1,
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "visible_output_tokens": int(visible_output_tokens or 0),
        "reasoning_output_tokens": int(reasoning_output_tokens or 0),
        "total_tokens": int(total_tokens or (int(input_tokens or 0) + int(output_tokens or 0))),
        "cached_input_tokens": int(cached_input_tokens or 0),
        "cache_creation_input_tokens": int(cache_creation_input_tokens or 0),
        "cache_write_input_tokens": int(cache_write_input_tokens or 0),
        "usage_observed": measured_usage,
        "telemetry_reason": str(telemetry_reason or "")[:160],
        "cache_metrics_observed": bool(cache_metrics_observed),
        "cost_usd": float(cost_usd or 0.0),
        "cost_observed": bool(cost_observed),
    }
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (task_id, "usage_record", runner, json.dumps(payload, ensure_ascii=False), now),
        )
        conn.commit()
    finally:
        conn.close()
    return _canonical_result(ok=True, returncode=0, stdout=f"usage recorded: {task_id}", command=command)


def usage_report(runner: str | None = None, topic: str | None = None, status: str | None = None, records_out: list | None = None) -> dict[str, Any]:
    """Read-only aggregate over ``task_events`` rows with ``event='usage_record'``.

    Observed rows retain the historical pipe format. Missing provider usage or
    price telemetry is rendered as ``unknown`` rather than a fabricated zero;
    every launcher attempt therefore remains visible without pretending that
    VS Code LM exposed token or cost figures it did not report.
    """
    command = ["usage-report"]
    if runner:
        command.extend(["--runner", runner])
    if topic:
        command.extend(["--topic", topic])
    if status:
        command.extend(["--status", status])
    try:
        conn = _canonical_connect(readonly=True)
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        rows = conn.execute(
            "SELECT task_id, runner, payload_json, created_at FROM task_events WHERE event='usage_record'"
        ).fetchall()
    finally:
        conn.close()
    records: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        rec = {**payload, "task_id": row["task_id"], "runner": row["runner"], "created_at": row["created_at"]}
        if "usage_observed" not in rec:
            rec["usage_observed"] = bool(
                rec.get("input_tokens")
                or rec.get("output_tokens")
                or rec.get("reasoning_output_tokens")
                or rec.get("total_tokens")
                or rec.get("cached_input_tokens")
                or rec.get("cache_creation_input_tokens")
                or rec.get("cache_write_input_tokens")
                or rec.get("cache_metrics_observed")
                or rec.get("cost_observed")
            )
        if "cost_observed" not in rec:
            # Historical events predate the explicit observation bit. A
            # positive persisted amount is evidence that a provider reported
            # cost; a missing/zero amount remains unknown, never free.
            rec["cost_observed"] = float(rec.get("cost_usd") or 0.0) > 0.0
        if runner and rec.get("runner") != runner:
            continue
        if topic and rec.get("topic") != topic:
            continue
        if status and rec.get("status") != status:
            continue
        records.append(rec)
        if records_out is not None:
            records_out.extend(records[-1:])

    if not records:
        return _canonical_result(ok=True, returncode=0, stdout="No usage records.", command=command)

    lines = ["=== Task Usage Report ==="]
    for rec in records:
        usage_is_observed = bool(rec.get("usage_observed"))
        cost_is_observed = bool(rec.get("cost_observed"))
        tokens = str(int(rec.get("total_tokens") or 0)) if usage_is_observed else "unknown"
        input_tokens = str(int(rec.get("input_tokens") or 0)) if usage_is_observed else "unknown"
        output_tokens = str(int(rec.get("output_tokens") or 0)) if usage_is_observed else "unknown"
        cost = f"${float(rec.get('cost_usd') or 0.0):.4f}" if cost_is_observed else "unknown"
        lines.append(
            f"{rec.get('task_id')} | runner={rec.get('runner', '?')} | topic={rec.get('topic', '?')} | "
            f"records={int(rec.get('records') or 1)} | tokens={tokens} | "
            f"in={input_tokens} out={output_tokens} | cost={cost} | "
            f"usage_observed={str(usage_is_observed).lower()} "
            f"cost_observed={str(cost_is_observed).lower()} "
            f"telemetry_reason={rec.get('telemetry_reason') or '-'}"
        )
    stdout = "\n".join(lines)
    result = _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)
    result.update({
        "schema_id": "aiworkhub.usage_report.v2",
        "record_count": len(records),
        "usage_observed_records": sum(bool(rec.get("usage_observed")) for rec in records),
        "usage_unknown_records": sum(not bool(rec.get("usage_observed")) for rec in records),
        "cost_observed_records": sum(bool(rec.get("cost_observed")) for rec in records),
        "cost_unknown_records": sum(not bool(rec.get("cost_observed")) for rec in records),
    })
    return result


def export_jsonl(runner: str | None = None, topic: str | None = None) -> dict[str, Any]:
    """Write-gated bounded export of the canonical queue to a JSONL file
    under this repository's canonical ``.aiworkhub/tasking`` directory
    (never a package-install or historical monorepo data path).
    ``runner``/``topic`` are optional B119 allowlist identity hints (default
    None preserves prior behavior for callers that do not supply them)."""
    command = ["export-jsonl"]
    blocked = _canonical_write_gate("export-jsonl", runner=runner, topic=topic)
    if blocked is not None:
        return blocked
    try:
        rows = task_store.list_tasks(repo_root(), status=None, limit=5000)
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    out_dir = (
        repo_root() / repository_state.HUB_DIRNAME / repository_state.DURABLE_LAYOUT["tasking"]
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "canonical_task_export.jsonl"
    lines = [json.dumps(r, ensure_ascii=False, default=str) for r in rows]
    out_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    stdout = f"exported {len(rows)} rows to {out_path}"
    return _canonical_result(ok=True, returncode=0, stdout=stdout, command=command)


def read_audit_log(
    max_entries: int = 100,
    *,
    repo: Path | None = None,
) -> dict[str, Any]:
    """Read-only: return a summary of the write-gate audit log.

    Never writes, never enables writes, never launches subprocesses.
    Returns counts by tool/action and the last N entries (sanitized —
    env var VALUES are never present in audit entries by construction,
    but this function adds no new secrets exposure).
    """
    log_path = _audit_log_path(repo)
    result: dict[str, Any] = {
        "ok": True,
        "audit_log_path": str(log_path),
        "audit_log_exists": log_path.exists(),
        "total_entries": 0,
        "entries_by_tool": {},
        "entries_by_action": {},
        "last_entries": [],
        "file_size_bytes": 0,
        "writes_allowed": writes_allowed(),
        "authority_flags": {
            "write_gate_enabled": not writes_allowed(),
            "workflow_switch": False,
            "process_launch": False,
            "agent_launch": False,
        },
    }

    if not log_path.exists():
        return result

    try:
        raw = log_path.read_text(encoding="utf-8")
        result["file_size_bytes"] = log_path.stat().st_size
        lines = [l.strip() for l in raw.splitlines() if l.strip()]
        entries: list[dict[str, Any]] = []
        for line in lines:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue

        result["total_entries"] = len(entries)

        tool_counts: dict[str, int] = {}
        for e in entries:
            tn = e.get("tool_name", "unknown")
            tool_counts[tn] = tool_counts.get(tn, 0) + 1
        result["entries_by_tool"] = tool_counts

        action_counts: dict[str, int] = {}
        for e in entries:
            a = e.get("action", "unknown")
            action_counts[a] = action_counts.get(a, 0) + 1
        result["entries_by_action"] = action_counts

        recent = entries[-max_entries:] if max_entries > 0 else []
        result["last_entries"] = recent
    except OSError as exc:
        result["ok"] = False
        result["error"] = str(exc)

    return result


def _parse_jsonl(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


# ---------------------------------------------------------------------------
# B11 (retry of stale-claimed B10): read-only supervisor-loop STATUS derivation.
#
# Implements the 7-step derivation algorithm frozen by the supervisor-loop
# status contract
# verbatim. Pure composition of pre-existing read-only helpers already defined
# above (show_task, check_runner_topic_allowlist, collision_guard,
# _lifecycle_state) -- no NEW subprocess/exec/network/daemon-launch code is
# introduced here, and no write-mode taskctl action (allow_write=True) is ever
# invoked. show_task/collision_guard only ever call run_taskctl with
# allow_write defaulting to False, so no audit entry is ever appended by this
# function (write_audit_entry is only reached from the write-command branches
# of run_taskctl). This is a deterministic safety/derivation classifier per
# CLAUDE.md's neural-control-first carve-out (controller/verifier layers are
# valid when they are correctness/support-boundary checks) -- not a learned
# routing decision, and it introduces no new cue-router cognition.
# ---------------------------------------------------------------------------

LIFECYCLE_TO_SUPERVISOR_STATE: dict[str, str] = {
    "pending": "planned",
    "processing": "dispatched_dryrun",
    "review": "worker_review_ready",
    "finished": "codex_reviewed",
    "blocked": "blocked",
    # Terminal retirements the lifecycle itself produces. Archiving is the only
    # closure available for a card wedged in a non-operational terminal
    # substatus, so archived cards are common; a superseded card was explicitly
    # replaced by its successor. A read-only status surface must name these,
    # never raise on a state the system itself emits.
    "archived": "archived",
    "superseded": "superseded",
}


def _parse_show_task_card(stdout: str) -> dict[str, Any] | None:
    """Parse a task card dict out of ``show_task``'s stdout, or ``None`` if
    the task was not found.

    ``AITools/taskctl.py::cmd_show`` always exits 0: on a hit it prints one
    pretty-printed JSON object via plain ``print()``; on a miss it prints the
    literal string ``f"Task not found: {task_id}"`` (also via plain
    ``print()``, no ``sys.exit``). Miss-detection must therefore inspect
    stdout content, never returncode. Tolerant parse -- never raises.
    """
    text = (stdout or "").strip()
    if not text or "Task not found:" in text:
        return None
    try:
        card = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(card, dict):
        return None
    return card


def _extract_collision_report(stdout: str) -> dict[str, Any] | None:
    """Extract the ``scan_collisions``-shaped JSON object out of
    ``collision_guard``'s stdout.

    The real ``cmd_collision_guard --print`` output is a human-readable
    banner line, a blank line, then a pretty-printed JSON blob -- not a bare
    JSON document -- so this slices from the first ``{`` rather than parsing
    stdout directly. Tolerant parse -- never raises, returns ``None`` on any
    failure so a parse hiccup degrades to "no collision detected" instead of
    crashing this read-only tool.
    """
    text = stdout or ""
    idx = text.find("{")
    if idx == -1:
        return None
    try:
        return json.loads(text[idx:])
    except json.JSONDecodeError:
        return None


def supervisor_loop_status(
    task_id: str,
    runner: str | None = None,
    topic: str | None = None,
    supervisor_request_id: str | None = None,
    previous_snapshot: dict[str, Any] | None = None,
    reported_validation_verdict: str | None = None,
) -> dict[str, Any]:
    """READ-ONLY: derive ``supervisor_state`` + error taxonomy for a task_id.

    Pure read/derive composition of pre-existing core.py helpers
    (``show_task``, ``check_runner_topic_allowlist``, ``collision_guard``,
    ``_lifecycle_state``) implementing the 7 ``ordered_steps`` frozen by
    ``task_mcp_supervisor_loop_status_tool_b08_v1.json`` exactly:
    fetch_status -> runner_topic_mismatch_check -> missing_artifact_check ->
    collision_check -> stale_task_check -> failed_validation_check ->
    clean_mapping.

    FROZEN READ-ONLY CONTRACT -- no write-gate toggle, no mutation
    parameters. Never calls taskctl done/review/start/auto-pickup/add-card
    and never invokes ``run_taskctl`` with ``allow_write=True``. Never
    mutates queue or audit state, never launches agents/daemons/processes,
    performs no network I/O. Writes remain default-off regardless of input.
    ``previous_snapshot``/``reported_validation_verdict`` are caller-supplied
    out-of-band observations relayed for comparison/reporting only -- this
    function keeps no server-side snapshot store and never independently
    runs validation itself.
    """
    base: dict[str, Any] = {
        "task_id": task_id,
        "supervisor_request_id": supervisor_request_id,
        "process_state": "no_process_local_only_mvp",
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }

    # Step 1: fetch_status
    taskctl_status = show_task(task_id)
    card = _parse_show_task_card(taskctl_status.get("stdout", ""))
    if card is None:
        base["state"] = "not_found"
        base["taskctl_status"] = None
        base["supervisor_state"] = None
        base["error"] = None
        return base

    base["taskctl_status"] = taskctl_status

    # Step 2: runner_topic_mismatch_check
    if runner is not None or topic is not None:
        decision = check_runner_topic_allowlist(runner, topic, "review")
        if not decision["allowed"]:
            base["state"] = "blocked"
            base["supervisor_state"] = "blocked"
            base["error"] = {
                "code": "runner_topic_mismatch",
                "reason": f"runner_topic_mismatch:{decision['reason']}",
                "detected_at_leg": 1,
                "blocked": True,
            }
            return base

    # Step 3: missing_artifact_check (pure filesystem existence check only,
    # never a read of file contents)
    root = repo_root()
    candidate_paths = list(card.get("read_first") or []) + list(card.get("allowed_writes") or [])
    for rel_path in candidate_paths:
        if not (root / str(rel_path)).exists():
            base["state"] = "blocked"
            base["supervisor_state"] = "blocked"
            base["error"] = {
                "code": "missing_artifact",
                "reason": f"missing_artifact:{rel_path}",
                "detected_at_leg": 1,
                "blocked": True,
            }
            return base

    # Step 4: collision_check
    guard = collision_guard(print_json=True)
    report = _extract_collision_report(guard.get("stdout", ""))
    if report is not None and not report.get("collision_free", True):
        for fc in report.get("file_collisions", []) or []:
            if task_id in (fc.get("conflicting_tasks") or []):
                base["state"] = "blocked"
                base["supervisor_state"] = "blocked"
                base["error"] = {
                    "code": "collision",
                    "reason": f"collision:{fc.get('file')}:{task_id}",
                    "detected_at_leg": 1,
                    "blocked": True,
                }
                return base

    # Step 5: stale_task_check
    if previous_snapshot is not None:
        cur_snapshot = {"status": card.get("status"), "worker_status": card.get("worker_status")}
        if cur_snapshot != previous_snapshot:
            base["state"] = "blocked"
            base["supervisor_state"] = "blocked"
            base["error"] = {
                "code": "stale_task",
                "reason": (
                    f"stale_task:worker_status_changed:{task_id}:"
                    f"{previous_snapshot}->{cur_snapshot}"
                ),
                "detected_at_leg": 4,
                "blocked": True,
            }
            return base

    # Step 6: failed_validation_check (schema-reserved relay-only signal --
    # this tool never runs validation itself, only relays a caller-reported
    # out-of-band verdict, per B07 leg-3 reality_in_this_contract)
    if reported_validation_verdict == "failed":
        base["state"] = "blocked"
        base["supervisor_state"] = "blocked"
        base["error"] = {
            "code": "failed_validation",
            "reason": f"failed_validation:reported_by_caller:{task_id}",
            "detected_at_leg": 4,
            "blocked": True,
        }
        return base

    # Step 7: clean_mapping
    base["state"] = "planned"
    base["error"] = None
    lifecycle = _lifecycle_state(card)
    # A lifecycle the map has not been taught degrades to a named unknown rather
    # than raising KeyError on this read-only surface (the archived-card bug).
    base["supervisor_state"] = LIFECYCLE_TO_SUPERVISOR_STATE.get(
        lifecycle, f"unknown:{lifecycle}"
    )
    return base


# ---------------------------------------------------------------------------
# B857: repository-bound callback dispatcher lifecycle wiring.
#
# This section is the in-process bridge between (a) the VS Code extension's
# already-idempotent one-process-per-repository lifecycle (activate/reload/
# tab-deserialize/workspace-switch/deactivate -- see McpStdioClient in
# vscode-extension/extension.js) and (b) callback_bridge.py's dispatcher
# registry. It only ever reads the per-repo canonical
# ``.aiworkhub/tasking/task_queue.sqlite`` (via task_store.storage_readiness)
# and the per-repo ``.aiworkhub/config/routing/coordinator-targets.json``
# route-selection file the extension already writes
# (readCoordinatorTargets/setCoordinatorTarget) -- never
# AITools/taskctl.py or AITools/taskdb.py directly. The actual delivery
# engine (callback_bridge.CallbackBridge) keeps using its own existing,
# already-durable AITools/taskdb.py outbox unchanged; only THIS status/
# lifecycle surface is bound to the canonical in-process task_store per the
# B852 doctrine above.
# ---------------------------------------------------------------------------

COORDINATOR_ROUTE_STATE_REL = Path("config") / "routing" / "coordinator-targets.json"


def _callback_bridge_module():
    from . import callback_bridge as _callback_bridge

    return _callback_bridge


def _coordinator_route_state_path(root: Path | None = None) -> Path:
    return (root or repo_root()) / ".aiworkhub" / COORDINATOR_ROUTE_STATE_REL


def _live_mux_active_thread(root: Path, target: dict[str, Any]) -> str:
    """Return the active thread observed by this repo/window's one live mux.

    The mux registry is written from actual extension->Codex App Server
    traffic. Matching requires the immutable repo_id and the exact extension
    host PID recorded by this route; zero or multiple candidates fail closed.
    """

    try:
        from . import app_server_mux

        readiness = task_store.storage_readiness(root)
        repo_id = str(readiness.repo_id or "")
        extension_host_pid = int(target.get("extension_host_pid") or 0)
        if not readiness.ready or not repo_id or extension_host_pid <= 1:
            return ""
        matches = [
            instance
            for instance in app_server_mux.list_live_sideband_instances(
                app_server_mux.default_sideband_dir()
            )
            if instance.repo_id == repo_id
            and instance.parent_pid == extension_host_pid
            and instance.is_owner_fresh
            and instance.ready
            and _UUID_RE.fullmatch(instance.active_thread_id or "")
        ]
    except (OSError, RuntimeError, TypeError, ValueError, task_store.TaskStoreError):
        return ""
    if len(matches) != 1:
        return ""
    return str(matches[0].active_thread_id)


def read_selected_coordinator_target(root: Path | None = None) -> dict[str, Any]:
    """Read the explicitly selected coordinator provider (one of
    ``MANAGER_PROVIDERS``) from the same file the VS Code extension writes
    (``.aiworkhub/config/routing/coordinator-targets.json``). Never invokes
    AITools; missing/corrupt/unrecognized state fails safe to ``""`` -- no
    provider selected (RM-2026-00082): Codex is one provider, not the
    default, and nothing here guesses a provider.

    A verified live Claude manager identity (this process's own confirmed
    route) is stronger, fresher evidence of the active route than this
    persisted/default file, which may still say "codex" (its own default)
    long after the chat that wrote it ended, or before the extension has
    ever written it. Whenever that identity is observed, every return path
    below -- default, corrupt/unrecognized payload, and the normal merged
    result -- resolves the active route to "claude" instead of leaving a
    Codex-only route_pending/reason pinned on a manager route that is
    provably Claude. When no such identity is observed, every return path
    is byte-for-byte unchanged."""
    claude_identity = _claude_manager_identity()

    def _resolved(d: dict[str, Any]) -> dict[str, Any]:
        if claude_identity is None:
            return d
        result = dict(d)
        result["selected_provider"] = "claude"
        targets = result.get("targets")
        claude_target = targets.get("claude") if isinstance(targets, dict) else None
        next_claude_target = dict(claude_target) if isinstance(claude_target, dict) else {}
        next_claude_target["route"] = {
            "thread_id": "",
            "session_id": str(claude_identity.get("session_id") or ""),
            "window_id": str(claude_identity.get("window_id") or ""),
        }
        next_claude_target["capability_state"] = "available"
        next_claude_target["wake"] = {
            "mode": "mcp_callback_wait",
            "supported": True,
        }
        result["targets"] = {
            **(targets if isinstance(targets, dict) else {}),
            "claude": next_claude_target,
        }
        return result

    resolved_root = root or repo_root()
    path = _coordinator_route_state_path(resolved_root)
    default = {"schema_id": "aiworkhub.coordinator_targets.v1", "selected_provider": ""}  # nobody (RM-2026-00082)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _resolved(default)
    if not isinstance(payload, dict):
        return _resolved(default)
    provider = str(payload.get("selected_provider") or "").strip().lower()
    if provider not in MANAGER_PROVIDERS:
        return _resolved(default)
    merged = {**default, **payload, "selected_provider": provider}
    targets = merged.get("targets")
    if isinstance(targets, dict):
        codex_target = targets.get("codex")
        if isinstance(codex_target, dict):
            route = codex_target.get("route")
            if isinstance(route, dict):
                thread_id = str(route.get("thread_id") or "").strip()
                # Repo/window aliases and empty values are UI labels, not
                # callback-capable Codex thread UUIDs. Older route files may
                # still say capability_state=available with a synthetic
                # codex:window_* value; normalize that stale state on every
                # read so no manager/dispatcher path treats it as routable.
                if not _UUID_RE.fullmatch(thread_id):
                    thread_id = _live_mux_active_thread(resolved_root, merged)
                if _UUID_RE.fullmatch(thread_id):
                    next_route = dict(route)
                    next_route["thread_id"] = thread_id
                    next_route["session_id"] = thread_id
                    next_target = dict(codex_target)
                    next_target["route"] = next_route
                    next_target["capability_state"] = "available"
                    next_target["wake"] = {
                        "mode": "app_server_sideband",
                        "supported": True,
                    }
                    merged["targets"] = {**targets, "codex": next_target}
                else:
                    next_route = dict(route)
                    next_route["thread_id"] = ""
                    next_route["session_id"] = str(merged.get("claim_episode") or route.get("session_id") or "")
                    next_target = dict(codex_target)
                    next_target["route"] = next_route
                    next_target["capability_state"] = "route_pending"
                    next_target["wake"] = {
                        "mode": "direct_api_or_callback_inbox",
                        "supported": False,
                        "reason": "codex_thread_id_not_observed",
                    }
                    merged["targets"] = {**targets, "codex": next_target}
    return _resolved(merged)


def dispatcher_ensure_started() -> dict[str, Any]:
    """Idempotently ensure exactly one callback dispatcher is running for
    the active repository, bound to the currently-selected coordinator
    target. Safe to call repeatedly (activation, tab-deserialization,
    reload, explicit coordinator-target switch) -- never starts a second
    thread and never fabricates a running dispatcher for an uninitialized
    repository."""
    root = repo_root()
    readiness = task_store.storage_readiness(root)
    if not readiness.ready:
        return {
            "ok": True,
            "status": "uninitialized",
            "dispatcher_started": False,
            "reason": readiness.reason,
            "repo": str(root),
        }
    target = read_selected_coordinator_target(root)
    claude_identity = _claude_manager_identity()
    callback_transport = os.environ.get("AIWORKHUB_CALLBACK_TRANSPORT", "").strip().lower()
    if callback_transport == "sideband":
        provider = "codex"
        claude_identity = None
    elif claude_identity is not None:
        provider = "claude"
    else:
        provider = target["selected_provider"]
    target_codex = target.get("targets", {}).get("codex", {}) if isinstance(target.get("targets"), dict) else {}
    target_codex_wake = target_codex.get("wake", {}) if isinstance(target_codex, dict) else {}
    sideband_route_available = bool(
        isinstance(target_codex_wake, dict)
        and target_codex_wake.get("supported")
        and target_codex_wake.get("mode") == "app_server_sideband"
    )
    # The extension child starts conservatively in manager_inbox mode so a
    # split-host Remote-SSH window can never try a foreign/local socket. Once
    # the repo/window-scoped mux has published an exact live Codex thread,
    # promote this ensure call to direct sideband delivery. This decision is
    # re-evaluated on every watchdog/renewal call instead of being frozen in
    # the MCP child's startup environment.
    if callback_transport == "manager_inbox" and provider == "codex" and sideband_route_available:
        callback_transport = "sideband"
    window_id = os.environ.get("AIWORKHUB_WINDOW_ID", "").strip()
    if not window_id and claude_identity is not None:
        window_id = claude_identity["window_id"]
    if callback_transport == "manager_inbox":
        bridge = _callback_bridge_module()
        bridge.stop_dispatcher(root)
        manager_identity = _codex_manager_identity() if provider == "codex" else None
        manager_origin_thread_id = ""
        if isinstance(manager_identity, dict):
            candidate = str(
                manager_identity.get("thread_id")
                or manager_identity.get("session_id")
                or ""
            ).strip()
            if _valid_origin_thread_id(candidate):
                manager_origin_thread_id = candidate
        if not manager_origin_thread_id:
            provider_target = (
                target.get("targets", {}).get(provider, {})
                if isinstance(target.get("targets"), dict) else {}
            )
            route = provider_target.get("route", {}) if isinstance(provider_target, dict) else {}
            candidate = str(
                route.get("thread_id") or route.get("session_id") or ""
            ).strip() if isinstance(route, dict) else ""
            if _valid_origin_thread_id(candidate):
                manager_origin_thread_id = candidate
        conn = _canonical_connect()
        try:
            rebound_count = 0
            if manager_origin_thread_id:
                rebound_count = callback_store.rebind_pending_callbacks(
                    conn,
                    provider=provider,
                    origin_thread_id=manager_origin_thread_id,
                )
            seeded_review_callback_count = callback_store.seed_missing_review_callbacks(
                conn,
                provider=provider,
                origin_thread_id=manager_origin_thread_id or None,
            )
        finally:
            conn.close()
        return {
            "ok": True,
            "healthy": True,
            "status": "manager_inbox",
            "dispatcher_started": False,
            "repo": str(root),
            "provider": provider,
            "reason": "native_codex_uses_cooperative_manager_inbox",
            "manager_route": manager_identity or {},
            "rebound_callback_count": rebound_count,
            "seeded_review_callback_count": seeded_review_callback_count,
        }
    if claude_identity is not None and provider == "claude":
        # A second ``claude --resume --print`` process cannot wake an already
        # open Claude Code webview.  The verified manager instead owns a
        # two-phase MCP long-poll inbox (callback_wait/callback_ack).  Do not
        # start the old CLI dispatcher and do not consume its retry budget.
        bridge = _callback_bridge_module()
        bridge.stop_dispatcher(root)
        conn = _canonical_connect()
        try:
            # NF-2026-01962: expire THIS provider's pending callbacks older than
            # the store's bound BEFORE rebinding, so an abandoned backlog never
            # becomes the current manager's inbox. Another provider's rows are
            # never touched. A write path, never the health read.
            expired_backlog = callback_store.expire_stale_pending_backlog(conn, provider="claude")
            rebound_count = callback_store.rebind_pending_callbacks(
                conn,
                provider="claude",
                origin_thread_id=claude_identity["session_id"],
            )
            seeded_review_callback_count = callback_store.seed_missing_review_callbacks(
                conn,
                provider="claude",
                origin_thread_id=claude_identity["session_id"],
            )
        finally:
            conn.close()
        return {
            "ok": True,
            "status": "manager_inbox",
            "dispatcher_started": False,
            "repo": str(root),
            "provider": "claude",
            "manager_route": claude_identity,
            "reason": "claude_manager_uses_mcp_callback_wait",
            "rebound_callback_count": rebound_count,
            "seeded_review_callback_count": seeded_review_callback_count,
            "expired_backlog_count": expired_backlog["expired"],
        }
    if not window_id:
        # Headless worker MCP processes never own callback dispatch. They
        # may claim work and mark it for review, but only the repository-
        # bound VS Code extension child has the window identity and lifecycle
        # needed to wake a coordinator UI. Report the role boundary as a
        # normal state instead of attempting a doomed transport launch.
        return {
            "ok": True,
            "status": "headless_worker",
            "dispatcher_started": False,
            "reason": "dispatcher_owned_by_vscode_extension",
            "repo": str(root),
            "provider": provider,
        }
    if not readiness.repo_id:
        # Requirement: register repo identity BEFORE starting a dispatcher. An
        # extension-owned coordinator process (it exports a window id) with no
        # resolved repo_id must fail loudly and recoverably -- never start a
        # dispatcher bound to an empty repo_id (which then fails closed inside
        # the sideband transport and merely looks "stopped" with no cause).
        return {
            "ok": False,
            "status": "repo_id_unavailable",
            "dispatcher_started": False,
            "healthy": False,
            "recoverable": True,
            "reason": "repository_identity_unregistered_reinit_required",
            "repo": str(root),
            "provider": provider,
        }
    if not provider:
        # No coordinator is selected: nothing to wake. Tear down a dispatcher
        # bound to a previously selected target and report a healthy idle state.
        _callback_bridge_module().stop_dispatcher(root)
        return {
            "ok": True,
            "healthy": True,
            "status": "no_manager_selected",
            "dispatcher_started": False,
            "repo": str(root),
        }
    bridge = _callback_bridge_module()
    bridge_kwargs: dict[str, Any] = {}
    if provider == "codex":
        if callback_transport:
            bridge_kwargs["transport"] = callback_transport
    route_origin_thread_id = ""
    target_provider = target.get("targets", {}).get(provider, {}) if isinstance(target.get("targets"), dict) else {}
    if isinstance(target_provider, dict):
        route = target_provider.get("route", {})
        if isinstance(route, dict):
            candidate_thread = str(route.get("thread_id") or route.get("session_id") or "").strip()
            if _valid_origin_thread_id(candidate_thread):
                route_origin_thread_id = candidate_thread
    # Reconcile the durable review queue on every idempotent ensure, even
    # when the currently-observed manager route is temporarily unavailable.
    # Normal transitions enqueue immediately, but a child/reload race can
    # leave an already-reviewable task without an outbox row.  Such a task
    # still carries its persisted originating thread, which
    # seed_missing_review_callbacks() can safely reuse.  Waiting for a fresh
    # route here was the reason those rows only woke the manager after a
    # later Reload Window.
    # NF-2026-01064: a reconcile failure (e.g. a legacy UNIQUE collision) never keeps the
    # dispatcher down; it is reported and recorded per repo for dispatcher_health.
    rebound_count, seeded_review_callback_count, reconcile_error = callback_store.reconcile_dispatcher_callbacks(
        _canonical_connect, root, provider=provider, origin_thread_id=route_origin_thread_id
    )
    dispatcher = bridge.ensure_dispatcher(
        root,
        provider,
        repo_id=readiness.repo_id,
        window_id=window_id,
        bridge_kwargs=bridge_kwargs,
    )
    health = dispatcher.health()
    running = bool(health.get("dispatcher_running"))
    reconcile_report = callback_store.callback_reconcile_report(health, reconcile_error)
    return {
        **health,
        "ok": running,
        "status": "started" if running else "start_failed",
        "dispatcher_started": running,
        "healthy": running,
        "recoverable": not running,
        "repo": str(root),
        "manager_route": claude_identity or {},
        "rebound_callback_count": rebound_count,
        "seeded_review_callback_count": seeded_review_callback_count,
        **reconcile_report,
    }


from .manager_callback_wait import (  # noqa: E402,F401 -- re-exported for callers and tests
    CALLBACK_WAIT_HOST_SAFETY_SECONDS, CALLBACK_WAIT_HOST_TIMEOUT_MS_ENV, CALLBACK_WAIT_MAX_SECONDS_DEFAULT,
    CALLBACK_WAIT_MAX_SECONDS_ENV, CALLBACK_WAIT_REVIEW_WAITING_LIMIT, CALLBACK_WAIT_SKIPPED_STALE_LIMIT,
    CALLBACK_WAIT_SNAPSHOT_LIMIT, CALLBACK_WAIT_WATCH_LIMIT, CALLBACK_WAIT_WATCH_POLL_SECONDS,
    _CALLBACK_WAIT_MAX_SECONDS_RANGE, _callback_member_stale_reason, _claude_lane_refusal,
    _claude_session_liveness_snapshot, _claude_session_process_rows, _epoch_to_iso,
    _seconds_since_iso, _watch_signature, callback_wait_limits, claude_callback_ack, claude_callback_wait,
)
from .callback_review_waiting import _callback_review_waiting  # noqa: E402,F401 -- NF-2026-02262 owner


def claude_callback_ack_by_reference(*, task_id: str = "", request_id: str = "") -> dict[str, Any]:
    """Acknowledge this session's inflight batch because the same verified
    Claude session just acted on one of its members.

    One line for the accept_review / reject_review / quality_reviewer_launch /
    agent_collect_result / task_show wrappers::

        core.claude_callback_ack_by_reference(task_id=task_id, request_id=request_id)

    It never raises and never blocks the caller's action: an unverified
    session, an unavailable store or a reference that names no inflight
    member simply reports ``acknowledged=False`` and the batch stays inflight
    for the lease reclaim path, exactly as an un-acked wait does today.
    """
    identity = _claude_manager_identity()
    if identity is None:
        return {"acknowledged": False, "batch_id": "", **_claude_lane_refusal()}
    try:
        conn = _canonical_connect()
    except Exception as exc:  # noqa: BLE001 -- ack-by-reference is a courtesy, never a gate
        return {
            "acknowledged": False, "batch_id": "",
            "reason": f"store_unavailable:{type(exc).__name__}",
        }
    try:
        return callback_store.acknowledge_batch_by_reference(
            conn,
            provider="claude",
            origin_thread_id=identity["session_id"],
            task_id=task_id,
            request_id=request_id,
        )
    except Exception as exc:  # noqa: BLE001 -- see above
        return {
            "acknowledged": False, "batch_id": "",
            "reason": f"ack_by_reference_failed:{type(exc).__name__}",
        }
    finally:
        conn.close()


def _passive_codex_manager_context(root: Path, target: dict[str, Any]) -> dict[str, Any]:
    """Read existing validated owner metadata; never issue a child request."""
    from . import app_server_mux, codex_manager_observation as observation

    unknown = observation.project({}, time.time(), app_server_mux.SIDEBAND_OWNER_LEASE_SECONDS)
    try:
        route = target.get("targets", {}).get("codex", {}).get("route", {})
        thread_id = route.get("thread_id")
        repo_id = task_store.storage_readiness(root).repo_id
        parent_pid = target.get("extension_host_pid")
        window_id = target.get("window_id")
        if (target.get("selected_provider") != "codex"
                or not isinstance(thread_id, str) or not _UUID_RE.fullmatch(thread_id)
                or type(parent_pid) is not int or parent_pid <= 1 or not window_id):
            return {**unknown, "reason": "manager_route_unobserved"}
        windows = [record for record in _read_live_window_route_records(root)
                   if record.get("repo_id") == repo_id and record.get("window_id") == window_id
                   and record.get("extension_host_pid") == parent_pid]
        if len(windows) != 1:
            return {**unknown, "reason": "window_owner_unavailable_or_ambiguous"}
        owners = [instance for instance in app_server_mux.list_live_sideband_instances(
                      app_server_mux.default_sideband_dir())
                  if instance.repo_id == repo_id and instance.parent_pid == parent_pid
                  and thread_id in instance.owned_thread_ids and instance.ready
                  and instance.is_owner_fresh]
        if len(owners) != 1:
            return {**unknown, "reason": "thread_owner_unavailable_or_ambiguous"}
        owner = owners[0]
        data = observation.hydrate(owner.manager_context, thread_id, owner.generation_id)
        return {**observation.project(data, time.time(), owner.owner_lease_seconds),
                "owner_instance_id": owner.instance_id, "owner_generation_id": owner.generation_id}
    except (OSError, RuntimeError, TypeError, ValueError, AttributeError, task_store.TaskStoreError):
        return {**unknown, "reason": "manager_observation_unavailable"}


def dispatcher_health() -> dict[str, Any]:
    """Read-only dispatcher health for the active repository.

    An uninitialized repository and a bare headless worker (a child that owns
    no dispatch) are normal, non-degraded states. But when this process is the
    extension-owned coordinator (it exports ``AIWORKHUB_WINDOW_ID``) or a
    verified interactive Claude manager -- i.e. dispatch is EXPECTED here -- a
    dispatcher that is unregistered, stopped, carries an empty/mismatched
    ``repo_id``, or reports a start error is a HARD, recoverable health failure
    (``ok=False``, ``healthy=False``, with an explicit ``problems`` list), never
    a silent ``ok=True/stopped``. The canonical ``repo_id`` is always the
    storage-registry truth and is never overwritten by a dispatcher's empty one.
    """
    root = repo_root()
    readiness = task_store.storage_readiness(root)
    if not readiness.ready:
        return {
            "ok": True,
            "status": "uninitialized",
            "dispatcher_running": False,
            "healthy": True,
            "dispatch_expected": False,
            "problems": [],
            "reason": readiness.reason,
            "repo": str(root),
        }
    bridge = _callback_bridge_module()
    health = bridge.dispatcher_health(root)
    target = read_selected_coordinator_target(root)
    window_id = os.environ.get("AIWORKHUB_WINDOW_ID", "").strip()
    claude_identity = _claude_manager_identity()
    callback_transport = os.environ.get("AIWORKHUB_CALLBACK_TRANSPORT", "").strip().lower()
    target_codex = target.get("targets", {}).get("codex", {}) if isinstance(target.get("targets"), dict) else {}
    target_codex_wake = target_codex.get("wake", {}) if isinstance(target_codex, dict) else {}
    sideband_route_available = bool(
        isinstance(target_codex_wake, dict)
        and target_codex_wake.get("supported")
        and target_codex_wake.get("mode") == "app_server_sideband"
    )
    sideband = callback_transport == "sideband" or (
        callback_transport == "manager_inbox"
        and target.get("selected_provider") == "codex"
        and sideband_route_available
    )
    # A verified Claude manager delivers through the MCP long-poll inbox, not a
    # background dispatcher thread, so it is healthy WITHOUT a registered one.
    manager_inbox = (callback_transport == "manager_inbox" and not sideband) or (
        claude_identity is not None and not sideband
        and target["selected_provider"] == "claude"
    )
    # Dispatch is expected only in the extension-owned coordinator process (it
    # exports a window id) or a verified interactive Claude manager. A bare
    # headless worker MCP child owns no dispatch -- a role boundary, not a fault.
    dispatch_expected = bool(window_id) or claude_identity is not None
    running = bool(health.get("dispatcher_running"))
    registered = bool(health.get("registered"))
    dispatcher_repo_id = str(health.get("repo_id") or "")
    problems: list[str] = []
    # NF-2026-01064: the same record dispatcher_ensure_started wrote, so
    # ensure and health can never disagree about a failed reconcile.
    reconcile_error = (
        callback_store.last_callback_reconcile_error(root)
        if dispatch_expected and not manager_inbox else ""
    )
    if dispatch_expected and not manager_inbox:
        if not registered:
            problems.append("dispatcher_unregistered")
        elif not running:
            problems.append("dispatcher_stopped")
        if not readiness.repo_id:
            problems.append("repo_id_unavailable")
        elif registered and not dispatcher_repo_id:
            problems.append("dispatcher_repo_id_empty")
        elif dispatcher_repo_id and dispatcher_repo_id != readiness.repo_id:
            problems.append("dispatcher_repo_id_mismatch")
        start_error = str(health.get("last_start_error") or "")
        if start_error:
            problems.append(f"start_error:{start_error}")
        if reconcile_error:
            problems.append(callback_store.callback_reconcile_problem(reconcile_error))
    backlog: dict[str, Any] = {}
    if manager_inbox:
        # NF-2026-01962: polling (callback_wait) is a supported delivery mode.
        backlog["delivery_mode"] = "poll"
    if dispatch_expected and manager_inbox and not running:
        # NF-2026-00029 / NF-2026-01962: a manager inbox is a mailbox the
        # manager polls, not a wake-up. A non-empty backlog is normal between
        # polls; it is a problem only once the oldest pending callback is
        # older than the store's bound -- nobody has polled in that long.
        # With a verified Claude manager the judged backlog is ONLY that
        # manager's route (provider + its verified origin thread); another
        # provider's or session's rows never redden it. The repo-wide figure
        # is the fallback only when no manager is verified. Read-only: no
        # sweep here.
        max_age = int(callback_store.CALLBACK_BACKLOG_MAX_AGE_SECONDS)
        backlog["backlog_max_age_seconds"] = max_age
        verified_route = claude_identity is not None and target["selected_provider"] == "claude"
        backlog["backlog_scope"] = "manager_route" if verified_route else "repo"
        try:
            if verified_route:
                stats = _verified_manager_backlog("claude", str(claude_identity["session_id"]))
            else:
                stats = task_store.callback_bridge_health(root)
            backlog.update({key: stats[key] for key in ("backlog_count", "oldest_pending_at")})
            if backlog["backlog_count"] > 0:
                oldest = callback_store.parse_utc_timestamp(backlog["oldest_pending_at"])
                if oldest is None:
                    # Fail closed: an unreadable age is never proof of freshness.
                    problems.append("callback_backlog_age_unknown")
                elif (datetime.now(timezone.utc) - oldest).total_seconds() > max_age:
                    problems.append("manager_inbox_no_live_delivery")
        except Exception as exc:  # noqa: BLE001 -- health must never raise
            backlog.pop("backlog_count", None)
            backlog.pop("oldest_pending_at", None)
            problems.append(f"callback_backlog_unavailable:{type(exc).__name__}")
    healthy = not problems
    status = "manager_inbox" if manager_inbox else ("running" if running else "stopped")
    return {
        **health,
        "ok": healthy,
        "healthy": healthy,
        "status": status,
        "repo": str(root),
        "repo_id": readiness.repo_id,
        "dispatcher_repo_id": dispatcher_repo_id,
        "selected_provider": target["selected_provider"],
        "dispatch_expected": dispatch_expected,
        **({"reconcile_error": reconcile_error} if reconcile_error else {}),
        "recoverable": bool(problems),
        "problems": problems,
        "manager_context": _passive_codex_manager_context(root, target),
        **backlog, **manager_mailbox.subscription_health(root, claude_identity),  # NF-2026-00805
        # The remediation names Claude tools, so only a Claude-selected manager inbox gets it.
        **({"remediation": callback_store.MANAGER_INBOX_REMEDIATION}
           if "manager_inbox_no_live_delivery" in problems and target.get("selected_provider") == "claude" else {}),
    }


def _verified_manager_backlog(provider: str, origin_thread_id: str) -> dict[str, Any]:
    """Read-only pending backlog of one verified manager route (NF-2026-01962)."""
    conn = _canonical_connect(readonly=True)
    try:
        return callback_store.manager_inbox_backlog(
            conn, provider=provider, origin_thread_id=origin_thread_id,
        )
    finally:
        conn.close()


def dispatcher_watchdog() -> dict[str, Any]:
    """Detect a down-but-expected dispatcher and recover it in place.

    Intended to run on the extension's periodic refresh so a dispatcher that was
    never registered, crashed, lost its ``repo_id``, or reports a start error is
    automatically re-ensured instead of silently staying stopped until the next
    manual reload. A healthy dispatcher, a manager-inbox session, or a process
    where dispatch is not expected is left untouched.
    """
    health = dispatcher_health()
    if not health.get("dispatch_expected"):
        return {
            "ok": True,
            "recovered": False,
            "status": health.get("status"),
            "reason": "dispatch_not_expected",
            "health": health,
        }
    # ``ensure`` is deliberately idempotent.  Besides restarting a dead
    # dispatcher it reconciles the durable review queue and seeds any missing
    # callback outbox rows.  Run it even while the dispatcher thread itself is
    # healthy: a terminal-transition/outbox race is independent from thread
    # liveness and otherwise remains invisible until a manual reload.
    recovery = dispatcher_ensure_started()
    after = dispatcher_health()
    healthy_before = bool(health.get("healthy"))
    healthy_after = bool(after.get("healthy"))
    seeded = int(recovery.get("seeded_review_callback_count") or 0)
    rebound = int(recovery.get("rebound_callback_count") or 0)
    return {
        "ok": healthy_after,
        "recovered": (not healthy_before and healthy_after),
        "reconciled": True,
        "seeded_review_callback_count": seeded,
        "rebound_callback_count": rebound,
        "status": after.get("status"),
        "problems_before": health.get("problems", []),
        "recovery": recovery,
        "health": after,
    }


def dispatcher_stop() -> dict[str, Any]:
    """Stop and unregister the active repository's dispatcher, if any.
    Used on workspace/repository switch and extension deactivation so no
    cross-repository read or delivery can happen afterward."""
    root = repo_root()
    bridge = _callback_bridge_module()
    stopped = bridge.stop_dispatcher(root)
    return {"ok": True, "stopped": stopped, "repo": str(root)}


# ---------------------------------------------------------------------------
# 0.6.30: Source Graph automatic indexing lifecycle (repo-bound, one daemon
# per canonical repository -- see source_graph_daemon.py). Mirrors the
# dispatcher_ensure_started/health/stop shape above.
# ---------------------------------------------------------------------------

_SOURCE_GRAPH_REFRESH_SECONDS_ENV = "AIWORKHUB_SOURCE_GRAPH_REFRESH_SECONDS"


def _source_graph_daemon_module():
    from . import source_graph_daemon

    return source_graph_daemon


def _configured_source_graph_refresh_seconds():
    module = _source_graph_daemon_module()
    raw = os.environ.get(_SOURCE_GRAPH_REFRESH_SECONDS_ENV, "").strip()
    if not raw:
        return module.DEFAULT_REFRESH_INTERVAL_SECONDS
    try:
        return float(raw)
    except ValueError:
        return module.DEFAULT_REFRESH_INTERVAL_SECONDS


def source_graph_ensure_started() -> dict[str, Any]:
    """Idempotently ensure exactly one Source Graph indexing daemon is
    running for the active repository. Safe to call repeatedly (InitRepo,
    activation, tab-deserialization, reload) -- never starts a second
    thread and never fabricates a running daemon for an uninitialized
    repository."""
    root = repo_root()
    readiness = task_store.storage_readiness(root)
    if not readiness.ready:
        return {
            "ok": True,
            "status": "uninitialized",
            "daemon_started": False,
            "reason": readiness.reason,
            "repo": str(root),
        }
    from . import feature_settings

    if not feature_settings.enabled(root, "source_graph"):
        stopped = _source_graph_daemon_module().stop_daemon(root)
        return {
            "ok": True,
            "status": "disabled",
            "daemon_started": False,
            "stopped": stopped,
            "reason": "disabled_by_repository_settings",
            "repo": str(root),
        }
    module = _source_graph_daemon_module()
    module.ensure_started(root, refresh_interval_seconds=_configured_source_graph_refresh_seconds())
    # One canonical projection: ensure_started and source_graph_health must
    # hydrate generation metadata from the same committed database snapshot.
    health = module.daemon_health(root)
    return {
        "ok": True,
        "status": "started" if health.get("running") else "start_failed",
        "daemon_started": bool(health.get("running")),
        "repo": str(root),
        **health,
    }


def source_graph_health() -> dict[str, Any]:
    """READ-ONLY: Source Graph indexing daemon health for the active
    repository (indexing/ready/degraded, last report/error/time)."""
    root = repo_root()
    from . import feature_settings

    if not feature_settings.enabled(root, "source_graph"):
        return {
            "ok": True,
            "status": "disabled",
            "running": False,
            "reason": "disabled_by_repository_settings",
            "repo": str(root),
        }
    return _source_graph_daemon_module().daemon_health(root)


def source_graph_refresh_now() -> dict[str, Any]:
    """Force one bounded incremental (or first-ever full) build now,
    non-overlapping with the periodic loop. Starts the daemon first if it
    is not registered yet, but only for an already-initialized repository."""
    root = repo_root()
    from . import feature_settings

    if not feature_settings.enabled(root, "source_graph"):
        return {
            "ok": True,
            "status": "disabled",
            "triggered": False,
            "reason": "disabled_by_repository_settings",
            "repo": str(root),
        }
    readiness = task_store.storage_readiness(root)
    if not readiness.ready:
        return {
            "ok": True,
            "status": "uninitialized",
            "triggered": False,
            "reason": readiness.reason,
            "repo": str(root),
        }
    module = _source_graph_daemon_module()
    daemon = module.get_daemon(root)
    if daemon is None:
        daemon = module.ensure_started(root, refresh_interval_seconds=_configured_source_graph_refresh_seconds())
    # Never run repository parsing on the MCP stdio request thread. The
    # daemon coalesces repeated requests and executes the build in its own
    # background loop/subprocess while health, callbacks and dashboard calls
    # remain responsive.
    return daemon.request_refresh()


def source_graph_stop() -> dict[str, Any]:
    """Stop and unregister the active repository's Source Graph indexing
    daemon, if any. Called on workspace/repository switch and extension
    deactivation."""
    root = repo_root()
    stopped = _source_graph_daemon_module().stop_daemon(root)
    return {
        "ok": True,
        "stopped": stopped,
        "status": "stopped" if stopped else "idle",
        "repo": str(root),
    }
# --- NeedFix manager API (additive; NeedFix is separate from task state) ---


def _needfix_store_module():
    from . import needfix_store

    return needfix_store


def _needfix_ingest_module():
    from . import needfix_ingest

    return needfix_ingest


class NeedfixListing(list):
    """A NeedFix listing that also states whether read-time derivation ran.

    Subclasses ``list`` so every existing caller -- the ``needfix_list`` MCP
    tool typed ``list[dict]`` and the dashboard webview that iterates the rows
    -- keeps working unchanged, while ``derived``/``underived_reason`` tell a
    caller when the linked-card active state could NOT be resolved (no ready
    task store) instead of passing raw stored rows off as an authoritative
    active set. See ``needfix_store.ACTIVE_STATE_DEFINITION``.
    """

    __slots__ = ("derived", "underived_reason")

    def __init__(self, items, *, derived: bool, underived_reason: str | None):
        super().__init__(items)
        self.derived = bool(derived)
        self.underived_reason = underived_reason


class NeedfixCount(int):
    """A NeedFix count that also states whether read-time derivation ran.

    Subclasses ``int`` so the ``needfix_count`` MCP tool typed ``-> int`` and
    every arithmetic caller keep working, while ``derived``/``underived_reason``
    distinguish a derived active count from a raw fallback total taken when no
    ready task store could resolve the linked-card state.
    """

    def __new__(cls, value: int, *, derived: bool, underived_reason: str | None):
        obj = super().__new__(cls, int(value))
        obj.derived = bool(derived)
        obj.underived_reason = underived_reason
        return obj


def needfix_list(
    status: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
    include_archived: bool = False,
    limit: int = 100,
    offset: int = 0,
    order_by: str = "created_at",
    order_dir: str = "DESC",
    query: str = "",
) -> "NeedfixListing":
    """Operator-facing NeedFix listing, derived at read time by default.

    Routes through ``needfix_ingest.list_active`` so a record whose linked card
    has landed (or is owned by an in-flight task) is hidden without any caller
    remembering to pass task-store hooks -- derivation is the default door, not
    an opt-in a surface can forget. The return is a ``list`` subclass so the
    ``needfix_list`` MCP tool and the dashboard webview keep receiving an
    iterable list of rows, while ``derived``/``underived_reason`` on it say when
    the active state could not be resolved (no ready task store) rather than
    silently presenting raw rows as an authoritative active set.

    An explicit ``status``/``kind``/``severity`` filter is a raw field browse
    (a terminal status is never in the derived active set), so it returns the
    raw filtered rows marked ``derived=False`` -- not silently, the reason says
    so -- rather than an empty derived page. A non-blank ``query`` (id/title
    substring, before paging) routes through ``needfix_store.operator_list_active``.
    """
    window = dict(include_archived=include_archived, limit=limit, offset=offset, order_by=order_by, order_dir=order_dir)
    if status is not None or kind is not None or severity is not None:
        ns = _needfix_store_module()
        rows = ns.list_needfix(repo_root(), status=status, kind=kind, severity=severity, query=query, **window)
        return NeedfixListing(rows, derived=False, underived_reason=ns.RAW_FILTER_UNDERIVED_REASON)
    if query.strip():
        report = _needfix_store_module().operator_list_active(repo_root(), query=query, **window)
    else:
        report = _needfix_ingest_module().list_active(repo_root(), **window)
    return NeedfixListing(
        report["items"],
        derived=report.get("derived", False),
        underived_reason=report.get("underived_reason"),
    )


def needfix_show(needfix_id: str) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.get_needfix(repo_root(), needfix_id)


# NF-2026-01447: needfix_show was measured at avg 4 KB over 51 calls, max
# 12 KB, almost all of it the filer-authored bodies. Past this cap a body is
# replaced by its own identity so the row stays addressable; the authoritative
# row from :func:`needfix_show` is unchanged, and this projection is applied at
# the MCP boundary by callers that ask for it.
NEEDFIX_BODY_MAX_BYTES = 1024
_NEEDFIX_BODY_KEYS = ("description", "evidence", "scope", "provenance")


def needfix_bodies_bounded(
    row: Mapping[str, Any],
    *,
    full: bool = False,
    max_bytes: int = NEEDFIX_BODY_MAX_BYTES,
) -> dict[str, Any]:
    """Return ``row`` with each oversized filer-authored body folded.

    The fold is per body and only when that body's own canonical JSON exceeds
    :data:`NEEDFIX_BODY_MAX_BYTES`, so a short description is still returned
    verbatim. A folded body reports ``{summarized, bytes, length, sha256}``:
    ``bytes`` is its canonical JSON size, ``length`` its character or entry
    count. ``full=True`` returns an exact copy.
    """

    result = dict(row)
    if full:
        return result
    for key in _NEEDFIX_BODY_KEYS:
        value = result.get(key)
        if not isinstance(value, (str, list, dict)) or not value:
            continue
        size, digest = _evidence_identity(value)
        if size <= max_bytes:
            continue
        result[key] = {
            "summarized": True,
            "bytes": size,
            "length": len(value),
            "sha256": digest,
        }
    return result


def needfix_add(
    title: str,
    description: str,
    scope: str | None = None,
    provenance: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    status: str = "captured",
    kind: str = "other",
    severity: str = "medium",
    tags: list[str] | None = None,
    scope_files: list[str] | None = None,
    scope_symbols: list[str] | None = None,
    evidence_refs: list[str] | None = None,
    readiness_score: int = 0,
) -> dict[str, Any]:
    """Manager mutation entry point. Distinct from worker capture authority."""
    ns = _needfix_store_module()
    return ns.add_needfix(
        repo_root(),
        title=title,
        description=description,
        scope=scope,
        provenance=provenance,
        evidence=evidence,
        status=status,
        kind=kind,
        severity=severity,
        tags=tags,
        scope_files=scope_files,
        scope_symbols=scope_symbols,
        evidence_refs=evidence_refs,
        readiness_score=readiness_score,
    )


def needfix_capture(
    title: str,
    description: str,
    scope: str | None = None,
    provenance: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    kind: str = "other",
    severity: str = "medium",
    tags: list[str] | None = None,
    scope_files: list[str] | None = None,
    scope_symbols: list[str] | None = None,
    evidence_refs: list[str] | None = None,
    readiness_score: int = 0,
) -> dict[str, Any]:
    """Worker/unverified proposal entry point. Always lands as captured."""
    ns = _needfix_store_module()
    return ns.capture_proposal(
        repo_root(),
        title=title,
        description=description,
        scope=scope,
        provenance=provenance,
        evidence=evidence,
        kind=kind,
        severity=severity,
        tags=tags,
        scope_files=scope_files,
        scope_symbols=scope_symbols,
        evidence_refs=evidence_refs,
        readiness_score=readiness_score,
    )


def needfix_triage(needfix_id: str, *, readiness_score: int | None = None, triage_note: str | None = None) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.triage_needfix(repo_root(), needfix_id, readiness_score=readiness_score, triage_note=triage_note)


def needfix_accept(needfix_id: str, *, readiness_score: int | None = None) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.accept_needfix(repo_root(), needfix_id, readiness_score=readiness_score)


def needfix_reject(needfix_id: str, *, reason: str) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.reject_needfix(repo_root(), needfix_id, reason=reason)


def needfix_mark_duplicate(needfix_id: str, duplicate_parent_id: str, *, reason: str | None = None) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.mark_duplicate(repo_root(), needfix_id, duplicate_parent_id, reason=reason)


def needfix_defer(needfix_id: str, *, reason: str | None = None) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.defer_needfix(repo_root(), needfix_id, reason=reason)


def needfix_mark_task_planned(needfix_id: str) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.mark_task_planned(repo_root(), needfix_id)


def needfix_resolve(needfix_id: str, *, resolution_note: str | None = None) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.resolve_needfix(repo_root(), needfix_id, resolution_note=resolution_note)


def needfix_resolve_verified(needfix_id: str, *, resolution_note: str) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.resolve_verified_needfix(
        repo_root(), needfix_id, resolution_note=resolution_note
    )


def needfix_update(
    needfix_id: str,
    *,
    title: str | None = None,
    description: str | None = None,
    scope: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
    tags: list[str] | None = None,
    scope_files: list[str] | None = None,
    scope_symbols: list[str] | None = None,
    evidence: dict[str, Any] | None = None,
    evidence_refs: list[str] | None = None,
    readiness_score: int | None = None,
) -> dict[str, Any]:
    """Manager update of mutable NeedFix fields."""
    ns = _needfix_store_module()
    return ns.update_needfix(
        repo_root(),
        needfix_id,
        title=title,
        description=description,
        scope=scope,
        kind=kind,
        severity=severity,
        tags=tags,
        scope_files=scope_files,
        scope_symbols=scope_symbols,
        evidence=evidence,
        evidence_refs=evidence_refs,
        readiness_score=readiness_score,
    )


def needfix_archive(needfix_id: str, reason: str | None = None) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.archive_needfix(repo_root(), needfix_id, reason=reason)


def needfix_restore(needfix_id: str, target_status: str = "captured") -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.restore_needfix(repo_root(), needfix_id, target_status=target_status)


def needfix_purge(needfix_id: str, audit_reason: str) -> dict[str, Any]:
    ns = _needfix_store_module()
    return ns.purge_needfix(repo_root(), needfix_id, audit_reason=audit_reason)


def needfix_count(status: str | None = None, kind: str | None = None, severity: str | None = None, breakdown: bool = False) -> "NeedfixCount | dict[str, Any]":
    """Operator-facing NeedFix count, derived at read time by default.

    Uses ``needfix_ingest.count_active`` -- the same resolved hooks and default
    filter as :func:`needfix_list` -- so the derived count and the derived list
    describe the same active set. An explicit ``status``/``kind``/``severity``
    filter is a raw field browse and returns the raw count marked
    ``derived=False``. When no ready task store can resolve the linked-card
    state the count is the raw total, marked underived (with a reason) so it is
    never mistaken for an authoritative active count. ``breakdown=True`` returns
    ``needfix_store.operator_count_breakdown``: ``{count, by_work_state, by_status}``.
    """
    if breakdown:
        return _needfix_store_module().operator_count_breakdown(repo_root(), status=status, kind=kind, severity=severity)
    if status is not None or kind is not None or severity is not None:
        ns = _needfix_store_module()
        raw = ns.count_needfix(repo_root(), status=status, kind=kind, severity=severity)
        return NeedfixCount(raw, derived=False, underived_reason=ns.RAW_FILTER_UNDERIVED_REASON)
    ni = _needfix_ingest_module()
    report = ni.count_active(repo_root())
    if report.get("count") is None:
        return NeedfixCount(
            report.get("raw_total") or 0,
            derived=False,
            underived_reason=report.get("underived_reason"),
        )
    return NeedfixCount(report["count"], derived=True, underived_reason=None)


def needfix_events(needfix_id: str, limit: int = 100) -> list[dict[str, Any]]:
    ns = _needfix_store_module()
    return ns.list_events(repo_root(), needfix_id, limit=limit)


# NF-2026-01447: convert refused ``plan_digest`` alone with "missing task_plan
# fields: runner, topic", so the manager resent the whole plan it had just
# previewed -- measured ~6 KB echoed three times on NF-2026-01452. Preview
# records the exact plan it signed, keyed by the digest it returned, and
# convert reuses it. Bounded and self-evicting: at most
# PREVIEWED_PLAN_CACHE_MAX_ENTRIES live entries, LRU-evicted, each expiring
# after PREVIEWED_PLAN_TTL_SECONDS, and never an authority -- it holds only the
# plan body, while the digest comparison in needfix_convert stays the gate.
PREVIEWED_PLAN_CACHE_MAX_ENTRIES = 32
PREVIEWED_PLAN_TTL_SECONDS = 3600.0
_previewed_plans: "OrderedDict[str, tuple[float, dict[str, Any]]]" = OrderedDict()
_previewed_plan_lock = threading.Lock()
_previewed_plan_counters: dict[str, int] = {
    "writes": 0,
    "hits": 0,
    "misses": 0,
    "evictions": 0,
    "expirations": 0,
}


def _remember_previewed_plan(digest: Any, task_plan: Any) -> None:
    """Record the exact plan one preview signed, under the digest it returned.

    A preview with no plan body (already converted, or a store that returned
    none) records nothing: an empty plan is not a plan a commit could reuse,
    and caching it would let convert claim a previewed plan it never had.
    """

    if not digest or not isinstance(task_plan, Mapping) or not task_plan:
        return
    key = str(digest)
    with _previewed_plan_lock:
        _previewed_plans.pop(key, None)
        _previewed_plans[key] = (time.monotonic(), dict(task_plan))
        _previewed_plan_counters["writes"] += 1
        while len(_previewed_plans) > PREVIEWED_PLAN_CACHE_MAX_ENTRIES:
            _previewed_plans.popitem(last=False)
            _previewed_plan_counters["evictions"] += 1


def _previewed_plan(digest: Any) -> dict[str, Any] | None:
    """The plan a preview signed under ``digest``, or None when it is not held."""

    key = str(digest or "")
    if not key:
        return None
    with _previewed_plan_lock:
        entry = _previewed_plans.get(key)
        if entry is None:
            _previewed_plan_counters["misses"] += 1
            return None
        stored_at, plan = entry
        if time.monotonic() - stored_at > PREVIEWED_PLAN_TTL_SECONDS:
            del _previewed_plans[key]
            _previewed_plan_counters["expirations"] += 1
            _previewed_plan_counters["misses"] += 1
            return None
        _previewed_plans.move_to_end(key)
        _previewed_plan_counters["hits"] += 1
        return dict(plan)


def previewed_plan_cache_stats() -> dict[str, Any]:
    """Measured state of the bounded previewed-plan cache."""

    with _previewed_plan_lock:
        return {
            "stored": len(_previewed_plans),
            "capacity": PREVIEWED_PLAN_CACHE_MAX_ENTRIES,
            "ttl_seconds": PREVIEWED_PLAN_TTL_SECONDS,
            **_previewed_plan_counters,
        }


def previewed_plan_cache_invalidate() -> int:
    """Drop every remembered plan; returns how many were held."""

    with _previewed_plan_lock:
        held = len(_previewed_plans)
        _previewed_plans.clear()
        return held


def _validation_roles_requirement(task_plan: Any) -> dict[str, Any] | None:
    """The validation roles one plan's ``work_kind`` must declare, and its gap.

    ``quality_evidence.normalize_behavioral_contract`` is the single owner of
    this contract and decides it at task creation; this reports what it will
    require so a preview that looks valid cannot fail at commit with
    ``behavioral_validation_roles_missing`` (NF-2026-01447). The required-role
    table is read from that module rather than restated here.
    """

    if not isinstance(task_plan, Mapping):
        return None
    from . import quality_evidence

    work_kind = str(task_plan.get("work_kind") or quality_evidence.WORK_KIND_GENERIC)
    required = list(
        quality_evidence._REQUIRED_BEHAVIORAL_ROLES.get(work_kind.strip().lower(), ())
    )
    declared = [
        str(role or "").strip().lower()
        for role in (task_plan.get("validation_roles") or [])
    ]
    # A combined role ("reproduction+regression") covers every role it names;
    # the splitter is the owner's, so an unknown part covers nothing here and
    # is refused by normalize_behavioral_contract below.
    covered: set[str] = set()
    for role in declared:
        try:
            covered.update(quality_evidence.validation_role_parts(role))
        except ValueError:
            continue
    requirement: dict[str, Any] = {
        "work_kind": work_kind,
        "required_roles": required,
        "declared_roles": declared,
        "missing_roles": [role for role in required if role not in covered],
        "validation_command_count": len(list(task_plan.get("validation") or [])),
    }
    try:
        _kind, roles = quality_evidence.normalize_behavioral_contract(
            work_kind,
            list(task_plan.get("validation") or []),
            task_plan.get("validation_roles"),
        )
    except ValueError as exc:
        requirement["satisfied"] = False
        requirement["refusal"] = str(exc)[:200]
        return requirement
    requirement["satisfied"] = True
    requirement["resolved_roles"] = roles
    return requirement


def needfix_preview_convert(
    needfix_id: str, *, task_plan: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Preview one conversion and remember the exact plan it signs.

    Adds ``plan_digest_accepted_alone`` -- true when :func:`needfix_convert`
    can commit from ``plan_digest`` with no plan body -- and
    ``validation_roles_requirement``, which names the roles this plan's
    ``work_kind`` must declare (``bugfix``: reproduction, regression) and
    whether the previewed plan already satisfies them. ``contract_advice`` (only
    with a previewed plan) is the advisory Source Graph and ratchet report; it is
    added after ``plan_digest`` is fixed and never changes it. ``apply_contract_advice``
    in ``task_plan`` opts in to merging high-score tests before signing (NF-2026-01791).
    """
    ns = _needfix_store_module()
    from . import card_contract_advice

    preview = card_contract_advice.preview_convert_applying_advice(
        repo_root(), ns, needfix_id, task_plan
    )
    if not isinstance(preview, dict):
        return preview
    digest = preview.get("plan_digest")
    previewed = preview.get("task_plan")
    _remember_previewed_plan(digest, previewed)
    preview["plan_digest_accepted_alone"] = (
        bool(digest) and isinstance(previewed, Mapping) and bool(previewed)
    )
    requirement = _validation_roles_requirement(previewed)
    if requirement is not None:
        preview["validation_roles_requirement"] = requirement
    if isinstance(previewed, Mapping) and previewed:
        preview["contract_advice"] = card_contract_advice.contract_advice(repo_root(), previewed)
    return preview


def needfix_convert(
    needfix_id: str,
    *,
    task_plan: dict[str, Any] | None = None,
    plan_digest: str | None = None,
    evidence: str | None = None,
) -> dict[str, Any]:
    """Explicit conversion using the existing authoritative create_task.

    ``task_plan`` must explicitly bind the workforce-selected ``runner`` and
    ``topic``; writable cards must also declare non-empty
    ``required_outputs``. Scope-derived defaults never guess either decision.
    The plan is strictly validated and overrides the scope-derived base field
    by field. Never infers ``max_live_tokens`` on the caller's behalf -- the
    created task stays uncapped unless ``task_plan`` explicitly sets it.
    Every confirmed non-idempotent
    conversion must bind to a ``plan_digest`` the matching preview
    returned, so any NeedFix drift between preview and commit
    fails closed instead of silently committing a different plan.
    ``plan_digest`` alone is sufficient: :func:`needfix_preview_convert`
    remembers the exact plan it signed under that digest and this commits that
    plan, so the body never has to be resent (NF-2026-01447). A digest this
    process no longer holds is refused with ``previewed_plan_unavailable``.
    Idempotent already-task_created retries short-circuit before this
    enforcement, preserving reconciliation without a new create.

    The store mints a deterministic ``task_id`` from the NeedFix's current
    ``reopen_generation``: ``needfix-{NF-ID}`` for the original conversion
    and ``needfix-{NF-ID}-rN`` after the Nth verified reopen of an archived
    superseded task link. When an existing terminal card already holds that
    generation's id, the store skips it and takes the next free ``-rN``.
    """
    from . import task_templates

    ns = _needfix_store_module()

    def _create_task_fn(card: dict[str, Any]) -> dict[str, Any]:
        def _require_str(key: str) -> str:
            """Extract a required non-empty string from the conversion card.

            Raises the typed ``NeedFixError`` (never a raw ``KeyError``) when
            the field is missing, not a string, or empty/whitespace-only.
            """
            value = card.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ns.NeedFixError(
                    f"conversion card is missing required field {key!r}"
                )
            return value

        return create_task(
            task_id=_require_str("task_id"),
            title=_require_str("title"),
            runner=card.get("runner", "claude"),
            topic=card.get("topic", "needfix_conversion"),
            objective=_require_str("objective"),
            acceptance=card.get("acceptance", ["Resolve the reported NeedFix"]),
            allowed_writes=card.get("allowed_writes", []),
            forbidden=card.get("forbidden"),
            required_outputs=card.get("required_outputs"),
            allow_empty_required_outputs=card.get("allow_empty_required_outputs"),
            allow_unchanged_required_outputs=card.get("allow_unchanged_required_outputs"),
            validation=card.get("validation"),
            validation_roles=card.get("validation_roles"),
            priority=card.get("priority", "normal"),
            work_kind=card.get("work_kind", "generic"),
            risk_tier=card.get("risk_tier"),
            difficulty=card.get("difficulty"),
            callback_required=card.get("callback_required", True),
            task_type=card.get("task_type", "code"),
            depends_on=card.get("depends_on"),
            read_first=card.get("read_first"),
            immutable_inputs=card.get("immutable_inputs"),
            read_only=card.get("read_only", False),
            max_live_tokens=card.get("max_live_tokens"),
            skill_task_family=card.get("skill_task_family"),
            custom_template_escape=task_templates.AUDITED_CUSTOM_ESCAPE,
            evidence=evidence,
        )

    def _task_card_builder(needfix_snapshot: dict[str, Any]) -> dict[str, Any]:
        if plan_digest is None:
            raise ns.NeedFixError(
                "plan_digest is required to bind a confirmed conversion to "
                "the previewed plan; re-preview before committing"
            )
        plan = task_plan
        if plan is None:
            # NF-2026-01447: ``plan_digest`` alone commits the exact plan the
            # matching preview signed, so a manager never resends the body it
            # just received (measured ~6 KB echoed three times on
            # NF-2026-01452, because this refused with "missing task_plan
            # fields: runner, topic"). Nothing is reconstructed or guessed: a
            # digest this process no longer holds is refused outright, and the
            # digest re-check below is unchanged, so NeedFix drift between
            # preview and commit still fails closed.
            plan = _previewed_plan(plan_digest)
            if plan is None:
                raise ns.NeedFixError(
                    "previewed_plan_unavailable: no previewed plan is held for "
                    f"plan_digest={str(plan_digest)[:16]}; call "
                    "needfix_preview_convert again, or pass task_plan explicitly"
                )
        card = ns.normalize_task_plan(needfix_snapshot, plan)
        actual_digest = ns.plan_digest(card)
        if actual_digest != plan_digest:
            raise ns.NeedFixConflictError(
                "task_plan digest mismatch -- the previewed plan no longer "
                "matches the current NeedFix state; re-preview before committing"
            )
        return card

    return ns.convert_needfix(
        repo_root(), needfix_id, _create_task_fn, task_card_builder=_task_card_builder
    )


def _canonical_task(task_id: str) -> dict[str, Any] | None:
    return task_store.get_task(repo_root(), task_id)


_INTEGRATED_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_INTEGRATED_COMMIT_GIT_TIMEOUT_SECONDS = 15


def _verify_integrated_commit(root: Path, commit: str) -> str | None:
    """Return the full 40-hex oid for ``commit`` iff it names a real commit
    reachable from HEAD in the repository at ``root``; otherwise ``None``.

    Rejects anything that is not a bare hex short/full sha *before* running
    git, so a value like ``--output=x`` can never be parsed as an option.
    Never raises: a missing git binary, a timeout, or an OSError all resolve
    to ``None`` -- this is a verifier, not a diagnostic.
    """
    candidate = str(commit or "").strip()
    if not _INTEGRATED_COMMIT_RE.match(candidate):
        return None
    try:
        resolved = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
            capture_output=True,
            timeout=_INTEGRATED_COMMIT_GIT_TIMEOUT_SECONDS,
            check=False,
        )
        if resolved.returncode != 0:
            return None
        oid = resolved.stdout.decode("utf-8").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", oid):
            return None
        ancestry = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", oid, "HEAD"],
            capture_output=True,
            timeout=_INTEGRATED_COMMIT_GIT_TIMEOUT_SECONDS,
            check=False,
        )
        if ancestry.returncode != 0:
            return None
        return oid
    except (OSError, subprocess.SubprocessError):
        return None


def needfix_link_existing_task(
    needfix_id: str, existing_task_id: str, integrated_commit: str = ""
) -> dict[str, Any]:
    """Explicit manager-only link of a NeedFix to an already-existing,
    same-repository canonical task that is manager-accepted and finished."""
    ns = _needfix_store_module()
    root = repo_root()

    return ns.link_existing_task(
        root,
        needfix_id,
        existing_task_id,
        _canonical_task,
        task_store.canonical_status,
        integrated_commit=integrated_commit,
        verify_commit_fn=lambda commit: _verify_integrated_commit(root, commit),
    )


def needfix_recover_conversion_claim(
    needfix_id: str,
    *,
    expected_updated_at: str,
    expected_conversion_claim_id: str,
    reason: str,
    minimum_age_seconds: int = 300,
) -> dict[str, Any]:
    """Manager-facing guarded recovery for a stale conversion/link claim."""
    ns = _needfix_store_module()
    return ns.recover_interrupted_conversion_claim(
        repo_root(),
        needfix_id,
        expected_updated_at=expected_updated_at,
        expected_conversion_claim_id=expected_conversion_claim_id,
        reason=reason,
        minimum_age_seconds=minimum_age_seconds,
    )


def needfix_reopen_superseded_task_link(
    needfix_id: str, reason: str
) -> dict[str, Any]:
    """Manager-only reconciliation of an archived superseded task link.

    Each verified reopen increments the store's ``reopen_generation`` so a
    later conversion mints a deterministic ``-rN`` successor task_id.
    """
    ns = _needfix_store_module()

    return ns.reopen_superseded_task_link(
        repo_root(),
        needfix_id,
        get_task_fn=_canonical_task,
        canonical_status_fn=task_store.canonical_status,
        reason=reason,
    )


# --- Roadmap manager API (durable layer between NeedFix and Task DAG) ---


def _roadmap_store_module():
    from . import roadmap_store

    return roadmap_store


def roadmap_list(
    status: str | None = None,
    include_archived: bool = False,
    limit: int = 100,
    offset: int = 0,
    query: str = "",
) -> list[dict[str, Any]]:
    def page(page_limit: int, page_offset: int) -> list[dict[str, Any]]:
        return _roadmap_store_module().list_items(repo_root(), status=status, include_archived=include_archived, limit=page_limit, offset=page_offset)
    return _needfix_store_module().query_paged(page, query=query, limit=limit, offset=offset)


def roadmap_show(roadmap_id: str) -> dict[str, Any]:
    return _roadmap_store_module().get_item(repo_root(), roadmap_id)


def roadmap_events(roadmap_id: str, limit: int = 100) -> list[dict[str, Any]]:
    return _roadmap_store_module().list_events(
        repo_root(), roadmap_id, limit=limit
    )


def roadmap_add(
    title: str,
    outcome: str,
    *,
    priority: str = "medium",
    milestone: str = "",
    acceptance: list[str] | None = None,
    needfix_ids: list[str] | None = None,
    depends_on: list[str] | None = None,
    provenance: dict[str, Any] | None = None,
    evidence_refs: list[str] | None = None,
) -> dict[str, Any]:
    """Create a proposed roadmap outcome without creating or launching tasks.

    Any linked NeedFix must already be manager-accepted or further along its
    audited lifecycle. Captured hypotheses cannot silently become roadmap
    commitments.
    """
    roadmap_ns = _roadmap_store_module()
    needfix_ns = _needfix_store_module()
    normalized_needfix = list(dict.fromkeys(needfix_ids or []))
    allowed_needfix_statuses = {
        "accepted",
        "task_planned",
        "task_created",
        "resolved",
    }
    for needfix_id in normalized_needfix:
        item = needfix_ns.get_needfix(repo_root(), needfix_id)
        if item["status"] not in allowed_needfix_statuses:
            raise roadmap_ns.RoadmapConflictError(
                f"roadmap requires accepted NeedFix authority: "
                f"{needfix_id} status={item['status']!r}"
            )
    manager_provenance = dict(provenance or {})
    manager_provenance.setdefault("origin", "manager_roadmap_add")
    manager_provenance["verified"] = True
    return roadmap_ns.add_item(
        repo_root(),
        title=title,
        outcome=outcome,
        priority=priority,
        milestone=milestone,
        acceptance=acceptance,
        needfix_ids=normalized_needfix,
        depends_on=depends_on,
        provenance=manager_provenance,
        evidence_refs=evidence_refs,
    )


def roadmap_transition(
    roadmap_id: str, target_status: str, *, reason: str,
    lost_task_commits: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    roadmap_ns = _roadmap_store_module()
    current = roadmap_ns.get_item(repo_root(), roadmap_id)
    if lost_task_commits and target_status != "completed":
        raise roadmap_ns.RoadmapValidationError("lost_task_commits requires target_status=completed")
    if target_status == "completed":
        if not current["acceptance"]:
            raise roadmap_ns.RoadmapConflictError(
                "roadmap completion requires explicit acceptance criteria"
            )
        cards = {t: task_store.get_task(repo_root(), t) for t in current["task_ids"]}
        if lost_task_commits:
            roadmap_ns.record_lost_task_evidence(
                repo_root(), roadmap_id, current["task_ids"], cards, lost_task_commits,
                lambda c: _verify_integrated_commit(repo_root(), c))
        unfinished: list[str] = []
        missing: list[str] = []
        for task_id, status, outcome in roadmap_ns.linked_task_outcomes(
            repo_root(), current["task_ids"], cards, task_store.canonical_status,
            get_card=lambda tid: task_store.get_task(repo_root(), tid),
        ):
            if outcome != "finished":
                (missing if cards[task_id] is None else unfinished).append(
                    f"{task_id} ({status})" if "->" in status else task_id
                )
        if missing or unfinished:
            raise roadmap_ns.RoadmapConflictError(
                "roadmap completion blocked by task authority: "
                f"missing={missing!r} unfinished={unfinished!r}"
            )
        if not current["task_ids"] and not current["evidence_refs"]:
            raise roadmap_ns.RoadmapConflictError(
                "roadmap completion requires linked task evidence or evidence_refs"
            )
    return roadmap_ns.transition_item(
        repo_root(), roadmap_id, target_status, reason=reason
    )


def roadmap_link_task(roadmap_id: str, task_id: str) -> dict[str, Any]:
    roadmap_ns = _roadmap_store_module()
    if task_store.get_task(repo_root(), task_id) is None:
        raise roadmap_ns.RoadmapNotFoundError(f"task not found: {task_id}")
    return roadmap_ns.link_task(repo_root(), roadmap_id, task_id)


def roadmap_snapshot(
    *,
    limit: int = 200,
    include_archived: bool = False,
    task_cards_snapshot: Sequence[Mapping[str, Any]] | None = None,
    task_cards_snapshot_complete: bool = False,
) -> dict[str, Any]:
    """Return bounded roadmap truth joined to canonical task lifecycle."""
    root = repo_root()
    items = _roadmap_store_module().list_items(
        root,
        status=None,
        include_archived=include_archived,
        limit=limit,
        offset=0,
    )
    status_counts = _roadmap_store_module().count_items_by_status(
        root, include_archived=include_archived
    )
    total = sum(status_counts.values())
    task_cards_by_id = {
        str(card.get("task_id") or ""): card
        for card in task_cards_snapshot or ()
        if card.get("task_id")
    }
    fetched_cards: dict[str, Mapping[str, Any]] = {}
    if not task_cards_snapshot_complete:
        missing_ids = [
            task_id
            for item in items
            for task_id in item["task_ids"]
            if task_id not in task_cards_by_id
        ]
        if missing_ids:
            fetched_cards = task_store.get_tasks(root, missing_ids)
    # Linked id -> live card, or None when no live card exists.
    cards: dict[str, Mapping[str, Any] | None] = {
        task_id: task_cards_by_id.get(task_id, fetched_cards.get(task_id))
        for item in items
        for task_id in item["task_ids"]
    }
    resolved = {
        task_id: (status, outcome)
        for task_id, status, outcome in _roadmap_store_module().linked_task_outcomes(
            root, list(cards), cards, task_store.canonical_status,
            get_card=lambda tid: task_store.get_task(root, tid),
        )
    }
    rows: list[dict[str, Any]] = []
    for item in items:
        tasks = [{"task_id": t, "status": resolved[t][0]} for t in item["task_ids"]]
        accepted = sum(resolved[t][1] == "finished" for t in item["task_ids"])
        missing = sum(task["status"] == "missing" for task in tasks)
        dependency_blockers = [
            dependency
            for dependency in item["depends_on"]
            if _roadmap_store_module().get_item(root, dependency)["status"]
            != "completed"
        ]
        rows.append(
            {
                **item,
                "tasks": tasks,
                "linked_total": len(tasks),
                "accepted": accepted,
                "unresolved": len(tasks) - accepted - missing,
                "missing": missing,
                "progress_unmeasurable": bool(tasks) and not accepted and not any(
                    c and not c.get("archived_at") for c in map(cards.get, item["task_ids"])),
                "dependency_blockers": dependency_blockers,
                "dependency_ready": not dependency_blockers,
            }
        )
    return {
        "schema_id": "aiworkhub.roadmap_snapshot.v1",
        "available": True,
        "total": total,
        "active": sum(
            count
            for status, count in status_counts.items()
            if status not in {"completed", "archived"}
        ),
        "status_counts": status_counts,
        "items": rows,
        "truncated": total > len(rows),
    }


# --- Exact wave-goal successor bindings (card-authoritative, write-gated) ---
#
# ``create_task`` stores the caller's exact ``wave_goal_binding`` on the card,
# plus one ``wave_goal_binding_pending`` task event, in the SAME transaction as
# the card and before any Roadmap write. The Roadmap projection then runs only
# through ``roadmap_store.bind_goal_successor``, and its verdict is appended
# exactly once as ``wave_goal_binding_applied`` / ``_refused``. A failure in
# between leaves the durable card binding pending; the reconciler repairs only
# those cards, found through the task-event index rather than a card scan.

_WAVE_GOAL_BINDING_KEYS = ("roadmap_id", "goal_id", "predecessor_task_id")
_WAVE_GOAL_BINDING_PENDING_EVENT = "wave_goal_binding_pending"
_WAVE_GOAL_BINDING_VERDICT_EVENTS = (
    "wave_goal_binding_applied",
    "wave_goal_binding_refused",
)


def _normalize_wave_goal_binding(
    value: Any, successor_task_id: str
) -> tuple[dict[str, str] | None, str]:
    """Return the exact optional binding, or the refusal code for it.

    The three identities are taken byte-for-byte: an extra, missing or
    non-string field is refused rather than ignored, coerced or guessed.
    """

    if value is None:
        return None, ""
    if not isinstance(value, Mapping) or set(value) != set(_WAVE_GOAL_BINDING_KEYS):
        return None, "invalid_wave_goal_binding:keys"
    roadmap_ns = _roadmap_store_module()
    patterns = (roadmap_ns.ROADMAP_ID_RE, roadmap_ns.WAVE_GOAL_ID_RE, _TASK_ID_RE)
    binding: dict[str, str] = {}
    for key, pattern in zip(_WAVE_GOAL_BINDING_KEYS, patterns):
        raw = value[key]
        if not isinstance(raw, str) or not pattern.fullmatch(raw):
            return None, f"invalid_wave_goal_binding:{key}"
        binding[key] = raw
    if binding["predecessor_task_id"] == successor_task_id:
        return None, "invalid_wave_goal_binding:self_succession"
    return binding, ""


def _wave_goal_binding_preflight_refusal(
    binding: Mapping[str, str], successor_task_id: str
) -> dict[str, Any] | None:
    """The create refusal for a binding that cannot apply, decided before writing."""

    try:
        verdict = _roadmap_store_module().goal_successor_preflight(
            repo_root(), successor_task_id=successor_task_id, **binding
        )
    except Exception as exc:  # noqa: BLE001 -- an unverifiable binding fails closed
        verdict = {"state": "refused", "reason": f"unverifiable:{type(exc).__name__}"}
    if verdict.get("state") != "refused":
        return None
    reason = str(verdict.get("reason") or "refused")
    result = _lifecycle_error(f"wave_goal_binding_refused:{reason}", 2)
    result["wave_goal_binding"] = {**binding, "state": "refused", "reason": reason}
    result["contract_hint"] = (
        "wave_goal_binding names an in_progress Roadmap wave of this repository, "
        "one of its goal ids, and that goal's single current task in this "
        "repository's task store; nothing is inferred from titles or prose"
    )
    return result


def _wave_goal_binding_verdict(
    conn: sqlite3.Connection, task_id: str
) -> dict[str, str] | None:
    """The one recorded verdict for a card's binding, or None while pending."""

    row = conn.execute(
        "SELECT event, payload_json FROM task_events WHERE task_id=? "
        "AND event IN (?,?) ORDER BY event_id LIMIT 1",
        (task_id, *_WAVE_GOAL_BINDING_VERDICT_EVENTS),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        payload = {}
    recorded = payload if isinstance(payload, dict) else {}
    return {
        "state": str(row["event"]).rsplit("_", 1)[-1],
        "reason": str(recorded.get("reason") or ""),
        "roadmap_state": str(recorded.get("roadmap_state") or ""),
    }


def pending_wave_goal_bindings(root: str | Path, *, limit: int = 16) -> dict[str, Any]:
    """Side-effect-free, index-bounded ids of cards whose binding has no verdict.

    Only a card that durably declared a binding carries the pending event, so
    answering never loads an unrelated historical card.
    """

    bounded = max(1, min(int(limit), 100))
    conn = sqlite_readonly.connect_readonly(callback_store.resolve_db_path(Path(root)))
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT pending.task_id FROM task_events AS pending WHERE pending.event=? "
            "AND EXISTS (SELECT 1 FROM tasks WHERE tasks.task_id=pending.task_id) "
            "AND NOT EXISTS (SELECT 1 FROM task_events AS verdict "
            "WHERE verdict.task_id=pending.task_id AND verdict.event IN (?,?)) "
            "ORDER BY pending.event_id LIMIT ?",
            (
                _WAVE_GOAL_BINDING_PENDING_EVENT,
                *_WAVE_GOAL_BINDING_VERDICT_EVENTS,
                bounded + 1,
            ),
        ).fetchall()
    finally:
        conn.close()
    task_ids = list(dict.fromkeys(str(row["task_id"]) for row in rows))
    return {"task_ids": task_ids[:bounded], "truncated": len(task_ids) > bounded}


def apply_wave_goal_binding(root: str | Path, task_id: str) -> dict[str, Any]:
    """Project one card's durable exact binding onto its Roadmap wave goal.

    The canonical card is the only authority and its stored binding is applied
    as written. The verdict is appended once as a task event and never written
    back into ``card_json``, so no lifecycle compare-and-set is disturbed. A
    Roadmap or store failure records nothing: the binding stays ``pending`` for
    the next pass, and a retry of an applied binding converges on the Roadmap's
    ``already_applied`` without a second Roadmap event. Every write stays behind
    ``AIWORKHUB_ALLOW_WRITES=1``.
    """

    root = Path(root)
    receipt: dict[str, Any] = {"task_id": task_id}
    try:
        card = task_store.get_task(root, task_id)
        if card is None:
            return {**receipt, "state": "absent"}
        binding, error = _normalize_wave_goal_binding(
            card.get("wave_goal_binding"), task_id
        )
        if binding is None and not error:
            # Only a pending marker without the durable card field gets here;
            # it can never apply, so it is refused once instead of rescanned.
            error = "invalid_wave_goal_binding:absent"
        receipt.update(binding or {})
        db_path = callback_store.resolve_db_path(root)
        reader = sqlite_readonly.connect_readonly(db_path)
        try:
            reader.row_factory = sqlite3.Row
            recorded = _wave_goal_binding_verdict(reader, task_id)
        finally:
            reader.close()
    except Exception as exc:  # noqa: BLE001 -- an unreadable store is not a verdict
        reason = f"task_store_unavailable:{type(exc).__name__}"
        return {**receipt, "state": "pending", "reason": reason}
    if recorded is not None:
        return {**receipt, **recorded}
    if not writes_allowed():
        return {**receipt, "state": "pending", "reason": "writes_disabled"}
    outcome: Mapping[str, Any] = {"state": "refused", "reason": error}
    if binding is not None:
        try:
            outcome = _roadmap_store_module().bind_goal_successor(
                root, successor_task_id=task_id, **binding
            )
        except Exception as exc:  # noqa: BLE001 -- the durable card binding is the retry authority
            reason = f"roadmap_unavailable:{type(exc).__name__}"
            return {**receipt, "state": "pending", "reason": reason}
    roadmap_state = str(outcome.get("state") or "")
    verdict = {
        "state": "applied" if roadmap_state in {"applied", "already_applied"} else "refused",
        "reason": str(outcome.get("reason") or ""),
        "roadmap_state": roadmap_state,
    }
    try:
        conn = callback_store.open_db(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            prior = _wave_goal_binding_verdict(conn, task_id)
            if prior is None:
                conn.execute(
                    "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (
                        task_id,
                        f"wave_goal_binding_{verdict['state']}",
                        CODEX_RUNNER,
                        json.dumps({**receipt, **verdict}, ensure_ascii=False, sort_keys=True),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 -- a retry converges on already_applied
        reason = f"verdict_unrecorded:{type(exc).__name__}"
        return {**receipt, "state": "pending", "reason": reason, "roadmap_state": roadmap_state}
    return {**receipt, **(prior or verdict)}
