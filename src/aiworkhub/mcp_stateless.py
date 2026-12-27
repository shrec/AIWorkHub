"""NF-2026-00973: MCP 2026-07-28 stateless core.

One owner for both stdio dispatchers -- ``server._stdio_dispatch`` (the
production stdlib backend) and ``stdio_fastmcp._dispatch`` (worker MCP) -- so
the two paths cannot drift.

Dual mode, backward compatible:

* A request whose ``_meta`` does not name
  ``io.modelcontextprotocol/protocolVersion`` (or names an initialize-era
  revision) takes the caller's legacy dispatcher unchanged; ``initialize``
  keeps negotiating only :data:`stdio_fastmcp.SUPPORTED_PROTOCOL_VERSIONS`.
* A request naming 2026-07-28 is served without ``initialize``; its result
  carries ``resultType`` and ``_meta`` serverInfo, and the methods that
  revision removed (``initialize``, ``ping``, ``logging/setLevel``) are
  refused. Any other named version is refused with -32022 and the supported
  list.
* ``server/discover`` answers in both modes.
* A launch is never wrapped as an MCP task (NF-2026-03257): the client's own
  task notification woke the manager a second time, before the reviewers
  finished, and hid request_id, state and warnings from the launching turn.
  The AIWorkHub callback is the only wake-up, so every client gets the
  ordinary tool result and ``tasks/*`` is an ordinary method_not_found.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from . import __version__

STATELESS_PROTOCOL_VERSIONS = ("2026-07-28",)

META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

METHOD_NOT_FOUND = -32601
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

# How long a client may reuse a server/discover reply (5 min).
DISCOVER_TTL_MS = 300_000
# resources/list is the static empty catalogue this server always answers, so
# it may be reused as long as a discover reply (NF-2026-02701).
RESOURCES_LIST_TTL_MS = DISCOVER_TTL_MS

# Removed in 2026-07-28; still served on the initialize path.
LEGACY_ONLY_METHODS = frozenset(
    {"initialize", "notifications/initialized", "ping", "logging/setLevel"}
)

_ECHO_MAX_LEN = 128

LegacyDispatch = Callable[[Any, dict[str, Any]], Any]
ErrorFactory = Callable[[int, str], Exception]


def supported_protocol_versions() -> tuple[str, ...]:
    """Every revision this server speaks: initialize-era first, then stateless."""

    # Lazy: stdio_fastmcp imports this module at load time.
    from .stdio_fastmcp import SUPPORTED_PROTOCOL_VERSIONS

    return tuple(SUPPORTED_PROTOCOL_VERSIONS) + STATELESS_PROTOCOL_VERSIONS


def protocol_error(
    error_type: ErrorFactory, code: int, message: str, data: Any = None
) -> Exception:
    """Build the caller's JSON-RPC error, carrying optional ``data``."""

    exc = error_type(code, message)
    if data is not None:
        setattr(exc, "data", data)
    return exc


def error_object(exc: Any) -> dict[str, Any]:
    """The JSON-RPC ``error`` member for a dispatcher protocol error."""

    error: dict[str, Any] = {"code": exc.code, "message": exc.message}
    data = getattr(exc, "data", None)
    if data is not None:
        error["data"] = data
    return error


def server_info(server_name: str) -> dict[str, Any]:
    return {"name": server_name, "version": __version__}


def discover_result(server_name: str, instructions: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {
        "serverInfo": server_info(server_name),
        "capabilities": {"tools": {}, "resources": {}},
        "supportedVersions": list(supported_protocol_versions()),
        "ttlMs": DISCOVER_TTL_MS,
        "cacheScope": "private",
    }
    if instructions:
        result["instructions"] = instructions
    return stamp_result(result, server_name)


def stamp_result(result: Any, server_name: str) -> Any:
    """Add ``resultType`` (default complete) and ``_meta`` serverInfo to a result."""

    if not isinstance(result, dict):
        return result
    stamped = dict(result)
    stamped.setdefault("resultType", "complete")
    meta = stamped.get("_meta")
    meta = dict(meta) if isinstance(meta, dict) else {}
    meta[META_SERVER_INFO] = server_info(server_name)
    stamped["_meta"] = meta
    return stamped


def _echo(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text[:_ECHO_MAX_LEN]


def dispatch(
    *,
    server_name: str,
    method: Any,
    params: dict[str, Any],
    legacy: LegacyDispatch,
    error_type: ErrorFactory,
    instructions: str = "",
) -> Any:
    """Serve one validated request in initialize-era or 2026-07-28 mode.

    ``legacy(method, params)`` is the caller's unchanged pre-2026 dispatcher;
    ``error_type(code, message)`` builds the caller's JSON-RPC error.
    """

    if method == "server/discover":
        return discover_result(server_name, instructions)
    meta = params.get("_meta")
    if not isinstance(meta, dict) or META_PROTOCOL_VERSION not in meta:
        return legacy(method, params)
    version = meta[META_PROTOCOL_VERSION]
    supported = supported_protocol_versions()
    if isinstance(version, str) and version in supported and version not in STATELESS_PROTOCOL_VERSIONS:
        return legacy(method, params)
    if not (isinstance(version, str) and version in STATELESS_PROTOCOL_VERSIONS):
        raise protocol_error(
            error_type,
            UNSUPPORTED_PROTOCOL_VERSION,
            f"unsupported_protocol_version:{_echo(version)}; supported: {', '.join(supported)}",
            {"supported": list(supported), "requested": _echo(version)},
        )
    if method in LEGACY_ONLY_METHODS:
        raise protocol_error(error_type, METHOD_NOT_FOUND, f"method_not_found:{method}")
    result = legacy(method, params)
    if method == "tools/list":
        # Lazy: stdio_fastmcp imports this module at load time. The cache hints
        # are 2026-07-28 fields, so only this stateless branch carries them.
        from .stdio_fastmcp import stateless_tools_list_envelope

        result = stateless_tools_list_envelope(result)
    elif method == "resources/list" and isinstance(result, dict):
        result = {**result, "ttlMs": RESOURCES_LIST_TTL_MS, "cacheScope": "private"}
    return stamp_result(result, server_name)


__all__ = [
    "META_CLIENT_CAPABILITIES",
    "META_PROTOCOL_VERSION",
    "META_SERVER_INFO",
    "STATELESS_PROTOCOL_VERSIONS",
    "UNSUPPORTED_PROTOCOL_VERSION",
    "discover_result",
    "dispatch",
    "error_object",
    "supported_protocol_versions",
]
