"""Per-request worker MCP runtime and OpenCode worker config provisioning.

Moved verbatim out of ``worker_workspace`` (module size ratchet).  Every public
and underscore name here is re-exported by ``worker_workspace`` so existing
``worker_workspace.<name>`` callers are unchanged.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .worker_workspace import WorkerWorkspace


def provision_worker_mcp_runtime(
    workspace: "WorkerWorkspace",
    *,
    request_id: str,
    task_id: str,
    runner: str,
    topic: str,
    backend: str,
    source_graph_targets: list[str] | tuple[str, ...],
    session_topic: str,
    allowed_writes: list[str] | tuple[str, ...] = (),
    quality_review_packet_path: Path | None = None,
    rework_overlay_path: Path | None = None,
) -> Any:
    """B834: provision this request's isolated worker MCP config + audit ledger.

    Thin, additive wrapper around ``worker_ai_tools_mcp.generate_worker_mcp_runtime``
    so ``process_launcher.py`` can provision the per-request MCP surface from
    the same import block it already uses for workspace helpers. Runs on the
    HOST side, before the sandboxed adapter process starts, so it may write
    freely under ``workspace.home``.

    Derives BOTH repository bindings from ``workspace`` itself (the caller no
    longer passes a bare ``repo`` value) and rewrites them for the sandbox
    backend that will actually run the worker: under bubblewrap only the
    bound sandbox aliases (``SANDBOX_WORKSPACE``, ``SANDBOX_AUTHORITY_REPO``)
    are visible inside the mount namespace, so embedding the real host paths
    there would silently reference something the sandboxed process cannot
    read (see ``sandbox_argv``'s bubblewrap branch and
    ``resolve_validation_pythonpath`` for the same backend-aware pattern).
    Landlock confines writes only, never reads, so the real host paths are
    used directly there.

    B870 V2: the AIWorkHub package's own import root is resolved separately
    from ``repo``/``authority_repo`` via
    ``worker_ai_tools_mcp.resolve_host_package_import_root()`` -- never as an
    offset beneath either of them -- and, only under bubblewrap, rewritten to
    the dedicated ``SANDBOX_PACKAGE_IMPORT_ROOT`` alias. ``sandbox_argv`` (see
    below) binds that same real host directory read-only at that exact alias
    in the SAME mount namespace this request's adapter process launches
    under, so the two stay in lockstep without either function guessing the
    other's repository-layout assumptions.
    """

    # AppContainer has no mount namespace: like Landlock it sees real host paths.
    if backend not in (
        "landlock",
        "bubblewrap",
        WINDOWS_APPCONTAINER_BACKEND,
        VSCODE_LM_IN_PROCESS_BACKEND,
    ):
        raise WorkspaceError(f"unsupported_sandbox_backend:{backend}")
    if not workspace.repo.is_dir():
        raise WorkspaceError(f"authority_repo_not_directory:{workspace.repo}")
    if backend == "bubblewrap":
        # Bubblewrap-allocated sandbox aliases are POSIX paths that exist only
        # inside the sandbox's mount namespace. Use PurePosixPath so their
        # string representation stays POSIX-shaped (e.g. "/aiworkhub-package-root")
        # even on Windows, where Path("/") would otherwise normalize to a
        # drive-relative form ("\\aiworkhub-package-root"). These values are
        # emitted verbatim into the worker MCP config/env and are never used
        # to touch the host filesystem directly.
        worker_repo = PurePosixPath(SANDBOX_WORKSPACE)
        authority_repo = PurePosixPath(SANDBOX_AUTHORITY_REPO)
    else:
        worker_repo = workspace.path
        authority_repo = workspace.repo

    from . import worker_ai_tools_mcp

    host_package_import_root = worker_ai_tools_mcp.resolve_host_package_import_root()
    if not host_package_import_root.is_dir():
        raise WorkspaceError(
            f"package_import_root_not_directory:{host_package_import_root}"
        )
    package_import_root = (
        PurePosixPath(SANDBOX_PACKAGE_IMPORT_ROOT) if backend == "bubblewrap" else host_package_import_root
    )

    worker_review_packet_path: Path | None = None
    if quality_review_packet_path is not None:
        host_packet = quality_review_packet_path.resolve()
        _require_beneath(workspace.home, host_packet)
        relative_packet = host_packet.relative_to(workspace.home)
        worker_review_packet_path = (
            PurePosixPath(bubblewrap_home_env_value()) / PurePosixPath(*relative_packet.parts)
            if backend == "bubblewrap"
            else host_packet
        )

    # Exit-contract packet: sealed by ``create_workspace`` beneath the isolated
    # HOME, so it is spelled for the worker exactly the way the review packet
    # above is -- real host path for landlock, bubblewrap HOME alias otherwise.
    worker_contract_packet: Path | PurePosixPath | None = None
    host_contract_packet = worker_contract_packet_path(workspace.home)
    if host_contract_packet.is_file() and not host_contract_packet.is_symlink():
        relative_contract = host_contract_packet.resolve().relative_to(
            workspace.home.resolve()
        )
        worker_contract_packet = (
            PurePosixPath(bubblewrap_home_env_value())
            / PurePosixPath(*relative_contract.parts)
            if backend == "bubblewrap"
            else host_contract_packet
        )

    worker_rework_overlay_path: Path | None = None
    if rework_overlay_path is not None:
        host_overlay = rework_overlay_path.resolve()
        _require_beneath(workspace.home, host_overlay)
        if host_overlay.is_symlink() or not host_overlay.is_file():
            raise WorkspaceError("rework_overlay_packet_invalid")
        relative_overlay = host_overlay.relative_to(workspace.home)
        worker_rework_overlay_path = (
            PurePosixPath(bubblewrap_home_env_value())
            / PurePosixPath(*relative_overlay.parts)
            if backend == "bubblewrap"
            else host_overlay
        )

    try:
        runtime = worker_ai_tools_mcp.generate_worker_mcp_runtime(
            home=workspace.home,
            request_id=request_id,
            task_id=task_id,
            runner=runner,
            topic=topic,
            repo=worker_repo,
            authority_repo=authority_repo,
            source_graph_targets=source_graph_targets,
            allowed_writes=allowed_writes,
            session_topic=session_topic,
            package_import_root=package_import_root,
            quality_review_packet_path=worker_review_packet_path,
            rework_overlay_path=worker_rework_overlay_path,
            contract_packet_path=worker_contract_packet,
        )
        worker_ai_tools_mcp.require_codex_code_worker_tool_contract(
            runtime.codex_tool_names
        )
        return runtime
    except worker_ai_tools_mcp.WorkerToolError as exc:
        # Provisioning/config-injection failure must reject the launch, not
        # silently degrade to a worker without a working tool surface --
        # WorkspaceError is already in process_launcher's caught-and-rejected
        # exception tuple, WorkerToolError is not.
        raise WorkspaceError(f"worker_mcp_runtime_provisioning_failed:{exc}") from exc


_OPENCODE_CONFIG_SOURCE_MAX_BYTES = 65536
# The host paths ``sandbox_argv``'s bubblewrap branch mounts at the same path:
# ``/usr`` and ``/etc`` read-only, with ``/bin``, ``/sbin``, ``/lib`` and
# ``/lib64`` as symlinks into ``/usr``.
_BUBBLEWRAP_SYSTEM_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc")


def _opencode_path_beneath_home(
    workspace: "WorkerWorkspace", path: Path, error: type[Exception]
) -> Path:
    try:
        return _require_beneath(workspace.home, path)
    except WorkspaceError as exc:
        symlinked = str(exc).startswith("symlink_path_component_forbidden")
        raise error("symlink" if symlinked else "outside_home", path.name) from exc


def _read_generated_opencode_entry(
    workspace: "WorkerWorkspace", runtime: Any, error: type[Exception]
) -> dict[str, Any]:
    """The generated worker server entry, read as bounded bytes from the request HOME."""
    source = Path(runtime.claude_mcp_config_path)
    _opencode_path_beneath_home(workspace, source, error)
    try:
        before = os.lstat(source)
    except FileNotFoundError as exc:
        raise error("missing", source.name) from exc
    except OSError as exc:
        raise error("unreadable", type(exc).__name__) from exc
    if stat.S_ISLNK(before.st_mode):
        raise error("symlink", source.name)
    if not stat.S_ISREG(before.st_mode):
        raise error("not_regular", source.name)
    if before.st_size > _OPENCODE_CONFIG_SOURCE_MAX_BYTES:
        raise error("oversized", str(before.st_size))
    # O_NONBLOCK: a FIFO swapped in after the lstat must not block the launcher.
    flags = os.O_RDONLY
    for optional in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, optional, 0)
    try:
        fd = os.open(source, flags)
    except OSError as exc:
        raise error("unreadable", type(exc).__name__) from exc
    chunks: list[bytes] = []
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise error("not_regular", source.name)
        if not worker_workspace.stat_owned_by_current_user(opened):
            raise error("untrusted_owner", source.name)
        remaining = _OPENCODE_CONFIG_SOURCE_MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError as exc:
        raise error("unreadable", type(exc).__name__) from exc
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > _OPENCODE_CONFIG_SOURCE_MAX_BYTES:
        raise error("oversized", "grew_while_reading")
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise error("malformed", "json") from exc
    servers = document.get("mcpServers") if isinstance(document, dict) else None
    entry = servers.get(runtime.server_name) if isinstance(servers, dict) else None
    if not isinstance(entry, dict) or set(entry) != {"command", "args", "env"}:
        raise error("malformed", "server_entry")
    return entry


def _bubblewrap_host_path(
    text: str, roots: tuple[tuple[str, Path], ...]
) -> Path | None:
    """The host path behind a bubblewrap-spelled path, or None if the mount namespace hides it."""
    candidate = PurePosixPath(text)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    for alias, host_root in roots:
        alias_path = PurePosixPath(alias)
        if candidate == alias_path or alias_path in candidate.parents:
            return host_root.joinpath(*candidate.relative_to(alias_path).parts)
    for system_root in _BUBBLEWRAP_SYSTEM_ROOTS:
        root_path = PurePosixPath(system_root)
        if candidate == root_path or root_path in candidate.parents:
            return Path(text)
    return None


def _bubblewrap_mounts_resolved(host: Path, roots: tuple[tuple[str, Path], ...]) -> bool:
    """Whether ``host``, symlinks resolved, still lands inside a bubblewrap mount."""
    try:
        resolved = host.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    mounted = [root.resolve() for _alias, root in roots]
    mounted += [Path(root).resolve() for root in _BUBBLEWRAP_SYSTEM_ROOTS]
    return any(resolved == root or root in resolved.parents for root in mounted)


def provision_opencode_worker_config(
    workspace: "WorkerWorkspace",
    runtime: Any,
    *,
    backend: str,
    authority_repo: Path,
    bridge_shim_argv: Sequence[str] | None = None,
    model: str | None = None,
    loopback_relay: Callable[[str, int], int] | None = None,
) -> dict[str, str]:
    """The request-local OpenCode environment for one exact launch, or a typed refusal.

    Derived from the runtime ``provision_worker_mcp_runtime`` already generated
    (never a second MCP implementation) and spelled for the selected sandbox:
    bubblewrap sees only its mount aliases, while Landlock and AppContainer see
    the real host paths (AppContainer's own ACL boundary is not re-derived
    here).  The ``awh`` config reaches the worker through its process
    environment only -- nothing is written to disk and no global OpenCode
    config is touched -- and project-level OpenCode config is switched off, so
    nothing inherited can widen the exact worker allowlist.  Every refusal
    raises ``OpenCodeWorkerConfigError`` before a provider spawns; a custom
    provider ``model`` refusal raises ``opencode_auth.OpenCodeAuthError`` there too.
    ``loopback_relay`` is the AppContainer launch's port-scoped relay (NF-2026-01503).
    """
    from . import opencode_auth
    from . import runtime_adapters
    from . import worker_ai_tools_mcp as mcp

    error = runtime_adapters.OpenCodeWorkerConfigError
    if backend not in ("landlock", "bubblewrap", WINDOWS_APPCONTAINER_BACKEND):
        raise error("backend_unsupported", str(backend))
    aliased = backend == "bubblewrap"
    entry = _read_generated_opencode_entry(workspace, runtime, error)
    command, args, env = entry["command"], entry["args"], entry["env"]
    required = (
        mcp.ENV_TASK_ID, mcp.ENV_RUNNER, mcp.ENV_TOPIC, mcp.ENV_REQUEST_ID,
        mcp.ENV_REPO, mcp.ENV_AUTHORITY_REPO, mcp.ENV_SOURCE_GRAPH_TARGETS,
        mcp.ENV_ALLOWED_WRITES, mcp.ENV_SESSION_TOPIC, mcp.ENV_AUDIT_LEDGER_PATH,
        mcp.ENV_AUDIT_HMAC_KEY_PATH, mcp.ENV_PYTHONPATH,
    )
    if (
        not isinstance(command, str)
        or args != ["-m", mcp.__name__]
        or not isinstance(env, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
        or any(key not in env for key in required)
    ):
        raise error("malformed", "server_entry")

    def same(actual: str, expected: str) -> bool:
        if aliased:
            return actual == expected
        return os.path.normcase(os.path.normpath(actual)) == os.path.normcase(
            os.path.normpath(expected)
        )

    if (
        env[mcp.ENV_REQUEST_ID] != workspace.request_id
        or not same(
            env[mcp.ENV_REPO], SANDBOX_WORKSPACE if aliased else str(workspace.path)
        )
        or not same(
            env[mcp.ENV_AUTHORITY_REPO],
            SANDBOX_AUTHORITY_REPO if aliased else str(authority_repo),
        )
    ):
        raise error("binding_mismatch", workspace.request_id)

    home_alias = PurePosixPath(bubblewrap_home_env_value())
    projected = dict(env)
    for key, declared in (
        (mcp.ENV_AUDIT_LEDGER_PATH, runtime.audit_ledger_path),
        (mcp.ENV_AUDIT_HMAC_KEY_PATH, runtime.audit_hmac_key_path),
    ):
        resolved = _opencode_path_beneath_home(workspace, Path(env[key]), error)
        if not same(env[key], str(declared)):
            raise error("binding_mismatch", key)
        if not resolved.is_file():
            raise error("audit_binding_missing", key)
        if aliased:
            relative = resolved.relative_to(workspace.home.resolve())
            projected[key] = str(home_alias / PurePosixPath(*relative.parts))

    if aliased:
        # Exactly the binds ``sandbox_argv`` gives this request's namespace.
        roots = (
            (SANDBOX_WORKSPACE, workspace.path),
            (SANDBOX_AUTHORITY_REPO, workspace.repo),
            (SANDBOX_PACKAGE_IMPORT_ROOT, mcp.resolve_host_package_import_root()),
            (str(home_alias), workspace.home),
        )
        command_host = _bubblewrap_host_path(command, roots)
        if (
            command_host is None
            or not command_host.is_file()
            or not _bubblewrap_mounts_resolved(command_host, roots)
        ):
            raise error("command_not_visible", command)
        for key in (
            mcp.ENV_PYTHONPATH,
            mcp.ENV_QUALITY_REVIEW_PACKET_PATH,
            mcp.ENV_REWORK_OVERLAY_PATH,
            mcp.ENV_CONTRACT_PACKET_PATH,
        ):
            if key not in projected:
                continue
            host = _bubblewrap_host_path(projected[key], roots)
            if host is None or not host.exists():
                raise error("outside_sandbox", key)
    elif not os.path.isfile(command):
        raise error("command_missing", command)
    elif not os.access(command, os.X_OK):
        raise error("command_not_executable", command)

    custom_provider = None if model is None else opencode_auth.project_opencode_custom_provider(
        model, appcontainer=backend == WINDOWS_APPCONTAINER_BACKEND, loopback_relay=loopback_relay
    )

    if bridge_shim_argv is not None and backend != WINDOWS_APPCONTAINER_BACKEND:
        raise error("bridge_backend_unsupported", str(backend))
    try:
        if bridge_shim_argv is not None:
            # NF-2026-00034 bridge: the server runs on the host with the bindings
            # validated above; the contained CLI only starts the stdio<->pipe shim.
            config = runtime_adapters.build_opencode_worker_mcp_config(
                list(bridge_shim_argv), environment=None, provider=custom_provider
            )
        else:
            config = runtime_adapters.build_opencode_worker_mcp_config(
                [command, *args], environment=projected, provider=custom_provider
            )
    except ValueError as exc:
        raise error("malformed", str(exc)) from exc
    return {
        runtime_adapters.OPENCODE_WORKER_CONFIG_ENV: (
            runtime_adapters.serialize_opencode_worker_config(config)
        ),
        runtime_adapters.OPENCODE_DISABLE_PROJECT_CONFIG_ENV: "1",
        **opencode_auth.opencode_go_api_key_env(workspace.home),
    }


# Import-cycle resolution, as in ``rework_delta_artifact``: ``WorkspaceError``
# and the helpers below stay defined in ``worker_workspace`` so every
# ``except``/``isinstance`` keeps matching one class object.  Nothing above
# needs them at definition time, so this import sits LAST.  Tests patch
# ``worker_workspace.stat_owned_by_current_user``, so it is looked up on the
# module at call time rather than bound here.
from . import worker_workspace  # noqa: E402
from .worker_workspace import (  # noqa: E402
    SANDBOX_AUTHORITY_REPO,
    SANDBOX_PACKAGE_IMPORT_ROOT,
    SANDBOX_WORKSPACE,
    VSCODE_LM_IN_PROCESS_BACKEND,
    WINDOWS_APPCONTAINER_BACKEND,
    WorkspaceError,
    _require_beneath,
    bubblewrap_home_env_value,
    worker_contract_packet_path,
)
