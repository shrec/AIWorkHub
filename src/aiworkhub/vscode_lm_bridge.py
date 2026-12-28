"""Secure spool contract for VS Code-hosted language-model workers.

The VS Code extension is the only process that can use ``vscode.lm`` and the
user's already-authorized editor model providers.  The Python Task MCP runtime
therefore exchanges bounded request/result documents with that extension via
an owner-only host spool.  Durable task state remains repository-local; this
spool is runtime-only and contains no provider credential.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from . import reasoning_policy, repository_state
from .runtime_adapters import (  # the ONE editor model vocabulary declaration
    EDITOR_REQUESTED_MODEL_RE,
    GLM_COLD_START_FALLBACK_MODEL,
    _derive_reasoning_request,
    discover_callable_model_names,
)
from .source_graph import SOURCE_GRAPH_MODES
from .platform_io import (
    atomic_replace,
    chmod_fd,
    chmod_path,
    posix_path_modes_supported,
    stat_owned_by_current_user,
)


REQUEST_SCHEMA_ID = "aiworkhub.vscode_lm.request.v1"
HOST_SCHEMA_ID = "aiworkhub.vscode_lm.host.v1"
RESPONSE_SCHEMA_ID = "aiworkhub.vscode_lm.response.v1"
EDIT_RESPONSE_SCHEMA_ID_V1 = "aiworkhub.vscode_lm.edit_response.v1"
EDIT_RESPONSE_SCHEMA_ID_V2 = "aiworkhub.vscode_lm.edit_response.v2"
EDIT_RESPONSE_SCHEMA_ID = "aiworkhub.vscode_lm.semantic_edit_response.v3"
PROGRESS_RECEIPT_SCHEMA_ID = "aiworkhub.vscode_lm.progress_receipt.v1"
CANCEL_DECISION_SCHEMA_ID = RESPONSE_SCHEMA_ID
BRIDGE_REQUEST_METADATA_SCHEMA_ID = "aiworkhub.vscode_lm.bridge_request_metadata.v1"
MODEL_CONTEXT_SCHEMA_ID = "aiworkhub.vscode_lm.model_context.v1"
PROGRESS_PHASES: tuple[str, ...] = (
    "request_accepted",
    "provider_response",
    "tool_turn",
    "final_edit",
    "terminal_error",
)
MAX_PROGRESS_BYTES = 4096
MAX_CANCEL_DECISION_BYTES = 4096
TERMINAL_DECISION_READ_MAX_ATTEMPTS = 3
TERMINAL_DECISION_READ_RETRY_SECONDS = 0.01
BRIDGE_ROOT_ENV = "AIWORKHUB_VSCODE_LM_BRIDGE_ROOT"
DEFAULT_ROOT_REL = Path(".aiworkhub") / "vscode_lm_bridge"
HOST_TTL_SECONDS = 45
HOST_PRUNE_SECONDS = 24 * 3600
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_PROMPT_BYTES = 6 * 1024 * 1024
ATOMIC_JSON_MAX_ATTEMPTS = 2
_REQUEST_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_REPO_ID_RE = re.compile(r"^repo_[a-f0-9]{32}$")
_CANCEL_TOKEN_RE = re.compile(r"^[a-f0-9]{64}$")
_CONTEXT_RECEIPT_PREFIX = "PROJECT_CONTEXT_RECEIPT:"
SOURCE_GRAPH_WORKFLOW_STAGES: tuple[str, ...] = (
    "orientation", "implementation", "validation", "review", "rework", "unspecified",
)
EDITOR_MODEL_ALIASES: dict[str, tuple[str, ...]] = {
    "deepseek-v4-pro": (
        "deepseek-v4-pro",
        "deepseek-v4",
        "deepseek-chat",
        "deepseek/deepseek-v4-pro",
        "deepseek.deepseek-v4-pro",
    ),
    "deepseek-v4-flash": (
        "deepseek-v4-flash",
        "deepseek-reasoner",
        "deepseek/deepseek-v4-flash",
        "deepseek.deepseek-v4-flash",
    ),
    "glm-5.2": (
        "glm-5.2",
        "glm-5_2",
        "z-ai/glm-5.2",
        "zhipu/glm-5.2",
    ),
    "claude-sonnet-current": (
        "claude-sonnet-current",
        "claude-3.5-sonnet",
        "claude-3-5-sonnet",
        "claude-3.7-sonnet",
        "claude-3-7-sonnet",
        "claude-sonnet-4",
        "claude-4-sonnet",
        "anthropic/claude-sonnet-4",
    ),
}


class BridgeError(RuntimeError):
    pass


class ProgressReadTransientError(BridgeError):
    """A progress sidecar read failed in a way that permits one bounded retry."""


class TerminalDecisionTransientError(BridgeError):
    """A terminal decision exists but may still be a just-created legacy file."""


def _progress_read_transient_error(
    operation: str, exc: OSError,
) -> ProgressReadTransientError:
    details = [
        "bridge_progress_read_transient",
        f"operation={operation}",
        f"type={type(exc).__name__}",
    ]
    if exc.errno is not None:
        details.append(f"errno={exc.errno}")
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        details.append(f"winerror={winerror}")
    return ProgressReadTransientError(":".join(details))


ProgressFileSignature = tuple[int, int, int, int]


def progress_file_signature(metadata: os.stat_result) -> ProgressFileSignature:
    return (
        int(metadata.st_dev),
        int(metadata.st_ino),
        int(metadata.st_mtime_ns),
        int(metadata.st_size),
    )


class ProgressReceiptSecurityError(BridgeError):
    """Fail-closed progress validation with a bounded, path-free receipt."""

    def __init__(
        self,
        invariant: str,
        validation_phase: str,
        *,
        observed_sequence: int | None = None,
    ) -> None:
        super().__init__(invariant)
        self.receipt = {
            "schema_id": "aiworkhub.vscode_lm.progress_security_failure.v1",
            "validation_phase": validation_phase,
            "invariant": invariant,
            "observed_sequence": observed_sequence,
        }


@dataclass(frozen=True, slots=True)
class BridgeRequest:
    request_id: str
    repo_id: str
    request_path: Path
    response_path: Path
    worker_spec_path: Path
    cancel_path: Path
    cancel_token: str
    # Launch-time effort receipt, not part of persisted bridge metadata.
    reasoning_receipt: dict[str, Any] | None = field(default=None, compare=False)


def bridge_request_metadata(request: BridgeRequest) -> dict[str, str]:
    """Return the exact secret-bearing bridge receipt persisted by the manager."""
    return {
        "schema_id": BRIDGE_REQUEST_METADATA_SCHEMA_ID,
        "request_id": request.request_id,
        "repo_id": request.repo_id,
        "request_path": str(request.request_path),
        "response_path": str(request.response_path),
        "worker_spec_path": str(request.worker_spec_path),
        "cancel_path": str(request.cancel_path),
        "cancel_token": request.cancel_token,
    }


def bridge_request_from_metadata(
    value: Any,
    *,
    expected_request_id: str,
) -> BridgeRequest:
    """Rebuild a bridge request only from a path- and identity-bound receipt."""
    if not isinstance(value, dict) or value.get("schema_id") != BRIDGE_REQUEST_METADATA_SCHEMA_ID:
        raise BridgeError("bridge_request_metadata_schema_mismatch")
    request_id = str(value.get("request_id") or "")
    repo_id = str(value.get("repo_id") or "")
    cancel_token = str(value.get("cancel_token") or "")
    if request_id != expected_request_id or not _REQUEST_ID_RE.fullmatch(request_id):
        raise BridgeError("bridge_request_metadata_request_id_mismatch")
    if not _REPO_ID_RE.fullmatch(repo_id):
        raise BridgeError("bridge_request_metadata_repo_id_invalid")
    if not _CANCEL_TOKEN_RE.fullmatch(cancel_token):
        raise BridgeError("bridge_request_metadata_cancel_token_invalid")
    request_path = Path(str(value.get("request_path") or "")).resolve(strict=False)
    response_path = Path(str(value.get("response_path") or "")).resolve(strict=False)
    worker_spec_path = Path(str(value.get("worker_spec_path") or "")).resolve(
        strict=False
    )
    cancel_path = Path(str(value.get("cancel_path") or "")).resolve(strict=False)
    expected_request_path = (
        bridge_root() / "requests" / repo_id / f"{request_id}.json"
    ).resolve(strict=False)
    if request_path != expected_request_path:
        raise BridgeError("bridge_request_metadata_request_path_mismatch")
    workspace_home = worker_spec_path.parent
    if (
        workspace_home.name != "home"
        or workspace_home.parent.name != request_id
        or worker_spec_path.name != ".aiworkhub_vscode_lm_worker.json"
    ):
        raise BridgeError("bridge_request_metadata_workspace_mismatch")
    expected_response_path = (
        workspace_home / ".aiworkhub_vscode_lm_response.json"
    ).resolve(strict=False)
    if response_path != expected_response_path or cancel_path != expected_response_path:
        raise BridgeError("bridge_request_metadata_decision_path_mismatch")
    return BridgeRequest(
        request_id=request_id,
        repo_id=repo_id,
        request_path=request_path,
        response_path=response_path,
        worker_spec_path=worker_spec_path,
        cancel_path=cancel_path,
        cancel_token=cancel_token,
    )


def bridge_root() -> Path:
    override = os.environ.get(BRIDGE_ROOT_ENV, "").strip()
    root = Path(override).expanduser() if override else Path.home() / DEFAULT_ROOT_REL
    return root.resolve(strict=False)


# NF-2026-02066: ``inspect_repository`` costs ~2 s per call on Windows
# (pathlib.resolve), and bridge_readiness asked for the same repo_id six times
# per dashboard snapshot.  The id is memoized per root under a stat
# fingerprint of the root, hub directory and manifest (same shape as the
# task_store readiness memo, NF-2026-02059); any fingerprint change, a stat
# failure, a new ``inspect_repository`` callable or an expired entry runs the
# full identity verification again.  Failures are never memoized.
REPO_ID_MEMO_TTL_SECONDS = 60.0
_REPO_ID_MEMO_MAX_ENTRIES = 32
_REPO_ID_MEMO_LOCK = threading.Lock()
_REPO_ID_MEMO: "OrderedDict[str, tuple[float, tuple[Any, ...], str]]" = OrderedDict()


def reset_repo_id_memo() -> None:
    """Drop every memoized repo_id (tests and explicit refresh)."""

    with _REPO_ID_MEMO_LOCK:
        _REPO_ID_MEMO.clear()


def _repo_id_fingerprint(repo: Path) -> tuple[Any, ...] | None:
    parts: list[Any] = [repository_state.inspect_repository]
    for path in (
        repo,
        repo / repository_state.HUB_DIRNAME,
        repo / repository_state.PROJECT_MANIFEST_REL,
    ):
        try:
            info = os.lstat(path)
        except (OSError, ValueError):
            return None
        parts.append(
            (
                info.st_mode,
                info.st_ino,
                info.st_dev,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
        )
    # inspect_repository also escape/type-checks every hub child: one swapped
    # for a symlink or a non-directory must run the verification again.
    hub = repo / repository_state.HUB_DIRNAME
    for rel in (
        *repository_state.DURABLE_LAYOUT.values(),
        repository_state.RUNTIME_DIRNAME,
    ):
        try:
            child = os.lstat(hub / rel)
        except (OSError, ValueError):
            parts.append(None)
            continue
        parts.append((child.st_mode, child.st_ino, child.st_dev))
    return tuple(parts)


def _repo_id_uncached(repo: Path) -> str:
    state = repository_state.inspect_repository(repo)
    return state.manifest.repo_id


def _repo_id(repo: Path) -> str:
    try:
        key = os.path.abspath(os.fspath(repo))
    except (TypeError, ValueError):
        return _repo_id_uncached(repo)
    before = _repo_id_fingerprint(Path(key))
    if before is None:
        return _repo_id_uncached(repo)
    now = time.monotonic()
    with _REPO_ID_MEMO_LOCK:
        entry = _REPO_ID_MEMO.get(key)
    if entry is not None:
        stored_at, fingerprint, repo_id = entry
        if fingerprint == before and now - stored_at < REPO_ID_MEMO_TTL_SECONDS:
            return repo_id
    repo_id = _repo_id_uncached(repo)
    # Memoize only when nothing changed while the verification ran.
    if _repo_id_fingerprint(Path(key)) == before:
        with _REPO_ID_MEMO_LOCK:
            _REPO_ID_MEMO[key] = (now, before, repo_id)
            _REPO_ID_MEMO.move_to_end(key)
            while len(_REPO_ID_MEMO) > _REPO_ID_MEMO_MAX_ENTRIES:
                _REPO_ID_MEMO.popitem(last=False)
    return repo_id


def discover_editor_models(reported: Iterable[Any]) -> list[str]:
    """Callable model names from a raw ``selectChatModels`` report.

    Thin wrapper over the single editor model vocabulary so every Python
    consumer of a raw editor report goes through one discovery implementation.
    """

    return discover_callable_model_names(reported)


def resolve_editor_model_alias(model: str | None, observed_models: Iterable[str]) -> str | None:
    """Resolve one requested model only to an editor-observed same-provider alias.

    The requested name and every observed candidate are held to the shared
    requested-name regex, so a malformed entry can never resolve. A model the
    editor never reported resolves to ``None`` (the caller then refuses it by
    name), never to an unreported guess.
    """
    if model is None:
        return None
    requested = str(model).strip()
    observed = [
        str(value).strip()
        for value in observed_models
        if str(value).strip() and EDITOR_REQUESTED_MODEL_RE.fullmatch(str(value).strip())
    ]
    if requested in observed:
        return requested
    aliases = EDITOR_MODEL_ALIASES.get(requested, (requested,))
    for alias in aliases:
        if alias in observed:
            return alias
    return None


def _owner_only_claim_exists(path: Path) -> bool:
    """Return true only for a secure consumer claim of ``path``."""
    try:
        candidates = list(path.parent.glob(f"{path.name}.claim-*"))
    except OSError:
        return False
    for candidate in candidates[:32]:
        try:
            claim_stat = candidate.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(claim_stat.st_mode):
            continue
        if not stat_owned_by_current_user(claim_stat):
            continue
        if posix_path_modes_supported() and stat.S_IMODE(claim_stat.st_mode) != 0o600:
            continue
        return True
    return False


def _atomic_json(
    path: Path,
    payload: dict[str, Any],
    *,
    allow_owner_claim_move: bool = False,
) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if len(encoded) > MAX_REQUEST_BYTES:
        raise BridgeError("bridge_document_too_large")
    for attempt in range(ATOMIC_JSON_MAX_ATTEMPTS):
        try:
            _atomic_json_once(
                path,
                encoded,
                allow_owner_claim_move=allow_owner_claim_move,
            )
            return
        except FileNotFoundError:
            # A bridge-host cleanup may remove an empty repo spool between
            # mkdir/mkstemp/replace. Re-provision once from scratch; never
            # retry permission, identity, ownership or mode failures.
            if attempt + 1 >= ATOMIC_JSON_MAX_ATTEMPTS:
                raise


def _atomic_json_once(
    path: Path,
    encoded: bytes,
    *,
    allow_owner_claim_move: bool,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Some secure validation sandboxes deny chmod/fchmod syscalls even when
    # the freshly-created object already has the required owner-only mode.
    # Avoid the redundant syscall, but still fail closed for a broader mode.
    if (
        posix_path_modes_supported()
        and path.parent.stat().st_mode & 0o777 != 0o700
    ):
        chmod_path(path.parent, 0o700)
    parent_stat = os.stat(path.parent)
    parent_dev, parent_ino = parent_stat.st_dev, parent_stat.st_ino
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        # Fail closed if the parent directory identity changed between the
        # mode check above and this descriptor's creation (swap/TOCTOU).
        current_parent_stat = os.stat(path.parent)
        if (
            current_parent_stat.st_dev != parent_dev
            or current_parent_stat.st_ino != parent_ino
        ):
            raise BridgeError("bridge_parent_identity_changed")
        if (
            posix_path_modes_supported()
            and os.fstat(fd).st_mode & 0o777 != 0o600
        ):
            chmod_fd(fd, 0o600)
        with os.fdopen(fd, "wb", closefd=False) as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        temp_stat = os.fstat(fd)
        if posix_path_modes_supported() and stat.S_IMODE(temp_stat.st_mode) != 0o600:
            raise BridgeError("bridge_temp_mode_insecure")
        if not stat_owned_by_current_user(temp_stat):
            raise BridgeError("bridge_temp_owner_mismatch")
        current_parent_stat = os.stat(path.parent)
        if (
            current_parent_stat.st_dev != parent_dev
            or current_parent_stat.st_ino != parent_ino
        ):
            raise BridgeError("bridge_parent_identity_changed")
        # Windows refuses to replace a file while this process still holds
        # the mkstemp handle open (WinError 32).  POSIX permits it, which hid
        # the bug in the original implementation.
        os.close(fd)
        fd = -1
        atomic_replace(tmp_name, path)
        # Re-open the final path by descriptor (never by re-stat-ing the
        # path) for handle-bound verification, eliminating a path-based
        # chmod TOCTOU window after replacement. O_NOFOLLOW fails closed on
        # a symlink swapped in during the race.
        nofollow_flag = getattr(os, "O_NOFOLLOW", 0)
        open_flags = os.O_RDONLY | nofollow_flag
        try:
            if not nofollow_flag:
                preopen_stat = os.lstat(path)
                reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                if stat.S_ISLNK(preopen_stat.st_mode) or (
                    getattr(preopen_stat, "st_file_attributes", 0) & reparse_flag
                ):
                    raise BridgeError("bridge_final_path_reparse_point")
            verify_fd = os.open(path, open_flags)
        except FileNotFoundError:
            # Request files are published by rename and may be claimed by the
            # trusted extension host immediately. Accept only its owner-only
            # regular `.claim-*` rename; generic atomic documents remain
            # strict and a missing target still fails closed.
            if allow_owner_claim_move and _owner_only_claim_exists(path):
                return
            raise
        try:
            final_stat = os.fstat(verify_fd)
            if not nofollow_flag:
                final_path_stat = os.lstat(path)
                reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                if (
                    stat.S_ISLNK(final_path_stat.st_mode)
                    or getattr(final_path_stat, "st_file_attributes", 0) & reparse_flag
                    or (final_path_stat.st_dev, final_path_stat.st_ino)
                    != (final_stat.st_dev, final_stat.st_ino)
                ):
                    raise BridgeError("bridge_final_path_identity_changed")
            if (
                posix_path_modes_supported()
                and final_stat.st_mode & 0o777 != 0o600
            ):
                chmod_fd(verify_fd, 0o600)
                final_stat = os.fstat(verify_fd)
                if final_stat.st_mode & 0o777 != 0o600:
                    raise BridgeError("bridge_final_mode_insecure")
            if not stat_owned_by_current_user(final_stat):
                raise BridgeError("bridge_final_owner_mismatch")
        finally:
            os.close(verify_fd)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def worker_env(
    provider_env: dict[str, str] | None,
    package_import_root: Path,
) -> dict[str, str]:
    """Return the minimal environment needed by a packaged VS Code LM worker.

    The worker runs as ``python -m aiworkhub.vscode_lm_worker`` from an
    isolated repository worktree, so the repository cwd cannot make the
    installed/bundled ``aiworkhub`` package importable.  Reuse the exact
    package root already resolved and sandbox-rewritten for the worker MCP
    runtime instead of depending on a developer checkout or global install.
    """
    from . import worker_ai_tools_mcp

    env = dict(provider_env or {})
    env[worker_ai_tools_mcp.ENV_PYTHONPATH] = str(package_import_root)
    return env


def bridge_readiness(
    repo: Path,
    *,
    model: str | None = GLM_COLD_START_FALLBACK_MODEL,
    adapter_id: str = "glm_vscode_lm",
    now: float | None = None,
) -> dict[str, Any]:
    """Return a secret-free, fail-closed editor-host bridge status.

    ``model=None`` measures the shared VS Code broker itself.  A model-specific
    query distinguishes three materially different states: no heartbeat ever
    observed, only expired heartbeats, and a live host whose current model
    catalog does not contain the requested identity.  Older code collapsed the
    latter two into ``vscode_lm_model_not_visible``; after a reload that made a
    healthy Windows/Remote-SSH authorization look like a model entitlement
    failure merely because a stale JSON file still existed.

    ``now`` overrides the wall clock used to age host heartbeats.  It exists so
    staleness can be exercised as an injected value rather than by back-dating a
    host file's mtime, which the worker sandbox forbids; production leaves it
    ``None`` and reads ``time.time()``.
    """
    repo = repo.resolve()
    repo_id = _repo_id(repo)
    hosts_dir = bridge_root() / "hosts" / repo_id
    now = time.time() if now is None else float(now)
    candidates: list[dict[str, Any]] = []
    # Freshest heartbeats first: dead-window files must not crowd a live one out of the cap.
    measured: list[tuple[Path, os.stat_result]] = []
    try:
        for path in hosts_dir.glob("*.json"):
            try:
                measured.append((path, path.stat()))
            except OSError:
                continue
    except OSError:
        pass
    measured.sort(key=lambda pair: pair[1].st_mtime, reverse=True)
    live_pairs: list[tuple[Path, os.stat_result]] = []
    for path, stat_result in measured:
        if now - stat_result.st_mtime > HOST_PRUNE_SECONDS:
            try:
                if stat_owned_by_current_user(stat_result):
                    path.unlink()
            except OSError:
                pass
            continue
        live_pairs.append((path, stat_result))
    for path, stat_result in live_pairs[:32]:
        try:
            if (
                not stat_owned_by_current_user(stat_result)
                or stat_result.st_size > 256 * 1024
            ):
                continue
            if os.name != "nt" and stat.S_IMODE(stat_result.st_mode) != 0o600:
                continue
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict) or payload.get("schema_id") != HOST_SCHEMA_ID:
            continue
        if payload.get("repo_id") != repo_id:
            continue
        age = max(0.0, now - stat_result.st_mtime)
        models = payload.get("models") if isinstance(payload.get("models"), list) else []
        candidates.append({**payload, "age_seconds": round(age, 3), "models": models})
    live_hosts = [
        item for item in candidates if item["age_seconds"] <= HOST_TTL_SECONDS
    ]
    matching_hosts = []
    resolved_by_host: dict[int, str] = {}
    for item in live_hosts:
        models = item.get("models", [])
        resolved_model = resolve_editor_model_alias(model, models)
        if model is None or resolved_model is not None:
            matching_hosts.append(item)
            if resolved_model is not None:
                resolved_by_host[id(item)] = resolved_model
    selected = (
        sorted(matching_hosts, key=lambda item: item["age_seconds"])[0]
        if matching_hosts
        else None
    )
    selected_model = resolved_by_host.get(id(selected), "") if selected is not None else ""
    selected_access_state = "unknown"
    selected_model_entry: dict[str, Any] = {}
    if selected is not None:
        metadata = selected.get("model_metadata")
        if isinstance(metadata, list):
            for entry in metadata[:128]:
                if not isinstance(entry, dict):
                    continue
                identities = {
                    str(entry.get(key) or "").strip()
                    for key in ("canonical", "id", "family", "name")
                }
                if model is None or selected_model in identities:
                    selected_access_state = str(entry.get("access_state") or "unknown")[:64]
                    selected_model_entry = entry
                    if selected_access_state.startswith("granted") or model is not None:
                        break
        if model is None and selected_access_state == "unknown" and selected.get("permission_granted") is True:
            selected_access_state = "granted_observed"
    access_observed = selected_access_state.startswith("granted")
    observed_models = sorted(
        {
            str(name)
            for item in live_hosts
            for name in item.get("models", [])
            if isinstance(name, str) and name
        }
    )[:128]
    if selected is not None:
        blocker_reason = ""
    elif not candidates:
        blocker_reason = "vscode_lm_host_unavailable"
    elif not live_hosts:
        blocker_reason = "vscode_lm_host_stale"
    elif model is not None:
        blocker_reason = "vscode_lm_model_not_visible"
    else:
        blocker_reason = "vscode_lm_model_catalog_empty"
    stale_hosts = [
        {
            "window_id": str(item.get("window_id") or "")[:128],
            "age_seconds": item["age_seconds"],
            "models": [
                str(name)[:128]
                for name in item.get("models", [])
                if isinstance(name, str) and name
            ][:16],
        }
        for item in candidates
        if item["age_seconds"] > HOST_TTL_SECONDS
    ][:8]
    return {
        "adapter_id": adapter_id,
        "kind": "vscode_language_model_api",
        "repo_id": repo_id,
        "model": model,
        "resolved_model": selected_model,
        "launchable": selected is not None,
        "blocker_reason": blocker_reason,
        "access_state": selected_access_state,
        "access_observed": access_observed,
        "consent_required": selected is not None and not access_observed,
        "window_id": str((selected or {}).get("window_id") or ""),
        "host_count": len(matching_hosts),
        "live_host_count": len(live_hosts),
        "stale_host_count": max(0, len(candidates) - len(live_hosts)),
        "stale_hosts": stale_hosts,
        "observed_models": observed_models,
        "selected_model_entry": selected_model_entry,
        "freshest_age_seconds": min(
            (float(item["age_seconds"]) for item in candidates),
            default=None,
        ),
        "credential_required": False,
    }


def derived_candidate_blocker(
    repo: Path,
    adapter_id: str,
    model: str | None,
) -> str:
    """Return "" if `adapter_id` is launchable for `repo`, else the blocker.

    NF-2026-01482: a derived candidate from the vscode_lm bridge family
    (vscode_lm, glm_vscode_lm, deepseek_vscode_lm) needs a launchable bridge
    host; policy/circuit approval alone can still point at an editor session
    nothing ever started.
    """
    try:
        readiness = bridge_readiness(repo, model=model, adapter_id=adapter_id)
    except Exception:  # noqa: BLE001 - unreadable bridge state blocks, not launches
        return "bridge_readiness_error"
    if not readiness.get("launchable"):
        return str(readiness.get("blocker_reason") or "") or "not_launchable"
    return ""


def _normalize_required_output_path(value: object, *, allow_glob: bool = False) -> str:
    if not isinstance(value, str):
        raise BridgeError("bridge_required_outputs_invalid")
    raw = value.replace("\\", "/").strip()
    if not raw or (not allow_glob and any(marker in raw for marker in ("*", "?", "["))):
        raise BridgeError("bridge_required_outputs_invalid")
    if raw.startswith("/") or raw.startswith("//") or (len(raw) >= 2 and raw[1] == ":"):
        raise BridgeError("bridge_required_outputs_invalid")
    parts: list[str] = []
    for part in raw.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise BridgeError("bridge_required_outputs_invalid")
        parts.append(part)
    if not parts:
        raise BridgeError("bridge_required_outputs_invalid")
    return "/".join(parts)


def _normalize_required_outputs(
    required_outputs: object,
    allowed: list[str],
) -> list[str] | None:
    if required_outputs is None:
        return None
    if not isinstance(required_outputs, list):
        raise BridgeError("bridge_required_outputs_invalid")
    if not required_outputs:
        return []
    from .worker_workspace import WorkspaceError, _matches as allowed_writes_match

    allowed_exact: set[str] = set()
    allowed_globs: list[str] = []
    for item in allowed:
        if any(marker in item for marker in ("*", "?", "[")):
            allowed_globs.append(item)
            continue
        try:
            allowed_exact.add(_normalize_required_output_path(item))
        except BridgeError:
            continue

    def covered_by_glob(path: str) -> bool:
        for pattern in allowed_globs:
            try:
                if allowed_writes_match(path, [pattern]):
                    return True
            except WorkspaceError:
                continue
        return False

    allowed_glob_forms: set[str] = set()
    for pattern in allowed_globs:
        try:
            allowed_glob_forms.add(_normalize_required_output_path(pattern, allow_glob=True))
        except BridgeError:
            continue
    seen: set[str] = set()
    normalized: list[str] = []
    for item in required_outputs:
        path = _normalize_required_output_path(item, allow_glob=True)
        if any(marker in path for marker in ("*", "?", "[")):
            covered = path in allowed_glob_forms
        else:
            covered = path in allowed_exact or covered_by_glob(path)
        if path in seen or not covered:
            raise BridgeError("bridge_required_outputs_invalid")
        seen.add(path)
        normalized.append(path)
    normalized.sort()
    return normalized



def _enum_member(enum_cls: Any, value: object, default: Any) -> Any:
    if value is None:
        return default
    text = str(value).strip().lower().replace("-", "_")
    if not text:
        return default
    for member in enum_cls:
        if member.value == text or member.name.lower() == text:
            return member
    raise BridgeError(f"bridge_reasoning_{enum_cls.__name__.lower()}_invalid")


def _host_model_entry(host_readiness: dict[str, Any] | None) -> dict[str, Any]:
    entry = (host_readiness or {}).get("selected_model_entry")
    return entry if isinstance(entry, dict) else {}


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip():
        try:
            number = int(value.strip())
        except ValueError:
            return None
        return number if number > 0 else None
    return None


def vscode_lm_effort_request(
    *,
    request_kind: str,
    card: dict[str, Any] | None = None,
    model: str = "",
    provider_family: object = None,
    target_card: dict[str, Any] | None = None,
    lens: str | None = None,
) -> reasoning_policy.EffortRequest:
    fields = card if isinstance(card, dict) else {}
    review = request_kind == "quality_review"
    # Risk, difficulty and work kind come from the CLI route's own derivation,
    # so both routes shape a review by the card under review, apply the same
    # rework rule, and fail closed to a high-risk target when it is unknown.
    shared = _derive_reasoning_request(
        "vscode_lm",
        fields,
        is_reviewer=review,
        target_card=target_card if isinstance(target_card, dict) else None,
    )
    family_value = provider_family if provider_family is not None else fields.get("provider_family")
    if family_value is None or str(family_value).strip() == "":
        family = reasoning_policy.provider_family_for_route(
            " ".join(
                part for part in (
                    model,
                    str(fields.get("model") or ""),
                    str(fields.get("vendor") or ""),
                ) if part
            )
        )
    else:
        family = _enum_member(
            reasoning_policy.ProviderFamily,
            family_value,
            reasoning_policy.ProviderFamily.OTHER,
        )
    return reasoning_policy.EffortRequest(
        role=_enum_member(
            reasoning_policy.TaskRole,
            fields.get("role"),
            reasoning_policy.TaskRole.REVIEWER if review else reasoning_policy.TaskRole.IMPLEMENTER,
        ),
        risk_tier=shared.risk_tier,
        work_kind=shared.work_kind,
        difficulty=shared.difficulty,
        provider_family=family,
        review_lens=(str(lens).strip().lower() or None) if review and lens else None,
    )


def vscode_lm_route_capability(
    model: str,
    host_readiness: dict[str, Any] | None = None,
) -> reasoning_policy.RouteCapability:
    entry = _host_model_entry(host_readiness)
    option_key = str(entry.get("effortOptionKey") or entry.get("effort_option_key") or "").strip()
    raw_keys = entry.get("effortKeys") if "effortKeys" in entry else entry.get("effort_keys")
    keys: tuple[str, ...] = ()
    if isinstance(raw_keys, (list, tuple)):
        keys = tuple(str(item).strip() for item in raw_keys if str(item).strip())
    family = reasoning_policy.provider_family_for_route(
        " ".join(
            part for part in (
                model,
                str(entry.get("canonical") or ""),
                str(entry.get("id") or ""),
                str(entry.get("family") or ""),
                str(entry.get("vendor") or ""),
            ) if part
        )
    )
    return reasoning_policy.RouteCapability(
        route_id=str(entry.get("id") or model or "vscode_lm"),
        provider_family=family,
        supports_effort_control=bool(option_key),
        effort_keys=keys,
    )


def vscode_lm_model_context(
    host_readiness: dict[str, Any] | None = None,
    token_budget: object = None,
) -> dict[str, Any]:
    _ = token_budget
    entry = _host_model_entry(host_readiness)
    capacity = _positive_int(entry.get("maxInputTokens"))
    if capacity is None:
        capacity = _positive_int(entry.get("max_input_tokens"))
    return {
        "schema_id": MODEL_CONTEXT_SCHEMA_ID,
        "capacity_tokens": capacity,
        "capacity_source": "model.maxInputTokens" if capacity is not None else "unknown",
        "prompt_byte_cap": MAX_PROMPT_BYTES,
        "pad_prompt": False,
        "token_spend_cap_tokens": None,
    }


def resolve_vscode_lm_reasoning(
    *,
    request_kind: str,
    model: str,
    card: dict[str, Any] | None = None,
    host_readiness: dict[str, Any] | None = None,
    token_budget: object = None,
    target_card: dict[str, Any] | None = None,
    lens: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    request = vscode_lm_effort_request(
        request_kind=request_kind,
        card=card,
        model=model,
        target_card=target_card,
        lens=lens,
    )
    route = vscode_lm_route_capability(model, host_readiness)
    decision = reasoning_policy.resolve_reasoning_effort(request, route)
    payload = decision.as_dict()
    option_key = str(
        _host_model_entry(host_readiness).get("effortOptionKey")
        or _host_model_entry(host_readiness).get("effort_option_key")
        or ""
    ).strip()
    route_effort = payload.get("route_effort")
    if isinstance(route_effort, dict):
        route_effort["option_key"] = option_key or None
        if not option_key:
            route_effort["applied"] = False
            if route_effort.get("status") == reasoning_policy.ControlStatus.APPLIED.value:
                route_effort["status"] = reasoning_policy.ControlStatus.UNSUPPORTED.value
                route_effort["applied_key"] = None
    return payload, vscode_lm_model_context(host_readiness, token_budget)


def bridge_reasoning_receipt(
    reasoning_decision: object,
    model_context: object,
) -> dict[str, Any] | None:
    """Bounded effort receipt for dashboards, from the bridge decision payload."""
    try:
        if not isinstance(reasoning_decision, dict):
            return None
        request = reasoning_decision["request"]
        route_effort = reasoning_decision.get("route_effort")
        if route_effort is not None and not isinstance(route_effort, dict):
            return None
        applied = bool(route_effort is not None and route_effort.get("applied"))
        if route_effort is None:
            status = reasoning_policy.ControlStatus.UNSUPPORTED.value
        else:
            status = route_effort.get("status") or reasoning_policy.ControlStatus.UNSUPPORTED.value
        capacity = None
        if isinstance(model_context, dict):
            capacity = _positive_int(model_context.get("capacity_tokens"))
        return {
            "applied": applied,
            "flag_emitted": applied,
            "status": str(status),
            "profile": str(reasoning_decision["profile"]),
            "applied_key": route_effort.get("applied_key") if applied and route_effort is not None else None,
            "provider_family": str(request["provider_family"]),
            "difficulty": str(request["difficulty"]),
            "context_capacity": capacity,
        }
    except (KeyError, TypeError, AttributeError, ValueError):
        return None


def create_request(
    *,
    repo: Path,
    request_id: str,
    workspace_path: Path,
    workspace_home: Path,
    prompt: str,
    model: str,
    allowed_writes: Iterable[str],
    timeout_seconds: int,
    workspace_parent_baseline: dict[str, str | None] | None = None,
    source_graph_request: dict[str, Any] | None = None,
    source_graph_result: dict[str, Any] | None = None,
    request_kind: str = "worker",
    required_outputs: list[str] | None = None,
    card: dict[str, Any] | None = None,
    token_budget: dict[str, Any] | None = None,
    target_card: dict[str, Any] | None = None,
    lens: str | None = None,
) -> BridgeRequest:
    """Publish one repo-scoped request and private worker-side contract."""
    if not _REQUEST_ID_RE.fullmatch(request_id):
        raise BridgeError("bridge_request_id_invalid")
    if not isinstance(prompt, str) or not prompt.strip():
        raise BridgeError("bridge_prompt_missing")
    if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise BridgeError("bridge_prompt_too_large")
    if request_kind not in {"worker", "quality_review"}:
        raise BridgeError("bridge_request_kind_invalid")
    repo = repo.resolve()
    workspace_path = workspace_path.resolve()
    workspace_home = workspace_home.resolve()
    if workspace_path.name != "worktree" or workspace_home.name != "home":
        raise BridgeError("bridge_workspace_shape_invalid")
    if workspace_path.parent != workspace_home.parent or workspace_path.parent.name != request_id:
        raise BridgeError("bridge_workspace_request_mismatch")
    repo_id = _repo_id(repo)
    host_readiness = bridge_readiness(repo, model=model, adapter_id="vscode_lm")
    reasoning_decision, model_context = resolve_vscode_lm_reasoning(
        request_kind=request_kind,
        model=model,
        card=card,
        host_readiness=host_readiness,
        token_budget=token_budget,
        target_card=target_card,
        lens=lens,
    )
    target_window_id = str(host_readiness.get("window_id") or "").strip()
    response_path = workspace_home / ".aiworkhub_vscode_lm_response.json"
    progress_path = workspace_home / ".aiworkhub_vscode_lm_progress.json"
    worker_spec_path = workspace_home / ".aiworkhub_vscode_lm_worker.json"
    request_path = bridge_root() / "requests" / repo_id / f"{request_id}.json"
    # The response path is also the exclusive terminal arbitration path.  A
    # complete cancellation receipt and a provider response race on the same
    # no-replace publication primitive, so both can never be committed.
    cancel_path = response_path
    cancel_token = secrets.token_hex(32)
    try:
        cancel_path.lstat()
    except FileNotFoundError:
        pass
    else:
        raise BridgeError("bridge_cancel_decision_exists")
    allowed = [str(value) for value in allowed_writes]
    normalized_required_outputs = _normalize_required_outputs(required_outputs, allowed)
    parent_baseline = dict(workspace_parent_baseline or {})
    path_contracts: dict[str, dict[str, Any]] = {}
    # ``create_paths`` is the authorized new-file scope, never the
    # mandatory-create obligation.  Explicit card metadata narrows the
    # obligation to canonical required outputs; absent metadata keeps
    # the legacy fail-closed behaviour.
    create_paths: list[str] = []
    for relative in allowed:
        # Only exact declared paths receive a contract. Glob patterns remain
        # valid scope declarations but are never expanded by the bridge.
        if any(marker in relative for marker in ("*", "?", "[")):
            continue
        candidate = (workspace_path / relative).resolve(strict=False)
        try:
            candidate.relative_to(workspace_path)
        except ValueError:
            continue
        declared_missing = relative in parent_baseline and parent_baseline[relative] is None
        current_sha256 = ""
        line_count = 0
        is_existing_nonempty_file = (
            candidate.is_file()
            and not candidate.is_symlink()
            and candidate.stat().st_size > 0
        )
        if candidate.is_file() and not candidate.is_symlink():
            data = candidate.read_bytes()
            current_sha256 = hashlib.sha256(data).hexdigest()
            # Same line model as semantic_edit._split_lines: a line ends on
            # ``\n`` only, and a non-empty tail without ``\n`` is one more.
            # bytes.splitlines also breaks on a bare CR, so it must not be used.
            line_count = data.count(b"\n") + (
                1 if data and not data.endswith(b"\n") else 0
            )
        parent_missing = declared_missing and not is_existing_nonempty_file
        if parent_missing:
            create_paths.append(relative)
        path_contracts[relative] = {
            "action": "create" if parent_missing else "edit",
            "current_sha256": current_sha256,
            "line_count": line_count,
            "parent_existed": not declared_missing,
        }
    deadline = datetime.now(timezone.utc) + timedelta(seconds=int(timeout_seconds))
    initial_source_graph_request: dict[str, Any] | None = None
    if source_graph_request:
        mode = str(source_graph_request.get("mode") or "focus")
        query = str(source_graph_request.get("query") or "").strip()
        if mode not in set(SOURCE_GRAPH_MODES):
            # The bridge serves only the modes below; the MCP worker tool
            # layer also accepts "lines", which needs ranged-read plumbing
            # the bridge does not have.  Name the mode and the served set.
            raise BridgeError(
                "bridge_source_graph_mode_unsupported: "
                f"mode={mode!r} is not served by the bridge; "
                f"served modes: {', '.join(sorted(SOURCE_GRAPH_MODES))}"
            )
        if not query or len(query) > 512:
            raise BridgeError("bridge_source_graph_request_invalid")
        workflow_stage = str(
            source_graph_request.get("workflow_stage") or "orientation"
        )
        if workflow_stage not in SOURCE_GRAPH_WORKFLOW_STAGES:
            raise BridgeError("bridge_source_graph_workflow_stage_invalid")
        initial_source_graph_request = {
            "mode": mode,
            "query": query,
            "workflow_stage": workflow_stage,
        }
        for key in ("budget", "target", "bundle_type"):
            value = source_graph_request.get(key)
            if value is not None:
                initial_source_graph_request[key] = value
    initial_source_graph_result: dict[str, Any] | None = None
    if source_graph_result is not None:
        if initial_source_graph_request is None:
            raise BridgeError("bridge_source_graph_result_without_request")
        if not isinstance(source_graph_result, dict) or source_graph_result.get("ok") is not True:
            raise BridgeError("bridge_source_graph_result_invalid")
        encoded_result = json.dumps(
            source_graph_result,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(encoded_result) > MAX_REQUEST_BYTES // 2:
            raise BridgeError("bridge_source_graph_result_too_large")
        initial_source_graph_result = dict(source_graph_result)
    shared = {
        "schema_id": REQUEST_SCHEMA_ID,
        "request_id": request_id,
        "repo_id": repo_id,
        "repo_root": str(repo),
        "workspace_path": str(workspace_path),
        "workspace_home": str(workspace_home),
        # Explicit visible-tool capture in an owned journal, never prompts/hidden reasoning.
        "activity_path": str(workspace_home / ".aiworkhub_vscode_lm_activity.jsonl"),
        "activity_capture": True,
        "response_path": str(response_path),
        "cancel_path": str(cancel_path),
        "cancel_token": cancel_token,
        "model": model,
        "prompt": prompt,
        "allowed_writes": allowed,
        "path_contracts": path_contracts,
        "initial_source_graph_request": initial_source_graph_request,
        "initial_source_graph_result": initial_source_graph_result,
        "request_kind": request_kind,
        "reasoning_decision": reasoning_decision,
        "model_context": model_context,
        # Bind the request to the fresh host selected by readiness.  Older
        # request fixtures may omit this field, but production requests must
        # never be stolen by another/stale VS Code window sharing the repo.
        "target_window_id": target_window_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "deadline": deadline.isoformat(),
        "response_contract": {
            "schema_id": EDIT_RESPONSE_SCHEMA_ID,
            "format": "json_only",
            "edits": [
                {
                    "path": "repo-relative allowed_writes path",
                    "current_sha256": "lowercase sha256 of current workspace bytes",
                    "ranges": [
                        {
                            "start_line": 1,
                            "end_line": 1,
                            "new": "replacement text only; never the complete file",
                            "preserve_trailing_newline": True,
                        }
                    ],
                }
            ],
            "creates": [{"path": "repo-relative allowed_writes path", "content": "complete UTF-8 file"}],
            "legacy_v2_edits": [{
                "path": "repo-relative allowed_writes path",
                "current_sha256": "lowercase sha256",
                "replacements": [{"old": "exact current text", "new": "replacement text", "expected_count": 1}],
            }],
            "legacy_v1_files": [{"path": "repo-relative allowed_writes path", "content": "complete UTF-8 file"}],
        },
    }
    context_receipt = ""
    marker = prompt.rfind(_CONTEXT_RECEIPT_PREFIX)
    if marker >= 0:
        receipt_candidate = prompt[marker + len(_CONTEXT_RECEIPT_PREFIX):].lstrip()
        try:
            value, _end = json.JSONDecoder().raw_decode(receipt_candidate)
            if isinstance(value, dict):
                context_receipt = _CONTEXT_RECEIPT_PREFIX + " " + json.dumps(
                    value, ensure_ascii=False, sort_keys=True
                )
        except json.JSONDecodeError:
            context_receipt = ""
    worker = {
        "schema_id": "aiworkhub.vscode_lm.worker_spec.v1",
        "request_id": request_id,
        "repo_id": repo_id,
        "model": model,
        "workspace_path": str(workspace_path),
        "response_path": str(response_path),
        "cancel_path": str(cancel_path),
        "cancel_token": cancel_token,
        "terminal_decision_required": True,
        "progress_path": str(progress_path),
        "workspace_home": str(workspace_home),
        "activity_path": str(workspace_home / ".aiworkhub_vscode_lm_activity.jsonl"),
        "activity_capture": True,
        "allowed_writes": allowed,
        "create_paths": sorted(create_paths),
        "path_contracts": path_contracts,
        "timeout_seconds": int(timeout_seconds),
        "project_context_receipt": context_receipt,
    }
    if normalized_required_outputs is not None:
        shared["required_outputs"] = normalized_required_outputs
        worker["required_outputs"] = normalized_required_outputs
        required_create_paths = sorted(
            set(create_paths) & set(normalized_required_outputs)
        )
        shared["required_create_paths"] = required_create_paths
        worker["required_create_paths"] = list(required_create_paths)
    _atomic_json(worker_spec_path, worker)
    _atomic_json(request_path, shared, allow_owner_claim_move=True)
    return BridgeRequest(
        request_id,
        repo_id,
        request_path,
        response_path,
        worker_spec_path,
        cancel_path,
        cancel_token,
        bridge_reasoning_receipt(reasoning_decision, model_context),
    )


PrivateFileIdentity = tuple[int, int, int, int]


def _private_file_identity(metadata: os.stat_result) -> PrivateFileIdentity:
    return (
        int(metadata.st_dev),
        int(metadata.st_ino),
        int(metadata.st_size),
        int(metadata.st_mtime_ns),
    )


def _is_reparse_metadata(metadata: os.stat_result) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & reparse_flag
    )


def _validate_private_file_metadata(
    metadata: os.stat_result,
    *,
    max_bytes: int,
    error_prefix: str,
) -> None:
    if _is_reparse_metadata(metadata):
        raise BridgeError(f"{error_prefix}_reparse")
    if not stat.S_ISREG(metadata.st_mode):
        raise BridgeError(f"{error_prefix}_not_regular")
    if metadata.st_size < 1 or metadata.st_size > max_bytes:
        raise TerminalDecisionTransientError(f"{error_prefix}_size_invalid")
    if not stat_owned_by_current_user(metadata):
        raise BridgeError(f"{error_prefix}_foreign_owner")
    if posix_path_modes_supported() and stat.S_IMODE(metadata.st_mode) != 0o600:
        raise BridgeError(f"{error_prefix}_insecure_mode")


def _read_private_json_snapshot(
    path: Path,
    *,
    max_bytes: int,
    error_prefix: str,
) -> tuple[dict[str, Any], PrivateFileIdentity]:
    """Read JSON from one stable owner-only handle and rebind it to the path."""
    try:
        initial_metadata = path.lstat()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise TerminalDecisionTransientError(
            f"{error_prefix}_lstat_failed:{type(exc).__name__}:{exc}"
        ) from exc
    _validate_private_file_metadata(
        initial_metadata, max_bytes=max_bytes, error_prefix=error_prefix
    )
    flags = os.O_RDONLY
    for flag_name in ("O_BINARY", "O_CLOEXEC", "O_NOINHERIT", "O_NOFOLLOW"):
        flags |= int(getattr(os, flag_name, 0))
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise TerminalDecisionTransientError(
            f"{error_prefix}_open_failed:{type(exc).__name__}:{exc}"
        ) from exc
    try:
        opened_metadata = os.fstat(fd)
        _validate_private_file_metadata(
            opened_metadata, max_bytes=max_bytes, error_prefix=error_prefix
        )
        initial_identity = _private_file_identity(initial_metadata)
        opened_identity = _private_file_identity(opened_metadata)
        if opened_identity != initial_identity:
            raise TerminalDecisionTransientError(
                f"{error_prefix}_identity_changed"
            )
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            try:
                chunk = os.read(fd, min(remaining, 64 * 1024))
            except OSError as exc:
                raise TerminalDecisionTransientError(
                    f"{error_prefix}_read_failed:{type(exc).__name__}:{exc}"
                ) from exc
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > max_bytes:
            raise BridgeError(f"{error_prefix}_too_large")
        validated_metadata = os.fstat(fd)
        _validate_private_file_metadata(
            validated_metadata, max_bytes=max_bytes, error_prefix=error_prefix
        )
        validated_identity = _private_file_identity(validated_metadata)
        if validated_identity != opened_identity:
            raise TerminalDecisionTransientError(
                f"{error_prefix}_identity_changed"
            )
        try:
            path_metadata = path.lstat()
        except OSError as exc:
            raise TerminalDecisionTransientError(
                f"{error_prefix}_path_rebind_failed:{type(exc).__name__}:{exc}"
            ) from exc
        _validate_private_file_metadata(
            path_metadata, max_bytes=max_bytes, error_prefix=error_prefix
        )
        if _private_file_identity(path_metadata) != validated_identity:
            raise TerminalDecisionTransientError(
                f"{error_prefix}_identity_changed"
            )
    finally:
        os.close(fd)
    try:
        decoded = raw.decode("utf-8")
        payload = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TerminalDecisionTransientError(
            f"{error_prefix}_invalid_json:{type(exc).__name__}"
        ) from exc
    if not isinstance(payload, dict):
        raise BridgeError(f"{error_prefix}_not_object")
    return payload, validated_identity


def _validate_terminal_decision(
    payload: dict[str, Any],
    *,
    request_id: str,
    repo_id: str,
    cancel_token: str,
) -> str:
    if (
        payload.get("schema_id") != RESPONSE_SCHEMA_ID
        or payload.get("request_id") != request_id
        or payload.get("repo_id") != repo_id
    ):
        raise BridgeError("bridge_terminal_decision_identity_mismatch")
    decision = payload.get("decision")
    if not isinstance(decision, dict):
        raise BridgeError("bridge_terminal_decision_contract_missing")
    action = str(decision.get("action") or "")
    token = str(decision.get("cancel_token") or "")
    if action not in {"cancel", "response"} or not secrets.compare_digest(
        token, cancel_token
    ):
        raise BridgeError("bridge_terminal_decision_contract_mismatch")
    if action == "cancel" and payload.get("error") != "vscode_lm_request_cancelled":
        raise BridgeError("bridge_terminal_decision_cancel_error_mismatch")
    return action


def read_terminal_decision(
    path: Path,
    *,
    request_id: str,
    repo_id: str,
    cancel_token: str,
) -> tuple[dict[str, Any], str] | None:
    """Return one durable response/cancel decision, retrying legacy partial files."""
    if not _REQUEST_ID_RE.fullmatch(request_id):
        raise BridgeError("bridge_terminal_decision_request_id_invalid")
    if not _REPO_ID_RE.fullmatch(repo_id):
        raise BridgeError("bridge_terminal_decision_repo_id_invalid")
    if not _CANCEL_TOKEN_RE.fullmatch(cancel_token):
        raise BridgeError("bridge_terminal_decision_cancel_token_invalid")
    last_error: TerminalDecisionTransientError | None = None
    for attempt in range(TERMINAL_DECISION_READ_MAX_ATTEMPTS):
        try:
            payload, _identity = _read_private_json_snapshot(
                path,
                max_bytes=MAX_REQUEST_BYTES,
                error_prefix="bridge_terminal_decision",
            )
            action = _validate_terminal_decision(
                payload,
                request_id=request_id,
                repo_id=repo_id,
                cancel_token=cancel_token,
            )
            return payload, action
        except FileNotFoundError:
            return None
        except TerminalDecisionTransientError as exc:
            last_error = exc
            if attempt + 1 < TERMINAL_DECISION_READ_MAX_ATTEMPTS:
                time.sleep(TERMINAL_DECISION_READ_RETRY_SECONDS)
    raise BridgeError(
        f"bridge_terminal_decision_persistent_invalid:{last_error}"
    ) from last_error


def _remove_unclaimed_request(request: BridgeRequest) -> bool:
    """Move then remove only the exact authenticated request snapshot."""
    last_error: TerminalDecisionTransientError | None = None
    for attempt in range(TERMINAL_DECISION_READ_MAX_ATTEMPTS):
        try:
            payload, identity = _read_private_json_snapshot(
                request.request_path,
                max_bytes=MAX_REQUEST_BYTES,
                error_prefix="bridge_cancel_request",
            )
            break
        except FileNotFoundError:
            return False
        except TerminalDecisionTransientError as exc:
            last_error = exc
            if attempt + 1 < TERMINAL_DECISION_READ_MAX_ATTEMPTS:
                time.sleep(TERMINAL_DECISION_READ_RETRY_SECONDS)
    else:
        raise BridgeError(
            f"bridge_cancel_request_persistent_invalid:{last_error}"
        ) from last_error
    if (
        payload.get("schema_id") != REQUEST_SCHEMA_ID
        or payload.get("request_id") != request.request_id
        or payload.get("repo_id") != request.repo_id
        or not secrets.compare_digest(
            str(payload.get("cancel_token") or ""), request.cancel_token
        )
    ):
        raise BridgeError("bridge_cancel_request_identity_mismatch")
    quarantine_path = request.request_path.with_name(
        f".{request.request_path.name}.cancel-{secrets.token_hex(16)}"
    )
    try:
        os.rename(request.request_path, quarantine_path)
    except FileNotFoundError:
        return False
    quarantine_metadata = quarantine_path.lstat()
    if (
        _is_reparse_metadata(quarantine_metadata)
        or _private_file_identity(quarantine_metadata) != identity
    ):
        # Preserve the unexpected object for diagnosis. Never follow or unlink it.
        raise BridgeError("bridge_cancel_request_quarantined_identity_changed")
    final_metadata = quarantine_path.lstat()
    if _private_file_identity(final_metadata) != identity:
        raise BridgeError("bridge_cancel_request_quarantined_identity_changed")
    quarantine_path.unlink()
    return True


def _publish_cancel_decision(request: BridgeRequest) -> bool:
    payload = {
        "schema_id": RESPONSE_SCHEMA_ID,
        "request_id": request.request_id,
        "repo_id": request.repo_id,
        "model": {},
        "text": "",
        "error": "vscode_lm_request_cancelled",
        "diagnostics": {
            "phase": "cancelled",
            "action": "cancel",
            "cancel_token": request.cancel_token,
        },
        "decision": {
            "action": "cancel",
            "cancel_token": request.cancel_token,
        },
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }
    encoded = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    if len(encoded) > MAX_CANCEL_DECISION_BYTES:
        raise BridgeError("bridge_cancel_decision_too_large")
    parent = request.cancel_path.parent
    parent_before = parent.lstat()
    if not stat.S_ISDIR(parent_before.st_mode) or stat.S_ISLNK(parent_before.st_mode):
        raise BridgeError("bridge_cancel_parent_invalid")
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{request.cancel_path.name}.cancel-",
        suffix=".tmp",
        dir=parent,
    )
    temp_path = Path(temp_name)
    try:
        initial_temp_metadata = os.fstat(fd)
        if (
            posix_path_modes_supported()
            and stat.S_IMODE(initial_temp_metadata.st_mode) != 0o600
        ):
            chmod_fd(fd, 0o600)
        view = memoryview(encoded)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("bridge_cancel_decision_short_write")
            view = view[written:]
        os.fsync(fd)
        temp_metadata = os.fstat(fd)
        if not stat.S_ISREG(temp_metadata.st_mode):
            raise BridgeError("bridge_cancel_temp_not_regular")
        parent_after = parent.lstat()
        if (
            parent_after.st_dev != parent_before.st_dev
            or parent_after.st_ino != parent_before.st_ino
        ):
            raise BridgeError("bridge_cancel_parent_changed")
        try:
            os.link(temp_path, request.cancel_path, follow_symlinks=False)
        except FileExistsError:
            return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            temp_path.unlink()
        except OSError:
            pass
    return True


def cancel_request(request: BridgeRequest) -> str:
    """Remove an unclaimed request or cancel its claimed provider invocation.

    The response path itself is the cross-process commit point.  Cancellation
    publishes a complete, authenticated cancellation response with no-replace
    semantics.  The extension publishes a complete provider response through
    the same primitive; whichever wins is final and cannot be overwritten.
    """
    if _remove_unclaimed_request(request):
        return "removed"
    decision = read_terminal_decision(
        request.cancel_path,
        request_id=request.request_id,
        repo_id=request.repo_id,
        cancel_token=request.cancel_token,
    )
    if decision is None and _publish_cancel_decision(request):
        return "cancelled"
    if decision is None:
        decision = read_terminal_decision(
            request.cancel_path,
            request_id=request.request_id,
            repo_id=request.repo_id,
            cancel_token=request.cancel_token,
        )
    if decision is None:
        raise BridgeError("bridge_terminal_decision_missing_after_race")
    _payload, action = decision
    return "cancelled" if action == "cancel" else "completed"


def _validate_progress_metadata(
    metadata: os.stat_result,
    *,
    owner_uid: int | None = None,
) -> None:
    """Fail closed for a progress file that is not a private regular file."""
    if stat.S_ISLNK(metadata.st_mode):
        raise ProgressReceiptSecurityError(
            "bridge_progress_symlink", "filesystem_identity"
        )
    if not stat.S_ISREG(metadata.st_mode):
        raise ProgressReceiptSecurityError(
            "bridge_progress_not_file", "filesystem_shape"
        )
    if metadata.st_size > MAX_PROGRESS_BYTES:
        raise ProgressReceiptSecurityError(
            "bridge_progress_too_large", "filesystem_size"
        )
    if owner_uid is not None and metadata.st_uid != owner_uid:
        raise ProgressReceiptSecurityError(
            "bridge_progress_foreign_owner", "filesystem_owner"
        )
    if os.name != "nt" and stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ProgressReceiptSecurityError(
            "bridge_progress_insecure_mode", "filesystem_mode"
        )


def _validate_progress_receipt(
    raw_payload: bytes,
    request_id: str,
    repo_id: str,
    *,
    previous_sequence: int | None = None,
) -> dict[str, Any]:
    """Validate one bounded progress snapshot without treating it as completion."""
    def fail(
        invariant: str,
        validation_phase: str,
        *,
        observed_sequence: int | None = None,
    ) -> None:
        raise ProgressReceiptSecurityError(
            invariant,
            validation_phase,
            observed_sequence=observed_sequence,
        )

    if not _REQUEST_ID_RE.fullmatch(request_id):
        fail("bridge_progress_request_id_invalid", "request_identity")
    if len(raw_payload) > MAX_PROGRESS_BYTES:
        fail("bridge_progress_too_large", "filesystem_size")
    payload_sha256 = hashlib.sha256(raw_payload).hexdigest()
    try:
        payload_text = raw_payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        fail(
            "bridge_progress_invalid_json:"
            f"utf8_offset={exc.start}:bytes={len(raw_payload)}:sha256={payload_sha256}",
            "json_decode",
        )
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError as exc:
        fail(
            "bridge_progress_invalid_json:"
            f"line={exc.lineno}:column={exc.colno}:"
            f"bytes={len(raw_payload)}:sha256={payload_sha256}",
            "json_decode",
        )
    if not isinstance(payload, dict):
        fail("bridge_progress_not_object", "payload_shape")
    sequence = payload.get("sequence")
    observed_sequence = (
        sequence if isinstance(sequence, int) and not isinstance(sequence, bool) else None
    )
    if payload.get("schema_id") != PROGRESS_RECEIPT_SCHEMA_ID:
        fail(
            "bridge_progress_schema_mismatch",
            "schema_identity",
            observed_sequence=observed_sequence,
        )
    if payload.get("request_id") != request_id:
        fail(
            "bridge_progress_identity_mismatch",
            "request_identity",
            observed_sequence=observed_sequence,
        )
    if payload.get("repo_id") != repo_id:
        fail(
            "bridge_progress_repo_mismatch",
            "repository_identity",
            observed_sequence=observed_sequence,
        )
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        fail("bridge_progress_sequence_invalid", "sequence")
    if previous_sequence is not None and sequence <= previous_sequence:
        fail(
            "bridge_progress_non_monotonic",
            "sequence",
            observed_sequence=sequence,
        )
    if payload.get("phase") not in PROGRESS_PHASES:
        fail(
            "bridge_progress_phase_invalid",
            "progress_phase",
            observed_sequence=sequence,
        )
    tool_name = payload.get("tool_name")
    if tool_name is not None and (
        not isinstance(tool_name, str) or len(tool_name) > 200
    ):
        fail("bridge_progress_tool_name_invalid", "tool_diagnostic", observed_sequence=sequence)
    tool_state = payload.get("tool_state")
    if tool_state is not None and tool_state not in {"started", "completed", "failed"}:
        fail("bridge_progress_tool_state_invalid", "tool_diagnostic", observed_sequence=sequence)
    for key, maximum in (("elapsed_ms", 86_400_000), ("timeout_ms", 86_400_000)):
        value = payload.get(key)
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or value < 0
            or value > maximum
        ):
            fail(f"bridge_progress_{key}_invalid", "tool_diagnostic", observed_sequence=sequence)
    for key, maximum in (("error_code", 256), ("timeout_phase", 80)):
        value = payload.get(key)
        if value is not None and (
            not isinstance(value, str) or len(value) > maximum
        ):
            fail(f"bridge_progress_{key}_invalid", "tool_diagnostic", observed_sequence=sequence)
    updated_at = payload.get("updated_at")
    if not isinstance(updated_at, str) or not updated_at.strip():
        fail(
            "bridge_progress_timestamp_missing",
            "timestamp",
            observed_sequence=sequence,
        )
    try:
        datetime.fromisoformat(updated_at)
    except (TypeError, ValueError):
        fail(
            "bridge_progress_timestamp_invalid",
            "timestamp",
            observed_sequence=sequence,
        )
    return payload


def _read_progress_fd(fd: int) -> bytes:
    """Read one bounded snapshot from an already-open progress file handle."""
    chunks: list[bytes] = []
    remaining = MAX_PROGRESS_BYTES + 1
    while remaining > 0:
        try:
            chunk = os.read(fd, remaining)
        except OSError as exc:
            raise _progress_read_transient_error("read", exc) from exc
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    payload = b"".join(chunks)
    if len(payload) > MAX_PROGRESS_BYTES:
        raise BridgeError("bridge_progress_too_large")
    return payload


def read_progress_receipt_snapshot(
    path: Path,
    request_id: str,
    repo_id: str,
    *,
    owner_uid: int | None = None,
    previous_sequence: int | None = None,
) -> tuple[dict[str, Any], ProgressFileSignature | None]:
    """Return one validated receipt and the signature of that exact snapshot."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        raise _progress_read_transient_error("lstat", exc) from exc
    _validate_progress_metadata(metadata, owner_uid=owner_uid)

    flags = os.O_RDONLY
    for flag_name in ("O_BINARY", "O_CLOEXEC", "O_NOINHERIT", "O_NOFOLLOW"):
        flags |= int(getattr(os, flag_name, 0))
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _progress_read_transient_error("open", exc) from exc

    try:
        try:
            opened_metadata = os.fstat(fd)
        except OSError as exc:
            raise _progress_read_transient_error("fstat", exc) from exc
        _validate_progress_metadata(opened_metadata, owner_uid=owner_uid)
        initial_signature = progress_file_signature(metadata)
        opened_signature = progress_file_signature(opened_metadata)
        if opened_signature != initial_signature:
            raise ProgressReadTransientError(
                "bridge_progress_snapshot_changed:"
                f"initial={initial_signature}:opened={opened_signature}"
            )

        raw_payload = _read_progress_fd(fd)
        try:
            validated_metadata = os.fstat(fd)
        except OSError as exc:
            raise _progress_read_transient_error("post_read_fstat", exc) from exc
        _validate_progress_metadata(validated_metadata, owner_uid=owner_uid)
        validated_signature = progress_file_signature(validated_metadata)
        if validated_signature != opened_signature:
            raise ProgressReadTransientError(
                "bridge_progress_snapshot_changed:"
                f"opened={opened_signature}:validated={validated_signature}"
            )
        try:
            path_metadata = path.lstat()
        except OSError as exc:
            raise _progress_read_transient_error("post_read_lstat", exc) from exc
        if stat.S_ISLNK(path_metadata.st_mode):
            raise ProgressReadTransientError("bridge_progress_snapshot_changed:path=symlink")
        path_signature = progress_file_signature(path_metadata)
        if path_signature != validated_signature:
            raise ProgressReadTransientError(
                "bridge_progress_snapshot_changed:"
                f"validated={validated_signature}:path={path_signature}"
            )
    finally:
        os.close(fd)

    payload = _validate_progress_receipt(
        raw_payload,
        request_id,
        repo_id,
        previous_sequence=previous_sequence,
    )
    return payload, validated_signature


def read_progress_receipt(
    path: Path,
    request_id: str,
    repo_id: str,
    *,
    owner_uid: int | None = None,
    previous_sequence: int | None = None,
) -> dict[str, Any]:
    """Return no-progress for an absent sidecar; fail closed for an unsafe one."""
    payload, _signature = read_progress_receipt_snapshot(
        path,
        request_id,
        repo_id,
        owner_uid=owner_uid,
        previous_sequence=previous_sequence,
    )
    return payload
