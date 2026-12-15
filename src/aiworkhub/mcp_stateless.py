"""NF-2026-00973: MCP 2026-07-28 stateless core and the Tasks extension.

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
* Tasks extension: only a 2026-07-28 request whose per-request
  clientCapabilities.extensions declares ``io.modelcontextprotocol/tasks``
  turns ``aiworkhub_agent_launch_task`` (or a launching
  ``aiworkhub_needfix_convert``) into a CreateTaskResult (taskId = the
  launch request_id) and may use ``tasks/get`` / ``tasks/cancel``. A
  ``tasks/get`` poll reads the dispatcher's private state-only ``task_poll``
  reader when one is supplied, and builds the full status reply only for a
  terminal state (NF-2026-02701).
"""

from __future__ import annotations

import json
from typing import Any, Callable

from . import __version__
from .task_fsm import LAUNCHER_TERMINAL_SUBSTATUSES

STATELESS_PROTOCOL_VERSIONS = ("2026-07-28",)

META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
TASKS_EXTENSION = "io.modelcontextprotocol/tasks"

METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
MISSING_REQUIRED_CLIENT_CAPABILITY = -32021
UNSUPPORTED_PROTOCOL_VERSION = -32022

# How long a client may reuse a server/discover reply (5 min).
DISCOVER_TTL_MS = 300_000
# resources/list is the static empty catalogue this server always answers, so
# it may be reused as long as a discover reply (NF-2026-02701).
RESOURCES_LIST_TTL_MS = DISCOVER_TTL_MS
# A launched worker's status stays readable from the process ledger; promise
# one day of task retention.
TASK_TTL_MS = 86_400_000
# NF-2026-02701: worker runs last 10-60 min, and the 2026-12-15 py-spy profile
# of a polling server at the former 5 s cadence measured 18.1% CPU and +230 MB
# RSS per outstanding task (93.8% of samples inside tasks/get). A 30 s cadence
# is 20-120 polls per run and finishes within 30 s of a terminal state that
# takes minutes to reach.
TASK_POLL_INTERVAL_MS = 30_000

# Removed in 2026-07-28; still served on the initialize path.
LEGACY_ONLY_METHODS = frozenset(
    {"initialize", "notifications/initialized", "ping", "logging/setLevel"}
)

TASK_LAUNCH_TOOL = "aiworkhub_agent_launch_task"
TASK_STATUS_TOOL = "aiworkhub_agent_task_status"
TASK_CANCEL_TOOL = "aiworkhub_agent_cancel_task"
TASK_TOOLS = (TASK_LAUNCH_TOOL, TASK_STATUS_TOOL, TASK_CANCEL_TOOL)
TASK_CANCEL_REASON = "mcp_tasks_cancel"
# needfix_convert(launch=true) launches through TASK_LAUNCH_TOOL, so a launching
# convert is task-wrapped like the direct launch. Not a TASK_TOOLS member: the
# extension is advertised by the three lifecycle tools alone.
TASK_CONVERT_TOOL = "aiworkhub_needfix_convert"

# aiworkhub_agent_task_status lifecycle -> the spec's task states. ``state`` is
# the launcher's process state, whose vocabulary is owned by
# task_fsm.LAUNCHER_TERMINAL_SUBSTATUSES: every terminal member that is neither
# a success nor a cancellation is a failure (a crashed worker must never poll
# as working forever). Anything outside that vocabulary is still working.
TASK_STATE_COMPLETED = frozenset({"review_ready", "accepted"})
TASK_STATE_CANCELLED = frozenset({"cancelled"})
TASK_STATE_FAILED = LAUNCHER_TERMINAL_SUBSTATUSES - TASK_STATE_COMPLETED - TASK_STATE_CANCELLED
# Fallback when ``state`` is absent: the card's canonical task_card.status.
CARD_STATUS_COMPLETED = frozenset({"done"})
CARD_STATUS_FAILED = frozenset({"blocked", "failed"})
CARD_STATUS_CANCELLED = frozenset({"cancelled", "archived"})

_ECHO_MAX_LEN = 128

LegacyDispatch = Callable[[Any, dict[str, Any]], Any]
ErrorFactory = Callable[[int, str], Exception]
ToolAvailable = Callable[[str], bool]
# request_id -> the status payload's lifecycle facts only (state, card status).
TaskPoll = Callable[[str], Any]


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


def tasks_supported(tool_available: ToolAvailable) -> bool:
    return all(tool_available(name) for name in TASK_TOOLS)


def server_capabilities(tool_available: ToolAvailable) -> dict[str, Any]:
    capabilities: dict[str, Any] = {"tools": {}, "resources": {}}
    if tasks_supported(tool_available):
        capabilities["extensions"] = {TASKS_EXTENSION: {}}
    return capabilities


def discover_result(
    server_name: str, tool_available: ToolAvailable, instructions: str = ""
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "serverInfo": server_info(server_name),
        "capabilities": server_capabilities(tool_available),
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


def declares_tasks(meta: Any) -> bool:
    """True only when per-request clientCapabilities.extensions declares tasks."""

    if not isinstance(meta, dict):
        return False
    capabilities = meta.get(META_CLIENT_CAPABILITIES)
    if not isinstance(capabilities, dict):
        return False
    extensions = capabilities.get("extensions")
    return isinstance(extensions, dict) and isinstance(extensions.get(TASKS_EXTENSION), dict)


def task_status_for(payload: dict[str, Any]) -> str:
    """Map an aiworkhub_agent_task_status payload onto a spec task state.

    ``state`` (the launcher's process state) decides when present; only when
    it is absent does the card's ``task_card.status`` decide. Anything not
    recognised as terminal is still working -- never a success.
    """

    state = str(payload.get("state") or "").strip()
    if state:
        if state in TASK_STATE_COMPLETED:
            return "completed"
        if state in TASK_STATE_CANCELLED:
            return "cancelled"
        if state in TASK_STATE_FAILED:
            return "failed"
        return "working"
    card = payload.get("task_card")
    card_status = str(card.get("status") or "").strip() if isinstance(card, dict) else ""
    if card_status in CARD_STATUS_COMPLETED:
        return "completed"
    if card_status in CARD_STATUS_CANCELLED:
        return "cancelled"
    if card_status in CARD_STATUS_FAILED:
        return "failed"
    return "working"


def tool_payload(result: Any) -> dict[str, Any] | None:
    """The JSON object a successful single-text CallToolResult carries, else None."""

    if not isinstance(result, dict) or result.get("isError"):
        return None
    content = result.get("content")
    if not isinstance(content, list) or len(content) != 1:
        return None
    item = content[0]
    if not isinstance(item, dict) or item.get("type") != "text":
        return None
    try:
        payload = json.loads(item.get("text"))
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _tool_error_text(result: Any) -> str:
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list) and content and isinstance(content[0], dict):
            return _echo(content[0].get("text", ""))
    return "unreadable_tool_result"


def _created_task(launch: Any) -> dict[str, Any] | None:
    """The CreateTaskResult for one launch payload, else None (never a task)."""

    if not isinstance(launch, dict) or launch.get("ok") is False:
        return None  # a refused, skipped or failed launch is never a task
    task_id = launch.get("request_id")
    if not isinstance(task_id, str) or not task_id.strip():
        return None
    created: dict[str, Any] = {
        "resultType": "task",
        "taskId": task_id,
        "status": "working",
        "ttlMs": TASK_TTL_MS,
        "pollIntervalMs": TASK_POLL_INTERVAL_MS,
    }
    state = launch.get("state")
    if isinstance(state, str) and state:
        created["statusMessage"] = state
    return created


def _launch_as_task(params: dict[str, Any], legacy: LegacyDispatch) -> Any:
    """Task-wrap a launch: the direct launch tool, or a launching convert.

    A convert's launch payload sits under ``launch`` and exists only when the
    call asked for ``launch=true``; anything else returns the plain result.
    """

    result = legacy("tools/call", params)
    payload = tool_payload(result)
    if payload is None or payload.get("ok") is False:
        return result
    if params.get("name") == TASK_CONVERT_TOOL:
        arguments = params.get("arguments")
        if not isinstance(arguments, dict) or arguments.get("launch") is not True:
            return result
        payload = payload.get("launch")
    created = _created_task(payload)
    return result if created is None else created


def _task_id(params: dict[str, Any], error_type: ErrorFactory) -> str:
    task_id = params.get("taskId")
    if not isinstance(task_id, str) or not task_id.strip():
        raise protocol_error(error_type, INVALID_PARAMS, "invalid_params:taskId_required")
    return task_id


def _payload_refusal(payload: dict[str, Any], task_id: str, error_type: ErrorFactory) -> Exception:
    if payload.get("state") == "not_found":
        return protocol_error(error_type, INVALID_PARAMS, f"task_not_found:{_echo(task_id)}")
    reason = payload.get("error") or payload.get("reason") or payload.get("state") or "refused"
    return protocol_error(error_type, INVALID_PARAMS, f"task_refused:{_echo(reason)}")


def _task_status_reply(
    task_id: str, legacy: LegacyDispatch, error_type: ErrorFactory
) -> tuple[Any, dict[str, Any]]:
    """One status tool call: its CallToolResult and payload, or the refusal."""

    arguments = {"request_id": task_id}
    reply = legacy("tools/call", {"name": TASK_STATUS_TOOL, "arguments": arguments})
    payload = tool_payload(reply)
    if payload is None:
        raise protocol_error(
            error_type, INTERNAL_ERROR, f"task_status_unreadable:{_tool_error_text(reply)}"
        )
    if payload.get("ok") is False:
        raise _payload_refusal(payload, task_id, error_type)
    return reply, payload


def _task_poll_payload(task_id: str, task_poll: TaskPoll, error_type: ErrorFactory) -> dict[str, Any]:
    """The dispatcher's state-only read, failing closed on anything unreadable."""

    try:
        payload = task_poll(task_id)
    except Exception as exc:  # noqa: BLE001 -- named in the protocol error, never "working"
        raise protocol_error(
            error_type, INTERNAL_ERROR, f"task_status_unreadable:{_echo(type(exc).__name__)}"
        ) from exc
    if not isinstance(payload, dict):
        raise protocol_error(error_type, INTERNAL_ERROR, "task_status_unreadable:non_object_poll")
    if payload.get("ok") is False or payload.get("state") == "not_found":
        raise _payload_refusal(payload, task_id, error_type)
    return payload


def _tasks_get(
    task_id: str,
    legacy: LegacyDispatch,
    error_type: ErrorFactory,
    task_poll: TaskPoll | None = None,
) -> dict[str, Any]:
    # NF-2026-02701: with the dispatcher's state-only ``task_poll`` a working or
    # cancelled poll never builds the status tool's reply (reviewer-lens state
    # and evidence folds); that reply is built once the mapped status is
    # terminal. A dispatcher without one reads the status tool once, as before.
    if task_poll is None:
        reply, payload = _task_status_reply(task_id, legacy, error_type)
        status = task_status_for(payload)
    else:
        payload = _task_poll_payload(task_id, task_poll, error_type)
        status = task_status_for(payload)
        reply = None
        if status in ("completed", "failed"):
            reply, payload = _task_status_reply(task_id, legacy, error_type)
            status = task_status_for(payload)
    result: dict[str, Any] = {
        "taskId": task_id,
        "status": status,
        "ttlMs": TASK_TTL_MS,
        "pollIntervalMs": TASK_POLL_INTERVAL_MS,
    }
    lifecycle = str(payload.get("state") or "")
    if lifecycle:
        result["statusMessage"] = lifecycle
    if status == "completed":
        result["result"] = {**reply, "resultType": "complete"}
    elif status == "failed":
        result["error"] = {
            "code": INTERNAL_ERROR,
            "message": f"task_failed:{_echo(lifecycle or 'unknown')}",
            "data": payload,
        }
    return result


def _tasks_cancel(task_id: str, legacy: LegacyDispatch, error_type: ErrorFactory) -> dict[str, Any]:
    reply = legacy(
        "tools/call",
        {"name": TASK_CANCEL_TOOL, "arguments": {"request_id": task_id, "reason": TASK_CANCEL_REASON}},
    )
    payload = tool_payload(reply)
    if payload is None:
        raise protocol_error(
            error_type, INTERNAL_ERROR, f"task_cancel_failed:{_tool_error_text(reply)}"
        )
    if payload.get("ok") is False:
        raise _payload_refusal(payload, task_id, error_type)
    return {}


def _tasks_method(
    method: str,
    params: dict[str, Any],
    meta: dict[str, Any],
    *,
    legacy: LegacyDispatch,
    error_type: ErrorFactory,
    tool_available: ToolAvailable,
    task_poll: TaskPoll | None = None,
) -> dict[str, Any]:
    if method not in ("tasks/get", "tasks/cancel", "tasks/update") or not tasks_supported(
        tool_available
    ):
        raise protocol_error(error_type, METHOD_NOT_FOUND, f"method_not_found:{_echo(method)}")
    if not declares_tasks(meta):
        raise protocol_error(
            error_type,
            MISSING_REQUIRED_CLIENT_CAPABILITY,
            f"missing_required_client_capability:{TASKS_EXTENSION}",
            {"requiredCapabilities": {"extensions": {TASKS_EXTENSION: {}}}},
        )
    if method == "tasks/update":
        raise protocol_error(
            error_type, INVALID_PARAMS, "tasks_update_unsupported:no_input_required_flow"
        )
    task_id = _task_id(params, error_type)
    if method == "tasks/get":
        return _tasks_get(task_id, legacy, error_type, task_poll)
    return _tasks_cancel(task_id, legacy, error_type)


def dispatch(
    *,
    server_name: str,
    method: Any,
    params: dict[str, Any],
    legacy: LegacyDispatch,
    error_type: ErrorFactory,
    tool_available: ToolAvailable,
    instructions: str = "",
    task_poll: TaskPoll | None = None,
) -> Any:
    """Serve one validated request in initialize-era or 2026-07-28 mode.

    ``legacy(method, params)`` is the caller's unchanged pre-2026 dispatcher;
    ``error_type(code, message)`` builds the caller's JSON-RPC error;
    ``task_poll(request_id)`` is the caller's optional state-only status read
    for tasks/get (NF-2026-02701), never exposed as a tool argument.
    """

    if method == "server/discover":
        return discover_result(server_name, tool_available, instructions)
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
    if isinstance(method, str) and method.startswith("tasks/"):
        result = _tasks_method(
            method,
            params,
            meta,
            legacy=legacy,
            error_type=error_type,
            tool_available=tool_available,
            task_poll=task_poll,
        )
    elif (
        method == "tools/call"
        and params.get("name") in (TASK_LAUNCH_TOOL, TASK_CONVERT_TOOL)
        and declares_tasks(meta)
        and tasks_supported(tool_available)
    ):
        result = _launch_as_task(params, legacy)
    else:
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
    "TASKS_EXTENSION",
    "UNSUPPORTED_PROTOCOL_VERSION",
    "discover_result",
    "dispatch",
    "error_object",
    "supported_protocol_versions",
    "task_status_for",
]
